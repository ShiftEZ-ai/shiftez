"""Only a confirmed deployment match exposes a region key, even in Console search."""
import re
from uuid import uuid4

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, route_fetch, sign_in  # noqa: F401

pytestmark = pytest.mark.browser


@pytest.mark.parametrize(("constraint", "key", "status", "detail"), [
    ("deployment_storage", "north-1", "Matches deployment", "north-1"),
    ("incompatible", "hidden-1", "Deployment mismatch", "Contact the platform operator."),
    ("future", "hidden-2", "Unknown", "Refresh to check again."),
    ("deployment_storage", None, "Unknown", "Refresh to check again."),
])
def test_organisation_region_is_read_only(browser, live_server, branding_editor, constraint, key, status, detail):
    overview = branding_editor.get("admin", "/api/organisation")
    context, page = sign_in(browser, live_server, "admin")
    try:
        page.route("**/api/organisation", lambda route: route.fulfill(
            json={**overview, "data_region": key, "data_region_constraint": constraint}))
        navigate(page, "configuration/organisation")
        region = page.get_by_role("region", name="Data region", exact=True)
        expect(region.get_by_text(status, exact=True)).to_be_visible()
        expect(region.get_by_text(detail, exact=True)).to_be_visible()
        expect(region.locator("input, select, button, textarea")).to_have_count(0)
        assert "hidden-" not in region.inner_html()
    finally:
        context.close()


def test_department_admin_does_not_read_the_organisation_region(browser, live_server):
    context, page = sign_in(browser, live_server, "admin")
    reads = []
    try:
        page.on("request", lambda r: reads.append(r.url))
        navigate(page, "configuration/organisation")
        expect(page.get_by_label("Organisation name", exact=True)).to_be_disabled()
        expect(page.get_by_role("region", name="Data region")).to_have_count(0)
        assert not any(url.endswith("/api/organisation") for url in reads)
    finally:
        context.close()


def test_console_uses_each_rows_own_constraint_and_rechecks_detail(browser, live_server, h):
    context, page = sign_in(browser, live_server, "operator")
    try:
        path = "/api/platform/organisations"
        own = next(row for row in h.get("operator", path)["organisations"] if row["own"])
        matched = {**own, "data_region": "north-1", "data_region_constraint": "deployment_storage"}
        other = {**own, "id": str(uuid4()), "name": "Synthetic depot", "own": False,
                 "data_region": "hidden-1", "data_region_constraint": "incompatible"}
        page.route(re.compile(path + r"\?.*$"), lambda route: route.fulfill(
            json={"organisations": [matched, other], "total": 2, "next_cursor": None}))

        def changed_detail(route):
            reply = route_fetch(route)
            body = reply.json()
            body["organisation"].update(data_region="hidden-2", data_region_constraint="incompatible")
            route.fulfill(response=reply, json=body)

        page.route("**" + path + "/" + own["id"], changed_detail)
        navigate(page, "console/organisations")
        mine = page.get_by_role("row").filter(has_text="yours")
        theirs = page.get_by_role("row").filter(has_text="Synthetic depot")
        expect(mine).to_contain_text("north-1")
        expect(mine).to_contain_text("Matches deployment")
        expect(theirs).to_contain_text("Deployment mismatch")
        assert "hidden-1" not in theirs.inner_html() and "north-1" not in theirs.inner_html()
        search = page.get_by_role("searchbox", name="Search organisations")
        search.fill("hidden-1")
        expect(theirs).to_have_count(0)
        search.fill("north-1")
        expect(mine).to_be_visible()
        expect(theirs).to_have_count(0)
        mine.get_by_role("button", name=own["name"], exact=True).click()
        facts = page.locator("aside .request-facts").filter(has_text="Data region")
        expect(facts).to_contain_text("Deployment mismatch")
        expect(facts).to_contain_text("Check the deployment settings.")
        assert "hidden-2" not in facts.inner_html() and "north-1" not in facts.inner_html()
    finally:
        context.close()
