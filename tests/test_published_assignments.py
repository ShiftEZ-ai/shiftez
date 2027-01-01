"""Issued assignments and the lifetime of a person's reservation."""
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import published_assignments as reservations
from packages.domain.time import aware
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


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)])
def backend(request):
    return request.getfixturevalue(request.param)


def issue(db, seed, shifts, *, project=True, **changes):
    """An older writer may have only a snapshot, with no projection or live assignment rows."""
    workspace = period(seed, status='published')
    db.execute(m.Workspace.__table__.insert(), workspace)
    values = publication(workspace, snapshot={'shifts': shifts, 'timezone': 'UTC'}, **changes)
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
