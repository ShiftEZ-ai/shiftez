"""Real Chromium browser tests for read-only agent access (issue 1818):
- Department settings Agents tab (operator vs admin) + Session settings agent idle/max days
- Desktop Configuration > Department > Connected agents collection & armed revocation
- Person Access > Connected agents on desktop (1440 light/dark) and phone (390)
- Standalone OAuth consent screen on desktop (1440 light/dark) and phone (390) + refusals
- Signed-out password and OIDC authorize continuation
- End-to-end proof that revoking a grant in the UI causes the agent's next bearer-token request to fail
"""
import base64
from dataclasses import replace
from hashlib import sha256
import json
import re
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import agent_clients, agent_oauth as oauth
from packages.contracts.agent_access import AGENT_PATH, EMPLOYEE_READ

from .conftest import TEST_PASSWORD
from .governance_support import developer
from .test_agent_oauth import agent as probe_agent
from .test_browser import (  # noqa: F401
    PAGE_LOAD_MS,
    browser,
    expect_loaded,
    live_server,
    navigate,
    new_context,
    open_app,
    route_fetch,
    sign_in,
)
from .test_browser_person_profile import _sign_in_themed, person as find_person, section as profile_section

pytestmark = pytest.mark.browser

CLIENT_ID = "https://agent.example.test/client"
CLIENT_NAME = "Synthetic agent"
CLIENT_HOST = "agent.example.test"
REDIRECT = "http://127.0.0.1:32180/callback"
VERIFIER = "v" * 43
CHALLENGE = base64.urlsafe_b64encode(sha256(VERIFIER.encode()).digest()).decode().rstrip("=")


@pytest.fixture
def agent_ready(h, tmp_path):
    """Enable deployment agent access and register a synthetic OAuth client before live_server forks."""
    config = tmp_path / "agent-clients.json"
    config.write_text(
        json.dumps([{"client_id": CLIENT_ID, "client_name": CLIENT_NAME, "redirect_uris": ["http://127.0.0.1/callback"]}]),
        encoding="utf-8",
    )
    h.server_env = {
        **getattr(h, "server_env", {}),
        "ROTA_AGENT_ACCESS_ENABLED": "true",
        "ROTA_AGENT_CLIENTS_FILE": str(config),
    }
    h._agent_clients_file = str(config)
    return h


def enable_department_agents(h, enabled=True):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed["department_id"]).agent_access_enabled = enabled


def authorize_params(origin, **extra):
    return {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT,
        "resource": origin.rstrip("/") + AGENT_PATH,
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        **extra,
    }


def authorize_url(origin, **extra):
    return origin.rstrip("/") + oauth.AUTHORIZE + "?" + urlencode(authorize_params(origin, **extra))


def exchange_code(origin, code):
    return httpx.post(
        origin.rstrip("/") + oauth.TOKEN,
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT,
            "resource": origin.rstrip("/") + AGENT_PATH,
            "code_verifier": VERIFIER,
        },
        timeout=10,
    )


def refresh_tokens(origin, refresh_token):
    return httpx.post(
        origin.rstrip("/") + oauth.TOKEN,
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": CLIENT_ID,
            "resource": origin.rstrip("/") + AGENT_PATH,
        },
        timeout=10,
    )


def mint_grant_over_http(origin, username="staff"):
    """Mint a real OAuth grant and bearer token pair against the live HTTP server."""
    with httpx.Client(base_url=origin, timeout=10) as client:
        login = client.post("/auth/login", json={"username": username, "password": TEST_PASSWORD}, headers={"Origin": origin})
        assert login.status_code == 200, login.text
        csrf = client.cookies.get("rota_csrf") or ""
        start = client.get(oauth.AUTHORIZE, params=authorize_params(origin), follow_redirects=False)
        assert start.status_code == 303, start.text
        consent_id = urlsplit(start.headers["location"]).fragment.split("/", 1)[1]
        details = client.get(f"/api/agent-consents/{consent_id}")
        assert details.status_code == 200, details.text
        decided = client.post(
            f"/api/agent-consents/{consent_id}",
            json={"allow": True},
            headers={"Origin": origin, "X-CSRF-Token": csrf},
        )
        assert decided.status_code == 200, decided.text
        code = parse_qs(urlsplit(decided.json()["redirect_to"]).query)["code"][0]
    minted = exchange_code(origin, code)
    assert minted.status_code == 200, minted.text
    return minted.json()


