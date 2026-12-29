"""Verified expand-only composite indexes for hot multi-tenant read paths (migration 0189)."""
from datetime import date, datetime, timedelta, timezone
import importlib
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, func, insert, inspect, select, text
from sqlalchemy.schema import CreateIndex

from apps.api import models as m
from apps.api.services import availability
from migrations import safety


MIGRATION = importlib.import_module("migrations.versions.0189_hot_path_read_indexes")

EXPECTED_INDEXES = {
    "ix_requests_department_status_start": (
        m.RequestRecord.__table__,
        ("department_id", "status", "start", "id"),
    ),
    "ix_requests_department_person_status_end": (
        m.RequestRecord.__table__,
        ("department_id", "person_id", "status", "end"),
    ),
    "ix_role_bindings_department_role_live": (
        m.RoleBinding.__table__,
        ("department_id", "role", "revoked", "starts_on", "ends_on", "identity_id"),
    ),
    "ix_swap_requests_department_status_expires": (
        m.SwapRequest.__table__,
        ("department_id", "status", "expires_at", "id"),
    ),
    "ix_scheduling_facts_department_person_status": (
        m.SchedulingFact.__table__,
        ("department_id", "person_id", "status"),
    ),
    "ix_staff_wishes_department_status_days": (
        m.StaffWish.__table__,
        ("department_id", "status", "first_day", "id"),
    ),
    "ix_staff_wishes_department_person_status_days": (
        m.StaffWish.__table__,
        ("department_id", "person_id", "status", "first_day", "outcome", "id"),
    ),
    "ix_availability_patterns_department_status_starts": (
        m.AvailabilityPattern.__table__,
        ("department_id", "status", "starts_on", "id"),
    ),
    "ix_audit_events_department_action_at": (
        m.AuditEvent.__table__,
        ("department_id", "action", "created_at", "target_id"),
    ),
}


def test_hot_path_read_indexes_match_models_and_migration(monkeypatch):
    graph = ScriptDirectory("migrations")
    head, = graph.get_heads()
    assert MIGRATION.revision in {r.revision for r in graph.iterate_revisions(head, "base")}
    assert MIGRATION.down_revision == "0188_org_compliance_floors"
    path = Path(MIGRATION.__file__)
    assert not safety.declaration_errors(path)
    assert safety.analyze(path)["class"] == "additive"
    assert not safety.needs_confirmation(path)

    recorded = {}
    monkeypatch.setattr(
        MIGRATION.op,
        "create_index",
        lambda name, table, columns, **kw: recorded.update({name: (table, tuple(columns), kw)}),
    )
    MIGRATION.upgrade()
    assert set(recorded) == set(EXPECTED_INDEXES)

    model_indexes = {
        index.name: index
        for table, _ in EXPECTED_INDEXES.values()
        for index in table.indexes
    }
    assert set(EXPECTED_INDEXES) <= set(model_indexes)
    for name, (table, columns) in EXPECTED_INDEXES.items():
        assert recorded[name] == (table.name, columns, {})
        index = model_indexes[name]
        assert index.table.name == table.name
        assert tuple(col.name for col in index.columns) == columns
        assert name in str(CreateIndex(index).compile())


def test_migration_0189_upgrade_is_additive_and_creates_all_indexes(h):
    """Dropping and re-running migration 0189 keeps retained rows unchanged and restores every index."""
    indexes = list({
        index.name: index
        for table, _ in EXPECTED_INDEXES.values()
        for index in table.indexes
        if index.name in EXPECTED_INDEXES
    }.values())
    assert {index.name for index in indexes} == set(EXPECTED_INDEXES)

    with h.app.state.engine.begin() as db:
        event_id = "synthetic-retained-0189"
        db.execute(
            insert(m.AuditEvent).values(
                id=event_id,
                department_id=h.seed["department_id"],
                actor_id=h.seed["identities"]["admin"],
                action="synthetic.retained",
                reason="Retained synthetic evidence",
                detail={},
                correlation_id="synthetic",
            )
        )

        def snapshot():
            return {
                table.name: db.execute(select(table).order_by(table.c.id)).all()
                for table in (m.AuditEvent.__table__, m.RoleBinding.__table__)
            }

        before = snapshot()
        for index in indexes:
            index.drop(db)
        with Operations.context(MigrationContext.configure(db)):
            MIGRATION.upgrade()
        retained = snapshot()
        assert retained == before
        assert event_id in {row.id for row in retained["audit_events"]}
        present = {
            idx["name"]
            for table, _ in EXPECTED_INDEXES.values()
            for idx in inspect(db).get_indexes(table.name)
        }
        assert set(EXPECTED_INDEXES) <= present


