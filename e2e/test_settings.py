"""Setting up the app, and choices that must last."""

from conftest import deck_card, open_app
from playwright.sync_api import expect


def test_add_a_deck_and_a_folder_and_keep_them_after_a_restart(app, api, deck, folder, page):
    open_app(page, app)
    expect(page.get_by_text("No decks yet.")).to_be_visible()
    page.get_by_label("Destination path").fill(str(folder))
    page.get_by_role("button", name="+ Add deck").click()
    page.get_by_label("Device name").fill("Camera 1")
    page.get_by_label("IP address or hostname").fill(deck.host)
    page.get_by_label("TCP port").fill(str(deck.port))
    page.get_by_role("button", name="Save settings").click()
    expect(page.get_by_text("Settings saved.")).to_be_visible()
    expect(deck_card(page, "Camera 1")).to_contain_text("Stopped")

    app.stop()
    expect(page.locator("#connection-banner")).to_be_visible()
    app.start()
    expect(page.locator("#connection-banner")).to_be_hidden()

    open_app(page, app)
    expect(page.get_by_label("Destination path")).to_have_value(str(folder))
    expect(page.get_by_label("TCP port")).to_have_value(str(deck.port))
    expect(deck_card(page, "Camera 1")).to_contain_text("Stopped")


def test_choose_a_folder_from_the_list(app, api, folder, page):
    api.post("/api/config", json={"destinations": [str(folder.parent)]}).raise_for_status()
    open_app(page, app)
    page.get_by_role("button", name="Browse folders").click()
    dialog = page.locator("#folder-modal")
    expect(dialog.get_by_label("Current folder path")).to_have_value(str(folder.parent))
    dialog.get_by_text(folder.name).click()
    expect(dialog.get_by_label("Current folder path")).to_have_value(str(folder))
    dialog.get_by_role("button", name="Choose this folder").click()
    expect(page.get_by_label("Destination path")).to_have_value(str(folder))


def test_change_a_setting_on_the_deck(app, one_deck, page):
    open_app(page, app)
    deck_card(page, "Camera 1").get_by_role("button", name="Settings", exact=True).click()
    dialog = page.locator("#deck-settings-modal")
    expect(dialog.get_by_label("File format")).to_have_value("QuickTimeProRes")
    dialog.get_by_label("File format").select_option("H.264High")
    dialog.get_by_role("button", name="Apply settings").click()
    expect(dialog.get_by_text("Settings applied successfully.")).to_be_visible()
    assert one_deck.settings["file format"] == "H.264High"


def test_settings_are_sent_to_a_recording_deck_only_after_a_question(app, one_deck, page):
    open_app(page, app)
    one_deck.press_record()
    card = deck_card(page, "Camera 1")
    expect(card.get_by_role("button", name="Recording", exact=True)).to_be_disabled()
    page.get_by_role("button", name="Settings groups").click()
    dialog = page.locator("#settings-groups-modal")
    dialog.get_by_role("checkbox", name="Camera 1").check()
    dialog.locator("#sg-video-input").fill("HDMI")
    send = dialog.get_by_role("button", name="Send without saving")
    question = page.locator("#ask-dialog")

    send.click()
    expect(question).to_contain_text("Recording now: Camera 1.")
    question.get_by_role("button", name="Cancel").click()
    assert one_deck.settings["video input"] == "SDI"

    send.click()
    question.get_by_role("button", name="Send anyway").click()
    expect(dialog.get_by_text("Sent to 1/1 decks.")).to_be_visible()
    assert one_deck.settings["video input"] == "HDMI"


def test_a_card_is_only_formatted_after_a_confirmation(app, one_deck, page):
    one_deck.cards["1"]["Clip_0001.mov"] = b"recording"
    open_app(page, app)
    deck_card(page, "Camera 1").get_by_role("button", name="Settings", exact=True).click()
    question = page.locator("#deck-format-confirm-modal")
    page.get_by_role("button", name="Format card").click()
    expect(question.get_by_role("button", name="Format now")).to_be_disabled()
    question.get_by_role("button", name="Cancel").click()
    assert not [command for command in one_deck.commands if command.startswith("format")]
    assert one_deck.cards["1"]

    page.get_by_role("button", name="Format card").click()
    question.get_by_label("I understand that this cannot be undone.").check()
    question.get_by_role("button", name="Format now").click()
    expect(page.get_by_text("Format completed for slot 1")).to_be_visible()
    assert "format: slot id: 1 prepare: exFAT" in one_deck.commands
    assert not one_deck.cards["1"]


def test_language_is_remembered(app, api, page):
    open_app(page, app)
    page.get_by_role("button", name="Svenska").click()
    expect(page.get_by_role("button", name="Spara inställningar")).to_be_visible()
    page.reload()
    expect(page.get_by_role("button", name="Spara inställningar")).to_be_visible()
    page.get_by_role("button", name="English").click()
    expect(page.get_by_role("button", name="Save settings")).to_be_visible()