def call_bearer(h, origin, access_token):
    """Run the real bearer-token authentication check against the shared DB with live_server's public_origin."""
    prev_settings = h.app.state.settings
    prev_clients = getattr(h.app.state, "agent_clients", {})
    h.app.state.settings = replace(
        h.settings,
        public_origin=origin,
        agent_access_enabled=True,
        agent_clients_file=h._agent_clients_file,
    )
    h.app.state.agent_clients = agent_clients.registered_clients(h._agent_clients_file)
    try:
        return probe_agent(h, access_token)
    finally:
        h.app.state.settings = prev_settings
        h.app.state.agent_clients = prev_clients


def _signed_in_blank(browser, origin, role, viewport, theme):
    """Sign in via /auth/login without opening #home, for direct OAuth authorize/consent browser tests."""
    context = new_context(browser, viewport, color_scheme=theme)
    reply = context.request.post(
        origin + "/auth/login",
        data={"username": role, "password": TEST_PASSWORD},
        headers={"origin": origin},
    )
    assert reply.ok, f"Sign-in failed (HTTP {reply.status})"
    return context, context.new_page()


def test_department_agents_admin_disabled_and_session_limits(browser, agent_ready, live_server):
    """Non-operator admin sees Agents tab switch disabled with capability reason, Connected agents hidden in nav,
    and session limits display/save agent idle & max days."""
    ctx_admin, page = sign_in(
        browser,
        live_server,
        "admin",
        {"width": 1440, "height": 900},
        color_scheme="light",
        route="configuration/department",
    )
    try:
        expect(page.locator('.config-nav [data-section="connected_agents"]')).to_have_count(0)
        page.get_by_role("tab", name="Agents", exact=True).click()
        toggle = page.get_by_role("checkbox", name="Agent access")
        expect(toggle).to_be_disabled()
        expect(toggle).not_to_be_checked()
        expect(page.locator(".settings-form")).to_contain_text("Only Developers turn on agent access.")

        sessions_panel = page.locator("section.panel").filter(has=page.get_by_role("heading", name="Sign-in sessions", exact=True))
        expect(sessions_panel).to_contain_text("Agents connect again after 14 days unused, and after 90 days at the latest.")
        sessions_panel.get_by_role("button", name="Edit session settings").click()
        dlg = page.locator("dialog[open]")
        dlg.get_by_label("Agent connection ends after unused (days)", exact=True).fill("21")
        dlg.get_by_label("Longest agent connection (days)", exact=True).fill("95")
        dlg.get_by_role("button", name="Save", exact=True).click()
        expect(sessions_panel).to_contain_text("Agents connect again after 21 days unused, and after 95 days at the latest.")
    finally:
        ctx_admin.close()


def test_department_agents_operator_enables_with_undo(browser, agent_ready, live_server):
    """Operator enables Agent access via Department settings > Agents tab + reason dialog + Undo toast."""
    h = agent_ready
    operator_role = developer(h)
    ctx_op, page_op = sign_in(
        browser,
        live_server,
        operator_role,
        {"width": 1440, "height": 900},
        color_scheme="light",
        route="configuration/department",
    )
    try:
        page_op.get_by_role("tab", name="Agents", exact=True).click()
        toggle = page_op.get_by_role("checkbox", name="Agent access")
        expect(toggle).to_be_enabled()
        toggle.check()
        page_op.get_by_role("button", name="Save settings", exact=True).click()
        dlg = page_op.locator("dialog[open]")
        dlg.get_by_label("Reason", exact=True).fill("Enable read-only agent access")
        dlg.get_by_role("button", name="Save settings", exact=True).click()
        expect(page_op.locator("#toast-tray")).to_contain_text("Department settings saved.")
        expect(page_op.locator("#toast-tray").get_by_role("button", name="Undo")).to_be_visible()
    finally:
        ctx_op.close()


