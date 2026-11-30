"""Focused tests for the Stagewire integration API.

The tests never contact real devices: discovery scanners, device-info commands
and daemon caches are replaced with mocks/monkeypatched dicts.
"""

import json
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.backend import stagewire_integration as integration

TOKEN = "stagewire-test-token"
PREFIX = "/api/integration/stagewire"


@pytest.fixture()
def integration_client(monkeypatch, tmp_path):
    """A minimal app containing only the router under test."""
    monkeypatch.setenv(integration.TOKEN_ENV, TOKEN)
    monkeypatch.setattr(integration, "STREAM_PROFILES_FILE", str(tmp_path / "stream_profiles.json"))
    monkeypatch.setattr(integration, "STAGEWIRE_LABELS_FILE", str(tmp_path / "stagewire_labels.json"))
    app = FastAPI()
    app.include_router(integration.router)
    with TestClient(app) as client:
        yield client


@pytest.fixture()
def auth_headers():
    return {"Authorization": f"Bearer {TOKEN}"}


def test_routes_require_the_bearer_token(integration_client, monkeypatch):
    assert integration_client.get(f"{PREFIX}/state").status_code == 401
    assert integration_client.get(f"{PREFIX}/state", headers={"Authorization": "Bearer wrong"}).status_code == 401

    monkeypatch.delenv(integration.TOKEN_ENV)
    # Fail closed: an unconfigured integration is not a public integration.
    assert integration_client.get(f"{PREFIX}/state").status_code == 503


