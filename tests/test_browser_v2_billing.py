"""V2 billing entry and isolation against the mounted bundle and real API."""
from contextlib import contextmanager
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from apps.api.db import transaction
from apps.api.models import OrganisationFeatureFlag
from .conftest import TEST_PASSWORD
from .governance_support import identity
from .test_billing_plans import choose, save_plan
from .test_browser import browser, expect_loaded, live_server, new_context, reads_settled  # noqa: F401
from .v2.test_v2_verifier_suite import _ensure_v2_build

pytestmark = pytest.mark.browser
PHONE = {"width": 390, "height": 844}
CUSTOMER = {"/api/billing", "/api/billing/account"}


@pytest.fixture(scope="module", autouse=True)
def billing_bundle():
    # FastAPI chooses whether to mount /assets-v2 when live_server creates the app.
    _ensure_v2_build()


@contextmanager
def signed_in(browser_instance, origin, username, path, viewport=None, *, sign_in_form=False):
    context = new_context(browser_instance, viewport)
    try:
        if not sign_in_form:
            response = context.request.post(
                origin + "/auth/login", headers={"origin": origin},
                data={"username": username, "password": TEST_PASSWORD},
            )
            assert response.ok
        page = context.new_page()
        # Collect in Python so the switch and reload cannot erase an earlier violation.
        violations, policies = [], []
        page.expose_function("reportBillingCsp", lambda directive: violations.append(directive))
        page.add_init_script("addEventListener('securitypolicyviolation', e => reportBillingCsp(e.effectiveDirective))")

        def record_policy(response):
            if response.request.resource_type == "document" and response.ok:
                header = response.headers.get("content-security-policy", "")
                policies.append({part.strip() for part in header.split(";")})

        page.on("response", record_policy)
        seen = set()
        page.on("request", lambda request: seen.add(urlsplit(request.url).path))
        page.goto(origin + path, wait_until="domcontentloaded")
        if sign_in_form:
            page.get_by_label("Email").fill(username)
            page.get_by_label("Password").fill(TEST_PASSWORD)
            page.get_by_role("button", name="Sign in", exact=True).click()
        expect(page.locator("main")).to_be_visible()
        yield page, seen
        reads_settled(page)
        if path == "/":
            assert len(policies) >= 3  # Rollout shell, classic navigation and reload.
        else:
            expect(page.locator("[style]")).to_have_count(0)
        assert policies and "style-src-attr 'none'" in policies[0]
        for policy in policies:
            assert "style-src 'self'" in policy
            assert "script-src 'self'" in policy
            assert all("'unsafe-inline'" not in part for part in policy)
        assert violations == []
    finally:
        context.close()


