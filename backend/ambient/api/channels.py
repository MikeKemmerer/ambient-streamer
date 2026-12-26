"""Channel lifecycle and the health dashboard.

Anything that changes what is on air answers `202` and emits SSE; it never
blocks on the media pipeline.
"""

from __future__ import annotations

import asyncio
import itertools
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request, Response
from pydantic import Field

from .. import liqctl
from .. import plugins as plugin_registry
from ..config import (
    ResolvedChannel,
    channel_directory,
    ignored_channel_names,
    parse_env_file,
)
from ..events import CHANNEL_STATUS, CHANNEL_TRACK
from ..main import ApiError, AppState
from ..models import (
    CHANNEL_NAME_RE,
    MEMORY_LIMIT,
    MOUNT,
    ChannelConfig,
    ChannelState,
    DeliveryTarget,
    Encoder,
    Health,
    Resolution,
    StrictModel,
    Visualization,
)
from ..supervisor import ChannelBusy
from ..watchdog import Verdict, parse_progress
from .deps import (
    Authed,
    VisualMutation,
    parse_now_json,
    publish_visualization_event,
    queue_visualizer_action,
    recompile,
    run_action,
    save_channel_config,
)
from .directory import MP3_MOUNT
from .plex import PlexSourceBody, refuse_managed_tracks, resolve_body

router = APIRouter(prefix="/api/channels", tags=["channels"])

DEFAULT_PLUGIN = "showfreqs-bars"


class CreateChannel(StrictModel):
    name: str
    genre: str = ""
    resolution: Resolution | None = None
    fps: int | None = None
    encoder: Encoder | None = None
    mount: str | None = None
    fallback_mount: str | None = None
    cpu_limit: float | None = None
    memory_limit: str | None = None
    rtmp_url: str = "rtmp://a.rtmp.youtube.com/live2"
    # Write-only. It is never echoed back and never logged.
    stream_key: str = ""
    # Where the channel delivers. Anything without `youtube` needs no key.
    targets: list[DeliveryTarget] = Field(
        default_factory=lambda: [DeliveryTarget.YOUTUBE], min_length=1
    )
    visualization: Visualization | None = None
    # Follow a Plex playlist: its tracks are copied in and kept in step.
    plex: PlexSourceBody | None = None


class PatchChannel(StrictModel):
    """Only the live-editable surface. `.env` settings need a new container."""

    genre: str | None = None
    audio: dict[str, Any] | None = None
    images: dict[str, Any] | None = None
    visualization: dict[str, Any] | None = None
    color: dict[str, Any] | None = None
    preset: str | None = None
    bumpers: dict[str, Any] | None = None
    schedule: dict[str, Any] | None = None


class ResolutionBody(StrictModel):
    resolution: Resolution


class DeliveryBody(StrictModel):
    """`.env` settings that only take effect in a new container.

    Every field is optional; only what is sent is changed. An empty string means
    "inherit the global default", which is what an empty `.env` value already
    means, and is distinct from omitting the field.
    """

    stream_key: str | None = None
    rtmp_url: str | None = None
    encoder: Encoder | None = None
    fps: int | None = Field(None, ge=1, le=60)
    # The whole set, replaced at once. At least one target: a channel that
    # delivers nowhere is a mistake, not a configuration.
    targets: list[DeliveryTarget] | None = Field(None, min_length=1)
    local_height: int | None = Field(None, ge=144, le=2160)
    local_fps: int | None = Field(None, ge=1, le=60)
    clear_encoder: bool = False
    clear_fps: bool = False
    clear_local: bool = False


# --------------------------------------------------------------------------
# Status assembly
# --------------------------------------------------------------------------


