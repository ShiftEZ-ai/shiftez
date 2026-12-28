"""A maximum counts one way: a limit (all work, everywhere) or a quota (this department's rota, any overtime filter).

A line can name both. The settings must then agree, or the rule is refused before it is saved. A saved line keeps the
reading it always had and is shown for review. An edit never turns a limit into a quota behind the author's back.
"""
import copy
import uuid
from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError

from packages.contracts.schemas import CatalogueRule, PolicyDefinition, RequirementSegment
from packages.domain.conditions import active_rules
from packages.domain.cp_sat import generate as cp_sat_generate
from packages.domain.generation import generate as greedy_generate
from packages.domain.quota_capacity import DutyCapacity
from packages.domain.rule_lines import attention, line_relations, outranking_by_number, uncounted_elsewhere
from packages.domain.validation import evaluate, finding_observations
from .test_exact_workload_proration import duty
from .test_finding_causes import cause_data, cause_snapshot, uid
from .test_mandatory_quota_capacity import opportunities
from .test_quota_working_day_proration import working_data

WEEK = {'starts_on': '2026-09-27', 'ends_on': '2026-10-04'}
LIMIT = {'max_duties': {'window': 'week'}}
ONLY = {'block_quota': {'metric': 'duties', 'overtime': 'only', 'window_alignment': 'calendar_week', **WEEK}}
BOTH = {**LIMIT, **ONLY}
REGULAR, OVERTIME = '2026-09-29', '2026-09-30'
# (family settings, line settings, what the maximum counts, is it ambiguous)
SHAPES = [
    pytest.param({}, {}, 'max_duties', False, id='no-ceiling-settings'),
    pytest.param(BOTH, BOTH, 'max_duties', True, id='both-on-family-and-line'),
    pytest.param({}, ONLY, 'block_quota', False, id='overtime-quota-only'),
    pytest.param(BOTH, ONLY, 'block_quota', False, id='both-on-family-quota-on-line'),
]


def person(pid):
    return {'conditions': [{'field': 'person_ids', 'values': [pid]}]}


def line(maximum=0, settings=None, **more):
    return {'id': str(uuid.uuid4()), 'numbers': {'max': {'value': maximum}}, 'settings': copy.deepcopy(settings or {}), **more}


def body(*lines, settings=None, **more):
    return {'kind': 'catalogue', 'catalogue_version': 2, 'id': 'workload_limit', 'settings': copy.deepcopy(settings or {}),
            'lines': [copy.deepcopy(row) for row in lines], **more}


def policy_row(data, name):
    return {'id': uid(name), 'name': 'Constructed ' + name, 'department_id': data['workspace']['department_id'],
            'revision': 1, 'status': 'active', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}


def saved(data, *lines, settings=None, name='counting', **more):
    """A stored rule version, as an earlier release could have written it."""
    definition = PolicyDefinition.model_validate({'rule': body(*lines, settings=settings, **more)},
                                                 context={'historical': True}).model_dump(mode='json')
    row = {**policy_row(data, name), 'kind': 'catalogue', 'definition': definition}
    data['policies'].append(row)
    return row


def author(*lines, settings=None, **more):
    return PolicyDefinition.model_validate({'rule': body(*lines, settings=settings, **more)}, context={'authoring': True})


def codes(data, pid):
    """The maximum findings on this person's rota."""
    return {f['code'] for f in finding_observations(evaluate(data)) if f.get('person_id') == pid
            and f['code'] in {'MAX_DUTIES', 'MAX_HOURS', 'QUOTA_ABOVE_MAXIMUM'}}


@pytest.fixture
def two_kinds(working_data):
    """A regular session, then an extra-cover session that only overtime may fill, each asking for one person."""
    data, pid = working_data
    regular, extra = opportunities(data, (REGULAR, '08:00'), (OVERTIME, '08:00'))
    kind = data['types'][regular['assignment_type_id']]
    kind['definition']['requirements'] = [RequirementSegment(minimum=1, maximum=1).model_dump(mode='json')]
    regular['type_snapshot'] = copy.deepcopy(kind)
    kind = copy.deepcopy(kind)
    kind.update(id=uid('extra-cover-type'), name='Extra cover')
    kind['definition'] = {**kind['definition'], 'extra_cover': True, 'extra_cover_unfilled': 'open'}
    data['types'][kind['id']] = kind
    extra.update(assignment_type_id=kind['id'], type_snapshot=copy.deepcopy(kind))
    offer = PolicyDefinition.model_validate({'rule': {'kind': 'allocation_overtime'}, 'scope': {'person_id': pid},
                                             'severity': 'advisory'}).model_dump(mode='json')
    data['policies'].append({**policy_row(data, 'overtime-offer'), 'kind': 'allocation_overtime', 'definition': offer})
    data['planning_population'] = {regular['id']: [pid], extra['id']: [pid]}
    return data, pid, regular, extra


