"""Withdrawing approved leave retracts every live linked record, whatever its kind, and Undo restores exactly those."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .clock_support import freeze_clock
from .test_leave_balances import balances, configure, decide
from .test_leave_types import request_leave

pytestmark = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
REASON = 'Synthetic withdrawal regression'


def _records(h, person_id):
    with transaction(h.app.state.engine) as db:
        return {row.id: (row.kind, row.request_id, row.retracted, row.revision) for row in db.scalars(
            select(m.Availability).where(m.Availability.department_id == h.seed['department_id'],
                                         m.Availability.person_id == person_id))}


def _future_day(monkeypatch):
    """A day well ahead of a frozen clock; leave from 08:00 to 12:00 UTC stays on that local day."""
    return (freeze_clock(monkeypatch) + timedelta(days=40)).date()


def _request(h, day):
    start = datetime(day.year, day.month, day.day, 8, tzinfo=timezone.utc)
    return request_leave(h, start=start.isoformat(), end=(start + timedelta(hours=4)).isoformat())['record']


def _linked(h, request):
    return [key for key, (_, request_id, _, _) in _records(h, request['person_id']).items() if request_id == request['id']]


def _reclassify(h, record_id, kind):
    with transaction(h.app.state.engine) as db:
        revision = db.get(m.Availability, record_id).revision
    return h.command('coordinator', 'availability.update', {'kind': kind, 'reason': REASON}, record_id, revision)['record']


def _undo(h, request, status=200):
    return h.command('staff', 'request.undo', {'reason': 'Restore approved leave'}, request['id'], request['revision'],
                     status=status)


def _withdrawn_refs(h, request):
    with transaction(h.app.state.engine) as db:
        return db.get(m.RequestRecord, request['id']).details['withdrawn_approval']['absences']


def test_withdrawal_after_linked_kind_change_leaves_no_live_record_and_undo_restores_it(h, monkeypatch):
    start = freeze_clock(monkeypatch) + timedelta(days=30)
    configure(h, 4)
    row = request_leave(h, start=start.isoformat(), end=(start + timedelta(days=1)).isoformat())['record']
    unrelated = h.command('coordinator', 'availability.record', {
        'person_id': row['person_id'], 'kind': 'external_commitment', 'start': (start + timedelta(days=3)).isoformat(),
        'end': (start + timedelta(days=4)).isoformat(), 'private_reason': 'Synthetic unrelated commitment'})['record']
    approved = decide(h, row)['record']
    [linked] = _linked(h, row)
    _reclassify(h, linked, 'protected_time')
    before = _records(h, row['person_id'])
    assert before[linked][:3] == ('protected_time', row['id'], False)
    used = [balance['used_days'] for balance in balances(h, row)]

    withdrawn = decide(h, approved, 'withdraw', 'staff')['record']
    after = _records(h, row['person_id'])
    assert withdrawn['status'] == 'withdrawn'
    assert not [key for key, (_, request_id, retracted, _) in after.items() if request_id == row['id'] and not retracted]
    assert after[linked] == ('protected_time', row['id'], True, before[linked][3] + 1)
    assert after[unrelated['id']] == before[unrelated['id']]
    assert _withdrawn_refs(h, row) == [{'id': linked, 'revision': before[linked][3] + 1}]
    assert [balance['used_days'] for balance in balances(h, row)] == used

    restored = _undo(h, withdrawn)['record']
    assert restored['status'] == 'approved'
    assert _records(h, row['person_id']) == {**before, linked: ('protected_time', row['id'], False, before[linked][3] + 2)}
    assert [balance['used_days'] for balance in balances(h, row)] == used


def test_reclassified_actual_absence_is_restored_when_the_allowance_is_used_up(h, monkeypatch):
    day = _future_day(monkeypatch)
    configure(h, 1, month=day.month)
    first = _request(h, day)
    approved = decide(h, first)['record']
    [linked] = _linked(h, first)
    _reclassify(h, linked, 'actual_absence')
    assert decide(h, _request(h, day + timedelta(days=1)))['record']['status'] == 'approved'
    allowance = [(balance['used_days'], balance['remaining_days']) for balance in balances(h, first)]
    assert allowance[0] == (1, 0)

    withdrawn = decide(h, approved, 'withdraw', 'staff')['record']
    assert _records(h, first['person_id'])[linked][:3] == ('actual_absence', first['id'], True)
    assert [(balance['used_days'], balance['remaining_days']) for balance in balances(h, first)] == allowance

    assert _undo(h, withdrawn)['record']['status'] == 'approved'
    assert _records(h, first['person_id'])[linked][:3] == ('actual_absence', first['id'], False)
    assert [(balance['used_days'], balance['remaining_days']) for balance in balances(h, first)] == allowance


@pytest.mark.parametrize('kind', ['actual_absence', 'external_commitment', 'off_duty'])
def test_reclassified_recorded_fact_is_restored_during_a_rotation_without_leave(h, monkeypatch, kind):
    day = _future_day(monkeypatch)
    first, last = str(day - timedelta(days=60)), str(day + timedelta(days=60))
    programme = h.configure('programmes', {'name': 'Synthetic withdrawal programme', 'starts_on': first})['record']
    cohort = h.configure('cohorts', {'name': 'Synthetic withdrawal cohort', 'programme_id': programme['id'],
                                     'starts_on': first, 'ends_on': last})['record']
    person_id = h.seed['people'][0]
    h.configure('programme_memberships', {'person_id': person_id, 'programme_id': programme['id'],
                                          'starts_on': first, 'ends_on': last})
    typ = h.configure('rotation_types', {'name': 'Synthetic withdrawal rotation', 'starts_on': first,
                                         'leave_policy': 'allowed'})['record']
    h.configure('rotations', {'person_id': person_id, 'cohort_id': cohort['id'], 'rotation_type_id': typ['id'],
                              'starts_on': str(day - timedelta(days=7)), 'ends_on': str(day + timedelta(days=7))})
    row = _request(h, day)
    approved = decide(h, row)['record']
    [linked] = _linked(h, row)
    _reclassify(h, linked, kind)
    h.configure('rotation_types', {**{key: typ[key] for key in s.RotationTypeInput.model_fields},
                                   'leave_policy': 'not_allowed'}, typ['id'], typ['revision'])

    withdrawn = decide(h, approved, 'withdraw', 'staff')['record']
    assert _records(h, person_id)[linked][:3] == (kind, row['id'], True)
    assert _undo(h, withdrawn)['record']['status'] == 'approved'
    assert _records(h, person_id)[linked][:3] == (kind, row['id'], False)


def test_already_retracted_linked_record_stays_out_of_withdrawal_and_undo(h, monkeypatch):
    day = _future_day(monkeypatch)
    row = _request(h, day)
    approved = decide(h, row)['record']
    [old] = _linked(h, row)
    waiting = h.command('approver', 'request.undo', {'reason': 'Undo approval'}, approved['id'], approved['revision'])['record']
    approved = decide(h, waiting)['record']
    [current] = set(_linked(h, row)) - {old}
    before = _records(h, row['person_id'])
    assert before[old][2] and not before[current][2]

    withdrawn = decide(h, approved, 'withdraw', 'staff')['record']
    assert _withdrawn_refs(h, row) == [{'id': current, 'revision': before[current][3] + 1}]
    assert _records(h, row['person_id']) == {**before, current: (*before[current][:2], True, before[current][3] + 1)}

    assert _undo(h, withdrawn)['record']['status'] == 'approved'
    assert _records(h, row['person_id']) == {**before, current: (*before[current][:2], False, before[current][3] + 2)}
