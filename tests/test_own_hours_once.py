"""Which hours a limit decides is worked out once for all people of whom the same is recorded, as far as the limit and those that
replace it ask (`_hours_of`), and when it is in force once for all duties of a kind between two changes (`_kept_answers`).
Every answer kept is the one worked out afresh."""
import copy
import random

import pytest

from packages.domain import conditions, cp_sat, quotas, validation
from packages.domain.conditions import active_rules
from packages.domain.time import aware
from tests.rota_strategies import policy, uid
from tests.test_changes_inside_a_duty import ASKED, LIMITS, SUNDAY, drawn, world
from tests.test_lines_inside_a_week import catalogue
from tests.test_numbers_by_day import WEEKS_AS_QUOTA
from tests.test_replaced_limits import CLINIC, DUTIES, all_of, one_of

SKILL = one_of('capability_ids', uid('skill'))
OTHERS = {**{who: line for who, line in ASKED.items() if line}, 'a person': one_of('person_ids', uid('p1')), 'a skill': SKILL,
          'no rank': {**ASKED['rank'], 'op': 'none'}, 'a rank or a skill': {'match': 'any', 'conditions': [ASKED['rank'], SKILL]}}


def department(seed, who):
    """Eight people in one drawn world: two of the drawn ones and copies of them whose changes come on other days or not at all."""
    rng = random.Random(seed)
    kind, clock, _, _, work, changes = drawn(rng)
    rule, field, number, looser = LIMITS[kind]
    general = policy('general', {**rule, field: number}, clock)
    group = policy('group', {**rule, field: looser}, {**clock, **all_of(OTHERS[who])}, overrides=[general['id']])
    clinic = policy('clinic', {**rule, field: looser + 1}, {**clock, **DUTIES['a clinic']}, overrides=[general['id'], group['id']])
    data = world(work or [(6, 'night', 'elsewhere', ('p0', 'p1'))], [general, group, clinic], changes)
    if seed % 2:  # a number of their own from a day on
        general['definition']['per_person'] = [{'person_id': uid(p), 'amount': looser, 'starts_on': '2027-06-21'} for p in ('p0', 'p1', 'copy 0')]
    copied(data, [uid(rng.choice(['p0', 'p1'])) for _ in range(6)], lambda n: n % 3)
    return data


def copied(data, sources, whole=lambda n: True):
    """More people, each with the rows of one who is there; not `whole`: only the last row of each kind, and always."""
    for n, source in enumerate(sources):
        person = uid(f'copy {n}')
        data['people'][person] = {**data['people'][source], 'id': person}
        for name in ('memberships', 'programme_memberships', 'grants', 'eligibilities'):
            rows = [{**row, 'id': uid(row['id'] + person), 'person_id': person} for row in data[name] if row['person_id'] == source]
            data[name] = [*data[name], *(rows if whole(n) else [{**row, 'starts_on': '2020-01-01'} for row in rows[-1:]])]


def asked(data):
    """{(limit, reading, person, duty): (the answer kept, the answer afresh)}, everybody asked for every duty."""
    data = {**data, 'policies': active_rules(data['policies'], context=data), '_line_index_cache': {}, '_person_dates_cache': {}}
    keeping, afresh = {**data, '_policy_applies_cache': {}, '_policy_applies_kinds': True}, {**data, '_person_dates_cache': None}
    out = {}
    for n, limit in enumerate(data['policies']):
        for shift in data['shifts']:
            a, b = aware(shift['start']), aware(shift['end'])
            for person in data['people']:
                for how in ({}, {'whole': True}, {'rotation_at': a}) if '_counted_scope' in limit else ():
                    kept = validation._hours_of(keeping, limit, person, shift, a, b, **how)
                    out[n, tuple(how), person, shift['id']] = kept, conditions.own_hours(afresh, limit, person, shift, a, b, **how)
    return out


@pytest.mark.parametrize('who', OTHERS)
def test_every_answer_kept_is_the_one_worked_out_afresh(who):
    answers = [pair for seed in range(8) for pair in asked(department(seed, who)).values()]
    assert len(answers) > 1000 and any(kept for kept, _ in answers) and not all(kept for kept, _ in answers)
    assert all(kept == afresh for kept, afresh in answers)


@pytest.mark.parametrize('field', ['category_ids', 'programme_ids', 'tags', 'person_ids', conditions.OWN_LINE])
def test_a_fact_left_out_of_the_key_is_noticed(field, monkeypatch):
    """The guard of the test above: with one fact missing, somebody gets another person's answer."""
    monkeypatch.setitem(conditions.PERSON_FACTS, field, lambda data, person, line, a, b: None)
    who = {'category_ids': 'rank', 'programme_ids': 'programme', 'tags': 'tag', 'person_ids': 'a person'}.get(field, 'rank')
    assert any(kept != afresh for seed in range(8) for kept, afresh in asked(department(seed, who)).values())


@pytest.mark.parametrize('part', [0, 1], ids=['the person', 'the kind of duty'])
def test_what_a_limit_asks_left_out_is_noticed_too(part, monkeypatch):
    real = conditions.asks_only
    monkeypatch.setattr(conditions, 'asks_only', lambda data, scope: (asks := real(data, scope)) and tuple(
        False if n == part else value for n, value in enumerate(asks)))
    assert any(kept != afresh for seed in range(8) for kept, afresh in asked(department(seed, 'rank')).values())