def chosen(data, pid, generate=cp_sat_generate):
    """{session: is it overtime} for what the engine gives this person; no input changes."""
    frozen = copy.deepcopy(data)
    result = generate(data, 10, deterministic=True)
    assert data == frozen
    assert result.get('search_stop', {}).get('reason') != 'time_limit'
    return {row['shift_id']: row['participant']['overtime'] for row in result['additions']
            if row['participant']['person_id'] == pid}


def recorded(data, pid, *, overtime, day=REGULAR, **times):
    trial = copy.deepcopy(data)
    duty(trial, pid, day, overtime=overtime, start=times.get('start', '14:00'), end=times.get('end', '18:00'))
    return codes(trial, pid)


@pytest.mark.parametrize('family,own,kind,ambiguous', SHAPES)
def test_every_input_shape_counts_one_way_or_is_refused(two_kinds, family, own, kind, ambiguous):
    data, pid, regular, extra = two_kinds
    row = line(0, own)
    stored = saved(data, row, settings=family)
    [resolved] = [p for p in active_rules(data) if p['id'] == stored['id']]
    assert resolved['definition']['rule']['kind'] == kind  # a saved version keeps its reading
    assert resolved['definition']['severity'] == 'mandatory'
    if ambiguous:
        with pytest.raises(ValidationError, match='regular duties'):
            author(row, settings=family)
    else:
        author(row, settings=family)

    given = chosen(data, pid)
    if kind == 'block_quota':
        assert given == {regular['id']: False}
        assert recorded(data, pid, overtime=False) == set()
        assert recorded(data, pid, overtime=True) == {'QUOTA_ABOVE_MAXIMUM'}
    else:
        assert given == {}
        assert recorded(data, pid, overtime=False) == {'MAX_DUTIES'}
        assert recorded(data, pid, overtime=True) == {'MAX_DUTIES'}


@pytest.mark.parametrize('family,own,kind,ambiguous', SHAPES)
def test_only_an_ambiguous_saved_version_is_flagged_and_none_is_rewritten(two_kinds, family, own, kind, ambiguous):
    data, pid, *_ = two_kinds
    stored = saved(data, line(0, own), settings=family)
    before = copy.deepcopy(stored)
    [ident] = [row['id'] for row in stored['definition']['rule']['lines']]
    found = [x for x in attention([stored], {ident: {pid}}, '2026-09-27') if x['kind'] == 'ambiguous_count']
    assert [x['line_ids'] for x in found] == ([[ident]] if ambiguous else [])
    # Reviewed by a person: no edit is recommended, and none is offered.
    assert all(not fix['ops'] for x in found for fix in x['fixes'])
    assert stored == before
    CatalogueRule.model_validate(stored['definition']['rule'])  # still readable without an authoring context


@pytest.mark.parametrize('generate', [cp_sat_generate, greedy_generate])
def test_regular_and_overtime_lines_bind_independently(two_kinds, generate):
    data, pid, regular, extra = two_kinds
    bases = {name: copy.deepcopy(data) for name in ('none', 'overtime', 'regular')}
    saved(bases['overtime'], line(0, ONLY))
    exclude = {'block_quota': {**ONLY['block_quota'], 'overtime': 'exclude'}}
    saved(bases['regular'], line(0, exclude))
    given = {name: chosen(value, pid, generate) for name, value in bases.items()}
    assert given['none'] == {regular['id']: False, extra['id']: True}
    assert given['overtime'] == {regular['id']: False}
    # The offer may cover the regular session as overtime; what the line prohibits is regular work.
    assert given['regular'][extra['id']] is True and False not in given['regular'].values()


@pytest.mark.parametrize('mode', ['fill_gaps', 'rebalance'])
def test_repair_keeps_a_regular_duty_beside_an_overtime_prohibition(two_kinds, mode):
    data, pid, regular, extra = two_kinds
    regular['participants'] = [{'id': uid('kept'), 'shift_id': regular['id'], 'person_id': pid, 'start': regular['start'],
        'end': regular['end'], 'participation': 'staff', 'team_lead': False, 'overtime': False, 'revision': 1}]
    saved(data, line(0, ONLY))
    data['generation_options'] = {**(data.get('generation_options') or {}), 'mode': mode}
    result = cp_sat_generate(data, 10, deterministic=True)
    removed = {row['shift_id'] for row in result['removals']}
    added = {row['shift_id'] for row in result['additions']}
    assert regular['id'] not in removed or regular['id'] in added
    assert extra['id'] not in added


@pytest.mark.parametrize('maximum', [1, 2])
def test_a_nonzero_overtime_limit_counts_overtime_alone(working_data, maximum):
    data, pid = working_data
    saved(data, line(maximum, ONLY))
    for day in ('2026-09-27', '2026-09-28', '2026-09-29'):
        duty(data, pid, day)
    for number, day in enumerate(('2026-09-27', '2026-09-28', '2026-09-29'), 1):
        duty(data, pid, day, start='14:00', end='18:00', overtime=True)
        assert codes(data, pid) == ({'QUOTA_ABOVE_MAXIMUM'} if number > maximum else set())


