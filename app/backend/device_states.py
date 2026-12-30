"""What every device does now.

The decks are watched by one service and the Web Presenters by the other, and each keeps what it sees in its own
memory. This asks the other service for its part.
"""

import logging
import os
from typing import Any

import httpx

from app.backend import auth, core_daemon, wp_daemon

logger = logging.getLogger(__name__)

States = dict[str, dict[str, Any]]


def _address(host_names: tuple[str, ...], port_names: tuple[str, ...], default_port: str) -> str:
    def _first(names: tuple[str, ...], default: str) -> str:
        return next((os.environ[name] for name in names if os.environ.get(name)), default)

    host = _first(host_names, "")
    if host in ("", "0.0.0.0", "::"):
        host = "127.0.0.1"
    return f"http://{f'[{host}]' if ':' in host else host}:{_first(port_names, default_port)}"


async def _ask(url: str) -> States:
    """Read the states from the other service, or nothing when it does not run."""
    try:
        cookies = {auth.COOKIE_NAME: auth.create_token("session", 60)}
        async with httpx.AsyncClient(trust_env=False, timeout=2, cookies=cookies) as client:
            response = await client.get(url)
            response.raise_for_status()
            states = response.json()
    except (httpx.HTTPError, ValueError, RuntimeError) as exc:
        logger.debug("The other service did not answer: %s", type(exc).__name__)
        return {}
    return states if isinstance(states, dict) else {}


async def device_states() -> tuple[States, States]:
    """Return the states of the decks and of the Web Presenters, by address."""
    decks: States = dict(core_daemon.global_deck_state_cache)
    presenters: States = dict(wp_daemon.global_presenter_state_cache)
    watches_decks = core_daemon._monitor_task is not None
    watches_presenters = wp_daemon._wp_monitor_task is not None
    if watches_presenters and not watches_decks:
        address = _address(("HD_HOST", "HYPERDECK_HOST"), ("HD_PORT", "HYPERDECK_PORT"), "8008")
        decks = await _ask(f"{address}/api/deck-states")
    elif watches_decks and not watches_presenters:
        presenters = await _ask(_address(("WP_HOST",), ("WP_PORT", "WP_HTTP_PORT"), "8009") + "/api/wp/state")
    return decks, presenters
