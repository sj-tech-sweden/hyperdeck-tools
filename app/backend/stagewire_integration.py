"""Read-mostly integration API consumed by Stagewire.

This module is deliberately separate from the two operator UIs. It exposes a
small, authenticated surface that Stagewire can poll to learn which Blackmagic
devices exist, what they are doing, and how the streaming destinations are
configured.

Design rules (keep these when extending the module):

* **Fail closed.** Every route sits behind ``require_stagewire_token``. The
  shared secret comes only from the ``STAGEWIRE_INTEGRATION_TOKEN`` environment
  variable; with no token configured the integration routes answer 503 rather
  than silently becoming public.
* **Never echo secrets.** ``GET`` responses are built from explicit allow-lists.
  Stream keys / SRT passphrases are accepted only on ``PUT``, written through
  the same ``atomic_json_write`` helper the Web Presenter UI uses, and reported
  afterwards as booleans (``secrets``) instead of values. Logs mention only the
  slot number, never the payload or profile name.
* **Reuse, don't duplicate.** Discovery goes through ``app.backend.discovery``
  (which also powers the Web Presenter UI), telemetry comes from the existing
  HyperDeck / Web Presenter daemon caches, and profiles are the exact
  ``stream_profiles.json`` file the Web Presenter apply engine reads.
* **Slots are positional indexes** into ``stream_profiles.json``. ``PUT`` to an
  index equal to the current length appends a new profile; anything larger is a
  404. Omitted settings are preserved, so a caller can rotate a stream key
  without resending the rest of the profile.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from app.backend import core_daemon, discovery, wp_daemon
from app.backend.hyperdeck_control import (
    HYPERDECK_PORT,
    parse_deck_host_port,
    parse_hyperdeck_response,
    send_hyperdeck_command,
)
from app.backend.paths import data_path
from app.backend.utils import atomic_json_write
from app.backend.wp_control import WP_PORT

logger = logging.getLogger(__name__)

TOKEN_ENV = "STAGEWIRE_INTEGRATION_TOKEN"

# Same paths the Web Presenter service uses. Kept as module constants so tests
# (and future deployments) can point them at a temporary file.
STREAM_PROFILES_FILE = data_path("stream_profiles.json")
STAGEWIRE_LABELS_FILE = data_path("stagewire_labels.json")

# Only these settings are secret. They are never copied verbatim into a GET
# response or into a log line - only their presence is reported.
SECRET_SETTING_KEYS: tuple[str, ...] = (
    "primary_key",
    "backup_key",
    "srt_passphrase",
    "srt_backup_passphrase",
)

_bearer = HTTPBearer(auto_error=False)


async def require_stagewire_token(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> None:
    """Require ``Authorization: Bearer <STAGEWIRE_INTEGRATION_TOKEN>``.

    The comparison is constant-time. Encoding to bytes first keeps
    ``compare_digest`` well-defined even if a client sends non-ASCII bytes.
    """
    expected = os.environ.get(TOKEN_ENV, "").strip()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="Stagewire integration is disabled: set STAGEWIRE_INTEGRATION_TOKEN",
        )
    presented = credentials.credentials if credentials else ""
    if not secrets.compare_digest(presented.encode(), expected.encode()):
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )


# Router-level dependency: there is no route in this module that is public.
router = APIRouter(
    prefix="/api/integration/stagewire",
    tags=["stagewire-integration"],
    dependencies=[Depends(require_stagewire_token)],
)


# --- Small helpers ---------------------------------------------------------


def _utc_now() -> str:
    """UTC ISO-8601 timestamp (seconds precision) for discovery snapshots."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _optional_number(value: Any) -> int | float | None:
    """Coerce a telemetry field to a number, or None when the device omits it."""
    if value is None or isinstance(value, bool) or value == "":
        return None
    if isinstance(value, (int, float)):
        return value
    text = str(value).strip()
    try:
        return int(text) if text.lstrip("+-").isdigit() else float(text)
    except ValueError:
        return None


