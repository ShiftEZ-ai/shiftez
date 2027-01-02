"""Erasure follows the subject across drafts without changing anyone's normal read access."""
import json

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import authenticate
from apps.api.db import transaction
from apps.api.serialization import record
from apps.api.services import leavers
from apps.api.services.audit_log import AMBIGUOUS_DECISION_REASON
from apps.api.snapshots import snapshot_hash
from packages.domain import time as clock
from .governance_support import second_department
from .test_bulk import preview
from .test_bulk_pending_privacy import actor, anonymise as pending_anonymise, private_row
from .test_leaver_contacts import DATABASES, REASON, anonymise, leave
from .test_organisation_isolation import second_organisation
from .test_planning_groups_drafts import private
from .test_postgres_roles import runtime  # noqa: F401
from .test_rc17_request_decided_at import AT, _build_cross_person_base, _retained_bulk_decisions
from .test_request_decide_many import request_row

TEXTS = {"private_reason": "Synthetic private request", "private_undo_note": "Synthetic undo marker",
         "source_ref": "Synthetic source marker"}
CLEARED = {"private_reason": "", "private_undo_note": None, "source_ref": None}
DECISION = "Synthetic independent review"


@pytest.fixture(autouse=True)
def fixed_time(monkeypatch):
    monkeypatch.setattr(clock, "_offset", clock._offset)
    clock.pin_clock(AT)


@pytest.fixture(params=DATABASES)
def database(request):
    return request.getfixturevalue(request.param)


def link(h, request, workspace, role="coordinator"):
    return h.command(role, "request.link_rota", {"workspace_id": workspace["id"], "reason": "Synthetic reference"},
                     request["id"], request["revision"])["record"]


def approved(h, workspace, role="coordinator"):
    row = request_row(h, kind="meeting")
    decided = h.command("approver", "request.decide", {"decision": "approve", "reason": DECISION},
                        row["id"], row["revision"])["record"]
    return link(h, decided, workspace, role)


def request_texts(row):
    return {key: getattr(row, key) for key in TEXTS}


def check_read(h, role, ident, allowed):
    response = h.client(role).get("/api/requests/all?id=" + ident)
    assert response.status_code == (200 if allowed else 404)
    if allowed:
        assert response.json()["item"]["id"] == ident
    else:
        assert response.json()["error"]["code"] == "NOT_FOUND"


def denied_removal(h, role, ident, revision, status, code):
    response = h.client(role).post("/api/commands", headers={"idempotency-key": m.uid()}, json={
        "kind": "person.anonymise", "target_id": ident, "expected_revision": revision, "payload": REASON})
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    return response.json()


def assert_visibility(h, hidden, shared, own):
    check_read(h, "admin", hidden["id"], False)
    check_read(h, "coordinator", hidden["id"], True)
    check_read(h, "admin", shared["id"], True)
    check_read(h, "admin", own["id"], True)
    check_read(h, "coordinator", own["id"], False)


