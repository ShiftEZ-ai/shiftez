"""The operator's desktop console uses the public API documents and the department's call log."""
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect
import pytest

from .governance_support import second_department
from .test_audit_siem_dev_portal import _seed_agent_call
from .test_browser import browser, live_server, navigate, reads_settled, sign_in  # noqa: F401
from .test_browser_agent_calls import seed_agent_calls

pytestmark = pytest.mark.browser

ROUTE = "console/developer"
CALLS = "/api/agent-calls"


def observe_console(page):
    requests, errors = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)

    def record(request):
        path = urlsplit(request.url).path
        if path.startswith((CALLS, "/api/developer/", "/api/webhooks/", "/api/v1/", "/api/openapi.json")):
            requests.append((request.method, path))

    page.on("request", record)
    return requests, errors


def test_operator_opens_public_api_documents_and_scoped_calls(browser, live_server, h):
    record = seed_agent_calls(h)
    record(range(1, 26))
    _seed_agent_call(h.app.state.engine, organisation_id=h.seed["organisation_id"], department_id=second_department(h),
                     identity_id=h.seed["identities"]["staff"], person_id=h.seed["people"][0],
                     correlation_id="other-department", created_at=datetime(2026, 10, 13, tzinfo=UTC))
    context, page = sign_in(browser, live_server, "operator")
    try:
        requests, errors = observe_console(page)
        with page.expect_response(lambda r: urlsplit(r.url).path == CALLS) as first:
            navigate(page, ROUTE)
        expect(page.get_by_role("tab", name="Developer Console")).to_have_attribute("aria-selected", "true")
        expect(page.get_by_role("heading", name="Public API v1", exact=True)).to_be_visible()

        def document(label, path):
            link = page.get_by_role("link", name=label, exact=True)
            expect(link).to_have_attribute("href", path)
            response = context.request.get(live_server + link.get_attribute("href"))
            assert response.status == 200
            return response.json()

        spec = document("OpenAPI", "/api/v1/openapi.json")
        schemas = document("JSON schemas", "/api/v1/schemas.json")
        assert spec["info"]["version"] == schemas["version"] == "v1"
        assert "/api/v1/commands" in spec["paths"]
        assert schemas["routes"] == sorted(spec["paths"])
        assert "Command" in schemas["schemas"]

        assert first.value.ok
        data = first.value.json()
        assert data["total"] == 26 and data["next_cursor"]
        panel = page.locator(".agent-calls-section")
        expect(panel.locator(".agent-call-ref .mono").first).to_have_text("ref-25")
        expect(panel).not_to_contain_text("other-department")
        with page.expect_response(lambda r: urlsplit(r.url).path == CALLS) as second:
            panel.get_by_role("button", name="Next agent calls").click()
        assert second.value.ok
        query = parse_qs(urlsplit(second.value.url).query)
        assert query["cursor"] == [data["next_cursor"]] and "offset" not in query
        expect(panel.locator(".agent-call-ref .mono")).to_have_text(["ref-00"])
        assert requests == [("GET", CALLS)] * 2
        assert errors == []
    finally:
        context.close()


@pytest.mark.parametrize("role,phone,heading", [
    ("admin", False, "Restricted page"),
    ("operator", True, "Best on a desktop"),
])
def test_console_guard_precedes_developer_reads(browser, live_server, role, phone, heading):
    viewport = {"width": 390, "height": 844} if phone else None
    context, page = sign_in(browser, live_server, role, viewport, phone_notice=phone)
    try:
        requests, errors = observe_console(page)
        page.evaluate("route => location.hash = route", ROUTE)
        expect(page.get_by_role("heading", name=heading, exact=True)).to_be_visible()
        reads_settled(page)
        expect(page.get_by_role("heading", name="Public API v1")).to_have_count(0)
        expect(page.locator(".agent-calls-section")).to_have_count(0)
        assert requests == []
        assert errors == []
    finally:
        context.close()
