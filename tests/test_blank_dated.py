"""Lines with dates and limits counted over a period: what a line takes from the line above can change inside it.

The judge below is written from the meaning alone. It uses no function of rule_lines or conditions:
in one counting window a blank strength is one strength, the strongest it takes on any day of the window on which it applies.
"No limit" is no number to keep: it frees only the days on which it is a must itself."""
import copy
import random
from datetime import date, timedelta

import pytest

from packages.contracts.schemas import PolicyDefinition
from packages.domain.conditions import active_rules
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as greedy
from packages.domain.validation import evaluate
from tests.rota_strategies import DEPARTMENT, RANK, snapshot, uid

pytestmark = pytest.mark.unit

MUST, ADVICE, BLANK = 'mandatory', 'medium', None
FIRST, DAYS = date(2027, 6, 14), 28  # a Monday; four weeks, with the first of July on day 17
OTHER = uid('other-rank')
WHO = {1: None, 2: {'conditions': [{'field': 'category_ids', 'values': [RANK]}]}, 3: {'conditions': [{'field': 'person_ids', 'values': [uid('p0')]}]}}


def on(day):
    return None if day is None else str(FIRST + timedelta(days=day))


BLOCK = {'starts_on': on(0), 'ends_on': on(DAYS), 'metric': 'duties'}
# How a limit counts: its settings, and its windows as first and last-but-one day, by hand.
WEEKS = [(0, 7), (7, 14), (14, 21), (21, 28)]
KINDS = {
    'a quota each calendar week': ('block_quota', {**BLOCK, 'window_alignment': 'calendar_week'}, WEEKS),
    'a quota each seven days': ('block_quota', {**BLOCK, 'window_alignment': 'fixed', 'window_days': 7}, WEEKS),
    'a quota each calendar month': ('block_quota', {**BLOCK, 'window_alignment': 'calendar_month'}, [(0, 17), (17, 28)]),
    'a quota of the whole block': ('block_quota', BLOCK, [(0, 28)]),
    'a limit a week': ('max_duties', {'window': 'week'}, WEEKS),
}


