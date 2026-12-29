"""The rule map reads a repeating quota as the check reads it (#4636): each line with the settings and dates of its own
rule. A line that no check can read is named without its content, and the other rules stay on the panel."""
from copy import deepcopy
from datetime import date
import json
from uuid import uuid4

from pydantic import ValidationError
import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.conditions import active_rules
from packages.domain.quotas import applicable_policies
from packages.domain.rule_map import adjusted_rules, rule_map
from .test_rule_conditions import quota_data
from .test_rule_damage import change
from .test_rule_lines import line, person, rule as catalogue_rule

CHANGE = '2026-10-08'  # inside the rota: one version ends and the next begins
REPEATS = {
    'calendar week': {'window_alignment': 'calendar_week'},
    'calendar month': {'window_alignment': 'calendar_month'},
    'fixed': {'window_alignment': 'fixed', 'window_days': 7},
    'fixed with an anchor': {'window_alignment': 'fixed', 'window_days': 7, 'window_anchor_on': '2026-10-05'},
    'rolling': {'window_days': 7},
}
INVALID = {
    'no window': ({'window_alignment': 'rolling'}, 'window_days'),
    'fixed without a length': ({'window_alignment': 'fixed'}, 'window_days'),
    'a length out of range': ({'window_alignment': 'fixed', 'window_days': 500}, 'window_days'),
    'department days': ({'window_alignment': 'calendar_week', 'prorate_department_days': True}, 'prorate_department_days'),
    'no day': ({'window_alignment': 'calendar_week', 'starts_on': '2026-10-05', 'ends_on': '2026-10-05'}, 'ends_on'),
}
VERSIONS = [('duties_per_month', 1), ('workload_limit', 2)]


def block(**settings):
    return {'block_quota': {'metric': 'duties', 'repeat': True, **settings}}


def limit(value, **fields):
    return line(numbers={'max': {'value': value}}, **fields)


def counting(entry, version, *lines, settings=None, **row):
    made = catalogue_rule(entry, *lines, settings=settings, **row)
    made['definition']['rule']['catalogue_version'] = version
    return made


