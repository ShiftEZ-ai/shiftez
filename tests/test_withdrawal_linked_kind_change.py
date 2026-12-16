"""Withdrawing approved leave retracts every live linked record, whatever its kind, and Undo restores exactly those."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from .clock_support import freeze_clock
from .test_leave_balances import balances, configure, decide
from .test_leave_types import request_leave

pytestmark = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)


def _records(h, person_id):
    with transaction(h.app.state.engine) as db:
        return {row.id: (row.kind, row.request_id, row.retracted, row.revision) for row in db.scalars(
            select(m.Availability).where(m.Availability.department_id == h.seed['department_id'],
                                         m.Availability.person_id == person_id))}


def test_withdrawal_after_linked_kind_change_leaves_no_live_record_and_undo_restores_it(h, monkeypatch):
    start = freeze_clock(monkeypatch) + timedelta(days=30)
    configure(h, 4)
    row = request_leave(h, start=start.isoformat(), end=(start + timedelta(days=1)).isoformat())['record']
    unrelated = h.command('coordinator', 'availability.record', {
        'person_id': row['person_id'], 'kind': 'external_commitment', 'start': (start + timedelta(days=3)).isoformat(),
        'end': (start + timedelta(days=4)).isoformat(), 'private_reason': 'Synthetic unrelated commitment'})['record']
    approved = decide(h, row)['record']
    linked = next(key for key, (_, request_id, _, _) in _records(h, row['person_id']).items() if request_id == row['id'])
    with transaction(h.app.state.engine) as db:
        revision = db.get(m.Availability, linked).revision
    h.command('coordinator', 'availability.update', {'kind': 'protected_time', 'reason': 'Reclassify as protected time'},
              linked, revision)
    before = _records(h, row['person_id'])
    assert before[linked][:3] == ('protected_time', row['id'], False)
    used = [balance['used_days'] for balance in balances(h, row)]

    withdrawn = decide(h, approved, 'withdraw', 'staff')['record']
    after = _records(h, row['person_id'])
    assert withdrawn['status'] == 'withdrawn'
    assert not [key for key, (_, request_id, retracted, _) in after.items() if request_id == row['id'] and not retracted]
    assert after[linked] == ('protected_time', row['id'], True, before[linked][3] + 1)
    assert after[unrelated['id']] == before[unrelated['id']]
    with transaction(h.app.state.engine) as db:
        refs = db.get(m.RequestRecord, row['id']).details['withdrawn_approval']['absences']
    assert refs == [{'id': linked, 'revision': before[linked][3] + 1}]
    assert [balance['used_days'] for balance in balances(h, row)] == used

    restored = h.command('staff', 'request.undo', {'reason': 'Restore approved leave'},
                         withdrawn['id'], withdrawn['revision'])['record']
    assert restored['status'] == 'approved'
    assert _records(h, row['person_id']) == {**before, linked: ('protected_time', row['id'], False, before[linked][3] + 2)}
    assert [balance['used_days'] for balance in balances(h, row)] == used
