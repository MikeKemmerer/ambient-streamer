"""Advertise the on-air local feeds on the LAN as a UPnP/DLNA media server.

Run as its own process on the host network (`python -m ambient.upnp`), because
SSDP is multicast and a Docker bridge network does not carry it. It holds no
secret and no Docker socket: the only thing it reads is the public station
directory, the same `/directory.json` that VLC users already see.

The device is advertised only while at least one feed is on air. When the last
one goes off, a byebye is sent, so a player's source list never offers a
station you cannot tune to. Stdlib only, so the backend image needs nothing new.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import signal
import socket
import struct
import time
import urllib.request
import uuid
import zlib
from dataclasses import dataclass, field
from email.utils import formatdate
from typing import Any, Callable
from xml.etree import ElementTree
from xml.sax.saxutils import escape

LOG = logging.getLogger("ambient.upnp")

SSDP_GROUP = "239.255.255.250"
SSDP_PORT = 1900
MAX_AGE = 1800
DEVICE_TYPE = "urn:schemas-upnp-org:device:MediaServer:1"
SOAP_NS = "http://schemas.xmlsoap.org/soap/envelope/"
# VLC keeps an item only when its MIME type starts with audio/ or video/ to
# match its upnp:class (services_discovery/upnp.cpp); it sniffs the real format.
HLS_AUDIO = "http-get:*:audio/x-mpegurl:*"
HLS_VIDEO = "http-get:*:video/x-mpegurl:*"
MP3 = "http-get:*:audio/mpeg:*"
SOURCE_PROTOCOLS = f"{HLS_AUDIO},{HLS_VIDEO},{MP3}"
SERVER = "Linux UPnP/1.0 ambient-streamer/1.0"
MAX_BODY = 16384
MAX_HEAD = 8192
# The directory is unreachable while the backend restarts; keep the last list
# that long before treating the stations as gone.
STALE_SECONDS = 60.0

SERVICES: dict[str, dict[str, tuple[str, str]]] = {
    "ContentDirectory": {
        "Browse": (
            "ObjectID BrowseFlag Filter StartingIndex RequestedCount SortCriteria",
            "Result NumberReturned TotalMatches UpdateID",
        ),
        "GetSearchCapabilities": ("", "SearchCaps"),
        "GetSortCapabilities": ("", "SortCaps"),
        "GetSystemUpdateID": ("", "Id"),
    },
    "ConnectionManager": {
        "GetProtocolInfo": ("", "Source Sink"),
        "GetCurrentConnectionIDs": ("", "ConnectionIDs"),
        "GetCurrentConnectionInfo": (
            "ConnectionID",
            "RcsID AVTransportID ProtocolInfo PeerConnectionManager PeerConnectionID Direction Status",
        ),
    },
}

_UINT = {"StartingIndex", "RequestedCount", "NumberReturned", "TotalMatches", "UpdateID", "Id"}
_INT = {"ConnectionID", "RcsID", "AVTransportID", "PeerConnectionID"}


def service_type(name: str) -> str:
    return f"urn:schemas-upnp-org:service:{name}:1"


@dataclass(frozen=True)
class Item:
    id: str
    title: str
    audio_only: bool
    url: str
    genre: str = ""
    protocol: str = HLS_VIDEO


# directory feed kind -> (id suffix, title suffix, audio only, protocolInfo)
_FEEDS = {
    "video": ("video", "", False, HLS_VIDEO),
    "audio only": ("audio", " (audio)", True, HLS_AUDIO),
    # Plain MP3 is what background music players (e.g. on Xbox) can keep playing.
    "mp3": ("mp3", " (MP3)", True, MP3),
}


def items_from_directory(payload: dict[str, Any]) -> list[Item]:
    """One playable item per feed, in the directory's station order."""
    items: list[Item] = []
    for station in payload.get("stations") or []:
        name = str(station.get("name") or "")
        if not name:
            continue
        genre = str(station.get("genre") or "")
        for feed in station.get("feeds") or []:
            url = str(feed.get("url") or "")
            spec = _FEEDS.get(str(feed.get("kind") or ""))
            if spec is None or not url.startswith(("http://", "https://")):
                continue
            suffix, label, audio, protocol = spec
            items.append(
                Item(
                    id=f"{name}.{suffix}",
                    title=f"{name}{label}",
                    audio_only=audio,
                    url=url,
                    genre=genre,
                    protocol=protocol,
                )
            )
    return items