@pytest.mark.parametrize('source', ['offer', 'separate_rule'])
def test_a_positive_personal_allowance_does_not_lift_the_prohibition(two_kinds, source):
    from packages.domain.rule_lines import overtime_offer_quota

    data, pid, regular, extra = two_kinds
    if source == 'offer':
        fact = {'id': uid('offer'), 'revision': 1, 'kind': 'overtime_offer', 'person_id': pid, 'status': 'active',
                'department_id': data['workspace']['department_id'], 'starts_on': WEEK['starts_on'], 'ends_on': WEEK['ends_on'],
                'data': {'catalogue_id': 'overtime_offers', 'line': {
                    'id': uid('offer-line'), 'numbers': {'apply': {'value': None, 'level': 'medium'}}}}}
        data['policies'].append(overtime_offer_quota(fact, 2))
    else:
        saved(data, line(2, ONLY, who=person(pid)), name='personal-allowance')
    assert chosen(data, pid) == {regular['id']: False, extra['id']: True}
    saved(data, line(0, ONLY))
    assert chosen(data, pid) == {regular['id']: False}
    assert recorded(data, pid, overtime=True) == {'QUOTA_ABOVE_MAXIMUM'}


def test_a_rank_line_prohibits_overtime_for_that_rank_only(two_kinds):
    data, pid, regular, extra = two_kinds
    rank = next(row['category_id'] for row in data['memberships'] if row['person_id'] == pid)
    other = {**copy.deepcopy(data['categories'][rank]), 'id': uid('another-rank'), 'name': 'Another rank'}
    data['categories'][other['id']] = other
    for ident, given in ((rank, {regular['id']: False}), (other['id'], {regular['id']: False, extra['id']: True})):
        trial = copy.deepcopy(data)
        saved(trial, line(0, ONLY, who={'conditions': [{'field': 'category_ids', 'values': [ident]}]}))
        assert chosen(trial, pid) == given


def test_a_line_inherits_the_family_overtime_filter_without_banning_regular_work(two_kinds):
    data, pid, regular, extra = two_kinds
    saved(data, line(0), settings=ONLY)
    assert chosen(data, pid) == {regular['id']: False}
    with pytest.raises(ValidationError, match='regular duties'):  # the limit on the line hides the family's filter
        author(line(0, LIMIT), settings=ONLY)
    author(line(0, LIMIT), line(0, ONLY))  # a full ban and an overtime ban, each said on its own line


def test_an_overnight_overtime_duty_counts_in_the_week_it_starts(working_data):
    data, pid = working_data
    data['workspace']['ends_on'] = '2026-10-11'
    second = {'block_quota': {**ONLY['block_quota'], 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}}
    night = duty(data, pid, '2026-10-03', start='20:00', end='23:00', overtime=True)
    night['end'] = night['participants'][0]['end'] = '2026-10-04T08:00:00+02:00'
    after, before = copy.deepcopy(data), copy.deepcopy(data)
    saved(before, line(0, ONLY))
    saved(after, line(0, second))
    assert codes(before, pid) == {'QUOTA_ABOVE_MAXIMUM'} and codes(after, pid) == set()


@pytest.mark.parametrize('day,barred', [('2026-09-28', False), ('2026-09-29', True), ('2026-09-30', True), ('2026-10-01', False)])
def test_line_validity_dates_bound_the_prohibition(two_kinds, day, barred):
    data, pid, regular, extra = two_kinds
    saved(data, line(0, ONLY, starts_on='2026-09-29', ends_on='2026-10-01'))
    assert (recorded(data, pid, overtime=True, day=day) == {'QUOTA_ABOVE_MAXIMUM'}) is barred
    assert recorded(data, pid, overtime=False, day=day) == set()
    for name in ('start', 'end'):
        extra[name] = extra[name].replace(OVERTIME, day)
    assert (extra['id'] in chosen(data, pid)) is not barred


def bound(kind):
    return {'max': {'policy_id': uid('source'), 'revision': 1, 'number_key': 'max', 'primitive_kind': kind,
                    'precedence_partition': 'original-policy'}}


@pytest.mark.parametrize('kind', ['max_duties', 'block_quota'])
def test_an_explicit_source_binding_is_the_counting_mode(two_kinds, kind):
    data, pid, regular, extra = two_kinds
    row = line(0, BOTH, source_bindings=bound(kind))
    [authored] = author(row, settings=BOTH).model_dump(mode='json')['rule']['lines']
    stored = saved(data, row, settings=BOTH)
    [kept] = stored['definition']['rule']['lines']
    for binding in (authored['source_bindings']['max'], kept['source_bindings']['max']):
        assert {key: binding[key] for key in bound(kind)['max']} == bound(kind)['max']
    [resolved] = [p for p in active_rules(data) if p['definition']['rule'].get('kind') in ('max_duties', 'block_quota')]
    assert resolved['definition']['rule']['kind'] == kind
    assert chosen(data, pid) == ({regular['id']: False} if kind == 'block_quota' else {})
    assert not [x for x in attention([stored], {kept['id']: {pid}}, '2026-09-27') if x['kind'] == 'ambiguous_count']


