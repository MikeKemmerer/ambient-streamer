"""Plex playlists as a channel's audio source.

A Plex-sourced channel copies its playlist's tracks into
`channels/<name>/audio/plex/` and rewrites `audio.tracks` to that exact ordered
list. Plex is the source of truth: a track removed or reordered there is removed
or reordered here on the next sync. The rewrite is the same atomic playlist
replace every other selection change uses, so it lands at the next track
boundary with nothing restarted.

Copying rather than streaming keeps the 24/7 path off the network — the Plex
server can sleep and the channel keeps playing what it last synced — and keeps
the Plex token out of `playlist.m3u`, Liquidsoap's logs and the browser.

The server owner's token reaches every user's playlists: plex.tv hands the
owner each managed or shared user's server token, PIN-protected profiles
included. Those tokens are fetched when needed, held in memory briefly, and
never written anywhere.
"""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, TypeVar
from urllib.parse import urlencode, urlsplit

from .config import ConfigError, Workspace, discover_channels, load_channel
from .events import JOB_PROGRESS, EventHub
from .media import AUDIO_EXTENSIONS, MediaError, MediaKind, atomic_write_lines
from .models import ChannelConfig, PlexSource
from .uploads import sniff_audio

LOG = logging.getLogger("ambient.plex")

T = TypeVar("T")

PLEX_TV = "https://plex.tv"
FOLDER = "plex"
STATUS_FILE = "plex-sync.json"
TIMEOUT = 20.0
PAGE_SIZE = 200
TOKEN_TTL = 600.0
CHUNK = 256 * 1024
# Metadata answers are small; a runaway one is a bug or a hostile server.
MAX_METADATA_BYTES = 32 * 1024 * 1024
MB = 1024 * 1024

_CLIENT_HEADERS = {
    "X-Plex-Client-Identifier": "ambient-streamer",
    "X-Plex-Product": "ambient-streamer",
}
# `[` would make the entry a glob in audio.tracks, so the key is in parentheses.
_SYNCED = re.compile(r" \(plex ([0-9]{1,12})\)(\.[a-z0-9]{1,5})$")
_PARTIAL = re.compile(r"^\.[0-9]{1,12}\.part$")
_UNSAFE = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*\[\]]')
_PART_KEY = re.compile(r"^/library/parts/[0-9]+/[0-9]+/[^?#\s]+$")
_CONTAINER_SUFFIX = {
    "mp3": ".mp3",
    "flac": ".flac",
    "ogg": ".ogg",
    "opus": ".opus",
    "mp4": ".m4a",
    "m4a": ".m4a",
    "aac": ".aac",
    "wav": ".wav",
}


class PlexError(RuntimeError):
    """Plex could not be asked, or did not answer usefully. Never carries a token."""


class PlexNotFound(PlexError):
    """The user or playlist does not exist, or this server does not share it."""


class PlexNotConfigured(PlexError):
    """PLEX_URL or PLEX_TOKEN is unset."""


