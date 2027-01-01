"""A number without a strength has the strength it takes from its broader line, and advice never replaces it while that is a must.

Every family is read through the rota check, the input both schedulers read, and the schedulers themselves."""
import copy
from itertools import product

import pytest

from packages.contracts.rule_catalogue import _V2_ENTRIES, RULE_CATALOGUE
from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS, NEVER_OVERRIDDEN, PolicyDefinition
from packages.domain.conditions import active_rules
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as greedy
from packages.domain.rule_lines import line_relations, outranking_by_number
from packages.domain.time import aware
from packages.domain.validation import evaluate, policy_applies
from tests.rota_strategies import CLINIC, DEPARTMENT, RANK, ROOM, snapshot, uid

pytestmark = pytest.mark.unit

MUST, ADVICE, BLANK = 'mandatory', 'medium', None
WEEK, OTHER_ROOM = {'starts_on': '2027-06-14', 'ends_on': '2027-06-21'}, uid('other-room')
EVERYONE, OF_RANK, ONE = None, {'conditions': [{'field': 'category_ids', 'values': [RANK]}]}, {'conditions': [{'field': 'person_ids', 'values': [uid('p0')]}]}
DATED = {**WEEK, 'metric': 'duties'}
QUOTA = {'block_quota': {**DATED, 'window_alignment': 'calendar_week'}}
DAY, LATE = uid('day'), uid('late')

# (catalogue version, rule, number, settings, the numbers of everyone, the rank and the person): none is met by five duties in a row.
LIMITS = {
    'duties a week': (1, 'duties_per_week', 'max', {'max_duties': {'window': 'week'}}, (3, 2, 1)),
    'duties a week, at least': (1, 'duties_per_week', 'min', QUOTA, (9, 8, 7)),
    'duties a month': (1, 'duties_per_month', 'max', {'block_quota': DATED}, (3, 2, 1)),
    'duties a period': (1, 'duties_per_period', 'max', {'block_quota': DATED}, (3, 2, 1)),
    'hours a week': (1, 'hours_per_week', 'max', {'max_hours': {'window': 'week'}}, (24, 16, 8)),
    'hours a period': (1, 'hours_per_period', 'max', {'block_quota': {**DATED, 'metric': 'scheduled_hours'}}, (24, 16, 8)),
    'days in a row': (1, 'days_in_a_row', 'max', {}, (3, 2, 1)),
    'travel': (1, 'travel_between_places', 'min', {'travel_buffer': {'from_location_id': ROOM, 'to_location_id': OTHER_ROOM}}, (1440, 1400, 1300)),
    'workload, duties': (2, 'workload_limit', 'max', {'max_duties': {'window': 'week'}}, (3, 2, 1)),
    'workload, hours': (2, 'workload_limit', 'max', {'max_hours': {'window': 'week'}}, (24, 16, 8)),
    'workload, a quota': (2, 'workload_limit', 'max', {'block_quota': DATED}, (3, 2, 1)),
    'workload, at least': (2, 'workload_limit', 'min', {'block_quota': DATED}, (9, 8, 7)),
    'days in a row, 2': (2, 'days_in_a_row', 'max', {}, (3, 2, 1)),
    'travel, 2': (2, 'travel_between_places', 'min', {'travel_buffer': {'from_location_id': ROOM, 'to_location_id': OTHER_ROOM}}, (1440, 1400, 1300)),
}
# Families whose must can be replaced too, read through the input of the check and the schedulers only.
INPUT_ONLY = {
    'session units': (1, 'session_units_per_week', 'max', {'block_quota': {**QUOTA['block_quota'], 'metric': 'session_units'}}, (3, 2, 1)),
    'other counts': (1, 'other_counts_per_period', 'max', {'block_quota': {**WEEK, 'metric': 'weekends'}}, (3, 2, 1)),
    'weekends in a row': (1, 'weekends_in_a_row', 'max', {}, (3, 2, 1)),
    'weekends in a row, 2': (2, 'weekends_in_a_row', 'max', {}, (3, 2, 1)),
    'same-day pairs': (2, 'day_pairing_limit', 'max',
                       {'day_pairing_limit': {'first_start_time': '00:00', 'first_end_time': '12:00',
                                              'second_start_time': '12:00', 'second_end_time': '24:00'}}, (3, 2, 1)),
    'supervision continuity': (2, 'supervision_continuity', 'min', {}, (3, 2, 1)),
    'a share cap': (2, 'fair_share', 'apply', {'balance_goal': {'metric': 'duties', 'distribution': 'share', 'share_bound': 'maximum', 'target_share': 0.5,
                                                                'within': {'match': 'all', 'conditions': [{'field': 'assignment_type_ids', 'op': 'any', 'values': [DAY]}]}}}, (None,) * 3),
}
# One rule of each kind that is always a must. The rota breaks what everyone's line says.
SAFETY = {
    'restriction': (2, 'workload_limit', 'apply', {'restriction': {}}, (None,) * 3),
    'min_rest': (2, 'duty_spacing', 'min', {}, (24, 20, 8)),
    'forbidden_transition': (2, 'duty_spacing', 'apply', {'forbidden_transition': {'from_type_ids': [DAY], 'to_type_ids': [DAY]}}, (None,) * 3),
    'supervision_limit': (2, 'supervision', 'max', {'supervision_limit': {'mode': 'capacity'}}, (1, 2, 3)),
    'max_consecutive_duty_days': (2, 'consecutive_duty_days', 'max', {'max_consecutive_duty_days': {'assignment_type_ids': [DAY]}}, (2, 3, 4)),
    'rest_after_duty_run': (2, 'rest_after_duty_run', 'min', {'rest_after_duty_run': {'assignment_type_ids': [DAY], 'run_days': 1}}, (90, 24, 8)),
    'minimum_cover': (2, 'people_per_session', 'min', {}, (4, 2, 1)),
    'maximum_participants': (2, 'people_per_session', 'max', {}, (1, 2, 3)),
    'team_lead_requirement': (2, 'team_leads', 'min', {}, (1, 1, 1)),
    'handover_overlap': (2, 'handover_overlap', 'min', {'handover_overlap': {'service_id': CLINIC, 'from_type_id': DAY, 'from_start': '08:00',
                                                                         'to_type_id': LATE, 'to_start': '14:00'}}, (180, 60, 30)),
}
ALL = {**LIMITS, **INPUT_ONLY, **SAFETY}


