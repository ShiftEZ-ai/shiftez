"""Classic support transitions racing another tab's sign-out and a subsequent sign-in."""
import re

import pytest
from playwright.sync_api import expect

from .conftest import TEST_PASSWORD
from .test_accounts import PASSWORD, sign_in as account_sign_in
from .test_browser import (  # noqa: F401
    browser,
    live_server,
    navigate,
    new_context,
    open_app,
    reads_settled,
    restart_app,
    sign_in,
    wait_held,
)
from .test_browser_accounts import users_file  # noqa: F401
from .test_browser_sign_out import ACCOUNT, start_sign_out
from .test_browser_sign_out_binding import capture_logout, session_matches, session_pair
from .test_browser_support_access import as_harbour_admin, harbour, support_panel  # noqa: F401
from .test_platform_organisations import PATH, value
from .test_support_access import OURS, ask, decide

pytestmark = pytest.mark.browser


def check_access(context, origin, *, support=False, admin=False):
    reply = context.request.get(origin + "/api/me")
    assert reply.status == 200
    me = reply.json()
    in_support = me["support"] is not None
    roles = me["roles"]
    assert in_support is support
    if admin:
        assert "admin" in roles and "operator" not in roles
    else:
        assert roles == ["auditor"] if support else "operator" in roles


def check_signed_out(page):
    expect(page.get_by_role("heading", name="Sign in", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name=ACCOUNT)).to_have_count(0)
    expect(page.get_by_role("region", name="Support access")).to_have_count(0)
    expect(page.get_by_role("button", name=re.compile("^Console"))).to_have_count(0)


def hold_cookies(page, button, probe, origin, path):
    # Forward the POST once in an isolated jar. Playwright joins repeated Set-Cookie
    # fields with newlines and splits them on fulfilment. Verify both in the browser.
    held = []
    page.route(origin + path, lambda route: held.append(route))
    button.click()
    wait_held(page, held)
    route, = held
    assert route.request.method == "POST"
    probe.add_cookies(page.context.cookies(origin))
    reply = probe.request.fetch(route.request, max_redirects=0)
    assert reply.status == 200

    def release():
        with page.expect_response(origin + path) as delivered:
            route.fulfill(response=reply)
        assert delivered.value.status == 200

    return release


def hold_completion(page, button, probe, origin, path):
    # Let the browser apply every cookie and receive the entire response. Only the
    # caller of fetch waits. A stale caller may discard the unread body on release.
    page.evaluate("""path => {
        const send = window.fetch;
        window.fetch = async (input, init) => {
            if (new URL(input.url ?? input, location.href).pathname !== path) return send(input, init);
            window.fetch = send;
            const reply = await send(input, init);
            await reply.clone().arrayBuffer();
            await new Promise(resolve => { window.releaseSupport = resolve; });
            return reply;
        };
    }""", path)
    with page.expect_response(origin + path) as delivered:
        button.click()
    assert delivered.value.request.method == "POST"
    assert delivered.value.status == 200
    page.wait_for_function("typeof window.releaseSupport === 'function'")
    probe.add_cookies(page.context.cookies(origin))
    return lambda: page.evaluate("window.releaseSupport()")


def finish_after_fresh_login(page, other, origin, release, original, replacement):
    context = page.context
    as_harbour_admin(other, origin)
    fresh = session_matches(context, origin)
    assert not original(context) and not replacement(context)
    check_access(context, origin, admin=True)
    check_signed_out(page)

    # Catch even a short-lived shell in the old tab, a reload, or a logout attempt
    # that the server refused and therefore would not show up in the cookie checks.
    page.evaluate("""() => {
        window.mounted = false;
        new MutationObserver(records => {
            for (const record of records) for (const node of record.addedNodes)
                if (node.matches?.('.shell') || node.querySelector?.('.shell')) window.mounted = true;
        }).observe(document, {childList: true, subtree: true});
    }""")
    logouts = []
    context.on("request", lambda request: logouts.append(True) if request.url == origin + "/auth/logout" else None)
    release()
    reads_settled(page)
    check_signed_out(page)
    assert fresh(context)
    check_access(context, origin, admin=True)
    navigate(other, "access/support")
    expect(other.get_by_role("row").filter(has_text="Night warehouse (test)")).to_contain_text("Approved")
    assert page.evaluate("window.mounted") is False
    for tab in (other, page):
        restart_app(tab)
        expect(tab.get_by_role("button", name=ACCOUNT)).to_be_visible()
        expect(tab.get_by_role("region", name="Support access")).to_have_count(0)
        expect(tab.get_by_role("button", name=re.compile("^Console"))).to_have_count(0)
    assert fresh(context)
    check_access(context, origin, admin=True)
    assert not logouts


