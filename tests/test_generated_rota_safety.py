"""Generated rotas try to break the scheduling safety guarantees. Pure in-memory; see tests/rota_strategies.py for profiles.

`breaches` below is a second reading of the rules, written from their contract with the standard library only. It shares
no code with the validator or the solver, so each can be checked against it.
"""
import copy
from datetime import date, timedelta
from itertools import combinations
import json
from zoneinfo import ZoneInfo

from hypothesis import assume, event, given
from hypothesis import strategies as st
import pytest
from pydantic import ValidationError

from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS, PolicyDefinition
from packages.domain import validation
from packages.domain.conditions import active_rules
from packages.domain.cp_sat import generate
from packages.domain.finding_causes import DIAGNOSTIC_VERSION
from packages.domain.generation import generate as generate_bounded
from packages.domain.input_manifest import manifest
from packages.domain.rota_summary import fix_list_context
from packages.domain.score import schedule_score
from packages.domain.validation import evaluate
from packages.domain.validation_scope import bounded_assignment_scope
from tests.rota_strategies import (CLINIC, TYPES, ZONE_DAYS, border_pairs, cases, duty_times, instant, participant, people_of,
                                   places_of, narrowing, own_shifts, policy, profile, snapshot, uid, ROTA,
                                   ROTA_DAYS)

pytestmark = [pytest.mark.unit, pytest.mark.invariant(guards=(
    'tests/rota_strategies.py', 'tests/conftest.py', 'requirements/', 'pyproject.toml', 'packages/domain/', 'packages/contracts/'))]

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
RULE_CODES = {'min_rest': 'MIN_REST', 'forbidden_transition': 'FORBIDDEN_TRANSITION', 'restriction': 'RESTRICTION',
              'max_consecutive_duty_days': 'CONSECUTIVE_DUTY_DAYS', 'rest_after_duty_run': 'REST_AFTER_DUTY_RUN',
              'max_hours': 'MAX_HOURS'}
PERSONAL_CODES = {*RULE_CODES.values(), 'TIME_OVERLAP', 'UNAVAILABLE'}


def ends_run(days, last, length):
    return all(last - DAY * n in days for n in range(length))


def breaks_rule(case, rule, worked, limit):
    """Whether one person's duties, as (start, end, kind, in this rota) in UTC order, break a personal rule here.

    `limit` narrows the rule to one duty type and to some days. The duties it names are the ones that need the rest, the
    day off or the hours; a breach belongs to this rota when a duty of this rota is part of it."""
    zone, kind = ZoneInfo(case['zone']), rule['kind']
    opening = date.fromisoformat(case['first'])
    since, until = (None if limit.get(key) is None else opening + DAY * limit[key] for key in ('from', 'until'))
    lo, hi = (None if on is None else instant(on, '00:00', case['zone']) for on in (since, until))

    def of_type(name):
        return limit.get('type') in (None, name)

    def named(a, b, name):
        return of_type(name) and (lo is None or lo < b and a < hi)

    local = [(a.astimezone(zone).date(), a, b, name, here) for a, b, name, here in worked]
    if kind == 'min_rest':
        latest = None
        for duty in worked:
            if latest is not None and duty[0] - latest[1] < rule['hours'] * HOUR:
                if (duty[3] or latest[3]) and (named(*duty[:3]) or named(*latest[:3])):
                    return True
            latest = duty if latest is None or duty[1] >= latest[1] else latest
        return False
    if kind == 'forbidden_transition':
        return any(one[3] in rule['from_type_ids'] and two[3] in rule['to_type_ids'] and two[0] == one[0] + DAY
                   and (one[4] or two[4]) and (named(*one[1:4]) or named(*two[1:4]))
                   for one in local for two in local)
    if kind == 'restriction':
        # A restricted day is midnight to midnight there, however long the clocks make it.
        return any(here and of_type(name) and on.weekday() in rule['weekdays'] and (since is None or since <= on < until)
                   and instant(on, '00:00', case['zone']) < b and a < instant(on + DAY, '00:00', case['zone'])
                   for first, a, b, name, here in local for on in (first, first + DAY))
    if kind == 'max_hours':
        hours, asked = {}, set()
        for first, a, b, name, here in local:
            for monday in {on - DAY * on.weekday() for on in (first, first + DAY)}:
                start, end = instant(monday, '00:00', case['zone']), instant(monday + 7 * DAY, '00:00', case['zone'])
                if of_type(name) and a < end and start < b:
                    hours.setdefault(monday, []).append((max(a, start), min(b, end)))
                    if here and named(a, b, name):
                        asked.add(monday)
        return any(_covered(hours[monday]) > rule['hours'] * HOUR for monday in asked)
    selected = {}
    for first, a, b, name, here in local:
        if name in rule['assignment_type_ids'] and named(a, b, name):
            selected.setdefault(first, []).append((b, here))
    if kind == 'max_consecutive_duty_days':
        length = rule['maximum'] + 1
        return any(ends_run(selected, last, length) and any(here for n in range(length) for _, here in selected[last - DAY * n])
                   for last in selected)
    assert kind == 'rest_after_duty_run'
    # The clock starts when the run's last duty ends; a run that carries on tomorrow has not ended.
    closing, midnight = opening + DAY * ROTA_DAYS, instant(opening, '00:00', case['zone'])
    for last, duties in selected.items():
        if not ends_run(selected, last, rule['run_days']) or last + DAY in selected:
            continue
        end = max(b for b, _ in duties)
        run = [here for b, here in duties if b == end] + [
            here for n in range(1, rule['run_days']) for _, here in selected[last - DAY * n]]
        early = [(b, here) for a, b, _, here in worked if timedelta(0) <= a - end < rule['hours'] * HOUR]
        # Between two duties of other rotas it is reported here too while a duty of this rota could still prolong the run.
        if early and (any(run) or any(here for _, here in early)
                      or last < closing and (last + DAY >= opening or early[0][0] > midnight)):
            return True
    return False


