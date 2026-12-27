"""Safeguards for passwords, recordings, live streams and saved data."""

import asyncio
import json
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.backend import core_daemon, server, wp_audit, wp_daemon, wp_server
from app.backend import storage_plugin_manager as manager
from app.backend.storage_plugin_manager import SECRET_MASK, restore_saved_secrets
from app.backend.utils import atomic_json_write

DECK = "192.168.1.100"
SAVED = {"plugin_type": "nextcloud", "config": {"server_url": "https://cloud.example.com", "password": "secret"}}


# --- Saved passwords ---


def test_saved_password_is_used_for_the_same_server():
    config = {"server_url": "https://cloud.example.com/", "password": SECRET_MASK}
    assert restore_saved_secrets("nextcloud", config, SAVED)["password"] == "secret"


@pytest.mark.parametrize("address", [{"server_url": "https://other.example.com"}, {}])
def test_saved_password_is_not_sent_to_another_server(address):
    with pytest.raises(ValueError):
        restore_saved_secrets("nextcloud", {**address, "password": SECRET_MASK}, SAVED)


def test_new_password_is_accepted_with_a_new_server():
    config = {"server_url": "https://other.example.com", "password": "new"}
    assert restore_saved_secrets("nextcloud", config, SAVED) == config


# --- Calls that take long ---


def test_slow_storage_does_not_stop_other_requests(client, monkeypatch):
    started, answer = threading.Event(), threading.Event()

    def slow(storage_type, config):
        started.set()
        answer.wait(10)
        return {"ok": True, "message": ""}

    monkeypatch.setattr(manager, "test_storage_connection", slow)
    test = threading.Thread(target=client.post, args=("/api/storage-plugins/nextcloud/test",), kwargs={"json": {}})
    test.start()
    try:
        assert started.wait(5)
        begun = time.monotonic()
        assert client.get("/api/health").status_code == 200
        assert time.monotonic() - begun < 5
    finally:
        answer.set()
        test.join()


# --- Schedule files ---


def test_import_reads_only_uploaded_files(client, monkeypatch, tmp_path):
    secret = tmp_path / "secret.csv"
    secret.write_text("Date,Time,Title\n2026-12-28,10:00,Secret\n")
    res = client.post("/api/plugins/run/csv_schedule_uploader", json={"file_path": str(secret)})
    assert "Secret" not in res.text

    uploads = tmp_path / "uploads"
    uploads.mkdir()
    monkeypatch.setattr(server, "UPLOADS_DIR", str(uploads))
    res = client.post("/api/plugins/upload/csv_schedule_uploader", files={"file": ("a.csv", secret.read_bytes())})
    assert res.json()["items_synced"] == 1
    assert list(uploads.iterdir()) == []


def test_unknown_schedule_source_gives_404(client):
    assert client.post("/api/plugins/run/missing").status_code == 404


def test_damaged_file_is_kept(tmp_path):
    path = tmp_path / "schedule.json"
    path.write_text('[{"id": "a"')
    atomic_json_write(str(path), [])
    assert json.loads(path.read_text()) == []
    [kept] = tmp_path.glob("schedule.json.unreadable-*")
    assert kept.read_text() == '[{"id": "a"'


# --- Formatting and playback ---


@pytest.fixture()
def deck(monkeypatch):
    """A deck that answers every command. ``status`` is what it is doing."""
    deck = {"status": "stopped", "formatted": 0}

    async def send(host, command, **_):
        return f"208 transport info:\nstatus: {deck['status']}\n" if command == "transport info" else "200 ok"

    async def format_card(host, prepare, confirm, **_):
        deck["formatted"] += 1
        return {"prepare_command": prepare, "confirm_command": confirm, "confirm_response": "200 ok", "token": "t"}

    monkeypatch.setattr("app.backend.hyperdeck_control.send_hyperdeck_command", send)
    monkeypatch.setattr("app.backend.hyperdeck_control.send_hyperdeck_prepare_confirm", format_card)
    yield deck
    core_daemon.global_deck_state_cache.pop(DECK, None)


