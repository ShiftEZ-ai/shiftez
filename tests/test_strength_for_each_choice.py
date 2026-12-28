""""Count: Each" keeps one limit for each choice, so a line without a strength takes one for each choice (#4933).

The yardstick is written out: a rule that counts each of two day sets apart says the same as two rules, one for each set."""
import copy
import random
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace

import pytest

from packages.contracts.schemas import SESSION_SCOPE_FIELDS, Conditions
from packages.domain import conditions
from packages.domain.conditions import active_rules
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as greedy
from packages.domain.rule_explainer import explain_rules
from packages.domain.validation import evaluate, finding_observations
from tests.rota_strategies import CLINIC, DEPARTMENT, RANK, ROOM, uid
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


def blank(everyone, advice, own, *where, side='max', kind=WEEK, until=FRIDAY, hours=False):
    """Everyone `everyone`, a must; their rank `advice`, an advice before Friday; one person `own`, without a strength."""
    policy = rule(kind, [(1, everyone, MUST, None, None), (2, advice, ADVICE, None, until), (3, own, BLANK, None, None)], hours)
    for line in policy['definition']['rule']['lines']:
        # A group stands by itself: one more around it would be a level that the contract refuses.
        line['where'] = copy.deepcopy(where[0] if len(where) == 1 and 'conditions' in where[0] else {'match': 'all', 'conditions': list(where)})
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
    monkeypatch.setattr(conditions, '_choice_where', lambda tree, keys, fields: None)  # one strength for all choices, as before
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


# A skill can be held at one clinic only. Then the strength above a line changes with the duty, not only with the day.
CLINIC_2, ROOM_2, SKILL = uid('clinic-2'), uid('room-2'), uid('skill')
VALUES = {'service_ids': (CLINIC, CLINIC_2), 'location_ids': (ROOM, ROOM_2), 'assignment_type_ids': (uid('day'), uid('night')),
          'date_set_ids': (uid('early'), uid('late')), 'usual_assignee_ids': (uid('p0'), uid('p1'))}


def any_of(field, *values, **count):
    return {'field': field, 'op': 'any', 'values': list(values), **count}


def both(*lines, **settings):
    return {'match': 'all', 'conditions': list(lines), **settings}


def either(*lines, **settings):
    return {'match': 'any', 'conditions': list(lines), **settings}


def places(duties, skill_at=CLINIC, one_clinic=False):
    """`duties`: (day, clinic, place, duty type), all held by one person. `skill_at`: the clinic at which they hold the skill (None: everywhere).
    `one_clinic`: there is no other clinic, and the night, always in the other room, is for a group: it can be at no clinic at all."""
    data = sets(world([]))
    since = {'starts_on': '2020-01-01', 'ends_on': None, 'active': True}
    made = {kind: world([0], duty=kind) for kind in ('day', 'night')}
    for kind in made:
        data['types'].update(made[kind]['types'])
    data['services'][CLINIC]['department_id'] = data['locations'][ROOM]['department_id'] = DEPARTMENT
    data['services'][CLINIC_2] = {**data['services'][CLINIC], 'id': CLINIC_2, 'name': 'Another synthetic clinic'}
    data['locations'][ROOM_2] = {**data['locations'][ROOM], 'id': ROOM_2, 'name': 'Another synthetic room'}
    data['capabilities'][SKILL] = {'id': SKILL, 'name': 'Synthetic skill', 'department_id': DEPARTMENT, **since}
    data['grants'] = [{'id': uid('grant'), 'person_id': uid('p0'), 'department_id': DEPARTMENT, 'capability_id': SKILL, 'service_id': skill_at, 'revoked': False, **since}]
    data['eligibilities'] += [{**row, 'id': uid(f"el-2-{row['id']}"), 'service_id': CLINIC_2} for row in data['eligibilities']]
    if one_clinic:
        for kind, room, purpose in (('day', ROOM, 'staffed'), ('night', ROOM_2, 'group')):
            data['locations'][room]['location_type_id'] = uid(f'for-{kind}')
            data['location_types'][uid(f'for-{kind}')] = {'id': uid(f'for-{kind}'), 'name': f'Synthetic place by {kind}', **since}
            data['types'][uid(kind)]['definition'].update(purpose=purpose, allowed_location_type_ids=[uid(f'for-{kind}')])
        del data['services'][CLINIC_2]
        data['eligibilities'] = [row for row in data['eligibilities'] if row['service_id'] != CLINIC_2]
    for n, (day, clinic, place, kind) in enumerate(duties):
        [shift] = copy.deepcopy(made[kind]['shifts'])
        for row, name in ((shift, f'duty-{n}'), *((p, f'held-{n}') for p in shift['participants'])):
            row['id'] = uid(name)
            for key in ('start', 'end'):
                row[key] = (datetime.fromisoformat(row[key]) + timedelta(days=day)).isoformat()
        data['shifts'].append({**shift, 'service_ids': [clinic], 'location_id': place})
    data['focus_ids'] = [shift['id'] for shift in data['shifts']]
    return data


