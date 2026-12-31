"""Synthetic departments on which the check, the score and the solver must keep giving the same answers.

One seed gives one small, one medium and (every third seed) one large department, in memory and with fixed ids, so the
same seed gives the same department in every process and on every commit. The shapes take turns.

SHIFTEZ_WAVE4_PARITY_SEEDS is the number of seeds. The default is the quick set every pull request runs: each shape is
checked and scored in s and m, and solved once. A deeper run solves every s and m department, and without `-m` it also
seeds one department through the product's API (nightly in CI):

    SHIFTEZ_WAVE4_PARITY_SEEDS=200 python -m pytest tests/test_wave4_parity.py

To compare two commits, write the digests on the base and read them back on the head. It names every department that
differs, and which part of the answer (findings, score or solver) does:

    python -m tests.test_wave4_parity --seeds 200 --out /tmp/base.json      # on the base
    python -m tests.test_wave4_parity --seeds 200 --against /tmp/base.json  # on the head
"""
import argparse
from collections import Counter
import copy
from datetime import date, datetime, timedelta
import json
import math
import os
from pathlib import Path
import random
import re
import sys
from zoneinfo import ZoneInfo

import pytest

from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS, INTERNAL_CHECK_KEYS, PolicyDefinition, TypeDefinition
from packages.domain import input_manifest
from packages.domain.conditions import active_rules
from packages.domain.cp_sat import generate
from packages.domain.finding_identity import finding_key
from packages.domain.score import COMPONENTS, flags, saved_rota_score, schedule_score
from packages.domain.time import pin_clock
from packages.domain.validation import evaluate, finding_observations
from tests.golden_checks import place
from tests.scheduler_departments import apply
from tests.synthetic_departments import seed_synthetic
from tests.test_validation_score_wave2_equivalence import _id, _rich_department

SEEDS_ENV = 'SHIFTEZ_WAVE4_PARITY_SEEDS'
DEFAULT_SEEDS = 4  # Every shape once in s and m.
QUICK_SOLVES = [('m', 0), ('s', 1), ('s', 2), ('s', 3)]  # Every shape once, in both sizes.
LARGE_EVERY = 3  # Shares no factor with the number of shapes, so the large size meets them all too.
SIZES = {
    's': {'n_people': 10, 'n_days': 4, 'shifts_per_day': 3},
    'm': {'n_people': 20, 'n_days': 8, 'shifts_per_day': 4},
    'l': {'n_people': 80, 'n_days': 14, 'shifts_per_day': 8},
}
SOLVED = ('s', 'm')
SEARCH = 0.3  # CP-SAT deterministic time, so a busy machine gives the same rota as a quiet one.
OPTIONS = {'mode': 'rebalance', 'allocation_order': 'tiered', 'diagnostic_seconds': 1}
CLOCK = '2026-10-03T07:00:00+00:00'
ZONE = 'Europe/London'  # The clocks go back on Sunday 25 October 2026, the third night of the overnight shape.
REFUSED = {'invalid_inputs', 'model_invalid', 'translation_error', 'unsupported_rules'}  # Never the answer to a valid department.
SOLVER_STATUSES = {'OPTIMAL', 'FEASIBLE', 'INFEASIBLE', 'UNKNOWN'}
CANDIDATES = {'candidate_feasible', 'candidate_with_gaps'}
VERSIONS = {'engine_version', 'contracts', 'fingerprint', 'version'}  # A new version alone is not another answer.
# The solver's answer without its clocks, versions and search statistics.
SOLVER_ANSWER = ('status', 'solver_status', 'weighted_status', 'optimality_proven', 'score', 'score_completed',
                 'objectives', 'objective_components', 'compiled_component_values', 'additions', 'removals', 'issues')


# Departments

def add_rule(data, name, rule, scope=None, severity='mandatory'):
    data['policies'].append({
        'id': _id('wave4:' + name), 'name': name, 'kind': rule['kind'], 'department_id': data['department']['id'],
        'status': 'active', 'active': True, 'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None,
        'definition': PolicyDefinition.model_validate(
            {'rule': rule, 'scope': scope or {}, 'severity': severity}).model_dump(mode='json')})


