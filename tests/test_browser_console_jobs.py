"""An operator can explain one slow job from redacted evidence without opening a tenant workspace."""
import re
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.schemas import CONSOLE_LIMITS
from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_platform_organisations import ROUTE
from .test_operator_console import KEY, PRIVATE, build_world, jobs_path, slow_run

pytestmark = pytest.mark.browser


def open_jobs(page, reads=None):
    navigate(page, ROUTE)
    page.get_by_role("button", name="Second synthetic organisation", exact=True).click()
    entry = page.get_by_role("button", name="Scheduling jobs", exact=True)
    expect(entry).to_be_visible()
    if reads is not None:
        assert not reads
    entry.press("Enter")
    return page.get_by_role("region", name="Scheduling jobs", exact=True)


def test_operator_traces_recorded_job_and_pages_tied_durations(browser, live_server, h, monkeypatch):
    engine = h.app.state.engine
    build_world(h, engine, monkeypatch)
    ident, _ = slow_run(h, engine)
    scope = h.second
    now = m.now()
    # Equal durations across a real server page boundary exercise the opaque cursor's tie-break.
    with transaction(engine, write=True) as db:
        db.add_all(m.Job(department_id=scope["department_id"], workspace_id=scope["workspace"],
                         requested_by=scope["identities"]["b_coordinator"], kind="validation", status="succeeded",
                         created_at=now - timedelta(minutes=5), completed_at=now - timedelta(minutes=4),
                         attempts=1, input_fingerprint=KEY, input_snapshot={}) for _ in range(CONSOLE_LIMITS["jobs"]))
    path = jobs_path(scope)
    context, page = sign_in(browser, live_server, "operator")
    reads = []
    try:
        page.on("request", lambda r: reads.append((r.method, urlsplit(r.url))) if "/api/console/" in r.url else None)
        jobs = open_jobs(page, reads)
        expect(jobs.get_by_role("radio", name="Newest")).to_be_checked()
        expect(jobs.locator("tbody tr")).to_have_count(CONSOLE_LIMITS["jobs"])
        assert [(method, url.path, parse_qs(url.query)) for method, url in reads] == [("GET", path, {"sort": ["newest"]})]
        expect(jobs.get_by_role("button", name=re.compile(ident))).to_have_count(0)

        with page.expect_response(lambda r: path + "?sort=slowest" in r.url) as first:
            jobs.get_by_role("radio", name="Slowest").press("Space")
        cursor = first.value.json()["next_cursor"]
        assert cursor
        slow = jobs.get_by_role("button", name=f"Auto-schedule · {ident}", exact=True)
        expect(jobs.locator("tbody tr").first).to_contain_text("4 days")
        with page.expect_response(live_server + path + "/" + ident) as result:
            slow.press("Enter")
        trace = page.get_by_role("region", name="Job timings", exact=True)
        expect(trace.get_by_text(ident, exact=True)).to_be_visible()
        facts = trace.locator("dl > div").evaluate_all(
            "rows => Object.fromEntries(rows.map(r => [r.querySelector('dt').textContent, r.querySelector('dd').textContent]))")
        for key, value in {"Worker build": "0.1.2+abcdef0", "Queue delay": "17.25 s", "Request preparation": "4.25 s",
                           "Solver preparation": "23.75 s", "Search": "321.5 s", "Elapsed": "345600 s"}.items():
            assert facts[key] == value
        evidence = result.value.json()
        expect(trace.get_by_role("heading", name=f"Configuration · {evidence['window_hours']} hours before the job")).to_be_visible()
        changes = trace.locator(".history-list li")
        expect(changes).to_have_count(2)
        expect(changes.first).to_contain_text("Rolled back planning setting")
        expect(changes.first).to_contain_text("Department revision unknown")
        expect(changes.last).to_contain_text("Updated score setting")
        expect(changes.last).to_contain_text("Department revision 42")
        for index, event in enumerate(evidence["preceding_revisions"]):
            expect(changes.nth(index).locator("time")).to_have_attribute("datetime", event["created_at"])
        visible = trace.inner_html() + result.value.text() + first.value.text()
        for private in (*PRIVATE.values(), KEY, scope["workspace"], scope["department_id"],
                        scope["identities"]["b_coordinator"], "9.8.7+1234567"):
            assert private not in visible

        trace.get_by_role("button", name="Back to Scheduling jobs").press("Enter")
        expect(slow).to_be_focused()
        before = set(jobs.locator("tbody button").evaluate_all("buttons => buttons.map(b => b.ariaLabel)"))
        jobs.get_by_role("button", name="Next page").click()
        expect(jobs.get_by_text("Page 2", exact=True)).to_be_visible()
        assert parse_qs(reads[-1][1].query) == {"sort": ["slowest"], "cursor": [cursor]}
        after = set(jobs.locator("tbody button").evaluate_all("buttons => buttons.map(b => b.ariaLabel)"))
        assert after and before.isdisjoint(after)
        jobs.get_by_role("button", name="Previous page").click()
        expect(slow).to_be_visible()
        assert parse_qs(reads[-1][1].query) == {"sort": ["slowest"]}
        assert all(method == "GET" and url.path in (path, f"{path}/{ident}") for method, url in reads)
        page.keyboard.press("Escape")
        expect(jobs).to_have_count(0)
    finally:
        context.close()