def rota(*policies):
    """One week with a duty on the 4th and one on the 9th, both worked by the person returned."""
    data, pid = quota_data()
    data['organisation']['week_start'] = 6
    data['workspace'] = {'id': str(uuid4()), 'department_id': 'd', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
    data['shifts'] = [{'id': str(uuid4()), 'assignment_type_id': 'T', 'location_id': 'room', 'service_ids': ['clinic'],
                       'start': f'2026-10-{day}T08:00:00+02:00', 'end': f'2026-10-{day}T12:00:00+02:00',
                       'participants': [{'person_id': pid, 'start': f'2026-10-{day}T08:00:00+02:00',
                                         'end': f'2026-10-{day}T12:00:00+02:00'}]} for day in ('04', '09')]
    data['focus_ids'] = [shift['id'] for shift in data['shifts']]
    data['policies'] = list(policies)
    return data


PERSON = quota_data()[1]


def shown(result, policy):
    return next(row for row in result['rules'] if row['id'] == policy['id'])


def checked(data):
    """The rules the check counts by on this rota."""
    return {policy['id'] for policy in applicable_policies(data)}


# --- A line belongs to its own rule ---------------------------------------------------------------------------------

@pytest.mark.parametrize('entry,version', VERSIONS)
@pytest.mark.parametrize('repeat', REPEATS)
def test_a_version_that_follows_another_keeps_its_own_dates(entry, version, repeat):
    """Converted rules are rows of one catalogue entry, each with every setting on its lines and its own dates."""
    settings = block(starts_on='2026-01-01', ends_on=None, **REPEATS[repeat])
    earlier = counting(entry, version, limit(5, settings=settings), limit(3, who=person(PERSON), settings=settings),
                       ends_on=CHANGE)
    later = counting(entry, version, limit(4, settings=block(starts_on=CHANGE, ends_on=None, **REPEATS[repeat])),
                     starts_on=CHANGE, revision=2)
    data = rota(earlier, later)
    before = deepcopy(data)
    assert checked(data) == {earlier['id'], later['id']}, 'The check reads both versions'

    result = rule_map(data)

    assert shown(result, earlier)['days'] == [0, 1, 2, 3] and shown(result, later)['days'] == [4, 5, 6]
    assert [(mark['rule_id'], mark['people']) for mark in result['markers']] == [(earlier['id'], [PERSON])]
    assert 'unresolved_lines' not in result
    assert data == before


@pytest.mark.parametrize('of_the_rule,number,later', [
    pytest.param({}, 'max', {}, id='window'),
    pytest.param({'prorate_department_days': True}, 'target', {'window_alignment': 'calendar_month'}, id='department-days'),
    pytest.param({'window_alignment': 'calendar_month'}, 'max', {'window_anchor_on': '2026-10-05'}, id='anchor'),
])
def test_a_line_is_never_read_with_the_settings_of_another_rule(of_the_rule, number, later):
    def own(value, **fields):
        return line(numbers={number: {'value': value, 'level': 'medium' if number == 'target' else 'mandatory'}}, **fields)

    finite = counting('duties_per_month', 1, own(5), own(3, who=person(PERSON)),
                      settings={'block_quota': of_the_rule}, ends_on=CHANGE)
    # Its window stands on the rule, what repeats on the line.
    window = {} if number == 'target' else {'window_alignment': 'fixed', 'window_days': 7}
    repeats = counting('duties_per_month', 1, own(4, settings=block(**later)), settings={'block_quota': window})
    data = rota(finite, repeats)
    before = deepcopy(data)
    assert checked(data) == {finite['id'], repeats['id']}

    result = rule_map(data)

    assert {row['id'] for row in result['rules']} == {finite['id'], repeats['id']}
    assert 'unresolved_lines' not in result and data == before


def test_a_narrower_line_of_one_rule_replaces_nothing_in_another():
    """The check applies both rules, so the panel does not say that one line replaces the other."""
    settings = block(window_alignment='calendar_month')
    everyone = counting('duties_per_month', 1, limit(5, settings=settings))
    one = counting('duties_per_month', 1, limit(3, who=person(PERSON), settings=settings))
    data = rota(everyone, one)
    amounts = {policy['definition']['rule']['amount'] for policy in applicable_policies(data)}
    assert amounts == {5, 3} and all(not policy['definition']['scope'].get('conditions') for policy in active_rules(data['policies']))

    assert rule_map(data)['markers'] == []


# --- Validity without an end, and validity that ends where a line begins ---------------------------------------------

@pytest.mark.parametrize('entry,version', VERSIONS)
@pytest.mark.parametrize('repeat', REPEATS)
def test_a_period_without_an_end_is_allowed(entry, version, repeat):
    own = counting(entry, version, limit(5, starts_on='2026-10-01', settings=block(**REPEATS[repeat])))
    data = rota(own)
    assert checked(data) == {own['id']}

    result = rule_map(data)

    assert shown(result, own)['days'] == list(range(7)) and 'unresolved_lines' not in result


@pytest.mark.parametrize('dates', ['line', 'counting period'])
def test_a_line_that_begins_when_its_rule_ends_imposes_nothing(dates):
    begins = {'starts_on': CHANGE} if dates == 'line' else {}
    counts = {'starts_on': CHANGE} if dates == 'counting period' else {}
    first = limit(5, settings=block(window_alignment='calendar_month'))
    second = limit(4, **begins, settings=block(window_alignment='calendar_month', **counts))
    own = counting('duties_per_month', 1, first, second, ends_on=CHANGE)
    data = rota(own)

    assert {copy['template_line']['id'] for copy in active_rules(data['policies'], context=data)} == {first['id']}
    result = rule_map(data)

    assert shown(result, own)['days'] == [0, 1, 2, 3] and 'unresolved_lines' not in result


def test_a_line_without_a_day_does_not_hide_a_missing_window():
    own = counting('duties_per_month', 1, limit(4, starts_on=CHANGE, settings=block()), ends_on=CHANGE)
    with pytest.raises(ValidationError, match='counting window'):
        active_rules([own])


@pytest.mark.parametrize('one_person', [False, True])
def test_a_number_changed_for_this_rota_until_the_rule_ends_is_mapped(one_person):
    everyone = limit(5, settings=block(window_alignment='calendar_month'))
    own = counting('duties_per_month', 1, everyone, ends_on=CHANGE)
    before = deepcopy(own)
    entry = {'id': str(uuid4()), 'policy_id': own['id'], 'line_id': everyone['id'], 'number': 'max', 'mode': 'set', 'amount': 2,
             'person_id': PERSON if one_person else None, 'starts_on': '2026-10-05', 'ends_on': CHANGE, 'reason': 'Synthetic'}

    adjusted = adjusted_rules(own, [entry])

    data = rota(adjusted)
    assert {policy['definition']['rule']['amount'] for policy in active_rules(data['policies'], context=data)} == {5, 2}
    assert shown(rule_map(data), own)['days'] == [0, 1, 2, 3]
    assert own == before


# --- A line that no check can read ----------------------------------------------------------------------------------

@pytest.mark.parametrize('entry,version', VERSIONS)
@pytest.mark.parametrize('damage', INVALID)
def test_an_invalid_line_is_named_and_everything_else_stays(entry, version, damage):
    settings, field = INVALID[damage]
    healthy = counting('days_in_a_row', 1, limit(6))
    good = limit(5, settings=block(window_alignment='calendar_month'))
    bad = limit(3, who=person(PERSON), note='A private note', settings=block(**settings))
    broken = counting(entry, version, good, bad, name='Synthetic limit')
    data = rota(healthy, broken)
    before = deepcopy(data)

    result = rule_map(data)

    assert shown(result, healthy)['days'] == list(range(7))
    row = shown(result, broken)
    assert [own['id'] for own in row['lines']] == [good['id']] and row['days'] == list(range(7))
    assert row['severity'] == 'mandatory' and not row['adjustable']
    assert result['unresolved_lines'] == [{'rule_id': broken['id'], 'rule_name': 'Synthetic limit', 'line_id': bad['id'],
                                           'line': 1, 'field': field, 'mandatory': True}]
    [mark] = [mark for mark in result['markers'] if mark['kind'] == 'unresolved_line']
    assert mark['rule_id'] == broken['id'] and 'Line 2' in mark['text'] and mark['global']
    said = json.dumps([result['unresolved_lines'], mark])
    assert PERSON not in said and 'private note' not in said
    assert data == before


def test_a_rule_with_no_readable_line_stays_on_the_panel():
    healthy = counting('days_in_a_row', 1, limit(6))
    broken = counting('duties_per_month', 1, limit(3, settings=block()))

    result = rule_map(rota(healthy, broken))

    row = shown(result, broken)
    assert (row['severity'], row['adjustable'], row['lines'], row['days'], row['sessions']) == ('mandatory', False, [], [], [])
    assert shown(result, healthy)['sessions'] == [0, 1]


@pytest.mark.parametrize('level,mandatory', [('mandatory', True), (None, True), ('a later strength', True), ('high', False)])
def test_only_advice_is_named_as_advice(level, mandatory):
    bad = line(numbers={'max': {'value': 3, 'level': level}}, settings=block())

    [ref] = rule_map(rota(counting('duties_per_month', 1, bad)))['unresolved_lines']

    assert ref['mandatory'] is mandatory


@pytest.mark.parametrize('version', ['captured', 'effective'])
def test_an_invalid_line_beside_the_captured_rules_is_named(version):
    """The numbers of the captured and of the current rules are compared: either can hold the line."""
    good = counting('duties_per_month', 1, limit(5, settings=block(window_alignment='calendar_month')))
    bad = deepcopy(good)
    bad['revision'] = 2
    del bad['definition']['rule']['lines'][0]['settings']['block_quota']['window_alignment']
    data = rota(good)
    data['_rule_map_policies'] = ([bad], [good]) if version == 'captured' else ([good], [bad])

    result = rule_map(data)

    assert [own['id'] for own in shown(result, good)['lines']] == [good['definition']['rule']['lines'][0]['id']]
    assert [(ref['rule_id'], ref['field']) for ref in result['unresolved_lines']] == [(good['id'], 'window_days')]


def test_what_is_checked_refuses_an_invalid_line_and_names_it():
    """Only the panel leaves the line out. A check, and the reach a check narrows itself by, refuse the rule."""
    good = limit(5, settings=block(window_alignment='calendar_month'))
    bad = limit(3, who=person(PERSON), settings=block())
    broken = counting('duties_per_month', 1, good, bad)
    data = rota(broken)
    for read in (lambda: active_rules(data['policies'], context=data), lambda: applicable_policies(data),
                 lambda: rule_map(data, reach_only=True)):
        with pytest.raises(ValidationError) as refused:
            read()
        [issue] = refused.value.errors()
        assert issue['loc'] == ('rules', broken['id'], 'definition', 'rule', 'lines', 1, 'window_days')
        assert 'counting window' in issue['msg']


def test_a_switched_off_or_retired_rule_has_no_invalid_line():
    off = counting('duties_per_month', 1, limit(3, settings=block()))
    off['definition']['rule']['on'] = False
    retired = counting('duties_per_month', 1, limit(3, settings=block()), status='retired', active=False)
    healthy = counting('days_in_a_row', 1, limit(6))

    result = rule_map(rota(off, retired, healthy))

    assert [row['id'] for row in result['rules']] == [healthy['id']] and 'unresolved_lines' not in result


# --- Through the application ----------------------------------------------------------------------------------------

def department(h):
    """A draft beside two limits, and the panel's address."""
    from .test_rule_catalogue_api import approve, propose

    healthy = approve(h, propose(h, 'days_in_a_row', [limit(6)])['record'])
    counted = approve(h, propose(h, 'session_units_per_week', [limit(40, starts_on='2026-10-01')])['record'])
    draft = h.shift(h.workspace())['workspace']
    return draft, healthy, counted, f"/api/workspaces/{draft['id']}/rule-map"


def damage(h, policy):
    """The next version of the rule as a direct change could leave it: it repeats without a window."""
    definition = deepcopy(policy['definition'])
    own = definition['rule']['lines'][0]
    own['settings'] = block(metric='session_units', window_alignment='rolling')
    change(h, policy['id'], definition, revision=policy['revision'] + 1)
    return definition, own['id']


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_the_panel_opens_beside_an_invalid_current_rule_and_the_check_stops(h):
    draft, healthy, counted, url = department(h)
    first = h.get('coordinator', url)
    assert 'unresolved_lines' not in first
    stored, line_id = damage(h, counted)

    def history():
        with transaction(h.app.state.engine) as db:
            return db.get(m.Policy, counted['id']).definition, [
                row.snapshot for row in db.query(m.DefinitionHistory).filter_by(object_id=counted['id'])
                .order_by(m.DefinitionHistory.object_revision)]
    kept = history()
    assert kept[0] == stored

    result = h.get('coordinator', url)

    assert {healthy['id'], counted['id']} <= {row['id'] for row in result['rules']}
    assert shown(result, healthy)['sessions'] == shown(first, healthy)['sessions']
    assert [(ref['rule_id'], ref['line_id'], ref['line'], ref['field'], ref['mandatory'])
            for ref in result['unresolved_lines']] == [(counted['id'], line_id, 0, 'window_days', True)]

    for action in ('validate', 'submit'):
        error = h.lifecycle(draft, action, status=422)['error']
        assert error['code'] == 'SCHEMA_INVALID'
        assert error['details'][0]['field'] == f"rules.{counted['id']}.definition.rule.lines.0.window_days"
    with transaction(h.app.state.engine) as db:  # the page of the rota does not open beside it either
        assert db.get(m.Workspace, draft['id']).status == 'draft'
    assert history() == kept


def test_a_rule_switched_off_for_this_rota_is_not_named(h):
    """The check does not read it either."""
    draft, healthy, counted, url = department(h)
    draft = h.command('coordinator', 'workspace.rule_adjust', {'policy_id': counted['id'], 'mode': 'off',
        'reason': 'Not used for this rota'}, draft['id'], draft['revision'])['workspace']
    damage(h, counted)

    result = h.get('coordinator', url)

    assert shown(result, healthy) and 'unresolved_lines' not in result
    assert h.lifecycle(draft, 'validate')['validation']


def test_the_rule_map_names_only_this_departments_lines_in_snapshot():
    """The rule map names only this department's lines."""
    healthy = counting('days_in_a_row', 1, limit(6))
    own_id, own_line_id, own_name = str(uuid4()), str(uuid4()), 'This department synthetic limit'
    missing_id, missing_line_id, missing_name = str(uuid4()), str(uuid4()), 'Unscoped synthetic limit'
    bad = limit(3, settings=block(window_alignment='rolling'))
    other_name = 'Second department synthetic limit'
    other = counting('duties_per_month', 1, bad, department_id='other', name=other_name)
    data = rota(healthy, other)
    data['_unresolved_lines'] = [
        {'rule_id': own_id, 'rule_name': own_name, 'line_id': own_line_id,
         'line': 1, 'field': 'window_days', 'mandatory': True, 'department_id': 'd'},
        {'rule_id': other['id'], 'rule_name': other_name, 'line_id': bad['id'],
         'line': 0, 'field': 'window_days', 'mandatory': True, 'department_id': 'other'},
        {'rule_id': missing_id, 'rule_name': missing_name, 'line_id': missing_line_id,
         'line': 0, 'field': 'window_days', 'mandatory': True},
    ]
    before = deepcopy(data)

    result = rule_map(data)

    assert [row['id'] for row in result['rules']] == [healthy['id']]
    assert result['unresolved_lines'] == [{'rule_id': own_id, 'rule_name': own_name, 'line_id': own_line_id,
                                           'line': 1, 'field': 'window_days', 'mandatory': True}]
    [mark] = [mark for mark in result['markers'] if mark['kind'] == 'unresolved_line']
    assert mark['rule_id'] == own_id and mark['rule_name'] == own_name and mark['global']
    said = json.dumps(result)
    assert all(token not in said for token in (other['id'], bad['id'], other_name,
                                               missing_id, missing_line_id, missing_name))
    assert data == before


def test_the_rule_map_names_only_this_departments_lines(h):
    """The rule map names only this department's lines."""
    from .test_organisation_isolation import create_sibling_department

    draft, healthy, _, url = department(h)
    sibling = create_sibling_department(h)
    other_name = 'Second department synthetic limit'
    other_line = limit(40, starts_on='2026-10-01', settings=block(metric='session_units', window_alignment='rolling'))
    other_id = str(uuid4())
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Policy(
            id=other_id, department_id=sibling['id'], name=other_name, kind='catalogue',
            definition={'scope': {}, 'severity': 'mandatory',
                        'rule': {'kind': 'catalogue', 'id': 'session_units_per_week',
                                 'catalogue_version': 1, 'on': True, 'lines': [other_line]}},
            status='active', active=True, starts_on=date(2020, 1, 1), owner='Synthetic owner', source='Synthetic source',
            created_by=h.seed['identities']['coordinator'], approved_by=h.seed['identities']['approver']))
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    for role in ('coordinator', 'approver', 'auditor'):
        result = h.get(role, url)
        assert shown(result, healthy)
        assert 'unresolved_lines' not in result, role
        assert not [mark for mark in result['markers'] if mark['kind'] == 'unresolved_line'], role
        said = json.dumps(result)
        assert all(token not in said for token in (other_id, other_line['id'], other_name)), role