def rule(name, strengths, *, whos=(EVERYONE, OF_RANK, ONE), values=None):
    version, entry, key, settings, numbers = ALL[name]
    lines = [{'id': uid(f'line-{n}'), 'who': who, 'settings': copy.deepcopy(settings), 'numbers': {key: {'value': value, 'level': MUST}}}
             for n, (who, value, strength) in enumerate(zip(whos, values or numbers, strengths))]
    definition = PolicyDefinition.model_validate({'rule': {'kind': 'catalogue', 'id': entry, 'catalogue_version': version, 'on': True, 'settings': {}, 'lines': lines}},
                                                 context={'historical': True}).model_dump(mode='json')
    for line, strength in zip(definition['rule']['lines'], strengths):  # as an older row holds it: a safety number cannot be saved as advice today
        line['numbers'][key]['level'] = strength
    return {'id': uid('blank-rule'), 'name': entry, 'kind': 'catalogue', 'department_id': DEPARTMENT, 'status': 'active', 'active': True,
            'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': definition}


def rota(name, placed=True):
    """Monday to Friday, one duty a day; a travel rule meets another room every second day, a safety rule three people."""
    kind = name if name in SAFETY else None
    # A run of days ends only before a free day.
    duties = ([[0, 'day'], [0, 'late']] if kind == 'handover_overlap' else [[day, 'day'] for day in (0, 2, 4)] if kind == 'rest_after_duty_run'
              else [[day, 'day'] for day in range(5)])
    everyone = range(3) if kind in ('supervision_limit', 'maximum_participants', 'minimum_cover') else (0,)
    data = snapshot({'zone': 'Etc/UTC', 'first': WEEK['starts_on'], 'people': 3 if kind else 1, 'duties': duties, 'rules': [], 'leave': [],
                     'cover': {name: [0, None] for _, name in duties}, 'placed': [[n, p] for n in range(len(duties)) for p in everyone] if placed else []})
    if not placed:  # every duty wants people, so that only a rule keeps a scheduler from filling it
        for definition in (*(row['definition'] for row in data['types'].values()), *(shift['type_snapshot']['definition'] for shift in data['shifts'])):
            definition['requirements'][0]['target'] = 3 if kind else 1
    data['locations'][OTHER_ROOM] = {**copy.deepcopy(data['locations'][ROOM]), 'id': OTHER_ROOM, 'name': 'Another synthetic room'}
    data['quota_context'] = {'start': '2027-05-01T00:00:00+00:00', 'end': '2027-08-01T00:00:00+00:00', 'complete': True}
    if name.startswith('travel'):
        for shift in data['shifts'][1::2]:
            shift['location_id'] = OTHER_ROOM
    if kind == 'supervision_limit':
        skill, trainee = uid('skill'), uid('trainee-rank')
        data['capabilities'][skill] = {'id': skill, 'name': 'Synthetic skill', 'starts_on': '2020-01-01', 'ends_on': None, 'active': True}
        data['categories'][trainee] = {**data['categories'][RANK], 'id': trainee, 'name': 'Synthetic trainee rank'}
        for row in data['memberships'][1:]:
            row['category_id'] = trainee
        data['grants'] = [{'id': uid('grant'), 'person_id': uid('p0'), 'department_id': DEPARTMENT, 'capability_id': skill, 'service_id': None,
                           'starts_on': '2020-01-01', 'ends_on': None, 'revoked': False}]
        setup = {'trainee_category_ids': [trainee], 'capability_id': skill, 'trainees_per_supervisor': None, 'require_pairing': False}
        for definition in (*(row['definition'] for row in data['types'].values()), *(shift['type_snapshot']['definition'] for shift in data['shifts'])):
            definition['supervision'] = copy.deepcopy(setup)
        for shift in data['shifts']:
            for person in shift['participants']:
                if person['person_id'] != uid('p0'):
                    person.update(participation='trainee', supervisor_person_id=uid('p0'))
    return data