def test_admin_cannot_open_console_or_read_jobs(browser, live_server, h):
    context, page = sign_in(browser, live_server, "admin")
    try:
        page.evaluate("route => location.hash = route", ROUTE)
        expect(page.get_by_text("Restricted page")).to_be_visible()
        expect(page.get_by_role("button", name="Scheduling jobs")).to_have_count(0)
        path = live_server + jobs_path(h.seed)
        for url in (path, f"{path}/{m.uid()}"):
            reply = context.request.get(url)
            assert (reply.status, reply.json()["error"]["code"]) == (403, "FORBIDDEN")
    finally:
        context.close()


def test_job_trace_discards_abandoned_reads_and_clears_on_refusal(browser, live_server, h, monkeypatch):
    engine = h.app.state.engine
    build_world(h, engine, monkeypatch)
    ident, _ = slow_run(h, engine)
    with transaction(engine, write=True) as db:
        db.add_all(m.AuditEvent(department_id=h.second["department_id"], organisation_id=h.second["organisation_id"],
                                actor_id=h.second["identities"]["b_coordinator"], action="planning.settings",
                                outcome="success", created_at=m.now() - timedelta(seconds=40), reason=PRIVATE["reason"],
                                correlation_id=m.uid(), detail={}) for _ in range(CONSOLE_LIMITS["trace_revisions"] + 1))
    path = live_server + jobs_path(h.second)
    context, page = sign_in(browser, live_server, "operator")
    held = []
    try:
        jobs = open_jobs(page)
        slow = jobs.get_by_role("button", name=re.compile(ident))
        page.route(f"{path}/{ident}", lambda route: held.append(route))
        with page.expect_request(f"{path}/{ident}"):
            slow.click()
        trace = page.get_by_role("region", name="Job timings", exact=True)
        with page.expect_event("requestfailed", predicate=lambda r: r.url == f"{path}/{ident}"):
            trace.get_by_role("button", name="Back to Scheduling jobs").click()
        expect(slow).to_be_focused()
        queued = jobs.get_by_role("row").filter(has_text="Queued").get_by_role("button")
        queued.click()
        expect(trace.get_by_text("Queued", exact=True)).to_be_visible()
        expect(trace.get_by_text("Unavailable", exact=True)).to_have_count(6)
        expect(trace.locator(".history-list li")).to_have_count(CONSOLE_LIMITS["trace_revisions"])
        expect(trace.get_by_text("Earlier changes in this period are omitted.")).to_be_visible()
        expect(trace.get_by_text(ident, exact=True)).to_have_count(0)
        assert len(held) == 1
        trace.get_by_role("button", name="Back to Scheduling jobs").click()
        expect(queued).to_be_focused()
        page.route(f"{path}/*", lambda route: route.fulfill(
            status=403, json={"error": {"code": "FORBIDDEN", "message": "Operator access ended."}}))
        queued.click()
        expect(page.get_by_text("Not available for your role.", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Second synthetic organisation")).to_have_count(0)
        expect(trace).to_have_count(0)
        expect(jobs).to_have_count(0)
    finally:
        context.close()
