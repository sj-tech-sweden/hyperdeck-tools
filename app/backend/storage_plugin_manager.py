import ast
import asyncio
import importlib.util
import json
import logging
import os
import re
import threading
from typing import Any

from app.backend.paths import data_path, program_path
from app.backend.utils import atomic_json_write, describe_error

logger = logging.getLogger(__name__)

STORAGE_PLUGINS_DIR = program_path("backend", "plugins", "storage")
CONFIG_FILE = data_path("config.json")

_storage_plugin_cache: dict[str, Any] = {}
_storage_plugin_cache_lock = threading.Lock()


def discover_storage_plugins() -> list[dict[str, Any]]:
    """Scan the storage plugins directory for available plugins and return manifests."""
    if not os.path.exists(STORAGE_PLUGINS_DIR):
        return []

    plugins = []
    for filename in sorted(os.listdir(STORAGE_PLUGINS_DIR), key=str.lower):
        if not filename.endswith(".py") or filename.startswith("__"):
            continue
        plugin_name = filename[:-3]
        manifest = read_storage_plugin_manifest(plugin_name)
        if manifest:
            plugins.append(manifest)
    return plugins


def read_storage_plugin_manifest(plugin_name: str) -> dict[str, Any] | None:
    """Parse a storage plugin's manifest from module-level variables using AST."""
    plugin_path = os.path.join(STORAGE_PLUGINS_DIR, f"{plugin_name}.py")
    if not os.path.exists(plugin_path):
        return None

    try:
        with open(plugin_path, "r", encoding="utf-8") as f:
            source = f.read()
        tree = ast.parse(source, filename=plugin_path)
    except Exception:
        return None

    manifest: dict[str, Any] = {"name": plugin_name, "storage_type": plugin_name}

    for node in ast.iter_child_nodes(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not isinstance(target, ast.Name):
                continue
            is_str_const = (
                isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            )
            if target.id == "PLUGIN_LABEL" and is_str_const:
                manifest["label"] = node.value.value
            elif target.id == "PLUGIN_DESCRIPTION" and is_str_const:
                manifest["description"] = node.value.value
            elif target.id == "PLUGIN_STORAGE_TYPE" and is_str_const:
                manifest["storage_type"] = node.value.value
            elif target.id == "PLUGIN_CONFIG_FIELDS" and isinstance(node.value, (ast.List, ast.Tuple)):
                manifest["config_fields"] = _parse_config_fields_ast(node.value)

    manifest.setdefault("label", plugin_name.replace("_", " ").title())
    manifest.setdefault("description", "No description provided.")
    manifest.setdefault("config_fields", [])

    has_send = False
    has_test = False
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "send_file":
                has_send = True
            elif node.name == "test_connection":
                has_test = True
    manifest["enabled"] = has_send and has_test

    return manifest


def _parse_config_fields_ast(node: ast.List | ast.Tuple) -> list[dict[str, Any]]:
    """Parse a list of config field dicts from AST nodes."""
    fields = []
    for elem in node.elts:
        if not isinstance(elem, ast.Dict):
            continue
        field: dict[str, Any] = {}
        for i, key in enumerate(elem.keys):
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                val_node = elem.values[i]
                if isinstance(val_node, ast.Constant):
                    field[key.value] = val_node.value
                elif isinstance(val_node, ast.Name) and val_node.id == "True":
                    field[key.value] = True
                elif isinstance(val_node, ast.Name) and val_node.id == "False":
                    field[key.value] = False
        if field.get("key"):
            field.setdefault("label", field["key"])
            field.setdefault("type", "text")
            field.setdefault("required", False)
            field.setdefault("default", "")
            fields.append(field)
    return fields


# Shown instead of a saved password. Sending it back means "keep the saved one".
SECRET_MASK = "********"
# The fields that decide which server a password is sent to.
_ADDRESS_KEYS = ("server_url", "endpoint_url", "server")
_SECRET_KEY_PATTERN = re.compile(r"password|passphrase|secret|token", re.IGNORECASE)


def _secret_keys(plugin_type: str, config: dict[str, Any]) -> set[str]:
    """Return which fields are secret, by manifest and, for unknown fields, by name."""
    keys = {key for key in config if _SECRET_KEY_PATTERN.search(key)}
    if re.fullmatch(r"[a-zA-Z0-9_]+", plugin_type):
        manifest = read_storage_plugin_manifest(plugin_type) or {}
        keys.update(f["key"] for f in manifest.get("config_fields", []) if f["type"] == "password")
    return keys


def mask_destination_secrets(dest: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a storage destination that is safe to send to a browser."""
    config = dict(dest.get("config") or {})
    for key in _secret_keys(str(dest.get("plugin_type", "")), config):
        if config.get(key):
            config[key] = SECRET_MASK
    return {**dest, "config": config}


def restore_saved_secrets(plugin_type: str, config: Any, saved: dict[str, Any] | None) -> dict[str, Any]:
    """Return *config* with every masked value replaced by the saved one.

    Raises ValueError if the storage has another address than the saved one, because the saved password
    would then be sent to a server that it was never meant for.
    """
    config = dict(config or {})
    saved_config = (saved.get("config") or {}) if saved and saved.get("plugin_type") == plugin_type else {}
    if SECRET_MASK in config.values() and any(
        str(config.get(key) or "").strip().rstrip("/") != str(saved_config.get(key) or "").strip().rstrip("/")
        for key in _ADDRESS_KEYS
        if key in config or key in saved_config
    ):
        raise ValueError("Enter the password again, because the address was changed.")
    return {
        key: saved_config.get(key, "") if value == SECRET_MASK else value
        for key, value in config.items()
    }


def load_storage_plugin_module(storage_type: str):
    """Dynamically load a storage plugin module by type name."""
    with _storage_plugin_cache_lock:
        if storage_type in _storage_plugin_cache:
            return _storage_plugin_cache[storage_type]

    if not re.fullmatch(r"[a-zA-Z0-9_]+", storage_type):
        raise ValueError(f"Invalid storage plugin type: {storage_type}")

    plugin_path = os.path.join(STORAGE_PLUGINS_DIR, f"{storage_type}.py")
    if not os.path.exists(plugin_path):
        raise FileNotFoundError(f"Storage plugin not found: {storage_type}")

    spec = importlib.util.spec_from_file_location(storage_type, plugin_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load storage plugin: {storage_type}")

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with _storage_plugin_cache_lock:
        _storage_plugin_cache[storage_type] = module
    return module


def test_storage_connection(storage_type: str, config: dict[str, Any]) -> dict[str, Any]:
    """Test a storage plugin connection. Returns {"ok": bool, "message": str}."""
    module = load_storage_plugin_module(storage_type)
    if not hasattr(module, "test_connection"):
        return {"ok": False, "message": "Plugin does not implement test_connection()."}
    try:
        result = module.test_connection(config)
        if isinstance(result, dict):
            return {"ok": bool(result.get("ok", False)), "message": str(result.get("message", ""))}
        return {"ok": bool(result), "message": ""}
    except Exception as e:
        return {"ok": False, "message": str(e)}


def send_file_to_storage(
    storage_type: str,
    local_path: str,
    remote_name: str,
    config: dict[str, Any],
) -> None:
    """Send a file to a storage backend. Raises an error that says why if it does not succeed."""
    module = load_storage_plugin_module(storage_type)
    if not hasattr(module, "send_file"):
        raise AttributeError(f"Plugin {storage_type} does not implement send_file().")
    if not os.path.exists(local_path):
        raise FileNotFoundError(f"The file was not found: {local_path}")
    if not module.send_file(local_path, remote_name, config):
        raise RuntimeError("The storage did not accept the file. The log can have more details.")
    logger.info("Storage upload OK: %s -> %s", remote_name, storage_type)


# --- Transfer Queue ---

QUEUE_FILE = data_path("storage_queue.json")
# How long to wait before each new attempt. A share or an internet connection is often back soon.
RETRY_SECONDS = (30, 300)


class StorageTransferQueue:
    """Uploads to one destination. What is not uploaded yet is kept in a file, for the next start."""

    def __init__(self, dest_id: str, max_concurrent: int = 1):
        self.dest_id = dest_id
        self._max_concurrent = max(1, max_concurrent)
        self._semaphore = asyncio.Semaphore(self._max_concurrent)
        self._tasks: set[asyncio.Task] = set()
        # Each is {"local_path", "remote_name", "state"}, with "pending", "active" or "failed" as state.
        # A failed one also has "error".
        self._unfinished: list[dict[str, str]] = []
        self._completed: int = 0

    @property
    def max_concurrent(self) -> int:
        return self._max_concurrent

    @max_concurrent.setter
    def max_concurrent(self, value: int) -> None:
        value = max(1, value)
        if value != self._max_concurrent:
            self._max_concurrent = value
            self._semaphore = asyncio.Semaphore(value)

    def _count(self, state: str) -> int:
        return sum(1 for item in self._unfinished if item["state"] == state)

    def get_status(self) -> dict[str, Any]:
        return {
            "pending": self._count("pending"),
            "active": self._count("active"),
            "completed": self._completed,
            "failed": self._count("failed"),
            "failures": [
                {"file": item["remote_name"], "reason": item.get("error", "")}
                for item in self._unfinished
                if item["state"] == "failed"
            ],
        }

    def unfinished_files(self) -> list[dict[str, str]]:
        return [{"local_path": i["local_path"], "remote_name": i["remote_name"]} for i in self._unfinished]

    def queue_transfer(self, local_path: str, remote_name: str) -> None:
        """Add an upload and start it in the background."""
        item = {"local_path": local_path, "remote_name": remote_name, "state": "pending"}
        self._unfinished.append(item)
        self._start(item)

    def retry_failed(self) -> int:
        """Try the failed uploads again. Returns how many there were."""
        failed = [item for item in self._unfinished if item["state"] == "failed"]
        for item in failed:
            self._start(item)
        return len(failed)

    def forget_failed(self) -> int:
        """Give up the failed uploads. Returns how many there were."""
        failed = [item for item in self._unfinished if item["state"] == "failed"]
        for item in failed:
            self._unfinished.remove(item)
        _save_queues()
        return len(failed)

    def _start(self, item: dict[str, str]) -> None:
        item["state"] = "pending"
        _save_queues()
        # The event loop only keeps weak references to tasks, so hold on to them here.
        task = asyncio.create_task(self._upload(item))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _upload(self, item: dict[str, str]) -> None:
        for wait in (0, *RETRY_SECONDS):
            await asyncio.sleep(wait)
            async with self._semaphore:
                item["state"] = "active"
                error = await asyncio.to_thread(self._send, item)
                item["state"] = "pending"
            if not error:
                self._unfinished.remove(item)
                self._completed += 1
                _save_queues()
                return
        item.update(state="failed", error=error)

    def _send(self, item: dict[str, str]) -> str:
        """Upload a file. Returns why it failed, or an empty text."""
        # Read the settings each time, because a failed upload is often followed by a new password.
        dest = next((d for d in load_storage_destinations() if d.get("id") == self.dest_id), None)
        if not dest:
            return "The storage is no longer in the settings."
        plugin_type, config = dest.get("plugin_type", ""), dest.get("config", {})
        try:
            send_file_to_storage(plugin_type, item["local_path"], item["remote_name"], config)
            return ""
        except Exception as exc:
            logger.exception("Upload of %s to %s failed", item["remote_name"], plugin_type)
            if isinstance(exc, FileNotFoundError):
                return str(exc)
            # The connection test explains the usual problems better than the libraries do.
            test = test_storage_connection(plugin_type, config)
            return (not test["ok"] and test["message"]) or describe_error(exc)


def _save_queues() -> None:
    waiting = {dest_id: files for dest_id, q in _queue_registry.items() if (files := q.unfinished_files())}
    try:
        atomic_json_write(QUEUE_FILE, waiting)
    except OSError as exc:
        logger.warning("Could not save the upload queue: %s", exc)


def resume_unfinished_uploads() -> None:
    """Continue with the uploads that were waiting when the program stopped."""
    try:
        with open(QUEUE_FILE, encoding="utf-8") as f:
            waiting = json.load(f)
    except (OSError, ValueError):
        return
    for dest in load_storage_destinations():
        for item in waiting.get(dest.get("id"), []):
            # Also when the file is missing: its drive may not be connected yet, and the upload is tried again later.
            get_or_create_queue(dest["id"], dest.get("max_concurrent", 1)).queue_transfer(
                item["local_path"], item["remote_name"]
            )


# Global queue registry: dest_id -> StorageTransferQueue
_queue_registry: dict[str, StorageTransferQueue] = {}


def get_or_create_queue(dest_id: str, max_concurrent: int = 1) -> StorageTransferQueue:
    """Get or create a transfer queue for a storage destination."""
    if dest_id not in _queue_registry:
        _queue_registry[dest_id] = StorageTransferQueue(dest_id, max_concurrent)
    queue = _queue_registry[dest_id]
    queue.max_concurrent = max_concurrent
    return queue


def get_all_queue_status() -> dict[str, dict[str, Any]]:
    """Return status of all queues."""
    return {dest_id: queue.get_status() for dest_id, queue in _queue_registry.items()}


def load_storage_destinations() -> list[dict[str, Any]]:
    """Load configured storage destinations from config.json."""
    if not os.path.exists(CONFIG_FILE):
        return []
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            config = json.load(f) or {}
        return config.get("storage_destinations", [])
    except Exception:
        return []


def get_enabled_storage_destinations() -> list[dict[str, Any]]:
    """Return only enabled storage destinations."""
    return [d for d in load_storage_destinations() if d.get("enabled", True)]
