"""Excluded candidates keep their own findings on a single immutable session setup."""
from copy import deepcopy

import pytest

from apps.api.services import staffing
from packages.domain import validation
from packages.domain.solver_control import Cancelled
from tests.test_validation_score_wave2_equivalence import _rich_department


def _rota():
    data = _rich_department(n_people=6, n_days=2, shifts_per_day=1, include_rot_leave=False,
                            include_shapes=False, include_quotas=False)
    data['policies'] = [p for p in data['policies'] if p['kind'] == 'min_rest']
    first, second = data['shifts']
    first['participants'], second['participants'] = [], []
    away, other, busy, free, *_ = data['people']
    data['availability'] = [{'id': pid, 'person_id': pid, 'kind': 'recorded_leave',
                             'start': first['start'], 'end': second['end']} for pid in (away, other, busy)]
    peer = {**first, 'id': 'peer', 'participants': [
        {**staffing.fill_slot(first), 'id': 'seat', 'person_id': busy, 'shift_id': 'peer', 'fixed': False}]}
    data['shifts'].append(peer)
    data['focus_ids'].append(peer['id'])
    return data, (away, other, busy, free)


def _check(data, base, shift, candidates, **kwargs):
    target = {**shift, 'closed': False, 'series_state_frozen': True}
    index = staffing._checkout_staffing_index(base, target_shift=target, share_ro_caches=True)
    assert index['fast']['_line_index_cache'] == {}
    assert index['fast']['_line_index_cache'] is not base['fast']['_line_index_cache']
    index['fast']['_skip_lead_diagnostics'] = True
    return staffing.check_people(data, target, None, candidates, index=index, include_reason_short=True, **kwargs)


@pytest.fixture
def setup_calls(monkeypatch):
    setup = validation.validate_session_setup
    calls = []

    def count(snapshot, shift, shifts, definition, add):
        calls.append(tuple(row['id'] for row in shifts))
        return setup(snapshot, shift, shifts, definition, add)

    monkeypatch.setattr(validation, 'validate_session_setup', count)
    return calls


@pytest.mark.parametrize('peer_state', ['live', 'moved', 'closed', 'cancelled', 'alone'])
def test_exclusion_replays_exact_setup_findings_only_for_this_pass(monkeypatch, peer_state, setup_calls):
    data, candidates = _rota()
    first, second, peer = data['shifts']
    room = first['location_id']
    data['locations'][room]['capacity'] = 1
    if peer_state == 'moved':
        data['locations']['other'] = {**data['locations'][room], 'id': 'other'}
        peer['location_id'] = 'other'
    elif peer_state == 'alone':
        data['shifts'].remove(peer)
        data['focus_ids'].remove(peer['id'])
    elif peer_state != 'live':
        peer[peer_state] = True
    data['place_capacity'] = validation.place_capacity_inputs(data, data['shifts'])
    if peer_state == 'moved':
        # Today's hierarchy now shares a capacity limit that the captured rooms did not.
        data['_current_place_capacity'] = deepcopy(data['place_capacity'])
        data['_current_place_capacity']['duties'][peer['id']]['resources'] = [room]
    data['closures'] = [{'location_id': room, 'start': first['start'], 'end': first['end']}]
    original = deepcopy(data)
    base = staffing.people_index(data)
    saved = deepcopy(base)
    pairing = staffing.pairing_check
    trials = []

    def observe(*args, **kwargs):
        if fresh:
            kwargs.pop('excluded_setup', None)
        result = pairing(*args, **kwargs)
        trials.append(deepcopy(result['findings']))
        return result

    monkeypatch.setattr(staffing, 'pairing_check', observe)
    for shift in (first, second):
        fresh = True
        setup_calls.clear()
        trials.clear()
        expected = _check(data, base, shift, candidates[:2])
        assert len(setup_calls) == 3
        findings = trials.copy()
        fresh = False
        setup_calls.clear()
        trials.clear()
        assert _check(data, base, shift, candidates[:2]) == expected
        assert trials == findings
        overlap = shift is first and peer_state in ('live', 'moved')
        for trial in trials:
            assert any(f['code'] == 'LOCATION_CLOSED' for f in trial) == (shift is first)
            capacity = [f['detail'] for f in trial if f['code'] == 'RESOURCE_CAPACITY']
            assert len(capacity) == int(overlap)
            if overlap:
                assert capacity[0]['scheduled_sessions'] == 2
                assert bool(capacity[0].get('current_capacity')) == (peer_state == 'moved')
        assert setup_calls == [(shift['id'], peer['id']) if overlap else (shift['id'],)]
    assert data == original and base == saved


def test_narrow_exclusions_recheck_extra_duties_and_leave_ordinary_checks_alone(setup_calls):
    data, candidates = _rota()
    first, _, peer = data['shifts']
    base = staffing.people_index(data)
    saved = deepcopy(base)
    stop = iter([False, True])
    with pytest.raises(Cancelled):
        _check(data, base, first, candidates, cancelled=lambda: next(stop))
    assert setup_calls == [(first['id'],)]
    setup_calls.clear()
    rows, _ = _check(data, base, first, candidates)
    assert [[f['code'] for f in row['findings']] for row in rows] == [
        ['UNAVAILABLE'], ['UNAVAILABLE'], ['UNAVAILABLE', 'TIME_OVERLAP', 'MIN_REST'], []]
    assert rows[-1]['status'] == 'ok'
    alone = (first['id'],)
    assert setup_calls == [alone, (*alone, peer['id']), alone, alone]
    assert base == saved


@pytest.mark.parametrize('dynamic', [False, True])
def test_cold_line_index_stays_private_and_capacity_projections_run_fresh(setup_calls, dynamic):
    data, candidates = _rota()
    first, _, peer = data['shifts']
    if dynamic:
        peer['capacity_slots'] = [{'capacity_slot_key': 'place'}]
    data['_line_index_cache'] = {}
    original = deepcopy(data)
    base = staffing.people_index(data)
    saved = deepcopy(base)
    _check(data, base, first, candidates[:2])
    assert data == original and base == saved
    assert setup_calls == [(first['id'],)] * (3 if dynamic else 1)
