"""Home records reading only after its actual notice cards have been attached."""
import os
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, route_fetch, sign_in, wait_held  # noqa: F401
from .test_announcement_receipts import counts, notice, notes, receipts, required_links

pytestmark = pytest.mark.browser


@pytest.mark.parametrize("late_content", [False, True], ids=["normal", "late-card"])
def test_home_records_only_rendered_announcements_after_mount(browser, live_server, h, late_content):
    context, page = sign_in(browser, live_server, "staff")
    try:
        expect(page.locator(".home-notice-list")).to_be_attached()
        navigate(page, "inbox")
        rows = [notice(h, {"roles": ["staff"]}, name=name,
            importance="must_acknowledge" if index == 0 else "normal")
            for index, name in enumerate(("A required notice", "C team notice", "D team notice", "E later notice", "F later notice"))]
        resource = h.command("coordinator", "catalogue.create", {"catalogue": "department_content", "reason": "Share a resource",
            "value": {"name": "B staff resource", "kind": "link", "url": "https://example.org/resource",
                "starts_on": "2020-01-01", "audience": {"roles": ["staff"]}}})["record"]
        # Made elsewhere by the harness, whose live change stays in the test process (SQLite): the tab learns of it as a
        # fresh tab does, so Home's content read below is the server's, not the reply kept since sign-in .
        page.reload()
        expect(page.locator("#main")).to_have_attribute("data-loaded-view", "inbox")
        seen_calls = []

        def check_command(route):
            value = route.request.post_data_json
            if value["kind"] == "department_content.seen":
                listing = page.locator(".home-notice-list")
                assert listing.evaluate("node => node.isConnected")
                rendered_ids = listing.locator("[data-notice-id]").evaluate_all("nodes => nodes.map(node => node.dataset.noticeId)")
                assert value["payload"]["ids"] == rendered_ids
                seen_calls.append(rendered_ids)
            route.continue_()

        page.route("**/api/commands", check_command)
        held = []
        if late_content:
            page.route("**/api/content?*", lambda route: held.append((route, route_fetch(route))))
            navigate(page, "home")
            wait_held(page, held)
            skeleton = page.locator(".home-notices .loading")
            expect(skeleton).not_to_have_class(re.compile(r"\bsk-wait\b"))
            expect(page.locator(".home-notice-list")).to_have_count(0)
            assert seen_calls == []
            assert all(counts(h, row["id"])["read"] == 0 for row in rows)

        with page.expect_response(lambda response: response.url.endswith("/api/commands")
                and response.request.post_data_json.get("kind") == "department_content.seen") as recorded:
            if late_content:
                route, response = held.pop()
                assert response.ok
                route.fulfill(response=response)
            else:
                navigate(page, "home")
        assert recorded.value.ok
        # SW3-D-19: inject the synthetic failure after Home has drawn; page changes clear an older page's save error.
        page.evaluate("window.dispatchEvent(new CustomEvent('rota-save-failed', {detail: {kind: 'request.create', message: 'Synthetic edit failed'}}))")
        expect(page.locator("#save-state")).to_have_attribute("aria-label", "Not saved: Synthetic edit failed")
        expect(page.locator(".home-notice-list li")).to_have_count(4)
        expect(page.locator(".home-notice-list")).to_contain_text(resource["name"])
        expected_ids = [row["id"] for row in rows[:3]]
        assert seen_calls == [expected_ids]
        for index, row in enumerate(rows):
            own = receipts(h, row["id"])["receipts"][0]
            assert bool(own["read_at"]) == (index < 3)
            assert own["acknowledged_at"] is None
        assert counts(h, resource["id"])["read"] == 0
        navigate(page, "inbox")
        assert seen_calls == [expected_ids]
    finally:
        context.close()


