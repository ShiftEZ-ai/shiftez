"""Placement can improve a handover in stages. Only the full meeting passes validation."""
from copy import deepcopy

import pytest

from apps.api.errors import Problem
from apps.api.services import planning, staffing
from packages.domain.assignment_override import assignment_override_allowed
from packages.domain.candidate_evidence import candidate_finding_key, new_candidate_findings
from packages.domain.input_manifest import digest
from packages.domain.proposal_reconciliation import comparison
from packages.domain.validation import evaluate, finding_observations

from .test_fix_list_open_place_limits import _policy, _snapshot, _uid

PERSON = _uid('person-0')
INCOMING = _uid('open')
OUTGOING = 'ffffffff-ffff-4fff-8fff-ffffffffffff'
HANDOVER = 'HANDOVER_OVERLAP'


_PAUSES = {0: ((14,), (1,)), 5: ((5, 11), (1, 7, 13)), 10: ((10,), (5,)), 14: ((14,), (1,)), 15: ((14,), (1,), (0,))}


def _segments(start, end, day, pauses):
    points = [start, *(f'2026-10-{day:02}T08:{m:02}:00+02:00' for p in pauses for m in (p, p + 1)), end]
    return [{'start': a, 'end': b} for a, b in zip(points[0::2], points[1::2], strict=True)]


def _pair_shifts(day, minutes, *, outgoing, incoming):
    people = [_uid('person-1'), _uid('person-2')]
    if minutes == 15:
        people.append(_uid('person-3'))
    return [
        {'id': outgoing, 'start': f'2026-10-{day:02}T07:00:00+02:00', 'end': f'2026-10-{day:02}T08:16:00+02:00',
         'people': people},
        {'id': incoming, 'start': f'2026-10-{day:02}T08:00:00+02:00', 'end': f'2026-10-{day:02}T16:00:00+02:00',
         'people': [PERSON] if minutes else []},
    ]


def _apply_pauses(shift, day, minutes):
    for person, pauses in zip(shift['participants'], _PAUSES[minutes], strict=False):
        person['segments'] = _segments(person['start'], person['end'], day, pauses)


def _rota(minutes, *, outgoing=OUTGOING, other_rules=()):
    duty_type = _uid('type-sat-clinic')
    rule = _policy('Handover', {
        'kind': 'handover_overlap', 'service_id': _uid('service-sat-clinic'), 'minutes': 15,
        'from_type_id': duty_type, 'from_start': '07:00', 'to_type_id': duty_type, 'to_start': '08:00',
    })
    # Complementary breaks keep the outgoing duty covered but interrupt each person's meeting.
    data = _snapshot(('A', 'B', 'C', 'D'),
                     shifts=_pair_shifts(17, minutes, outgoing=outgoing, incoming=INCOMING),
                     policies=[rule, *other_rules])
    _apply_pauses(data['shifts'][0], 17, minutes)
    data['fingerprint'] = digest(data['shifts'])
    return data


def _two_handovers(minutes_a, minutes_b):
    duty_type = _uid('type-sat-clinic')
    rule = _policy('Handover', {
        'kind': 'handover_overlap', 'service_id': _uid('service-sat-clinic'), 'minutes': 15,
        'from_type_id': duty_type, 'from_start': '07:00', 'to_type_id': duty_type, 'to_start': '08:00',
    })
    shifts = [
        *_pair_shifts(17, minutes_a, outgoing=OUTGOING, incoming=INCOMING),
        *_pair_shifts(18, minutes_b, outgoing=_uid('outgoing-b'), incoming=_uid('incoming-b')),
    ]
    data = _snapshot(('A', 'B', 'C', 'D'), shifts=shifts, policies=[rule])
    _apply_pauses(data['shifts'][0], 17, minutes_a)
    _apply_pauses(data['shifts'][2], 18, minutes_b)
    data['fingerprint'] = digest(data['shifts'])
    return data


def _admit(before, after):
    checked, _ = planning.admit_assignment_change(None, None, None, before, 'EDIT_INVALID', evaluated=(None, after))
    return checked


