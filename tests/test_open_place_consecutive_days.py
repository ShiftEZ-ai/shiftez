"""A free day next to a booking need not trigger a trial of the whole candidate schedule."""
from copy import deepcopy

import pytest

from packages.domain import candidate_evidence
from packages.domain.score import schedule_score
from packages.domain.validation import evaluate

from .test_fix_list_open_place_limits import _policy, _snapshot, _uid

PERSON = _uid('person-0')
OPEN = _uid('open')


def _draft(days, *, maximum=4, start='17T14:00', end='17T18:00', **rule):
    booked = [
        {'id': _uid(f'booked-{day}'), 'people': [PERSON], 'locked': True,
         'start': f'2026-10-{day}T08:00:00+02:00', 'end': f'2026-10-{day}T12:00:00+02:00'}
        for day in days
    ]
    place = {'id': OPEN, 'start': f'2026-10-{start}:00+02:00', 'end': f'2026-10-{end}:00+02:00'}
    cap = _policy('Day limit', {'kind': 'max_consecutive_days', 'maximum': maximum, **rule})
    data = _snapshot(shifts=[*booked, place], policies=[cap])
    # Keep an actual nested target under the gap. Both explanations must follow the same trial.
    data['shifts'][-1]['type_snapshot']['definition']['requirements'][0]['target'] = 1
    return data


def _check(monkeypatch, data, *, trials, limit=None):
    before = deepcopy(data)
    compare = candidate_evidence.new_candidate_findings
    calls = []

    def counted(*args, **kwargs):
        calls.append(1)
        return compare(*args, **kwargs)

    monkeypatch.setattr(candidate_evidence, 'new_candidate_findings', counted)
    # Requesting all quota subjects disables fast proofs without changing these quota-free drafts.
    reference = evaluate(dict(data, quota_subjects=set(data['people'])), session_parts=True)
    assert len(calls) == 1
    calls.clear()
    actual = evaluate(data, session_parts=True)
    assert actual == reference
    assert schedule_score(data, actual) == schedule_score(data, reference)
    assert data == before
    gap = next(f for f in actual['findings'] if f['code'] == 'COVERAGE_GAP' and f['shift_id'] == OPEN)
    [target] = gap['detail']['derived_findings']
    assert target['code'] == 'COVERAGE_TARGET'
    for row in (gap, target):
        assert row['cause']['code'] == 'unfilled'
        if limit is None:
            assert 'limit_blocks' not in row['cause']
        else:
            assert row['cause']['limit_blocks'] == {
                'eligible_people': 1,
                'limits': [{'name': limit, 'rule_id': _uid(f'policy-{limit}'), 'personal': False, 'count': 1}],
            }
    assert len(calls) == trials


@pytest.mark.parametrize('days', [(16,), (15, 16, 18), (15, 16, 17, 18)], ids=['adjacent', 'bridge', 'same-day'])
def test_run_within_cap_needs_no_trial(monkeypatch, days):
    _check(monkeypatch, _draft(days), trials=0)


def test_bridge_joins_both_sides_and_tracks_cancellation_and_undo(monkeypatch):
    data = _draft([15, 16, 18, 19])
    data['policies'].extend([
        _policy('Rest', {'kind': 'min_rest', 'hours': 11}),
        _policy('Daily duties', {'kind': 'max_duties', 'maximum': 1, 'window': 'day'}),
        _policy('Weekly duties', {'kind': 'max_duties', 'maximum': 5, 'window': 'week'}),
        _policy('Weekly hours', {'kind': 'max_hours', 'hours': 40, 'window': 'week'}),
    ])
    for cancelled in (False, True, False):
        data['shifts'][0]['cancelled'] = cancelled
        with monkeypatch.context() as patch:
            _check(patch, data, trials=0 if cancelled else 1, limit=None if cancelled else 'Day limit')


@pytest.mark.parametrize('end, blocked', [('18T00:00', False), ('18T00:01', True)])
def test_only_touched_local_dates_join_the_run(monkeypatch, end, blocked):
    data = _draft([15, 16, 19], start='17T22:00', end=end)
    _check(monkeypatch, data, trials=int(blocked), limit='Day limit' if blocked else None)


def test_the_booked_night_also_counts_on_its_second_day(monkeypatch):
    data = _draft([14, 15, 18])
    night = data['shifts'][1]
    night['end'] = night['participants'][0]['end'] = '2026-10-16T01:00:00+02:00'
    _check(monkeypatch, data, trials=1, limit='Day limit')


@pytest.mark.parametrize('maximum', [1, 2])
def test_local_days_across_the_london_clock_change(monkeypatch, maximum):
    data = _draft([25], maximum=maximum)
    data['organisation']['timezone'] = 'Europe/London'
    data['quota_context'].update(start='2026-10-01T00:00:00+01:00', end='2026-11-01T00:00:00+00:00')
    duty, place = data['shifts']
    duty['start'] = duty['participants'][0]['start'] = '2026-10-25T00:00:00+01:00'
    duty['end'] = duty['participants'][0]['end'] = '2026-10-25T00:15:00+01:00'
    place.update(start='2026-10-26T23:30:00+00:00', end='2026-10-26T23:59:00+00:00')
    _check(monkeypatch, data, trials=int(maximum == 1), limit='Day limit' if maximum == 1 else None)


@pytest.mark.parametrize('begins, limit', [('2026-10-18', 'New rank'), ('2026-10-19', None)])
def test_stricter_rank_limit_can_begin_inside_the_open_night(monkeypatch, begins, limit):
    data = _draft([19], start='17T22:00', end='18T06:00')
    rank = _uid('second-rank')
    data['categories'][rank] = {'id': rank, 'name': 'Second rank', 'active': True, 'starts_on': '2020-01-01'}
    data['memberships'].append(dict(data['memberships'][0], id=_uid('second'), category_id=rank, starts_on=begins))
    data['policies'].append(_policy('New rank', {'kind': 'max_consecutive_days', 'maximum': 2},
                                    scope={'category_ids': [rank]}))
    _check(monkeypatch, data, trials=1, limit=limit)


@pytest.mark.parametrize('extension', [0, 1])
def test_only_the_validator_can_credit_an_overtime_extension(monkeypatch, extension):
    data = _draft([15, 16, 18, 19], overtime_extension_days=extension)
    data['shifts'][0]['participants'][0]['overtime'] = True
    _check(monkeypatch, data, trials=1, limit=None if extension else 'Day limit')


def test_external_commitment_can_complete_the_run(monkeypatch):
    data = _draft([15, 16, 18])
    data['availability'].append({
        'id': _uid('other-duty'), 'kind': 'external_commitment', 'person_id': PERSON,
        'start': '2026-10-19T08:00:00+02:00', 'end': '2026-10-19T12:00:00+02:00',
    })
    _check(monkeypatch, data, trials=1, limit='Day limit')
