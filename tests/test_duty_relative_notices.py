"""Each notice about a date relative to the duty says what the rules in force, the rota check and the score really do.

Every kind of rule, every number of every catalogue rule and every personal limit is read three ways on a busy rota: without
a date, with one every duty meets, and with one no duty meets. What is then reported decides what the notice may say."""
from collections import defaultdict
from copy import deepcopy

import pytest
from pydantic import ValidationError

from packages.contracts.rule_catalogue import CATALOGUE_REGISTRIES
from packages.contracts.schemas import (ALWAYS_MANDATORY_KINDS, DUTY_RELATIVE_EFFECTS, DUTY_RELATIVE_UNPROTECTED, SCHEDULING_FACT_CATALOGUES,
                                        PolicyDefinition, SchedulingFactInput)
from packages.domain.conditions import active_rules
from packages.domain.duty_relative_dates import binding_copies, notices, within
from packages.domain.generation import allocation_settings
from packages.domain.recurrence import absence_closure_policy_for
from packages.domain.score import schedule_score
from packages.domain.validation import evaluate, finding_observations
from tests.rota_strategies import CLINIC, DEPARTMENT, RANK, ROOM, policy, snapshot, uid

DAY, LATE, NIGHT = (uid(kind) for kind in ('day', 'late', 'night'))
FIRST, SECOND, TRAINEES = uid('p0'), uid('p1'), (uid('p2'), uid('p3'))
TRAINEE, SKILL, ANNEX = (uid(name) for name in ('trainee', 'skill', 'other-room'))
RULE = uid('rule')
PARTNER = {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [SECOND]}]}
QUOTA = {'kind': 'block_quota', 'metric': 'duties', 'starts_on': '2027-01-01', 'ends_on': '2027-01-06'}
GOAL = {'kind': 'balance_goal', 'metric': 'duties', 'period': 'rota'}
SHARE = {**GOAL, 'distribution': 'share', 'target_share': .3, 'within': {'conditions': [{'field': 'assignment_type_ids', 'op': 'any', 'values': [DAY]}]}}


def dated(op):
    return {'match': 'all', 'conditions': [{'field': 'date', 'op': op, 'value': {'kind': 'relative', 'token': 'duty_week'}}]}


# One strict body per kind; a kind with several meanings has several.
BODIES = {
    'restriction': [{}], 'max_hours': [{'hours': 8, 'window': 'week'}], 'max_duties': [{'maximum': 1, 'window': 'week'}],
    'min_rest': [{'hours': 24}],
    'handover_overlap': [{'service_id': CLINIC, 'from_type_id': DAY, 'from_start': '08:00', 'to_type_id': LATE, 'to_start': '14:00', 'minutes': 180}],
    'forbidden_transition': [{'from_type_ids': [DAY, LATE, NIGHT], 'to_type_ids': [DAY, LATE, NIGHT]}],
    'max_consecutive_days': [{'maximum': 1}], 'max_consecutive_duty_days': [{'assignment_type_ids': [DAY], 'maximum': 1}],
    'rest_after_duty_run': [{'assignment_type_ids': [DAY], 'run_days': 1, 'hours': 100}], 'max_consecutive_weekends': [{'maximum': 1}],
    'travel_buffer': [{'from_location_id': ROOM, 'to_location_id': ANNEX, 'minutes': 300}],
    'block_quota': [{**QUOTA, 'comparison': 'minimum', 'amount': 9}, {**QUOTA, 'comparison': 'maximum', 'amount': 1},
                    {**QUOTA, 'comparison': 'target', 'amount': 9}],
    'minimum_cover': [{'minimum': 3}], 'maximum_participants': [{'maximum': 1}],
    'supervision_limit': [{'mode': 'capacity', 'maximum': 1}, {'mode': 'allowed_ranks', 'trainee_category_ids': [RANK]}],
    'spread_evenly': [{'maximum_gap': 1}], 'supervision_continuity': [{'minimum_pairings': 1}], 'team_lead_requirement': [{'minimum': 1}, {'minimum': 0, 'maximum': 1}],
    'absence_closure': [{}], 'allocation_preference': [{'priority': 10}, {'priority': 0, 'session_priority': 10}, {'priority': 0, 'lead_priority': 10}], 'allocation_overtime': [{'volunteer_required': False}],
    'run_length': [{'minimum': 4, 'maximum': 5}, {'maximum': 1}], 'days_off_run': [{'minimum': 3}], 'weekend_shape': [{}],
    'shift_succession': [{'mode': 'forward', 'type_order': [NIGHT, LATE, DAY]}, {'mode': 'avoid', 'from_type_ids': [DAY], 'to_type_ids': [DAY]},
                         {'mode': 'rest_after_series', 'from_type_ids': [DAY], 'series_length': 1, 'rest_days': 3}],
    'together_apart': [{'mode': 'apart', 'person_ids': [FIRST, SECOND]}], 'duty_alternation': [{}],
    'staffing_combinations': [{'groups': [PARTNER], 'combinations': [[2]]}],
    'weekday_rotation': [{}], 'slot_fairness': [{}],
    'day_pairing_limit': [{'maximum': 1, 'window_weeks': 2,
                           'first_where': {'conditions': [{'field': 'assignment_type_ids', 'op': 'any', 'values': [DAY]}]},
                           'second_where': {'conditions': [{'field': 'assignment_type_ids', 'op': 'any', 'values': [NIGHT]}]}}],
    'balance_goal': [GOAL, {**GOAL, 'aim': 'target', 'amount': 9}, {**GOAL, 'aim': 'max_min'}, {**GOAL, 'metric': 'hours'},
                     {**GOAL, 'metric': 'workload', 'aim': 'workload_spread'}, {**GOAL, 'distribution': 'period_spread'},
                     {**GOAL, 'metric': 'pair_exposure', 'aim': 'min_per_pair', 'amount': 9, 'partners': PARTNER},
                     {**GOAL, 'metric': 'pair_exposure', 'distribution': 'pair_limit', 'aim': 'target', 'amount': 0, 'partners': PARTNER},
                     SHARE, {**SHARE, 'share_bound': 'maximum'}]}
