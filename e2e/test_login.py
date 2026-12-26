"""Who can open the app."""

from conftest import PASSWORD, open_app
from playwright.sync_api import expect


def test_first_visitor_chooses_the_password_and_others_need_it(app, page, browser):
    page.goto(app.url)
    expect(page.get_by_role("heading", name="Choose a password")).to_be_visible()
    page.get_by_label("Password", exact=True).fill(PASSWORD)
    page.get_by_label("Repeat the password").fill("something-else")
    page.get_by_role("button", name="Save and continue").click()
    expect(page.get_by_role("alert")).to_have_text("The passwords are different.")
    page.get_by_label("Repeat the password").fill(PASSWORD)
    page.get_by_role("button", name="Save and continue").click()
    expect(page.get_by_role("heading", name="HyperDecks")).to_be_visible()

    other_context = browser.new_context(locale="en-GB")
    other = other_context.new_page()
    other.goto(app.wp_url)
    other.get_by_label("Password", exact=True).fill("wrong-password")
    other.get_by_role("button", name="Log in").click()
    expect(other.get_by_role("alert")).to_have_text("Wrong password.")
    other.get_by_label("Password", exact=True).fill(PASSWORD)
    other.get_by_role("button", name="Log in").click()
    expect(other.get_by_role("heading", name="Web Presenters").first).to_be_visible()
    other_context.close()


def test_log_out(app, api, page):
    open_app(page, app)
    page.get_by_role("button", name="Log out").click()
    expect(page.get_by_role("button", name="Log in")).to_be_visible()
    page.reload()
    expect(page.get_by_role("button", name="Log in")).to_be_visible()


def test_a_new_password_logs_others_out(app, api, page, browser):
    open_app(page, app)
    other_context = browser.new_context(locale="en-GB", storage_state=page.context.storage_state())
    other = other_context.new_page()
    open_app(other, app)

    page.get_by_role("button", name="Change password").click()
    page.get_by_label("Current password").fill(PASSWORD)
    page.get_by_label("New password (at least 8 characters)").fill("a-new-password")
    page.get_by_label("Repeat the new password").fill("a-new-password")
    page.locator("#password-modal").get_by_role("button", name="Change password").click()
    expect(page.get_by_text("Password changed.")).to_be_visible()

    expect(other.get_by_role("button", name="Log in")).to_be_visible()
    expect(page.get_by_role("heading", name="HyperDecks")).to_be_visible()
    other_context.close()
