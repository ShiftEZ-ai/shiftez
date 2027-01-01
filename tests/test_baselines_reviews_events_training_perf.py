"""SQL-count and response-parity regression tests for baseline refresh-preview, reviews, events, and training."""
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import event, select

from apps.api import models as m, snapshots, workspace_baselines
from apps.api.auth import Actor
from apps.api.db import transaction
from apps.api.services import events, reviews, training
from packages.contracts import schemas as s
from tests.test_baseline_manifest_jobs import _corrupt_dependency


def _count_sql(engine, fn):
    statements = []

    def before_exec(_conn, _cursor, statement, *_):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", before_exec)
    try:
        result = fn()
    finally:
        event.remove(engine, "before_cursor_execute", before_exec)
    return result, statements


def _actor(h, role):
    identity_id = h.seed["identities"][role]
    with transaction(h.app.state.engine) as db:
        identity = db.get(m.Identity, identity_id)
        dept = db.get(m.Department, h.seed["department_id"])
        from apps.api.auth import current_roles
        roles = current_roles(db, identity_id, dept.id)
        return Actor(identity_id, dept.id, dept.organisation_id, identity.display_name, roles, identity.person_id, "test")


def test_baseline_refresh_preview_sql_bounds_and_parity(h):
    draft = h.shift(h.workspace("Perf baseline draft"))["workspace"]
    coord = _actor(h, "coordinator")
    engine = h.app.state.engine

    # Cold preview: clears process baseline cache, still stays within bounded non-live SQL.
    workspace_baselines._VERIFIED_BASELINES.clear()
    cmd = s.Command(kind="workspace.baseline.refresh.preview", target_id=draft["id"], payload={})
    with transaction(engine) as db:
        cold_preview, cold_sqls = _count_sql(engine, lambda: workspace_baselines.refresh_preview(db, coord, cmd))
    assert len(cold_sqls) <= 9, f"Expected <=9 SQL on cold refresh-preview, got {len(cold_sqls)}"
    cold_joined = "\n".join(cold_sqls).lower()
    assert "from rotation_attachments" not in cold_joined
    # The records_many query for drift inputs must never serialize live people/qualification tables.
    drift_sqls = [sql.lower() for sql in cold_sqls if "json_object(" in sql.lower() or "json_build_object(" in sql.lower()]
    assert drift_sqls, "Expected batched drift-input query"
    for live_table in ("from people", "from memberships", "from eligibilities", "from capability_grants", "from rotations"):
        assert all(live_table not in sql for sql in drift_sqls), f"Live table should not be serialized in drift inputs: {live_table}"

    # Warm preview: reuses verified baseline without transferring canonical_payload.
    with transaction(engine) as db:
        warm_preview, warm_sqls = _count_sql(engine, lambda: workspace_baselines.refresh_preview(db, coord, cmd))
    assert len(warm_sqls) <= 9, f"Expected <=9 SQL on warm refresh-preview, got {len(warm_sqls)}"
    assert warm_preview == cold_preview

    # Exact parity against full snapshot_inputs comparison (applying=True path without write).
    with transaction(engine) as db:
        ws = db.get(m.Workspace, draft["id"])
        row = workspace_baselines.latest(db, ws.id)
        full_current = snapshots.snapshot_inputs(db, db.get(m.Organisation, coord.organisation_id))
        _, full_changes, full_unknown, full_dept_hashes = workspace_baselines._diff(row, ws, full_current)
        expected_comparison_hash = snapshots.snapshot_hash({
            "baseline_id": row.id, "revision": ws.revision, "department": full_dept_hashes,
            "changes": full_changes, "unknown": full_unknown,
        })
    assert warm_preview["comparison_hash"] == expected_comparison_hash
    assert warm_preview["changes"] == full_changes
    assert warm_preview["unknown_sources"] == full_unknown
    assert warm_preview["manifest_state"] == "intact"
    assert warm_preview["manifest"]["dependency_count"] > 0

    # Drift parity: modify a duty type, preview with lightweight path, and apply refresh using its comparison_hash.
    duty = next(item for item in h.get("admin", "/api/catalogues")["assignment_types"] if item["id"] == h.seed["type"])
    updated_def = {**duty["definition"], "default_timing": {"start_time": "09:00", "end_time": "17:00"}}
    h.command("admin", "catalogue.update", {
        "catalogue": "assignment_types",
        "value": {**{k: duty[k] for k in ("name", "description", "starts_on") if k in duty}, "definition": updated_def},
        "reason": "Synthetic drift parity check",
    }, target=duty["id"], revision=duty["revision"])

    drifted = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    assert {c["source"] for c in drifted["changes"]} == {"duties"}
    assert drifted["current_hash"] != drifted["baseline_hash"]
    applied = h.command("coordinator", "workspace.baseline.refresh.apply", {
        "expected_comparison_hash": drifted["comparison_hash"],
        "expected_baseline_hash": drifted["baseline_hash"],
        "decisions": {"duties": "use_department"},
        "reason": "Apply verified preview drift",
    }, target=draft["id"], revision=drifted["revision"])
    assert applied["applied"] is True

    # Tampered manifest dependency still fails closed as damaged.
    with transaction(engine, write=True) as db:
        _corrupt_dependency(db, applied["baseline"]["id"], mode="modify_row")
    damaged = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    assert (damaged["manifest"], damaged["manifest_state"]) == (None, "damaged")


