"""The organisation input stamp is derived from canonical ORM input writes."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import MetaData, Table, bindparam, delete, insert, select, update

from apps.api import models as m, snapshots
from apps.api import db as database
from apps.api.db import snapshot_input_listener_classes, transaction
from apps.api.errors import Problem
from apps.api.serialization import record
from packages.contracts.schemas import AGENT_GRANT_LIMITS, GENERATION_RUNTIME_OPTIONS, DisplaySettingsInput, GenerationOptions
from tests.test_fix_list_performance import backend
from .test_email_migration import migration_url  # noqa: F401
from .test_events import event, event_type, repeat


def display_settings():
    return {
        **DisplaySettingsInput(reason='Synthetic defaults').model_dump(mode='json', exclude={'reason'}),
        'generation_controls': {'extension_minutes': 12},
        'autoschedule_animation': {'mode': 'off'},
        'print_min_scale': 0.8,
        'offline_duties_ttl_hours': 12,
        'older_problems_stop': False,
        'absence_can_publish_uncovered': True,
    }


def test_snapshot_input_registry_is_covered_by_flush_listener():
    specs = snapshots.snapshot_input_specs()
    assert {cls for _name, cls, *_ in specs} == set(snapshot_input_listener_classes())
    assert {category for _name, _cls, category, *_ in specs} == {'general', 'availability'}
    assert len(specs) == len({cls for _name, cls, *_ in specs})
    for spec in specs:
        for exclusion in spec.exclusions:
            column, _, key = exclusion.partition('.')
            assert column in spec.model.__table__.columns
            if key:
                assert spec.model is m.Department and column in {'generation_defaults', 'display_settings'}
                if column == 'generation_defaults':
                    assert key in GENERATION_RUNTIME_OPTIONS & GenerationOptions.model_fields.keys()
                else:
                    assert key in display_settings(), key


def test_every_snapshot_input_and_settings_column_is_classified():
    specs = snapshots.snapshot_input_specs()
    known = snapshots.SNAPSHOT_INPUT_BASELINE
    assert len({spec.key for spec in specs}) == len(specs)
    keys = {spec.key for spec in specs} | {'department_ids'}
    for key in sorted(keys):
        assert key in known, f'Unclassified snapshot input {key}'
        baseline = known[key]
        assert baseline is not None and baseline.classification in {'captured', 'captured_safety', 'live'}, key
    for key, model in [('departments', m.Department), ('organisation', m.Organisation)]:
        fields = known[key].fields or {}
        columns = set(model.__mapper__.column_attrs.keys())
        missing = columns - fields.keys()
        assert not missing, f'Unclassified {model.__name__} columns: {sorted(missing)}'
        assert fields.keys() <= columns


def test_organisation_access_state_stays_out_of_records_and_scheduling_inputs():
    org = m.Organisation(name='Synthetic organisation', paused_at=m.now(), paused_reason='Synthetic pause',
                         pause_billed=True, closed_at=m.now(), closed_reason='Synthetic closure')
    private = {'paused_at', 'paused_reason', 'pause_billed', 'closed_at', 'closed_reason'}
    public = record(org)
    assert public['name'] == org.name and private.isdisjoint(public)
    spec = next(spec for spec in snapshots.snapshot_input_specs() if spec.model is m.Organisation)
    assert private <= spec.exclusions
    assert all(spec.baseline.fields[key] == () for key in private)


def test_general_input_moves_once_per_transaction_and_non_input_does_not(backend):
    h = backend
    with transaction(h.app.state.engine, write=True) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        before = (org.input_revision, org.availability_revision)
        location = db.get(m.Location, h.seed['locations'][0])
        location.capacity += 1
        db.flush()
        location.name = location.name + ' (stamp)'
        db.flush()
        assert (org.input_revision, org.availability_revision) == (before[0] + 1, before[1])

    with transaction(h.app.state.engine, write=True) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        before = (org.input_revision, org.availability_revision)
        identity = db.get(m.Identity, h.seed['identities']['coordinator'])
        identity.display_name = identity.display_name + ' (metadata)'
        db.flush()
        assert (org.input_revision, org.availability_revision) == before


def test_availability_input_moves_both_revisions_once_without_explicit_bump(backend):
    h = backend
    with transaction(h.app.state.engine, write=True) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        before = (org.input_revision, org.availability_revision)
        db.add(m.Availability(
            person_id=h.seed['people'][0], department_id=h.seed['department_id'],
            start=datetime(2026, 10, 4, 8, tzinfo=timezone.utc),
            end=datetime(2026, 10, 4, 9, tzinfo=timezone.utc), kind='actual_absence',
            leave_type='', counts_as_unavailable=True, private_reason='',
            recorded_by=h.seed['identities']['coordinator'], retracted=False,
        ))
        db.flush()
        db.add(m.Availability(
            person_id=h.seed['people'][0], department_id=h.seed['department_id'],
            start=datetime(2026, 10, 5, 8, tzinfo=timezone.utc),
            end=datetime(2026, 10, 5, 9, tzinfo=timezone.utc), kind='actual_absence',
            leave_type='', counts_as_unavailable=True, private_reason='',
            recorded_by=h.seed['identities']['coordinator'], retracted=False,
        ))
        db.flush()
        assert (org.input_revision, org.availability_revision) == (before[0] + 1, before[1] + 1)


def test_unresolved_input_is_an_error_in_the_guard_path(backend):
    h = backend
    with pytest.raises(ValueError, match='Unresolved snapshot input Location id='):
        with transaction(h.app.state.engine, write=True) as db:
            db.add(m.Location(department_id=m.uid(), name='Unresolvable synthetic input'))
            db.flush()


@pytest.mark.parametrize('known', [False, True])
def test_runtime_unresolved_input_stamps_touched_or_all_organisations(backend, monkeypatch, caplog, known):
    h = backend
    with transaction(h.app.state.engine, write=True) as db:
        first = db.get(m.Organisation, h.seed['organisation_id'])
        other = m.Organisation(timezone='Etc/GMT-2', name='Second synthetic organisation')
        db.add(other)
        db.flush()
        other_id = other.id
    with transaction(h.app.state.engine, write=True) as db:
        if known:
            db.get(m.Organisation, h.seed['organisation_id'])
            # Keep a strong reference: the ORM identity map uses weak references.
            touched = db.get(m.Department, h.seed['department_id'])
        monkeypatch.setenv('ROTA_ENV', 'development')
        row = m.Availability(id=m.uid(), department_id=m.uid())
        db.add(row)
        with db.no_autoflush:
            database.stamp_snapshot_inputs(db, None, None)
            ids = db.info['_snapshot_input_revisions']['availability']
            assert ids == ({h.seed['organisation_id']} if known else {h.seed['organisation_id'], other_id})
            assert any(record.levelname == 'ERROR' and type(row).__name__ in record.message and row.id in record.message
                       for record in caplog.records)
            assert db.get(m.Organisation, h.seed['organisation_id']).availability_revision > 1
            # The listener must fail closed before an invalid FK reaches the database.
            db.expunge(row)



@pytest.mark.parametrize('nested', ['commit', 'rollback'])
def test_savepoints_preserve_once_per_outer_transaction(backend, nested):
    h = backend
    with transaction(h.app.state.engine, write=True) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        before = org.input_revision
        location = db.get(m.Location, h.seed['locations'][0])
        location.capacity += 1
        db.flush()
        savepoint = db.begin_nested()
        location.capacity += 1
        db.flush()
        getattr(savepoint, nested)()
        location.capacity += 1
        db.flush()
        assert org.input_revision == before + 1

    with transaction(h.app.state.engine, write=True) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        assert org.input_revision == before + 1
        savepoint = db.begin_nested()
        db.get(m.Location, h.seed['locations'][0]).capacity += 1
        db.flush()
        savepoint.rollback()
        db.get(m.Location, h.seed['locations'][0]).capacity += 1
        db.flush()
        assert org.input_revision == before + 2


def test_live_safety_cache_reloads_after_each_flush_in_one_transaction(backend):
    from apps.api import workspace_baselines
    h = backend
    workspace = h.workspace()
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, workspace['id'])
        org = db.get(m.Organisation, h.seed['organisation_id'])
        person = db.get(m.Person, h.seed['people'][0])
        workspace_baselines._live_safety_snapshot(db, row)
        before = org.input_revision
        for label in ('First changed name', 'Second changed name'):
            person.display_name = label
            db.flush()
            assert org.input_revision == before + 1
            live = workspace_baselines._live_safety_snapshot(db, row)
            assert live['people'][person.id]['display_name'] == label


@pytest.mark.parametrize('writer', ['flush', 'insert', 'update', 'delete', 'core_session', 'bulk_pk'])
def test_all_session_write_paths_stamp_and_clear_both_memos(backend, writer):
    from apps.api.services import planning_preparation
    h = backend
    with transaction(h.app.state.engine, write=True) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        plan = {'seed': 'stamp-memo', 'at': m.now(), 'checks': []}
        planning_preparation.bind(db, plan)
        original = snapshots.prepared_snapshot_inputs(db, org)
        plan['snapshots']['old'] = b'old prepared domain inputs'
        before = org.input_revision
        location_id = h.seed['locations'][0]
        location = db.get(m.Location, location_id)
        db.info['_live_safety_sources'] = {(org.id, before, org.availability_revision): {'old': True}}
        if writer == 'flush':
            location.capacity += 1
            db.flush()
        elif writer in {'update', 'core_session', 'bulk_pk'}:
            target = m.Location.__table__ if writer == 'core_session' else m.Location
            if writer == 'bulk_pk':
                db.execute(update(target), [{'id': location_id, 'capacity': location.capacity + 1}])
            else:
                db.execute(update(target).where(target.c.id == location_id if writer == 'core_session' else m.Location.id == location_id)
                           .values(capacity=location.capacity + 1))
        else:
            db.execute(insert(m.Location), [{'id': m.uid(), 'department_id': h.seed['department_id'], 'name': 'New location',
                                            'location_type_id': location.location_type_id, 'starts_on': location.starts_on}])
            if writer == 'delete':
                db.execute(delete(m.Location).where(m.Location.name == 'New location'))
        assert org.input_revision == before + 1
        assert not db.info['_live_safety_sources']
        assert not plan['snapshots']
        assert org.id not in plan['inputs'] and org.id not in plan['input_tokens']
        snapshots.prepared_snapshot_inputs(db, org)
        db.info['_live_safety_sources'][(org.id, org.input_revision, org.availability_revision)] = {'old': True}
        location.name += ' changed again'
        db.flush()
        assert org.input_revision == before + 1
        assert not db.info['_live_safety_sources'] and org.id not in plan['inputs']
        fresh = snapshots.prepared_snapshot_inputs(db, org)
        assert fresh['locations'][location_id]['name'] == location.name
        assert fresh != original


@pytest.mark.parametrize('writer', ['update', 'update_all', 'update_from', 'delete'])
def test_reflected_session_dml_stamps_and_refreshes_target_rows(backend, writer):
    h = backend
    with transaction(h.app.state.engine, write=True) as db:
        target = m.Person(organisation_id=h.seed['organisation_id'], display_name='Synthetic stamp target')
        source = m.Person(organisation_id=h.seed['organisation_id'], display_name='Synthetic stamp source')
        db.add_all([target, source])
        db.flush()
        target_id, source_id = target.id, source.id
    with transaction(h.app.state.engine, write=True) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        before = (org.input_revision, org.availability_revision)
        target = db.get(m.Person, target_id)
        table = Table('people', MetaData(), autoload_with=db.connection())
        if writer == 'delete':
            statement = delete(table).where(table.c.id == target_id)
        elif writer == 'update_all':
            statement = update(table).values(active=False)
        elif writer == 'update_from':
            source_table = table.alias('stamp_source')
            statement = update(table).where(table.c.id == target_id, source_table.c.id == source_id,
                source_table.c.organisation_id == table.c.organisation_id).values(display_name=source_table.c.display_name)
        else:
            statement = update(table).where(table.c.id == target_id).values(active=False)
        db.execute(statement)
        assert (org.input_revision, org.availability_revision) == (before[0] + 1, before[1])
        if writer == 'delete':
            assert db.get(m.Person, target_id) is None
        elif writer == 'update_from':
            assert target.display_name == 'Synthetic stamp source'
        else:
            assert target.active is False
        source = db.get(m.Person, source_id)
        assert source.active is (writer != 'update_all')
        assert source.display_name == 'Synthetic stamp source'


def test_only_declared_exclusions_suppress_modified_rows(backend):
    h = backend
    with transaction(h.app.state.engine, write=True) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        department = db.get(m.Department, h.seed['department_id'])
        before = org.input_revision
        defaults = dict(department.generation_defaults or {})
        defaults['search_minutes'] = defaults.get('search_minutes', 1) + 1
        assert 'search_minutes' in GENERATION_RUNTIME_OPTIONS
        department.generation_defaults = defaults
        department.revision += 1
        db.flush()
        assert org.input_revision == before
        # This column was silently omitted by the previous hard-coded inclusion list.
        department.event_horizon_days += 1
        db.flush()
        assert org.input_revision == before + 1


def test_department_workflow_and_display_writes_preserve_both_input_revisions(backend):
    h = backend
    with transaction(h.app.state.engine, write=True) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        department = db.get(m.Department, h.seed['department_id'])
        route = m.ReviewRoute(department_id=department.id, name='Synthetic swap route', purpose='swap',
                              starts_on=datetime(2020, 1, 1).date(), definition={}, created_by=h.seed['identities']['admin'])
        db.add(route)
        db.flush()
        before = (org.input_revision, org.availability_revision)
        changes = {
            'swap_offer_window_days': department.swap_offer_window_days + 1,
            'swap_open_offer_cap': department.swap_open_offer_cap + 1,
            'swap_kinds_allowed': department.swap_kinds_allowed[:1],
            'swap_open_offers': not department.swap_open_offers,
            'swap_review_route_id': route.id,
            'swap_auto_prepare': not department.swap_auto_prepare,
            'swap_auto_publish': not department.swap_auto_publish,
            'policy_retire_approvals_required': 2,
        }
        for name, value in changes.items():
            assert getattr(department, name) != value, name
            setattr(department, name, value)
            db.flush()
            assert (org.input_revision, org.availability_revision) == before, name
        department.display_settings = {}
        db.flush()
        assert (org.input_revision, org.availability_revision) == before
        for key, value in display_settings().items():
            department.display_settings = {**department.display_settings, key: value}
            db.flush()
            assert (org.input_revision, org.availability_revision) == before, key


def test_agent_grant_limits_preserve_both_input_revisions_at_maximum(backend):
    h = backend
    with transaction(h.app.state.engine, write=True) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        department = db.get(m.Department, h.seed['department_id'])
        before = org.input_revision, org.availability_revision
        department.agent_idle_days = AGENT_GRANT_LIMITS['min']
        department.agent_max_days = AGENT_GRANT_LIMITS['max']
        db.flush()
        assert (org.input_revision, org.availability_revision) == before
        department.agent_max_days = AGENT_GRANT_LIMITS['min']
        db.flush()
        assert (org.input_revision, org.availability_revision) == before


def test_scheduling_changes_still_stamp_when_saved_with_swap_settings(backend):
    h = backend
    changes = {
        'wish_settings': {'types': {'prefer_off': {'allowed': False}}},
        'generation_defaults': {'mode': 'rebalance'},
        'name': 'Renamed department',
        'event_receipt_window_days': 11,
        # A display key the exclusions do not name, such as one added to the column later.
        'display_settings': {'synthetic_new_key': True},
    }
    for name, value in changes.items():
        with transaction(h.app.state.engine, write=True) as db:
            org = db.get(m.Organisation, h.seed['organisation_id'])
            department = db.get(m.Department, h.seed['department_id'])
            before = (org.input_revision, org.availability_revision)
            if name == 'generation_defaults':
                assert GenerationOptions(**department.generation_defaults).mode != value['mode']
                value = {**department.generation_defaults, **value}
            if name == 'display_settings':
                value = {**(department.display_settings or {}), **value}
            assert getattr(department, name) != value, name
            department.swap_open_offers = not department.swap_open_offers
            setattr(department, name, value)
            db.flush()
            assert (org.input_revision, org.availability_revision) == (before[0] + 1, before[1]), name


def test_mixed_settings_statement_stamps_execution_parameter_inputs(backend):
    h = backend
    table = m.Department.__table__
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        org = db.get(m.Organisation, department.organisation_id)
        before = org.input_revision, org.availability_revision
        assert department.swap_open_offers and GenerationOptions(**department.generation_defaults).mode != 'rebalance'
        defaults = {**department.generation_defaults, 'mode': 'rebalance'}
        db.execute(update(table).where(table.c.id == department.id).values(swap_open_offers=False),
                   {'generation_defaults': defaults})
        assert department.generation_defaults == defaults and department.swap_open_offers is False
    with transaction(h.app.state.engine) as db:
        department = db.get(m.Department, h.seed['department_id'])
        org = db.get(m.Organisation, department.organisation_id)
        assert department.generation_defaults == defaults and department.swap_open_offers is False
        assert (org.input_revision, org.availability_revision) == (before[0] + 1, before[1])


def test_settings_statement_distinguishes_predicates_and_runtime_options_from_inputs(backend):
    h = backend
    table = m.Department.__table__
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        org = db.get(m.Organisation, department.organisation_id)
        before = org.input_revision, org.availability_revision
        target = update(table).where(table.c.id == bindparam('target_id'))
        params = {'target_id': department.id}
        db.execute(target.values(swap_open_offers=False), params)
        assert db.scalar(select(table.c.swap_open_offers).where(table.c.id == department.id)) is False
        assert (org.input_revision, org.availability_revision) == before
        runtime = {**department.generation_defaults, 'search_minutes': 3}
        db.execute(target.values(generation_defaults=bindparam('defaults')), {**params, 'defaults': runtime})
        assert department.generation_defaults == runtime
        assert (org.input_revision, org.availability_revision) == before
        days = department.event_horizon_days + 1
        db.execute(target.values(generation_defaults=bindparam('defaults')),
                   {**params, 'defaults': {**runtime, 'search_minutes': 4}, 'event_horizon_days': days})
        assert department.event_horizon_days == days and department.generation_defaults['search_minutes'] == 4
        assert (org.input_revision, org.availability_revision) == (before[0] + 1, before[1])


def other_organisation_and_department(h):
    other_id, other_department = m.uid(), m.uid()
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Organisation(id=other_id, name='Other organisation', timezone='UTC'))
        db.flush()
        db.add(m.Department(id=other_department, organisation_id=other_id, name='Other department'))
    return other_id, other_department


@pytest.mark.parametrize('core', [True, False])
def test_mixed_settings_batch_stamps_only_the_organisation_with_scheduling_changes(backend, core):
    h = backend
    other_id, other_department = other_organisation_and_department(h)
    with transaction(h.app.state.engine, write=True) as db:
        own = db.get(m.Department, h.seed['department_id'])
        other = db.get(m.Department, other_department)
        org, untouched = (db.get(m.Organisation, key) for key in (own.organisation_id, other_id))
        before = org.input_revision, untouched.input_revision
        assert own.swap_open_offers and other.swap_open_offers
        assert own.generation_defaults.get('mode') != 'rebalance'
        assert other.generation_defaults.get('search_minutes') != 3
        key = 'target_id' if core else 'id'
        statement = update(m.Department)
        if core:
            table = m.Department.__table__
            statement = update(table).where(table.c.id == bindparam(key))
        db.execute(statement.values(swap_open_offers=False), [
            {key: other.id, 'generation_defaults': {**other.generation_defaults, 'search_minutes': 3}},
            {key: own.id, 'generation_defaults': {**own.generation_defaults, 'mode': 'rebalance'}},
        ])
        assert other.swap_open_offers is False and other.generation_defaults['search_minutes'] == 3
        assert own.swap_open_offers is False and own.generation_defaults['mode'] == 'rebalance'
        assert (org.input_revision, untouched.input_revision) == (before[0] + 1, before[1])


@pytest.mark.parametrize('assignment', ['named', 'literal_override'])
def test_settings_update_uses_the_assigned_defaults_not_the_filter(backend, assignment):
    h = backend
    table = m.Department.__table__
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        org = db.get(m.Organisation, department.organisation_id)
        before = org.input_revision, org.availability_revision
        old = department.generation_defaults
        assert old.get('mode') != 'rebalance'
        new = {**old, 'mode': 'rebalance'}
        target = update(table).where(table.c.id == department.id)
        if assignment == 'named':
            current = table.c.generation_defaults
            if db.get_bind().dialect.name == 'postgresql':
                # PostgreSQL JSON equality requires JSONB on both sides.
                from sqlalchemy.dialects.postgresql import JSONB
                current = current.cast(JSONB)
            target = target.where(current == bindparam('generation_defaults', type_=current.type))
            target = target.values(swap_open_offers=False, generation_defaults=bindparam('new_defaults'))
            params = {'generation_defaults': old, 'new_defaults': new}
        else:
            target = target.values(swap_open_offers=False, generation_defaults={**old, 'search_minutes': 3})
            params = {'generation_defaults': new}
        assert db.execute(target, params).rowcount == 1
        assert department.generation_defaults == new and department.swap_open_offers is False
        assert (org.input_revision, org.availability_revision) == (before[0] + 1, before[1])


def test_named_owner_assignment_stamps_both_organisations_despite_filter_key(backend):
    h = backend
    source_id, department_id = other_organisation_and_department(h)
    table = m.Department.__table__
    with transaction(h.app.state.engine, write=True) as db:
        source = db.get(m.Organisation, source_id)
        destination = db.get(m.Organisation, h.seed['organisation_id'])
        before = source.input_revision, destination.input_revision
        statement = update(table).where(table.c.id == department_id,
            table.c.organisation_id == bindparam('organisation_id')).values(
            swap_open_offers=False, organisation_id=bindparam('next_org'))
        result = db.execute(statement, {'organisation_id': source.id, 'next_org': destination.id})
        assert result.rowcount == 1
        moved = db.get(m.Department, department_id)
        assert moved.organisation_id == destination.id and moved.swap_open_offers is False
        assert (source.input_revision, destination.input_revision) == (before[0] + 1, before[1] + 1)


@pytest.mark.parametrize('core', [True, False])
def test_settings_batch_evaluates_each_filter_after_the_preceding_write(backend, core):
    h = backend
    other_id, other_department = other_organisation_and_department(h)
    with transaction(h.app.state.engine, write=True) as db:
        own = db.get(m.Department, h.seed['department_id'])
        other = db.get(m.Department, other_department)
        org, untouched = (db.get(m.Organisation, key) for key in (own.organisation_id, other_id))
        before = org.input_revision, untouched.input_revision
        assert own.swap_open_offers and other.swap_open_offers
        assert own.generation_defaults.get('mode') != 'rebalance'
        key = 'target_id' if core else 'id'
        if core:
            table = m.Department.__table__
            statement = update(table).where(table.c.id == bindparam(key),
                                            table.c.swap_open_offers == bindparam('expected'))
        else:
            statement = update(m.Department).where(m.Department.swap_open_offers == bindparam('expected'))
        rows = []
        for department in (own, other):
            rows.append({key: department.id, 'expected': True,
                         'generation_defaults': {**department.generation_defaults, 'search_minutes': 3}})
            # Only the first organisation matches after the preceding swap setting change.
            rows.append({key: department.id, 'expected': department is other,
                         'generation_defaults': {**department.generation_defaults, 'mode': 'rebalance'}})
        result = db.execute(statement.values(swap_open_offers=False), rows,
                            execution_options={'synchronize_session': False})
        if core:
            assert result.rowcount == 3
        assert own.swap_open_offers is False and own.generation_defaults == rows[1]['generation_defaults']
        assert other.swap_open_offers is False and other.generation_defaults == rows[2]['generation_defaults']
        assert (org.input_revision, untouched.input_revision) == (before[0] + 1, before[1])


def test_inconsistent_core_batch_cannot_partially_change_a_department(backend):
    h = backend
    table = m.Department.__table__
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        org = db.get(m.Organisation, department.organisation_id)
        before = org.input_revision
        target = update(table).where(table.c.id == bindparam('target_id')).values(swap_open_offers=False)
        with pytest.raises(ValueError, match='uniform parameter keys'):
            db.execute(target, [{'target_id': department.id, 'generation_defaults': {'mode': 'rebalance'}},
                                {'target_id': department.id}])
        db.refresh(department)
        assert department.swap_open_offers and department.generation_defaults.get('mode') != 'rebalance'
        assert org.input_revision == before


@pytest.mark.parametrize('dynamic', ['defaults', 'owner', 'filter'])
def test_callable_update_selects_and_stamps_the_actual_departments_once(backend, dynamic):
    h = backend
    source_id, department_id = other_organisation_and_department(h)
    destination_id = h.seed['organisation_id']
    table = m.Department.__table__
    calls = []

    def next_value():
        calls.append(dynamic)
        if dynamic == 'filter':
            return department_id if len(calls) == 1 else h.seed['department_id']
        return destination_id if dynamic == 'owner' else {'mode': 'rebalance'}

    with transaction(h.app.state.engine, write=True) as db:
        source, destination = (db.get(m.Organisation, key) for key in (source_id, destination_id))
        before = source.input_revision, destination.input_revision
        assert db.get(m.Department, department_id).generation_defaults == {}
        value = bindparam('computed', callable_=next_value)
        target = value if dynamic == 'filter' else department_id
        changes = {'organisation_id': value} if dynamic == 'owner' else {
            'generation_defaults': value if dynamic == 'defaults' else {'mode': 'rebalance'}}
        result = db.execute(update(table).where(table.c.id == target).values(swap_open_offers=False, **changes))
        assert result.rowcount == 1 and calls == [dynamic]
    with transaction(h.app.state.engine) as db:
        source, destination = (db.get(m.Organisation, key) for key in (source_id, destination_id))
        changed = db.get(m.Department, department_id)
        assert not changed.swap_open_offers and db.get(m.Department, h.seed['department_id']).swap_open_offers
        assert changed.organisation_id == (destination_id if dynamic == 'owner' else source_id)
        assert changed.generation_defaults == ({} if dynamic == 'owner' else {'mode': 'rebalance'})
        assert (source.input_revision, destination.input_revision) == (before[0] + 1, before[1] + (dynamic == 'owner'))


@pytest.mark.parametrize('sync, assignment', [
    (None, 'defaults'), (None, 'owner'), ('fetch', 'defaults'), ('evaluate', 'owner'),
    (False, 'defaults'), (None, 'override'), ('fetch', 'error'),
])
def test_orm_assignment_uses_one_value_through_commit(backend, sync, assignment):
    h = backend
    source_id, department_id = other_organisation_and_department(h)
    destination_id = h.seed['organisation_id']
    calls = []

    def compute():
        calls.append(assignment)
        if len(calls) > 1 or assignment == 'error':
            raise ValueError('No assignment available')
        return destination_id if assignment == 'owner' else {'mode': 'rebalance'}

    with transaction(h.app.state.engine, write=True) as db:
        source, destination = (db.get(m.Organisation, key) for key in (source_id, destination_id))
        before = source.input_revision, destination.input_revision
        department = db.get(m.Department, department_id)
        other = db.get(m.Department, h.seed['department_id'])
        value = bindparam('computed', callable_=compute)
        changes = {'organisation_id': value} if assignment == 'owner' else {'generation_defaults': value}
        statement = update(m.Department).where(m.Department.id == department_id).values(
            swap_open_offers=False, **changes)
        params = {'computed': {}} if assignment == 'override' else {}
        error = None
        try:
            db.execute(statement, params, execution_options={} if sync is None else {'synchronize_session': sync})
        except ValueError as exc:
            error = str(exc)  # Commit even if synchronization failed after the UPDATE.
        loaded = department.organisation_id, department.generation_defaults, department.swap_open_offers
        assert other.swap_open_offers and other.organisation_id == destination_id
    with transaction(h.app.state.engine) as db:
        source, destination = (db.get(m.Organisation, key) for key in (source_id, destination_id))
        department = db.get(m.Department, department_id)
        assert (source.input_revision, destination.input_revision) == (
            before[0] + (assignment in ('defaults', 'owner')), before[1] + (assignment == 'owner'))
        assert (department.organisation_id, department.generation_defaults, department.swap_open_offers) == loaded
        assert loaded == (destination_id if assignment == 'owner' else source_id,
                          {'mode': 'rebalance'} if assignment == 'defaults' else {}, assignment == 'error')
        assert calls == ([] if assignment == 'override' else [assignment])
        assert error == ('No assignment available' if assignment == 'error' else None)


@pytest.mark.parametrize('sync, predicate', [
    (None, 'changing'), (None, 'override'), (None, 'literal'), (None, 'absent'),
    ('evaluate', 'literal'), ('evaluate', 'required'), ('fetch', 'changing'), (False, 'override'),
])
def test_orm_predicate_only_synchronizes_returned_departments(backend, sync, predicate):
    h = backend
    source_id, department_id = other_organisation_and_department(h)
    destination_id, other_id = h.seed['organisation_id'], h.seed['department_id']
    calls = []

    def choose():
        calls.append(predicate)
        return department_id if predicate == 'changing' and len(calls) == 1 else other_id

    target = bindparam('target', callable_=choose)
    if predicate == 'literal':
        target = bindparam('target', value=other_id)
    if predicate == 'required':
        target = bindparam('target')
    matches = predicate != 'absent'
    params = {} if predicate == 'changing' else {'target': department_id if matches else m.uid()}
    defaults = {'mode': 'rebalance'}
    with transaction(h.app.state.engine, write=True) as db:
        source, destination = (db.get(m.Organisation, key) for key in (source_id, destination_id))
        before = source.input_revision, destination.input_revision
        department, other = (db.get(m.Department, key) for key in (department_id, other_id))
        initial = other.generation_defaults
        assert initial != defaults and other.swap_open_offers
        statement = update(m.Department).where(m.Department.id == target).values(
            generation_defaults=defaults, swap_open_offers=False).returning(m.Department)
        if sync is not None:
            statement = statement.execution_options(synchronize_session=sync)
        assert db.scalars(statement, params).all() == ([department] if matches else [])
        assert calls == ([predicate] if predicate == 'changing' else [])
        assert department.generation_defaults == (defaults if matches else {})
        assert department.swap_open_offers is not matches
        assert other.generation_defaults == initial and other.swap_open_offers
        assert (source.input_revision, destination.input_revision) == (before[0] + matches, before[1])
        # A false match in memory would swallow this legitimate edit on flush.
        other.generation_defaults, other.swap_open_offers = defaults, False
    with transaction(h.app.state.engine) as db:
        source, destination = (db.get(m.Organisation, key) for key in (source_id, destination_id))
        department, other = (db.get(m.Department, key) for key in (department_id, other_id))
        assert department.generation_defaults == (defaults if matches else {})
        assert department.swap_open_offers is not matches
        assert other.generation_defaults == defaults and not other.swap_open_offers
        assert (source.input_revision, destination.input_revision) == (before[0] + matches, before[1] + 1)


@pytest.mark.parametrize('sync', ['auto', 'evaluate', 'fetch', False])
def test_orm_savepoint_rollback_restores_reread_settings(backend, sync):
    h = backend
    defaults = {'mode': 'rebalance'}
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        org = db.get(m.Organisation, department.organisation_id)
        before, initial = org.input_revision, department.generation_defaults
        assert initial != defaults and department.swap_open_offers
        savepoint = db.begin_nested()
        statement = update(m.Department).where(m.Department.id == bindparam('target')).values(
            generation_defaults=defaults, swap_open_offers=False)
        db.execute(statement, {'target': department.id}, execution_options={'synchronize_session': sync})
        assert department.generation_defaults == defaults and not department.swap_open_offers
        assert org.input_revision == before + 1
        savepoint.rollback()
        assert department.generation_defaults == initial and department.swap_open_offers
        assert org.input_revision == before
        department.generation_defaults = defaults
    with transaction(h.app.state.engine) as db:
        department = db.get(m.Department, h.seed['department_id'])
        assert department.generation_defaults == defaults and department.swap_open_offers
        assert db.get(m.Organisation, department.organisation_id).input_revision == before + 1


@pytest.mark.parametrize('order', ['default_first', 'override_first', 'both_explicit'])
@pytest.mark.parametrize('setting', ['generation', 'runtime', 'owner'])
def test_bulk_named_defaults_preserve_each_override(backend, setting, order):
    h = backend
    first, second = (other_organisation_and_department(h) for _ in range(2))
    owners, departments = zip(first, second)
    column = 'organisation_id' if setting == 'owner' else 'generation_defaults'
    default, override, increments = {
        'generation': ({'mode': 'rebalance'}, {}, (1, 0)),
        'runtime': ({'search_minutes': 3}, {'search_minutes': 4}, (0, 0)),
        'owner': (owners[1], owners[0], (1, 1)),
    }[setting]
    mappings = [{'id': departments[0]}, {'id': departments[1], 'given': override}]
    if order == 'override_first':
        mappings.reverse()
    if order == 'both_explicit':
        mappings[0]['given'] = default
    with transaction(h.app.state.engine, write=True) as db:
        orgs = [db.get(m.Organisation, key) for key in owners]
        before = [org.input_revision for org in orgs]
        rows = [db.get(m.Department, key) for key in departments]
        statement = update(m.Department).values(swap_open_offers=False, **{column: bindparam('given', value=default)})
        db.execute(statement, mappings)
        assert [getattr(row, column) for row in rows] == [default, override]
        assert not any(row.swap_open_offers for row in rows)
    with transaction(h.app.state.engine) as db:
        rows = [db.get(m.Department, key) for key in departments]
        assert [getattr(row, column) for row in rows] == [default, override]
        assert not any(row.swap_open_offers for row in rows)
        assert [db.get(m.Organisation, key).input_revision for key in owners] == [
            value + delta for value, delta in zip(before, increments)]


@pytest.mark.parametrize('writer', ['orm', 'core', 'ordered'])
@pytest.mark.parametrize('shared', ['assignments', 'filter', 'same_default', 'explicit'])
def test_shared_update_parameters_have_one_effective_value(backend, writer, shared):
    h = backend
    source, key = other_organisation_and_department(h)
    destination = h.seed['organisation_id']
    target = m.Department if writer == 'orm' else m.Department.__table__
    columns = target if writer == 'orm' else target.c
    statement = update(target).where(columns.id == key)
    new = {'mode': 'rebalance'}
    params = {}
    if shared == 'filter':
        statement = statement.where(columns.organisation_id == bindparam('both', value=source))
        values = [(columns.organisation_id, bindparam('both', value=destination))]
    else:
        values = [(columns.generation_defaults, bindparam('both', value=new if shared == 'same_default' else {})),
                  (columns.display_settings, bindparam('both', value=new))]
        if shared == 'explicit':
            params['both'] = new
    statement = statement.ordered_values(*values) if writer == 'ordered' else statement.values(dict(values))
    accepted = shared in ('same_default', 'explicit')
    with transaction(h.app.state.engine, write=True) as db:
        before = [db.get(m.Organisation, ident).input_revision for ident in (source, destination)]
        row = db.get(m.Department, key)
        if accepted:
            db.execute(statement, params)
        else:
            with pytest.raises(ValueError, match='Conflicting defaults'):
                db.execute(statement)
        assert row.organisation_id == source
        assert row.generation_defaults == row.display_settings == (new if accepted else {})
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Department, key)
        assert row.organisation_id == source
        assert row.generation_defaults == row.display_settings == (new if accepted else {})
        assert db.get(m.Organisation, source).input_revision == before[0] + accepted
        assert db.get(m.Organisation, destination).input_revision == before[1]


@pytest.mark.parametrize('case', ['owner', 'partial', 'explicit_filter'])
def test_shared_owner_parameter_is_unambiguous_before_writing(backend, case):
    h = backend
    source, key = other_organisation_and_department(h)
    destination = h.seed['organisation_id']
    statement = update(m.Department).values(
        organisation_id=bindparam('shared', value=source), name=bindparam('shared', value=destination))
    with transaction(h.app.state.engine, write=True) as db:
        before = [db.get(m.Organisation, ident).input_revision for ident in (source, destination)]
        initial = db.get(m.Department, key).name
        if case == 'explicit_filter':
            statement = update(m.Department).where(m.Department.organisation_id == bindparam('shared', value=destination))
            db.execute(statement.values(name=bindparam('shared', value=initial)), {'shared': source})
        else:
            with pytest.raises(ValueError, match='Conflicting defaults'):
                if case == 'partial':
                    db.execute(statement, [{'id': key, 'shared': destination}, {'id': h.seed['department_id']}])
                else:
                    db.execute(statement.where(m.Department.id == key))
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Department, key)
        assert row.organisation_id == source and row.name == (source if case == 'explicit_filter' else initial)
        assert db.get(m.Department, h.seed['department_id']).organisation_id == destination
        assert db.get(m.Organisation, source).input_revision == before[0] + (case == 'explicit_filter')
        assert db.get(m.Organisation, destination).input_revision == before[1]


@pytest.mark.parametrize('writer', ['first_read', 'released', 'returning', 'core', 'bulk', 'owner', 'excluded',
                                    'second_write', 'inner_release', 'replaced'])
def test_savepoint_rollback_refreshes_current_instance_by_identity(backend, writer):
    h = backend
    source, key = other_organisation_and_department(h)
    destination = h.seed['organisation_id']
    changes = {'generation_defaults': {'mode': 'rebalance'}, 'swap_open_offers': False}
    if writer == 'owner':
        changes = {'organisation_id': destination}
    if writer == 'excluded':
        changes = {'swap_open_offers': False}
    with transaction(h.app.state.engine, write=True) as db:
        org, other = (db.get(m.Organisation, ident) for ident in (source, destination))
        before = org.input_revision, other.input_revision
        if writer == 'released':
            row = db.get(m.Department, key)
            del row
        if writer == 'second_write':
            db.info['_request_parents'] = {}
        outer = db.begin_nested()
        if writer == 'inner_release':
            inner = db.begin_nested()
        target = m.Department.__table__ if writer == 'core' else m.Department
        column = target.c.id if writer == 'core' else target.id
        statement = update(target).values(**changes)
        if writer == 'bulk':
            db.execute(statement, [{'id': key}, {'id': h.seed['department_id']}])
        else:
            statement = statement.where(column == bindparam('target'))
            if writer == 'returning':
                statement = statement.returning(m.Department)
            result = db.execute(statement, {'target': key})
        if writer == 'second_write':
            db.execute(update(m.Department).where(m.Department.id == h.seed['department_id']).values(
                swap_open_offers=False))
        if writer == 'inner_release':
            inner.commit()
        if writer == 'replaced':
            db.expunge(db.get(m.Department, key))
        row = result.scalar_one() if writer == 'returning' else db.get(m.Department, key)
        assert all(getattr(row, name) == value for name, value in changes.items())
        outer.rollback()
        assert row.generation_defaults == {} and row.swap_open_offers and row.organisation_id == source
        assert (org.input_revision, other.input_revision) == before
        for name, value in changes.items():
            setattr(row, name, value)
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Department, key)
        assert all(getattr(row, name) == value for name, value in changes.items())
        assert db.get(m.Department, h.seed['department_id']).swap_open_offers
        assert db.get(m.Organisation, source).input_revision == before[0] + (writer != 'excluded')
        assert db.get(m.Organisation, destination).input_revision == before[1] + (writer == 'owner')


@pytest.mark.parametrize('scope', ['criteria', 'bound', 'zero', 'lambda', 'hybrid', 'implicit', 'unsupported_bulk'])
def test_update_strategy_respects_the_effective_department_filter(backend, scope):
    from sqlalchemy.orm import with_loader_criteria
    h = backend
    source, key = other_organisation_and_department(h)
    destination, other_key = h.seed['organisation_id'], h.seed['department_id']
    with transaction(h.app.state.engine, write=True) as db:
        owners = [db.get(m.Organisation, ident) for ident in (source, destination)]
        before = [org.input_revision for org in owners]
        row, other = (db.get(m.Department, ident) for ident in (key, other_key))
        target = m.Department.__table__ if scope == 'hybrid' else m.Department
        statement = update(target).values(swap_open_offers=False, generation_defaults={'mode': 'rebalance'})
        if scope in ('hybrid', 'implicit'):
            statement = statement.where(m.Department.id == bindparam('target'))
            mappings = [{'target': key}, {'target': m.uid()}]
            if scope == 'implicit':
                mappings = [{'target': key, 'id': ident} for ident in (key, other_key)]
            db.execute(statement, mappings, execution_options={'synchronize_session': False})
        else:
            criterion = m.Department.id == (m.uid() if scope == 'zero' else key)
            if scope == 'bound':
                criterion = m.Department.id == bindparam('target', value=other_key)
            if scope == 'lambda':
                criterion = lambda cls: cls.id == key
            statement = statement.options(with_loader_criteria(m.Department, criterion))
            if scope == 'unsupported_bulk':
                with pytest.raises(ValueError, match='Loader criteria'):
                    db.execute(statement, [{'id': key}, {'id': other_key}])
            else:
                params = {'target': key} if scope == 'bound' else {}
                assert db.scalars(statement.returning(m.Department.id), params).all() == ([] if scope == 'zero' else [key])
        matched = scope not in ('zero', 'unsupported_bulk')
        assert row.swap_open_offers is not matched and other.swap_open_offers
        assert [org.input_revision for org in owners] == [before[0] + matched, before[1]]
    with transaction(h.app.state.engine) as db:
        row, other = (db.get(m.Department, ident) for ident in (key, other_key))
        assert row.generation_defaults == ({'mode': 'rebalance'} if matched else {})
        assert row.swap_open_offers is not matched and other.swap_open_offers
        assert db.get(m.Organisation, source).input_revision == before[0] + matched
        assert db.get(m.Organisation, destination).input_revision == before[1]


@pytest.mark.parametrize('core', [False, True])
@pytest.mark.parametrize('assignment', ['inline', 'mapping', 'owner', 'runtime', 'conflict'])
def test_unflushed_department_edit_uses_stored_settings(backend, assignment, core):
    from contextlib import nullcontext
    h = backend
    source, key = other_organisation_and_department(h)
    destination = h.seed['organisation_id']
    defaults = {'mode': 'rebalance'}
    if assignment == 'runtime':
        defaults = {'search_minutes': 4}
    column, desired = ('organisation_id', destination) if assignment == 'owner' else ('generation_defaults', defaults)
    with transaction(h.app.state.engine, write=True) as db:
        org, other = (db.get(m.Organisation, ident) for ident in (source, destination))
        before = org.input_revision, other.input_revision
        row = db.get(m.Department, key)
        setattr(row, column, desired)
        row.display_settings = {'print_min_scale': 0.8}
        target = m.Department.__table__ if core else m.Department
        pk = target.c.id if core else target.id
        statement = update(target).where(pk == key).values(swap_open_offers=False)
        with db.no_autoflush if assignment in ('owner', 'conflict') else nullcontext():
            if assignment == 'conflict':
                with pytest.raises(ValueError, match='unflushed department edit'):
                    db.execute(statement.values(generation_defaults={'mode': 'fill_gaps'}))
                assert org.input_revision == before[0]
            else:
                params = {column: desired}
                if assignment != 'mapping':
                    statement, params = statement.values(**params), {}
                db.execute(statement, params, execution_options={} if assignment == 'owner' else {'autoflush': False})
                assert org.input_revision == before[0] + (assignment != 'runtime')
                assert other.input_revision == before[1] + (assignment == 'owner')
            assert row.display_settings == {'print_min_scale': 0.8}
            assert db.scalar(select(m.Department.display_settings).where(m.Department.id == key)
                             .execution_options(autoflush=False)) == {}
            assert getattr(row, column) == desired
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Department, key)
        assert getattr(row, column) == desired and row.display_settings == {'print_min_scale': 0.8}
        assert row.swap_open_offers is (assignment == 'conflict')
        assert db.get(m.Organisation, source).input_revision == before[0] + (assignment != 'runtime')
        assert db.get(m.Organisation, destination).input_revision == before[1] + (assignment == 'owner')


@pytest.mark.parametrize('loaded', [False, True])
def test_catalogue_history_updates_without_per_item_reads(backend, loaded):
    from types import SimpleNamespace
    from sqlalchemy import event as sql_event
    from apps.api.services.common import history
    h = backend
    key = h.seed['department_id']
    actor = SimpleNamespace(department_id=key, identity_id=h.seed['identities']['admin'])
    with transaction(h.app.state.engine, write=True) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        before = org.input_revision
        revision = db.scalar(select(m.Department.catalogue_revision).where(m.Department.id == key))
        db.info['bulk'] = {'history': []}
        point = db.begin_nested()
        if loaded:
            department = db.get(m.Department, key)
            department.display_settings = {'print_min_scale': 0.8}
        statements = []

        def count(connection, cursor, statement, parameters, context, many):
            statements.append(statement.split()[0].upper())

        connection = db.connection()
        sql_event.listen(connection, 'before_cursor_execute', count)
        try:
            with db.no_autoflush:
                for index in range(20):
                    row = m.Eligibility(id=str(index), department_id=key, revision=2)
                    history(db, actor, 'eligibility.update_dates', row, 'Synthetic extension')
        finally:
            sql_event.remove(connection, 'before_cursor_execute', count)
        assert statements.count('SELECT') == 0
        assert len(db.info['bulk']['history']) == 20
        if not loaded:
            department = db.get(m.Department, key)
        assert department.catalogue_revision == revision + 20
        if loaded:
            assert department.display_settings == {'print_min_scale': 0.8}
        assert org.input_revision == before
        point.rollback()
        assert department.catalogue_revision == revision and org.input_revision == before
        db.execute(update(m.Department).where(m.Department.id == key).values(
            catalogue_revision=m.Department.catalogue_revision + 1), {'generation_defaults': {'mode': 'rebalance'}})
        assert department.catalogue_revision == revision + 1
        assert department.generation_defaults == {'mode': 'rebalance'} and org.input_revision == before + 1


@pytest.mark.parametrize('consume', ['before', 'after', 'after_outer'])
def test_returning_department_cannot_restore_rolled_back_settings(backend, consume):
    h = backend
    owner, key = other_organisation_and_department(h)
    defaults = {'mode': 'rebalance'}
    with transaction(h.app.state.engine, write=True) as db:
        org = db.get(m.Organisation, owner)
        before = org.input_revision
        point = db.begin_nested()
        db.expunge(db.get(m.Department, key))
        if consume == 'after_outer':
            inner = db.begin_nested()
        result = db.execute(update(m.Department).where(m.Department.id == key).values(
            generation_defaults=defaults, swap_open_offers=False).returning(m.Department))
        if consume == 'after_outer':
            inner.commit()
        if consume == 'before':
            row = result.scalar_one()
            assert row.generation_defaults == defaults and not row.swap_open_offers
        point.rollback()
        if consume != 'before':
            row = result.scalar_one()
        assert row is db.get(m.Department, key)
        assert row.generation_defaults == {} and row.swap_open_offers
        assert org.input_revision == before
        row.generation_defaults, row.swap_open_offers = defaults, False
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Department, key)
        assert row.generation_defaults == defaults and not row.swap_open_offers
        assert db.get(m.Organisation, owner).input_revision == before + 1


@pytest.mark.parametrize('scope', ['other', 'alias', 'applicable', 'included_alias', 'explicit'])
def test_update_resolves_only_applicable_loader_defaults(backend, scope):
    from sqlalchemy.orm import aliased, with_loader_criteria
    h = backend
    owner, key = other_organisation_and_department(h)
    entity = m.Organisation if scope == 'other' else m.Department
    if scope in ('alias', 'included_alias'):
        entity = aliased(m.Department)
    criterion = with_loader_criteria(entity, entity.id == bindparam('shared', value=key),
                                     include_aliases=scope == 'included_alias')
    statement = update(m.Department).options(criterion).where(m.Department.id == key).values(
        name=bindparam('shared', value='Updated department'), generation_defaults={'mode': 'rebalance'})
    conflict = scope in ('applicable', 'included_alias')
    with transaction(h.app.state.engine, write=True) as db:
        before = db.get(m.Organisation, owner).input_revision
        original = db.get(m.Department, key).name
        if conflict:
            with pytest.raises(ValueError, match='Conflicting defaults'):
                db.execute(statement)
        else:
            db.execute(statement, {'shared': key} if scope == 'explicit' else {})
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Department, key)
        assert row.name == (original if conflict else key if scope == 'explicit' else 'Updated department')
        assert row.generation_defaults == ({} if conflict else {'mode': 'rebalance'})
        assert db.get(m.Organisation, owner).input_revision == before + (not conflict)


@pytest.mark.parametrize('writer', ['core', 'orm', 'returning'])
def test_excluded_statement_can_be_reversed_immediately_without_stamping(backend, writer):
    h = backend
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        org = db.get(m.Organisation, department.organisation_id)
        before = org.input_revision, org.availability_revision
        assert department.swap_open_offers is True
        target = m.Department if writer == 'orm' else m.Department.__table__
        key = target.id if writer == 'orm' else target.c.id
        statement = update(target).where(key == department.id).values(swap_open_offers=False)
        if writer == 'returning':
            statement = statement.returning(key)
        result = db.execute(statement, execution_options={'synchronize_session': False})
        if writer == 'returning':
            assert result.scalars().all() == [department.id]
        assert department.swap_open_offers is False
        department.swap_open_offers = True
    with transaction(h.app.state.engine) as db:
        department = db.get(m.Department, h.seed['department_id'])
        org = db.get(m.Organisation, department.organisation_id)
        assert department.swap_open_offers is True
        assert (org.input_revision, org.availability_revision) == before


@pytest.mark.parametrize('writer, failure', [
    ('filtered', 'id'), ('filtered', 'expected'), ('filtered', 'given'),
    ('core', 'returning'), ('core', 'return_defaults'),
    ('filtered', 'returning'), ('filtered', 'return_defaults'),
    ('bulk', 'returning'), ('bulk', 'return_defaults'),
    ('core', 'constraint'), ('filtered', 'constraint'), ('bulk', 'constraint'),
])
def test_caught_batch_error_leaves_no_committable_settings_or_revision_changes(backend, writer, failure):
    from sqlalchemy.exc import IntegrityError
    h = backend
    other_id, other_department = other_organisation_and_department(h)
    departments = (h.seed['department_id'], other_department)
    organisations = (h.seed['organisation_id'], other_id)

    def state(db):
        rows = [db.get(m.Department, key) for key in departments]
        owners = [db.get(m.Organisation, key) for key in organisations]
        return ([(row.swap_open_offers, row.swap_open_offer_cap, row.generation_defaults) for row in rows],
                [(org.input_revision, org.availability_revision) for org in owners])

    with transaction(h.app.state.engine, write=True) as db:
        before = state(db)
        key = 'target_id' if writer == 'core' else 'id'
        table = m.Department.__table__
        statement = update(table).where(table.c.id == bindparam(key)) if writer == 'core' else update(m.Department)
        if writer == 'filtered':
            statement = statement.where(m.Department.swap_open_offers == bindparam('expected'))
        statement = statement.values(swap_open_offers=False)
        rows = [{key: ident, 'generation_defaults': {'mode': 'rebalance'}} for ident in departments]
        if writer == 'filtered':
            for row in rows:
                row['expected'] = True
        if failure in ('returning', 'return_defaults'):
            statement = getattr(statement, failure)(table.c.id if writer == 'core' else m.Department.id)
            error, reason = ValueError, 'cannot return'
        elif failure == 'constraint':
            rows[0]['swap_open_offer_cap'], rows[1]['swap_open_offer_cap'] = 3, 0
            error, reason = IntegrityError, None
        else:
            if failure == 'given':
                statement = statement.values(generation_defaults=bindparam('given'))
                for row in rows:
                    row['given'] = row.pop('generation_defaults')
            del rows[1][failure]
            error, reason = ValueError, 'Missing primary key or required bind'
        # Catch inside the transaction so its outer commit really runs.
        with pytest.raises(error, match=reason):
            db.execute(statement, rows, execution_options={'synchronize_session': False})
    with transaction(h.app.state.engine) as db:
        assert state(db) == before


@pytest.mark.parametrize('selected_calendar', [True, False])
@pytest.mark.parametrize('writer', ['orm', 'statement', 'core', 'bulk'])
def test_weekend_shading_stamps_only_without_an_operating_calendar(backend, selected_calendar, writer):
    h = backend
    if not selected_calendar:
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Department, h.seed['department_id']).operating_calendar_id = None
    with transaction(h.app.state.engine, write=True) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        department = db.get(m.Department, h.seed['department_id'])
        before = (org.input_revision, org.availability_revision)
        if writer == 'orm':
            department.weekend_days = [5, 6]
        elif writer == 'bulk':
            db.execute(update(m.Department), [{'id': department.id, 'weekend_days': [5, 6]}])
        else:
            target = m.Department.__table__ if writer == 'core' else m.Department
            key = target.c.id if writer == 'core' else target.id
            db.execute(update(target).where(key == department.id).values(weekend_days=[5, 6]))
        db.flush()
        assert department.weekend_days == [5, 6]
        assert (org.input_revision, org.availability_revision) == (before[0] + (not selected_calendar), before[1])


def test_one_write_changing_weekends_and_calendar_stamps_inputs(backend):
    h = backend
    with transaction(h.app.state.engine, write=True) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        department = db.get(m.Department, h.seed['department_id'])
        assert department.operating_calendar_id is not None and department.weekend_days != [5, 6]
        before = (org.input_revision, org.availability_revision)
        db.execute(update(m.Department).where(m.Department.id == department.id).values(
            weekend_days=[5, 6], operating_calendar_id=None))
        db.flush()
        assert department.weekend_days == [5, 6] and department.operating_calendar_id is None
        assert (org.input_revision, org.availability_revision) == (before[0] + 1, before[1])


@pytest.mark.parametrize('core', [False, True])
def test_bulk_input_reads_cannot_reuse_unsynchronised_identity_state(backend, core):
    h = backend
    with transaction(h.app.state.engine, write=True) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        original = snapshots.snapshot_inputs(db, org)
        target = m.Organisation.__table__ if core else m.Organisation
        key = target.c.id if core else target.id
        db.execute(update(target).where(key == org.id).values(timezone='UTC'),
                   execution_options={'synchronize_session': False})
        assert org.timezone == 'UTC' and original['organisation']['timezone'] != org.timezone
        assert snapshots.snapshot_inputs(db, org)['organisation']['timezone'] == 'UTC'


@pytest.mark.parametrize('writer', ['flush', 'deferred', 'bulk', 'runtime_expression'])
def test_ownership_moves_stamp_both_organisations(backend, monkeypatch, writer):
    h = backend
    other_id, department_id = m.uid(), m.uid()
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Organisation(timezone='Etc/GMT-2', id=other_id, name='Other synthetic organisation'))
        db.add(m.Department(id=department_id, organisation_id=h.seed['organisation_id'], name='Movable department'))
    with transaction(h.app.state.engine, write=True) as db:
        old, new = [db.get(m.Organisation, ident) for ident in (h.seed['organisation_id'], other_id)]
        before = old.input_revision, new.input_revision
        if writer == 'bulk':
            db.execute(update(m.Department).where(m.Department.id == department_id).values(organisation_id=other_id))
        elif writer == 'runtime_expression':
            monkeypatch.setenv('ROTA_ENV', 'development')
            db.execute(update(m.Department).where(m.Department.id == department_id).values(
                organisation_id=select(m.Organisation.id).where(m.Organisation.id == other_id).scalar_subquery()))
        else:
            from sqlalchemy.orm import load_only
            options = [load_only(m.Department.id)] if writer == 'deferred' else []
            db.get(m.Department, department_id, options=options).organisation_id = other_id
        db.flush()
        assert (old.input_revision, new.input_revision) == (before[0] + 1, before[1] + 1)


def test_rollback_discards_changed_prepared_inputs_but_keeps_unchanged_ones(backend):
    from apps.api.services import planning_preparation
    h = backend
    with transaction(h.app.state.engine, write=True) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        plan = {'seed': 'rollback-inputs', 'at': m.now(), 'checks': []}
        planning_preparation.bind(db, plan)
        before = snapshots.prepared_snapshot_inputs(db, org)
        db.rollback()
        assert org.id in plan['inputs']
        location = db.get(m.Location, h.seed['locations'][0])
        location.capacity += 1
        db.flush()
        changed = snapshots.prepared_snapshot_inputs(db, org)
        assert changed['locations'][location.id]['capacity'] == before['locations'][location.id]['capacity'] + 1
        db.rollback()
        assert org.id not in plan['inputs']
        assert snapshots.prepared_snapshot_inputs(db, org) == before


@pytest.mark.parametrize('bulk', [False, True])
def test_session_dml_uses_the_same_runtime_key_exclusions(backend, bulk):
    h = backend
    with transaction(h.app.state.engine, write=True) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        department = db.get(m.Department, h.seed['department_id'])
        before = org.input_revision
        defaults = {**(department.generation_defaults or {}), 'search_minutes': 3}
        if bulk:
            db.execute(update(m.Department), [{'id': department.id, 'generation_defaults': defaults}])
        else:
            db.execute(update(m.Department).where(m.Department.id == department.id).values(
                generation_defaults=bindparam('new_defaults')), {'new_defaults': defaults})
        db.flush()
        assert org.input_revision == before
        assert department.generation_defaults == defaults


def test_only_initial_private_access_is_excluded_from_reference_changes():
    exclusions = {spec.model: spec.exclusions for spec in snapshots.snapshot_input_specs()}
    changed = database._snapshot_attribute_changes
    workspace = m.Workspace(id=m.uid())
    initial = m.WorkspaceAccessVersion(id=m.uid(), workspace_id=workspace.id, visibility='private', revision=1)
    shared = m.WorkspaceAccessVersion(workspace_id=workspace.id, visibility='shared', revision=2, previous_id=initial.id)
    assert 'access_version_id' in exclusions[m.Workspace]
    assert not changed(workspace, 'access_version', None, initial, exclusions[m.Workspace])
    assert changed(workspace, 'access_version', initial, shared, exclusions[m.Workspace])
    assert changed(workspace, 'access_version', shared, initial, exclusions[m.Workspace])
    assert changed(workspace, 'access_version', shared, None, exclusions[m.Workspace])
    assert changed(m.TagMember(), 'tag', None, object(), exclusions[m.TagMember])
    assert changed(m.RotationAttachment(), 'mentorship', None, object(), exclusions[m.RotationAttachment])


def test_workspace_lifecycle_and_redate_stamp_once(h):
    rota = h.shift(h.workspace("Workspace input stamp"))['workspace']

    def input_revision():
        with transaction(h.app.state.engine) as db:
            return db.get(m.Organisation, h.seed['organisation_id']).input_revision

    # 17 Nov oracle (#1171): a lone rota's status is read by no other rota, so its submit and reopen do not advance.
    before = input_revision()
    rota = h.lifecycle(rota, 'submit')['workspace']
    assert input_revision() == before
    rota = h.lifecycle(rota, 'reopen')['workspace']
    assert input_revision() == before
    # Its own reopen is caught by the erased check, not by the input revision.
    assert h.detail(rota)['workspace']['validation_current'] is False

    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, rota['id'])
        org = db.get(m.Organisation, h.seed['organisation_id'])
        before = org.input_revision
        row.starts_on += timedelta(days=1)
        row.ends_on += timedelta(days=1)
        db.flush()
        assert org.input_revision == before + 1


def test_archiving_published_rota_refuses_old_activation_receipt(h):
    from apps.worker.main import process_one
    from .test_contextual_feasibility import activate

    published = h.publish(h.shift(h.workspace("Published input stamp"))["workspace"])["workspace"]
    target = h.shift(h.workspace("Target input stamp"))["workspace"]
    policy = h.command("coordinator", "policy.create", {
        "name": "Archive invalidation rule", "owner": "FM coordinator", "source": "Stamp regression",
        "starts_on": "2026-01-01", "definition": {"rule": {"kind": "restriction"}},
    })["record"]
    job = h.command("approver", "job.create", {
        "workspace_id": target["id"], "kind": "feasibility",
        "rule_changes": [{"policy_id": policy["id"], "expected_revision": policy["revision"]}],
    }, revision=target["revision"])["job"]
    assert process_one(h.app.state.engine)
    archived = h.command("coordinator", "workspace.archive", {"reason": "Stamp regression"},
                         published["id"], published["revision"])["workspace"]
    assert archived["archived_at"]
    with pytest.raises(Problem) as error:
        activate(h, policy, job["id"], acknowledge=True)
    assert error.value.code == "RULE_CHECK_REQUIRED"


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_archiving_before_receipt_keeps_unchanged_receipt_accepted(request, backend):
    from apps.worker.main import process_one
    from .test_contextual_feasibility import activate
    h = request.getfixturevalue(backend)

    published = h.publish(h.shift(h.workspace("Archived context"))["workspace"])["workspace"]
    archived = h.command("coordinator", "workspace.archive", {"reason": "Archive before review"},
                         published["id"], published["revision"])["workspace"]
    assert archived["archived_at"]
    target = h.shift(h.workspace("Unchanged receipt target"))["workspace"]
    policy = h.command("coordinator", "policy.create", {
        "name": "Unchanged archive receipt rule", "owner": "FM coordinator", "source": "Stamp regression",
        "starts_on": "2026-01-01", "definition": {"rule": {"kind": "restriction", "weekdays": [0]}},  # The duty is on a Sunday.
    })["record"]
    job = h.command("approver", "job.create", {
        "workspace_id": target["id"], "kind": "feasibility",
        "rule_changes": [{"policy_id": policy["id"], "expected_revision": policy["revision"]}],
    }, revision=target["revision"])["job"]
    assert process_one(h.app.state.engine)
    decision = activate(h, policy, job["id"], acknowledge=True)
    assert decision["records"][0]["status"] == "active"


def test_currency_hint_ignores_midnight_without_date_dependent_blocking_facts(h, monkeypatch):
    workspace = h.workspace("Stable time-bucket currency")
    with transaction(h.app.state.engine) as db:
        before = snapshots.currency_hint(db, db.get(m.Workspace, workspace["id"]))
    moment = m.now()
    monkeypatch.setattr(m, "clock_now", lambda: moment + timedelta(days=1))
    with transaction(h.app.state.engine) as db:
        after = snapshots.currency_hint(db, db.get(m.Workspace, workspace["id"]))
    assert before == after and "event_local_date" not in before


def test_currency_hint_moves_when_recurring_blocking_facts_depend_on_today(h, monkeypatch):
    event(h, event_type(h, blocks_duties=True, default_audience={"everyone": True}), repeat=repeat())
    workspace = h.workspace("Date-dependent event currency", start="2026-10-03", end="2026-10-11")
    with transaction(h.app.state.engine) as db:
        before = snapshots.currency_hint(db, db.get(m.Workspace, workspace["id"]))
    moment = m.now()
    monkeypatch.setattr(m, "clock_now", lambda: moment + timedelta(days=1))
    with transaction(h.app.state.engine) as db:
        after = snapshots.currency_hint(db, db.get(m.Workspace, workspace["id"]))
    assert before["event_local_date"] != after["event_local_date"]


def test_currency_hint_without_a_timezone_is_unresolved_and_cannot_match(h):
    workspace = h.workspace("Missing timezone currency")
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, workspace["id"])
        organisation = db.get(m.Organisation, h.seed["organisation_id"])
        hint = snapshots.hint_with_event_local_date(db, row, {
            "input_revision": organisation.input_revision,
            "availability_revision": organisation.availability_revision,
            "content_revision": row.content_revision,
        }, {"input_revision": organisation.input_revision,
            "availability_revision": organisation.availability_revision})
    assert hint["event_local_date"] == snapshots.HINT_DATE_UNRESOLVED
    assert not snapshots.currency_match(hint, hint)


def test_currency_hint_scopes_recurring_blocking_events_to_the_organisation(h, monkeypatch):
    from .governance_support import identity

    with transaction(h.app.state.engine, write=True) as db:
        department = m.Department(organisation_id=h.seed["organisation_id"], name="Currency scope department")
        db.add(department)
        db.flush()
        second_department_id = department.id
    identity(h, "currency_scope_coordinator", ["admin", "coordinator"], department=second_department_id)
    typ = h.configure("event_types", {
        "name": "Currency scope event type", "starts_on": "2020-01-01",
        "blocks_duties": True, "default_audience": {"everyone": True},
    }, role="currency_scope_coordinator")["record"]
    h.configure("events", {
        "event_type_id": typ["id"], "heading": "Currency scope event",
        "description": "Synthetic recurring blocker", "start": "2026-10-04T09:00:00+02:00",
        "end": "2026-10-04T10:00:00+02:00", "format": "in_person", "place": "Room B",
        "audience": {"everyone": True}, "repeat": repeat(),
    }, role="currency_scope_coordinator")
    workspace = h.workspace("Organisation-wide event currency", start="2026-10-03", end="2026-10-11")
    moment = m.now()
    monkeypatch.setattr(m, "clock_now", lambda: moment)
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, workspace["id"])
        before = snapshots.currency_hint(db, row)
    monkeypatch.setattr(m, "clock_now", lambda: moment + timedelta(days=1))
    with transaction(h.app.state.engine) as db:
        after = snapshots.currency_hint(db, db.get(m.Workspace, workspace["id"]))
    assert before["event_local_date"] != after["event_local_date"]


def test_currency_hint_uses_the_shared_snapshot_window(h, monkeypatch):
    workspace = h.workspace("Shared snapshot window currency")
    calls = []
    original = snapshots.snapshot_window

    def observed(row, timezone, **options):
        value = original(row, timezone, **options)
        calls.append(value)
        return value

    monkeypatch.setattr(snapshots, "snapshot_window", observed)
    with transaction(h.app.state.engine) as db:
        snapshots.currency_hint(db, db.get(m.Workspace, workspace["id"]))
    assert calls


def test_currency_hint_covers_recurring_events_in_the_extended_duty_run_window(h):
    from .governance_support import identity

    event(h, event_type(h, blocks_duties=True, default_audience={"everyone": True}), repeat=repeat())
    rule = h.policy({'kind': 'rest_after_duty_run', 'assignment_type_ids': [h.seed['type']],
                     'run_days': 31, 'hours': 168})
    workspace = h.workspace('Extended event currency', start='2026-11-10', end='2026-11-11')
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, workspace['id'])
        org = db.get(m.Organisation, h.seed['organisation_id'])
        now = datetime(2026, 10, 4, 8, tzinfo=timezone.utc)
        assert snapshots.event_local_date_for_hint(db, row, org, now=now) == '2026-10-04'

    identity(h, 'second_retirement_reviewer', ['approver'])
    decision = {'reason': 'Retire the synthetic duty-run rule'}
    h.command('approver', 'policy.retire', decision, rule['id'], rule['revision'])
    retired = h.command('second_retirement_reviewer', 'policy.retire', decision, rule['id'], rule['revision'])
    assert retired['record']['status'] == 'retired'
    fresh = h.workspace('Event currency after retirement', start='2026-11-10', end='2026-11-11')
    with transaction(h.app.state.engine) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        captured = db.get(m.Workspace, workspace['id'])
        current = db.get(m.Workspace, fresh['id'])
        assert snapshots.event_local_date_for_hint(db, captured, org, now=now) == '2026-10-04'
        assert snapshots.event_local_date_for_hint(db, current, org, now=now) is None


def test_untracked_json_in_mixed_write_uses_the_persisted_mode(backend):
    from sqlalchemy import inspect
    h = backend
    owner, key = other_organisation_and_department(h)
    with transaction(h.app.state.engine, write=True) as db:
        before = db.get(m.Organisation, owner).input_revision
        row = db.get(m.Department, key)
        row.generation_defaults['mode'] = 'rebalance'
        assert not inspect(row).modified
        db.execute(update(m.Department).where(m.Department.id == key).values(
            generation_defaults=row.generation_defaults, swap_open_offers=False))
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Department, key)
        assert row.generation_defaults == {'mode': 'rebalance'} and not row.swap_open_offers
        assert db.get(m.Organisation, owner).input_revision == before + 1


def test_read_receipt_preserves_independent_pending_acknowledgement(backend):
    from tests.test_announcement_receipts import notice, seen
    from tests.test_events import input_revisions
    h = backend
    content = notice(h, {'roles': ['staff']}, importance='must_acknowledge')
    key = seen(h, [content['id']])['receipts'][content['id']]['id']
    before = input_revisions(h)
    read = datetime(2026, 1, 1, tzinfo=timezone.utc)
    ack = read + timedelta(minutes=1)
    with transaction(h.app.state.engine, write=True) as db, db.no_autoflush:
        row = db.get(m.AnnouncementReceipt, key)
        assert row.acknowledged_at is None
        row.acknowledged_at = ack
        statement = update(m.AnnouncementReceipt).where(m.AnnouncementReceipt.id == key)
        db.execute(statement.values(read_at=read))
        assert row.acknowledged_at == ack
        with pytest.raises(ValueError, match='unflushed'):
            db.execute(statement.values(acknowledged_at=read))
    with transaction(h.app.state.engine) as db:
        row = db.get(m.AnnouncementReceipt, key)
        assert row.read_at.replace(tzinfo=timezone.utc) == read
        assert row.acknowledged_at.replace(tzinfo=timezone.utc) == ack
    assert input_revisions(h) == before


@pytest.mark.parametrize('core', [False, True])
@pytest.mark.parametrize('option', [False, True])
@pytest.mark.parametrize('conflict', [False, True])
def test_batch_preserves_pending_work_until_flush(backend, core, option, conflict):
    from contextlib import nullcontext
    h = backend
    owner, key = other_organisation_and_department(h)
    first = h.seed['department_id']
    mode = {'mode': 'rebalance'}
    table = m.Department.__table__
    target = 'target' if core else 'id'
    statement = update(table).where(table.c.id == bindparam(target)) if core else update(m.Department)
    statement = statement.values(swap_open_offers=False)
    rows = [{target: ident, 'generation_defaults': {}} for ident in (first, key)]
    with transaction(h.app.state.engine, write=True) as db:
        before = db.get(m.Organisation, owner).input_revision
        row = db.get(m.Department, key)
        row.display_settings = {'print_min_scale': 0.8}
        if conflict:
            row.generation_defaults = mode
        with nullcontext() if option else db.no_autoflush:
            with pytest.raises(ValueError, match='unflushed') if conflict else nullcontext():
                db.execute(statement, rows, execution_options={'autoflush': False} if option else {})
        with db.no_autoflush:
            assert db.execute(select(table.c.generation_defaults, table.c.display_settings)
                              .where(table.c.id == key)).one() == ({}, {})
            assert row.display_settings == {'print_min_scale': 0.8}
            assert db.get(m.Organisation, owner).input_revision == before
    with transaction(h.app.state.engine) as db:
        assert all(db.get(m.Department, ident).swap_open_offers is conflict for ident in (first, key))
        row = db.get(m.Department, key)
        assert row.display_settings == {'print_min_scale': 0.8} and row.generation_defaults == (mode if conflict else {})
        assert db.get(m.Organisation, owner).input_revision == before + conflict


@pytest.mark.parametrize('override', [False, True])
def test_update_applies_loader_criteria_inside_subquery(backend, override):
    from sqlalchemy.orm import with_loader_criteria
    h = backend
    other, key = other_organisation_and_department(h)
    own = h.seed['organisation_id']
    calls = []

    def excluded():
        calls.append(own)
        return own

    option = with_loader_criteria(m.Organisation, m.Organisation.id == bindparam('excluded', callable_=excluded))
    statement = update(m.Department).where(m.Department.organisation_id.not_in(
        select(m.Organisation.id))).options(option).values(generation_defaults={'mode': 'rebalance'}, swap_open_offers=False)
    with transaction(h.app.state.engine, write=True) as db:
        owners = [db.get(m.Organisation, ident) for ident in (own, other)]
        before = [org.input_revision for org in owners]
        rows = [db.get(m.Department, ident) for ident in (h.seed['department_id'], key)]
        assert db.execute(statement, {'excluded': other} if override else {}).rowcount == 1
        assert calls == ([] if override else [own])
        assert [row.swap_open_offers for row in rows] == [not override, override]
    with transaction(h.app.state.engine) as db:
        for index, ident in enumerate((own, other)):
            matched = index != int(override)
            assert db.get(m.Organisation, ident).input_revision == before[index] + matched
            row = db.get(m.Department, (h.seed['department_id'], key)[index])
            assert row.swap_open_offers is not matched
            if matched:
                assert row.generation_defaults == {'mode': 'rebalance'}


@pytest.mark.parametrize('zero', [False, True])
def test_literal_update_only_synchronises_stored_matches(backend, zero):
    h = backend
    other, key = other_organisation_and_department(h)
    own = h.seed['organisation_id']
    mode = {'mode': 'rebalance'}
    with transaction(h.app.state.engine, write=True) as db, db.no_autoflush:
        before = [db.get(m.Organisation, ident).input_revision for ident in (own, other)]
        first = db.get(m.Department, h.seed['department_id'])
        second = db.get(m.Department, key)
        original = second.name
        second.name = 'No stored match' if zero else first.name
        if zero:
            second.generation_defaults = mode
        result = db.execute(update(m.Department).where(m.Department.name == second.name).values(
            generation_defaults={} if zero else mode, swap_open_offers=False))
        assert result.rowcount == int(not zero)
        assert first.swap_open_offers is zero
        assert second.swap_open_offers and second.generation_defaults == (mode if zero else {})
        second.name = original
        if not zero:
            second.generation_defaults, second.swap_open_offers = mode, False
    with transaction(h.app.state.engine) as db:
        second = db.get(m.Department, key)
        assert second.generation_defaults == mode and second.swap_open_offers is zero
        assert db.get(m.Organisation, other).input_revision == before[1] + 1
        assert db.get(m.Organisation, own).input_revision == before[0] + (not zero)


@pytest.mark.parametrize('composite', [False, True])
def test_large_snapshot_batch_bounds_primary_key_reads(backend, composite):
    from sqlalchemy import event as sql_event
    h = backend
    engine = h.app.state.engine
    owner, department = h.seed['organisation_id'], h.seed['department_id']
    count = 1200
    if composite:
        publication = h.publish(h.shift(h.workspace())['workspace'])['publication_id']
        keys = [dict(publication_id=publication, person_id=h.seed['people'][0], metric=f'case-{i}') for i in range(count)]
        model, column = m.WishLedger, m.WishLedger.value
        start = datetime(2026, 10, 1).date()
        rows = [model(**key, department_id=department, period_start=start, period_end=start + timedelta(days=31),
                      value=1) for key in keys]
    else:
        keys = [dict(id=m.uid()) for _ in range(count)]
        model, column = m.Department, m.Department.catalogue_revision
        rows = [model(**key, organisation_id=owner, name=f'Unit {i}') for i, key in enumerate(keys)]
    with transaction(engine, write=True) as db:
        db.add_all(rows)
    reads = []

    def observe(_conn, _cursor, statement, parameters, _context, _many):
        if statement.lstrip().startswith('SELECT') and model.__tablename__ in statement:
            reads.append(len(parameters))

    with transaction(engine, write=True) as db:
        before = db.get(m.Organisation, owner).input_revision
        connection = db.connection()
        sql_event.listen(connection, 'before_cursor_execute', observe)
        try:
            db.execute(update(model).values({column: 2}), list(reversed(keys)))
        finally:
            sql_event.remove(connection, 'before_cursor_execute', observe)
        assert reads and len(reads) <= 5 and max(reads) <= 999
    with transaction(engine) as db:
        assert db.get(m.Organisation, owner).input_revision == before + composite
        saved = db.scalars(select(column).where(
            model.metric.like('case-%') if composite else model.name.like('Unit %'))).all()
        assert len(saved) == count and set(saved) == {2}


@pytest.mark.parametrize('release', [False, True])
def test_deferred_entity_after_full_rollback_cannot_lose_next_edit(backend, release):
    h = backend
    owner, key = other_organisation_and_department(h)
    mode = {'mode': 'rebalance'}
    with transaction(h.app.state.engine, write=True) as db:
        before = db.get(m.Organisation, owner).input_revision
        if release:
            point = db.begin_nested()
        result = db.execute(update(m.Department).where(m.Department.id == key).values(
            generation_defaults=mode, swap_open_offers=False).returning(m.Department))
        if release:
            point.commit()
        db.rollback()
        row = result.scalar_one()
        assert row is db.get(m.Department, key)
        assert row.generation_defaults == {} and row.swap_open_offers
        row.generation_defaults, row.swap_open_offers = mode, False
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Department, key)
        assert row.generation_defaults == mode and not row.swap_open_offers
        assert db.get(m.Organisation, owner).input_revision == before + 1


def test_released_savepoints_keep_only_active_rollback_state(backend):
    h = backend
    owner, key = other_organisation_and_department(h)
    with transaction(h.app.state.engine, write=True) as db:
        org = db.get(m.Organisation, owner)
        before = org.input_revision
        row = db.get(m.Department, key)
        outer = db.begin_nested()
        for _ in range(20):
            with db.begin_nested():
                db.execute(update(m.Department), [{'id': ident, 'generation_defaults': {'mode': 'rebalance'}}
                                                  for ident in (key, h.seed['department_id'])])
            assert list(db.info['_snapshot_input_revisions']['savepoints']) == [outer]
        assert row.generation_defaults == {'mode': 'rebalance'} and org.input_revision == before + 1
        outer.rollback()
        assert row.generation_defaults == {} and org.input_revision == before
        assert not db.info['_snapshot_input_revisions']['savepoints']


def test_scalar_returning_remains_readable_after_savepoint_release(backend):
    h = backend
    key = h.seed['department_id']
    with transaction(h.app.state.engine, write=True) as db:
        with db.begin_nested():
            result = db.execute(update(m.Department).where(m.Department.id == key).values(
                swap_open_offers=False).returning(m.Department.id, m.Department.swap_open_offers))
        assert result.one() == (key, False)


def test_snapshot_hooks_load_only_required_organisation_columns_on_historical_schema(backend):
    from datetime import date
    from sqlalchemy import event as sql_event, text
    from sqlalchemy.orm import Session
    from apps.api.db import bump_snapshot_input_revisions

    h = backend
    engine = h.app.state.engine
    with engine.begin() as conn:
        conn.execute(text('ALTER TABLE organisations DROP COLUMN share_people_between_departments'))
    reflected = MetaData()
    organisations = Table('organisations', reflected, autoload_with=engine)
    departments = Table('departments', reflected, autoload_with=engine)
    workspaces = Table('workspaces', reflected, autoload_with=engine)
    assert 'share_people_between_departments' not in organisations.c

    org_id, dept_id = h.seed['organisation_id'], h.seed['department_id']
    coordinator_id = h.seed['identities']['coordinator']

    def revisions():
        with engine.connect() as conn:
            row = conn.execute(select(organisations.c.input_revision, organisations.c.availability_revision)
                               .where(organisations.c.id == org_id)).one()
            return row.input_revision, row.availability_revision

    statements = []

    def record(_conn, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)

    sql_event.listen(engine, 'before_cursor_execute', record)
    try:
        # Reflected DML on a child table exercises organisation lookup and revision bump.
        before = revisions()
        with transaction(engine, write=True) as db:
            db.execute(departments.update().where(departments.c.id == dept_id).values(name='Updated department'))
        assert revisions() == (before[0] + 1, before[1])

        # ORM flush of an availability input exercises before_flush lookup and both revision bumps.
        before = revisions()
        with transaction(engine, write=True) as db:
            db.add(m.Availability(
                person_id=h.seed['people'][0], department_id=dept_id,
                start=datetime(2026, 10, 4, 8, tzinfo=timezone.utc),
                end=datetime(2026, 10, 4, 9, tzinfo=timezone.utc), kind='actual_absence',
                leave_type='', counts_as_unavailable=True, private_reason='',
                recorded_by=coordinator_id, retracted=False,
            ))
        assert revisions() == (before[0] + 1, before[1] + 1)

        # Direct revision bump on a fresh Session must not load newer Organisation columns.
        before = revisions()
        with transaction(engine, write=True) as db:
            bump_snapshot_input_revisions(db, [org_id], availability=True)
        assert revisions() == (before[0] + 1, before[1] + 1)

        # Reflected Organisation update plus savepoint rollback expiring the identity-map row.
        before = revisions()
        with transaction(engine, write=True) as db:
            with db.begin_nested() as savepoint:
                db.execute(organisations.update().where(organisations.c.id == org_id).values(name='Rolled back'))
                savepoint.rollback()
            db.execute(organisations.update().where(organisations.c.id == org_id).values(name='Committed org'))
        assert revisions() == (before[0] + 1, before[1])

        # Default Session(expire_on_commit=True) reusing an expired Organisation across commits.
        before = revisions()
        with Session(engine) as db:
            db.execute(departments.update().where(departments.c.id == dept_id).values(name='Session first'))
            db.commit()
            db.execute(departments.update().where(departments.c.id == dept_id).values(name='Session second'))
            db.commit()
        assert revisions() == (before[0] + 2, before[1])

        # Workspace status update with a sibling reader exercises wish-budget reader lookup.
        base = {'revision': 1, 'created_at': m.now(), 'department_id': dept_id,
                'status': 'draft', 'content_revision': 1,
                'created_by': coordinator_id, 'last_edited_by': coordinator_id}
        with engine.begin() as conn:
            conn.execute(workspaces.insert().values(
                **base, id='hist-ws-1', name='Historical rota 1',
                starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 11)))
            conn.execute(workspaces.insert().values(
                **base, id='hist-ws-2', name='Historical rota 2',
                starts_on=date(2026, 10, 11), ends_on=date(2026, 10, 18)))
        before = revisions()
        with transaction(engine, write=True) as db:
            db.execute(workspaces.update().where(workspaces.c.id == 'hist-ws-1').values(status='submitted'))
        assert revisions() == (before[0] + 1, before[1])

        assert not any('share_people_between_departments' in stmt for stmt in statements)
    finally:
        sql_event.remove(engine, 'before_cursor_execute', record)


def test_snapshot_hooks_write_through_session_on_pre_sharing_alembic_schema(migration_url):
    from alembic import command
    from sqlalchemy import event as sql_event
    from apps.api.db import bump_snapshot_input_revisions, make_engine
    from scripts.manage import alembic_config

    config = alembic_config(migration_url)
    command.upgrade(config, '0001_core')
    engine = make_engine(migration_url)
    try:
        reflected = MetaData()
        organisations = Table('organisations', reflected, autoload_with=engine)
        departments = Table('departments', reflected, autoload_with=engine)
        assert 'share_people_between_departments' not in organisations.c
        assert 'bulk_settings' not in departments.c

        org_id, dept_id = m.uid(), m.uid()
        moment = m.now()
        statements = []

        def record(_conn, _cursor, statement, _parameters, _context, _many):
            statements.append(statement)

        sql_event.listen(engine, 'before_cursor_execute', record)
        try:
            with transaction(engine, write=True) as db:
                db.execute(organisations.insert().values(
                    id=org_id, revision=1, created_at=moment, name='Historical org',
                    timezone='UTC', week_start=0, input_revision=1, availability_revision=1))
                db.execute(departments.insert().values(
                    id=dept_id, revision=1, created_at=moment, organisation_id=org_id, name='Historical dept'))
            with transaction(engine, write=True) as db:
                db.execute(departments.update().where(departments.c.id == dept_id).values(name='Updated historical dept'))
            with transaction(engine, write=True) as db:
                bump_snapshot_input_revisions(db, [org_id], availability=True)
            with engine.connect() as conn:
                row = conn.execute(select(organisations.c.input_revision, organisations.c.availability_revision)
                                   .where(organisations.c.id == org_id)).one()
            assert (row.input_revision, row.availability_revision) == (4, 2)
            assert not any('share_people_between_departments' in stmt for stmt in statements)
        finally:
            sql_event.remove(engine, 'before_cursor_execute', record)
    finally:
        engine.dispose()


@pytest.mark.parametrize('historical', [False, True])
def test_expired_modified_organisation_and_department_preserve_edits_across_hooks(backend, historical):
    from datetime import date
    from sqlalchemy import event as sql_event, text
    from sqlalchemy.orm import Session, load_only

    h = backend
    engine = h.app.state.engine
    if historical:
        with engine.begin() as conn:
            conn.execute(text('ALTER TABLE organisations DROP COLUMN share_people_between_departments'))
    reflected = MetaData()
    organisations = Table('organisations', reflected, autoload_with=engine)
    departments = Table('departments', reflected, autoload_with=engine)
    services = Table('services', reflected, autoload_with=engine)
    workspaces = Table('workspaces', reflected, autoload_with=engine)
    if historical:
        assert 'share_people_between_departments' not in organisations.c

    org_id, dept_id = h.seed['organisation_id'], h.seed['department_id']
    service_id = h.seed['services'][0]
    coordinator_id = h.seed['identities']['coordinator']
    org_opts = [load_only(m.Organisation.id, m.Organisation.name, m.Organisation.week_start,
                          m.Organisation.input_revision, m.Organisation.availability_revision)]
    dept_opts = [load_only(m.Department.id, m.Department.organisation_id, m.Department.name,
                           m.Department.generation_defaults)]

    def read_org():
        with engine.connect() as conn:
            return conn.execute(select(
                organisations.c.name, organisations.c.week_start, organisations.c.input_revision,
            ).where(organisations.c.id == org_id)).one()

    def read_dept():
        with engine.connect() as conn:
            return conn.execute(select(
                departments.c.name, departments.c.generation_defaults,
            ).where(departments.c.id == dept_id)).one()

    statements = []

    def record(_conn, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)

    sql_event.listen(engine, 'before_cursor_execute', record)
    try:
        # 1. Expired Organisation edit + Core departments UPDATE under no_autoflush.
        before_rev = read_org().input_revision
        with Session(engine) as db:
            org = db.get(m.Organisation, org_id, options=org_opts)
            db.commit()
            org.name = 'Expired org core dml'
            with db.no_autoflush:
                db.execute(departments.update().where(departments.c.id == dept_id).values(name='Core dept rename'))
            db.commit()
        org_row = read_org()
        assert org_row.name == 'Expired org core dml'
        assert org_row.input_revision == before_rev + 1
        assert read_dept().name == 'Core dept rename'

        # 2a. Expired Organisation (week_start) edited alone and flushed via commit() (deterministic order).
        orig_week_start = org_row.week_start
        solo_week_start = (orig_week_start + 1) % 7
        before_rev = org_row.input_revision
        with Session(engine) as db:
            org = db.get(m.Organisation, org_id, options=org_opts)
            db.commit()
            org.week_start = solo_week_start
            db.commit()
        org_row = read_org()
        assert org_row.week_start == solo_week_start
        assert org_row.input_revision == before_rev + 1

        # 2b. Expired Organisation (week_start) + expired Department (name) edited and flushed via commit().
        next_week_start = (solo_week_start + 1) % 7
        before_rev = org_row.input_revision
        with Session(engine) as db:
            org = db.get(m.Organisation, org_id, options=org_opts)
            dept = db.get(m.Department, dept_id, options=dept_opts)
            db.commit()
            org.week_start = next_week_start
            dept.name = 'Expired dept orm flush'
            db.commit()
        org_row = read_org()
        assert org_row.week_start == next_week_start
        assert org_row.input_revision == before_rev + 1
        assert read_dept().name == 'Expired dept orm flush'

        # 3. Expired Department (generation_defaults) + expired Organisation (week_start) during
        #    sibling workspace status update (_wish_budget_has_no_readers) under no_autoflush.
        base = {'revision': 1, 'created_at': m.now(), 'department_id': dept_id,
                'status': 'draft', 'content_revision': 1,
                'created_by': coordinator_id, 'last_edited_by': coordinator_id}
        with engine.begin() as conn:
            conn.execute(workspaces.insert().values(
                **base, id='exp-ws-1', name='Expired edit rota 1',
                starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 11)))
            conn.execute(workspaces.insert().values(
                **base, id='exp-ws-2', name='Expired edit rota 2',
                starts_on=date(2026, 10, 11), ends_on=date(2026, 10, 18)))
        third_week_start = (next_week_start + 1) % 7
        before_rev = read_org().input_revision
        with Session(engine) as db:
            org = db.get(m.Organisation, org_id, options=org_opts)
            dept = db.get(m.Department, dept_id, options=dept_opts)
            db.commit()
            org.week_start = third_week_start
            dept.generation_defaults = {'mode': 'rebalance'}
            with db.no_autoflush:
                db.execute(workspaces.update().where(workspaces.c.id == 'exp-ws-1').values(status='submitted'))
            db.commit()
        org_row = read_org()
        dept_row = read_dept()
        assert org_row.week_start == third_week_start
        assert org_row.input_revision == before_rev + 1
        assert dept_row.generation_defaults == {'mode': 'rebalance'}
        with engine.connect() as conn:
            assert conn.execute(select(workspaces.c.status).where(workspaces.c.id == 'exp-ws-1')).scalar_one() == 'submitted'

        # 4. Expired Department (name) + Core child (services) UPDATE under no_autoflush.
        before_rev = org_row.input_revision
        with Session(engine) as db:
            dept = db.get(m.Department, dept_id, options=dept_opts)
            db.commit()
            dept.name = 'Expired dept under child dml'
            with db.no_autoflush:
                db.execute(services.update().where(services.c.id == service_id).values(name='Updated child service'))
            db.commit()
        assert read_dept().name == 'Expired dept under child dml'
        assert read_org().input_revision == before_rev + 1
        with engine.connect() as conn:
            assert conn.execute(select(services.c.name).where(services.c.id == service_id)).scalar_one() == 'Updated child service'

        if historical:
            assert not any('share_people_between_departments' in stmt for stmt in statements)
    finally:
        sql_event.remove(engine, 'before_cursor_execute', record)
