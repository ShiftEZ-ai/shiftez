"""An exact regular workload can exempt dates without shortening its nominal reference."""
from copy import deepcopy
from datetime import date, timedelta

import pytest
from ortools.sat.python import cp_model
from pydantic import ValidationError

from packages.contracts.schemas import CatalogueRule, DateSetInput, PolicyDefinition, QuotaProration
from packages.domain.conditions import safety_scope_uses_changes
from packages.domain.cp_sat_quotas import add_quotas
from packages.domain.quotas import quota_bound
from packages.domain.validation import evaluate
from .test_exact_workload_proration import (by_comparison, catalogue, csv_records, duty, exact, excluded, quota, report)
from .test_finding_causes import cause_data, cause_snapshot, uid
from .test_quota_working_day_proration import working_data


DAYS = [(date(2026, 9, 27) + timedelta(days=i)).isoformat() for i in range(17)]
BLOCK = {'starts_on': DAYS[0], 'ends_on': DAYS[16], 'window_alignment': 'rolling'}
SET = uid('exempt-days')
RELIEF = {**BLOCK, **exact(8), 'relief_date_set_id': SET}
FILTER = {'conditions': [{'field': 'date_set_ids', 'op': 'none', 'values': [SET]}]}


def period(data, key, *dates):
    value = DateSetInput(name='Shared dates', entries=[
        {'id': uid(f'{key}-{n}'), 'name': f'Entry {n}', 'first_day': DAYS[first], 'last_day': DAYS[last]}
        for n, (first, last) in enumerate(dates)])
    data['date_sets'][key] = {'id': key, 'department_id': data['workspace']['department_id'],
                              **value.model_dump(mode='json')}


@pytest.fixture
def block(working_data):
    data, pid = working_data
    data['workspace'].update(starts_on=DAYS[0], ends_on=DAYS[-1])
    hours = data['operating_calendars'][data['department']['operating_calendar_id']]['definition']
    hours['week'] = [{'weekday': day, 'windows': [{'start_time': '00:00', 'end_time': '24:00'}]} for day in range(7)]
    period(data, SET, (4, 6), (6, 7))
    return data, pid, hours


def leave(data, pid, start, end):
    data['availability'].append({'id': uid(f'away-{start}'), 'person_id': pid, 'kind': 'approved_leave',
                                 'start': f'{DAYS[start]}T00:00:00+02:00', 'end': f'{DAYS[end]}T00:00:00+02:00'})


def bounds(data, policy, expected, actual, days, full=16):
    before = deepcopy(data)
    checked, rows = report(data)
    assert data == before
    pair = by_comparison(rows, policy)
    assert set(pair) == {'minimum', 'maximum'}
    assert {(r['amount'], r['actual']) for r in pair.values()} == {(expected, actual)}
    facts = pair['minimum']['proration']
    assert facts == pair['maximum']['proration']
    assert QuotaProration.model_validate(facts).model_dump(mode='json') == facts
    assert (facts['working_days'], facts['full_working_days']) == (days, full)
    assert (facts['effective_minimum'], facts['effective_maximum']) == (expected, expected)
    return checked, facts


@pytest.mark.parametrize('basis', ['department_days', 'countable_session_days', 'rotation_weekdays'])
@pytest.mark.parametrize('scheduled', [False, True])
def test_overlap_and_closed_sessions_never_reset_the_nominal_reference(block, basis, scheduled):
    data, pid, hours = block
    hours['date_set_rules'] = [{'date_set_id': SET, 'windows': []}]
    policy = quota(data, pid, proration_basis=basis, **RELIEF)
    if scheduled:
        for day in DAYS[:16]:
            duty(data, pid, day)
    else:
        data['shifts'], data['focus_ids'] = [], []
    actual = 12 if scheduled else 0
    checked, facts = bounds(data, policy, 6, actual, 12)
    assert excluded(facts) == dict.fromkeys(DAYS[4:8], 'workload_relief')
    assert {r['proration_working_days'] for r in csv_records(checked)} == {'12'}
    leave(data, pid, 4, 8)
    bounds(data, policy, 6, actual, 12)
    leave(data, pid, 7, 10)
    _, facts = bounds(data, policy, 5, actual, 10)
    assert excluded(facts)[DAYS[7]] == 'workload_relief'
    assert excluded(facts)[DAYS[8]] == 'leave'


