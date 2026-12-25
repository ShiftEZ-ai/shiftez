"""#4914, in a real browser: a part of the app that is read when first opened works offline from the installed copy, says
that it needs a connection without one, and asks for a reload once a release has replaced its files."""
import pytest
from playwright.sync_api import expect

from packages.web_assets import bundle_directory

from .test_browser import IMPORT_BUNDLE, browser, expect_loaded, holding, live_server, sign_in  # noqa: F401 -- fixtures

pytestmark = pytest.mark.browser
OFFLINE = "This part of the app needs a connection the first time it opens. Connect and try again."
OUTDATED = "This page is from an earlier version of the app. Reload to open this part."


def leave_types(browser, origin, **options):  # noqa: F811
    context, page = sign_in(browser, origin, "admin", route="inbox", **options)  # Home would bring the part along
    page.goto(origin + "/#configuration/leave_types")
    expect(page.get_by_role("button", name="Leave allowances")).to_be_visible(timeout=20000)
    return context, page


def open_allowances(page):
    page.get_by_role("button", name="Leave allowances").click()


def test_a_first_press_offline_says_so_and_works_once_connected(browser, live_server, h):  # noqa: F811
    context, page = leave_types(browser, live_server)
    try:
        faults = []
        page.on("pageerror", lambda error: faults.append(str(error)))
        context.set_offline(True)
        open_allowances(page)
        expect(page.locator(".toast.error")).to_contain_text(OFFLINE)
        expect(page.locator("dialog[open]")).to_have_count(0)
        context.set_offline(False)
        open_allowances(page)
        expect(page.locator("dialog[open]")).to_be_visible()
        assert not faults
    finally:
        context.close()


def test_the_installed_copy_opens_every_part_offline(browser, live_server, h):  # noqa: F811
    context, page = leave_types(browser, live_server, service_workers="allow")
    try:
        page.evaluate("() => navigator.serviceWorker.ready")
        page.wait_for_function("() => navigator.serviceWorker.controller !== null")
        context.set_offline(True)
        # Every part, and none asks for a connection.
        assert page.evaluate(f"""(async load => {{
            const parts = Object.entries((await load('lazy_part.js')).PARTS), lost = [];
            for (const [name, part] of parts) await part().catch(error => lost.push(name + ': ' + error.message));
            return [parts.length > 40, lost];
        }})({IMPORT_BUNDLE})""") == [True, []]
        open_allowances(page)  # what it then says is of its own read, which does need the server
        expect(page.locator(".toast.error")).to_contain_text("The server could not be reached")
        expect(page.locator(".toast.error")).not_to_contain_text(OFFLINE)
    finally:
        context.close()


def test_an_open_page_asks_for_a_reload_after_a_release(browser, live_server, h):  # noqa: F811
    context, page = leave_types(browser, live_server)
    try:
        own = bundle_directory().name
        # The server after a release: this page's files are gone, and the worker's file names the new ones.
        page.route(f"**/assets/{own}/**", lambda route: route.fulfill(status=404, body=""))
        page.route("**/sw.js", lambda route: route.fulfill(content_type="text/javascript", body=f"const SHELL = 'rota-shell-{'b' * 64}';"))
        open_allowances(page)
        expect(page.locator(".toast.error")).to_contain_text(OUTDATED)
        bar = page.locator(".update-bar")
        expect(bar).to_contain_text("is ready")
        with page.expect_navigation(wait_until="commit"):
            bar.get_by_role("button", name="Reload").click()
    finally:
        context.close()


def test_opening_a_page_after_a_release_lands_on_the_new_one(browser, live_server, h):  # noqa: F811
    context, page = sign_in(browser, live_server, "coordinator", route="inbox")
    try:
        own = bundle_directory().name
        page.route(f"**/assets/{own}/home.js", lambda route: route.fulfill(status=404, body=""), times=1)
        page.route("**/sw.js", lambda route: route.fulfill(content_type="text/javascript", body=f"const SHELL = 'rota-shell-{'b' * 64}';"))
        with page.expect_navigation(wait_until="commit"):  # nothing unsaved: the page reloads onto the release by itself
            page.locator("#department-nav [data-route=home]").click()
        expect_loaded(page, "home")
    finally:
        context.close()


def test_a_part_that_arrives_late_leaves_someone_typing_alone(browser, live_server, h):  # noqa: F811
    context, page = leave_types(browser, live_server)
    try:
        with holding(page) as held:
            held.hold("**/leave_balances.js")
            open_allowances(page)
            search = page.locator("#main input[type=search]").first
            search.click()
            search.press_sequentially("ann")
            with page.expect_response("**/leave_balances.js"):
                held.release("**/leave_balances.js")
            # The part is here (the page's own copy of it), so a window would have opened by now.
            page.evaluate(f"""(async load => {{ await (await load('lazy_part.js')).PARTS.leaveBalances();
                await new Promise(done => setTimeout(done, 50)); }})({IMPORT_BUNDLE})""")
            expect(page.locator("dialog[open]")).to_have_count(0)
            expect(search).to_be_focused()
            search.press_sequentially("ual")
            expect(search).to_have_value("annual")
        open_allowances(page)  # the next press opens it at once
        expect(page.locator("dialog[open]")).to_be_visible()
    finally:
        context.close()


def test_another_person_asked_for_meanwhile_is_the_one_who_opens(browser, live_server, h):  # noqa: F811
    # A reader of the directory: their People page does not wait for the card, as a planner's does.
    first, second = h.client("staff").get("/api/directory").json()["people"][:2]
    context, page = sign_in(browser, live_server, "staff", route="inbox")
    try:
        with holding(page) as held:
            held.hold("**/person_card.js")
            page.evaluate("id => { location.hash = '#people?open=' + id; }", first["id"])
            page.wait_for_timeout(300)  # the first one's page is being built
            page.evaluate("id => { location.hash = '#people?open=' + id; }", second["id"])
            held.release("**/person_card.js")
            panel = page.locator(".dock-panel.person-panel")
            expect(panel).to_be_visible(timeout=20000)
            expect(panel).to_have_count(1)
            expect(panel).to_contain_text(second["display_name"])
            expect(page).to_have_url(f"{live_server}/#people?open={second['id']}")
    finally:
        context.close()