@pytest.mark.parametrize('settings,own,refused', [
    pytest.param({'max_duties': {}, 'block_quota': {'window_alignment': 'calendar_week'}}, {}, False, id='same-week'),
    pytest.param({'max_duties': {}, 'block_quota': {'window_alignment': 'calendar_month'}}, {}, True, id='week-and-month'),
    pytest.param({'max_duties': {'include_overtime': False}, 'block_quota': {'overtime': 'exclude'}}, {}, False, id='same-overtime'),
    pytest.param({'max_duties': {}, 'block_quota': {'overtime': 'exclude'}}, {}, True, id='other-overtime'),
    pytest.param({'max_duties': {}, 'block_quota': {'metric': 'session_units'}}, {}, True, id='other-measure'),
    pytest.param({'max_duties': {}, 'max_hours': {}}, {}, True, id='two-limits'),
    pytest.param({'max_duties': {}, 'max_hours': {}}, {'max_hours': {'window': 'week'}}, False, id='line-chooses'),
    pytest.param({'max_duties': {'window': 'rolling', 'window_days': 14},
                  'block_quota': {'window_alignment': 'rolling', 'window_days': 14}}, {}, False, id='same-run'),
])
def test_two_settings_are_accepted_only_when_they_say_the_same(settings, own, refused):
    if refused:
        with pytest.raises(ValidationError, match='only one'):
            author(line(3, own), settings=settings)
    else:
        author(line(3, own), settings=settings)


# ---- A limit keeps the work it counts elsewhere -------------------------------------------------------------------

def elsewhere(data, pid, day=REGULAR):
    data['availability'].append({'id': uid('elsewhere-' + day), 'person_id': pid, 'kind': 'external_commitment',
                                 'start': f'{day}T14:00:00+02:00', 'end': f'{day}T18:00:00+02:00'})


@pytest.mark.parametrize('kind,measure,amount', [
    ('max_duties', 'duties', 1), ('max_hours', 'scheduled_hours', 4),
    # The other measure is no way around it: the quota counts this department's rota only, whatever it measures.
    ('max_hours', 'duties', 4), ('max_duties', 'scheduled_hours', 1)])
@pytest.mark.parametrize('typed', [
    pytest.param({'numbers': {'min': {'value': 1}}, 'period': {'kind': 'calendar_week'}}, id='minimum'),
    pytest.param({'numbers': {'target': {'value': 1, 'level': 'medium'}}, 'period': {'kind': 'calendar_week'}}, id='target'),
    pytest.param({'period': {'kind': 'calendar_month'}}, id='month'),
])
def test_a_typed_edit_never_turns_a_named_limit_into_a_quota(kind, measure, amount, typed):
    row = line(amount, {kind: {'include_overtime': True}}, measure=measure, period=typed['period'])
    row['numbers'].update(typed.get('numbers', {}))
    with pytest.raises(ValidationError, match='work elsewhere'):
        CatalogueRule.model_validate(body(row))


@pytest.mark.parametrize('kind,measure,amount', [('max_duties', 'duties', 1), ('max_hours', 'scheduled_hours', 4)])
def test_work_elsewhere_still_counts_beside_a_separate_minimum_and_month(two_kinds, kind, measure, amount):
    """What the refusal asks for, a line of its own, keeps the limit whole in the check, both engines and capacity."""
    data, pid, regular, extra = two_kinds
    elsewhere(data, pid)
    quota = {'block_quota': {'metric': measure, **WEEK}}
    aim = line(0, {'block_quota': {**quota['block_quota'], 'window_alignment': 'calendar_week'}})
    aim['numbers'] = {'target': {'value': amount, 'level': 'medium'}}
    month = line(40, {'block_quota': {**quota['block_quota'], 'window_alignment': 'calendar_month'}})
    limit = line(amount, {kind: {'window': 'week'}})
    author(limit, aim, month)
    saved(data, limit, aim, month)
    code = kind.upper()
    assert chosen(data, pid) == chosen(data, pid, greedy_generate) == {}
    assert recorded(data, pid, overtime=False, day=OVERTIME) == {code}
    # The same limit read as a quota loses the work elsewhere: this is what a silent switch would have allowed.
    lost = copy.deepcopy(data)
    lost['policies'] = [p for p in lost['policies'] if p['kind'] != 'catalogue']
    saved(lost, line(amount, {'block_quota': {**quota['block_quota'], 'window_alignment': 'calendar_week'}}))
    assert len(chosen(lost, pid)) == 1


