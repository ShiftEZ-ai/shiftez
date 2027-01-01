"""Download, review, apply and undo a draft grid from the v2 Schedule workbench."""

import re

import pytest
from playwright.sync_api import expect

from packages.contracts import schemas as s
from packages.domain.schedule_export import XLSX_MEDIA
from tests.test_draft_grid import edited, seed, state
from tests.v2.test_v2_verifier_suite import (
    _assert_clean,
    _ensure_v2_build,
    _open,
    _sign_in_v2,
)

pytest_plugins = ("tests.test_browser",)
pytestmark = pytest.mark.browser


@pytest.fixture(scope="module", autouse=True)
def v2_bundle():
    _ensure_v2_build()


def test_v2_draft_grid_round_trip(browser, live_server, h):
    source = seed(h)
    before = state(h, source)
    context, page = _sign_in_v2(browser, live_server, "coordinator")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        _open(page, live_server, "/schedule", "Schedule workbench")
        page.get_by_role("button", name="Export to Excel").press("Enter")
        dialog = page.get_by_role("dialog")
        expect(dialog.get_by_role("button", name="Draft grid")).to_have_attribute(
            "aria-pressed", "true"
        )
        picker = dialog.get_by_role("combobox", name="Rota version")
        option = picker.locator("option").filter(has_text="October draft")
        picker.select_option(label=option.inner_text())
        expect(dialog.get_by_label("Last day (included)")).to_have_value("2026-10-10")
        with (
            page.expect_request("**" + s.DRAFT_GRID_DOWNLOAD_PATH) as sent,
            page.expect_download() as saved,
        ):
            dialog.get_by_role("button", name=re.compile("Download draft grid")).press("Enter")
        assert sent.value.post_data_json == source
        data = saved.value.path().read_bytes()
        page.keyboard.press("Escape")
        opener = page.get_by_role("button", name="Bring changes back")
        opener.press("Enter")
        expect(dialog.get_by_label("Choose Excel file")).to_be_focused()
        page.evaluate(
            "document.documentElement.dir='rtl'; "
            "document.documentElement.dataset.theme='dark'"
        )
        with page.expect_file_chooser() as chooser:
            page.keyboard.press("Enter")
        chooser.value.set_files({
            "name": "edits.xlsx",
            "mimeType": XLSX_MEDIA,
            "buffer": edited(data, I2="TH", J2=s.DRAFT_GRID_REMOVE),
        })
        expect(dialog.locator("dd")).to_have_text(["First", "Third", "First", "Open place"])
        assert dialog.evaluate("e => e.scrollWidth <= e.clientWidth")
        assert state(h, source) == before
        apply = dialog.get_by_role("button", name=re.compile("Apply to draft"))
        expect(apply).to_be_disabled()
        dialog.get_by_role("checkbox").press("Space")
        apply.press("Enter")
        undo = dialog.get_by_role("button", name="Undo all changes")
        expect(undo).to_be_enabled()
        assert [
            [p["person_id"] for p in shift["participants"]] for shift in state(h, source)[1]
        ] == [[h.seed["people"][2]], []]
        undo.press("Enter")
        expect(dialog.get_by_text(re.compile("Draft changes undone"))).to_be_visible()
        expect(dialog.get_by_text(re.compile("Current revision"))).to_be_visible()
        assert state(h, source)[1] == before[1]
        expect(undo).to_have_count(0)
        page.keyboard.press("Escape")
        expect(opener).to_be_focused()
        _assert_clean(page, errors)
    finally:
        context.close()
