"""Classic signup in Chromium with the real local API, a managed synthetic identity file and no SMTP."""
import re
import secrets
from datetime import timedelta
from urllib.parse import urlsplit

from playwright.sync_api import expect
import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.worker import email_delivery
from packages.contracts import schemas as s
from .test_browser import browser, expect_loaded, live_server, navigate, new_context, reads_settled  # noqa: F401
from .test_browser_accounts import users_file  # noqa: F401
from .test_browser_phone_scope import DESKTOP, PHONE
from .test_signup_activation import POLICY, REQUEST, VERIFY, add_plan
from .test_signup_policy import PUBLISHED, SIGNUP

pytestmark = pytest.mark.browser


@pytest.fixture
def enabled(h, users_file, monkeypatch):
    add_plan(h)
    h.server_env.update({"ROTA_SIGNUP_" + name.upper(): str(value)
                         for name, value in PUBLISHED.items() if name != "available"})
    h.server_env.update(ROTA_SIGNUP_ENABLED="true", ROTA_SMTP_HOST="relay.example.test",
                        ROTA_SIGNUP_SENDER_ADDRESS="platform@example.test")
    messages = []
    monkeypatch.setattr(email_delivery, "send_smtp", lambda db, delivery, message, *args: messages.append(message))
    return messages


def signup_posts(page):
    posts = []
    page.on("request", lambda req: posts.append(req)
            if req.method == "POST" and urlsplit(req.url).path in (REQUEST, VERIFY) else None)
    return posts


def fill(page):
    for label, key in [("Organisation name", "organisation_name"), ("First department name", "department_name"),
                       ("Your name", "display_name"), ("Email", "email")]:
        page.get_by_label(label, exact=True).fill(SIGNUP[key])


def send(page):
    page.get_by_role("button", name="Send verification email", exact=True).click()


def agree(page):
    for name in ["terms of use", "privacy policy"]:
        check = page.get_by_role("checkbox", name="I accept the " + name)
        expect(check).not_to_be_checked()
        check.check()


def accept_invitation(page, name, *, grant_before_login=None):
    expect(page.get_by_role("heading", name="Welcome, " + name, exact=True)).to_be_visible()
    password = secrets.token_urlsafe(24)
    page.get_by_label("New password", exact=True).fill(password)
    page.get_by_label("Repeat new password", exact=True).fill(password)
    page.get_by_role("button", name="Set password", exact=True).click()
    expect(page.get_by_text("Password saved. Sign in with it now.", exact=True)).to_be_visible()
    if grant_before_login:
        grant_before_login()
    page.get_by_role("button", name="Continue", exact=True).click()
    page.get_by_label("Password", exact=True).fill(password)
    page.get_by_role("button", name="Sign in", exact=True).click()
    expect(page.get_by_role("button", name=re.compile("^Account menu, "))).to_be_visible()


def invite_billing(page):
    navigate(page, "access/people")
    page.get_by_role("button", name="Invite person", exact=True).click()
    form = page.get_by_role("dialog")
    form.get_by_label("Name shown in the app", exact=True).fill("Synthetic Billing")
    form.get_by_label("Email", exact=True).fill("synthetic.billing@example.test")
    form.get_by_role("button", name=re.compile("^Access roles:")).click()
    picker = page.locator(".picker")
    # The protected role is granted after acceptance. Giving it earlier revokes the link,
    # and only an operator can issue an invitation to an already privileged account.
    picker.get_by_role("option", name=s.ROLE_LABELS["staff"], exact=True).click()
    page.keyboard.press("Escape")
    expect(form.locator('[data-review-label="Access roles"] select option:checked')).to_have_count(0)
    form.get_by_label("Reason", exact=True).fill("Handle the synthetic organisation’s subscription")
    form.get_by_role("button", name="Create invitation", exact=True).click()
    link = page.get_by_label("One-time link", exact=True).input_value()
    page.get_by_role("dialog").get_by_role("button", name="Done", exact=True).click()
    return link


