"""Each notice about a date relative to the duty says what the rules in force, the rota check and the score really do.

Every kind of rule and every number of every catalogue rule is read three ways on one busy rota: without a date, with one
every duty meets, and with one no duty meets. What the check and the score then do decides what the notice may say."""
from copy import deepcopy

import pytest
from pydantic import ValidationError

from packages.contracts.rule_catalogue import CATALOGUE_REGISTRIES
from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS, DUTY_RELATIVE_EFFECTS, DUTY_RELATIVE_UNPROTECTED, PolicyDefinition
from packages.domain.conditions import active_rules
from packages.domain.duty_relative_dates import notices
from packages.domain.score import schedule_score
from packages.domain.validation import evaluate
from tests.rota_strategies import CLINIC, DEPARTMENT, RANK, ROOM, policy, snapshot, uid

DAY, LATE, NIGHT = (uid(kind) for kind in ('day', 'late', 'night'))
FIRST, SECOND = uid('p0'), uid('p1')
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
    'travel_buffer': [{'from_location_id': ROOM, 'to_location_id': uid('other-room'), 'minutes': 60}],
    'block_quota': [{**QUOTA, 'comparison': 'minimum', 'amount': 9}, {**QUOTA, 'comparison': 'maximum', 'amount': 1},
                    {**QUOTA, 'comparison': 'target', 'amount': 9}],
    'minimum_cover': [{'minimum': 3}], 'maximum_participants': [{'maximum': 1}],
    'supervision_limit': [{'mode': 'capacity', 'maximum': 1}, {'mode': 'allowed_ranks', 'trainee_category_ids': [RANK]}],
    'spread_evenly': [{'maximum_gap': 1}], 'supervision_continuity': [{'minimum_pairings': 1}], 'team_lead_requirement': [{'minimum': 1}],
    'absence_closure': [{}], 'allocation_preference': [{'priority': 10}], 'allocation_overtime': [{}],
    'run_length': [{'minimum': 4, 'maximum': 5}], 'days_off_run': [{'minimum': 3}], 'weekend_shape': [{}],
    'shift_succession': [{'mode': 'forward', 'type_order': [NIGHT, LATE, DAY]}, {'mode': 'avoid', 'from_type_ids': [DAY], 'to_type_ids': [DAY]},
                         {'mode': 'rest_after_series', 'from_type_ids': [DAY], 'series_length': 1, 'rest_days': 3}],
    'together_apart': [{'mode': 'apart', 'person_ids': [FIRST, SECOND]}], 'duty_alternation': [{}],
    'staffing_combinations': [{'groups': [PARTNER], 'combinations': [[2]]}],
    'balance_goal': [GOAL, {**GOAL, 'aim': 'target', 'amount': 9}, {**GOAL, 'aim': 'max_min'}, {**GOAL, 'metric': 'hours'},
                     {**GOAL, 'metric': 'workload', 'aim': 'workload_spread'}, {**GOAL, 'distribution': 'period_spread'},
                     {**GOAL, 'metric': 'pair_exposure', 'aim': 'min_per_pair', 'amount': 9, 'partners': PARTNER},
                     {**GOAL, 'metric': 'pair_exposure', 'distribution': 'pair_limit', 'aim': 'target', 'amount': 0, 'partners': PARTNER},
                     SHARE, {**SHARE, 'share_bound': 'maximum'}]}
# This rota has no supervision, travel, wishes or second weekend, so these have nothing to report either way.
QUIET = {'handover_overlap', 'supervision_limit', 'spread_evenly', 'max_consecutive_weekends', 'travel_buffer', 'absence_closure',
         'allocation_preference', 'allocation_overtime', 'team_lead_requirement', 'rest_after_duty_run', 'run_length', 'days_off_run', 'weekend_shape'}


@pytest.fixture(scope='module')
def rota():
    data = snapshot({'zone': 'Europe/London', 'first': '2027-01-01', 'people': 3, 'rules': [], 'leave': [],
                     'duties': [[0, 'day'], [0, 'night'], [1, 'day'], [1, 'late'], [2, 'day'], [2, 'night'], [3, 'day']],
                     'cover': {kind: [0, None] for kind in ('day', 'late', 'night')},
                     'placed': [[0, 0], [0, 1], [1, 0], [2, 0], [3, 1], [4, 0], [4, 1], [5, 0], [6, 0], [6, 1]]})
    data['quota_context'] = {'start': '2026-12-01T00:00:00+00:00', 'end': '2027-02-28T00:00:00+00:00', 'complete': True, 'publications': []}
    return data


