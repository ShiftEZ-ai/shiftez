"""An assignment edit is read and evaluated before its save takes the writer; the save trusts it only while nothing moved."""
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from threading import local
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from apps.api import commands, db as database, errors, models as m, snapshots
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import planning
from packages.domain import validation, validation_scope
from tests.clock_support import freeze_clock
from tests.test_be18_command_latency import edit, optional_type, worker_up
from tests.test_events import event, event_type, repeat

BOTH = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)


@pytest.fixture
def world(h, monkeypatch):
    """Two bookable duties, the first with one person, and where each reading or evaluation ran."""
    freeze_clock(monkeypatch)
    typ = optional_type(h)
    first, second, *_ = h.seed['people']
    w = h.shift(h.workspace(), people=[first], typ=typ)['workspace']
    w = h.shift(w, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', people=[], typ=typ)['workspace']
    worker_up(h)
    held, under_writer, real = local(), [], database.transaction

    @contextmanager
    def tracked(engine, write=False, **options):
        with real(engine, write, **options) as db:
            before, held.writer = getattr(held, 'writer', False), write
            try:
                yield db
            finally:
                held.writer = before

    def spy(module, name):
        original = getattr(module, name)

        def called(*args, **kwargs):
            under_writer.append((name, getattr(held, 'writer', False)))
            return original(*args, **kwargs)
        monkeypatch.setattr(module, name, called)

    monkeypatch.setattr(database, 'transaction', tracked)
    spy(snapshots, '_snapshot_inputs')
    spy(validation, 'evaluate')
    spy(validation_scope, 'bounded_assignment_scope')
    shift, peer = h.detail(w)['shifts']
    under_writer.clear()
    return w, shift, peer, first, second, under_writer


def booked(shift, person, **extra):
    return {'person_id': person, 'start': shift['start'], 'end': shift['end'], **extra}


def between(monkeypatch, act):
    """Run ``act`` once, after the edit is prepared and before its save asks for the writer."""
    real, done = commands.retry_write, []

    def at_writer(engine, operation, *args, **kwargs):
        if not done and (kwargs.get('context') or {}).get('command_kind') == 'shift.update':
            done.append(True)
            act()
        return real(engine, operation, *args, **kwargs)
    monkeypatch.setattr(commands, 'retry_write', at_writer)
    return done


@pytest.mark.parametrize('move', [None, 'revision', 'input_revision', 'availability_revision', 'tenant', 'observed'])
def test_pending_group_catalogue_matches_a_fresh_read_after_flush(monkeypatch, move):
    """Count raw acquisitions for guard + provenance, independently of SQL statements or elapsed time."""
    org = m.Organisation(id='one', revision=1, input_revision=2, availability_revision=3)
    db = SimpleNamespace(info={'_assignment_reply': True, '_assignment_reply_inputs': {}})
    reference = SimpleNamespace(info={'_assignment_reply': True, '_assignment_reply_inputs': {}})
    reads, flushed = [], []

    def acquire(db, org):
        reads.append((db is reference, org.id))
        return {'organisation': snapshots.record(org), 'people': {org.id: {}},
                'policies': [{'id': 'policy', 'department_id': org.id}],
                'scheduling_facts': [{'id': 'fact', 'department_id': org.id}]}

    def flush():
        flushed.append(True)
        if move == 'observed':
            db.info['_snapshot_input_revisions'] = {'general': {org.id}, 'availability': set()}
        elif move and move != 'tenant':
            setattr(org, move, getattr(org, move) + 1)

    db.flush = flush
    monkeypatch.setattr(snapshots, '_snapshot_inputs', acquire)
    snapshots.prepared_snapshot_inputs(reference, org)
    raw = snapshots.prepared_snapshot_inputs(db, org)
    if move == 'tenant':
        org = m.Organisation(id='two', revision=1, input_revision=2, availability_revision=3)
    db.info['_finding_privacy_policies'] = dict.fromkeys(('policy', 'fact'), ('draft', None, None))
    actual = snapshots.pending_group_inputs(db, org)
    assert flushed == [True]
    # The previous path took a fresh catalogue for provenance after the same guard.
    assert actual == snapshots.snapshot_inputs(reference, org)
    assert [key for old, key in reads if old] == ['one', org.id]
    assert [key for old, key in reads if not old] == (['one', org.id] if move else ['one'])
    assert (actual is raw) == (move is None)
    assert db.info['_finding_privacy_policies'] == dict.fromkeys(('policy', 'fact'), (org.id, None, None))


@pytest.mark.parametrize('info', [{'_assignment_reply': True}, {'_assignment_reply_inputs': {}}])
def test_group_attribution_outside_a_shift_writer_does_not_use_a_preparation_or_swap_memo(monkeypatch, info):
    db = SimpleNamespace(info={**info, '_planning_preparation': {'replay': False}})
    org = m.Organisation(id='one')
    current = {'organisation': snapshots.record(org)}
    monkeypatch.setattr(snapshots, '_snapshot_inputs', lambda db, org: current)
    assert snapshots.pending_group_inputs(db, org) is current
    assert not db.info.get('_assignment_reply_inputs')


@BOTH
@pytest.mark.parametrize('scenario', ['scoped', 'moved', 'retry', 'observed'])
def test_integrated_assignment_attributes_the_edit_from_current_writer_inputs(h, monkeypatch, scenario):
    from apps.api.services import overtime_availability, planning_groups
    from tests.test_planning_groups_drafts import REASON, edit as group_edit, integrated

    freeze_clock(monkeypatch)
    person = h.seed['people'][0]
    if scenario == 'observed':
        from tests.test_overtime_volunteer import offer_rule
        offer_rule(h, person=person)
    grant = h.command('admin', 'role.grant', {'identity_id': h.seed['identities']['staff'],
        'role': 'credentialer', 'starts_on': '2026-10-04', 'ends_on': '2026-10-05', 'reason': REASON})['record']
    membership = {'conditions': [{'field': 'roles', 'values': [grant['role']]}]}
    workspace, shift, group = integrated(h, people=[person], typ=optional_type(h), membership=membership)
    worker_up(h)
    if scenario == 'moved':
        # The unrestricted coordinator skips the scoped guard. Admission has to acquire the writer's inputs.
        def advance():
            with transaction(h.app.state.engine, write=True) as db:
                db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        moved = between(monkeypatch, advance)
    if scenario == 'observed':
        # An inconclusive observation comparison must let the real flush stamp the shared draft.
        monkeypatch.setattr(overtime_availability, 'draft_observations_unchanged', lambda *_: False)
    acquire, attribute = snapshots._snapshot_inputs, planning_groups.record_group_changes
    writers, compared = [], []

    def counted(db, org, **kwargs):
        if db.connection().info.get('rota_write'):
            writers.append(db)
        return acquire(db, org, **kwargs)

    def compare(db, workspace, change, before, data):
        # A separate, uncounted reference read includes no captured draft overrides.
        fresh = acquire(db, db.get(m.Organisation, h.seed['organisation_id']))
        assert {key: data[key] for key in fresh} == fresh
        attribute(db, workspace, change, before, data)
        compared.append(db)
        if scenario == 'retry' and len(compared) == 1:
            class Conflict(Exception):
                sqlstate = '40001'
            raise OperationalError('synthetic conflict', {}, Conflict())

    monkeypatch.setattr(snapshots, '_snapshot_inputs', counted)
    monkeypatch.setattr(planning_groups, 'record_group_changes', compare)
    saved = group_edit(h, workspace, shift, [], role='admin' if scenario == 'moved' else 'coordinator')
    if scenario == 'moved':
        assert moved
    assert len(set(compared)) == len(compared) == (2 if scenario == 'retry' else 1)
    assert writers == (compared * 2 if scenario == 'observed' else compared)
    assert saved['inputs_moved'] is (scenario == 'observed')
    assert saved['workspace']['revision'] == workspace['revision'] + 1
    assert saved['health']['checked'] is False and saved['shifts'][0]['participants'] == []
    with transaction(h.app.state.engine) as db:
        change = db.get(m.ChangeSet, saved['workspace']['undo_change_id'])
        assert change.before_snapshot['_planning_group_ids'] == [group['group_id']]
        assert db.get(m.Job, saved['delta']['validation_job_id']).status == 'queued'
        receipt = db.get(m.CommandReceipt, saved['receipt_id'])
        audit = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'shift.update')).one()
        assert audit.detail['receipt_id'] == receipt.id and audit.actor_id == receipt.actor_id == change.actor_id


