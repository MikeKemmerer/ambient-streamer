"""REST + SSE surface: auth, the endpoint table, and the error shape."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import pytest
import yaml

from ambient.main import StartupRefused, check_exposure, compare_token
from ambient.colorprofile import ColorProfile, profile_path, write_profile
from ambient.presets import color_targets
from ambient.supervisor import compose_context
from tests.conftest import AUTH, RUNNING_STATE, TOKEN, eventually

NOW_JSON = "lofi-composer:/run/ambient/lofi/now.json"


def install_plugins(repo: Path) -> None:
    shutil.copytree(Path("plugins"), repo / "plugins", dirs_exist_ok=True)

# --------------------------------------------------------------------------
# Authentication
# --------------------------------------------------------------------------


def test_health_is_the_only_unauthenticated_endpoint(api) -> None:
    client, state = api
    (state.root / "VERSION").write_text("9.8.7\n", encoding="utf-8")
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["version"] == "9.8.7"
    # It reports nothing an anonymous caller should not see.
    assert "token" not in response.text and TOKEN not in response.text


@pytest.mark.parametrize(
    "path",
    [
        "/api/channels",
        "/api/channels/lofi",
        "/api/system",
        "/api/capacity",
        "/api/plugins",
        "/api/presets",
        "/api/metrics",
        "/api/media/audio",
        "/api/media/images",
        "/api/media/soundboard",
        "/api/channels/lofi/playlist",
        "/api/channels/lofi/images",
        "/api/channels/lofi/soundboard",
        "/api/channels/lofi/bumpers",
        "/api/logs?channel=lofi",
        "/api/events",
    ],
)
def test_every_other_endpoint_rejects_a_missing_token(api, path: str) -> None:
    client, _state = api
    response = client.get(path)
    assert response.status_code == 401
    assert response.json() == {
        "error": "unauthorized",
        "detail": "a valid bearer token is required",
    }


@pytest.mark.parametrize(
    "header",
    [
        {"Authorization": "Bearer wrong"},
        {"Authorization": f"Basic {TOKEN}"},
        {"Authorization": TOKEN},
        {"Authorization": "Bearer "},
        {"Authorization": ""},
    ],
)
def test_a_bad_token_is_rejected(api, header: dict) -> None:
    client, _state = api
    assert client.get("/api/channels", headers=header).status_code == 401


def test_mutating_endpoints_reject_a_missing_token(api) -> None:
    client, _state = api
    assert client.post("/api/channels/lofi/start").status_code == 401
    assert client.post("/api/channels/lofi/stop").status_code == 401
    assert client.post("/api/channels/lofi/restart").status_code == 401
    assert client.delete("/api/channels/lofi").status_code == 401
    assert client.put("/api/channels/lofi/playlist", json={"tracks": []}).status_code == 401


def test_the_token_comparison_rejects_an_unset_token() -> None:
    assert compare_token("", "") is False
    assert compare_token("anything", "") is False
    assert compare_token(TOKEN, TOKEN) is True


def test_the_app_refuses_to_start_open_on_a_non_loopback_address() -> None:
    with pytest.raises(StartupRefused, match="root-equivalent"):
        check_exposure("0.0.0.0", "")
    check_exposure("127.0.0.1", "")  # loopback without a token is allowed
    check_exposure("0.0.0.0", TOKEN)


# --------------------------------------------------------------------------
# Channels
# --------------------------------------------------------------------------


def test_list_channels(api) -> None:
    client, _state = api
    body = client.get("/api/channels", headers=AUTH).json()
    assert [c["name"] for c in body["channels"]] == ["lofi"]
    assert body["channels"][0]["state"] == "stopped"


def test_get_channel_returns_the_dashboard_fields(api) -> None:
    client, state = api
    state.supervisor.runner.states["lofi-composer"] = RUNNING_STATE
    state.supervisor.runner.files["lofi-composer:/run/ambient/lofi/progress"] = (
        "out_time_us=84210000000\nspeed=1.000x\nfps=30.0\nbitrate=3000.0kbits/s\nprogress=continue\n"
    )
    state.supervisor.runner.files["lofi-composer:/run/ambient/lofi/now.json"] = json.dumps(
        {"current_track": "rain-loop.mp3", "next_track": "lofi-only.mp3", "current_slide": "forest.jpg"}
    )

    body = client.get("/api/channels/lofi", headers=AUTH).json()
    for field in (
        "name", "state", "uptime_seconds", "current_track", "next_track", "current_slide",
        "visualization", "encoder", "encoder_requested", "fps", "speed", "bitrate_kbps",
        "cpu_cores", "liquidsoap_buffer", "rtmp", "hls", "health",
    ):
        assert field in body, field
    assert body["current_track"] == "rain-loop.mp3"
    assert body["speed"] == 1.0
    assert body["encoder_requested"] == "libx264"
    assert body["state"] in {"running", "starting"}


def test_the_channel_list_reports_what_is_playing(api) -> None:
    # The UIs merge each summary over what they already know; a null here blanked
    # every card's track on each refresh.
    client, state = api
    state.supervisor.runner.states["lofi-composer"] = RUNNING_STATE
    state.supervisor.runner.files["lofi-composer:/run/ambient/lofi/now.json"] = json.dumps(
        {"current_track": "rain-loop.mp3", "next_track": "lofi-only.mp3"}
    )

    channels = client.get("/api/channels", headers=AUTH).json()["channels"]
    lofi = next(c for c in channels if c["name"] == "lofi")
    assert (lofi["current_track"], lofi["next_track"]) == ("rain-loop.mp3", "lofi-only.mp3")


def test_an_unknown_channel_is_a_404(api) -> None:
    client, _state = api
    response = client.get("/api/channels/nope", headers=AUTH)
    assert response.status_code == 404
    assert response.json()["error"] == "unknown_channel"


def test_a_hostile_channel_name_is_rejected(api) -> None:
    client, state = api
    # A traversal never reaches a handler: the router normalizes it away.
    traversal = client.get("/api/channels/..%2F..%2Fetc", headers=AUTH)
    assert traversal.status_code == 404
    assert traversal.json()["error"] == "not_found"

    # One that does reach the handler is caught by the name pattern.
    for name in ("UPPER", "has%20space", "-leading"):
        response = client.get(f"/api/channels/{name}", headers=AUTH)
        assert response.status_code == 400, name
        assert response.json()["error"] == "invalid_channel_name"

    assert not any("etc" in " ".join(call) for call in state.supervisor.runner.calls)


def test_start_returns_202_and_passes_both_env_files(api, repo: Path) -> None:
    client, state = api
    response = client.post("/api/channels/lofi/start", headers=AUTH)
    assert response.status_code == 202
    assert response.json()["accepted"] is True

    compose = eventually(
        lambda: [c for c in state.supervisor.runner.compose_calls() if "up" in c]
    )
    assert compose, "no `docker compose up` was issued"
    env_files = [compose[0][i + 1] for i, t in enumerate(compose[0]) if t == "--env-file"]
    assert env_files == [str(repo / ".env"), str(repo / "channels" / "lofi" / ".env")]


def test_stop_and_restart_return_202(api) -> None:
    client, state = api
    assert client.post("/api/channels/lofi/stop", headers=AUTH).status_code == 202
    assert eventually(
        lambda: [c for c in state.supervisor.runner.compose_calls() if "down" in c]
    )
    restart = client.post("/api/channels/lofi/restart", headers=AUTH)
    assert restart.status_code == 202
    assert restart.json()["mode"] == "make-before-break"


def test_delete_refuses_while_containers_exist(api) -> None:
    client, state = api
    state.supervisor.runner.states["lofi-composer"] = RUNNING_STATE
    response = client.delete("/api/channels/lofi", headers=AUTH)
    assert response.status_code == 409
    assert response.json()["error"] == "channel_running"


def test_delete_removes_a_stopped_channel(api, repo: Path) -> None:
    client, _state = api
    response = client.delete("/api/channels/lofi", headers=AUTH)
    assert response.status_code == 200
    assert not (repo / "channels" / "lofi").exists()


def test_create_a_channel(api, repo: Path) -> None:
    client, _state = api
    response = client.post(
        "/api/channels",
        headers=AUTH,
        json={"name": "rain", "genre": "rain", "stream_key": "aaaa-bbbb-cccc-dddd-eeee"},
    )
    assert response.status_code == 201, response.text
    assert "aaaa-bbbb" not in response.text  # the key is never echoed back

    directory = repo / "channels" / "rain"
    assert (directory / "config.yaml").is_file()
    env = directory / ".env"
    assert env.is_file()
    assert oct(env.stat().st_mode)[-3:] == "600"
    assert "CHANNEL_MOUNT=/rain" in env.read_text(encoding="utf-8")


def test_creating_a_duplicate_channel_is_a_409(api) -> None:
    client, _state = api
    response = client.post("/api/channels", headers=AUTH, json={"name": "lofi"})
    assert response.status_code == 409
    assert response.json()["error"] == "channel_exists"


def test_creating_a_channel_with_a_hostile_name_is_a_400(api) -> None:
    client, _state = api
    response = client.post("/api/channels", headers=AUTH, json={"name": "../../etc"})
    assert response.status_code == 400
    assert response.json()["error"] in {"invalid_channel_name", "invalid_request"}


def test_patch_updates_only_live_editable_fields(api, repo: Path) -> None:
    client, _state = api
    ok = client.patch("/api/channels/lofi", headers=AUTH, json={"genre": "sleep"})
    assert ok.status_code == 200
    config = yaml.safe_load((repo / "channels" / "lofi" / "config.yaml").read_text("utf-8"))
    assert config["genre"] == "sleep"

    # Resolution lives in .env because changing it needs a new filtergraph.
    rejected = client.patch("/api/channels/lofi", headers=AUTH, json={"resolution": "1080p"})
    assert rejected.status_code == 400


# --------------------------------------------------------------------------
# Media
# --------------------------------------------------------------------------


def test_media_listings(api) -> None:
    client, _state = api
    audio = client.get("/api/media/audio", headers=AUTH).json()
    assert "common" in audio and "lofi" in audio["channels"]
    assert audio["channels"]["lofi"][0]["name"] == "01 - a track.m4a"

    images = client.get("/api/media/images", headers=AUTH).json()
    assert "profile" in images["channels"]["lofi"][0]


def test_put_playlist_replaces_the_whole_ordered_list(api, repo: Path) -> None:
    client, _state = api
    response = client.put(
        "/api/channels/lofi/playlist",
        headers=AUTH,
        json={"tracks": ["channels/lofi/audio/01 - a track.m4a"], "shuffle": True},
    )
    assert response.status_code == 200
    playlist = (repo / "channels" / "lofi" / "playlist.m3u").read_text(encoding="utf-8")
    assert playlist.strip() == "/media/channel/audio/01 - a track.m4a"


@pytest.mark.parametrize(
    "entry",
    [
        "../../../etc/passwd",
        "/etc/passwd",
        "~/secrets.mp3",
        "channels/lofi/../../.env",
    ],
)
def test_a_path_outside_the_two_trees_is_rejected(api, entry: str) -> None:
    client, _state = api
    response = client.put("/api/channels/lofi/playlist", headers=AUTH, json={"tracks": [entry]})
    assert response.status_code == 400
    assert response.json()["error"] in {"invalid_media_path", "invalid_config"}


def test_put_images_rewrites_the_generated_list(api, repo: Path) -> None:
    client, _state = api
    response = client.put(
        "/api/channels/lofi/images",
        headers=AUTH,
        json={"slides": ["channels/lofi/images/*"], "order": "sequential"},
    )
    assert response.status_code == 200
    assert (repo / "channels" / "lofi" / "images.list").read_text(
        encoding="utf-8"
    ).strip() == "/media/channel/images/slide.jpeg"


# --------------------------------------------------------------------------
# Plugins, presets and color
# --------------------------------------------------------------------------


def test_plugins_and_presets_are_listed(api) -> None:
    client, _state = api
    assert "plugins" in client.get("/api/plugins", headers=AUTH).json()
    presets = client.get("/api/presets", headers=AUTH).json()["presets"]
    assert [p["name"] for p in presets] == ["calm-ocean"]


def test_stopped_channel_switches_to_any_installed_plugin(api, repo: Path, docker) -> None:
    client, _state = api
    install_plugins(repo)
    response = client.put(
        "/api/channels/lofi/visualization", headers=AUTH, json={"active": "showwaves-classic"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["staged"] is False
    assert body["restarted"] is False
    assert body["visualizer_recreated"] is False
    assert body["active"] == "showwaves-classic"
    assert body["hot_set"] == ["showfreqs-bars"]
    config = yaml.safe_load((repo / "channels" / "lofi" / "config.yaml").read_text("utf-8"))
    assert config["visualization"]["active"] == "showwaves-classic"
    assert config["visualization"]["hot_set"] == ["showfreqs-bars"]
    assert not docker.compose_calls()


def test_allow_restart_false_is_accepted_and_ignored(api, repo: Path) -> None:
    client, _state = api
    install_plugins(repo)
    response = client.put(
        "/api/channels/lofi/visualization?allow_restart=false",
        headers=AUTH,
        json={"active": "showwaves-classic"},
    )
    assert response.status_code == 200
    assert response.json()["active"] == "showwaves-classic"
    assert response.json()["restarted"] is False


def test_selecting_the_current_plugin_is_a_noop(api) -> None:
    client, _state = api
    response = client.put(
        "/api/channels/lofi/visualization", headers=AUTH, json={"active": "showfreqs-bars"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["active"] == "showfreqs-bars"
    assert body["staged"] is False
    assert body["accepted"] is False
    assert body["mode"] == "applied-on-next-start"


def test_a_running_switch_recreates_only_the_visualizer(api, repo: Path, docker) -> None:
    client, state = api
    install_plugins(repo)
    path = repo / "channels" / "lofi" / "config.yaml"
    config = yaml.safe_load(path.read_text("utf-8"))
    config["visualization"]["hot_set"] = ["showfreqs-bars", "showwaves-classic"]
    path.write_text(yaml.safe_dump(config), "utf-8")
    state.supervisor.runner.states["lofi-composer"] = RUNNING_STATE
    state.supervisor.runner.files[NOW_JSON] = json.dumps(
        {
            "current_track": "rain-loop.mp3",
            "current_slide": "forest.jpg",
            "active_plugin": "showfreqs-bars",
            "visualization": "showfreqs-bars",
        }
    )

    switched = client.put(
        "/api/channels/lofi/visualization", headers=AUTH, json={"active": "showwaves-classic"}
    )
    assert switched.status_code == 202
    assert switched.json()["mode"] == "visualizer-recreate"
    assert switched.json()["restarted"] is False
    call = eventually(
        lambda: docker.calls_matching("--force-recreate", "lofi-visualizer")
    )[-1]
    assert call[-1] == "lofi-visualizer"
    assert not docker.calls_matching("--force-recreate", "lofi-composer")

    body = client.get("/api/channels/lofi", headers=AUTH).json()
    assert body["visualization"] == "showwaves-classic"
    # The composer still owns these.
    assert body["current_track"] == "rain-loop.mp3"
    assert body["current_slide"] == "forest.jpg"


def test_applying_a_preset_returns_202(api, repo: Path) -> None:
    client, _state = api
    response = client.post("/api/channels/lofi/preset", headers=AUTH, json={"preset": "calm-ocean"})
    assert response.status_code == 202
    assert response.json()["preset"] == "calm-ocean"
    config = yaml.safe_load((repo / "channels" / "lofi" / "config.yaml").read_text("utf-8"))
    assert config["preset"] == "calm-ocean"
    assert config["images"]["hold_seconds"] == 30.0


def test_preset_color_and_visualization_keep_the_running_base_accent(
    api, repo: Path, docker
) -> None:
    client, state = api
    install_plugins(repo)
    preset = (repo / "presets" / "calm-ocean.yaml").read_text(encoding="utf-8")
    (repo / "presets" / "orange-waves.yaml").write_text(
        preset.replace("name: calm-ocean", "name: orange-waves")
        .replace("active: showfreqs-bars", "active: showwaves-classic")
        .replace("#4FC3F7", "#FF8800"),
        encoding="utf-8",
    )
    run_dir = state.workspace.run_dir / "lofi"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "viz-accent").write_text("#4FC3F7\n", encoding="utf-8")
    docker.states["lofi-composer"] = RUNNING_STATE

    response = client.post(
        "/api/channels/lofi/preset",
        headers=AUTH,
        json={"preset": "orange-waves"},
    )

    assert response.status_code == 202
    config = yaml.safe_load(
        (repo / "channels" / "lofi" / "config.yaml").read_text(encoding="utf-8")
    )
    compose = yaml.safe_load(
        (repo / "channels" / "lofi" / "docker-compose.yml").read_text(encoding="utf-8")
    )
    assert config["visualization"]["active"] == "showwaves-classic"
    assert config["color"]["manual"]["accent"] == "#FF8800"
    assert compose["services"]["lofi-visualizer"]["environment"]["ACCENT"] == "#4FC3F7"


def test_an_unknown_preset_is_a_400(api) -> None:
    client, _state = api
    response = client.post("/api/channels/lofi/preset", headers=AUTH, json={"preset": "nope"})
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_preset"


def test_a_preset_name_cannot_traverse(api) -> None:
    client, _state = api
    response = client.post(
        "/api/channels/lofi/preset", headers=AUTH, json={"preset": "../../../etc/passwd"}
    )
    assert response.status_code == 400


def test_setting_color_persists_and_emits_validated_commands(api, repo: Path) -> None:
    client, state = api
    response = client.put(
        "/api/channels/lofi/color",
        headers=AUTH,
        json={"mode": "manual", "manual": {"accent": "#4FC3F7", "tint": "#0B2A3A"}},
    )
    assert response.status_code == 200
    for message in response.json()["commands"]:
        assert len(message.split()) == 3
    config = yaml.safe_load((repo / "channels" / "lofi" / "config.yaml").read_text("utf-8"))
    assert config["color"]["manual"]["accent"] == "#4FC3F7"

    # A restart must come back up on the same color, not neutral.
    context = compose_context(state.workspace, state.channel("lofi", resolve_media=False))
    targets = color_targets("#4FC3F7", "#0B2A3A")
    assert context["color_mode"] == "manual"
    assert float(context["color_init_hue"]) == 0.0
    assert float(context["color_init_saturation"]) == targets.saturation
    assert float(context["color_init_brightness"]) == targets.brightness


def test_a_second_manual_color_fades_from_the_first(api, monkeypatch) -> None:
    from ambient.api import looks

    client, state = api
    events = []

    async def send(_state, _name, _messages):
        events.append("send")
        return True

    monkeypatch.setattr(looks, "_baked_accent", lambda _state, _name: "#4FC3F7")
    monkeypatch.setattr(looks, "_send", send)
    monkeypatch.setattr(
        looks,
        "_publish_color_mode",
        lambda _state, _name, mode: events.append(f"publish:{mode.value}"),
    )
    state.supervisor.runner.files["lofi-composer:/run/ambient/lofi/progress"] = (
        "out_time_us=10000000\nspeed=1.000x\nprogress=continue\n"
    )
    first = {"accent": "#4FC3F7", "tint": "#0B2A3A"}
    second = {"accent": "#FF8800", "tint": "#101820"}
    client.put(
        "/api/channels/lofi/color",
        headers=AUTH,
        json={"mode": "manual", "manual": first, "transition_seconds": 4.0},
    )
    assert events == ["publish:manual", "send"]
    events.clear()
    state.supervisor.runner.files["lofi-composer:/run/ambient/lofi/progress"] = (
        "out_time_us=12000000\nspeed=1.000x\nprogress=continue\n"
    )

    response = client.put(
        "/api/channels/lofi/color", headers=AUTH, json={"manual": second}
    )

    assert response.status_code == 200
    first_target = color_targets(first["accent"], first["tint"])
    midpoint_saturation = (1.0 + first_target.saturation) / 2.0
    midpoint_brightness = first_target.brightness / 2.0
    commands = response.json()["commands"]
    assert any(f"saturation {midpoint_saturation:g}+(" in command for command in commands)
    assert any(f"brightness {midpoint_brightness:g}+(" in command for command in commands)
    assert any("hue@viz h 0+(" in command for command in commands)
    assert all("(t-12)" in command for command in commands)
    assert events == ["send"]


def test_switching_back_to_automatic_reapplies_the_current_slide(
    api, repo: Path, monkeypatch
) -> None:
    """A one-image channel may never see another slide change."""
    from ambient.api import looks

    client, state = api
    events = []

    async def send(_state, _name, _messages):
        events.append("send")
        return True

    monkeypatch.setattr(looks, "_send", send)
    monkeypatch.setattr(
        looks,
        "_publish_color_mode",
        lambda _state, _name, mode: events.append(f"publish:{mode.value}"),
    )
    monkeypatch.setattr(
        looks,
        "_schedule_color_mode",
        lambda _state, _name, mode, delay: events.append(
            f"schedule:{mode.value}:{delay:g}"
        ),
    )
    slide = repo / "channels" / "lofi" / "images" / "slide.jpeg"
    write_profile(
        ColorProfile(
            source="channels/lofi/images/slide.jpeg",
            extracted_at="2026-08-11T00:00:00Z",
            extractor="pillow-kmeans-v1",
            dominant="#101820",
            accent="#8FD6A8",
            palette=["#8FD6A8"],
            brightness=0.4,
            warmth=-0.2,
            mood="cool",
        ),
        profile_path(slide, repo / "channels" / "lofi"),
    )
    state.supervisor.runner.files[NOW_JSON] = json.dumps(
        {"current_slide": "channels/lofi/images/slide.jpeg"}
    )
    client.put(
        "/api/channels/lofi/color",
        headers=AUTH,
        json={"mode": "manual", "manual": {"accent": "#4FC3F7", "tint": "#0B2A3A"}},
    )
    events.clear()

    response = client.put("/api/channels/lofi/color", headers=AUTH, json={"mode": "automatic"})
    assert response.status_code == 200
    body = response.json()
    assert len(body["commands"]) == 3
    assert "#8FD6A8" in body["detail"]
    config = yaml.safe_load((repo / "channels" / "lofi" / "config.yaml").read_text("utf-8"))
    assert config["color"]["mode"] == "automatic"
    assert events == ["send", "schedule:automatic:2"]


def test_switching_to_automatic_without_a_profile_invents_no_color(api) -> None:
    client, state = api
    state.supervisor.runner.files[NOW_JSON] = json.dumps(
        {"current_slide": "channels/lofi/images/slide.jpeg"}
    )
    client.put(
        "/api/channels/lofi/color",
        headers=AUTH,
        json={"mode": "manual", "manual": {"accent": "#4FC3F7", "tint": "#0B2A3A"}},
    )

    body = client.put(
        "/api/channels/lofi/color", headers=AUTH, json={"mode": "automatic"}
    ).json()
    assert body["commands"] == []
    assert "no color profile" in body["detail"]


def test_a_slide_outside_the_media_trees_is_not_followed(api, repo: Path) -> None:
    client, state = api
    state.supervisor.runner.files[NOW_JSON] = json.dumps(
        {"current_slide": "channels/lofi/../../../etc/images/passwd.jpeg"}
    )
    client.put(
        "/api/channels/lofi/color",
        headers=AUTH,
        json={"mode": "manual", "manual": {"accent": "#4FC3F7", "tint": "#0B2A3A"}},
    )

    body = client.put(
        "/api/channels/lofi/color", headers=AUTH, json={"mode": "automatic"}
    ).json()
    assert body["commands"] == []


def test_a_non_hex_color_is_a_400(api) -> None:
    client, _state = api
    response = client.put(
        "/api/channels/lofi/color", headers=AUTH, json={"manual": {"accent": "red", "tint": "#000000"}}
    )
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


# --------------------------------------------------------------------------
# Bumpers
# --------------------------------------------------------------------------


def test_bumpers_round_trip(api, repo: Path) -> None:
    client, _state = api
    response = client.put(
        "/api/channels/lofi/bumpers",
        headers=AUTH,
        json={
            "mode": "tracks",
            "every_tracks": 3,
            "text": {
                "version": 1,
                "voice": "af_heart",
                "bumpers": [{"id": "station-id", "text": "You're listening to lo-fi beats."}],
            },
        },
    )
    assert response.status_code == 200
    body = client.get("/api/channels/lofi/bumpers", headers=AUTH).json()
    assert body["insertion"]["every_tracks"] == 3
    assert body["text"]["bumpers"][0]["id"] == "station-id"
    assert (repo / "channels" / "lofi" / "bumpers.yaml").is_file()


def test_generating_without_text_is_a_400(api) -> None:
    client, _state = api
    response = client.post("/api/channels/lofi/bumpers/generate", headers=AUTH)
    assert response.status_code == 400
    assert response.json()["error"] == "no_bumper_text"


def test_a_bumper_preview_that_does_not_exist_is_a_404(api) -> None:
    client, _state = api
    assert client.get("/api/channels/lofi/bumpers/station-id/preview", headers=AUTH).status_code == 404


def test_a_hostile_bumper_id_is_rejected(api) -> None:
    client, _state = api
    response = client.get("/api/channels/lofi/bumpers/..%2F..%2F.env/preview", headers=AUTH)
    assert response.status_code in (400, 404)


# --------------------------------------------------------------------------
# System
# --------------------------------------------------------------------------


def test_capacity_reports_projection_against_available_cores(api) -> None:
    client, _state = api
    body = client.get("/api/capacity", headers=AUTH).json()
    assert body["available_cores"] == body["cores"] - body["reserved_cores"]
    assert [c["channel"] for c in body["channels"]] == ["lofi"]


def test_system_probes_encoders_inside_the_composer_image(api) -> None:
    """The backend image ships no ffmpeg; encoding happens in the composer."""
    from ambient.supervisor import CommandResult

    client, state = api
    docker = state.supervisor.runner
    docker.runs["h264_nvenc"] = CommandResult(
        (), 1, "", "[h264_nvenc @ 0x1] OpenEncodeSessionEx failed: out of memory (10)"
    )
    docker.runs["h264_qsv"] = CommandResult((), 125, "", "docker: no such device /dev/dri")

    body = client.get("/api/system", headers=AUTH).json()
    assert body["encoder_probe_image"] == state.supervisor.composer_image
    probes = {p["encoder"]: p for p in body["encoders"]}
    assert probes["h264_nvenc"]["available"] is False
    assert "OpenEncodeSessionEx failed" in probes["h264_nvenc"]["detail"]
    assert probes["h264_qsv"]["available"] is False
    assert probes["libx264"]["available"] is True

    runs = [c for c in docker.calls if c[1:2] == ["run"]]
    assert any("--gpus" in c for c in runs)
    assert any(state.supervisor.composer_image in c for c in runs)


def test_system_caches_probes_until_refresh_is_asked_for(api) -> None:
    client, state = api
    docker = state.supervisor.runner
    client.get("/api/system", headers=AUTH)
    first = len([c for c in docker.calls if c[1:2] == ["run"]])
    client.get("/api/system", headers=AUTH)
    assert len([c for c in docker.calls if c[1:2] == ["run"]]) == first
    client.get("/api/system?refresh=true", headers=AUTH)
    assert len([c for c in docker.calls if c[1:2] == ["run"]]) == first * 2


def test_logs_validate_the_service_name(api) -> None:
    client, _state = api
    ok = client.get("/api/logs", params={"channel": "lofi", "service": "compositor"}, headers=AUTH)
    assert ok.status_code == 200
    assert ok.json()["services"] == ["compositor", "liquidsoap", "producer", "watchdog"]
    bad = client.get(
        "/api/logs", params={"channel": "lofi", "service": "../../etc/passwd"}, headers=AUTH
    )
    assert bad.status_code == 400
    assert bad.json()["error"] == "invalid_log_service"


def test_logs_fall_back_to_docker_logs_when_no_file_exists(api) -> None:
    client, state = api
    state.supervisor.runner.logs["lofi-composer"] = "frame=1 fps=30\nframe=2 fps=30\n"
    body = client.get(
        "/api/logs", params={"channel": "lofi", "service": "compositor"}, headers=AUTH
    ).json()
    assert body["source"] == "docker"
    assert body["container"] == "lofi-composer"
    assert body["text"] == "frame=1 fps=30\nframe=2 fps=30"
    assert body["line_count"] == 2
    assert body["path"].endswith("/lofi/compositor.log")


def test_logs_prefer_the_file_when_it_has_content(api, repo: Path) -> None:
    client, state = api
    state.supervisor.runner.logs["lofi-composer"] = "from docker\n"
    log = repo / "logs" / "lofi" / "compositor.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("from the file\n", encoding="utf-8")
    body = client.get(
        "/api/logs", params={"channel": "lofi", "service": "compositor"}, headers=AUTH
    ).json()
    assert body["source"] == "file"
    assert body["text"] == "from the file"


def test_logs_report_no_source_for_a_service_with_no_container(api) -> None:
    client, _state = api
    body = client.get(
        "/api/logs", params={"channel": "lofi", "service": "watchdog"}, headers=AUTH
    ).json()
    assert body["source"] == "none"
    assert body["text"] == ""


def test_logs_reject_an_unknown_channel(api) -> None:
    client, _state = api
    assert client.get("/api/logs", params={"channel": "nope"}, headers=AUTH).status_code == 404


# --------------------------------------------------------------------------
# Discovery and resolution
# --------------------------------------------------------------------------


def test_the_example_template_is_not_listed_as_a_channel(api, repo: Path) -> None:
    client, _state = api
    example = repo / "channels" / "example"
    example.mkdir()
    (example / ".env").write_text("CHANNEL_MOUNT=/example\n", encoding="utf-8")
    body = client.get("/api/channels", headers=AUTH).json()
    assert [c["name"] for c in body["channels"]] == ["lofi"]
    assert body["ignored"] == ["example"]
    assert client.get("/api/system", headers=AUTH).json()["ignored_channels"] == ["example"]


def test_changing_resolution_reports_a_restart(api, repo: Path) -> None:
    client, state = api
    state.supervisor.runner.states["lofi-composer"] = RUNNING_STATE
    response = client.put(
        "/api/channels/lofi/resolution", headers=AUTH, json={"resolution": "480p"}
    )
    assert response.status_code == 202
    body = response.json()
    assert body["restarted"] is True
    assert body["mode"] == "make-before-break"
    assert body["previous"] == "720p"
    env = (repo / "channels" / "lofi" / ".env").read_text(encoding="utf-8")
    assert "CHANNEL_RESOLUTION=480p" in env
    # The credential survives a read-modify-write of the same file.
    assert "YOUTUBE_STREAM_KEY=aaaa-bbbb-cccc-dddd-eeee" in env


def test_changing_resolution_on_a_stopped_channel_does_not_restart(api) -> None:
    client, _state = api
    body = client.put(
        "/api/channels/lofi/resolution", headers=AUTH, json={"resolution": "1080p"}
    ).json()
    assert body["restarted"] is False
    assert body["mode"] == "applied-on-next-start"


def test_an_unknown_resolution_is_a_400(api) -> None:
    client, _state = api
    response = client.put(
        "/api/channels/lofi/resolution", headers=AUTH, json={"resolution": "8k"}
    )
    assert response.status_code == 400


def test_a_refused_resolution_change_leaves_the_env_alone(api, repo: Path) -> None:
    client, state = api
    plugin = repo / "plugins" / "showfreqs-bars"
    plugin.mkdir(parents=True)
    (plugin / "config.json").write_text(
        json.dumps({"name": "showfreqs-bars", "output_size": "channel"}), encoding="utf-8"
    )
    (plugin / "viz.ffmpeg").write_text("showfreqs=s=${WIDTH}x${HEIGHT}\n", encoding="utf-8")
    state.workspace.ambient.limits.reserved_cores = 999.0

    before = (repo / "channels" / "lofi" / ".env").read_text(encoding="utf-8")
    response = client.put(
        "/api/channels/lofi/resolution", headers=AUTH, json={"resolution": "2160p"}
    )
    assert response.status_code == 409
    assert response.json()["error"] == "insufficient_capacity"
    assert (repo / "channels" / "lofi" / ".env").read_text(encoding="utf-8") == before


def test_metrics_is_prometheus_text(api) -> None:
    client, state = api
    response = client.get("/api/metrics", headers=AUTH)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "ambient_sse_subscribers" in response.text


def test_a_published_event_reaches_a_connected_client(repo: Path, monkeypatch) -> None:
    """Driven through the real endpoint so the SSE headers and framing are covered.

    Not through TestClient: an open `text/event-stream` has no end, and the
    test transport has nothing to disconnect it with.
    """
    from ambient.api.system import events as events_endpoint
    from ambient.events import CHANNEL_STATUS
    from ambient.main import build_state

    monkeypatch.setenv("AMBIENT_API_TOKEN", TOKEN)
    state = build_state(repo)

    class StubRequest:
        async def is_disconnected(self) -> bool:
            return False

    async def scenario() -> tuple[dict, list[str]]:
        response = await events_endpoint(StubRequest(), state)
        frames = response.body_iterator
        opening = await anext(frames)
        await state.events.publish(
            CHANNEL_STATUS, {"state": "running", "health": "healthy", "speed": 1.0}, channel="lofi"
        )
        event = await anext(frames)
        await frames.aclose()
        return dict(response.headers), [opening, event]

    headers, (opening, event) = asyncio.run(scenario())
    assert headers["content-type"].startswith("text/event-stream")
    assert headers["cache-control"].startswith("no-cache")
    assert headers["x-accel-buffering"] == "no"
    assert opening.startswith(":")
    assert event.startswith("event: channel.status\ndata: ")
    payload = json.loads(event.split("data: ", 1)[1])
    assert payload["channel"] == "lofi"
    assert payload["state"] == "running"
    assert payload["at"].endswith("Z")


def test_an_error_always_has_the_contract_shape(api) -> None:
    client, _state = api
    for response in (
        client.get("/api/channels"),
        client.get("/api/channels/nope", headers=AUTH),
        client.post("/api/channels/lofi/preset", headers=AUTH, json={}),
    ):
        body = response.json()
        assert set(body) >= {"error", "detail"}
        assert isinstance(body["error"], str) and " " not in body["error"]
