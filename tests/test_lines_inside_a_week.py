"""Two lines of one rule for the same person that meet inside a week, a month or a run of days (#5044).

On each day one number holds for a person, the most specific one. The number that holds on the last day of work in a week or
month counts all work there that has a number; one that held only before counts the work done while it held. So counts every
quota. Hours and duties a week count so where a rank, skill or programme changes, beside what each number counts alone; where only
dates of lines differ they count as they always did. Runs of days, and everything else, are judged as two rules of which one
replaces the other judge them."""
from datetime import date, datetime, timedelta

import pytest

from packages.contracts.schemas import PolicyDefinition
from packages.domain.conditions import active_rules
from packages.domain.validation import evaluate, finding_observations
from tests.rota_strategies import DEPARTMENT, uid
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as basic
from tests.test_replaced_limits import CODES, DUTIES, KINDS, OTHER_RANK, PEOPLE, all_of, one_of, placed, rota, written

ENTRY = {'max_consecutive_days': 'days_in_a_row', 'max_consecutive_weekends': 'weekends_in_a_row'}
THURSDAY = '2027-06-17'
REPEATED = {'kind': 'block_quota', 'comparison': 'maximum', 'starts_on': '2027-06-01', 'repeat': True}  # as the rule editor writes it: with a first day on each line
KINDS = {**KINDS, 'hours in every calendar week': ({**REPEATED, 'metric': 'scheduled_hours', 'window_alignment': 'calendar_week'}, 'amount', 40, 48, 24),
         'duties in every month': ({**REPEATED, 'metric': 'duties', 'window_alignment': 'calendar_month'}, 'amount', 5, 6, 3)}
SHORT = [kind for kind in KINDS if kind != 'weekends in a row']  # limits that a change inside one week can touch
WEEK_QUOTA = {'kind': 'block_quota', 'comparison': 'maximum', 'metric': 'scheduled_hours', 'starts_on': '2027-06-01', 'ends_on': '2027-08-01',
              'window_alignment': 'calendar_week'}


def catalogue(rule, field, *lines):
    """(name, number, who, more fields) for each line."""
    kind, settings = rule['kind'], {k: v for k, v in rule.items() if k != 'kind' and not (k == 'starts_on' and rule.get('repeat'))}
    rows = [{'id': uid(name), 'numbers': {'max': {'value': number, 'level': 'mandatory'}}, 'settings': {kind: settings},
             **({'who': who['conditions']} if who else {}), **({'starts_on': rule['starts_on']} if rule.get('repeat') else {}), **more} for name, number, who, more in lines]
    definition = PolicyDefinition.model_validate({'rule': {
        'kind': 'catalogue', 'id': ENTRY.get(kind, 'workload_limit'), 'catalogue_version': 2, 'on': True, 'settings': {}, 'lines': rows,
    }}, context={'historical': True}).model_dump(mode='json')
    return [{'id': uid('rule'), 'name': 'Synthetic limit', 'kind': 'catalogue', 'department_id': DEPARTMENT, 'status': 'active', 'active': True,
             'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': definition}]


def numbers(data):
    """The limits that errors name, as numbers."""
    return {next(row['detail'][key] for key in ('amount', 'maximum') if key in row['detail'])
            for row in evaluate(data)['findings'] if row['code'] in CODES and row['severity'] == 'error'}


def days(count, clinic='elsewhere'):
    return [(day, 'day', clinic) for day in range(count)]


@pytest.mark.parametrize('who', PEOPLE)
@pytest.mark.parametrize('kind', SHORT)
def test_more_from_thursday_holds_for_all_of_that_week(kind, who):
    """Everyone 40 hours a week (five duties, five days in a row), one person or group 48 from Thursday: six days are fine, seven
    are too many for the 48 and leave the 40, which three of them belong to, alone."""
    rule, field, general, looser, _ = KINDS[kind]
    limit = catalogue(rule, field, ('general', general, None, {}), ('own', looser, all_of(PEOPLE[who]), {'starts_on': THURSDAY}))
    assert numbers(rota(days(6), limit)) == set() and numbers(rota(days(7), limit)) == {looser}
    assert placed(rota(days(7), limit, placed=False)) == 6


