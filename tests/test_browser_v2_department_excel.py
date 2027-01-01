"""Only an explicit desktop switch can open a classic spreadsheet review."""

import re

import pytest
from playwright.sync_api import expect

from tests.test_browser_rotation_leave_save import rotation_with_leave_after
from tests.v2.test_v2_verifier_suite import _ensure_v2_build, _open, _sign_in_v2

pytest_plugins = ("tests.test_browser",)
pytestmark = pytest.mark.browser


@pytest.fixture(scope="module", autouse=True)
def v2_bundle():
    _ensure_v2_build()


@pytest.mark.parametrize(
    ("route", "heading", "sheet"),
    [
        ("/system/bulk", "Bulk change", "Leave & availability"),
        ("/programmes", "Programmes", "Rotations"),
    ],
)
def test_switch_to_the_selected_sheet(browser, live_server, h, route, heading, sheet):
    # Include existing leave so the test distinguishes amendments from adding rows.
    rotation_with_leave_after(h, "needs_approval")
    context, page = _sign_in_v2(browser, live_server, "coordinator")
    writes = []

    def record_write(req):
        if req.method == "POST" and re.search(
            r"/api/(ui-preference|commands|bulk/leave-file)$", req.url
        ):
            writes.append(req.url)

    page.on("request", record_write)
    try:
        _open(page, live_server, "/requests", "Requests")
        opener = page.get_by_role("button", name="Import from Excel")
        opener.press("Enter")
        dialog = page.get_by_role("dialog", name="Import from Excel")
        expect(dialog).to_be_visible()
        expect(dialog.locator('input[type="file"]')).to_have_count(0)
        page.keyboard.press("Escape")
        expect(opener).to_be_focused()
        _open(page, live_server, route, heading)
        page.evaluate(
            "document.documentElement.dir='rtl'; "
            "document.documentElement.dataset.theme='dark'"
        )
        opener.press("Enter")
        if route == "/system/bulk":
            dialog.get_by_role("combobox").select_option(
                label="Amend or withdraw leave"
            )
        else:
            expect(dialog.get_by_text("Add or change rotations")).to_be_visible()
        expect(dialog).to_contain_text("default view")
        assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
        assert not writes
        with page.expect_request("**/api/ui-preference") as preference:
            dialog.get_by_role("button", name="Switch to classic UI").press("Enter")
        assert preference.value.post_data_json == {"ui": "v1"}
        leave = route == "/system/bulk"
        title = "Leave changes from Excel" if leave else "Paste from Excel"
        paste = page.get_by_role("dialog", name=title)
        expect(paste).to_be_visible()
        expect(page).to_have_url(live_server + "/#system/bulk")
        label = "Paste rows with headings" if leave else "Pasted"
        expect(paste.get_by_label(label)).to_have_value("")
        if leave:
            upload = paste.locator('input[type="file"]')
            expect(upload).to_be_visible()
            expect(upload).to_have_value("")
        assert writes == [live_server + "/api/ui-preference"]
        page.keyboard.press("Escape")
        expect(paste).to_have_count(0)
        record_type = page.get_by_role("button", name=f"Record type: {sheet}")
        expect(record_type).to_be_visible()
        page.reload()
        picker = page.get_by_role("button", name=re.compile("^Record type: "))
        expect(picker).to_be_visible()
        expect(paste).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize(
    ("role", "query"),
    [
        ("coordinator", "list=availability&import=excel&list=rotations"),
        ("coordinator", "list=people&import=excel"),
        ("coordinator", "list=availability&import=apply"),
        ("auditor", "list=rotations&import=excel"),
    ],
)
def test_classic_ignores_unsafe_imports(browser, live_server, role, query):
    context, page = _sign_in_v2(browser, live_server, role)
    try:
        page.goto(f"{live_server}/#system/bulk?{query}")
        picker = page.get_by_role("button", name=re.compile("^Record type: "))
        expect(picker).to_be_visible()
        expect(page.get_by_role("dialog", name=re.compile("from Excel"))).to_have_count(
            0
        )
    finally:
        context.close()


def test_requests_switch_opens_the_empty_classic_import(browser, live_server):
    context, page = _sign_in_v2(browser, live_server, "coordinator")
    try:
        _open(page, live_server, "/requests", "Requests")
        page.get_by_role("button", name="Import from Excel").press("Enter")
        dialog = page.get_by_role("dialog", name="Import from Excel")
        dialog.get_by_role("combobox").select_option(label="Requests and preferences")
        dialog.get_by_role("button", name="Switch to classic UI").press("Enter")
        upload = page.get_by_label("Request file").and_(
            page.locator("input[type=file]")
        )
        expect(upload).to_be_visible()
        expect(upload).to_have_value("")
        expect(page).to_have_url(live_server + "/#requests")
    finally:
        context.close()
