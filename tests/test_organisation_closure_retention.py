"""Expiry and supersession use the same transaction-bound, artifact-specific clearance."""
import hashlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import organisation_engine, transaction
from apps.api.errors import Problem
from apps.api.services import organisation_closure as closure
from packages.domain.time import aware

from .test_organisation_closure import isolated_closure, writers_ready  # noqa: F401


def _row(db, org):
    return db.scalars(select(m.OrganisationClosure).filter_by(organisation_id=org)).one()


def _events(db, org, action):
    return list(db.scalars(select(m.OrganisationClosureEvent).filter_by(organisation_id=org, action=action)))


def _evidence(row):
    return {'closure_id': row.id, 'closure_revision': row.revision, 'state': row.state,
            'sha256': hashlib.sha256(row.export_artifact).hexdigest(),
            'exported_at': aware(row.exported_at).isoformat(),
            'retention_until': aware(row.retention_until).isoformat()}


def _replace(db, actor, state, settings):
    if state == 'cancelled':
        value = SimpleNamespace(confirmation=True, reason='Synthetic second request')
        return closure.request(db, actor, value, settings)
    return closure.export(db, actor)


def _retained(monkeypatch, org, evidence, answers):
    """An authority that can change its decision between the two checks."""
    calls, verdicts = [], iter(answers)
    fence = closure._fence

    def fenced(db):
        fence(db)
        calls.append(('fenced', db))

    def decide(db, tenant, closure_id, digest):
        assert db.info['rota_organisation_id'] == tenant == org
        assert (closure_id, digest) == (evidence['closure_id'], evidence['sha256'])
        calls.append(('checked', db))
        return next(verdicts)

    monkeypatch.setattr(closure, '_fence', fenced)
    monkeypatch.setattr(closure, '_retained_guard', lambda: decide)
    return calls


def _assert_fenced(calls):
    db = calls[0][1]
    assert calls == [('checked', db), ('fenced', db), ('checked', db)]


@pytest.mark.parametrize('state', ['cancelled', 'blocked'])
@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_abandoned_export_expires_once_at_boundary_without_another_request(h, isolated_closure, state, monkeypatch):
    engine, actor = isolated_closure
    org, neighbour = actor.organisation_id, h.seed['organisation_id']
    bound, other = organisation_engine(engine, org), organisation_engine(engine, neighbour)
    with transaction(bound, write=True) as db:
        if state == 'cancelled':
            closure.cancel(db, actor)
        else:
            closure._block(db, _row(db, org), 'verified_export_stale')
        row = _row(db, org)
        evidence, artifact = _evidence(row), row.export_artifact
        due = aware(row.retention_until)
        original = _events(db, org, 'exported')[0]

    # Equal digest alone never authorises removing another organisation's copy.
    with transaction(other, write=True) as db:
        db.add(m.OrganisationClosure(organisation_id=neighbour, requested_by=h.seed['identities']['admin'],
                                     state=state, reason='Synthetic neighbour', purge_at=row.purge_at,
                                     retention_until=due, exported_at=row.exported_at,
                                     export_artifact=artifact, export_sha256=evidence['sha256']))
    assert not closure._expire_retained(engine, org, now=due)
    with monkeypatch.context() as ready:
        calls = _retained(ready, org, evidence, [True, True])
        assert not closure._expire_retained(engine, org, now=due - timedelta(microseconds=1))
        assert not calls
        assert closure._expire_retained(engine, org, now=due)
        assert not closure._expire_retained(engine, org, now=due + timedelta(days=1))
        _assert_fenced(calls)

    with transaction(bound) as db:
        expired = _row(db, org)
        assert expired.state == state and expired.revision == row.revision + 1
        assert expired.export_artifact is None and expired.export_sha256 == evidence['sha256']
        assert expired.exported_at == row.exported_at and aware(expired.retention_until) == due
        assert expired.purged_at is None and expired.deleted_counts is None
        assert db.get(m.Organisation, org).closed_at is None
        assert db.scalar(select(m.OrganisationSettings.values).filter_by(organisation_id=org)) == {'example': 'initial'}
        event, = _events(db, org, 'export_expired')
        assert event.detail == evidence and event.actor_id is None
        previous, = _events(db, org, 'exported')
        assert (previous.id, previous.detail) == (original.id, original.detail)
    with transaction(other) as db:
        assert _row(db, neighbour).export_artifact == artifact
        assert not _events(db, neighbour, 'export_expired')
        assert db.get(m.Person, h.seed['people'][0]) is not None

    # A verified expiry leaves no bytes to supersede. The next export gets a fresh window.
    later = due + timedelta(days=2)
    monkeypatch.setattr(m, 'now', lambda: later)
    with transaction(bound, write=True) as db:
        if state == 'cancelled':
            assert _replace(db, actor, state, h.settings)['state'] == 'pending'
        _, fresh = closure.export(db, actor)
        assert fresh != artifact
    with transaction(bound) as db:
        new = _row(db, org)
        assert new.state == 'pending' and new.export_artifact == fresh
        assert aware(new.retention_until) >= later + timedelta(days=h.settings.organisation_closure_retention_days)
        assert not _events(db, org, 'export_replaced')


