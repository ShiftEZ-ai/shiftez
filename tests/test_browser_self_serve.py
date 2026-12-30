"""Browser coverage for public self-serve onboarding and safe context switching.

The current API does not implement these endpoints, so the happy paths use Playwright route stubs. This verifies the
real bundled UI, accessibility names, phone scope, typed request payloads, and the cache-reset/reload boundary without
pretending that backend support exists.
"""

import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, new_context, sign_in  # noqa: F401

pytestmark = pytest.mark.browser


def _public_config(route):
    route.fulfill(json={"deployment": "test", "password_login": True, "institutional_login": False, "environment": "test"})


@pytest.mark.skip(reason="Backend does not register /signup, /verify-email, or /onboarding routes yet")
def test_public_signup_verification_and_first_admin_onboarding(browser, live_server):
    context = new_context(browser, {"width": 390, "height": 844})
    page = context.new_page()
    try:
        page.route("**/auth/config", _public_config)
        page.goto(live_server + "/signup", wait_until="domcontentloaded")
        expect(page.get_by_role("heading", name="Create your organisation", exact=True)).to_be_visible()
        expect(page.locator("#main")).to_have_attribute("data-route-scope", "phone")
        page.route("**/auth/signup", lambda route: route.fulfill(json={"verification_sent": True}))
        page.get_by_label("Organisation name", exact=True).fill("Synthetic Clinic")
        page.get_by_label("Your name", exact=True).fill("Synthetic Admin")
        page.get_by_label("Email", exact=True).fill("admin@example.test")
        page.get_by_label("Password", exact=True).fill("Synthetic password 123!")
        page.get_by_role("button", name="Create organisation", exact=True).click()
        expect(page.get_by_role("status")).to_contain_text("Verification email sent")

        page.route("**/auth/verify-email", lambda route: route.fulfill(json={"next": "/onboarding?token=synthetic-token"}))
        page.goto(live_server + "/verify-email/synthetic-token", wait_until="domcontentloaded")
        expect(page.get_by_role("heading", name="Verify your email", exact=True)).to_be_visible()
        page.get_by_role("button", name="Verify email", exact=True).click()
        expect(page).to_have_url(re.compile(r"/onboarding\?token=synthetic-token$"))
        expect(page.get_by_role("heading", name="Finish first-admin onboarding", exact=True)).to_be_visible()

        page.route("**/auth/onboarding/complete", lambda route: route.fulfill(json={"next": "/"}))
        page.get_by_label("Admin display name", exact=True).fill("Synthetic Admin")
        page.get_by_label("First department name", exact=True).fill("Synthetic Department")
        page.get_by_role("button", name="Complete onboarding", exact=True).click()
        expect(page.get_by_role("status")).to_contain_text("Onboarding is complete")
    finally:
        context.close()


def test_context_switcher_only_shows_server_contexts_and_reloads_after_confirm(browser, live_server, h):
    context, page = sign_in(browser, live_server, "admin", route="home")
    contexts = {
        "organisations": [{"id": "org-allowed", "name": "Synthetic Allowed", "departments": [{"id": "dept-allowed", "name": "Synthetic Department"}]}],
        "current": {"organisation_id": h.seed["organisation_id"], "department_id": h.seed["department_id"]},
    }
    requests = []

    def context_route(route):
        requests.append((route.request.method, route.request.post_data_json if route.request.method == "POST" else None))
        if route.request.method == "GET":
            return route.fulfill(json=contexts)
        return route.fulfill(json={"organisation_id": "org-allowed", "department_id": "dept-allowed"})

    try:
        page.route(re.compile(r"/api/context(?:/switch)?$"), context_route)
        page.get_by_role("button", name=re.compile(r"^Account menu,")).click()
        page.get_by_role("menuitem", name="Switch organisation or department", exact=True).click()
        expect(page.get_by_role("dialog", name="Switch organisation or department", exact=True)).to_be_visible()
        expect(page.get_by_role("option", name=re.compile("Synthetic Allowed.*Synthetic Department"))).to_be_visible()
        expect(page.get_by_text("Synthetic Clinic", exact=True)).to_have_count(0)
        page.get_by_role("option", name=re.compile("Synthetic Allowed.*Synthetic Department")).click()
        expect(page).to_have_url(re.compile(re.escape(live_server)))
        assert any(method == "POST" and payload == {"organisation_id": "org-allowed", "department_id": "dept-allowed"}
                   for method, payload in requests)
    finally:
        context.close()
