"""FastAPI application for Blackmagic Web Presenter control.

Provides REST API routes for managing Web Presenter devices,
stream control, stream key management, and real-time state updates.
"""

import asyncio
import copy
import html
import importlib.util
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app.backend import auth
from app.backend.auth import OAUTH_STATE_SECONDS, AccessMiddleware, create_token, is_valid_token
from app.backend.auth import router as auth_router
from app.backend.config_store import ConfigUnreadableError, read_config, update_config
from app.backend.discovery import discover_web_presenters
from app.backend.paths import data_path, program_path
from app.backend.schedule import normalize_schedule_payload
from app.backend.stagewire_integration import router as stagewire_integration_router
from app.backend.utils import (
    atomic_json_write,
    describe_error,
    restrict_data_file_permissions,
    service_info_script,
    setup_logging,
)
from app.backend.wp_audit import log_wp_apply, redact_existing_log
from app.backend.wp_control import (
    WP_PORT,
    find_ignored_settings,
    get_audio_settings,
    get_identity,
    get_network,
    get_network_interfaces,
    get_stream_settings,
    get_stream_state,
    get_ui_settings,
    get_version,
    is_stream_live,
    reboot_device,
    set_audio_settings,
    set_device_label,
    set_network_interface,
    set_stream_settings,
    set_ui_settings,
    start_stream,
    stop_stream,
)
from app.backend.wp_daemon import (
    _enumerate_presenters,
    _resolve_event_stream_config,
    apply_settings_to_targets,
    clear_wp_pending_change,
    global_presenter_state_cache,
    load_profile_settings,
)

logger = logging.getLogger(__name__)
setup_logging("webpresenter")

ACTIVE_EVENT_FILE = data_path("active_event.json")
SCHEDULE_FILE = data_path("schedule.json")
CONFIG_FILE = data_path("config.json")
ACTIVE_STREAM_FILE = data_path("active_stream.json")

DEFAULT_CONFIG: dict[str, Any] = {
    "webpresenters": {},
    "wp_stages": {},
    "wp_presenter_roles": {},
    "wp_default_quality": "Streaming Medium",
    "wp_auto_apply_event": False,
    "destinations": [],
    "filename_template": "{year}{month}{day}_{planned_title}{ext}",
    "hyperdecks": {},
    "stage_mode": "global",
    "global_stage": "",
    "deck_stages": {},
    "schedule_auto_mode": True,
    "schedule_max_drift_minutes": 45,
    "slate_metadata": {"global": {}, "per_deck": {}, "per_event": {}},
    "settings_groups": {},
    "storage_destinations": [],
}


def _normalize_config(config: dict[str, Any]) -> dict[str, Any]:
    merged = {**copy.deepcopy(DEFAULT_CONFIG), **(config or {})}
    if not isinstance(merged.get("webpresenters"), dict):
        merged["webpresenters"] = {}
    if not isinstance(merged.get("wp_stages"), dict):
        merged["wp_stages"] = {}
    if not isinstance(merged.get("wp_presenter_roles"), dict):
        merged["wp_presenter_roles"] = {}
    merged["wp_default_quality"] = str(merged.get("wp_default_quality") or "Streaming Medium")
    merged["wp_auto_apply_event"] = bool(merged.get("wp_auto_apply_event", False))
    return merged


@asynccontextmanager
async def lifespan(app: FastAPI):
    from app.backend.wp_daemon import start_wp_background_monitor, stop_wp_background_monitor
    restrict_data_file_permissions()
    redact_existing_log()
    start_wp_background_monitor()
    yield
    await stop_wp_background_monitor()


app = FastAPI(title="Web Presenter Tools", lifespan=lifespan)

# Same authenticated integration surface as the HyperDeck service (see
# app/backend/stagewire_integration.py for the auth and redaction contract).
app.include_router(stagewire_integration_router)
app.include_router(auth_router)
app.add_middleware(AccessMiddleware)


@app.exception_handler(ConfigUnreadableError)
async def _config_unreadable(_request: Request, exc: ConfigUnreadableError) -> JSONResponse:
    logger.error("%s", exc)
    return JSONResponse(status_code=500, content={"detail": f"{exc}. Settings were not changed."})