def outcome(rota, *rules):
    """What the check reports and the score loses. "Applies to nobody" is the check's own word for a goal that does nothing."""
    data = {**deepcopy(rota), 'policies': deepcopy(list(rules))}
    checked = evaluate(data)
    score = schedule_score(data, checked)
    return (sorted((row['code'], row['severity'], str(row.get('person_id')), str(row.get('shift_id')), row['message'])
                   for row in checked['findings'] if not row['message'].endswith('applies to nobody in this rota')),
            {name: round(part['lost'], 6) for name, part in score['components'].items()})


def assert_the_notice_is_true(rota, build):
    """`build(op)`: the same rule without a date (None), or with one compared by `op`."""
    nothing, plain = outcome(rota), outcome(rota, build(None))
    bites = plain != nothing
    assert notices(build(None)) == []
    for op in ('within', 'before'):
        rule = build(op)
        kept = deepcopy(rule)
        [notice] = notices(rule)
        assert rule == kept
        copies, real = active_rules([rule]), outcome(rota, rule)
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
        off = {**rule, 'active': False}
        assert notices(off) == [] == active_rules([off]) and outcome(rota, off) == nothing
        [waiting] = notices({**rule, 'status': 'proposed'})
        assert (waiting['effect'], waiting['mandatory']) == (notice['effect'], notice['mandatory'])
    return bites


@pytest.mark.parametrize('kind,body', [(kind, body) for kind, bodies in BODIES.items() for body in bodies])
def test_an_old_kind_rule_does_what_its_notice_says(rota, kind, body):
    tried = []
    for severity in ('mandatory', 'advisory'):
        def build(op, severity=severity):
            return policy('rule', {'kind': kind, **body}, {'conditions': dated(op)} if op else None, severity)
        try:
            build('within')
        except ValidationError:
            continue  # not a severity this kind can be written with
        tried.append(assert_the_notice_is_true(rota, build))
    # Goals over people take no session conditions as an old kind: their catalogue lines below do.
    assert tried or kind in ('balance_goal', 'staffing_combinations')
    assert any(tried) or not tried or kind in QUIET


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


# A line's numbers are not among its settings.
NUMBERS = {(slot['kind'], slot['field']) for entries in CATALOGUE_REGISTRIES.values() for entry in entries.values()
           for slots in entry['numbers'].values() for slot in slots}


def catalogue_line(key, slot, body, level, op=None, number=0):
    kind, field = slot['kind'], slot['field']
    settings = {name: value for name, value in body.items() if name not in {'kind', *slot['fixed']} and (kind, name) not in NUMBERS}
    return {'id': f'00000000-0000-4000-8000-00000000000{number}', 'where': dated(op) if op else None,
            'numbers': {key: {'value': body.get(field) if field else None, 'level': level}}, **({'settings': {kind: settings}} if settings else {})}


SLOTS = [(version, ident, key, n) for version, entries in CATALOGUE_REGISTRIES.items() for ident, entry in entries.items()
         for key, slots in entry['numbers'].items() for n in range(len(slots))]


@pytest.mark.parametrize('version,ident,key,n', SLOTS)
def test_every_number_of_a_catalogue_rule_does_what_its_notice_says(rota, version, ident, key, n):
    slot = CATALOGUE_REGISTRIES[version][ident]['numbers'][key][n]
    tried, problems = [], []
    for body in BODIES[slot['kind']]:
        if any(name in body and body[name] != value for name, value in slot['fixed'].items() if name != 'metric'):
            continue
        if slot['kind'] == 'balance_goal' and ('amount' in body) != (slot['field'] == 'amount'):
            continue  # an amount to aim for is the line's own number
        for level in ('mandatory', 'high', 'low'):
            def build(op, body=body, level=level):
                return catalogue(version, ident, [catalogue_line(key, slot, body, level, op)])
            try:
                active_rules([build('within')])
            except (ValidationError, ValueError) as error:
                problems.append(str(error))  # not a body or level this number can be written with
                continue
            tried.append(assert_the_notice_is_true(rota, build))
    assert tried, problems
    assert any(tried) or slot['kind'] in QUIET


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
