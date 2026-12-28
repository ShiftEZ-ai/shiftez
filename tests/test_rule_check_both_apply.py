"""Rule check 'Both apply' compares lines at the same moment, across planned changes (#4847)."""
from datetime import date, timedelta
import time
import uuid

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import independence


def _line(who, maximum, *, starts_on=None, ends_on=None):
    return {
        'id': str(uuid.uuid4()),
        'who': who,
        'numbers': {'max': {'value': maximum}},
        **({'starts_on': starts_on} if starts_on is not None else {}),
        **({'ends_on': ends_on} if ends_on is not None else {}),
    }


def _rank(category_id):
    return {'conditions': [{'field': 'category_ids', 'values': [category_id]}]}


def _check(h, lines, catalogue_id='duties_per_week'):
    response = h.client('coordinator').post(f'/api/rules/catalogue/{catalogue_id}/check', json={'lines': lines})
    assert response.status_code == 200, response.text
    found = response.json()
    assert found['issues'] == [], found['issues']
    return found


def _both_warnings(found):
    return [w for w in found['warnings'] if w['kind'] == 'both']


def _make_rank(h, name):
    return h.configure('categories', {'name': name, 'starts_on': '2020-01-01'})['record']['id']


def _set_memberships(h, person_id, spans):
    """Replace a person's memberships with [(category_id, starts_on, ends_on)]."""
    dept_id = h.seed['department_id']
    with transaction(h.app.state.engine) as db:
        for row in db.scalars(select(m.Membership).where(m.Membership.person_id == person_id)):
            db.delete(row)
        db.flush()
        for category_id, starts_on, ends_on in spans:
            db.add(m.Membership(
                person_id=person_id,
                department_id=dept_id,
                category_id=category_id,
                starts_on=date.fromisoformat(starts_on),
                ends_on=date.fromisoformat(ends_on) if ends_on else None,
            ))


def test_rank_switch_inside_dated_window_does_not_claim_both_apply(h):
    """Synthetic example 1 (#4847): rank A -> rank B on 15 April inside 1 March..1 June never holds both at once."""
    person_id = h.seed['people'][0]
    rank_a, rank_b = _make_rank(h, 'Synthetic rank A'), _make_rank(h, 'Synthetic rank B')
    _set_memberships(h, person_id, [
        (rank_a, '2027-01-01', '2027-04-15'),
        (rank_b, '2027-04-15', None),
    ])
    lines = [
        _line(_rank(rank_a), 4, starts_on='2027-03-01', ends_on='2027-06-01'),
        _line(_rank(rank_b), 3, starts_on='2027-03-01', ends_on='2027-06-01'),
    ]

    found = _check(h, lines)
    assert _both_warnings(found) == []
    assert found['line_overlaps'] == {}

    # Control: if rank A overlaps rank B from 15 April to 1 May, both apply from 15 Apr 2027.
    _set_memberships(h, person_id, [
        (rank_a, '2027-01-01', '2027-05-01'),
        (rank_b, '2027-04-15', None),
    ])
    overlap = _check(h, lines)
    [warn] = _both_warnings(overlap)
    assert warn['people'] == 1
    assert warn['from'] == '2027-04-15'
    assert 'from 15 Apr 2027' in warn['message']
    assert 'today' not in warn['message']


def test_undated_lines_detect_future_overlap_and_name_first_day(h):
    """Synthetic example 2 (#4847): undated lines catch a second rank added next month and say from which day."""
    person_id = h.seed['people'][0]
    rank_a, rank_b = _make_rank(h, 'Synthetic undated A'), _make_rank(h, 'Synthetic undated B')
    with transaction(h.app.state.engine) as db:
        today = independence.today(db, h.seed['department_id'])
    later = today + timedelta(days=31)
    _set_memberships(h, person_id, [
        (rank_a, '2020-01-01', None),
        (rank_b, later.isoformat(), None),
    ])
    lines = [_line(_rank(rank_a), 4), _line(_rank(rank_b), 3)]

    found = _check(h, lines)
    [warn] = _both_warnings(found)
    assert warn['people'] == 1
    assert warn['from'] == later.isoformat()
    expected_day = f'{later.day} {later:%b %Y}'
    assert f'from {expected_day}' in warn['message']
    assert 'today' not in warn['message']
    assert overlap_people(found, lines[0]['id'], lines[1]['id']) == 1

    # If the person instead leaves rank A on the same day rank B begins, neither applies together.
    _set_memberships(h, person_id, [
        (rank_a, '2020-01-01', later.isoformat()),
        (rank_b, later.isoformat(), None),
    ])
    switched = _check(h, lines)
    assert _both_warnings(switched) == []
    assert switched['line_overlaps'] == {}


def overlap_people(found, first_id, second_id):
    return next(item['people'] for item in found['line_overlaps'][first_id]
                if item['line_id'] == second_id and item['winner'] is None)