def _remaining_seconds(value: Any) -> int | None:
    """Parse remaining recording time (seconds or ``HH:MM:SS``) from a deck."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    parts = text.split(":")
    if 2 <= len(parts) <= 3 and all(part.strip().isdigit() for part in parts):
        total = 0
        for part in parts:
            total = total * 60 + int(part.strip())
        return total
    number = _optional_number(text)
    return int(number) if number is not None else None


_IDENTIFIER_ALIASES: dict[str, tuple[str, ...]] = {
    "serial": ("serial", "serial number", "serialnumber"),
    "mac": ("mac", "mac address", "macaddress"),
    "unique_id": ("unique id", "uniqueid", "device id"),
}


def _identifiers(ip: str, fields: dict[str, Any]) -> dict[str, str]:
    """Collect stable identifiers, preferring device-reported serial/MAC over IP."""
    result = {"ip": str(ip)}
    normalized = {
        str(key).strip().lower().replace("_", " "): str(value).strip()
        for key, value in fields.items()
        if value is not None and str(value).strip()
    }
    for target, aliases in _IDENTIFIER_ALIASES.items():
        for alias in aliases:
            if normalized.get(alias):
                result[target] = normalized[alias]
                break
    return result


def _device_id(kind: str, identifiers: dict[str, str], ip: str) -> str:
    """Stable id: use a serial/unique id when the device reports one, else IP."""
    key = identifiers.get("serial") or identifiers.get("unique_id") or ip
    return f"{kind}:{str(key).strip().replace(' ', '_')}"


def _hyperdeck_capabilities(model: str) -> list[str]:
    """Base transport capabilities plus the model's known setting keys."""
    # Lazy import: this module is imported by server.py, so importing it here at
    # module scope would create a cycle. The helper itself just reads the shared
    # model_capability_profiles.json file.
    from app.backend.server import load_model_capability_profiles

    profiles = load_model_capability_profiles()
    settings = profiles.get(model.strip().lower(), {})
    return ["record", "playback", *sorted(settings.keys())]


def _load_profiles() -> list[dict[str, Any]]:
    """Load the shared stream_profiles.json file, tolerating a missing/corrupt file."""
    if not os.path.exists(STREAM_PROFILES_FILE):
        return []
    try:
        with open(STREAM_PROFILES_FILE, encoding="utf-8") as fh:
            data = json.load(fh) or []
    except Exception:
        # Never log file contents: profiles can contain stream keys.
        logger.warning("Could not read stream profiles file")
        return []
    return data if isinstance(data, list) else []


def _redacted_profile(slot: int, profile: dict[str, Any]) -> dict[str, Any]:
    """Build a GET representation that cannot carry secret material."""
    settings = profile.get("settings") if isinstance(profile.get("settings"), dict) else {}
    protocol = str(settings.get("protocol") or "rtmp")
    is_srt = protocol.lower() == "srt"
    primary = settings.get("srt_primary") if is_srt else settings.get("primary_url")
    backup = settings.get("srt_backup") if is_srt else settings.get("backup_url")
    return {
        "slot": slot,
        "name": str(profile.get("name") or settings.get("name") or ""),
        "platform": str(settings.get("platform") or ""),
        "protocol": protocol,
        "primary_url": str(primary or ""),
        "backup_url": str(backup or ""),
        "quality": str(settings.get("quality") or ""),
        "video_mode": str(settings.get("video_mode") or ""),
        "bitrate": _optional_number(settings.get("bitrate")),
        "active_slot": str(settings.get("active_slot") or "primary"),
        "secrets": {key: bool(settings.get(key)) for key in SECRET_SETTING_KEYS},
    }


