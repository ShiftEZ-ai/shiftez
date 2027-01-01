"""Only explicitly selected, department-owned audit facts may cross the SIEM boundary."""
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
import json
import re
from uuid import UUID

import pytest
from sqlalchemy import create_engine, event, insert, literal
from sqlalchemy.orm import Session

from apps.api import models as m
from apps.api.db import OrganisationContextError, bind_organisation
from apps.api.services import siem_projection as projection
from apps.api.settings import Settings
from packages.contracts import schemas as s
from packages.contracts.audit import AUDIT_ACTION_CATALOGUE


def _id(number):
    return str(UUID(int=number))


ORG, OTHER, DEPT, SIBLING, FOREIGN, DEST, SOURCE = map(_id, range(1, 8))
SETTINGS = Settings(environment="test", fmuc_data_key="ab" * 32)
WHEN = datetime(2026, 12, 10, 5, 30, 12, 123456, UTC)


@contextmanager
def _database(owner=ORG):
    # No RLS, identity table or request context. Exercise even inconsistent historical envelopes.
    engine = create_engine("sqlite://")
    try:
        for table in (m.Department.__table__, m.AuditEvent.__table__):
            table.create(engine)
        with engine.begin() as connection:
            connection.execute(insert(m.Department.__table__), [
                dict(id=dept, organisation_id=org, name="Synthetic department")
                for dept, org in ((DEPT, owner), (SIBLING, ORG), (FOREIGN, OTHER))
            ])
        with Session(engine) as db:
            yield db
    finally:
        engine.dispose()


@pytest.fixture
def db():
    with _database() as session:
        bind_organisation(session, ORG)
        yield session


def _add(db, source=SOURCE, **changes):
    values = dict(
        id=source, organisation_id=ORG, department_id=DEPT, created_at=WHEN,
        action="role.grant", outcome="success", actor_id=_id(10), target_id=_id(11),
        target_type="private target", impersonator_id=_id(12), support_grant_id=_id(13),
        reason="Synthetic private reason", detail={"person": "Synthetic name"},
        before_summary={"fields": ["private before"]}, after_summary={"fields": ["private after"]},
        request_id="request", trace_id="trace", correlation_id="correlation",
        ip_address="192.0.2.1", user_agent="private client", schema_version=1,
    )
    db.connection().execute(insert(m.AuditEvent.__table__).values(values | changes))
    return source


def _project(db, ids, *, settings=SETTINGS, **scope):
    options = dict(organisation_id=ORG, department_id=DEPT, destination_id=DEST)
    return projection.project_events(db, settings, event_ids=ids, **(options | scope))


def test_exact_wire_dict_excludes_source_key_and_normalises_offset(db):
    # The SQLite datetime binder normally strips offsets. Store one explicitly for this read.
    _add(db, created_at=literal("2026-12-10 11:00:12.123456+05:30"))
    by_source = _project(db, [SOURCE])
    assert list(by_source) == [SOURCE]
    payload = by_source[SOURCE]
    ref = payload["event_reference"]
    assert re.fullmatch("[0-9a-f]{64}", ref)
    assert json.loads(json.dumps(payload)) == {
        "schema_version": 1, "event_reference": ref, "occurred_at": WHEN.isoformat(),
        "action": "role.grant", "outcome": "success",
    }


def test_one_narrow_read_for_maximum_batch_with_tied_times(db):
    ids = [_id(1000 + n) for n in range(projection.MAX_BATCH)]
    db.connection().execute(insert(m.AuditEvent.__table__), [
        dict(id=key, organisation_id=ORG, department_id=DEPT, created_at=WHEN, actor_id=_id(10),
             action="shift.update", outcome="success", reason="Private", detail={}, correlation_id="private")
        for key in ids
    ])
    _add(db)  # same time, department and organisation, outside the requested batch
    pending = m.AuditEvent(department_id=DEPT, actor_id=_id(10), action="shift.update",
                           reason="Pending", detail={}, correlation_id="pending")
    db.add(pending)
    reads = []

    @event.listens_for(db.connection(), "after_cursor_execute")
    def capture(_connection, cursor, statement, *_):
        reads.append((statement, [column[0] for column in cursor.description or ()]))

    result = _project(db, ids)
    assert result.keys() == set(ids)
    assert len({value["event_reference"] for value in result.values()}) == len(ids)
    assert len(reads) == 1
    sql, columns = reads[0]
    assert set(columns) == {"id", "created_at", "action", "outcome"}
    assert "audit_events.id IN" in sql and "record_insertions" not in sql
    assert pending in db.new and not db.identity_map