# These need trainees with supervisors, a second room, a second weekend or a long gap: the wide rota has them.
WIDE = {'handover_overlap', 'supervision_limit', 'spread_evenly', 'max_consecutive_weekends', 'travel_buffer', 'team_lead_requirement',
        'rest_after_duty_run', 'run_length', 'days_off_run', 'weekend_shape', 'weekday_rotation'}
# These report no finding: the solver and the closure screen ask them directly, and so does `outcome`. That shows whether
# they apply; their strength has no visible sign, so only the rules in force can be compared for it.
ASKED = {'absence_closure', 'allocation_preference', 'allocation_overtime'}


def rota_of(duties, placed, people, ends_on):
    data = snapshot({'zone': 'Europe/London', 'first': '2027-01-01', 'people': people, 'rules': [], 'leave': [], 'duties': duties,
                     'cover': {kind: [0, None] for kind in ('day', 'late', 'night')}, 'placed': placed})
    data['workspace']['ends_on'] = ends_on
    data['quota_context'] = {'start': '2026-12-01T00:00:00+00:00', 'end': '2027-02-28T00:00:00+00:00', 'complete': True, 'publications': []}
    return data


@pytest.fixture(scope='module')
def rota():
    return rota_of([[0, 'day'], [0, 'night'], [1, 'day'], [1, 'late'], [2, 'day'], [2, 'night'], [3, 'day']],
                   [[0, 0], [0, 1], [1, 0], [2, 0], [3, 1], [4, 0], [4, 1], [5, 0], [6, 0], [6, 1]], 3, '2027-01-06')


