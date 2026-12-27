"""Deck ports, naming templates, unreachable decks and the hand-picked active event."""
import asyncio
import json
import os
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.backend import core_daemon as cd
from app.backend import server, wp_server
from app.backend.config_store import split_host_port
from app.backend.utils import app_version
from app.backend.wp_daemon import build_wp_device_settings


@pytest.mark.parametrize(("value", "expected"), [
    ("10.0.0.1", ("10.0.0.1", 9993)),
    ({"ip": "10.0.0.1", "port": 9994}, ("10.0.0.1", 9994)),
    ({"ip": "10.0.0.1"}, ("10.0.0.1", 9993)),
])
def test_split_host_port(value, expected):
    assert split_host_port(value, 9993) == expected


@pytest.mark.parametrize("template", ["{planned_titel}{ext}", "{ext", "{0}", "{deck_name:%Y}"])
def test_unusable_template_is_refused(client, template):
    res = client.post("/api/config", json={"filename_template": template})
    assert res.status_code == 400
    assert "naming template" in res.json()["detail"]
    assert client.get("/api/config").json()["filename_template"] != template


def test_usable_template_is_saved(client):
    template = "{stage}/{planned_title}_{weekday_sv3}{ext}"
    assert client.post("/api/config", json={"filename_template": template}).status_code == 200
    assert client.get("/api/config").json()["filename_template"] == template


def test_a_slash_in_a_title_does_not_start_a_folder(monkeypatch):
    monkeypatch.setattr(cd, "get_live_event_title", lambda: "Q&A 1/2: ../Finale")
    name = cd.generate_target_filename("Cam 1", "{stage}/{planned_title}_{deck_name}{ext}", stage="Main/Left")
    assert name.startswith("Main-Left/Q&A_1-2-_")
    assert ".." not in name.split("/")


def test_unreachable_deck_is_not_an_empty_list(client, monkeypatch):
    async def _down(*_args, **_kwargs):
        raise OSError("no route to host")

    async def _allowed(_host):
        return None

    monkeypatch.setattr(server, "_validate_deck_host", _allowed)
    monkeypatch.setattr("app.backend.hyperdeck_control.send_hyperdeck_command", _down)
    monkeypatch.setattr(cd, "list_recordings_from_deck", _down)
    for path in ("recordings", "clips"):
        res = client.get(f"/api/control/192.168.1.100/{path}")
        assert res.status_code == 502, path
        assert "cannot be reached" in res.json()["detail"]


def test_no_destination_ends_with_a_message(monkeypatch):
    monkeypatch.setattr(cd, "global_deck_state_cache", {"deck": {"is_transferring": True}})
    asyncio.run(cd._transfer_recorded_clips("D", "deck", "1", None, {"destinations": []}, {}))
    state = cd.global_deck_state_cache["deck"]
    assert state["is_transferring"] is False
    assert "no destination folder" in state["transfer_error"]


# --- Active event chosen by hand ---


@pytest.fixture()
def active(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "ACTIVE_EVENT_FILE", str(tmp_path / "active.json"))

    def poll(*due):
        server.maybe_update_active_context_from_auto_mode({"schedule_auto_mode": True}, {
            str(i): {"matched_event": {"id": event_id, "planned_title": event_id.upper(), "minutes_diff": i}}
            for i, event_id in enumerate(due)
        })
        return server.load_active_event()["id"]

    return poll


def test_hand_picked_event_stays_until_another_is_due(client, active, monkeypatch):
    monkeypatch.setattr(server, "build_deck_schedule_resolution", lambda *_args: {
        "matched_event": {"id": "now", "planned_title": "NOW", "minutes_diff": 1}})
    assert active("now") == "now"
    res = client.post("/api/schedule/active", json={"id": "picked", "planned_title": "Picked"})
    assert res.json()["automatic"] is True
    assert active("now") == "picked"
    assert active() == "picked"
    assert active("next", "now") == "next"
    assert active("now") == "now"


