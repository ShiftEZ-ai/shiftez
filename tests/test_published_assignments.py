"""Issued assignments and the lifetime of a person's reservation."""
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import published_assignments as reservations, schedule
from packages.contracts.schemas import MAX_DUTY_DURATION_MINUTES
from packages.domain.overlap import overlap_dates
from packages.domain.time import aware, within_duty_duration_limit
from .test_period_lanes_migration import END, START, period, publication, sibling

A = m.PublishedAssignment


def duty(person, start=START, end=END, **changes):
    participant = dict(id=m.uid(), person_id=person, start=start.isoformat(), end=end.isoformat())
    return dict(start=start.isoformat(), end=end.isoformat(), participants=[participant]) | changes


def test_issued_uses_session_day_but_reserves_the_full_person_envelope():
    # Midnight in the issuing zone is 22:00 UTC. The person comes after midnight to an earlier session.
    midnight = aware('2026-01-02T00:00:00+02:00')
    night = duty('one', midnight, midnight + timedelta(hours=4))
    night['start'] = (midnight - timedelta(hours=2)).isoformat()
    night['participants'][0]['segments'] = [{'start': midnight.isoformat(), 'end': (midnight + timedelta(hours=1)).isoformat()}]
    shifts = [night, duty('two', midnight, midnight + timedelta(hours=2)),
              duty('three', cancelled=True), duty('four', closed=True)]
    issued = SimpleNamespace(snapshot={'timezone': 'Europe/Athens', 'shifts': shifts},
                             effective_until=date(2026, 1, 2), id='issue', workspace_id='rota', department_id='unit')
    rows = list(reservations._issued('tenant', issued, 'UTC'))
    assert [(r['person_id'], r['blocks_person_time']) for r in rows] == [('one', True), ('three', False), ('four', False)]
    assert rows[0] == dict(organisation_id='tenant', department_id='unit', publication_id='issue',
                           workspace_id='rota', assignment_id=night['participants'][0]['id'], person_id='one',
                           starts_at=midnight, ends_at=midnight + timedelta(hours=4),
                           blocks_person_time=True, status='published')


@pytest.mark.parametrize('name, overlap', [('published_assignments_overlap', True),
                                           ('workspaces_period_overlap', False), (None, False)])
def test_only_the_named_exclusion_is_a_person_conflict(name, overlap):
    original = SimpleNamespace(diag=SimpleNamespace(constraint_name=name))
    assert reservations._overlap_error(IntegrityError(None, None, original)) is overlap


@pytest.mark.parametrize('worked, expected', [(False, None), (True, date(2026, 1, 3)), (None, date(2026, 1, 3))])
def test_legacy_archive_counts_through_its_last_local_day(worked, expected):
    issued = SimpleNamespace(starts_on=date(2026, 1, 1), ends_on=date(2026, 2, 1), effective_until=None)
    counted = reservations._counted(issued, aware('2026-01-01T23:00Z'), 'Europe/Athens', worked)
    assert (counted.effective_until if counted else None) == expected
    assert issued.effective_until is None


def test_zone_change_checks_the_instant_of_each_effective_cutoff():
    end = date(2026, 1, 2)
    noon = aware('2026-01-01T12:00Z')

    def period_row(name, archive=None, trim=None, worked=True):
        return SimpleNamespace(id=name, starts_on=START.date(), ends_on=date(2026, 1, 3),
                               effective_until=trim, archived_at=archive, worked=worked)

    periods = [period_row('archived', noon), period_row('trimmed', trim=end),
               period_row('unworked', noon, worked=False), period_row('whole'),
               period_row('finished', noon + timedelta(days=2))]
    for old, new in [('Europe/Athens', 'UTC'), ('UTC', 'Europe/Athens')]:
        assert reservations._changed_cutoffs(periods, old, new) == ({}, {'archived': end, 'trimmed': end}, [])
    assert reservations._changed_cutoffs(periods, 'UTC', 'Europe/London') == ({}, {}, [])
    crossing = [period_row('extended', aware('2026-01-01T23:30Z')),
                period_row('restored', aware('2025-12-31T23:30Z'))]
    assert reservations._changed_cutoffs(crossing, 'UTC', 'Europe/Athens') == (
        {'extended': date(2026, 1, 3), 'restored': end}, {}, [])
    assert reservations._changed_cutoffs(crossing, 'Europe/Athens', 'UTC') == (
        {'extended': end}, {}, ['restored'])


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)])
def backend(request):
    return request.getfixturevalue(request.param)