def test_calendar_precedence_and_empty_set_after_cancellation(block):
    data, pid, hours = block
    other = uid('other')
    period(data, other, (6, 6))
    hours['date_set_rules'] = [{'date_set_id': key, 'windows': []} for key in (SET, other)]
    hours['overrides'] = [{'on': DAYS[8], 'windows': []}]
    policy = quota(data, pid, proration_weekdays=list(range(7)), **RELIEF)
    duty(data, pid, DAYS[4])
    _, facts = bounds(data, policy, 6, 0, 11, 14)
    assert excluded(facts)[DAYS[6]] == excluded(facts)[DAYS[8]] == 'calendar_closed'
    period(data, SET, (10, 12))
    bounds(data, policy, 6, 1, 11, 14)
    period(data, SET)
    bounds(data, policy, 8, 1, 14, 14)


def test_split_fragments_preserve_reference_and_round_once_with_linked_work(block):
    data, pid, _ = block
    policy = quota(data, pid, **RELIEF)
    data['workspace'].update(starts_on=DAYS[0], ends_on=DAYS[4])
    bounds(data, policy, 2, 0, 4)
    data['workspace'].update(starts_on=DAYS[8], ends_on=DAYS[16])
    bounds(data, policy, 4, 0, 8)
    first, second = uid('first'), uid('second')
    data['quota_context'].update(publications=[
        {'publication_id': uid(source), 'sequence': 1, 'workspace_id': source} for source in (first, second)],
        planned_publication_intervals=[(DAYS[0], DAYS[3]), (DAYS[3], DAYS[8])])
    duty(data, pid, DAYS[0], workspace_id=first)
    duty(data, pid, DAYS[3], workspace_id=second)
    duty(data, pid, DAYS[5], workspace_id=second)
    _, facts = bounds(data, policy, 6, 2, 12)
    assert facts['commitments'] == 2 and facts['remaining'] == 4
    leave(data, pid, 2, 4)
    bounds(data, policy, 5, 2, 10)
    leave(data, pid, 8, 9)
    _, facts = bounds(data, policy, 5, 2, 9)
    assert facts['unrounded_amount'] == 4.5


@pytest.mark.parametrize('absent,expected', [(False, 6), (True, 5)])
def test_cp_sat_counts_only_ordinary_work_and_preserves_independent_cap(block, absent, expected):
    data, pid, _ = block
    policy = quota(data, pid, **RELIEF)
    cap = quota(data, pid, name='all-duties', comparison='maximum', amount=expected + 1, **BLOCK)
    if absent:
        leave(data, pid, 7, 10)
    model = cp_model.CpModel()
    choices = []
    for day in DAYS[:15]:
        if absent and day in DAYS[7:10]:
            continue
        shift = duty(data, pid, day)
        choices.append((shift, shift['participants'][0], None, None, model.new_bool_var(day)))
    assert add_quotas(model, data, {pid: choices}, lambda *_: None) == []
    model.maximize(sum(x for *_, x in choices if x.name in DAYS[4:8]))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    assert solver.solve(model) == cp_model.OPTIMAL
    assert solver.objective_value == 1
    for shift, _, _, _, x in choices:
        if not solver.value(x):
            shift['participants'] = []
    checked, _ = bounds(data, policy, expected, expected, expected * 2)
    assert by_comparison(checked['quota_report']['rows'], cap)['maximum']['actual'] == expected + 1


@pytest.mark.parametrize('change', [{'workload_mode': None}, {'proration_bounds': 'none'}, {'overtime': 'include'},
                                    {'proration_basis': 'eligible_duty_days'}, {'amount': 0, 'maximum_amount': 0}])
def test_refuse_ambiguous_or_unsafe_relief_settings(change):
    with pytest.raises(ValidationError, match='Workload relief'):
        PolicyDefinition.model_validate({'rule': {'kind': 'block_quota', 'metric': 'duties', **RELIEF, **change}})


def test_date_filter_and_replacements_cannot_stack_with_relief():
    rule = {'kind': 'block_quota', 'metric': 'duties', **RELIEF}
    for extra in ({'scope': {'conditions': FILTER}}, {'overrides': [uid('unrelated-cap')]}):
        with pytest.raises(ValidationError, match='date filters or replacements'):
            PolicyDefinition.model_validate({'rule': rule, **extra})
    authoring = catalogue({'min': {'value': 8}, 'max': {'value': 8}}, relief_date_set_id=SET)
    authoring['lines'][0]['where'] = FILTER
    with pytest.raises(ValidationError, match='date filters or replacements'):
        CatalogueRule.model_validate(authoring)