async def _get_config() -> dict[str, Any]:
    # Always read from disk: the HyperDeck service writes to the same file.
    return read_config(CONFIG_FILE)


def _parse_wp_host_port(host_value: Any) -> tuple[str, int]:
    if isinstance(host_value, dict):
        return str(host_value.get("ip", "")), int(host_value.get("port", WP_PORT))
    return str(host_value), WP_PORT


# --- Config Routes ---

@app.get("/api/wp/config")
async def get_wp_config():
    config = await _get_config()
    return {
        "webpresenters": config.get("webpresenters", {}),
        "wp_default_quality": config.get("wp_default_quality", "Streaming Medium"),
        "wp_auto_apply_event": config.get("wp_auto_apply_event", False),
    }


@app.post("/api/wp/config")
async def save_wp_config(payload: dict[str, Any]):
    def _merge(config: dict[str, Any]) -> None:
        for key in ("webpresenters", "wp_default_quality", "wp_auto_apply_event"):
            if key in payload:
                config[key] = payload[key]

    update_config(CONFIG_FILE, _merge, _normalize_config)
    return {"status": "ok"}


# --- Device Management Routes ---

@app.get("/api/wp/presenters")
async def list_presenters():
    config = await _get_config()
    presenters = config.get("webpresenters", {})
    roles = config.get("wp_presenter_roles", {})
    stages = config.get("wp_stages", {})
    result = []
    for name, value in presenters.items():
        host, port = _parse_wp_host_port(value)
        state = global_presenter_state_cache.get(host, {})
        result.append({
            "name": name,
            "host": host,
            "port": port,
            "role": roles.get(name, ""),
            "stage": stages.get(name, ""),
            "state": state,
        })
    return {"presenters": result}


@app.post("/api/wp/presenters")
async def save_presenter(payload: dict[str, Any]):
    name = str(payload.get("name", "")).strip()
    host = str(payload.get("host", "")).strip()
    port = int(payload.get("port", WP_PORT))
    # The name before a rename. Empty for a new device, absent for callers that only add or update.
    previous_name = payload.get("previous_name")

    if not name:
        raise HTTPException(status_code=400, detail="name is required.")
    if not host:
        raise HTTPException(status_code=400, detail="host (IP) is required.")

    def _save(config: dict[str, Any]) -> None:
        presenters = config["webpresenters"]
        if previous_name is not None and name != previous_name:
            if name in presenters:
                raise HTTPException(status_code=409, detail=f"There is already a Web Presenter named {name}.")
            for key in ("webpresenters", "wp_presenter_roles", "wp_stages"):
                config[key] = {name if k == previous_name else k: v for k, v in config[key].items()}
            presenters = config["webpresenters"]

        custom_port = port and port != WP_PORT
        presenters[name] = {"ip": host, "port": port} if custom_port else host
        for key, field in (("wp_presenter_roles", "role"), ("wp_stages", "stage")):
            if field not in payload:
                continue
            value = str(payload[field] or "").strip()
            if value:
                config[key][name] = value
            else:
                config[key].pop(name, None)

    update_config(CONFIG_FILE, _save, _normalize_config)
    return {"status": "ok", "name": name}


@app.delete("/api/wp/presenters/{name}")
async def delete_presenter(name: str):
    def _delete(config: dict[str, Any]) -> None:
        for key in ("webpresenters", "wp_presenter_roles", "wp_stages"):
            config[key].pop(name, None)

    update_config(CONFIG_FILE, _delete, _normalize_config)
    return {"status": "ok"}


@app.get("/api/wp/discover")
async def discover_presenters():
    """Scan the local subnet for Blackmagic Web Presenters on port 9977.

    The scan itself lives in discovery.py so the Stagewire integration API can
    reuse the exact same mechanism.
    """
    return await discover_web_presenters()


# --- State & SSE Routes ---

@app.get("/api/wp/state")
async def get_wp_state():
    return dict(global_presenter_state_cache)


