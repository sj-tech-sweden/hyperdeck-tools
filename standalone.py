#!/usr/bin/env python3
"""Entry point of the macOS and Windows downloads: both services in one program.

``run_both.py`` starts each service as a separate Python process, which a
packaged program cannot do.
"""

import asyncio
import contextlib
import os
import signal
import socket
import sys
from pathlib import Path

import uvicorn

APP_NAME = "HyperDeck Tools"


def _default_data_dir() -> Path:
    """Return a folder that survives replacing the program with a newer download."""
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / APP_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "hyperdeck-tools"


class _Server(uvicorn.Server):
    """A server that leaves signals to ``_serve``, because two of them run side by side."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


async def _serve(servers: list[_Server]) -> None:
    def _stop(*_args) -> None:
        for server in servers:
            server.should_exit = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, _stop)
    if sys.platform == "win32":
        signal.signal(signal.SIGBREAK, _stop)
    await asyncio.gather(*(server.serve() for server in servers))


def _check_port(host: str, port: int) -> None:
    with socket.socket() as probe:
        if sys.platform != "win32":
            # Otherwise a restart fails while old connections are still closing.
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))
        except OSError as exc:
            sys.exit(f"Port {port} cannot be used: {exc.strerror}. Is {APP_NAME} already running?")


def main() -> None:
    # The app reads these when it is imported, so set them first.
    data_dir = os.environ.setdefault("HYPERDECK_DATA_DIR", str(_default_data_dir()))
    os.environ.setdefault("HYPERDECK_LOG_DIR", os.path.join(data_dir, "logs"))
    host = os.environ.get("HYPERDECK_HOST") or "0.0.0.0"
    hd_port = int(os.environ.get("HYPERDECK_PORT") or 8008)
    wp_port = int(os.environ.get("WP_PORT") or 8009)
    for port in (hd_port, wp_port):
        _check_port(host, port)

    from app.backend import server, wp_server

    print(f"{APP_NAME} keeps its settings in {data_dir}")
    print(f"HyperDecks:     http://localhost:{hd_port}")
    print(f"Web Presenters: http://localhost:{wp_port}")
    print("Keep this window open. Press Ctrl+C to stop.\n", flush=True)
    # Pages keep a connection open for live updates, so do not wait for them.
    options = {"host": host, "log_level": "warning", "timeout_graceful_shutdown": 3}
    asyncio.run(
        _serve(
            [
                _Server(uvicorn.Config(server.app, port=hd_port, **options)),
                _Server(uvicorn.Config(wp_server.app, port=wp_port, **options)),
            ]
        )
    )


if __name__ == "__main__":
    try:
        main()
    except SystemExit as exc:
        # A window opened by double-clicking closes at once, so let the message be read.
        if exc.code and sys.platform == "win32" and sys.stdin and sys.stdin.isatty():
            print(exc.code)
            input("Press Enter to close this window.")
            sys.exit(1)
        raise