class StreamingProfileUpdate(BaseModel):
    """Partial update for one streaming profile slot.

    ``None``/empty string clears a field; omitted fields are left untouched.
    Unknown keys are rejected so a typo cannot silently create a stray setting.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    platform: str | None = None
    protocol: Literal["rtmp", "srt"] | None = None
    quality: str | None = None
    video_mode: str | None = None
    bitrate: int | None = Field(default=None, ge=0)
    active_slot: Literal["primary", "backup"] | None = None
    primary_url: str | None = None
    backup_url: str | None = None
    primary_key: str | None = None
    backup_key: str | None = None
    srt_primary: str | None = None
    srt_backup: str | None = None
    srt_passphrase: str | None = None
    srt_backup_passphrase: str | None = None


class StagewireLabel(BaseModel):
    """One source label (and optional MultiView placement) sent by Stagewire."""

    model_config = ConfigDict(extra="forbid")

    source: str = Field(min_length=1)
    label: str
    multiview: dict[str, Any] | None = None


class LabelsSyncPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    labels: list[StagewireLabel]


# --- Discovery -------------------------------------------------------------


@router.get("/discovery")
async def get_discovery() -> dict[str, Any]:
    """List HyperDecks and Web Presenters found by the existing subnet scanners.

    Device-info queries are best-effort: a device that answers the port probe
    but not the info command still appears, with ``model: "Unknown"`` and an
    IP-based id.
    """
    hd_scan, wp_scan = await asyncio.gather(
        discovery.discover_hyperdecks(),
        discovery.discover_web_presenters(),
        return_exceptions=True,
    )
    hd_found = hd_scan.get("found", []) if isinstance(hd_scan, dict) else []
    wp_found = wp_scan.get("found", []) if isinstance(wp_scan, dict) else []
    for result, name in ((hd_scan, "HyperDeck"), (wp_scan, "Web Presenter")):
        if isinstance(result, BaseException):
            logger.warning("Stagewire %s discovery failed: %s", name, type(result).__name__)

    devices: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for raw_ip in hd_found:
        ip = str(raw_ip)
        info: dict[str, Any] = {}
        try:
            info = parse_hyperdeck_response(await send_hyperdeck_command(ip, "device info"))
        except Exception:
            logger.debug("HyperDeck at %s did not answer device info", ip)
        ids = _identifiers(ip, info)
        model = str(info.get("model") or "Unknown").strip() or "Unknown"
        device_id = _device_id("hyperdeck", ids, ip)
        if device_id in seen_ids:
            continue
        seen_ids.add(device_id)
        devices.append(
            {
                "id": device_id,
                "type": "hyperdeck",
                "ip": ip,
                "port": HYPERDECK_PORT,
                "identifiers": ids,
                "model": model,
                "capabilities": _hyperdeck_capabilities(model),
                "last_seen": _utc_now(),
            }
        )

    for item in wp_found:
        if not isinstance(item, dict):
            continue
        ip = str(item.get("ip") or "")
        if not ip:
            continue
        ids = _identifiers(ip, item)
        device_id = _device_id("webpresenter", ids, ip)
        if device_id in seen_ids:
            continue
        seen_ids.add(device_id)
        devices.append(
            {
                "id": device_id,
                "type": "web_presenter",
                "ip": ip,
                "port": WP_PORT,
                "identifiers": ids,
                "model": str(item.get("model") or "Unknown").strip() or "Unknown",
                # These are the protocol features this integration can use; Web
                # Presenter does not advertise a richer capability list.
                "capabilities": ["streaming", "rtmp", "srt", "stream-settings"],
                "last_seen": _utc_now(),
            }
        )

    return {"devices": devices, "scanned_at": _utc_now()}


# --- Live state ------------------------------------------------------------


@router.get("/state")
async def get_state() -> dict[str, Any]:
    """Summarise the two daemons' live caches without touching any device.

    Only allow-listed fields are copied out of the caches, so a secret that ever
    lands in a cache entry cannot leak through this endpoint. Fields the current
    hardware/protocol does not report (dropped frames, disk health, remaining
    recording time) are present with a ``None`` value rather than omitted.
    """
    loaded_config = core_daemon._load_runtime_config()
    config = loaded_config if isinstance(loaded_config, dict) else {}
    devices: list[dict[str, Any]] = []

    hyperdecks = config.get("hyperdecks") or {}
    if isinstance(hyperdecks, dict):
        for name, value in hyperdecks.items():
            host, _port = parse_deck_host_port(value)
            if not host:
                continue
            state = core_daemon.global_deck_state_cache.get(host, {})
            transport = state.get("transport_status") or state.get("status") or "Configured"
            devices.append(
                {
                    "id": f"hyperdeck:{host}",
                    "type": "hyperdeck",
                    "ip": host,
                    "name": str(name),
                    "connected": bool(state.get("connected", False)),
                    "transport_state": str(transport),
                    "remaining_recording_seconds": _remaining_seconds(
                        state.get("remaining_recording_seconds", state.get("remaining_time"))
                    ),
                    "disk_health": state.get("disk_health"),
                    "transfer_progress": (
                        _optional_number(state.get("progress")) if state.get("is_transferring") else None
                    ),
                }
            )

    for presenter in wp_daemon._enumerate_presenters(config):
        host = str(presenter.get("host") or "")
        if not host:
            continue
        state = wp_daemon.global_presenter_state_cache.get(host, {})
        devices.append(
            {
                "id": f"webpresenter:{host}",
                "type": "web_presenter",
                "ip": host,
                "name": str(presenter.get("name") or ""),
                "connected": bool(state.get("connected", False)),
                "stream_status": str(state.get("status") or "Unknown"),
                "streaming": bool(state.get("streaming", False)),
                "bitrate": str(state.get("bitrate") or "0"),
                # The current Web Presenter protocol/poll does not expose dropped
                # frames; keep the key so consumers have a stable shape.
                "dropped_frames": _optional_number(state.get("dropped_frames")),
            }
        )

    return {"devices": devices, "snapshot_at": _utc_now()}


# --- Streaming profiles ----------------------------------------------------


@router.get("/streaming-profiles")
async def get_streaming_profiles() -> dict[str, Any]:
    """List streaming destinations with all secret material replaced by flags."""
    return {"profiles": [_redacted_profile(slot, profile) for slot, profile in enumerate(_load_profiles())]}


@router.put("/streaming-profiles/{slot}")
async def put_streaming_profile(slot: int, payload: StreamingProfileUpdate) -> dict[str, Any]:
    """Create or partially update the profile at positional index ``slot``.

    Secrets are written verbatim to ``stream_profiles.json`` (so the existing
    Web Presenter apply engine can use them) but the response is redacted.
    """
    if slot < 0:
        raise HTTPException(status_code=400, detail="slot must be a non-negative integer")
    profiles = _load_profiles()
    if slot > len(profiles):
        raise HTTPException(status_code=404, detail="Streaming profile slot not found")

    previous = profiles[slot] if slot < len(profiles) else {}
    settings = dict(previous.get("settings") or {}) if isinstance(previous.get("settings"), dict) else {}
    updates = payload.model_dump(exclude_unset=True)

    # Callers may use the generic URL names for either transport; map them to
    # the keys build_wp_device_settings() actually reads.
    protocol = str(updates.get("protocol") or settings.get("protocol") or "rtmp").lower()
    if "primary_url" in updates:
        updates["srt_primary" if protocol == "srt" else "primary_url"] = updates.pop("primary_url")
    if "backup_url" in updates:
        updates["srt_backup" if protocol == "srt" else "backup_url"] = updates.pop("backup_url")

    for key, value in updates.items():
        settings[key] = "" if value is None else value
    settings.setdefault("protocol", "rtmp")
    settings.setdefault("active_slot", "primary")

    name = str(updates.get("name") or previous.get("name") or "").strip() or f"slot_{slot}"
    profile = {"name": name, "settings": settings}
    if slot < len(profiles):
        profiles[slot] = profile
    else:
        profiles.append(profile)
    atomic_json_write(STREAM_PROFILES_FILE, profiles)

    # Never log the payload (or the name, which a caller could abuse to smuggle
    # a secret) - the slot is the only safe identifier here.
    logger.info("Updated Stagewire streaming profile slot %s", slot)
    return {"status": "ok", "profile": _redacted_profile(slot, profile)}


# --- Label hand-off --------------------------------------------------------


@router.post("/sync/labels")
async def sync_labels(payload: LabelsSyncPayload) -> dict[str, Any]:
    """Store source labels / MultiView metadata for later use.

    Intentionally passive: nothing is pushed to a device here. Stagewire can
    post its label map once and other consumers can read it back from
    ``stagewire_labels.json`` without giving this API device-control powers.
    """
    labels = [item.model_dump() for item in payload.labels]
    atomic_json_write(
        STAGEWIRE_LABELS_FILE,
        {"labels": labels, "updated_at": _utc_now()},
    )
    logger.info("Stored %d Stagewire source labels", len(labels))
    return {"status": "ok", "count": len(labels)}


@router.get("/sync/labels")
async def get_sync_labels() -> dict[str, Any]:
    """Read back the last posted label map so a Link utility can detect edits.

    Without this, a change made to the stored labels (by another Stagewire push
    or by an operator editing the JSON) is invisible to the link, and the
    post-sync "sync back?" flow has nothing to compare against. The payload is
    plain metadata: no secret material is stored alongside it.
    """
    try:
        data = json.loads(Path(STAGEWIRE_LABELS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"labels": [], "updated_at": None}
    labels = data.get("labels") if isinstance(data, dict) else None
    return {
        "labels": labels if isinstance(labels, list) else [],
        "updated_at": data.get("updated_at") if isinstance(data, dict) else None,
    }
