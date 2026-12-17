"""Edges of an approved overtime offer cap: a zero cap, the basic scheduler, and the offer's date window.

Each case compiles a sibling of the reviewed A-OVERTIME-CAP-01 scenario through the same public commands. The
sibling is not registered in the golden pack. Its duties are extra cover, so a place can be filled only as
overtime. A second, uncapped offer covers the day after the capped offer ends, so overtime permission on that
day is separate from the cap.
"""
import copy
from functools import cache

import pytest

from packages.domain.cp_sat import generate as cp_sat_generate
from packages.domain.conditions import active_rules
from packages.domain.generation import allocation_overtime_allowed, generate as greedy_generate
from packages.domain.validation import evaluate, finding_observations
from scripts.golden_scenarios import load_pack
from tests.golden_cache import compiled_golden_harness
from tests.golden_checks import feasible, place, shift, solve


BASE = next(spec for spec in load_pack() if spec['id'] == 'A-OVERTIME-CAP-01')
# The capped offer runs 2027-01-04 up to its exclusive end 2027-01-06: 01-05 is its last included day.
INSIDE, LAST, AFTER = 'd04', 'd05', 'd06'
DAYS = {INSIDE: '2027-01-04', LAST: '2027-01-05', AFTER: '2027-01-06'}
SEEDS = BASE['expect']['seed_robustness']['seeds']


def sibling(cap):
    """The reviewed scenario with the offer capped at `cap` and empty extra-cover duties on three days."""
    rows = {row['key']: copy.deepcopy(row) for row in BASE['commands']}
    rows['offer']['payload']['overtime_duty_cap'] = cap
    later = copy.deepcopy(rows['offer'])
    later['key'] = 'later_offer'
    del later['payload']['overtime_duty_cap']
    later['payload']['line'].update(id='5d0f6f0e-6f4b-4f43-9a52-2f7c1d0e8a61', starts_on='2027-01-06',
                                    ends_on='2027-01-08')
    later['payload']['reason'] = 'Synthetic uncapped overtime offer'
    approve_later = {**copy.deepcopy(rows['approved']), 'key': 'later_approved', 'target': '$later_offer',
                     'revision': '$later_offer.revision'}
    duty_type = rows['first_type']
    duty_type['payload']['value'].update(name='A-OVERTIME-CAP-01 extra-cover duty', definition={
        'extra_cover': True, 'extra_cover_unfilled': 'open', 'requirements': [{'minimum': 1, 'maximum': 1}]})
    duties = []
    for key, day in DAYS.items():
        duty = copy.deepcopy(rows['first'])
        duty['key'] = key
        duty['payload'].update(start=f'{day}T08:00:00+02:00', end=f'{day}T12:00:00+02:00', participants=[])
        duties.append(duty)
    keep = [rows[key] for key in ('rank', 'service', 'room_type', 'room', 'p0', 'p0_rank', 'p0_service',
                                  'offer', 'approved')]
    commands = [*keep, later, approve_later, rows['workspace'], duty_type, *duties]
    return {**BASE, 'id': f"{BASE['id']}-EDGE-CAP-{cap}", 'commands': commands}


@pytest.fixture(scope='module')
def capped(tmp_path_factory, database_template):
    """Snapshot and ids for the sibling scenario with one cap value, compiled once per module."""
    from tests.test_staff_wishes import department_settings

    @cache
    def run(cap):
        spec = sibling(cap)
        with compiled_golden_harness(tmp_path_factory, database_template, spec) as (harness, compiled):
            me = harness.get('admin', '/api/me')
            harness.command('admin', 'department.settings', {
                **department_settings(harness), 'generation_defaults': spec['inputs']['generation_options']},
                me['department']['id'], me['organisation']['revision'])
            draft = harness.refresh_draft_baseline(harness.detail(compiled['workspace'])['workspace'])
            return harness.snapshot(draft), compiled['ids']

    def case(cap):
        data, ids = run(cap)
        return copy.deepcopy(data), ids

    return case


@pytest.fixture(params=[greedy_generate, cp_sat_generate], ids=['basic', 'cp_sat'])
def generate(request):
    return request.param


def cap_policy(data, ids):
    [cap] = [p for p in data['policies'] if p.get('_overtime_cap_fact_id') == ids['offer']]
    return cap