def found(data, policy, severity='error'):
    return {(f['code'], f['person_id'], f['shift_id']) for f in evaluate({**copy.deepcopy(data), 'policies': [policy]})['findings']
            if f['rule_id'] == policy['id'] and f['severity'] == severity}


@pytest.mark.parametrize('name', LIMITS)
def test_the_check_keeps_the_must_when_advice_follows_a_blank_strength(name):
    data = rota(name)
    assert found(data, rule(name, (MUST, BLANK)))
    assert found(data, rule(name, (MUST, BLANK, ADVICE)))
    assert found(data, rule(name, (MUST, ADVICE, BLANK)))


@pytest.mark.parametrize('name', LIMITS)
def test_advice_that_stands_alone_stays_advice(name):
    data = rota(name)
    for strengths in ((ADVICE,), (ADVICE, BLANK), (ADVICE, BLANK, ADVICE), (ADVICE, ADVICE, BLANK)):
        assert not found(data, rule(name, strengths)), strengths
        assert found(data, rule(name, strengths), 'warning'), strengths


@pytest.mark.parametrize('name', SAFETY)
def test_a_safety_rule_holds_whatever_the_narrower_lines_say(name):
    data = rota(name)
    alone = found(data, rule(name, (MUST,)))
    assert alone
    for strengths in product((MUST, BLANK, ADVICE), repeat=2):
        assert alone <= found(data, rule(name, (MUST, *strengths))), strengths


def test_every_safety_kind_is_tried():
    assert set(SAFETY) == ALWAYS_MANDATORY_KINDS


@pytest.mark.parametrize('engine', [cp_sat, greedy], ids=['cp_sat', 'greedy'])
@pytest.mark.parametrize('name', [*LIMITS, *SAFETY])
def test_auto_schedule_never_breaks_the_must(name, engine):
    """What either scheduler returns is checked against the two musts written out, never against the rule it was given."""
    data = rota(name, placed=False)
    result = engine({**copy.deepcopy(data), 'policies': [rule(name, (MUST, BLANK, ADVICE))]}, 5, deterministic=True)
    strict = rule(name, (MUST, MUST))
    draft = copy.deepcopy(data)
    for shift in draft['shifts']:
        shift['participants'] += [row['participant'] for row in result.get('additions', ()) if row['shift_id'] == shift['id']]
    count = len(result.get('additions', ()))
    if name in LIMITS and LIMITS[name][2] == 'max':  # as many as the must allows, no more: two days, a free one and two again when they are counted in a row
        assert (count, result['validation']['valid']) == (4 if name.startswith('days in a row') else 2, True), result['status']
    if result.get('validation', {}).get('valid'):
        assert not found(draft, strict), (result['status'], count)


