"""Playing clips from a deck."""

from conftest import deck_card, open_app
from playwright.sync_api import expect


def test_upload_a_file_and_play_it(app, one_deck, page):
    open_app(page, app)
    deck_card(page, "Camera 1").get_by_role("button", name="Recordings", exact=True).click()
    dialog = page.locator("#deck-recordings-modal")
    expect(dialog.get_by_text("No recordings found in this slot.")).to_be_visible()
    dialog.get_by_label("Upload playback file").set_input_files(
        {"name": "Intro.mov", "mimeType": "video/quicktime", "buffer": b"intro film"}
    )
    dialog.get_by_role("button", name="Upload", exact=True).click()
    expect(dialog.get_by_text("Uploaded Intro.mov")).to_be_visible()
    assert one_deck.cards["1"] == {"Intro.mov": b"intro film"}

    dialog.get_by_role("button", name="Refresh clips").click()
    dialog.get_by_label("Select clip").select_option("1")
    dialog.get_by_role("button", name="Play", exact=True).click()
    expect(dialog.get_by_text("Playback started.")).to_be_visible()
    assert [c for c in one_deck.commands if c.startswith(("goto", "play"))] == ["goto: clip id: 1", "play"]
    dialog.get_by_role("button", name="Close", exact=True).click()
    expect(deck_card(page, "Camera 1")).to_contain_text("Playing")