def test_v2_billing_access_and_navigation(browser, live_server, h):  # noqa: F811
    save_plan(h, name="Synthetic monthly plan")
    identity(h, "plans_only", ["billing"])
    identity(h, "mixed_plans", ["staff", "billing"], person=h.seed["people"][0])
    with signed_in(browser, live_server, "plans_only", "/v2") as (page, seen):
        expect(page.get_by_role("heading", name="Plan & billing")).to_be_visible()
        expect(page.get_by_role("navigation", name="Primary").get_by_role("link")).to_have_text(["Plan & billing"])
        page.get_by_role("button", name="Billing details").click()
        page.get_by_label("Invoice name").fill("Synthetic buyer")
        page.get_by_label("Reason").fill("x")
        with page.expect_response(lambda response: response.url.endswith("/api/commands")) as refused:
            page.get_by_role("button", name="Save details").click()
        assert refused.value.status == 422
        expect(page.locator('input[name="reason"]')).to_have_attribute("aria-invalid", "true")
        expect(page.get_by_label("Invoice name")).to_have_value("Synthetic buyer")
        page.locator('input[name="reason"]').fill("Synthetic invoice details")
        page.get_by_role("button", name="Save details").click()
        expect(page.get_by_text("Synthetic buyer", exact=True)).to_be_visible()
        page.goto(live_server + "/v2/#/schedule")
        expect(page.get_by_role("alert")).to_contain_text("do not have access")
        expect(page.get_by_text("Synthetic buyer", exact=True)).to_have_count(0)
        page.goto(live_server + "/v2/#configuration/plan-and-billing")
        expect(page.get_by_text("Synthetic monthly plan", exact=True)).to_be_visible()
        reads_settled(page)
        assert {path for path in seen if path.startswith("/api/")} == CUSTOMER | {"/api/me", "/api/commands"}

    with signed_in(browser, live_server, "plans_only", "/v2/configuration/billing", PHONE) as (page, seen):
        expect(page.get_by_text("Synthetic buyer", exact=True)).to_be_visible()
        page.get_by_role("button", name="Open navigation").click()
        expect(page.get_by_role("navigation", name="Mobile primary").get_by_role("link")).to_have_text(["Plan & billing"])
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert {path for path in seen if path.startswith("/api/")} == CUSTOMER | {"/api/me"}

    with signed_in(browser, live_server, "mixed_plans", "/v2/#configuration/billing", sign_in_form=True) as (page, seen):
        expect(page.get_by_text("Synthetic buyer", exact=True)).to_be_visible()
        expect(page.get_by_role("link", name="Schedule")).to_be_visible()
        page.set_viewport_size(PHONE)
        expect(page.get_by_role("note")).to_contain_text("larger screen")
        page.get_by_role("button", name="Open navigation").click()
        expect(page.get_by_role("link", name="Plan & billing")).to_have_count(0)
        assert "/api/billing/settings" not in seen
        assert "/api/events" in seen

    with signed_in(browser, live_server, "admin", "/v2/configuration/plan-and-billing") as (page, seen):
        expect(page.get_by_role("alert")).to_contain_text("do not have access")
        expect(page.get_by_role("link", name="Plan & billing")).to_have_count(0)
        reads_settled(page)
        assert not seen.intersection(CUSTOMER)

    with signed_in(browser, live_server, "operator", "/v2/#/plans") as (page, seen):
        expect(page.get_by_role("heading", name="Plans", exact=True)).to_be_visible()
        expect(page.get_by_text("Synthetic monthly plan", exact=True)).to_be_visible()
        assert "/api/billing/plans" in seen
        reads_settled(page)
        assert not seen.intersection(CUSTOMER)


def test_v2_plan_switch_explains_invoice_credit_before_confirmation(browser, live_server, h):  # noqa: F811
    choose(h, save_plan(h))
    save_plan(h, name="Smaller plan", price_minor=10000, person_price_minor=0)
    identity(h, "plans_only", ["billing"])
    with signed_in(browser, live_server, "plans_only", "/v2/configuration/billing", PHONE) as (page, seen):
        page.get_by_role("button", name="Choose Smaller plan").click()
        dialog = page.get_by_role("dialog")
        expect(dialog).to_contain_text("SAR 100.00 per full month")
        expect(dialog).to_contain_text("before tax")
        expect(dialog).to_contain_text("unused days on your previous plan")
        expect(dialog).to_contain_text("total may be a credit")
        dialog.get_by_role("button", name="Cancel").click()
        expect(dialog).to_have_count(0)
        assert {path for path in seen if path.startswith("/api/")} == CUSTOMER | {"/api/me"}


def expect_classic_billing(page):
    expect_loaded(page, "configuration/plan-and-billing")
    reads_settled(page)
    # Classic measures the bars on <html> and positions #toast-tray via CSSOM (dom.ts).
    expect(page.locator("#main[style], #main [style]")).to_have_count(0)


@pytest.mark.parametrize("palette", [False, True])
def test_billing_switches_to_classic_under_rollout(browser, live_server, h, palette):  # noqa: F811
    identity(h, "plans_only", ["billing"])
    with transaction(h.app.state.engine, write=True) as db:
        db.add(OrganisationFeatureFlag(organisation_id=h.seed["organisation_id"], flag_key="web_v2", enabled=True))
    with signed_in(browser, live_server, "plans_only", "/") as (page, _):
        expect(page.get_by_text("ShiftEZ v2", exact=True)).to_be_visible()
        page.get_by_role("button", name="Command palette" if palette else "Account", exact=True).click()
        expect(page.locator("[style]")).to_have_count(0)
        with page.expect_response(lambda r: r.url.endswith("/api/ui-preference")) as preference:
            if palette:
                page.get_by_role("button", name="Switch back to classic UI").click()
            else:
                expect(page.get_by_role("menuitem", name="Sign out")).to_be_visible()
                page.get_by_role("menuitem", name="Switch to classic UI").click()
        assert preference.value.request.method == "POST"
        assert preference.value.ok and "rota_ui=v1" in preference.value.header_value("set-cookie")
        expect_classic_billing(page)
        page.reload()
        expect_classic_billing(page)