def test_discovery_shape(integration_client, auth_headers, monkeypatch):
    monkeypatch.setattr(
        integration.discovery,
        "discover_hyperdecks",
        AsyncMock(return_value={"subnet_scanned": "10.0.0.0/24", "found": ["10.0.0.5"]}),
    )
    monkeypatch.setattr(
        integration.discovery,
        "discover_web_presenters",
        AsyncMock(
            return_value={
                "found": [
                    {
                        "ip": "10.0.0.6",
                        "model": "Web Presenter HD",
                        "label": "Stage WP",
                        "unique_id": "WP-SERIAL-1",
                    }
                ],
                "subnet": "10.0.0.0/24",
                "scanned": 256,
            }
        ),
    )
    monkeypatch.setattr(
        integration,
        "send_hyperdeck_command",
        AsyncMock(return_value=("200 device info:\nmodel: HyperDeck Studio Mini\nserial number: HD-SERIAL-1\n")),
    )

    response = integration_client.get(f"{PREFIX}/discovery", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert len(body["devices"]) == 2
    datetime.fromisoformat(body["scanned_at"].replace("Z", "+00:00"))

    hd = next(device for device in body["devices"] if device["type"] == "hyperdeck")
    assert hd["id"] == "hyperdeck:HD-SERIAL-1"
    assert hd["ip"] == "10.0.0.5"
    assert hd["port"] == 9993
    assert hd["identifiers"] == {"ip": "10.0.0.5", "serial": "HD-SERIAL-1"}
    assert hd["model"] == "HyperDeck Studio Mini"
    assert "record" in hd["capabilities"]
    assert "file format" in hd["capabilities"]
    datetime.fromisoformat(hd["last_seen"].replace("Z", "+00:00"))

    wp = next(device for device in body["devices"] if device["type"] == "web_presenter")
    assert wp["id"] == "webpresenter:WP-SERIAL-1"
    assert wp["ip"] == "10.0.0.6"
    assert wp["port"] == 9977
    assert wp["identifiers"]["unique_id"] == "WP-SERIAL-1"
    assert wp["model"] == "Web Presenter HD"
    assert "streaming" in wp["capabilities"]


def test_state_uses_daemon_data_and_never_leaks_secrets(integration_client, auth_headers, monkeypatch):
    config = {
        "hyperdecks": {"Deck A": "10.0.0.5"},
        "webpresenters": {"WP A": "10.0.0.6"},
    }
    monkeypatch.setattr(integration.core_daemon, "_load_runtime_config", lambda: config)
    monkeypatch.setattr(
        integration.core_daemon,
        "global_deck_state_cache",
        {
            "10.0.0.5": {
                "connected": True,
                "transport_status": "Recording",
                "remaining_time": "01:30:00",
                "is_transferring": False,
                "stream_key": "hd-cache-secret",
            },
        },
    )
    monkeypatch.setattr(
        integration.wp_daemon,
        "global_presenter_state_cache",
        {
            "10.0.0.6": {
                "connected": True,
                "status": "Streaming",
                "streaming": True,
                "bitrate": "6000",
                "stream_key": "wp-cache-secret",
                "primary_key": "another-secret",
            },
        },
    )

    response = integration_client.get(f"{PREFIX}/state", headers=auth_headers)
    assert response.status_code == 200
    # The allow-listed representation must not contain any cache secret.
    assert "cache-secret" not in response.text
    assert "another-secret" not in response.text
    assert "stream_key" not in response.text

    hd = next(device for device in response.json()["devices"] if device["type"] == "hyperdeck")
    assert hd["transport_state"] == "Recording"
    assert hd["remaining_recording_seconds"] == 5400
    assert hd["disk_health"] is None
    assert hd["transfer_progress"] is None
    assert hd["connected"] is True

    wp = next(device for device in response.json()["devices"] if device["type"] == "web_presenter")
    assert wp["stream_status"] == "Streaming"
    assert wp["streaming"] is True
    assert wp["bitrate"] == "6000"
    assert wp["dropped_frames"] is None


def test_profiles_get_redacts_secrets(integration_client, auth_headers, tmp_path):
    (tmp_path / "stream_profiles.json").write_text(
        json.dumps(
            [
                {
                    "name": "Main",
                    "settings": {
                        "platform": "Custom",
                        "protocol": "rtmp",
                        "primary_url": "rtmp://ingest.example/live",
                        "primary_key": "pristine-key",
                        "backup_key": "backup-key",
                        "quality": "Streaming High",
                        "active_slot": "primary",
                    },
                },
                {
                    "name": "SRT",
                    "settings": {
                        "protocol": "srt",
                        "srt_primary": "srt://ingest.example:9000",
                        "srt_passphrase": "srt-secret",
                    },
                },
            ]
        ),
        encoding="utf-8",
    )

    response = integration_client.get(f"{PREFIX}/streaming-profiles", headers=auth_headers)
    assert response.status_code == 200
    assert "pristine-key" not in response.text
    assert "backup-key" not in response.text
    assert "srt-secret" not in response.text

    profiles = response.json()["profiles"]
    assert profiles[0]["slot"] == 0
    assert profiles[0]["primary_url"] == "rtmp://ingest.example/live"
    assert profiles[0]["quality"] == "Streaming High"
    assert profiles[0]["secrets"] == {
        "primary_key": True,
        "backup_key": True,
        "srt_passphrase": False,
        "srt_backup_passphrase": False,
    }
    assert profiles[1]["protocol"] == "srt"
    assert profiles[1]["primary_url"] == "srt://ingest.example:9000"
    assert profiles[1]["secrets"]["srt_passphrase"] is True


def test_profiles_put_roundtrip(integration_client, auth_headers, tmp_path):
    profiles_path = tmp_path / "stream_profiles.json"
    profiles_path.write_text(
        json.dumps(
            [
                {"name": "Main", "settings": {"platform": "Custom", "protocol": "rtmp", "quality": "Streaming Medium"}},
            ]
        ),
        encoding="utf-8",
    )

    response = integration_client.put(
        f"{PREFIX}/streaming-profiles/0",
        headers=auth_headers,
        json={
            "quality": "Streaming High",
            "primary_url": "rtmp://ingest.example/live",
            "primary_key": "super-secret",
            "active_slot": "backup",
        },
    )
    assert response.status_code == 200
    assert "super-secret" not in response.text
    assert response.json()["profile"]["secrets"]["primary_key"] is True
    assert response.json()["profile"]["active_slot"] == "backup"
    stored = json.loads(profiles_path.read_text(encoding="utf-8"))
    assert stored[0]["settings"]["primary_key"] == "super-secret"
    assert stored[0]["settings"]["primary_url"] == "rtmp://ingest.example/live"

    # A partial update must keep the existing secret, and its response stays redacted.
    response = integration_client.put(f"{PREFIX}/streaming-profiles/0", headers=auth_headers, json={"name": "Renamed"})
    assert response.status_code == 200
    assert "super-secret" not in response.text
    stored = json.loads(profiles_path.read_text(encoding="utf-8"))
    assert stored[0]["name"] == "Renamed"
    assert stored[0]["settings"]["primary_key"] == "super-secret"

    # An explicit empty string clears the secret.
    response = integration_client.put(f"{PREFIX}/streaming-profiles/0", headers=auth_headers, json={"primary_key": ""})
    assert response.status_code == 200
    assert response.json()["profile"]["secrets"]["primary_key"] is False
    stored = json.loads(profiles_path.read_text(encoding="utf-8"))
    assert stored[0]["settings"]["primary_key"] == ""

    # slot == len(profiles) appends; larger slots are rejected.
    assert (
        integration_client.put(
            f"{PREFIX}/streaming-profiles/1", headers=auth_headers, json={"name": "Second"}
        ).status_code
        == 200
    )
    assert len(json.loads(profiles_path.read_text(encoding="utf-8"))) == 2
    assert (
        integration_client.put(
            f"{PREFIX}/streaming-profiles/5", headers=auth_headers, json={"name": "Nope"}
        ).status_code
        == 404
    )
    assert (
        integration_client.put(
            f"{PREFIX}/streaming-profiles/0", headers=auth_headers, json={"protocol": "http"}
        ).status_code
        == 422
    )


def test_sync_labels_stores_metadata(integration_client, auth_headers, tmp_path):
    response = integration_client.post(
        f"{PREFIX}/sync/labels",
        headers=auth_headers,
        json={
            "labels": [
                {
                    "source": "cam1",
                    "label": "Camera 1",
                    "multiview": {"row": 0, "column": 1},
                }
            ]
        },
    )
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "count": 1}
    stored = json.loads((tmp_path / "stagewire_labels.json").read_text(encoding="utf-8"))
    assert stored["labels"][0]["source"] == "cam1"
    assert stored["labels"][0]["multiview"] == {"row": 0, "column": 1}


