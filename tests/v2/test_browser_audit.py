"""The prebuilt v2 desktop audit log and its server-filtered files against FastAPI."""

import csv
import io
import json
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from tests.conftest import TEST_PASSWORD
from tests.test_browser import new_context
from tests.test_browser_audit_csv import filtered_history

pytest_plugins = ("tests.test_browser",)
pytestmark = pytest.mark.browser


def open_audit(context, origin, role):
    response = context.request.post(
        f"{origin}/auth/login",
        data={"username": role, "password": TEST_PASSWORD},
        headers={"origin": origin},
    )
    assert response.ok, response.status
    page = context.new_page()
    page.add_init_script("""
        window.cspErrors = [];
        addEventListener("securitypolicyviolation", event => {
            window.cspErrors.push(event.violatedDirective);
        });
    """)
    page.goto(f"{origin}/v2/#/system/audit", wait_until="domcontentloaded")
    return page


def test_audit_search_pages_and_both_exports(browser, live_server, h):
    _, _, permitted = filtered_history(h)
    # One reason differs. The other 104 rows straddle a page boundary.
    term = "Fictional audit row g10-permitted-"
    expected = sorted(permitted - {"g10-permitted-000"}, reverse=True)
    context = new_context(browser)
    try:
        page = open_audit(context, live_server, "auditor")
        export = page.get_by_role("button", name="Export", exact=True)
        expect(export).to_be_enabled()
        search = page.get_by_label("Search audit log")
        search.fill(term)
        expect(export).to_be_disabled()
        with page.expect_response(
            lambda r: parse_qs(urlsplit(r.url).query).get("q") == [term]
        ) as first:
            search.press("Enter")
        assert first.value.ok
        data = first.value.json()
        assert [row["correlation_id"] for row in data["events"]] == expected[:100]
        rows = page.locator("tbody tr")
        expect(rows.first).to_contain_text(data["events"][0]["summary"])
        expect(rows.first).to_contain_text("Not recorded")
        with page.expect_response(lambda r: "before_at=" in r.url) as older:
            page.get_by_role("button", name="Older", exact=True).click()
        assert parse_qs(urlsplit(older.value.url).query) == {
            "q": [term],
            "people": ["false"],
            "before_at": [data["next_cursor"]["before_at"]],
            "before_id": [data["next_cursor"]["before_id"]],
        }
        expect(rows).to_have_count(4)
        rows.first.get_by_role("button").click()
        details = page.get_by_role("dialog", name="Audit entry")
        expect(details.get_by_text(expected[100], exact=True)).to_be_visible()
        page.keyboard.press("Escape")
        expect(details).to_have_count(0)

        for extension in ("csv", "jsonl"):
            page.get_by_role("button", name=extension.upper(), exact=True).click()
            with page.expect_download() as downloaded:
                export.click()
            file = downloaded.value
            assert file.suggested_filename.endswith(f".{extension}")
            content = file.path().read_text(encoding="utf-8-sig")
            if extension == "csv":
                assert [
                    row["reference"] for row in csv.DictReader(io.StringIO(content))
                ] == expected
            else:
                assert [
                    json.loads(line)["correlation_id"] for line in content.splitlines()
                ] == expected

        search.fill("g10-permitted-104")
        search.press("Enter")
        expect(rows).to_have_count(1)
        expect(page.get_by_role("navigation", name="Audit pages")).to_have_count(0)
        expect(page.locator("[style]")).to_have_count(0)
        assert page.evaluate("window.cspErrors") == []
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        page.set_viewport_size({"width": 390, "height": 844})
        expect(page.get_by_role("note")).to_contain_text("larger screen")
        expect(export).to_have_count(0)
        expect(rows).to_have_count(0)
    finally:
        context.close()


def test_audit_refuses_staff_deep_link(browser, live_server):
    context = new_context(browser)
    try:
        page = open_audit(context, live_server, "staff")
        expect(page.get_by_role("alert")).to_contain_text("do not have access")
        expect(page.get_by_role("button", name="Export")).to_have_count(0)
        attempt = context.request.get(f"{live_server}/api/audit?people=false")
        assert attempt.status == 403
    finally:
        context.close()