def test_a_replaced_converted_rule_with_an_invalid_line_is_named(h):
    """The rule map names only this department's lines."""
    from .test_rule_catalogue_api import approve
    from .test_rule_catalogue_v2_source_guards import CATALOGUE, convert, propose, workload_policy

    h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 5,
              'starts_on': '2026-10-01', 'ends_on': '2026-11-01'})
    h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 3,
              'starts_on': '2026-10-01', 'ends_on': '2026-11-01'},
             scope={'service_ids': [h.seed['services'][0]]})
    convert(h)
    converted = workload_policy(h.get('coordinator', CATALOGUE))
    lines = deepcopy(converted['definition']['rule']['lines'])
    assert len(lines) == 2

    check = h.client('coordinator').post('/api/rules/catalogue/workload_limit/check', json={
        'catalogue_version': 2, 'lines': lines})
    assert check.status_code == 200, check.text
    overlaps = [row['line_id'] for row in check.json().get('overlaps') or ()]
    successor = approve(h, propose(h, lines, current=converted, acknowledged_overlaps=overlaps)['record'])
    assert successor['id'] != converted['id']

    draft = h.shift(h.workspace())['workspace']
    url = f"/api/workspaces/{draft['id']}/rule-map"
    assert 'unresolved_lines' not in h.get('coordinator', url)

    damaged = deepcopy(successor['definition'])
    broken_line = damaged['rule']['lines'][1]
    broken_line.pop('period', None)
    broken_line['settings'] = block(window_alignment='rolling')
    change(h, successor['id'], damaged, revision=successor['revision'] + 1)

    for role in ('coordinator', 'approver', 'auditor'):
        result = h.get(role, url)
        assert [(ref['rule_id'], ref['line_id'], ref['line'], ref['field'], ref['mandatory'])
                for ref in result.get('unresolved_lines') or ()] == [
                    (successor['id'], broken_line['id'], 1, 'window_days', True)], role
        marks = [mark for mark in result['markers'] if mark['kind'] == 'unresolved_line']
        assert len(marks) == 1 and marks[0]['rule_id'] == successor['id'], role

    error = h.lifecycle(draft, 'validate', status=422)['error']
    assert error['code'] == 'SCHEMA_INVALID'


