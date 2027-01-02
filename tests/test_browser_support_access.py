"""Support access in the browser: ask, approve, read under the bar, leave, and lose it at once."""
import re
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from sqlalchemy import update

from apps.api import models as m

from .test_accounts import PASSWORD, anonymous, sign_in as api_sign_in, token_of
from .test_browser import browser, expect_loaded, holding, live_server, navigate, new_context, reads_settled, route_fetch, sign_in, wait_held  # noqa: F401
from .test_browser_accounts import users_file  # noqa: F401
from .test_browser_rule_catalogue import shot
from .test_browser_sign_out import start_sign_out
from .test_platform_organisations import PATH, REASON, value
from .test_support_access import ask, change, decide

pytestmark = pytest.mark.browser


def confirm(page, label):
    dialog = page.get_by_role("dialog").last
    dialog.get_by_label("Reason", exact=True).fill(REASON)
    dialog.get_by_role("button", name=label, exact=True).click()


def as_harbour_admin(page, server, password=PASSWORD):
    page.goto(server)
    page.get_by_label("Username or email", exact=True).fill("avery.quill")
    page.get_by_role("button", name="Continue", exact=True).click()
    page.get_by_label("Password", exact=True).fill(password)
    page.get_by_role("button", name="Sign in", exact=True).click()
    expect(page.get_by_role("button", name=re.compile("^Account menu, .*Avery Quill"))).to_be_visible()


@pytest.fixture
def harbour(users_file, live_server, h):  # noqa: F811
    object.__setattr__(h.settings, "identity_users_file", str(users_file))  # the server under test reads it from its environment
    made = h.client("operator").post(PATH, json=value())
    assert made.status_code == 200, made.text
    accepted = anonymous(h).post("/api/account-links/" + token_of(made.json()), json={"password": PASSWORD})
    assert accepted.status_code == 200, accepted.text
    return made.json()["organisation"]["id"]


def test_support_reads_only_what_the_organisation_approved(harbour, browser, live_server, h):  # noqa: F811
    context, page = sign_in(browser, live_server, "operator")
    theirs = new_context(browser)
    try:
        def panel():
            navigate(page, "console/organisations")
            page.get_by_role("button", name="Harbour Logistics (test)", exact=True).click()
            return page.locator(".support-access")

        support = panel()
        support.get_by_role("button", name="Request access", exact=True).click()
        expect(page.get_by_role("dialog").get_by_label("For", exact=True)).to_have_value("4")
        shot(page, "support-request")
        confirm(page, "Send request")
        expect(support).to_contain_text("Waiting for an answer")
        expect(support.get_by_role("button", name="Open", exact=True)).to_have_count(0)

        admin = theirs.new_page()
        as_harbour_admin(admin, live_server)
        navigate(admin, "access/support")
        row = admin.get_by_role("row").filter(has_text="Night warehouse (test)")
        expect(row).to_contain_text(REASON)
        shot(admin, "support-organisation-pending")
        row.get_by_role("button", name="Approve", exact=True).click()
        # Whoever approves is told how much an auditor reads.
        expect(admin.get_by_role("dialog").last).to_contain_text("away, not why")
        shot(admin, "support-approve")
        confirm(admin, "Approve")
        expect(row).to_contain_text("Approved")

        page.reload()
        support = panel()
        expect(support).to_contain_text("Until")
        shot(page, "support-operator-open")
        support.get_by_role("button", name="Open", exact=True).click()
        bar = page.get_by_role("region", name="Support access")
        expect(bar).to_contain_text("Harbour Logistics (test) · Night warehouse (test)")
        expect(page.get_by_role("button", name=re.compile("^Console"))).to_have_count(0)
        shot(page, "support-session")
        bar.get_by_role("button", name="Leave", exact=True).click()
        expect(page.get_by_role("button", name=re.compile("^Console"))).to_have_count(1)
        expect(bar).to_have_count(0)

        panel().get_by_role("button", name="Open", exact=True).click()
        expect(bar).to_be_visible()
        row.get_by_role("button", name="End access", exact=True).click()
        confirm(admin, "End access")
        expect(row).to_contain_text("Ended")
        # The open page loses it without being touched.
        expect(page.get_by_text(re.compile("Support access to that organisation has ended"))).to_be_visible(timeout=20_000)
        expect(page.get_by_text("Night warehouse (test)")).to_have_count(0)
        shot(page, "support-ended")
    finally:
        theirs.close()
        context.close()