def skilled(numbers, where, *, side='max', kind=WEEK, until=None, rank=None):
    """Everyone a must; who holds the skill an advice; one person a number without a strength."""
    policy = blank(*numbers, side=side, kind=kind, until=until)
    lines = policy['definition']['rule']['lines']
    for line in lines:
        line['where'] = copy.deepcopy(where if 'conditions' in where else both(where))
    lines[1]['who'] = {'match': 'all', 'conditions': [any_of('capability_ids', SKILL)]}
    if rank:  # the skill and the rank side by side: the stricter of the two speaks
        lines.append({**copy.deepcopy(lines[0]), 'id': uid('dated-3'), 'who': {'match': 'all', 'conditions': [any_of('category_ids', RANK)]},
                      'numbers': {'max' if side == 'max' else 'min': {'value': rank[0], 'level': rank[1]}}})
    return policy


def by_choice(data, policy):
    """{what a row counts: its rows}; `()` for a rule without choices."""
    out = {}
    for row in checked(data, policy)['quota_report']['rows']:
        found = (row['line'], row['starts_on'], row['ends_on'], row['severity'], row['strength'], row['amount'], row['actual'], row['status'])
        out.setdefault(tuple(sorted(value for _, value in row.get('count_bucket') or ())), []).append(found)
    return {key: sorted(rows, key=str) for key, rows in out.items()}


AT_A = any_of('service_ids', CLINIC)
# For each field that "Each" can count: where of all, where of its first choice, and whether there is one clinic. The advice stands
# above the first choice only: until Friday, or for the skill of one clinic.
APART = {'service_ids': (any_of('service_ids', CLINIC, CLINIC_2, count='each'), AT_A, False),
         'location_ids': (any_of('location_ids', ROOM, ROOM_2, count='each'), any_of('location_ids', ROOM), True),
         'assignment_type_ids': (any_of('assignment_type_ids', *VALUES['assignment_type_ids'], count='each'), any_of('assignment_type_ids', uid('day')), True),
         'date_set_ids': (both(BOTH, AT_A), both(in_set('early'), AT_A), False),
         'day sets and clinics': (both(BOTH, any_of('service_ids', CLINIC, CLINIC_2, count='each')), both(in_set('early'), AT_A), False)}


def test_every_field_that_can_be_counted_each_is_tried():
    """A usual assignee is never known before the duty exists, so no strength can differ by it: only the drawn rules count it.
    A date alone cannot be counted each."""
    assert set(APART) - {'day sets and clinics'} | {'usual_assignee_ids', 'date'} == set(SESSION_SCOPE_FIELDS)
    with pytest.raises(ValueError, match='Count each applies only to listed absolute choices'):
        Conditions.model_validate(either(*({'field': 'date', 'op': 'is', 'value': on(day)} for day in (7, 12)), count='each'))
    for where, first, _ in APART.values():  # what the tests below ask for can be written
        assert all(Conditions.model_validate(tree if 'conditions' in tree else both(tree)) for tree in (where, first))


@pytest.mark.parametrize('kind', [WEEK, 'a quota of the whole block', 'a limit a week'])
@pytest.mark.parametrize('field', APART)
def test_a_choice_takes_its_strength_from_the_duties_it_counts(field, kind):
    each, alone, one_clinic = APART[field]
    data = places([(day, CLINIC, ROOM, 'day') for day in EARLY], one_clinic=one_clinic)
    until = FRIDAY if field == 'date_set_ids' else None
    expected = codes(data, skilled((2, 2, 5), alone, kind=kind, until=until))
    assert [severity for _, severity in expected].count('error') == 1
    assert codes(data, skilled((2, 2, 5), each, kind=kind, until=until)) == expected


@pytest.mark.parametrize('schedule', [cp_sat, greedy])
def test_both_schedulers_keep_everyones_must_at_the_clinic_of_the_skill(schedule):
    data = places([(day, CLINIC, ROOM, 'day') for day in EARLY])
    for shift in data['shifts']:
        shift['participants'] = []
    result = schedule({**data, 'policies': [skilled((2, 2, 5), any_of('service_ids', CLINIC, CLINIC_2, count='each'))]}, 5, deterministic=True)
    assert len(result['additions']) == 2


