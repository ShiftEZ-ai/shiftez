"""SQL-count and parity regression tests for schedule exports, announcements, notifications, and audience filters."""
from contextlib import contextmanager
from datetime import date, timedelta
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from sqlalchemy import event, inspect, select
from sqlalchemy.orm import defer

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import transaction
from apps.api.serialization import json_value
from apps.api.services import announcements, audiences, notification_audience, notifications, schedule_export
from apps.api.settings import Settings
from packages.contracts import schemas as s
from packages.domain import schedule_export as domain_export


@contextmanager
def capture_sql(engine):
    statements = []

    def before(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", before)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", before)


def _actor(h, role):
    person_id = h.seed["people"][0] if role == "staff" else None
    roles = frozenset({"coordinator", "approver", "admin"}) if role == "coordinator" else frozenset({role})
    return Actor(
        identity_id=h.seed["identities"][role], organisation_id=h.seed["organisation_id"],
        department_id=h.seed["department_id"], person_id=person_id, roles=roles,
        display_name=role.title(), session_id=f"sess-{role}", support_grant_id=None,
    )


def test_schedule_export_skips_unused_validation_and_batches_queries(h):
    person_id = h.seed["people"][0]
    ws = h.workspace("Export speed rota", "2026-10-04", "2026-10-11")
    ws = h.shift(ws, "2026-10-05T08:00:00+02:00", "2026-10-05T12:00:00+02:00", people=[person_id])["workspace"]
    pub_id = h.publish(ws)["publication_id"]
    with transaction(h.app.state.engine) as db:
        pub = db.get(m.Publication, pub_id)
        pub_source = s.ScheduleExportPublished(
            kind="published", id=pub.id, sequence=pub.sequence, current=pub.current, in_force_until=pub.ends_on,
        )

    # Team export of a current publication without include_findings must never load Publication.validation.
    with transaction(h.app.state.engine, write=True) as db, capture_sql(h.app.state.engine) as stmts:
        resp = schedule_export.download(
            db, _actor(h, "coordinator"),
            s.ScheduleExportInput(source=pub_source, format="xlsx", grouping=None), "corr-export-1",
            regions=h.settings.data_regions, live=None,
        )
    assert resp.status_code == 200
    assert not any("publications.validation" in q for q in stmts)
    assert sum("FROM shifts LEFT OUTER JOIN assignments" in q for q in stmts) == 1
    with ZipFile(BytesIO(resp.body)) as zf:
        assert len(ET.fromstring(zf.read("xl/worksheets/sheet1.xml")).findall(".//{*}row")) == 2

    # Special XML / _x005F_ escaping parity in optimized inline-string fast path.
    wb = domain_export._xlsx_workbook([("Check", [["A & <B>\r_x005F_end\x01", 3, 1.5]])], tables=True)
    with ZipFile(BytesIO(wb)) as zf:
        assert ET.fromstring(zf.read("xl/worksheets/sheet1.xml")).find(".//{*}is/{*}t").text == "A & <B>\r_x005F_x005F_end\ufffd"


def test_announcements_simple_audience_and_batched_unreconciled(h):
    dept_id = h.seed["department_id"]
    with transaction(h.app.state.engine, write=True) as db:
        for i in range(5):
            db.add(m.DepartmentContent(
                department_id=dept_id, kind="announcement", name=f"Everyone notice {i}", description="Body",
                active=True, starts_on=date(2026, 10, 1),
                audience={"everyone": True} if i < 3 else {"roles": ["staff"]},
            ))
        expected_orgs = {h.seed["organisation_id"]}
        for i in range(12):
            org = m.Organisation(name=f"Batch Org {i}", timezone="Europe/Berlin")
            db.add(org)
            db.flush()
            dept = m.Department(organisation_id=org.id, name=f"Batch Dept {i}")
            db.add(dept)
            db.flush()
            db.add(m.DepartmentContent(
                department_id=dept.id, kind="announcement", name=f"Org Notice {i}",
                active=True, starts_on=date(2026, 10, 1), audience={"everyone": True},
            ))
            expected_orgs.add(org.id)

    # 1) unreconciled() runs constant <= 2 SQL queries across 13 organisations.
    with transaction(h.app.state.engine) as db, capture_sql(h.app.state.engine) as stmts:
        found_orgs = announcements.unreconciled(db)
    assert expected_orgs <= found_orgs and len(stmts) <= 2

    # 2) counts() on simple audiences skips profile_context / memberships / tags and matches audiences.recipients.
    with transaction(h.app.state.engine) as db:
        rows = list(db.scalars(select(m.DepartmentContent).where(
            m.DepartmentContent.department_id == dept_id, m.DepartmentContent.kind == "announcement")))
        with capture_sql(h.app.state.engine) as stmts:
            counted = announcements.counts(db, _actor(h, "coordinator"), rows)
        day = date(2026, 10, 3)
        full_ctx = audiences.recipient_context(db, dept_id, day)
        for row in rows:
            assert counted[row.id]["audience"] == len(audiences.recipients(db, dept_id, row.audience, day, context=full_ctx))
    assert not any("FROM memberships" in q or "FROM tags" in q for q in stmts) and len(stmts) <= 6

    # 3) mark_read() on everyone announcements skips audiences.viewer profile queries.
    with transaction(h.app.state.engine, write=True) as db:
        everyone_rows = [r for r in db.scalars(select(m.DepartmentContent).where(
            m.DepartmentContent.department_id == dept_id, m.DepartmentContent.kind == "announcement"))
            if (r.audience or {}).get("everyone")]
        with capture_sql(h.app.state.engine) as stmts:
            marked = announcements.mark_read(db, _actor(h, "staff"), everyone_rows)
    assert len(marked) == len(everyone_rows)
    assert not any("FROM memberships" in q or "FROM eligibilities" in q or "FROM tags" in q for q in stmts)