@pytest.mark.parametrize('who', PEOPLE)
@pytest.mark.parametrize('kind', [kind for kind in SHORT if kind != 'days in a row'])
def test_less_from_thursday_holds_for_all_of_that_week(kind, who):
    """40 hours, 24 from Thursday: four days are 32 of 24. Without work from Thursday on the 24 say nothing."""
    rule, field, general, _, less = KINDS[kind]
    limit = catalogue(rule, field, ('general', general, None, {}), ('own', less, all_of(PEOPLE[who]), {'starts_on': THURSDAY}))
    assert numbers(rota(days(3), limit)) == set() and numbers(rota(days(4), limit)) == {less}
    assert placed(rota(days(5), limit, placed=False)) == 3


@pytest.mark.parametrize('kind', [kind for kind in SHORT if kind != 'days in a row'])
def test_everyones_number_still_stops_what_its_own_days_hold(kind):
    """Two duties for everyone and six for one person from Thursday: Monday to Wednesday are three of two, and four until then
    are no breach of the six."""
    rule, field, *_ = KINDS[kind]
    one = 8 if 'hours' in kind else 1
    limit = catalogue(rule, field, ('general', 2 * one, None, {}), ('own', 6 * one, all_of(PEOPLE['a person']), {'starts_on': THURSDAY}))
    assert numbers(rota(days(4), limit)) == {2 * one}
    assert numbers(rota(days(6)[1:], limit)) == set()


def test_a_fixed_block_of_dates_stays_a_period_by_itself():
    """Limits over one block of dates each, not in weeks or months: a neighbour's block never makes them longer. At most three
    duties from Monday to Wednesday and two from Thursday to Sunday are five in that week, whatever everyone's block is."""
    block = {'kind': 'block_quota', 'comparison': 'maximum', 'metric': 'duties'}
    own = all_of(PEOPLE['a person'])
    first, last = {'starts_on': '2027-06-14', 'ends_on': THURSDAY}, {'starts_on': THURSDAY, 'ends_on': '2027-06-21'}
    limit = catalogue(block, 'amount', ('general', 8, None, {'starts_on': '2027-06-01', 'ends_on': '2027-08-01'}),
                      ('first', 3, own, first), ('last', 2, own, last))
    assert numbers(rota(days(5), limit)) == set() and numbers(rota(days(6), limit)) == {2}
    assert placed(rota(days(7), limit, placed=False)) == 5
    rows = [{'settings': {'block_quota': {**{k: v for k, v in block.items() if k != 'kind'}, **dates}}, **dates} for dates in (first, last)]
    listed = catalogue(block, 'amount', ('first', 3, own, rows[0]), ('last', 2, own, rows[1]))
    assert numbers(rota(days(5), listed)) == set() and numbers(rota(days(6), listed)) == {2}


def held(data, what, late, day=THURSDAY):
    """Give p0 a rank, a skill or a programme only from Thursday (`day`) on, or only until then."""
    own = {'starts_on': day} if late else {'ends_on': day}
    row = {'id': uid('held'), 'person_id': uid('p0'), 'department_id': DEPARTMENT, 'active': True, 'starts_on': '2020-01-01', 'ends_on': '2028-01-01', **own}
    named = {'id': uid(what), 'name': f'Synthetic {what}', 'department_id': DEPARTMENT, 'starts_on': '2020-01-01', 'ends_on': None, 'active': True}
    if what == 'rank':
        [mine] = [m for m in data['memberships'] if m['person_id'] == uid('p0')]
        before, after = (OTHER_RANK, mine['category_id']) if late else (mine['category_id'], OTHER_RANK)
        data['memberships'] = [m for m in data['memberships'] if m is not mine] + [
            {**mine, 'id': uid('until'), 'ends_on': day, 'category_id': before}, {**mine, 'id': uid('from'), 'starts_on': day, 'category_id': after}]
    elif what == 'skill':
        data['capabilities'] = {**data['capabilities'], uid(what): named}
        data['grants'] = [*data['grants'], {**row, 'capability_id': uid(what), 'service_id': None, 'location_id': None, 'assignment_type_id': None, 'independent': True}]
    else:
        data['programmes'] = {uid(what): named}
        data['programme_memberships'] = [{**row, 'programme_id': uid(what)}]
    return data