def test_none_keeps_legacy_counting_and_control_uses_its_own_reference(block):
    data, pid, _ = block
    relief = quota(data, pid, **RELIEF)
    control = quota(data, pid, name='control', **BLOCK, **exact(8))
    filtered = quota(data, pid, name='filter', scope={'conditions': FILTER}, **BLOCK, **exact(8))
    for day in DAYS[:16]:
        duty(data, pid, day)
    checked, _ = bounds(data, relief, 6, 12, 12)
    for policy, actual in [(filtered, 12), (control, 16)]:
        pair = by_comparison(checked['quota_report']['rows'], policy)
        assert len(pair) == 2 and {(r['amount'], r['actual']) for r in pair.values()} == {(8, actual)}
        assert quota_bound(policy, pid) != quota_bound(relief, pid)


@pytest.mark.parametrize('fault', ['missing', 'foreign', 'inactive', 'empty', 'expired', 'undeclared', 'unsupported'])
def test_unknown_references_stop_validation_and_solver(block, fault):
    data, pid, hours = block
    policy = quota(data, pid, **RELIEF)
    if fault == 'missing':
        data['date_sets'].clear()
    elif fault == 'foreign':
        data['date_sets'][SET]['department_id'] = uid('other-department')
    elif fault == 'inactive':
        data['date_sets'][SET]['active'] = False
    elif fault == 'empty':
        hours['week'] = []
    elif fault == 'expired':
        data['operating_calendars'][data['department']['operating_calendar_id']]['ends_on'] = DAYS[8]
    elif fault == 'undeclared':
        data['department'] = {}
    else:
        policy['definition']['rule']['proration_basis'] = 'eligible_duty_days'
    checked = evaluate(data, quota_only=True)
    assert not checked['quota_report']['complete'] and not checked['quota_report']['rows']
    assert {f['code'] for f in checked['findings']} == {'QUOTA_PRORATION_UNRESOLVED'}
    assert {f['code'] for f in add_quotas(cp_model.CpModel(), data, {}, lambda *_: None)} == {'QUOTA_PRORATION_UNRESOLVED'}


def test_declared_days_and_dated_membership_without_calendar_or_surviving_sessions(block):
    data, pid, _ = block
    data['department'] = {}
    data['shifts'], data['focus_ids'] = [], []
    for member in data['memberships']:
        if member['person_id'] == pid:
            member['starts_on'] = DAYS[2]
    leave(data, pid, 0, 2)
    policy = quota(data, pid, proration_weekdays=list(range(7)), **RELIEF)
    _, facts = bounds(data, policy, 5, 0, 10)
    assert excluded(facts)[DAYS[0]] == 'not_a_member'


@pytest.mark.parametrize('metric,actual', [('duties', 1), ('scheduled_hours', 4)])
def test_overnight_uses_duty_start_or_actual_local_hours(block, metric, actual):
    data, pid, _ = block
    policy = quota(data, pid, metric=metric, **RELIEF)
    for index in (3, 7):
        shift = duty(data, pid, DAYS[index], start='22:00')
        shift['end'] = shift['participants'][0]['end'] = f'{DAYS[index + 1]}T02:00:00+02:00'
    bounds(data, policy, 6, actual, 12)


def test_catalogue_line_resolves_both_bounds_and_tracks_only_referenced_changes(block):
    from .test_rule_lines import line, person, rule

    data, pid, _ = block
    source = catalogue(None, **BLOCK)
    source['lines'] = [line(who=person(pid), settings={'block_quota': {'relief_date_set_id': SET}},
                            numbers={'min': {'value': 8}, 'max': {'value': 8}})]
    validated = CatalogueRule.model_validate(source).model_dump(mode='json')
    policy = rule('duties_per_period', *validated['lines'], settings=validated['settings'],
                  department_id=data['workspace']['department_id'])
    data['policies'] = [policy]
    assert safety_scope_uses_changes(policy['definition'], {'date_sets': {SET}})
    assert not safety_scope_uses_changes(policy['definition'], {'date_sets': {uid('another-set')}})
    bounds(data, policy, 6, 0, 12)


def test_mandatory_relief_uses_todays_dates_for_amount_and_contributions(block):
    from apps.api.workspace_baselines import bind_todays_lists

    data, pid, _ = block
    policy = quota(data, pid, **RELIEF)
    duty(data, pid, DAYS[4])
    bounds(data, policy, 6, 0, 12)
    current = {'date_sets': {}, 'workspace': data['workspace']}
    period(current, SET, (10, 11))
    bind_todays_lists(data, (current, {'date_sets': {SET}}, ()))
    bounds(data, policy, 7, 1, 14)