@app.get("/api/wp/events")
async def wp_sse_events(request: Request):
    async def event_generator():
        last_state: dict = {}
        # Stop when the password changes, not only when the page is closed.
        while auth.is_authenticated(request):
            current = dict(global_presenter_state_cache)
            if current != last_state:
                last_state = current
                yield f"data: {json.dumps(current)}\n\n"
            await asyncio.sleep(1)
    headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    return StreamingResponse(event_generator(), media_type="text/event-stream", headers=headers)


async def _require_presenter(host: str) -> None:
    """Only talk to devices in the settings, never to any address that a request names."""
    if host not in {device["host"] for device in _enumerate_presenters(await _get_config())}:
        raise HTTPException(status_code=404, detail="This Web Presenter is not in the settings.")


async def _refuse_while_live(host: str, action: str, force: bool) -> None:
    if not force and is_stream_live((await get_stream_state(host)).get("status")):
        log_wp_apply(host, action, status="blocked", error="device streaming; force required")
        raise HTTPException(
            status_code=409,
            detail="Device is currently streaming. Stop the stream first, or resend with force=true to override.",
        )


# --- Stream Control Routes ---

def _lookup_wp_port(host: str, config: dict[str, Any]) -> int:
    """Look up the TCP port for a given host from the config."""
    presenters = config.get("webpresenters", {})
    for name, value in presenters.items():
        h, p = _parse_wp_host_port(value)
        if h == host:
            return p
    return WP_PORT


def _wp_action_hosts(config: dict[str, Any], payload: dict[str, Any] | None = None) -> list[str]:
    """Hosts to start or stop: the ones in *payload*, or all of them.

    Prefer the live state cache; if it hasn't been populated yet (e.g. right
    after startup before the monitor loop runs), fall back to the configured
    presenters so the buttons still work.
    """
    if payload and "hosts" in payload:
        return payload["hosts"]
    if payload and "name" in payload:
        presenters = config.get("webpresenters", {})
        name = payload["name"]
        return [_parse_wp_host_port(presenters[name])[0]] if name in presenters else []
    hosts = list(global_presenter_state_cache.keys())
    if not hosts:
        hosts = [p["host"] for p in _enumerate_presenters(config) if p.get("host")]
    return hosts


