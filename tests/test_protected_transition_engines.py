"""Protected side of a next-day combination: engine edge cases beyond the A-TRANSITION-02 golden scenario.

Both engines must keep the mandatory transition (never both duties) and prefer the configured side only where the
side decides the outcome. Each case runs the basic scheduler once and CP-SAT with several seeds and shuffled inputs.
"""
import copy
import uuid
from datetime import datetime

import pytest

from packages.domain.generation import generate as basic
from tests.golden_checks import feasible, place, shift, solve

SEEDS = (11, 29, 47)
# Stability only, as in A-TRANSITION-02: no other score term can decide which duty is kept.
OPTIONS = {'mode': 'rebalance', 'shortlist_width': 0,
           'scoring': {'weights': {'coverage': 0, 'rules': 0, 'fairness': 0, 'preferences': 0, 'stability': 100}}}


def engines():
    yield 'basic', lambda data: basic(data, 5)
    for seed in SEEDS:
        yield f'cp_sat seed {seed}', lambda data, seed=seed: solve(data, seed)


def transition_rule(h, lines):
    """One mandatory next-day line per entry, authored and approved through the v2 rule catalogue."""
    dept = h.get('admin', '/api/me')['department']
    h.command('admin', 'department.display', {'rule_catalogue': True, 'reason': 'Rule catalogue trial'},
              dept['id'], dept['revision'])
    lines = [{'id': str(uuid.uuid4()), 'numbers': {'apply': {'value': None, 'level': 'mandatory'}},
              'settings': {'forbidden_transition': settings}} for settings in lines]
    response = h.client('coordinator').post('/api/rules/catalogue/duty_spacing/check',
                                            json={'catalogue_version': 2, 'lines': lines, 'settings': None})
    assert response.status_code == 200, response.text
    proposal = h.command('coordinator', 'rule.propose', {
        'catalogue_id': 'duty_spacing', 'catalogue_version': 2, 'lines': lines, 'reason': 'Synthetic transition rule',
        'acknowledged_overlaps': [row['line_id'] for row in response.json()['overlaps']]})['record']
    h.command('approver', 'policy.activate', {'reason': 'Independent synthetic approval'},
              proposal['id'], proposal['revision'])


def rota(h, duties, lines, *, target=1):
    """One synthetic person holding every listed duty: {key: (type name, day in October 2026)}, 08:00-12:00."""
    types = {name: h.configure('assignment_types', {
        'name': f'Transition {name} {uuid.uuid4().hex[:6]}', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0, 'maximum': 1, **({'target': target} if target else {})}]}},
    )['record']['id'] for name in sorted({name for name, _ in duties.values()})}
    workspace = h.workspace(start='2026-10-04', end='2026-10-11')
    for name, day in duties.values():
        workspace = h.shift(workspace, typ=types[name], start=f'2026-10-{day:02d}T08:00:00+02:00',
                            end=f'2026-10-{day:02d}T12:00:00+02:00', people=[])['workspace']
    transition_rule(h, [{key: value for key, value in line.items() if key not in ('from', 'to')}
                        | {'from_type_ids': [types[line['from']]], 'to_type_ids': [types[line['to']]]}
                        for line in lines])
    data = h.snapshot(workspace)
    person = h.seed['people'][0]
    data['people'] = {person: data['people'][person]}
    data['generation_options'] = copy.deepcopy(OPTIONS)
    ids = {}
    for key, (name, day) in duties.items():
        start = datetime.fromisoformat(f'2026-10-{day:02d}T08:00:00+02:00')
        ids[key] = next(row['id'] for row in data['shifts'] if row['assignment_type_id'] == types[name]
                        and datetime.fromisoformat(str(row['start'])) == start and row['id'] not in ids.values())
    for sid in ids.values():
        place(data, sid, [person])
    return data, ids, person


def kept(data, ids, person, result):
    draft = feasible(data, result)
    return {key for key, sid in ids.items() if person in [p['person_id'] for p in shift(draft, sid)['participants']]}


def protection_cost(result):
    return [row['value'] for row in result.get('objectives', []) if row['name'] == 'transition_protection']


