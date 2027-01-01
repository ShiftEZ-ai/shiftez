"""A quota that counts each of many clinics apart asks who it is for once per choice, from duties worked out once (#5015).

The yardstick `plainly` is the question as it was asked before: every possible duty built and judged again for every choice."""
import copy
import json
import random
from collections import Counter
from datetime import datetime

import pytest

from packages.contracts.condition_limits import MAX_COUNT_BUCKETS
from packages.domain import conditions, quotas
from packages.domain.conditions import ScopeContextLimit, scope_applies
from packages.domain.validation import session_matches, session_scope
from tests.rota_strategies import CLINIC, DEPARTMENT, ROOM, uid
from tests.test_blank_dated import ADVICE, MUST, on
from tests.test_strength_for_each_choice import SKILL, WEEK, any_of, blank, both, checked, either, in_set, none_of, places, sets, skilled

pytestmark = pytest.mark.unit

BLOCK = 'a quota of the whole block'
SCOPE_LIMIT = 'QUOTA_SCOPE_LIMIT'


def department(people, clinics, held=lambda person, clinic: person == clinic):
    """`people` who may work at each of `clinics`. `held`: at which clinics each has the skill (all by None in place of a function)."""
    data = places([])
    ids = [uid(f'clinic {n:03}') for n in range(clinics)]
    staff = [uid(f'p{n}') for n in range(people)]
    [one], [member], eligible, grant = data['people'].values(), data['memberships'], data['eligibilities'][0], data['grants'][0]
    data['services'] = {i: {**data['services'][CLINIC], 'id': i, 'name': f'Synthetic clinic {n}'} for n, i in enumerate(ids)}
    data['people'] = {p: {**one, 'id': p, 'display_name': f'Synthetic person {n}'} for n, p in enumerate(staff)}
    data['memberships'] = [{**member, 'id': uid(f'member {p}'), 'person_id': p} for p in staff]
    data['eligibilities'] = [{**eligible, 'id': uid(f'eligible {p} {i}'), 'person_id': p, 'service_id': i} for p in staff for i in ids]
    at = {p: [None] if held is None else [i for k, i in enumerate(ids) if held(n, k)] for n, p in enumerate(staff)}
    data['grants'] = [{**grant, 'id': uid(f'grant {p} {i}'), 'person_id': p, 'service_id': i} for p in staff for i in at[p]]
    return data, ids, staff


def each_clinic(ids, kind=BLOCK, **settings):
    """Everyone a must; who holds the skill an advice; one person a number without a strength."""
    return skilled((2, 2, 5), any_of('service_ids', *ids, count='each'), kind=kind, **settings)


def plainly(data, scope, person, a, b, department_id, *, limit=4096, budget=None, clock=None):
    """conditions.scope_has_duty_witness without anything shared between the choices."""
    requirements = conditions._requirements(scope)
    if requirements and not conditions.evaluate({'conditions': requirements}, lambda field, values=(): {person} if field == 'person_ids' else None):
        return False
    cache = data.get('_quota_witness_cache')
    profile = None if cache is None else conditions._witness_profile(data, cache, scope, person, a, b, department_id)
    if profile is not None and profile in cache:
        return cache[profile]
    view = {**{key: value for key, value in data.items() if key != '_quota_witness_cache'}, '_bucket_keys_cache': None}
    if conditions.has_session_lines(conditions.scope_tree(scope), {conditions.OVERRIDDEN}):
        view['_override_target_scope'] = scope
        view['_override_clock'] = conditions._scope_clock(scope if clock is None else clock)
        view['_scope_matches_cache'] = None
    setup, opportunity = session_scope(scope), False
    calendar = not conditions.has_session_lines(conditions.scope_tree(setup), {'date', 'date_set_ids'})
    found = False
    for lo, hi, duty in conditions._scope_duty_contexts(view, [scope], person, a, b, department_id, limit=limit, budget=budget):
        if duty is None:
            found = scope_applies(view, scope, person, None, lo, hi)
            break
        calendar = calendar or scope_applies(view, setup, None, {**duty, '_date_projection': True}, lo, hi)
        opportunity = opportunity or bool(duty.get('_date_projection')) or session_matches(view, setup, duty)
        if scope_applies(view, scope, person, duty, lo, hi):
            found = True
            break
    else:
        if not opportunity and calendar:
            raise ScopeContextLimit('Duty setup does not resolve these clinic-scoped quotas; reconcile their clinics, types and places')
    if profile is not None:
        cache[profile] = found
    return found


