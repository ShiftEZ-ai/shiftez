"""Whole-duty supervisor selection and interval-specific pairing opportunities."""
from copy import deepcopy

import pytest

from packages.domain import validation
from tests.rota_strategies import RANK, policy, uid
from tests.test_supervision_booking_mode import SUPERVISOR, TRAINEE, peer_of, rota


def paired_duty():
    data = rota()
    [shift] = data['shifts']
    seats = {p['person_id']: p for p in shift['participants']}
    other, second = peer_of(data, SUPERVISOR), peer_of(data, TRAINEE)
    shift['participants'] = [
        seats[SUPERVISOR], {**seats[SUPERVISOR], 'person_id': other, 'id': uid('other')},
        seats[TRAINEE], {**seats[TRAINEE], 'person_id': second, 'id': uid('second')},
    ]
    current = data['types'][shift['assignment_type_id']]['definition']
    for definition in (shift['type_snapshot']['definition'], current):
        definition['requirements'][0]['maximum'] = 4
        definition['supervision']['trainees_per_supervisor'] = 2
    return data, shift, other, second


def spread(*supervisors, within='calendar_week'):
    rule = {'kind': 'spread_evenly', 'within': within}
    if supervisors:
        rule['supervisor_conditions'] = {'conditions': [{'field': 'person_ids', 'values': list(supervisors)}]}
    return policy('spread', rule)


@pytest.mark.parametrize('variant', ['template_line', 'count_bucket'])
def test_checks_each_eligible_supervisor_once_per_duty_and_rule(monkeypatch, variant):
    data, shift, other, second = paired_duty()
    first, sibling, unfiltered = spread(SUPERVISOR), spread(other), spread()
    for i, line in enumerate((first, sibling, unfiltered)):
        line[variant] = {'id': uid('template'), 'line': i} if variant == 'template_line' else (('person_ids', i),)
    data['policies'] = [first, sibling, unfiltered]
    # Only the second duty is being edited. The first still counts towards the week.
    shift['participants'][-1]['start'] = '2026-10-05T10:00:00+00:00'
    following = deepcopy(shift)
    for row in [following, *following['participants']]:
        row['id'] = uid('next-' + row['id'])
        for key in ('start', 'end'):
            row[key] = row[key].replace('2026-10-05', '2026-10-06')
    data['shifts'].append(following)
    data['focus_ids'] = [following['id']]
    checked = []
    select = validation.eligible_supervisors

    def measured(data, rule, duty, candidates):
        checked.extend((duty['id'], id(rule), pid) for pid in candidates)
        return select(data, rule, duty, candidates)

    monkeypatch.setattr(validation, 'eligible_supervisors', measured)
    buckets = list(validation.weekly_spread(
        data, data['shifts'], set(data['focus_ids']), data['policies'],
        lambda duty, definition, a, b: validation.rule_coverage_people(data, duty, a, b, definition=definition),
        lambda *_: 1, lambda sid, tid, pid: int(pid == SUPERVISOR), lambda: None, touched={following['id']}))
    assert [list(loads) for _, _, _, loads, *_ in buckets] == [[SUPERVISOR], [other], [SUPERVISOR, other]]
    duties = [shift['id'], following['id']]
    for _, _, opportunities, *_ in buckets:
        assert [key for _, _, key in opportunities] == [
            (sid, tid) for sid in duties for tid in (TRAINEE, second)]
    assert checked == [(sid, id(line['definition']['rule']), pid)
                       for sid in duties for line in (first, sibling) for pid in (SUPERVISOR, other)]


def test_solver_terms_follow_current_rank_capacity_and_candidate_order():
    data, shift, other, second = paired_duty()
    sid = shift['id']
    for membership in data['memberships']:
        if membership['person_id'] == second:
            membership['category_id'] = RANK
    morning = {'start_time': '08:00', 'end_time': '10:00'}
    data['policies'] = [
        spread(other, SUPERVISOR, within='rota'),
        policy('restricted', {'kind': 'supervision_limit', 'mode': 'allowed_ranks',
                              'trainee_category_ids': [RANK]}, {**morning, 'person_id': other}),
        policy('limited', {'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': 2,
                           'trainee_category_ids': [RANK]}, {**morning, 'person_id': SUPERVISOR}),
    ]
    calls = []

    def chosen(duty, pid):
        calls.append(('choose', pid))
        return pid

    def paired(duty, tid, pid):
        calls.append(('pair', tid, pid))
        return (tid, pid) if pid == SUPERVISOR else None

    [(_, _, opportunities, loads, *_)] = validation.weekly_spread(
        data, [shift], {sid}, data['policies'], lambda *_: shift['participants'],
        chosen, paired, lambda: calls.append('check'))
    rank_capacity = (((RANK,), 2, 0, ()),)
    assert opportunities == [
        (TRAINEE, {SUPERVISOR: ((), SUPERVISOR)}, (sid, TRAINEE)),
        (second, {SUPERVISOR: (rank_capacity, SUPERVISOR), other: ((), other)}, (sid, second))]
    assert loads == {SUPERVISOR: {(sid, tid): (tid, SUPERVISOR) for tid in (TRAINEE, second)}, other: {}}
    assert calls == [
        'check', ('choose', SUPERVISOR), ('choose', TRAINEE), ('pair', TRAINEE, SUPERVISOR),
        ('choose', SUPERVISOR), ('choose', other), ('choose', second),
        ('pair', second, SUPERVISOR), ('pair', second, other),
        ('choose', SUPERVISOR), ('choose', other), ('pair', TRAINEE, SUPERVISOR), ('pair', TRAINEE, other),
        ('choose', SUPERVISOR), ('choose', other), ('pair', second, SUPERVISOR), ('pair', second, other)]


def test_validation_includes_zero_load_and_refreshes_selection():
    data, shift, other, _ = paired_duty()
    data['policies'] = [spread(SUPERVISOR, other, within='rota')]
    original = deepcopy(data)
    [finding] = validation.evaluate(data)['findings']
    assert data == original
    assert finding['code'] == 'SUPERVISION_LEVEL'
    assert finding['detail']['actual'] == {SUPERVISOR: 2, other: 0}
    assert finding['detail']['affected_shift_ids'] == [shift['id']]
    rule = data['policies'][0]['definition']['rule']
    rule['supervisor_conditions']['conditions'][0]['values'] = [SUPERVISOR]
    assert validation.evaluate(data)['findings'] == []