def test_home_never_hides_pending_acknowledgements_behind_the_limit(browser, live_server, h):
    required = [notice(h, {"roles": ["staff"]}, importance="must_acknowledge", name=f"Required {index}") for index in range(5)]
    for name in ("X normal notice", "Y normal notice"):
        notice(h, {"roles": ["staff"]}, name=name)
    context, page = sign_in(browser, live_server, "staff")
    try:
        items = page.locator(".home-notice-list li")
        need = page.locator('.home-needs-list li[data-need="acknowledge"]')
        expect(need).to_have_count(1)
        expect(need).to_contain_text("5 notices to acknowledge")
        expect(items).to_have_count(5)
        fifth = items.filter(has_text="Required 4")
        fifth.get_by_role("button", name="I acknowledge: Required 4", exact=True).click()
        expect(fifth.get_by_text("Acknowledged", exact=True)).to_be_visible()
        assert receipts(h, required[4]["id"])["receipts"][0]["acknowledged_at"]

        page.get_by_role("button", name="Show all 7 notices").click()
        expect(items).to_have_count(7)
        expect(page.locator(".home-notice-list")).to_be_focused()
        expect(page.get_by_role("button", name="Show all 7 notices")).to_have_count(0)
        expect(items.filter(has_text="Required 4").get_by_text("Acknowledged", exact=True)).to_be_visible()
        expect(items.filter(has_text="Y normal notice")).to_be_visible()
    finally:
        context.close()


def test_home_only_announcement_can_be_acknowledged_among_required_links(browser, live_server, h):
    links = required_links(h)
    row = notice(h, {"roles": ["staff"]}, importance="must_acknowledge", name="Z required announcement")
    context, page = sign_in(browser, live_server, "staff")
    try:
        card = page.locator(".home-notice-list li").filter(has_text=row["name"])
        expect(card).to_be_visible()
        card.get_by_role("button", name="I acknowledge: " + row["name"], exact=True).click()
        expect(card.get_by_text("Acknowledged", exact=True)).to_be_visible()
        own = receipts(h, row["id"])["receipts"][0]
        assert own["read_at"] and own["acknowledged_at"] and own["delivered_at"] is None
        assert notes(h, row["id"]) == []

        page.reload()
        expect(card).to_have_count(0)
        expect(page.locator(".home-notice-list li")).to_have_count(4)
        for link in links:
            expect(page.locator(".home-notice-list")).to_contain_text(link["name"])
            assert counts(h, link["id"])["read"] == 0
    finally:
        context.close()


def test_home_keeps_notices_unread_until_the_server_records_them(browser, live_server, h):
    """A refused read marker leaves Home's notices unread and says so under the list with Retry; Retry records them
    (sendReceipts). A late refusal for the list that Show all has since sent again says nothing: the newer send decides."""
    rows = [notice(h, {"roles": ["staff"]}, name=f"Pending notice {index}") for index in range(5)]
    context, page = sign_in(browser, live_server, "staff", route="inbox")
    try:
        # The first send is refused: nothing is recorded, and the notices it named stay unread.
        refusal = {"error": {"code": "SYNTHETIC_REFUSAL", "message": "The notices were not marked read."}}
        page.route("**/api/commands", lambda route: route.fulfill(status=409, json=refusal)
                   if route.request.post_data_json["kind"] == "department_content.seen" else route.continue_())
        navigate(page, "home")
        failure = page.locator(".home-notice-unread")
        expect(failure).to_contain_text("Couldn’t mark 4 notices as read.")
        expect(failure).to_contain_text("The notices were not marked read.")
        shown = page.locator(".home-notice-list [data-notice-id]").evaluate_all("nodes => nodes.map(node => node.dataset.noticeId)")
        assert len(shown) == 4
        assert all(counts(h, row["id"])["read"] == 0 for row in rows)

        page.unroute("**/api/commands")
        with page.expect_response(lambda response: response.url.endswith("/api/commands")
                and response.request.post_data_json.get("kind") == "department_content.seen") as recorded:
            failure.get_by_role("button", name="Retry").click()
        assert recorded.value.ok
        assert recorded.value.request.post_data_json["payload"]["ids"] == shown
        expect(failure).to_have_count(0)
        assert {row["id"] for row in rows if counts(h, row["id"])["read"] == 1} == set(shown)

        # Show all sends all five; the four-notice send it superseded is refused only afterwards.
        held = []

        def hold_seen(route):
            if route.request.post_data_json["kind"] == "department_content.seen":
                held.append(route)
            else:
                route.continue_()
        page.route("**/api/commands", hold_seen)
        page.reload()
        expect(page.locator("#main")).to_have_attribute("data-loaded-view", "home")
        wait_held(page, held)
        page.get_by_role("button", name="Show all 5 notices").click()
        wait_held(page, held, count=2)
        superseded, everything = held
        assert len(everything.request.post_data_json["payload"]["ids"]) == 5
        superseded.fulfill(status=409, json=refusal)
        # The refusal's own response event can land after fulfill() returns: wait for the five-notice send by its ids.
        with page.expect_response(lambda response: response.url.endswith("/api/commands")
                and response.request.post_data_json.get("kind") == "department_content.seen"
                and len(response.request.post_data_json["payload"]["ids"]) == 5) as recorded:
            everything.continue_()
        assert recorded.value.ok
        expect(page.locator(".home-notice-list li")).to_have_count(5)
        expect(failure).to_have_count(0)
        assert all(counts(h, row["id"])["read"] == 1 for row in rows)
    finally:
        context.close()


