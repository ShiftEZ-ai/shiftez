"""Browser E2E coverage for row-level baseline manifests.

Covers:
- Baseline evidence panel opening, Source / Status filters (including captured and derived),
  and real Load more pagination (>50 rows) plus desktop-only phone guardrail.
- Role scoping in the browser (coordinator vs auditor with shared org people).
- Legacy manifest state (baseline without manifest row -> clean panel -> refresh upgrades it).
- End-to-end draft-create -> department-change -> refresh decision (with open evidence panel
  auto-refresh) -> Use all defaults -> in-place Undo & Redo refresh synchronization -> archive/restore.
"""
from datetime import date
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from apps.api import baseline_manifest, models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .governance_support import identity
from .test_browser import (
    browser,  # noqa: F401
    live_server,  # noqa: F401
    navigate,
    new_draft,
    open_rota,
    planner_tool,
    save_dialog,
    sign_in,
)
from .test_browser_draft_snapshot import open_comparison
from .test_organisation_isolation import create_sibling_department

pytestmark = pytest.mark.browser
DESKTOP = {"width": 1440, "height": 900}
PHONE = {"width": 390, "height": 844}


def _is_deps_response(workspace_id):
    suffix = f"/api/workspaces/{workspace_id}/baseline/dependencies"
    return lambda response: urlsplit(response.url).path == suffix


def _open_evidence(page, draft):
    with page.expect_response(_is_deps_response(draft["id"])) as loaded:
        planner_tool(page, "Baseline evidence")
    assert loaded.value.status == 200
    panel = page.locator(f'[data-baseline-evidence="{draft["id"]}"]')
    expect(panel).to_be_visible()
    expect(panel.get_by_role("heading", name="Baseline evidence", exact=True)).to_be_visible()
    return panel, s.WorkspaceBaselineDependenciesPage.model_validate(loaded.value.json())