def test_notifications_and_audience_batching_and_cache(h):
    dept_id, org_id, coord_id = h.seed["department_id"], h.seed["organisation_id"], h.seed["identities"]["coordinator"]
    with transaction(h.app.state.engine, write=True) as db:
        person = m.Person(organisation_id=org_id, display_name="Non-Test Staff")
        db.add(person)
        db.flush()
        ident = m.Identity(
            issuer="local-development", subject="non_test_inbox_staff",
            display_name="Non-Test Staff", person_id=person.id, password_hash="!",
        )
        db.add(ident)
        db.flush()
        db.add(m.RoleBinding(department_id=dept_id, identity_id=ident.id, role="staff", starts_on=date(2020, 1, 1)))
        for i in range(40):
            ob = m.Outbox(department_id=dept_id, event_key=f"batch-inbox:{i}", kind="swap", payload={})
            db.add(ob)
            db.flush()
            db.add(m.Notification(
                outbox_id=ob.id, identity_id=ident.id, title=f"Inbox item {i}", message="Details",
                read_at=None if i < 25 else m.now() - timedelta(seconds=i),
            ))
        staff_actor = Actor(
            identity_id=ident.id, organisation_id=org_id, department_id=dept_id, person_id=person.id,
            roles=frozenset({"staff"}), display_name="Non-Test Staff", session_id="sess-nt", support_grant_id=None,
        )

    test_only_engine = h.app.state.engine.execution_options(rota_write_settings=Settings(publish_test_people_only=True))
    # 1) source_visibility queries viewer test_classifications at most once per transaction; offset>=total skips _rows.
    with transaction(test_only_engine) as db:
        with capture_sql(test_only_engine) as stmts:
            page = notifications.list_all(db, staff_actor, limit=20, offset=0)
        with capture_sql(test_only_engine) as empty_stmts:
            empty = notifications.list_all(db, staff_actor, limit=20, offset=500)
    assert page["total"] == 40 and len(page["notifications"]) == 20
    assert empty["notifications"] == [] and empty["total"] == 40
    all_stmts = [" ".join(q.split()) for q in stmts + empty_stmts]
    assert sum(q.startswith("SELECT identities.id FROM identities WHERE identities.id IN")
               and "test_classifications" in q for q in all_stmts) == 1
    assert len(empty_stmts) <= 2

    # 2) ack_all + unack on 40 mixed-timestamp notifications runs bounded O(1) SQL and restores exact timestamps.
    with transaction(h.app.state.engine, write=True) as db:
        receipt_id = m.uid()
        db.info["receipt_id"] = receipt_id
        ack_res = notifications.command(
            db, staff_actor, type("Cmd", (), {"kind": "notification.ack_all", "payload": {"reason": "All read"}})(),
        )
        assert ack_res["read"] == 40
        db.add(m.CommandReceipt(
            id=receipt_id, department_id=dept_id, actor_id=staff_actor.identity_id,
            command_kind="notification.ack_all", required_roles=["staff"],
            key=f"unack-speed-{receipt_id}", payload_hash="hash", result=json_value(ack_res),
        ))
        db.flush()
        with capture_sql(h.app.state.engine) as unack_stmts:
            restored = notifications.unack(
                db, staff_actor,
                s.NotificationUnack(notification_ids=ack_res["notification_ids"], undo_of=receipt_id, reason="Undo"),
            )
    assert restored["unread"] == 25 and restored["unread_total"] == 25 and len(unack_stmts) <= 10

    # 3) notification_audience.preview keeps Publication.snapshot unloaded and batches filter_recipients sources.
    ws = h.workspace("Audience rota", "2026-10-04", "2026-10-11")
    ws = h.shift(ws, "2026-10-05T08:00:00+02:00", "2026-10-05T12:00:00+02:00", people=[h.seed["people"][0]])["workspace"]
    pub_id = h.publish(ws)["publication_id"]
    with transaction(h.app.state.engine) as db:
        pub = db.scalar(select(m.Publication).where(m.Publication.id == pub_id)
                        .options(defer(m.Publication.snapshot), defer(m.Publication.validation)))
        with capture_sql(h.app.state.engine) as preview_stmts:
            preview = notification_audience.preview(db, _actor(h, "coordinator"), pub)
        assert "snapshot" in inspect(pub).unloaded and preview["count"] >= 1 and len(preview_stmts) <= 8

    with transaction(test_only_engine) as db, capture_sql(test_only_engine) as filter_stmts:
        ev = type("Ev", (), {
            "id": "ev-batch-1", "department_id": dept_id, "kind": "publication",
            "payload": {"actor_id": coord_id, "publication_id": pub_id, "workspace_id": ws["id"]},
        })()
        assert notification_audience.filter_recipients(db, ev, {staff_actor.identity_id}, audit=False) == set()
    assert len(filter_stmts) <= 5
