"""Desktop role handoff against the real API and managed sign-in store."""

import secrets
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from packages.contracts import schemas as s
from tests.conftest import TEST_PASSWORD
from tests.governance_support import identity
from tests.test_browser import new_context
from tests.test_browser_accounts import users_file  # noqa: F401

pytest_plugins = ("tests.test_browser",)
pytestmark = pytest.mark.browser

PHONE = {"width": 390, "height": 844}
MANAGER = "synthetic-manager"
CONTACT = "invoice.contact"
ROLE = s.ROLE_LABELS[s.BILLING_ROLE]
INVITATION = {
    "display_name": "Synthetic Contact",
    "email": "contact@example.test",
    "username": CONTACT,
    "reason": "Review monthly invoices",
    "roles": [s.BILLING_ROLE],
}


def login(context, origin, username, password=TEST_PASSWORD):
    result = context.request.post(
        origin + "/auth/login", headers={"origin": origin},
        data={"username": username, "password": password},
    )
    assert result.ok
    return context.request.get(origin + "/api/me").json()


def start_invitation(page):
    page.get_by_role("button", name="Invite person").click()
    for label, field in (
        ("Display name", "display_name"), ("Sign-in name", "username"),
        ("Email", "email"), ("Reason", "reason"),
    ):
        page.get_by_label(label, exact=True).fill(INVITATION[field])
    page.get_by_label("Access role").select_option(label=ROLE)


@pytest.mark.usefixtures("users_file")
def test_billing_contact_handoff(browser, live_server, h):
    identity(h, MANAGER, ["admin", s.INSTALLATION_ADMIN_ROLE])
    with new_context(browser) as manager:
        me = login(manager, live_server, MANAGER)
        assert not {"access.system_roles", "billing.manage"}.intersection(me["permissions"])
        page = manager.new_page()
        billing_reads = []
        page.on("request", lambda r: billing_reads.append(r.method)
                if urlsplit(r.url).path.startswith("/api/billing") else None)
        page.goto(live_server + "/v2/#/configuration/billing")
        expect(page.get_by_role("alert")).to_contain_text("do not have access")
        expect(page.get_by_role("link", name="Plan & billing")).to_have_count(0)
        page.get_by_role("link", name="People & roles").click()
        start_invitation(page)
        page.get_by_role("button", name="Create invitation").click()
        credential = page.get_by_label("One-time link")
        expect(credential).to_be_visible()
        link = credential.input_value()
        assert page.evaluate("""() => {
            const value = document.querySelector('[aria-label="One-time link"]').value
            return value.startsWith(location.origin + '/invite/') &&
              !JSON.stringify([localStorage, sessionStorage, history.state, location.href]).includes(value)
        }""")
        page.get_by_role("button", name="Done").click()
        expect(credential).to_have_count(0)
        expect(page.get_by_text(INVITATION["display_name"], exact=True)).to_be_visible()
        assert not billing_reads

    with new_context(browser, PHONE) as guest:
        password = secrets.token_urlsafe(24)
        page = guest.new_page()
        page.goto(link)
        page.get_by_label("New password", exact=True).fill(password)
        page.get_by_label("Repeat new password", exact=True).fill(password)
        page.get_by_role("button", name="Set password", exact=True).click()
        expect(page.get_by_text("Password saved. Sign in with it now.", exact=True)).to_be_visible()
        me = login(guest, live_server, CONTACT, password)
        assert me["roles"] == [s.BILLING_ROLE]
        page.goto(live_server + "/v2/")
        expect(page.get_by_role("heading", name="Plan & billing")).to_be_visible()
        expect(page.get_by_role("link", name="People & roles")).to_have_count(0)
        assert guest.request.get(live_server + "/api/access").status == 403


@pytest.mark.usefixtures("users_file")
def test_refused_grants_phone_and_switched_session(browser, live_server, h):
    identity(h, MANAGER, ["admin", s.INSTALLATION_ADMIN_ROLE])
    denied = h.command("admin", "account.invite", INVITATION, status=403)
    assert denied["error"]["code"] == "FORBIDDEN"
    with new_context(browser) as context:
        login(context, live_server, "admin")
        page = context.new_page()
        page.goto(live_server + "/v2/#/access/people")
        page.get_by_role("button", name="Invite person").click()
        expect(page.get_by_label("Access role")).to_be_visible()
        expect(page.get_by_label("Access role").locator("option", has_text=ROLE)).to_have_count(0)
        page.set_viewport_size(PHONE)
        expect(page.get_by_role("note")).to_contain_text("larger screen")
        expect(page.get_by_label("Access role")).to_have_count(0)

    with new_context(browser) as context:
        login(context, live_server, MANAGER)
        page = context.new_page()
        page.goto(live_server + "/v2/#/access/people")
        start_invitation(page)
        sends = []
        page.on("request", lambda r: sends.append(r.method) if urlsplit(r.url).path == "/api/commands" else None)
        login(context, live_server, "admin")
        # Cookie Store can already have removed the form. Otherwise exercise
        # the synchronous session check immediately before the POST.
        page.evaluate("""document.querySelector('form[aria-label="Invite person"]')?.requestSubmit()""")
        expect(page.get_by_role("alert")).to_contain_text("Access changed")
        expect(page.get_by_label("Email")).to_have_count(0)
        assert not sends