def _covered(spans):
    total, reached = timedelta(0), None
    for a, b in sorted(span for span in spans if span[0] < span[1]):
        if reached is None or b > reached:
            total += b - (a if reached is None else max(a, reached))
            reached = b
    return total


def breaches(case, places):
    """Every (code, person) a set of (duty number, person number) places breaks; staffing breaches have no person."""
    times = [duty_times(case, duty) for duty in case['duties']]
    kinds = [kind for _, kind in case['duties']]
    first = date.fromisoformat(case['first'])
    found = set()
    for person in range(case['people']):
        name = f'p{person}'
        worked = sorted([(*times[duty], kinds[duty], True) for duty, who in places if who == person]
                        + [(*duty_times(case, duty), duty[1], False) for *duty, who in case.get('neighbours', ()) if who == person])
        if any(one[1] > two[0] and (one[3] or two[3]) for one, two in combinations(worked, 2)):
            found.add(('TIME_OVERLAP', name))
        for who, day in case['leave']:
            away = [instant(first + DAY * (day + n), '00:00', case['zone']) for n in (0, 1)]
            if who == person and any(here and a < away[1] and away[0] < b for a, b, _, here in worked):
                found.add(('UNAVAILABLE', name))
        found.update((RULE_CODES[rule['kind']], name) for n, (rule, who) in enumerate(case['rules'])
                     if rule['kind'] in RULE_CODES and who in (None, name) and breaks_rule(case, rule, worked, narrowing(case, n)))
    for duty, kind in enumerate(kinds):
        count = sum(d == duty for d, _ in places)
        minimum, maximum = case['cover'][kind]
        floors = [minimum, *(rule['minimum'] for rule, _ in case['rules'] if rule['kind'] == 'minimum_cover')]
        caps = [n for n in (maximum, *(rule['maximum'] for rule, _ in case['rules'] if rule['kind'] == 'maximum_participants'))
                if n is not None]
        if count < max(floors):
            found.add(('UNDERSTAFFED', None))
        if caps and count > min(caps):
            found.add(('OVERSTAFFED', None))
    return found


def errors(result):
    return [f for f in result['findings'] if f['severity'] == 'error']