def issue(db, seed, shifts, *, project=True, zone="UTC", workspace_values=None, **changes):
    """An older writer may have only a snapshot, with no projection or live assignment rows."""
    workspace = period(seed, status='published', **(workspace_values or {}))
    db.execute(m.Workspace.__table__.insert(), workspace)
    snapshot = {'shifts': shifts}
    if zone is not None:
        snapshot['timezone'] = zone
    values = publication(workspace, snapshot=snapshot, **changes)
    db.execute(m.Publication.__table__.insert(), values)
    pub = db.get(m.Publication, values['id'])
    if project:
        reservations.publish(db, SimpleNamespace(**seed), pub, None, None, [])
    return pub


@pytest.mark.parametrize('legacy', [True, False])
def test_cross_department_conflict_is_private_and_rolls_back_even_for_legacy(backend, legacy):
    seed = backend.seed
    person = seed['people'][0]
    with transaction(backend.app.state.engine, write=True) as db:
        prior = issue(db, sibling(db, seed), [duty(person)], project=not legacy)
        start = END - timedelta(microseconds=1)
        with pytest.raises(Problem) as refused, db.begin_nested():
            issue(db, seed, [duty(person, start, END + timedelta(hours=1))])
        error = refused.value
        assert (error.status, error.code, error.details) == (409, 'OVERLAPPING_PUBLISHED_PERSON_TIME', None)
        assert not any(key in error.message for key in (person, prior.department_id, prior.id))
        assert db.scalars(select(m.Publication.id)).all() == [prior.id]
        assert db.scalars(select(A.publication_id)).all() == ([] if legacy else [prior.id])

        after = duty(person, END, END + timedelta(hours=1))
        new = issue(db, seed, [after, duty(person, closed=True), duty(person, cancelled=True)])
        reservations.publish(db, SimpleNamespace(**seed), new, None, None, [])
        rows = db.execute(select(A.assignment_id, A.blocks_person_time).where(A.publication_id == new.id)).all()
        assert sorted(rows) == sorted((s['participants'][0]['id'], s == after) for s in new.snapshot['shifts'])


def test_legacy_scope_uses_tenant_and_effective_days(backend):
    seed = backend.seed
    person = seed['people'][0]
    with transaction(backend.app.state.engine, write=True) as db:
        # Deliberately repeat an opaque identifier in another tenant's JSON. No foreign live person is read.
        issue(db, sibling(db, seed, foreign=True), [duty(person)], project=False)
        start = START + timedelta(days=1)
        issue(db, sibling(db, seed), [duty(person, start, start + timedelta(hours=1))],
              project=False, effective_until=start.date())
        new = issue(db, seed, [duty(person), duty(person, start, start + timedelta(hours=1))])
        assert db.scalars(select(A.publication_id)).all() == [new.id, new.id]


def test_invalid_legacy_interval_cannot_silently_free_a_person(backend):
    seed = backend.seed
    person = seed['people'][0]
    with transaction(backend.app.state.engine, write=True) as db:
        prior = issue(db, sibling(db, seed), [duty(person, END, START)], project=False)
        with pytest.raises(Problem) as refused, db.begin_nested():
            issue(db, seed, [duty(person)])
        assert (refused.value.status, refused.value.code, refused.value.details) == (
            409, 'INVALID_PUBLISHED_PERSON_TIME', None)
        assert db.scalars(select(m.Publication.id)).all() == [prior.id]
        assert not db.scalar(select(A.id))


def test_exclusion_after_preflight_becomes_the_same_safe_refusal(backend, monkeypatch):
    seed = backend.seed
    person = seed['people'][0]
    with transaction(backend.app.state.engine, write=True) as db:
        prior = issue(db, sibling(db, seed), [duty(person)])
        # Simulate a stale read. The real database exclusion/trigger still sees the winner.
        monkeypatch.setattr(reservations, '_existing', lambda *args: ())
        with pytest.raises(Problem) as refused, db.begin_nested():
            issue(db, seed, [duty(person)])
        error = refused.value
        assert (error.status, error.code, error.details) == (409, 'OVERLAPPING_PUBLISHED_PERSON_TIME', None)
        assert db.scalars(select(A.publication_id)).all() == [prior.id]
        assert db.scalars(select(m.Publication.id)).all() == [prior.id]


def active(db):
    return sorted((row.publication_id, row.person_id, aware(row.starts_at), aware(row.ends_at))
                  for row in db.scalars(select(A).where(A.status == 'published', A.blocks_person_time)))


def test_replacement_then_amendment_keeps_just_the_issued_days(backend):
    from .test_schedule_overlaps import DAY4, published_rota, replacement
    h = backend
    first, second, third = h.seed['people']
    old = published_rota(h)
    later = h.publish(replacement(h, old))['publication_id']
    early = (first, *map(aware, DAY4))
    late = (later, second, aware('2026-10-09T11:00Z'), aware('2026-10-09T15:00Z'))
    with transaction(h.app.state.engine) as db:
        assert active(db) == sorted([(old, *early), late])
        assert sorted(db.scalars(select(A.status).where(A.publication_id == old))) == [
            'published', 'superseded', 'superseded']

    added = ('2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')
    change = h.shift(h.workspace('Amend earlier days', base=old), *added, people=[third])['workspace']
    amended = h.publish(change)['publication_id']
    with transaction(h.app.state.engine) as db:
        assert active(db) == sorted([(amended, *early), (amended, third, *map(aware, added)), late])
        assert list(db.scalars(select(A.status).where(A.publication_id == old))) == ['superseded'] * 3