@pytest.fixture(scope='module')
def wide():
    """Two weekends and a gap; by day two supervisors with two trainees, both paired to the first; at night another room."""
    duties = [[day, kind] for day in (0, 1, 2, 3, 7, 8, 9, 12) for kind in ('day', 'late', 'night')]
    placed = [[n, person] for n, (day, kind) in enumerate(duties) for person in range(4) if (
        kind == 'day' and day not in (3, 7) or kind == 'late' and day in (3, 7) and person == 1
        or kind == 'night' and day in (1, 8) and person == 0)]
    data, since = rota_of(duties, placed, 4, '2027-01-18'), {'starts_on': '2020-01-01', 'ends_on': None, 'active': True}
    supervision = {'trainee_category_ids': [TRAINEE], 'capability_id': SKILL, 'trainees_per_supervisor': None, 'require_pairing': False}
    data['categories'][TRAINEE] = {'id': TRAINEE, 'name': 'Synthetic trainee', **since}
    data['capabilities'][SKILL] = {'id': SKILL, 'name': 'Synthetic skill', **since}
    data['locations'][ANNEX] = {**data['locations'][ROOM], 'id': ANNEX, 'name': 'Synthetic annex'}
    data['grants'] = [{'id': uid(f'grant-{person}'), 'person_id': person, 'department_id': DEPARTMENT, 'capability_id': SKILL,
                       'service_id': None, 'location_id': None, **since} for person in (FIRST, SECOND)]
    data['memberships'] = [{**row, 'category_id': TRAINEE if row['person_id'] in TRAINEES else RANK} for row in data['memberships']]
    data['types'][DAY]['definition']['supervision'] = supervision
    for shift in data['shifts']:
        if shift['assignment_type_id'] == DAY:
            shift['type_snapshot']['definition']['supervision'] = supervision
            for place in shift['participants']:
                trainee = place['person_id'] in TRAINEES
                place.update(participation='trainee' if trainee else 'supervisor', supervisor_person_id=FIRST if trainee else None, team_lead=not trainee)
        elif shift['assignment_type_id'] == NIGHT:
            shift['location_id'] = ANNEX
    return data


def with_rules(rota, records):
    return {**deepcopy(rota), 'policies': [deepcopy(row) for row in records if 'definition' in row],
            'scheduling_facts': [deepcopy(row) for row in records if 'definition' not in row]}


def outcome(rota, *records):
    """What the check reports, the score loses, and the solver and the closure screen are told. "Applies to nobody" is the
    check's own word for a goal that does nothing."""
    data = with_rules(rota, records)
    checked = evaluate(data)
    score = schedule_score(data, checked)
    copies = active_rules(data)
    asked = {**with_rules(rota, ()), 'policies': copies}
    told = [allocation_settings(asked, shift, person, priority_field=field) for shift in asked['shifts'][:3] for person in (FIRST, SECOND)
            for field in ('priority', 'session_priority', 'lead_priority')] if any(copy['kind'] in ASKED for copy in copies) else []
    closing = [found and (found['allow_closure'], found['auto_close']) for shift in asked['shifts'][:3]
               for found in [absence_closure_policy_for(asked, shift, policies=[copy for copy in copies if copy['kind'] == 'absence_closure'])]]
    return (sorted((row['code'], row['severity'], str(row.get('person_id')), str(row.get('shift_id')), row['message'])
                   for row in checked['findings'] if not row['message'].endswith('applies to nobody in this rota')),
            {name: round(part['lost'], 6) for name, part in score['components'].items()},
            [row for row in told if row != (0, False, 0)], [row for row in closing if row])


def assert_the_notice_is_true(rota, build):
    """`build(op)`: the same rule without a date (None), or with one compared by `op`."""
    nothing, plain = outcome(rota), outcome(rota, build(None))
    off = 'active' if 'definition' in build(None) else 'on'
    bites = plain != nothing
    assert notices(build(None)) == []
    for op in ('within', 'before'):
        rule = build(op)
        kept = deepcopy(rule)
        [notice] = notices(rule)
        assert rule == kept
        copies, real = active_rules(with_rules(rota, [rule])), outcome(rota, rule)
        assert notice['mandatory'] == any(copy['definition']['severity'] == 'mandatory' for copy in copies)
        assert (DUTY_RELATIVE_UNPROTECTED in notice['message']) == (notice['mandatory'] and notice['effect'] == 'never')
        assert DUTY_RELATIVE_EFFECTS[notice['effect']] in notice['message']
        if op == 'within':
            assert (notice['effect'], real) == ('every_date', plain)
            if bites and (reported := {row[1] for row in real[0] if row not in nothing[0]}):
                assert ('error' in reported) == notice['mandatory'], reported
        elif notice['effect'] == 'never':
            assert real == nothing
        else:  # it still asks for something, and nothing counts towards it
            assert notice['effect'] == 'never_met' and real != nothing
        # Switched off, it does nothing and has no notice; waiting, it is described as if it were in force.
        idle = {**rule, off: False}
        assert notices(idle) == [] == binding_copies(idle) and outcome(rota, idle) == nothing
        [waiting] = notices({**rule, 'status': 'proposed'})
        assert (waiting['effect'], waiting['mandatory']) == (notice['effect'], notice['mandatory'])
    return bites


