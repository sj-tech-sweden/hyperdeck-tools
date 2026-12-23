"""Lightweight audit log for Web Presenter device changes.

Writes one JSON object per line to ``wp_apply_log.jsonl`` in the data folder.
Used to keep a timestamped trail of what settings were pushed to which device,
which is invaluable when debugging on a live broadcast. Stream keys and passwords
are never written.
"""
import json
import logging
import os
import re
import threading
from datetime import datetime, timezone
from typing import Any

from app.backend.paths import data_path

logger = logging.getLogger(__name__)

AUDIT_LOG = data_path("wp_apply_log.jsonl")
_lock = threading.Lock()

REDACTED = "[hidden]"
_SECRET_KEY_PATTERN = re.compile(r"key|pass|secret|token", re.IGNORECASE)
_SECRET_URL_PATTERN = re.compile(r"((?:passphrase|password|key|token)=)[^&\s\"']+", re.IGNORECASE)


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: REDACTED if v and _SECRET_KEY_PATTERN.search(str(k)) else _redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        return _SECRET_URL_PATTERN.sub(rf"\1{REDACTED}", value)
    return value


def redact_existing_log() -> None:
    """Remove stream keys that earlier versions wrote to the log."""
    try:
        with _lock:
            with open(AUDIT_LOG, encoding="utf-8") as f:
                old = f.read()
            lines = []
            for line in old.splitlines():
                try:
                    lines.append(json.dumps(_redact(json.loads(line)), ensure_ascii=False) + "\n")
                except ValueError:
                    continue  # An unreadable line may hold part of a key.
            new = "".join(lines)
            if new != old:
                tmp_path = f"{AUDIT_LOG}.tmp"
                with open(tmp_path, "w", encoding="utf-8", opener=_private_opener) as f:
                    f.write(new)
                os.replace(tmp_path, AUDIT_LOG)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("Could not remove stream keys from %s: %s", AUDIT_LOG, exc)


def _private_opener(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def log_wp_apply(
    host: str,
    action: str,
    details: dict | None = None,
    status: str = "ok",
    error: str | None = None,
) -> None:
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "host": host,
        "action": action,
        "status": status,
        "details": _redact(details or {}),
    }
    if error is not None:
        entry["error"] = _redact(str(error))
    try:
        with _lock:
            with open(AUDIT_LOG, "a", encoding="utf-8", opener=_private_opener) as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass
