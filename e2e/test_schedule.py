"""The schedule, which gives the recordings their names."""

from conftest import open_app, start_time
from playwright.sync_api import expect


def test_an_event_added_by_hand_is_saved_and_can_be_made_active(app, one_deck, page):
    open_app(page, app)
    date, time = start_time(minutes=600).split()
    page.get_by_role("button", name="+ Add event").click()
    row = page.locator("#schedule-matrix-container .schedule-row-item")
    row.get_by_label("Title").fill("Late Concert")
    row.get_by_label("Date").fill(date)
    row.get_by_label("Time").fill(time)
    row.get_by_role("button", name="Set active").click()
    expect(page.locator("#hud-active-title")).to_have_text("Late Concert")

    page.reload()
    expect(row.get_by_label("Title")).to_have_value("Late Concert")
    expect(row.get_by_label("Time")).to_have_value(time)
    expect(page.locator("#hud-active-title")).to_have_text("Late Concert")

    page.get_by_role("button", name="Web Presenter", exact=True).click()
    expect(page.locator("#wp-hud-active-title")).to_have_text("Late Concert")
    expect(page.locator("#wp-schedule-matrix").get_by_label("Title")).to_have_value("Late Concert")


def test_the_event_that_is_due_becomes_active_by_itself(app, one_deck, page):
    open_app(page, app)
    csv = f"title;start_time\nSoundcheck;{start_time(-180)}\nOpening;{start_time()}\nFinale;{start_time(180)}\n"
    page.locator("#plugin-selector").select_option(label="CSV Schedule Upload")
    page.locator("#plugin-file-input").set_input_files(
        {"name": "schedule.csv", "mimeType": "text/csv", "buffer": csv.encode()}
    )
    page.locator("#plugin-upload-button").click()
    expect(page.get_by_text("3 events were imported.")).to_be_visible()
    expect(page.locator("#schedule-matrix-container .schedule-row-item")).to_have_count(3)
    expect(page.locator("#hud-active-title")).to_have_text("Opening")