def test_admission_checks_active_department_set_and_protects_references(h):
    from .test_date_sets_api import date_set, reference_change

    row = date_set(h)

    def propose(ident, status):
        return h.command('coordinator', 'policy.create', {
            'name': 'Synthetic ordinary relief', 'owner': 'Synthetic owner', 'source': 'Synthetic reference test',
            'starts_on': '2020-01-01', 'definition': {'scope': {'person_id': h.seed['people'][0]},
                'rule': {'kind': 'block_quota', 'metric': 'duties', **RELIEF, 'relief_date_set_id': ident}}}, status=status)
    assert propose(uid('missing'), 404)['error']['code'] == 'NOT_FOUND'
    inactive = date_set(h, name='Archived', active=False)
    assert propose(inactive['id'], 422)['error']['code'] == 'DATE_SET_INACTIVE'
    created = propose(row['id'], 200)['record']
    assert created['definition']['rule']['relief_date_set_id'] == row['id']
    assert reference_change(h, row, 'set_delete', 409)['error']['code'] == 'DATE_SET_IN_USE'
    reference_change(h, row, 'rename')


def approved_relief(h, row, *, line_settings=None, **settings):
    from .test_rule_catalogue_api import approve, line, person, propose

    parent = catalogue(None, starts_on='2026-10-04', ends_on='2026-10-11', window_alignment='calendar_week',
                       proration_weekdays=list(range(7)), relief_date_set_id=row['id'], **settings)
    lines = [line(who=person(h.seed['people'][0]), numbers={'min': {'value': 7}, 'max': {'value': 7}},
                  settings=line_settings or {})]
    return approve(h, propose(h, 'duties_per_period', lines, settings=parent['settings'])['record'])


def test_catalogue_inherited_reference_survives_approval_and_date_moves(h):
    from .test_date_sets_api import date_set, value

    row = date_set(h)
    policy = approved_relief(h, row)
    draft = h.workspace()

    def read():
        checked = evaluate(h.snapshot(draft), quota_only=True)
        assert checked['quota_report']['complete'], checked['findings']
        pair = by_comparison(checked['quota_report']['rows'], policy)
        assert set(pair) == {'minimum', 'maximum'}
        assert len(checked['quota_report']['rows']) == 2, checked['quota_report']['rows']
        assert pair['minimum']['proration']['full_working_days'] == 5, pair['minimum']['proration']
        return {r['amount'] for r in pair.values()}

    # The selected department calendar works five days. Two are exempt, leaving 7 × 3 / 5 = 4.2.
    assert read() == {4}
    h.configure('date_sets', value(row, entries=[]), row['id'], row['revision'])
    assert read() == {7}


@pytest.mark.parametrize('override', [False, True])
def test_inherited_rotation_calendar_refreshes_exact_bounds_and_feasibility(h, override):
    from packages.domain.input_manifest import feasibility_token
    from .test_date_sets_api import date_set
    from .test_quota_working_days_today import calendar, rotation_calendar

    clinic = rotation_calendar(h, h.seed['people'][0])
    settings = {'block_quota': {'proration_basis': 'department_days'}} if override else {}
    policy = approved_relief(h, date_set(h), proration_basis='rotation_weekdays', line_settings=settings)
    draft = h.workspace('Existing')

    def read(workspace):
        data = h.snapshot(workspace)
        checked = evaluate(data, quota_only=True)
        assert checked['quota_report']['complete'], checked['findings']
        pair = by_comparison(checked['quota_report']['rows'], policy)
        assert set(pair) == {'minimum', 'maximum'}
        assert pair['minimum']['proration']['full_working_days'] == 7
        return (pair['minimum']['amount'], pair['maximum']['amount']), feasibility_token(data)

    initial, token = read(draft)
    assert initial == (5, 5)
    calendar(h, 'Synthetic clinic hours', ('2026-10-06', '2026-10-07'), clinic)
    current, updated_token = read(draft)
    fresh, _ = read(h.workspace('Fresh'))
    assert fresh == ((5, 5) if override else (3, 3))
    assert current == fresh
    assert (updated_token != token) is (not override)


def test_damaged_quota_settings_cannot_certify_a_calendar_change_as_irrelevant():
    from apps.api.workspace_baselines import sized_by_working_days

    rule = catalogue({'min': {'value': 7}, 'max': {'value': 7}}, proration_basis='rotation_weekdays')
    rule['lines'][0]['settings'] = {'block_quota': 'damaged'}
    assert sized_by_working_days({'definition': {'rule': rule}}, ['clinics'])