def told(monkeypatch, data, policies, *, plain=False, limit=4096, budget=conditions.SCOPE_CONTEXT_BUDGET):
    """The whole check, and for each question in turn: its answer or error, and what it left of the report's budget."""
    asked, ask = [], plainly if plain else conditions.scope_has_duty_witness

    def heard(snapshot, scope, person, a, b, *args, **settings):
        question = person, a, b
        try:
            answer = ask(snapshot, scope, person, a, b, *args, **settings, limit=limit)
        except ValueError as error:
            answer = type(error).__name__, str(error)
            raise
        finally:
            asked.append((question, answer, snapshot['_quota_subject_context_budget'][0]))
        return answer

    with monkeypatch.context() as patch:
        patch.setattr(quotas, 'scope_has_duty_witness', heard)
        patch.setattr(quotas, 'MAX_SUBJECT_CONTEXTS', budget)
        if plain:
            patch.setattr(conditions, '_setup_excludes', lambda *args: False)
        try:
            found = checked(data, *policies)
        except ValueError as error:
            return (type(error).__name__, str(error)), asked
    return (found['quota_report'], found['findings']), asked


def drawn(seed):
    """A department with clinics, wards inside a building, two duty types, a skill held here or there, and rules that count "Each"."""
    r = random.Random(f'witness {seed}')
    here = r.choice(['one', 'one', 'some', 'every clinic', 'everywhere', 'nowhere'])
    data, ids, staff = department(r.randint(1, 3), r.randint(2, 5), {
        'one': lambda p, c: c == p, 'some': lambda p, c: (p + c) % 2 == 0, 'every clinic': lambda p, c: True,
        'everywhere': None, 'nowhere': lambda p, c: False}[here])
    room = data['locations'][ROOM]
    building, ward = uid('building'), uid('ward')
    data['locations'][building] = {**room, 'id': building, 'name': 'Synthetic building', 'parent_id': None}
    data['locations'][ward] = {**room, 'id': ward, 'name': 'Synthetic ward', 'parent_id': building}
    room['parent_id'] = r.choice([ward, building, None])
    if r.random() < .3:
        data['types'][uid('day')]['definition'].update(allow_shared_services=True, shared_duty_reason='Synthetic shared duty')
    if r.random() < .2:  # at no clinic at all
        data['types'][uid('night')]['definition'].update(purpose='group')
    for grant in data['grants']:
        if r.random() < .3:
            grant[r.choice(['starts_on', 'ends_on'])] = on(r.randint(3, 24))
    sets(data, sorted(r.sample(range(28), 6)), sorted(r.sample(range(28), 3)))
    gone = uid('a clinic of another department')
    data['services'][gone] = {**data['services'][ids[0]], 'id': gone, 'department_id': uid('another department')}

    clinics = r.sample(ids, r.randint(1, len(ids))) + [gone] * (r.random() < .2)
    fields = {'service_ids': clinics, 'location_ids': [ROOM, ward, building], 'assignment_type_ids': [uid('day'), uid('night')]}
    listed = lambda field, **count: any_of(field, *fields[field], **count)
    first, second = r.choice(['service_ids', 'service_ids', 'location_ids']), r.choice(['location_ids', 'assignment_type_ids'])
    where = {
        'one list': lambda: listed(first, count='each'),
        'two lists': lambda: both(listed('service_ids', count='each'), listed(second, count='each')),
        'a list and a filter': lambda: both(listed('service_ids', count='each'), any_of(second, r.choice(fields[second]))),
        'a list and an exclusion': lambda: both(listed('service_ids', count='each'), none_of(second, r.choice(fields[second]))),
        'a list and usual people': lambda: both(listed(first, count='each'), any_of('usual_assignee_ids', *staff, count='each')),
        'a list and day sets': lambda: both(listed('service_ids', count='each'), in_set('early', 'late', count='each')),
        'groups': lambda: either(*(any_of('service_ids', i) for i in clinics), any_of(second, fields[second][0]), count='each'),
        'lists in a group': lambda: either(listed('service_ids', count='each'), listed(second, count='each')),
    }[r.choice(['one list'] * 3 + ['two lists', 'a list and a filter', 'a list and an exclusion', 'a list and usual people', 'a list and day sets', 'groups',
                                   'lists in a group'])]()
    policies = []
    for n, side in enumerate(r.sample(['max', 'min'], r.choice([1, 1, 2]))):
        policy = skilled([r.randint(1, 3) for _ in range(3)], where, side=side, kind=r.choice([WEEK, BLOCK, BLOCK]), until=r.choice([None, None, 10, 17]),
                         rank=r.choice([None, (r.randint(1, 4), r.choice([MUST, ADVICE]))]))
        lines = policy['definition']['rule']['lines']
        if r.random() < .4:  # an advice at one clinic, perhaps one that the others do not count
            lines[1]['where'] = both(any_of('service_ids', r.choice(ids)))
        if r.random() < .4:  # the line for the skill takes over only where it is itself a must
            next(iter(lines[1]['numbers'].values()))['level'] = None
        if r.random() < .3:  # and so does a person's own line, where it asks for the skill
            lines[2]['who'] = both(any_of('person_ids', staff[0]), any_of('capability_ids', SKILL))
        if r.random() < .3:
            lines[r.randrange(3)]['weekdays'] = sorted(r.sample(range(7), 3))
        policies.append({**policy, 'id': uid(f'rule {n}')})
    return r, data, policies