HELD = {'rank': PEOPLE['a rank'], 'skill': one_of('capability_ids', uid('skill')), 'programme': one_of('programme_ids', uid('programme'))}


PERIODS = [kind for kind in KINDS if 'in a row' not in kind]
FIXED = [kind for kind in PERIODS if 'any' not in kind]  # the others also have seven days that end in the middle of a week


@pytest.mark.parametrize('late', [True, False], ids=['from Thursday', 'until Wednesday'])
@pytest.mark.parametrize('what', HELD)
@pytest.mark.parametrize('kind', ['hours a week', 'hours a month', 'duties in every month'])
def test_a_line_without_dates_for_people_who_change_inside_the_week(kind, what, late):
    """24 or 48 hours with the rank, skill or programme, 40 without: the number that somebody holds by it from Thursday on counts the
    whole week, like one with dates. Until Wednesday it counts those three days, and then everyone's 40 have the week."""
    rule, field, general, looser, less = KINDS[kind]
    for own, most in ((less, 3), (looser, 6)):
        last, allowed = (own, most) if late else (general, 5)
        limit = catalogue(rule, field, ('general', general, None, {}), ('own', own, all_of(HELD[what]), {}))
        assert numbers(held(rota(days(allowed), limit), what, late)) == set()
        assert numbers(held(rota(days(allowed + 1), limit), what, late)) == {last}
        assert placed(held(rota(days(allowed + 1), limit, placed=False), what, late)) == allowed


@pytest.mark.parametrize('older', [False, True], ids=['lines', 'older rows'])
@pytest.mark.parametrize('kind', PERIODS)
def test_of_two_ranks_the_last_one_counts_the_whole_week(kind, older):
    """Promoted on Thursday: what is worked after it is no breach of the first rank's number, all of the week counts for the second."""
    rule, field, *_ = KINDS[kind]
    one = 8 if 'hours' in kind else 1
    for first, then, count, found in ((3, 7, 7, set()), (2, 7, 4, {2}), (3, 6, 7, {6}), (3, 2, 3, set()), (3, 2, 4, {2})):
        limit = for_two_ranks(rule, field, first * one, then * one, older)
        assert numbers(held(rota(days(count), limit), 'rank', True)) == {number * one for number in found}, (first, then)
    limit = for_two_ranks(rule, field, 3 * one, 5 * one, older)
    assert placed(held(rota(days(7), limit, placed=False), 'rank', True)) == 5


def for_two_ranks(rule, field, first, then, older):
    """A line for each of two ranks and none for everyone, `then` for the one that comes second."""
    ranks = [one_of('category_ids', OTHER_RANK), PEOPLE['a rank']]
    if not older:
        return catalogue(rule, field, *((f'rank {n}', number, all_of(who), {}) for n, (who, number) in enumerate(zip(ranks, (first, then), strict=True))))
    limit = written(rule, field, first, then)[:1]
    limit[0]['definition'].update(listed_only=True, per_person=[
        {'category_ids': who['values'], 'amount': number} for who, number in zip(ranks, (first, then), strict=True)])
    return limit


