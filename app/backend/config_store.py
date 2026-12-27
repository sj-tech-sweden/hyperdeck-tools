"""Single read/modify/write path for ``config.json``.

The HyperDeck and Web Presenter services run as separate processes but share one
config file. Every change must therefore be applied to what is on disk *now*,
never to a copy that a process loaded earlier; otherwise one service silently
reverts the other's changes. ``update_config`` guarantees that by holding a lock
across processes while it re-reads, mutates and writes the file.
"""

import json
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from app.backend.paths import data_path
from app.backend.utils import atomic_json_write

_thread_lock = threading.Lock()


class ConfigUnreadableError(RuntimeError):
    """The config file exists but cannot be read, so it must not be overwritten."""


@contextmanager
def file_lock(path: str) -> Iterator[None]:
    """Let only one thread, in one of the two services, change the file at a time."""
    with _thread_lock, _process_lock(path):
        yield


@contextmanager
def _process_lock(path: str) -> Iterator[None]:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(f"{path}.lock", "a+b") as lock_file:
        if os.name == "nt":
            import msvcrt

            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def read_config(path: str) -> dict[str, Any]:
    """Return the config on disk, or an empty dict when there is none yet."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ConfigUnreadableError(f"Could not read {path}: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigUnreadableError(f"Could not read {path}: expected a JSON object")
    return data


def update_config(
    path: str,
    mutate: Callable[[dict[str, Any]], None],
    normalize: Callable[[dict[str, Any]], dict[str, Any]] = lambda config: config,
) -> dict[str, Any]:
    """Apply *mutate* to the current config on disk and return what was saved.

    *mutate* changes the dict in place. If it raises, nothing is written.
    """
    with file_lock(path):
        config = normalize(read_config(path))
        mutate(config)
        config = normalize(config)
        atomic_json_write(path, config)
        return config


def split_host_port(value: Any, default_port: int) -> tuple[str, int]:
    """Read a saved device address: an IP address, or ``{"ip": ..., "port": ...}``."""
    if isinstance(value, dict):
        return str(value.get("ip") or "").strip(), int(value.get("port") or default_port)
    return str(value or "").strip(), default_port


def configured_port(section: str, host: str, default_port: int) -> int:
    """Return the control port saved for *host*, or the default for devices that are not saved."""
    try:
        devices = read_config(data_path("config.json")).get(section)
    except ConfigUnreadableError:
        return default_port
    for value in (devices if isinstance(devices, dict) else {}).values():
        saved_host, port = split_host_port(value, default_port)
        if saved_host == str(host).strip():
            return port
    return default_port
