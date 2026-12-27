"""Safeguards for passwords, recordings, live streams and saved data."""

import asyncio
import json
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.backend import auth, core_daemon, server, transfer_log, wp_audit, wp_daemon, wp_server
from app.backend import storage_plugin_manager as manager
from app.backend.config_store import read_config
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


# --- More uploads ---


def test_nfs_upload_leaves_no_half_file(tmp_path, monkeypatch):
    from app.backend.plugins.storage import nfs

    monkeypatch.setattr(nfs, "ensure_mounted", lambda _config: True)
    recording, share = tmp_path / "a.mov", tmp_path / "share"
    recording.write_bytes(b"recording")
    share.mkdir()
    config = {"mount_point": str(share), "subfolder": "Day 1"}
    nfs.send_file(str(recording), "a.mov", config)
    assert (share / "Day 1" / "a.mov").read_bytes() == b"recording"

    def _connection_lost(_source, target):
        Path(target).write_bytes(b"rec")

    monkeypatch.setattr("app.backend.utils.shutil.copy2", _connection_lost)
    with pytest.raises(OSError, match="incomplete"):
        nfs.send_file(str(recording), "b.mov", config)
    assert [path.name for path in (share / "Day 1").iterdir()] == ["a.mov"]


def test_missing_recording_is_named_as_the_reason(tmp_path):
    with pytest.raises(FileNotFoundError, match=r"The file was not found: .*gone\.mov"):
        manager.send_file_to_storage("nfs", str(tmp_path / "gone.mov"), "gone.mov", {})


# --- Planned playback ---


def test_planned_playback_survives_a_restart(client, monkeypatch):
    later = (datetime.now().astimezone() + timedelta(hours=1)).isoformat()
    assert client.post(f"/api/control/{DECK}/play-schedule", json={"play_at": later}).status_code == 200
    server._playback_schedule_status.clear()
    asyncio.run(server.resume_planned_playback())
    status = client.get(f"/api/control/{DECK}/play-schedule").json()
    assert (status["state"], status["play_at"]) == ("scheduled", later)

    # The time passes while the program is off.
    monkeypatch.setattr(server, "PLAYBACK_GRACE_SECONDS", -7200)
    asyncio.run(server.resume_planned_playback())
    status = client.get(f"/api/control/{DECK}/play-schedule").json()
    assert status["state"] == "missed" and "not running" in status["error"]
    assert read_config(server.PLANNED_PLAYBACK_FILE) == {}


# --- Settings while recording ---


def test_settings_reach_a_recording_deck_only_after_a_question(client, monkeypatch):
    sent = []

    async def _send(_host, command, *_args):
        sent.append(command)
        return "200 ok\r\n"

    monkeypatch.setattr("app.backend.hyperdeck_control.send_hyperdeck_command", _send)
    core_daemon.global_deck_state_cache[DECK] = {"transport_status": "Recording"}
    settings = {"video input": "HDMI"}
    group = {"name": "G", "targets": [DECK], "settings": settings, "field_keys": ["video input"]}
    assert client.post("/api/control/settings-groups", json=group).status_code == 200
    for path, body in (
        (f"/api/control/{DECK}/configuration", settings),
        ("/api/control/settings-groups/G/apply", None),
        ("/api/control/apply-settings", {"targets": [DECK], "settings": settings}),
    ):
        answer = client.post(path, json=body)
        assert answer.status_code == 409 and "Recording now" in answer.json()["detail"]
    assert sent == []
    assert client.post("/api/control/settings-groups/G/apply?force=true").json()["success_count"] == 1
    assert sent


# --- Schedule changed by two people ---


def _event(event_id, title="", **fields):
    return {"id": event_id, "planned_title": title or event_id, **fields}


def test_both_changes_to_the_schedule_are_kept(client):
    base = [_event("a", start_time="2026-01-01 10:00"), _event("b"), _event("c")]
    client.post("/api/schedule", json=base)
    # Someone else changes the time of a, removes b and adds d.
    theirs = [_event("a", start_time="2026-01-01 11:00"), _event("c"), _event("d")]
    client.post("/api/schedule", json={"events": theirs, "base": base})
    mine = [_event("a", "New title", start_time="2026-01-01 10:00"), _event("b"), _event("e"), _event("c")]
    answer = client.post("/api/schedule", json={"events": mine, "base": base}).json()
    assert answer["changed_by_others"] is True
    assert answer["events"] == client.get("/api/schedule").json()
    assert answer["events"] == [
        _event("a", "New title", start_time="2026-01-01 11:00"), _event("e"), _event("c"), _event("d")
    ]
    again = client.post("/api/schedule", json={"events": answer["events"], "base": answer["events"]}).json()
    assert again["changed_by_others"] is False