@pytest.mark.parametrize('older', [False, True], ids=['lines', 'older rows'])
@pytest.mark.parametrize('late', [True, False], ids=['promoted into the looser one', 'into the stricter one'])
@pytest.mark.parametrize('kind', ['days in a row', 'weekends in a row'])
def test_each_rank_ends_a_run_with_it(kind, late, older):
    """The same as a number for everyone and a rule of its own for the second rank: each has the days it holds on."""
    rule, field, first, then, _ = KINDS[kind]
    weekends = kind == 'weekends in a row'
    day, work = ('2027-06-24', [(n, 'day', 'elsewhere') for n in (5, 12, 19, 26, 33)]) if weekends else (THURSDAY, days(7))
    if not weekends:  # three days before the change and four after it
        first, then = 2, 3
    limit, rules = for_two_ranks(rule, field, first, then, older), written(rule, field, first, then, all_of(PEOPLE['a rank']))
    broken = set()
    for count in range(2, len(work) + 1):
        found = [numbers(held(rota(work[:count], form), 'rank', late, day)) for form in (limit, rules)]
        assert found[0] == found[1], count
        broken |= found[0]
    assert broken
    placed_by = [[len(engine(held(rota(work, form, placed=False), 'rank', late, day), 6, deterministic=True)['additions']) for engine in (basic, cp_sat)]
                 for form in (limit, rules)]
    assert placed_by[0] == placed_by[1]


THIRD_RANK = uid('third-rank')
A, B, C = PEOPLE['a rank'], one_of('category_ids', OTHER_RANK), one_of('category_ids', THIRD_RANK)


def ranked(data, *stretches):
    """p0 holds these ranks one after the other, each from its day on."""
    [mine] = [m for m in data['memberships'] if m['person_id'] == uid('p0')]
    first = [f'2027-06-{14 + day}' for _, day in stretches]
    data['categories'][THIRD_RANK] = {**data['categories'][OTHER_RANK], 'id': THIRD_RANK}
    data['memberships'] = [m for m in data['memberships'] if m is not mine] + [
        {**mine, 'id': uid(f'stretch {n}'), 'category_id': who['values'][0], **({'starts_on': first[n]} if n else {}),
         **({'ends_on': first[n + 1]} if n + 1 < len(stretches) else {})} for n, (who, _) in enumerate(stretches)]
    return data


@pytest.mark.parametrize('form', ['lines', 'rules'])
@pytest.mark.parametrize('kind', FIXED)
@pytest.mark.parametrize('stretches,count,a,b', [
    # A again at the end of the week: its number counts all of it, the days of B in between too. B's counts its three days.
    ([(A, 0), (B, 2), (A, 5)], 7, 7, 3),
    # No work with C: B is the last one held at work, and has the whole week.
    ([(A, 0), (B, 3), (C, 6)], 6, 3, 6),
    ([(A, 0), (B, 3)], 6, 3, 6),
], ids=['A, B, A', 'A, B, C without work in C', 'A, B'])
def test_three_stretches_of_ranks_in_one_week(kind, form, stretches, count, a, b):
    """`a` and `b`: how many of the duties each number counts, so it allows exactly as many. The basic scheduler
    gives out the days in order: with A, B, A it stops where B would be the last one."""
    rule, field, *_ = KINDS[kind]
    one = 8 if 'hours' in kind else 1

    def limit(first, second):
        general = ('general', 20 * one, None, {})
        rows = [('A', first * one, all_of(A), {}), ('B', second * one, all_of(B), {}), ('C', 19 * one, all_of(C), {})]
        if form == 'lines':
            return catalogue(rule, field, general, *rows)
        return [written(rule, field, 20 * one, 1)[0], *(
            {**written(rule, field, 1, number, who)[1], 'id': uid(name), 'name': name} for name, number, who, _ in rows)]

    def most(rules):
        return len(cp_sat(ranked(rota(days(count), rules, placed=False), *stretches), 6, deterministic=True)['additions'])
    assert numbers(ranked(rota(days(count), limit(a, b)), *stretches)) == set()
    assert numbers(ranked(rota(days(count), limit(a - 1, b)), *stretches)) == {(a - 1) * one}
    assert numbers(ranked(rota(days(count), limit(a, b - 1)), *stretches)) == {(b - 1) * one}
    assert most(limit(a, b)) == count
    assert most(limit(a - 1, b)) == count - 1