@pytest.mark.parametrize('kind,measure', [('max_duties', 'duties'), ('max_hours', 'scheduled_hours'), ('max_hours', 'duties')])
@pytest.mark.parametrize('typed', [
    pytest.param({'numbers': {}, 'period': {'kind': 'calendar_month'}}, id='month'),
    pytest.param({'numbers': {}, 'period': {'kind': 'rolling', 'days': 40}}, id='forty-days'),
    pytest.param({'numbers': {'min': {'value': 1}}, 'period': {'kind': 'calendar_week'}}, id='minimum'),
    pytest.param({'numbers': {'target': {'value': 1, 'level': 'medium'}}, 'period': {'kind': 'calendar_week'}}, id='target'),
])
def test_no_limit_leaves_no_maximum_to_keep_beside_a_quota(kind, measure, typed):
    """An explicit "No limit" may keep the options of the limit it had: there is no work elsewhere left to count."""
    row = line(None, {kind: {'include_overtime': False}}, measure=measure, period=typed['period'])
    row['numbers'].update(typed['numbers'])
    [parsed] = CatalogueRule.model_validate(body(row)).model_dump(mode='json')['lines']
    assert parsed['numbers']['max']['value'] is None
    assert set(parsed['settings']) == {'block_quota'}
    assert (parsed['settings']['block_quota']['metric'], parsed['settings']['block_quota']['overtime']) == (measure, 'exclude')
    author(row)
    row['numbers']['max'] = {'value': 0}  # a prohibition is a maximum
    with pytest.raises(ValidationError, match='work elsewhere'):
        CatalogueRule.model_validate(body(row))


@pytest.mark.parametrize('kind,measure,limit,own,least,outside', [
    pytest.param('max_hours', 'scheduled_hours', 48, 48, 4, 44, id='hours-same'),
    pytest.param('max_hours', 'scheduled_hours', 48, 40, 4, 44, id='hours-lower'),
    pytest.param('max_duties', 'duties', 2, 2, 1, 4, id='duties'),
])
def test_a_persons_minimum_and_maximum_never_drop_the_limit_that_counts_work_elsewhere(
        two_kinds, kind, measure, limit, own, least, outside):
    """Everyone's weekly limit stays beside a person's own minimum and maximum, which count this department's rota only."""
    data, pid, regular, extra = two_kinds
    mine = line(own, {'block_quota': {'metric': measure, 'window_alignment': 'calendar_week', **WEEK}}, who=person(pid))
    mine['numbers']['min'] = {'value': least}
    saved(data, line(limit, {kind: {'window': 'week'}}), mine)
    for generate in (cp_sat_generate, greedy_generate):
        assert chosen(data, pid, generate) == {regular['id']: False, extra['id']: True}  # nothing elsewhere: both fit
    start = datetime.fromisoformat('2026-09-30T14:00:00+02:00')
    data['availability'].append({'id': uid('elsewhere-long'), 'person_id': pid, 'kind': 'external_commitment',
                                 'start': start.isoformat(), 'end': (start + timedelta(hours=outside)).isoformat()})
    for generate in (cp_sat_generate, greedy_generate):
        assert chosen(data, pid, generate) == {regular['id']: False}
    duty(data, pid, REGULAR)
    assert codes(data, pid) == set()
    duty(data, pid, OVERTIME)
    assert {f['severity'] for f in finding_observations(evaluate(data))
            if f['code'] == kind.upper() and f.get('person_id') == pid} == {'error'}
    assert codes(data, pid) == {kind.upper()}


HOURS_LIMIT, HOURS_QUOTA = {'max_hours': {'window': 'week'}}, {'block_quota': {
    'metric': 'scheduled_hours', 'window_alignment': 'calendar_week', **WEEK}}


@pytest.mark.parametrize('broad,own,level,replaced,uncounted', [
    pytest.param((48, HOURS_LIMIT), (48, HOURS_QUOTA), 'mandatory', False, False, id='same'),
    pytest.param((48, HOURS_LIMIT), (40, HOURS_QUOTA), 'mandatory', False, False, id='lower'),
    # Master ruling 19 Nov: a higher number is the person's approved exception. It replaces the limit and is listed.
    pytest.param((48, HOURS_LIMIT), (60, HOURS_QUOTA), 'mandatory', True, True, id='higher'),
    pytest.param((48, HOURS_LIMIT), (None, HOURS_QUOTA), 'mandatory', True, False, id='no-limit'),
    pytest.param((48, HOURS_LIMIT), (60, HOURS_LIMIT), 'mandatory', True, False, id='higher-limit'),
    pytest.param((48, HOURS_LIMIT), (40, HOURS_LIMIT), 'mandatory', True, False, id='lower-limit'),
    pytest.param((48, HOURS_QUOTA), (40, HOURS_LIMIT), 'mandatory', True, False, id='limit-for-quota'),
    pytest.param((48, HOURS_QUOTA), (40, HOURS_QUOTA), 'mandatory', True, False, id='quota-for-quota'),
    pytest.param((48, HOURS_LIMIT), (40, HOURS_QUOTA), 'high', True, False, id='advice'),
])
def test_only_a_quota_within_a_broader_limit_leaves_it_in_force(working_data, broad, own, level, replaced, uncounted):
    data, pid = working_data
    lines = [line(*broad), line(*own, who=person(pid))]
    for row in lines:
        row['numbers']['max']['level'] = level
    stored = saved(data, *lines)
    before = copy.deepcopy(stored)
    assert outranking_by_number(stored) == ({(0, 'max'): [1]} if replaced else {})
    assert uncounted_elsewhere(stored) == ([(1, 0)] if uncounted else [])
    everyone, mine = stored['definition']['rule']['lines']
    relation = line_relations(stored)[mine['id']]
    assert (relation['overrides'], relation['both_apply']) == (replaced, not replaced)
    if not replaced:
        assert (relation['reason'], relation['effective_numbers']) == ('settings_differ', {'max': own[0]})
    found = [x for x in attention([stored], {everyone['id']: {pid}, mine['id']: {pid}}, '2026-09-27')
             if x['kind'] == 'uncounted_elsewhere']
    assert [(x['line_ids'], x['people']) for x in found] == ([([mine['id'], everyone['id']], 1)] if uncounted else [])
    assert stored == before