def test_a_switched_off_rule_keeps_the_panel_clear_after_a_new_revision(h):
    """The rule map names only this department's lines."""
    from apps.api.workspace_baselines import latest as latest_baseline

    draft, healthy, counted, url = department(h)
    other = h.shift(h.workspace(name='Active rule draft'))['workspace']
    draft = h.command('coordinator', 'workspace.rule_adjust', {'policy_id': counted['id'], 'mode': 'off',
        'reason': 'Not used for this rota'}, draft['id'], draft['revision'])['workspace']
    _, line_id = damage(h, counted)

    with transaction(h.app.state.engine) as db:
        baseline = latest_baseline(db, draft['id'], include_payload=True)
        captured = next(row for row in baseline.canonical_payload['policies'] if row['id'] == counted['id'])
        assert captured['revision'] == counted['revision']
        assert db.get(m.Policy, counted['id']).revision == counted['revision'] + 1

    for role in ('coordinator', 'approver', 'auditor'):
        result = h.get(role, url)
        assert shown(result, healthy), role
        assert 'unresolved_lines' not in result, role
        assert not [mark for mark in result['markers'] if mark['kind'] == 'unresolved_line'], role
    assert h.lifecycle(draft, 'validate')['validation']

    seen = h.get('coordinator', f"/api/workspaces/{other['id']}/rule-map")
    assert [(ref['rule_id'], ref['line_id'], ref['field']) for ref in seen.get('unresolved_lines') or ()] == [
        (counted['id'], line_id, 'window_days')]


