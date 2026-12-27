"""Baseline evidence: the rows a rota's baseline recorded, docked beside the Schedule. Rows read by name, filters are
never an unsaved change, a failed page keeps the rows already read, and the panel follows its rota's baseline."""
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, planner_tool, save_dialog, sign_in  # noqa: F401
from .test_browser_draft_config import captured_category, open_panel as open_configuration
from .test_workspace_baselines import legacy_display_draft

pytestmark = pytest.mark.browser
TITLE = "Baseline evidence"
DESKTOP = {"width": 1440, "height": 900}
RENAMED = "Synthetic first rename"
READS = "**/baseline/dependencies?*"


def open_evidence(page, draft):
    navigate(page, f"planner/{draft['id']}")
    planner_tool(page, TITLE)
    panel = page.get_by_role("region", name=TITLE, exact=True)
    expect(panel.get_by_role("heading", name=TITLE)).to_be_visible()
    return panel


def asked(page):
    """The source, mode and offset of every evidence read, in order."""
    reads = []

    def note(request):
        if "/baseline/dependencies?" in request.url:
            query = parse_qs(urlsplit(request.url).query)
            reads.append(tuple(query.get(key, [""])[0] for key in ("source_family", "mode", "offset")))
    page.on("request", note)
    return reads


def test_rows_read_by_name_and_filters_are_not_an_unsaved_change(browser, live_server, h):
    draft, category, _ = captured_category(h, "Evidence filters rota")
    whole = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/dependencies?limit=1")["manifest"]
    context, page = sign_in(browser, live_server, "coordinator", viewport=DESKTOP)
    try:
        panel = open_evidence(page, draft)
        summary = panel.locator(".evidence-summary")
        expect(summary).to_contain_text(re.compile(rf"^{whole['dependency_count']} rows .*{whole['derived_count']} derived"))
        panel.get_by_label("Source", exact=True).select_option("duties")
        panel.get_by_label("Status", exact=True).select_option("captured")
        row = panel.locator(f'tr[data-dependency-row="{category["id"]}"]')
        expect(row.get_by_role("cell")).to_have_text([f"{RENAMED}Rank", "Duties and places", "Captured"])
        panel.get_by_label("Source", exact=True).select_option("")
        panel.get_by_label("Status", exact=True).select_option("derived")
        expect(summary).to_contain_text(re.compile(rf"^{whole['derived_count']} of {whole['dependency_count']} rows "))
        expect(panel.get_by_role("cell", name="Derived inputs")).to_have_count(whole["derived_count"])
        panel.get_by_label("Source", exact=True).select_option("receipts")
        expect(panel).to_contain_text("No rows match these filters.")
        panel.get_by_role("button", name="Clear filters", exact=True).click()
        expect(summary).to_contain_text(re.compile(rf"^{whole['dependency_count']} rows "))
        panel.get_by_label("Status", exact=True).select_option("live")
        expect(summary).to_contain_text(" of ")
        panel.get_by_role("heading", name=TITLE).click()
        page.keyboard.press("Escape")
        expect(panel).to_have_count(0)  # closed at once: no "Not saved. Close anyway?"
    finally:
        context.close()


def test_a_failed_page_keeps_the_rows_and_its_retry(browser, live_server, h):
    draft, *_ = captured_category(h, "Evidence pages rota")
    context, page = sign_in(browser, live_server, "coordinator", viewport=DESKTOP)
    reads, broken = asked(page), []

    def small_pages(route):
        if broken:
            route.fulfill(status=500, json={"error": {"code": "SYNTHETIC", "message": "Synthetic failure"}})
        else:
            route.continue_(url=route.request.url.replace("limit=50", "limit=3"))
    try:
        page.route(READS, small_pages)
        panel = open_evidence(page, draft)
        rows = panel.locator("tbody tr")
        expect(rows).to_have_count(3)
        broken.append(True)
        panel.get_by_role("button", name="Load more", exact=True).click()
        expect(panel.get_by_role("button", name="Retry")).to_be_visible()
        expect(rows).to_have_count(3)
        broken.clear()
        panel.get_by_role("button", name="Retry").click()
        expect(rows).to_have_count(6)
        expect(panel.get_by_role("button", name="Retry")).to_have_count(0)
        expect(panel.locator(".evidence-foot")).to_contain_text("Showing 6 of ")
        assert {offset for *_, offset in reads} == {"0", "3"}, reads
    finally:
        context.close()


