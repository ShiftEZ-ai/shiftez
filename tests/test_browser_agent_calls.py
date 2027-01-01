"""Walk the real Operations call log while newer calls arrive."""
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import expect
import pytest

from apps.api import models as m
from apps.api.db import transaction
from .test_audit_siem_dev_portal import _seed_agent_call
from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401

pytestmark = pytest.mark.browser


def seed_agent_calls(h):
    engine = h.app.state.engine
    start = datetime(2026, 10, 12, 10, tzinfo=UTC)
    org = h.seed["organisation_id"]
    grant, _ = _seed_agent_call(engine, organisation_id=org, department_id=h.seed["department_id"],
                                identity_id=h.seed["identities"]["staff"], person_id=h.seed["people"][0],
                                created_at=start, correlation_id="ref-00")

    def record(numbers):
        with transaction(engine, write=True) as db:
            client = db.get(m.AgentGrant, grant).client_id
            db.add_all(m.AgentCall(organisation_id=org, grant_id=grant, client_id=client, tool="list_my_duties",
                                   outcome="OK", correlation_id=f"ref-{number:02}",
                                   created_at=start + timedelta(seconds=number)) for number in numbers)

    return record


def test_recent_agent_calls_page_by_cursor_in_both_directions(browser, live_server, h):
    record = seed_agent_calls(h)
    record(range(1, 52))
    context, page = sign_in(browser, live_server, "operator")
    try:
        panel = page.locator(".agent-calls-section")
        next_page = panel.get_by_role("button", name="Next agent calls", exact=True)
        previous = panel.get_by_role("button", name="Previous agent calls", exact=True)

        def check(first, last, total):
            expect(panel.locator(".dt-pager")).to_contain_text(f"{first}–{last} of {total}")
            expect(panel.locator(".agent-call-ref .mono")).to_have_text(
                [f"ref-{total - i:02}" for i in range(first, last + 1)]
            )

        def move(button):
            with page.expect_response(lambda r: urlparse(r.url).path == "/api/agent-calls") as response:
                button.click()
            assert response.value.ok
            query = parse_qs(urlparse(response.value.url).query)
            assert "offset" not in query
            return query.get("cursor")

        navigate(page, "system/operations")
        check(1, 25, 52)
        expect(previous).to_be_disabled()
        record([52])
        second = move(next_page)
        assert second
        check(26, 50, 52)
        third = move(next_page)
        assert third and third != second
        check(51, 52, 52)
        expect(next_page).to_be_disabled()
        assert move(previous) == second
        check(26, 50, 52)
        assert move(next_page) == third
        check(51, 52, 52)
        assert move(previous) == second
        check(26, 50, 52)
        assert move(previous) is None
        check(1, 25, 53)

        page.evaluate("async () => (await importBundle('api.js')).clearSessionState()")
        expect(panel).to_have_count(0)
    finally:
        context.close()