def test_another_departments_converted_rule_is_not_named(h):
    """The rule map names only this department's lines."""
    from .test_organisation_isolation import create_sibling_department

    draft, healthy, _, url = department(h)
    sibling = create_sibling_department(h)
    other_name = 'Second department synthetic converted limit'
    source_a, source_b, converted_id = str(uuid4()), str(uuid4()), str(uuid4())
    good_line = limit(5, starts_on='2026-10-01', settings=block(window_alignment='calendar_month'),
                      source_bindings={'max': {'policy_id': source_a, 'revision': 1, 'line_id': str(uuid4()),
                                               'slot': 'max', 'number_key': 'max', 'primitive_kind': 'block_quota',
                                               'precedence_partition': source_a, 'source_order': 0,
                                               'exception_allowed': False}})
    bad_line = limit(3, starts_on='2026-10-01', settings=block(window_alignment='rolling'),
                     source_bindings={'max': {'policy_id': source_b, 'revision': 1, 'line_id': str(uuid4()),
                                              'slot': 'max', 'number_key': 'max', 'primitive_kind': 'block_quota',
                                              'precedence_partition': source_b, 'source_order': 1,
                                              'exception_allowed': False}})
    with transaction(h.app.state.engine, write=True) as db:
        for sid, amount in ((source_a, 5), (source_b, 3)):
            db.add(m.Policy(
                id=sid, department_id=sibling['id'], name=f'{other_name} source {amount}', kind='block_quota',
                definition={'scope': {}, 'severity': 'mandatory',
                            'rule': {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum',
                                     'amount': amount, 'starts_on': '2026-10-01', 'ends_on': '2026-11-01'}},
                status='retired', active=False, starts_on=date(2020, 1, 1), owner='Synthetic owner',
                source='Synthetic source', created_by=h.seed['identities']['coordinator'],
                approved_by=h.seed['identities']['approver']))
        db.add(m.Policy(
            id=converted_id, department_id=sibling['id'], name=other_name, kind='catalogue',
            definition={'scope': {}, 'severity': 'mandatory',
                        'rule': {'kind': 'catalogue', 'id': 'workload_limit',
                                 'catalogue_version': 2, 'on': True, 'lines': [good_line, bad_line]}},
            status='active', active=True, starts_on=date(2020, 1, 1), owner='Synthetic owner',
            source='Synthetic source', created_by=h.seed['identities']['coordinator'],
            approved_by=h.seed['identities']['approver']))
        db.flush()
        for sid in (source_a, source_b):
            db.add(m.RuleSourceBinding(
                department_id=sibling['id'], source_policy_id=sid, source_revision=1,
                data={'source_policy_id': sid, 'source': {'id': sid, 'department_id': sibling['id']},
                      'destinations': [{'kind': 'policy', 'id': converted_id}]}))
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    for role in ('coordinator', 'approver', 'auditor'):
        result = h.get(role, url)
        assert shown(result, healthy), role
        assert 'unresolved_lines' not in result, role
        assert not [mark for mark in result['markers'] if mark['kind'] == 'unresolved_line'], role
        said = json.dumps(result)
        assert all(token not in said for token in (converted_id, bad_line['id'], other_name, source_a, source_b)), role


def test_rota_check_scopes_unreadable_rules_to_the_rotas_department(h):
    """#5567: an unreadable rule in Dept B neither fails nor leaks into Dept A's checks, while Dept B still fails closed."""
    from .governance_support import identity
    from .test_organisation_isolation import create_sibling_department

    draft, healthy, _, _ = department(h)
    shift_id = h.detail(draft)['shifts'][0]['id']
    sibling = create_sibling_department(h)
    dept_b = sibling['id']
    identity(h, 'sibling_coordinator', ['coordinator'], department=dept_b)
    identity(h, 'sibling_approver', ['approver'], department=dept_b)
    identity(h, 'sibling_auditor', ['auditor'], department=dept_b)

    dept_b_draft = h.command('sibling_coordinator', 'workspace.create', {
        'name': 'Dept B synthetic rota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'})['workspace']

    other_name = 'Second department synthetic unreadable quota'
    good_line = limit(40, starts_on='2026-10-01', settings=block(metric='session_units', window_alignment='calendar_week'))
    bad_line = limit(20, starts_on='2026-10-01', settings=block(metric='session_units', window_alignment='rolling'))
    other_id = str(uuid4())
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Policy(
            id=other_id, department_id=dept_b, name=other_name, kind='catalogue',
            definition={'scope': {}, 'severity': 'mandatory',
                        'rule': {'kind': 'catalogue', 'id': 'session_units_per_week',
                                 'catalogue_version': 1, 'on': True, 'lines': [good_line, bad_line]}},
            status='active', active=True, starts_on=date(2020, 1, 1), owner='Synthetic owner', source='Synthetic source',
            created_by=h.seed['identities']['sibling_coordinator'], approved_by=h.seed['identities']['sibling_approver']))
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    leaks = (other_id, bad_line['id'], other_name)
    # Dept A reads and checks must succeed cleanly and never leak Dept B's rule ID or line number.
    for role in ('coordinator', 'approver', 'auditor'):
        for path in (
            f"/api/workspaces/{draft['id']}/fix-list",
            f"/api/workspaces/{draft['id']}/summary",
            f"/api/workspaces/{draft['id']}/shifts/{shift_id}/rules",
            f"/api/workspaces/{draft['id']}/rules-explained",
            f"/api/workspaces/{draft['id']}/rule-map",
        ):
            payload = h.get(role, path)
            said = json.dumps(payload)
            assert all(token not in said for token in leaks), (role, path, said)

    validated = h.lifecycle(draft, 'validate')
    assert validated['validation']['valid']
    assert all(token not in json.dumps(validated) for token in leaks)

    submitted = h.lifecycle(validated['workspace'], 'submit')['workspace']
    assert submitted['status'] == 'submitted'
    for role in ('coordinator', 'approver', 'auditor'):
        for path in (f"/api/workspaces/{submitted['id']}/fix-list", f"/api/workspaces/{submitted['id']}/summary"):
            said = json.dumps(h.get(role, path))
            assert all(token not in said for token in leaks), (role, path)

    approved = h.lifecycle(submitted, 'approve', 'approver')['workspace']
    assert approved['status'] == 'approved'
    published = h.lifecycle(approved, 'publish')['workspace']
    assert published['status'] == 'published'

    # Dept B itself MUST still fail closed and report Dept B's unreadable rule ID and line number accurately.
    expected_field = f'rules.{other_id}.definition.rule.lines.1.window_days'
    for action in ('validate', 'submit'):
        error = h.lifecycle(dept_b_draft, action, 'sibling_coordinator', status=422)['error']
        assert error['code'] == 'SCHEMA_INVALID', (action, error)
        assert error['details'][0]['field'] == expected_field, (action, error)
    for role in ('sibling_coordinator', 'sibling_approver', 'sibling_auditor'):
        for path in (f"/api/workspaces/{dept_b_draft['id']}/fix-list", f"/api/workspaces/{dept_b_draft['id']}/summary"):
            reply = h.client(role).get(path)
            assert reply.status_code == 422, (role, path, reply.text)
            error = reply.json()['error']
            assert error['code'] == 'SCHEMA_INVALID', (role, path, error)
            assert error['details'][0]['field'] == expected_field, (role, path, error)


