"""Plex playlist channels, against a fake Plex server and plex.tv.

Every name, host and token here is fictional; nothing real belongs in tests.
"""

from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from .conftest import AUTH, eventually

PLEX = "http://plex.invalid:32400"
OWNER_TOKEN = "owner-token-for-tests"
USER_TOKEN = "shared-user-token-for-tests"
MP3 = b"\xff\xfb\x90\x00" + b"\x00" * 60


class FakePlex:
    def __init__(self) -> None:
        self.playlists: dict[str, dict] = {
            "100": {"title": "Evening Calm", "owner": OWNER_TOKEN, "tracks": ["11", "12", "13"]},
            "200": {"title": "Jordan's Focus", "owner": USER_TOKEN, "tracks": ["21", "22"]},
        }
        self.bodies: dict[str, bytes] = {}
        # Part sizes as Plex records them on disk, when they differ from what it serves.
        self.disk_sizes: dict[str, int] = {}
        # Content-Length overrides, to simulate a transfer that ends early.
        self.declared: dict[str, int] = {}
        self.calls: list[tuple[str, str]] = []

    def track(self, key: str) -> dict:
        return {
            "type": "track",
            "ratingKey": key,
            "title": f"Song {key}",
            "grandparentTitle": "Example Artist",
            "Media": [
                {
                    "Part": [
                        {
                            "key": f"/library/parts/{key}/1/file.mp3",
                            "file": f"C:\\Music\\song {key}.mp3",
                            "size": self.disk_sizes.get(key, len(self.bodies.get(key, MP3))),
                            "container": "mp3",
                        }
                    ]
                }
            ],
        }

    def meta(self, key: str) -> dict:
        p = self.playlists[key]
        return {
            "ratingKey": key,
            "title": p["title"],
            "playlistType": "audio",
            "leafCount": len(p["tracks"]),
        }

    def __call__(self, url: str, headers: dict[str, str], timeout: float):
        token = headers.get("X-Plex-Token", "")
        self.calls.append((url, token))
        parts = urlsplit(url)
        path = parts.path

        if parts.netloc == "plex.tv":
            if path == "/api/v2/user":
                return _json({"id": 1, "title": "Owner Example"})
            if path == "/api/users":
                return _raw(
                    b'<MediaContainer><User id="22" title="Jordan Example" home="0">'
                    b'<Server machineIdentifier="machine-abc"/></User>'
                    b'<User id="33" title="Elsewhere" home="0">'
                    b'<Server machineIdentifier="other"/></User></MediaContainer>'
                )
            if path == "/api/servers/machine-abc/shared_servers":
                return _raw(
                    b'<MediaContainer><SharedServer userID="22" accessToken="'
                    + USER_TOKEN.encode()
                    + b'"/></MediaContainer>'
                )
            raise _http(url, 404)

        if path == "/":
            return _json({"MediaContainer": {"machineIdentifier": "machine-abc", "friendlyName": "Test"}})
        visible = [k for k, p in self.playlists.items() if p["owner"] == token]
        if path == "/playlists":
            return _json({"MediaContainer": {"Metadata": [self.meta(k) for k in visible]}})
        segments = path.strip("/").split("/")
        if segments[0] == "playlists" and segments[1] in visible:
            key = segments[1]
            if len(segments) == 2:
                return _json({"MediaContainer": {"Metadata": [self.meta(key)]}})
            start = int(headers.get("X-Plex-Container-Start", "0"))
            size = int(headers.get("X-Plex-Container-Size", "50"))
            keys = self.playlists[key]["tracks"]
            return _json(
                {
                    "MediaContainer": {
                        "totalSize": len(keys),
                        "Metadata": [self.track(k) for k in keys[start : start + size]],
                    }
                }
            )
        if segments[:2] == ["library", "parts"]:
            assert token == OWNER_TOKEN, "downloads must use the owner's token"
            body = self.bodies.get(segments[2], MP3)
            return _raw(body, self.declared.get(segments[2], len(body)))
        raise _http(url, 404)


class _Response(io.BytesIO):
    def __init__(self, body: bytes, length: int | None) -> None:
        super().__init__(body)
        self.headers = {} if length is None else {"Content-Length": str(length)}


def _raw(body: bytes, length: int | None = None) -> _Response:
    return _Response(body, length)


def _json(value: dict) -> _Response:
    return _raw(json.dumps(value).encode())