def test_clearing_returns_to_automatic(client, active):
    client.post("/api/schedule/active", json={"id": "picked", "planned_title": "Picked"})
    client.post("/api/schedule/active", json={"id": "default", "planned_title": ""})
    assert active("now") == "now"


# --- Web Presenter ---


def test_srt_address_from_an_event():
    event = {
        "protocol": "srt", "primary_url": "srt://a:9000", "primary_key": "one",
        "backup_url": "srt://b:9000", "backup_key": "two",
    }
    primary = build_wp_device_settings({"role": "primary"}, event)
    backup = build_wp_device_settings({"role": "backup"}, event)
    assert (primary["Current URL"], primary["Password"]) == ("srt://a:9000", "one")
    assert (backup["Current URL"], backup["Password"]) == ("srt://b:9000", "two")


def test_srt_without_an_address_sends_nothing():
    event = {"protocol": "srt", "primary_url": "rtmp://a/live", "primary_key": "KEY"}
    assert build_wp_device_settings({"role": "primary"}, event) == {}


@pytest.fixture()
def presenters(monkeypatch, tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({
        "webpresenters": {"A": "10.0.0.1", "B": "10.0.0.2"},
        "wp_presenter_roles": {"A": "primary"}, "wp_stages": {"A": "Main"},
    }))
    monkeypatch.setattr(wp_server, "CONFIG_FILE", str(path))
    client = TestClient(wp_server.app)

    def save(**payload):
        return client.post("/api/wp/presenters", json=payload).status_code, json.loads(path.read_text())

    return save


def test_renaming_a_presenter_keeps_its_place(presenters):
    status, config = presenters(name="C", host="10.0.0.1", role="primary", stage="Main", previous_name="A")
    assert status == 200
    assert list(config["webpresenters"]) == ["C", "B"]
    assert config["wp_presenter_roles"] == {"C": "primary"}
    assert config["wp_stages"] == {"C": "Main"}


def test_presenter_name_must_be_free(presenters):
    for previous in ("A", ""):
        status, config = presenters(name="B", host="10.0.0.9", previous_name=previous)
        assert status == 409
        assert config["webpresenters"] == {"A": "10.0.0.1", "B": "10.0.0.2"}


def test_role_and_stage_can_be_cleared(presenters):
    _status, config = presenters(name="A", host="10.0.0.1", role="", stage="", previous_name="A")
    assert config["wp_presenter_roles"] == {}
    assert config["wp_stages"] == {}


def test_new_youtube_client_drops_the_old_secret(monkeypatch, tmp_path):
    path = tmp_path / "youtube.json"
    path.write_text(json.dumps({"client_id": "one", "client_secret": "s", "refresh_token": "r"}))
    monkeypatch.setattr(wp_server, "YOUTUBE_CONFIG_FILE", str(path))
    client = TestClient(wp_server.app)
    client.post("/api/wp/plugins/keys/youtube/config", json={"client_id": "one", "client_secret": ""})
    assert json.loads(path.read_text())["client_secret"] == "s"
    client.post("/api/wp/plugins/keys/youtube/config", json={"client_id": "two", "client_secret": ""})
    assert json.loads(path.read_text()) == {"client_id": "two", "client_secret": "", "refresh_token": ""}


@pytest.mark.parametrize(("app", "name"), [(server.app, "hyperdeck"), (wp_server.app, "webpresenter")])
def test_page_learns_the_ports(monkeypatch, app, name):
    monkeypatch.setenv("HD_PORT", "9001")
    monkeypatch.setenv("WP_PORT", "9002")
    body = TestClient(app).get("/service.js").text
    info = json.loads(body.removeprefix("window.HYPERDECK_TOOLS = ").rstrip().rstrip(";"))
    version = info.pop("version")
    assert version == app_version() != ""
    assert info == {"service": name, "hyperdeckPort": "9001", "webPresenterPort": "9002", "damagedFiles": []}