def test_rota_check_ignores_sibling_non_safety_damage_but_fails_closed_on_own(h):
    """#5567: unreadable provably non-safety rules in Dept B never affect Dept A; Dept A fails closed on its own."""
    from .governance_support import identity
    from .test_organisation_isolation import create_sibling_department

    draft, _, counted, _ = department(h)
    sibling = create_sibling_department(h)
    dept_b = sibling['id']
    identity(h, 'sibling_coordinator', ['coordinator'], department=dept_b)
    identity(h, 'sibling_approver', ['approver'], department=dept_b)

    broken_quota_id, broken_v2_quota_id, broken_goal_id, proposed_bad_id = (str(uuid4()) for _ in range(4))
    bad_quota_line = limit(20, starts_on='2026-10-01', settings=block(metric='session_units', window_alignment='rolling'))
    bad_v2_quota_line = limit(18, starts_on='2026-10-01', settings=block(metric='duties', window_alignment='rolling'))
    proposed_bad_line = limit(15, starts_on='2026-10-01', settings=block(metric='session_units', window_alignment='rolling'))
    with transaction(h.app.state.engine, write=True) as db:
        common = dict(department_id=dept_b, starts_on=date(2020, 1, 1), owner='Synthetic owner', source='Synthetic source',
                      created_by=h.seed['identities']['sibling_coordinator'],
                      approved_by=h.seed['identities']['sibling_approver'])
        db.add_all([
            m.Policy(id=broken_quota_id, name='Dept B broken quota', kind='catalogue',
                     definition={'scope': {}, 'severity': 'mandatory',
                                 'rule': {'kind': 'catalogue', 'id': 'session_units_per_week',
                                          'catalogue_version': 1, 'on': True, 'lines': [bad_quota_line]}},
                     status='active', active=True, **common),
            m.Policy(id=broken_v2_quota_id, name='Dept B broken v2 workload quota', kind='catalogue',
                     definition={'scope': {}, 'severity': 'mandatory',
                                 'rule': {'kind': 'catalogue', 'id': 'workload_limit',
                                          'catalogue_version': 2, 'on': True, 'lines': [bad_v2_quota_line]}},
                     status='active', active=True, **common),
            m.Policy(id=broken_goal_id, name='Dept B incomplete goal', kind='catalogue',
                     definition={'scope': {}, 'severity': 'advisory',
                                 'rule': {'kind': 'catalogue', 'id': 'fair_share', 'catalogue_version': 2,
                                          'on': True, 'lines': [line(numbers={'apply': {'value': None, 'level': 'medium'}})]}},
                     status='active', active=True, **common),
            m.Policy(id=proposed_bad_id, name='Dept B proposed bad quota', kind='catalogue',
                     definition={'scope': {}, 'severity': 'mandatory',
                                 'rule': {'kind': 'catalogue', 'id': 'session_units_per_week',
                                          'catalogue_version': 1, 'on': True, 'lines': [proposed_bad_line]}},
                     status='proposed', active=True, **common),
        ])
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    dept_b_tokens = (broken_quota_id, broken_v2_quota_id, broken_goal_id, proposed_bad_id,
                     'Dept B broken quota', 'Dept B broken v2 workload quota', 'Dept B incomplete goal',
                     'Dept B proposed bad quota', bad_quota_line['id'], bad_v2_quota_line['id'], proposed_bad_line['id'])

    validated = h.lifecycle(draft, 'validate')
    assert validated['validation']['valid']
    assert not any(f['code'].startswith('FAIR_SHARE_GOAL_') for f in validated['validation']['findings'])
    assert all(token not in json.dumps(validated) for token in dept_b_tokens)
    for role in ('coordinator', 'approver', 'auditor'):
        for path in (f"/api/workspaces/{draft['id']}/fix-list", f"/api/workspaces/{draft['id']}/summary"):
            said = json.dumps(h.get(role, path))
            assert all(token not in said for token in dept_b_tokens), (role, path)

    # Now damage Dept A's own rule too: Dept A must fail closed naming ONLY Dept A's rule, never Dept B's.
    damage(h, counted)
    expected_own = f"rules.{counted['id']}.definition.rule.lines.0.window_days"
    for action in ('validate', 'submit'):
        error = h.lifecycle(draft, action, status=422)['error']
        assert error['code'] == 'SCHEMA_INVALID', (action, error)
        assert error['details'][0]['field'] == expected_own, (action, error)
        assert all(token not in json.dumps(error) for token in dept_b_tokens), (action, error)
    for role in ('coordinator', 'approver', 'auditor'):
        reply = h.client(role).get(f"/api/workspaces/{draft['id']}/fix-list")
        assert reply.status_code == 422, (role, reply.text)
        error = reply.json()['error']
        assert error['code'] == 'SCHEMA_INVALID' and error['details'][0]['field'] == expected_own
        assert all(token not in json.dumps(error) for token in dept_b_tokens), (role, error)


