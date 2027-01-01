"""Purge preflight against migrated databases and the worker transaction."""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event, inspect, select, text
from sqlalchemy.exc import OperationalError

from apps.api import models as m
from apps.api.db import organisation_engine, transaction
from apps.api.services import organisation_closure as closure

from . import test_organisation_closure as scenarios

cleared = scenarios.cleared
isolated_closure = scenarios.isolated_closure
writers_ready = scenarios.writers_ready


def _plan(db, org):
    return closure.purge_plan(db, org, closure._tenant_tables(db), closure._predicate)


def _assert_blocked_before_writes(engine, org, artifact, reason='purge_rolled_back'):
    writes = []

    def capture(_conn, _cursor, statement, *_):
        if statement.lstrip().upper().startswith(('DELETE ', 'UPDATE ORGANISATIONS ')):
            writes.append(statement.split()[0])

    event.listen(engine, 'before_cursor_execute', capture)
    try:
        assert not closure.purge_one(engine, organisation_id=org)
    finally:
        event.remove(engine, 'before_cursor_execute', capture)
    assert writes == []
    with transaction(organisation_engine(engine, org)) as db:
        owner = db.get(m.Organisation, org)
        assert owner.closed_at is owner.paused_at is None
        row = db.scalar(closure._closure(org))
        assert row.state == 'blocked' and row.purged_at is row.deleted_counts is None
        assert row.export_artifact == artifact
        assert db.scalar(select(m.OrganisationClosureEvent.detail).filter_by(
            organisation_id=org, action='blocked')) == {'reason': reason}


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_mixed_tenant_is_blocked_before_deletion_and_neighbour_remains_eligible(h, isolated_closure, cleared):
    engine, neighbour = isolated_closure
    org = h.seed['organisation_id']
    actor = SimpleNamespace(identity_id=h.seed['identities']['admin'], organisation_id=org)
    issued = h.shift(h.workspace())['workspace']
    publication = h.publish(issued)['publication_id']
    bound = organisation_engine(engine, org)
    with transaction(bound, write=True) as db:
        _, _, draft, _, _ = scenarios._composite_scope_rows(db, h)
        shift = db.scalar(select(m.Shift).filter_by(workspace_id=issued['id']))
        assignment = db.scalar(select(m.Assignment).filter_by(shift_id=shift.id))
        route = m.ReviewRoute(department_id=h.seed['department_id'], name='Unused route', starts_on=m.now().date(),
                              definition={}, created_by=actor.identity_id)
        db.add(route)
        db.add(m.OrganisationClosure(organisation_id=org, requested_by=actor.identity_id, reason='Synthetic',
                                     state='pending', purge_at=m.now(), retention_until=m.now() + timedelta(days=30)))
        db.flush()
        _, artifact = closure.export(db, actor)
        closure._fence(db)
        plan = _plan(db, org)
        assert plan.owned == closure._scope(db, org)
        assert (route.id,) in plan.protected['review_routes']
        assert (publication,) in plan.protected['publication_rules']
        assert (issued['id'],) in plan.protected['workspaces']
        assert (assignment.id,) in plan.protected['assignments']
        assert (assignment.person_id,) in plan.protected['people']
        assert (shift.id, h.seed['services'][0]) in plan.protected['shift_services']
        assert (shift.id,) in plan.protected['shifts']
        assert (draft.id,) in plan.owned['shifts'] - plan.protected['shifts']
        assert (draft.id, h.seed['services'][0]) in plan.owned['shift_services'] - plan.protected['shift_services']
        assert 'identities' not in plan.owned

    _assert_blocked_before_writes(engine, org, artifact)
    with transaction(organisation_engine(engine, neighbour.organisation_id), write=True) as db:
        closure._fence(db)
        other = _plan(db, neighbour.organisation_id)
        assert set(other.owned) == {'organisation_settings'} and not other.protected
        assert all(keys.isdisjoint(plan.owned.get(table, set())) for table, keys in other.owned.items())
    assert closure.purge_one(engine, organisation_id=neighbour.organisation_id)
    with transaction(bound) as db:
        assert closure._scope(db, org) == plan.owned


def test_unknown_delete_guard_refuses_even_an_otherwise_eligible_tenant(isolated_closure, cleared):
    engine, actor = isolated_closure
    org = actor.organisation_id
    with transaction(organisation_engine(engine, org), write=True) as db:
        artifact = db.scalar(closure._closure(org)).export_artifact
        db.connection().exec_driver_sql(
            "CREATE TRIGGER additional_guard BEFORE DELETE ON organisation_settings "
            "BEGIN SELECT RAISE(ABORT, 'synthetic guard'); END")
    _assert_blocked_before_writes(engine, org, artifact)


def test_cross_tenant_set_null_cannot_mutate_another_departments_default(h, isolated_closure):
    engine, actor = isolated_closure
    org = actor.organisation_id
    with transaction(organisation_engine(engine, org), write=True) as db:
        dept = m.Department(organisation_id=org, name='Synthetic department')
        db.add(dept)
        db.flush()
        view = m.TableView(department_id=dept.id, owner_id=h.seed['identities']['admin'],
                           table_key='people', name='Synthetic view', definition={})
        db.add(view)
        db.flush()
        assert not _plan(db, org).protected
    with transaction(organisation_engine(engine, h.seed['organisation_id']), write=True) as db:
        db.add(m.TableViewDefault(department_id=h.seed['department_id'], table_key='synthetic', view_id=view.id))
    with transaction(organisation_engine(engine, org), write=True) as db, pytest.raises(closure.PurgeIncomplete):
        closure._fence(db)
        _plan(db, org)