def grant_billing(page):
    page.get_by_role("button", name="More actions for Synthetic Billing synthetic.billing", exact=True).click()
    page.get_by_role("menuitem", name="Give a role", exact=True).click()
    dialog = page.get_by_role("dialog", name="Give a role to Synthetic Billing")
    dialog.get_by_label("Role", exact=True).select_option(s.BILLING_ROLE)
    dialog.get_by_label("Reason", exact=True).fill("Manage this organisation’s trial")
    dialog.get_by_role("button", name="Give role", exact=True).click()
    expect(dialog).to_have_count(0)
    row = page.get_by_role("row").filter(has_text="Synthetic Billing")
    expect(row.locator(".role-chip")).to_have_text(s.ROLE_LABELS[s.BILLING_ROLE])


def open_verification(page, server, message):
    link = message.get_content().splitlines()[-1]
    assert link.startswith(server + "/verify-email#token=")
    response = page.goto(link)
    assert "script-src 'self'" in response.headers["content-security-policy"]
    assert 'href="/api/' not in response.text()
    expect(page).to_have_url(server + "/verify-email")
    verify = page.get_by_role("button", name="Verify email", exact=True)
    expect(verify).to_be_visible()
    assert page.evaluate("window.addressAtFetch.every(url => url === '/verify-email') && window.addressAtFetch.length > 0")
    assert page.evaluate("token => !JSON.stringify([localStorage,sessionStorage,history.state]).includes(token)",
                         urlsplit(link).fragment.removeprefix("token="))
    return verify


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_signup_invite_and_sign_in(enabled, browser, live_server, viewport):
    context = new_context(browser, viewport, phone_notice=True)
    try:
        page = context.new_page()
        page.add_init_script("""const fetchBefore=window.fetch;
            window.addressAtFetch=[];
            window.fetch=(...args)=>{window.addressAtFetch.push(location.pathname+location.search+location.hash);
                                      return fetchBefore(...args);};""")
        posts = signup_posts(page)
        page.goto(live_server)
        page.get_by_role("link", name="Create an organisation", exact=True).click()
        fill(page)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        for key, label in [("terms_url", "terms of use"), ("privacy_url", "privacy policy")]:
            expect(page.get_by_role("link", name="Read " + label)).to_have_attribute("href", PUBLISHED[key])
        send(page)
        expect(page.get_by_role("checkbox", name="I accept the terms of use")).to_be_focused()
        page.get_by_role("checkbox", name="I accept the terms of use").check()
        send(page)
        expect(page.get_by_role("checkbox", name="I accept the privacy policy")).to_be_focused()
        assert not posts
        page.get_by_role("checkbox", name="I accept the privacy policy").check()
        send(page)
        expect(page.get_by_role("heading", name="Check your email")).to_be_visible()
        assert len(enabled) == len(posts) == 1
        payload = posts[0].post_data_json
        assert payload == {**SIGNUP, "week_start": 0, "timezone": page.evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone")}
        assert payload["accepted_terms"] is payload["accepted_privacy"] is True

        verify = open_verification(page, live_server, enabled[0])
        assert len(posts) == 1
        verify.evaluate("button => {button.click();button.click()}")
        expect(page).to_have_url(re.compile(re.escape(live_server) + r"/invite/[A-Za-z0-9_-]{43}$"))
        assert [urlsplit(r.url).path for r in posts] == [REQUEST, VERIFY]
        assert posts[-1].post_data_json == {"token": urlsplit(enabled[0].get_content().splitlines()[-1]).fragment[6:]}
        accept_invitation(page, SIGNUP["display_name"])
        expect_loaded(page, "home")
        me = context.request.get(live_server + "/api/me").json()
        assert set(me["roles"]) == {"admin", s.INSTALLATION_ADMIN_ROLE}
        assert me["department"]["name"] == SIGNUP["department_name"]
        assert context.request.get(live_server + "/api/billing").status == 403
        if viewport == PHONE:
            page.goto(live_server + "/#access/people")
            expect(page.get_by_role("heading", name="Best on a desktop")).to_be_visible()
            expect(page.get_by_role("button", name="Invite person", exact=True)).to_have_count(0)
        else:
            navigate(page, "configuration/setup")
            expect(page.get_by_text("Create your first rota", exact=True)).to_be_visible()
            billing_link = invite_billing(page)
            contact = new_context(browser, PHONE, phone_notice=True)
            try:
                billing = contact.new_page()
                billing.goto(billing_link)
                accept_invitation(billing, "Synthetic Billing", grant_before_login=lambda: grant_billing(page))
                expect_loaded(billing, "configuration/plan-and-billing")
                expect(billing.locator(".config-pane[data-kind=billing]")).to_be_visible()
                assert contact.request.get(live_server + "/api/me").json()["roles"] == [s.BILLING_ROLE]
                assert contact.request.get(live_server + "/api/billing").json()["status"] == "trial"
                assert contact.request.get(live_server + "/api/home").status == 403
            finally:
                contact.close()
        open_verification(page, live_server, enabled[0]).click()
        expect(page.get_by_text("This link has already been used.", exact=False)).to_be_visible()
        expect(page.get_by_role("button", name="Verify email")).to_have_count(0)
        assert sum(urlsplit(r.url).path == VERIFY for r in posts) == 2
    finally:
        context.close()


@pytest.mark.parametrize("policy", [None, {**PUBLISHED, "terms_url": "javascript:alert(1)"},
                                   {**PUBLISHED, "verification_hours": None}, {"available": False}])
def test_sign_in_stays_usable_when_signup_is_closed(browser, live_server, policy):
    context = new_context(browser, PHONE, phone_notice=True)
    try:
        page = context.new_page()
        if policy is None:
            page.route("**" + POLICY, lambda route: route.abort())
        else:
            page.route("**" + POLICY, lambda route: route.fulfill(json=policy))
        page.goto(live_server)
        expect(page.get_by_label("Username or email", exact=True)).to_be_editable()
        reads_settled(page)
        expect(page.get_by_role("link", name="Create an organisation")).to_have_count(0)
        page.goto(live_server + "/signup")
        expect(page.get_by_role("heading", name="Signup unavailable")).to_be_visible()
        expect(page.locator("form")).to_have_count(0)
    finally:
        context.close()


def test_old_consent_needs_both_checks_and_a_new_link(enabled, browser, live_server, h):
    context = new_context(browser, PHONE, phone_notice=True)
    try:
        page = context.new_page()
        page.route("**" + POLICY, lambda route: route.fulfill(json={**PUBLISHED, "terms_version": "old"}), times=1)
        page.goto(live_server + "/signup")
        fill(page)
        agree(page)
        send(page)
        expect(page.get_by_text("Review and accept both again", exact=False)).to_be_visible()
        assert not enabled
        expect(page.get_by_label("Email", exact=True)).to_have_value(SIGNUP["email"])
        agree(page)
        send(page)
        expect(page.get_by_role("heading", name="Check your email")).to_be_visible()
        assert len(enabled) == 1
        with transaction(h.app.state.engine, write=True) as db:
            db.scalars(select(m.OrganisationSignup)).one().privacy_version = "old"
        page.goto(enabled[0].get_content().splitlines()[-1])
        page.get_by_role("button", name="Verify email", exact=True).click()
        expect(page.get_by_text("Review and accept both again", exact=False)).to_be_visible()
        expect(page.get_by_role("button", name="Verify email")).to_have_count(0)
        page.get_by_role("link", name="Request a new link").click()
        fill(page)
        agree(page)
        send(page)
        expect(page.get_by_role("heading", name="Check your email")).to_be_visible()
        assert len(enabled) == 2 and enabled[0].get_content() != enabled[1].get_content()
    finally:
        context.close()


def test_first_and_repeat_signup_have_the_same_receipt_and_one_email(enabled, browser, live_server):
    context = new_context(browser)
    try:
        page = context.new_page()
        posts = signup_posts(page)
        receipts = []
        for count in (1, 2):
            page.goto(live_server + "/signup")
            fill(page)
            agree(page)
            with page.expect_response(live_server + REQUEST) as response:
                send(page)
            assert response.value.status == 200 and response.value.json() == {"status": "accepted"}
            expect(page.get_by_role("heading", name="Check your email", exact=True)).to_be_visible()
            expect(page.get_by_role("note")).to_have_text(
                "Open the verification link in your email to finish setting up your organisation.")
            reads_settled(page)
            receipts.append((response.value.body(), page.get_by_role("main").inner_text()))
            assert len(enabled) == 1 and len(posts) == count
        assert receipts[0] == receipts[1]
    finally:
        context.close()


def test_delivery_refusal_is_not_a_retry_or_maintenance(enabled, browser, live_server, monkeypatch):
    attempts = []

    def refuse(*args):
        attempts.append(True)
        raise RuntimeError("Synthetic mail refusal")

    monkeypatch.setattr(email_delivery, "send_smtp", refuse)
    context = new_context(browser)
    try:
        page = context.new_page()
        posts = signup_posts(page)
        page.goto(live_server + "/signup")
        fill(page)
        agree(page)
        send(page)
        expect(page.get_by_text("We couldn’t confirm email delivery.", exact=False)).to_be_visible()
        expect(page.get_by_role("button", name="Send verification email")).to_be_enabled()
        assert len(posts) == len(attempts) == 1 and not enabled
    finally:
        context.close()


@pytest.mark.parametrize("link", [None, "https://other.example.test/invite/" + "x" * 43])
def test_only_fragments_verify_and_unsafe_invitations_stop(enabled, browser, live_server, link):
    context = new_context(browser, PHONE, phone_notice=True)
    try:
        page = context.new_page()
        seen = []

        def reply(route):
            seen.append(route.request.post_data_json)
            route.fulfill(json={"organisation_id": "00000000-0000-4000-8000-000000000001",
                                "department_id": "00000000-0000-4000-8000-000000000002",
                                "status": "promoted", "admin_invite_link": link})

        page.route("**" + VERIFY, reply)
        token = "t" * 43
        url = live_server + "/verify-email"
        assert context.request.get(url + "/" + token).status == 404
        for suffix in ["?token=" + token, "#token=" + token + "&token=duplicate", "#token=short"]:
            page.goto("about:blank")  # A fragment change alone does not reload the document.
            page.goto(url + suffix)
            expect(page).to_have_url(url)
            expect(page.get_by_text("This link is incomplete.", exact=False)).to_be_visible()
        assert not seen
        page.goto("about:blank")
        page.goto(url + "#token=" + token)
        page.get_by_role("button", name="Verify email", exact=True).click()
        expect(page.get_by_text("The account invitation is missing or invalid.", exact=False)).to_be_visible()
        expect(page).to_have_url(url)
        page.reload()
        expect(page.get_by_text("This link is incomplete.", exact=False)).to_be_visible()
        assert seen == [{"token": token}]
    finally:
        context.close()


def test_expired_link_requires_a_new_request(enabled, browser, live_server, h):
    context = new_context(browser)
    try:
        page = context.new_page()
        page.goto(live_server + "/signup")
        fill(page)
        agree(page)
        send(page)
        expect(page.get_by_role("heading", name="Check your email")).to_be_visible()
        with transaction(h.app.state.engine, write=True) as db:
            db.scalars(select(m.OrganisationSignup)).one().token_expires_at = m.now() - timedelta(hours=1)
        page.goto(enabled[0].get_content().splitlines()[-1])
        page.get_by_role("button", name="Verify email", exact=True).click()
        expect(page.get_by_text("This link has expired or is invalid.", exact=True)).to_be_visible()
        expect(page.get_by_role("link", name="Request a new link")).to_be_visible()
        expect(page.get_by_role("button", name="Verify email")).to_have_count(0)
        assert len(enabled) == 1
    finally:
        context.close()


def open_signup_step(page, server, path):
    if path == VERIFY:
        page.goto(server + "/verify-email#token=" + "t" * 43)
        expect(page).to_have_url(server + "/verify-email")
        verify = page.get_by_role("button", name="Verify email", exact=True)
        expect(verify).to_be_visible()
        return verify
    page.goto(server + "/signup")
    fill(page)
    agree(page)
    return page.get_by_role("button", name="Send verification email", exact=True)


@pytest.mark.parametrize("path", [REQUEST, VERIFY])
@pytest.mark.parametrize(("status", "code"), [(409, "TRIAL_UNAVAILABLE"), (409, "SETTING_LOCKED"), (503, "SIGNUP_DISABLED")])
def test_policy_withdrawn_after_form_open_removes_signup(enabled, browser, live_server, path, status, code):
    context = new_context(browser)
    try:
        page = context.new_page()
        posts = signup_posts(page)
        page.route("**" + path, lambda route: route.fulfill(
            status=status, json={"error": {"code": code, "message": "Unavailable"}}))
        submit = open_signup_step(page, live_server, path)
        reads = []

        def closed(route):
            reads.append(route.request.method)
            route.fulfill(json={"available": False})

        page.route("**" + POLICY, closed)
        submit.click()
        expect(page.get_by_role("heading", name="Signup unavailable")).to_be_visible()
        expect(page.locator("form")).to_have_count(0)
        expect(page.get_by_role("link", name="Request a new link")).to_have_count(0)
        expect(page.get_by_role("button", name="Verify email")).to_have_count(0)
        assert reads == (["GET"] if status == 409 else [])
        assert [urlsplit(post.url).path for post in posts] == [path]
        assert not enabled
    finally:
        context.close()


@pytest.mark.parametrize("path", [REQUEST, VERIFY])
@pytest.mark.parametrize("code", ["SETTING_LOCKED", "TRIAL_UNAVAILABLE"])
def test_signup_conflict_requires_fresh_consent_and_an_explicit_request(browser, live_server, path, code):
    context = new_context(browser, PHONE, phone_notice=True)
    try:
        page = context.new_page()
        posts = signup_posts(page)
        reads = []
        current = {**PUBLISHED, "terms_version": "terms-v2", "terms_url": "https://legal.example.test/current",
                   "privacy_version": "privacy-v2", "week_start": 6}

        def policy(route):
            reads.append(route.request.method)
            route.fulfill(json=PUBLISHED if len(reads) == 1 else current)

        page.route("**" + POLICY, policy)
        page.route("**" + REQUEST, lambda route: route.fulfill(json={"status": "accepted"}))
        page.route("**" + path, lambda route: route.fulfill(
            status=409, json={"error": {"code": code, "message": "Private account detail"}}), times=1)
        open_signup_step(page, live_server, path).click()
        expect(page.get_by_text("Signup settings changed.", exact=False)).to_be_visible()
        expect(page.get_by_text("Private account detail", exact=False)).to_have_count(0)
        assert reads == ["GET", "GET"]
        if path == VERIFY:
            expect(page).to_have_url(live_server + "/verify-email")
            expect(page.get_by_role("button", name="Verify email")).to_have_count(0)
            page.get_by_role("link", name="Request a new link").click()
            expect(page.get_by_label("Email", exact=True)).to_have_value("")
            fill(page)
        else:
            expect(page.get_by_label("Email", exact=True)).to_have_value(SIGNUP["email"])
        expect(page.get_by_role("link", name="Read terms of use")).to_have_attribute("href", current["terms_url"])
        send(page)
        agree(page)
        assert [urlsplit(post.url).path for post in posts] == [path]
        send(page)
        expect(page.get_by_role("heading", name="Check your email")).to_be_visible()
        assert [urlsplit(post.url).path for post in posts] == [path, REQUEST]
        payload = posts[-1].post_data_json
        assert "token" not in payload and payload["accepted_terms"] is payload["accepted_privacy"] is True
        for key in ("terms_version", "privacy_version", "week_start"):
            assert payload[key] == current[key]
    finally:
        context.close()
