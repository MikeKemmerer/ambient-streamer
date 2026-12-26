"""Plex playlists as channel sources: browse users and playlists, attach, sync.

Every Plex call blocks on the network, so it runs in a thread. Nothing here
returns a token: user ids and names go to the browser, tokens never leave the
backend process.
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable, TypeVar

from fastapi import APIRouter
from pydantic import Field

from ..main import ApiError, AppState
from ..models import ChannelConfig, PlexSource, StrictModel
from ..plex import (
    PlexClient,
    PlexError,
    PlexNotConfigured,
    PlexNotFound,
    read_status,
    resolve_source,
)
from .deps import Authed, save_channel_config

router = APIRouter(prefix="/api", tags=["plex"])

T = TypeVar("T")

OWNER = "owner"


class PlexSourceBody(StrictModel):
    # Omitted or null is the server owner; anyone else by their Plex account id.
    user_id: int | None = Field(None, ge=1)
    playlist: str = Field(..., pattern=r"^[0-9]{1,12}$")
    # Playlist order or shuffled; omitted keeps whatever the channel has.
    shuffle: bool | None = None


def plex_client(state: AppState) -> PlexClient:
    try:
        return state.plex.client()
    except PlexNotConfigured as exc:
        raise ApiError(409, "plex_not_configured", str(exc)) from exc


async def plex_call(fn: Callable[..., T], *args: Any) -> T:
    try:
        return await asyncio.to_thread(fn, *args)
    except PlexNotConfigured as exc:
        raise ApiError(409, "plex_not_configured", str(exc)) from exc
    except PlexNotFound as exc:
        raise ApiError(404, "plex_not_found", str(exc)) from exc
    except PlexError as exc:
        raise ApiError(502, "plex_unreachable", str(exc)) from exc


async def resolve_body(state: AppState, body: PlexSourceBody) -> PlexSource:
    return await plex_call(resolve_source, plex_client(state), body.user_id, body.playlist)


def refuse_managed_tracks(config: ChannelConfig, tracks: list[str] | None) -> None:
    """Plex owns a following channel's track list; a hand edit would be undone."""
    if config.plex is not None and tracks is not None and tracks != config.audio.tracks:
        raise ApiError(
            409,
            "plex_managed",
            f"this channel's tracks follow the Plex playlist {config.plex.title!r}; "
            "edit the playlist in Plex, or detach it to edit tracks here",
        )


def _user_id(value: str) -> int | None:
    if value == OWNER:
        return None
    if value.isdigit() and int(value) > 0:
        return int(value)
    raise ApiError(400, "invalid_plex_user", f"user must be {OWNER!r} or a Plex user id")


def _plex_status(state: AppState, name: str) -> dict[str, Any]:
    channel = state.channel(name, resolve_media=False)
    source = channel.config.plex
    return {
        "channel": name,
        "source": source.model_dump(mode="json") if source else None,
        "shuffle": channel.config.audio.shuffle,
        "syncing": state.plex.syncing(name),
        "status": read_status(channel.directory) if source else None,
    }


@router.get("/plex")
async def plex_server(state: AppState = Authed) -> dict[str, Any]:
    settings = state.workspace.ambient.plex
    body: dict[str, Any] = {
        "configured": False,
        "sync_minutes": settings.sync_minutes,
        "max_tracks": settings.max_tracks,
    }
    try:
        client = state.plex.client()
    except PlexNotConfigured as exc:
        return {**body, "detail": str(exc)}
    body["configured"] = True
    try:
        server = await asyncio.to_thread(client.server)
    except PlexError as exc:
        return {**body, "reachable": False, "detail": str(exc)}
    return {
        **body,
        "reachable": True,
        "server": server.get("friendlyName") or "",
        "version": server.get("version") or "",
    }


@router.get("/plex/users")
async def plex_users(state: AppState = Authed) -> dict[str, Any]:
    users = await plex_call(plex_client(state).users)
    return {"users": [user.to_api() for user in users]}


@router.get("/plex/users/{user}/playlists")
async def plex_playlists(user: str, state: AppState = Authed) -> dict[str, Any]:
    user_id = _user_id(user)
    playlists = await plex_call(plex_client(state).playlists, user_id)
    return {"user_id": user_id, "playlists": [p.to_api() for p in playlists]}


@router.get("/channels/{name}/plex")
async def channel_plex(name: str, state: AppState = Authed) -> dict[str, Any]:
    return _plex_status(state, name)


@router.put("/channels/{name}/plex", status_code=202)
async def attach_plex(name: str, body: PlexSourceBody, state: AppState = Authed) -> dict[str, Any]:
    """Follow a Plex playlist. Its tracks replace `audio.tracks` on the first sync."""
    channel = state.channel(name, resolve_media=False)
    source = await resolve_body(state, body)
    data = channel.config.model_dump(mode="json")
    data["plex"] = source.model_dump(mode="json")
    if body.shuffle is not None:
        data["audio"]["shuffle"] = body.shuffle
    save_channel_config(channel.directory, ChannelConfig.model_validate(data))
    state.plex.request(name)
    return {"accepted": True, "action": "plex_sync", **_plex_status(state, name)}


@router.delete("/channels/{name}/plex")
async def detach_plex(name: str, state: AppState = Authed) -> dict[str, Any]:
    """Stop following Plex. The synced files and track list stay as they are."""
    channel = state.channel(name, resolve_media=False)
    if channel.config.plex is None:
        raise ApiError(409, "not_plex_channel", f"{name} does not follow a Plex playlist")
    data = channel.config.model_dump(mode="json")
    data["plex"] = None
    save_channel_config(channel.directory, ChannelConfig.model_validate(data))
    return {"channel": name, "detached": True, "tracks": len(channel.config.audio.tracks)}


@router.post("/channels/{name}/plex/sync", status_code=202)
async def sync_plex(name: str, state: AppState = Authed) -> dict[str, Any]:
    channel = state.channel(name, resolve_media=False)
    if channel.config.plex is None:
        raise ApiError(409, "not_plex_channel", f"{name} does not follow a Plex playlist")
    plex_client(state)
    started = state.plex.request(name)
    return {"accepted": True, "action": "plex_sync", "started": started, **_plex_status(state, name)}
