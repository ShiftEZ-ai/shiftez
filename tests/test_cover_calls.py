"""The reservation, independent decision and publication are separate boundaries."""
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from io import StringIO
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import swaps
from apps.api.services.test_classification import write_classification
from apps.worker.main import deliver_notifications
from migrations import source_safety
from packages.contracts import schemas as s
from packages.contracts.notification_audiences import NOTIFICATION_AUDIENCES
from packages.domain import generation

from .governance_support import identity, transition
from .test_one_agreed_swap_per_duty import answered, duties
from .test_publish_test_people_guard import enabled
from .test_staff_swaps import (  # noqa: F401
    _w2a_swaps_pg_pool, _w2a_swaps_sqlite_pool, fixed_clock, h, pg, source_pair,
)


def start(h, *, overtime=False):
    publication, assignment, _, _ = source_pair(h)
    result = h.command("coordinator", "cover.start", {"publication_id": publication, "assignment_id": assignment,
                                                "counts_as_overtime": overtime})
    return result["cover_call"]


def respond(h, call, action="take", who="staff_two", status=200, payload=None):
    return h.command(who, f"cover.{action}", payload, call["id"], call["revision"], status=status)


def test_cover_migration_source_proves_additive_without_the_catalogue():
    migration = import_module("migrations.versions.0214_cover_calls")
    proof = source_safety.analyze(Path(migration.__file__))
    assert proof["findings"] == []
    assert proof["class"] == "additive"


@pytest.mark.parametrize("dialect", ["postgresql", "sqlite"])
def test_cover_migration_scopes_reads_writes_and_references_to_the_tenant(dialect):
    migration = import_module("migrations.versions.0214_cover_calls")
    output = StringIO()
    context = MigrationContext.configure(dialect_name=dialect, opts={"as_sql": True, "output_buffer": output})
    with Operations.context(context):
        migration.upgrade()
    sql = " ".join(output.getvalue().split())
    assert "CREATE UNIQUE INDEX uq_cover_calls_open_seat ON cover_calls " \
           "(publication_id, assignment_id) WHERE status != 'stopped';" in sql
    assert "CREATE UNIQUE INDEX uq_cover_invites_taken ON cover_invites (call_id) WHERE state = 'taken';" in sql
    owner = "organisation_id = current_setting('rota.organisation_id', true)"
    for table in ("cover_calls", "cover_invites"):
        assert f"CREATE INDEX ix_{table}_department_id ON {table} (department_id);" in sql
        if dialect == "postgresql":
            assert f"CREATE POLICY organisation_owner ON {table} AS PERMISSIVE FOR ALL " \
                   f"USING ({owner}) WITH CHECK ({owner});" in sql
            assert f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY" in sql
            assert f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY" in sql
    if dialect == "sqlite":
        assert "CREATE POLICY" not in sql and "ROW LEVEL SECURITY" not in sql
    assert sql.count("FOREIGN KEY(organisation_id, department_id) REFERENCES departments (organisation_id, id)") == 2
    assert "FOREIGN KEY(department_id, publication_id) REFERENCES publications (department_id, id)" in sql
    assert "FOREIGN KEY(department_id, call_id) REFERENCES cover_calls (department_id, id)" in sql
    for key in ("seat_person_id", "starter_person_id", "taken_by_person_id", "person_id"):
        assert f"FOREIGN KEY(organisation_id, {key}) REFERENCES people (organisation_id, id)" in sql