def update_id(items: list[Item]) -> int:
    return zlib.crc32(json.dumps([vars(i) for i in items]).encode())


def _container(id_: str, parent: str, title: str, count: int) -> str:
    return (
        f'<container id="{escape(id_)}" parentID="{escape(parent)}" restricted="1" '
        f'childCount="{count}"><dc:title>{escape(title)}</dc:title>'
        "<upnp:class>object.container</upnp:class></container>"
    )


def _item(item: Item) -> str:
    kind = (
        "object.item.audioItem.audioBroadcast"
        if item.audio_only
        else "object.item.videoItem.videoBroadcast"
    )
    genre = f"<upnp:genre>{escape(item.genre)}</upnp:genre>" if item.genre else ""
    return (
        f'<item id="{escape(item.id)}" parentID="0" restricted="1">'
        f"<dc:title>{escape(item.title)}</dc:title><upnp:class>{kind}</upnp:class>{genre}"
        f'<res protocolInfo="{item.protocol}">{escape(item.url)}</res></item>'
    )


def browse(items: list[Item], args: dict[str, str], title: str) -> dict[str, Any] | int:
    """ContentDirectory Browse over a flat root of on-air feeds, or a UPnP error code."""
    object_id = args.get("ObjectID", "")
    flag = args.get("BrowseFlag", "")
    offset, count = args.get("StartingIndex") or "0", args.get("RequestedCount") or "0"
    if flag not in ("BrowseMetadata", "BrowseDirectChildren"):
        return 402
    if not (offset.isdigit() and count.isdigit() and len(offset) <= 10 and len(count) <= 10):
        return 402

    if flag == "BrowseMetadata":
        if object_id == "0":
            entries = [_container("0", "-1", title, len(items))]
        else:
            match = next((i for i in items if i.id == object_id), None)
            if match is None:
                return 701
            entries = [_item(match)]
    elif object_id == "0":
        entries = [_item(i) for i in items]
    elif any(i.id == object_id for i in items):
        entries = []
    else:
        return 701

    start, size = int(offset), int(count) or len(entries)
    page = entries[start : start + size]
    result = (
        '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">' + "".join(page) + "</DIDL-Lite>"
    )
    return {
        "Result": result,
        "NumberReturned": len(page),
        "TotalMatches": len(entries),
        "UpdateID": update_id(items),
    }


def parse_action(body: bytes, service: str) -> tuple[str, dict[str, str]]:
    """The action name and arguments of a SOAP request; ValueError if malformed."""
    text = body.decode("utf-8", "strict")
    # No DTDs at all: nothing a control point sends needs one, and it closes the
    # entity-expansion door without depending on the expat version.
    if "<!" in text.replace("<![CDATA[", ""):
        raise ValueError("DTD not allowed")
    root = ElementTree.fromstring(text)
    if root.tag != f"{{{SOAP_NS}}}Envelope":
        raise ValueError("not a SOAP envelope")
    soap_body = root.find(f"{{{SOAP_NS}}}Body")
    if soap_body is None or len(soap_body) != 1:
        raise ValueError("no single action")
    action_el = soap_body[0]
    prefix = f"{{{service_type(service)}}}"
    if not action_el.tag.startswith(prefix):
        raise ValueError("wrong service")
    action = action_el.tag[len(prefix) :]
    if action not in SERVICES[service]:
        raise ValueError("unknown action")
    args: dict[str, str] = {}
    for child in action_el:
        name = child.tag.rsplit("}", 1)[-1]
        if name in args or len(child):
            raise ValueError("bad argument")
        args[name] = child.text or ""
    return action, args


