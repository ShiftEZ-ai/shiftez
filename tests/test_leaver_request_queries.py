"""Exercise the authenticated SQLAlchemy hooks without opening a database connection."""
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_mock_engine, event, select
from sqlalchemy.orm import Session

from apps.api import models as m
from apps.api.auth import Actor, effective_roles
from apps.api.services import audit_log, bulk, leavers, workspace_access

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("state", ["skipped", "problem", "waiting", "staged", "refused"])
def test_unexecuted_items_keep_their_projection(state):
    marker = "Synthetic record field"
    ids = ("request", "wish", "availability", "pattern", "identity", "contact", "person")
    db = SimpleNamespace(info={"anonymised_records": {key: {"id": key, "department_id": marker} for key in ids}})
    rows = [{"target_id": key, "result": state, "issues": []} for key in ids]
    bulk._redact_anonymised_rows(db, rows)
    assert all(set(row) == {"target_id", "result", "issues"} for row in rows)
    assert all(row["result"] == state and not row["issues"] for row in rows)


def test_bulk_redaction_preserves_authorised_fields_and_unrelated_undo():
    marker = "Synthetic record field"
    db = SimpleNamespace(info={"anonymised_records": {"entry": {
        "id": "entry", "details": {"note": marker}, "workspace_id": marker, "decision_reason": marker}}})
    entry = {"id": "entry", "workspace_id": None, "details": {}, "note": "Earlier text", "status": "approved"}
    other = {"id": "other", "note": "Independent note"}
    inverse = {"target_id": "other"}
    rows = [{"result": "changed", "target_id": "entry", "record": entry, "before": {"note": "Earlier text"},
             "reversible_count": 1, "results": [{"record": entry}]},
            {"result": "ready", "target_id": "other", "record": other,
             "results": [{"records": [entry, other], "undo": {"kind": "bulk.apply", "payload": {
                 "items": [{"target_id": "entry"}, inverse]}}}]}]
    bulk._redact_anonymised_rows(db, rows)
    assert all(text not in json.dumps(rows) for text in (marker, "Earlier text"))
    first, mixed = rows
    assert first["record"]["status"] == "approved" and not first["undoable"] and not first["before"]
    assert mixed["record"] == other and mixed["results"][0]["records"][1] == other
    assert mixed["results"][0]["undo"]["payload"]["items"] == [inverse]


def test_nested_projected_fields_are_only_cleared():
    masks = {"request": ("details", "overtime", "decision_reason"), "contact": ("value", "visibility_override"),
             "identity": ("display_name", "subject"), "wish": ("note",)}
    old = "Earlier text"
    parts = [{"id": "request", "details": {"note": old, "document_reference": old, "replace_action": "none"},
              "overtime": {"previous_decision_reason": old, "minutes": 30}, "decision_reason": old},
             {"id": "contact", "value": old, "visibility_override": {"mode": old}},
             {"id": "identity", "display_name": None, "subject": old}, {"id": "wish", "note": old}]
    rows = [{"result": "problem", "target_id": "request", "before": {"decision_reason": old},
             "issues": [{"attributes": parts}]}]
    bulk._redact_anonymised_rows(SimpleNamespace(info={"anonymised_records": masks}), rows)
    saved = rows[0]["issues"][0]["attributes"]
    assert all(before.keys() == after.keys() for before, after in zip(parts, saved, strict=True))
    assert saved[0]["details"] == {"replace_action": "none"} and saved[0]["overtime"] == {"minutes": 30}
    assert saved[2]["display_name"] is None and not rows[0]["before"] and "record" not in rows[0]
    assert not any(old in json.dumps(row) for row in rows)