def numbered(case, data):
    duties, people = [uid(f'd{n}') for n in range(len(case['duties']))], people_of(case)
    return {(duties.index(sid), people.index(pid)) for sid, pid in places_of(data)}


def applied(data, result):
    """The rota after a proposal, built from its receipt rather than the solver's own copy."""
    removed = {row['assignment_id'] for row in result['removals']}
    draft = copy.deepcopy(data)
    for shift in draft['shifts']:
        shift['participants'] = [p for p in shift['participants'] if p['id'] not in removed]
        shift['participants'] += [row['participant'] for row in result['additions'] if row['shift_id'] == shift['id']]
    return draft


# 1. What the solver returns is safe, and what it calls impossible is impossible.

@profile(150)
@given(cases(max_duties=3))
def test_solver_verdict_agrees_with_the_validator_and_every_possible_rota(case):
    """A feasibility check may move everyone here, so people already placed never change whether a rota is possible."""
    data = snapshot(case)
    result = generate(data, 5, deterministic=True, feasibility_only=True)
    slots = [(duty, person) for duty in range(len(case['duties'])) for person in range(case['people'])]
    possible = any(not breaches(case, chosen) for size in range(len(slots) + 1) for chosen in combinations(slots, size))
    event(result['solver_status'])
    assert result['solver_status'] == ('FEASIBLE' if possible else 'INFEASIBLE'), result.get('issues')
    assert result['status'] == ('candidate_feasible' if possible else 'requirements_conflict')
    assert not result.get('fixed_breaches')
    if possible:
        draft = applied(data, result)
        assert errors(evaluate(draft)) == []
        assert breaches(case, numbered(case, draft)) == set()


@profile(120)
@given(border_pairs() | cases(max_duties=2, max_people=2, max_rules=2, borders=True))
def test_solver_verdict_holds_beside_the_rotas_before_and_after(case):
    """The duties around the rota stay as they are: the solver keeps every limit that a duty here shares with them."""
    # Breaches that stand without any duty here are not this rota's to solve.
    assume(not any(person for _, person in breaches(case, set())))
    data = snapshot(case)
    result = generate(data, 5, deterministic=True, feasibility_only=True)
    slots = [(duty, person) for duty in range(len(case['duties'])) for person in range(case['people'])]
    possible = any(not breaches(case, chosen) for size in range(len(slots) + 1) for chosen in combinations(slots, size))
    event(result['solver_status'])
    assert result['solver_status'] == ('FEASIBLE' if possible else 'INFEASIBLE'), result.get('issues')
    if possible:
        draft = applied(data, result)
        assert errors(evaluate(draft)) == []
        assert breaches(case, numbered(case, draft)) == set()


@profile(80)
@given(border_pairs(placed=False) | cases(max_duties=2, max_people=2, max_rules=2, borders=True, placed=False))
def test_the_basic_scheduler_breaks_no_limit_beside_other_rotas(case):
    """It may leave places open. What it adds never breaks a personal limit, also not together with another rota."""
    before = {row for row in breaches(case, set()) if row[1]}
    result = generate_bounded(snapshot(case), 5, deterministic=True)
    event(f"{result['status']} {len(result['additions'])}")
    draft = applied(snapshot(case), result)
    assert {row for row in breaches(case, numbered(case, draft)) if row[1]} <= before


@profile(20)
@given(cases(max_duties=3, max_people=2))
def test_a_full_run_is_safe_or_names_only_the_breaches_it_was_given(case):
    """A full run keeps existing work, so it may return a rota with the breaches people already had, but says so."""
    data = snapshot(case)
    before = {(f['code'], f['person_id'], f['shift_id']) for f in errors(evaluate(data))}
    result = generate(data, 5, deterministic=True)
    event(f"{result['status']} {result['solver_status']}")
    assert result['solver_status'] in {'OPTIMAL', 'FEASIBLE', 'INFEASIBLE'}
    if result['solver_status'] == 'INFEASIBLE':
        assert result['additions'] == result['removals'] == []
        return
    after = errors(evaluate(applied(data, result)))
    assert {(f['code'], f['person_id'], f['shift_id']) for f in after} <= before
    assert result['validation']['valid'] is (not after)
    assert result['status'] == ('candidate_with_gaps' if after else 'candidate_feasible')
    if not before:
        assert not after