def test_merge_schedules():
    from app.backend.schedule import merge_schedules

    base = [_event("a"), _event("b"), _event("c")]
    # An event that I changed is not lost when someone else removes it.
    assert merge_schedules(base, [_event("a", "A"), *base[1:]], base[1:]) == [_event("a", "A"), *base[1:]]
    # What I remove is gone, and my order is kept.
    assert merge_schedules(base, [_event("c"), _event("a")], [*base, _event("d")]) == [
        _event("c"), _event("d"), _event("a")
    ]
    # Two people add an event with the same ID.
    assert merge_schedules([], [_event("n", "Mine")], [_event("n", "Theirs")]) == [
        _event("n_2", "Mine"), _event("n", "Theirs")
    ]
    # Each changes another part of the slate.
    assert merge_schedules(
        [_event("a", slate_metadata={"reel": "1"})],
        [_event("a", slate_metadata={"reel": "2"})],
        [_event("a", slate_metadata={"reel": "1", "take": "4"})],
    ) == [_event("a", slate_metadata={"reel": "2", "take": "4"})]


# --- Damaged files ---


def test_page_learns_which_files_are_damaged(monkeypatch, tmp_path):
    from app.backend.utils import damaged_data_files

    monkeypatch.setenv("HYPERDECK_DATA_DIR", str(tmp_path))
    (tmp_path / "schedule.json").write_text("[{")
    (tmp_path / "config.json").write_text("{}")
    assert damaged_data_files() == ["schedule.json"]


# --- Names of recordings copied by hand ---


def _name_by_hand(client, monkeypatch, ended_at, clips=""):
    async def _send(*_args):
        return f"205 clips info:\r\nclip count: 1\r\n{clips}\r\n"

    monkeypatch.setattr("app.backend.hyperdeck_control.send_hyperdeck_command", _send)
    monkeypatch.setattr(core_daemon, "recording_end_time", lambda *_args: ended_at)
    answer = client.post(f"/api/control/{DECK}/transfer-preview", json={"remote_filename": "Clip 1.mov"})
    assert answer.status_code == 200, answer.text
    return answer.json()["resolved_local_filename"]


def test_recording_copied_by_hand_is_named_by_the_template(client, monkeypatch, tmp_path):
    client.post("/api/config", json={
        "hyperdecks": {"Cam 1": DECK}, "destinations": [str(tmp_path)],
        "filename_template": "{year}{month}{day}/{planned_title}{ext}",
    })
    client.post("/api/schedule", json=[
        _event("a", "Concert", start_time="2026-05-01 19:00"), _event("b", "Party", start_time="2026-05-01 20:30")
    ])
    ended_at = datetime(2026, 5, 1, 20, 10)
    length = "1: Clip 1.mov 00:00:00:00 01:15:00:00"
    assert _name_by_hand(client, monkeypatch, ended_at, length) == "20260501/Concert.mov"
    # Without its length, the event is not certain.
    assert _name_by_hand(client, monkeypatch, ended_at) == "20260501_2010_Cam_1.mov"
    assert _name_by_hand(client, monkeypatch, datetime(2026, 5, 3, 9, 0), length) == "20260503_0745_Cam_1.mov"
    assert _name_by_hand(client, monkeypatch, None) == "Clip 1.mov"

    # An automatic copy that failed has already named it.
    transfer_log.log_transfer_start(DECK, "1", "Clip 1.mov", "Chosen by hand.mov")
    transfer_log.log_transfer_failed(DECK, "1", "Clip 1.mov")
    assert _name_by_hand(client, monkeypatch, datetime.now()) == "Chosen by hand.mov"
    # A year later the deck uses that name for another recording.
    assert _name_by_hand(client, monkeypatch, datetime(2026, 5, 3, 9, 0)) == "20260503_0900_Cam_1.mov"

    for outside in ("../x.mov", "/etc/x.mov"):
        body = {"remote_filename": "Clip 1.mov", "local_filename": outside}
        assert client.post(f"/api/control/{DECK}/transfer-recording", json=body).status_code == 400


# --- Wrong passwords ---


@pytest.mark.real_login
def test_wrong_passwords_do_not_lock_out_a_known_browser(monkeypatch, tmp_path):
    monkeypatch.setattr(auth, "AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setattr(auth, "_failed_logins", {})
    auth.set_password("right-password")
    known, stranger = TestClient(server.app), TestClient(server.app)
    assert known.post("/api/auth/login", json={"password": "right-password"}).status_code == 200
    known.post("/api/auth/logout")
    answers = [stranger.post("/api/auth/login", json={"password": "wrong"}).status_code for _ in range(6)]
    assert answers == [403] * 5 + [429]
    assert known.post("/api/auth/login", json={"password": "right-password"}).status_code == 200
    # A known browser is limited too, and a made-up cookie does not help.
    answers = [known.post("/api/auth/login", json={"password": "wrong"}).status_code for _ in range(6)]
    assert answers == [403] * 5 + [429]
    stranger.cookies.set(auth.BROWSER_COOKIE_NAME, "abc.99999999999.made-up")
    assert stranger.post("/api/auth/login", json={"password": "right-password"}).status_code == 429
