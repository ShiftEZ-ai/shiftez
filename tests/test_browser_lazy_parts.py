"""#4914, in a real browser: a part of the app that is read when first opened works offline from the installed copy, says
that it needs a connection without one, and asks for a reload once a release has replaced its files. Nobody decides
without it: a late part still comes, and one that does not come says so and keeps the decision back."""
import re

import pytest
from playwright.sync_api import expect

from packages.web_assets import bundle_directory

from .test_browser import IMPORT_BUNDLE, browser, bundle_file, expect_loaded, holding, live_server, navigate, sign_in  # noqa: F401 -- fixtures
from .test_browser_autoschedule_review import DESKTOP, _open, _run
from .test_browser_schedule import at
from .test_duty_staffing_approval import REASON, duty_type, edit, save

pytestmark = pytest.mark.browser
OFFLINE = "This part of the app needs a connection the first time it opens. Connect and try again."
OUTDATED = "This page is from an earlier version of the app. Reload to open this part."
MISSING = "This part of the app is missing."


def part_file(module):
    """The bundle's own file of a part: its module's name and a hash (scripts/bundle_web.mjs)."""
    return bundle_file(module + "-*.js")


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
        # The file a test reaches the list by is no part of the app, so the installed copy has none: read it first.
        page.evaluate(f"async () => {{ window.appParts = (await ({IMPORT_BUNDLE})('lazy_part.js')).PARTS; }}")
        context.set_offline(True)
        # Every part, and none asks for a connection.
        assert page.evaluate("""async () => {
            const parts = Object.entries(window.appParts), lost = [];
            for (const [name, part] of parts) await part().catch(error => lost.push(name + ': ' + error.message));
            return [parts.length > 40, lost];
        }""") == [True, []]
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
        page.route(part_file("home"), lambda route: route.fulfill(status=404, body=""), times=1)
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
            held.hold(part_file("leave_balances"))
            open_allowances(page)
            search = page.locator("#main input[type=search]").first
            search.click()
            search.press_sequentially("ann")
            with page.expect_response(part_file("leave_balances")):
                held.release(part_file("leave_balances"))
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
            held.hold(part_file("person_card"))
            with page.expect_request(part_file("person_card")):  # the first one's page is being built
                page.evaluate("id => { location.hash = '#people?open=' + id; }", first["id"])
            page.evaluate("id => { location.hash = '#people?open=' + id; }", second["id"])
            held.release(part_file("person_card"))
            panel = page.locator(".dock-panel.person-panel")
            expect(panel).to_be_visible(timeout=20000)
            expect(panel).to_have_count(1)
            expect(panel).to_contain_text(second["display_name"])
            expect(page).to_have_url(f"{live_server}/#people?open={second['id']}")
    finally:
        context.close()


# Decisions. `late`: the part comes after everything else. `fails`: it does not come, until the person asks again.
both = pytest.mark.parametrize("fails", [False, True], ids=["late", "fails"])


def refuse(page, module):
    page.route(part_file(module), lambda route: route.abort())


@both
def test_a_review_opens_with_everything_it_shows_or_says_why_not(browser, live_server, h, fails):  # noqa: F811
    """The whole dialog is the part. The page settles its own address while it waits (#schedule, then the week and the
    rota): that once dropped the review without a word."""
    w = h.shift(h.workspace("Synthetic late review"))["workspace"]
    w = h.shift(w, *at(6), people=[])["workspace"]
    empty = next(s for s in h.detail(w)["shifts"] if not s["participants"])
    w = h.command("coordinator", "shift.action", {"workspace_id": w["id"], "shift_ids": [empty["id"]], "action": "cancel",
                  "reason": "Synthetic closure"}, revision=w["revision"])["workspace"]
    w = h.lifecycle(w, "submit")["workspace"]
    context, page = sign_in(browser, live_server, "approver", route="inbox")
    review = page.get_by_role("dialog", name="Approve rota", exact=True)
    try:
        with holding(page) as held:
            if fails:
                refuse(page, "governance")
            else:
                held.hold(part_file("governance"))
            with page.expect_response(lambda r: f"/{w['id']}/fix-list" in r.url):
                page.evaluate("id => { location.hash = '#schedule?approve=' + id; }", w["id"])
            if fails:
                said = page.locator(".toast.error").filter(has_text="Couldn’t load the review.")
                expect(said).to_contain_text(MISSING)
                expect(review).to_have_count(0)
                page.unroute(part_file("governance"))
                said.get_by_role("button", name="Retry", exact=True).click()
            else:
                expect(page).to_have_url(re.compile("#schedule$"))
                expect(review).to_have_count(0)
                held.release(part_file("governance"))
                expect(page).to_have_url(re.compile(f"#schedule/week/.*edit={w['id']}"))
            expect(review.get_by_role("region", name="Closed sessions", exact=True)).to_contain_text("Synthetic closure")
            expect(review.get_by_role("button", name="Approve rota", exact=True)).to_be_enabled()
    finally:
        context.close()
    assert h.detail(w)["workspace"]["status"] == "submitted"


