"""The stream profiles in ``stream_profiles.json``, which both services change.

A profile that came from Stagewire has a ``stagewire`` part. It says which destination of which job it is, and what
Stagewire last sent. A value that differs from what was sent has been changed here, so it is kept until the plan
changes too.
"""

import hashlib
import json
from collections.abc import Callable
from typing import Any

from app.backend.config_store import file_lock
from app.backend.utils import atomic_json_write

Profile = dict[str, Any]

# As the page and the devices spell them. In Stagewire the platform is typed by hand.
PLATFORMS = {name.lower(): name for name in ("Custom", "YouTube", "Twitch", "Facebook", "Restream.IO")}
PLATFORMS["restream"] = "Restream.IO"


def load_profiles(path: str) -> list[Profile]:
    """Return the saved profiles. The page tells it when the file is damaged."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    return [p for p in data if isinstance(p, dict)] if isinstance(data, list) else []


def update_profiles(path: str, change: Callable[[list[Profile]], None]) -> None:
    """Let *change* edit the list of profiles that is on disk now, and save it if it became different."""
    with file_lock(path):
        profiles = load_profiles(path)
        before = json.dumps(profiles)
        change(profiles)
        if json.dumps(profiles) != before:
            atomic_json_write(path, profiles)


def save_profile(profiles: list[Profile], name: str, settings: dict[str, Any]) -> None:
    for profile in profiles:
        if profile.get("name") == name:
            profile["settings"] = settings
            return
    profiles.append({"name": name, "settings": settings})


# --- Destinations from Stagewire ---------------------------------------------


def _planned(destination: dict[str, Any]) -> dict[str, str]:
    """Return a destination in Stagewire with the words that this app uses."""
    urls = {key: str(destination.get(key) or "").strip() for key in ("primary_url", "backup_url")}
    platform = str(destination.get("platform") or "").strip()
    known = PLATFORMS.get(platform.lower())
    if not known and any(urls.values()):
        known = "Custom"
    return {
        "protocol": "srt" if str(destination.get("protocol") or "").strip().lower() == "srt" else "rtmp",
        "platform": known or platform,
        "quality": str(destination.get("quality") or "").strip(),
        **urls,
    }


def _setting_key(field: str, protocol: str) -> str:
    if protocol == "srt":
        return {"primary_url": "srt_primary", "backup_url": "srt_backup"}.get(field, field)
    return field


def _current(settings: dict[str, Any]) -> dict[str, str]:
    """Return the settings of a profile in the same form as ``_planned``."""
    protocol = str(settings.get("protocol") or "rtmp").lower()
    fields = ("protocol", "platform", "quality", "primary_url", "backup_url")
    return {field: str(settings.get(_setting_key(field, protocol)) or "").strip() for field in fields} | {
        "protocol": protocol
    }


def _write_plan(settings: dict[str, Any], planned: dict[str, str], sent: dict[str, str]) -> None:
    """Take over what changed in the plan since it was last sent."""
    new_protocol = planned["protocol"] != sent.get("protocol")
    if new_protocol:
        settings["protocol"] = planned["protocol"]
    protocol = str(settings.get("protocol") or "rtmp").lower()
    for field, value in planned.items():
        if field != "protocol" and (value != sent.get(field) or new_protocol and field.endswith("_url")):
            settings[_setting_key(field, protocol)] = value


def _write_key(settings: dict[str, Any], key: str) -> None:
    # Stagewire has one key for each destination. It is used for both addresses, so that the backup works too.
    names = ("primary_key", "backup_key", "srt_passphrase", "srt_backup_passphrase")
    for name in names[2:] if settings.get("protocol") == "srt" else names[:2]:
        settings[name] = key


def _free_name(profiles: list[Profile], wanted: str) -> str:
    taken = {profile.get("name") for profile in profiles}
    name, number = wanted, 2
    while name in taken:
        name = f"{wanted} ({number})"
        number += 1
    return name


def merge_plan(profiles: list[Profile], job_id: str, devices: list[dict[str, Any]]) -> None:
    """Bring the profiles of a job up to date with its plan. Those that did not come from Stagewire are left alone."""
    remove_other_jobs(profiles, job_id)
    in_plan = set()
    for device in devices:
        device_id = str(device.get("device_id"))
        for destination in device.get("streaming") or []:
            slot = str(destination.get("slot") or "")
            in_plan.add((device_id, slot))
            planned = _planned(destination)
            key = str(destination.get("secret") or "")
            key_hash = hashlib.sha256(key.encode()).hexdigest() if key else ""
            profile = _find(profiles, job_id, device_id, slot)
            if profile is None:
                profile = {
                    "name": _free_name(profiles, f"{device.get('name') or 'Stagewire'} {slot}".strip()),
                    "settings": {"active_slot": "primary"},
                    "stagewire": {"job_id": job_id, "device_id": device_id, "slot": slot, "sent": {}, "key_hash": ""},
                }
                profiles.append(profile)
            origin = profile["stagewire"]
            settings = profile.setdefault("settings", {})
            protocol_before = settings.get("protocol")
            _write_plan(settings, planned, origin["sent"])
            if key and (key_hash != origin["key_hash"] or settings.get("protocol") != protocol_before):
                _write_key(settings, key)
                origin["key_hash"] = key_hash
            origin["sent"] = planned
    for profile in profiles:
        origin = profile.get("stagewire")
        if origin and (origin["device_id"], origin["slot"]) not in in_plan:
            # An event may still use it, so it stays as a profile of this app.
            del profile["stagewire"]


def _find(profiles: list[Profile], job_id: str, device_id: str, slot: str) -> Profile | None:
    for profile in profiles:
        origin = profile.get("stagewire") or {}
        if (origin.get("job_id"), origin.get("device_id"), origin.get("slot")) == (job_id, device_id, slot):
            return profile
    return None


def remove_other_jobs(profiles: list[Profile], job_id: str) -> None:
    """Remove the profiles that came from other jobs than *job_id*."""
    profiles[:] = [p for p in profiles if not p.get("stagewire") or p["stagewire"]["job_id"] == job_id]


def changes_made_here(profiles: list[Profile], job_id: str) -> dict[str, list[dict[str, str]]]:
    """Return what was changed in the profiles of a job, for each device. Keys are never among it."""
    changes: dict[str, list[dict[str, str]]] = {}
    for profile in profiles:
        origin = profile.get("stagewire")
        if not origin or origin["job_id"] != job_id:
            continue
        sent = origin["sent"]
        changed = {k: v for k, v in _current(profile.get("settings") or {}).items() if v != sent.get(k, "")}
        if changed:
            changes.setdefault(origin["device_id"], []).append({"slot": origin["slot"], **changed})
    return changes