def _fill(data):
    [option], _ = staffing.check_people(data, data['shifts'][1], None, {PERSON})
    return option['status'], option['fills'], [f['code'] for f in option['findings']]


def _gap(data):
    [gap] = [f for f in finding_observations(evaluate(data, explain_findings=False)) if f['code'] == HANDOVER]
    return gap


def test_fill_options_and_fix_list_allow_an_improving_placement():
    data = _rota(0)
    assert _fill(data) == ('ok', True, [])
    [opening] = [f for f in finding_observations(evaluate(data)) if f['code'] == 'COVERAGE_GAP']
    assert 'limit_blocks' not in opening['cause']


def test_admission_keeps_the_improved_shortfall_mandatory_until_the_last_minute():
    empty, partial, full = map(_rota, (0, 14, 15))
    first, second = _gap(empty), _gap(partial)
    assert first['detail']['transfer_id'] == second['detail']['transfer_id']
    assert [f['detail']['observed_minutes'] for f in (first, second)] == [0, 14]
    assert not _admit(empty, partial)['valid']
    result = evaluate(partial)
    assert not result['valid']
    assert [(f['code'], f['severity']) for f in finding_observations(result)] == [(HANDOVER, 'error')]
    assert not assignment_override_allowed(partial, second)
    assert _admit(partial, full)['valid']
    assert evaluate(full)['valid']


@pytest.mark.parametrize(('before', 'after', 'change'), [(14, 0, 'worse'), (15, 14, 'new')])
def test_losing_minutes_refuses_the_edit(before, after, change):
    old, new = _rota(before), _rota(after)
    with pytest.raises(Problem) as error:
        _admit(old, new)
    assert (error.value.status, error.value.code) == (422, 'EDIT_INVALID')
    assert [f['code'] for f in error.value.details['findings']] == [HANDOVER]
    prior, proposed = evaluate(old), evaluate(new)
    assert HANDOVER in [f['code'] for f in new_candidate_findings(prior, proposed)]
    changes = comparison(prior, proposed)['new_or_worse_findings']
    assert [f['change'] for f in changes if f['code'] == HANDOVER] == [change]


def test_other_new_limit_still_blocks_an_improving_placement():
    cap = _policy('No duties', {'kind': 'max_duties', 'maximum': 0, 'window': 'week'},
                  scope={'person_ids': [PERSON]})
    old, new = (_rota(minutes, other_rules=[cap]) for minutes in (0, 14))
    assert _gap(new)['detail']['observed_minutes'] == 14
    assert _fill(old) == ('blocked', False, ['MAX_DUTIES'])
    with pytest.raises(Problem) as error:
        _admit(old, new)
    assert [f['code'] for f in error.value.details['findings']] == ['MAX_DUTIES']


def _check(*rows):
    return {'valid': False, 'findings': list(rows)}


def test_only_observed_minutes_can_change_within_the_same_obligation():
    old, partial = _gap(_rota(0)), _gap(_rota(14))
    saved = deepcopy((old, partial))
    for before, new in ((old, partial), (partial, deepcopy(partial)), (partial, {**partial, 'message': 'Reworded'})):
        assert candidate_finding_key(before) == candidate_finding_key(new)
        assert new_candidate_findings(_check(before), _check(new)) == []
        assert comparison(_check(before), _check(new))['no_new_problems']
    assert (old, partial) == saved


def test_placement_keeps_a_loss_when_only_the_full_baseline_knows_the_transfer():
    old, worse = _gap(_rota(14)), _gap(_rota(0))
    # The shared session check calls this new, the candidate's full check calls it worse.
    [blocker] = staffing._placement_findings(_check(), _check(worse), lambda: _check(old))
    assert blocker['code'] == HANDOVER