def overtime(data, ids, *keys, fixed=False):
    for key in keys:
        place(data, ids[key], [{'person_id': ids['p0'], 'overtime': True, 'fixed': fixed}])
    return data


def breaches(validation, rule_id=None):
    return [(f['person_id'], f['severity'], f['detail']['actual'], f['detail']['amount'])
            for f in finding_observations(validation) if f['code'] == 'QUOTA_ABOVE_MAXIMUM'
            and (rule_id is None or f.get('rule_id') == rule_id)]


def not_allowed(validation):
    return [(f['shift_id'], f['person_id']) for f in finding_observations(validation)
            if f['code'] == 'OVERTIME_NOT_ALLOWED']


def filled(result, ids):
    """Duty keys the engine filled, each checked as an overtime place for the only person."""
    names = {ids[key]: key for key in DAYS}
    rows = [row['participant'] for row in result['additions']]
    assert all((row['person_id'], row['overtime']) == (ids['p0'], True) for row in rows), rows
    return sorted(names[row['shift_id']] for row in rows)


def test_the_offer_grants_overtime_on_every_duty_whatever_its_cap(capped):
    """Permission comes from the offers and the cap only counts, so a zero cap still permits overtime."""
    for cap in (0, 1):
        data, ids = capped(cap)
        assert cap_policy(data, ids)['definition']['severity'] == 'mandatory'
        # Resolve catalogue lines into the rules both engines read.
        data['policies'] = active_rules(data['policies'], context=data)
        for key in DAYS:
            assert allocation_overtime_allowed(data, shift(data, ids[key]), ids['p0']), (cap, key)


def test_zero_cap_refuses_a_single_overtime_duty_in_the_validator(capped):
    data, ids = capped(0)
    cap = cap_policy(data, ids)
    one = evaluate(overtime(copy.deepcopy(data), ids, INSIDE))
    assert not one['valid']
    assert breaches(one, cap['id']) == [(ids['p0'], 'error', 1, 0)]
    assert not_allowed(one) == []
    # Control: the same single overtime duty under a cap of one is valid.
    control, control_ids = capped(1)
    assert evaluate(overtime(control, control_ids, INSIDE))['valid']


def test_zero_cap_refuses_a_fixed_overtime_duty_in_cp_sat(capped):
    data, ids = capped(0)
    excess = overtime(data, ids, INSIDE, fixed=True)
    control, control_ids = capped(1)
    control = overtime(control, control_ids, INSIDE, fixed=True)
    for seed in SEEDS:
        result = solve(excess, seed, feasibility_only=True)
        assert result['status'] == 'requirements_conflict', result['status']
        feasible(control, solve(control, seed, feasibility_only=True))


@pytest.mark.parametrize('cap', [0, 1, 2])
def test_both_engines_fill_capped_offer_days_only_up_to_the_cap(capped, generate, cap):
    """Each engine fills the offer's two days only up to the cap, and the uncapped day after it in every case."""
    data, ids = capped(cap)
    before = copy.deepcopy(data)
    result = generate(data, 5)
    assert data == before
    assert result['status'] == 'candidate_feasible', result['status']
    assert result['validation']['valid'], result['validation']
    days = filled(result, ids)
    assert AFTER in days, days
    assert len([key for key in days if key != AFTER]) == cap, days
    assert breaches(result['validation']) == []
    assert result['summary']['open_extra_cover_places_count'] == 2 - cap
    if generate is cp_sat_generate:
        assert result['optimality_proven']


def test_a_duty_on_the_last_included_day_counts_towards_the_cap(capped):
    data, ids = capped(1)
    cap = cap_policy(data, ids)
    both = evaluate(overtime(data, ids, INSIDE, LAST))
    assert not both['valid']
    assert breaches(both, cap['id']) == [(ids['p0'], 'error', 2, 1)]
    assert not_allowed(both) == []


@pytest.mark.parametrize('cap', [0, 1])
def test_a_duty_on_the_day_after_the_offer_does_not_count_towards_the_cap(capped, cap):
    data, ids = capped(cap)
    keys = (AFTER,) if cap == 0 else (LAST, AFTER)
    check = evaluate(overtime(data, ids, *keys))
    assert check['valid'], breaches(check)
    assert breaches(check) == []
    assert not_allowed(check) == []