@pytest.mark.parametrize('state', ['pending', 'blocked', 'cancelled'])
def test_replacement_requires_explicit_clearance_for_the_locked_previous_export(h, isolated_closure, state, monkeypatch):
    engine, actor = isolated_closure
    org = actor.organisation_id
    bound = organisation_engine(engine, org)
    with transaction(bound, write=True) as db:
        row = _row(db, org)
        row.state = state
        evidence, artifact = _evidence(row), row.export_artifact
        db.scalar(select(m.OrganisationSettings).filter_by(organisation_id=org)).values = {'example': 'new'}

    for answers in ([], [False], [None], [1], [True, False], [True, None]):
        with monkeypatch.context() as held:
            if answers:
                calls = _retained(held, org, evidence, answers)
            with pytest.raises(Problem) as denied, transaction(bound, write=True) as db:
                _replace(db, actor, state, h.settings)
            assert (denied.value.status, denied.value.code) == (409, 'CLOSURE_EXPORT_PROTECTED')
            if len(answers) == 2:
                _assert_fenced(calls)
        with transaction(bound) as db:
            original = _row(db, org)
            assert _evidence(original) == evidence and original.export_artifact == artifact
            assert original.reason == 'Synthetic' and not _events(db, org, 'export_replaced')

    calls = _retained(monkeypatch, org, evidence, [True, True])
    with transaction(bound, write=True) as db:
        _replace(db, actor, state, h.settings)
    _assert_fenced(calls)
    with transaction(bound) as db:
        new = _row(db, org)
        assert new.state == 'pending' and new.revision == evidence['closure_revision'] + 1
        if state == 'cancelled':
            assert new.exported_at is None and new.export_sha256 is None and new.export_artifact is None
            assert new.reason == 'Synthetic second request'
        else:
            assert b'"new"' in new.export_artifact and new.export_artifact != artifact
            assert new.export_sha256 == hashlib.sha256(new.export_artifact).hexdigest()
        event, = _events(db, org, 'export_replaced')
        assert event.actor_id == actor.identity_id
        assert event.detail == {**evidence, 'replacement': 'requested' if state == 'cancelled' else 'exported'}