def test_capacity_reads_the_same_ceiling_as_the_check_and_the_solver(two_kinds):
    data, pid, regular, extra = two_kinds
    saved(data, line(0, ONLY))
    assert DutyCapacity(data).limits == {}  # an overtime ban is no daily ceiling on regular opportunities
    day = {'max_duties': {'window': 'day'}}
    saved(data, line(0, day), name='day-ban')
    [limit] = DutyCapacity(data).limits[None]
    assert limit['definition']['rule']['maximum'] == 0


# ---- The editor's check, the proposal and a person's own line ------------------------------------------------------

WEEKLY = {'measure': 'duties', 'period': {'kind': 'calendar_week'}}


def check(h, lines, settings=None):
    response = h.client('coordinator').post('/api/rules/catalogue/workload_limit/check', json={
        'catalogue_version': 2, 'lines': lines, 'settings': settings or {}})
    assert response.status_code == 200, response.text
    return response.json()['issues']


def approved(h, lines):
    from .test_rule_catalogue_api import approve, propose
    return approve(h, propose(h, 'workload_limit', lines, catalogue_version=2)['record'])


MOST = {'max': {'value': 5}}
HOURLY, MONTH = {**WEEKLY, 'measure': 'scheduled_hours'}, {'period': {'kind': 'calendar_month'}}


@pytest.mark.parametrize('was,change', [
    pytest.param(WEEKLY, {'numbers': {**MOST, 'min': {'value': 2}}, **WEEKLY}, id='minimum'),
    pytest.param(WEEKLY, {'numbers': {**MOST, 'target': {'value': 3, 'level': 'medium'}}, **WEEKLY}, id='target'),
    pytest.param(WEEKLY, {'numbers': MOST, **WEEKLY, **MONTH}, id='month'),
    pytest.param(WEEKLY, {'numbers': {**MOST, 'min': {'value': 2}}, **HOURLY}, id='duties-to-hours-minimum'),
    pytest.param(WEEKLY, {'numbers': MOST, **HOURLY, **MONTH}, id='duties-to-hours-month'),
    pytest.param(HOURLY, {'numbers': {**MOST, 'target': {'value': 3, 'level': 'medium'}}, **WEEKLY}, id='hours-to-duties-target'),
    pytest.param(HOURLY, {'numbers': MOST, **WEEKLY, **MONTH}, id='hours-to-duties-month'),
    pytest.param(WEEKLY, {'numbers': MOST, **WEEKLY, 'measure': 'session_units'}, id='session-units'),
    pytest.param(WEEKLY, {'numbers': MOST, **WEEKLY, 'settings': {'block_quota': {'overtime': 'only'}}}, id='overtime-only'),
])
def test_editing_a_saved_limit_is_refused_when_it_would_drop_work_elsewhere(h, was, change):
    from .test_rule_catalogue_api import propose
    own = {'id': str(uuid.uuid4()), 'numbers': MOST, **was}
    current = approved(h, [own])
    stored = current['definition']['rule']['lines']
    assert stored[0]['settings'] == {'max_duties' if was is WEEKLY else 'max_hours': {'window': 'week'}}
    # The editor sends the changed count without the settings it replaces (rule_catalogue.ts wire).
    edited = {'id': own['id'], 'settings': {}, **change}
    [issue] = check(h, [edited])
    assert issue['field'] == 'definition.rule.lines.0.numbers.max' and 'work elsewhere' in issue['message']
    given = dict(policy_id=current['id'], revision=current['revision'], catalogue_version=2)
    refused = propose(h, 'workload_limit', [edited], status=422, **given)
    assert refused['error']['code'] == 'SOLVER_RULE_INCOMPATIBLE'
    # As the message says: the limit stays as it is and the new count goes on a line of its own.
    other = {**change, 'id': str(uuid.uuid4())}
    if len(other['numbers']) > 1:
        other['numbers'] = {key: value for key, value in other['numbers'].items() if key != 'max'}
    assert check(h, [stored[0], other]) == []
    proposal = propose(h, 'workload_limit', [stored[0], other], **given)['record']
    assert proposal['definition']['rule']['lines'][0] == stored[0]


