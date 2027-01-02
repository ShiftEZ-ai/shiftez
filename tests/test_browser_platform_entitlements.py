"""The operator can retry a failed inspection without entering the organisation."""
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from .test_billing_plans import choose, save_plan
from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401

pytestmark = pytest.mark.browser


def test_plan_inspection_is_lazy_and_retries_the_selected_organisation(h, browser, live_server):  # noqa: F811
    plan = save_plan(h, limits={"people": 50, "departments": 5, "api_jobs": 8})
    choose(h, plan, trial=True)
    path = f"/api/platform/organisations/{h.seed['organisation_id']}/entitlements"
    expected = h.get("operator", path)
    context, page = sign_in(browser, live_server, "operator")
    reads = []

    def intercept(route):
        reads.append((route.request.method, urlsplit(route.request.url).path))
        if len(reads) == 1:
            route.fulfill(status=409, json={"error": {"code": "ENTITLEMENT_INVALID",
                                                     "message": "Check the saved limits."}})
        else:
            route.continue_()

    try:
        page.route("**/api/platform/organisations/*/entitlements", intercept)
        navigate(page, "console/organisations")
        page.get_by_role("row").filter(has_text="yours").get_by_role("button").first.click()
        summary = page.locator("aside").get_by_text("Plan and usage", exact=True)
        expect(summary).to_be_visible()
        assert not reads
        summary.press("Enter")
        area = summary.locator("..")
        retry = area.get_by_role("button", name="Retry loading plan and usage")
        expect(retry).to_be_visible()
        expect(area.get_by_text("No subscription", exact=True)).to_have_count(0)
        retry.click()
        expect(area.get_by_text("Trial", exact=True)).to_be_visible()
        expect(retry).to_have_count(0)
        api = expected["usage"]["api_jobs"]
        expect(area.get_by_text("API jobs per period", exact=True).locator("+ dd")).to_have_text(
            f"{api['used']} of 8 {api['remaining']} left")
        expect(area.get_by_text("Local end (exclusive)", exact=True)).to_be_visible()
        identifier = area.get_by_text(plan["id"], exact=True)
        expect(identifier).to_be_hidden()
        area.get_by_text("Subscription details", exact=True).press("Enter")
        expect(identifier).to_be_visible()
        revision = area.get_by_text("Subscription revision", exact=True).locator("+ dd")
        expect(revision).to_have_text(str(expected["subscription"]["revision"]))
        expect(area).not_to_contain_text(plan["name"])
        assert area.evaluate("el => el.scrollWidth <= el.clientWidth")
        assert reads == [("GET", path)] * 2
    finally:
        context.close()