@pytest.mark.parametrize('kind', FIXED)
@pytest.mark.parametrize('work,a,b', [
    # Nothing is worked after B: whoever holds A again at the weekend has not worked with it. B has the week, A its three days.
    ((0, 1, 2, 3, 4), 3, 5),
    # Sunday is worked with A again: A has the week, B the one day of its own.
    ((0, 1, 2, 3, 6), 5, 1),
], ids=['not worked again', 'worked again'])
def test_the_rank_of_the_last_day_worked_has_the_week(kind, work, a, b):
    """A until Wednesday, B on Thursday and Friday, A at the weekend. `a` and `b`: how many duties each number counts."""
    rule, field, *_ = KINDS[kind]
    one = 8 if 'hours' in kind else 1

    def week(first, second, placed=True):
        limit = catalogue(rule, field, ('A', first * one, all_of(A), {}), ('B', second * one, all_of(B), {}))
        return ranked(rota([(day, 'day', 'elsewhere') for day in work], limit, placed=placed), (A, 0), (B, 3), (A, 5))
    assert numbers(week(a, b)) == set()
    assert numbers(week(a - 1, b)) == {(a - 1) * one}
    assert numbers(week(a, b - 1)) == {(b - 1) * one}
    # Before Sunday is given out, Thursday is B's and all four duties count for it. The basic scheduler never goes back to it.
    assert [len(engine(week(a, b, placed=False), 6, deterministic=True)['additions']) for engine in (basic, cp_sat)] == [len(work) - (b == 1), len(work)]


@pytest.mark.parametrize('kind', ['max_hours', 'max_duties'])
def test_a_rolling_limit_takes_no_duty_that_the_check_allows(kind):
    """Any three days, one duty with the first rank and three with the next, from Tuesday. Where numbers follow each other, the
    limit of the days after one duty's start does not stand for that of the days before another's end (#4812)."""
    field, one = ('hours', 8) if kind == 'max_hours' else ('maximum', 1)

    def week(work, placed=True):
        limit = catalogue({'kind': kind, 'window': 'rolling', 'window_days': 3}, field, ('A', one, all_of(A), {}), ('B', 3 * one, all_of(B), {}))
        return ranked(rota([(day, 'day', 'elsewhere') for day in work], limit, placed=placed), (A, 0), (B, 1))
    assert numbers(week(range(5))) == set()
    assert placed(week(range(5), placed=False)) == 5


@pytest.mark.parametrize('kind', ['max_hours', 'max_duties'])
def test_a_rank_from_outside_the_seven_days_says_nothing_about_them(kind):
    """Any seven days, A until Wednesday and again from the next Monday, B between. Monday to Friday is worked: no seven days
    with work of the first A hold any of the second, so B has the forty hours and A its twenty-four."""
    field, one = ('hours', 8) if kind == 'max_hours' else ('maximum', 1)
    rule = {'kind': kind, 'window': 'rolling', 'window_days': 7}

    def week(first, second, placed=True):
        limit = catalogue(rule, field, ('A', first * one, all_of(A), {}), ('B', second * one, all_of(B), {}))
        return ranked(rota(days(5), limit, placed=placed), (A, 0), (B, 3), (A, 7))
    assert numbers(week(3, 5)) == set()
    assert numbers(week(2, 5)) == {2 * one} and numbers(week(3, 4)) == {4 * one}
    assert placed(week(3, 5, placed=False)) == 5


@pytest.mark.parametrize('kind', FIXED)
def test_a_number_of_their_own_after_a_rank_has_the_week(kind):
    """Everyone eight, B two from Wednesday, one person five from Saturday: B counts its two days, the five all of the week."""
    rule, field, *_ = KINDS[kind]
    one = 8 if 'hours' in kind else 1

    def week(rank, own):
        limit = catalogue(rule, field, ('general', 8 * one, None, {}), ('B', rank * one, all_of(B), {}),
                          ('own', own * one, all_of(PEOPLE['a person']), {'starts_on': '2027-06-19'}))
        return ranked(rota([(day, 'day', 'elsewhere') for day in (0, 1, 2, 3, 5)], limit), (A, 0), (B, 2))
    assert numbers(week(2, 5)) == set()
    assert numbers(week(1, 5)) == {one} and numbers(week(2, 4)) == {4 * one}