def scpd(service: str) -> str:
    variables: list[str] = []
    actions = []
    for action, (inputs, outputs) in SERVICES[service].items():
        arguments = []
        for direction, names in (("in", inputs), ("out", outputs)):
            for arg in names.split():
                if arg not in variables:
                    variables.append(arg)
                arguments.append(
                    f"<argument><name>{arg}</name><direction>{direction}</direction>"
                    f"<relatedStateVariable>A_ARG_TYPE_{arg}</relatedStateVariable></argument>"
                )
        actions.append(
            f"<action><name>{action}</name><argumentList>{''.join(arguments)}</argumentList></action>"
        )
    states = "".join(
        f'<stateVariable sendEvents="no"><name>A_ARG_TYPE_{v}</name><dataType>'
        f"{'ui4' if v in _UINT else 'i4' if v in _INT else 'string'}</dataType></stateVariable>"
        for v in variables
    )
    return (
        '<scpd xmlns="urn:schemas-upnp-org:service-1-0"><specVersion><major>1</major>'
        f"<minor>0</minor></specVersion><actionList>{''.join(actions)}</actionList>"
        f"<serviceStateTable>{states}</serviceStateTable></scpd>"
    )


def device_description(udn: str, name: str) -> str:
    services = "".join(
        f"<service><serviceType>{service_type(s)}</serviceType>"
        f"<serviceId>urn:upnp-org:serviceId:{s}</serviceId><SCPDURL>/{s}.xml</SCPDURL>"
        f"<controlURL>/{s}</controlURL><eventSubURL/></service>"
        for s in SERVICES
    )
    return (
        '<root xmlns="urn:schemas-upnp-org:device-1-0"><specVersion><major>1</major>'
        f"<minor>0</minor></specVersion><device><deviceType>{DEVICE_TYPE}</deviceType>"
        f"<friendlyName>{escape(name)}</friendlyName><manufacturer>ambient-streamer</manufacturer>"
        f"<modelName>ambient-streamer</modelName><UDN>{udn}</UDN>"
        f"<serviceList>{services}</serviceList></device></root>"
    )


@dataclass
class MediaServer:
    """Device state plus the HTTP side: description, SCPDs, and SOAP control."""

    udn: str
    name: str
    items: list[Item] = field(default_factory=list)

    def run(self, service: str, action: str, args: dict[str, str]) -> dict[str, Any] | int:
        if action == "Browse":
            return browse(self.items, args, self.name)
        if action == "GetSystemUpdateID":
            return {"Id": update_id(self.items)}
        if action == "GetSearchCapabilities":
            return {"SearchCaps": ""}
        if action == "GetSortCapabilities":
            return {"SortCaps": ""}
        if action == "GetProtocolInfo":
            return {"Source": SOURCE_PROTOCOLS, "Sink": ""}
        if action == "GetCurrentConnectionIDs":
            return {"ConnectionIDs": "0"}
        if action == "GetCurrentConnectionInfo":
            if args.get("ConnectionID") != "0":
                return 706
            return {
                "RcsID": -1,
                "AVTransportID": -1,
                "ProtocolInfo": HLS_AUDIO,
                "PeerConnectionManager": "",
                "PeerConnectionID": -1,
                "Direction": "Output",
                "Status": "OK",
            }
        return 401

    def handle(
        self, method: str, path: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, bytes]:
        route = path.split("?", 1)[0]
        name = route.lstrip("/").removesuffix(".xml")
        if method in ("GET", "HEAD"):
            if route == "/device.xml":
                return 200, _xml(device_description(self.udn, self.name))
            if route.endswith(".xml") and name in SERVICES:
                return 200, _xml(scpd(name))
            return 404, b""
        if method != "POST" or name not in SERVICES or route.endswith(".xml"):
            return 404, b""
        try:
            action, args = parse_action(body, name)
        except (ValueError, ElementTree.ParseError, UnicodeDecodeError):
            return 500, _fault(402)
        soap_action = headers.get("soapaction", "").strip('"')
        if soap_action != f"{service_type(name)}#{action}":
            return 500, _fault(401)
        if action == "Browse":
            LOG.info("Browse %s", " ".join(f"{k}={v!r}" for k, v in args.items()))
        result = self.run(name, action, args)
        if isinstance(result, int):
            return 500, _fault(result)
        content = "".join(f"<{k}>{escape(str(v))}</{k}>" for k, v in result.items())
        return 200, _xml(
            _envelope(f'<u:{action}Response xmlns:u="{service_type(name)}">{content}</u:{action}Response>')
        )