def _format(client, **options):
    return client.post(f"/api/control/{DECK}/format-card", json={"confirm_text": "FORMAT", **options}).status_code


def test_card_is_formatted_when_the_deck_is_idle(client, deck):
    assert _format(client, volume_name="Card A") == 200
    assert deck["formatted"] == 1


def test_card_is_not_formatted_while_recording(client, deck):
    deck["status"] = "record"
    assert _format(client) == 409
    assert deck["formatted"] == 0


def test_card_is_not_formatted_while_copying(client, deck):
    core_daemon.global_deck_state_cache[DECK] = {"is_transferring": True}
    assert _format(client) == 409
    assert deck["formatted"] == 0


@pytest.mark.parametrize("options", [{"volume_name": "x\nrecord"}, {"slot_id": "1\r\nrecord"}, {"slot_id": "{x}"}])
def test_format_does_not_accept_extra_commands(client, deck, options):
    assert _format(client, **options) == 400
    assert deck["formatted"] == 0


@pytest.mark.parametrize("path", ["play", "cue"])
def test_playback_does_not_interrupt_a_recording(client, deck, path):
    core_daemon.global_deck_state_cache[DECK] = {"transport_status": "Recording"}
    assert client.post(f"/api/control/{DECK}/{path}", json={"clip_id": "1"}).status_code == 409


def test_playback_cannot_be_planned_in_the_past(client, deck):
    earlier = (datetime.now() - timedelta(minutes=5)).isoformat()
    assert client.post(f"/api/control/{DECK}/play-schedule", json={"play_at": earlier}).status_code == 400


# --- Uploads ---


def test_failed_uploads_can_be_given_up(monkeypatch, tmp_path):
    monkeypatch.setattr(manager, "QUEUE_FILE", str(tmp_path / "queue.json"))
    queue = manager.StorageTransferQueue("d")
    queue._unfinished = [
        {"local_path": "/a", "remote_name": "a", "state": "failed"},
        {"local_path": "/b", "remote_name": "b", "state": "pending"},
    ]
    assert queue.forget_failed() == 1
    assert [item["remote_name"] for item in queue.unfinished_files()] == ["b"]


def test_waiting_upload_is_kept_when_its_drive_is_missing(monkeypatch, tmp_path):
    queue_file = tmp_path / "queue.json"
    waiting = {"d": [{"local_path": "/mnt/not-connected/a.mov", "remote_name": "a.mov"}]}
    queue_file.write_text(json.dumps(waiting))
    monkeypatch.setattr(manager, "QUEUE_FILE", str(queue_file))
    monkeypatch.setattr(manager, "load_storage_destinations", lambda: [{"id": "d"}])
    monkeypatch.setattr(manager, "_queue_registry", {})

    async def resume():
        manager.resume_unfinished_uploads()
        return manager.get_all_queue_status()["d"]["pending"]

    assert asyncio.run(resume()) == 1
    assert json.loads(queue_file.read_text()) == waiting


# --- Web Presenter ---