def test_admin_connected_agents_and_revocation(browser, agent_ready, live_server):
    """Desktop Configuration > Department > Connected agents (dark theme): columns, plain-text agent,
    footer counts, Escape disarm + armed Revoke immediately invalidating the agent's next bearer request."""
    h = agent_ready
    enable_department_agents(h, True)
    tokens = mint_grant_over_http(live_server, "staff")
    assert call_bearer(h, live_server, tokens["access_token"]).status_code == 200

    ctx_dark, page_dark = _sign_in_themed(browser, live_server, "admin", {"width": 1440, "height": 900}, "dark")
    try:
        navigate(page_dark, "configuration/department")
        nav_item = page_dark.locator('.config-nav [data-section="connected_agents"]')
        expect(nav_item).to_be_visible()
        nav_item.click()
        expect(page_dark.get_by_role("heading", name="Connected agents", exact=True)).to_be_visible()
        agent_cell = page_dark.locator(".agent-cell").first
        expect(agent_cell).to_contain_text(CLIENT_NAME)
        expect(agent_cell).to_contain_text(CLIENT_HOST)
        expect(agent_cell.locator("a")).to_have_count(0)
        expect(page_dark.locator(".app-footer")).to_contain_text("1 connected agent · 1 person")
        assert page_dark.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")

        revoke = page_dark.get_by_role("button", name=re.compile(rf"Revoke {re.escape(CLIENT_NAME)} for "))
        revoke.click()
        expect(revoke).to_contain_text("Revoke access?")
        revoke.press("Escape")
        expect(revoke).to_have_text("Revoke")
        # Re-arm and confirm revocation.
        revoke.click()
        expect(revoke).to_contain_text("Revoke access?")
        revoke.click()
        expect(page_dark.locator("#toast-tray")).to_contain_text(f"{CLIENT_NAME} no longer has access.")
        expect(page_dark.locator("#toast-tray").get_by_role("button", name="Undo")).to_have_count(0)
        expect(page_dark.locator("#main")).to_contain_text("No connected agents.")
    finally:
        ctx_dark.close()

    # End-to-end proof: next bearer request and token refresh now FAIL.
    refused = call_bearer(h, live_server, tokens["access_token"])
    assert refused.status_code == 401 and refused.json()["error"]["code"] == "INVALID_TOKEN"
    refreshed = refresh_tokens(live_server, tokens["refresh_token"])
    assert refreshed.status_code == 400 and refreshed.json() == {"error": "invalid_grant"}


@pytest.mark.parametrize(
    "viewport,theme,is_phone",
    [
        ({"width": 1440, "height": 900}, "light", False),
        ({"width": 1440, "height": 900}, "dark", False),
        ({"width": 390, "height": 844}, "dark", True),
    ],
    ids=["desktop-light", "desktop-dark", "phone-dark"],
)
def test_person_access_connected_agents_desktop_and_phone_revocation(
    browser, agent_ready, live_server, viewport, theme, is_phone
):
    """Person record > Access > Connected agents on desktop (1440 light/dark) and phone (390) with armed revocation
    that immediately invalidates the agent's next bearer request."""
    h = agent_ready
    enable_department_agents(h, True)
    tokens = mint_grant_over_http(live_server, "staff")
    assert call_bearer(h, live_server, tokens["access_token"]).status_code == 200
    staff_person = find_person(h, 0)

    context, page = _sign_in_themed(browser, live_server, "staff", viewport, theme)
    try:
        navigate(page, f"people?open={staff_person['id']}&tab=access")
        panel = page.get_by_role("region", name=staff_person["display_name"], exact=True)
        expect(panel).to_be_visible(timeout=20000)
        sessions_sec = profile_section(panel, "Sessions and devices")
        agents_sec = profile_section(panel, "Connected agents")
        expect(sessions_sec).to_be_visible()
        expect(agents_sec).to_be_visible()
        # Connected agents sits after Sessions and devices in DOM order.
        order_ok = panel.evaluate(
            """root => {
              const heads = [...root.querySelectorAll('.ph-section h3')].map(h => h.textContent.trim());
              return heads.indexOf('Sessions and devices') < heads.indexOf('Connected agents');
            }"""
        )
        assert order_ok
        expect(agents_sec).to_contain_text(CLIENT_NAME)
        expect(agents_sec).to_contain_text(CLIENT_HOST)
        expect(agents_sec.locator(".agent-cell a")).to_have_count(0)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")

        revoke = agents_sec.get_by_role("button", name=re.compile(rf"Revoke {re.escape(CLIENT_NAME)} for "))
        expect(revoke).to_be_visible()
        if is_phone:
            card_box = agents_sec.locator(".dt-card").first.bounding_box()
            btn_box = revoke.bounding_box()
            assert btn_box["height"] >= 44, btn_box
            assert btn_box["width"] >= card_box["width"] - 40, (btn_box, card_box)

        revoke.click()
        expect(revoke).to_contain_text("Revoke access?")
        revoke.click()
        expect(page.locator("#toast-tray")).to_contain_text(f"{CLIENT_NAME} no longer has access.")
        expect(agents_sec).to_contain_text("No connected agents.")
        expect(agents_sec.locator(".dt-toolbar")).to_have_count(0)
    finally:
        context.close()

    refused = call_bearer(h, live_server, tokens["access_token"])
    assert refused.status_code == 401 and refused.json()["error"]["code"] == "INVALID_TOKEN"