def test_a_skill_held_everywhere_adds_no_tree_for_a_clinic():
    """Hundreds of clinics counted each share one tree, unless a skill is held at one of them only (#4703)."""
    each = skilled((2, 2, 5), any_of('service_ids', CLINIC, CLINIC_2, count='each'))
    for skill_at, trees in ((None, 1), (CLINIC, 2)):  # for each of the two strengths the line can have
        data = {**places([(7, CLINIC, ROOM, 'day')], skill_at), 'policies': active_rules([each], context=places([], skill_at))}
        own = [view for view in conditions.counting_views(data, data['policies']) if view['template_line']['line'] == 2]
        found = {str(conditions._bucket_descriptor(view['definition']['scope']['conditions']['conditions'][0]['values'][0])[0]) for view in own}
        assert (len(own), len(found)) == (4, 2 * trees)


def drawn_place(seed):
    """A rule that counts something apart, and the same rule written for each choice alone: ({choice: where}, where of all, rule, data)."""
    r = random.Random(f'place {seed}')
    # Few duties of each kind, so that a limit is often just broken at one clinic.
    duties = [(day, r.choice(VALUES['service_ids']), r.choice(VALUES['location_ids']), r.choice(('day', 'day', 'night')))
              for day in sorted(r.sample(range(28), r.choice([5, 9, 14])))]
    aimed = r.random() < .6  # a skill of one clinic, and an advice that stands above one choice only
    one_clinic = r.random() < .3
    if one_clinic:
        duties = [(day, CLINIC, *(r.choice([(ROOM, 'day'), (ROOM_2, 'night')]))) for day, *_ in duties]
    data = places(duties, CLINIC if aimed else r.choice([CLINIC, None if one_clinic else CLINIC_2, None]), one_clinic)
    early = sorted(r.sample(range(28), r.randint(3, 14)))
    sets(data, early, sorted(set(range(28)) - set(early)))
    if not aimed and r.random() < .4:
        data['grants'][0]['starts_on' if r.random() < .5 else 'ends_on'] = on(r.randint(3, 24))
    one = lambda field, n: any_of(field, VALUES[field][n])
    first, second = r.sample(sorted(VALUES), 2)
    if aimed and one_clinic:
        first = r.choice(['location_ids', 'assignment_type_ids'])
        second = 'usual_assignee_ids' if first != 'location_ids' else 'date_set_ids'
    elif aimed and 'service_ids' not in (first, second):
        second = 'service_ids'
    form = r.choice(['condition', 'condition', 'group', 'inside a group', 'product', 'product', 'filtered'])
    named = lambda field, n: VALUES[field][n]
    if form in ('condition', 'filtered'):
        alone, each = {(named(first, n),): one(first, n) for n in (0, 1)}, any_of(first, *VALUES[first], count='each')
        if form == 'filtered':
            keep = one(second, 0 if aimed else r.randrange(2))
            alone, each = {key: both(where, keep) for key, where in alone.items()}, both(each, keep)
    elif form == 'group':  # the two choices can be of two fields, so one duty can count in both
        parts = [one(first, r.randrange(2)), one(second, r.randrange(2))]
        alone, each = {(str(n),): part for n, part in enumerate(parts)}, either(*parts, count='each')
    elif form == 'inside a group':
        alone = {(named(first, n),): one(first, n) for n in (0, 1)}
        each = either(*({**where, 'count': 'each'} for where in alone.values()))
    else:
        alone = {tuple(sorted((named(first, n), named(second, k)))): both(one(first, n), one(second, k)) for n in (0, 1) for k in (0, 1)}
        each = both(*(any_of(field, *VALUES[field], count='each') for field in (first, second)))
    settings = {'kind': r.choice([kind for kind in KINDS if KINDS[kind][0] == 'block_quota']), 'side': r.choice(['max', 'max', 'min']), 'until': None if aimed else r.choice([None, None, 10, 17]),
                'rank': None if aimed else r.choice([None, None, (r.randint(1, 4), r.choice([MUST, ADVICE]))])}
    numbers = [r.randint(1, 3), r.randint(1, 3), r.randint(1, 5)]
    return data, alone, each, lambda where: skilled(numbers, where, **settings), form


@pytest.mark.parametrize('part', range(3))
def test_each_clinic_place_type_or_day_set_reads_like_the_rule_written_for_it_alone(part):
    for seed in range(part * 30, part * 30 + 30):
        data, alone, each, policy, form = drawn_place(seed)
        found = by_choice(data, policy(each))
        for choice, where in alone.items():
            assert found.get(choice, []) == by_choice(data, policy(where)).get((), []), (seed, form, choice)


