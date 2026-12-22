"""Regression tests for notification source ownership, occurrence visibility, and revision guards."""
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update
from sqlalchemy.sql.dml import Update

from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import announcements
from tests.outbox_support import dispatch_batch_after_undo


def _announcement(h, name="Synthetic guarded notice", *, importance="normal"):
    row = h.configure("department_content", {
        "kind": "announcement",
        "name": name,
        "description": "Synthetic announcement body",
        "importance": importance,
        "starts_on": "2020-01-01",
        "active": True,
        "audience": {"everyone": True},
        "notify": True,
    })["record"]
    with transaction(h.app.state.engine, write=True) as db:
        dispatch_batch_after_undo(db)
    return row


def _note_state(h, note_id):
    with transaction(h.app.state.engine) as db:
        note = db.get(m.Notification, note_id)
        return (note.revision, note.read_at, note.acknowledged_at)


def test_mismatched_notification_source_is_hidden_and_unreadable(h):
    first = _announcement(h, "Synthetic notice A")
    second = _announcement(h, "Synthetic notice B")
    staff_id = h.seed["identities"]["staff"]
    with transaction(h.app.state.engine, write=True) as db:
        note = db.scalar(select(m.Notification).where(
            m.Notification.identity_id == staff_id, m.Notification.source_id == first["id"]))
        assert note is not None
        note_id, note_rev = note.id, note.revision
        # Tamper source_id so it disagrees with the outbox envelope's content_id.
        note.source_id = second["id"]

    listed = h.get("staff", "/api/notifications")
    listed_ids = {item["id"] for item in listed["notifications"]}
    assert note_id not in listed_ids
    assert listed["total"] == len(listed["notifications"])
    h.command("staff", "notification.ack", {"reason": "Synthetic forged read"}, note_id, note_rev, status=404)


def test_announcement_deliver_and_recover_reject_mismatched_outbox_source(h):
    first = _announcement(h, "Synthetic deliver A")
    second = _announcement(h, "Synthetic deliver B")
    staff_id = h.seed["identities"]["staff"]
    with transaction(h.app.state.engine, write=True) as db:
        row_a = db.get(m.DepartmentContent, first["id"])
        row_b = db.get(m.DepartmentContent, second["id"])
        event_b = db.get(m.Outbox, row_b.sent_outbox_id)
        assert event_b is not None
        # _deliver refuses an outbox event belonging to another announcement.
        assert announcements._deliver(db, row_a, event_b, {staff_id}) == 0

        # _recover_delivery ignores notifications whose source_id disagrees with the envelope.
        note_a = db.scalar(select(m.Notification).where(
            m.Notification.identity_id == staff_id, m.Notification.source_id == first["id"]))
        assert note_a is not None
        note_a.source_id = second["id"]
        row_a.sent_outbox_id = None
        row_a.receipts_checked_on = None
        db.flush()
        # Other recipients' consistent copies may still exist; ensure corrupted copy is never adopted.
        db.execute(update(m.Notification).where(m.Notification.outbox_id == note_a.outbox_id)
                   .values(source_id=second["id"]))
        assert announcements._recover_delivery(db, row_a) == 0


def test_undo_rejects_lost_update_without_restoring_any_row(h):
    row = _announcement(h, "Synthetic stale undo notice")
    staff_id = h.seed["identities"]["staff"]
    with transaction(h.app.state.engine) as db:
        note = db.scalar(select(m.Notification).where(
            m.Notification.identity_id == staff_id, m.Notification.source_id == row["id"]))
        assert note is not None
        note_id = note.id

    marked = h.command("staff", "notification.ack_all", {"reason": "Synthetic stale undo"})
    assert marked["undo"] is not None

    # Simulate a concurrent update advancing the notification's revision before Undo runs.
    with transaction(h.app.state.engine, write=True) as db:
        note = db.get(m.Notification, note_id)
        note.revision += 1
        note.acknowledged_at = m.now()

    before = _note_state(h, note_id)
    refused = h.command("staff", "notification.unack", marked["undo"]["payload"], status=409)
    assert refused["error"]["code"] == "STALE_REVISION"
    assert _note_state(h, note_id) == before


def test_ack_all_rejects_concurrent_revision_change_without_partial_write(h, monkeypatch):
    row = _announcement(h, "Synthetic concurrent ack_all notice")
    staff_id = h.seed["identities"]["staff"]
    with transaction(h.app.state.engine) as db:
        note = db.scalar(select(m.Notification).where(
            m.Notification.identity_id == staff_id, m.Notification.source_id == row["id"]))
        receipt = db.scalar(select(m.AnnouncementReceipt).where(
            m.AnnouncementReceipt.content_id == row["id"], m.AnnouncementReceipt.identity_id == staff_id))
        assert note is not None and receipt is not None
        note_id, receipt_id = note.id, receipt.id

    from apps.api.services import notifications as svc
    original_execute = None
    bumped = {"done": False}

    with transaction(h.app.state.engine, write=True) as db:
        actor = SimpleNamespace(
            identity_id=staff_id,
            department_id=h.seed["department_id"],
            organisation_id=h.seed["organisation_id"],
            roles=("staff",),
            person_id=h.seed["people"][0],
            permits=lambda *r: "staff" in r,
        )
        original_execute = db.execute

        def racing_execute(statement, *args, **kwargs):
            # Right before the UPDATE on Notification runs, bump its revision out from under it.
            if not bumped["done"] and isinstance(statement, Update) and statement.table.name == m.Notification.__tablename__:
                bumped["done"] = True
                original_execute(update(m.Notification).where(m.Notification.id == note_id)
                                 .values(revision=m.Notification.revision + 1))
            return original_execute(statement, *args, **kwargs)

        monkeypatch.setattr(db, "execute", racing_execute)
        from packages.contracts import schemas as s
        cmd = s.Command(kind="notification.ack_all", payload={"reason": "Synthetic racing ack_all"})
        db.info["receipt_id"] = "synthetic-race-receipt"
        with pytest.raises(Problem) as exc_info:
            with db.begin_nested():
                svc.command(db, actor, cmd)
        assert exc_info.value.code == "STALE_REVISION"
        assert exc_info.value.status == 409

        # Receipt must also remain untouched because the transaction rolled back.
        fresh_receipt = db.get(m.AnnouncementReceipt, receipt_id)
        assert fresh_receipt.read_at is None


