"""A number that changes for somebody, by a judge that knows only the duties and which number each day has (#4930, #5044):

- a quota, and hours or duties a week where a rank changes: the number of the last work in a week counts all work there that has
  a number, one that held only before counts its own;
- hours or duties a week where only the dates of lines differ, as they always did: a number of their own counts all work of a week
  anchored by a duty with some of its days (for hours, touching the week; for duties, starting in it per #5097), the number for everybody its own days;
- a run of days or weekends: a number of their own with a date counts all of it, that of a rank ends with it;
- a duty of a quota belongs to the day it starts, its hours to the days on which they are worked: a night can be the last work of
  two numbers. For hours or duties a week and for runs it is work on both sides of a midnight."""
import random
from datetime import date, timedelta

import pytest

from packages.contracts.schemas import PolicyDefinition
from packages.domain.conditions import active_rules
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as basic
from packages.domain.rota_summary import fix_list_context, rota_summary
from packages.domain.rule_map import adjusted_rules
from packages.domain.validation import evaluate, finding_observations
from tests.rota_strategies import DEPARTMENT, RANK, policy, uid
from tests.test_changes_inside_a_duty import TIMES, scheduled, world
from tests.test_client_shared_quota_period import own_rule
from tests.test_dated_person_quota import P, on, rota
from tests.test_lines_inside_a_week import catalogue
from tests.test_replaced_limits import CODES, DUTIES, OTHER_RANK, all_of, one_of

MONDAY = date(2027, 6, 14)
RANKED = one_of('category_ids', RANK)
ME = one_of('person_ids', uid('p0'))
SPAN = {'starts_on': '2027-06-01', 'ends_on': '2027-08-01', 'comparison': 'maximum'}
KINDS = {  # the rule, its number field, a usual number, a higher one, a lower one
    'hours a week': ({'kind': 'max_hours', 'window': 'week'}, 'hours', 40, 60, 24),
    'duties a week': ({'kind': 'max_duties', 'window': 'week'}, 'maximum', 5, 7, 3),
    'days in a row': ({'kind': 'max_consecutive_days'}, 'maximum', 4, 8, 3),
    'weekends in a row': ({'kind': 'max_consecutive_weekends'}, 'maximum', 1, 2, 1)}
WEEKS_AS_QUOTA = ({'kind': 'block_quota', **SPAN, 'metric': 'scheduled_hours', 'window_alignment': 'calendar_week'}, 'amount', 40, 60, 24)