def none_of(field, *values):
    return {**any_of(field, *values), 'op': 'none'}


NIGHT, DAY = any_of('assignment_type_ids', uid('night')), any_of('assignment_type_ids', uid('day'))
# A choice that is a group itself: the whole where, and its first choice alone. Three day duties at the first clinic and place, on early days.
NESTED = {'a day set or nights': (either(either(in_set('early'), NIGHT), in_set('late'), count='each'), either(in_set('early'), NIGHT)),
          'a day set or a clinic': (either(either(in_set('early'), any_of('service_ids', CLINIC_2)), in_set('late'), count='each'), either(in_set('early'), any_of('service_ids', CLINIC_2))),
          'a day set or a place': (either(either(in_set('early'), any_of('location_ids', ROOM_2)), in_set('late'), count='each'), either(in_set('early'), any_of('location_ids', ROOM_2))),
          'a day set, nights or a clinic': (either(either(in_set('early'), NIGHT, any_of('service_ids', CLINIC_2)), in_set('late'), count='each'), either(in_set('early'), NIGHT, any_of('service_ids', CLINIC_2))),
          'a day set, or anything but day duties': (either(either(in_set('early'), none_of('assignment_type_ids', uid('day'))), in_set('late'), count='each'), either(in_set('early'), none_of('assignment_type_ids', uid('day')))),
          'a day set without its nights': (either(both(in_set('early'), none_of('assignment_type_ids', uid('night'))), in_set('late'), count='each'), both(in_set('early'), none_of('assignment_type_ids', uid('night')))),
          'one of several inside all': (both(either(in_set('early'), NIGHT), any_of('service_ids', CLINIC, CLINIC_2, count='each')), both(either(in_set('early'), NIGHT), AT_A)),
          'all inside one of several': (either(both(BOTH, DAY), NIGHT), both(in_set('early'), DAY))}


@pytest.mark.parametrize('hours', [False, True], ids=['duties', 'hours'])
@pytest.mark.parametrize('kind', [WEEK, 'a quota each calendar month', 'a quota of any seven days', 'a limit a week'])
@pytest.mark.parametrize('form', NESTED)
def test_a_choice_that_is_a_group_counts_only_what_the_group_counts(form, kind, hours):
    """What is not known of a duty never counts as met: a day duty on Saturday is no reason for "early days, or a night"."""
    each, alone = NESTED[form]
    assert Conditions.model_validate(each) and Conditions.model_validate(alone)
    data = places([(day, CLINIC, ROOM, 'day') for day in EARLY], None)
    expected = codes(data, blank(2, 2, 5, alone, kind=kind, hours=hours))
    assert codes(data, blank(2, 2, 5, each, kind=kind, hours=hours)) == expected
    assert kind != 'a limit a week' or ('MAX_HOURS' if hours else 'MAX_DUTIES', 'error') in expected


def test_counted_together_the_groups_share_one_strength():
    """Without "Each" there is one limit for all of it, and the weekend belongs to it: the person's own 5 is a must there."""
    data, apart = places([(day, CLINIC, ROOM, 'day') for day in EARLY], None), NESTED['a day set or nights'][0]
    together = {key: value for key, value in apart.items() if key != 'count'}
    assert ('MAX_DUTIES', 'error') in codes(data, blank(2, 2, 5, apart, kind='a limit a week'))
    assert codes(data, blank(2, 2, 5, together, kind='a limit a week')) == []


@pytest.mark.parametrize('schedule', [cp_sat, greedy])
@pytest.mark.parametrize('form', ['a day set or nights', 'a day set or a clinic', 'a day set or a place', 'all inside one of several'])
def test_both_schedulers_keep_everyones_must_in_a_choice_that_is_a_group(schedule, form):
    data = places([(day, CLINIC, ROOM, 'day') for day in EARLY], None)
    for shift in data['shifts']:
        shift['participants'] = []
    result = schedule({**data, 'policies': [blank(2, 2, 5, NESTED[form][0], kind='a limit a week')]}, 5, deterministic=True)
    assert len(result['additions']) == 2


def told(data, policy):
    """What the check says of the rule: each line's count and limit, in which period. One finding can hold what several choices say."""
    return {(f['code'], f['severity'], f['detail'].get('line'), f['detail'].get('actual'), f['detail'].get('maximum', f['detail'].get('amount')), f['start'], f['end'])
            for f in finding_observations(checked(data, policy)) if f['code'].startswith(('QUOTA', 'MAX'))}


