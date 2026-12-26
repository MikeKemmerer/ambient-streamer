"""The UPnP advertiser: what it offers, and that it is silent when nothing is on air."""

from __future__ import annotations

import asyncio

from ambient import upnp

UDN = "uuid:00000000-0000-0000-0000-000000000001"
DIRECTORY = {
    "stations": [
        {
            "name": "lofi",
            "genre": "Lo-fi",
            "feeds": [
                {"kind": "video", "url": "http://192.0.2.10:8888/lofi/video/index.m3u8"},
                {"kind": "audio only", "url": "http://192.0.2.10:8888/lofi/audio/index.m3u8"},
                {"kind": "mp3", "url": "http://192.0.2.10:8888/listen/lofi.mp3"},
                {"kind": "preview", "url": "http://192.0.2.10:8888/lofi/preview/index.m3u8"},
            ],
        },
        {"name": "rain", "genre": "", "feeds": [{"kind": "audio only", "url": "javascript:x"}]},
    ]
}


def soap(action: str, service: str = "ContentDirectory", **args: str) -> tuple[dict, bytes]:
    inner = "".join(f"<{k}>{v}</{k}>" for k, v in args.items())
    body = (
        '<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
        f'<s:Body><u:{action} xmlns:u="{upnp.service_type(service)}">{inner}</u:{action}>'
        "</s:Body></s:Envelope>"
    ).encode()
    headers = {"soapaction": f'"{upnp.service_type(service)}#{action}"', "content-type": "text/xml"}
    return headers, body


def server() -> upnp.MediaServer:
    return upnp.MediaServer(udn=UDN, name="Ambient", items=upnp.items_from_directory(DIRECTORY))


def test_every_on_air_feed_becomes_a_playable_item_and_nothing_else():
    items = upnp.items_from_directory(DIRECTORY)
    assert [(i.id, i.title, i.audio_only) for i in items] == [
        ("lofi.video", "lofi", False),
        ("lofi.audio", "lofi (audio)", True),
        ("lofi.mp3", "lofi (MP3)", True),
    ]


def test_an_mp3_only_station_becomes_one_audio_mpeg_item():
    directory = {
        "stations": [
            {
                "name": "radio",
                "genre": "",
                "feeds": [{"kind": "mp3", "url": "http://192.0.2.10:8888/listen/radio.mp3"}],
            }
        ]
    }
    items = upnp.items_from_directory(directory)
    assert [(i.id, i.audio_only) for i in items] == [("radio.mp3", True)]
    assert "audio/mpeg" in items[0].protocol


def test_browse_root_lists_the_feeds_as_hls_items():
    headers, body = soap(
        "Browse", ObjectID="0", BrowseFlag="BrowseDirectChildren", Filter="*",
        StartingIndex="0", RequestedCount="0", SortCriteria="",
    )
    status, payload = server().handle("POST", "/ContentDirectory", headers, body)
    text = payload.decode()
    assert status == 200
    assert "<NumberReturned>3</NumberReturned>" in text
    assert "http://192.0.2.10:8888/lofi/audio/index.m3u8" in text
    # VLC drops any item whose MIME type is not audio/* or video/*.
    assert "http-get:*:audio/x-mpegurl:*" in text and "http-get:*:video/x-mpegurl:*" in text
    assert "application/" not in text
    assert 'protocolInfo="http-get:*:audio/mpeg:*"&gt;http://192.0.2.10:8888/listen/lofi.mp3' in text
    assert "audioBroadcast" in text and "videoBroadcast" in text


def test_browse_pages_and_unknown_objects():
    s = server()
    page = upnp.browse(s.items, {"ObjectID": "0", "BrowseFlag": "BrowseDirectChildren",
                                 "StartingIndex": "1", "RequestedCount": "1"}, "Ambient")
    assert isinstance(page, dict) and page["NumberReturned"] == 1 and page["TotalMatches"] == 3
    assert upnp.browse(s.items, {"ObjectID": "nope", "BrowseFlag": "BrowseMetadata"}, "A") == 701


def test_a_dtd_in_a_soap_request_is_refused():
    headers, body = soap("GetSystemUpdateID")
    evil = body.replace(b"<s:Envelope", b'<!DOCTYPE x [<!ENTITY a "aaaa">]><s:Envelope', 1)
    status, payload = server().handle("POST", "/ContentDirectory", headers, evil)
    assert status == 500 and b"<errorCode>402</errorCode>" in payload


def test_mismatched_soapaction_is_refused():
    headers, body = soap("GetSystemUpdateID")
    headers["soapaction"] = '"urn:schemas-upnp-org:service:ContentDirectory:1#Browse"'
    status, payload = server().handle("POST", "/ContentDirectory", headers, body)
    assert status == 500 and b"<errorCode>401</errorCode>" in payload


def test_description_documents_are_served():
    s = server()
    status, payload = s.handle("GET", "/device.xml", {}, b"")
    assert status == 200 and upnp.DEVICE_TYPE.encode() in payload and UDN.encode() in payload
    assert s.handle("GET", "/ContentDirectory.xml", {}, b"")[0] == 200
    assert s.handle("GET", "/etc/passwd", {}, b"")[0] == 404


def test_m_search_matching():
    search = (
        "M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n"
        'MAN: "ssdp:discover"\r\nMX: 2\r\nST: {st}\r\n\r\n'
    )
    assert upnp.parse_search(search.format(st=upnp.DEVICE_TYPE).encode()) == (upnp.DEVICE_TYPE, 2)
    assert upnp.parse_search(b"NOTIFY * HTTP/1.1\r\n\r\n") is None
    assert len(upnp.search_matches(UDN, "ssdp:all")) == 5
    assert upnp.search_matches(UDN, "urn:schemas-upnp-org:device:MediaRenderer:1") == []


class FakeSsdp:
    def __init__(self) -> None:
        self.sent: list[bool] = []

    def announce(self, alive: bool) -> None:
        self.sent.append(alive)


def test_advertised_only_while_something_is_on_air():
    payloads = [DIRECTORY, {"stations": []}]
    s = upnp.MediaServer(udn=UDN, name="Ambient")
    advertiser = upnp.Advertiser(s, lambda: payloads[0])
    advertiser.ssdp = FakeSsdp()  # type: ignore[assignment]

    asyncio.run(advertiser.refresh())
    assert advertiser.ssdp.sent == [True] and advertiser.active()
    asyncio.run(advertiser.refresh())
    assert advertiser.ssdp.sent == [True], "no re-announce inside max-age"

    payloads.pop(0)
    asyncio.run(advertiser.refresh())
    assert advertiser.ssdp.sent == [True, False] and not advertiser.active()


def test_a_brief_directory_outage_does_not_withdraw_the_stations():
    now = [0.0]
    calls = [DIRECTORY]

    def fetch():
        if not calls:
            raise OSError("backend restarting")
        return calls.pop()

    s = upnp.MediaServer(udn=UDN, name="Ambient")
    advertiser = upnp.Advertiser(s, fetch, clock=lambda: now[0])
    asyncio.run(advertiser.refresh())
    now[0] = 30
    asyncio.run(advertiser.refresh())
    assert advertiser.active()
    now[0] = 30 + upnp.STALE_SECONDS + 1
    asyncio.run(advertiser.refresh())
    assert not advertiser.active()