@pytest.mark.parametrize("bulk", [False, True])
def test_erasure_clears_the_same_fields_for_each_draft_and_keeps_links_private(database, bulk, caplog):
    h = database
    draft = private(h)
    hidden = approved(h, draft)
    shared = approved(h, h.workspace())
    own = approved(h, private(h, "admin", name="Synthetic second sandbox"), "admin")
    rows = [hidden, shared, own]
    assert_visibility(h, *rows)
    with transaction(h.app.state.engine, write=True) as db:
        for target in rows:
            stored = db.get(m.RequestRecord, target["id"])
            for key, text in TEXTS.items():
                setattr(stored, key, text)
        unrelated = private_row(h, m.RequestRecord, h.seed["people"][1])
        unrelated.workspace_id, unrelated.status = draft["id"], "approved"
        for key, text in TEXTS.items():
            setattr(unrelated, key, text)
        db.add(unrelated)
        db.flush()
        other_id = unrelated.id
    person = leave(h, h.seed["people"][0])
    denied = denied_removal(h, "coordinator", person["id"], person["revision"], 403, "FORBIDDEN")
    replies = [denied]
    if bulk:
        body = {"item_kind": "person.anonymise", "items": [
            {"target_id": person["id"], "expected_revision": person["revision"]}], **REASON}
        checked = preview(h, "admin", body)
        assert checked["counts"]["problem"] == 0
        replies.append(checked)
    with transaction(h.app.state.engine) as db:
        assert all(request_texts(db.get(m.RequestRecord, row["id"])) == TEXTS for row in rows)

    key = m.uid()
    applied = anonymise(h, person, bulk, key=key)
    scrubbed = applied["items"][0]["results"][0]["scrubbed"] if bulk else applied["scrubbed"]
    assert scrubbed["requests"] == 3
    recovered = h.committed("admin", key)
    assert recovered is not None
    replies.extend([applied, anonymise(h, person, bulk, key=key), recovered])
    with transaction(h.app.state.engine) as db:
        replies.append(db.get(m.CommandReceipt, applied["receipt_id"]).result)
        for target in rows:
            stored = db.get(m.RequestRecord, target["id"])
            assert request_texts(stored) == CLEARED
            assert stored.workspace_id == target["workspace_id"] and stored.revision == target["revision"]
            assert stored.status == "approved" and stored.decision_reason == DECISION
        assert request_texts(db.get(m.RequestRecord, other_id)) == TEXTS
    markers = (*TEXTS.values(), draft["id"], draft["name"], hidden["id"], other_id)
    assert all(marker not in json.dumps(replies) for marker in markers)
    assert all(marker not in caplog.text for marker in TEXTS.values())
    assert_visibility(h, *rows)


def department_requests(owner, subject):
    department = second_department(owner)
    rota = private(owner, "separate-admin", visibility="shared", purpose="alternative", name="Synthetic rota",
                   starts_on=AT.date().isoformat())
    assert rota["visibility"] == "shared"
    with transaction(owner.app.state.engine, write=True) as db:
        rows = []
        for workspace in (rota["id"], None):
            row = private_row(owner, m.RequestRecord, subject, TEXTS["private_reason"])
            row.department_id, row.created_by = department, owner.seed["identities"]["separate-admin"]
            row.kind, row.status, row.workspace_id = "meeting", "approved", workspace
            row.private_undo_note, row.source_ref = TEXTS["private_undo_note"], TEXTS["source_ref"]
            row.details = {"summary": "Synthetic local detail"}
            db.add(row)
            rows.append(row)
        db.flush()
        return [row.id for row in rows], (department, rota["id"], rows[0].details["summary"])


def check_omitted(reply, ids, outcomes):
    for alias in ("items", "rows"):
        rows = reply[alias]
        assert [row["target_id"] for row in rows[1:]] == ids
        assert [row["result"] for row in rows[1:]] == outcomes
        assert all(not row.get(field) for row in rows[1:] for field in ("record", "results", "before", "after"))
        assert not rows[0].get("before") and not rows[0].get("after")
        assert set(rows[0]["results"][0]) == {"scrubbed", "affected_count"}
        assert rows[0]["results"][0]["scrubbed"]["requests"] == 4
        assert rows[0]["record"]["id"] == rows[0]["target_id"]