def _pick(source: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if source.get(key) not in (None, ""):
            return source[key]
    return None


async def _relay_state(state: AppState, name: str, *, youtube: bool = True) -> tuple[str, str]:
    preview = await state.relay_path(f"{name}/preview")
    hls = "ok" if (preview or {}).get("ready") else "down"
    if not youtube:
        # There is no program path to ask about. "disconnected" would read as a
        # fault when it is the configuration.
        return "local-only", hls
    program = await state.relay_path(name)
    if program is None:
        return "unknown", "unknown"
    rtmp = "connected" if program.get("ready") else "disconnected"
    return rtmp, hls


def _relay_state_from(
    paths: dict[str, Any] | None, name: str, *, youtube: bool = True
) -> tuple[str, str]:
    """Same reading, from a path list fetched once for the whole channel list."""
    if paths is None:
        return "unknown", "unknown"
    preview = paths.get(f"{name}/preview")
    hls = "ok" if (preview or {}).get("ready") else "down"
    if not youtube:
        return "local-only", hls
    program = paths.get(name)
    rtmp = "connected" if (program or {}).get("ready") else "disconnected"
    return rtmp, hls


def _uptime(started_at: str | None) -> float:
    """Seconds since Docker's StartedAt, which carries nanoseconds and a Z."""
    if not started_at:
        return 0.0
    try:
        stamp = started_at.replace("Z", "+00:00")
        head, dot, tail = stamp.partition(".")
        if dot:
            digits = "".join(itertools.takewhile(str.isdigit, tail))
            stamp = f"{head}.{digits[:6]}{tail[len(digits):]}"
        started = datetime.fromisoformat(stamp)
    except ValueError:
        return 0.0
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return round(max(0.0, (datetime.now(timezone.utc) - started).total_seconds()), 1)


async def channel_status(
    state: AppState,
    channel: ResolvedChannel,
    *,
    detail: bool = True,
    relay: dict[str, Any] | None = None,
) -> dict[str, Any]:
    name = channel.name
    containers = await state.supervisor.containers(name)
    visualizer = await state.supervisor.visualizer_status(name)
    verdict: Verdict | None = state.watchdog.latest.get(name)
    composer = channel.needs_composer
    uptime = 0.0

    if not composer:
        # MP3-only: Liquidsoap is the whole channel, and nothing writes progress.
        sample = None
        on_air = containers.liquidsoap.running
        health = Health.HEALTHY if on_air else Health.DISCONNECTED
        run_state = containers.state
        uptime = _uptime(containers.liquidsoap.started_at) if on_air else 0.0
    elif containers.composer.running:
        sample = verdict.sample if verdict else None
        if sample is None:
            sample = parse_progress(await state.supervisor.read_run_file(name, "progress"))
        health = verdict.health if verdict else Health.HEALTHY
        run_state = verdict.state if verdict else ChannelState.RUNNING
    else:
        sample = None
        health = Health.DISCONNECTED
        run_state = containers.state

    readiness = (
        await state.supervisor.visualizer_readiness(name)
        if composer and containers.composer.running and channel.visualization_enabled
        else None
    )

    # Summaries carry it too: the UIs merge summaries over what they know, so
    # leaving it out blanked every channel card's track on each refresh.
    if composer and containers.composer.running:
        now = parse_now_json(await state.supervisor.read_run_file(name, "now.json"))
    elif not composer and containers.liquidsoap.running:
        try:
            now = await asyncio.to_thread(
                liqctl.now_playing, liqctl.liquidsoap_host(name), name
            )
        except liqctl.LiquidsoapError:
            now = {}
    else:
        now = {}

    body: dict[str, Any] = {
        "name": name,
        "state": run_state.value,
        "uptime_seconds": round(sample.out_time_seconds, 1) if sample else uptime,
        "current_track": _pick(now, "current_track", "track"),
        "next_track": _pick(now, "next_track"),
        "current_slide": _pick(now, "current_slide", "slide"),
        # From config: the isolated child changes without rewriting now.json.
        "visualization": channel.config.visualization.active,
        # The selected plugin is reported either way, so this is the only field
        # that answers "is anything actually being drawn".
        "visualization_enabled": channel.visualization_enabled,
        # False means turning the visualization on replaces the compositor.
        "visualization_layer": (
            await state.supervisor.has_visualization_layer(name)
            if composer and containers.composer.running
            else channel.visualization_enabled
        ),
        "visualizer_state": (
            visualizer.status
            if visualizer.exists
            else ("absent" if channel.visualization_enabled and composer else "disabled")
        ),
        "visualizer_ready": bool(
            readiness
            and readiness.ready
            and not readiness.fallback
            and visualizer.running
        ),
        "visualizer_fallback": readiness.fallback if readiness else True,
        "encoder": _pick(now, "encoder") or channel.encoder.value,
        "encoder_requested": channel.encoder.value,
        "fps": sample.fps if sample else 0.0,
        "speed": sample.speed if sample else 0.0,
        "bitrate_kbps": round(sample.bitrate_kbps) if sample else 0,
        "cpu_cores": state.channel_cores(name),
        "liquidsoap_buffer": "ok" if containers.liquidsoap.running else "down",
        # An internal channel has no YouTube leg at all, so "rtmp: disconnected"
        # would read as a fault rather than as the configuration.
        "delivery": [t.value for t in channel.delivery],
        "youtube": channel.publish_youtube,
        # False for MP3-only: no compositor, so no preview, visuals or color.
        "composer": composer,
        "local": f"{channel.local_width}x{channel.local_height}@{channel.local_fps}",
        # Never a bare default: claiming "disconnected" for a channel nobody
        # asked the relay about reads as the YouTube leg being down.
        "rtmp": "unknown",
        "hls": "unknown",
        "health": health.value,
    }
    if not composer:
        # Nothing publishes to the relay, so there is nothing to ask it about.
        body["rtmp"], body["hls"] = "local-only", "none"
        if detail:
            body["warnings"] = channel.warnings
            body["fault"] = verdict.fault if verdict else None
            body["fault_detail"] = verdict.detail if verdict else ""
    elif detail:
        body["rtmp"], body["hls"] = await _relay_state(
            state, name, youtube=channel.publish_youtube
        )
        body["warnings"] = channel.warnings
        body["fault"] = verdict.fault if verdict else None
        body["fault_detail"] = verdict.detail if verdict else ""
    elif relay is not None:
        body["rtmp"], body["hls"] = _relay_state_from(
            relay, name, youtube=channel.publish_youtube
        )
    return body


# --------------------------------------------------------------------------
# Endpoints
# --------------------------------------------------------------------------


@router.get("")
async def list_channels(state: AppState = Authed) -> dict[str, Any]:
    summaries: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    # One relay call for the whole list, so an unselected channel reports the
    # same relay state as a selected one.
    relay = await state.relay_paths()
    for name in state.names():
        try:
            channel = state.channel(name)
        except ApiError as exc:
            errors.append({"channel": name, "detail": str(exc.detail)})
            continue
        summaries.append(await channel_status(state, channel, detail=False, relay=relay))
    return {
        "channels": summaries,
        "errors": errors,
        "ignored": ignored_channel_names(state.workspace),
    }


@router.get("/{name}")
async def get_channel(name: str, request: Request, state: AppState = Authed) -> dict[str, Any]:
    channel = state.channel(name)
    body = await channel_status(state, channel)
    body["config"] = channel.config.model_dump(mode="json")
    body["resolution"] = channel.resolution.value
    body["projected_cores"] = round(channel.projected_cores, 3)
    # What was asked for, not what is measured: a stopped channel reports 0 fps.
    body["fps_requested"] = channel.fps
    body["rtmp_url"] = channel.env.rtmp_url
    # Raw, so the form can tell "inherit the default" from a value that happens
    # to equal it; the resolved pair is already in `local`.
    body["local_height_requested"] = channel.env.local_height or 0
    body["local_fps_requested"] = channel.env.local_fps or 0
    # Presence only. The key is a credential and is never echoed back.
    body["has_stream_key"] = bool(channel.env.stream_key.get_secret_value())
    body["hls_url"] = _direct_hls_url(state, name, request)
    body["feeds"] = _feeds(state, channel, request)
    return body


def _direct_hls_url(state: AppState, name: str, request: Request) -> str | None:
    """The relay's own HLS URL, for players that cannot send a bearer token.

    None when the relay port is not published: an external player has no route
    to the compose network, and offering a URL that cannot resolve is worse
    than offering none.
    """
    return _feed_url(state, name, "preview", request)


def _feed_url(state: AppState, name: str, rendition: str, request: Request) -> str | None:
    port = state.workspace.env.hls_publish
    if not port:
        return None
    # The operator's own hostname, not the relay's: it is reachable by definition,
    # because it is what they used to load this page.
    host = request.url.hostname or "127.0.0.1"
    return f"http://{host}:{port}/{name}/{rendition}/index.m3u8"


def _feeds(state: AppState, channel, request: Request) -> list[dict[str, Any]]:
    """Every HLS rendition this channel actually publishes, with its address.

    Only the ones being published: a URL for a feed that was never started is a
    support call, not a convenience.
    """
    feeds: list[dict[str, Any]] = []
    if channel.needs_composer:
        feeds.append(
            {
                "rendition": "preview",
                "label": "operator preview",
                "detail": "640x360@15",
                "url": _feed_url(state, channel.name, "preview", request),
            }
        )
    if channel.publish_video:
        feeds.append(
            {
                "rendition": "video",
                "label": "internal video",
                "detail": f"{channel.local_width}x{channel.local_height}@{channel.local_fps}",
                "url": _feed_url(state, channel.name, "video", request),
            }
        )
    if channel.publish_audio:
        feeds.append(
            {
                "rendition": "audio",
                "label": "internal audio only",
                "detail": "aac 44.1 kHz",
                "url": _feed_url(state, channel.name, "audio", request),
            }
        )
    # Liquidsoap's own Icecast mount, through the directory front door: on air
    # whenever Liquidsoap is, whatever else the channel delivers.
    mount = channel.env.mount.lstrip("/")
    if MP3_MOUNT.fullmatch(mount):
        port = state.workspace.env.hls_publish
        host = request.url.hostname or "127.0.0.1"
        feeds.append(
            {
                "rendition": "mp3",
                "label": "MP3 stream",
                "detail": "mp3 256 kbps 44.1 kHz",
                "url": f"http://{host}:{port}/listen/{mount}.mp3" if port else None,
            }
        )
    return feeds


@router.post("", status_code=201)
async def create_channel(body: CreateChannel, state: AppState = Authed) -> dict[str, Any]:
    name = body.name
    if not CHANNEL_NAME_RE.match(name):
        raise ApiError(400, "invalid_channel_name", f"{name!r} must match {CHANNEL_NAME_RE.pattern}")
    directory = channel_directory(state.workspace, name)
    if directory.exists():
        raise ApiError(409, "channel_exists", f"channels/{name} already exists")
    existing = state.names()
    if len(existing) >= state.workspace.ambient.limits.max_channels:
        raise ApiError(
            409,
            "channel_limit_reached",
            f"limits.max_channels is {state.workspace.ambient.limits.max_channels}",
        )

    mount = body.mount or f"/{name}"
    fallback = body.fallback_mount or f"/{name}-fallback"
    for label, value in (("mount", mount), ("fallback_mount", fallback)):
        if not re.fullmatch(MOUNT, value):
            raise ApiError(400, "invalid_mount", f"{label} {value!r} is not a valid Icecast mount")
    if mount == fallback:
        raise ApiError(400, "invalid_mount", "mount and fallback_mount must differ")
    if body.memory_limit and not re.fullmatch(MEMORY_LIMIT, body.memory_limit):
        raise ApiError(400, "invalid_memory_limit", f"{body.memory_limit!r} is not a size")

    taken = {m for n in existing for m in _mounts(state, n)}
    if mount in taken or fallback in taken:
        raise ApiError(409, "mount_in_use", "another channel already uses that Icecast mount")

    visualization = body.visualization or Visualization(
        active=_default_plugin(state), hot_set=[_default_plugin(state)]
    )
    # Resolved before anything is written, so an unreachable Plex or a wrong
    # playlist leaves no half-made channel behind.
    source = await resolve_body(state, body.plex) if body.plex is not None else None
    config = ChannelConfig(name=name, genre=body.genre, visualization=visualization, plex=source)
    if body.plex is not None and body.plex.shuffle is not None:
        config.audio.shuffle = body.plex.shuffle

    for sub in ("audio", "images", "bumpers", "soundboard", "profiles"):
        (directory / sub).mkdir(parents=True, exist_ok=True)
    save_channel_config(directory, config)
    _write_channel_env(directory, body, mount, fallback)

    await state.events.publish(CHANNEL_STATUS, {"state": ChannelState.STOPPED.value}, channel=name)
    if source is not None:
        state.plex.request(name)
        upnext = "wait for the Plex sync to finish, then POST /api/channels/%s/start" % name
    else:
        upnext = "add audio to channels/%s/audio, then POST /api/channels/%s/start" % (name, name)
    return {
        "name": name,
        "directory": str(directory),
        "state": ChannelState.STOPPED.value,
        "plex": source.model_dump(mode="json") if source else None,
        "next": upnext,
    }


@router.patch("/{name}")
async def patch_channel(
    name: str, body: PatchChannel, response: Response, state: AppState = VisualMutation
) -> dict[str, Any]:
    channel = state.channel(name, resolve_media=False)
    running = False
    if body.visualization is not None:
        running = (await state.supervisor.containers(name)).composer.running
        runtime_fields = sorted({"opacity", "visible"} & set(body.visualization))
        if running and runtime_fields:
            fields = ", ".join(runtime_fields)
            raise ApiError(
                409,
                "visualization_runtime_endpoint",
                f"use the visualization {fields} endpoint while {name} is running",
            )
    if body.visualization is not None and "active" in body.visualization:
        active = body.visualization["active"]
        registry = plugin_registry.load_registry(state.workspace.plugins_dir)
        if active != channel.config.visualization.active and active not in registry:
            raise ApiError(
                404,
                "unknown_plugin",
                f"{active!r} is not installed; GET /api/plugins lists what is",
            )
    data = channel.config.model_dump(mode="json")
    if body.audio is not None and "tracks" in body.audio:
        refuse_managed_tracks(channel.config, body.audio["tracks"])
    changed: list[str] = []
    for key, value in body.model_dump(exclude_none=True).items():
        if isinstance(value, dict) and isinstance(data.get(key), dict):
            data[key].update(value)
        else:
            data[key] = value
        changed.append(key)
    if not changed:
        raise ApiError(400, "empty_patch", "no live-editable field was supplied")

    config = ChannelConfig.model_validate(data)
    if config.name != name:
        raise ApiError(400, "immutable_field", "a channel cannot be renamed")
    replaces_composer = (
        running
        and config.visualization.enabled
        and not channel.config.visualization.enabled
        and not await state.supervisor.has_visualization_layer(name)
    )
    save_channel_config(channel.directory, config)
    try:
        recompile(
            state,
            name,
            # A new compositor bakes the accent afresh, so there is none to keep.
            preserve_visualizer_accent=(
                running and body.visualization is not None and not replaces_composer
            ),
        )
    except ApiError:
        save_channel_config(channel.directory, channel.config)
        raise
    reloaded = state.channel(name)
    visualizer_action: str | None = None
    generation: int | None = None
    if body.visualization is not None:
        before = channel.config.visualization
        after = config.visualization
        active_parameters_changed = (
            before.parameters.get(after.active) != after.parameters.get(after.active)
        )
        if before.enabled != after.enabled:
            visualizer_action = "start" if after.enabled else "stop"
        elif after.enabled and (
            before.active != after.active or active_parameters_changed
        ):
            visualizer_action = "recreate"

        if visualizer_action is not None and running:
            if replaces_composer:
                state.supervisor.approve_composer_replacement(name)
            generation = queue_visualizer_action(
                state,
                name,
                visualizer_action,
                event_data={"active": after.active, "enabled": after.enabled},
            )
            response.status_code = 202
        else:
            visualizer_action = None
            await publish_visualization_event(
                state,
                name,
                event_state="saved",
                applied=True,
                active=after.active,
                enabled=after.enabled,
            )
    await state.events.publish(
        CHANNEL_STATUS,
        {
            "state": (ChannelState.RUNNING if running else ChannelState.STOPPED).value,
            "changed": changed,
        },
        channel=name,
    )
    return {
        "name": name,
        "changed": changed,
        "warnings": reloaded.warnings,
        "visualizer_action": visualizer_action,
        "generation": generation,
        "composer_restarted": replaces_composer,
    }


@router.delete("/{name}")
async def delete_channel(name: str, state: AppState = Authed) -> dict[str, Any]:
    state.channel(name, resolve_media=False)
    try:
        directory = await state.supervisor.delete(name)
    except ChannelBusy as exc:
        raise ApiError(409, "channel_running", str(exc)) from exc
    state.watchdog.forget(name)
    state.scheduler.forget(name)
    return {"name": name, "deleted": str(directory)}


@router.post("/{name}/start", status_code=202)
async def start_channel(name: str, state: AppState = Authed) -> dict[str, Any]:
    channel = state.channel(name)
    recompile(state, name)
    _guard_capacity(state, channel)
    asyncio.create_task(run_action(state, name, state.supervisor.start(name), "start"))
    return {"accepted": True, "channel": name, "action": "start"}


@router.post("/{name}/stop", status_code=202)
async def stop_channel(name: str, state: AppState = Authed) -> dict[str, Any]:
    state.channel(name, resolve_media=False)
    asyncio.create_task(run_action(state, name, state.supervisor.stop(name), "stop"))
    return {"accepted": True, "channel": name, "action": "stop"}


@router.post("/{name}/skip", status_code=202)
async def skip_track(name: str, state: AppState = Authed) -> dict[str, Any]:
    """Move to the next track.

    Costs the video nothing. Liquidsoap owns audio in its own process and the
    compositor is a consumer of a live Icecast mount, so it never learns a track
    changed — there is no restart and no gap.
    """
    channel = state.channel(name, resolve_media=False)
    if not (await state.supervisor.containers(name)).liquidsoap.running:
        raise ApiError(
            409, "channel_not_running", f"{name} has no Liquidsoap to skip on"
        )

    host = liqctl.liquidsoap_host(channel.name)
    try:
        reply = await asyncio.to_thread(liqctl.send, host, liqctl.SKIP)
    except liqctl.LiquidsoapError as exc:
        raise ApiError(502, "liquidsoap_unreachable", str(exc)) from exc

    await state.events.publish(CHANNEL_TRACK, {"skipped": True}, channel=name)
    return {"accepted": True, "channel": name, "action": "skip", "detail": reply}


class PlayBody(StrictModel):
    track: str


@router.post("/{name}/play", status_code=202)
async def play_track(name: str, body: PlayBody, state: AppState = Authed) -> dict[str, Any]:
    """Put one specific track on air.

    `playlist` has no "play this one" verb — its telnet commands move an
    internal cursor and leave the audio where it was, measured on a live
    channel — so the track goes onto a request queue that sits in front of the
    playlist. Like a skip, this costs the video nothing.

    `track` must be a container path this channel already resolved. Anything
    else is refused: `queue.push` would happily resolve an arbitrary path or
    URL on the Liquidsoap container.
    """
    channel = state.channel(name)
    if not (await state.supervisor.containers(name)).liquidsoap.running:
        raise ApiError(409, "channel_not_running", f"{name} has no Liquidsoap to play on")

    host = liqctl.liquidsoap_host(channel.name)
    try:
        reply = await asyncio.to_thread(
            liqctl.push, host, body.track, allowed=channel.audio.container_paths
        )
    except liqctl.LiquidsoapError as exc:
        if "is not a track on this channel" in str(exc):
            raise ApiError(404, "unknown_track", str(exc)) from exc
        raise ApiError(502, "liquidsoap_unreachable", str(exc)) from exc

    await state.events.publish(CHANNEL_TRACK, {"requested": body.track}, channel=name)
    return {
        "accepted": True,
        "channel": name,
        "action": "play",
        "track": body.track,
        "detail": reply,
    }


@router.post("/{name}/restart", status_code=202)
async def restart_channel(name: str, state: AppState = Authed) -> dict[str, Any]:
    channel = state.channel(name)
    recompile(state, name)
    asyncio.create_task(run_action(state, name, state.supervisor.restart(name), "restart"))
    # An MP3-only channel has no composer to hand over; Liquidsoap is recreated.
    mode = "make-before-break" if channel.needs_composer else "recreate"
    return {"accepted": True, "channel": name, "action": "restart", "mode": mode}


@router.put("/{name}/resolution", status_code=202)
async def set_resolution(    name: str, body: ResolutionBody, state: AppState = Authed
) -> dict[str, Any]:
    """Not a live change. The filtergraph is fixed at launch, so the channel restarts."""
    channel = state.channel(name, resolve_media=False)
    previous = channel.resolution
    if body.resolution is previous:
        return {
            "accepted": False,
            "channel": name,
            "resolution": previous.value,
            "restarted": False,
            "detail": f"{name} is already {previous.value}",
        }

    restore = _raw_resolution(channel.directory)
    _write_env_values(channel.directory, {"CHANNEL_RESOLUTION": body.resolution.value})
    try:
        updated = state.channel(name)
        _guard_capacity(state, updated)
    except ApiError:
        # A refused change must not survive in .env.
        _write_env_values(channel.directory, {"CHANNEL_RESOLUTION": restore})
        raise
    recompile(state, name)

    running = (await state.supervisor.containers(name)).composer.running
    if running:
        asyncio.create_task(
            run_action(state, name, state.supervisor.restart(name), "resolution")
        )
    await state.events.publish(
        CHANNEL_STATUS,
        {"state": ChannelState.STARTING.value if running else ChannelState.STOPPED.value,
         "changed": ["resolution"]},
        channel=name,
    )
    return {
        "accepted": True,
        "channel": name,
        "resolution": body.resolution.value,
        "previous": previous.value,
        "projected_cores": round(updated.projected_cores, 3),
        "restarted": running,
        "mode": "make-before-break" if running else "applied-on-next-start",
        "detail": (
            "the filtergraph is fixed at launch, so the compositor is being replaced; "
            "measured ~1.4s of RTMP gap and a new YouTube ingest session"
            if running
            else "the channel is stopped; the new resolution applies on the next start"
        ),
    }


# A stream key is pasted from YouTube Studio; keep it to what that can produce.
_STREAM_KEY = re.compile(r"^[A-Za-z0-9_-]{0,64}$")
_RTMP_URL = re.compile(r"^rtmps?://[A-Za-z0-9.-]+(?::\d{1,5})?(?:/[A-Za-z0-9._~/-]*)?$")


@router.put("/{name}/delivery")
async def set_delivery(
    name: str, body: DeliveryBody, request: Request, state: AppState = Authed
) -> dict[str, Any]:
    """Change the ingest settings that only a new container can pick up.

    Refused while the channel is running rather than restarting it: these are
    the settings that decide where the stream goes, and swapping them under a
    live broadcast would move it mid-flight.
    """
    channel = state.channel(name, resolve_media=False)
    containers = await state.supervisor.containers(name)
    # An MP3-only channel is live whenever its Liquidsoap is.
    if containers.composer.running or (
        not containers.composer_required and containers.liquidsoap.running
    ):
        raise ApiError(
            409,
            "channel_running",
            f"stop {name} before changing where it publishes",
        )

    values: dict[str, str] = {}
    changed: list[str] = []

    if body.stream_key is not None:
        key = body.stream_key.strip()
        if not _STREAM_KEY.match(key):
            raise ApiError(400, "invalid_stream_key", "a stream key is letters, digits, - and _")
        values["YOUTUBE_STREAM_KEY"] = key
        changed.append("stream_key")

    if body.rtmp_url is not None:
        url = body.rtmp_url.strip()
        # This is handed to the publisher as an argument; anything but a plain
        # rtmp(s) URL is refused rather than escaped.
        if not _RTMP_URL.match(url):
            raise ApiError(400, "invalid_rtmp_url", f"{url!r} is not an rtmp:// or rtmps:// URL")
        values["YOUTUBE_RTMP_URL"] = url
        changed.append("rtmp_url")

    if body.clear_encoder:
        values["CHANNEL_ENCODER"] = ""
        changed.append("encoder")
    elif body.encoder is not None:
        values["CHANNEL_ENCODER"] = body.encoder.value
        changed.append("encoder")

    if body.clear_fps:
        values["CHANNEL_FPS"] = ""
        changed.append("fps")
    elif body.fps is not None:
        values["CHANNEL_FPS"] = str(body.fps)
        changed.append("fps")

    if body.targets is not None:
        # Deduplicated in enum order so the file reads the same however the UI
        # sent it, and the old boolean is cleared so it cannot contradict this.
        chosen = [t for t in DeliveryTarget if t in set(body.targets)]
        values["CHANNEL_DELIVERY"] = ",".join(t.value for t in chosen)
        values["CHANNEL_PUBLISH_YOUTUBE"] = ""
        changed.append("delivery")

    # Cleared together: both default from the channel's own resolution, and a
    # half-cleared rendition would leave a stale fps on a feed that just
    # changed size.
    if body.clear_local:
        values["CHANNEL_LOCAL_HEIGHT"] = ""
        values["CHANNEL_LOCAL_FPS"] = ""
        changed.append("local")
    else:
        if body.local_height is not None:
            values["CHANNEL_LOCAL_HEIGHT"] = str(body.local_height)
            changed.append("local_height")
        if body.local_fps is not None:
            values["CHANNEL_LOCAL_FPS"] = str(body.local_fps)
            changed.append("local_fps")

    if not values:
        return {"accepted": False, "channel": name, "changed": [], "detail": "nothing to change"}

    before = parse_env_file(channel.directory / ".env")
    restore = {key: before.get(key, "") for key in values}
    _write_env_values(channel.directory, values)
    try:
        updated = state.channel(name)
    except ApiError:
        # A rejected combination must not survive in .env.
        _write_env_values(channel.directory, restore)
        raise
    recompile(state, name)

    await state.events.publish(
        CHANNEL_STATUS,
        {"state": ChannelState.STOPPED.value, "changed": changed},
        channel=name,
    )
    return {
        "accepted": True,
        "channel": name,
        "changed": changed,
        # Never the key itself, only whether one is present.
        "has_stream_key": bool(updated.env.stream_key.get_secret_value()),
        "rtmp_url": updated.env.rtmp_url,
        "encoder": updated.encoder.value,
        "fps": updated.fps,
        "delivery": [t.value for t in updated.delivery],
        "youtube": updated.publish_youtube,
        "local": f"{updated.local_width}x{updated.local_height}@{updated.local_fps}",
        # Raw, so a form can tell an inherited default from an explicit value.
        "local_height_requested": updated.env.local_height or 0,
        "local_fps_requested": updated.env.local_fps or 0,
        "feeds": _feeds(state, updated, request),
        "detail": "applies on the next start",
    }


@router.get("/{name}/preview")
async def preview_url(name: str, state: AppState = Authed) -> dict[str, Any]:
    """Where the operator's player should point.

    Relative, and proxied by this process: the relay publishes no host port, and
    its internal address resolves nowhere in a browser.
    """
    state.channel(name, resolve_media=False)
    return {"channel": name, "hls": f"/{name}/preview/index.m3u8"}


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _default_plugin(state: AppState) -> str:
    registry = plugin_registry.load_registry(state.workspace.plugins_dir)
    if DEFAULT_PLUGIN in registry:
        return DEFAULT_PLUGIN
    return next(iter(registry), DEFAULT_PLUGIN)


def _mounts(state: AppState, name: str) -> list[str]:
    try:
        channel = state.channel(name, resolve_media=False)
    except ApiError:
        return []
    return [channel.env.mount, channel.env.fallback_mount]


def _guard_capacity(state: AppState, channel: ResolvedChannel) -> None:
    cores = float(os.cpu_count() or 1)
    reserved = state.workspace.ambient.limits.reserved_cores
    running = sum(
        value
        for key, value in state.cpu.items()
        if not key.startswith(f"{channel.name}-")
    )
    if channel.projected_cores and running + channel.projected_cores > cores - reserved:
        raise ApiError(
            409,
            "insufficient_capacity",
            f"{channel.name} projects {channel.projected_cores:.2f} cores on top of "
            f"{running:.2f} in use; {cores:.0f} cores minus {reserved:.2f} reserved",
        )


def _write_channel_env(directory: Path, body: CreateChannel, mount: str, fallback: str) -> Path:
    """0600, and the key is never logged or echoed back."""
    lines = [
        "# Generated by the control plane. Contains a credential — treat it like a password.",
        f"YOUTUBE_STREAM_KEY={body.stream_key}",
        f"YOUTUBE_RTMP_URL={body.rtmp_url}",
        f"CHANNEL_RESOLUTION={body.resolution.value if body.resolution else ''}",
        f"CHANNEL_FPS={body.fps or ''}",
        f"CHANNEL_ENCODER={body.encoder.value if body.encoder else ''}",
        f"CHANNEL_CPU_LIMIT={body.cpu_limit or ''}",
        f"CHANNEL_MEMORY_LIMIT={body.memory_limit or ''}",
        f"CHANNEL_MOUNT={mount}",
        f"CHANNEL_FALLBACK_MOUNT={fallback}",
        f"CHANNEL_DELIVERY={','.join(t.value for t in body.targets)}",
        "CHANNEL_LOCAL_HEIGHT=",
        "CHANNEL_LOCAL_FPS=",
    ]
    path = directory / ".env"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(lines) + "\n")
    return path


def _raw_resolution(directory: Path) -> str:
    """The literal `.env` value, which may be empty and inherit the default."""
    return parse_env_file(Path(directory) / ".env").get("CHANNEL_RESOLUTION", "")


def _write_env_values(directory: Path, values: dict[str, str]) -> Path:
    """Rewrite named keys in place, preserving everything else including the key.

    Read-modify-write rather than a full regeneration: this file holds the
    stream key, which the control plane must not be able to lose.
    """
    path = Path(directory) / ".env"
    existing = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    remaining = dict(values)
    out: list[str] = []
    for raw in existing:
        key = raw.split("=", 1)[0].strip().removeprefix("export ").strip()
        if key in remaining:
            out.append(f"{key}={remaining.pop(key)}")
        else:
            out.append(raw)
    out.extend(f"{key}={value}" for key, value in remaining.items())
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(out) + "\n")
    return path