# What the input of the check and of both schedulers holds, for every chain of two to four lines.

def in_force(policy, data, person, day=0):
    """The strengths and lines this person has, as the check and the schedulers read them."""
    shift = data['shifts'][day]
    a, b = aware(shift['start']), aware(shift['end'])
    data = {**data, 'policies': [policy]}
    data['policies'] = active_rules(data['policies'], context=data)
    return {(row['template_line']['line'], row['definition']['severity'] == 'mandatory') for row in data['policies']
            if policy_applies(data, row, person, shift, a, b)}


def expected(policy, whos, strengths, person, safety, fallback=True):
    """An independent reading. A blank takes the strongest strength of the nearest broader tier that sets one."""
    tier = {id(EVERYONE): 0, id(OF_RANK): 1, id(ONE): 2}
    mine = [n for n, who in enumerate(whos) if who is not ONE or person == uid('p0')]
    if safety:
        return {n: True for n in mine}
    must = {}
    for n in mine:
        level, below = strengths[n], [k for k in mine if tier[id(whos[k])] < tier[id(whos[n])] and strengths[k] is not None]
        if level is None and below:
            nearest = max(tier[id(whos[k])] for k in below)
            level = MUST if any(strengths[k] == MUST for k in below if tier[id(whos[k])] == nearest) else ADVICE
        must[n] = fallback if level is None else level == MUST
    # A must gives way only to a narrower must.
    return {n: must[n] for n in mine if must[n] and not any(must[w] for w in mine if tier[id(whos[w])] > tier[id(whos[n])])}


CHAINS = [(EVERYONE, OF_RANK), (EVERYONE, ONE), (OF_RANK, ONE), (EVERYONE, OF_RANK, ONE), (EVERYONE, OF_RANK, OF_RANK, ONE)]


@pytest.mark.parametrize('name', ALL)
def test_every_chain_keeps_exactly_the_musts_nothing_stronger_replaces(name):
    data, other = rota(name), uid('of-the-same-rank')
    data['people'][other] = {**data['people'][uid('p0')], 'id': other}
    for key in ('memberships', 'eligibilities'):
        data[key].append({**data[key][0], 'id': uid(key), 'person_id': other})
    base = ALL[name][4]
    for whos in CHAINS:
        values = base[:len(whos)] if len(whos) < 4 else (*base, base[2])
        for strengths in product((MUST, BLANK, ADVICE), repeat=len(whos)):
            policy = rule(name, strengths, whos=whos, values=values)
            if len(whos) == 4:  # the same people in other words, as the same line twice is refused
                policy['definition']['rule']['lines'][2]['who'] = {'conditions': [*OF_RANK['conditions'], {'field': 'person_ids', 'op': 'none', 'values': [uid('nobody')]}]}
            for person in (uid('p0'), other):
                got = {n: must for n, must in in_force(policy, data, person) if must}
                assert got == expected(policy, whos, strengths, person, name in SAFETY, fallback=name != 'a share cap'), (strengths, len(whos), person == uid('p0'))


@pytest.mark.parametrize('name,whole_week', [('duties a week', True), ('travel', False)])
def test_a_blank_strength_follows_the_line_above_it_and_is_one_strength_in_a_week(name, whole_week):
    """Until Wednesday everyone's line is a must, from then on advice. A limit a week takes the stronger one for all of the
    week; a rule that counts no period follows the line above day by day."""
    person, data = uid('p0'), rota(name)

    def lines(strengths, whos):
        policy = rule(name, strengths, whos=whos, values=(ALL[name][4][0], ALL[name][4][0], *ALL[name][4][1:])[:len(whos)])
        first, second = policy['definition']['rule']['lines'][:2]
        first['ends_on'] = second['starts_on'] = '2027-06-16'
        return policy
    followed = lines((MUST, ADVICE, BLANK), (EVERYONE, EVERYONE, OF_RANK))
    assert in_force(followed, data, person, 0) == {(2, True)}
    assert in_force(followed, data, person, 4) == {(2, whole_week)}
    beside = lines((MUST, ADVICE, BLANK, ADVICE), (EVERYONE, EVERYONE, OF_RANK, ONE))
    assert in_force(beside, data, person, 0) == {(2, True), (3, False)}
    assert in_force(beside, data, person, 4) == ({(2, True), (3, False)} if whole_week else {(3, False)})
    # With nothing above it a blank is the rule's own strength, here a must. Advice does not replace that either.
    alone = rule(name, (BLANK, ADVICE), whos=(OF_RANK, ONE), values=ALL[name][4][1:])
    assert in_force(alone, data, person) == {(0, True), (1, False)}