def lower_staffing(h):
    """A duty type whose lower staffing limit waits for an independent approver."""
    duty = duty_type(h)
    save(h, duty, edit(duty))
    return duty


@both
def test_a_pressed_review_opens_late_or_says_why_not(browser, live_server, h, fails):  # noqa: F811
    """The way of every dialog and panel opened by a press (lazy_part.ts later)."""
    duty = lower_staffing(h)
    context, page = sign_in(browser, live_server, "approver", route="rules")
    panel = page.get_by_role("region", name="Duty staffing approvals")

    def press():
        page.get_by_role("button", name="Duty staffing approvals", exact=True).click()
    try:
        with holding(page) as held:
            if fails:
                refuse(page, "duty_staffing")
                press()
                expect(page.locator(".toast.error")).to_contain_text(MISSING)
                expect(panel).to_have_count(0)
                page.unroute(part_file("duty_staffing"))
                press()
            else:
                held.hold(part_file("duty_staffing"))
                with page.expect_request(part_file("duty_staffing")):
                    press()
                expect(panel).to_have_count(0)
                held.release(part_file("duty_staffing"))
            panel.get_by_role("button", name=f"Review {duty['name']}", exact=True).click()
            expect(page.get_by_role("dialog", name=f"Review staffing for {duty['name']}", exact=True)).to_contain_text(REASON)
    finally:
        context.close()


def kept_back_until_drawn(page, held, module, name, fails, open_dialog, decide, drawn):
    """A part inside a dialog, beside its decision: held in words until the part is drawn, and nothing is sent."""
    sent = []
    page.on("request", lambda r: sent.append(r.post_data_json["kind"]) if r.url.endswith("/api/commands") else None)
    if fails:
        refuse(page, module)
    else:
        held.hold(part_file(module))
    dialog = open_dialog()
    button = decide(dialog)
    words = f"Couldn’t load {name}." if fails else f"Loading {name}…"
    expect(button).to_have_attribute("aria-disabled", "true")
    expect(button).to_have_accessible_description(re.compile(re.escape(words)))
    button.dispatch_event("click")
    expect(page.locator(".toast").filter(has_text=words)).to_be_visible()
    if fails:
        page.unroute(part_file(module))
        dialog.locator(".why-unavailable").get_by_role("button", name="Retry", exact=True).click()
    else:
        held.release(part_file(module))
    expect(drawn(dialog)).to_have_count(1)
    expect(button).not_to_have_attribute("aria-disabled", "true")
    expect(button).not_to_have_accessible_description(re.compile("Loading|Couldn’t load"))
    assert not sent
    return button


@both
def test_a_duty_type_is_not_saved_before_what_waits_is_shown(browser, live_server, h, fails):  # noqa: F811
    duty = lower_staffing(h)
    context, page = sign_in(browser, live_server, "admin", route="inbox")

    def open_dialog():
        navigate(page, f"configuration/assignment_types?open={duty['id']}")
        return page.get_by_role("dialog", name="Edit duty type", exact=True)
    try:
        with holding(page) as held:
            kept_back_until_drawn(page, held, "duty_staffing", "what waits for approval", fails, open_dialog,
                                  lambda dialog: dialog.locator("button[type=submit]"),
                                  lambda dialog: dialog.get_by_text("Waiting for staffing approval", exact=True))
    finally:
        context.close()


@both
def test_a_proposal_is_not_applied_before_its_issues_are_there(browser, live_server, h, fails):  # noqa: F811
    w = h.shift(h.workspace("Synthetic proposal"), start="2026-10-05T08:00:00+02:00", end="2026-10-05T12:00:00+02:00", people=[])["workspace"]
    context, page, panel = _open(browser, live_server, h, w, DESKTOP, "light")

    def open_dialog():
        panel.get_by_role("button", name="Review latest result", exact=True).click()
        return page.get_by_role("dialog", name="Auto-schedule results")
    try:
        _run(page, h, panel)
        with holding(page) as held:
            apply = kept_back_until_drawn(page, held, "check_issues", "the issues", fails, open_dialog,
                                          lambda dialog: dialog.get_by_role("button", name="Apply the change", exact=True),
                                          lambda dialog: dialog.locator("details.auto-run-details section.panel"))
            expect(apply).to_be_enabled()
    finally:
        context.close()