@pytest.fixture
def approved(harbour, h):  # noqa: F811
    """A support request the organisation has approved, for the operator to open. Gives the two ways it can end early."""
    admin, _ = api_sign_in(h, "avery.quill", PASSWORD)
    grant = decide(admin, ask(h, harbour))
    return {"withdrawn": lambda: decide(admin, grant, "end"),
            "expired": lambda: change(h, harbour, update(m.SupportGrant).where(m.SupportGrant.id == grant["id"])
                                      .values(expires_at=m.now() - timedelta(minutes=1)))}


def press_open(page):
    navigate(page, "console/organisations")
    page.get_by_role("button", name="Harbour Logistics (test)", exact=True).click()
    page.locator(".support-access").get_by_role("button", name="Open", exact=True).click()


def press_leave(page):
    page.get_by_role("region", name="Support access").get_by_role("button", name="Leave", exact=True).click()


def open_support(page):
    press_open(page)
    expect(page.get_by_role("region", name="Support access")).to_be_visible()


CONSOLE = re.compile("^Console")


def test_leaving_support_while_the_page_still_reads_keeps_the_operator_signed_in(approved, browser, live_server):
    """Leaving ends the support session, so a read still on its way is refused: that is not the operator's sign-out."""
    context, page = sign_in(browser, live_server, "operator")
    signed_out = []
    context.on("request", lambda r: signed_out.append(r.url) if r.url.endswith("/auth/logout") else None)
    try:
        open_support(page)
        reads, leave = re.compile(r"/api/requests"), "**/api/support-access/leave"
        with holding(page) as held:
            held.hold(reads)
            page.evaluate("location.hash = '#requests'")
            wait_held(page, held[reads])

            def left_then_refused(route):
                reply = route_fetch(route)  # the server has ended the support session; its answer is still on its way
                with page.expect_response(lambda r: reads.search(r.url) and r.status == 401):
                    held[reads].pop(0).continue_()
                reads_settled(page, [route, *held[reads]])  # whatever the page does about the refusal comes before the answer
                route.fulfill(response=reply)

            page.route(leave, left_then_refused)
            page.get_by_role("region", name="Support access").get_by_role("button", name="Leave", exact=True).click()
            expect(page.get_by_role("button", name=CONSOLE)).to_have_count(1)
        expect(page.get_by_role("region", name="Support access")).to_have_count(0)
        assert not signed_out
    finally:
        context.close()


def test_leaving_support_in_one_tab_keeps_the_operator_signed_in_in_both(approved, browser, live_server):
    context, page = sign_in(browser, live_server, "operator")
    signed_out = []
    context.on("request", lambda r: signed_out.append(r.url) if r.url.endswith("/auth/logout") else None)
    try:
        open_support(page)
        other = context.new_page()
        other.goto(live_server)
        expect(other.get_by_role("region", name="Support access")).to_be_visible()
        page.get_by_role("region", name="Support access").get_by_role("button", name="Leave", exact=True).click()
        expect(page.get_by_role("button", name=CONSOLE)).to_have_count(1)
        other.evaluate("dispatchEvent(new Event('offline')); dispatchEvent(new Event('online'))")  # it asks the server again
        expect(other.get_by_role("button", name=CONSOLE)).to_have_count(1)
        page.reload()
        expect(page.get_by_role("button", name=CONSOLE)).to_have_count(1)
        assert not signed_out
    finally:
        context.close()


LEAVE, OPEN = "**/api/support-access/leave", re.compile(r"/api/platform/organisations/.*/support/.*/open$")


def signed_out_for_good(page, browser, server, before):
    """The sign-in form is true: neither the session the page had nor one the browser was given meanwhile still works."""
    expect(page.get_by_role("heading", name="Sign in", exact=True)).to_be_visible()
    expect(page.get_by_text("Night warehouse (test)")).to_have_count(0)
    assert page.request.get(server + "/api/me").status == 401
    old = new_context(browser, storage_state=before)
    try:
        assert old.request.get(server + "/api/me").status == 401
    finally:
        old.close()


@pytest.mark.parametrize("press, request_held", [(press_leave, LEAVE), (press_open, OPEN)], ids=["leave", "open"])
def test_sign_out_goes_ahead_of_a_support_move_without_an_answer(approved, browser, live_server, press, request_held):
    context, page = sign_in(browser, live_server, "operator")
    try:
        if press is press_leave:
            open_support(page)
        before = context.storage_state()
        with holding(page) as held:
            held.hold(request_held)
            press(page)
            wait_held(page, held[request_held])
            start_sign_out(page)
            signed_out_for_good(page, browser, live_server, before)
    finally:
        context.close()