@pytest.fixture()
def wp(monkeypatch, tmp_path):
    config_file = tmp_path / "config.json"
    config_file.write_text('{"webpresenters": {"Main": "10.0.0.1"}}')
    monkeypatch.setattr(wp_server, "CONFIG_FILE", str(config_file))
    monkeypatch.setattr(wp_server, "SCHEDULE_FILE", str(tmp_path / "schedule.json"))
    monkeypatch.setattr(wp_audit, "AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    monkeypatch.setattr(wp_daemon, "PENDING_CHANGES_FILE", str(tmp_path / "pending.json"))
    monkeypatch.setattr(wp_daemon, "_wp_pending_changes", {})
    client = TestClient(wp_server.app)
    client.audit_log = Path(tmp_path / "audit.jsonl")
    return client


@pytest.mark.parametrize("method, path", [
    ("GET", "settings"), ("GET", "identity"), ("POST", "network"), ("POST", "label"), ("POST", "reboot"),
    ("DELETE", "pending-change"),
])  # fmt: skip
def test_only_saved_presenters_are_contacted(wp, method, path):
    assert wp.request(method, f"/api/wp/10.0.0.9/{path}", json={}).status_code == 404


def test_streams_are_started_only_on_saved_presenters(wp, monkeypatch):
    async def start(host, port):
        return True

    monkeypatch.setattr(wp_server, "start_stream", start)
    results = wp.post("/api/wp/stream/start", json={"hosts": ["10.0.0.1", "10.0.0.9"]}).json()["results"]
    assert [r["success"] for r in results] == [True, False]


@pytest.mark.parametrize("path, function", [("network", "set_network_interface"), ("reboot", "reboot_device")])
def test_live_presenter_is_not_disturbed_by_accident(wp, monkeypatch, path, function):
    calls = []

    async def live(host):
        return {"status": "Streaming"}

    async def change(*args):
        calls.append(args)
        return True

    monkeypatch.setattr(wp_server, "get_stream_state", live)
    monkeypatch.setattr(wp_server, function, change)
    assert wp.post(f"/api/wp/10.0.0.1/{path}", json={"index": 0}).status_code == 409
    assert calls == []
    assert wp.post(f"/api/wp/10.0.0.1/{path}?force=true", json={"index": 0, "force": True}).status_code == 200
    assert len(calls) == 1
    assert path in wp.audit_log.read_text()


def test_waiting_change_can_be_cancelled(wp):
    wp_daemon.enqueue_wp_pending_change("10.0.0.1", {"Video Mode": "Auto"})
    assert wp.delete("/api/wp/10.0.0.1/pending-change").status_code == 200
    assert wp_daemon.get_wp_pending_change("10.0.0.1") is None


def test_refused_waiting_change_is_sent_only_once(wp, monkeypatch):
    calls = []

    async def refuse(host, settings, port):
        calls.append(host)
        return False

    async def poll(*_):
        wp_daemon.global_presenter_state_cache["10.0.0.1"] = {"connected": True, "status": "Idle"}

    async def run():
        monkeypatch.setattr(wp_daemon, "_wp_monitor_stop_event", asyncio.Event())
        loop = asyncio.create_task(wp_daemon._wp_monitor_loop())
        await asyncio.sleep(2.3)  # Two rounds.
        wp_daemon._wp_monitor_stop_event.set()
        await loop

    monkeypatch.setattr(wp_daemon, "_load_runtime_config", lambda: {"webpresenters": {"Main": "10.0.0.1"}})
    monkeypatch.setattr(wp_daemon, "_wp_poll_single_presenter", poll)
    monkeypatch.setattr(wp_daemon, "set_stream_settings", refuse)
    wp_daemon.enqueue_wp_pending_change("10.0.0.1", {"Video Mode": "Auto"})
    asyncio.run(run())
    wp_daemon.global_presenter_state_cache.clear()
    assert calls == ["10.0.0.1"]
    assert "10.0.0.1" in wp_daemon._rejected_changes


def test_both_services_save_the_schedule_in_the_same_form(wp, client, tmp_path):
    events = [{"title": "A"}, {"title": "B", "id": "x"}, {"title": "C", "id": "x"}]
    wp.post("/api/wp/schedule", json=events)
    from_presenter = json.loads(Path(wp_server.SCHEDULE_FILE).read_text())
    client.post("/api/schedule", json=events)
    assert from_presenter == json.loads(Path(server.SCHEDULE_FILE).read_text())
    assert len({event["id"] for event in from_presenter}) == 3


# --- The page ---


def test_page_may_not_be_shown_inside_another_website(client):
    headers = client.get("/").headers
    assert headers["content-security-policy"] == "frame-ancestors 'self'"
    assert headers["x-content-type-options"] == "nosniff"
