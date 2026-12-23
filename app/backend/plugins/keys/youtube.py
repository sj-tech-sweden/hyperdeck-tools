"""YouTube Live stream key plugin.

Fetches the stream key of the live broadcast, or of the upcoming one that starts
closest to now, from the YouTube Live API using OAuth2 credentials.
Credentials can be configured via the web UI or environment variables.
"""

import json
import os
from datetime import datetime, timezone
from typing import Any

from app.backend.paths import data_path

PLUGIN_LABEL = "YouTube Live"
PLUGIN_DESCRIPTION = "Fetch stream keys from YouTube Live API"

YOUTUBE_CONFIG_FILE = data_path("youtube_config.json")


def _load_credentials() -> dict:
    """Load credentials from config file or environment variables."""
    # Try config file first
    if os.path.exists(YOUTUBE_CONFIG_FILE):
        try:
            with open(YOUTUBE_CONFIG_FILE, "r", encoding="utf-8") as f:
                config = json.load(f)
            if config.get("client_id") and config.get("client_secret"):
                return config
        except Exception:
            pass

    # Fall back to environment variables
    return {
        "client_id": os.environ.get("YOUTUBE_CLIENT_ID", ""),
        "client_secret": os.environ.get("YOUTUBE_CLIENT_SECRET", ""),
        "refresh_token": os.environ.get("YOUTUBE_REFRESH_TOKEN", ""),
    }


def _error(event_id: str, message: str) -> dict:
    return {
        "event_id": event_id,
        "error": message,
        "primary_url": "",
        "primary_key": "",
        "backup_url": "",
        "backup_key": "",
    }


def _start_time(broadcast: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(broadcast["snippet"]["scheduledStartTime"])
    except (KeyError, TypeError, ValueError):
        return None


def _seconds_from_now(broadcast: dict) -> float:
    """Return how far the planned start is from now, before or after.

    YouTube keeps listing planned broadcasts that never started, so the earliest
    one is often an old one.
    """
    start = _start_time(broadcast)
    return abs((start - datetime.now(timezone.utc)).total_seconds()) if start else float("inf")


async def _list(client: Any, resource: str, params: dict) -> list[dict]:
    response = await client.get(f"https://www.googleapis.com/youtube/v3/{resource}", params=params)
    data = response.json()
    if "error" in data:
        raise RuntimeError(f"YouTube refused the request: {data['error'].get('message', 'Unknown error')}")
    return data.get("items", [])


async def _find_broadcast(client: Any) -> dict | None:
    """Return the live broadcast, or else the upcoming one that starts closest to now."""
    for status in ("active", "upcoming"):
        broadcasts = await _list(
            client,
            "liveBroadcasts",
            {"part": "snippet,contentDetails", "broadcastStatus": status, "maxResults": 50},
        )
        # Without a bound stream there is no key yet.
        ready = [b for b in broadcasts if b.get("contentDetails", {}).get("boundStreamId")]
        if ready:
            return {**min(ready, key=_seconds_from_now), "is_live": status == "active"}
    return None


async def fetch_keys(event_id: str = "", **kwargs) -> dict:
    """Fetch the stream key of the live broadcast, or of the next upcoming one."""
    creds = _load_credentials()
    client_id = creds.get("client_id", "")
    client_secret = creds.get("client_secret", "")
    refresh_token = creds.get("refresh_token", "")

    if not all([client_id, client_secret, refresh_token]):
        return _error(
            event_id,
            "YouTube OAuth2 credentials not configured. "
            "Set YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, "
            "and YOUTUBE_REFRESH_TOKEN environment variables.",
        )

    try:
        import httpx

        async with httpx.AsyncClient(timeout=10) as client:
            token_resp = await client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                },
            )
            token_data = token_resp.json()
            access_token = token_data.get("access_token", "")
            if not access_token:
                reason = token_data.get("error_description", "Unknown error")
                return _error(event_id, f"Failed to get access token: {reason}")
            client.headers["Authorization"] = f"Bearer {access_token}"

            broadcast = await _find_broadcast(client)
            if not broadcast:
                return _error(
                    event_id,
                    "No live or upcoming YouTube broadcast with a stream key found. Create one in YouTube Studio.",
                )

            stream_id = broadcast["contentDetails"]["boundStreamId"]
            streams = await _list(client, "liveStreams", {"part": "cdn", "id": stream_id})
            if not streams:
                return _error(event_id, "Stream details not found.")

        ingestion_info = streams[0].get("cdn", {}).get("ingestionInfo", {})
        return {
            "event_id": event_id,
            "primary_url": ingestion_info.get("ingestionAddress", ""),
            "primary_key": ingestion_info.get("streamName", ""),
            "backup_url": ingestion_info.get("backupIngestionAddress", ""),
            "backup_key": ingestion_info.get("streamName", ""),
            # Shown to the user, so that keys for the wrong broadcast are noticed.
            "broadcast": {
                "title": broadcast.get("snippet", {}).get("title", ""),
                "start_time": broadcast.get("snippet", {}).get("scheduledStartTime", ""),
                "is_live": broadcast["is_live"],
            },
        }
    except ImportError:
        return _error(event_id, "httpx library not installed. Install with: pip install httpx")
    except Exception as e:
        return _error(event_id, str(e))