@pytest.mark.parametrize("backend", [*DATABASES, pytest.param("runtime", marks=pytest.mark.postgres)])
@pytest.mark.parametrize("bulk", [False, True])
def test_department_reads_and_receipts_follow_the_acting_role(request, backend, bulk):
    h = request.getfixturevalue(backend)
    owner = request.getfixturevalue("pg") if backend == "runtime" else h
    draft = private(h)
    hidden, shared = approved(h, draft), approved(h, h.workspace())
    person = leave(h, hidden["person_id"])
    ids, markers = department_requests(owner, person["id"])
    with transaction(owner.app.state.engine, write=True) as db:
        tenant = second_organisation(db, "synthetic")
        foreign = db.get(m.Person, tenant["people"][0])
        foreign.active = False
        neighbour = private_row(owner, m.RequestRecord, foreign.id, TEXTS["private_reason"])
        neighbour.department_id, neighbour.created_by = tenant["department_id"], next(iter(tenant["identities"].values()))
        db.add(neighbour)
        for target in (hidden, shared):
            stored = db.get(m.RequestRecord, target["id"])
            for key, text in TEXTS.items():
                setattr(stored, key, text)
        db.flush()
        original = snapshot_hash(record(neighbour))

    def visibility():
        check_read(h, "admin", hidden["id"], False)
        check_read(h, "coordinator", hidden["id"], True)
        check_read(h, "admin", shared["id"], True)
        for ident in [*ids, neighbour.id]:
            check_read(h, "admin", ident, False)

    visibility()
    denied = denied_removal(h, "coordinator", person["id"], person["revision"], 403, "FORBIDDEN")
    refused = denied_removal(h, "admin", foreign.id, foreign.revision, 404, "NOT_FOUND")
    key = m.uid()
    replies = [denied, refused]
    if bulk:
        erase = {"item_kind": "person.anonymise", "target_id": person["id"], "expected_revision": person["revision"]}
        others = [{"item_kind": "request.decide", "target_id": ident, "expected_revision": 1,
                   "payload": {"decision": "approve"}} for ident in ids]
        body = {"items": [erase, *others], **REASON}
        failed = preview(h, "admin", body)
        check_omitted(failed, ids, ["problem", "problem"])
        assert all(row["issues"][0]["code"] == "NOT_FOUND" for row in failed["items"][1:])
        body["resolutions"] = {"1": "skip", "2": "skip"}
        checked = preview(h, "admin", body)
        check_omitted(checked, ids, ["unchanged", "unchanged"])
        replies.extend([failed, checked])

    def apply():
        if bulk:
            return h.command("admin", "bulk.apply", {**body, "only": [0, 1]}, key=key)
        return anonymise(h, person, key=key)

    targets = [hidden["id"], shared["id"], *ids]
    with transaction(owner.app.state.engine) as db:
        assert all(request_texts(db.get(m.RequestRecord, ident)) == TEXTS for ident in targets)
        assert snapshot_hash(record(db.get(m.RequestRecord, neighbour.id))) == original
    applied = apply()
    copies = [applied, apply(), h.committed("admin", key)]
    with transaction(owner.app.state.engine) as db:
        copies.append(db.get(m.CommandReceipt, applied["receipt_id"]).result)
        assert all(request_texts(db.get(m.RequestRecord, ident)) == CLEARED for ident in targets)
        assert snapshot_hash(record(db.get(m.RequestRecord, neighbour.id))) == original
    for copy in copies:
        if bulk:
            check_omitted(copy, ids, ["skipped", "staged"])
        else:
            assert copy["scrubbed"]["requests"] == len(targets)
    markers = (*markers, *TEXTS.values(), draft["id"], hidden["id"], neighbour.id)
    assert all(marker not in json.dumps([*replies, *copies]) for marker in markers)
    visibility()


@pytest.mark.parametrize("bulk", [False, True])
def test_shared_wording_on_hidden_request_and_offer_is_removed_but_original_evidence_stays(database, bulk):
    h = database
    wording = "Synthetic reused withdrawal wording"
    _, withdrawal, approval, _ = _build_cross_person_base(h, False)
    receipt_id, _, states, _ = _retained_bulk_decisions(
        h, "synthetic-shared-decision-author", withdrawal, wording, mixed=True, tied=False,
        aliases=("items",), independent=False, sibling=approval)
    draft = private(h)
    linked = link(h, states[0], draft)
    check_read(h, "admin", approval["id"], False)
    with transaction(h.app.state.engine) as db:
        receipt = snapshot_hash(record(db.get(m.CommandReceipt, receipt_id)))
        copy = db.get(m.RequestRecord, approval["id"])
        original = request_texts(copy)
        offer = db.scalars(select(m.SchedulingFact).where(m.SchedulingFact.request_id == copy.id)).one()
        assert copy.decision_reason == offer.reason == wording
        offer_id = offer.id
        events = {event.id: snapshot_hash(record(event)) for event in db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.correlation_id == receipt_id))}
        assert len(events) == 3
    result = anonymise(h, leave(h, withdrawal["person_id"]), bulk)
    assert not any(marker in json.dumps(result) for marker in (wording, draft["id"], approval["id"], offer_id))
    check_read(h, "admin", approval["id"], False)
    with transaction(h.app.state.engine) as db:
        copy = db.get(m.RequestRecord, approval["id"])
        assert request_texts(copy) == original
        assert (copy.workspace_id, copy.revision) == (draft["id"], linked["revision"])
        assert copy.decision_reason == db.get(m.SchedulingFact, offer_id).reason == AMBIGUOUS_DECISION_REASON
        assert snapshot_hash(record(db.get(m.CommandReceipt, receipt_id))) == receipt
        assert {key: snapshot_hash(record(db.get(m.AuditEvent, key))) for key in events} == events
        birth = db.scalars(select(m.DefinitionHistory).where(
            m.DefinitionHistory.kind == "scheduling_fact", m.DefinitionHistory.object_id == offer_id,
            m.DefinitionHistory.object_revision == 1)).one()
        assert birth.reason == birth.snapshot["reason"] == wording