def test_rota_check_fails_closed_redacted_on_sibling_safety_or_malformed_rules(h):
    """#5567 + Invariant #1: corrupted cross-dept safety or unprovable-kind rules fail closed with zero Dept B disclosure."""
    from .governance_support import identity
    from .test_organisation_isolation import create_sibling_department

    draft, _, _, _ = department(h)
    sibling = create_sibling_department(h)
    dept_b = sibling['id']
    identity(h, 'sibling_coordinator', ['coordinator'], department=dept_b)
    identity(h, 'sibling_approver', ['approver'], department=dept_b)

    bad_safety_line = line(numbers={'min': {'value': -5, 'level': 'mandatory'}})
    cases = [
        ('catalogue_safety', 'catalogue', {
            'scope': {}, 'severity': 'mandatory',
            'rule': {'kind': 'catalogue', 'id': 'rest_between_duties',
                     'catalogue_version': 1, 'on': True, 'lines': [bad_safety_line]}}, 'SCHEMA_INVALID'),
        ('primitive_safety', 'min_rest', {
            'scope': {}, 'severity': 'mandatory', 'rule': {'kind': 'min_rest', 'hours': -5}}, 'SCHEMA_INVALID'),
        ('malformed_shape', 'min_rest', {}, 'SOLVER_RULE_INCOMPATIBLE'),
        ('unknown_catalogue', 'catalogue', {
            'scope': {}, 'severity': 'mandatory',
            'rule': {'kind': 'catalogue', 'id': 'unknown_safety_entry',
                     'catalogue_version': 1, 'on': True, 'lines': [bad_safety_line]}}, 'SCHEMA_INVALID'),
    ]

    other_id = str(uuid4())
    for index, (case, kind, definition, expected_code) in enumerate(cases):
        other_name = f'Dept B synthetic {case} rule'
        with transaction(h.app.state.engine, write=True) as db:
            if index == 0:
                db.add(m.Policy(
                    id=other_id, department_id=dept_b, name=other_name, kind=kind, definition=definition,
                    status='active', active=True, starts_on=date(2020, 1, 1), owner='Synthetic owner', source='Synthetic source',
                    created_by=h.seed['identities']['sibling_coordinator'], approved_by=h.seed['identities']['sibling_approver']))
            else:
                row = db.get(m.Policy, other_id)
                row.name, row.kind, row.definition = other_name, kind, definition
                row.revision += 1
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

        leaks = (other_id, other_name, bad_safety_line['id'], dept_b, 'lines.0')
        for action in ('validate', 'submit'):
            error = h.lifecycle(draft, action, status=422)['error']
            assert error['code'] == expected_code, (case, action, error)
            assert error['details'][0]['field'] == 'rules.other_department', (case, action, error)
            assert all(token not in json.dumps(error) for token in leaks), (case, action, error)
        for role in ('coordinator', 'approver', 'auditor'):
            for path in (
                f"/api/workspaces/{draft['id']}/fix-list",
                f"/api/workspaces/{draft['id']}/summary",
                f"/api/workspaces/{draft['id']}/rule-map",
            ):
                reply = h.client(role).get(path)
                assert reply.status_code == 422, (case, role, path, reply.text)
                error = reply.json()['error']
                assert error['code'] == expected_code, (case, role, path, error)
                assert error['details'][0]['field'] == 'rules.other_department', (case, role, path, error)
                assert all(token not in json.dumps(error) for token in leaks), (case, role, path, error)


