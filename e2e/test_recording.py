"""Recording, and getting every recording from the decks to the folders. This is what the app is for."""

import shutil
from datetime import datetime

from conftest import deck_card, open_app, save_settings, start_time, wait_for_file
from devices import Nextcloud, clip_content
from playwright.sync_api import expect

BY_DECK = "{planned_title}_{deck_name}{ext}"


def _make_event_active(api, title: str) -> None:
    event = {"id": "now", "planned_title": title, "start_time": start_time()}
    api.post("/api/schedule", json=[event]).raise_for_status()


def test_a_recording_is_copied_to_every_folder_with_the_name_of_the_event(app, api, deck, folder, tmp_path, page):
    backup = tmp_path / "backup"
    backup.mkdir()
    save_settings(api, {"Camera 1": deck}, [folder, backup])
    _make_event_active(api, "Evening Service")
    open_app(page, app)
    card = deck_card(page, "Camera 1")
    expect(card).to_contain_text("Event now: Evening Service")

    card.get_by_role("button", name="Record", exact=True).click()
    expect(card.get_by_role("button", name="Recording", exact=True)).to_be_disabled()
    assert deck.status == "record"
    page.wait_for_timeout(2500)  # Let the app see that it records, as it does in any real recording.
    card.get_by_role("button", name="Stop").click()

    name = f"{datetime.now():%Y%m%d}_Evening_Service.mov"
    expect(card).to_contain_text(name)
    expect(card).to_contain_text("100%")
    for destination in (folder, backup):
        wait_for_file(destination / name, clip_content(deck.host, "Clip_0001.mov"))
        assert [path.name for path in destination.iterdir()] == [name]


def test_a_recording_that_is_started_on_the_deck_is_copied_too(app, api, deck, folder, page):
    save_settings(api, {"Camera 1": deck}, [folder], filename_template=BY_DECK)
    _make_event_active(api, "Evening Service")
    open_app(page, app)
    card = deck_card(page, "Camera 1")
    expect(card).to_contain_text("Stopped")
    deck.press_record()
    expect(card.get_by_role("button", name="Recording", exact=True)).to_be_disabled()
    deck.press_stop()
    wait_for_file(folder / "Evening_Service_Camera_1.mov", clip_content(deck.host, "Clip_0001.mov"))


def test_record_and_stop_all_decks(app, api, deck, second_deck, folder, page):
    save_settings(api, {"Camera 1": deck, "Camera 2": second_deck}, [folder], filename_template=BY_DECK)
    _make_event_active(api, "Concert")
    open_app(page, app)
    expect(deck_card(page, "Camera 2")).to_contain_text("Stopped")

    page.get_by_role("button", name="Record all").click()
    page.get_by_role("dialog").get_by_role("button", name="Record all").click()
    expect(page.get_by_role("button", name="All recording")).to_be_disabled()
    assert [deck.status, second_deck.status] == ["record", "record"]
    page.wait_for_timeout(2500)
    page.get_by_role("button", name="Stop all").click()
    page.get_by_role("dialog").get_by_role("button", name="Stop all").click()

    wait_for_file(folder / "Concert_Camera_1.mov", clip_content(deck.host, "Clip_0001.mov"))
    wait_for_file(folder / "Concert_Camera_2.mov", clip_content(second_deck.host, "Clip_0001.mov"))


def test_a_deck_that_refuses_to_record_is_reported(app, one_deck, page):
    one_deck.refuses["record"] = "104 disk full"
    open_app(page, app)
    deck_card(page, "Camera 1").get_by_role("button", name="Record", exact=True).click()
    expect(page.get_by_text("Command failed on Camera 1")).to_contain_text("104 disk full")
    expect(deck_card(page, "Camera 1").get_by_role("button", name="Record", exact=True)).to_be_enabled()


def test_a_deck_that_loses_power_is_shown_as_offline_until_it_is_back(app, one_deck, page):
    open_app(page, app)
    card = deck_card(page, "Camera 1")
    expect(card).to_contain_text("Stopped")
    one_deck.switch_off()
    expect(card).to_contain_text("Offline")
    one_deck.switch_on()
    expect(card).to_contain_text("Stopped")


def test_a_missing_folder_is_reported_and_the_recording_can_be_copied_later(app, one_deck, folder, page):
    open_app(page, app)
    card = deck_card(page, "Camera 1")
    expect(card).to_contain_text("Stopped")
    shutil.rmtree(folder)  # The drive is unplugged.
    started = datetime.now()
    one_deck.press_record()
    expect(card.get_by_role("button", name="Recording", exact=True)).to_be_disabled()
    one_deck.press_stop()
    expect(card.get_by_role("alert")).to_contain_text("folder not found")
    assert not folder.exists()

    folder.mkdir()
    card.get_by_role("button", name="Recordings", exact=True).click()
    dialog = page.locator("#deck-recordings-modal")
    expect(dialog.get_by_text("Failed", exact=True)).to_be_visible()
    dialog.get_by_role("button", name="Copy", exact=True).click()
    # It has the name that it would have had without the problem.
    expect(dialog.get_by_text(f"Copied as {started:%Y%m%d}_")).to_contain_text("Camera_1.mov")
    [copy] = folder.iterdir()
    wait_for_file(copy, clip_content(one_deck.host, "Clip_0001.mov"))


def test_a_copy_continues_after_a_power_cut(app, api, deck, folder, page):
    save_settings(api, {"Camera 1": deck}, [folder], filename_template=BY_DECK)
    _make_event_active(api, "Concert")
    open_app(page, app)
    card = deck_card(page, "Camera 1")
    expect(card).to_contain_text("Stopped")
    deck.may_send_files.clear()
    deck.press_record()
    expect(card.get_by_role("button", name="Recording", exact=True)).to_be_disabled()
    deck.press_stop()
    expect(card).to_contain_text("Copying")
    assert deck.is_sending.wait(20)

    app.kill()
    assert not (folder / "Concert_Camera_1.mov").exists()
    deck.may_send_files.set()
    app.start()
    wait_for_file(folder / "Concert_Camera_1.mov", clip_content(deck.host, "Clip_0001.mov"))


def test_a_recording_is_uploaded_to_the_storage(app, api, deck, folder, nextcloud, page):
    save_settings(api, {"Camera 1": deck}, [folder], filename_template=BY_DECK)
    _make_event_active(api, "Concert")
    open_app(page, app)
    page.get_by_role("button", name="+ Add", exact=True).first.click()
    dialog = page.locator("#storage-dest-modal")
    dialog.get_by_label("Type").select_option("nextcloud")
    dialog.locator("#sd-field-server_url").fill(nextcloud.url)
    dialog.locator("#sd-field-username").fill("crew")
    dialog.locator("#sd-field-password").fill("wrong")
    dialog.get_by_role("button", name="Test connection").click()
    expect(dialog.get_by_text("Authentication failed (401).")).to_be_visible()
    dialog.locator("#sd-field-password").fill(Nextcloud.PASSWORD)
    dialog.get_by_role("button", name="Test connection").click()
    expect(dialog.get_by_text("Connected to Nextcloud as: crew")).to_be_visible()
    dialog.get_by_role("button", name="Save").click()
    expect(page.get_by_text("Storage saved.")).to_be_visible()

    deck.press_record()
    expect(deck_card(page, "Camera 1").get_by_role("button", name="Recording", exact=True)).to_be_disabled()
    deck.press_stop()
    expect(page.locator("[data-storage-queue]")).to_contain_text("1 done")
    assert nextcloud.files == {"HyperDeck/Concert_Camera_1.mov": clip_content(deck.host, "Clip_0001.mov")}