async def _run_stream_action(action, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Start or stop streams on all devices at once, so that one offline device delays no other."""
    config = await _get_config()
    saved_hosts = {device["host"] for device in _enumerate_presenters(config)}

    async def _run(host: str) -> dict[str, Any]:
        if host not in saved_hosts:
            return {"host": host, "success": False, "error": "This Web Presenter is not in the settings."}
        try:
            return {"host": host, "success": await action(host, port=_lookup_wp_port(host, config))}
        except Exception as e:
            return {"host": host, "success": False, "error": describe_error(e)}

    return {"results": list(await asyncio.gather(*(_run(host) for host in _wp_action_hosts(config, payload))))}


@app.post("/api/wp/stream/start")
async def wp_stream_start(payload: dict[str, Any] | None = None):
    return await _run_stream_action(start_stream, payload)


@app.post("/api/wp/stream/stop")
async def wp_stream_stop(payload: dict[str, Any] | None = None):
    return await _run_stream_action(stop_stream, payload)


@app.post("/api/wp/stream/start-all")
async def wp_stream_start_all():
    return await _run_stream_action(start_stream)


@app.post("/api/wp/stream/stop-all")
async def wp_stream_stop_all():
    return await _run_stream_action(stop_stream)


# --- Device Settings Routes ---

@app.get("/api/wp/{host}/settings")
async def get_device_settings(host: str):
    await _require_presenter(host)
    try:
        settings = await get_stream_settings(host)
        identity = await get_identity(host)
        version = {}
        state = {}
        network = {}
        audio = {}
        ui = {}
        interfaces = []
        try:
            version = await get_version(host)
        except Exception:
            pass
        try:
            state = await get_stream_state(host)
        except Exception:
            pass
        try:
            network = await get_network(host)
        except Exception:
            pass
        try:
            audio = await get_audio_settings(host)
        except Exception:
            pass
        try:
            ui = await get_ui_settings(host)
        except Exception:
            pass
        try:
            interfaces = await get_network_interfaces(host)
        except Exception:
            pass
        return {
            "host": host,
            "settings": settings,
            "identity": identity,
            "version": version,
            "state": state,
            "network": network,
            "network_interfaces": interfaces,
            "audio": audio,
            "ui": ui,
        }
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to query device. {describe_error(e)}")


@app.post("/api/wp/{host}/settings")
async def update_device_settings(host: str, payload: dict[str, Any]):
    await _require_presenter(host)
    # Pop the client-side guard flag so it isn't forwarded to the device.
    force = bool(payload.pop("force", False))
    try:
        await _refuse_while_live(host, "device_settings", force)
        ok = await set_stream_settings(host, payload)
        if ok:
            # A change that still waits for the stream to end would overwrite this newer one.
            clear_wp_pending_change(host)
            log_wp_apply(host, "device_settings", details=payload)
            return {"status": "ok", "host": host, "ignored": await find_ignored_settings(host, payload)}
        log_wp_apply(host, "device_settings", details=payload, status="rejected")
        raise HTTPException(status_code=502, detail="Device rejected settings update.")
    except HTTPException:
        raise
    except Exception as e:
        log_wp_apply(host, "device_settings", details=payload, status="error", error=str(e))
        raise HTTPException(status_code=502, detail=f"Failed to update settings. {describe_error(e)}")


@app.get("/api/wp/{host}/audio")
async def get_device_audio(host: str):
    await _require_presenter(host)
    try:
        return {"host": host, "audio": await get_audio_settings(host)}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to query device. {describe_error(e)}")


@app.post("/api/wp/{host}/audio")
async def update_device_audio(host: str, payload: dict[str, Any]):
    await _require_presenter(host)
    try:
        ok = await set_audio_settings(host, payload)
        if ok:
            log_wp_apply(host, "device_audio", details=payload)
            return {"status": "ok", "host": host}
        raise HTTPException(status_code=502, detail="Device rejected audio settings update.")
    except HTTPException:
        raise
    except Exception as e:
        log_wp_apply(host, "device_audio", details=payload, status="error", error=str(e))
        raise HTTPException(status_code=502, detail=f"Failed to update audio settings. {describe_error(e)}")


@app.get("/api/wp/{host}/ui")
async def get_device_ui(host: str):
    await _require_presenter(host)
    try:
        return {"host": host, "ui": await get_ui_settings(host)}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to query device. {describe_error(e)}")


@app.post("/api/wp/{host}/ui")
async def update_device_ui(host: str, payload: dict[str, Any]):
    await _require_presenter(host)
    try:
        ok = await set_ui_settings(host, payload)
        if ok:
            log_wp_apply(host, "device_ui", details=payload)
            return {"status": "ok", "host": host}
        raise HTTPException(status_code=502, detail="Device rejected UI settings update.")
    except HTTPException:
        raise
    except Exception as e:
        log_wp_apply(host, "device_ui", details=payload, status="error", error=str(e))
        raise HTTPException(status_code=502, detail=f"Failed to update UI settings. {describe_error(e)}")


@app.get("/api/wp/{host}/network")
async def get_device_network(host: str):
    await _require_presenter(host)
    try:
        return {
            "host": host,
            "network": await get_network(host),
            "network_interfaces": await get_network_interfaces(host),
        }
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to query device. {describe_error(e)}")


@app.post("/api/wp/{host}/network")
async def update_device_network(host: str, payload: dict[str, Any]):
    await _require_presenter(host)
    force = bool(payload.pop("force", False))
    try:
        index = int(payload.pop("index", 0))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="index must be a number.") from exc
    settings = payload
    try:
        await _refuse_while_live(host, "device_network", force)
        ok = await set_network_interface(host, index, settings)
        if ok:
            log_wp_apply(host, "device_network", details={"index": index, **settings})
            return {"status": "ok", "host": host, "index": index}
        raise HTTPException(status_code=502, detail="Device rejected network settings update.")
    except HTTPException:
        raise
    except Exception as e:
        log_wp_apply(host, "device_network", details={"index": index}, status="error", error=str(e))
        raise HTTPException(status_code=502, detail=f"Failed to update network settings. {describe_error(e)}")


@app.post("/api/wp/{host}/label")
async def update_device_label(host: str, payload: dict[str, Any]):
    await _require_presenter(host)
    try:
        label = str(payload.get("label", "")).strip()
        if not label:
            raise HTTPException(status_code=400, detail="No label provided.")
        ok = await set_device_label(host, label)
        if ok:
            log_wp_apply(host, "device_label", details={"label": label})
            return {"status": "ok", "host": host}
        raise HTTPException(status_code=502, detail="Device rejected label update.")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to update label. {describe_error(e)}")


@app.get("/api/wp/{host}/identity")
async def get_device_identity(host: str):
    await _require_presenter(host)
    try:
        identity = await get_identity(host)
        version = {}
        try:
            from app.backend.wp_control import get_version
            version = await get_version(host)
        except Exception:
            pass
        return {"host": host, "identity": identity, "version": version}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to query device. {describe_error(e)}")


@app.post("/api/wp/{host}/reboot")
async def reboot_presenter(host: str, force: bool = False):
    await _require_presenter(host)
    try:
        await _refuse_while_live(host, "reboot", force)
        ok = await reboot_device(host)
        log_wp_apply(host, "reboot", status="ok" if ok else "rejected")
        if not ok:
            raise HTTPException(status_code=502, detail="Device rejected the reboot.")
        return {"status": "ok", "host": host}
    except HTTPException:
        raise
    except Exception as e:
        log_wp_apply(host, "reboot", status="error", error=str(e))
        raise HTTPException(status_code=502, detail=f"Failed to reboot. {describe_error(e)}")


@app.delete("/api/wp/{host}/pending-change")
async def cancel_pending_change(host: str):
    """Drop the settings that wait for the stream to end."""
    await _require_presenter(host)
    clear_wp_pending_change(host)
    log_wp_apply(host, "pending_change", status="cancelled")
    return {"status": "ok", "host": host}


# --- Active Stream Routes ---

@app.get("/api/wp/active")
async def get_active_stream():
    if os.path.exists(ACTIVE_STREAM_FILE):
        try:
            with open(ACTIVE_STREAM_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {
        "event_id": "",
        "title": "",
        "platform": "",
        "primary_url": "",
        "primary_key": "",
        "backup_url": "",
        "backup_key": "",
        "quality": "",
        "video_mode": "",
    }


@app.post("/api/wp/active")
async def save_active_stream(payload: dict[str, Any]):
    atomic_json_write(ACTIVE_STREAM_FILE, payload)
    return {"status": "ok"}


# --- Shared Schedule Routes ---

@app.get("/api/wp/schedule")
async def get_schedule():
    if os.path.exists(SCHEDULE_FILE):
        try:
            with open(SCHEDULE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return []


@app.post("/api/wp/schedule")
async def save_schedule(payload: list[dict[str, Any]] | dict[str, Any]):
    """Save schedule data. Accepts a list of events."""
    data = normalize_schedule_payload(payload if isinstance(payload, list) else payload.get("events", []))
    atomic_json_write(SCHEDULE_FILE, data)
    return {"status": "ok", "count": len(data)}


@app.get("/api/wp/schedule/active")
async def get_active_event():
    if os.path.exists(ACTIVE_EVENT_FILE):
        try:
            with open(ACTIVE_EVENT_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


@app.post("/api/wp/schedule/active")
async def save_active_event(payload: dict[str, Any]):
    atomic_json_write(ACTIVE_EVENT_FILE, payload)
    return {"status": "ok"}


# --- Stream Profiles ---

STREAM_PROFILES_FILE = data_path("stream_profiles.json")


@app.get("/api/wp/profiles")
async def list_profiles():
    if os.path.exists(STREAM_PROFILES_FILE):
        try:
            with open(STREAM_PROFILES_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return []


@app.post("/api/wp/profiles")
async def save_profile(payload: dict[str, Any]):
    profiles = []
    if os.path.exists(STREAM_PROFILES_FILE):
        try:
            with open(STREAM_PROFILES_FILE, "r", encoding="utf-8") as f:
                profiles = json.load(f)
        except Exception:
            pass

    name = str(payload.get("name", "")).strip()
    if not name:
        import uuid
        name = f"profile_{str(uuid.uuid4())[:8]}"

    settings = payload.get("settings", {})
    existing_idx = next((i for i, p in enumerate(profiles) if p.get("name") == name), None)
    profile = {"name": name, "settings": settings}
    if existing_idx is not None:
        profiles[existing_idx] = profile
    else:
        profiles.append(profile)

    atomic_json_write(STREAM_PROFILES_FILE, profiles)
    return {"status": "ok", "name": name}


@app.delete("/api/wp/profiles/{name}")
async def delete_profile(name: str):
    profiles = []
    if os.path.exists(STREAM_PROFILES_FILE):
        try:
            with open(STREAM_PROFILES_FILE, "r", encoding="utf-8") as f:
                profiles = json.load(f)
        except Exception:
            pass
    profiles = [p for p in profiles if p.get("name") != name]
    atomic_json_write(STREAM_PROFILES_FILE, profiles)
    return {"status": "ok"}


@app.post("/api/wp/profiles/apply")
async def apply_profile_to_targets(payload: dict[str, Any]):
    """Apply a saved profile (or inline settings) to presenters matching a target.

    Body:
        profile: name of a saved stream profile (optional)
        settings: inline stream config (optional, used when no profile given)
        target: {role?, stage?, hosts?}  -- role+stage are AND-combined
    """
    profile_name = str(payload.get("profile") or "").strip()
    inline_settings = payload.get("settings") or {}
    target = payload.get("target") or {}

    if profile_name:
        settings = load_profile_settings(profile_name)
        if settings is None:
            raise HTTPException(status_code=404, detail=f"Profile '{profile_name}' not found")
    else:
        settings = inline_settings

    if not settings or not isinstance(settings, dict):
        raise HTTPException(status_code=400, detail="No profile or settings provided")

    return await apply_settings_to_targets(settings, target)


@app.post("/api/wp/schedule/{event_id}/apply")
async def apply_event_profile_to_targets(event_id: str):
    """Apply a schedule event's profile/config to the presenters on its stage."""
    event = None
    if os.path.exists(SCHEDULE_FILE):
        try:
            with open(SCHEDULE_FILE, "r", encoding="utf-8") as f:
                schedule = json.load(f) or []
            event = next((e for e in schedule if str(e.get("id", "")).strip() == event_id), None)
        except Exception:
            pass
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")

    settings = _resolve_event_stream_config(event)
    stage = str(event.get("stage") or "").strip()
    if not stage:
        raise HTTPException(status_code=400, detail="Event has no stage assigned")
    if not settings:
        raise HTTPException(status_code=400, detail="Event has no stream profile or config")

    return await apply_settings_to_targets(settings, {"stage": stage})


# --- YouTube Plugin Configuration ---

YOUTUBE_CONFIG_FILE = data_path("youtube_config.json")

# Google issues a refresh token because of access_type=offline, not because of a scope.
YOUTUBE_SCOPES = "https://www.googleapis.com/auth/youtube"


def _load_youtube_config() -> dict[str, Any]:
    if os.path.exists(YOUTUBE_CONFIG_FILE):
        try:
            with open(YOUTUBE_CONFIG_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


@app.get("/api/wp/plugins/keys/youtube/config")
async def get_youtube_config():
    data = _load_youtube_config()
    return {
        "client_id": data.get("client_id", ""),
        "client_secret": "***" if data.get("client_secret") else "",
        "refresh_token": "***" if data.get("refresh_token") else "",
        "configured": bool(data.get("client_id") and data.get("client_secret")),
    }


@app.post("/api/wp/plugins/keys/youtube/config")
async def save_youtube_config(payload: dict[str, Any]):
    existing = _load_youtube_config()
    client_id = str(payload.get("client_id") or "")
    if client_id and client_id != existing.get("client_id"):
        # The saved secret and sign-in belong to the previous client.
        existing = {}
    config = {
        "client_id": client_id or existing.get("client_id", ""),
        "client_secret": str(payload.get("client_secret") or existing.get("client_secret", "")),
        "refresh_token": str(payload.get("refresh_token") or existing.get("refresh_token", "")),
    }
    atomic_json_write(YOUTUBE_CONFIG_FILE, config)
    return {"status": "ok", "configured": bool(config["client_id"] and config["client_secret"])}


@app.get("/api/wp/plugins/keys/youtube/authorize")
async def youtube_authorize(request: Request):
    """Generate Google OAuth2 authorization URL and return it."""
    data = _load_youtube_config()
    client_id = data.get("client_id", "")
    if not client_id:
        raise HTTPException(status_code=400, detail="Client ID not configured. Save credentials first.")

    # Build redirect URI from the request's origin
    base_url = str(request.base_url).rstrip("/")
    redirect_uri = f"{base_url}/api/wp/plugins/keys/youtube/callback"

    import urllib.parse
    params = urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": YOUTUBE_SCOPES,
        "access_type": "offline",
        "prompt": "consent",
        "state": create_token("youtube", OAUTH_STATE_SECONDS),
    })
    auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{params}"
    return {"auth_url": auth_url, "redirect_uri": redirect_uri}