@pytest.mark.parametrize('kind,body', [(kind, body) for kind, bodies in BODIES.items() for body in bodies])
def test_an_old_kind_rule_does_what_its_notice_says(rota, wide, kind, body):
    tried = []
    for severity in ('mandatory', 'advisory'):
        def build(op, severity=severity):
            return policy('rule', {'kind': kind, **body}, {'conditions': dated(op)} if op else None, severity)
        try:
            build('within')
        except ValidationError:
            continue  # not a severity this kind can be written with
        tried.append(assert_the_notice_is_true(wide if kind in WIDE else rota, build))
    # Goals over people take no session conditions as an old kind: their catalogue lines below do.
    assert tried or kind in ('balance_goal', 'staffing_combinations')
    assert any(tried) or not tried


@pytest.mark.parametrize('kind', sorted(ALWAYS_MANDATORY_KINDS))
def test_a_safety_rule_stored_as_advisory_is_still_named_mandatory(kind):
    rule = policy('rule', {'kind': kind, **BODIES[kind][0]}, {'conditions': dated('before')})
    rule['definition']['severity'] = 'advisory'
    [notice] = notices(rule)
    assert notice['mandatory'] and {copy['definition']['severity'] for copy in active_rules([rule])} == {'mandatory'}


def catalogue(version, ident, lines, settings=None):
    definition = PolicyDefinition.model_validate({'rule': {'kind': 'catalogue', 'id': ident, 'catalogue_version': version,
        'settings': settings or {}, 'lines': lines}}, context={'stored_goal': True}).model_dump(mode='json')
    return {'id': RULE, 'name': 'rule', 'kind': 'catalogue', 'department_id': DEPARTMENT, 'status': 'active', 'active': True,
            'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': definition}


# A line's numbers are not among its settings, except the priority that an order rank has beside it.
NUMBERS = {(slot['kind'], slot['field']) for entries in CATALOGUE_REGISTRIES.values() for entry in entries.values()
           for slots in entry['numbers'].values() for slot in slots}


def bodies(slot):
    """The bodies that set this number, with the meaning the entry gives it."""
    return [body for body in BODIES[slot['kind']]
            if all(body.get(name, value) == value for name, value in slot['fixed'].items() if name != 'metric')
            and (slot['field'] is None or body.get(slot['field'])) and not (slot['kind'] == 'balance_goal' and slot['field'] is None and 'amount' in body)]


def catalogue_line(key, slot, body, level, op=None, number=0):
    kind, field = slot['kind'], slot['field']
    settings = {name: value for name, value in body.items() if name not in {'kind', field, *slot['fixed']} and ((kind, name) not in NUMBERS or name == 'priority')}
    return {'id': f'00000000-0000-4000-8000-00000000000{number}', 'where': dated(op) if op else None,
            'numbers': {key: {'value': body.get(field) if field else None, 'level': level}}, **({'settings': {kind: settings}} if settings else {})}


SLOTS = [(version, ident, key, n) for version, entries in CATALOGUE_REGISTRIES.items() for ident, entry in entries.items()
         for key, slots in entry['numbers'].items() for n in range(len(slots))]


@pytest.mark.parametrize('version,ident,key,n', SLOTS)
def test_every_number_of_a_catalogue_rule_does_what_its_notice_says(rota, wide, version, ident, key, n):
    slot = CATALOGUE_REGISTRIES[version][ident]['numbers'][key][n]
    tried, problems = [], []
    for body in bodies(slot):
        for level in ('mandatory', 'high', 'low'):
            def build(op, body=body, level=level):
                return catalogue(version, ident, [catalogue_line(key, slot, body, level, op)])
            try:
                active_rules([build('within')])
            except (ValidationError, ValueError) as error:
                problems.append(str(error))  # not a body or level this number can be written with
                continue
            tried.append(assert_the_notice_is_true(wide if slot['kind'] in WIDE else rota, build))
    assert tried, problems
    assert any(tried)


@pytest.mark.parametrize('version', sorted(CATALOGUE_REGISTRIES))
@pytest.mark.parametrize('place', ['rule', 'line'])
@pytest.mark.parametrize('bound,share,op,effect', [
    ('target', .3, 'before', 'never_met'), ('target', 0, 'before', 'never'), ('maximum', .3, 'before', 'never'),
    ('target', .3, 'within', 'every_date'), ('maximum', .3, 'within', 'every_date')])