def test_sync_labels_read_back(integration_client, auth_headers, tmp_path):
    response = integration_client.get(f"{PREFIX}/sync/labels", headers=auth_headers)
    assert response.status_code == 200
    assert response.json() == {"labels": [], "updated_at": None}

    integration_client.post(
        f"{PREFIX}/sync/labels",
        headers=auth_headers,
        json={"labels": [{"source": "cam1", "label": "Camera 1", "multiview": None}]},
    )
    read_back = integration_client.get(f"{PREFIX}/sync/labels", headers=auth_headers)
    assert read_back.json()["labels"][0]["source"] == "cam1"
    assert read_back.json()["labels"][0]["label"] == "Camera 1"
    assert read_back.json()["updated_at"]


def test_router_is_mounted_on_both_services():
    from app.backend import server, wp_server

    def app_paths(app):
        # Recent FastAPI versions keep included routers as a lazy wrapper
        # instead of copying their routes into app.routes.
        paths = set()
        for route in app.routes:
            paths.add(getattr(route, "path", ""))
            included = getattr(route, "original_router", None)
            if included is not None:
                paths.update(getattr(item, "path", "") for item in included.routes)
        return paths

    for app in (server.app, wp_server.app):
        paths = app_paths(app)
        assert f"{PREFIX}/discovery" in paths
        assert f"{PREFIX}/state" in paths
        assert f"{PREFIX}/streaming-profiles" in paths