@pytest.mark.parametrize('kind', PERIODS)
def test_two_rules_for_two_ranks_that_do_not_replace_each_other_stay_apart(kind):
    """A known limit: nothing says that they belong together, so each counts the work done with its own rank."""
    rule, field, *_ = KINDS[kind]
    one = 8 if 'hours' in kind else 1
    limit = [{**written(rule, field, 1, number * one, all_of(who))[1], 'id': uid(name), 'name': name,
              'definition': {**written(rule, field, 1, number * one, all_of(who))[1]['definition'], 'overrides': []}} for name, number, who in (('A', 3, A), ('B', 4, B))]
    assert numbers(ranked(rota(days(7), limit), (A, 0), (B, 3))) == set()


def test_lines_for_people_who_never_change_count_as_before():
    """Names and tags hold always: nobody has two of these numbers in one week. One rank with a number is alone and counts its work only."""
    named = catalogue(WEEK_QUOTA, 'amount', ('general', 40, None, {}), ('own', 48, all_of(PEOPLE['a person']), {}))
    alone = catalogue(WEEK_QUOTA, 'amount', ('rank', 40, all_of(PEOPLE['a rank']), {}))
    assert not any('_counted_scope' in policy for policy in active_rules(named))
    assert numbers(held(rota(days(7), alone), 'rank', True)) == set()  # 32 hours with that rank, as before


def test_a_rank_without_a_number_keeps_its_work_out():
    """Lines for two ranks of three: work done with the third is nobody's, also in the week of the change."""
    limit = catalogue(WEEK_QUOTA, 'amount', ('a', 40, all_of(PEOPLE['a rank']), {}), ('b', 24, all_of(one_of('category_ids', uid('third rank'))), {}))
    assert numbers(held(rota(days(7), limit), 'rank', True)) == set()


@pytest.mark.parametrize('second', [False, True], ids=['only the rank', 'and the person'])
def test_a_person_before_a_rank_before_everyone(second):
    """Everyone 40, the rank 48, the person 24 from Thursday: in that week 24 counts all days, 48 three of them, 40 none."""
    rule, field = WEEK_QUOTA, 'amount'
    lines = [('general', 40, None, {}), ('rank', 48, all_of(PEOPLE['a rank']), {}), *([('own', 24, all_of(PEOPLE['a person']), {'starts_on': THURSDAY})] if second else [])]
    limit = catalogue(rule, field, *lines)
    assert numbers(rota(days(6), limit)) == ({24} if second else set())
    assert placed(rota(days(6), limit, placed=False)) == (3 if second else 6)


@pytest.mark.parametrize('looser', [True, False], ids=['looser', 'stricter'])
@pytest.mark.parametrize('dates', [{'starts_on': THURSDAY}, {'ends_on': THURSDAY}], ids=['from Thursday', 'until Wednesday'])
@pytest.mark.parametrize('kind', SHORT)
def test_two_lines_answer_like_two_rules(kind, dates, looser):
    """One difference stays in a quota: a rule until Wednesday counts, as it always did, all work of a week or month in which it holds."""
    rule, field, general, more, less = KINDS[kind]
    who, own = all_of(PEOPLE['a person']), more if looser else less
    lines = catalogue(rule, field, ('general', general, None, {}), ('own', own, who, dates))
    rules = written(rule, field, general, own, who, **dates)
    for count in range(3, 8):
        found = [numbers(rota(days(count), limit)) for limit in (lines, rules)]
        ended = rule['kind'] == 'block_quota' and 'ends_on' in dates
        duties = own // 8 if 'hours' in kind else own
        assert found[1] == found[0] | ({own} if ended and count > duties else set()), count
        by_engine = [[len(engine(rota(days(count), limit, placed=False), 6, deterministic=True)['additions']) for engine in (basic, cp_sat)]
                     for limit in (lines, rules)]
        # With such a rule: no more than its number, or nothing before Thursday, which the basic scheduler does not find.
        fewest = [min(most, duties) for most in by_engine[0]]
        assert by_engine[1] == ([fewest[0], max(fewest[1], count - 3)] if ended else by_engine[0]), count