def test_archiving_correcting_and_restoring_reserve_only_counted_duties(backend):
    from .test_archived_days_are_free import archive, restore, running, say
    h = backend
    published = running(h)

    def statuses():
        with transaction(h.app.state.engine) as db:
            return db.scalars(select(A.status).where(A.publication_id == published['publication_id'])
                              .order_by(A.starts_at)).all()

    archived = archive(h, published['workspace'])
    assert statuses() == ['published', 'superseded']
    say(h, archived, False)
    assert statuses() == ['superseded', 'superseded']
    say(h, archived, True)
    assert statuses() == ['published', 'superseded']
    restore(h, archived)
    assert statuses() == ['published', 'published']


def test_peer_dates_cover_a_repeated_hour_and_unknown_issuing_offsets():
    start, end = aware('2026-10-31T23:30-04:00'), aware('2026-11-02T11:30-05:00')
    assert within_duty_duration_limit(start, end, MAX_DUTY_DURATION_MINUTES, 'America/New_York')
    lo = end - timedelta(minutes=15)
    assert overlap_dates(lo, end, 'America/New_York')[0] == date(2026, 10, 31)
    assert overlap_dates(lo, end)[0] <= date(2026, 10, 31)
    # A 36-hour duty that started at 23:30 in UTC-12 still belongs to the earlier date.
    near_end = aware('2026-01-02T11:15-12:00')
    assert overlap_dates(near_end, near_end)[0] <= date(2025, 12, 31)


def worked_again(h, workspace_id, *, conflict, role='coordinator'):
    """Exercise the actual correction command, including the rollback of its earlier archive edits."""
    with transaction(h.app.state.engine) as db:
        before = db.get(m.Workspace, workspace_id)
        assert before.archive_state['worked'] is False
        state, revision = before.archive_state, before.revision
        held = active(db)
    reply = h.command(role, 'workspace.worked', {'worked': True, 'reason': 'Correct worked days'},
                      workspace_id, revision, status=409 if conflict else 200)
    with transaction(h.app.state.engine) as db:
        after = db.get(m.Workspace, workspace_id)
        if conflict:
            assert reply['error']['code'] == 'OVERLAPPING_PUBLISHED_PERSON_TIME'
            assert not reply['error'].get('details')
            assert (after.archive_state, after.revision, active(db)) == (state, revision, held)
        else:
            assert reply['worked'] and after.archive_state['worked'] and after.revision == revision + 1
            assert len(active(db)) == len(held) + 1


@pytest.mark.parametrize('archived, issued_zone, original, changed, before, after', [
    (True, None, 'Europe/Athens', 'UTC', False, True),
    (False, None, 'Europe/Athens', 'UTC', False, True),
    (True, None, 'UTC', 'Europe/Athens', True, False),
    (False, None, 'UTC', 'Europe/Athens', True, False),
    (True, 'Europe/Athens', 'Europe/Athens', 'UTC', False, False),
    (False, 'UTC', 'UTC', 'Europe/Athens', True, True),
])
def test_same_cutoff_day_reserves_only_duties_before_issued_midnight(
        backend, archived, issued_zone, original, changed, before, after):
    from .conftest import grant_branding_editor
    from .test_organisation_settings import save

    h = grant_branding_editor(backend)
    save(h, timezone=original)
    person = h.seed['people'][0]
    late = aware('2026-01-01T23:30Z')
    finish = late + timedelta(hours=1)
    with transaction(h.app.state.engine, write=True) as db:
        peer = sibling(db, h.seed)
        workspace = dict(ends_on=date(2026, 1, 3))
        if archived:
            workspace.update(archived_at=aware('2026-01-01T12:00Z'), archive_state={'worked': True})
        prior = issue(db, peer, [duty(person), duty(person, late, finish)], zone=issued_zone,
                      project=not archived, workspace_values=workspace,
                      effective_until=None if archived else date(2026, 1, 2))
        if archived:
            reservations.archive_changed(db, SimpleNamespace(**peer), db.get(m.Workspace, prior.workspace_id))
        early_row, late_row = (prior.id, person, START, END), (prior.id, person, late, finish)
        assert active(db) == ([early_row, late_row] if before else [early_row])
        candidate = issue(db, h.seed, [duty(person, late, finish)], project=False, workspace_values=dict(
            archived_at=aware('2026-01-02T12:00Z'), archive_state={'status': 'published', 'worked': False}))
        target = candidate.workspace_id

    save(h, timezone=changed)
    with transaction(h.app.state.engine) as db:
        counted, = schedule.counted_publications(db, [peer['department_id']])
        assert counted.effective_until == date(2026, 1, 2)
        shifts = schedule.in_force_shifts(counted, counted.snapshot['shifts'], schedule.publication_zone(db, counted))
        assert [aware(shift['start']) for shift in shifts] == ([START, late] if after else [START])
        assert active(db) == ([early_row, late_row] if after else [early_row])
    worked_again(h, target, conflict=after)
    if before and not after:
        reply = save(h, timezone=original, status=409)
        assert reply['error']['code'] == 'OVERLAPPING_PUBLISHED_PERSON_TIME'
        with transaction(h.app.state.engine) as db:
            assert db.get(m.Organisation, h.seed['organisation_id']).timezone == changed
            assert active(db) == sorted([early_row, (candidate.id, person, late, finish)])


