"""A real coordinator downloads whole rota reports from both v2 entry points."""
import re
from zipfile import ZipFile

import pytest
from playwright.sync_api import expect

from tests.test_schedule_export import draft_source, published_source
from tests.v2.test_v2_verifier_suite import _assert_clean, _ensure_v2_build, _open, _sign_in_v2

pytest_plugins = ("tests.test_browser",)
pytestmark = pytest.mark.browser


@pytest.fixture(scope="module", autouse=True)
def v2_bundle():
    # FastAPI registers the v2 assets mount when live_server starts.
    _ensure_v2_build()


def _download(page, source, name, shift_id, excluded):
    picker = page.get_by_role("combobox", name="Rota version")
    report = page.get_by_role("button", name="Download Excel report (.xlsx)")
    expect(report).to_be_disabled()
    option = picker.locator("option").filter(has_text=name)
    expect(option).to_have_count(1)
    picker.select_option(label=option.inner_text())
    expect(page.get_by_text(re.compile("Whole rota, all dates and people"))).to_be_visible()
    with page.expect_download() as saved, page.expect_response("**/api/schedule/export") as response:
        report.click()
    assert response.value.status == 200
    assert response.value.request.post_data_json == {"format": "xlsx", "source": source}
    assert saved.value.suggested_filename.startswith(f"rota-{source['kind']}-")
    assert saved.value.suggested_filename.endswith(".xlsx")
    with ZipFile(saved.value.path()) as book:
        sheet = book.read("xl/worksheets/sheet1.xml")
        assert shift_id.encode() in sheet
        assert excluded.encode() not in sheet


def test_v2_schedule_and_insights_download_the_chosen_rota(browser, live_server, h):
    issued = h.shift(h.workspace("Published report"))
    publication = h.publish(issued["workspace"])
    draft = h.shift(h.workspace("Planning report"), "2026-10-06T08:00:00+02:00", "2026-10-06T12:00:00+02:00")
    context, page = _sign_in_v2(browser, live_server, "coordinator")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        _open(page, live_server, "/schedule", "Schedule workbench")
        expect(page.get_by_role("button", name="Print", exact=True)).to_be_visible()
        opener = page.get_by_role("button", name="Export to Excel")
        opener.click()
        expect(page.get_by_role("dialog", name="Export to Excel")).to_be_visible()
        _download(page, draft_source(draft["workspace"]), "Planning report", draft["shift_id"], issued["shift_id"])
        page.keyboard.press("Escape")
        expect(opener).to_be_focused()
        _assert_clean(page, errors)
        page.get_by_role("link", name="Insights", exact=True).click()
        page.get_by_role("link", name="Exports", exact=True).click()
        expect(page.get_by_role("heading", name="Exports", exact=True)).to_be_visible()
        _download(page, published_source(h, publication["publication_id"]), "Published report",
                  issued["shift_id"], draft["shift_id"])
        _assert_clean(page, errors)
    finally:
        context.close()