@pytest.mark.parametrize('names', DUTIES)
def test_a_line_for_a_part_of_the_work_still_counts_only_that_part(names):
    """Beside the limit for everyone, which holds for all the work as before."""
    more = {key: value for key, value in DUTIES[names].items() if key == 'weekdays'} or {'where': DUTIES[names]['conditions']}
    limit = catalogue(WEEK_QUOTA, 'amount', ('general', 40, None, {}), ('own', 16, None, more))
    for policy in active_rules(limit):
        assert '_counted_scope' not in policy
    assert numbers(rota(days(6), limit)) == {40}


# Older rules: a person's own row with dates, and the entry it becomes.

def rows(*own):
    [limit] = written(WEEK_QUOTA, 'amount', 40, 48)[:1]
    limit['definition']['per_person'] = [{'person_id': uid('p0'), **row} for row in own]
    return [limit]


@pytest.mark.parametrize('dates,last,allowed', [({'starts_on': THURSDAY}, 48, 6), ({'ends_on': THURSDAY}, 40, 5)], ids=['from Thursday', 'until Wednesday'])
def test_a_persons_own_row_of_an_older_rule(dates, last, allowed):
    """48 hours for one person, 40 for everyone: the one that holds on the last day of work has the week."""
    limit = rows({'amount': 48, **dates})
    assert numbers(rota(days(allowed), limit)) == set() and numbers(rota(days(allowed + 1), limit)) == {last}
    assert placed(rota(days(7), limit, placed=False)) == allowed


def test_two_rows_that_meet_inside_a_week():
    limit = rows({'amount': 48, 'ends_on': THURSDAY}, {'amount': 24, 'starts_on': THURSDAY})
    assert numbers(rota(days(6), limit)) == {24} and placed(rota(days(6), limit, placed=False)) == 3
    assert numbers(rota(days(3), limit)) == set()


def test_a_row_for_one_clinic_keeps_counting_that_clinic():
    """Everyone's 40 give way to it from Thursday on, whatever clinic the work is at, and its 16 count that clinic from then on."""
    limit = rows({'amount': 16, 'starts_on': THURSDAY, 'service_ids': DUTIES['a clinic']['conditions']['conditions'][0]['values']})
    assert '_counted_scope' not in active_rules(limit)[1]
    assert numbers(rota(days(7), limit)) == set()
    assert numbers(rota(days(6, 'own'), limit)) == {16} and numbers(rota(days(5, 'own'), limit)) == set()