def drawn_nested(seed):
    """Choices that are groups themselves, and groups around the choices: ({choice: where}, where of all, rule, data)."""
    r = random.Random(f'nested {seed}')
    duties = [(day, r.choice(VALUES['service_ids']), r.choice(VALUES['location_ids']), r.choice(('day', 'day', 'night')))
              for day in sorted(r.sample(range(14), r.choice([5, 7, 10])))]
    data = places(duties, r.choice([None, CLINIC]))
    early = sorted(r.sample(range(28), r.randint(3, 14)))
    sets(data, early, sorted(set(range(28)) - set(early)))
    fields = [field for field in VALUES if field != 'usual_assignee_ids']

    def leaf(field=None):
        field = field or r.choice(fields)
        return (none_of if r.random() < .2 else any_of)(field, r.choice(VALUES[field]))

    def part(dates):
        lines = [leaf('date_set_ids') if dates else leaf(), leaf()]
        r.shuffle(lines)
        return r.choice([either, either, both])(*lines)
    form = r.choice(['choices are groups', 'choices are groups', 'one of several inside all', 'all inside one of several'])
    if form == 'choices are groups':
        parts = [part(True), r.choice([leaf('date_set_ids'), leaf(), part(False)]), *([part(False)] if r.random() < .3 else [])]
        alone, each = {(str(n),): where for n, where in enumerate(parts)}, either(*parts, count='each')
    else:
        field = r.choice(fields)
        of_all, one = any_of(field, *VALUES[field], count='each'), {(value,): any_of(field, value) for value in VALUES[field]}
        if form == 'one of several inside all':
            beside = part(True)
            while beside['match'] == 'all' and any(line['field'] == field for line in beside['conditions']):
                beside = part(True)  # "nights" and "day duties" at once is no choice: "Each" does not list it
            alone, each = {key: both(where, beside) for key, where in one.items()}, both(of_all, beside)
        else:
            beside, other = leaf(r.choice([name for name in fields if name != field])), leaf()
            alone, each = {**{key: both(where, beside) for key, where in one.items()}, (): other}, either(both(of_all, beside), other)
    kind = r.choice(['a limit a week', 'a limit a week', 'a limit a week', WEEK, 'a quota each calendar month', 'a quota of the whole block', 'a quota of any seven days'])
    settings = {'kind': kind, 'side': 'max' if kind == 'a limit a week' else r.choice(['max', 'max', 'min']), 'until': r.choice([None, 8, FRIDAY, 13])}
    numbers = [r.randint(1, 3), r.randint(1, 3), r.randint(1, 5)]
    # A skill needs a level of groups for itself, so the contract has room for it only where the choices are not groups.
    by_skill = form == 'one of several inside all' and r.random() < .5
    return data, alone, each, lambda where: skilled(numbers, where, **settings) if by_skill else blank(*numbers, where, **settings), form


@pytest.mark.parametrize('part', range(3))
def test_each_choice_that_is_a_group_says_what_the_rule_written_for_it_alone_says(part):
    for seed in range(part * 40, part * 40 + 40):
        data, alone, each, policy, form = drawn_nested(seed)
        assert told(data, policy(each)) == set().union(*(told(data, policy(where)) for where in alone.values())), (seed, form)


CLINIC_3 = uid('clinic-3')
MULTI_FIELDS = ('service_ids', 'location_ids', 'assignment_type_ids', 'date_set_ids')
MULTI_VALUES = {**VALUES, 'service_ids': (CLINIC, CLINIC_2, CLINIC_3)}