def test_reviews_viewer_progress_batches_edit_authors_and_contributors(h):
    draft = h.shift(h.workspace("Perf review draft"))["workspace"]
    submitted = h.command("coordinator", "workspace.submit", {"reason": "Ready for review"},
                          target=draft["id"], revision=draft["revision"])["workspace"]
    engine = h.app.state.engine
    admin_id = h.seed["identities"]["admin"]
    coord_id = h.seed["identities"]["coordinator"]
    approver = _actor(h, "approver")
    admin = _actor(h, "admin")

    # Seed 1 real edit + 10 reviewer-return change sets by admin, plus 5 edits by coordinator.
    # `_edit_authors` opens one copy at a time per unknown actor and stops on the first ordinary edit.
    with transaction(engine, write=True) as db:
        db.add(m.ChangeSet(
            workspace_id=submitted["id"], actor_id=admin_id,
            before_snapshot={"shifts": []},
            resulting_content_revision=100, reason="Real admin edit",
        ))
        for i in range(10):
            db.add(m.ChangeSet(
                workspace_id=submitted["id"], actor_id=admin_id,
                before_snapshot={"_review_action": "return"},
                resulting_content_revision=101 + i, reason=f"Return {i}",
            ))
        for i in range(5):
            db.add(m.ChangeSet(
                workspace_id=submitted["id"], actor_id=coord_id,
                before_snapshot={"shifts": []},
                resulting_content_revision=130 + i, reason=f"Coord edit {i}",
            ))

    with transaction(engine) as db:
        ws = db.get(m.Workspace, submitted["id"])
        vp_approver, sqls = _count_sql(engine, lambda: reviews.viewer_progress(db, approver, ws, stale_inputs=False))
        vp_admin = reviews.viewer_progress(db, admin, ws, stale_inputs=False)

    assert len(sqls) <= 12, f"Expected <=12 SQL on viewer_progress with 16 ChangeSets, got {len(sqls)}"
    assert vp_approver["can_decide"] is True
    assert vp_approver["submission"]["note"] == "Ready for review"
    # Admin made a real edit beyond reviewer returns, so admin is excluded as a contributor.
    assert vp_admin["can_decide"] is False
    assert vp_admin["decision_reason"] == "SELF_APPROVAL"