# 2. Nothing stored beside a safety rule makes it advisory.

SAFETY_RULES = {
    'restriction': {'weekdays': [0, 2, 5, 6]},
    'min_rest': {'hours': 13},
    'forbidden_transition': {'from_type_ids': [uid(t) for t in TYPES], 'to_type_ids': [uid('day'), uid('night')]},
    'supervision_limit': {'mode': 'capacity', 'maximum': 1},
    'max_consecutive_duty_days': {'assignment_type_ids': [uid(t) for t in TYPES], 'maximum': 1},
    'rest_after_duty_run': {'assignment_type_ids': [uid(t) for t in TYPES], 'run_days': 1, 'hours': 24},
    'minimum_cover': {'minimum': 3},
    'maximum_participants': {'maximum': 1},
    'team_lead_requirement': {'minimum': 1},
    'handover_overlap': {'service_id': CLINIC, 'from_type_id': uid('day'), 'from_start': '08:00',
                         'to_type_id': uid('late'), 'to_start': '14:00', 'minutes': 180},
}


@st.composite
def weakened(draw):
    """Safety rules carrying every stored flag that relaxes an ordinary rule, with the order they are stored in."""
    kinds = draw(st.lists(st.sampled_from(sorted(ALWAYS_MANDATORY_KINDS)), min_size=1, max_size=4, unique=True))
    return {
        'rules': [[kind, {'severity': draw(st.sampled_from(['advisory', 'mandatory'])),
                          'strength': draw(st.sampled_from(['low', 'medium', 'high', 'critical'])),
                          'exception_allowed': draw(st.booleans())}] for kind in kinds],
        'overridden': draw(st.booleans()), 'excepted': draw(st.booleans()), 'reason': draw(st.booleans()),
        'order': draw(st.permutations(range(len(kinds) + 1))),
    }


def test_every_safety_kind_has_a_generated_rule():
    assert set(SAFETY_RULES) == ALWAYS_MANDATORY_KINDS


@profile(60)
@given(cases(max_rules=0), weakened())
def test_no_stored_setting_override_or_order_makes_a_safety_rule_advisory(case, weak):
    if weak['reason']:
        # A reason may place someone during leave, and they then count as cover. That is about attendance, not the rule.
        case = {**case, 'leave': []}
    data = snapshot(case)
    strict, stored = [], []
    for kind, flags in weak['rules']:
        rule = {'kind': kind, **SAFETY_RULES[kind]}
        strict.append(policy(kind, rule))
        if flags['severity'] == 'advisory':
            with pytest.raises(ValidationError, match='Safety rules are always mandatory'):
                PolicyDefinition.model_validate({'rule': rule, 'severity': 'advisory'})
        # Older rows can still hold these flags, so they are stored past today's admission check.
        stored.append({**strict[-1], 'definition': {**strict[-1]['definition'], **flags}})
    other = policy('ordinary', {'kind': 'max_duties', 'maximum': 7}, severity='advisory')
    if weak['overridden']:
        other['definition']['overrides'] = [row['id'] for row in stored]
    if weak['excepted']:
        data['exceptions'] = [{'id': uid(f"exception-{row['id']}-{pid}"), 'policy_id': row['id'], 'policy_revision': 1,
                               'person_id': pid, 'starts_on': '2020-01-01', 'ends_on': None, 'status': 'approved',
                               'approved_by': uid('approver')} for row in stored for pid in people_of(case)]
    rows = [*stored, other]
    weaker = {**data, 'policies': [rows[n] for n in weak['order']]}
    if weak['reason']:
        weaker['shifts'] = copy.deepcopy(data['shifts'])
        for shift in weaker['shifts']:
            for person in shift['participants']:
                person['override_reason'] = 'Synthetic planner reason'

    effective = {}
    for row in active_rules(weaker['policies'], context=weaker):
        effective.setdefault(row['id'], []).append(row['definition'])
    for row in strict:
        kept = row['definition']
        assert [(d['severity'], d['rule'], d['scope']) for d in effective[row['id']]] == [
            ('mandatory', kept['rule'], kept['scope'])]

    def rule_errors(value):
        kept = {row['id'] for row in strict}
        return sorted((f['code'], f['shift_id'] or '', f['person_id'] or '', f['start'] or '', f['severity'])
                      for f in evaluate(value)['findings'] if f['rule_id'] in kept)
    assert rule_errors(weaker) == rule_errors({**data, 'exceptions': [], 'policies': strict})