def finish_after_sign_out(page, other, probe, origin, button, path, *, leaving, timing):
    context = page.context
    original = session_matches(context, origin)
    logout = capture_logout(context, origin)
    late_cookie = timing == "late-cookies"
    hold = hold_cookies if late_cookie else hold_completion
    release = hold(page, button, probe, origin, path)
    check_access(probe, origin, support=not leaving)
    replacement = session_matches(probe, origin)
    assert not original(probe)
    assert (original(context), replacement(context)) == (late_cookie, not late_cookie)

    matches = logout()
    with other.expect_response(origin + "/auth/logout") as ended:
        if timing == "rotate-again":
            # The browser already has the Open pair, but the signing-out tab still knows
            # the original session. Leave rotates it again before the logout reaches the server.
            held = []
            other.route(origin + "/auth/logout", lambda route: held.append(route), times=1)
            start_sign_out(other)
            wait_held(other, held)
            route, = held
            assert matches(route.request)
            reply = probe.request.post(origin + OURS + "/leave", headers={
                "origin": origin, "x-csrf-token": session_pair(probe, origin)[1],
            })
            assert reply.status == 200
            check_access(probe, origin)
            assert not original(probe) and not replacement(probe) and replacement(context)
            replacement = session_matches(probe, origin)
            route.continue_()
        else:
            start_sign_out(other)
    assert matches(ended.value.request)
    assert ended.value.status == 200
    assert ended.value.json().get("signed_out") is True
    for tab in (other, page):
        check_signed_out(tab)
    cookies_cleared = not any(session_pair(context, origin))
    assert cookies_cleared
    assert context.request.get(origin + "/api/me").status == 401
    assert not original(context) and not replacement(context)

    if timing in ("fresh-login", "rotate-again"):
        finish_after_fresh_login(page, other, origin, release, original, replacement)
    else:
        release()
        assert replacement(context) is late_cookie
        reads_settled(page)
        assert context.request.get(origin + "/api/me").status == 401
        for tab in (page, other):
            check_signed_out(tab)
            tab.reload()
            check_signed_out(tab)
        assert context.request.get(origin + "/api/me").status == 401
    # The isolated copy still has both cookies even if logout cleared the browser's.
    assert replacement(probe)
    assert probe.request.get(origin + "/api/me").status == 401


@pytest.mark.parametrize(("action", "timing"), [
    *((action, timing) for action in ("Open", "Leave") for timing in ("late-cookies", "late-js-only", "fresh-login")),
    ("Open", "rotate-again"),
])
def test_support_completion_after_another_tab_signs_out(harbour, browser, live_server, h, action, timing):  # noqa: F811
    admin, status = account_sign_in(h, value()["first_admin"]["username"], PASSWORD)
    assert status == 200
    grant = ask(h, harbour)
    decide(admin, grant)
    context, page = sign_in(browser, live_server, "operator")
    with context:
        # Explicit credentials force an independent login even when the harness reuses seeded sessions.
        sibling, independent = sign_in(browser, live_server, "operator", credentials=("operator", TEST_PASSWORD))
        with sibling, new_context(browser) as probe:
            sibling_session = session_matches(sibling, live_server)
            assert not sibling_session(context)
            check_access(sibling, live_server, support=False)
            button = support_panel(page).get_by_role("button", name="Open", exact=True)
            leaving = action == "Leave"
            if leaving:
                button.click()
                button = page.get_by_role("region", name="Support access").get_by_role("button", name="Leave", exact=True)
            expect(button).to_be_visible()
            other = open_app(context, live_server)
            expect(other.get_by_role("button", name=ACCOUNT)).to_be_visible()
            expect(other.get_by_role("region", name="Support access")).to_have_count(int(leaving))
            check_access(context, live_server, support=leaving)
            reads_settled(page)
            path = f"{OURS}/leave" if leaving else f"{PATH}/{harbour}/support/{grant['id']}/open"
            finish_after_sign_out(page, other, probe, live_server, button, path, leaving=leaving, timing=timing)
            restart_app(independent)
            expect(support_panel(independent).get_by_role("button", name="Open", exact=True)).to_be_visible()
            check_access(sibling, live_server, support=False)
            assert sibling_session(sibling)