def test_sign_out_ends_the_session_that_leaving_support_has_just_given(approved, browser, live_server):
    """The server has answered Leave and the browser holds the operator's session, but the page does not know yet."""
    context, page = sign_in(browser, live_server, "operator")
    try:
        page.route("**/api/events**", lambda route: route.abort())  # the live stream would tell the page by itself
        open_support(page)
        reads_settled(page)
        before, answered = context.storage_state(), []
        page.route(LEAVE, lambda route: answered.append(route_fetch(route)))
        with holding(page) as held:
            held.hold(re.compile("/api/pulse"))  # and so would its own check
            press_leave(page)
            wait_held(page, answered)
            assert answered[0].ok
            start_sign_out(page)
            signed_out_for_good(page, browser, live_server, before)
    finally:
        context.close()


def test_sign_out_in_another_tab_clears_a_support_page_that_is_leaving(approved, browser, live_server):
    context, page = sign_in(browser, live_server, "operator")
    try:
        open_support(page)
        before, other = context.storage_state(), context.new_page()
        other.goto(live_server)
        expect(other.get_by_role("region", name="Support access")).to_be_visible()
        with holding(page) as held:
            held.hold(LEAVE)
            press_leave(page)
            wait_held(page, held[LEAVE])
            start_sign_out(other)
            signed_out_for_good(page, browser, live_server, before)
            expect(other.get_by_role("heading", name="Sign in", exact=True)).to_be_visible()
    finally:
        context.close()


def told_by_a_read(page):
    page.evaluate("location.hash = '#requests'")


def told_by_the_stream(page):
    page.evaluate("dispatchEvent(new CustomEvent('session-expired'))")  # app.ts listen(), when the server sends `expired`


def covered(page):
    """Nothing of the organisation is left, though Leave has no answer yet and nobody was signed out."""
    cover = page.get_by_role("main").filter(has=page.get_by_role("heading", name="Leaving support access…", exact=True))
    expect(cover.get_by_role("button", name="Sign out", exact=True)).to_be_visible()
    expect(page.get_by_role("region", name="Support access")).to_have_count(0)
    expect(page.locator("dialog, nav")).to_have_count(0)
    assert "(test)" not in page.evaluate("document.body.innerText + document.title")
    return cover


@pytest.fixture
def leaving(approved, browser, live_server):
    """A support page whose Leave is held, its requests to sign out, and the cookies it had."""
    context, page = sign_in(browser, live_server, "operator")
    signed_out = []
    context.on("request", lambda r: signed_out.append(r.url) if r.url.endswith("/auth/logout") else None)
    try:
        open_support(page)
        reads_settled(page)
        before = context.storage_state()
        with holding(page) as held:
            held.hold(LEAVE)
            press_leave(page)
            wait_held(page, held[LEAVE])
            yield page, held[LEAVE], signed_out, before
    finally:
        context.close()


@pytest.mark.parametrize("how, told", [("withdrawn", told_by_a_read), ("expired", told_by_a_read), ("withdrawn", told_by_the_stream)],
                         ids=["withdrawn", "expired", "stream"])
def test_support_that_ends_while_it_is_being_left_clears_the_page_at_once(approved, leaving, how, told):
    page, leave, signed_out, _ = leaving
    approved[how]()
    told(page)
    covered(page)
    page.evaluate("location.hash = '#home'")  # Back, a link or an update draws nothing over it
    reads_settled(page, leave)
    covered(page)
    assert not signed_out


@pytest.mark.parametrize("answer", ["refused", "lost"])
def test_a_leave_that_then_fails_says_that_support_has_ended(approved, leaving, answer):
    page, leave, _, _ = leaving
    approved["withdrawn"]()
    told_by_a_read(page)
    covered(page)
    route = leave.pop()
    route.continue_() if answer == "refused" else route.abort()
    expect(page.get_by_text(re.compile("Support access to that organisation has ended"))).to_be_visible()
    expect(page.get_by_role("heading", name="Sign in", exact=True)).to_be_visible()


def test_a_late_answer_to_leave_still_returns_the_operator_to_their_console(leaving):
    page, leave, signed_out, _ = leaving
    route = leave.pop()
    reply = route_fetch(route)  # the server has ended the support session; the page waits for its answer
    told_by_a_read(page)
    covered(page)
    route.fulfill(response=reply)
    expect(page.get_by_role("button", name=CONSOLE)).to_have_count(1)
    assert not signed_out


@pytest.mark.parametrize("go", [lambda page: page.go_back(), lambda page: page.evaluate("location.hash = '#home'")], ids=["back", "link"])
def test_nothing_is_drawn_from_memory_once_leave_has_failed(approved, leaving, go):
    page, leave, signed_out, _ = leaving
    approved["withdrawn"]()
    told_by_a_read(page)
    covered(page)
    page.context.set_offline(True)
    leave.pop().abort()
    expect(page.locator("#toast-tray")).not_to_be_empty()  # the page knows that Leave failed, and cannot ask about its session
    go(page)
    expect(page).to_have_url(re.compile(r"/(#home)?$"))
    reads_settled(page)
    covered(page)
    assert not signed_out


