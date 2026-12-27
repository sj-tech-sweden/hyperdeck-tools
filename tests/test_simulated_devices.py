"""API routes against simulated devices on real sockets."""
import asyncio
import json
import socketserver
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def _serve(handler):
    server = _Server(("127.0.0.1", 0), handler)
    server.received = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture()
def deck(monkeypatch, tmp_path):
    """A simulated HyperDeck. ``replies`` maps a command to its response."""
    from app.backend import hyperdeck_control, server

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.wfile.write(b"500 connection info:\r\nprotocol version: 1.11\r\n\r\n")
            command = self.rfile.readline().decode().strip()
            self.server.received.append(command)
            self.wfile.write(self.server.replies.get(command, "200 ok").encode() + b"\r\n")

    sim = _serve(Handler)
    sim.replies = {}
    port = sim.server_address[1]
    real_send = hyperdeck_control.send_hyperdeck_command

    async def _send(host, command, **kwargs):
        return await real_send(host, command, port=port)

    monkeypatch.setattr(hyperdeck_control, "send_hyperdeck_command", _send)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"hyperdecks": {"D": "127.0.0.1"}}))
    monkeypatch.setattr(server, "CONFIG_FILE", str(config))
    monkeypatch.setattr(server, "SCHEDULE_FILE", str(tmp_path / "schedule.json"))
    monkeypatch.setattr(server, "ACTIVE_EVENT_FILE", str(tmp_path / "active.json"))
    monkeypatch.setattr("app.backend.core_daemon.global_deck_state_cache", {})
    yield sim
    sim.shutdown()
    sim.server_close()


@pytest.mark.parametrize("reply", ["104 disk full", "110 no input", "111 remote control disabled"])
def test_refused_record_is_an_error(deck, reply):
    from app.backend import core_daemon, server

    deck.replies["record"] = reply
    client = TestClient(server.app)
    res = client.post("/api/control/127.0.0.1/record")
    assert res.status_code == 502
    assert reply in res.json()["detail"]
    assert client.post("/api/control/all/record").json()["results"][0]["success"] is False
    assert core_daemon.global_deck_state_cache == {}


def test_accepted_record_is_recording(deck):
    from app.backend import core_daemon, server

    assert TestClient(server.app).post("/api/control/127.0.0.1/record").status_code == 200
    assert core_daemon.global_deck_state_cache["127.0.0.1"]["status"] == "Recording"


def _play_at(play_at, clip_id="3"):
    from app.backend import server

    async def _run():
        await server.schedule_deck_playback("127.0.0.1", {"play_at": play_at, "clip_id": clip_id})
        await asyncio.wait_for(server._playback_schedule_tasks["127.0.0.1"], 10)
        return server._playback_schedule_status["127.0.0.1"]

    return asyncio.run(_run())


@pytest.mark.parametrize("make_time", [
    lambda t: t.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),  # sent by the browser
    lambda t: t.astimezone(timezone(timedelta(hours=9))).isoformat(),
    lambda t: t.replace(tzinfo=None).isoformat(),  # local time
])
def test_scheduled_playback_plays_on_time(deck, make_time):
    start = time.monotonic()
    status = _play_at(make_time(datetime.now().astimezone() + timedelta(seconds=0.5)))
    assert status["state"] == "completed"
    assert deck.received == ["goto: clip id: 3", "play"]
    assert 0.4 < time.monotonic() - start < 5


def test_scheduled_playback_failure_is_visible(deck):
    deck.replies["play"] = "107 timeline empty"
    status = _play_at(datetime.now().isoformat())
    assert status["state"] == "failed"
    assert status["error"]


def test_scheduled_playback_unreachable_deck_is_visible(deck, monkeypatch):
    from fastapi import HTTPException

    async def _down(*args, **kwargs):
        raise HTTPException(status_code=503, detail="Could not connect")

    monkeypatch.setattr("app.backend.hyperdeck_control.send_hyperdeck_command", _down)
    status = _play_at(datetime.now().isoformat())
    assert (status["state"], status["error"]) == ("failed", "Could not connect")