def drawn_multi_kind(seed):
    """Product of 2 or 3 condition kinds with mixed strengths across lines (including 3 clinics where 2 share a class)."""
    r = random.Random(f'multi-kind {seed}')
    three_clinics = r.random() < .5
    clinics = (CLINIC, CLINIC_2, CLINIC_3) if three_clinics else (CLINIC, CLINIC_2)
    duties = [(day, r.choice(clinics), r.choice(VALUES['location_ids']), r.choice(('day', 'night')))
              for day in sorted(r.sample(range(14), r.choice([4, 6, 8])))]
    skill_at = r.choice([*clinics, None])
    data = places(duties, skill_at)
    if three_clinics:
        data['services'][CLINIC_3] = {**data['services'][CLINIC], 'id': CLINIC_3, 'name': 'Third synthetic clinic'}
        data['eligibilities'] += [{**row, 'id': uid(f"el-3-{row['id']}"), 'service_id': CLINIC_3}
                                  for row in data['eligibilities'] if row['service_id'] == CLINIC]
    early = sorted(r.sample(range(14), r.randint(2, 8)))
    sets(data, early, sorted(set(range(14)) - set(early)))
    if r.random() < .35:
        data['grants'][0]['starts_on' if r.random() < .5 else 'ends_on'] = on(r.randint(2, 11))
    arity = 3 if seed % 2 else 2
    fields = r.sample(MULTI_FIELDS, arity)
    if 'service_ids' not in fields and skill_at is not None and r.random() < .7:
        fields[0] = 'service_ids'
    choices_by_field = {f: (clinics if f == 'service_ids' else VALUES[f]) for f in fields}
    # Product of 2 or 3 count='each' conditions (optionally with an extra filter on one remaining field).
    each_parts = [any_of(f, *choices_by_field[f], count='each') for f in fields]
    from itertools import product as cartesian
    alone = {}
    for picked in cartesian(*(choices_by_field[f] for f in fields)):
        alone[tuple(sorted(picked))] = both(*(any_of(f, v) for f, v in zip(fields, picked)))
    each = both(*each_parts)
    side = r.choice(['max', 'max', 'min'])
    kind = r.choice([WEEK, 'a quota each calendar month', 'a quota of the whole block'])
    everyone_level = r.choice([MUST, ADVICE])
    skill_level = ADVICE if everyone_level == MUST else MUST
    until = r.choice([None, None, 6, 10])
    rank = r.choice([None, None, (r.randint(1, 3), r.choice([MUST, ADVICE]))])
    numbers = [r.randint(1, 3), r.randint(1, 3), r.randint(1, 5)]

    def make(where):
        policy = skilled(numbers, where, side=side, kind=kind, until=until, rank=rank)
        lines = policy['definition']['rule']['lines']
        slot = 'max' if side == 'max' else 'min'
        lines[0]['numbers'][slot]['level'] = everyone_level
        lines[1]['numbers'][slot]['level'] = skill_level
        return policy

    return data, alone, each, make, (arity, tuple(fields))


@pytest.mark.parametrize('part', range(6))
def test_multi_kind_products_with_mixed_strengths_match_each_choice_alone(part):
    """300 distinct 2- and 3-kind count='each' cases with mixed strengths match rules written alone across all lines."""
    for seed in range(part * 50, part * 50 + 50):
        data, alone, each, policy, desc = drawn_multi_kind(seed)
        found = by_choice(data, policy(each))
        for choice, where in alone.items():
            assert found.get(choice, []) == by_choice(data, policy(where)).get((), []), (seed, desc, choice)


def _count_choice_scope_calls(monkeypatch):
    """Count `scope_applies` calls made while inside `_choice_matches_part`."""
    counts, depth = {'total': 0, 'in_choice': 0}, [0]
    real_apply, real_match = conditions.scope_applies, conditions._choice_matches_part

    def wrapped_match(*args, **kwargs):
        depth[0] += 1
        try:
            return real_match(*args, **kwargs)
        finally:
            depth[0] -= 1

    def wrapped_apply(*args, **kwargs):
        counts['total'] += 1
        if depth[0]:
            counts['in_choice'] += 1
        return real_apply(*args, **kwargs)

    monkeypatch.setattr(conditions, '_choice_matches_part', wrapped_match)
    monkeypatch.setattr(conditions, 'scope_applies', wrapped_apply)
    return counts


def _many_equivalent_clinics(n_equiv, *, shared=True):
    clinics = [CLINIC] + [uid(f'equiv-clinic-{i}') for i in range(1, n_equiv + 1)]
    data = places([(7, clinics[0], ROOM, 'day'), (8, clinics[0], ROOM, 'day')], skill_at=clinics[0])
    if shared:
        data['types'][uid('day')]['definition']['allow_shared_services'] = True
    for clinic in clinics[1:]:
        data['services'][clinic] = {**data['services'][CLINIC], 'id': clinic, 'name': f'Synthetic clinic {clinic}'}
        data['eligibilities'] += [{**row, 'id': uid(f'el-eq-{clinic}'), 'service_id': clinic}
                                  for row in data['eligibilities'] if row['service_id'] == CLINIC]
    return data, clinics


