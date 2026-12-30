"""Shared utilities for the hyperdeck-tools backend."""

import errno
import glob
import json
import logging
import os
import shutil
import socket
import sys
import tempfile
import time
from logging.handlers import RotatingFileHandler
from typing import Any

from app.backend.paths import data_path, program_path

logger = logging.getLogger(__name__)

DEFAULT_LOG_DIR = "/var/log/hyperdeck-tools"
# A file that is still being copied has this at the end of its name.
PARTIAL_SUFFIX = ".part"


def setup_logging(service_name: str, default_log_dir: str = DEFAULT_LOG_DIR) -> None:
    """Also mirror root logging to a rotating file under a log directory.

    The directory is resolved in this order:
      1. ``HYPERDECK_LOG_DIR`` environment variable
      2. ``log_dir`` key in ``app/backend/config.json``
      3. ``default_log_dir`` (``/var/log/hyperdeck-tools``)

    If the directory cannot be created or written (e.g. no permissions, or a
    read-only test environment), file logging is skipped and a note is printed
    to stderr so startup is never blocked. The handler is idempotent, so
    calling this from multiple modules only ever adds one file handler.
    """
    root = logging.getLogger()
    for handler in root.handlers:
        if getattr(handler, "_hyperdeck_log_file", False):
            return

    log_dir = os.environ.get("HYPERDECK_LOG_DIR", "").strip()
    if not log_dir:
        try:
            with open(data_path("config.json"), encoding="utf-8") as fh:
                log_dir = json.load(fh).get("log_dir", "")
        except Exception:
            pass
    if not log_dir:
        log_dir = default_log_dir

    try:
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, f"{service_name}.log")
        file_handler = RotatingFileHandler(
            log_path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        file_handler._hyperdeck_log_file = True
        file_handler.setLevel(logging.INFO)
        file_handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        )
        root.addHandler(file_handler)
        # Raise the root level so app INFO logs are captured (never lower it).
        if root.level == logging.NOTSET or root.level > logging.INFO:
            root.setLevel(logging.INFO)
    except Exception as exc:  # pragma: no cover - best-effort only
        print(
            f"[logging] file logging unavailable at {log_dir}: {exc}",
            file=sys.stderr,
        )


def restrict_data_file_permissions() -> None:
    """Let only the service account read files that can hold passwords or stream keys.

    New JSON files are already private, because ``atomic_json_write`` starts from
    a private temporary file. This covers files written by earlier versions.
    """
    for name in (
        "active_stream.json",
        "auth.json",
        "config.json",
        "schedule.json",
        "stagewire.json",
        "stream_profiles.json",
        "wp_apply_log.jsonl",
        "wp_pending_changes.json",
        "youtube_config.json",
    ):
        path = data_path(name)
        try:
            os.chmod(path, 0o600)
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning("Could not restrict who can read %s: %s", path, exc)


def _keep_unreadable_file(path: str) -> None:
    """Move a damaged file aside instead of overwriting it, so that its contents can be repaired by hand."""
    try:
        with open(path, encoding="utf-8") as f:
            json.load(f)
    except OSError:
        pass
    except ValueError:
        kept = f"{path}.unreadable-{time.strftime('%Y%m%d-%H%M%S')}"
        os.replace(path, kept)
        logger.error("%s could not be read. It was kept as %s, and a new file was written.", path, kept)


def atomic_json_write(file_path: str, data: Any) -> None:
    """Write JSON data atomically using a temp file + rename."""
    dir_name = os.path.dirname(file_path) or "."
    os.makedirs(dir_name, exist_ok=True)
    _keep_unreadable_file(file_path)
    fd, tmp_path = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4)
        os.replace(tmp_path, file_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def damaged_data_files() -> list[str]:
    """Return the names of the data files that cannot be read. The app shows them as empty."""
    damaged = []
    for path in sorted(glob.glob(os.path.join(glob.escape(data_path("")), "*.json"))):
        try:
            with open(path, encoding="utf-8") as f:
                json.load(f)
        except ValueError:
            damaged.append(os.path.basename(path))
        except OSError:
            pass
    return damaged


def remove_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def copy_verified(source: str, target: str) -> None:
    """Copy a file under a temporary name, and give it its own name only when it is complete."""
    partial = target + PARTIAL_SUFFIX
    try:
        shutil.copy2(source, partial)
        if os.path.getsize(partial) != os.path.getsize(source):
            raise OSError("copy is incomplete")
        os.replace(partial, target)
    except Exception:
        remove_quietly(partial)
        raise


def app_version() -> str:
    """Return the released version, which release-please keeps in its manifest."""
    try:
        with open(program_path("..", ".release-please-manifest.json"), encoding="utf-8") as f:
            return str(json.load(f)["."])
    except (OSError, ValueError, KeyError):
        return ""


def service_info_script(service: str) -> str:
    """Tell the page which service sent it, its version, and on which ports both services listen."""
    env = os.environ.get
    info = {
        "service": service,
        "version": app_version(),
        "hyperdeckPort": env("HD_PORT") or env("HYPERDECK_PORT") or "8008",
        "webPresenterPort": env("WP_PORT") or env("WP_HTTP_PORT") or "8009",
        "damagedFiles": damaged_data_files(),
    }
    return f"window.HYPERDECK_TOOLS = {json.dumps(info)};\n"


def describe_error(exc: BaseException) -> str:
    """Say in plain words why a device or a file could not be reached."""
    if isinstance(exc, TimeoutError):
        return "It did not answer in time."
    if isinstance(exc, ConnectionRefusedError):
        return "It refused the connection."
    if isinstance(exc, ConnectionError):
        return "The connection was closed."
    if isinstance(exc, socket.gaierror):
        return "The address was not found."
    if isinstance(exc, OSError) and exc.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EHOSTDOWN):
        return "It cannot be reached on the network."
    if isinstance(exc, OSError) and exc.strerror:
        return f"{exc.strerror}."
    return str(exc)