@BOTH
@pytest.mark.parametrize('change', ['remove', 'add', 'fix', 'lead', 'unchanged'])
def test_an_unchanged_rota_is_never_read_or_evaluated_under_the_writer(h, world, change):
    w, shift, _, first, second, under_writer = world
    people = {'remove': [], 'add': [booked(shift, first), booked(shift, second)], 'fix': [booked(shift, first, fixed=True)],
              'lead': [booked(shift, first, team_lead=True)], 'unchanged': [booked(shift, first)]}[change]
    saved = edit(h, w, shift, people)
    # The one evaluation left there is the placement gate of a person who is new to the session.
    assert {name for name, writer in under_writer if writer} <= ({'evaluate'} if change == 'add' else set())
    assert {name for name, _ in under_writer} == {'_snapshot_inputs', 'evaluate', 'bounded_assignment_scope'}
    stored = next(row for row in h.detail(saved['workspace'])['shifts'] if row['id'] == shift['id'])
    assert {p['person_id'] for p in stored['participants']} == {p['person_id'] for p in people}
    assert next(row for row in saved['shifts'] if row['id'] == shift['id'])['participants'] == stored['participants'] \
        if change != 'unchanged' else True


@BOTH
@pytest.mark.parametrize('moved', [False, True], ids=['unmoved', 'moved'])
@pytest.mark.parametrize('change', ['remove', 'add', 'fix', 'supervised'])
def test_the_save_takes_the_prepared_snapshot_only_as_if_it_had_assembled_it(h, world, monkeypatch, change, moved):
    """The snapshot, its manifest and its order equal one gathered under the writer from the saved rows, also when an
    unrelated change raised the organisation's revision after the preparation."""
    w, shift, _, first, second, _ = world
    assembled, compared = [], []
    decided, gather = snapshots._domain_snapshot, snapshots._gather_snapshot

    def gathered(db, *args, **kwargs):
        assembled.append((kwargs.get('own_shifts'), bool(db.connection().info.get('rota_write'))))
        return gather(db, *args, **kwargs)

    def compare(db, workspace, *args, **kwargs):
        data = decided(db, workspace, *args, **kwargs)
        if db.connection().info.get('rota_write') and kwargs.get('own_shifts') is None:
            fresh = gather(db, workspace, **{**kwargs, '_edit_sources': {'draft_refs': kwargs['_edit_sources']['draft_refs']}})
            assert data == fresh and list(data) == list(fresh) and type(data) is type(fresh)
            assert data.read_quality == fresh.read_quality
            compared.append(data['fingerprint'])
        return data

    if change == 'supervised':
        from tests.test_attachments import people, setup
        trainee, lead, mentor, typ = setup(h, 'preferred')
        w = h.shift(h.workspace('Supervised'), typ=typ, people=people(trainee, lead, mentor, paired=mentor))['workspace']
        shift, = h.detail(w)['shifts']
        wanted = people(trainee, lead, mentor, paired=lead)
    else:
        wanted = {'remove': [], 'add': [booked(shift, first), booked(shift, second)],
                  'fix': [booked(shift, first, fixed=True)]}[change]
    monkeypatch.setattr(snapshots, '_gather_snapshot', gathered)
    monkeypatch.setattr(snapshots, '_domain_snapshot', compare)
    if moved:
        def unrelated():
            with transaction(h.app.state.engine, write=True) as db:
                db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        between(monkeypatch, unrelated)
    evaluated = []
    monkeypatch.setattr(validation_scope, 'evaluate_assignments', lambda *args, _real=validation_scope.evaluate_assignments, **kwargs: (
        evaluated.append(True), _real(*args, **kwargs))[1])
    edit(h, w, shift, wanted)
    assert len(compared) == 1
    # Without a move only the placement gate still assembles under the writer: the inputs without any session of the rota.
    # After one the save reads once more, and evaluates nothing again: the comparison is one evaluation before and one after.
    assert [own for own, writer in assembled if writer] == [
        *([[]] if change in ('add', 'supervised') else []), *([None] if moved else [])]
    assert len(evaluated) == 2