@dataclass(frozen=True)
class PlexUser:
    id: int | None
    name: str
    owner: bool = False
    home: bool = False
    managed: bool = False

    def to_api(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PlexPlaylist:
    key: str
    title: str
    tracks: int
    smart: bool
    duration_ms: int

    def to_api(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PlexTrack:
    key: str
    title: str
    artist: str
    part_key: str | None
    suffix: str | None
    size: int | None


Opener = Callable[[str, dict[str, str], float], Any]


def _urlopen(url: str, headers: dict[str, str], timeout: float):
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout)


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _suffix(part: dict[str, Any]) -> str | None:
    """The file's own extension when it is allowed, else the container's."""
    name = re.split(r"[\\/]", str(part.get("file") or ""))[-1]
    _, dot, ext = name.rpartition(".")
    if dot and f".{ext.lower()}" in AUDIO_EXTENSIONS:
        return f".{ext.lower()}"
    return _CONTAINER_SUFFIX.get(str(part.get("container") or "").lower())


def parse_track(item: dict[str, Any]) -> PlexTrack | None:
    if item.get("type") != "track" or not str(item.get("ratingKey") or "").isdigit():
        return None
    part: dict[str, Any] = {}
    media = item.get("Media") or []
    if media and (media[0].get("Part") or []):
        part = media[0]["Part"][0]
    key = str(part.get("key") or "")
    return PlexTrack(
        key=str(item["ratingKey"]),
        title=str(item.get("title") or ""),
        artist=str(item.get("originalTitle") or item.get("grandparentTitle") or ""),
        part_key=key if _PART_KEY.match(key) else None,
        suffix=_suffix(part) if part else None,
        size=_as_int(part.get("size")),
    )


def track_filename(track: PlexTrack) -> str:
    """Readable, and safe as a path, a playlist line and an explicit selection entry."""
    stem = f"{track.artist} - {track.title}" if track.artist else track.title
    stem = _UNSAFE.sub(" ", unicodedata.normalize("NFC", stem))
    stem = " ".join(stem.split()).strip(" .~") or "track"
    while len(stem.encode("utf-8")) > 150:
        stem = stem[:-1].rstrip()
    return f"{stem} (plex {track.key}){track.suffix}"


class PlexClient:
    """One Plex server, reached with its owner's token."""

    def __init__(
        self,
        url: str,
        token: str,
        *,
        opener: Opener | None = None,
        timeout: float = TIMEOUT,
        plex_tv: str = PLEX_TV,
    ) -> None:
        if not url or not token:
            raise PlexNotConfigured("Plex is not configured: set PLEX_URL and PLEX_TOKEN in .env")
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise PlexNotConfigured("PLEX_URL must be an http:// or https:// URL")
        self.url = url.rstrip("/")
        self.host = parts.hostname
        self._token = token
        self._open = opener or _urlopen
        self._timeout = timeout
        self._plex_tv = plex_tv.rstrip("/")
        self._lock = threading.Lock()
        self._user_tokens: dict[int, str] = {}
        self._user_tokens_at = 0.0
        self._server: dict[str, Any] | None = None
        self._owner: dict[str, Any] | None = None

    # ------------------------------------------------------------ transport

    def _headers(self, token: str, accept: str, extra: dict[str, str] | None = None):
        headers = {**_CLIENT_HEADERS, "X-Plex-Token": token, "Accept": accept}
        headers.update(extra or {})
        return headers

    def _read(self, url: str, token: str, accept: str, extra: dict[str, str] | None = None):
        where = urlsplit(url).hostname or "Plex"
        try:
            with self._open(url, self._headers(token, accept, extra), self._timeout) as response:
                body = response.read(MAX_METADATA_BYTES + 1)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise PlexNotFound(f"{where} has no such item (HTTP 404)") from None
            if exc.code in (401, 403):
                raise PlexError(f"{where} refused the Plex token (HTTP {exc.code})") from None
            raise PlexError(f"{where} answered HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            reason = getattr(exc, "reason", exc)
            raise PlexError(f"cannot reach {where}: {reason}") from None
        if len(body) > MAX_METADATA_BYTES:
            raise PlexError(f"{where} sent an oversized answer")
        return body

    def _json(self, path: str, token: str, extra: dict[str, str] | None = None) -> dict:
        body = self._read(f"{self.url}{path}", token, "application/json", extra)
        try:
            container = json.loads(body).get("MediaContainer")
        except (ValueError, AttributeError):
            container = None
        if not isinstance(container, dict):
            raise PlexError(f"{self.host} answered something other than a Plex MediaContainer")
        return container

    def _xml(self, path: str) -> ET.Element:
        body = self._read(f"{self._plex_tv}{path}", self._token, "application/xml")
        try:
            return ET.fromstring(body)
        except ET.ParseError:
            raise PlexError("plex.tv answered malformed XML") from None

    # --------------------------------------------------------------- server

    def server(self) -> dict[str, Any]:
        if self._server is None:
            container = self._json("/", self._token)
            if not container.get("machineIdentifier"):
                raise PlexError(f"{self.host} did not identify itself as a Plex server")
            self._server = container
        return self._server

    def owner(self) -> dict[str, Any]:
        if self._owner is None:
            body = self._read(f"{self._plex_tv}/api/v2/user", self._token, "application/json")
            try:
                owner = json.loads(body)
            except ValueError:
                raise PlexError("plex.tv answered malformed JSON") from None
            if not isinstance(owner, dict) or _as_int(owner.get("id")) is None:
                raise PlexError("plex.tv did not describe the token's account")
            self._owner = owner
        return self._owner

    def users(self) -> list[PlexUser]:
        """The owner first, then every Plex user this server is shared with."""
        machine = self.server()["machineIdentifier"]
        owner = self.owner()
        people = [
            PlexUser(
                None,
                str(owner.get("title") or owner.get("username") or "Server owner"),
                owner=True,
                home=True,
            )
        ]
        others: list[PlexUser] = []
        for user in self._xml("/api/users").iter("User"):
            uid = _as_int(user.get("id"))
            if uid is None or uid == _as_int(owner.get("id")):
                continue
            if not any(s.get("machineIdentifier") == machine for s in user.iter("Server")):
                continue
            others.append(
                PlexUser(
                    uid,
                    user.get("title") or user.get("username") or f"Plex user {uid}",
                    home=user.get("home") == "1",
                    managed=user.get("restricted") == "1",
                )
            )
        others.sort(key=lambda u: (not u.home, u.name.casefold()))
        return people + others

    def user_name(self, user_id: int | None) -> str:
        for user in self.users():
            if user.id == user_id:
                return user.name
        raise PlexNotFound(f"Plex user {user_id} does not have access to this server")

    def token_for(self, user_id: int | None) -> str:
        if user_id is None or user_id == _as_int(self.owner().get("id")):
            return self._token
        with self._lock:
            fresh = time.monotonic() - self._user_tokens_at < TOKEN_TTL
            if not fresh or user_id not in self._user_tokens:
                machine = self.server()["machineIdentifier"]
                root = self._xml(f"/api/servers/{machine}/shared_servers")
                self._user_tokens = {
                    uid: grant.get("accessToken") or ""
                    for grant in root.iter("SharedServer")
                    if (uid := _as_int(grant.get("userID"))) is not None
                }
                self._user_tokens_at = time.monotonic()
            token = self._user_tokens.get(user_id)
        if not token:
            raise PlexNotFound(f"Plex user {user_id} does not have access to this server")
        return token

    # ------------------------------------------------------------ playlists

    def playlists(self, user_id: int | None) -> list[PlexPlaylist]:
        container = self._json("/playlists?playlistType=audio", self.token_for(user_id))
        found = [self._playlist(item) for item in container.get("Metadata") or []]
        return sorted((p for p in found if p), key=lambda p: p.title.casefold())

    def playlist(self, user_id: int | None, key: str) -> PlexPlaylist:
        if not key.isdigit():
            raise PlexNotFound(f"{key!r} is not a Plex playlist key")
        container = self._json(f"/playlists/{key}", self.token_for(user_id))
        items = container.get("Metadata") or []
        playlist = self._playlist(items[0]) if items else None
        if playlist is None:
            raise PlexNotFound(f"playlist {key} is not an audio playlist this user can see")
        return playlist

    @staticmethod
    def _playlist(item: dict[str, Any]) -> PlexPlaylist | None:
        key = str(item.get("ratingKey") or "")
        if item.get("playlistType") != "audio" or not key.isdigit():
            return None
        return PlexPlaylist(
            key=key,
            title=str(item.get("title") or ""),
            tracks=_as_int(item.get("leafCount")) or 0,
            smart=str(item.get("smart")) in ("1", "True", "true"),
            duration_ms=_as_int(item.get("duration")) or 0,
        )

    def tracks(self, user_id: int | None, key: str, limit: int) -> tuple[list[PlexTrack], int]:
        """Up to `limit` tracks in playlist order, and how many the playlist holds."""
        token = self.token_for(user_id)
        tracks: list[PlexTrack] = []
        total = 0
        start = 0
        while len(tracks) < limit:
            size = min(PAGE_SIZE, limit - len(tracks))
            container = self._json(
                f"/playlists/{key}/items",
                token,
                {"X-Plex-Container-Start": str(start), "X-Plex-Container-Size": str(size)},
            )
            items = container.get("Metadata") or []
            total = _as_int(container.get("totalSize")) or _as_int(container.get("leafCount")) or 0
            for item in items:
                track = parse_track(item)
                if track is not None:
                    tracks.append(track)
            start += len(items)
            if not items or start >= total:
                break
        return tracks[:limit], max(total, len(tracks))

    def download(self, track: PlexTrack, dest: Path, cancel: threading.Event | None = None) -> int:
        """Stream one track's original file with the owner's token.

        Returns the byte count. Raises when the transfer ends short of the
        response's own Content-Length. Plex's recorded part size is only a
        ceiling: Plex strips the ID3v2 tag from MP3s it serves, so a complete
        MP3 is legitimately smaller than the file on the server's disk.
        """
        if track.part_key is None:
            raise PlexError("the track has no downloadable file")
        url = f"{self.url}{track.part_key}?{urlencode({'download': '1'})}"
        ceiling = (track.size or 2048 * MB) + MB
        written = 0
        try:
            with self._open(url, self._headers(self._token, "*/*"), self._timeout) as response:
                expected = _as_int(getattr(response, "headers", {}).get("Content-Length"))
                with dest.open("wb") as out:
                    while True:
                        if cancel is not None and cancel.is_set():
                            raise PlexError("sync cancelled")
                        chunk = response.read(CHUNK)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > ceiling:
                            raise PlexError("the download is larger than Plex said it would be")
                        out.write(chunk)
        except urllib.error.HTTPError as exc:
            raise PlexError(f"{self.host} answered HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            # A reset or truncated transfer costs this track, not the whole sync.
            raise PlexError(f"cannot reach {self.host}: {getattr(exc, 'reason', exc)}") from None
        if expected is not None and written != expected:
            raise PlexError(f"incomplete download ({written} of {expected} bytes)")
        if written == 0:
            raise PlexError("Plex sent an empty file")
        return written


def resolve_source(client: PlexClient, user_id: int | None, key: str) -> PlexSource:
    """Validate that this user can see this audio playlist, and name both."""
    playlist = client.playlist(user_id, key)
    return PlexSource(
        user_id=user_id, user=client.user_name(user_id), playlist=key, title=playlist.title
    )


# --------------------------------------------------------------------------
# Sync
# --------------------------------------------------------------------------


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass
class SyncReport:
    state: str = "running"  # running | ok | partial | failed
    started_at: str = field(default_factory=utc_now)
    finished_at: str = ""
    finished_epoch: float = 0.0
    playlist: str = ""
    title: str = ""
    user: str = ""
    tracks: int = 0
    total: int = 0
    downloaded: int = 0
    removed: int = 0
    skipped: int = 0
    warnings: list[str] = field(default_factory=list)
    error: str = ""

    def finish(self, state: str, error: str = "") -> "SyncReport":
        self.state = state
        self.error = error
        self.finished_at = utc_now()
        self.finished_epoch = time.time()
        return self


def _synced_files(folder: Path) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for path in folder.iterdir():
        match = _SYNCED.search(path.name)
        if match and path.is_file() and not path.is_symlink():
            found.setdefault(match.group(1), path)
    return found


def _same_source(a: PlexSource | None, b: PlexSource | None) -> bool:
    return a is not None and b is not None and (a.user_id, a.playlist) == (b.user_id, b.playlist)


def _fetch(client: PlexClient, track: PlexTrack, target: Path, cancel) -> None:
    partial = target.parent / f".{track.key}.part"
    try:
        client.download(track, partial, cancel)
        with partial.open("rb") as handle:
            head = handle.read(12)
        if not sniff_audio(head, track.suffix or ""):
            raise PlexError("the file Plex sent is not the audio its name claims")
        os.chmod(partial, 0o644)
        os.replace(partial, target)
    finally:
        if partial.exists():
            partial.unlink()


def _apply(
    workspace: Workspace, name: str, source: PlexSource, entries: list[str], report
) -> list[str]:
    """Write the new track list; returns the one it replaced. Must not await."""
    from .api.deps import save_channel_config, write_list

    current = load_channel(workspace, name, resolve_media=False)
    if not _same_source(current.config.plex, source):
        raise PlexError("the channel's Plex playlist changed during the sync; not applied")
    previous = list(current.config.audio.tracks)
    data = current.config.model_dump(mode="json")
    changed = data["audio"]["tracks"] != entries or (
        data["plex"]["title"],
        data["plex"]["user"],
    ) != (report.title, report.user)
    data["audio"]["tracks"] = entries
    data["plex"]["title"] = report.title
    data["plex"]["user"] = report.user
    if changed:
        save_channel_config(current.directory, ChannelConfig.model_validate(data))
    if changed or not current.playlist_path.is_file():
        write_list(load_channel(workspace, name), MediaKind.AUDIO)
    return previous


def _prune(workspace: Workspace, name: str, folder: Path, base: str) -> None:
    """Delete synced files the channel's current track list no longer names.

    Runs at the start of the NEXT sync rather than right after an apply: a
    handler that read the config before the apply and saves it after would
    restore the old list, and its files must still exist when it does.
    """
    referenced = set(load_channel(workspace, name, resolve_media=False).config.audio.tracks)
    for path in folder.iterdir():
        if (
            _SYNCED.search(path.name)
            and path.is_file()
            and f"{base}/audio/{FOLDER}/{path.name}" not in referenced
        ):
            path.unlink(missing_ok=True)


def _direct(fn: Callable[..., T], *args: Any) -> T:
    return fn(*args)


def sync_channel(
    workspace: Workspace,
    name: str,
    client: PlexClient,
    *,
    cancel: threading.Event | None = None,
    progress: Callable[[int, int], None] | None = None,
    on_loop: Callable[..., Any] = _direct,
) -> SyncReport:
    """Make the channel's synced tracks and `audio.tracks` match its Plex playlist.

    Never leaves the channel with no audio: an empty or unreadable playlist
    fails the sync and keeps the current selection. Files that left the
    playlist are deleted one sync later, once nothing can still name them.
    `on_loop` runs the config read-modify-write steps where API handlers run
    theirs, so neither can interleave with the other mid-write.
    """
    report = SyncReport()
    channel = load_channel(workspace, name, resolve_media=False)
    source = channel.config.plex
    if source is None:
        raise PlexError(f"channel {name!r} does not follow a Plex playlist")
    report.playlist = source.playlist
    try:
        base = channel.directory.relative_to(workspace.root).as_posix()
    except ValueError:
        raise PlexError("the channel directory must sit inside the repository root") from None

    settings = workspace.ambient.plex
    report.title = client.playlist(source.user_id, source.playlist).title
    try:
        report.user = client.user_name(source.user_id)
    except PlexError:
        # Display only; plex.tv being down must not stop an owner's playlist syncing.
        report.user = source.user
    tracks, report.total = client.tracks(source.user_id, source.playlist, settings.max_tracks)
    if report.total > settings.max_tracks:
        report.warnings.append(
            f"the playlist holds {report.total} tracks; only the first "
            f"{settings.max_tracks} are synced (plex.max_tracks)"
        )

    folder = channel.directory / MediaKind.AUDIO.folder / FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    for stale in folder.iterdir():
        if _PARTIAL.match(stale.name):
            stale.unlink(missing_ok=True)
    on_loop(_prune, workspace, name, folder, base)
    have = _synced_files(folder)
    min_free = workspace.ambient.uploads.min_free_mb * MB

    keep: list[str] = []
    seen: set[str] = set()
    disk_full = False
    for index, track in enumerate(tracks):
        if cancel is not None and cancel.is_set():
            raise PlexError("sync cancelled")
        if track.key in seen:
            continue
        seen.add(track.key)
        label = f"{track.artist} - {track.title}" if track.artist else track.title
        if track.part_key is None or track.suffix is None:
            report.skipped += 1
            report.warnings.append(f"{label!r}: not a file this channel can play")
            continue
        existing = have.get(track.key)
        if existing is not None and existing.suffix == track.suffix:
            keep.append(existing.name)
            continue
        if disk_full or shutil.disk_usage(folder).free - (track.size or 0) < min_free:
            if not disk_full:
                report.warnings.append(
                    "stopped copying: less than uploads.min_free_mb would remain free"
                )
            disk_full = True
            report.skipped += 1
            continue
        target = folder / track_filename(track)
        try:
            _fetch(client, track, target, cancel)
        except PlexError as exc:
            if cancel is not None and cancel.is_set():
                raise
            report.skipped += 1
            report.warnings.append(f"{label!r}: {exc}")
            continue
        report.downloaded += 1
        keep.append(target.name)
        if progress is not None:
            progress(index + 1, len(tracks))

    if not keep:
        raise PlexError(
            f"{report.title!r} has no tracks that could be copied; keeping the current selection"
        )

    entries = [f"{base}/audio/{FOLDER}/{n}" for n in keep]
    previous = on_loop(_apply, workspace, name, source, entries, report)
    report.tracks = len(keep)
    prefix = f"{base}/audio/{FOLDER}/"
    report.removed = len({p for p in previous if p.startswith(prefix)} - set(entries))
    return report.finish("partial" if report.skipped else "ok")


def read_status(directory: Path) -> dict[str, Any] | None:
    try:
        value = json.loads((directory / STATUS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def write_status(directory: Path, report: SyncReport) -> None:
    atomic_write_lines(directory / STATUS_FILE, [json.dumps(asdict(report), sort_keys=True)])


# --------------------------------------------------------------------------
# Background coordinator
# --------------------------------------------------------------------------


@dataclass
class PlexSync:
    """Runs syncs off the event loop, one at a time per channel, and on a timer."""

    workspace: Callable[[], Workspace]
    events: EventHub
    opener: Opener | None = None
    tick_seconds: float = 60.0
    enabled: bool = True
    _client: tuple[str, PlexClient] | None = field(default=None, repr=False)
    _tasks: dict[str, asyncio.Task] = field(default_factory=dict, repr=False)
    _again: set[str] = field(default_factory=set, repr=False)
    _cancel: threading.Event = field(default_factory=threading.Event, repr=False)
    _task: asyncio.Task | None = field(default=None, repr=False)
    _stopping: asyncio.Event | None = field(default=None, repr=False)

    def client(self) -> PlexClient:
        env = self.workspace().env
        url, token = env.plex_url.strip(), env.plex_token.get_secret_value().strip()
        cache_key = hashlib.sha256(f"{url}\n{token}".encode()).hexdigest()
        if self._client is None or self._client[0] != cache_key:
            self._client = (cache_key, PlexClient(url, token, opener=self.opener))
        return self._client[1]

    def syncing(self, name: str) -> bool:
        task = self._tasks.get(name)
        return task is not None and not task.done()

    def request(self, name: str) -> bool:
        """Start a sync now. False when one is running; it then runs again after."""
        if self.syncing(name):
            # The source may have just changed; the running sync will not apply it.
            self._again.add(name)
            return False
        self._tasks[name] = asyncio.create_task(self._run_one(name), name=f"plex-sync-{name}")
        return True

    async def _run_one(self, name: str) -> SyncReport:
        while True:
            self._again.discard(name)
            report = await self.sync(name)
            if name not in self._again:
                return report

    async def _publish(self, name: str, **data: Any) -> None:
        await self.events.publish(JOB_PROGRESS, {"job": f"plex:{name}", **data}, channel=name)

    async def sync(self, name: str) -> SyncReport:
        loop = asyncio.get_running_loop()
        workspace = self.workspace()
        await self._publish(name, status="running", done=0, total=0)

        def progress(done: int, total: int) -> None:
            asyncio.run_coroutine_threadsafe(
                self._publish(name, status="running", done=done, total=total), loop
            )

        def on_loop(fn: Callable[..., T], *args: Any) -> T:
            async def call() -> T:
                return fn(*args)

            return asyncio.run_coroutine_threadsafe(call(), loop).result(timeout=60)

        try:
            client = self.client()
            report = await asyncio.to_thread(
                sync_channel,
                workspace,
                name,
                client,
                cancel=self._cancel,
                progress=progress,
                on_loop=on_loop,
            )
        except Exception as exc:  # always end in a written, published status
            report = SyncReport().finish("failed", str(exc) or type(exc).__name__)
            previous = self._directory_status(workspace, name)
            if previous:
                report.playlist = previous.get("playlist", "")
                report.title = previous.get("title", "")
                report.user = previous.get("user", "")
                report.tracks = previous.get("tracks", 0)
            if isinstance(exc, (PlexError, ConfigError, MediaError, OSError)):
                LOG.warning("channel %s: Plex sync failed: %s", name, exc)
            else:
                LOG.exception("channel %s: Plex sync failed unexpectedly", name)
        directory = self._directory(workspace, name)
        if directory is not None:
            write_status(directory, report)
        await self._publish(
            name,
            status=report.state,
            tracks=report.tracks,
            downloaded=report.downloaded,
            removed=report.removed,
            skipped=report.skipped,
            detail=report.error or "; ".join(report.warnings[:3]),
        )
        return report

    @staticmethod
    def _directory(workspace: Workspace, name: str) -> Path | None:
        try:
            return load_channel(workspace, name, resolve_media=False).directory
        except (ConfigError, MediaError):
            return None

    def _directory_status(self, workspace: Workspace, name: str) -> dict[str, Any] | None:
        directory = self._directory(workspace, name)
        return read_status(directory) if directory is not None else None

    def due(self, workspace: Workspace) -> Iterable[str]:
        interval = workspace.ambient.plex.sync_minutes * 60
        try:
            names = discover_channels(workspace)
        except ConfigError:
            return []
        due: list[str] = []
        for name in names:
            try:
                channel = load_channel(workspace, name, resolve_media=False)
            except (ConfigError, MediaError):
                continue
            if channel.config.plex is None or self.syncing(name):
                continue
            status = read_status(channel.directory) or {}
            if time.time() - float(status.get("finished_epoch") or 0) >= interval:
                due.append(name)
        return due

    async def tick(self) -> None:
        # One at a time: a dozen channels hitting one home server at once is a stall.
        for name in self.due(self.workspace()):
            if self._stopping is not None and self._stopping.is_set():
                return
            if self.request(name):
                await asyncio.shield(self._tasks[name])

    async def run(self) -> None:
        self._stopping = asyncio.Event()
        while not self._stopping.is_set():
            if self.enabled:
                try:
                    await self.tick()
                except Exception:  # pragma: no cover - defensive
                    LOG.exception("Plex sync tick failed")
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=self.tick_seconds)
            except asyncio.TimeoutError:
                continue

    def start(self) -> asyncio.Task:
        self._task = asyncio.create_task(self.run(), name="ambient-plex-sync")
        return self._task

    async def stop(self) -> None:
        self._cancel.set()
        if self._stopping is not None:
            self._stopping.set()
        tasks = [t for t in (self._task, *self._tasks.values()) if t is not None]
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None
