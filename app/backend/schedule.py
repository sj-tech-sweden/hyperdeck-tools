"""The events in ``schedule.json``: their form, and how both services save them."""

import json
from typing import Any

from app.backend.config_store import file_lock
from app.backend.utils import atomic_json_write

SLATE_SETTING_KEYS: tuple[str, ...] = (
    "reel",
    "scene id",
    "shot type",
    "take",
    "take scenario",
    "take auto inc",
    "good take",
    "environment",
    "day night",
    "project name",
    "camera",
    "director",
    "camera operator",
)


def sanitize_slate_settings(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    clean: dict[str, str] = {}
    for key, value in raw.items():
        key_clean = str(key or "").strip().lower()
        if key_clean not in SLATE_SETTING_KEYS:
            continue
        value_clean = str(value or "").strip()
        if value_clean:
            clean[key_clean] = value_clean
    return clean


def normalize_schedule_item(raw: dict[str, Any], index: int) -> dict[str, Any]:
    start_time = str(raw.get("start_time") or "").strip()
    stage = str(raw.get("stage") or "").strip()
    item_id = str(raw.get("id") or raw.get("start_time") or f"event_{index + 1:03d}").strip()
    title = str(raw.get("planned_title") or raw.get("title") or raw.get("original_name") or item_id).strip()
    if not title:
        title = item_id
    normalized_item: dict[str, Any] = {
        "id": item_id or f"event_{index + 1:03d}",
        "planned_title": title,
    }
    if start_time:
        normalized_item["start_time"] = start_time
    if stage:
        normalized_item["stage"] = stage
    slate_metadata = sanitize_slate_settings(raw.get("slate_metadata", {}))
    if slate_metadata:
        normalized_item["slate_metadata"] = slate_metadata
    for field in (
        "protocol",
        "quality",
        "video_mode",
        "primary_url",
        "primary_key",
        "backup_url",
        "backup_key",
        "stream_profile",
        "platform",
    ):
        value = raw.get(field)
        if isinstance(value, str):
            normalized_item[field] = value
    return normalized_item


def normalize_schedule_payload(data: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(data):
        if isinstance(item, dict):
            normalized.append(normalize_schedule_item(item, idx))
    # The active event is found by its ID, so two events must not share one.
    used: set[str] = set()
    for item in normalized:
        base, number = item["id"], 2
        while item["id"] in used:
            item["id"] = f"{base}_{number}"
            number += 1
        used.add(item["id"])
    return normalized


def load_schedule(path: str) -> list[dict[str, Any]]:
    """Return the saved events. The page tells it when the file is damaged."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f) or []
    except (OSError, ValueError):
        return []


def save_schedule(
    path: str, events: list[dict[str, Any]], base: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Save the events. Returns them, and whether there are changes by others among them.

    *base* is the schedule that the sender started from. With it, only what the sender changed is changed, so that
    what others saved in the meantime is kept. Without it, the events replace the whole schedule.
    """
    mine = events = normalize_schedule_payload(events)
    with file_lock(path):
        if base is not None:
            merged = merge_schedules(normalize_schedule_payload(base), mine, load_schedule(path))
            events = normalize_schedule_payload(merged)
        atomic_json_write(path, events)
    return {"events": events, "changed_by_others": events != mine}


def merge_schedules(
    base: list[dict[str, Any]], mine: list[dict[str, Any]], saved: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Apply the changes between *base* and *mine* to *saved*."""
    saved = normalize_schedule_payload(saved)
    base_by_id = {event["id"]: event for event in base}
    saved_by_id = {event["id"]: event for event in saved}

    # Two people can each add an event with the same ID. Both are kept.
    mine = [dict(event) for event in mine]
    taken = {*base_by_id, *saved_by_id, *(event["id"] for event in mine)}
    for event in mine:
        event_id = event["id"]
        if event_id not in base_by_id and saved_by_id.get(event_id, event) != event:
            number = 2
            while f"{event_id}_{number}" in taken:
                number += 1
            event["id"] = f"{event_id}_{number}"
            taken.add(event["id"])

    merged: dict[str, dict[str, Any]] = {}
    for event in mine:
        event_id = event["id"]
        if event_id in saved_by_id:
            merged[event_id] = _merge_fields(base_by_id.get(event_id, {}), event, saved_by_id[event_id])
        elif base_by_id.get(event_id) != event:
            # New, or removed by someone else while it was changed here.
            merged[event_id] = event
    for event_id, event in saved_by_id.items():
        if event_id not in base_by_id:
            merged.setdefault(event_id, event)

    mine_order = [event["id"] for event in mine]
    saved_order = list(saved_by_id)
    mine_known = [event_id for event_id in mine_order if event_id in base_by_id]
    moved_here = mine_known != [event_id for event_id in base_by_id if event_id in mine_known]
    order = _merge_order(mine_order, saved_order) if moved_here else _merge_order(saved_order, mine_order)
    return [merged[event_id] for event_id in order if event_id in merged]


def _merge_fields(base: dict[str, Any], mine: dict[str, Any], saved: dict[str, Any]) -> dict[str, Any]:
    result = dict(saved)
    for key in {**base, **mine}:
        before, after = base.get(key), mine.get(key)
        if isinstance(before or after, dict):
            result[key] = _merge_fields(before or {}, after or {}, saved.get(key) or {})
        elif (before or "") != (after or ""):
            result[key] = after or ""
    return result


def _merge_order(first: list[str], second: list[str]) -> list[str]:
    """Return the IDs in the order of *first*. Those only in *second* follow the one that is before them there."""
    order = list(first)
    position = 0
    for event_id in second:
        if event_id in order:
            position = order.index(event_id) + 1
        else:
            order.insert(position, event_id)
            position += 1
    return order


def read_schedule_request(payload: list[dict[str, Any]] | dict[str, Any]) -> tuple[list[Any], list[Any] | None]:
    """Read a request to save: a list of events, or ``{"events": [...], "base": [...]}``."""
    if isinstance(payload, list):
        return payload, None
    events, base = payload.get("events"), payload.get("base")
    if not isinstance(events, list) or not isinstance(base, list | None):
        raise ValueError("Send a list of events.")
    return events, base