def test_inconsistent_artifacts_cannot_expire_or_be_replaced(isolated_closure, monkeypatch):
    engine, actor = isolated_closure
    org = actor.organisation_id
    bound = organisation_engine(engine, org)
    with transaction(bound) as db:
        original = _row(db, org)
        due = aware(original.retention_until)
    monkeypatch.setattr(closure, '_retained_guard', lambda: lambda *_: pytest.fail('unverified scope'))
    for key, value in (('export_sha256', '0' * 64), ('exported_at', None), ('export_artifact', b''),
                       ('export_artifact', None), ('deleted_counts', {}), ('purged_at', m.now()),
                       ('purge_at', due)):
        with transaction(bound, write=True) as db:
            row = _row(db, org)
            row.state = 'blocked'
            setattr(row, key, value)
        assert not closure._expire_retained(engine, org, now=due)
        with pytest.raises(Problem) as protected, transaction(bound, write=True) as db:
            closure.export(db, actor)
        assert protected.value.code == 'CLOSURE_EXPORT_PROTECTED'
        with transaction(bound, write=True) as db:
            row = _row(db, org)
            actual = getattr(row, key)
            assert row.revision == original.revision
            assert (aware(actual) if isinstance(actual, datetime) else actual) == value
            assert row.export_artifact == (value if key == 'export_artifact' else original.export_artifact)
            assert not _events(db, org, 'export_expired') and not _events(db, org, 'export_replaced')
            setattr(row, key, getattr(original, key))

    for state in ('purging', 'pending', 'purged'):
        with transaction(bound, write=True) as db:
            _row(db, org).state = state
        assert not closure._expire_retained(engine, org, now=due)
    with transaction(bound) as db:
        assert _row(db, org).export_artifact == original.export_artifact


@pytest.mark.parametrize('state', ['blocked', 'cancelled'])
def test_expiry_rechecks_authority_schema_and_rolls_back_with_audit(isolated_closure, monkeypatch, state):
    engine, actor = isolated_closure
    org = actor.organisation_id
    bound = organisation_engine(engine, org)
    with transaction(bound, write=True) as db:
        row = _row(db, org)
        row.state = state
        evidence, due = _evidence(row), aware(row.retention_until)
    for answers in ([None], [False], [1], [True, False]):
        with monkeypatch.context() as held:
            calls = _retained(held, org, evidence, answers)
            assert not closure._expire_retained(engine, org, now=due)
            if len(answers) == 2:
                _assert_fenced(calls)
    with monkeypatch.context() as mixed:
        calls = _retained(mixed, org, evidence, [True])
        fence = closure._fence

        def change_schema(db):
            fence(db)
            mixed.setattr(closure, 'supported_revision', lambda: 'older_writer')

        mixed.setattr(closure, '_fence', change_schema)
        assert not closure._expire_retained(engine, org, now=due)
        assert [kind for kind, _ in calls] == ['checked', 'fenced']

    def fail_audit(db, retired, action, **detail):
        assert action == 'export_expired' and retired.export_artifact is None
        db.flush()
        raise RuntimeError('synthetic audit failure')

    calls = _retained(monkeypatch, org, evidence, [True, True])
    monkeypatch.setattr(closure, '_event', fail_audit)
    with pytest.raises(RuntimeError, match='synthetic audit failure'):
        closure._expire_retained(engine, org, now=due)
    _assert_fenced(calls)
    with transaction(bound) as db:
        assert _evidence(_row(db, org)) == evidence and not _events(db, org, 'export_expired')


def test_expiry_only_pass_skips_held_tenant_and_closes_no_organisation(h, isolated_closure, monkeypatch):
    engine, actor = isolated_closure
    orgs = sorted((actor.organisation_id, h.seed['organisation_id']))
    due = m.now() + timedelta(days=40)
    for org in orgs:
        with transaction(organisation_engine(engine, org), write=True) as db:
            if org == actor.organisation_id:
                closure.cancel(db, actor)
            else:
                data = b'synthetic neighbour'
                db.add(m.OrganisationClosure(organisation_id=org, requested_by=h.seed['identities']['admin'],
                                             state='blocked', reason='Synthetic blocked', purge_at=m.now(),
                                             retention_until=due, exported_at=m.now(), export_artifact=data,
                                             export_sha256=hashlib.sha256(data).hexdigest()))
    seen = []

    def check(db, org, closure_id, digest):
        row = _row(db, org)
        assert row.id == closure_id and hashlib.sha256(row.export_artifact).hexdigest() == digest
        seen.append(org)
        return org == orgs[1]

    monkeypatch.setattr(closure, '_retained_guard', lambda: check)
    monkeypatch.setattr(closure, 'purge_one', lambda *a, **kw: pytest.fail('purge disabled'))
    assert not closure.purge_due(engine, now=due, limit=1)
    assert seen == orgs[:1]
    assert closure.purge_due(engine, now=due, limit=1)
    assert seen == [orgs[0], orgs[1], orgs[1]]
    for org in orgs:
        with transaction(organisation_engine(engine, org)) as db:
            assert (_row(db, org).export_artifact is None) == (org == orgs[1])
            assert db.get(m.Organisation, org).closed_at is None