@pytest.mark.parametrize('zone, day, overlap', [
    ('America/New_York', 2, True), ('America/New_York', 2, False), ('Pacific/Kiritimati', 3, True)])
def test_worked_correction_checks_legacy_duty_through_the_repeated_hour(backend, zone, day, overlap):
    h = backend
    first, last = aware('2026-10-31T23:30-04:00'), aware('2026-11-02T11:30-05:00')
    person = h.seed['people'][0]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = zone
        issue(db, sibling(db, h.seed), [duty(person, first, last)], project=False, zone='America/New_York',
              workspace_values=dict(starts_on=date(2026, 10, 31), ends_on=date(2026, 11, 1)))
        begin = last - timedelta(minutes=15) if overlap else last
        candidate = issue(db, h.seed, [duty(person, begin, last + timedelta(hours=1))], project=False, zone=zone,
                          workspace_values=dict(starts_on=date(2026, 11, day), ends_on=date(2026, 11, day + 1),
                                                archived_at=last + timedelta(hours=2),
                                                archive_state={'status': 'published', 'worked': False}))
        target = candidate.workspace_id
    worked_again(h, target, conflict=overlap)


@pytest.mark.parametrize('original, changed, counted', [
    ('UTC', 'Europe/Athens', True), ('Europe/Athens', 'UTC', False)])
def test_organisation_zone_change_reconciles_the_archived_day_and_reservations(backend, monkeypatch, original, changed, counted):
    from .clock_support import freeze_clock
    from .conftest import grant_branding_editor
    from .governance_support import identity, second_department
    from .test_organisation_settings import save

    h = backend
    freeze_clock(monkeypatch, aware('2026-10-03T23:30Z'))
    grant_branding_editor(h)
    save(h, timezone=original)
    start, end = '2026-10-04T08:00:00Z', '2026-10-04T12:00:00Z'
    published = h.publish(h.shift(h.workspace(), start, end)['workspace'])
    h.lifecycle(published['workspace'], 'archive')
    with transaction(h.app.state.engine) as db:
        assert [row[0] for row in active(db)] == ([] if counted else [published['publication_id']])
    save(h, timezone=changed)
    department = second_department(h)
    identity(h, 'other-planner', ['coordinator'], department=department)
    with transaction(h.app.state.engine, write=True) as db:
        pubs = schedule.counted_publications(db, [h.seed['department_id']], light=True)
        expected = [published['publication_id']] if counted else []
        assert [p.id for p in pubs] == expected
        assert [row[0] for row in active(db)] == expected
        candidate = issue(db, h.seed | {'department_id': department},
                          [duty(h.seed['people'][0], aware(start), aware(end))], project=False,
                          workspace_values=dict(starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 5),
                                                archived_at=aware('2026-10-04T16:00Z'),
                                                archive_state={'status': 'published', 'worked': False}))
        target = candidate.workspace_id
    worked_again(h, target, conflict=counted, role='other-planner')

    if not counted:
        # Going back through the department settings page would now double-book this person.
        me = h.get('admin', '/api/me')
        dept, org = me['department'], me['organisation']
        reply = h.command('admin', 'department.settings', {
            'department_name': dept['name'], 'department_revision': dept['revision'],
            'organisation_name': org['name'], 'timezone': original, 'week_start': org['week_start'],
            'reason': 'Return to the previous timezone'}, dept['id'], org['revision'], status=409)
        assert reply['error']['code'] == 'OVERLAPPING_PUBLISHED_PERSON_TIME'
        with transaction(h.app.state.engine) as db:
            stored = db.get(m.Organisation, org['id'])
            assert (stored.timezone, stored.revision) == (changed, org['revision'])
            assert db.scalars(select(A.workspace_id).where(A.status == 'published')).all() == [target]