_LEGACY = text('INSERT INTO test_classifications (person_id) VALUES (:person)')


def _export_person(engine, actor, monkeypatch):
    scenarios._allow_retained(monkeypatch)
    org, person = actor.organisation_id, m.uid()
    with transaction(organisation_engine(engine, org), write=True) as db:
        db.add(m.Person(id=person, organisation_id=org, display_name='Synthetic target'))
        db.flush()
        _, artifact = closure.export(db, actor)
        plan = _plan(db, org)
        assert not plan.protected and plan.owned['people'] == {(person,)}
        assert 'assignments' not in plan.owned and 'test_classifications' not in plan.owned
    return person, artifact


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('reference', ['legacy', 'person_id', 'supervisor_person_id', 'unrelated'])
def test_incoming_person_references_are_checked_before_any_destructive_write(
        h, isolated_closure, cleared, monkeypatch, reference):
    engine, actor = isolated_closure
    org = actor.organisation_id
    person, artifact = _export_person(engine, actor, monkeypatch)
    neighbour = organisation_engine(engine, h.seed['organisation_id'])
    with transaction(neighbour, write=True) as db:
        catalog = inspect(db.connection())
        if reference in ('legacy', 'unrelated'):
            assert 'person_id' not in m.TestClassification.__table__.c
            assert any(fk['referred_table'] == 'people' and fk['constrained_columns'] == ['person_id']
                       and fk['options'].get('ondelete') == 'CASCADE'
                       for fk in catalog.get_foreign_keys('test_classifications'))
            target = person
            if reference == 'unrelated':
                target = m.uid()
                db.add(m.Person(id=target, organisation_id=h.seed['organisation_id'], display_name='Other'))
                db.flush()
            db.execute(_LEGACY, {'person': target})
        else:
            assert any(fk['referred_table'] == 'people' and fk['constrained_columns'] == [reference]
                       and fk['options'].get('ondelete', 'NO ACTION') == 'NO ACTION'
                       for fk in catalog.get_foreign_keys('assignments'))
            workspace, _, shift, _, _ = scenarios._composite_scope_rows(db, h)
            duty = m.Assignment(shift_id=shift.id, person_id=h.seed['people'][0], start=shift.start, end=shift.end)
            setattr(duty, reference, person)
            db.add(duty)
            db.flush()
            workspace.status = 'published'

    if reference == 'unrelated':
        assert closure.purge_one(engine, organisation_id=org)
    else:
        _assert_blocked_before_writes(engine, org, artifact)
    with transaction(organisation_engine(engine, org)) as db:
        assert (db.get(m.Person, person) is None) == (reference == 'unrelated')
    with transaction(neighbour) as db:
        if reference in ('legacy', 'unrelated'):
            assert db.scalar(text('SELECT person_id FROM test_classifications WHERE person_id=:id'),
                             {'id': target}) == target
        else:
            assert db.get(m.Workspace, workspace.id).status == 'published'
            assert getattr(db.get(m.Assignment, duty.id), reference) == person


@pytest.mark.postgres
@pytest.mark.parametrize('h', ['postgresql'], indirect=True)
@pytest.mark.parametrize('commit_before_pin', [False, True])
def test_pending_platform_fk_blocks_before_purge_writes(isolated_closure, cleared, monkeypatch, commit_before_pin):
    engine, actor = isolated_closure
    person, artifact = _export_person(engine, actor, monkeypatch)
    with engine.connect() as writer:
        writer.execute(_LEGACY, {'person': person})
        pins = []

        def before_pin(_conn, _cursor, statement, *_):
            if 'FOR UPDATE NOWAIT' in statement and 'ORDER BY people.id' in statement:
                pins.append(True)
                if commit_before_pin:
                    writer.commit()

        event.listen(engine, 'before_cursor_execute', before_pin)
        try:
            reason = 'purge_rolled_back' if commit_before_pin else 'purge_lock_unavailable'
            _assert_blocked_before_writes(engine, actor.organisation_id, artifact, reason)
        finally:
            event.remove(engine, 'before_cursor_execute', before_pin)
        assert pins == [True]


@pytest.mark.postgres
@pytest.mark.parametrize('h', ['postgresql'], indirect=True)
def test_purge_pin_blocks_only_selected_platform_references(h, isolated_closure, cleared, monkeypatch):
    engine, actor = isolated_closure
    org, other = actor.organisation_id, m.uid()
    person, _ = _export_person(engine, actor, monkeypatch)
    with transaction(organisation_engine(engine, h.seed['organisation_id']), write=True) as db:
        db.add(m.Person(id=other, organisation_id=h.seed['organisation_id'], display_name='Other'))
    with transaction(organisation_engine(engine, org), write=True) as db:
        closure._fence(db)
        assert not _plan(db, org).protected
        with engine.connect() as writer:
            writer.exec_driver_sql("SET LOCAL lock_timeout = '100ms'")
            assert writer.execute(_LEGACY, {'person': other}).rowcount == 1
            with pytest.raises(OperationalError) as blocked:
                writer.execute(_LEGACY, {'person': person})
            assert blocked.value.orig.sqlstate == '55P03'


def test_shadowed_platform_relation_cannot_hide_a_reference(isolated_closure, cleared, monkeypatch):
    engine, actor = isolated_closure
    org = actor.organisation_id
    person, _ = _export_person(engine, actor, monkeypatch)
    with transaction(organisation_engine(engine, org), write=True) as db:
        db.execute(_LEGACY, {'person': person})
        db.execute(text('CREATE TEMP TABLE test_classifications (person_id TEXT)'))
        closure._fence(db)
        with pytest.raises(closure.PurgeIncomplete):
            _plan(db, org)