def test_new_obligations_cannot_use_the_old_transfer_as_credit():
    old, partial = _gap(_rota(0)), _gap(_rota(14))
    different = _gap(_rota(14, outgoing=_uid('other-duty')))
    service = _uid('other-service')
    changes = [
        {'minimum_minutes': 16}, {'line': 1}, {'qualification': {'people': [_uid('other')]}},
        {'service_id': service, 'transfer_id': digest([service, [OUTGOING, INCOMING]])},
    ]
    variants = [different, {**partial, 'rule_id': _uid('other-rule')}, {**partial, 'severity': 'warning'},
                {**partial, 'end': '2026-10-17T06:17:00+00:00'}, {**partial, 'rule_version': 2}]
    variants.extend({**partial, 'detail': {**partial['detail'], **change}} for change in changes)
    for new in variants:
        assert candidate_finding_key(old) != candidate_finding_key(new)
        [blocker] = new_candidate_findings(_check(old), _check(new))
        assert blocker == {**new, 'change': 'new'}
        result = comparison(_check(old), _check(new), severities=('error', 'warning'))
        assert result['comparison_complete'] and result['new_or_worse_findings'] == [blocker]


@pytest.mark.parametrize(('field', 'value'), [
    ('minimum_minutes', None), ('minimum_minutes', 0), ('minimum_minutes', True), ('minimum_minutes', 15.0),
    ('observed_minutes', None), ('observed_minutes', -1), ('observed_minutes', '14'), ('observed_minutes', False),
    ('observed_minutes', 14.5), ('observed_minutes', float('nan')), ('observed_minutes', float('inf')),
    ('observed_minutes', 15), ('service_id', None), ('transfer_id', 'foreign'), ('affected_shift_ids', [INCOMING]),
    ('affected_shift_ids', [INCOMING, INCOMING]), ('affected_shift_ids', [OUTGOING, _uid('foreign')]),
])
def test_malformed_measure_or_pair_cannot_match_even_itself(field, value):
    row = _gap(_rota(0))
    row['detail'][field] = value
    if field == 'affected_shift_ids':
        row['detail']['transfer_id'] = digest([row['detail']['service_id'], value])
    _assert_incomplete(row)


def test_missing_and_unproven_measure_cannot_be_reused():
    row = _gap(_rota(14))
    for field in ('observed_minutes', 'minimum_minutes', 'service_id', 'transfer_id', 'affected_shift_ids'):
        other = deepcopy(row)
        del other['detail'][field]
        _assert_incomplete(other)
    for change in ({'rule_id': None}, {'start': None}, {'end': 'invalid'}, {'end': row['start']},
                   {'proven': False}, {'implementation_error': True}):
        _assert_incomplete({**row, **change})


def _assert_incomplete(row):
    good, bad = _check(_gap(_rota(0))), _check(row)
    for before, after in ((bad, bad), (bad, good), (good, bad)):
        result = comparison(before, after)
        assert not result['comparison_complete'] and not result['no_new_problems']
        [blocker] = result['new_or_worse_findings']
        assert blocker['code'] == HANDOVER and blocker['change'] == 'new'
        assert new_candidate_findings(before, after) == [blocker]


@pytest.mark.parametrize('protect_intervals', [True, False])
def test_one_observation_cannot_excuse_duplicate_transfers(protect_intervals):
    old, partial = _gap(_rota(0)), _gap(_rota(14))
    for before, after in ((_check(old), _check(partial, partial)), (_check(old, old), _check(partial))):
        assert new_candidate_findings(before, after)
        result = comparison(before, after, protect_intervals=protect_intervals)
        assert not result['comparison_complete'] and not result['no_new_problems']
        assert result['new_or_worse_findings'] == [{**partial, 'change': 'new'}] * len(after['findings'])

    other = {**partial, 'rule_id': _uid('other-rule')}
    result = comparison(_check(old), _check(partial, other), protect_intervals=protect_intervals)
    assert result['comparison_complete'] and result['unchanged_existing_count'] == 1
    assert result['new_or_worse_findings'] == [{**other, 'change': 'new'}]


def test_handover_progress_does_not_change_coverage_comparison():
    gap = {'code': 'SCOPED_COVERAGE_GAP', 'severity': 'error', 'rule_id': _uid('coverage'), 'shift_id': INCOMING,
           'start': '2026-10-17T06:00:00+00:00', 'end': '2026-10-17T06:16:00+00:00',
           'detail': {'required': 1, 'available': 0, 'scheduled': 0}}
    # An extra person can improve handover without qualifying for this separate cover rule.
    still_open = {**gap, 'detail': {**gap['detail'], 'scheduled': 1}}
    assert new_candidate_findings(_check(gap, _gap(_rota(0))), _check(still_open, _gap(_rota(14)))) == []