def _explain_and_steps(conn, sql):
    plan = [row[-1] for row in conn.execute(text("EXPLAIN QUERY PLAN " + sql))]
    steps = []
    raw = conn.connection.driver_connection
    raw.set_progress_handler(lambda: steps.append(1), 10)
    try:
        conn.execute(text(sql)).all()
    finally:
        raw.set_progress_handler(None, 0)
    return " ; ".join(plan), len(steps) * 10


def test_hot_path_read_indexes_improve_explain_plans_and_eliminate_scans():
    engine = create_engine("sqlite:///:memory:")
    m.Base.metadata.create_all(engine)
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    today = date(2026, 6, 1)

    with engine.begin() as conn:
        conn.execute(insert(m.Organisation), [{"id": f"org-{i}", "name": f"Org {i}"} for i in range(2)])
        conn.execute(
            insert(m.Department),
            [{"id": f"dept-{i}", "organisation_id": f"org-{i // 2}", "name": f"Dept {i}"} for i in range(4)],
        )
        conn.execute(
            insert(m.Person),
            [{"id": f"p-{i}", "organisation_id": "org-0", "display_name": f"Person {i}"} for i in range(13)],
        )
        conn.execute(
            insert(m.Identity),
            [
                {"id": f"id-{i}", "issuer": "test", "subject": f"sub-{i}", "display_name": f"User {i}", "person_id": f"p-{i}"}
                for i in range(13)
            ],
        )
        conn.execute(insert(m.LocationType), [{"id": "lt-0", "department_id": "dept-0", "name": "LT", "starts_on": today}])
        conn.execute(
            insert(m.Location),
            [{"id": "loc-0", "department_id": "dept-0", "location_type_id": "lt-0", "name": "Loc", "starts_on": today}],
        )
        conn.execute(
            insert(m.AssignmentType),
            [{"id": "at-0", "department_id": "dept-0", "name": "Duty", "definition": {}, "starts_on": today}],
        )
        conn.execute(
            insert(m.Workspace),
            [
                {
                    "id": "ws-0",
                    "department_id": "dept-0",
                    "name": "WS",
                    "starts_on": today,
                    "ends_on": today + timedelta(days=30),
                    "created_by": "id-0",
                    "last_edited_by": "id-0",
                }
            ],
        )
        conn.execute(
            insert(m.Publication),
            [
                {
                    "id": "pub-0",
                    "department_id": "dept-0",
                    "workspace_id": "ws-0",
                    "sequence": 1,
                    "starts_on": today,
                    "ends_on": today + timedelta(days=30),
                    "snapshot": {},
                    "validation": {},
                    "fingerprint": "fp",
                    "published_by": "id-0",
                    "current": True,
                }
            ],
        )
        conn.execute(
            insert(m.Shift),
            [
                {
                    "id": f"sh-{i}",
                    "workspace_id": "ws-0",
                    "assignment_type_id": "at-0",
                    "type_revision": 1,
                    "type_snapshot": {},
                    "location_id": "loc-0",
                    "start": now + timedelta(days=(i % 500) - 480),
                    "end": now + timedelta(days=(i % 500) - 480, hours=8),
                }
                for i in range(2500)
            ],
        )
        conn.execute(
            insert(m.Assignment),
            [
                {
                    "id": f"asg-{i:05d}",
                    "shift_id": f"sh-{i}",
                    "person_id": f"p-{i // 500}",
                    "start": now + timedelta(days=(i % 500) - 480),
                    "end": now + timedelta(days=(i % 500) - 480, hours=8),
                }
                for i in range(2500)
            ],
        )
        conn.execute(
            insert(m.RequestRecord),
            [
                {
                    "id": f"req-{i:05d}",
                    "department_id": f"dept-{i % 4}",
                    "person_id": f"p-{i % 13}",
                    "kind": "leave",
                    "start": now + timedelta(days=(i % 365) - 180),
                    "end": now + timedelta(days=(i % 365) - 179),
                    "private_reason": "synthetic",
                    "status": "submitted" if i % 50 == 0 else "approved",
                    "created_by": "id-0",
                }
                for i in range(3000)
            ],
        )
        roles = ["staff", "staff", "staff", "staff", "coordinator", "approver", "admin", "programme_lead"]
        conn.execute(
            insert(m.RoleBinding),
            [
                {
                    "id": f"rb-{i:05d}",
                    "department_id": f"dept-{i % 4}",
                    "identity_id": f"id-{i % 13}",
                    "role": roles[i % len(roles)],
                    "revoked": (i % 3 != 0),
                    "starts_on": today - timedelta(days=100),
                    "ends_on": None if i % 2 == 0 else today + timedelta(days=30),
                }
                for i in range(2000)
            ],
        )
        swap_statuses = ["published"] * 20 + ["withdrawn"] * 10 + ["rejected"] * 10 + ["offered", "accepted"]
        conn.execute(
            insert(m.SwapRequest),
            [
                {
                    "id": f"sw-{i:05d}",
                    "department_id": f"dept-{i % 4}",
                    "publication_id": "pub-0",
                    "proposer_id": "id-0",
                    "proposer_person_id": "p-0",
                    "recipient_person_id": "p-1",
                    "recipient_id": "id-1",
                    "first_assignment_id": f"asg-{i % 2500:05d}",
                    "expires_at": now + timedelta(days=(i % 60) - 30),
                    "status": swap_statuses[i % len(swap_statuses)],
                    "reason": "synthetic",
                }
                for i in range(2500)
            ],
        )
        sf_statuses = ["retired"] * 17 + ["declined", "active", "proposed"]
        conn.execute(
            insert(m.SchedulingFact),
            [
                {
                    "id": f"sf-{i:05d}",
                    "department_id": f"dept-{i % 4}",
                    "kind": "workload",
                    "person_id": f"p-{i % 13}",
                    "status": sf_statuses[i % 20],
                    "starts_on": None if i % 7 == 0 else today + timedelta(days=(i % 365) - 180),
                    "ends_on": None if i % 3 == 0 else today + timedelta(days=(i % 365) - 150),
                    "proposed_by": "id-0",
                    "reason": "synthetic",
                    "data": {},
                }
                for i in range(3000)
            ],
        )
        conn.execute(
            insert(m.StaffWish),
            [
                {
                    "id": f"w-{i:05d}",
                    "department_id": f"dept-{i % 4}",
                    "person_id": f"p-{i % 13}",
                    "first_day": today + timedelta(days=(i % 365) - 180),
                    "last_day": today + timedelta(days=(i % 365) - 179),
                    "kind": "prefer_off",
                    "points": 1,
                    "status": "open" if i % 11 == 0 else "withdrawn",
                    "outcome": None if i % 23 == 0 else "granted",
                    "created_by": "id-0",
                }
                for i in range(3000)
            ],
        )
        ap_statuses = ["ended"] * 17 + ["declined", "active", "proposed"]
        conn.execute(
            insert(m.AvailabilityPattern),
            [
                {
                    "id": f"ap-{i:05d}",
                    "department_id": f"dept-{i % 4}",
                    "person_id": f"p-{i % 13}",
                    "weekdays": [0],
                    "start_time": "08:00",
                    "end_time": "12:00",
                    "starts_on": today + timedelta(days=(i % 365) - 180),
                    "ends_on": None,
                    "status": ap_statuses[i % 20],
                    "created_by": "id-0",
                }
                for i in range(3000)
            ],
        )
        conn.execute(
            insert(m.AuditEvent),
            [
                {
                    "id": f"ae-{i:05d}",
                    "department_id": f"dept-{i % 4}",
                    "actor_id": f"id-{i % 13}",
                    "action": "organisation.update" if i % 251 == 0 else "shift.update",
                    "target_id": f"tgt-{i % 101}",
                    "reason": "synthetic",
                    "detail": {},
                    "correlation_id": "synthetic",
                    "created_at": now - timedelta(minutes=i),
                }
                for i in range(8000)
            ],
        )

        # Target hot-path queries paired with the index they must use and whether ORDER BY temp B-tree must disappear.
        target_queries = {
            "ix_requests_department_status_start": (
                "SELECT id FROM requests WHERE department_id = 'dept-0' AND status = 'submitted' "
                "ORDER BY start, id LIMIT 2",
                True,
                3.0,
            ),
            "ix_requests_department_person_status_end": (
                "SELECT id FROM requests WHERE department_id = 'dept-0' AND person_id = 'p-0' "
                "AND status = 'approved' AND \"end\" > '2026-06-01 12:00:00'",
                False,
                2.0,
            ),
            "ix_role_bindings_department_role_live": (
                "SELECT identity_id FROM role_bindings WHERE department_id = 'dept-0' "
                "AND role IN ('approver', 'programme_lead', 'admin') AND revoked = 0 "
                "AND starts_on <= '2026-06-01' AND (ends_on IS NULL OR ends_on > '2026-06-01')",
                False,
                3.0,
            ),
            "ix_swap_requests_department_status_expires": (
                "SELECT id FROM swap_requests WHERE department_id = 'dept-0' AND status = 'offered' "
                "AND expires_at > '2026-06-01 12:00:00'",
                False,
                3.0,
            ),
            "ix_scheduling_facts_department_person_status": (
                "SELECT id FROM scheduling_facts WHERE department_id = 'dept-0' "
                "AND person_id = 'p-0' AND status IN ('active', 'proposed')",
                False,
                3.0,
            ),
            "ix_staff_wishes_department_status_days": (
                "SELECT id FROM staff_wishes WHERE department_id = 'dept-0' "
                "AND status = 'open' AND first_day < '2026-07-01' ORDER BY first_day",
                True,
                3.0,
            ),
            "ix_staff_wishes_department_person_status_days": (
                "SELECT id FROM staff_wishes WHERE department_id = 'dept-0' "
                "AND person_id = 'p-0' AND status = 'open' AND first_day < '2026-07-01' ORDER BY first_day",
                True,
                3.0,
            ),
            "ix_availability_patterns_department_status_starts": (
                "SELECT count(*) FROM availability_patterns WHERE department_id = 'dept-0' "
                "AND status = 'proposed'",
                False,
                3.0,
            ),
            "ix_audit_events_department_action_at": (
                "SELECT id FROM audit_events WHERE department_id = 'dept-0' "
                "AND action = 'organisation.update' ORDER BY created_at DESC LIMIT 50",
                True,
                3.0,
            ),
        }

        indexes = list({
            index.name: index
            for table, _ in EXPECTED_INDEXES.values()
            for index in table.indexes
            if index.name in EXPECTED_INDEXES
        }.values())
        assert {index.name for index in indexes} == set(EXPECTED_INDEXES)
        for index in indexes:
            index.drop(conn)
        conn.execute(text("ANALYZE"))
        before = {name: _explain_and_steps(conn, sql) for name, (sql, _, _) in target_queries.items()}

        with Operations.context(MigrationContext.configure(conn)):
            MIGRATION.upgrade()
        conn.execute(text("ANALYZE"))
        after = {name: _explain_and_steps(conn, sql) for name, (sql, _, _) in target_queries.items()}

        for index_name, (_, no_temp_sort, min_speedup) in target_queries.items():
            before_plan, before_steps = before[index_name]
            after_plan, after_steps = after[index_name]
            assert "SCAN " not in after_plan, (index_name, after_plan)
            assert index_name in after_plan, (index_name, before_plan, after_plan)
            if no_temp_sort:
                assert "USE TEMP B-TREE FOR ORDER BY" not in after_plan, (index_name, after_plan)
            assert after_steps * min_speedup < before_steps, (
                index_name, before_steps, after_steps, before_plan, after_plan
            )
    engine.dispose()


