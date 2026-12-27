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


def test_two_people_can_change_the_schedule_at_the_same_time(app, api, one_deck, page, context):
    first, second = start_time(600), start_time(700)
    api.post("/api/schedule", json=[
        {"id": "a", "planned_title": "Opening", "start_time": first},
        {"id": "b", "planned_title": "Finale", "start_time": second},
    ]).raise_for_status()
    colleague = context.new_page()
    rows = "#schedule-matrix-container .schedule-row-item"
    for each in (page, colleague):
        open_app(each, app)
        expect(each.locator(rows)).to_have_count(2)

    colleague.locator(rows).nth(1).get_by_label("Title").fill("Grand Finale")
    expect(colleague.locator(".schedule-save-status").first).to_contain_text("Saved")
    title = page.locator(rows).nth(0).get_by_label("Title")
    title.fill("Grand Opening")
    expect(page.get_by_text("Someone else changed the schedule too.")).to_be_visible()
    expect(page.locator(rows).nth(1).get_by_label("Title")).to_have_value("Grand Finale")
    expect(title).to_have_value("Grand Opening")
    expect(title).to_be_focused()
    assert [event["planned_title"] for event in api.get("/api/schedule").json()] == ["Grand Opening", "Grand Finale"]


def test_a_damaged_schedule_is_reported(app, one_deck, tmp_path, page):
    (tmp_path / "data" / "schedule.json").write_text("[{")
    open_app(page, app)
    expect(page.get_by_text("Damaged files cannot be read")).to_contain_text("schedule.json")