def weekly(kind, duties, touched, number, own, last):
    """The same for a week. `last`: whether the number of the last work counts all of it; otherwise those in `own` always do."""
    quota, hours, broken = 'quota' in kind, kind.startswith('hours'), set()
    alone = None in map(number, range(-7, 28))  # one limit for a rank with nothing before or after it reads a duty by its start
    for monday in range(-7, 28, 7):
        days = range(monday, monday + 7)
        amount = {duty: max(0, min(duty[1], (monday + 7) * 24) - max(duty[0], monday * 24)) if hours else int(duty[0] // 24 in days) for duty in duties}
        of = {duty: ({number(duty[0] // 24)} if quota and (alone or not hours) else {number(day) for day in touched[duty] if day in days}) - {None} for duty in duties if amount[duty]}
        work = [duty for duty in of if of[duty]]
        for n in {n for duty in work for n in of[duty]} | set(own):
            its_own = [duty for duty in work if n in of[duty]]
            if last:
                is_last = bool(work and n in of[max(work, key=lambda duty: duty[not quota])])
                if quota and hours and not alone and not is_last:
                    total = sum(max(0, min(duty[1], (day + 1) * 24) - max(duty[0], day * 24))
                                for duty in work for day in days if number(day) == n)
                    broken |= {(monday + 6, n)} if total > n else set()
                    continue
                counted = work if is_last else its_own
            elif n in own:  # hours: any duty touching the week; duties: any duty starting in the week (#5097)
                anchors = (duty for duty in duties if set(touched[duty]) & set(days)) if hours else of
                counted = list(of) if any(number(day) == n for duty in anchors for day in touched[duty]) else []
            else:
                counted = its_own
            broken |= {(monday + 6, n)} if sum(amount[duty] for duty in counted) > n else set()
    return broken


def judge(kind, work, number, own=(), ranks=(), last=False):
    """{(last day of the week or run, number broken)}. `number(day)`: the number of that day, None without one. `own`: the numbers
    of somebody's own with dates. `ranks`: those of a rank; it ends a run with it, at that midnight, and counts its own."""
    duties = [(day * 24 + TIMES[time][0], day * 24 + TIMES[time][1]) for day, time, *_ in work]
    touched = {duty: range(duty[0] // 24, (duty[1] - 1) // 24 + 1) for duty in duties}
    if 'week' in kind and 'weekend' not in kind:
        return weekly(kind, duties, touched, number, own, last or 'quota' in kind)
    broken = set()
    for n in {number(day) for days in touched.values() for day in days} - {None}:
        def counted(first, last, whole, *, n=n):
            return duties if n in whole else [duty for duty in duties if any(number(day) == n for day in touched[duty] if first <= day < last)]
        worked = {day for duty in counted(-99, 99, set(own) - set(ranks)) for day in touched[duty]}
        step, units = (1, worked) if 'days' in kind else (7, {day - (day - 4) % 7 for day in worked if day % 7 in (4, 5)})  # Friday and Saturday
        for last in units:
            run = [last]
            while run[-1] - step in units:
                run.append(run[-1] - step)
            where = {unit + more for unit in (run[:1] if n in ranks else run) for more in range(1 if step == 1 else 2)} & worked
            if n not in ranks:  # a duty with some hours of it has the number on both its days
                where = {day for duty in duties if where & set(touched[duty]) for day in touched[duty]}
            if len(run) > n and any(number(day) == n for day in where):
                broken.add((last + (0 if step == 1 else 1), n))
    return broken


def named(data, who='p0'):
    found = set()
    for row in finding_observations(evaluate(data)):
        if row['code'] in CODES and row['severity'] == 'error' and row['person_id'] == uid(who):
            detail, last = row['detail'], date.fromisoformat(row['end'][:10]) - timedelta(days=1)
            found.add(((last - MONDAY).days, next(detail[key] for key in ('amount', 'maximum', 'hours') if key in detail)))
    return found


def written(how, rule, field, first, second, day):
    """The number `first` until this day and `second` from it, for p0. (the limits, what changes for the person). None: no number."""
    on = (MONDAY + timedelta(days=day)).isoformat()
    if None in (first, second):  # a limit for one rank alone: it ends or begins with that rank
        number, rank = (first, RANKED) if second is None else (second, one_of('category_ids', OTHER_RANK))
        limit = [policy('own', {**rule, field: number}, all_of(rank))] if how == 'two rules' else catalogue(rule, field, ('own', number, all_of(rank), {}))
        return limit, [('p0', 'rank', day)]
    if how == 'lines with a date':
        return catalogue(rule, field, ('general', first, None, {}), ('own', second, all_of(ME), {'starts_on': on})), []
    if how == 'lines with an end':
        return catalogue(rule, field, ('general', second, None, {}), ('own', first, all_of(ME), {'ends_on': on})), []
    if how == 'a rank':
        return catalogue(rule, field, ('general', second, None, {}), ('own', first, all_of(RANKED), {})), [('p0', 'rank', day)]
    general = policy('general', {**rule, field: first})
    if how == 'an older rule':
        general['definition']['per_person'] = [{'person_id': uid('p0'), 'amount': second, 'starts_on': on}]
        return [general], []
    return [general, {**policy('own', {**rule, field: second}, all_of(ME), overrides=[general['id']]), 'starts_on': on}], []


def readings(how, first, second):
    """What the judge must know of the two numbers: which one is somebody's own by a date, and which is a rank's."""
    if None in (first, second):
        return {'ranks': {first, second}, 'last': True}
    if how == 'a rank':
        return {'own': {first}, 'ranks': {first}, 'last': True}
    return {'own': {first if how == 'lines with an end' else second}}


HOW = ['lines with a date', 'lines with an end', 'a rank', 'an older rule', 'two rules']
FULL = [(day, 'day', 'elsewhere', ('p0',)) for day in range(5)] + [(6, 'night', 'elsewhere', ('p0',))] + [(day, 'day', 'elsewhere', ('p0',)) for day in range(8, 13)]


@pytest.mark.parametrize('how', HOW)
@pytest.mark.parametrize('move', ['raised', 'lowered', 'ended', 'begun'])
@pytest.mark.parametrize('kind', KINDS)
def test_a_midnight_inside_a_night_divides_between_the_old_number_and_the_new(kind, move, how):
    """Work on every day, and a night over the midnight at which the number is raised, lowered, ends or begins."""
    rule, field, usual, higher, lower = KINDS[kind]
    first, second = {'raised': (usual, higher), 'lowered': (higher, lower), 'ended': (lower, None), 'begun': (None, lower)}[move]
    day = 12 if kind == 'weekends in a row' else 7  # the midnight inside the second weekend, or between two weeks
    work = [(d, 'night' if d == day - 1 else 'day', *rest) for d, _, *rest in [(d, None, 'elsewhere', ('p0',)) for d in range(14) if d != day]]
    limits, changes = written(how, rule, field, first, second, day)
    want = judge(kind, work, lambda d: first if d < day else second, **readings(how, first, second))
    assert want or move == 'raised' or kind == 'weekends in a row' and move in ('lowered', 'begun')
    assert named(world(work, limits, changes)) == want


@pytest.mark.parametrize('how', HOW)
@pytest.mark.parametrize('kind,work,change,first,second', [
    ('days in a row', range(5), 4, 3, 8),  # four days under "at most three", the fifth under eight
    ('weekends in a row', (4, 11, 18), 18, 1, 4),  # two weekends under "at most one", the third under four
    ('hours a week', range(6), 5, 24, 60), ('duties a week', range(6), 5, 3, 9),
], ids=['days', 'weekends', 'hours', 'duties'])
def test_a_breach_from_the_days_the_old_number_held_stays_named_when_a_looser_one_follows(kind, work, change, first, second, how):
    rule, field, *_ = KINDS[kind]
    limits, changes = written(how, rule, field, first, second, change)
    work = [(day, 'day', 'elsewhere', ('p0',)) for day in work]
    want = judge(kind, work, lambda day: first if day < change else second, **readings(how, first, second))
    assert first in {number for _, number in want}
    assert named(world(work, limits, changes)) == want


@pytest.mark.parametrize('how', HOW)
def test_drawn_numbers_agree_with_the_judge(how):
    rng, broken = random.Random(how), 0
    for _ in range(120):
        kind = rng.choice([*KINDS, 'hours a week, as a quota'])
        rule, field, usual, higher, lower = KINDS.get(kind, WEEKS_AS_QUOTA)
        first, second = rng.choice([(usual, higher), (higher, lower), (usual, lower), (lower, usual), (lower, None), (None, usual)])
        day = rng.randrange(1, 14)
        work = [(d, rng.choice(['day', 'day', 'evening', 'night']), 'elsewhere', ('p0',)) for d in range(14) if rng.random() < .8]
        if first == second or not work:
            continue
        limits, changes = written(how, rule, field, first, second, day)
        want, found = judge(kind, work, lambda d, *, first=first, day=day, second=second: first if d < day else second, **readings(how, first, second)), named(world(work, limits, changes))
        assert found == want, (kind, first, second, day, work)
        broken += bool(want)
    assert broken > 30


@pytest.mark.parametrize('engine', [basic, cp_sat], ids=['basic', 'cp_sat'])
@pytest.mark.parametrize('how', HOW)
def test_a_raised_week_is_not_held_down_by_the_night_before_it(how, engine):
    """Forty hours a week, sixty from Monday: a night from Sunday and five more days are 48 hours of the raised week. Only a line
    of their own that ends that Monday still holds with its night, and then for all of that week: it is a limit for safety."""
    work = [(6, 'night', 'elsewhere', ('p0',))] + [(day, 'day', 'elsewhere', ('p0',)) for day in range(8, 13)]
    limits, changes = written(how, *KINDS['hours a week'][:2], 40, 60, 7)
    held = how == 'lines with an end'
    assert named(world(work, limits, changes)) == ({(13, 40.0)} if held else set())
    if how != 'a rank':  # nobody may work over a change of their rank
        assert scheduled(engine, work, limits, changes)[0] == (5 if held else 6)


def rest(how, first, second, day):
    """Hours of rest: `first` until this day, `second` from it, for p0."""
    on, other = (MONDAY + timedelta(days=day)).isoformat(), one_of('category_ids', OTHER_RANK)
    if how == 'two rules for two ranks':
        return [policy(f'rest {hours}', {'kind': 'min_rest', 'hours': hours}, all_of(rank)) for hours, rank in ((first, RANKED), (second, other))], [('p0', 'rank', day)]
    if how == 'a rule that replaces another':
        general = policy('general', {'kind': 'min_rest', 'hours': first})
        return [general, {**policy('own', {'kind': 'min_rest', 'hours': second}, all_of(ME), overrides=[general['id']]), 'starts_on': on}], []
    rows, changes = {'lines with a date': ([(first, None, {}), (second, ME, {'starts_on': on})], []),
                     'lines for two ranks': ([(first, RANKED, {}), (second, other, {})], [('p0', 'rank', day)])}[how]
    definition = PolicyDefinition.model_validate({'rule': {
        'kind': 'catalogue', 'id': 'duty_spacing', 'catalogue_version': 2, 'on': True, 'settings': {}, 'lines': [
            {'id': uid(f'line {n}'), 'numbers': {'min': {'value': hours, 'level': 'mandatory'}}, 'settings': {'min_rest': {}},
             **({'who': {'match': 'all', 'conditions': [who]}} if who else {}), **more} for n, (hours, who, more) in enumerate(rows)],
    }}, context={'historical': True}).model_dump(mode='json')
    return [{'id': uid('rule'), 'name': 'Synthetic rest', 'kind': 'catalogue', 'department_id': DEPARTMENT, 'status': 'active', 'active': True,
             'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': definition}], changes


@pytest.mark.parametrize('first,second', [(11, 14), (14, 11)], ids=['more rest from Monday', 'less rest from Monday'])
@pytest.mark.parametrize('how', ['lines with a date', 'lines for two ranks', 'two rules for two ranks', 'a rule that replaces another'])
def test_a_rest_over_the_change_needs_both_numbers_as_before(how, first, second):
    """Twelve hours between the night into Monday and the next one: under neither order is the stricter fourteen given up."""
    limits, changes = rest(how, first, second, 7)
    work = [(6, 'night', 'elsewhere', ('p0',)), (7, 'night', 'elsewhere', ('p0',))]
    found = {row['detail']['required_hours'] for row in evaluate(world(work, limits, changes))['findings'] if row['code'] == 'MIN_REST' and row['severity'] == 'error'}
    assert found == {14}


@pytest.mark.parametrize('form', ['lines', 'older rows', 'two rules', 'replaced for a clinic'])
def test_a_rule_read_on_both_lists_says_the_same_when_the_lists_are_the_same(form):
    """An open draft reads a changed entry's rules twice under one id (`_on_both_lists`). With nothing changed the readings agree."""
    rng, broken = random.Random(form), 0
    for _ in range(30):
        kind = rng.choice([*KINDS, 'hours a week, as a quota'])
        rule, field, usual, higher, lower = KINDS.get(kind, WEEKS_AS_QUOTA)
        day, work = rng.randrange(2, 13), [(d, rng.choice(['day', 'evening', 'night']), rng.choice(['own', 'elsewhere', 'elsewhere']), ('p0',))
                                           for d in range(14) if rng.random() < .8]
        if form == 'replaced for a clinic':
            general = policy('general', {**rule, field: lower}, all_of(RANKED))
            clinic = DUTIES['a clinic']['conditions']['conditions']
            limits, changes = [general, policy('clinic', {**rule, field: higher}, all_of(*clinic), overrides=[general['id']])], [('p0', 'rank', day)]
        else:
            limits, changes = written({'lines': 'a rank', 'older rows': 'an older rule'}.get(form, form), rule, field, usual, lower, day)
        once = world(work, limits, changes)
        lists = {name: once[name] for name in ('categories', 'capabilities', 'programmes', 'locations', 'cohorts', 'rotation_types', 'date_sets') if name in once}
        twice = {**once, 'policies': [{**limit, '_todays_lists': True} for limit in limits], '_current_safety_scope_inputs': lists}
        assert named(twice) == named(once), (kind, day, work)
        broken += bool(named(once))
    assert broken > 8


@pytest.mark.parametrize('kind', ['hours a week', 'duties a week', 'days in a row'])
def test_a_replaced_limit_counts_by_todays_places_in_an_open_draft(kind):
    """Since the draft was made the room was moved into the building the limit names: the work there counts today, as in a draft made now."""
    rule, field, _, higher, lower = KINDS[kind]
    building = uid('building')
    general = policy('general', {**rule, field: lower}, all_of(one_of('location_ids', building)))
    limits = [general, policy('clinic', {**rule, field: higher}, all_of(one_of('location_ids', building), *DUTIES['a clinic']['conditions']['conditions']),
                              overrides=[general['id']])]
    data = world([(day, 'day', 'elsewhere', ('p0',)) for day in range(5)], limits)
    room = next(iter(data['locations'].values()))
    data['locations'][building] = {**room, 'id': building, 'name': 'Synthetic building'}
    today = {**data['locations'], room['id']: {**room, 'parent_id': building}}
    draft = {**data, 'policies': [{**limit, '_todays_lists': True} for limit in limits], '_current_safety_scope_inputs': {'locations': today}}
    assert named(data) == set() and named(draft) == named({**data, 'locations': today}) != set()


@pytest.mark.parametrize('general,group', [('mandatory', 'mandatory'), ('mandatory', 'medium'), ('medium', 'mandatory')])
def test_accepting_one_broken_number_of_a_week_never_lets_the_other_through(general, group):
    """40 hours for everyone, 8 for a rank, and the rank changes on Thursday: both share the week while an advice never adds
    to a must. It shows one line, a must before an advice, and the other number beneath it. Every way to accept something
    judges each number by itself."""
    rule, field, usual, _, _ = WEEKS_AS_QUOTA
    lower = 8
    limits = catalogue(rule, field, ('all', usual, None, {}), ('rank', lower, all_of(RANKED), {}))
    limits[0]['definition']['exception_allowed'] = True
    for line, level in zip(limits[0]['definition']['rule']['lines'], (general, group), strict=True):
        line['numbers']['max']['level'] = level
    musts = {number for number, level in ((usual, general), (lower, group)) if level == 'mandatory'}

    def week(days, reasons=0, **more):
        data = {**world([(day, 'day', 'elsewhere', ('p0',)) for day in range(days)], limits, [('p0', 'rank', 3)]), **more}
        for shift in data['shifts'][:reasons]:
            shift['participants'][0]['override_reason'] = 'Synthetic reason'
        return data

    def broken(data):
        return {row['detail']['amount'] for row in finding_observations(evaluate(data)) if row['code'] == 'QUOTA_ABOVE_MAXIMUM' and row['severity'] == 'error'}

    def causes(data, accepted=()):
        return [cause for cause in rota_summary({**evaluate(data), 'fix_list_context': fix_list_context(data)}, accepted_issues=list(accepted))['fix_list']['causes']
                if cause['level'] == 'must' and any(row['code'] == 'QUOTA_ABOVE_MAXIMUM' for row in cause['evidence'])]

    # Nothing accepted: both are named, and the line on top is a must.
    [shown] = [row for row in evaluate(week(6))['findings'] if row['code'] == 'QUOTA_ABOVE_MAXIMUM']
    assert shown['severity'] == 'error' and broken(week(6)) == musts
    # A stored reason leaves its own duty out, and what is left still counts against each number.
    assert broken(week(7, reasons=1)) == musts and broken(week(6, reasons=1)) == musts - {usual}
    # The lower number is accepted in the Fix list; more work then breaks the higher one too: the reason no longer stands.
    before = causes(week(5))
    assert bool(before) == (group == 'mandatory')
    accepted = [{'key': key, 'cause_id': cause['id'], 'evidence_hash': cause['evidence_hash'], 'reason': 'Synthetic reason'}
                for cause in before for key in cause['finding_keys']]
    assert all(cause['acknowledgement'] for cause in causes(week(5), accepted))
    [after] = causes(week(6), accepted)
    assert not after['acknowledgement'] and {row['detail']['amount'] for row in after['evidence']} == {usual, lower}


@pytest.mark.parametrize('changed', [1, 3, 6])
def test_a_number_changed_for_two_days_has_its_own_row(changed):
    """Two duties a week for everyone and five for one person from Wednesday, changed for Thursday and Friday of this rota:
    each number has its row for the week, the one of the last work with all of it, and none is listed for a week in which it holds on no day."""
    limits = own_rule('duties', 'week', 2, 5, [(2, None)])
    entry = {'id': uid('change'), 'policy_id': limits['id'], 'line_id': uid('own0'), 'number': 'max', 'mode': 'set', 'amount': changed, 'person_id': None,
             'starts_on': on(3), 'ends_on': on(5)}
    result = evaluate({**rota(None, [0, 2, 3, 4]), 'policies': [adjusted_rules(limits, [entry])]})
    rows = [row for row in result['quota_report']['rows'] if row['person_id'] == P]
    assert {(row['starts_on'], row['amount'], row['actual']) for row in rows if row['actual']} == {(on(0), 2, 1), (on(0), 5, 1), (on(0), changed, 4)}
    assert sorted(row['starts_on'] for row in rows if row['amount'] == changed) == [on(0)]
    broken = {row['detail']['amount'] for row in finding_observations(result) if row['code'] == 'QUOTA_ABOVE_MAXIMUM' and row['person_id'] == P}
    assert broken == {row['amount'] for row in rows if row['status'] == 'above_maximum'} == {changed} - {6}


@pytest.mark.parametrize('how', ['two rules', 'an older rule', 'lines with a date'])
@pytest.mark.parametrize('kind', ['hours a week', 'hours a week, as a quota'])
def test_only_a_date_near_the_work_parts_two_numbers(kind, how):
    """A number of their own from a day of the rota on is read beside everybody's in a quota; one that began a year before is read
    as if there were nothing beside it. So is every number of hours a week, where a date changes nothing in how each counts."""
    rule, field, usual, higher, _ = KINDS.get(kind, WEEKS_AS_QUOTA)
    marks = {}
    for when, day in {'in the rota': 7, 'long before': -365}.items():
        limits, _ = written(how, rule, field, usual, higher, day)
        data = world(FULL, limits, [])
        marks[when] = [{key for key in ('_counted_scope', '_lines_together') if key in copy} for copy in active_rules(data)]
    assert any(marks['in the rota']) == ('quota' in kind) and not any(marks['long before'])