def test_only_an_independent_approver_can_approve_and_nobody_publishes(h):
    publication, assignment, _, _ = source_pair(h)
    person = h.seed["people"]
    identity(h, "starter", ["coordinator", "approver"], person[2])
    for name, index in (("same_starter", 2), ("same_taker", 1), ("same_owner", 0)):
        identity(h, name, ["approver"], person[index])
    call = h.command("starter", "cover.start", {"publication_id": publication,
                                                "assignment_id": assignment})["cover_call"]
    assert "invites" not in call
    assert h.get("staff_three", "/api/cover/offers")["offers"] == []
    h.get("staff_three", "/api/cover/calls/" + call["id"], 403)
    offer = h.get("staff_two", "/api/cover/offers")["offers"][0]["call"]
    assert "seat_person_id" not in offer and offer["id"] == call["id"]
    respond(h, call, status=422, payload={"reason": "do not record"})
    reserved = respond(h, call)["cover_call"]
    assert reserved["status"] == "reviewing" and reserved["approval_required"]
    assert not h.get("staff_three", "/api/cover/offers")["offers"]
    for name in ("starter", "same_starter", "same_taker", "same_owner"):
        assert respond(h, reserved, "approve", name, 403)["error"]["code"] == "SELF_APPROVAL"
    decision = respond(h, reserved, "approve", "approver")
    assert decision["approved"] and decision["publication_required"]
    assert decision["cover_call"]["status"] == "approved"
    assert not decision["cover_call"]["approval_required"]
    assert h.command("coordinator", "cover.start", {"publication_id": publication, "assignment_id": assignment},
                     status=409)["error"]["code"] == "COVER_ALREADY_OPEN"
    with transaction(h.app.state.engine) as db:
        assert db.get(m.CoverCall, call["id"]).approved_by == h.seed["identities"]["approver"]
        assert db.get(m.Assignment, call["assignment_id"]).person_id == person[0]
        assert list(db.scalars(select(m.Publication.id))) == [call["publication_id"]]


@pytest.mark.parametrize("approve", [False, True])
def test_recheck_stale_duty_and_overtime_at_each_decision(h, monkeypatch, approve):
    allowed = True
    checks = []

    def authorize(data, shift, person, *, participant, **kwargs):
        checks.append((person, participant["person_id"], participant["overtime"]))
        return allowed

    monkeypatch.setattr(generation, "allocation_overtime_allowed", authorize)
    call = start(h, overtime=True)
    assert call["counts_as_overtime"] and checks
    if approve:
        call = respond(h, call)["cover_call"]
    checks.clear()
    who, action = ("approver", "approve") if approve else ("staff_two", "take")
    allowed = False
    error = respond(h, call, action, who, 409)["error"]
    assert error["code"] == "COVER_NOT_SAFE" and error["details"] is None
    person = h.seed["people"][1]
    assert checks == [(person, person, True)]
    allowed = True
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.CoverCall, call["id"])
        assert row.status == ("reviewing" if approve else "open")
        row.expected_content_hash = "0" * 64
    assert respond(h, call, action, who, 409)["error"]["code"] == "COVER_STALE"


@pytest.mark.parametrize("approve", [False, True])
def test_new_absence_blocks_the_next_step_without_disclosing_the_reason(h, approve):
    call = start(h)
    if approve:
        call = respond(h, call)["cover_call"]
    reason = "Private synthetic absence evidence"
    h.command("coordinator", "availability.record", {"person_id": h.seed["people"][1],
        "start": call["seat_start"], "end": call["seat_end"], "kind": "actual_absence", "private_reason": reason})
    who, action = ("approver", "approve") if approve else ("staff_two", "take")
    refused = respond(h, call, action, who, 409)
    assert refused["error"]["code"] == "COVER_NOT_SAFE"
    assert refused["error"]["details"] is None and reason not in str(refused)


def test_archived_publication_drops_offers_and_blocks_reserve(h):
    call = start(h)
    pub = h.get("coordinator", "/api/publications/" + call["publication_id"])["publication"]
    workspace = h.detail(pub["workspace_id"])["workspace"]
    h.command("coordinator", "workspace.archive", {"reason": "Synthetic archive"},
              workspace["id"], workspace["revision"])
    assert h.get("staff_two", "/api/cover/offers")["offers"] == []
    assert respond(h, call, status=409)["error"]["code"] == "COVER_STALE"