def numbers(seed):
    """`department` with one weekly quota instead: a number for all, and drawn ones for a rank, a person, a programme, a tag or a
    clinic, some with dates, or all of them for the clinic. By duties, or by hours, where a night is two parts."""
    rng = random.Random(f'numbers {seed}')
    data = department(seed, 'rank')
    who = rng.sample([ASKED['rank'], one_of('person_ids', uid('p1')), one_of('programme_ids', uid('programme')), one_of('tags', 'synthetic'), SKILL,
                      {**ASKED['rank'], 'op': 'none'}], 3)
    dates, clinic = [{}, {'starts_on': '2027-06-22'}, {'ends_on': '2027-06-23'}], {'where': DUTIES['a clinic']['conditions']}
    limit = catalogue(WEEKS_AS_QUOTA[0] if seed % 2 else {**WEEKS_AS_QUOTA[0], 'metric': 'duties'}, 'amount', ('general', 40, None, clinic if seed % 4 == 3 else {}), *(
        (f'line {n}', 8 * n + 8, all_of(line), {**rng.choice(dates), **(clinic if seed % 4 in (n, 3) else {})})
        for n, line in enumerate(who)))
    # Beside each duty one of the same hours: in the clinic if it is elsewhere, and the other way round.
    twins = [{**shift, 'id': uid(shift['id'] + 'twin'), 'service_ids': [] if CLINIC in shift['service_ids'] else [CLINIC], 'participants': []} for shift in data['shifts'][:4]]
    return {**data, 'policies': limit, 'shifts': [*data['shifts'][:4], *twins]}


def parts_asked(data):
    """{(number, own scope or not, person, duty, by hours): (the answer kept, the answer afresh)}."""
    data = {**data, 'policies': active_rules(data['policies'], context=data), '_line_index_cache': {}, '_person_dates_cache': {}}
    afresh, out = {**data, '_person_dates_cache': None}, {}
    for n, limit in enumerate(data['policies']):
        for m, number in enumerate((limit, *limit.get('_others', ()))):
            for scope in (None, limit.get('_own_scope')) if '_others' in limit else ():
                for shift in data['shifts']:
                    start, end = aware(shift['start']), aware(shift['end'])
                    for parts in (quotas._parts(data, start, end), [(start, end)]):
                        for person in data['people']:
                            asked = number, person, shift, start, end, parts, scope
                            out[n, m, scope is None, person, shift['id'], len(parts)] = quotas._own_parts(data, *asked), quotas._own_parts(afresh, *asked)
    return out


def test_every_part_kept_is_the_one_worked_out_afresh():
    answers = [pair for seed in range(24) for pair in parts_asked(numbers(seed)).values()]
    assert len(answers) > 3000 and any(kept for kept, _ in answers) and not all(kept for kept, _ in answers)
    assert any(len(parts) == 2 for parts, _ in answers)
    assert all(kept == afresh for kept, afresh in answers)


@pytest.mark.parametrize('part', ['the person', 'the kind of duty', 'category_ids', 'person_ids'])
def test_what_a_number_asks_left_out_is_noticed(part, monkeypatch):
    """The guard of the test above: with one of these missing, somebody or some duty gets another one's answer."""
    if part in conditions.PERSON_FACTS:
        monkeypatch.setitem(conditions.PERSON_FACTS, part, lambda data, person, line, a, b: None)
    else:
        real = quotas.asks_only
        monkeypatch.setattr(quotas, 'asks_only', lambda data, scope: (asks := real(data, scope)) and tuple(
            value and name != part for name, value in zip(('the person', 'the kind of duty'), asks, strict=True)))
    assert any(kept != afresh for seed in range(24) for kept, afresh in parts_asked(numbers(seed)).values())


def test_the_solver_asks_once_for_people_of_whom_the_same_is_recorded(monkeypatch):
    """The same model, whether every person is asked for or one of each kind."""
    rule, field, number, looser = LIMITS['hours a week']
    general = policy('general', {**rule, field: number}, {'weekdays': [0, 1, 2, 3, 4]})
    # For a rank in one clinic: which hours are whose is asked at all.
    clinic = all_of(OTHERS['rank'], *DUTIES['a clinic']['conditions']['conditions'])
    data = world(SUNDAY, [general, policy('group', {**rule, field: looser}, clinic, overrides=[general['id']])])
    copied(data, [uid('p0')] * 6)
    real, facts = validation.own_hours, validation.asked_of_people
    for shift in data['shifts']:
        shift['participants'] = []
    models, asked_for = [], []
    for read in (facts, lambda data, policy: None):  # None: no short answer, every person for themselves
        calls = []
        monkeypatch.setattr(validation, 'own_hours', lambda *args, **how: calls.append(args[2]) or real(*args, **how))  # noqa: B023
        monkeypatch.setattr(validation, 'asked_of_people', read)
        cp_sat.generate(copy.deepcopy(data), 5, deterministic=True, feasibility_only=True, _on_model=lambda model, *_, **__: models.append(str(model.Proto())))
        asked_for.append(len(calls))
    assert models[0] == models[1] and 0 < asked_for[0] < asked_for[1], asked_for