@pytest.mark.parametrize('first', [MUST, ADVICE], ids=['a must until Wednesday', 'a must from Wednesday'])
@pytest.mark.parametrize('name', ['duties a month', 'duties a period', 'hours a period', 'workload, a quota'])
def test_a_line_above_that_changes_within_a_quota_block_never_loses_the_must(name, first):
    """Everyone's line is a must in one part of the block and advice in the other. Five duties break each number here, and
    whichever strengths stand below, some must is left to say so."""
    data, unit = rota(name), 8 if name.startswith('hours') else 1
    then = ADVICE if first == MUST else MUST

    def lines(rank, one):
        policy = rule(name, (first, then, rank, one), whos=(EVERYONE, EVERYONE, OF_RANK, ONE), values=(unit, unit, 2 * unit, 3 * unit))
        before, after = policy['definition']['rule']['lines'][:2]
        before['ends_on'] = after['starts_on'] = '2027-06-16'
        return policy
    for strengths in product((MUST, BLANK, ADVICE), repeat=2):
        assert found(data, lines(*strengths)), strengths
    for engine in (cp_sat, greedy):
        empty = rota(name, placed=False)
        result = engine({**copy.deepcopy(empty), 'policies': [lines(BLANK, ADVICE)]}, 5, deterministic=True)
        for shift in empty['shifts']:
            shift['participants'] += [row['participant'] for row in result['additions'] if row['shift_id'] == shift['id']]
        assert result['validation']['valid'] and not found(empty, lines(MUST, ADVICE)), (engine.__module__, len(result['additions']))


@pytest.mark.parametrize('name', [*LIMITS, *INPUT_ONLY])
def test_the_list_and_the_overlap_texts_say_the_same(name):
    """The line that gives way, and whether the narrower one overrides it, follow the resolver."""
    key = ALL[name][2]
    ids = [uid(f'line-{n}') for n in range(3)]
    kept = rule(name, (MUST, BLANK, ADVICE))
    assert outranking_by_number(kept) == {(0, key): [1]}
    said = line_relations(kept)
    assert said[ids[1]]['overrides'] and not said[ids[2]]['overrides']
    assert (said[ids[2]]['reason'], said[ids[2]]['both_apply']) == ('strength_differs', True)
    # Blank beside blank, and a blank strength that takes advice, are replaced as before.
    assert outranking_by_number(rule(name, (MUST, BLANK, BLANK))) == {(0, key): [1, 2], (1, key): [2]}
    assert outranking_by_number(rule(name, (ADVICE, BLANK, ADVICE))) == {(0, key): [1, 2], (1, key): [2]}


@pytest.mark.parametrize('name', ['duties a week', 'workload, a quota'])
def test_an_unknown_strength_counts_as_a_must(name):
    data = rota(name)
    for at in (0, 1):
        policy = rule(name, (MUST, MUST, ADVICE))
        [number] = policy['definition']['rule']['lines'][at]['numbers'].values()
        number['level'] = 'not a strength'
        assert found(data, policy), at


def test_no_number_as_advice_never_lifts_a_must():
    """"No limit" for one person is an exception like any other: as advice it changes nothing."""
    data = rota('duties a week')
    assert found(data, rule('duties a week', (MUST, BLANK, ADVICE), values=(3, 2, None)))
    assert not found(data, rule('duties a week', (MUST, BLANK, BLANK), values=(3, 2, None)))


def test_the_tables_name_every_family_that_can_hold_a_must():
    """A family added later is met by this file."""
    tried = {(version, entry) for version, entry, *_ in ALL.values()}
    can = {(version, entry['id']) for version, entries in ((1, RULE_CATALOGUE), (2, _V2_ENTRIES.values())) for entry in entries
           if 'mandatory' in entry['levels'] and any(not slot['advisory'] and slot['kind'] not in NEVER_OVERRIDDEN for slots in entry['numbers'].values() for slot in slots)}
    # Allocation order has a file of its own (test_order_must_holds.py); absence closure names no people.
    assert can - tried == {(2, 'allocation_order'), (2, 'absence_closure')}