@pytest.mark.parametrize(
    "viewport,theme,is_phone",
    [
        ({"width": 1440, "height": 900}, "light", False),
        ({"width": 1440, "height": 900}, "dark", False),
        ({"width": 390, "height": 844}, "light", True),
    ],
    ids=["desktop-light", "desktop-dark", "phone-light"],
)
def test_oauth_consent_desktop_and_phone_allow_deny_and_refusals(
    browser, agent_ready, live_server, viewport, theme, is_phone
):
    """Standalone OAuth consent screen: no app chrome, focus on title, Enter does not submit, equal-weight Deny/Allow
    (Deny first), loopback warning, immediate Deny/Allow redirect, and refusal screens."""
    h = agent_ready
    enable_department_agents(h, True)
    callbacks = []

    context, page = _signed_in_blank(browser, live_server, "staff", viewport, theme)
    context.route(
        "http://127.0.0.1:32180/callback**",
        lambda route: (
            callbacks.append(route.request.url),
            route.fulfill(status=200, content_type="text/html", body="<title>Agent callback</title>"),
        ),
    )
    try:
        # 1. Load consent screen via real /oauth/authorize -> verify standalone UI, focus, equal-weight buttons, Deny.
        page.goto(authorize_url(live_server, state="deny-check"), wait_until="domcontentloaded")
        heading = page.get_by_role("heading", name=f"Allow {CLIENT_NAME} to read your data?", exact=True)
        expect(heading).to_be_visible()
        expect(heading).to_be_focused()
        expect(page.locator(".sidebar, .topbar, .app-footer")).to_have_count(0)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")

        card = page.locator(".agent-consent-card")
        expect(card).to_contain_text(CLIENT_NAME)
        expect(card).to_contain_text(f"from {CLIENT_HOST}")
        expect(card.locator("a")).to_have_count(0)
        expect(card).to_contain_text("127.0.0.1 (this device)")
        expect(card).to_contain_text("This agent receives access on this device. Allow only if you started it here.")
        expect(card).to_contain_text(
            "Read only: your schedule and duties, colleagues as you see them, your requests, announcements, notifications and leave balances"
        )

        action_buttons = card.locator(".agent-consent-actions button")
        expect(action_buttons).to_have_text(["Deny", "Allow"])
        deny_btn, allow_btn = action_buttons.nth(0), action_buttons.nth(1)
        expect(deny_btn).not_to_have_class(re.compile(r"\bprimary\b"))
        expect(allow_btn).not_to_have_class(re.compile(r"\bprimary\b"))
        d_box, a_box = deny_btn.bounding_box(), allow_btn.bounding_box()
        assert abs(d_box["width"] - a_box["width"]) <= 2, (d_box, a_box)
        assert abs(d_box["height"] - a_box["height"]) <= 2, (d_box, a_box)
        if is_phone:
            assert d_box["height"] >= 44 and a_box["height"] >= 44
            assert a_box["y"] > d_box["y"] + d_box["height"] - 2  # stacked vertically
        else:
            assert abs(d_box["y"] - a_box["y"]) <= 2  # side by side

        # Enter while title is focused does not submit.
        heading.press("Enter")
        assert callbacks == []

        deny_btn.click()
        expect(page).to_have_title("Agent callback")
        assert parse_qs(urlsplit(callbacks[-1]).query)["error"] == ["access_denied"]

        # 2. Fresh authorize -> Allow -> exchange code -> real bearer token works.
        page.goto(authorize_url(live_server, state="allow-check"), wait_until="domcontentloaded")
        expect(page.get_by_role("heading", name=f"Allow {CLIENT_NAME} to read your data?", exact=True)).to_be_visible()
        page.get_by_role("button", name="Allow", exact=True).click()
        expect(page).to_have_title("Agent callback")
        code = parse_qs(urlsplit(callbacks[-1]).query)["code"][0]
        minted = exchange_code(live_server, code)
        assert minted.status_code == 200 and minted.json()["scope"] == EMPLOYEE_READ
        assert call_bearer(h, live_server, minted.json()["access_token"]).status_code == 200

        # 3. Refusal screens: role="alert", no Allow, only "Back to the app".
        for idx, (code_name, title_text, alert_text) in enumerate([
            ("off", "Agent access is off", "Agent access is off in this department."),
            ("expired", "This request has expired", "Start the connection again from the agent."),
            ("invalid", "This connection request is not valid", "Nothing was shared."),
            ("account", "This account cannot connect agents", "Nothing was shared."),
        ]):
            if idx == 0:
                page.goto(f"{live_server}/#agent-consent?error={code_name}", wait_until="domcontentloaded")
            else:
                page.evaluate("c => { location.hash = '#agent-consent?error=' + c; }", code_name)
            expect(page.get_by_role("heading", name=title_text, exact=True)).to_be_visible()
            expect(page.get_by_role("alert")).to_contain_text(alert_text)
            expect(page.get_by_role("button", name="Allow")).to_have_count(0)
            expect(page.locator(".agent-consent-card button")).to_have_text(["Back to the app"])
    finally:
        context.close()