@pytest.mark.parametrize("answer", ["read", "refused"])
def test_a_slow_answer_opens_no_panel_over_the_cover(approved, leaving, answer):
    page, leave, signed_out, _ = leaving

    def shortened(route):  # the log leaves the changes of a long entry to the entry's own read
        listed = route_fetch(route).json()
        for event in listed["events"]:
            event["detail"] = {**(event.get("detail") or {}), "input_changes_truncated": True}
        route.fulfill(json=listed)

    page.route(re.compile(r"/api/audit\?"), shortened)
    navigate(page, "system/audit")
    entry = re.compile(r"/api/audit/[^/?]+")
    with holding(page) as held:
        held.hold(entry)
        page.locator(".audit-row").first.locator(".audit-open").click()
        wait_held(page, held[entry])
        route = held[entry].pop()
        reply = route_fetch(route) if answer == "read" else None
        approved["withdrawn"]()
        told_by_the_stream(page)  # on the same page: leaving it would end the read
        covered(page)
        with page.expect_response(entry) as got:
            route.fulfill(response=reply) if reply else route.continue_()
        assert got.value.status == (200 if reply else 401)
        reads_settled(page, leave)
        covered(page)
        expect(page.get_by_role("region", name=re.compile("^Audit entry"))).to_have_count(0)
        expect(page.get_by_text("Reference", exact=True)).to_have_count(0)
    assert not signed_out


def test_sign_out_on_the_cover_signs_out(approved, leaving, browser, live_server):
    page, _, _, before = leaving
    approved["withdrawn"]()
    told_by_a_read(page)
    covered(page).get_by_role("button", name="Sign out", exact=True).click()
    signed_out_for_good(page, browser, live_server, before)


def test_a_paused_organisations_sign_in_screen_can_sign_out(harbour, browser, live_server, h):  # noqa: F811
    context = new_context(browser)
    try:
        page = context.new_page()
        as_harbour_admin(page, live_server)
        assert h.client("operator").post(f"{PATH}/{harbour}/pause", json={"reason": REASON}).status_code == 200
        page.reload()
        expect(page.get_by_text(re.compile("Access for your organisation is paused"))).to_be_visible()
        shot(page, "paused-sign-out")
        with page.expect_response(re.compile("/auth/logout")) as answer:
            page.get_by_role("button", name="Sign out", exact=True).click()
        assert answer.value.status == 200
        assert h.client("operator").post(f"{PATH}/{harbour}/reactivate", json={"reason": REASON}).status_code == 200
        page.reload()
        expect(page.get_by_role("heading", name="Sign in", exact=True)).to_be_visible()
        expect(page.get_by_text(re.compile("is paused"))).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize("department_pages", [1, 2, 3])
def test_platform_support_follows_cursor_pages(harbour, browser, live_server, department_pages):  # noqa: F811
    context, page = sign_in(browser, live_server, "operator")
    requests = []
    try:
        def support(route):
            query = parse_qs(urlsplit(route.request.url).query)
            requests.append(query)
            start = 50 if query.get("cursor") == ["next"] else 0
            department_page = int(query.get("department_cursor", ["1"])[0])
            grants = [{"id": str(uuid4()), "department": f"Synthetic department {n}", "requested_by": None, "mine": True,
                       "reason": None, "hours": 4, "state": "ended", "created_at": "2026-01-01T00:00:00Z",
                       "decided_by": None, "decided_at": None, "expires_at": None, "ended_at": "2026-01-01T01:00:00Z"}
                      for n in range(start + 1, min(start + 50, 51) + 1)]
            departments = [{"id": str(uuid4()), "name": f"Synthetic department {1 + (department_page - 1) * 50}"}]
            route.fulfill(json={"departments": departments, "grants": grants,
                                "next_cursor": "next" if start == 0 else None,
                                "departments_next_cursor": str(department_page + 1)
                                if department_page < department_pages else None})

        page.route(re.compile(r"/api/platform/organisations/.*/support"), support)
        navigate(page, "console/organisations")
        page.get_by_role("button", name="Harbour Logistics (test)", exact=True).click()
        expect(page.get_by_text("Synthetic department 51", exact=False)).to_be_visible()
        expect(page.locator(".support-access li")).to_have_count(51)
        page.get_by_role("button", name="Request access", exact=True).click()
        options = page.get_by_label("Department", exact=True).locator("option:not([disabled])")
        expect(options).to_have_text([f"Synthetic department {1 + n * 50}" for n in range(department_pages)])
        assert len(requests) == max(2, department_pages) and requests[1].get("cursor") == ["next"], requests
    finally:
        context.close()