# 3. A check that reuses earlier work equals a check from scratch, however the rota got there.

ADVISORY = (
    policy('fair', {'kind': 'balance_goal', 'metric': 'duties', 'aim': 'equal_share', 'period': 'rota'}, severity='advisory'),
    policy('runs', {'kind': 'run_length', 'minimum': 2}, severity='advisory'),
    policy('pooled', {'kind': 'minimum_cover', 'minimum': 2, 'aggregation': 'service_group'}, {'service_ids': [CLINIC]}),
)


@st.composite
def edits(draw):
    """A few edits; each names a duty and a person by position, taken modulo what the rota then holds."""
    where = st.integers(0, 5)
    assign = st.tuples(st.sampled_from(['place', 'remove', 'overtime', 'clear']), where, where)
    session = st.tuples(st.sampled_from(['move', 'cancel', 'reopen', 'delete', 'create']), where, st.integers(0, 3))
    return [list(e) for e in draw(st.lists(assign | session, min_size=1, max_size=6))]


ASSIGNMENT_EDITS = {'place', 'remove', 'overtime', 'clear'}


def edit(case, data, change, serial):
    """A copy of the rota with one edit; untouched duties stay the same objects, as they do between trials."""
    action, duty, other = change
    shifts, around = own_shifts(data), [row for row in data['shifts'] if row['workspace_id'] != ROTA]
    if action == 'create':
        kind = sorted(case['cover'])[duty % len(case['cover'])]
        start, end = (t.isoformat() for t in duty_times(case, (other, kind)))
        [template] = snapshot({**case, 'duties': [[other, kind]], 'placed': [], 'neighbours': []})['shifts']
        shifts.append({**template, 'id': uid(f'new-{serial}'), 'start': start, 'end': end})
    elif shifts:
        index = duty % len(shifts)
        row = shifts[index] = copy.deepcopy(shifts[index])
        pid = people_of(case)[other % case['people']]
        row['revision'] += 1
        held = [p for p in row['participants'] if p['person_id'] == pid]
        if action == 'place' and not held:
            row['participants'].append(participant(row['id'], pid, row['start'], row['end']))
        elif action == 'remove':
            row['participants'] = [p for p in row['participants'] if p['person_id'] != pid]
        elif action == 'overtime':
            for p in held:
                p['overtime'] = not p['overtime']
        elif action == 'clear':
            row['participants'] = []
        elif action == 'move':
            kind = next(t for t in case['cover'] if uid(t) == row['assignment_type_id'])
            row['start'], row['end'] = (t.isoformat() for t in duty_times(case, (other, kind)))
            for p in row['participants']:
                p.update(start=row['start'], end=row['end'])
        elif action in {'cancel', 'reopen'}:
            row['cancelled'] = action == 'cancel'
        elif action == 'delete':
            shifts.pop(index)
    return stamped({**data, 'shifts': shifts + around, 'focus_ids': [s['id'] for s in shifts]})


def stamped(data):
    """The currency evidence a stored check is compared with."""
    data = {**data, 'place_capacity': validation.place_capacity_inputs(data, data['shifts'])}
    data['input_manifest'] = manifest(data)
    return {**data, 'fingerprint': data['input_manifest']['token']}


def stored_check(data, result):
    """A saved check as the next edit reads it back, through the database's JSON boundary."""
    return json.loads(json.dumps({**result, 'input_manifest': data['input_manifest'],
                                  'diagnostic_version': DIAGNOSTIC_VERSION, 'evaluated_at': '2026-10-01T00:00:00+00:00',
                                  'fix_list_context': fix_list_context(data)}, default=str))