def test_the_panel_follows_its_rotas_baseline_and_leaves_with_the_rota(browser, live_server, h):
    draft, *_ = captured_category(h, "Evidence refresh rota")
    other = h.workspace("Evidence other rota")
    context, page = sign_in(browser, live_server, "coordinator", viewport=DESKTOP)
    reads = asked(page)
    try:
        panel = open_evidence(page, draft)
        panel.get_by_label("Source", exact=True).select_option("duties")
        expect(panel.locator(".evidence-summary")).to_contain_text(" of ")
        before = len(reads)
        planner_tool(page, "Refresh draft baseline")
        dialog = page.get_by_role("dialog", name="Refresh draft baseline", exact=True)
        dialog.get_by_label("Reason", exact=True).fill("Follow the department again")
        with page.expect_response(READS):
            save_dialog(dialog, "Apply refresh")
        assert reads[before:] == [("duties", "", "0")], reads  # one read of the new baseline, under the same filter
        expect(panel.get_by_label("Source", exact=True)).to_have_value("duties")
        expect(panel.locator("tbody tr").first).to_be_visible()

        navigate(page, f"planner/{other['id']}")
        expect(panel).to_have_count(0)
    finally:
        context.close()


def test_undo_of_use_all_defaults_reads_the_restored_baseline(browser, live_server, h):
    draft, category, _ = captured_category(h, "Evidence undo rota")
    context, page = sign_in(browser, live_server, "coordinator", viewport=DESKTOP)
    reads = asked(page)
    try:
        configuration = open_configuration(page, draft)
        configuration.get_by_role("button", name="Use all defaults", exact=True).click()  # captures another baseline
        ask = page.get_by_role("dialog", name="Use all defaults")
        ask.get_by_label("Reason").fill("Follow the department again (test)")
        ask.get_by_role("button", name="Use all defaults", exact=True).click()
        expect(page.locator("#toast-tray .toast").filter(has_text="This rota uses the department’s values.")).to_be_visible()
        # The message comes before the page has read the new baseline: opened sooner, the panel would read twice.
        expect(configuration.locator(".cfg-empty")).to_contain_text("Everything matches the department.")
        planner_tool(page, TITLE)
        panel = page.get_by_role("region", name=TITLE, exact=True)
        panel.get_by_label("Source", exact=True).select_option("duties")
        expect(panel.locator(f'tr[data-dependency-row="{category["id"]}"]')).to_be_visible()
        before = len(reads)
        with page.expect_request(READS):
            page.get_by_role("button", name=re.compile("^Undo last edit")).click()
        expect(panel.locator(f'tr[data-dependency-row="{category["id"]}"]')).to_be_visible()
        assert reads[before:] == [("duties", "", "0")], reads
        expect(panel.get_by_label("Source", exact=True)).to_have_value("duties")
    finally:
        context.close()


def test_a_baseline_from_before_rows_were_recorded_says_so(browser, live_server, h):
    draft = legacy_display_draft(h)
    context, page = sign_in(browser, live_server, "coordinator", viewport=DESKTOP)
    try:
        panel = open_evidence(page, draft)
        expect(panel).to_contain_text("This baseline was saved before rows were recorded.")
        expect(panel.get_by_label("Source", exact=True)).to_be_hidden()
        expect(panel.get_by_role("table")).to_have_count(0)
        expect(panel).not_to_contain_text("0 rows")
    finally:
        context.close()


@pytest.mark.parametrize("state, line", [
    ("damaged", "The record of this baseline’s rows is damaged and cannot be read"),
    ("a_state_of_a_later_version", "The rows of this baseline cannot be shown here."),
])
def test_a_baseline_without_readable_rows_is_not_called_an_old_one(browser, live_server, h, state, line):
    draft = h.workspace("Synthetic damaged rows")
    context, page = sign_in(browser, live_server, "coordinator", viewport=DESKTOP)
    try:
        page.route(READS, lambda route: route.fulfill(json={
            "items": [], "total": 0, "limit": 100, "offset": 0, "has_more": False, "manifest": None,
            "manifest_state": state}))
        panel = open_evidence(page, draft)
        expect(panel).to_contain_text(line)
        expect(panel).not_to_contain_text("saved before rows were recorded")
        expect(panel).not_to_contain_text("0 rows")
        expect(panel.get_by_role("table")).to_have_count(0)
    finally:
        context.close()
