"""Only wishers can need cover evidence or take part in a competing wish."""
from copy import deepcopy

import pytest

from packages.domain import validation
from packages.domain.wish_reasons import declined_wishes
from tests.test_hotfix_placement_seniority import _base_snapshot, _id
from tests.test_solver_rationale_truth import _seat


def _proposal():
    data = _base_snapshot(
        people_specs=[{'id': _id(f'p{i}'), 'name': f'Person {i}'} for i in range(4)],
        locations=[{'id': _id('room'), 'name': 'Room'}], services=[],
        types=[{'id': _id('type'), 'name': 'Clinic',
                'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}}],
        shifts=[{'id': _id(f's{i}'), 'location_id': _id('room'), 'assignment_type_id': _id('type'),
                 'start': f'2027-01-0{i + 4}T08:00:00+00:00', 'end': f'2027-01-0{i + 4}T12:00:00+00:00'}
                for i in range(4)])
    for shift, pid in zip(data['shifts'], data['people'], strict=True):
        shift['participants'] = [_seat(shift, pid)]
    return data


def _wish(i, kind='prefer_off', day=None, weight=1):
    day = day or f'2027-01-0{i + 4}'
    return {'id': _id(f'w{i}'), 'person_id': _id(f'p{i}'), 'kind': kind,
            'first_day': day, 'last_day': day, 'weight': weight}


def _receipt(wish, reason):
    return {'wish_id': wish['id'], 'person_id': wish['person_id'], 'kind': wish['kind'],
            'weight': wish['weight'], 'honoured': 0, 'reasons': [{'day': wish['first_day'], **reason}]}


def _session(shift):
    return {'shift_id': shift['id'], 'session_label': 'Clinic', 'start': shift['start'], 'end': shift['end']}


def _cover(shift):
    return {'kind': 'cover', 'message': 'You cover a required place on Clinic.', **_session(shift)}


TRADEOFF = {'kind': 'tradeoff', 'message': 'This preference was not honoured in the returned proposal; '
            'no single blocking rule or winning wish was established.'}


@pytest.mark.parametrize('indices', [[], [3], [3, 1], [3, 0, 2, 1]])
def test_cover_checks_only_assigned_wishers_in_coverage_order(monkeypatch, indices):
    data = _proposal()
    data['wishes'] = [_wish(i) for i in indices]
    checked = validation.evaluate(data)
    before = deepcopy((data, checked))
    calls = []
    original = validation.rule_coverage_people

    def counted(context, shift, *args, **kwargs):
        calls.append(shift['id'])
        return original(context, shift, *args, **kwargs)

    monkeypatch.setattr(validation, 'rule_coverage_people', counted)
    assert declined_wishes(data, checked) == [_receipt(_wish(i), _cover(data['shifts'][i])) for i in indices]
    assert calls == [s['id'] for i, s in enumerate(data['shifts']) if i in indices]
    assert (data, checked) == before
    data['wishes'] = [_wish(0, 'prefer_on')]
    calls.clear()
    assert declined_wishes(data, checked) == []
    assert calls == []


@pytest.mark.parametrize('legacy', [False, True])
def test_partial_attendance_optional_cover_and_inactive_duties(legacy):
    data = _proposal()
    first, partial, extra, cancelled = data['shifts']
    data['wishes'] = [_wish(i) for i in (2, 0, 3, 1)]
    partial['participants'][0]['segments'] = [
        {'start': partial['start'], 'end': '2027-01-05T09:00:00+00:00'},
        {'start': '2027-01-05T11:00:00+00:00', 'end': partial['end']}]
    extra['type_snapshot']['definition'].update(extra_cover=True, extra_cover_unfilled='open')
    cancelled['cancelled'] = True
    checked = {'findings': [], 'coverage': [
        {'shift_id': s['id'], 'start': s['start'], 'end': s['end'],
         'required': 1, 'scheduled': 1, 'available_eligible': 1} for s in data['shifts']]}
    if legacy:
        del data['types']
    assert declined_wishes(data, checked) == [
        _receipt(_wish(2), TRADEOFF), _receipt(_wish(0), _cover(first)), _receipt(_wish(1), TRADEOFF)]
    if legacy:
        checked['coverage'][0]['scheduled'] = 2
        assert declined_wishes(data, checked)[1] == _receipt(_wish(0), TRADEOFF)


def test_skipped_coverage_still_checks_cancellation_before_reading_row():
    data = _proposal()
    data['wishes'] = [_wish(3)]
    checked = validation.evaluate(data)
    irrelevant = checked['coverage'][0]
    assert irrelevant['shift_id'] == data['shifts'][0]['id']
    checking = False

    def coverage():
        nonlocal checking
        checking = True
        yield irrelevant
        pytest.fail('Cancellation was ignored on an unrelated shift')

    def check():
        if checking:
            raise TimeoutError('cancelled')

    data['_check_budget'] = check
    with pytest.raises(TimeoutError, match='cancelled'):
        declined_wishes(data, {**checked, 'coverage': coverage()})


@pytest.mark.parametrize('last', ['missing', 'blocked', 'eligible'])
def test_fill_gaps_keeps_honoured_competitor_and_last_evidence_only(last):
    data = _proposal()
    shift = data['shifts'][0]
    winner = _wish(0, 'prefer_on', weight=4)
    lower = _wish(1, 'prefer_on', day=winner['first_day'])
    data['wishes'] = [lower, winner]
    checked = validation.evaluate(data)
    reads = []

    class Evidence(dict):
        def __getitem__(self, key):
            if key == 'exclusions':
                reads.append(self['person_id'])
            return super().__getitem__(key)

    def row(i, blocked=False):
        return Evidence(shift_id=shift['id'], person_id=_id(f'p{i}'),
                        exclusions=[{'code': 'UNAVAILABLE'}] if blocked else [])

    evidence = [row(2), row(1, True), row(3), row(1)]
    if last != 'missing':
        evidence.extend([row(0, last == 'eligible'), row(0, last == 'blocked')])
    expected = TRADEOFF
    if last == 'eligible':
        expected = {'kind': 'competing_wishes', **_session(shift),
                    'message': "Person 0's honoured preference has higher daily weight "
                               "(4 versus 1) for this session in the proposal.",
                    'competing_wishes': [{'wish_id': winner['id'], 'person_id': winner['person_id'],
                                          'person_name': 'Person 0', 'kind': 'prefer_on',
                                          'weight': 4, 'daily_weight': 4}]}
    before = deepcopy((data, checked, evidence))
    assert declined_wishes(data, checked, evidence) == [_receipt(lower, expected)]
    assert reads == [r['person_id'] for r in evidence if r['person_id'] in {lower['person_id'], winner['person_id']}]
    assert (data, checked, evidence) == before