@pytest.mark.parametrize("dialect_url", ["sqlite://", "postgresql://"])
def test_only_erasure_queries_cover_another_planners_linked_requests(dialect_url):
    engine = create_mock_engine(dialect_url, None)
    actor = Actor("admin", "department", "home", "Synthetic", effective_roles({"admin"}), None, "session")
    subject = m.Person(id="leaver", organisation_id=actor.organisation_id)
    fact = m.SchedulingFact

    class Compiled(Exception):
        pass

    with Session(engine) as db:
        db.info["workspace_actor"] = actor
        assert event.contains(Session, "do_orm_execute", workspace_access.filter_workspace_graph)

        @event.listens_for(db, "do_orm_execute")
        def compile_only(state):
            raise Compiled(state.statement.compile(dialect=engine.dialect))

        def compiled(query):
            with pytest.raises(Compiled) as captured:
                db.execute(query)
            return captured.value.args[0]

        for query in (select(m.RequestRecord), audit_log.shared_decision_evidence(db, lifecycle=True),
                      select(fact).where(audit_log.shared_overtime_fact(db, fact))):
            statement = compiled(query)
            assert "workspace_access_versions" in str(statement)
            assert actor.identity_id in statement.params.values()

        for query in (leavers._request_scrub_fields(subject, {"copy": set()}),
                      audit_log.shared_decision_evidence(db, lifecycle=True, erased_subject=subject),
                      select(fact).where(audit_log.shared_overtime_fact(db, fact, erased_subject=subject))):
            statement = compiled(query)
            assert "workspace_access_versions" not in str(statement)
            assert "departments.organisation_id" in str(statement)
            assert subject.organisation_id in statement.params.values()
            assert subject.id in statement.params.values()
        assert db.info["workspace_actor"] is actor
        assert "workspace_access_versions" in str(compiled(select(m.RequestRecord)))


@pytest.mark.parametrize("workspace", ["other-private", "owner-private", "shared", None])
@pytest.mark.parametrize("clear_texts", [True, False])
def test_request_scrub_respects_retention_and_decision_provenance(workspace, clear_texts):
    fields = {"workspace_id": workspace, "kind": "absence_report", "revision": 4, "status": "approved",
              "private_reason": "Synthetic private note", "private_undo_note": "Synthetic undo",
              "source_ref": "Synthetic source", "decision_reason": "Synthetic copied wording",
              "details": {"note": "Synthetic report", "document_reference": "Synthetic reference",
                          "reporter_category": "sick"}}
    own = m.RequestRecord(**fields, person_id="leaver")
    assert leavers._scrub_request(own, "leaver", None, clear_texts)
    assert (own.private_reason, own.private_undo_note, own.source_ref) == ("", None, None)
    assert own.details == ({"reporter_category": "sick"} if clear_texts else fields["details"])
    assert own.decision_reason == fields["decision_reason"]
    assert not leavers._scrub_request(own, "leaver", None, clear_texts)

    proof = {(2, fields["decision_reason"], 5, "approved")}
    copy = m.RequestRecord(**fields, person_id="colleague")
    assert leavers._scrub_request(copy, "leaver", proof, clear_texts)
    assert copy.decision_reason == audit_log.AMBIGUOUS_DECISION_REASON
    assert all(getattr(copy, key) == value for key, value in fields.items() if key != "decision_reason")
    unrelated = m.RequestRecord(**fields, person_id="colleague")
    assert not leavers._scrub_request(unrelated, "leaver", None, clear_texts)
    unrelated.revision = 5
    assert not leavers._scrub_request(unrelated, "leaver", proof, clear_texts)
    assert unrelated.decision_reason == fields["decision_reason"]


@pytest.mark.parametrize("role,organisation,status,code", [
    ("coordinator", "home", 403, "FORBIDDEN"), ("admin", "neighbour", 404, "NOT_FOUND")])
def test_denied_erasure_stops_before_request_coverage(role, organisation, status, code):
    from apps.api.errors import Problem
    from packages.contracts.schemas import Command

    actor = Actor("actor", "department", "home", "Synthetic", effective_roles({role}), None, "session")
    subject = m.Person(id=m.uid(), organisation_id=organisation, display_name="Synthetic marker", active=False)
    command = Command(kind="person.anonymise", target_id=subject.id, expected_revision=1,
                      payload={"reason": "Synthetic removal"})
    with Session() as db:
        db.add(subject)
        db.info["bulk_department_people"] = {actor.department_id: {subject.id: subject}}
        with pytest.raises(Problem) as denied:
            leavers.anonymise(db, actor, command, None)
        assert (denied.value.status, denied.value.code) == (status, code)
        assert subject.display_name == "Synthetic marker" and subject.display_name not in str(denied.value)