def test_baseline_evidence_opening_filters_pagination_and_phone_scope(browser, live_server, h):
    # Seed >50 synthetic categories so the real default page size (50) exercises pagination without mocks.
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all([
            m.Category(
                department_id=h.seed["department_id"],
                name=f"Synthetic paged rank {idx:02d}",
                starts_on=date(2020, 1, 1),
            )
            for idx in range(55)
        ])
    draft = h.workspace("Synthetic paged evidence draft")

    context, page = sign_in(browser, live_server, "coordinator", viewport=DESKTOP)
    try:
        open_rota(page, draft["id"])
        panel, first_page = _open_evidence(page, draft)
        assert first_page.manifest is not None
        assert first_page.has_more and len(first_page.items) == 50 and first_page.total > 50

        rows = panel.locator("tbody tr[data-dependency-row]")
        expect(rows).to_have_count(50)
        expect(panel.locator(".evidence-summary")).to_contain_text(f"{first_page.total} rows")
        expect(panel.locator(".evidence-foot")).to_contain_text(f"Showing 50 of {first_page.total}")
        load_more = panel.get_by_role("button", name="Load more", exact=True)
        expect(load_more).to_be_visible()

        # Click Load more to fetch the second page and append all remaining rows.
        with page.expect_response(_is_deps_response(draft["id"])) as second_res:
            load_more.click()
        assert second_res.value.status == 200
        query = parse_qs(urlsplit(second_res.value.url).query)
        assert query.get("offset") == ["50"]
        second_page = s.WorkspaceBaselineDependenciesPage.model_validate(second_res.value.json())
        assert second_page.items
        expect(rows).to_have_count(50 + len(second_page.items))
        if not second_page.has_more:
            expect(load_more).to_be_hidden()

        # Filter by Source = Duties and places -> resets offset to 0 and sends source_family=duties.
        source_select = panel.get_by_label("Source", exact=True)
        with page.expect_response(_is_deps_response(draft["id"])) as filtered_res:
            source_select.select_option("duties")
        assert filtered_res.value.status == 200
        filtered_q = parse_qs(urlsplit(filtered_res.value.url).query)
        assert filtered_q.get("source_family") == ["duties"] and filtered_q.get("offset") == ["0"]
        filtered_page = s.WorkspaceBaselineDependenciesPage.model_validate(filtered_res.value.json())
        assert filtered_page.items and all(item.source_family == "duties" for item in filtered_page.items)
        expect(rows).to_have_count(len(filtered_page.items))
        expect(panel.locator(".evidence-summary")).to_contain_text(
            f"{filtered_page.total} of {first_page.manifest.dependency_count} rows"
        )

        # Combine with Status = Captured -> sends mode=captured alongside source_family=duties.
        status_select = panel.get_by_label("Status", exact=True)
        with page.expect_response(_is_deps_response(draft["id"])) as captured_res:
            status_select.select_option("captured")
        assert captured_res.value.status == 200
        captured_q = parse_qs(urlsplit(captured_res.value.url).query)
        assert captured_q.get("source_family") == ["duties"] and captured_q.get("mode") == ["captured"]
        captured_page = s.WorkspaceBaselineDependenciesPage.model_validate(captured_res.value.json())
        assert captured_page.items and all(item.mode in {"captured", "captured_safety"} for item in captured_page.items)
        expect(rows).to_have_count(len(captured_page.items))

        # Switch to Source = All sources and Status = Derived -> shows derived rows cleanly.
        with page.expect_response(_is_deps_response(draft["id"])):
            source_select.select_option("")
        with page.expect_response(_is_deps_response(draft["id"])) as derived_res:
            status_select.select_option("derived")
        assert derived_res.value.status == 200
        derived_page = s.WorkspaceBaselineDependenciesPage.model_validate(derived_res.value.json())
        assert derived_page.items and all(item.mode == "derived" for item in derived_page.items)
        expect(rows).to_have_count(len(derived_page.items))
    finally:
        context.close()

    # Phone scope: draft planning and Baseline evidence stay behind the desktop-only guardrail on phone.
    phone_context, phone_page = sign_in(browser, live_server, "coordinator", viewport=PHONE, phone_notice=True)
    try:
        phone_page.goto(f"{live_server}/#schedule/week/{draft['starts_on']}?edit={draft['id']}",
                        wait_until="domcontentloaded")
        box = phone_page.locator("#main .desktop-only")
        expect(box.get_by_role("heading", name="Best on a desktop", exact=True)).to_be_visible()
        expect(phone_page.get_by_role("menuitem", name="Baseline evidence", exact=True)).to_have_count(0)
        expect(phone_page.locator(f'[data-baseline-evidence="{draft["id"]}"]')).to_have_count(0)
    finally:
        phone_context.close()