PAIR = {'earlier': ('E', 4), 'later': ('L', 5)}


@pytest.mark.parametrize('target', [1, None], ids=['cover-target', 'no-cover-target'])
@pytest.mark.parametrize('side', ['earlier', 'later'])
def test_each_protected_side_decides_the_pair_in_both_engines(h, side, target):
    """The mirrored sides and the side-less line, so each engine's direction is pinned by the outcome itself."""
    data, ids, person = rota(h, PAIR, [{'from': 'E', 'to': 'L', 'protected_side': side}], target=target)
    unset = copy.deepcopy(data)
    for policy in unset['policies']:
        for line in policy['definition']['rule'].get('lines') or []:
            ((line.get('settings') or {}).get('forbidden_transition') or {}).pop('protected_side', None)
    for name, engine in engines():
        assert kept(data, ids, person, engine(data)) == {side}, name
        result = engine(unset)
        assert len(kept(unset, ids, person, result)) == 1, name
        assert not protection_cost(result), name
    # Without a side each engine still answers the same way for every seed and input order.
    assert len({frozenset(kept(unset, ids, person, solve(unset, seed))) for seed in SEEDS}) == 1


def test_lines_protecting_opposite_sides_apply_no_preference(h):
    data, ids, person = rota(h, PAIR, [{'from': 'E', 'to': 'L', 'protected_side': 'earlier'},
                                       {'from': 'E', 'to': 'L', 'protected_side': 'later'}])
    for name, engine in engines():
        result = engine(data)
        assert len(kept(data, ids, person, result)) == 1, name
        assert not protection_cost(result), name


@pytest.mark.parametrize('lines', [
    pytest.param({'d1': ('X', 4), 'd2': ('X', 5), 'd3': ('X', 6)}, id='one-type'),
    pytest.param({'d1': ('E', 4), 'd2': ('M', 5), 'd3': ('L', 6)}, id='two-lines'),
])
@pytest.mark.parametrize('side', ['earlier', 'later'])
def test_three_day_chain_loses_only_the_middle_duty(h, lines, side):
    """With cover targets. Without them CP-SAT still drops two of the three duties (issue 2161, solver cost form)."""
    names = [name for name, _ in lines.values()]
    rule = [{'from': a, 'to': b, 'protected_side': side} for a, b in dict.fromkeys(zip(names, names[1:]))]
    data, ids, person = rota(h, lines, rule)
    for name, engine in engines():
        assert kept(data, ids, person, engine(data)) == {'d1', 'd3'}, name


@pytest.mark.parametrize('side', ['earlier', 'later'])
@pytest.mark.parametrize('locked', ['earlier', 'later'])
def test_locked_counterpart_is_kept_whichever_side_is_protected(h, side, locked):
    data, ids, person = rota(h, PAIR, [{'from': 'E', 'to': 'L', 'protected_side': side}])
    shift(data, ids[locked])['locked'] = True
    for name, engine in engines():
        result = engine(data)
        assert kept(data, ids, person, result) == {locked}, name
        assert [row['shift_id'] for row in result['removals']] == [ids[next(k for k in ids if k != locked)]], name


@pytest.mark.parametrize('target', [1, None], ids=['cover-target', 'no-cover-target'])
@pytest.mark.parametrize('side', ['earlier', 'later'])
def test_protected_duty_on_leave_keeps_its_counterpart(h, side, target):
    """Leave refuses the protected duty anyway, so the transition is no reason to lose the other duty too."""
    person = h.seed['people'][0]
    day = PAIR[side][1]
    h.command('coordinator', 'availability.record', {
        'person_id': person, 'kind': 'recorded_leave', 'private_reason': 'Synthetic leave',
        'start': f'2026-10-{day:02d}T00:00:00+02:00', 'end': f'2026-10-{day + 1:02d}T00:00:00+02:00'})
    data, ids, person = rota(h, PAIR, [{'from': 'E', 'to': 'L', 'protected_side': side}], target=target)
    other = next(key for key in ids if key != side)
    for name, engine in engines():
        assert kept(data, ids, person, engine(data)) == {other}, name