def test_a_share_counts_only_the_duties_its_date_names(rota, version, place, bound, share, op, effect):
    """No duty meets the date, so nobody has any of the share: that satisfies a cap, and never a target."""
    settings = {'balance_goal': {**{k: v for k, v in SHARE.items() if k != 'kind'}, 'share_bound': bound, 'target_share': share, 'within': dated(op)}}
    line = {'id': '00000000-0000-4000-8000-000000000000', 'numbers': {'apply': {'value': None, 'level': 'medium'}}}
    rule = catalogue(version, 'fair_share', [{**line, **({'settings': settings} if place == 'line' else {})}], settings if place == 'rule' else None)
    [notice] = notices(rule)
    assert (notice['effect'], notice['mandatory']) == (effect, False)
    assert (outcome(rota, rule) == outcome(rota)) == (effect == 'never')


@pytest.mark.parametrize('ident,first,second', [
    ('people_per_session', ('min', 0, 'mandatory'), ('target', 0, 'medium')),
    ('workload_limit', ('apply', 0, 'mandatory'), ('max', 0, 'medium')),
    ('duty_spacing', ('min', 0, 'mandatory'), ('apply', 1, 'medium'))])
def test_each_line_has_its_own_strength(ident, first, second):
    """An advisory line beside a mandatory safety line protects nobody by itself, and is not said to."""
    lines = []
    for number, (key, n, level) in enumerate((first, second)):
        slot = CATALOGUE_REGISTRIES[2][ident]['numbers'][key][n]
        body = next(body for body in BODIES[slot['kind']] if all(body.get(name, value) == value for name, value in slot['fixed'].items()))
        lines.append(catalogue_line(key, slot, body, level, 'before', number))
    said = notices(catalogue(2, ident, lines))
    assert [(notice['line'], notice['effect'], notice['mandatory']) for notice in said] == [(0, 'never', True), (1, 'never', False)]
    assert [DUTY_RELATIVE_UNPROTECTED in notice['message'] for notice in said] == [True, False]


def test_a_goal_switched_off_or_dates_that_never_meet_have_no_notice():
    def goal(level):
        return catalogue(2, 'fair_share', [{**catalogue_line('apply', {'kind': 'balance_goal', 'field': None, 'fixed': {}}, GOAL, level, 'within')}])
    assert notices(goal('off')) == [] != notices(goal('low'))
    rule = goal('low')
    rule['definition']['rule']['lines'][0].update(starts_on='2027-01-01', ends_on='2027-02-01')
    assert [(notice['starts_on'], notice['ends_on']) for notice in notices(rule)] == [('2027-01-01', '2027-02-01')]
    for dates in ({'ends_on': '2027-01-01'}, {'starts_on': '2027-02-01'}):
        assert notices({**rule, **dates}) == []


# Personal limits ------

def fact(kind, ident, version, body_line, *, on=True, status='active', request=None, **data):
    value = SchedulingFactInput.model_validate({'kind': kind, 'person_id': FIRST, 'catalogue_id': ident, 'catalogue_version': version,
        'line': body_line, 'reason': 'Synthetic limit', **data}).model_dump(mode='json')
    return {'id': RULE, 'department_id': DEPARTMENT, 'kind': kind, 'person_id': FIRST, 'status': status, 'on': on, 'revision': 1,
            'request_id': request, 'starts_on': value['line']['starts_on'], 'ends_on': value['line']['ends_on'],
            'data': {'catalogue_id': ident, 'catalogue_version': version, 'line': value['line'],
                     **({'overtime_duty_cap': value['overtime_duty_cap']} if value['overtime_duty_cap'] is not None else {})}}


FACTS = [(kind, ident, version, key, n) for kind, idents in SCHEDULING_FACT_CATALOGUES.items() for version, ident, key, n in SLOTS
         if ident in idents and ident != 'fair_share' and version == (1 if ident in ('overtime_offers', 'protected_time') else 2)]


@pytest.fixture(scope='module')
def overtime(rota):
    data = deepcopy(rota)
    for shift in data['shifts']:
        for place in shift['participants']:
            place['overtime'] = True
    return data