def test_notification_scope_correlates_event_occurrence_subquery_on_postgresql(h):
    """EventOccurrence scalar subquery in _scope must correlate to outer outbox/notifications."""
    from sqlalchemy.dialects import postgresql
    from apps.api.services import notifications as svc

    previous = h.settings.publish_test_people_only
    object.__setattr__(h.settings, "publish_test_people_only", True)
    h.app.state.engine.update_execution_options(rota_write_settings=h.settings)
    try:
        with transaction(h.app.state.engine) as db:
            actor = SimpleNamespace(
                identity_id=h.seed["identities"]["staff"],
                department_id=h.seed["department_id"],
                organisation_id=h.seed["organisation_id"],
                roles=frozenset({"staff"}),
            )
            query = select(m.Notification.id).join(m.Outbox, m.Outbox.id == m.Notification.outbox_id).where(
                *svc._scope(db, actor))
            sql = str(query.compile(dialect=postgresql.dialect()))
            from_lines = [line.strip() for line in sql.splitlines() if "FROM " in line]
            occurrence_froms = [line for line in from_lines if "event_occurrences" in line]
            assert occurrence_froms
            for line in occurrence_froms:
                assert "outbox" not in line and "notifications" not in line, line
    finally:
        object.__setattr__(h.settings, "publish_test_people_only", previous)
        h.app.state.engine.update_execution_options(rota_write_settings=h.settings)


def test_link_announcement_and_routine_source_kind_keep_source_guards_intact(h):
    other = _announcement(h, "Synthetic unrelated notice")
    link = h.configure("department_content", {
        "kind": "link",
        "name": "Synthetic guarded link",
        "url": "https://example.org/guarded-link",
        "description": "Synthetic link body",
        "starts_on": "2020-01-01",
        "active": True,
        "audience": {"roles": ["staff"]},
        "notify": True,
    })["record"]
    with transaction(h.app.state.engine, write=True) as db:
        dispatch_batch_after_undo(db)

    staff_id = h.seed["identities"]["staff"]
    listed = {item["source_id"]: item for item in h.get("staff", "/api/notifications")["notifications"]}
    assert link["id"] in listed
    link_note_id, link_note_rev = listed[link["id"]]["id"], listed[link["id"]]["revision"]

    with transaction(h.app.state.engine, write=True) as db:
        # Tampering a link announcement's source_id still hides it and blocks reading.
        db.get(m.Notification, link_note_id).source_id = other["id"]
        # Routine copy with a non-receipt source_kind and no source_id stays visible;
        # tampered routine copies (non-null source_id, receipt source_kind, or dangling event_id) stay hidden.
        routine_outbox = m.Outbox(department_id=h.seed["department_id"], event_key=m.uid(),
                                  kind="publication", payload={})
        forged_event_outbox = m.Outbox(department_id=h.seed["department_id"], event_key=m.uid(),
                                       kind="event.reminder", payload={"event_id": m.uid()})
        db.add_all([routine_outbox, forged_event_outbox])
        db.flush()
        valid_routine = m.Notification(outbox_id=routine_outbox.id, identity_id=staff_id,
                                       title="Synthetic routine publication", message="Allowed",
                                       source_kind="publication", source_id=None)
        forged_event = m.Notification(outbox_id=forged_event_outbox.id, identity_id=staff_id,
                                      title="Synthetic dangling event", message="Blocked")
        db.add_all([valid_routine, forged_event])
        db.flush()
        valid_routine_id, forged_event_id = valid_routine.id, forged_event.id

        forged_ids = []
        for bad_kind, bad_source in (("publication", other["id"]), ("department_content", None), ("event", None)):
            extra = m.Outbox(department_id=h.seed["department_id"], event_key=m.uid(),
                             kind="publication", payload={})
            db.add(extra)
            db.flush()
            note = m.Notification(outbox_id=extra.id, identity_id=staff_id,
                                  title="Synthetic tampered routine", message="Blocked",
                                  source_kind=bad_kind, source_id=bad_source)
            db.add(note)
            db.flush()
            forged_ids.append(note.id)

    listed_ids = {item["id"] for item in h.get("staff", "/api/notifications")["notifications"]}
    assert valid_routine_id in listed_ids
    assert link_note_id not in listed_ids
    assert forged_event_id not in listed_ids
    assert not (set(forged_ids) & listed_ids)
    h.command("staff", "notification.ack", {"reason": "Synthetic forged link read"},
              link_note_id, link_note_rev, status=404)