def test_future_overlap_ignores_person_inactive_before_overlap_and_catches_future_joiner(h):
    """A person leaving before the second rank starts does not clash; a future joiner holding both ranks does."""
    leaver = h.seed['people'][0]
    rank_a, rank_b = _make_rank(h, 'Synthetic join A'), _make_rank(h, 'Synthetic join B')
    with transaction(h.app.state.engine) as db:
        today = independence.today(db, h.seed['department_id'])
        leave_day = today + timedelta(days=10)
        join_day = today + timedelta(days=30)
        person = db.get(m.Person, leaver)
        person.active = False
        person.inactive_from = leave_day
    _set_memberships(h, leaver, [
        (rank_a, '2020-01-01', None),
        (rank_b, join_day.isoformat(), None),
    ])
    lines = [_line(_rank(rank_a), 4), _line(_rank(rank_b), 3)]
    assert _both_warnings(_check(h, lines)) == []

    # Now add a brand-new person who joins on join_day holding both rank A and rank B.
    with transaction(h.app.state.engine) as db:
        dept = db.get(m.Department, h.seed['department_id'])
        newcomer = m.Person(
            organisation_id=dept.organisation_id,
            display_name='Synthetic Newcomer',
            active=True,
        )
        db.add(newcomer)
        db.flush()
        for rank_id in (rank_a, rank_b):
            db.add(m.Membership(
                person_id=newcomer.id,
                department_id=dept.id,
                category_id=rank_id,
                starts_on=join_day,
            ))

    found = _check(h, lines)
    [warn] = _both_warnings(found)
    assert warn['people'] == 1
    assert warn['from'] == join_day.isoformat()
    assert f'from {join_day.day} {join_day:%b %Y}' in warn['message']


@pytest.mark.cpu_budget
def test_many_people_with_many_dated_rows_stay_exact_and_within_budget(h):
    """300 people with 20 dated rows each: exact simultaneous count and bounded CPU time."""
    rank_a, rank_b = _make_rank(h, 'Synthetic scale A'), _make_rank(h, 'Synthetic scale B')
    dept_id = h.seed['department_id']
    with transaction(h.app.state.engine) as db:
        today = independence.today(db, dept_id)
        dept = db.get(m.Department, dept_id)
        rot_type = m.RotationType(department_id=dept_id, name='Synthetic rotation', starts_on=date(2020, 1, 1))
        prog = m.Programme(department_id=dept_id, name='Synthetic programme', starts_on=date(2020, 1, 1))
        db.add_all([rot_type, prog])
        db.flush()
        cohort = m.Cohort(department_id=dept_id, programme_id=prog.id, name='Synthetic cohort', starts_on=date(2020, 1, 1), ends_on=date(2030, 1, 1))
        db.add(cohort)
        db.flush()

        clashing = 0
        earliest = None
        new_people, new_memberships, new_rotations = [], [], []
        for idx in range(300):
            pid = str(uuid.uuid4())
            new_people.append(m.Person(id=pid, organisation_id=dept.organisation_id, display_name=f'Synthetic Staff {idx:03d}', active=True))
            # 10 alternating non-overlapping rank spans for most people; 5 people have a real future overlap.
            cursor = today - timedelta(days=30)
            for step in range(10):
                nxt = cursor + timedelta(days=20 + (idx % 5))
                if idx < 5 and step == 4:
                    # Real simultaneous overlap on [cursor, nxt)
                    overlap_start = cursor + timedelta(days=5)
                    new_memberships.append(m.Membership(person_id=pid, department_id=dept_id, category_id=rank_a, starts_on=cursor, ends_on=nxt))
                    new_memberships.append(m.Membership(person_id=pid, department_id=dept_id, category_id=rank_b, starts_on=overlap_start, ends_on=nxt))
                    clashing += 1
                    earliest = overlap_start if earliest is None else min(earliest, overlap_start)
                else:
                    new_memberships.append(m.Membership(
                        person_id=pid,
                        department_id=dept_id,
                        category_id=rank_a if step % 2 == 0 else rank_b,
                        starts_on=cursor,
                        ends_on=nxt,
                    ))
                # Extra dated rotation rows to inflate change points per person.
                new_rotations.append(m.Rotation(
                    person_id=pid,
                    department_id=dept_id,
                    rotation_type_id=rot_type.id,
                    cohort_id=cohort.id,
                    starts_on=cursor + timedelta(days=3),
                    ends_on=nxt - timedelta(days=2),
                    department_available=True,
                ))
                cursor = nxt
        db.add_all(new_people)
        db.flush()
        db.add_all(new_memberships)
        db.add_all(new_rotations)

    lines = [_line(_rank(rank_a), 4), _line(_rank(rank_b), 3)]
    began = time.process_time()
    found = _check(h, lines)
    cpu_seconds = time.process_time() - began

    [warn] = _both_warnings(found)
    assert warn['people'] == clashing == 5
    assert warn['from'] == earliest.isoformat()
    assert cpu_seconds < 2.0, f'Rule check with 300 people x 20 dated rows used {cpu_seconds:.2f}s CPU'