@pytest.mark.parametrize("bulk", [False, True])
def test_private_coverage_does_not_grant_access_or_cross_organisations(database, bulk):
    h = database
    draft = private(h)
    linked = approved(h, draft)
    person = leave(h, linked["person_id"])
    token = h.client("admin").cookies["rota_session"]
    with transaction(h.app.state.engine, write=True) as db:
        tenant = second_organisation(db, "synthetic")
        foreign = db.get(m.Person, tenant["people"][0])
        foreign.active = False
        neighbour = private_row(h, m.RequestRecord, foreign.id, TEXTS["private_reason"])
        neighbour.department_id = tenant["department_id"]
        neighbour.created_by = next(iter(tenant["identities"].values()))
        db.add(neighbour)
        db.flush()
        foreign_id, revision, other_id = foreign.id, foreign.revision, neighbour.id
    denied_removal(h, "admin", foreign_id, revision, 404, "NOT_FOUND")
    with transaction(h.app.state.engine) as db:
        reader = authenticate(db, token, settings=h.settings)
        assert db.get(m.RequestRecord, linked["id"]) is None
        rows, _ = leavers._erasure_requests(db, reader, db.get(m.Person, person["id"]))
        assert [row.id for row in rows] == [linked["id"]]
        assert db.get(m.RequestRecord, linked["id"]) is None
        assert db.get(m.Workspace, draft["id"]) is None
    anonymise(h, person, bulk)
    with transaction(h.app.state.engine) as db:
        assert db.get(m.RequestRecord, linked["id"]).private_reason == ""
        assert db.get(m.RequestRecord, other_id).private_reason == TEXTS["private_reason"]


@pytest.mark.parametrize("bulk", [False, True])
def test_pending_links_follow_current_ownership_without_entering_receipts(database, bulk):
    h = database
    draft = private(h)
    person = h.configure("people", {"display_name": "Synthetic former planner", "active": False})["record"]
    other = h.seed["people"][1]
    with transaction(h.app.state.engine, write=True) as db:
        def linked(owner):
            row = private_row(h, m.RequestRecord, owner, TEXTS["private_reason"])
            row.workspace_id, row.status = draft["id"], "approved"
            row.private_undo_note, row.source_ref = TEXTS["private_undo_note"], TEXTS["source_ref"]
            db.add(row)
            return row

        moved, away, dirty, deleted = linked(other), linked(person["id"]), linked(person["id"]), linked(person["id"])
        db.flush()
        with db.no_autoflush:
            db.info["workspace_actor"] = actor(h)
            if bulk:
                db.info["bulk"] = {"inputs_changed": False, "availability_changed": False, "history": []}
            moved.person_id, away.person_id = person["id"], other
            dirty.private_reason = "Synthetic latest edit"
            db.delete(deleted)
            new = linked(person["id"])
            result = pending_anonymise(db, h, db.get(m.Person, person["id"]))
            assert result["scrubbed"]["requests"] == 3
            assert request_texts(away) == TEXTS
            assert all(request_texts(row) == CLEARED for row in (new, moved, dirty))
            assert draft["id"] not in json.dumps(db.info.get("anonymised_records", {}))
        ids, stayed, gone = [row.id for row in (new, moved, dirty)], away.id, deleted.id
    with transaction(h.app.state.engine) as db:
        assert all(request_texts(db.get(m.RequestRecord, ident)) == CLEARED for ident in ids)
        assert request_texts(db.get(m.RequestRecord, stayed)) == TEXTS
        assert db.get(m.RequestRecord, gone) is None