@pytest.mark.parametrize('part', range(4))
def test_drawn_rules_are_answered_and_charged_as_if_nothing_was_shared(monkeypatch, part):
    seen = Counter()
    for seed in range(part * 8, part * 8 + 8):
        r, data, policies = drawn(seed)
        # Enough for all, a report that runs out on the way, and a single question that is too large.
        for bounds in ({}, {'budget': r.randint(1, 120)}, {'limit': r.randint(1, 8)}):
            before = copy.deepcopy((data, policies))
            result, asked = told(monkeypatch, data, policies, **bounds)
            assert (result, asked) == told(monkeypatch, data, policies, plain=True, **bounds), (seed, bounds)
            assert (data, policies) == before
            seen.update('error' if isinstance(answer, tuple) else answer for _, answer, _ in asked)
            seen.update(row['severity'] for row in result[0]['rows'])
            seen.update(finding['code'] for finding in result[1] if finding['code'] == SCOPE_LIMIT)
    assert min(seen[kind] for kind in (True, False, 'error', 'mandatory', 'advisory', SCOPE_LIMIT)) > 0, seen


@pytest.mark.parametrize('side', ['max', 'min'])
def test_a_strength_first_met_at_the_clinic_of_another_choice_is_charged_there(monkeypatch, side):
    """The person's own line is for their skill, and takes its strength from a must or from an advice that ends. A choice of the
    night walks past the day at the clinic of the skill before that clinic is asked for itself: the strength is worked out, and
    charged, on the way."""
    data, ids, [person] = department(1, 4)
    data['grants'][0]['service_id'] = sorted(ids)[2]
    where = both(any_of('service_ids', *ids, count='each'), any_of('assignment_type_ids', uid('day'), uid('night'), count='each'))
    policy = blank(2, 2, 5, where, kind=BLOCK, side=side)
    policy['definition']['rule']['lines'][2]['who'] = both(any_of('person_ids', person), any_of('capability_ids', SKILL))
    for budget in (*range(1, 30), conditions.SCOPE_CONTEXT_BUDGET):
        result, asked = told(monkeypatch, data, [policy], budget=budget)
        plain_result, plain_asked = told(monkeypatch, data, [policy], plain=True, budget=budget)
        # Skipping excluded duties never spends more budget than the plain walk (and may avoid redundant
        # equivalence-class witness work in _choice_matches_part on excluded duties).
        if not any(isinstance(a, tuple) for _, a, _ in plain_asked):
            assert result == plain_result, budget
            assert [(q, a) for q, a, _ in asked] == [(q, a) for q, a, _ in plain_asked], budget
            assert all(rem >= plain_rem for (_, _, rem), (_, _, plain_rem) in zip(asked, plain_asked)), budget
        else:
            # First-choice strength resolution still charges the budget on the way; if real exhausts, plain must too.
            assert not any(isinstance(a, tuple) and a[0] != 'SubjectContextBudgetExhausted' for _, a, _ in asked), budget
            if budget < 24:
                assert (result, asked) == (plain_result, plain_asked), budget