def public(check):
    return {key: value for key, value in check.items() if key not in validation.INTERNAL_CHECK_KEYS}


def without_leave_list(check):
    """A leave finding also lists the person's other duties during that leave. Two reuse paths (the rule-map scope and
    the session cache) leave that list as it was before the edit: a known fault, described in the pull request that
    added this file. Everything else, including the finding itself, must match."""
    return {**check, 'findings': [
        {**{k: v for k, v in f.items() if k != 'leave_shift_ids'},
         'detail': f['detail'] and {k: v for k, v in f['detail'].items() if k != 'leave_shift_ids'}}
        for f in check['findings']]}


@profile(60)
@given(cases(busy=True, max_people=2, max_duties=5) | cases(busy=True, borders=True, max_people=2, max_duties=4), st.sets(st.sampled_from(range(len(ADVISORY)))).map(sorted), edits())
def test_reused_checks_equal_a_fresh_check_after_every_edit(case, extra, changes):
    data = snapshot(case)
    data['policies'] += [ADVISORY[n] for n in extra]
    data = stamped(data)
    previous = stored_check(data, evaluate(data, session_parts=True))
    sessions, trials = {}, {}
    evaluate(data, session_cache=sessions)
    evaluate(data, trial_cache=trials)
    for serial, change in enumerate(changes):
        before, data = data, edit(case, data, change, serial)
        fresh = evaluate(data, session_parts=True)

        scope = validation.incremental_edit_scope(data, {**before, 'shifts': own_shifts(before)}, previous,
                                                  fix_list_context(data)['sources'])
        event(f"{change[0]}: {'reused' if scope else 'full check'}")
        # Structural edits may change which rules and types matter; the product then checks in full.
        assert scope is not None or change[0] not in ASSIGNMENT_EDITS
        reused = evaluate({**data, '_partial': scope}, session_parts=True) if scope else fresh
        assert public(reused) == public(fresh)
        assert schedule_score(data, reused) == schedule_score(data, fresh)

        if change[0] in ASSIGNMENT_EDITS:
            old = {row['id']: row for row in before['shifts']}
            changed = [row for row in data['shifts'] if row['participants'] != old[row['id']]['participants']]
            bounded = bounded_assignment_scope(data, [old[row['id']] for row in changed], changed)
            assert bounded is not None
            by_map = evaluate({**data, '_partial': {**bounded, 'complete': True, 'previous': previous}}, session_parts=True)
            assert without_leave_list(public(by_map)) == without_leave_list(public(fresh))
            whole = evaluate(data)
            assert without_leave_list(evaluate(data, session_cache=sessions)) == without_leave_list(whole)
            assert evaluate(data, trial_cache=trials) == whole
        else:
            sessions, trials = {}, {}  # both belong to assignment trials on one otherwise unchanged rota
        # The next edit starts from the reused check, so an error cannot hide behind a fresh start.
        previous = stored_check(data, reused)


# 4. Readers leave their input alone and ignore the order rows happen to arrive in. (Undo: test_generated_undo.py.)

def unordered(result):
    """Findings and coverage as sets of facts. A cover gap shared by several blocked people is filed under the first of
    them, so findings are read one observation at a time."""
    def text(value):
        if (value.get('detail') or {}).get('derived_findings'):
            value = {**value, 'detail': {k: v for k, v in value['detail'].items() if k != 'derived_findings'}}
        return json.dumps(value, sort_keys=True, default=str)
    return {**{key: value for key, value in public(result).items() if key not in {'findings', 'coverage'}},
            'findings': sorted(map(text, validation.finding_observations(result))), 'coverage': sorted(map(text, result['coverage']))}


@profile(60)
@given(cases(busy=True, max_people=2) | cases(busy=True, borders=True, max_people=2), st.randoms(use_true_random=False))
def test_checks_do_not_depend_on_row_order(case, random):
    data = snapshot(case)
    shuffled = copy.deepcopy(data)
    for key in ('memberships', 'eligibilities', 'availability', 'policies', 'shifts', 'focus_ids'):
        random.shuffle(shuffled[key])
    for shift in shuffled['shifts']:
        random.shuffle(shift['participants'])
    for key in ('people', 'types'):
        shuffled[key] = dict(random.sample(sorted(shuffled[key].items()), len(shuffled[key])))
    assert unordered(evaluate(shuffled)) == unordered(evaluate(data))