def test_copies_go_into_subfolders_of_every_destination(tmp_path):
    dests = [tmp_path / "a", tmp_path / "b"]
    for dest in dests:
        dest.mkdir()
    source = dests[0] / "day" / "clip.mov"
    source.parent.mkdir()
    source.write_bytes(b"x")
    cd._copy_verified(str(source), str(dests[1]), "day/clip.mov")
    assert os.path.getsize(dests[1] / "day" / "clip.mov") == 1


def test_custom_address_selects_the_custom_platform():
    for platform in ("", "Custom"):
        event = {"platform": platform, "primary_url": "rtmp://a/live", "primary_key": "KEY"}
        settings = build_wp_device_settings({"role": "primary"}, event)
        assert list(settings.items()) == [
            ("Current Platform", "Custom URL H.264"), ("Current Server", "Custom"),
            ("Current URL", "rtmp://a/live"), ("Stream Key", "KEY"),
        ]
        assert build_wp_device_settings({"role": "backup"}, event) == {}


def test_event_without_stream_settings_sends_nothing():
    assert build_wp_device_settings({"role": "primary"}, {"protocol": "rtmp", "platform": ""}) == {}


# --- Which event does a recording belong to? ---


@pytest.fixture()
def two_stages(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "SCHEDULE_FILE", str(tmp_path / "schedule.json"))
    monkeypatch.setattr(server, "ACTIVE_EVENT_FILE", str(tmp_path / "active.json"))
    now = datetime.now()
    server.schedule_store.save_schedule(server.SCHEDULE_FILE, [
        {"id": "a", "planned_title": "Main show", "stage": "Main", "start_time": now.strftime("%Y-%m-%d %H:%M")},
        {"id": "b", "planned_title": "Youth show", "stage": "Youth",
         "start_time": (now + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M")},
    ])
    return {
        "hyperdecks": {"M": "10.0.0.1", "Y": "10.0.0.2", "E": "10.0.0.3"}, "stage_mode": "per_deck",
        "deck_stages": {"M": "main", "Y": "Youth", "E": "Empty stage"}, "schedule_auto_mode": True,
    }


def _titles(config):
    return [server.event_for_deck(config, name).get("planned_title") for name in ("M", "Y", "E")]


def test_each_stage_gets_the_title_of_its_own_event(two_stages):
    server.refresh_active_event(two_stages)
    assert server.load_active_event()["id"] == "a"
    assert _titles(two_stages) == ["Main show", "Youth show", None]


def test_event_chosen_by_hand_applies_to_its_stage(two_stages):
    server.save_active_event({"id": "a", "planned_title": "Main show", "chosen_over": ["a", "b"]})
    assert _titles(two_stages) == ["Main show", "Youth show", None]
    two_stages["schedule_auto_mode"] = False
    assert _titles(two_stages) == ["Main show"] * 3


def test_recording_keeps_the_event_it_started_with(two_stages):
    runtime = {"recording_event": cd._event_at_start(two_stages, "M")}
    schedule = server.load_schedule()
    schedule[0].update(start_time="2020-01-01 10:00", planned_title="Main show, corrected")
    schedule[1]["stage"] = "Main"
    server.schedule_store.save_schedule(server.SCHEDULE_FILE, schedule)
    assert server.event_for_deck(two_stages, "M")["id"] == "b"
    assert cd._title_at_stop(two_stages, "M", runtime) == "Main show, corrected"
    server.save_active_event({"id": "b", "planned_title": "Youth show", "chosen_over": ["a", "b"]})
    assert cd._title_at_stop(two_stages, "M", runtime) == "Youth show"


def test_new_title_reaches_the_active_event(two_stages):
    two_stages["schedule_auto_mode"] = False
    server.save_active_event({"id": "a", "planned_title": "Old title"})
    server.refresh_active_event(two_stages)
    assert server.load_active_event()["planned_title"] == "Main show"


def test_events_do_not_share_an_id():
    events = [{"planned_title": title, "start_time": "10:00"} for title in "ABC"]
    rows = server.schedule_store.normalize_schedule_payload(events)
    assert [row["id"] for row in rows] == ["10:00", "10:00_2", "10:00_3"]
