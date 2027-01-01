"""The actual account menu and FastAPI browser cookies, using only synthetic organisations."""
import re
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from .conftest import TEST_PASSWORD
from .test_browser import browser, expect_loaded, live_server, open_app, sign_in  # noqa: F401
from .test_organisation_isolation import second_organisation
from .test_session_context import PATH, grant, scope

pytestmark = pytest.mark.browser
TITLE = "Switch organisation or department"


def destination(h, role="coordinator"):
    # Add the grant after signing in, so only a fresh GET can see it.
    with transaction(h.app.state.engine, write=True) as db:
        who = h.seed["identities"]["staff"]
        other = second_organisation(db, db.get(m.Identity, who).password_hash)
        key = grant(db, who, other["department_id"], role=role)
        org = db.get(m.Organisation, other["organisation_id"])
        dept = db.get(m.Department, other["department_id"])
        return scope(other), key, org.name, dept.name


def picker(page, touch=False):
    account = page.get_by_role("button", name=re.compile("^Account menu, "))
    item = page.get_by_role("menuitem", name=TITLE, exact=True)
    if touch:
        account.tap()
        item.tap()
    else:
        account.press("Enter")
        item.press("Enter")
    return page.get_by_role("dialog", name=TITLE, exact=True)


def cookies(context):
    return {c["name"]: c["value"] for c in context.cookies() if c["name"] in {"rota_session", "rota_csrf"}}


@pytest.mark.parametrize("touch", [False, True], ids=["keyboard", "phone-billing"])
def test_switch_changes_both_cookies_and_only_the_granted_account(browser, live_server, h, touch):
    options = {"viewport": {"width": 375, "height": 780}, "has_touch": True, "phone_notice": True} if touch else {}
    context, page = sign_in(browser, live_server, "staff", credentials=("staff", TEST_PASSWORD), **options)
    try:
        before = cookies(context)
        old = context.request.get(live_server + "/api/me")
        stale = open_app(context, live_server)
        expect_loaded(stale, "home")
        seen = []
        page.on("request", lambda r: seen.append((r.method, urlsplit(r.url).path)))
        page.reload()
        expect_loaded(page, "home")
        target, _, org, dept = destination(h, role="billing" if touch else "coordinator")
        assert ("GET", PATH) not in seen
        seen.clear()
        dialog = picker(page, touch)
        expect(dialog.locator('[aria-current="true"]')).to_contain_text(old.json()["department"]["name"])
        choice = dialog.get_by_role("button", name=f"{dept} · {org}", exact=True)
        expect(choice).to_be_visible()
        if touch:
            assert dialog.evaluate("d => d.scrollWidth <= d.clientWidth")
        else:
            expect(choice).to_be_focused()
        with page.expect_response("**/api/me") as account, page.expect_response("**" + PATH) as switched:
            if touch:
                choice.tap()
            else:
                page.keyboard.press("Enter")
        response = switched.value
        assert response.status == 200
        assert response.request.post_data_json == target
        assert response.request.header_value("x-session-id") == old.headers["x-session-id"]
        assert response.request.header_value("x-csrf-token") == before["rota_csrf"]
        assert response.headers["x-session-id"] != old.headers["x-session-id"]
        assert account.value.headers["x-session-id"] == response.headers["x-session-id"]
        assert seen.count(("POST", PATH)) == 1
        post = seen.index(("POST", PATH))
        proof = seen.index(("HEAD", "/auth/session"), post)
        assert post < proof < seen.index(("GET", "/api/me"), post)
        after = cookies(context)
        assert set(after) == set(before) == {"rota_session", "rota_csrf"}
        assert all(after[k] != before[k] for k in before)
        me = account.value.json()
        assert me["identity_id"] == old.json()["identity_id"]
        assert me["organisation"]["id"] == target["organisation_id"] and me["department"]["name"] == dept
        assert me["person_id"] is None and old.json()["person_id"] is not None
        assert me["roles"] == ["billing" if touch else "coordinator"]
        expect_loaded(page, "configuration/plan-and-billing" if touch else "home")
        expect(stale.get_by_text("Your session changed in another tab.", exact=False)).to_be_visible()
        expect(stale.locator(".account-button")).to_have_count(0)
        expect(picker(page, touch).locator('[aria-current="true"]')).to_contain_text(dept)
    finally:
        context.close()


@pytest.mark.parametrize("refusal", ["revoked", "paused", "sign-in"])
def test_a_refused_switch_never_replays_or_signs_out(browser, live_server, h, refusal):
    context, page = sign_in(browser, live_server, "staff", credentials=("staff", TEST_PASSWORD))
    try:
        before = cookies(context)
        target, key, org, dept = destination(h)
        choice = picker(page).get_by_role("button", name=f"{dept} · {org}", exact=True)
        expect(choice).to_be_visible()
        with transaction(h.app.state.engine, write=True) as db:
            if refusal == "paused":
                from packages.domain.time import now
                db.get(m.Organisation, target["organisation_id"]).paused_at = now()
            elif refusal == "revoked":
                db.get(m.RoleBinding, key).revoked = True
            else:
                # A password recovery admin in the source has no password exception at the destination.
                grant(db, h.seed["identities"]["staff"], h.seed["department_id"], role="admin")
                db.add(m.AuthConfiguration(id="environment", data={
                    "mode": "institutional_only", "institutional_enabled": True, "issuer": "https://idp.example.test",
                    "client_id": "synthetic", "allowed_hosts": ["idp.example.test"]}))
        posts = []
        page.on("request", lambda r: posts.append(urlsplit(r.url).path) if r.method == "POST" else None)
        with page.expect_response("**" + PATH) as rejected:
            choice.click()
        assert rejected.value.status == (409 if refusal == "sign-in" else 404)
        message = "Sign out and sign in again" if refusal == "sign-in" else "That department is no longer available"
        expect(page.get_by_text(message, exact=False)).to_be_visible()
        expect(page.get_by_text(dept, exact=False)).to_have_count(0)
        assert posts.count(PATH) == 1 and "/auth/logout" not in posts
        assert cookies(context) == before
        assert context.request.get(live_server + "/api/me/context").json()["current"] == scope(h.seed)
    finally:
        context.close()


def test_late_choices_cannot_expose_a_previous_users_grant_or_end_the_new_login(browser, live_server, h):
    context, page = sign_in(browser, live_server, "staff", credentials=("staff", TEST_PASSWORD))
    try:
        _, _, org, dept = destination(h)
        held = []
        page.route("**" + PATH, lambda route: held.append(route))
        with page.expect_request("**" + PATH):
            picker(page)
        route, = held
        old = route.fetch()
        assert dept in old.text()
        login = context.request.post(live_server + "/auth/login", headers={"origin": live_server},
                                     data={"username": "approver", "password": TEST_PASSWORD})
        assert login.ok
        current = cookies(context)
        route.fulfill(response=old)
        expect(page.get_by_text("Your session changed in another tab.", exact=False)).to_be_visible()
        expect(page.get_by_text(org, exact=False)).to_have_count(0)
        assert cookies(context) == current
        page.unroute("**" + PATH)
        page.get_by_role("button", name="Reload", exact=True).click()
        expect_loaded(page, "home")
        dialog = picker(page)
        expect(dialog.locator('[aria-current="true"]')).to_be_visible()
        expect(dialog.get_by_text(org, exact=False)).to_have_count(0)
        assert context.request.get(live_server + "/api/me").json()["identity_id"] == h.seed["identities"]["approver"]
    finally:
        context.close()