def test_shared_equivalent_clinics_count_each_stays_bounded(monkeypatch):
    """14 and 20 equivalent clinics under shared services expand in O(1) choice steps instead of 2^k subsets."""
    observed = {}
    for n_equiv in (14, 20):
        data, clinics = _many_equivalent_clinics(n_equiv, shared=True)
        where = both(any_of('service_ids', *clinics), any_of('date_set_ids', uid('early'), uid('late'), count='each'))
        policy = skilled((2, 2, 5), where, until=FRIDAY)
        counts = _count_choice_scope_calls(monkeypatch)
        result = checked(data, policy)
        assert result['quota_report']['complete']
        observed[n_equiv] = dict(counts)
        found = by_choice(data, policy)
        for day_set in (uid('early'), uid('late')):
            alone = by_choice(data, skilled((2, 2, 5), both(any_of('service_ids', *clinics), any_of('date_set_ids', day_set)), until=FRIDAY))
            assert found.get((day_set,), []) == alone.get((), [])
    # Equivalent clinics collapse by choice tokens: 20 clinics takes no more choice checks than 14.
    assert observed[14]['in_choice'] < 100
    assert observed[20]['in_choice'] == observed[14]['in_choice']
    assert observed[20]['total'] < 2000


def test_shared_choice_all_of_and_same_day_partitioning_stay_exact_and_bounded():
    """Choice-level token partitioning finds multi-clinic `all` subsets when shared and stays O(1) for 20 clinics."""
    import json
    from urllib.parse import quote

    data, clinics = _many_equivalent_clinics(20, shared=True)
    [person] = data['people']
    start = datetime.combine(FIRST + timedelta(days=7), time(), timezone.utc)
    end = start + timedelta(days=1)
    equiv_group = tuple(clinics[1:])
    duty = {'id': 'quota-subject-context', '_quota_subject_context': True, 'assignment_type_id': uid('day'),
            'location_id': ROOM, 'service_ids': (equiv_group[0],), 'start': start, 'end': end}

    # Same-day failing `any` over 20 equivalent clinics that does NOT include equiv_group: collapses to 1 rep.
    miss_choice = quote(json.dumps(both(any_of('date_set_ids', uid('early')), any_of('service_ids', clinics[0])), sort_keys=True), safe='')
    budget = [500]
    assert conditions._choice_matches_part(data, miss_choice, person, start, end, duty,
                                           ((uid('day'),), (ROOM,), (equiv_group,), True, 12), budget=budget) is False
    assert 500 - budget[0] < 20

    # `all` of two clinics inside the 20-clinic class: succeeds when shared=True, fails when shared=False.
    pair_choice = quote(json.dumps(both(any_of('date_set_ids', uid('early')),
                                        {'field': 'service_ids', 'op': 'all', 'values': [equiv_group[1], equiv_group[2]]}), sort_keys=True), safe='')
    budget_shared = [500]
    assert conditions._choice_matches_part(data, pair_choice, person, start, end, duty,
                                           ((uid('day'),), (ROOM,), (equiv_group,), True, 12), budget=budget_shared) is True
    assert 500 - budget_shared[0] < 30
    budget_single = [500]
    assert conditions._choice_matches_part(data, pair_choice, person, start, end, duty,
                                           ((uid('day'),), (ROOM,), (equiv_group,), False, 12), budget=budget_single) is False
    assert 500 - budget_single[0] < 20