def _http(url: str, code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, "nope", {}, None)


@pytest.fixture
def plex(repo: Path) -> FakePlex:
    env = repo / ".env"
    env.write_text(
        env.read_text(encoding="utf-8") + f"PLEX_URL={PLEX}\nPLEX_TOKEN={OWNER_TOKEN}\n", "utf-8"
    )
    return FakePlex()


@pytest.fixture
def client(plex: FakePlex, api):
    client, state = api
    state.plex.enabled = False
    state.plex.opener = plex
    state.plex._client = None
    return client, state


def _status(client, name: str = "lofi") -> dict:
    return client.get(f"/api/channels/{name}/plex", headers=AUTH).json()


def _sync_and_wait(client, start=None) -> dict:
    if start is None:
        assert client.post("/api/channels/lofi/plex/sync", headers=AUTH).status_code == 202
    else:
        start()
    # The task is registered before the 202 is sent, so `syncing` cannot be
    # observed false before this sync has run.
    result = eventually(lambda: (body := _status(client)) and not body["syncing"] and body)
    assert result and result["status"], "sync did not finish"
    return _status(client)


def _attach(client, body: dict) -> dict:
    def start():
        response = client.put("/api/channels/lofi/plex", json=body, headers=AUTH)
        assert response.status_code == 202, response.text

    return _sync_and_wait(client, start)


def _playlist_lines(repo: Path) -> list[str]:
    return (repo / "channels" / "lofi" / "playlist.m3u").read_text().splitlines()


def test_sync_copies_in_plex_order_and_follows_reorders_and_removals(client, plex, repo):
    client, state = client
    status = _attach(client, {"playlist": "100"})
    assert status["status"]["state"] == "ok", status
    assert status["source"]["title"] == "Evening Calm"
    assert status["source"]["user"] == "Owner Example"

    tracks = state.channel("lofi", resolve_media=False).config.audio.tracks
    assert [t.rsplit("(plex ", 1)[1] for t in tracks] == ["11).mp3", "12).mp3", "13).mp3"]
    assert tracks[0] == "channels/lofi/audio/plex/Example Artist - Song 11 (plex 11).mp3"
    assert [line.rsplit("(plex ", 1)[1] for line in _playlist_lines(repo)] == [
        "11).mp3",
        "12).mp3",
        "13).mp3",
    ]

    plex.playlists["100"]["tracks"] = ["13", "11"]
    downloads = len([c for c in plex.calls if "/library/parts/" in c[0]])
    status = _sync_and_wait(client)
    assert status["status"]["state"] == "ok"
    assert status["status"]["removed"] == 1
    # Nothing re-downloaded: the files already on disk are reused.
    assert len([c for c in plex.calls if "/library/parts/" in c[0]]) == downloads
    assert [line.rsplit("(plex ", 1)[1] for line in _playlist_lines(repo)] == ["13).mp3", "11).mp3"]
    folder = repo / "channels" / "lofi" / "audio" / "plex"
    # The dropped file outlives this sync: a handler that read the config
    # before it may still write the old list back.
    assert (folder / "Example Artist - Song 12 (plex 12).mp3").exists()

    _sync_and_wait(client)
    assert sorted(p.name for p in folder.iterdir()) == [
        "Example Artist - Song 11 (plex 11).mp3",
        "Example Artist - Song 13 (plex 13).mp3",
    ]


def test_a_dropped_connection_skips_only_that_track(client, plex):
    client, state = client
    inner = plex.__call__

    def flaky(url, headers, timeout):
        if "/library/parts/12/" in url:
            raise ConnectionResetError("reset by peer")
        return inner(url, headers, timeout)

    state.plex.opener = flaky
    state.plex._client = None
    status = _attach(client, {"playlist": "100"})
    assert status["status"]["state"] == "partial", status
    assert status["status"]["tracks"] == 2


def test_shared_users_playlist_is_listed_with_their_token_and_copied_with_the_owners(client, plex):
    client, _ = client
    users = client.get("/api/plex/users", headers=AUTH)
    assert users.status_code == 200
    names = [u["name"] for u in users.json()["users"]]
    assert names == ["Owner Example", "Jordan Example"]
    assert OWNER_TOKEN not in users.text and USER_TOKEN not in users.text

    listed = client.get("/api/plex/users/22/playlists", headers=AUTH).json()
    assert [p["title"] for p in listed["playlists"]] == ["Jordan's Focus"]

    status = _attach(client, {"user_id": 22, "playlist": "200"})
    assert status["status"]["state"] == "ok", status
    assert status["source"]["user"] == "Jordan Example"
    item_calls = [token for url, token in plex.calls if "/playlists/200/items" in url]
    assert item_calls and set(item_calls) == {USER_TOKEN}
    assert OWNER_TOKEN not in json.dumps(status) and USER_TOKEN not in json.dumps(status)