LONG_WORD = "Averyveryverylongannouncementtitlewithoutasinglespaceinthewholeofit"[:65]
LONG_TEXT = "\n".join(["Please read this carefully.", "", "Bring with you:", "- your badge", "- your locker key", "- the new form",
                       "", "The form is at https://example.invalid/forms/winter-arrangements?step=1&view=all.",
                       "<b>Nothing here is markup</b>, nor is javascript:alert(1)", *(f"Synthetic paragraph {n}." for n in range(1, 13))])
SHOTS = os.getenv("ANNOUNCEMENT_SHOTS")  # a folder: pictures for a hand-off


def shot(page, name):
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, name + ".png"), animations="disabled")


@pytest.mark.parametrize("size", [(1440, 900), (390, 844)], ids=["desktop", "phone"])
def test_a_long_announcement_wraps_and_keeps_its_lines_its_list_and_its_link(browser, live_server, h, size):
    """#4567: a title that is one 65-letter word, and a long message with a list and a link. The page keeps its width, the
    first lines, "More" and "I acknowledge" are in sight, and the opened text is as it was written."""
    notice(h, {"roles": ["staff"]}, importance="must_acknowledge", name="Winter arrangements for all clinics", description=LONG_TEXT)
    notice(h, {"roles": ["staff"]}, importance="important", name=LONG_WORD, description="Short.")
    context, page = sign_in(browser, live_server, "staff", viewport={"width": size[0], "height": size[1]}, phone_notice=size[0] == 390)
    wide = "() => [document.documentElement, document.querySelector('.workspace-shell'), document.querySelector('#main')].map(n => n.scrollWidth - n.clientWidth)"
    try:
        items = page.locator(".home-notice-list li")
        first, second = items.filter(has_text="Winter arrangements"), items.filter(has_text=LONG_WORD)
        text, read = first.locator(".home-notice-text"), first.get_by_role("button", name="More: Winter arrangements for all clinics", exact=True)
        expect(read).to_be_visible()
        assert page.evaluate(wide) == [0, 0, 0]
        box, title = second.bounding_box(), second.locator("strong").bounding_box()
        assert title["x"] + title["width"] <= box["x"] + box["width"] + 1  # inside its card, nothing cut away
        assert second.locator("strong").evaluate("n => n.scrollWidth - n.clientWidth") == 0
        assert size[0] > 390 or title["height"] > 30  # the wide card has room for 65 letters on one line, the phone has not
        expect(second.get_by_role("button", name=re.compile("^More"))).to_have_count(0)  # nothing more to read
        assert text.bounding_box()["height"] < 100
        first.scroll_into_view_if_needed()
        shot(page, f"after-{size[0]}-folded")
        ack = first.get_by_role("button", name=re.compile("^I acknowledge"))
        assert ack.bounding_box()["y"] - text.bounding_box()["y"] < 200  # beside the text, not a page below it

        read.click()
        less = first.get_by_role("button", name="Show less: Winter arrangements for all clinics", exact=True)
        expect(less).to_be_focused()
        assert text.inner_text().split("\n") == LONG_TEXT.split("\n")
        link = text.get_by_role("link")
        expect(link).to_have_count(1)
        expect(link).to_have_attribute("href", "https://example.invalid/forms/winter-arrangements?step=1&view=all")
        assert page.evaluate(wide) == [0, 0, 0]
        shot(page, f"after-{size[0]}-open")
        less.click()
        expect(read).to_be_visible()

        # One card may never widen the page, whatever stands in it.
        second.evaluate("n => {const wide = document.createElement('div'); wide.append('x'.repeat(900)); wide.dataset.wide = ''; n.append(wide); const s = new CSSStyleSheet(); s.replaceSync('[data-wide]{white-space:nowrap;overflow-wrap:normal;width:3000px}'); document.adoptedStyleSheets = [...document.adoptedStyleSheets, s];}")
        assert page.evaluate(wide) == [0, 0, 0]
    finally:
        context.close()