def _xml(body: str) -> bytes:
    return f'<?xml version="1.0" encoding="utf-8"?>{body}'.encode()


def _envelope(body: str) -> str:
    return (
        f'<s:Envelope xmlns:s="{SOAP_NS}" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        f"<s:Body>{body}</s:Body></s:Envelope>"
    )


def _fault(code: int) -> bytes:
    return _xml(
        _envelope(
            "<s:Fault><faultcode>s:Client</faultcode><faultstring>UPnPError</faultstring>"
            '<detail><UPnPError xmlns="urn:schemas-upnp-org:control-1-0">'
            f"<errorCode>{code}</errorCode><errorDescription>Request failed</errorDescription>"
            "</UPnPError></detail></s:Fault>"
        )
    )


def notification_types(udn: str) -> list[tuple[str, str]]:
    """(NT, USN) for every advertisement this device makes."""
    types = ["upnp:rootdevice", DEVICE_TYPE, *(service_type(s) for s in SERVICES)]
    return [(udn, udn)] + [(t, f"{udn}::{t}") for t in types]


def search_matches(udn: str, target: str) -> list[tuple[str, str]]:
    pairs = notification_types(udn)
    if target == "ssdp:all":
        return pairs
    return [pair for pair in pairs if pair[0] == target]


def notify(location: str, nt: str, usn: str, alive: bool) -> bytes:
    lines = [
        "NOTIFY * HTTP/1.1",
        f"HOST: {SSDP_GROUP}:{SSDP_PORT}",
        f"NT: {nt}",
        f"NTS: ssdp:{'alive' if alive else 'byebye'}",
        f"USN: {usn}",
    ]
    if alive:
        lines += [f"CACHE-CONTROL: max-age={MAX_AGE}", f"LOCATION: {location}", f"SERVER: {SERVER}"]
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


def search_response(location: str, st: str, usn: str) -> bytes:
    lines = [
        "HTTP/1.1 200 OK",
        f"CACHE-CONTROL: max-age={MAX_AGE}",
        f"DATE: {formatdate(usegmt=True)}",
        "EXT:",
        f"LOCATION: {location}",
        f"SERVER: {SERVER}",
        f"ST: {st}",
        f"USN: {usn}",
    ]
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


def parse_search(data: bytes) -> tuple[str, int] | None:
    """(ST, MX) of an M-SEARCH, or None for anything else."""
    try:
        text = data.decode("utf-8", "strict")
    except UnicodeDecodeError:
        return None
    lines = text.split("\r\n")
    if not lines or not lines[0].upper().startswith("M-SEARCH * HTTP/1.1"):
        return None
    fields = {}
    for line in lines[1:]:
        key, sep, value = line.partition(":")
        if sep:
            fields[key.strip().upper()] = value.strip()
    if fields.get("MAN", "").strip('"') != "ssdp:discover" or not fields.get("ST"):
        return None
    try:
        mx = max(1, min(int(fields.get("MX", "1")), 5))
    except ValueError:
        mx = 1
    return fields["ST"], mx