@pytest.fixture
def two_consent_tabs(browser, agent_ready, live_server):
    """Two tabs of one signed-in person, both showing the same connection request."""
    enable_department_agents(agent_ready, True)
    context, first = _signed_in_blank(browser, live_server, "staff", {"width": 1440, "height": 900}, "light")
    callbacks = []
    context.route("http://127.0.0.1:32180/callback**", lambda route: (
        callbacks.append(parse_qs(urlsplit(route.request.url).query)),
        route.fulfill(status=200, content_type="text/html", body="<title>Agent callback</title>")))
    try:
        first.goto(authorize_url(live_server), wait_until="domcontentloaded")
        heading = f"Allow {CLIENT_NAME} to read your data?"
        expect(first.get_by_role("heading", name=heading, exact=True)).to_be_visible()
        second = context.new_page()
        second.goto(first.url, wait_until="domcontentloaded")
        expect(second.get_by_role("heading", name=heading, exact=True)).to_be_visible()
        yield first, second, callbacks
    finally:
        context.close()


def agent_grants(h):
    """Every grant the person ever had, oldest first: whether each still works."""
    with transaction(h.app.state.engine) as db:
        return [grant.revoked_at is None for grant in db.query(m.AgentGrant).order_by(m.AgentGrant.created_at)]


@pytest.mark.parametrize("answer", ["Allow", "Deny"])
def test_a_connection_request_answered_in_one_tab_cannot_be_allowed_in_another(two_consent_tabs, agent_ready, answer):
    first, second, callbacks = two_consent_tabs
    first.get_by_role("button", name=answer, exact=True).click()
    expect(first).to_have_title("Agent callback")
    second.get_by_role("button", name="Allow", exact=True).click()
    expect(second.get_by_role("heading", name="This request has expired", exact=True)).to_be_visible()
    expect(second.get_by_role("alert")).to_contain_text("Start the connection again from the agent.")
    expect(second.get_by_role("button", name="Allow", exact=True)).to_have_count(0)
    assert ["code" in reply for reply in callbacks] == [answer == "Allow"]  # one answer reached the agent
    assert agent_grants(agent_ready) == ([True] if answer == "Allow" else [])


def test_access_revoked_in_one_tab_stays_revoked_when_the_other_allows_a_new_request(two_consent_tabs, agent_ready, live_server):
    old = mint_grant_over_http(live_server, "staff")
    profile, request, callbacks = two_consent_tabs
    person = find_person(agent_ready, 0)
    profile.goto(f"{live_server}/#people?open={person['id']}&tab=access", wait_until="domcontentloaded")
    revoke = profile.get_by_role("button", name=re.compile(rf"^Revoke {re.escape(CLIENT_NAME)} for "))
    revoke.click()
    revoke.click()  # the same button confirms
    expect(profile.get_by_text(f"{CLIENT_NAME} no longer has access.")).to_be_visible()
    assert agent_grants(agent_ready) == [False]

    request.get_by_role("button", name="Allow", exact=True).click()
    expect(request).to_have_title("Agent callback")
    minted = exchange_code(live_server, callbacks[-1]["code"][0])
    assert minted.status_code == 200, minted.text
    assert agent_grants(agent_ready) == [False, True]
    assert call_bearer(agent_ready, live_server, minted.json()["access_token"]).status_code == 200
    assert call_bearer(agent_ready, live_server, old["access_token"]).status_code == 401
    assert refresh_tokens(live_server, old["refresh_token"]).status_code == 400