def test_owner_and_envelope_must_agree_even_for_organisation_wide_actions(db):
    ids = [
        _add(db),
        _add(db, _id(20), organisation_id=None, schema_version=None, outcome=None),
        _add(db, _id(21), organisation_id=OTHER),
        _add(db, _id(22), department_id=SIBLING, action="organisation.settings"),
        _add(db, _id(23), department_id=FOREIGN, organisation_id=OTHER),
        _add(db, _id(24), department_id=FOREIGN, organisation_id=None),
        _add(db, _id(25), department_id=FOREIGN, organisation_id=ORG),
        _id(26), SOURCE,
    ]
    result = _project(db, ids)
    assert result.keys() == {SOURCE, _id(20)}
    assert result[_id(20)]["outcome"] is None
    assert result[_id(20)]["occurred_at"] == WHEN.isoformat()
    assert _project(db, ids, department_id=FOREIGN) == {}
    assert _project(db, ids, department_id=SIBLING).keys() == {_id(22)}


def test_reject_unbound_and_cross_bound_sessions_before_reading():
    with _database() as db:
        _add(db)
        statements = []
        event.listen(db.connection(), "before_cursor_execute", lambda _c, _cur, sql, *_: statements.append(sql))
        with pytest.raises(OrganisationContextError):
            _project(db, [SOURCE])
        bind_organisation(db, OTHER)
        with pytest.raises(OrganisationContextError):
            _project(db, [SOURCE])
        assert db.info["rota_organisation_id"] == OTHER
        assert not statements


def test_only_registered_non_delivery_actions_and_known_or_null_outcomes(db, monkeypatch):
    # A newly catalogued delivery receipt or replay must never feed another delivery.
    excluded = ("webhook.delivery.replay", "webhook.endpoint.create", "siem.delivery.failed",
                "audit.siem.sent", "audit.delivery.retry")
    for action in excluded:
        monkeypatch.setitem(AUDIT_ACTION_CATALOGUE, action, AUDIT_ACTION_CATALOGUE["outbox.retry"])
    allowed = {_add(db, _id(30 + i), outcome=value): value for i, value in enumerate(s.AUDIT_OUTCOMES)}
    rejected = [_add(db, _id(40 + i), action=action) for i, action in enumerate(
        (*excluded, "outbox.retry", "role.grant private name", "unknown.action", ""))]
    rejected += [_add(db, _id(50 + i), outcome=value) for i, value in enumerate(("", "SUCCESS", "private"))]
    rows = _project(db, [*allowed, *rejected])
    assert {key: row["outcome"] for key, row in rows.items()} == allowed


def test_same_source_reference_stable_only_within_each_scope(db):
    _add(db)
    first = _project(db, [SOURCE])[SOURCE]
    assert _project(db, (SOURCE, SOURCE))[SOURCE] == first
    rotated = replace(SETTINGS, fmuc_data_key="cd" * 32)
    assert _project(db, [SOURCE], settings=rotated)[SOURCE]["event_reference"] != first["event_reference"]
    references = {first["event_reference"], _project(db, [SOURCE], destination_id=_id(60))[SOURCE]["event_reference"]}
    # Independent databases let the same primary key occur under different owners.
    for org, dept in ((ORG, SIBLING), (OTHER, DEPT)):
        with _database(org) as other:
            bind_organisation(other, org)
            _add(other, department_id=dept, organisation_id=org)
            row = _project(other, [SOURCE], organisation_id=org, department_id=dept)[SOURCE]
            references.add(row["event_reference"])
    assert len(references) == 4


def test_empty_invalid_and_oversized_batches_never_query(db):
    statements = []
    event.listen(db.connection(), "before_cursor_execute", lambda _c, _cur, sql, *_: statements.append(sql))
    assert _project(db, []) == {}
    for ids in (None, SOURCE, [SOURCE, None], ["*"], [SOURCE] * (projection.MAX_BATCH + 1)):
        with pytest.raises(ValueError):
            _project(db, ids)
    for scope in ({"department_id": ""}, {"destination_id": " "}, {"destination_id": None}):
        with pytest.raises(ValueError):
            _project(db, [SOURCE], **scope)
    assert not statements