class Ssdp(asyncio.DatagramProtocol):
    def __init__(self, server: MediaServer, location: str, active: Callable[[], bool]) -> None:
        self.server = server
        self.location = location
        self.active = active
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        search = parse_search(data)
        if search is None or not self.active():
            return
        target, mx = search
        matches = search_matches(self.server.udn, target)
        if matches:
            delay = random.uniform(0, mx)
            asyncio.get_running_loop().call_later(delay, self._reply, matches, addr)

    def _reply(self, matches: list[tuple[str, str]], addr: tuple[str, int]) -> None:
        if self.transport is None or not self.active():
            return
        for nt, usn in matches:
            self.transport.sendto(search_response(self.location, nt, usn), addr)

    def announce(self, alive: bool) -> None:
        if self.transport is None:
            return
        for nt, usn in notification_types(self.server.udn):
            self.transport.sendto(notify(self.location, nt, usn, alive), (SSDP_GROUP, SSDP_PORT))


def ssdp_socket(address: str) -> socket.socket:
    """Shared on 1900: other UPnP servers on this host (dizqueTV, Plex) bind it too."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    sock.bind(("", SSDP_PORT))
    membership = struct.pack("4s4s", socket.inet_aton(SSDP_GROUP), socket.inet_aton(address))
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, membership)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(address))
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    sock.setblocking(False)
    return sock


def lan_address() -> str:
    """The address the host would multicast from, i.e. the LAN-facing one."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect((SSDP_GROUP, SSDP_PORT))
        return probe.getsockname()[0]