def test_migration_0189_keeps_home_overlap_join_bounded_without_analyze():
    """Migration 0189 must never flip Home's draft overlap join onto persisted history or department-wide request scans."""
    engine = create_engine("sqlite:///:memory:")
    m.Base.metadata.create_all(engine)
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    today = date(2026, 6, 1)
    start = datetime(2026, 10, 6, 6, tzinfo=timezone.utc)

    with engine.begin() as conn:
        # Recreate 0189 indexes after pre-existing indexes so SQLite sees the exact Alembic LIFO order.
        for name in EXPECTED_INDEXES:
            conn.execute(text(f"DROP INDEX {name}"))
        with Operations.context(MigrationContext.configure(conn)):
            MIGRATION.upgrade()

        conn.execute(insert(m.Organisation), [{"id": "org-0", "name": "Org 0"}])
        conn.execute(insert(m.Department), [{"id": "dept-0", "organisation_id": "org-0", "name": "Dept 0"}])
        conn.execute(
            insert(m.Person),
            [{"id": f"p-{i}", "organisation_id": "org-0", "display_name": f"Person {i}"} for i in range(50)],
        )
        conn.execute(
            insert(m.Identity),
            [{"id": "id-0", "issuer": "test", "subject": "sub-0", "display_name": "User 0", "person_id": "p-0"}],
        )
        conn.execute(insert(m.LocationType), [{"id": "lt-0", "department_id": "dept-0", "name": "LT", "starts_on": today}])
        conn.execute(
            insert(m.Location),
            [{"id": "loc-0", "department_id": "dept-0", "location_type_id": "lt-0", "name": "Loc", "starts_on": today}],
        )
        conn.execute(
            insert(m.AssignmentType),
            [{"id": "at-0", "department_id": "dept-0", "name": "Duty", "definition": {}, "starts_on": today}],
        )
        conn.execute(
            insert(m.Workspace),
            [
                {
                    "id": "ws-draft",
                    "department_id": "dept-0",
                    "name": "Live draft",
                    "starts_on": date(2026, 10, 1),
                    "ends_on": date(2026, 11, 1),
                    "status": "draft",
                    "created_by": "id-0",
                    "last_edited_by": "id-0",
                },
                {
                    "id": "ws-hist",
                    "department_id": "dept-0",
                    "name": "Retained history",
                    "starts_on": date(2025, 10, 1),
                    "ends_on": date(2025, 11, 1),
                    "status": "published",
                    "created_by": "id-0",
                    "last_edited_by": "id-0",
                },
            ],
        )
        draft_shifts = [
            {
                "id": f"sh-live-{i}",
                "workspace_id": "ws-draft",
                "assignment_type_id": "at-0",
                "type_revision": 1,
                "type_snapshot": {},
                "location_id": "loc-0",
                "start": start,
                "end": start + timedelta(hours=4),
            }
            for i in range(50)
        ]
        hist_shifts = [
            {
                "id": f"sh-h-{i}",
                "workspace_id": "ws-hist",
                "assignment_type_id": "at-0",
                "type_revision": 1,
                "type_snapshot": {},
                "location_id": "loc-0",
                "start": start - timedelta(days=365),
                "end": start - timedelta(days=365) + timedelta(hours=4),
            }
            for i in range(1000)
        ]
        conn.execute(insert(m.Shift), draft_shifts + hist_shifts)
        conn.execute(
            insert(m.Assignment),
            [
                {"id": f"asg-d-{i}", "shift_id": s["id"], "person_id": f"p-{i}", "start": s["start"], "end": s["end"]}
                for i, s in enumerate(draft_shifts)
            ]
            + [
                {"id": f"asg-h-{i}", "shift_id": s["id"], "person_id": "p-0", "start": s["start"], "end": s["end"]}
                for i, s in enumerate(hist_shifts)
            ],
        )
        conn.execute(
            insert(m.RequestRecord),
            [
                {
                    "id": f"req-p0-{i}",
                    "department_id": "dept-0",
                    "person_id": "p-0",
                    "kind": "leave",
                    "start": start,
                    "end": start + timedelta(hours=4),
                    "status": "approved",
                    "counts_as_unavailable": True,
                    "private_reason": "synthetic",
                    "created_by": "id-0",
                }
                for i in range(200)
            ]
            + [
                {
                    "id": f"req-other-{i}",
                    "department_id": "dept-0",
                    "person_id": f"p-{1 + i % 49}",
                    "kind": "leave",
                    "start": start - timedelta(days=30),
                    "end": start - timedelta(days=29),
                    "status": "approved",
                    "counts_as_unavailable": True,
                    "private_reason": "synthetic",
                    "created_by": "id-0",
                }
                for i in range(1000)
            ],
        )

        A, S, R, W = m.Assignment, m.Shift, m.RequestRecord, m.Workspace
        query = (
            availability.impact_duties("dept-0", R.start, R.end)
            .join(R, R.person_id == A.person_id)
            .where(
                S.workspace_id.in_(["ws-draft"]),
                W.status == "draft",
                R.department_id == "dept-0",
                R.status == "approved",
                R.counts_as_unavailable.is_(True),
                R.end > now,
                A.end > now,
            )
            .with_only_columns(func.count(A.id.distinct()))
        )
        compiled = query.compile(dialect=engine.dialect, compile_kwargs={"literal_binds": True})
        plan, steps = _explain_and_steps(conn, str(compiled))
        assert "ix_shifts_workspace_id" in plan, plan
        assert "ix_assignments_shift_end" in plan, plan
        assert "ix_requests_department_person_status_end" in plan, plan
        assert "ix_requests_department_status_start" not in plan, plan
        assert steps < 50_000, (steps, plan)
    engine.dispose()