def rule(kind, lines, hours=False):
    """`lines`: (tier, value, strength, first day, end day). No value is "No limit"."""
    name, settings, _ = KINDS[kind]
    settings = {**copy.deepcopy(settings), **({'metric': 'scheduled_hours'} if hours and name == 'block_quota' else {})}
    name = 'max_hours' if hours and name == 'max_duties' else name
    rows = [{'id': uid(f'dated-{n}'), 'who': WHO[tier], 'settings': {name: settings}, 'starts_on': on(a), 'ends_on': on(b),
             'numbers': {'max': {'value': value if value is None else value * (8 if hours else 1), 'level': strength}}} for n, (tier, value, strength, a, b) in enumerate(lines)]
    definition = PolicyDefinition.model_validate({'rule': {'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2, 'on': True, 'settings': {}, 'lines': rows}},
                                                 context={'historical': True}).model_dump(mode='json')
    return {'id': uid('dated-rule'), 'name': 'dated', 'kind': 'catalogue', 'department_id': DEPARTMENT, 'status': 'active', 'active': True,
            'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': definition}


def world(days, placed=True, rank_from=None):
    """One person, one eight-hour duty on each of these days. `rank_from`: the day they get the rank (none: they have it)."""
    data = snapshot({'zone': 'Etc/UTC', 'first': str(FIRST), 'people': 1, 'duties': [[d, 'day'] for d in days], 'rules': [], 'leave': [],
                     'cover': {'day': [0, None]}, 'placed': [[n, 0] for n in range(len(days))] if placed else []})
    data['workspace']['ends_on'] = on(DAYS)
    data['quota_context'] = {'start': '2027-05-01T00:00:00+00:00', 'end': '2027-09-01T00:00:00+00:00', 'complete': True}
    for definition in (*(row['definition'] for row in data['types'].values()), *(shift['type_snapshot']['definition'] for shift in data['shifts'])):
        definition['requirements'][0]['target'] = 1
    if rank_from is not None:
        [member] = data['memberships']
        data['categories'][OTHER] = {**data['categories'][RANK], 'id': OTHER, 'name': 'Another synthetic rank'}
        data['memberships'] = [{**member, 'category_id': OTHER, 'ends_on': on(rank_from)}, {**member, 'id': uid('promoted'), 'starts_on': on(rank_from)}]
    return data


def errors(data, policy):
    return {f['detail']['line'] for f in evaluate({**copy.deepcopy(data), 'policies': [policy]})['findings'] if f['rule_id'] == policy['id'] and f['severity'] == 'error'}


def judged(kind, lines, days, rank_from=None):
    """The lines whose must these days break."""
    name, _, windows = KINDS[kind]

    def names(n, d):
        return lines[n][0] != 2 or rank_from is None or d >= rank_from

    def applies(n, d):
        return (lines[n][3] or 0) <= d < (DAYS if lines[n][4] is None else lines[n][4]) and names(n, d)

    def strength(n, d):
        tier, _, own, _, _ = lines[n]
        if own is not None:
            return own
        above = [k for k in range(len(lines)) if lines[k][0] < tier and lines[k][2] is not None and lines[k][1] is not None and applies(k, d)]
        nearest = max((lines[k][0] for k in above), default=None)
        return MUST if nearest is None or any(lines[k][2] == MUST for k in above if lines[k][0] == nearest) else ADVICE
    def span(n):
        return lines[n][3] or 0, DAYS if lines[n][4] is None else lines[n][4]

    def always(n):  # a must whatever holds above it
        return lines[n][2] == MUST or lines[n][2] is None and not any(
            lines[k][0] < lines[n][0] and lines[k][2] == ADVICE and lines[k][1] is not None and max(span(k)[0], span(n)[0]) < min(span(k)[1], span(n)[1]) for k in range(len(lines)))
    broken = set()
    for first, end in windows:
        must = {n for n in range(len(lines)) if any(applies(n, d) and strength(n, d) == MUST for d in range(first, end))}
        for n in must:
            # A person's own quota that is a must throughout leaves them out of the broader quota for its whole block,
            # as written for quotas, also where their line covers only some of its days (#4669).
            if name == 'block_quota' and lines[n][0] < 3 and any(
                    lines[w][0] == 3 and always(w) and max(span(w)[0], span(n)[0]) < min(span(w)[1], span(n)[1]) for w in range(len(lines))):
                continue

            def theirs(d, n=n):  # a narrower must that applies that day takes the day over
                return any(applies(w, d) and lines[w][0] > lines[n][0] and (lines[w][1] is not None or strength(w, d) == MUST) for w in must)
            mine = [d for d in days if first <= d < end and not theirs(d)]
            if name == 'max_duties':  # a limit counts its people's work of the whole week in which it applies to some
                mine = [d for d in mine if names(n, d)] if any(applies(n, d) for d in mine) else []
            else:
                mine = [d for d in mine if applies(n, d)]
            if lines[n][1] is not None and len(mine) > lines[n][1]:
                broken.add(n)
    return broken


def agree(found, broken, lines):
    """The check names no must that holds, and leaves one out only beside a line for the same people that is as strict and is named."""
    return found <= broken and all(any(lines[w][0] == lines[n][0] and lines[w][1] <= lines[n][1] for w in found) for n in broken - found)


def drawn(rng, kind):
    dates = (None, 3, 7, 10, 14, 17, 18)
    if rng.random() < .5:  # a must for everyone, a rank that changes on a date, and a blank for the person or beside it
        change = rng.choice(dates[1:])
        lines = [(1, rng.randint(0, 3), MUST, None, None), (2, rng.randint(1, 4), rng.choice((ADVICE, MUST)), change, None),
                 (3, rng.choice((None, 2, 3, 4, 5)), BLANK, None, None)]
        days = sorted(rng.sample(range(max(0, change - 5), min(DAYS, change + 9)), rng.randint(4, 9)))
        return lines, days, None
    lines = []
    for tier in sorted(rng.choice([1, 1, 2, 2, 3]) for _ in range(rng.randint(2, 4))):
        a, b = rng.choice(dates), rng.choice((None, None, 10, 14, 17, 21, 24))
        if a is not None and b is not None and a >= b:
            b = None
        lines.append((tier, rng.choice((None, 0, 1, 2, 3, 4, 5)), rng.choice((MUST, BLANK, ADVICE)), a, b))
    return lines, sorted(rng.sample(range(DAYS), rng.randint(2, 9))), rng.choice((None, None, None, 3, 9, 16))


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('seed', range(6))
def test_the_check_breaks_exactly_the_musts_the_meaning_breaks(kind, seed):
    rng, hit = random.Random(f'{kind}{seed}'), 0
    for _ in range(40):
        lines, days, rank_from = drawn(rng, kind)
        expected = judged(kind, lines, days, rank_from)
        found = errors(world(days, rank_from=rank_from), rule(kind, lines))
        assert agree(found, expected, lines), (lines, days, rank_from, found, expected)
        hit += bool(expected)
    assert hit > 5


@pytest.mark.parametrize('kind', KINDS)
def test_neither_scheduler_places_what_the_meaning_forbids(kind):
    rng = random.Random(kind)
    for _ in range(12):
        lines, days, rank_from = drawn(rng, kind)
        empty = world(days, placed=False, rank_from=rank_from)
        for engine in (cp_sat, greedy):
            result = engine({**copy.deepcopy(empty), 'policies': [rule(kind, lines)]}, 5, deterministic=True)
            chosen = {row['shift_id'] for row in result.get('additions', ())}
            placed = [d for d, shift in zip(days, empty['shifts']) if shift['id'] in chosen]
            assert not judged(kind, lines, placed, rank_from), (engine.__module__, result['status'], lines, days, placed)


DATED = [(1, 2, MUST, None, None), (2, 3, ADVICE, 7, None), (3, 4, BLANK, None, None)]


@pytest.mark.parametrize('hours', [False, True], ids=['duties', 'hours'])
@pytest.mark.parametrize('kind', KINDS)
def test_advice_from_a_date_on_never_takes_the_must_away(kind, hours):
    """Everyone 2 (must), the rank 3 (advice) from the second Monday, one person 4 (blank): five duties in the week before, and after."""
    whole = kind == 'a quota of the whole block' or kind == 'a quota each calendar month'
    for days, holds in ((range(0, 5), 4), (range(7, 12), 4 if whole else 2)):
        policy, empty = rule(kind, DATED, hours), world(list(days), placed=False)
        assert errors(world(list(days)), policy), days
        for engine in (cp_sat, greedy):
            result = engine({**copy.deepcopy(empty), 'policies': [policy]}, 5, deterministic=True)
            assert len(result['additions']) == holds, (engine.__module__, days, result['status'], len(result['additions']))


@pytest.mark.parametrize('engine', [cp_sat, greedy], ids=['cp_sat', 'greedy'])
@pytest.mark.parametrize('kind', KINDS)
def test_a_week_in_which_the_strength_changes_has_one_strength(kind, engine):
    """The rank's advice begins on a Thursday: three duties before and two after. The person's 4 is a must for all of that window."""
    lines, days = [(1, 2, MUST, None, None), (2, 3, ADVICE, 10, None), (3, 4, BLANK, None, None)], [7, 8, 9, 10, 11]
    assert errors(world(days), rule(kind, lines)) == {2}
    assert not errors(world(days[1:]), rule(kind, lines))
    result = engine({**world(days, placed=False), 'policies': [rule(kind, lines)]}, 5, deterministic=True)
    assert len(result['additions']) == 4


@pytest.mark.parametrize('kind', KINDS)
def test_no_duties_as_a_must_holds_beside_advice_from_a_date_on(kind):
    if kind in ('a quota of the whole block', 'a quota each calendar month'):
        return  # one window holds both sides of the date: the person's own number is the must
    lines = [(1, 0, MUST, None, None), (2, 3, ADVICE, 7, None), (3, 4, BLANK, None, None)]
    assert errors(world([8]), rule(kind, lines)) == {0}


@pytest.mark.parametrize('kind', KINDS)
def test_no_limit_for_one_person_clears_the_must_only_as_a_must(kind):
    """"No limit" takes the strength of the line above it like any number. Under the must alone it is the ordinary personal
    exception and clears it. Under advice it is advice, and takes nothing away, with dates or without."""
    everyone, person = (1, 2, MUST, None, None), (3, None, BLANK, None, None)
    clears = [[everyone, person], [everyone, (2, 3, ADVICE, None, None), (3, None, MUST, None, None)]]
    later = [everyone, (2, 3, ADVICE, 7, None), person]  # the advice begins on the second Monday
    for lines in (*clears, [everyone, (2, 3, ADVICE, None, None), person], later):
        free, days = lines in clears, [7, 8, 9, 10, 11]
        assert errors(world(days), rule(kind, lines)) == (set() if free else {0}), lines
        for engine in (cp_sat, greedy):
            result = engine({**world(days, placed=False), 'policies': [rule(kind, lines)]}, 5, deterministic=True)
            assert len(result['additions']) == (5 if free else 2), (engine.__module__, lines, len(result['additions']))
    # Before the date the exception stands under the must and frees those days, and only those, also within one window.
    assert errors(world([0, 1, 2, 3, 4]), rule(kind, later)) == set()
    assert errors(world([4, 5, 6, 7, 8]), rule(kind, later)) == set()


@pytest.mark.parametrize('days,holds', [((7, 8, 9, 10, 11), 4), ((7, 10, 11, 12), 3), ((10, 11, 12), 2)])
def test_a_rolling_limit_has_no_fixed_week_and_takes_the_stricter_answer(days, holds):
    """The rank's advice begins on a Thursday (day 10). A rolling limit reads the strength on the day of each duty: everyone's must
    holds for the duties after it, the person's number for those before. The check and both schedulers say the same."""
    policy = rule('a limit a week', [(1, 2, MUST, None, None), (2, 3, ADVICE, 10, None), (3, 4, BLANK, None, None)])
    for line in policy['definition']['rule']['lines']:
        line['settings']['max_duties'] = {'window': 'rolling', 'window_days': 7}
    assert errors(world(list(days)), policy)
    for engine in (cp_sat, greedy):
        result = engine({**world(list(days), placed=False), 'policies': [policy]}, 5, deterministic=True)
        assert len(result['additions']) == holds, (engine.__module__, len(result['additions']))
        chosen = {row['shift_id'] for row in result['additions']}
        placed = [d for d, shift in zip(days, world(list(days))['shifts']) if shift['id'] in chosen]
        assert not errors(world(placed), policy)


@pytest.mark.parametrize('hours', [False, True], ids=['max_duties', 'max_hours'])
def test_a_rolling_limit_is_never_looser_than_a_calendar_week(hours):
    """Whatever the hand-made judge forbids in some calendar week, the same limit over rolling seven days forbids too."""
    rng, forbidden = random.Random(f'rolling{hours}'), 0
    for _ in range(150):
        lines, days, rank_from = drawn(rng, 'a limit a week')
        if not judged('a limit a week', lines, days, rank_from):
            continue
        forbidden += 1
        policy = rule('a limit a week', lines, hours)
        for line in policy['definition']['rule']['lines']:
            line['settings'] = {name: {**setting, 'window': 'rolling', 'window_days': 7} for name, setting in line['settings'].items() if setting}
        assert errors(world(days, rank_from=rank_from), policy), (lines, days, rank_from)
    assert forbidden > 40


@pytest.mark.parametrize('kind', ['a quota each calendar week', 'a quota each seven days', 'a limit a week'])
def test_a_must_of_one_week_counts_no_work_of_another(kind):
    """The person's 3 is a must in the first week and advice from the second on, where everyone's 5 holds: three duties, then four."""
    lines, days = [(1, 5, MUST, None, None), (2, 9, ADVICE, 7, None), (3, 3, BLANK, None, None)], [0, 1, 2, 7, 8, 9, 10]
    policy = rule(kind, lines)
    assert errors(world(days), policy) == set()
    assert errors(world([0, 1, 2, 3]), policy) == {2} and errors(world([7, 8, 9, 10, 11, 12]), policy) == {0}
    for engine in (cp_sat, greedy):
        assert len(engine({**world(days, placed=False), 'policies': [policy]}, 5, deterministic=True)['additions']) == len(days)


UNWINDOWED = {
    'rolling duties': ('workload_limit', {'max_duties': {'window': 'rolling', 'window_days': 7}}, 1),
    'rolling hours': ('workload_limit', {'max_hours': {'window': 'rolling', 'window_days': 14}}, 8),
    'duties a day': ('workload_limit', {'max_duties': {'window': 'day'}}, 1),
    'days in a row': ('days_in_a_row', {'max_consecutive_days': {}}, 1),
    'weekends in a row': ('weekends_in_a_row', {'max_consecutive_weekends': {}}, 1),
}


@pytest.mark.parametrize('name', UNWINDOWED)
def test_without_a_fixed_window_a_blank_reads_like_the_same_line_written_out(name):
    """The person's blank line beside advice that begins on a day is the same rule as two written lines: a must until that day and
    advice from it. So counting all work of a must neither loses an error nor invents one."""
    entry, settings, unit = UNWINDOWED[name]
    rng, broken = random.Random(name), 0

    def policy(lines):
        rows = rule('a limit a week', lines)
        rows['definition']['rule'].update(id=entry)
        for line in rows['definition']['rule']['lines']:
            line['settings'] = copy.deepcopy(settings)
            line['numbers']['max']['value'] = min(4 if entry == 'weekends_in_a_row' else 999, line['numbers']['max']['value'] * unit)
        return rows
    for _ in range(60):
        change, one, two, three = rng.randint(3, 24), rng.randint(1, 3), rng.randint(1, 4), rng.randint(1, 5)
        days = sorted(rng.sample(range(DAYS), rng.randint(6, 20)))
        everyone, rank = (1, one, MUST, None, None), (2, two, ADVICE, change, None)
        blank = errors(world(days), policy([everyone, rank, (3, three, BLANK, None, None)]))
        written = errors(world(days), policy([everyone, rank, (3, three, MUST, None, change), (3, three, ADVICE, change, None)]))
        assert blank == written, (days, change, one, two, three)
        broken += bool(written)
    assert broken > 10 or name == 'duties a day'


@pytest.mark.parametrize('kind', ['a quota each calendar week', 'a limit a week'])
@pytest.mark.parametrize('missing', ['nothing', 'numbers', 'the number', 'the number of the line above'])
def test_an_incomplete_descriptor_stops_nothing_and_is_never_read_as_no_limit(kind, missing):
    """The check reads a line's strength from a descriptor of it. One that names no number keeps the line an
    ordinary number, never "No limit", and a line above without its number counts as a must."""
    data = world([7, 8, 9, 10, 11])
    data['policies'] = [rule(kind, DATED)]
    copies = active_rules(data['policies'], context=data)
    sources = copy.deepcopy(copies[0]['_catalogue_sources'])
    rank, person = (next(source for source in sources.values() if source['line'] == n) for n in (1, 2))
    if missing == 'numbers':
        del person['numbers']
    elif missing == 'the number':
        person['numbers'] = {}
    elif missing == 'the number of the line above':
        del rank['numbers']
    policies = [{**row, '_catalogue_sources': sources} for row in copies]  # the schedulers take none: they describe the stored rule themselves
    found = {f['detail']['line'] for f in evaluate({**copy.deepcopy(data), 'policies': policies})['findings'] if f['severity'] == 'error'}
    above = missing == 'the number of the line above'  # then the person's 4 is a must and replaces everyone's 2
    assert found == ({2} if above else {0})
