"""An assignment edit is read and evaluated before its save takes the writer; the save trusts it only while nothing moved."""
from contextlib import contextmanager
from threading import local

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from apps.api import commands, db as database, models as m, snapshots
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import planning
from packages.domain import validation, validation_scope
from tests.clock_support import freeze_clock
from tests.test_be18_command_latency import edit, optional_type, worker_up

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