@pytest.mark.parametrize('kind,ident,version,key,n', FACTS)
def test_every_personal_limit_does_what_its_notice_says(rota, wide, kind, ident, version, key, n):
    slot = CATALOGUE_REGISTRIES[version][ident]['numbers'][key][n]
    tried = []
    for body in bodies(slot):
        for level in ('mandatory', 'high', 'low'):
            def build(op, body=body, level=level):
                return fact(kind, ident, version, catalogue_line(key, slot, body, level, op))
            try:
                active_rules([], context={'scheduling_facts': [build('within')]})
            except (ValidationError, ValueError):
                continue  # not a number or level this personal limit can be written with
            tried.append(assert_the_notice_is_true(wide if slot['kind'] in WIDE else rota, build))
    # A workload limit has numbers only, and protected time only its switch.
    assert any(tried) or not tried and (key == 'apply' if kind == 'workload' else kind == 'protected_time')


@pytest.mark.parametrize('cap,request_id,mandatory', [(1, None, True), (None, None, False), (1, uid('request'), False)])
def test_a_standing_overtime_offer_with_a_cap_is_a_mandatory_limit(overtime, cap, request_id, mandatory):
    """The cap is a second, mandatory rule over the same duties; an offer made for one request has none."""
    offers = {'kind': 'allocation_overtime', 'field': None, 'fixed': {}}

    def build(op):
        return fact('overtime_offer', 'overtime_offers', 1, {**catalogue_line('apply', offers, {'volunteer_required': False}, 'medium', op),
            'starts_on': '2027-01-01', 'ends_on': '2027-01-06'}, request=request_id, **({'overtime_duty_cap': cap} if cap else {}))
    assert_the_notice_is_true(overtime, build)
    [notice] = notices(build('before'))
    assert (notice['effect'], notice['mandatory'], notice['starts_on'], notice['ends_on']) == ('never', mandatory, '2027-01-01', '2027-01-06')
    assert ('Overtime offer cap' in str(outcome(overtime, build(None)))) == mandatory


def test_a_personal_amount_of_a_goal_has_no_date_of_its_own():
    """It changes the number of an approved goal. The goal's own conditions decide, and the goal has its own notice."""
    amount = fact('workload', 'workload_limit', 2, catalogue_line('max', {'kind': 'max_duties', 'field': 'maximum', 'fixed': {}},
                                                                 {'maximum': 1, 'window': 'week'}, 'mandatory', 'before'))
    amount.update(kind='target', data={**amount['data'], 'catalogue_id': 'fair_share', 'goal_ref': {'policy_id': uid('goal'), 'revision': 1}})
    assert binding_copies(amount) == [] == notices(amount)


# Several numbers, strengths and dates on one line ------

def by_line(rota, rule):
    """{line: the severities the check reports for it}."""
    found = defaultdict(set)
    for row in finding_observations(evaluate(with_rules(rota, [rule]))):
        if row.get('rule_id') == rule['id'] and not row['message'].endswith('applies to nobody in this rota'):
            found[row['detail'].get('line')].add(row['severity'])
    return dict(found)


BLOCK = {'metric': 'duties', 'starts_on': '2027-01-01', 'ends_on': '2027-01-06'}


@pytest.mark.parametrize('least', ['mandatory', 'medium'])
@pytest.mark.parametrize('most', ['mandatory', 'low'])
@pytest.mark.parametrize('aim', ['high', None])
def test_a_line_with_several_numbers_is_as_strong_as_its_strongest(rota, least, most, aim):
    """Somebody has no duty and somebody has several, so each of the numbers is missed by one of them."""
    numbers = {'min': {'value': 1, 'level': least}, 'max': {'value': 1, 'level': most}, **({'target': {'value': 1, 'level': aim}} if aim else {})}

    def build(op):
        return catalogue(2, 'workload_limit', [{'id': RULE, 'where': dated(op) if op else None, 'numbers': numbers, 'settings': {'block_quota': BLOCK}}])
    assert assert_the_notice_is_true(rota, build)
    assert by_line(rota, build('within'))[0] >= {'error' if level == 'mandatory' else 'warning' for level in (least, most)}