@app.get("/api/wp/plugins/keys/youtube/callback")
async def youtube_callback(request: Request, code: str = "", error: str = "", state: str = ""):
    """Handle OAuth2 callback from Google, exchange code for tokens."""
    from starlette.responses import HTMLResponse

    if error:
        return HTMLResponse(_youtube_callback_html(False, f"Authorization denied: {error}"))

    if not is_valid_token(state, "youtube"):
        # Otherwise another website could connect its own YouTube account here.
        return HTMLResponse(_youtube_callback_html(False, "This sign-in has expired. Start it again from the app."))

    if not code:
        return HTMLResponse(_youtube_callback_html(False, "No authorization code received."))

    data = _load_youtube_config()
    client_id = data.get("client_id", "")
    client_secret = data.get("client_secret", "")

    if not client_id or not client_secret:
        return HTMLResponse(_youtube_callback_html(False, "Client credentials not configured."))

    # Exchange authorization code for tokens
    try:
        import httpx

        base_url = str(request.base_url).rstrip("/")
        redirect_uri = f"{base_url}/api/wp/plugins/keys/youtube/callback"

        async with httpx.AsyncClient() as client:
            resp = await client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "code": code,
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "redirect_uri": redirect_uri,
                    "grant_type": "authorization_code",
                },
                timeout=15,
            )
            tokens = resp.json()

        if "refresh_token" not in tokens:
            error_desc = tokens.get("error_description", tokens.get("error", "Unknown error"))
            return HTMLResponse(_youtube_callback_html(False, f"Token exchange failed: {error_desc}"))

        # Save the refresh token
        config = {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": tokens["refresh_token"],
        }
        atomic_json_write(YOUTUBE_CONFIG_FILE, config)

        return HTMLResponse(_youtube_callback_html(True, "YouTube account connected successfully!"))
    except ImportError:
        return HTMLResponse(_youtube_callback_html(False, "httpx library not installed."))
    except Exception as e:
        return HTMLResponse(_youtube_callback_html(False, f"Error: {e}"))