def test_non_shared_multi_choice_avoids_cubic_expansion(monkeypatch):
    """Non-shared `(type, location, service)` choices stay O(1) on equivalent records and linear across independent fields."""
    import json
    from urllib.parse import quote

    counts_by_size = {}
    for n in (12, 20):
        types = [uid('day')] + [uid(f'ns-type-{i}') for i in range(1, n)]
        rooms = [ROOM] + [uid(f'ns-room-{i}') for i in range(1, n)]
        clinics = [CLINIC] + [uid(f'ns-clinic-{i}') for i in range(1, n)]
        data = places([(7, clinics[0], rooms[0], 'day'), (8, clinics[0], rooms[0], 'day')], skill_at=clinics[0])
        for tid in types[1:]:
            data['types'][tid] = {**data['types'][uid('day')], 'id': tid, 'name': f'Type {tid}'}
        for lid in rooms[1:]:
            data['locations'][lid] = {**data['locations'][ROOM], 'id': lid, 'name': f'Room {lid}'}
        for sid in clinics[1:]:
            data['services'][sid] = {**data['services'][CLINIC], 'id': sid, 'name': f'Clinic {sid}'}
            data['eligibilities'] += [{**row, 'id': uid(f'el-ns-{sid}'), 'service_id': sid}
                                      for row in data['eligibilities'] if row['service_id'] == CLINIC]
        where = both(any_of('assignment_type_ids', *types), any_of('location_ids', *rooms),
                     any_of('service_ids', *clinics), any_of('date_set_ids', uid('early'), uid('late'), count='each'))
        policy = skilled((2, 2, 5), where, until=FRIDAY)
        counts = _count_choice_scope_calls(monkeypatch)
        assert checked(data, policy)['quota_report']['complete']
        counts_by_size[n] = dict(counts)

    assert counts_by_size[12]['in_choice'] < 50
    assert counts_by_size[20]['in_choice'] == counts_by_size[12]['in_choice']

    # Direct factored conjunction across 10 distinct token classes on each of (type, location, service):
    # linear O(|T| + |L| + |S|), never cubic |T| * |L| * |S| = 1000.
    n = 10
    types = tuple(uid(f'fact-type-{i}') for i in range(n))
    rooms = tuple(uid(f'fact-room-{i}') for i in range(n))
    clinics = tuple(uid(f'fact-clinic-{i}') for i in range(n))
    data = places([(7, CLINIC, ROOM, 'day')], skill_at=CLINIC)
    for tid in types:
        data['types'][tid] = {**data['types'][uid('day')], 'id': tid, 'name': f'Type {tid}'}
    for lid in rooms:
        data['locations'][lid] = {**data['locations'][ROOM], 'id': lid, 'name': f'Room {lid}'}
    for sid in clinics:
        data['services'][sid] = {**data['services'][CLINIC], 'id': sid, 'name': f'Clinic {sid}'}
    [person] = data['people']
    start = datetime.combine(FIRST + timedelta(days=7), time(), timezone.utc)
    end = start + timedelta(days=1)
    duty = {'id': 'quota-subject-context', '_quota_subject_context': True, 'assignment_type_id': types[0],
            'location_id': rooms[0], 'service_ids': (clinics[0],), 'start': start, 'end': end}
    # Every candidate gets its own token via `none` on the first n-1 and `any` on the last one.
    tree = both(
        *[none_of('assignment_type_ids', tid) for tid in types[:-1]],
        *[none_of('location_ids', lid) for lid in rooms[:-1]],
        *[none_of('service_ids', sid) for sid in clinics[:-1]],
    )
    choice = quote(json.dumps(tree, sort_keys=True), safe='')
    budget = [500]
    assert conditions._choice_matches_part(data, choice, person, start, end, duty,
                                           (types, rooms, (clinics,), False, 1), budget=budget) is True
    assert 500 - budget[0] < 60  # linear (~40 steps), far below cubic 10*10*10 = 1000


def test_choice_matches_part_fails_closed_when_budget_exhausted(monkeypatch):
    """Exhausting the step budget inside `_choice_matches_part` raises ScopeContextLimit instead of unbounded work."""
    import json
    from urllib.parse import quote

    data, clinics = _many_equivalent_clinics(12, shared=True)
    [person] = data['people']
    start = datetime.combine(FIRST + timedelta(days=7), time(), timezone.utc)
    end = start + timedelta(days=1)
    equiv_group = tuple(clinics[1:])
    duty = {'id': 'quota-subject-context', '_quota_subject_context': True, 'assignment_type_id': uid('day'),
            'location_id': ROOM, 'service_ids': (equiv_group[0],), 'start': start, 'end': end}
    # Require 10 distinct clinics in a shared class, which needs many subset steps.
    hard_choice = quote(json.dumps(both(*(any_of('service_ids', sid) for sid in equiv_group[:10])), sort_keys=True), safe='')

    with pytest.raises(conditions.ScopeContextLimit):
        conditions._choice_matches_part(data, hard_choice, person, start, end, duty,
                                        ((uid('day'),), (ROOM,), (equiv_group,), True, 12), budget=[5])

    # Default budget fallback respects SCOPE_CONTEXT_BUDGET too.
    monkeypatch.setattr(conditions, 'SCOPE_CONTEXT_BUDGET', 3)
    with pytest.raises(conditions.ScopeContextLimit):
        conditions._choice_matches_part(data, hard_choice, person, start, end, duty,
                                        ((uid('day'),), (ROOM,), (equiv_group,), True, 12))

    # End-to-end quota report fails closed with QUOTA_SCOPE_LIMIT when the report budget runs out.
    where = both(*(any_of('service_ids', sid) for sid in equiv_group[:8]),
                 any_of('date_set_ids', uid('early'), uid('late'), count='each'))
    assert Conditions.model_validate(where)
    policy = skilled((2, 2, 5), where, until=FRIDAY)
    monkeypatch.setattr(conditions, 'SCOPE_CONTEXT_BUDGET', 20)
    from packages.domain import quotas
    monkeypatch.setattr(quotas, 'MAX_SUBJECT_CONTEXTS', 20)
    result = checked(data, policy)
    assert result['quota_report']['complete'] is False
    assert any(f['code'] == 'QUOTA_SCOPE_LIMIT' for f in result['findings'])