@pytest.mark.parametrize('broad', ['mandatory', 'medium'])
@pytest.mark.parametrize('same_place', [True, False])
@pytest.mark.parametrize('value', [1, None])
def test_an_inherited_strength_is_the_one_the_check_uses(rota, broad, same_place, value):
    """A blank strength comes from the broader line for the same duties, and is mandatory where there is none."""
    slot = {'kind': 'max_duties', 'field': 'maximum', 'fixed': {}}

    def build(op):
        everyone = catalogue_line('max', slot, {'maximum': 1, 'window': 'week'}, broad, op)
        one = {**catalogue_line('max', slot, {'maximum': value, 'window': 'week'}, None, op, 1),
               'who': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [FIRST]}]}}
        if not same_place:
            one['where'] = {'match': 'all', 'conditions': [*(one['where'] or {'conditions': []})['conditions'],
                                                           {'field': 'service_ids', 'op': 'any', 'values': [CLINIC]}]}
        return catalogue(2, 'workload_limit', [everyone, one])
    said = {notice['line']: notice for notice in notices(build('within'))}
    reported = by_line(rota, build('within'))
    assert set(said) == set(reported) == ({0, 1} if value else {0})
    assert {line: 'error' in found for line, found in reported.items()} == {line: notice['mandatory'] for line, notice in said.items()}
    never = {notice['line']: (notice['effect'], notice['mandatory']) for notice in notices(build('before'))}
    assert never == {line: ('never', notice['mandatory']) for line, notice in said.items()} and by_line(rota, build('before')) == {}


def quota(op, block, dates, *, old=False):
    """A minimum in a block that somebody misses, under a rule or a line with dates of its own."""
    if old:
        return {**policy('rule', {'kind': 'block_quota', 'comparison': 'minimum', 'amount': 1, **block}, {'conditions': dated(op)} if op else None), **dates}
    return catalogue(2, 'workload_limit', [{'id': RULE, 'where': dated(op) if op else None, 'numbers': {'min': {'value': 1, 'level': 'mandatory'}},
                                            'settings': {'block_quota': block}, **dates}])


@pytest.mark.parametrize('old', [True, False])
@pytest.mark.parametrize('op', ['before', 'within'])
@pytest.mark.parametrize('block,dates,span', [
    (('2027-01-01', '2027-01-06'), ('2020-01-01', None), ('2027-01-01', '2027-01-06')),
    (('2027-01-01', '2027-01-06'), ('2027-01-03', None), ('2027-01-03', '2027-01-06')),    # clipped by the rule
    (('2027-01-01', '2027-01-06'), ('2020-01-01', '2027-01-04'), ('2027-01-01', '2027-01-04')),
    (('2026-06-01', '2026-12-01'), ('2020-01-01', None), ('2026-06-01', '2026-12-01')),    # over before this rota
    (('2026-06-01', '2026-12-01'), ('2027-01-01', None), None),                            # over before the rule began
    (('2027-06-01', '2027-07-01'), ('2020-01-01', '2027-06-01'), None)])                   # begins when the rule ends
def test_a_block_is_described_on_its_own_days_only(rota, old, op, block, dates, span):
    block = {'metric': 'duties', 'starts_on': block[0], 'ends_on': block[1]}
    dates = {'starts_on': dates[0], 'ends_on': dates[1]}
    said = notices(quota(op, block, dates, old=old))
    assert [(notice['starts_on'], notice['ends_on'], notice['mandatory']) for notice in said] == ([(*span, True)] if span else [])
    # Said for this rota exactly when the same rule without the date is checked in it.
    here = [notice for notice in said if within(notice, rota['workspace']['starts_on'], rota['workspace']['ends_on'])]
    assert bool(here) == bool(by_line(rota, quota(None, block, dates, old=old)))


def test_a_mandatory_number_whose_block_has_ended_leaves_the_advisory_one(rota):
    """One line, two rules: a mandatory minimum until June and a weekly preference with no end."""
    rule = catalogue(2, 'workload_limit', [{'id': RULE, 'where': dated('within'), 'settings': {'max_duties': {'window': 'week'}},
        'numbers': {'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 1, 'level': 'medium'}}}],
        {'block_quota': {'metric': 'duties', 'starts_on': '2026-01-01', 'ends_on': '2026-06-01'}})
    said = notices(rule)
    assert [(notice['line'], notice['starts_on'], notice['ends_on'], notice['mandatory']) for notice in said] == [
        (0, '2026-01-01', '2026-06-01', True), (0, '2020-01-01', None, False)]
    assert [notice['mandatory'] for notice in said if within(notice, '2027-01-01', '2027-01-06')] == [False]
    assert by_line(rota, rule) == {0: {'warning'}}