def test_signed_out_continuation_password(browser, agent_ready, live_server):
    """Signed-out /oauth/authorize stashes bounded params in sessionStorage, keeps short #agent-consent return hash,
    replays once after password sign-in, and clears storage."""
    h = agent_ready
    enable_department_agents(h, True)

    ctx_pw = new_context(browser, {"width": 1440, "height": 900}, color_scheme="light")
    callbacks = []
    ctx_pw.route(
        "http://127.0.0.1:32180/callback**",
        lambda route: (
            callbacks.append(route.request.url),
            route.fulfill(status=200, content_type="text/html", body="<title>Agent callback</title>"),
        ),
    )
    try:
        page = ctx_pw.new_page()
        page.set_default_timeout(8000)
        page.goto(authorize_url(live_server, state="pw-resume"), wait_until="domcontentloaded")
        expect(page.get_by_role("heading", name="Sign in", exact=True)).to_be_visible(timeout=8000)
        assert page.url.endswith("/#agent-consent") and "agent_authorize" not in page.url
        assert page.evaluate("Boolean(sessionStorage.getItem('shiftez.agent_authorize'))") is True

        form = page.locator(".login-form")
        form.get_by_label("Username or email", exact=True).fill("staff")
        form.get_by_role("button", name="Continue", exact=True).click()
        form.get_by_label("Password", exact=True).fill(TEST_PASSWORD)
        form.get_by_role("button", name="Sign in", exact=True).click()

        expect(page.get_by_role("heading", name=f"Allow {CLIENT_NAME} to read your data?", exact=True)).to_be_visible(timeout=10000)
        assert page.evaluate("sessionStorage.getItem('shiftez.agent_authorize')") is None
        page.get_by_role("button", name="Allow", exact=True).click()
        expect(page).to_have_title("Agent callback")
        assert parse_qs(urlsplit(callbacks[-1]).query)["state"] == ["pw-resume"]
    finally:
        ctx_pw.close()


def test_signed_out_continuation_oidc(browser, agent_ready, live_server):
    """Signed-out /oauth/authorize over institutional OIDC passes short next=#agent-consent, replays once after sign-in,
    clears storage, and shows the invalid error screen if bare #agent-consent is opened with empty storage."""
    h = agent_ready
    enable_department_agents(h, True)

    ctx_oidc = new_context(browser, {"width": 390, "height": 844}, color_scheme="light")
    started = []

    def config_both(route):
        reply = route_fetch(route)
        route.fulfill(response=reply, json={**reply.json(), "mode": "both", "institutional_login": True})

    def oidc_start_complete(route):
        started.append(route.request.url)
        next_hash = parse_qs(urlsplit(route.request.url).query).get("next", ["#home"])[0]
        login = ctx_oidc.request.post(
            live_server + "/auth/login",
            data={"username": "staff", "password": TEST_PASSWORD},
            headers={"Origin": live_server},
        )
        assert login.ok, login.status
        route.fulfill(status=303, headers={"location": "/" + next_hash})

    ctx_oidc.route("**/auth/config", config_both)
    ctx_oidc.route("**/auth/start**", oidc_start_complete)
    try:
        page = ctx_oidc.new_page()
        page.set_default_timeout(8000)
        page.goto(authorize_url(live_server, state="oidc-resume"), wait_until="domcontentloaded")
        expect(page.get_by_role("heading", name="Sign in", exact=True)).to_be_visible(timeout=8000)
        assert page.url.endswith("/#agent-consent") and "agent_authorize" not in page.url

        page.get_by_role("link", name="Continue with institution", exact=True).click()
        expect(page.get_by_role("heading", name=f"Allow {CLIENT_NAME} to read your data?", exact=True)).to_be_visible(timeout=10000)
        assert len(started) == 1
        assert parse_qs(urlsplit(started[0]).query)["next"] == ["#agent-consent"]
        assert page.evaluate("sessionStorage.getItem('shiftez.agent_authorize')") is None

        page.goto(live_server + "/#agent-consent", wait_until="domcontentloaded")
        expect(page.get_by_role("heading", name="This connection request is not valid", exact=True)).to_be_visible()
        expect(page.get_by_role("alert")).to_contain_text("Nothing was shared.")
        expect(page.get_by_role("button", name="Allow")).to_have_count(0)
    finally:
        ctx_oidc.close()