@pytest.fixture()
def presenter(monkeypatch, tmp_path):
    """A simulated Web Presenter whose stream status is ``status``."""
    from app.backend import wp_audit, wp_control, wp_server

    config_file = tmp_path / "wp_config.json"
    config_file.write_text('{"webpresenters": {"Main": "127.0.0.1"}}')
    monkeypatch.setattr(wp_server, "CONFIG_FILE", str(config_file))

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.wfile.write(b"PROTOCOL PREAMBLE:\r\nVersion: 1.2\r\n\r\nEND PRELUDE:\r\n")
            lines = []
            while (line := self.rfile.readline().decode().strip()):
                lines.append(line)
            self.server.received.append(lines)
            if self.server.refuses:
                self.wfile.write(b"NACK\r\n\r\n")
                return
            # The device may send its answer in several pieces.
            self.wfile.write(b"ACK\r\n\r\n")
            time.sleep(0.05)
            reply = ""
            if lines == ["STREAM STATE:"]:
                reply = f"STREAM STATE:\r\nStatus: {self.server.status}\r\n\r\n"
            if lines == ["STREAM SETTINGS:"]:
                reply = "STREAM SETTINGS:\r\nVideo Mode: Auto\r\nCurrent Platform: YouTube\r\n\r\n"
            self.wfile.write(reply.encode())

    sim = _serve(Handler)
    sim.status = "Idle"
    sim.refuses = False
    port = sim.server_address[1]
    real_send = wp_control.send_wp_command

    async def _send(host, command, **kwargs):
        return await real_send(host, command, port=port)

    monkeypatch.setattr(wp_control, "send_wp_command", _send)
    monkeypatch.setattr(wp_audit, "AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    yield sim
    sim.shutdown()
    sim.server_close()


@pytest.mark.parametrize("status", ["Streaming", "Connecting", "Interrupted", "Flushing"])
def test_live_presenter_settings_need_force(presenter, status):
    from app.backend import wp_server

    presenter.status = status
    client = TestClient(wp_server.app)
    assert client.post("/api/wp/127.0.0.1/settings", json={"Video Mode": "Auto"}).status_code == 409
    assert presenter.received == [["STREAM STATE:"]]
    assert client.post("/api/wp/127.0.0.1/settings", json={"Video Mode": "Auto", "force": True}).status_code == 200
    assert ["STREAM SETTINGS:", "Video Mode: Auto"] in presenter.received


def test_idle_presenter_settings_are_applied(presenter):
    from app.backend import wp_server

    res = TestClient(wp_server.app).post("/api/wp/127.0.0.1/settings", json={"Video Mode": "Auto"})
    assert res.status_code == 200


def test_refused_settings_are_an_error(presenter):
    from app.backend import wp_control

    assert asyncio.run(wp_control.set_device_label("127.0.0.1", "Stage")) is True
    assert presenter.received[-1] == ["IDENTITY:", "Label: Stage"]
    presenter.refuses = True
    assert asyncio.run(wp_control.set_device_label("127.0.0.1", "Stage")) is False


def test_ignored_settings_are_reported(presenter):
    from app.backend import wp_server

    res = TestClient(wp_server.app).post(
        "/api/wp/127.0.0.1/settings", json={"Video Mode": "auto", "Current Platform": "Unknown"})
    assert res.json()["ignored"] == ["Current Platform"]


def test_a_known_model_is_not_asked_for_what_its_profile_says(deck):
    from app.backend import server

    deck.replies["device info"] = "204 device info:\r\nmodel: HyperDeck Studio Mini\r\n"
    res = TestClient(server.app).get("/api/control/127.0.0.1/configuration").json()
    assert "QuickTimeProRes" in res["options"]["file format"]
    assert [c for c in deck.received if c.startswith("configuration:")] == [
        "configuration: timecode preset: ?",
        "configuration: timecode preset"
    ]


def test_an_unknown_model_is_asked_once_per_setting(deck):
    from app.backend import server

    for key in server.DECK_SETTING_KEYS:
        deck.replies[f"configuration: {key}: ?"] = "102 invalid value"
    deck.replies["configuration: video input: ?"] = "211 configuration:\r\nvideo input: {SDI, HDMI}\r\n"
    res = TestClient(server.app).get("/api/control/127.0.0.1/configuration").json()
    assert res["options"]["video input"] == ["SDI", "HDMI"]
    assert len([c for c in deck.received if c.startswith("configuration:")]) == len(server.DECK_SETTING_KEYS)


def test_a_recording_deck_is_only_asked_for_its_current_settings(deck):
    from app.backend import core_daemon, server

    core_daemon.global_deck_state_cache["127.0.0.1"] = {"transport_status": "Recording"}
    deck.replies["configuration"] = "211 configuration:\r\nvideo input: SDI\r\n"
    client = TestClient(server.app)
    res = client.get("/api/control/127.0.0.1/configuration").json()
    assert res["options_source"] == "recording"
    assert res["options"]["video input"] == ["SDI"]
    assert deck.received == ["configuration", "slate clips", "slate project", "device info"]
    assert client.get("/api/control/127.0.0.1/configuration?debug=true").status_code == 409


@pytest.mark.parametrize("network, searched, complete", [
    ("192.168.1.20/24", "192.168.1.0/24", True),
    ("10.4.5.6/22", "10.4.4.0/22", True),
    ("10.4.5.6/8", "10.4.4.0/22", False),
])
def test_a_large_network_is_only_searched_near_this_computer(monkeypatch, network, searched, complete):
    import ipaddress

    from app.backend import discovery

    async def _nobody(*_args, **_kwargs):
        return None

    monkeypatch.setattr(discovery, "get_active_interface", lambda: ipaddress.IPv4Interface(network))
    monkeypatch.setattr(discovery, "check_hyperdeck_port", _nobody)
    monkeypatch.setattr(discovery, "check_connectivity", _nobody)
    decks = asyncio.run(discovery.discover_hyperdecks())
    presenters = asyncio.run(discovery.discover_web_presenters())
    assert (decks["subnet_scanned"], decks["complete"]) == (searched, complete)
    assert (presenters["subnet"], presenters["complete"]) == (searched, complete)
