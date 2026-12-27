"""The form in which both services save the events in ``schedule.json``."""

from typing import Any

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