def test_baseline_evidence_role_scoping_in_browser(browser, live_server, h):
    sibling = create_sibling_department(h)
    here, there = h.seed["department_id"], sibling["id"]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed["organisation_id"]).share_people_between_departments = True
        sibling_person = m.Person(organisation_id=h.seed["organisation_id"], display_name="Synthetic sibling browser person")
        db.add(sibling_person)
        db.flush()
        sibling_rank = m.Category(department_id=there, name="Synthetic sibling browser rank", starts_on=date(2020, 1, 1))
        db.add(sibling_rank)
        db.flush()
        db.add(m.Membership(department_id=there, person_id=sibling_person.id, category_id=sibling_rank.id,
                            starts_on=date(2020, 1, 1)))
        sibling_person_id, sibling_rank_id = sibling_person.id, sibling_rank.id

    identity(h, "browser_auditor", ["auditor"])
    draft = h.workspace("Synthetic role scope browser draft")

    # Coordinator with shared org people sees sibling_person_id, never sibling_rank_id, and the API payload carries no person name.
    coord_ctx, coord_page = sign_in(browser, live_server, "coordinator", viewport=DESKTOP)
    try:
        open_rota(coord_page, draft["id"])
        panel, coord_page_data = _open_evidence(coord_page, draft)
        assert sibling_person_id in {item.row_id for item in coord_page_data.items}
        assert sibling_rank_id not in {item.row_id for item in coord_page_data.items}
        assert all(set(item.metadata.model_dump(mode="json")) == {"entity_kind"} for item in coord_page_data.items)
        expect(panel.locator(f'tr[data-dependency-row="{sibling_person_id}"]')).to_have_count(1)
        expect(panel.locator(f'tr[data-dependency-row="{sibling_rank_id}"]')).to_have_count(0)
    finally:
        coord_ctx.close()

    # Auditor opens Baseline evidence read-only, sees department rows, never sees sibling_person_id, and has no Refresh action.
    auditor_ctx, auditor_page = sign_in(browser, live_server, "browser_auditor", viewport=DESKTOP)
    try:
        open_rota(auditor_page, draft["id"])
        auditor_page.get_by_role("button", name="Rota tools", exact=True).click()
        expect(auditor_page.get_by_role("menuitem", name="Refresh draft baseline", exact=True)).to_have_count(0)
        with auditor_page.expect_response(_is_deps_response(draft["id"])) as loaded:
            auditor_page.get_by_role("menuitem", name="Baseline evidence", exact=True).click()
        assert loaded.value.status == 200
        auditor_data = s.WorkspaceBaselineDependenciesPage.model_validate(loaded.value.json())
        panel = auditor_page.locator(f'[data-baseline-evidence="{draft["id"]}"]')
        expect(panel).to_be_visible()
        assert auditor_data.total > 0 and auditor_data.total < coord_page_data.total
        assert sibling_person_id not in {item.row_id for item in auditor_data.items}
        assert here in {item.row_id for item in auditor_data.items}
        expect(panel.locator(f'tr[data-dependency-row="{sibling_person_id}"]')).to_have_count(0)
    finally:
        auditor_ctx.close()