@BOTH
@pytest.mark.parametrize('second_session, status, code', [
    ('rule approved', 422, 'EDIT_INVALID'), ('leave recorded', 422, 'PERSON_UNAVAILABLE'), ('person left', 422, 'EDIT_INVALID'),
    ('neighbour published', 422, 'EDIT_INVALID'), ('place changed', 200, None), ('settings changed', 200, None), ('baseline refreshed', 409, 'STALE_REVISION'),
    ('same duty edited', 409, 'STALE_REVISION'), ('another duty edited', 409, 'STALE_REVISION'), ('undone', 409, 'STALE_REVISION'),
    ('archived', 409, 'STALE_REVISION'), ('access withdrawn', 403, 'FORBIDDEN'),
])
def test_a_second_session_in_between_gets_the_answer_of_one_after_the_other(h, world, monkeypatch, second_session, status, code):
    w, shift, peer, first, person, under_writer = world

    def stored(cls, ident, **values):
        with transaction(h.app.state.engine, write=True) as db:
            for key, value in values.items():
                setattr(db.get(cls, ident), key, value)

    def withdraw():
        with transaction(h.app.state.engine, write=True) as db:
            identity = db.scalar(select(m.Identity.id).where(m.Identity.subject == 'coordinator'))
            for row in db.scalars(select(m.RoleBinding).where(m.RoleBinding.identity_id == identity)):
                row.revoked = True

    def publish_neighbour():
        # The person's duty the evening before leaves nine hours of rest.
        rota = h.workspace('Neighbour', start='2026-10-03', end='2026-10-04')
        h.publish(h.shift(rota, '2026-10-03T14:00:00+02:00', '2026-10-03T23:00:00+02:00', people=[person],
                          typ=shift['assignment_type_id'])['workspace'])

    if second_session == 'neighbour published':
        h.policy({'kind': 'min_rest', 'hours': 11})
    act = {
        'rule approved': lambda: h.policy({'kind': 'restriction'}, {'person_id': person}),
        'leave recorded': lambda: h.command('coordinator', 'availability.record', {
            'person_id': person, 'kind': 'recorded_leave', 'start': shift['start'], 'end': shift['end'], 'private_reason': 'Synthetic'}),
        'person left': lambda: stored(m.Person, person, active=False),
        'place changed': lambda: stored(m.Location, shift['location_id'], capacity=99),
        'settings changed': lambda: stored(m.Organisation, h.seed['organisation_id'], week_start=3),
        'neighbour published': publish_neighbour,
        'baseline refreshed': lambda: h.refresh_draft_baseline(w),
        'same duty edited': lambda: edit(h, w, shift, []),
        'another duty edited': lambda: edit(h, w, peer, [booked(peer, first)]),
        'undone': lambda: h.command('coordinator', 'workspace.undo', {'reason': 'Second session'}, w['id'], w['revision']),
        'archived': lambda: h.command('coordinator', 'workspace.archive', {'reason': 'Second session'}, w['id'], w['revision']),
        'access withdrawn': withdraw,
    }[second_session]
    done = between(monkeypatch, lambda: (act(), under_writer.clear()))
    reply = edit(h, w, shift, [booked(shift, first), booked(shift, person)], status=status)
    assert done and reply.get('error', {}).get('code') == code
    if status == 200:
        # What was prepared is dropped: the save reads and evaluates the current inputs itself.
        assert {'_snapshot_inputs', 'evaluate', 'bounded_assignment_scope'} == {name for name, writer in under_writer if writer}


