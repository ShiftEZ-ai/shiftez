"""Return an edited working copy from the v2 Schedule picker."""

import re

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from packages.domain.schedule_export import XLSX_MEDIA
from tests.test_continuity_api import edited, issue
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


def test_v2_working_copy_previews_then_stages_and_opens_native_undo(browser, live_server, h):
    source, _ = issue(h)
    context, page = _sign_in_v2(browser, live_server, "coordinator")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        _open(page, live_server, "/schedule", "Schedule workbench")
        opener = page.get_by_role("button", name="Export to Excel")
        opener.press("Enter")
        picker = page.get_by_role("combobox", name="Rota version")
        working = page.get_by_role("button", name="Download working copy (.xlsx)")
        expect(working).to_be_disabled()
        option = picker.locator("option").filter(has_text="Published example")
        picker.select_option(label=option.inner_text())
        expect(
            page.get_by_role("button", name="Download Excel report (.xlsx)")
        ).to_be_enabled()
        with (
            page.expect_request("**" + s.CONTINUITY_DOWNLOAD_PATH) as sent,
            page.expect_download() as saved,
        ):
            working.press("Enter")
        assert sent.value.post_data_json == source
        assert saved.value.suggested_filename.startswith("rota-continuity-")
        content = saved.value.path().read_bytes()
        page.keyboard.press("Escape")
        expect(opener).to_be_focused()

        bring_back = page.get_by_role("button", name="Bring changes back")
        bring_back.press("Enter")
        dialog = page.get_by_role("dialog", name="Bring changes back")
        expect(dialog.get_by_text("Preview only · No changes saved")).to_be_visible()
        upload = dialog.get_by_label("Choose Excel file")
        expect(upload).to_be_focused()
        page.evaluate(
            "document.documentElement.dir='rtl'; "
            "document.documentElement.dataset.theme='dark'"
        )
        with page.expect_file_chooser() as chooser:
            page.keyboard.press("Enter")
        with page.expect_response("**" + s.CONTINUITY_PREVIEW_PATH) as response:
            chooser.value.set_files(
                {
                    "name": "cover.xlsx",
                    "mimeType": XLSX_MEDIA,
                    "buffer": edited(content, H2="Th", I2="Replace", I3="Extra"),
                }
            )
        assert response.value.status == 200
        rows = dialog.get_by_role("listitem")
        expect(rows).to_have_count(2)
        expect(rows.first).to_contain_text("Row 3")
        expect(rows.first).to_contain_text("Enter a covering name or short code.")
        expect(rows.last.locator("dd")).to_have_text(["First", "Third"])
        expect(
            dialog.get_by_role(
                "button", name=re.compile("Save|Apply|Send|Approve")
            )
        ).to_have_count(0)
        stage = dialog.get_by_role("button", name="Stage selected changes")
        expect(stage).to_be_disabled()
        expect(dialog.get_by_role("combobox")).to_have_value("")
        assert dialog.evaluate("e => e.scrollWidth <= e.clientWidth")
        with transaction(h.app.state.engine) as db:
            assert not db.scalar(select(m.PublicationChangeList.id))
        upload.set_input_files(
            {"name": "working.xlsx", "mimeType": XLSX_MEDIA, "buffer": content}
        )
        expect(dialog.get_by_text("No changes in this workbook")).to_be_visible()
        expect(rows).to_have_count(0)
        page.keyboard.press("Escape")
        expect(bring_back).to_be_focused()
        _assert_clean(page, errors)
        assert not any(
            c["name"].endswith("rota_ui") and c["value"] == "v1"
            for c in context.cookies()
        )
        bring_back.press("Enter")
        upload.set_input_files(
            {
                "name": "working.xlsx",
                "mimeType": XLSX_MEDIA,
                "buffer": edited(content, I2="Absent"),
            }
        )
        category = dialog.get_by_role("combobox", name=re.compile("Absence category"))
        expect(category.get_by_role("option", name="Not absent")).to_have_count(0)
        expect(stage).to_be_disabled()
        category.select_option("sick")
        expect(stage).to_be_enabled()
        with page.expect_response("**" + s.CONTINUITY_STAGE_PATH) as saved_rows:
            stage.press("Enter")
        reply = saved_rows.value
        assert reply.status == 200
        assert reply.request.headers["idempotency-key"]
        assert reply.request.headers["x-csrf-token"]
        assert reply.json()["staged_rows"] == [2]
        assert reply.json()["publication_id"] == source["id"]
        assert reply.json()["workspace"]["status"] == "draft"
        expect(dialog.get_by_text("Staged · 1 · Not sent for approval")).to_be_visible()
        review = dialog.get_by_role("button", name=re.compile("review or undo"))
        expect(review).to_be_focused()
        assert not any(
            c["name"].endswith("rota_ui") and c["value"] == "v1"
            for c in context.cookies()
        )
        _assert_clean(page, errors)
        with page.expect_request("**/api/ui-preference") as preference:
            review.press("Enter")
        assert preference.value.post_data_json == {"ui": "v1"}
        expect(page).to_have_url(
            re.compile(rf"/#schedule/week/2026-10-04\?.*source={source['id']}")
        )
        changes = page.locator(".pc-panel")
        expect(changes).to_contain_text("First")
        with page.expect_request(
            lambda request: request.url.endswith("/api/commands")
            and request.post_data_json["kind"] == "publication.change.undo"
        ) as undo:
            changes.get_by_role("button", name=re.compile("^Undo this change")).press("Enter")
        assert undo.value.post_data_json["target_id"] == source["id"]
        expect(changes).to_contain_text("No changes.")
    finally:
        context.close()