def test_budget_resumes_mid_tenant_even_when_each_operation_takes_a_whole_pass(h, monkeypatch):
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        db.add_all(m.Organisation(name='Synthetic') for _ in range(2))
        db.flush()
        orgs = list(db.scalars(select(m.Organisation.id).order_by(m.Organisation.id)))
    clock, visits = [closure.time.monotonic()], []
    monkeypatch.setattr(closure, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(closure, '_hold_guard', lambda: lambda *_: True)
    monkeypatch.setattr(closure, '_retained_guard', lambda: lambda *_: True)

    def operation(name):
        def visit(_engine, organisation_id, *, now, deadline):
            assert clock[0] < deadline
            visits.append((organisation_id, name))
            clock[0] = deadline
            return False

        return visit

    monkeypatch.setattr(closure, 'purge_one', operation('purge'))
    monkeypatch.setattr(closure, '_expire_retained', operation('expiry'))
    expected = [(org, action) for org in orgs for action in ('purge', 'expiry')]
    for count in range(1, len(expected) + 1):
        closure.purge_due(engine, limit=2, budget_seconds=1)
        assert visits == expected[:count]
    closure.purge_due(engine)
    assert visits == expected


def test_disabled_or_stopped_expiry_never_starts_a_scan(monkeypatch):
    monkeypatch.setattr(closure, '_retained_guard', lambda: False)
    assert not closure.purge_due(object())
    monkeypatch.setattr(closure, '_retained_guard', lambda: lambda *_: True)
    assert not closure.purge_due(object(), one=True)
    assert not closure.purge_due(object(), limit=0)
    assert not closure.purge_due(object(), budget_seconds=0)
    assert not closure.purge_due(object(), stop=SimpleNamespace(asked=SimpleNamespace(is_set=lambda: True)))


def test_missing_tenant_cannot_turn_a_direct_operation_into_a_scan(monkeypatch):
    monkeypatch.setattr(closure, '_hold_guard', lambda: lambda *_: True)
    monkeypatch.setattr(closure, '_retained_guard', lambda: lambda *_: True)
    with pytest.raises(TypeError, match='organisation_id'):
        closure.purge_one(object())
    for missing in (None, ''):
        assert not closure.purge_one(object(), organisation_id=missing)
        assert not closure._expire_retained(object(), missing, now=m.now())


def test_single_purge_scan_does_not_skip_a_stopped_workers_pending_expiry(h, monkeypatch):
    from threading import Event

    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        db.add(m.Organisation(name='Synthetic'))
        db.flush()
        first, second = db.scalars(select(m.Organisation.id).order_by(m.Organisation.id).limit(2))
    stop, visits = SimpleNamespace(asked=Event()), []

    def purge(_engine, *, organisation_id, now, deadline):
        visits.append(('purge', organisation_id))
        if len(visits) == 1:
            stop.asked.set()
        return True

    def expire(_engine, org, *, now, deadline):
        visits.append(('expiry', org))
        return True

    monkeypatch.setattr(closure, '_hold_guard', lambda: lambda *_: True)
    monkeypatch.setattr(closure, '_retained_guard', lambda: lambda *_: True)
    monkeypatch.setattr(closure, 'purge_one', purge)
    monkeypatch.setattr(closure, '_expire_retained', expire)
    assert closure.purge_due(engine, stop=stop)
    assert visits == [('purge', first)]
    assert closure.purge_due(engine, one=True)
    assert closure.purge_due(engine, one=True)
    assert visits == [('purge', first), ('purge', first), ('purge', second)]
    assert closure.purge_due(engine, limit=1)
    assert visits[3:] == [('expiry', first)]


def test_guard_requires_exact_schema_and_literal_clearance(monkeypatch):
    org, scope = m.uid(), (m.uid(), hashlib.sha256(b'synthetic').hexdigest())
    connection = SimpleNamespace(dialect=SimpleNamespace(name='sqlite'))
    heads = []
    db = SimpleNamespace(info={'rota_organisation_id': org}, connection=lambda: connection, scalars=lambda _: heads)
    monkeypatch.setattr(closure, 'supported_revision', lambda: 'exact')
    called = []

    def guard(session, tenant, *given):
        called.append((session, tenant, given))
        return verdict

    verdict = True
    for versions in ([], ['earlier'], ['exact', 'other']):
        heads[:] = versions
        assert not closure._cleared(db, org, guard, *scope)
    assert not called
    heads[:] = ['exact']
    for verdict in (None, False, 1, 'yes', True):
        assert closure._cleared(db, org, guard, *scope) is (verdict is True)
    assert called == [(db, org, scope)] * 5


def test_invalid_export_scope_fails_before_contacting_authority(monkeypatch):
    org = m.uid()
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    fields = dict(organisation_id=org, id=m.uid(), exported_at=moment, retention_until=moment + timedelta(days=1),
                  export_artifact=b'synthetic', export_sha256=hashlib.sha256(b'synthetic').hexdigest())
    monkeypatch.setattr(closure, '_retained_guard', lambda: pytest.fail('unverified artifact'))
    for invalid in ({'organisation_id': m.uid()}, {'id': None}, {'exported_at': None},
                    {'export_artifact': b'changed'}, {'export_sha256': None}, {'retention_until': moment}):
        assert not closure._artifact_cleared(object(), SimpleNamespace(**(fields | invalid)), org)


@pytest.mark.postgres
@pytest.mark.parametrize('h', ['postgresql'], indirect=True)
def test_concurrent_writer_prevents_expiry_and_replacement(h, isolated_closure, monkeypatch):
    engine, actor = isolated_closure
    org = actor.organisation_id
    bound = organisation_engine(engine, org)
    with transaction(bound, write=True) as db:
        closure.cancel(db, actor)
        row = _row(db, org)
        evidence, due = _evidence(row), aware(row.retention_until)
    calls = _retained(monkeypatch, org, evidence, [True, True])
    with transaction(bound, write=True, serialize=False) as writer:
        writer.scalar(select(m.OrganisationClosure).filter_by(organisation_id=org).with_for_update())
        assert not closure._expire_retained(engine, org, now=due)
        assert not calls
    with transaction(bound, write=True, serialize=False) as writer:
        writer.connection().exec_driver_sql('LOCK TABLE organisation_settings IN ROW EXCLUSIVE MODE')
        assert not closure._expire_retained(engine, org, now=due)
        with pytest.raises(Problem) as protected, transaction(bound, write=True) as db:
            _replace(db, actor, 'cancelled', h.settings)
        assert protected.value.code == 'CLOSURE_EXPORT_PROTECTED'
        assert [kind for kind, _ in calls] == ['checked', 'checked']
    with transaction(bound) as db:
        assert _evidence(_row(db, org)) == evidence
        assert not _events(db, org, 'export_expired') and not _events(db, org, 'export_replaced')


def test_failed_refresh_rolls_back_replacement_evidence_and_retains_original(isolated_closure, monkeypatch):
    engine, actor = isolated_closure
    org = actor.organisation_id
    bound = organisation_engine(engine, org)
    with transaction(bound) as db:
        evidence = _evidence(_row(db, org))
    calls = _retained(monkeypatch, org, evidence, [True, True])

    def failed_snapshot(db, tenant, moment):
        db.flush()
        assert _events(db, tenant, 'export_replaced')
        raise RuntimeError('synthetic export error')

    monkeypatch.setattr(closure, '_snapshot', failed_snapshot)
    with pytest.raises(RuntimeError, match='synthetic export error'), transaction(bound, write=True) as db:
        closure.export(db, actor)
    _assert_fenced(calls)
    with transaction(bound) as db:
        assert _evidence(_row(db, org)) == evidence
        assert not _events(db, org, 'export_replaced')
        assert len(_events(db, org, 'exported')) == 1
