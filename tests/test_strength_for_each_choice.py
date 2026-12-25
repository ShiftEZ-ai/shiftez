""""Count: Each" keeps one limit for each choice, so a line without a strength takes one for each choice (#4933).

The yardstick is written out: a rule that counts each of two day sets apart says the same as two rules, one for each set."""
import copy
import random
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace

import pytest

from packages.domain import conditions
from packages.domain.conditions import active_rules
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as greedy
from packages.domain.rule_explainer import explain_rules
from packages.domain.validation import evaluate
from tests.rota_strategies import CLINIC, DEPARTMENT, uid
from tests.test_blank_dated import ADVICE, BLANK, FIRST, KINDS, MUST, on, rule, world

pytestmark = pytest.mark.unit

WEEK = 'a quota each calendar week'
EARLY, LATE = [7, 8, 9], [12, 13]  # Monday to Wednesday, and the weekend, of the second week
FRIDAY = 11  # the first day on which the advice no longer stands


def in_set(*names, **count):
    return {'field': 'date_set_ids', 'op': 'any', 'values': [uid(name) for name in names], **count}


# The ways to count each of the two day sets apart, and the name of the early choice in each.
FORMS = {'a condition': (in_set('early', 'late', count='each'), uid('early')),
         'a group': ({'match': 'any', 'count': 'each', 'conditions': [in_set('early'), in_set('late')]}, '0'),
         'inside a group': ({'match': 'any', 'conditions': [in_set('early', count='each'), in_set('late', count='each')]}, uid('early'))}
BOTH = FORMS['a condition'][0]


def sets(data, early=EARLY, late=LATE):
    data['date_sets'] = {uid(name): {'id': uid(name), 'name': name, 'department_id': None, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None, 'revision': 1,
                                     'entries': [{'id': uid(f'{name}-{d}'), 'name': f'{name} {d}', 'first_day': on(d), 'last_day': on(d)} for d in days]}
                         for name, days in (('early', early), ('late', late))}
    return data


def blank(everyone, advice, own, *where, side='max', kind=WEEK, until=FRIDAY):
    """Everyone `everyone`, a must; their rank `advice`, an advice before Friday; one person `own`, without a strength."""
    policy = rule(kind, [(1, everyone, MUST, None, None), (2, advice, ADVICE, None, until), (3, own, BLANK, None, None)])
    for line in policy['definition']['rule']['lines']:
        line['where'] = {'match': 'all', 'conditions': copy.deepcopy(list(where))}
        if side == 'min':
            line['numbers'] = {'min': line['numbers']['max']}
    return policy


def checked(data, *policies):
    return evaluate({**copy.deepcopy(data), 'policies': copy.deepcopy(list(policies))})


def judged(data, policy, early=None):
    """The rows, by choice where the rule counts "Each" (`early`: the name of its early choice)."""
    out = {'early': [], 'late': []} if early else []
    for row in checked(data, policy)['quota_report']['rows']:
        found = (row['line'], row['starts_on'], row['ends_on'], row['severity'], row['strength'], row['amount'], row['actual'], row['status'])
        (out['early' if row['count_bucket'][-1][1] == early else 'late'] if early else out).append(found)
    return {name: sorted(rows, key=str) for name, rows in out.items()} if early else sorted(out, key=str)


def codes(data, policy):
    return sorted((f['code'], f['severity']) for f in checked(data, policy)['findings'] if f['code'].startswith(('QUOTA', 'MAX')))


@pytest.mark.parametrize('form', FORMS)
@pytest.mark.parametrize(('side', 'numbers', 'days', 'code'), [('max', (2, 2, 5), EARLY, 'QUOTA_ABOVE_MAXIMUM'), ('min', (3, 3, 1), EARLY[:1], 'QUOTA_BELOW_MINIMUM')])
def test_an_advice_on_the_days_of_one_choice_leaves_everyones_must_there(form, side, numbers, days, code):
    tree, early = FORMS[form]
    data, policy = sets(world(days)), blank(*numbers, tree, side=side)
    week = {name: {(row[0], row[3]) for row in rows if row[1] == on(7)} for name, rows in judged(data, policy, early).items()}
    assert (0, 'mandatory') in week['early'] and (2, 'mandatory') not in week['early']
    assert (code, 'error') in codes(data, policy)
    assert week['late'] == {(2, 'mandatory')}  # on the weekend nothing stands above the person's line but everyone's must


@pytest.mark.parametrize('schedule', [cp_sat, greedy])
def test_both_schedulers_keep_everyones_must_in_each_choice(schedule):
    result = schedule({**sets(world(EARLY, placed=False)), 'policies': [blank(2, 2, 5, BOTH)]}, 5, deterministic=True)
    assert len(result['additions']) == 2