CONCERNING = {
    'person': lambda h, db, person, shift: setattr(db.get(m.Person, person), 'tags', ['Synthetic tag']),
    'weekly availability': lambda h, db, person, shift: db.add(m.AvailabilityPattern(
        department_id=h.seed['department_id'], person_id=person, status='active', starts_on=date(2026, 9, 1),
        created_by=h.seed['identities']['coordinator'], start_time='00:00', end_time='24:00',
        weekdays=[datetime.fromisoformat(shift['start']).weekday()])),
    'skill': lambda h, db, person, shift: setattr(db.scalars(select(m.CapabilityGrant).where(
        m.CapabilityGrant.person_id == person)).first(), 'revoked', True),
}


@BOTH
@pytest.mark.parametrize('kind', [*CONCERNING, 'leave', 'rule', 'another rota of the same person'])
def test_a_change_that_concerns_the_edit_is_evaluated_again_under_the_writer(h, world, monkeypatch, kind):
    """Nobody is new to the session, so no earlier gate answers for the comparison of the two snapshots."""
    w, shift, _, person, _, _ = world
    evaluated, evaluate = [], validation_scope.evaluate_assignments

    def recorded(data, *args, **kwargs):
        evaluated.append(data['fingerprint'])
        return evaluate(data, *args, **kwargs)

    def concern():
        if kind == 'leave':
            h.command('coordinator', 'availability.record', {'person_id': person, 'kind': 'recorded_leave', 'start': shift['start'],
                                                             'end': shift['end'], 'private_reason': 'Synthetic'})
        elif kind == 'rule':
            h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'week'})
        elif kind == 'another rota of the same person':
            rota = h.workspace('Neighbour', start='2026-10-03', end='2026-10-04')
            h.publish(h.shift(rota, '2026-10-03T08:00:00+02:00', '2026-10-03T12:00:00+02:00', people=[person],
                              typ=shift['assignment_type_id'])['workspace'])
        else:
            with transaction(h.app.state.engine, write=True) as db:
                CONCERNING[kind](h, db, person, shift)
        evaluated.append('moved')

    monkeypatch.setattr(validation_scope, 'evaluate_assignments', recorded)
    between(monkeypatch, concern)
    saved = edit(h, w, shift, [booked(shift, person, fixed=True)])
    prepared, under_writer = evaluated[:evaluated.index('moved')], evaluated[evaluated.index('moved') + 1:]
    # One evaluation before the edit and one after it, for the preparation and again for the save, on other inputs.
    assert len(prepared) == len(under_writer) == 2 and not set(prepared) & set(under_writer)
    assert saved['delta']['current_fingerprint'] == under_writer[-1]