def _youtube_callback_html(success: bool, message: str) -> str:
    """Generate an HTML page for the OAuth2 callback that communicates back to the opener."""
    status_color = "#10b981" if success else "#ef4444"
    icon = "✓" if success else "✕"
    return f"""<!DOCTYPE html>
<html>
<head><title>YouTube Authorization</title></head>
<body style="margin:0;display:flex;align-items:center;justify-content:center;
height:100vh;font-family:system-ui;background:#0f172a;color:#e2e8f0;">
<div style="text-align:center;padding:2rem;">
<div style="font-size:3rem;margin-bottom:1rem;color:{status_color};">{icon}</div>
<h2 style="font-size:1.25rem;margin-bottom:0.5rem;">{html.escape(message)}</h2>
<p style="color:#94a3b8;font-size:0.875rem;">This window will close automatically.</p>
</div>
<script>
window.opener && window.opener.postMessage(
    {{"type":"youtube_auth","success":{str(success).lower()}}}, "*"
);
setTimeout(function() {{ window.close(); }}, 2000);
</script>
</body>
</html>"""


# --- Stream Key Plugins ---

KEY_PLUGINS_DIR = program_path("backend", "plugins", "keys")


def _read_key_plugin_manifest(plugin_name: str) -> dict[str, Any] | None:
    import ast
    plugin_path = os.path.join(KEY_PLUGINS_DIR, f"{plugin_name}.py")
    if not os.path.exists(plugin_path):
        return None
    try:
        with open(plugin_path, "r", encoding="utf-8") as f:
            source = f.read()
        tree = ast.parse(source, filename=plugin_path)
    except Exception:
        return None

    manifest: dict[str, Any] = {"name": plugin_name}
    for node in ast.iter_child_nodes(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not isinstance(target, ast.Name):
                continue
            if target.id == "PLUGIN_LABEL" and isinstance(node.value, ast.Constant):
                manifest["label"] = str(node.value.value)
            elif target.id == "PLUGIN_DESCRIPTION" and isinstance(node.value, ast.Constant):
                manifest["description"] = str(node.value.value)

    manifest.setdefault("label", plugin_name.replace("_", " ").title())
    manifest.setdefault("description", "")

    has_fetch = any(
        isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "fetch_keys"
        for n in ast.iter_child_nodes(tree)
    )
    manifest["enabled"] = has_fetch
    return manifest


@app.get("/api/wp/plugins/keys")
async def list_key_plugins():
    if not os.path.exists(KEY_PLUGINS_DIR):
        return []
    files = sorted(
        [f[:-3] for f in os.listdir(KEY_PLUGINS_DIR) if f.endswith(".py") and not f.startswith("__")],
        key=str.lower,
    )
    return [_read_key_plugin_manifest(name) for name in files if _read_key_plugin_manifest(name)]


@app.post("/api/wp/plugins/keys/fetch/{plugin_name}")
async def fetch_stream_keys(plugin_name: str):
    if not re.fullmatch(r"[a-zA-Z0-9_]+", plugin_name):
        raise HTTPException(status_code=400, detail="Invalid plugin name.")
    plugin_path = os.path.join(KEY_PLUGINS_DIR, f"{plugin_name}.py")
    if not os.path.exists(plugin_path):
        raise HTTPException(status_code=404, detail="Key plugin not found.")

    spec = importlib.util.spec_from_file_location(plugin_name, plugin_path)
    if spec is None or spec.loader is None:
        raise HTTPException(status_code=500, detail="Failed to load plugin.")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    if not hasattr(module, "fetch_keys"):
        raise HTTPException(status_code=422, detail="Plugin missing fetch_keys() function.")

    active_event = {}
    if os.path.exists(ACTIVE_EVENT_FILE):
        try:
            with open(ACTIVE_EVENT_FILE, "r", encoding="utf-8") as f:
                active_event = json.load(f)
        except Exception:
            pass

    event_id = active_event.get("id", "")
    try:
        import inspect
        result = module.fetch_keys(event_id)
        if inspect.isawaitable(result):
            result = await result
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Plugin error: {e}")


# --- Static Frontend ---

@app.get("/service.js")
async def service_script() -> Response:
    script = service_info_script("webpresenter")
    return Response(script, media_type="text/javascript", headers={"Cache-Control": "no-store"})


FRONTEND_DIR = program_path("frontend")
if os.path.isdir(FRONTEND_DIR):
    from starlette.responses import FileResponse

    @app.get("/")
    async def serve_index():
        return FileResponse(os.path.join(FRONTEND_DIR, "index.html"))

    app.mount("/", StaticFiles(directory=FRONTEND_DIR), name="frontend")