def test_the_explanation_keeps_everyones_must_beside_the_line_of_the_person():
    data = {**sets(world(EARLY)), 'policies': [blank(2, 2, 5, BOTH)]}
    data['workspace'].update(starts_on=on(7), ends_on=on(14))
    [person] = data['people']
    lines = [line['id'] for line in data['policies'][0]['definition']['rule']['lines']]
    musts = {line for row in explain_rules(data, who=f'person:{person}')['rules'] for sentence in row['sentences'] if sentence['level'] == 'mandatory' for line in sentence['source_line_ids']}
    assert {lines[0], lines[2]} <= musts


@pytest.mark.parametrize(('day', 'level'), [(8, 'medium'), (12, 'mandatory')])
def test_the_page_shows_the_strength_of_the_choice_that_counts_on_the_day(day, level):
    from apps.api.services.rule_catalogue import _strength_projection
    policy = blank(2, 2, 5, BOTH)
    data = {**sets(world(EARLY)), 'policies': [policy]}
    a, b = (datetime.combine(FIRST + timedelta(days=n), time(), timezone.utc) for n in (day, day + 1))
    copies = {policy['id']: active_rules([policy], context=data)}
    found = _strength_projection(None, SimpleNamespace(department_id=DEPARTMENT), data, copies, a, b, people_bounds=(a - timedelta(days=60), b + timedelta(days=60)))
    assert found[policy['id']][policy['definition']['rule']['lines'][2]['id']] == {'max': [level]}


def test_choices_that_count_on_the_same_days_share_one_strength():
    """Clinics counted apart: the strength of the window, as before."""
    data, clinic = world(EARLY), {'field': 'service_ids', 'op': 'any', 'values': [CLINIC]}
    each, whole = judged(data, blank(2, 2, 5, {**clinic, 'count': 'each'})), judged(data, blank(2, 2, 5, clinic))
    assert each == whole
    assert [(row[0], row[3]) for row in each if row[1] == on(7)] == [(2, 'mandatory')]


@pytest.mark.parametrize('form', FORMS)
def test_a_limit_a_week_takes_its_strength_in_each_choice(form):
    data, kind = sets(world(EARLY)), 'a limit a week'
    assert ('MAX_DUTIES', 'error') in codes(data, blank(2, 2, 5, in_set('early'), kind=kind))
    assert codes(data, blank(2, 2, 5, FORMS[form][0], kind=kind)) == codes(data, blank(2, 2, 5, in_set('early'), kind=kind))


def test_the_choices_take_no_more_of_the_shared_limit(monkeypatch):
    """One reading of the window serves every choice, and stops counting at the first must as a rule without choices does."""
    left, real = [], conditions._inherited_level

    def watched(data, *args, **settings):
        answer = real(data, *args, **settings)
        left.extend(data.get('_quota_subject_context_budget') or ())
        return answer
    monkeypatch.setattr(conditions, '_inherited_level', watched)

    def after_a_check():
        left.clear()
        assert checked(sets(world(EARLY)), blank(2, 2, 5, BOTH))['quota_report']['complete']
        return left[-1]
    each = after_a_check()
    monkeypatch.setattr(conditions, '_choice_days', lambda tree, keys: None)  # one strength for all choices, as before
    assert each >= after_a_check()


def drawn(seed):
    r = random.Random(seed)
    early = sorted(r.sample(range(28), r.randint(1, 9)))
    late = sorted(set(r.sample(range(28), r.randint(1, 9))) - set(early)) or [min(set(range(28)) - set(early))]
    kind = r.choice([kind for kind in KINDS if KINDS[kind][0] == 'block_quota'])
    numbers = [r.randint(1, 5) for _ in range(3)]
    return (sets(world(sorted(r.sample(range(28), r.choice([4, 9, 14])))), early, late), {'early': early, 'late': late},
            lambda *where, side: blank(*numbers, *where, side=side, kind=kind, until=until), r.choice(sorted(FORMS))) if (until := r.randint(1, 27)) else None


def spoken(rows, days):
    """The rows of the windows in which the choice has a day at all."""
    number = lambda day: (date.fromisoformat(str(day)) - FIRST).days
    return [row for row in rows if any(number(row[1]) <= day < number(row[2]) for day in days)]


@pytest.mark.parametrize('side', ['max', 'min'])
@pytest.mark.parametrize('part', range(3))
def test_each_choice_reads_like_the_rule_written_for_it_alone(part, side):
    for seed in range(part * 30, part * 30 + 30):
        data, days, policy, form = drawn(seed)
        tree, early = FORMS[form]
        each = judged(data, policy(tree, side=side), early)
        for name in ('early', 'late'):
            alone = judged(data, policy(in_set(name), side=side))
            assert spoken(each[name], days[name]) == spoken(alone, days[name]), (seed, form, name)