def test_legacy_manifest_state_renders_cleanly_and_upgrades_on_refresh(browser, live_server, h, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(baseline_manifest, "capture_manifest", lambda *_: None)
        draft = h.workspace("Synthetic legacy browser draft")
    added_rank = h.configure("categories", {"name": "Synthetic post-legacy rank", "starts_on": "2020-01-01"})["record"]

    context, page = sign_in(browser, live_server, "coordinator", viewport=DESKTOP)
    try:
        open_rota(page, draft["id"])
        panel, legacy_page = _open_evidence(page, draft)
        assert legacy_page.manifest is None and legacy_page.total == 0 and legacy_page.items == []
        expect(panel).to_contain_text("This baseline was saved before rows were recorded.")
        expect(panel.get_by_label("Source", exact=True)).to_be_hidden()
        expect(panel.get_by_role("table")).to_have_count(0)
        expect(panel.locator("[role=alert]")).to_have_count(0)

        # Applying Refresh draft baseline while Baseline evidence is open automatically refreshes it with the new manifest.
        planner_tool(page, "Refresh draft baseline")
        dialog = page.get_by_role("dialog", name="Refresh draft baseline", exact=True)
        expect(dialog).to_be_visible()
        dialog.get_by_label("Reason", exact=True).fill("Synthetic upgrade legacy baseline")
        with page.expect_response(_is_deps_response(draft["id"]), timeout=30000) as upgraded_res:
            save_dialog(dialog, "Apply refresh")
        assert upgraded_res.value.status == 200
        upgraded_page = s.WorkspaceBaselineDependenciesPage.model_validate(upgraded_res.value.json())
        assert upgraded_page.manifest is not None and upgraded_page.total > 0
        assert added_rank["id"] in {item.row_id for item in upgraded_page.items}
        expect(panel.locator(f'tr[data-dependency-row="{added_rank["id"]}"]')).to_have_count(1)
    finally:
        context.close()


@pytest.mark.both_looks
def test_e2e_draft_create_change_refresh_decision_undo_redo_and_restore(browser, live_server, h):
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.display_settings = {"autoschedule_animation": {"mode": "off"}}
        department.revision += 1

    context, page = sign_in(browser, live_server, "coordinator", viewport=DESKTOP)
    try:
        # 1. Create draft in browser via New rota dialog.
        existing = {row["id"] for row in h.get("coordinator", "/api/workspaces?limit=100")["workspaces"]}
        navigate(page, "schedule")
        new_draft(page)
        create_dialog = page.get_by_role("dialog", name="New rota", exact=True)
        create_dialog.get_by_label("Rota name", exact=True).fill("Synthetic E2E manifest draft")
        save_dialog(create_dialog, "Create draft")
        draft = next(row for row in h.get("coordinator", "/api/workspaces?limit=100")["workspaces"]
                     if row["id"] not in existing)
        expect(page).to_have_url(re.compile(r"[?&]edit=" + draft["id"] + r"(&|$)"))

        # Open Baseline evidence and confirm initial manifest rows exist.
        panel, initial_page = _open_evidence(page, draft)
        assert initial_page.manifest is not None and initial_page.total > 0

        # 2. Apply department changes: new category (duties) + animation change (display).
        rank_one = h.configure("categories", {"name": "Synthetic E2E browser rank 1", "starts_on": "2020-01-01"})["record"]
        with transaction(h.app.state.engine, write=True) as db:
            department = db.get(m.Department, h.seed["department_id"])
            department.display_settings = {"autoschedule_animation": {"mode": "fly"}}
            department.revision += 1

        # 3. Refresh decision while Baseline evidence panel is open: adopt duties, keep display.
        planner_tool(page, "Refresh draft baseline")
        refresh_dialog = page.get_by_role("dialog", name="Refresh draft baseline", exact=True)
        expect(refresh_dialog).to_be_visible()
        open_comparison(refresh_dialog)
        refresh_dialog.get_by_label("Decision for Duties and places", exact=True).select_option("use_department")
        refresh_dialog.get_by_label("Decision for Display defaults", exact=True).select_option("keep_draft")
        refresh_dialog.get_by_label("Reason", exact=True).fill("Synthetic accept duties and keep display")
        with page.expect_response(_is_deps_response(draft["id"]), timeout=30000) as refreshed_deps:
            save_dialog(refresh_dialog, "Apply refresh")
        assert refreshed_deps.value.status == 200
        after_refresh = s.WorkspaceBaselineDependenciesPage.model_validate(refreshed_deps.value.json())
        assert after_refresh.manifest.manifest_hash != initial_page.manifest.manifest_hash
        assert rank_one["id"] in {item.row_id for item in after_refresh.items}
        expect(panel.locator(f'tr[data-dependency-row="{rank_one["id"]}"]')).to_have_count(1)

        # 4. Second department change + Use all defaults -> in-place Undo -> in-place Redo synchronization.
        rank_two = h.configure("categories", {"name": "Synthetic E2E browser rank 2", "starts_on": "2020-01-01"})["record"]
        planner_tool(page, "This rota’s configuration")
        cfg_panel = page.locator(f'[data-draft-config="{draft["id"]}"]')
        expect(cfg_panel).to_be_visible()
        cfg_panel.get_by_role("button", name="Use all defaults", exact=True).click()
        confirm = page.get_by_role("dialog", name="Use all defaults")
        confirm.get_by_label("Reason").fill("Synthetic adopt second change")
        confirm.get_by_role("button", name="Use all defaults", exact=True).click()

        done_toast = page.locator("#toast-tray .toast").filter(has_text="This rota uses the department’s values.")
        expect(done_toast.get_by_role("button", name="Undo")).to_be_visible()
        expect(cfg_panel.locator(".cfg-empty")).to_contain_text("Everything matches the department.")

        # Open Baseline evidence (stays open through Undo and Redo!), filter to Duties and places.
        panel, after_all = _open_evidence(page, draft)
        with page.expect_response(_is_deps_response(draft["id"])):
            panel.get_by_label("Source", exact=True).select_option("duties")
        expect(panel.locator(f'tr[data-dependency-row="{rank_two["id"]}"]')).to_have_count(1)

        # Undo while Baseline evidence is open: panel automatically re-fetches under the same filter without rank_two,
        # and the planner bar drift pill reappears.
        preview_path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
        with (page.expect_response(_is_deps_response(draft["id"]), timeout=30000) as undo_deps_res,
              page.expect_response(lambda r: urlsplit(r.url).path == preview_path, timeout=30000) as undo_preview_res):
            page.get_by_role("button", name=re.compile("^Undo last edit")).click()
        assert undo_deps_res.value.status == 200 and undo_preview_res.value.status == 200
        assert parse_qs(urlsplit(undo_deps_res.value.url).query).get("source_family") == ["duties"]
        after_undo = s.WorkspaceBaselineDependenciesPage.model_validate(undo_deps_res.value.json())
        undo_preview = s.BaselineRefreshPreview.model_validate(undo_preview_res.value.json())
        assert after_undo.manifest.manifest_hash == after_refresh.manifest.manifest_hash
        assert undo_preview.manifest.manifest_hash == after_refresh.manifest.manifest_hash
        assert rank_one["id"] in {item.row_id for item in after_undo.items}
        assert rank_two["id"] not in {item.row_id for item in after_undo.items}
        expect(panel.get_by_label("Source", exact=True)).to_have_value("duties")
        expect(panel.locator(f'tr[data-dependency-row="{rank_two["id"]}"]')).to_have_count(0)
        expect(page.get_by_role("button", name=re.compile(r"department changes? since this baseline"))).to_be_visible()

        # Redo while Baseline evidence is still open: panel automatically re-fetches with rank_two restored.
        redo_button = page.locator("#toast-tray .toast").get_by_role("button", name="Redo")
        expect(redo_button).to_be_visible()
        with (page.expect_response(_is_deps_response(draft["id"]), timeout=30000) as redo_deps_res,
              page.expect_response(lambda r: urlsplit(r.url).path == preview_path, timeout=30000) as redo_preview_res):
            redo_button.click()
        assert redo_deps_res.value.status == 200 and redo_preview_res.value.status == 200
        after_redo = s.WorkspaceBaselineDependenciesPage.model_validate(redo_deps_res.value.json())
        redo_preview = s.BaselineRefreshPreview.model_validate(redo_preview_res.value.json())
        assert after_redo.manifest.manifest_hash == after_all.manifest.manifest_hash
        assert redo_preview.manifest.manifest_hash == after_all.manifest.manifest_hash
        assert rank_two["id"] in {item.row_id for item in after_redo.items}
        expect(panel.get_by_label("Source", exact=True)).to_have_value("duties")
        expect(panel.locator(f'tr[data-dependency-row="{rank_two["id"]}"]')).to_have_count(1)
        expect(page.get_by_role("button", name=re.compile(r"department changes? since this baseline"))).to_have_count(0)

        # 5. Archive and restore, then reload in browser -> Baseline evidence still reads the intact manifest.
        latest_ws = h.detail(draft)["workspace"]
        archived = h.command("coordinator", "workspace.archive", {"reason": "Synthetic browser archive"},
                             latest_ws["id"], latest_ws["revision"])["workspace"]
        h.command("coordinator", "workspace.restore", {"reason": "Synthetic browser restore"},
                  archived["id"], archived["revision"])
        open_rota(page, draft["id"])
        panel, after_restore = _open_evidence(page, draft)
        assert after_restore.manifest.manifest_hash == after_redo.manifest.manifest_hash
        expect(panel.locator(f'tr[data-dependency-row="{rank_two["id"]}"]')).to_have_count(1)

        with transaction(h.app.state.engine) as db:
            manifests = db.scalars(select(m.WorkspaceBaselineManifest).where(
                m.WorkspaceBaselineManifest.workspace_id == draft["id"]
            )).all()
            assert len(manifests) == 5
            assert all(baseline_manifest.manifest_is_intact(db, row) for row in manifests)
    finally:
        context.close()