def test_a_saved_limit_can_still_change_to_another_limit_or_none(h):
    own = {'id': str(uuid.uuid4()), 'numbers': {'max': {'value': 5}}, **WEEKLY}
    approved(h, [own])
    for change in ({'numbers': {'max': {'value': 4}}}, {'period': {'kind': 'rolling', 'days': 14}},
                   {'measure': 'scheduled_hours'},
                   # "No limit" takes the maximum away on purpose, also where only a quota could count it.
                   {'numbers': {'max': {'value': None}}, **MONTH, 'settings': {'max_duties': {'include_overtime': True}}}):
        assert check(h, [{**own, **change}]) == [], change


def test_an_ambiguous_saved_line_is_corrected_by_a_reviewed_version(h):
    from apps.api import models as m
    from apps.api.db import transaction
    from .test_rule_catalogue_api import approve, propose
    current = approved(h, [{'id': str(uuid.uuid4()), 'numbers': {'max': {'value': 0}}, **WEEKLY}])
    with transaction(h.app.state.engine, write=True) as db:  # as an earlier release could have saved it
        row = db.get(m.Policy, current['id'])
        rule = {**row.definition['rule'], 'settings': BOTH}
        rule['lines'] = [{**rule['lines'][0], 'settings': {}}]
        row.definition = {**row.definition, 'rule': rule}
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    [own] = rule['lines']
    [issue] = check(h, [own], BOTH)
    assert 'regular duties' in issue['message']
    page = h.get('coordinator', '/api/rules/catalogue?version=2')
    assert [x['line_ids'] for x in page['attention'] if x['kind'] == 'ambiguous_count'] == [[own['id']]]
    fixed = {**own, 'settings': ONLY}
    assert check(h, [fixed], BOTH) == []
    waiting = propose(h, 'workload_limit', [fixed], policy_id=current['id'], revision=current['revision'],
                      catalogue_version=2, settings=BOTH)['record']
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Policy, current['id']).definition['rule'] == rule  # the saved version is kept as it was
    active = approve(h, waiting)
    assert active['definition']['rule']['lines'][0]['settings'] == ONLY
    page = h.get('coordinator', '/api/rules/catalogue?version=2')
    assert not [x for x in page['attention'] if x['kind'] == 'ambiguous_count']


def test_a_persons_own_limit_is_not_turned_into_a_quota(h):
    from .test_scheduling_facts_api import decide, workload
    first = h.command('coordinator', 'person.workload.propose', workload(h, 4))['fact']
    current = decide(h, first)['fact']
    value = workload(h, 4, replaces_id=current['id'], expected_revision=current['revision'])
    value['line'].update(id=current['data']['line']['id'], period={'kind': 'calendar_month'})
    refused = h.command('coordinator', 'person.workload.propose', value, status=422)
    assert refused['error']['code'] == 'COUNTING_MODE_CHANGE' and 'work elsewhere' in refused['error']['message']


def test_an_ambiguous_saved_personal_limit_is_shown_for_review_and_corrected(h):
    from apps.api import models as m
    from apps.api.db import transaction
    from .test_scheduling_facts_api import decide, workload
    current = decide(h, h.command('coordinator', 'person.workload.propose', workload(h, 0))['fact'])['fact']
    both = {**LIMIT, 'block_quota': {'metric': 'duties', 'overtime': 'only', 'window_alignment': 'calendar_week'}}
    with transaction(h.app.state.engine, write=True) as db:  # as an earlier release could have saved it
        row = db.get(m.SchedulingFact, current['id'])
        row.data = {**row.data, 'line': {**row.data['line'], 'settings': both}}
        saved_line = copy.deepcopy(row.data['line'])
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    def shown(ident, role='coordinator'):
        facts = h.get(role, f"/api/people/{current['person_id']}/scheduling-facts")
        [fact] = [x for x in facts['active'] if x['id'] == ident]
        return fact, [x for x in fact['counting_attention'] if x['kind'] == 'ambiguous_count']

    for role in ('coordinator', 'staff'):
        _, found = shown(current['id'], role)
        assert found == [{'kind': 'ambiguous_count', 'line': 0, 'line_id': saved_line['id']}]
    with transaction(h.app.state.engine) as db:
        assert db.get(m.SchedulingFact, current['id']).data['line'] == saved_line  # shown, not rewritten
    value = workload(h, 0, replaces_id=current['id'], expected_revision=current['revision'])
    value['line'].update(id=saved_line['id'], settings=both)
    value['line'].pop('measure'), value['line'].pop('period')
    refused = h.command('coordinator', 'person.workload.propose', value, status=422)
    assert refused['error']['code'] == 'AMBIGUOUS_COUNT'
    value['line']['settings'] = {'block_quota': both['block_quota']}
    corrected = decide(h, h.command('coordinator', 'person.workload.propose', value)['fact'])['fact']
    assert shown(corrected['id'])[1] == []


