"""Streaming with Web Presenters."""

import time

import pytest
from conftest import open_app
from playwright.sync_api import expect


@pytest.fixture()
def tab(app, api, presenter, page):
    """The Web Presenter tab, where the simulated device has been added by hand."""
    open_app(page, app)
    page.get_by_role("button", name="Web Presenter", exact=True).click()
    page.locator("#panel-webpresenter").get_by_role("button", name="+ Add", exact=True).click()
    dialog = page.locator("#wp-presenter-modal")
    dialog.get_by_label("Name").fill("Main stream")
    dialog.get_by_label("IP address").fill(presenter.host)
    dialog.get_by_label("Port").fill(str(presenter.port))
    dialog.get_by_label("Role").select_option("primary")
    dialog.get_by_role("button", name="Save").click()
    expect(page.locator("#wp-presenters-container")).to_contain_text("Idle")
    return page


def _send_stream_key(page, key: str) -> None:
    page.locator("#wp-cfg-platform").select_option("YouTube")
    page.locator("#wp-cfg-primary-key").fill(key)
    page.get_by_role("button", name="Send", exact=True).click()
    page.get_by_role("dialog").get_by_role("button", name="Send").click()


def test_start_and_end_a_stream(tab, presenter):
    card = tab.locator("#wp-presenters-container")
    card.get_by_role("button", name="Start stream").click()
    expect(card).to_contain_text("Streaming")
    assert presenter.status == "Streaming"

    card.get_by_role("button", name="End stream").click()
    question = tab.get_by_role("dialog")
    expect(question).to_contain_text("End the stream on Main stream?")
    question.get_by_role("button", name="Cancel").click()
    assert presenter.status == "Streaming"
    card.get_by_role("button", name="End stream").click()
    question.get_by_role("button", name="End stream").click()
    expect(card).to_contain_text("Idle")
    assert presenter.status == "Idle"


def test_send_stream_settings(tab, presenter):
    _send_stream_key(tab, "new-key")
    expect(tab.locator("#wp-push-result")).to_have_text("Settings sent: Main stream.")
    assert presenter.settings["Stream Key"] == "new-key"
    assert presenter.settings["Current Platform"] == "YouTube"


def test_settings_wait_until_a_live_stream_has_ended(tab, presenter):
    card = tab.locator("#wp-presenters-container")
    presenter.status = "Streaming"
    expect(card).to_contain_text("Streaming")
    _send_stream_key(tab, "next-key")
    expect(tab.locator("#wp-push-result")).to_have_text("Waiting until the stream ends: Main stream.")
    expect(card).to_contain_text("New settings are sent when the stream ends.")
    assert presenter.settings["Stream Key"] == "old-key"

    presenter.status = "Idle"
    deadline = time.monotonic() + 20
    while presenter.settings["Stream Key"] != "next-key":
        assert time.monotonic() < deadline
        time.sleep(0.1)
    expect(card).not_to_contain_text("New settings are sent when the stream ends.")