@pytest.mark.parametrize('kind', SHORT)
def test_a_persons_own_stricter_number_counts_the_whole_period(kind):
    """An older rule: the person's own number begins on Thursday. In that week all their work counts against it, not only the
    work from Thursday on; before that week it says nothing."""
    rule, field, general, _, less = KINDS[kind]
    limit = written(rule, field, general, less)[0]
    limit['definition']['per_person'] = [{'person_id': uid('p0'), 'amount': less, 'starts_on': THURSDAY}]
    assert less in numbers(rota(days(less // 8 + 2 if 'hours' in kind else less + 2), [limit]))
    assert numbers(rota(days(less // 8 if 'hours' in kind else less), [limit])) == set()


def test_the_limits_do_not_hang_on_the_duties_of_the_rota():
    """An edit keeps what the last check said of other people, limit by limit in their order. So a duty that ends later than the
    others must not change for whom a rank begins near the rota."""
    limit = catalogue(WEEK_QUOTA, 'amount', ('a', 40, all_of(A), {}), ('b', 24, all_of(B), {}))
    def read(day, longer):
        data = held(rota(days(3), limit), 'rank', True, day)
        last = data['shifts'][-1]
        last['end'] = (datetime.fromisoformat(data['workspace']['ends_on'] + 'T08:00:00+00:00') + timedelta(days=longer)).isoformat()
        return [(copy['id'], copy.get('_by_rank')) for copy in active_rules(data['policies'], context=data)]
    ends = date.fromisoformat(rota(days(3), limit)['workspace']['ends_on'])
    found = []
    for after in range(25, 45):
        day = (ends + timedelta(days=after)).isoformat()
        assert read(day, 0) == read(day, 3), day
        found.append(len(read(day, 0)))
    assert (found[0], found[-1]) == (4, 2)


@pytest.mark.parametrize('kind', ['hours a week', 'duties a week', 'hours in every calendar week'])
def test_a_draft_reads_its_mandatory_numbers_on_todays_lists(kind):
    """A draft made while a rank had ended: its mandatory numbers read that the rank is there today, as they do without a change of rank."""
    rule, field, *_ = KINDS[kind]
    one = 8 if 'hours' in kind else 1
    limit = [{**policy, '_current_safety_scope': 'mandatory'} for policy in catalogue(rule, field, ('a', 7 * one, all_of(A), {}), ('b', 3 * one, all_of(B), {}))]
    data = ranked(rota(days(5), limit), (A, 0), (B, 3))
    today = data['categories']
    data['categories'] = {**today, OTHER_RANK: {**today[OTHER_RANK], 'ends_on': '2026-01-01'}}
    data['_current_safety_scope_inputs'] = {'categories': today}
    assert numbers(data) == {3 * one}


@pytest.mark.parametrize('kind', ['hours a week', 'duties a week', 'hours in every calendar week', 'duties in every month'])
def test_an_advice_for_two_ranks_is_over_once(kind):
    """A three, B four from Thursday: the check names B's number alone, for all six duties. An advice stops neither scheduler."""
    rule, field, *_ = KINDS[kind]
    one = 8 if 'hours' in kind else 1
    limit = catalogue(rule, field, ('a', 3 * one, all_of(A), {'numbers': {'max': {'value': 3 * one, 'level': 'high'}}}),
                      ('b', 4 * one, all_of(B), {'numbers': {'max': {'value': 4 * one, 'level': 'high'}}}))
    data = ranked(rota(days(6), limit), (A, 0), (B, 3))
    over = [next(row['detail'][key] for key in ('amount', 'maximum') if key in row['detail']) for row in evaluate(data)['findings'] if row['code'] in CODES]
    assert over == [4 * one]
    for stretches in (((A, 0), (B, 3)), ((B, 0), (A, 3)), ((A, 0), (B, 2), (A, 5))):
        for engine in (basic, cp_sat):
            assert len(engine(ranked(rota(days(6), limit, placed=False), *stretches), 6, deterministic=True)['additions']) == 6


@pytest.mark.parametrize('days,told', [([0], [0]), ([4], [1]), ([0, 4], [0, 1, 1])])
def test_a_missing_supervisor_is_told_by_the_number_that_counts_the_duty(days, told):
    """A for the first three days, B from Thursday, at most two duties with each supervisor. Without a name on a duty the count is not
    known: said by the number of that duty, and by a later one that counts it too, never by one that holds on no worked day."""
    limit = catalogue({'kind': 'max_duties', 'window': 'week', 'group_by': 'supervisor'}, 'maximum', ('A', 2, all_of(A), {}), ('B', 2, all_of(B), {}))
    data = ranked(rota([(day, 'day', 'elsewhere') for day in days], limit), (A, 0), (B, 3))
    assert sorted(row['detail']['line'] for row in finding_observations(evaluate(data)) if row['code'] == 'SUPERVISOR_REQUIRED') == told
