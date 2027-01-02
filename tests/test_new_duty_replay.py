"""Saving a new duty writes with the inputs its preparation read, and reads them again when anything has moved since."""
from datetime import UTC, datetime

import pytest

from apps.api import models as m
from apps.api import snapshots
from apps.api.db import transaction
from apps.api.services import planning_preparation

DAY = '2026-10-06T{}:00:00+02:00'


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)])
def harness(request):
    return request.getfixturevalue(request.param)


def nothing(h):
    pass


def an_unrelated_edit(h):
    other = h.workspace('Another draft')
    h.shift(other, start=DAY.format('08'), end=DAY.format('12'), people=[h.seed['people'][1]])


def leave_for_the_person(h):
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Availability(department_id=h.seed['department_id'], person_id=h.seed['people'][0], kind='recorded_leave',
                              start=datetime(2026, 10, 5, 22, tzinfo=UTC), end=datetime(2026, 10, 6, 22, tzinfo=UTC),
                              leave_type='Synthetic leave', private_reason='Synthetic absence',
                              recorded_by=h.seed['identities']['coordinator']))


def a_rule_that_forbids_it(h):
    h.policy({'kind': 'max_hours', 'hours': 2, 'window_days': 7})


def the_person_leaves(h):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, h.seed['people'][0]).active = False


def the_same_hours_published_elsewhere(h):
    other = h.workspace('Published meanwhile')
    h.publish(h.shift(other, start=DAY.format('08'), end=DAY.format('12'))['workspace'])


# What happens to the new duty, and how often its write then reads the rota.
CHANGES = [(nothing, None, 0), (an_unrelated_edit, None, 0), (leave_for_the_person, 'STALE_INPUTS', 1),
           (a_rule_that_forbids_it, 'STALE_INPUTS', 2), (the_person_leaves, 'EDIT_INVALID', 1),
           (the_same_hours_published_elsewhere, 'STALE_INPUTS', 2)]


def saved_while(h, monkeypatch, change, draft):
    """One new duty, with `change` committed after its preparation and before its write."""
    h.client('approver')
    h.client('coordinator')
    restore, gather = planning_preparation.restore_replay, snapshots._domain_snapshot
    changed, read = [], []

    def between(plan, *args):
        if plan['kind'] == 'shift.create' and not changed:
            changed.append(change)
            change(h)
            read.clear()
        return restore(plan, *args)

    def count(db, *args, **kwargs):
        if (db.info.get('_planning_preparation') or {}).get('replay'):
            read.append(1)
        return gather(db, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(planning_preparation, 'restore_replay', between)
        patched.setattr(snapshots, '_domain_snapshot', count)
        reply = h.shift(draft, start=DAY.format('08'), end=DAY.format('12'), status=(200, 409, 422))
    assert changed == [change]
    return reply, len(read), h.detail(draft)


@pytest.mark.parametrize(('change', 'refusal', 'reads'), CHANGES, ids=[change.__name__ for change, *_ in CHANGES])
def test_a_change_before_the_write_is_never_missed(harness, monkeypatch, change, refusal, reads):
    reply, read, detail = saved_while(harness, monkeypatch, change, harness.workspace())
    assert reply.get('error', {}).get('code') == refusal
    assert len(detail['shifts']) == (refusal is None)
    assert read == reads


def without_write_times(data):
    """Everything except the moment the new duty was written, which no rule reads."""
    return {**data, 'shifts': [snapshots._without_write_times(row) for row in data['shifts']]}


@pytest.mark.parametrize('change', [nothing, an_unrelated_edit], ids=lambda change: change.__name__)
@pytest.mark.parametrize('duties', [0, 3], ids=['empty rota', 'rota with duties'])
def test_the_inputs_used_again_equal_a_new_read(harness, monkeypatch, change, duties):
    draft = harness.workspace()
    for day in range(duties):
        draft = harness.shift(draft, start=f'2026-10-0{7 + day}T08:00:00+02:00', end=f'2026-10-0{7 + day}T12:00:00+02:00',
                              people=[harness.seed['people'][day % 2]])['workspace']
    use, compared = snapshots._domain_snapshot_cached, []

    def checked(db, workspace, *args, edit_sources=None, _known_own_shifts=None, **kwargs):
        value = use(db, workspace, *args, edit_sources=edit_sources, _known_own_shifts=_known_own_shifts, **kwargs)
        if workspace.id == draft['id'] and db.info['_planning_preparation']['replay']:
            own = {} if _known_own_shifts is None or 'own_shifts' in kwargs else {
                'own_shifts': _known_own_shifts, 'complete_own_shifts': True}
            new = snapshots._domain_snapshot(db, workspace, *args, **kwargs, **own)
            compared.append(without_write_times(value) == without_write_times(new))
        return value

    with monkeypatch.context() as patched:
        patched.setattr(snapshots, '_domain_snapshot_cached', checked)
        saved_while(harness, monkeypatch, change, draft)
    assert compared == [True, True]