def test_domain_check_entry_points_scope_unreadable_rules_to_workspace_department():
    """#5567 + Invariant #1: non-safety cross-dept unreadable rules are skipped; safety/unprovable-kind fail closed redacted."""
    from packages.domain.input_manifest import manifest
    from packages.domain.rule_explainer import explain_rules
    from packages.domain.solver_rules import compatibility_issues
    from packages.domain.validation import evaluate
    from tests.rota_strategies import snapshot

    data = snapshot({
        'zone': 'Etc/UTC', 'first': '2026-10-04', 'people': 1, 'duties': [[0, 'day']], 'neighbours': [],
        'leave': [], 'cover': {'day': [1, 1]}, 'placed': [[0, 0]], 'rules': [], 'limits': [],
    })
    own_dept = data['workspace']['department_id']
    healthy = counting('days_in_a_row', 1, limit(6), department_id=own_dept)
    other_readable_rest = counting('rest_between_duties', 1, line(numbers={'min': {'value': 11, 'level': 'mandatory'}}),
                                   department_id='other', name='Dept B readable rest')
    bad_other_line = limit(3, settings=block(window_alignment='rolling'))
    other_quota = counting('duties_per_month', 1, bad_other_line, department_id='other', name='Dept B quota')
    other_goal = counting('fair_share', 2, line(numbers={'apply': {'value': None, 'level': 'medium'}}),
                          department_id='other', name='Dept B incomplete goal')
    data['departments'] = {own_dept: {'id': own_dept}, 'other': {'id': 'other'}}
    data['policies'] = [healthy, other_readable_rest, other_quota, other_goal]
    data['_live_safety_staleness'] = {'policies': [healthy, other_readable_rest, other_quota, other_goal]}
    non_safety_ids = (other_quota['id'], other_goal['id'], bad_other_line['id'])

    # Readable other-department safety rules stay intact while unreadable non-safety other-department rules are skipped.
    assert [p['id'] for p in active_rules(data['policies'], context=data)] == [healthy['id'], other_readable_rest['id']]
    assert applicable_policies(data) == []
    checked = evaluate(data)
    assert checked['valid'] and all(token not in json.dumps(checked) for token in non_safety_ids)
    built = manifest(data, include_review=True)
    assert built['token'] and all(token not in json.dumps(built) for token in (other_quota['id'], bad_other_line['id']))
    assert compatibility_issues(data) == []
    assert all(token not in json.dumps(rule_map(data, reach_only=True), default=str) for token in non_safety_ids)
    assert all(token not in json.dumps(explain_rules(data)) for token in non_safety_ids)

    # Corrupted cross-department mandatory safety or unprovable-kind rules MUST fail closed and redact all Dept B identifiers.
    bad_safety_line = line(numbers={'min': {'value': -4, 'level': 'mandatory'}})
    damaged_other_rules = [
        counting('rest_between_duties', 1, bad_safety_line, department_id='other', name='Dept B broken rest'),
        {'id': str(uuid4()), 'department_id': 'other', 'name': 'Dept B bad min_rest', 'kind': 'min_rest',
         'status': 'active', 'active': True, 'revision': 1, 'starts_on': '2026-01-01', 'ends_on': None,
         'definition': {'scope': {}, 'severity': 'mandatory', 'rule': {'kind': 'min_rest', 'hours': -5}}},
        {'id': str(uuid4()), 'department_id': 'other', 'name': 'Dept B bad duty run rest', 'kind': 'rest_after_duty_run',
         'status': 'active', 'active': True, 'revision': 1, 'starts_on': '2026-01-01', 'ends_on': None,
         'definition': {'scope': {}, 'severity': 'mandatory', 'rule': {'kind': 'rest_after_duty_run', 'hours': -2}}},
        {'id': str(uuid4()), 'department_id': 'other', 'name': 'Dept B bad transition', 'kind': 'forbidden_transition',
         'status': 'active', 'active': True, 'revision': 1, 'starts_on': '2026-01-01', 'ends_on': None,
         'definition': {'scope': {}, 'severity': 'mandatory', 'rule': {'kind': 'forbidden_transition', 'from_types': 'bad'}}},
        {'id': str(uuid4()), 'department_id': 'other', 'name': 'Dept B malformed shape', 'kind': 'min_rest',
         'status': 'active', 'active': True, 'revision': 1, 'starts_on': '2026-01-01', 'ends_on': None,
         'definition': {}},
        counting('unknown_catalogue_entry', 1, bad_safety_line, department_id='other', name='Dept B unknown catalogue'),
    ]
    for damaged_rule in damaged_other_rules:
        damaged_data = {**deepcopy(data), 'policies': [healthy, other_readable_rest, damaged_rule]}
        secret_tokens = (damaged_rule['id'], damaged_rule['name'], bad_safety_line['id'])
        with pytest.raises(ValidationError) as refused:
            active_rules(damaged_data['policies'], context=damaged_data)
        errors = refused.value.errors(include_input=False, include_url=False)
        assert errors[0]['loc'] == ('rules', 'other_department'), (damaged_rule['name'], errors)
        assert all(token not in json.dumps(errors) for token in secret_tokens), (damaged_rule['name'], errors)

        with pytest.raises(ValidationError) as eval_refused:
            evaluate(damaged_data)
        eval_errors = eval_refused.value.errors(include_input=False, include_url=False)
        assert eval_errors[0]['loc'] == ('rules', 'other_department'), (damaged_rule['name'], eval_errors)
        assert all(token not in json.dumps(eval_errors) for token in secret_tokens), (damaged_rule['name'], eval_errors)

        issues = compatibility_issues(damaged_data)
        assert issues and issues[0]['field'] == 'rules.other_department', (damaged_rule['name'], issues)
        assert all(token not in json.dumps(issues) for token in secret_tokens), (damaged_rule['name'], issues)

    # Org-wide (department_id=None) unreadable rules still fail closed with their exact rule ID and line.
    org_wide = counting('duties_per_month', 1, bad_other_line, department_id=None, name='Org-wide unreadable quota')
    org_wide_data = {**deepcopy(data), 'policies': [healthy, org_wide]}
    with pytest.raises(ValidationError) as org_refused:
        active_rules(org_wide_data['policies'], context=org_wide_data)
    assert org_refused.value.errors()[0]['loc'] == ('rules', org_wide['id'], 'definition', 'rule', 'lines', 0, 'window_days')

    # On Dept B's own workspace, checking still fails closed naming Dept B's unreadable rule.
    dept_b_data = {**deepcopy(data), 'workspace': {**data['workspace'], 'department_id': 'other'},
                   'department': {**data['department'], 'id': 'other'}}
    with pytest.raises(ValidationError) as refused:
        active_rules(dept_b_data['policies'], context=dept_b_data)
    assert refused.value.errors()[0]['loc'] == ('rules', other_quota['id'], 'definition', 'rule', 'lines', 0, 'window_days')