def _gaps_by_shift(data):
    return {
        f['shift_id']: f
        for f in finding_observations(evaluate(data, explain_findings=False))
        if f['code'] == HANDOVER
    }


def test_improving_one_handover_refuses_when_another_worsens_and_accepts_when_unchanged():
    before = _two_handovers(0, 10)
    worse_b = _two_handovers(14, 5)
    same_b = _two_handovers(14, 10)
    gaps_before, gaps_worse, gaps_same = map(_gaps_by_shift, (before, worse_b, same_b))
    assert len(gaps_before) == len(gaps_worse) == len(gaps_same) == 2
    assert set(gaps_before) == set(gaps_worse) == set(gaps_same)
    key_a = next(sid for sid, row in gaps_before.items() if row['detail']['observed_minutes'] == 0)
    key_b = next(sid for sid, row in gaps_before.items() if row['detail']['observed_minutes'] == 10)
    assert gaps_worse[key_a]['detail']['observed_minutes'] == 14
    assert gaps_worse[key_b]['detail']['observed_minutes'] == 5
    assert gaps_same[key_a]['detail']['observed_minutes'] == 14
    assert gaps_same[key_b]['detail']['observed_minutes'] == 10

    with pytest.raises(Problem) as error:
        _admit(before, worse_b)
    assert (error.value.status, error.value.code) == (422, 'EDIT_INVALID')
    [blocker] = error.value.details['findings']
    assert (blocker['code'], blocker['shift_id']) == (HANDOVER, key_b)
    prior, proposed_worse, proposed_same = map(evaluate, (before, worse_b, same_b))
    worse_changes = comparison(prior, proposed_worse)['new_or_worse_findings']
    assert [(f['code'], f['change'], f['detail']['transfer_id'], f['detail']['observed_minutes'])
            for f in worse_changes] == [(HANDOVER, 'worse', gaps_worse[key_b]['detail']['transfer_id'], 5)]
    assert [(f['detail']['transfer_id'], f['detail']['observed_minutes'])
            for f in new_candidate_findings(prior, proposed_worse)] == [
        (gaps_worse[key_b]['detail']['transfer_id'], 5)
    ]

    assert not _admit(before, same_b)['valid']
    assert comparison(prior, proposed_same)['no_new_problems']
    assert new_candidate_findings(prior, proposed_same) == []


def test_stepwise_handover_progress_accepts_improvements_and_refuses_step_back():
    s0, s5, s14, s10 = map(_rota, (0, 5, 14, 10))
    gaps = [_gap(state) for state in (s0, s5, s14, s10)]
    assert [g['detail']['observed_minutes'] for g in gaps] == [0, 5, 14, 10]
    assert len({g['detail']['transfer_id'] for g in gaps}) == 1

    for prior_state, next_state in ((s0, s5), (s5, s14)):
        assert not _admit(prior_state, next_state)['valid']
        prior, proposed = evaluate(prior_state), evaluate(next_state)
        assert comparison(prior, proposed)['no_new_problems']
        assert new_candidate_findings(prior, proposed) == []

    with pytest.raises(Problem) as error:
        _admit(s14, s10)
    assert (error.value.status, error.value.code) == (422, 'EDIT_INVALID')
    [blocker] = error.value.details['findings']
    assert (blocker['code'], blocker['shift_id']) == (HANDOVER, gaps[3]['shift_id'])
    prior, proposed = evaluate(s14), evaluate(s10)
    changes = comparison(prior, proposed)['new_or_worse_findings']
    assert [(f['code'], f['change'], f['detail']['observed_minutes']) for f in changes] == [(HANDOVER, 'worse', 10)]
    assert [(f['code'], f['detail']['observed_minutes']) for f in new_candidate_findings(prior, proposed)] == [
        (HANDOVER, 10)
    ]