@profile(25)
@given(cases(max_duties=3, max_people=2) | cases(max_duties=3, max_people=2, borders=True))
def test_evaluators_and_solver_never_change_their_input(case):
    data = stamped(snapshot(case))
    data['policies'] = [*data['policies'], *ADVISORY]
    original = copy.deepcopy(data)
    result = evaluate(data, session_parts=True)
    assert data == original, 'evaluate'
    held = copy.deepcopy(result)
    schedule_score(data, result)
    assert (data, result) == (original, held), 'schedule_score'
    active_rules(data['policies'], context=data)
    assert data == original, 'active_rules'
    bounded_assignment_scope(data, data['shifts'][:1], data['shifts'][:1])
    assert data == original, 'bounded_assignment_scope'
    generate(data, 5, deterministic=True, feasibility_only=True)
    assert data == original, 'generate'


# 5. Hours, rest and calendar days across nights, clock changes, and month and year ends.

@profile(200)
@given(cases(busy=True, max_people=2, max_duties=6) | cases())
def test_validator_agrees_with_an_independent_reading_of_every_rule(case):
    result = evaluate(snapshot(case), explain_findings=False)
    names = {pid: f'p{n}' for n, pid in enumerate(people_of(case))}
    expected = breaches(case, {tuple(place) for place in case['placed']})
    personal = {(f['code'], names[f['person_id']]) for f in errors(result) if f['code'] in PERSONAL_CODES}
    assert personal == {row for row in expected if row[1]}
    assert result['valid'] is (not expected)


@profile(250)
@given(border_pairs() | cases(busy=True, borders=True, max_people=2, max_duties=5, max_rules=2)
       | cases(borders=True, max_people=2, max_rules=2))
def test_limits_hold_between_this_rota_and_the_ones_around_it(case):
    """Duties of the rotas before and after, rules in force on some days, and rules that name one duty type."""
    result = evaluate(snapshot(case), explain_findings=False)
    names = {pid: f'p{n}' for n, pid in enumerate(people_of(case))}
    expected = {row for row in breaches(case, {tuple(place) for place in case['placed']}) if row[1]}
    found = [f for f in errors(result) if f['code'] in PERSONAL_CODES]
    for code, _ in expected:
        event(code)
    assert {(f['code'], names[f['person_id']]) for f in found} == expected
    own = {uid(f'd{n}') for n in range(len(case['duties']))}
    # A breach stands on a duty of this rota; only rest after a run can stand between two other rotas' duties.
    assert all(f['shift_id'] in own or f['code'] == 'REST_AFTER_DUTY_RUN' and f['shift_id'] is None for f in found)


@profile(40)
@given(st.sampled_from(ZONE_DAYS), st.integers(0, 2), st.sampled_from(['day', 'late']), st.integers(1, 2),
       st.sampled_from([-1, 0, 1]))
def test_rest_is_elapsed_time_to_the_minute(place, on, kind, gap_days, minutes):
    """The longest rest a rota allows is exactly the elapsed gap: one minute more is a breach, on any calendar day."""
    zone, first = place
    case = {'zone': zone, 'first': first, 'people': 1, 'duties': [[on, kind], [on + gap_days, 'day']],
            'cover': {'day': [1, 1], kind: [1, 1]}, 'rules': [], 'leave': [], 'placed': [[0, 0], [1, 0]]}
    elapsed = duty_times(case, case['duties'][1])[0] - duty_times(case, case['duties'][0])[1]
    data = snapshot(case)
    data['policies'] = [policy('rest', {'kind': 'min_rest', 'hours': elapsed / HOUR + minutes / 60})]
    found = [f for f in errors(evaluate(data)) if f['code'] == 'MIN_REST']
    assert bool(found) is (minutes > 0)
    if found:
        assert found[0]['detail']['actual_hours'] == elapsed / HOUR