def test_an_emptied_playlist_keeps_the_current_tracks(client, plex):
    client, state = client
    _attach(client, {"playlist": "100"})
    before = state.channel("lofi", resolve_media=False).config.audio.tracks

    plex.playlists["100"]["tracks"] = []
    status = _sync_and_wait(client)
    assert status["status"]["state"] == "failed"
    assert state.channel("lofi", resolve_media=False).config.audio.tracks == before


def test_a_download_that_is_not_audio_is_skipped(client, plex, repo):
    client, state = client
    plex.bodies["12"] = b"<html>login required</html>"
    status = _attach(client, {"playlist": "100"})
    assert status["status"]["state"] == "partial"
    assert status["status"]["skipped"] == 1
    tracks = state.channel("lofi", resolve_media=False).config.audio.tracks
    assert len(tracks) == 2 and not any("(plex 12)" in t for t in tracks)
    assert not any("plex 12" in p.name for p in (repo / "channels/lofi/audio/plex").iterdir())


def test_mp3s_served_without_their_id3_tag_are_complete_but_short_transfers_are_not(client, plex):
    # Measured on a real server: Plex strips the ID3v2 tag from an MP3 it
    # serves, so the body is smaller than the part size it reports.
    client, state = client
    plex.disk_sizes["11"] = len(MP3) + 4096
    plex.declared["12"] = len(MP3) + 10
    status = _attach(client, {"playlist": "100"})
    assert status["status"]["state"] == "partial", status
    tracks = state.channel("lofi", resolve_media=False).config.audio.tracks
    assert any("(plex 11)" in t for t in tracks)
    assert not any("(plex 12)" in t for t in tracks)
    assert any("incomplete download" in w for w in status["status"]["warnings"])


def test_plex_owns_the_track_list_but_order_mode_stays_editable(client):
    client, state = client
    status = _attach(client, {"playlist": "100", "shuffle": True})
    assert status["shuffle"] is True
    tracks = state.channel("lofi", resolve_media=False).config.audio.tracks

    refused = client.put(
        "/api/channels/lofi/playlist", json={"tracks": tracks[:1]}, headers=AUTH
    )
    assert refused.status_code == 409
    assert refused.json()["error"] == "plex_managed"

    in_order = client.put(
        "/api/channels/lofi/playlist", json={"tracks": tracks, "shuffle": False}, headers=AUTH
    )
    assert in_order.status_code == 200, in_order.text
    assert state.channel("lofi", resolve_media=False).config.audio.shuffle is False


def test_switching_playlist_during_a_sync_syncs_the_new_one(client, plex):
    import threading

    client, state = client
    gate = threading.Event()
    downloading = threading.Event()
    inner = plex.__call__

    def slow(url, headers, timeout):
        if "/library/parts/11/" in url:
            downloading.set()
            gate.wait(5)
        return inner(url, headers, timeout)

    state.plex.opener = slow
    state.plex._client = None
    assert client.put("/api/channels/lofi/plex", json={"playlist": "100"}, headers=AUTH).status_code == 202
    assert downloading.wait(5)
    plex.playlists["300"] = {"title": "Second", "owner": OWNER_TOKEN, "tracks": ["31"]}
    assert client.put("/api/channels/lofi/plex", json={"playlist": "300"}, headers=AUTH).status_code == 202
    gate.set()

    def applied():
        body = _status(client)
        tracks = state.channel("lofi", resolve_media=False).config.audio.tracks
        return not body["syncing"] and len(tracks) == 1 and "(plex 31)" in tracks[0]

    assert eventually(applied, timeout=10)
    assert _status(client)["status"]["state"] == "ok"


def test_plex_routes_say_when_plex_is_not_configured(api):
    client, _ = api
    assert client.get("/api/plex", headers=AUTH).json()["configured"] is False
    response = client.get("/api/plex/users", headers=AUTH)
    assert response.status_code == 409
    assert response.json()["error"] == "plex_not_configured"
