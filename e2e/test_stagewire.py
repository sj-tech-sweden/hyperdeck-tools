"""The direct connection to Stagewire."""

import json
import time

import pytest
from conftest import deck_card, open_app
from playwright.sync_api import expect
from stagewire import Stagewire


@pytest.fixture()
def stagewire():
    stagewire = Stagewire()
    stagewire.plans["j1"] = [
        {"device_id": "d1", "name": "Main stream", "identifier": "Main stream", "streaming": [
            {"slot": "1", "platform": "youtube", "protocol": "rtmp", "primary_url": "rtmp://a/live", "secret": "key-1"},
        ]},
        {"device_id": "d2", "name": "Recorder", "identifier": "127.0.0.1", "streaming": []},
    ]
    yield stagewire
    stagewire.switch_off()


def _wait_until(check) -> None:
    deadline = time.monotonic() + 20
    while not check():
        assert time.monotonic() < deadline
        time.sleep(0.1)


def _connect(page, app, stagewire):
    open_app(page, app)
    page.locator("#btn-stagewire").click()
    dialog = page.get_by_role("dialog", name="Stagewire")
    dialog.get_by_label("Address of Stagewire").fill(stagewire.url)
    dialog.get_by_role("button", name="Connect", exact=True).click()
    expect(dialog).to_contain_text("ABCD-2345")
    link = dialog.get_by_role("link", name="Open Stagewire")
    expect(link).to_have_attribute("href", f"{stagewire.url}/connect?code=ABCD-2345")
    return dialog


def test_a_job_gives_stream_profiles_and_gets_status_and_changes(app, one_deck, stagewire, page, tmp_path):
    dialog = _connect(page, app, stagewire)
    stagewire.allowed = True
    expect(dialog).to_contain_text("Connected to Stagewire")

    dialog.get_by_label("Find a job").fill("gala")
    expect(dialog.get_by_role("button", name="Board Meeting")).to_have_count(0)
    dialog.get_by_role("button", name="Spring Gala").click()
    expect(dialog).to_contain_text("Stream destinations from Stagewire: 1.")
    dialog.get_by_role("button", name="Close").click()

    # The deck is another service than the one with the profiles, and both are in the report.
    expect(deck_card(page, "Camera 1")).to_contain_text("Room to record: 1 h 30 min")
    one_deck.press_record()
    _wait_until(lambda: stagewire.telemetry.get("Camera 1", {}).get("transport") == "Recording")
    assert stagewire.telemetry["Camera 1"]["device_id"] == "d2"
    assert stagewire.telemetry["Camera 1"]["remaining_seconds"] == 5400

    page.get_by_role("button", name="Web Presenter", exact=True).click()
    profiles = page.locator("#wp-profiles-container")
    expect(profiles).to_contain_text("Main stream 1")
    expect(profiles).to_contain_text("From Stagewire")
    profile = page.request.get(f"{app.wp_url}/api/wp/profiles").json()[0]
    assert (profile["settings"]["platform"], profile["settings"]["primary_key"]) == ("YouTube", "key-1")

    settings = {**profile["settings"], "primary_url": "rtmp://b/live", "primary_key": "changed-key"}
    page.request.post(f"{app.wp_url}/api/wp/profiles", data={"name": profile["name"], "settings": settings})
    _wait_until(lambda: stagewire.changes)
    assert stagewire.changes == [{"slot": "1", "primary_url": "rtmp://b/live"}]
    assert "key" not in json.dumps(stagewire.telemetry)

    # Another job takes the place of the first.
    page.locator("#btn-stagewire").click()
    dialog.get_by_role("button", name="Board Meeting").click()
    page.get_by_role("dialog").get_by_role("button", name="Change job").click()
    expect(dialog).to_contain_text("This job has no stream destinations")
    expect(profiles).to_have_text("No profiles saved.")
    assert list(stagewire.assignments.values()) == ["j2"]

    dialog.get_by_role("button", name="Disconnect").click()
    page.get_by_role("dialog").get_by_role("button", name="Disconnect").last.click()
    expect(dialog.get_by_label("Address of Stagewire")).to_be_visible()
    expect(dialog.get_by_label("Address of Stagewire")).to_have_value(stagewire.url)
    assert stagewire.utilities == {}
    assert json.loads((tmp_path / "data" / "stagewire.json").read_text()) == {"address": stagewire.url}
    assert not any(secret in app.log_file.read_text() for secret in ("utility-token", "key-1", "renew"))


def test_a_viewer_or_a_refusal_is_told(app, api, stagewire, page):
    dialog = _connect(page, app, stagewire)
    stagewire.allowed = False
    expect(dialog).to_contain_text("It was not allowed in Stagewire.")

    stagewire.role = "viewer"
    dialog.get_by_role("button", name="Connect", exact=True).click()
    expect(dialog).to_contain_text("ABCD-2345")
    stagewire.allowed = True
    expect(dialog).to_contain_text("A viewer can't connect devices.")
    assert stagewire.utilities == {}


def test_the_connection_survives_a_restart(app, api, stagewire, page):
    dialog = _connect(page, app, stagewire)
    stagewire.allowed = True
    dialog.get_by_role("button", name="Spring Gala").click()
    expect(dialog).to_contain_text("Stream destinations from Stagewire: 1.")
    app.stop()
    stagewire.plans["j1"][0]["streaming"][0]["secret"] = "key-2"
    app.start()
    _wait_until(lambda: api.get("/api/stagewire").json()["connected"])
    _wait_until(
        lambda: page.request.get(f"{app.wp_url}/api/wp/profiles").json()[0]["settings"]["primary_key"] == "key-2"
    )