def test_invites_and_refusal_findings_remain_private(h, monkeypatch):
    call = start(h)
    tell = "Private scheduling evidence"
    monkeypatch.setattr(swaps.Eligibility, "recipient",
                        lambda *_: {"eligible": False, "message": tell, "findings": [{"message": tell}]})
    failure = respond(h, call, status=409)["error"]
    assert failure["code"] == "COVER_NOT_SAFE" and failure["details"] is None and tell not in str(failure)
    respond(h, call, "decline")
    assert h.get("staff_two", "/api/cover/offers")["offers"] == []
    assert h.get("coordinator", "/api/cover/calls/" + call["id"])["cover_call"] == call
    assert h.get("approver", "/api/cover/calls")["calls"] == [call]
    with transaction(h.app.state.engine, write=True) as db:
        event = db.scalar(select(m.Outbox).where(m.Outbox.kind == "cover_offer"))
        assert "person_ids" not in event.payload and "identity_ids" not in event.payload
        deliver_notifications(db, event)
        recipients = db.scalars(select(m.Notification.identity_id).where(m.Notification.outbox_id == event.id))
        assert set(recipients) == {h.seed["identities"]["staff_three"]}
    notices = "/api/notifications?kind=cover_offer"
    note, = h.get("staff_three", notices)["notifications"]
    assert note["link"] == {"cover_call_id": call["id"]}
    assert not h.get("staff_two", notices)["notifications"]
    stopped = respond(h, call, "stop", "coordinator", payload={"reason": "Synthetic private reason"})
    assert stopped["cover_call"]["status"] == "stopped"
    assert not h.get("staff_three", notices)["notifications"]
    assert "Synthetic private reason" not in str(h.get("approver", "/api/cover/calls"))


def test_concurrent_reservations_have_one_winner_and_one_review(h):
    call = start(h)
    barrier = Barrier(2)
    names = ["staff_two", "staff_three"]
    for who in names:
        h.client(who)

    def reserve(who):
        barrier.wait()
        return respond(h, call, who=who, status=(200, 409))

    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(reserve, names))
    assert [r["error"]["code"] for r in replies if "error" in r] == ["COVER_TAKEN"]
    winner, = [r["cover_call"]["person_id"] for r in replies if "cover_call" in r]
    with transaction(h.app.state.engine, write=True) as db:
        assert db.get(m.CoverCall, call["id"]).taken_by_person_id == winner
        taken = select(m.CoverInvite.person_id).where(m.CoverInvite.state == "taken")
        assert list(db.scalars(taken)) == [winner]
        event, = db.scalars(select(m.Outbox).where(m.Outbox.kind == "cover_review"))
        deliver_notifications(db, event)
        recipients = set(db.scalars(select(m.Notification.identity_id).where(m.Notification.outbox_id == event.id)))
        assert h.seed["identities"]["approver"] in recipients
        assert h.seed["identities"]["coordinator"] not in recipients


def test_cover_events_share_the_notification_catalogue():
    for event in ("cover_offer", "cover_review"):
        item, = [row for row in s.PWA_NOTIFICATION_EVENTS if row["id"] == event]
        assert item["audience"] == NOTIFICATION_AUDIENCES[event].description


@pytest.mark.parametrize("order", ["cover", "swap", "concurrent"])
@pytest.mark.parametrize("kind", ["give", "exchange"])
def test_cover_and_swap_commit_a_seat_only_once(h, kind, order):
    _check_one_commitment(h, kind, order)


@pytest.mark.postgres
@pytest.mark.parametrize("kind", ["give", "exchange"])
def test_cover_and_swap_share_the_postgres_writer_lock(pg, kind):
    _check_one_commitment(pg, kind, "concurrent")