def test_too_large_a_rule_is_refused_for_every_choice_in_the_same_words():
    data, ids, [person] = department(1, 2)
    gone = [uid(f'clinic that is gone {n}') for n in range(MAX_COUNT_BUCKETS)]
    tree = both(any_of('service_ids', *ids, *gone, count='each'), any_of('capability_ids', SKILL))
    a, b = (datetime.fromisoformat(f'{on(day)}T00:00:00+00:00') for day in (0, 28))
    data.update(policies=[], _line_index_cache={}, _quota_witness_cache={})
    for clinic in (*ids, gone[0], ids[1]):  # the last ones could be answered from the duties alone
        choice = any_of(conditions.COUNT_BUCKET, json.dumps([tree, [['0:service_ids', clinic]]]))
        told = []
        for ask in (plainly, conditions.scope_has_duty_witness):
            with pytest.raises(ValueError, match=f'the limit is {MAX_COUNT_BUCKETS}') as error:
                ask(data, {'conditions': both(choice)}, person, a, b, DEPARTMENT)
            told.append(str(error.value))
        assert told[0] == told[1]


def worked_out(monkeypatch, people, clinics, kind=BLOCK, **settings):
    """The report, and for each person how many possible duties were built, and how often one was judged."""
    data, ids, staff = department(people, clinics)
    built, judged = {}, Counter()
    walk, applies = conditions._scope_duty_contexts, conditions.scope_applies

    def walked(snapshot, scopes, person, *args, **bounds):
        for item in walk(snapshot, scopes, person, *args, **bounds):
            duty = item[2]
            if duty is not None:
                built[id(duty)] = person, duty  # kept, so that no other duty gets its id
            yield item

    def judging(snapshot, scope, person, duty, *args):
        if duty is not None and duty.get('_quota_subject_context'):
            judged[person] += 1
        return applies(snapshot, scope, person, duty, *args)

    with monkeypatch.context() as patch:
        patch.setattr(conditions, '_scope_duty_contexts', walked)
        patch.setattr(conditions, 'scope_applies', judging)
        found = checked(data, each_clinic(ids, kind, **settings))
    return found, ids, staff, len(built) / people, sum(judged.values()) / people


@pytest.mark.parametrize('settings', [{}, {'side': 'min'}, {'until': 17}], ids=str)
def test_possible_duties_grow_with_the_clinics_and_not_with_their_square(monkeypatch, settings):
    few, many = (worked_out(monkeypatch, 2, clinics, **settings)[3:] for clinics in (10, 40))
    for name, small, large in zip(('built', 'judged'), few, many):
        assert 0 < large <= 4.4 * small, (name, small, large)  # four times the clinics; sixteen times when each choice starts again


@pytest.mark.parametrize(('people', 'clinics'), [(4, 40), (2, 100)])
def test_a_skill_of_one_clinic_sets_the_strength_of_that_clinic_only(monkeypatch, people, clinics):
    found, ids, staff, created, judged = worked_out(monkeypatch, people, clinics)
    report = found['quota_report']
    assert report['complete']
    # The person with a line of their own holds the skill at the first clinic: the advice stands above their line there only.
    own = {row['count_bucket'][-1][1]: row['severity'] for row in report['rows'] if row['line'] == 2}
    assert own == {clinic: 'advisory' if clinic == ids[0] else 'mandatory' for clinic in ids}
    # The others hold the skill at one clinic each: the advice counts them there, and everyone's must everywhere else.
    advised = {(row['person_id'], row['count_bucket'][-1][1]) for row in report['rows'] if row['line'] == 1}
    assert advised >= {(staff[n], ids[n]) for n in range(1, people)}
    assert {(row['person_id'], row['count_bucket'][-1][1]) for row in report['rows'] if row['line'] == 0} >= {
        (staff[n], clinic) for n in range(1, people) for clinic in ids if clinic != ids[n]}
    assert created <= 4 * clinics and judged <= 40 * clinics