async def serve_http(server: MediaServer, address: str, port: int) -> asyncio.base_events.Server:
    async def client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            peer = (writer.get_extra_info("peername") or ("-",))[0]
            status, payload, head = await asyncio.wait_for(_one_request(server, reader, peer), 10)
            reason = {200: "OK", 400: "Bad Request", 404: "Not Found", 413: "Payload Too Large"}
            writer.write(
                (
                    f"HTTP/1.1 {status} {reason.get(status, 'Internal Server Error')}\r\n"
                    'Content-Type: text/xml; charset="utf-8"\r\n'
                    f"Content-Length: {len(payload)}\r\nServer: {SERVER}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode()
                + (b"" if head else payload)
            )
            await writer.drain()
        except (asyncio.TimeoutError, ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    return await asyncio.start_server(client, address, port, limit=MAX_HEAD)


async def _one_request(
    server: MediaServer, reader: asyncio.StreamReader, peer: str = "-"
) -> tuple[int, bytes, bool]:
    try:
        raw = await reader.readuntil(b"\r\n\r\n")
    except asyncio.LimitOverrunError:
        return 400, b"", False
    request, *lines = raw.decode("latin-1").split("\r\n")
    parts = request.split(" ")
    if len(parts) != 3:
        return 400, b"", False
    method, path, _ = parts
    # Some UPnP stacks send the absolute URI as the request target.
    if "://" in path:
        path = "/" + path.split("://", 1)[1].partition("/")[2]
    headers = {}
    for line in lines:
        key, sep, value = line.partition(":")
        if sep:
            headers[key.strip().lower()] = value.strip()
    try:
        length = int(headers.get("content-length", "0"))
    except ValueError:
        return 400, b"", False
    if length < 0 or length > MAX_BODY:
        return 413, b"", False
    body = await reader.readexactly(length) if length else b""
    status, payload = server.handle(method, path, headers, body)
    LOG.info(
        "%s %s %s soapaction=%s -> %s (%d bytes)",
        peer, method, path, headers.get("soapaction", "-"), status, len(payload),
    )
    return status, payload, method == "HEAD"


def fetch_directory(url: str) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read(1 << 20))


@dataclass
class Settings:
    address: str
    port: int
    directory: str
    name: str
    udn: str
    interval: float

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        env = dict(os.environ if env is None else env)
        address = env.get("AMBIENT_UPNP_ADDRESS") or lan_address()
        port = int(env.get("AMBIENT_UPNP_PORT") or 8889)
        hls = env.get("AMBIENT_HLS_PUBLISH") or "8888"
        # The directory builds feed URLs from the Host it was asked on, so asking
        # on the LAN address is what makes the advertised URLs playable.
        directory = env.get("AMBIENT_UPNP_DIRECTORY") or f"http://{address}:{hls}/directory.json"
        # Stable across restarts without being configured, and never derived
        # from anything identifying beyond this host's own name.
        default_udn = uuid.uuid5(uuid.NAMESPACE_URL, f"ambient-streamer:{socket.gethostname()}:{port}")
        return cls(
            address=address,
            port=port,
            directory=directory,
            name=env.get("AMBIENT_UPNP_NAME") or "Ambient Streamer",
            udn=f"uuid:{env.get('AMBIENT_UPNP_UUID') or default_udn}",
            interval=float(env.get("AMBIENT_UPNP_POLL_SECONDS") or 15),
        )


class Advertiser:
    """Polls the directory and keeps SSDP in step with what is on air."""

    def __init__(
        self,
        server: MediaServer,
        fetch: Callable[[], dict[str, Any]],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.server = server
        self.fetch = fetch
        self.clock = clock
        self.last_ok: float | None = None
        self.ssdp: Ssdp | None = None
        self.advertised = False
        self.last_alive = 0.0
        self.warned = False

    def active(self) -> bool:
        return bool(self.server.items)

    async def refresh(self) -> None:
        try:
            payload = await asyncio.to_thread(self.fetch)
        except Exception as exc:  # the backend restarting must not kill this loop
            if self.last_ok is None and not self.warned:
                # Usually AMBIENT_HLS_BIND left at loopback: then nothing is
                # playable from the LAN, so there is nothing to advertise.
                LOG.warning("directory unreachable (%s); advertising nothing", exc)
                self.warned = True
            if self.last_ok is None or self.clock() - self.last_ok > STALE_SECONDS:
                if self.server.items:
                    LOG.warning("directory unreachable (%s); withdrawing", exc)
                self.server.items = []
        else:
            self.last_ok = self.clock()
            items = items_from_directory(payload)
            if [i.id for i in items] != [i.id for i in self.server.items]:
                LOG.info("on air: %s", ", ".join(i.id for i in items) or "nothing")
            self.server.items = items
        self.sync()

    def sync(self) -> None:
        if self.ssdp is None:
            return
        now = self.clock()
        if self.active():
            # Re-announce well inside max-age so control points never expire us.
            if not self.advertised or now - self.last_alive > MAX_AGE / 2:
                self.ssdp.announce(True)
                self.advertised, self.last_alive = True, now
        elif self.advertised:
            self.ssdp.announce(False)
            self.advertised = False


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = Settings.from_env()
    server = MediaServer(udn=settings.udn, name=settings.name)
    location = f"http://{settings.address}:{settings.port}/device.xml"
    advertiser = Advertiser(server, lambda: fetch_directory(settings.directory))

    http = await serve_http(server, settings.address, settings.port)
    loop = asyncio.get_running_loop()
    _, protocol = await loop.create_datagram_endpoint(
        lambda: Ssdp(server, location, advertiser.active), sock=ssdp_socket(settings.address)
    )
    advertiser.ssdp = protocol
    LOG.info("UPnP media server on %s, reading %s", location, settings.directory)

    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    while not stop.is_set():
        await advertiser.refresh()
        try:
            await asyncio.wait_for(stop.wait(), settings.interval)
        except asyncio.TimeoutError:
            pass

    if advertiser.advertised:
        protocol.announce(False)
    http.close()
    await http.wait_closed()


if __name__ == "__main__":
    asyncio.run(main())