def _check_one_commitment(h, kind, order):
    pid, seats = duties(h)
    swap = answered(h, "staff", pid, seats, "staff_two", kind)
    owner = "staff" if kind == "give" else "staff_two"
    seat = seats[owner]
    call = h.command("coordinator", "cover.start", {"publication_id": pid, "assignment_id": seat})["cover_call"]
    reserved = respond(h, call, who="staff_three")["cover_call"]
    barrier = Barrier(2)
    h.client("approver")

    def commit(which):
        if order == "concurrent":
            barrier.wait()
        if which == "cover":
            return respond(h, reserved, "approve", "approver", (200, 409))
        return transition(h, swap, "confirm", status=(200, 409))

    if order == "concurrent":
        with ThreadPoolExecutor(max_workers=2) as pool:
            sides = ("cover", "swap")
            results = dict(zip(sides, pool.map(commit, sides), strict=True))
    else:
        results = {side: commit(side) for side in (order, "swap" if order == "cover" else "cover")}
    winner, = [side for side, result in results.items() if "error" not in result]
    assert order in (winner, "concurrent")
    if winner == "cover":
        error = results["swap"]["error"]
        assert error["code"] == "SWAP_DUTY_PROMISED" and error["details"] is None
        assert error["message"] == "This duty is no longer available."
        assert h.get(owner, "/api/swaps/options?assignment_id=" + seat, 409)["error"]["message"] == error["message"]
        assert seat not in {a["assignment_id"] for a in h.get(owner, "/api/swaps/options")["assignments"]}
    else:
        assert results["cover"]["error"]["code"] == "COVER_STALE"
    with transaction(h.app.state.engine) as db:
        assert db.get(m.CoverCall, call["id"]).status == ("approved" if winner == "cover" else "reviewing")
        assert db.get(m.SwapRequest, swap["id"]).status == ("accepted" if winner == "swap" else "counteroffered")
    other = answered(h, "staff_three", pid, seats, "staff", "give")
    assert transition(h, other, "confirm", "staff_three")["swap"]["status"] == "accepted"


def test_inactive_invitee_loses_stored_offer_and_unread_count(h):
    start(h)
    with transaction(h.app.state.engine, write=True) as db:
        deliver_notifications(db, db.scalar(select(m.Outbox).where(m.Outbox.kind == "cover_offer")))
    path = "/api/notifications?kind=cover_offer"
    before = h.get("staff_two", path)
    note, = before["notifications"]
    other = h.get("staff_three", path)
    assert other["total"] == before["total"] == 1
    person = next(p for p in h.get("admin", "/api/catalogues")["people"] if p["id"] == h.seed["people"][1])
    h.command("admin", "catalogue.bulk_update", {"catalogue": "people", "active": False,
        "items": [{"id": person["id"], "revision": person["revision"]}], "reason": "Synthetic departure"})
    after = h.get("staff_two", path)
    assert after["notifications"] == [] and after["total"] == 0
    assert after["unread_total"] == before["unread_total"] - 1
    h.command("staff_two", "notification.ack", {}, note["id"], note["revision"], status=404)
    assert note["id"] not in h.command("staff_two", "notification.ack_all")["notification_ids"]
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Notification, note["id"]).read_at is None
    assert h.get("staff_three", path) == other
    kept, = other["notifications"]
    h.command("staff_three", "notification.ack", {}, kept["id"], kept["revision"])
    assert h.get("staff_three", path)["unread_total"] == other["unread_total"] - 1


@pytest.mark.parametrize("action", ["start", "decline", "take", "approve", "stop"])
def test_cover_receipts_recheck_both_sources(h, action):
    pid, seat, _, _ = source_pair(h)
    starter = identity(h, "starter", ["coordinator"])
    with transaction(h.app.state.engine, write=True) as db:
        publisher = db.get(m.Publication, pid).published_by
        for iid in (publisher, h.seed["identities"]["approver"]):
            write_classification(db, db.get(m.Identity, iid), False)
    args = ("starter", "cover.start", {"publication_id": pid, "assignment_id": seat})
    if action != "start":
        call = h.command(*args)["cover_call"]
        if action == "approve":
            call = respond(h, call)["cover_call"]
        who = {"approve": "approver", "stop": "coordinator"}.get(action, "staff_two")
        args = (who, "cover." + action, {"reason": "Synthetic stop"} if action == "stop" else {},
                call["id"], call["revision"])
    key = str(uuid4())
    result = h.command(*args, key=key)
    previous = h.settings.publish_test_people_only
    enabled(h, True)
    try:
        assert h.committed(args[0], key) == h.command(*args, key=key) == result
        with transaction(h.app.state.engine, write=True) as db:
            write_classification(db, db.get(m.Identity, publisher if action == "start" else starter), True)
        path = "/api/cover/calls/" + result["cover_call"]["id"]
        h.get("approver", path, status=404)
        assert h.get(args[0], "/api/commands/" + key, status=404)["error"]["code"] == "NOT_FOUND"
        assert h.command(*args, key=key, status=404)["error"]["code"] == "NOT_FOUND"
    finally:
        enabled(h, previous)