def test_events_occurrences_and_schedule_occurrences_sql_bounds_and_parity(h):
    engine = h.app.state.engine
    dept_id = h.seed["department_id"]
    coord = _actor(h, "coordinator")
    with transaction(engine, write=True) as db:
        location_id = db.scalar(select(m.Location.id).where(m.Location.department_id == dept_id).limit(1))
        et = m.EventType(department_id=dept_id, name="Perf Teaching", starts_on=date(2024, 1, 1),
                         active=True, attendance="expected", blocks_duties=True, rsvp=False)
        db.add(et)
        db.flush()
        et_data = {"id": et.id, "name": et.name, "colour": et.colour, "attendance": "expected",
                   "blocks_duties": True, "calendar": True, "rsvp": False,
                   "starts_on": "2024-01-01", "ends_on": None, "active": True}
        base_dt = datetime(2026, 10, 5, 9, 0, tzinfo=timezone.utc)
        for i in range(6):
            st = base_dt + timedelta(days=i)
            en = st + timedelta(hours=1)
            occ_data = {
                "event_type_id": et.id, "heading": f"Dept Event {i}", "description": "",
                "format": "in_person", "location_id": location_id, "place": "", "url": "",
                "organiser_ids": [], "presenter_ids": [], "tag_ids": [],
                "audience": {"everyone": True}, "cancelled": False, "max_attendees": None,
                "timezone": "UTC", "type": et_data, "start": st.isoformat(), "end": en.isoformat(),
            }
            ev = m.Event(department_id=dept_id, event_type_id=et.id, heading=f"Dept Event {i}",
                         start=st, end=en, location_id=location_id,
                         audience=occ_data["audience"], occurrence_data=occ_data)
            db.add(ev)
            db.flush()
            db.add(m.EventOccurrence(department_id=dept_id, event_id=ev.id, original_start=st,
                                     start=st, end=en, data=occ_data))

    with transaction(engine) as db:
        sched, sched_sqls = _count_sql(engine, lambda: events.schedule_occurrences(
            db, coord, date(2026, 10, 4), date(2026, 10, 15)))
        occ, occ_sqls = _count_sql(engine, lambda: events.occurrences(
            db, coord, date(2026, 10, 4), date(2026, 10, 15)))

    assert len(sched) == 6
    assert all(row["in_audience"] is True for row in sched)
    assert len(sched_sqls) <= 3, f"Expected <=3 SQL for everyone-only schedule_occurrences, got {len(sched_sqls)}"
    assert len(occ["occurrences"]) == 6
    assert all(row["counts"]["audience"] > 0 for row in occ["occurrences"])
    assert len(occ_sqls) <= 9, f"Expected <=9 SQL for everyone-only planner occurrences, got {len(occ_sqls)}"


def test_training_board_and_taken_sql_bounds_and_parity(h):
    engine = h.app.state.engine
    dept_id = h.seed["department_id"]
    coord = _actor(h, "coordinator")
    with transaction(engine, write=True) as db:
        service_id = db.scalar(select(m.Service.id).where(m.Service.department_id == dept_id).limit(1))
        prog = m.Programme(department_id=dept_id, name="Perf Programme", starts_on=date(2024, 1, 1),
                           active=True, owner_identity_id=coord.identity_id)
        rt = m.RotationType(department_id=dept_id, name="Perf RotType", short_name="PR",
                            starts_on=date(2024, 1, 1), active=True)
        db.add_all([prog, rt])
        db.flush()
        coh = m.Cohort(department_id=dept_id, programme_id=prog.id, name="Perf Cohort",
                       starts_on=date(2026, 1, 1), ends_on=date(2027, 1, 1))
        db.add(coh)
        db.flush()
        for pid in h.seed["people"][:3]:
            db.add(m.ProgrammeMembership(department_id=dept_id, person_id=pid, programme_id=prog.id,
                                         starts_on=date(2026, 1, 1), ends_on=date(2027, 1, 1)))
            db.add(m.Rotation(department_id=dept_id, person_id=pid, cohort_id=coh.id,
                              rotation_type_id=rt.id, service_id=service_id,
                              starts_on=date(2026, 10, 1), ends_on=date(2026, 11, 1)))

    with transaction(engine) as db:
        board, board_sqls = _count_sql(engine, lambda: training.board(db, coord, date(2026, 10, 1), date(2026, 12, 1)))
        taken, taken_sqls = _count_sql(engine, lambda: training._taken(db, coord, h.seed["people"][:3]))

    assert len(board["rotations"]) == 3
    assert board["names"]["cohorts"][coh.id] == "Perf Cohort"
    assert board["names"]["rotation_types"][rt.id] == "Perf RotType"
    assert board["choices"]["rotation_types"][rt.id] == "Perf RotType"
    assert len(board_sqls) <= 15, f"Expected <=15 SQL on training.board, got {len(board_sqls)}"
    assert len(taken_sqls) == 1, f"Expected 1 SQL on training._taken (no rotation_attachments), got {len(taken_sqls)}"
    assert sum(len(spans) for spans in taken.values()) == 3