def test_no_page_says_that_a_must_gives_way_where_it_holds():
    """Everyone 4 (must), the rank 5, one person 6 (blank), and everybody the must reaches has such a line of their own."""
    from datetime import date
    from apps.api.services.rule_catalogue import _line_overlaps, _line_replaces
    from packages.domain.rule_lines import attention
    ids, day = [uid(f'line-{n}') for n in range(3)], date(2027, 6, 15)
    for middle, reaches, gives_way, for_good in ((ADVICE, True, False, False), (MUST, True, True, True), (ADVICE, False, True, False)):
        policy = rule('workload, duties', (MUST, middle, BLANK), values=(4, 5, 6))
        would = {ids[0]: {'a'}, ids[1]: {'a'} if reaches else set(), ids[2]: {'a'}}  # the rank's line reaches nobody before it begins
        shadowed = [x for x in attention([policy], would, day) if x['kind'] == 'shadowed' and 0 in x['lines']]
        replaced = [x['replaced_line_id'] for x in _line_replaces(policy, would).get(ids[2], [])]
        winners = [x['winner'] for x in _line_overlaps(policy, would).get(ids[0], [])]
        assert (ids[0] in replaced, ids[2] in winners) == (gives_way,) * 2, (middle, reaches)
        assert bool(shadowed) is for_good, (middle, reaches)  # the offer to remove it: never while it holds on another date
    # Of two people the must still holds for one: only the other is counted.
    policy = rule('workload, duties', (MUST, ADVICE, BLANK), values=(4, 5, 6))
    [taken] = [x for x in _line_overlaps(policy, {ids[0]: {'a', 'b'}, ids[1]: {'a'}, ids[2]: {'a', 'b'}})[ids[0]] if x['winner'] == ids[2]]
    assert taken['people'] == 1


def test_no_limit_never_keeps_a_page_from_opening():
    """The page shows the strength of "No limit" by a number that stands in. Every number of both catalogues, alone and beside
    another number of the same line: a rule that takes no such number shows its line as before, and never fails."""
    from apps.api.services.rule_catalogue import _strength_copies
    from packages.contracts.rule_catalogue import catalogue_entry
    from packages.domain.rule_lines import expand
    tried = shown = 0
    for name, (version, entry_id, key, _, _) in ALL.items():
        entry = catalogue_entry(entry_id, version)
        for number in entry['numbers']:
            if number == 'apply':
                continue
            for beside in (None, *(other for other in entry['numbers'] if other not in (number, 'apply'))):
                for value in (0, 1, 24) if beside else (None,):
                    policy = rule(name, (MUST, BLANK))
                    line = policy['definition']['rule']['lines'][1]
                    line['numbers'] = {number: {'value': None, 'level': None}, **({beside: {'value': value, 'level': ADVICE if beside == 'target' else MUST}} if beside else {})}
                    try:
                        before = expand(copy.deepcopy(policy), outrank=False)
                    except ValueError:
                        continue  # the stored rule itself cannot be read
                    copies = _strength_copies(copy.deepcopy(policy))
                    tried += 1
                    assert {(c['template_line']['line'], c['template_line']['slot']) for c in before if c['template_line']['line'] == 0} <= {
                        (c['template_line']['line'], c['template_line']['slot']) for c in copies}, (name, number, beside, value)
                    shown += any(c['template_line']['line'] == 1 and number in c['template_line']['slot'].split('+') for c in copies)
    assert tried > 60 and shown > tried / 2


def test_a_rule_damaged_by_itself_is_not_hidden_behind_no_limit():
    """The stand-in for "No limit" may be left out, never the refusal of a stored rule that cannot be read at all."""
    from apps.api.services.rule_catalogue import _strength_copies
    from packages.domain.rule_lines import expand
    for damage in ({'numbers': {'max': {'value': -4, 'level': MUST}}}, {'numbers': {'max': {'value': 2.5, 'level': MUST}}},
                   {'where': {'conditions': [{'field': 'no such field', 'values': ['x']}]}}):
        policy = rule('duties a week', (MUST, BLANK), values=(3, None))
        policy['definition']['rule']['lines'][0].update(damage)
        for read in (_strength_copies, lambda row: expand(row, outrank=False)):
            with pytest.raises(ValueError):
                read(copy.deepcopy(policy))
