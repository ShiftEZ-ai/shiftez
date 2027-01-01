"""Operations keeps the call outcome visible and its diagnostics on demand."""
from urllib.parse import urlsplit

from playwright.sync_api import expect
import pytest

from apps.api import models as m
from apps.api.db import transaction
from .test_audit_siem_dev_portal import _seed_agent_call
from .test_browser import browser, live_server, navigate, reads_settled, sign_in  # noqa: F401

pytestmark = pytest.mark.browser


def observe_call_reads(page):
    reads = []
    page.on("request", lambda r: reads.append(r.method) if urlsplit(r.url).path == "/api/agent-calls" else None)
    return reads


def test_auditor_can_disclose_recorded_call_details_without_another_read(browser, live_server, h):
    engine = h.app.state.engine
    scope = dict(organisation_id=h.seed["organisation_id"], department_id=h.seed["department_id"],
                 identity_id=h.seed["identities"]["staff"], person_id=h.seed["people"][0])
    _seed_agent_call(engine, **scope, correlation_id="legacy-ref")
    _, call_id = _seed_agent_call(engine, **scope, tool="find_colleague", outcome="DATABASE_READ_TIMEOUT", elapsed_ms=0)
    with transaction(engine, write=True) as db:
        call = db.get(m.AgentCall, call_id)
        call.correlation_id = ""
        call.downstream_status = 503

    context, page = sign_in(browser, live_server, "auditor")
    try:
        reads = observe_call_reads(page)
        page.evaluate("""() => {
            window.violations = [];
            document.addEventListener('securitypolicyviolation', e => window.violations.push(e.violatedDirective));
        }""")
        navigate(page, "system/operations")
        panel = page.locator(".agent-calls-section")
        legacy = panel.get_by_role("row").filter(has_text="legacy-ref")
        expect(legacy.get_by_role("button", name="Copy reference legacy-ref", exact=True)).to_be_visible()
        expect(legacy.locator("details")).to_have_count(0)

        refused = panel.get_by_role("row").filter(has_text="find_colleague")
        expect(refused.locator(".badge.err")).to_have_text("DATABASE READ TIMEOUT")
        expect(refused.get_by_role("button", name="Copy reference")).to_have_count(0)
        summary = refused.locator("summary")
        expect(summary).to_have_accessible_name("Call details for find_colleague")
        downstream = refused.get_by_text("Downstream HTTP 503", exact=True)
        expect(downstream).to_be_hidden()
        summary.press("Enter")
        expect(downstream).to_be_visible()
        expect(refused.get_by_text("Transport HTTP 200", exact=True)).to_be_visible()
        expect(refused.get_by_text("Elapsed 0 ms", exact=True)).to_be_visible()
        expect(refused.locator(".badge.err")).to_be_visible()
        expect(refused.locator("[style]")).to_have_count(0)
        summary.press("Space")
        expect(downstream).to_be_hidden()
        reads_settled(page)
        assert reads == ["GET"]
        assert page.evaluate("window.violations") == []
    finally:
        context.close()


def test_staff_cannot_load_call_diagnostics_from_operations(browser, live_server):
    context, page = sign_in(browser, live_server, "staff")
    try:
        reads = observe_call_reads(page)
        page.evaluate("location.hash = 'system/operations'")
        expect(page.get_by_role("heading", name="Restricted page", exact=True)).to_be_visible()
        reads_settled(page)
        expect(page.locator(".agent-calls-section")).to_have_count(0)
        assert reads == []
    finally:
        context.close()
