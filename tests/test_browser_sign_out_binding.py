"""Classic sign-out stays with the account that requested it, including on a deliberate retry."""
import pytest
from playwright.sync_api import expect

from .browser_seed import CSRF_COOKIE_NAMES, SESSION_COOKIE_NAMES
from .conftest import TEST_PASSWORD
from .test_browser import (  # noqa: F401
    PRIOR_APP,
    browser,
    fill_sign_in,
    live_server,
    open_app,
    prior_app_server,
    reads_settled,
    restart_app,
    sign_in,
)
from .test_browser_sign_out import ACCOUNT, COUNT_SIGN_OUT_POSTS, start_sign_out

pytestmark = pytest.mark.browser


def session_pair(context, origin):
    cookies = {c["name"]: c["value"] for c in context.cookies(origin)}
    return tuple(next((cookies[name] for name in reversed(names) if name in cookies), None)
                 for names in (SESSION_COOKIE_NAMES, CSRF_COOKIE_NAMES))


def session_matches(context, origin):
    """Compare only in memory. Pytest diagnostics see a predicate, never cookie values."""
    original = session_pair(context, origin)
    if not all(original):
        pytest.fail("Expected both sign-in cookies")
    return lambda jar: session_pair(jar, origin) == original


def capture_logout(context, origin):
    """Remember the session at boot, then the companion cookie immediately before each click."""
    me = context.request.get(origin + "/api/me")
    assert me.status == 200
    binding = me.headers.get("x-session-id")
    if not binding:
        pytest.fail("Expected a bound sign-in")

    def before_click():
        token = session_pair(context, origin)[1]
        if not token:
            pytest.fail("Expected a session companion cookie")
        return lambda request: (request.method == "POST" and request.headers.get("x-session-id") == binding
                                and request.headers.get("x-csrf-token") == token)

    return before_click


@pytest.mark.parametrize("retry", [False, True], ids=["first-click", "manual-retry"])
def test_old_tab_cannot_sign_out_a_new_login(browser, prior_app_server, retry):  # noqa: F811
    origin = prior_app_server
    context, old = sign_in(browser, origin, "operator")
    with context:
        # A tab without the live stream still has its old account menu when another tab signs in.
        old.add_init_script("delete window.EventSource")
        restart_app(old)
        original = session_matches(context, origin)
        logout = capture_logout(context, origin)
        posts = []
        url = origin + "/auth/logout"
        context.on("request", lambda request: posts.append(True) if request.url == url else None)
        if retry:
            # The real server refuses the first request. Neither tab should retry automatically.
            old.evaluate(COUNT_SIGN_OUT_POSTS)
            first = logout()
            sent = []

            def refuse(route):
                sent.append(first(route.request))
                route.continue_(headers={**route.request.headers, "x-csrf-token": "incorrect"})

            old.route(url, refuse, times=1)
            with old.expect_response(url) as refused:
                start_sign_out(old)
            assert refused.value.status == 403
            assert sent == [True]
            expect(old.get_by_role("heading", name="Couldn’t sign you out", exact=True)).to_be_visible()
            assert old.evaluate("window.signOutChannels") == ["rota-session", f"{PRIOR_APP}-session"]
            assert original(context)
            assert context.request.get(origin + "/api/me").status == 200
            assert len(posts) == 1

        signed_in = context.request.post(origin + "/auth/login", headers={"origin": origin},
                                         data={"username": "coordinator", "password": TEST_PASSWORD})
        assert signed_in.status == 200
        fresh = session_matches(context, origin)
        assert not original(context)
        other = open_app(context, origin)
        expect(other.get_by_role("button", name=ACCOUNT)).to_be_visible()
        reads_settled(other)
        old.evaluate(COUNT_SIGN_OUT_POSTS)
        matches = logout()
        with old.expect_response(url) as ended:
            if retry:
                old.get_by_role("button", name="Try again", exact=True).click()
            else:
                start_sign_out(old)
        assert matches(ended.value.request)
        assert ended.value.status == 401
        cleared = bool(ended.value.header_values("set-cookie"))
        assert not cleared
        expect(old.get_by_role("heading", name="Sign in", exact=True)).to_be_visible()
        assert old.evaluate("window.signOutChannels") == []
        if retry:
            # Deliver duplicates of the refused click on both channels after the new tab bound itself.
            other.evaluate("""names => Promise.all(names.map(name => new Promise(done => {
                const observer = new BroadcastChannel(name), sender = new BroadcastChannel(name);
                observer.onmessage = () => { observer.close(); sender.close(); done(); };
                sender.postMessage('signing-out');
            })))""", ["rota-session", f"{PRIOR_APP}-session"])
        reads_settled(other)
        expect(other.get_by_role("button", name=ACCOUNT)).to_be_visible()
        restart_app(other)
        assert fresh(context)
        me = context.request.get(origin + "/api/me")
        assert me.status == 200
        assert "coordinator" in me.json()["roles"]
        assert len(posts) == 1 + int(retry)


def test_queued_sign_out_cannot_follow_a_new_login_without_storage(browser, prior_app_server):  # noqa: F811
    origin = prior_app_server
    context, page = sign_in(browser, origin, "operator")
    with context:
        # Hold the actual receiver callbacks, including their events, beyond channel.close().
        page.add_init_script("""(() => {
            Object.defineProperty(window, 'localStorage', {
                get() { throw new DOMException('Blocked', 'SecurityError'); }
            });
            window.heldSignOut = [];
            const add = BroadcastChannel.prototype.addEventListener;
            BroadcastChannel.prototype.addEventListener = function(type, listener, options) {
                if (type !== 'message') return add.call(this, type, listener, options);
                return add.call(this, type, event => {
                    if (event.data !== 'signing-out') return listener.call(this, event);
                    heldSignOut.push({name: this.name, deliver: () => listener.call(this, event)});
                }, options);
            };
        })()""")
        restart_app(page)
        names = ["rota-session", f"{PRIOR_APP}-session"]
        page.evaluate("""names => {
            for (const name of names) {
                const sender = new BroadcastChannel(name);
                sender.postMessage('signing-out');
                sender.close();
            }
        }""", names)
        page.wait_for_function("heldSignOut.length === 2")
        assert page.evaluate("heldSignOut.map(item => item.name).sort()") == sorted(names)
        url = origin + "/auth/logout"
        posts = []
        context.on("request", lambda request: posts.append(True) if request.url == url else None)
        page.evaluate(COUNT_SIGN_OUT_POSTS)
        with page.expect_response(url) as ended:
            start_sign_out(page)
        assert ended.value.status == 200 and ended.value.json().get("signed_out") is True
        expect(page.get_by_role("heading", name="Sign in", exact=True)).to_be_visible()
        assert page.evaluate("window.signOutChannels") == names
        assert context.request.get(origin + "/api/me").status == 401

        fill_sign_in(page, "coordinator")
        expect(page.get_by_role("button", name=ACCOUNT)).to_be_visible()
        reads_settled(page)
        fresh = session_matches(context, origin)
        assert page.evaluate("heldSignOut.map(item => { item.deliver(); return item.name; }).sort()") == sorted(names)
        reads_settled(page)
        expect(page.get_by_role("button", name=ACCOUNT)).to_be_visible()
        restart_app(page)
        assert fresh(context)
        me = context.request.get(origin + "/api/me")
        assert me.status == 200
        assert "coordinator" in me.json()["roles"]
        assert len(posts) == 1