@pytest.mark.parametrize('case', ['overtime_only', 'work_elsewhere'])
def test_an_approved_count_reads_the_same_after_reload_and_refresh(h, case):
    """What was approved is what a draft checks and fills: when the rule arrives, read again, and in its own baseline."""
    from apps.api import models as m
    from apps.api.db import transaction
    from packages.domain import rule_lines
    from packages.domain.conditions import resolved_rule_context
    from .engine_runs import COMPLETE, LEFT_OPEN, finished_run
    from .test_assignment_override_reason import availability
    from .test_live_zero_limits import empty_for_person
    from .test_resolved_zero_limits import activate, convert, open_duties, propose_cap
    pid = h.seed['people'][0]
    if case == 'overtime_only':
        draft = open_duties(h, True)  # extra cover only overtime may fill, then one regular session
        draft = h.shift(draft, '2026-10-07T08:00:00+02:00', '2026-10-07T12:00:00+02:00', people=[])['workspace']
        block = {'starts_on': draft['starts_on'], 'ends_on': draft['ends_on']}
        lines = [line(0, {'block_quota': {'metric': 'duties', 'overtime': 'only', **block}})]
        rules, given, ends = {('block_quota', 0, 'only')}, [False], COMPLETE
    else:
        availability(h, pid, 'external_commitment', '2026-10-07T08:00:00+02:00', '2026-10-07T16:00:00+02:00')
        draft = h.workspace('Synthetic work elsewhere')
        for day in ('05', '06'):
            draft = h.shift(draft, f'2026-10-{day}T08:00:00+02:00', f'2026-10-{day}T12:00:00+02:00', people=[])['workspace']
        block = {'starts_on': draft['starts_on'], 'ends_on': draft['ends_on']}
        aim = line(0, {'block_quota': {'metric': 'scheduled_hours', 'window_alignment': 'calendar_week', **block}}, who=person(pid))
        aim['numbers'] = {'target': {'value': 4, 'level': 'medium'}}
        lines = [line(8, {'max_hours': {'window': 'week'}}), aim]
        rules, given, ends = {('max_hours', 8, True)}, [], LEFT_OPEN
    convert(h)
    source = activate(h, propose_cap(h, lines))
    stored = copy.deepcopy(source['definition'])
    assert [row['settings'] for row in stored['rule']['lines']] == [row['settings'] for row in lines]

    def check():
        rule_lines._expanded.cache_clear()
        data = h.snapshot(draft)
        bound = [row['definition']['rule'] for row in resolved_rule_context(data)['policies']
                 if row.get('_source_policy_id', row['id']) == source['id'] and row['definition']['severity'] == 'mandatory']
        assert {(rule['kind'], rule['hours'] if rule['kind'] == 'max_hours' else rule['amount'],
                 rule['include_overtime'] if rule['kind'] == 'max_hours' else rule['overtime']) for rule in bound} == rules
        for generate in (greedy_generate, cp_sat_generate):
            result = finished_run(generate, empty_for_person(data, pid), len(given), ends)
            assert [row['participant']['overtime'] for row in result['additions']] == given
        with transaction(h.app.state.engine) as db:
            assert db.get(m.Policy, source['id']).definition == stored

    check()
    check()
    draft = h.refresh_draft_baseline(h.detail(draft)['workspace'])
    check()


def test_a_higher_personal_maximum_is_written_as_a_limit_and_a_saved_one_is_listed(h):
    from apps.api import models as m
    from apps.api.db import transaction
    from .test_rule_catalogue_api import propose
    pid = h.seed['people'][0]
    everyone = {'id': str(uuid.uuid4()), 'numbers': {'max': {'value': 48}}, **HOURLY}
    own = {'id': str(uuid.uuid4()), 'numbers': {'min': {'value': 20}, 'max': {'value': 40}}, 'who': person(pid), **HOURLY}
    assert check(h, [everyone, own]) == []
    raised = {**own, 'numbers': {'min': {'value': 20}, 'max': {'value': 60}}}
    [issue] = check(h, [everyone, raised])
    assert issue['field'] == 'definition.rule.lines.1.numbers.max' and 'work elsewhere' in issue['message']
    refused = propose(h, 'workload_limit', [everyone, raised], catalogue_version=2, status=422)
    assert refused['error']['code'] == 'SOLVER_RULE_INCOMPATIBLE'
    # As the message says: the maximum on a line of its own is a limit, so it raises the broader one whole.
    limit = {**own, 'numbers': {'max': {'value': 60}}}
    least = {**own, 'id': str(uuid.uuid4()), 'numbers': {'min': {'value': 20}}}
    assert check(h, [everyone, limit, least]) == []

    current = approved(h, [everyone, own])
    with transaction(h.app.state.engine, write=True) as db:  # as an earlier release could have saved it
        row = db.get(m.Policy, current['id'])
        first, second = copy.deepcopy(row.definition['rule']['lines'])
        second['numbers']['max']['value'] = 60
        row.definition = {**row.definition, 'rule': {**row.definition['rule'], 'lines': [first, second]}}
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    page = h.get('coordinator', '/api/rules/catalogue?version=2')
    assert [x['line_ids'] for x in page['attention'] if x['kind'] == 'uncounted_elsewhere'] == [[second['id'], first['id']]]
    lower = {**first, 'numbers': {'max': {'value': 46}}}
    assert check(h, [lower, second]) == []  # the pair in force does not block another edit