@BOTH
@pytest.mark.parametrize('conflicts', [0, 1, 2])
def test_a_save_ends_however_often_others_save_before_it(h, world, monkeypatch, conflicts):
    """One preparation, never a second: under the writer nobody else can save, so the save finishes there whatever moved.
    Only a conflict the database reports repeats the save, at most twice, and then it reads everything itself."""
    w, shift, _, first, _, under_writer = world
    prepared, writers = [], []
    prepare, changed, write = planning.prepare_assignment_edit, planning.changed, database.transaction

    class Conflict(Exception):
        sqlstate = '40001'

    @contextmanager
    def after_another_save(engine, writing=False, **options):
        writing = options.pop('write', writing)
        if writing and (options.get('context') or {}).get('command_kind') == 'shift.update':
            with write(engine, True) as db:
                db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
            under_writer.clear()
            writers.append(True)
        with write(engine, writing, **options) as db:
            yield db

    def conflicting(*args, **kwargs):
        if len(writers) <= conflicts:
            raise OperationalError('synthetic conflict', {}, Conflict())
        return changed(*args, **kwargs)

    monkeypatch.setattr(planning, 'prepare_assignment_edit', lambda *args: (prepared.append(True), prepare(*args))[1])
    monkeypatch.setattr(planning, 'changed', conflicting)
    monkeypatch.setattr(database, 'transaction', after_another_save)
    saved = edit(h, w, shift, [booked(shift, first, fixed=True)])
    assert saved['workspace']['revision'] == w['revision'] + 1
    assert (len(prepared), len(writers)) == (1, conflicts + 1)
    assert (('evaluate', True) in under_writer) == bool(conflicts)


@BOTH
def test_an_unrelated_write_in_between_costs_a_new_read_but_no_new_evaluation(h, world, monkeypatch):
    w, shift, _, first, second, under_writer = world
    done = between(monkeypatch, lambda: h.command('coordinator', 'availability.record', {
        'person_id': second, 'kind': 'recorded_leave', 'start': '2027-06-01T08:00:00+02:00', 'end': '2027-06-01T12:00:00+02:00',
        'private_reason': 'Synthetic'}))
    edit(h, w, shift, [])
    assert done and {name for name, writer in under_writer if writer} == {'_snapshot_inputs'}


@BOTH
def test_a_new_name_in_between_is_evaluated_again(h, world, monkeypatch):
    """The fingerprint leaves names out, a finding's message may not: a renamed person is evaluated again."""
    w, shift, peer, first, second, under_writer = world
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'})

    def rename():
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Person, first).display_name = 'Renamed Colleague'
        under_writer.clear()
    between(monkeypatch, rename)
    edit(h, w, peer, [booked(peer, first)], status=(200, 422))
    assert ('evaluate', True) in under_writer


@BOTH
def test_an_event_that_ends_in_between_no_longer_blocks(h, monkeypatch):
    """A repeating event stops blocking when it ends, and no revision moves: the save looks at the clock itself."""
    begins = datetime(2026, 10, 4, 6, tzinfo=timezone.utc)
    freeze_clock(monkeypatch, begins - timedelta(days=30))
    person = h.seed['people'][0]
    w = h.shift(h.workspace(), people=[], typ=optional_type(h))['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).event_horizon_days = 7
    typ = event_type(h, blocks_duties=True, default_audience={'person_ids': [person]})
    event(h, typ, repeat=repeat())
    h.clients.clear()
    freeze_clock(monkeypatch, begins - timedelta(seconds=1))
    worker_up(h)
    shift, = h.detail(w)['shifts']
    wanted = [booked(shift, person)]
    assert edit(h, w, shift, wanted, status=422)['error']['code'] == 'EDIT_INVALID'

    def two_hours_later():
        freeze_clock(monkeypatch, begins + timedelta(hours=2, seconds=1))
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.WorkerHeartbeat, 'be18-test-worker').last_seen_at = m.now()
    done = between(monkeypatch, two_hours_later)
    saved = edit(h, w, shift, wanted)
    assert done and saved['workspace']['revision'] == w['revision'] + 1