def use_type(data, shifts, name, **definition):
    """Give these sessions a duty type of their own; returns its id."""
    ident, definition = _id('wave4:' + name), TypeDefinition(**definition).model_dump(mode='json')
    data['types'][ident] = {**next(iter(data['types'].values())), 'id': ident, 'name': name, 'definition': definition}
    for shift in shifts:
        shift.update(assignment_type_id=ident, type_snapshot={'id': ident, 'name': name, 'definition': copy.deepcopy(definition)})
    return ident


def clinic(data, people, rng):
    """Day clinics; the planted person goes from one straight into the next."""
    for shift in data['shifts'][:2]:
        place(data, shift['id'], people[:1])
    return {'MIN_REST'}


def supervision(data, people, rng):
    """Trainees, supervisors and named leads; the planted trainee works alone."""
    trainee, skill = _id('wave4:trainee'), _id('wave4:supervising')
    owned = {'department_id': data['department']['id'], 'starts_on': '2020-01-01'}
    data['categories'][trainee] = {'id': trainee, 'active': True, **owned}
    data['capabilities'][skill] = {'id': skill, 'active': True, **owned}
    trainees, supervisors = people[:len(people) // 3], people[len(people) // 3:]
    for row in data['memberships']:
        if row['person_id'] in trainees:
            row['category_id'] = trainee
    data['grants'] = [{'id': _id('wave4:grant:' + pid), 'person_id': pid, 'capability_id': skill, 'service_id': None,
                       'revoked': False, **owned} for pid in supervisors]
    taught = data['shifts'][::3]
    use_type(data, taught, 'Teaching clinic', requirements=[{'minimum': 1, 'maximum': 4}], supervision={
        'trainee_category_ids': [trainee], 'capability_id': skill, 'trainees_per_supervisor': 2})
    led = use_type(data, data['shifts'][1::3], 'Led clinic', requirements=[{'minimum': 1, 'maximum': 3}])
    add_rule(data, 'supervision-cap', {'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': rng.randint(1, 2)})
    add_rule(data, 'lead', {'kind': 'team_lead_requirement', 'minimum': 1, 'maximum': 1}, {'assignment_type_id': led})
    place(data, taught[0]['id'], [{'person_id': trainees[0], 'participation': 'trainee'}])
    place(data, data['shifts'][1]['id'], supervisors[:1])
    return {'SUPERVISION_GAP', 'LEAD_GAP'}


def nights(data, people, rng):
    """Overnight duties across the end of summer time; the planted person works too many nights, then a day."""
    zone, daily = ZoneInfo(ZONE), []
    for shift in data['shifts']:
        on, slot = date.fromisoformat(shift['start'][:10]), datetime.fromisoformat(shift['start']).hour
        start, end, after = {8: (8, 12, 0), 12: (14, 18, 0), 16: (22, 6, 1)}[slot]
        shift.update({key: datetime(day.year, day.month, day.day, hour, tzinfo=zone).isoformat()
                      for key, day, hour in (('start', on, start), ('end', on + timedelta(days=after), end))})
        for participant in shift['participants']:
            participant.update(start=shift['start'], end=shift['end'])
        if slot != 16:
            daily.append(shift)
    nightly = [shift for shift in data['shifts'] if shift not in daily]
    night = use_type(data, nightly, 'Night duty', requirements=[{'minimum': 1, 'maximum': 2}])
    day = use_type(data, daily, 'Day duty', requirements=[{'minimum': 1, 'maximum': 3}])
    add_rule(data, 'night-then-day', {'kind': 'forbidden_transition', 'from_type_ids': [night], 'to_type_ids': [day]})
    add_rule(data, 'night-run', {'kind': 'max_consecutive_duty_days', 'assignment_type_ids': [night], 'maximum': 2})
    add_rule(data, 'after-nights', {'kind': 'rest_after_duty_run', 'assignment_type_ids': [night], 'run_days': 2,
                                    'hours': rng.choice([24, 36, 48])})
    for key, on in (('start', data['workspace']['starts_on']), ('end', data['workspace']['ends_on'])):
        data['quota_context'][key] = datetime.fromisoformat(on).replace(tzinfo=zone).isoformat()
    by_day = {shift['start'][:10]: shift for shift in reversed(nightly)}
    run = [by_day[on] for on in sorted(by_day)[:3]]
    for shift in run:
        place(data, shift['id'], people[:1])
    place(data, next(s for s in daily if s['start'][:10] == run[2]['end'][:10])['id'], people[:1])
    return {'CONSECUTIVE_DUTY_DAYS', 'FORBIDDEN_TRANSITION', 'REST_AFTER_DUTY_RUN'}


def restrictions(data, people, rng):
    """Closed weekdays, places, clinic floors and an outside rotation; the planted person works a closed day."""
    first = data['shifts'][0]
    add_rule(data, 'closed-days', {'kind': 'restriction', 'weekdays': [date.fromisoformat(first['start'][:10]).weekday()]},
             {'person_ids': people[:rng.randint(1, 3)]})
    add_rule(data, 'floor', {'kind': 'minimum_cover', 'minimum': 2}, {'service_ids': first['service_ids']})
    add_rule(data, 'ceiling', {'kind': 'maximum_participants', 'maximum': 2})
    add_rule(data, 'soft-days', {'kind': 'max_duties', 'maximum': 1, 'window': 'day'}, severity='advisory')
    data['rotations'].append({
        'id': _id('wave4:away'), 'person_id': people[-1], 'rotation_type_id': None, 'department_available': False,
        'starts_on': data['workspace']['starts_on'], 'ends_on': data['workspace']['ends_on']})
    place(data, first['id'], people[:1])
    return {'RESTRICTION', 'SCOPED_COVERAGE_GAP'}


SHAPES = (clinic, supervision, nights, restrictions)


def synthetic_department(size, seed):
    """(snapshot, codes the planted placements must raise). Every id and number follows from the size and the seed."""
    shape = SHAPES[seed % len(SHAPES)]
    rng = random.Random(f'wave4:{size}:{seed}')
    data = _rich_department(tz=ZONE if shape is nights else 'Etc/GMT-2',
                            include_rot_leave=shape is restrictions, **SIZES[size])
    if shape is nights:  # From 1 to 23 October, so that every size works the night the clocks change.
        data = json.loads(re.sub(r'2026-1[01]-\d\d', lambda found: str(date.fromisoformat(found[0]) + timedelta(days=22)),
                                 json.dumps(data)))
    people = list(data['people'])
    rng.shuffle(people)
    for policy in data['policies']:
        rule = policy['definition']['rule']
        if rule['kind'] == 'block_quota':
            rule['amount'] = float({'minimum': 1, 'maximum': rng.randint(3, 5), 'target': rng.randint(1, 3)}[rule['comparison']])
        elif rule['kind'] == 'min_rest':
            rule['hours'] = float(rng.choice([10, 11, 12]))
    for shift in data['shifts']:
        place(data, shift['id'], rng.sample(people[1:], rng.choice([0, 0, 1, 2])))
    for pid in rng.sample(people[1:-1], len(people) // 6):
        on = date.fromisoformat(data['workspace']['starts_on']) + timedelta(days=rng.randrange(SIZES[size]['n_days']))
        data['availability'].append({'id': _id('wave4:leave:' + pid), 'person_id': pid, 'kind': 'recorded_leave',
                                     'start': f'{on}T00:00:00+00:00', 'end': f'{on + timedelta(days=1)}T00:00:00+00:00'})
    planted = shape(data, people, rng)
    rng.choice(data['shifts'][len(data['shifts']) // 2:])['locked'] = True
    data['generation_options'] = dict(OPTIONS)
    data['input_manifest'] = input_manifest.manifest(data)
    # The solver names new assignments after the fingerprint. The manifest's own token changes with the engine version.
    data['fingerprint'] = input_manifest.digest({key: value for key, value in data.items() if key != 'input_manifest'})
    return data, planted


def seed_count():
    raw = os.environ.get(SEEDS_ENV) or str(DEFAULT_SEEDS)
    if not raw.isdecimal() or not int(raw):
        raise ValueError(f'{SEEDS_ENV} is a whole number from 1')
    return int(raw)


def matrix(seeds, sizes=tuple(SIZES)):
    return [(size, seed) for size in sizes for seed in range(0, seeds, 1 if size in SOLVED else LARGE_EVERY)]


def solves(seeds):
    return matrix(seeds, SOLVED) if seeds > DEFAULT_SEEDS else [case for case in QUICK_SOLVES if case[1] < seeds]


# Answers

def checked(data):
    return {key: value for key, value in evaluate(data).items() if key not in INTERNAL_CHECK_KEYS}


def scored(data, check):
    return schedule_score(data, check, data['generation_options'])


def solved(data, search=SEARCH):
    return generate(data, search, workers=1, deterministic=True)


def errors(check):
    return [finding for finding in finding_observations(check) if finding['severity'] == 'error']


def check_digest(check):
    observations = list(finding_observations(check))
    answer = {key: value for key, value in check.items() if key not in VERSIONS | INTERNAL_CHECK_KEYS}
    return {'sha256': input_manifest.digest(answer),
            'keys': input_manifest.digest(sorted(map(finding_key, observations))), 'errors': check['error_count'],
            'codes': dict(sorted(Counter(f"{f['code']}:{f['severity']}" for f in observations).items()))}


def parity_digest(data, *, solve=True, search=SEARCH):
    """The answers for one snapshot, small enough to store and compare. Equal digests mean equal answers, order included.

    The plain numbers beside each hash say what changed when the hash does."""
    check = checked(data)
    score = scored(data, check)
    digest = {
        'findings': check_digest(check),
        'score': {'sha256': input_manifest.digest({key: value for key, value in score.items() if key not in VERSIONS}),
                  'score': score['score'], 'raw': score['raw']},
    }
    if solve:
        result = solved(data, search)
        answer = {key: result.get(key) for key in SOLVER_ANSWER}
        digest['solver'] = {'sha256': input_manifest.digest(answer), **{key: answer[key] for key in SOLVER_ANSWER[:5]},
                            'additions': len(result['additions']), 'removals': len(result['removals']),
                            # The check of the finished rota. A run that ends without a rota has none.
                            'validation': check_digest(result['validation']) if result.get('validation') else None}
    return digest


def digests(seeds, sizes=tuple(SIZES)):
    return {f'{size}-{SHAPES[seed % len(SHAPES)].__name__}-{seed}':
            parity_digest(synthetic_department(size, seed)[0], solve=size in SOLVED) for size, seed in matrix(seeds, sizes)}


def differences(base, head):
    """(department, part) for every answer that is not the same on both sides."""
    return [(name, part) for name in sorted(base.keys() | head.keys())
            for part in ('findings', 'score', 'solver')
            if base.get(name, {}).get(part) != head.get(name, {}).get(part)]


# Invariants

def safety_findings(data, check):
    """By key: findings of the rule kinds that always bind, and broken facts no rule is needed for, such as two duties at
    once. The first kind is an error whatever happened to the rule's level; only a catalogue's advice slots may warn."""
    def source(rule, line):
        return rule, line.get('line'), line.get('slot')
    binding, other = set(), set()
    for rule in active_rules(data['policies'], context=data):
        if rule['definition']['rule']['kind'] in ALWAYS_MANDATORY_KINDS and not rule.get('_advisory_catalogue_slot'):
            binding.add(rule['id'])
        else:
            other.add(source(rule['id'], rule.get('template_line') or {}))
    found = [f for f in finding_observations(check)
             if f.get('rule_id') in binding and source(f['rule_id'], f.get('detail') or {}) not in other]
    downgraded = [f for f in found if f['severity'] != 'error']
    assert not downgraded, downgraded[:3]
    return {finding_key(f): f for f in [*found, *(f for f in errors(check) if not f.get('rule_id'))]}


def assert_check_and_score_agree(data, check, score):
    rules = {policy['id'] for policy in data['policies']}
    found = errors(check)
    safety_findings(data, check)
    assert check['error_count'] == sum(f['severity'] == 'error' for f in check['findings'])
    assert check['valid'] is (not found) and score['publishable'] is (not found)
    assert score['blocking_count'] == check['error_count']
    if found:
        assert score['gate']['code'] in {f['code'] for f in found}
    else:
        assert score['gate'] is None
    numbers = [score['score'], score['raw'], *(part['value'] for part in score['components'].values() if part['value'] is not None)]
    assert all(math.isfinite(number) for number in numbers)
    assert 0 <= score['score'] <= score['raw'] <= 100
    assert set(score['components']) == set(COMPONENTS)
    assert all(0 <= part['value'] <= 1 for part in score['components'].values() if part['value'] is not None)
    # Every point lost is accounted for, and every line cites a rule the department has.
    assert sum(round(row['points'] * 10) for row in score['contributions']) == round((100 - score['score']) * 10)
    cited = [*finding_observations(check), *score['contributions'], *score['rule_weights']]
    assert {row['rule_id'] for row in cited if row.get('rule_id')} <= rules


def assert_stable(data, call):
    """Two calls give one answer, and neither changes the caller's snapshot."""
    before = copy.deepcopy(data)
    first = call()
    assert data == before and list(data) == list(before)
    assert repr(call()) == repr(first)
    assert data == before and list(data) == list(before)
    return first


def assert_solver_keeps_safety(data, check, result):
    assert result['solver_status'] in SOLVER_STATUSES and result['status'] not in REFUSED, (
        result['status'], result.get('message'), result.get('issues', [])[:3])
    if result['status'] not in CANDIDATES:
        assert not result['additions'] and not result['removals'], result['status']
        return
    after = apply(data, result)
    final = checked(after)
    earlier, later = safety_findings(data, check), safety_findings(after, final)
    assert later.keys() <= earlier.keys(), [f for key, f in later.items() if key not in earlier]
    assert safety_findings(after, result['validation']).keys() == later.keys()
    locked = {shift['id'] for shift in data['shifts'] if shift['locked']}
    assert not locked & {row['shift_id'] for row in [*result['additions'], *result['removals']]}
    assert {finding_key(f) for f in errors(result['validation'])} == {finding_key(f) for f in errors(final)}
    assert (result['status'] == 'candidate_feasible') is final['valid']
    if result['score_completed']:
        # The reported score is the saved rota's. The objective also counts what the run changed in the draft.
        assert result['score'] == saved_rota_score(after, final, data['generation_options'])['score']
        drafted = {(shift['id'], p['person_id']): flags(p) for shift in data['shifts']
                   if shift['id'] in data['focus_ids'] for p in shift['participants']}
        components = schedule_score(after, final, data['generation_options'], drafted)['components']
        assert result['objective_components'] == components
        for name, value in result['compiled_component_values'].items():
            assert value == pytest.approx(components[name]['value'], abs=1e-4), name


@pytest.mark.parametrize('size, seed', matrix(seed_count()))
def test_check_and_score_repeat_agree_and_leave_the_snapshot_alone(size, seed):
    data, planted = synthetic_department(size, seed)
    check = assert_stable(data, lambda: checked(data))
    score = assert_stable(data, lambda: scored(data, check))
    assert planted <= {f['code'] for f in errors(check)}
    assert_check_and_score_agree(data, check, score)


@pytest.mark.parametrize('size, seed', solves(seed_count()))
def test_solver_leaves_the_snapshot_alone_and_adds_no_safety_breach(size, seed):
    data, _ = synthetic_department(size, seed)
    before = copy.deepcopy(data)
    result = solved(data)
    assert data == before and list(data) == list(before)
    assert_solver_keeps_safety(data, checked(data), result)
    if seed < DEFAULT_SEEDS:  # A seed may turn out impossible, but the quick set must really schedule.
        assert result['status'] in CANDIDATES and result['additions'] and result['removals']


@pytest.mark.cpu_budget  # Half a minute of database and API work: nightly, and in a deeper local run.
def test_a_department_from_the_product_keeps_the_same_guarantees(h):
    """The golden department generator through the public API: catalogue rule lines, series and the full snapshot."""
    department = seed_synthetic(h, 's', 'trainee-heavy')
    data = department.snapshot()
    data['generation_options'] = {**department.receipt['generation_options'], **OPTIONS}
    check = assert_stable(data, lambda: checked(data))
    assert_check_and_score_agree(data, check, assert_stable(data, lambda: scored(data, check)))
    before = copy.deepcopy(data)
    result = solved(data)
    assert data == before
    assert_solver_keeps_safety(data, check, result)


def test_the_guards_notice_a_late_change_and_a_weakened_safety_rule():
    data, planted = synthetic_department('s', 3)
    check = checked(data)
    assert planted <= {f['code'] for f in safety_findings(data, check).values()}
    for finding in check['findings']:
        if finding['code'] == 'RESTRICTION':
            finding['severity'] = 'warning'
    with pytest.raises(AssertionError, match='RESTRICTION'):
        safety_findings(data, check)
    calls = []

    def changes_the_second_time():
        calls.append(1)
        data['shifts'][0]['locked'] = len(calls) == 2
    data['shifts'][0]['locked'] = False
    with pytest.raises(AssertionError):
        assert_stable(data, changes_the_second_time)
    assert len(calls) == 2


def test_the_command_writes_digests_and_names_what_changed(tmp_path, capsys, monkeypatch):
    stored, quick = tmp_path / 'base.json', ['--seeds', '1', '--sizes', 's']
    assert main([*quick, '--out', str(stored)]) == 0
    assert main([*quick, '--against', str(stored)]) == 0  # Everything worked out again, the solver included.
    assert capsys.readouterr().out == '1 departments, 0 differences\n' * 2

    base = json.loads(stored.read_text(encoding='utf-8'))
    name, = base
    assert base[name]['solver']['validation']['codes']
    for part, change in {'findings': {'errors': -1}, 'score': {'raw': -1}, 'solver': {'validation': None}}.items():
        head = {name: {**base[name], part: {**base[name][part], **change}}}
        monkeypatch.setattr(sys.modules[__name__], 'digests', lambda *_, head=head: head)
        assert main([*quick, '--against', str(stored)]) == 1
        assert capsys.readouterr().out == f'{name}: {part} differs\n1 departments, 1 differences\n'
    assert differences(base, {}) == [(name, part) for part in ('findings', 'score', 'solver')]


def main(arguments=None):
    parser = argparse.ArgumentParser(description='Digests of the check, the score and the solver on synthetic departments')
    parser.add_argument('--seeds', type=int, default=seed_count())
    parser.add_argument('--sizes', default=''.join(SIZES), help='any of s, m and l, for example sm')
    parser.add_argument('--out', type=Path, help='write the digests here')
    parser.add_argument('--against', type=Path, help='compare with digests written by --out')
    options = parser.parse_args(arguments)
    if options.seeds < 1 or not options.sizes or set(options.sizes) - set(SIZES):
        parser.error('Give at least one seed and sizes from s, m and l')
    found = digests(options.seeds, tuple(options.sizes))
    if options.out:
        options.out.write_text(json.dumps(found, indent=1, sort_keys=True) + '\n', encoding='utf-8')
    changed = differences(json.loads(options.against.read_text(encoding='utf-8')), found) if options.against else []
    for name, part in changed:
        print(f'{name}: {part} differs')
    print(f'{len(found)} departments, {len(changed)} differences')
    return int(bool(changed))


if __name__ == '__main__':
    pin_clock(CLOCK)
    sys.exit(main())