@BOTH
def test_sessions_inspected_before_the_writer_are_not_inspected_again(h, world, monkeypatch):
    """Formats this version only reads are refused in every save. The saved sessions were inspected with the preparation."""
    w, shift, _, _, _, _ = world
    inspected, inspect_value = [], errors.may_hold_new_format

    def inspecting(value):
        inspected.append(value)
        return inspect_value(value)

    monkeypatch.setattr(errors, 'may_hold_new_format', inspecting)
    edit(h, w, shift, [])
    lists = [value for value in inspected if isinstance(value, list) and 'participants' in value[0]]
    # Under the writer: the change set without them, then the receipt with the one session of the reply.
    written = [value['shifts'] for value in inspected if isinstance(value, dict) and 'shifts' in value]
    assert [len(rows) for rows in lists] == [2]
    assert written[0] is None and [[row['id'] for row in rows] for rows in written[1:]] == [[shift['id']]]
    with transaction(h.app.state.engine) as db:
        from apps.api.change_snapshots import DELTA_FORMAT, materialize_before_snapshot
        from apps.api.snapshots import workspace_content
        change = db.scalars(select(m.ChangeSet).where(m.ChangeSet.workspace_id == w['id'])
                            .order_by(m.ChangeSet.resulting_content_revision.desc())).first()
        assert change.before_snapshot['_snapshot_format'] == DELTA_FORMAT
        assert [row['id'] for row in change.before_snapshot['shifts']] == [shift['id']]
        restored = materialize_before_snapshot(change.before_snapshot, workspace_content(db, db.get(m.Workspace, w['id'])))
        assert restored['shifts'] == lists[0]


@BOTH
def test_a_format_this_version_only_reads_is_refused_as_before(h, world):
    w, shift, peer, _, _, _ = world
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Shift, peer['id'])
        # Stored by a newer version: written past the guard, as an older process finds it.
        db.execute(update(m.Shift).where(m.Shift.id == row.id).values(
            type_snapshot={**row.type_snapshot, 'weekly_rounds': []}))
    assert edit(h, w, shift, [], status=409)['error']['code'] == 'SUPERVISION_READ_ONLY'
    assert h.detail(w)['workspace']['revision'] == w['revision']


@BOTH
def test_a_retried_save_reads_and_evaluates_everything_itself(h, world, monkeypatch):
    w, shift, _, first, second, under_writer = world
    changed, failed = planning.changed, []

    class Conflict(Exception):
        sqlstate = '40001'

    def conflict_once(*args, **kwargs):
        if not failed:
            failed.append(True)
            under_writer.clear()
            raise OperationalError('synthetic conflict', {}, Conflict())
        return changed(*args, **kwargs)

    monkeypatch.setattr(planning, 'changed', conflict_once)
    saved = edit(h, w, shift, [])
    assert failed and saved['workspace']['revision'] == w['revision'] + 1
    assert {'_snapshot_inputs', 'evaluate'} <= {name for name, writer in under_writer if writer}


@pytest.mark.parametrize('error', [Problem(409, 'STALE_INPUTS', 'Synthetic'), OperationalError('synthetic', {}, Exception())])
def test_a_failed_preparation_leaves_the_save_to_decide(h, world, monkeypatch, error):
    w, shift, _, _, _, under_writer = world

    def fail(*args):
        raise error
    monkeypatch.setattr(planning, 'prepare_assignment_edit', fail)
    assert edit(h, w, shift, [])['workspace']['revision'] == w['revision'] + 1
    assert ('evaluate', True) in under_writer


def test_what_was_prepared_for_one_rota_is_not_used_for_another(h, world, monkeypatch):
    w, shift, _, _, _, under_writer = world
    prepare = planning.prepare_assignment_edit

    def of_another_rota(*args):
        prepared = prepare(*args)
        prepared.rota = m.uid(), prepared.rota[1]
        return prepared
    monkeypatch.setattr(planning, 'prepare_assignment_edit', of_another_rota)
    edit(h, w, shift, [])
    assert ('_snapshot_inputs', True) in under_writer and ('evaluate', True) in under_writer
