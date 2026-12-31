"""Regression contract for mandatory workload capacity.

Use the resolved minimum as demand. Bound credit independently for that person, line
and window, starting with immutable contributions and counting each editable session
at most once. Use the same necessary conditions for readiness, findings and solver
diagnostics. Keep the mandatory constraints and the search result independent.

Tighten only for proven exclusions. For whole duties, a maximum set of disjoint
reserved intervals bounds the choices. Intersect with applicable daily limits after
fixed work, respecting scope, exceptions and overtime. A rest gap must be binding
even with intervening choices. For unsupported combinations retain a looser sound
bound. Missing inputs cannot establish a shortage. Only a validated rota witnesses
feasibility. Date evidence below is a proposed internal diagnostic, limited to the
local date, public finding code and applicable rule reference.
"""
import copy
from zoneinfo import ZoneInfo

import pytest

from packages.contracts.schemas import PolicyDefinition
from packages.domain.candidate_evidence import candidate_evidence
from packages.domain.cp_sat import generate
from packages.domain.quota_capacity import DutyCapacity
from packages.domain.finding_causes import quota_shortfalls
from packages.domain.time import aware
from packages.domain.validation import evaluate, finding_observations
from .test_exact_workload_proration import by_comparison, duty, exact, open_sessions, quota, report, split_block
from .test_finding_causes import cause_data, cause_snapshot, policy, type_definition, uid
from .test_quota_working_day_proration import working_data


# Four Sunday–Thursday weeks. The last three working dates are on leave.
CLINICS = (
    '2026-09-27', '2026-09-28', '2026-09-29', '2026-09-30', '2026-10-01',
    '2026-10-04', '2026-10-05', '2026-10-06', '2026-10-07', '2026-10-08',
    '2026-10-11', '2026-10-12', '2026-10-13', '2026-10-14',
)
FREE = ('2026-10-15', '2026-10-18', '2026-10-19')
LEAVE = ('2026-10-20', '2026-10-21', '2026-10-22')


def opportunities(data, *slots):
    # Replace the harness's empty template so it cannot contribute an extra duty.
    open_sessions(data, *slots)
    template = data['shifts'].pop(0)
    data['focus_ids'].remove(template['id'])
    return list(data['shifts'])


def clinic_block(working_data, settings, clinics=CLINICS):
    data, pid = working_data
    data['workspace']['ends_on'] = '2026-10-25'
    data['availability'] = [{'id': uid('block-leave'), 'person_id': pid, 'kind': 'approved_leave',
                             'start': '2026-10-20T00:00:00+02:00', 'end': '2026-10-23T00:00:00+02:00'}]
    sessions = opportunities(data, *((day, '16:00') for day in CLINICS + FREE))
    regular = sessions[0]['assignment_type_id']
    clinic = {**copy.deepcopy(data['types'][regular]), 'id': uid('fixed-clinic'), 'name': 'Fixed clinic'}
    data['types'][clinic['id']] = clinic
    for day in clinics:
        fixed = duty(data, pid, day, end='16:00')
        fixed.update(assignment_type_id=clinic['id'], type_snapshot=copy.deepcopy(clinic), locked=True)
    cap = policy(data, {'kind': 'max_hours', 'window': 'day', 'hours': 8}, {'person_id': pid}, name='daily')
    rule = quota(data, pid, ends_on=data['workspace']['ends_on'], window_alignment='rolling',
                 assignment_type_ids=[regular], rounding='up', **settings)
    return data, pid, sessions, rule, cap


def solve(data):
    return generate(data, time_budget_seconds=10, workers=1, feasibility_only=True, deterministic=True)


def structural(result):
    return [d for d in result.get('diagnostics', []) if d['code'] == 'QUOTA_STRUCTURAL_SHORTFALL']


def assert_shortage(data, pid, rule, required, possible):
    frozen = copy.deepcopy(data)
    readiness = quota_shortfalls(data)
    result = solve(data)
    assert data == frozen
    assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE')
    [proof] = structural(result)
    assert (proof['rule_id'], proof['person_id'], proof['proven'], proof['proof_kind']) == (
        rule['id'], pid, True, 'necessary_condition')
    assert (proof['required'], proof['available_upper_bound']) == (required, possible)
    [row] = readiness
    assert (row['code'], row['rule_ids'], row['person_ids'], row['required'], row['possible']) == (
        'PERSON_MINIMUM_SHORTFALL', [rule['id']], [pid], required, possible)
    return proof


@pytest.mark.parametrize('settings', [
    pytest.param({'amount': 18}, id='default-minimum'),
    pytest.param({'amount': 18, 'proration_weekdays': [6, 0, 1, 2, 3]}, id='weekday-minimum'),
    pytest.param({'amount': 18, 'proration_bounds': 'minimum'}, id='explicit-minimum'),
    pytest.param(exact(18), id='default-basis-exact'),
    pytest.param(exact(18, proration_basis='rotation_weekdays'), id='rotation-basis-exact'),
])
def test_clinics_consume_hours_without_reducing_prorated_demand(working_data, settings):
    data, pid, sessions, rule, cap = clinic_block(working_data, settings)
    assert len(sessions) == 17
    assert [s['start'][:10] for s in sessions] == list(CLINICS + FREE)
    assert all(not s['locked'] and not s['participants'] and candidate_evidence(
        data, pid, s)['eligible_and_available'] for s in sessions)
    fixed = [s for s in data['shifts'] if s['locked']]
    assert [(s['start'][:10], s['end'], s['participants'][0]['person_id']) for s in fixed] == [
        (day, session['start'], pid) for day, session in zip(CLINICS, sessions)]
    checked, rows = report(data)
    bounds = by_comparison(rows, rule)
    minimum = bounds['minimum']
    assert (minimum['severity'], minimum['amount'], minimum['actual'], minimum['status']) == (
        'mandatory', 16, 0, 'below_minimum')
    days = minimum['proration']
    assert (days['configured_amount'], days['working_days'], days['full_working_days'], days['rounding']) == (
        18, 17, 20, 'up')
    if 'proration_bounds' in settings:
        assert (days['unrounded_amount'], days['eligible_dates']) == (15.3, list(CLINICS + FREE))
        assert days['excluded_dates'] == [{'date': day, 'reason': 'leave'} for day in LEAVE]
    if settings.get('workload_mode') == 'exact':
        assert (bounds['maximum']['amount'], bounds['maximum']['status']) == (16, 'met')

    # Independent witness for each exclusion. Adjacent sessions do not overlap.
    trial = copy.deepcopy(data)
    for shift in trial['shifts']:
        if not shift['locked']:
            shift['participants'] = [{'id': uid(shift['id']), 'shift_id': shift['id'], 'person_id': pid,
                                      'start': shift['start'], 'end': shift['end'], 'participation': 'staff',
                                      'team_lead': False, 'overtime': False, 'revision': 1}]
    zone = ZoneInfo(data['organisation']['timezone'])
    violations = [f for f in finding_observations(evaluate(trial)) if f.get('rule_id') == cap['id']]
    assert sorted((aware(f['start']).astimezone(zone).date().isoformat(), f['code'], f['person_id'],
                   f['detail']['actual'], f['detail']['maximum']) for f in violations) == [
        (day, 'MAX_HOURS', pid, 12, 8) for day in CLINICS]

    proof = assert_shortage(data, pid, rule, 16, 3)
    assert proof['required'] - proof['available_upper_bound'] == 13
    assert proof['blocked_dates'] == [{'date': day, 'code': 'MAX_HOURS', 'rule_id': cap['id']} for day in CLINICS]
    [finding] = [f for f in finding_observations(checked) if f['code'] == 'QUOTA_BELOW_MINIMUM']
    cause = finding['cause']
    assert (cause['sessions_found'], cause['required'], cause['possible'], cause['code']) == (17, 16, 3, 'capacity_short')


DAILY = {'max_hours': {'window': 'day'}}
OVERTIME_HOURS = {'block_quota': {'metric': 'scheduled_hours', 'overtime': 'only',
                                  'starts_on': '2026-09-27', 'ends_on': '2026-10-25'}}


def daily_line(data, pid, family, own, bound):
    """The daily limit of `clinic_block` as a saved Workload line, with the settings where each case puts them."""
    line = {'id': uid('daily-line'), 'who': {'conditions': [{'field': 'person_ids', 'values': [pid]}]},
            'numbers': {'max': {'value': 8}}, 'settings': copy.deepcopy(own)}
    if bound:
        line['source_bindings'] = {'max': {'policy_id': uid('daily-source'), 'revision': 1, 'number_key': 'max',
                                           'primitive_kind': bound, 'precedence_partition': 'original-policy'}}
    definition = PolicyDefinition.model_validate({'rule': {
        'kind': 'catalogue', 'catalogue_version': 2, 'id': 'workload_limit', 'settings': copy.deepcopy(family),
        'lines': [line]}}, context={'historical': True}).model_dump(mode='json')
    row = {'id': uid('daily-catalogue'), 'name': 'Constructed daily line', 'revision': 1, 'status': 'active', 'active': True,
           'department_id': data['workspace']['department_id'], 'starts_on': '2020-01-01', 'ends_on': None,
           'kind': 'catalogue', 'definition': definition}
    data['policies'].append(row)
    return row


@pytest.mark.parametrize('family,own,bound', [
    pytest.param(DAILY, {}, None, id='inherited'),
    pytest.param({}, DAILY, None, id='explicit'),
    pytest.param(OVERTIME_HOURS, DAILY, None, id='explicit-over-inherited'),
    pytest.param({**DAILY, **OVERTIME_HOURS}, {}, None, id='conflicting'),
    pytest.param({**DAILY, **OVERTIME_HOURS}, {}, 'max_hours', id='source-bound'),
    pytest.param(DAILY, OVERTIME_HOURS, 'max_hours', id='source-bound-over-explicit'),
])
def test_a_daily_limit_bounds_the_minimum_wherever_its_settings_are(working_data, family, own, bound):
    data, pid, _, rule, cap = clinic_block(working_data, {'amount': 18})
    data['policies'].remove(cap)
    daily_line(data, pid, family, own, bound)
    assert [limit['definition']['rule']['hours'] for limits in DutyCapacity(data).limits.values() for limit in limits] == [8]
    assert_shortage(data, pid, rule, 16, 3)


@pytest.mark.parametrize('family,own,bound', [
    pytest.param(OVERTIME_HOURS, {}, None, id='inherited'),
    pytest.param({}, OVERTIME_HOURS, None, id='explicit'),
    pytest.param(DAILY, OVERTIME_HOURS, None, id='explicit-over-inherited'),
    pytest.param({**DAILY, **OVERTIME_HOURS}, {}, 'block_quota', id='source-bound'),
])
def test_an_overtime_only_maximum_never_bounds_a_regular_minimum(working_data, family, own, bound):
    data, pid, _, _, cap = clinic_block(working_data, {'amount': 18})
    data['policies'].remove(cap)
    daily_line(data, pid, family, own, bound)
    assert not any(DutyCapacity(data).limits.values())
    assert quota_shortfalls(data) == []


def test_one_fixed_clinic_leaves_exactly_sixteen_assignable_duties(working_data):
    data, pid, sessions, rule, _ = clinic_block(working_data, exact(18), clinics=CLINICS[:1])
    assert quota_shortfalls(data) == []
    result = solve(data)
    assert not structural(result)
    assert result['status'] == 'candidate_feasible' and result['solver_status'] in {'FEASIBLE', 'OPTIMAL'}
    assert result['validation']['valid'] and not result['removals']
    assigned = [a['shift_id'] for a in result['additions'] if a['participant']['person_id'] == pid]
    assert sorted(assigned) == sorted(s['id'] for s in sessions[1:])
    bounds = by_comparison(result['validation']['quota_report']['rows'], rule)
    assert [(bounds[side]['actual'], bounds[side]['amount'], bounds[side]['status'])
            for side in ('minimum', 'maximum')] == [(16, 16, 'met'), (16, 16, 'met')]


def test_published_and_locked_credit_count_once_and_overtime_only_spends_hours(split_block):
    data, pid, published = split_block
    opportunities(data, ('2026-09-30', '08:00'), ('2026-10-01', '13:00'))
    duty(data, pid, '2026-09-27', workspace_id=published)
    duty(data, pid, '2026-09-29')['locked'] = True
    duty(data, pid, '2026-10-01', overtime=True)['locked'] = True
    policy(data, {'kind': 'max_hours', 'window': 'day', 'hours': 4, 'include_overtime': True},
           {'person_id': pid}, name='all-hours')
    rule = quota(data, pid, **exact(4))
    _, rows = report(data)
    minimum = by_comparison(rows, rule)['minimum']
    assert (minimum['amount'], minimum['actual'], minimum['proration']['commitments']) == (4, 2, 1)
    # The Wednesday session is the only remaining choice. Thursday's overtime earns no regular credit.
    proof = assert_shortage(data, pid, rule, 4, 3)
    assert proof['available_upper_bound'] - minimum['actual'] == 1


@pytest.mark.parametrize('second,limit,basis', [
    ('10:00', None, 'countable_session_days'),
    ('13:00', {'kind': 'max_duties', 'window': 'day', 'maximum': 1}, 'eligible_duty_days'),
    ('13:00', {'kind': 'max_hours', 'window': 'day', 'hours': 7}, 'department_days'),
    ('13:00', {'kind': 'min_rest', 'hours': 2}, 'department_days'),
])
def test_two_individually_available_choices_can_supply_only_one_duty(working_data, second, limit, basis):
    data, pid = working_data
    sessions = opportunities(data, ('2026-09-29', '08:00'), ('2026-09-29', second))
    if limit:
        policy(data, limit, {'person_id': pid}, name='pair-limit')
    rule = quota(data, pid, amount=2, proration_basis=basis)
    assert all(candidate_evidence(data, pid, s)['eligible_and_available'] for s in sessions)
    assert_shortage(data, pid, rule, 2, 1)


@pytest.mark.parametrize('case', ['overlap', 'maximum', 'retired', 'later', 'other_department', 'none'])
def test_advice_upgrade_is_limited_to_applicable_minima(working_data, monkeypatch, case):
    from packages.contracts.schemas import GenerationOptions
    from packages.domain import input_manifest, solver_resume

    data, pid = working_data
    opportunities(data, ('2026-09-29', '08:00'), ('2026-09-29', '10:00'))
    assert not data['recurring_series']
    if case != 'none':
        rule = quota(data, pid, amount=2, comparison='maximum' if case == 'maximum' else 'minimum')
        if case == 'retired':
            rule.update(status='retired', active=False)
        elif case == 'later':
            rule['definition']['rule'].update(starts_on='2026-10-04', ends_on='2026-10-11')
        elif case == 'other_department':
            rule['department_id'] = uid('another-department')
        elif case == 'overlap':
            assert_shortage(data, pid, rule, 2, 1)

    def currency():
        manifest = input_manifest.manifest(data, include_review=True)
        snapshot = {**data, 'input_manifest': manifest}
        keys = [solver_resume.resume_key(snapshot, GenerationOptions(), False, False, legacy=legacy)
                for legacy in (False, True)]
        return manifest['token'], keys, manifest['review_token'], input_manifest.feasibility_token(snapshot)

    frozen = copy.deepcopy(data)
    with monkeypatch.context() as old:
        old.setattr(input_manifest, 'QUOTA_ADVICE_VERSION', None)
        token, keys, review, feasibility = currency()
    now, current_keys, current_review, current_feasibility = currency()
    assert (now != token) == (case == 'overlap')
    assert [a != b for a, b in zip(keys, current_keys)] == [case == 'overlap'] * 2
    assert (review, feasibility) == (current_review, current_feasibility)
    assert data == frozen


@pytest.mark.parametrize('fault', ['null', 'list', 'date', 'catalogue'])
def test_bad_frozen_rule_refuses_before_any_checkpoint_read(working_data, monkeypatch, fault):
    from packages.contracts.schemas import GenerationOptions
    from packages.domain import solver_resume
    from .test_rule_lines import rule as catalogue
    from .test_solver_search_budget import store_checkpoints

    data, pid = working_data
    saved = []
    generate(data, 5, deterministic=True, checkpoint=store_checkpoints(saved))
    [state] = saved
    options = GenerationOptions.model_validate(data.get('generation_options', {}))
    legacy = solver_resume.resume_key(data, options, False, False, legacy=True)
    assert state['model'] and legacy != state['key']
    if fault == 'catalogue':
        row = catalogue('workload_limit', None, department_id=data['workspace']['department_id'])
        data['policies'].append(row)
    else:
        row = quota(data, pid)
        if fault == 'date':
            row['definition']['rule']['starts_on'] = None
        else:
            row['definition']['rule'] = None if fault == 'null' else []
    frozen = copy.deepcopy(data)
    for old in (False, True):
        assert solver_resume.resume_key(data, options, False, False, legacy=old) is None
    assert solver_resume.in_memory_preparation_key(data, options, True, False) is None
    assert solver_resume.restore({**state, 'key': None}, None) is None
    for stage in ('decompress_state', 'restore'):
        monkeypatch.setattr(solver_resume, stage, lambda *a, **kw: pytest.fail('Invalid rule reached checkpoint'))
    for checkpoint in (None, state, {**state, 'key': legacy}):
        result = generate(data, 5, resume_state=checkpoint)
        assert result['status'] == 'unsupported_rules'
        assert result['additions'] == result['removals'] == []
        assert any(i['rule_id'] == row['id'] and i['rule_revision'] == row['revision']
                   and i['code'] == 'INVALID_RULE_DEFINITION' and i['field'].startswith('definition.rule')
                   for i in result['issues'])
        assert generate(data, 5, resume_state=checkpoint, cancelled=lambda: True)['status'] == 'cancelled'
        assert data == frozen


@pytest.mark.parametrize('case', ['active', 'retired', 'other_department'])
def test_fact_only_minimum_versions_frozen_advice(working_data, monkeypatch, case):
    from packages.contracts.schemas import GenerationOptions, SchedulingFactInput
    from packages.domain import input_manifest, solver_resume
    from packages.domain.quotas import applicable_policies

    data, pid = working_data
    opportunities(data, ('2026-09-29', '08:00'), ('2026-09-29', '10:00'))
    data.pop('_catalogue_v2_materialized', None)
    fact = {'id': uid('personal-minimum'), 'revision': 1, 'kind': 'workload', 'person_id': pid,
            'department_id': uid('other') if case == 'other_department' else data['workspace']['department_id'],
            'status': 'retired' if case == 'retired' else 'active',
            'data': {'catalogue_id': 'workload_limit', 'line': {
                'id': uid('personal-line'), 'measure': 'duties',
                'period': {'kind': 'calendar_week', 'starts_on': '2026-09-27', 'ends_on': '2026-10-04'},
                'numbers': {'min': {'value': 2, 'level': 'mandatory'}}}}}
    fact['data'] = SchedulingFactInput.model_validate({
        **fact['data'], 'person_id': pid, 'kind': fact['kind'], 'reason': 'Synthetic personal workload'
    }).model_dump(mode='json', exclude={'reason', 'replaces_id', 'expected_revision'})
    data.update(policies=[], source_bindings=[], scheduling_facts=[fact])
    frozen = copy.deepcopy(data)
    if case == 'active':
        [resolved] = applicable_policies(data)
        assert resolved['_fact_source'] and resolved['definition']['rule']['comparison'] == 'minimum'
        [short] = quota_shortfalls(data)
        assert (short['required'], short['possible']) == (2, 1)
    else:
        assert not applicable_policies(data)

    options = GenerationOptions.model_validate(data.get('generation_options', {}))

    def currency():
        return (input_manifest.manifest(data)['token'],
                *(solver_resume.resume_key(data, options, False, False, legacy=legacy)
                  for legacy in (False, True)))

    with monkeypatch.context() as old:
        old.setattr(input_manifest, 'QUOTA_ADVICE_VERSION', None)
        before = currency()
    current = currency()
    assert all(before) and all(current)
    assert [a != b for a, b in zip(before, current)] == [case == 'active'] * 3
    assert data == frozen and currency() == current
    if case == 'active':
        from .test_solver_search_budget import store_checkpoints

        saved = []
        generate(data, 10, deterministic=True, checkpoint=store_checkpoints(saved))
        [checkpoint] = saved
        assert checkpoint['key'] == current[1]
        for key in before[1:] + current[1:]:
            replay = generate(data, 10, deterministic=True, resume_state={**copy.deepcopy(checkpoint), 'key': key})
            assert replay['preparation_reused'] == (key in current[1:])
            assert any(i['code'] == 'PERSON_MINIMUM_SHORTFALL' for i in replay['precheck_issues'])
            assert data == frozen


@pytest.mark.parametrize('pattern', ['unrelated', 'unresolved', 'resolved', 'later_date',
                                     'restriction', 'restriction_then_wednesday', 'other_person_restriction'])
def test_optional_series_times_cannot_hide_an_overlap_shortage(working_data, pattern):
    from datetime import date
    from types import SimpleNamespace
    from apps.api.errors import Problem
    from apps.api.services.planning import series_occurrences
    from packages.domain.recurrence import stored_series_definition

    data, pid = working_data
    first, last = '2027-11-07', '2027-11-14'
    data['workspace'].update(starts_on=first, ends_on=last)
    data['quota_context'].update(start='2027-11-01T00:00:00Z', end='2027-12-01T00:00:00Z')
    session, second = opportunities(data, ('2027-11-09', '08:00'), ('2027-11-09', '10:00'))
    assert aware(session['start']) < aware(second['start']) < aware(session['end']) < aware(second['end'])
    typ = session['assignment_type_id']
    minimum = policy(data, {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 2,
                            'assignment_type_ids': [typ], 'starts_on': first, 'ends_on': last}, {'person_id': pid})
    if pattern == 'unrelated':
        other = uid('unrelated-pattern')
        data['types'][other] = {**data['types'][typ], 'id': other}
        typ = other
    definition = {'anchor': '2026-11-02', 'timezone': 'America/New_York', 'service_ids': session['service_ids'],
                  'days': [{'weekday': 6, 'start_time': '01:30', 'end_time': '03:30'}]}
    restriction = pattern in {'restriction', 'restriction_then_wednesday', 'other_person_restriction'}
    if restriction:
        data['organisation']['timezone'] = definition['timezone']
        definition['days'][0].update(start_time='08:00', end_time='12:00')
        subject = next(p for p in data['people'] if p != pid) if pattern == 'other_person_restriction' else pid
        policy(data, {'kind': 'restriction', 'weekdays': [6], 'start_time': '01:30', 'end_time': '03:30'},
               {'person_id': subject}, name='sunday-fold')
        if pattern == 'restriction_then_wednesday':
            definition['days'].append({'weekday': 2, 'start_time': '08:00', 'end_time': '12:00'})
    if pattern == 'resolved':
        definition['time_overrides'] = {first: {'start': '2027-11-07T06:30:00Z'}}
    if pattern == 'later_date':
        definition['days'].append({'weekday': 0, 'start_time': '08:00', 'end_time': '12:00'})
    series = {'id': uid('fold'), 'name': 'Sunday pattern', 'revision': 1, 'active': True,
              'department_id': data['workspace']['department_id'], 'location_id': session['location_id'],
              'assignment_type_id': typ, 'definition': definition,
              'starts_on': '2026-11-02' if pattern == 'unrelated' else '2027-10-01',
              'ends_on': None if pattern == 'unrelated' else '2027-11-01'}
    data['recurring_series'] = [series]
    before = copy.deepcopy(data)
    assert all(candidate_evidence(copy.deepcopy(data), pid, s)['eligible_and_available'] for s in (session, second))
    expected = [series['id']] if pattern in {
        'resolved', 'later_date', 'restriction', 'restriction_then_wednesday', 'other_person_restriction'} else []
    [short] = quota_shortfalls(data)
    assert (short['rule_ids'], short['person_ids']) == ([minimum['id']], [pid])
    assert (short['required'], short['possible'], short['series_ids']) == (2, 1, expected)
    assert short['code'] == ('RECURRING_SESSIONS_ENDED' if expected else 'PERSON_MINIMUM_SHORTFALL')
    [finding] = [f for f in finding_observations(evaluate(data)) if f['code'] == 'QUOTA_BELOW_MINIMUM']
    assert (finding['cause']['sessions_found'], finding['cause']['required'], finding['cause']['possible']) == (2, 2, 1)
    [hint] = finding['fix_hints']
    assert hint['action'] == 'add_sessions' and [s['id'] for s in hint['matching_series']] == expected
    result = generate(data, 10, deterministic=True)
    assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE')
    assert any(issue['code'] == short['code'] for issue in result['precheck_issues'])
    [proof] = structural(result)
    assert (proof['rule_id'], proof['required'], proof['available_upper_bound']) == (minimum['id'], 2, 1)
    args = (data, SimpleNamespace(**series), stored_series_definition(definition),
            date.fromisoformat(first), date.fromisoformat(last))
    if restriction:
        rows = series_occurrences(*args)
        assert [r['occurrence_on'].isoformat() for r in rows] == (
            [first, '2027-11-10'] if pattern == 'restriction_then_wednesday' else [first])
        sunday = {**session, 'id': uid('sunday'), 'start': rows[0]['start'].isoformat(),
                  'end': rows[0]['end'].isoformat()}
        # The restriction begins at the first 01:30 and is over long before this session.
        assert candidate_evidence(copy.deepcopy(data), pid, sunday)['eligible_and_available']
    elif pattern == 'resolved':
        [row] = series_occurrences(*args)
        assert row['start'] == aware(definition['time_overrides'][first]['start'])
    else:
        with pytest.raises(Problem) as error:
            series_occurrences(*args)
        assert error.value.code == 'SERIES_TIME_UNRESOLVED'
    assert data == before
    assert getattr(data, 'read_quality', None) == getattr(before, 'read_quality', None)


@pytest.mark.parametrize('first,last,offset,clock', [
    ('2027-11-07', '2027-11-14', '-05:00', '01:30'),
    ('2027-03-14', '2027-03-21', '-04:00', '02:30'),
])
def test_a_rule_clock_at_a_change_leaves_the_shortage_as_it_is(working_data, first, last, offset, clock):
    from .test_audit_availability_dst import ZONE

    data, pid = working_data
    data['organisation']['timezone'] = ZONE
    data['workspace'].update(starts_on=first, ends_on=last)
    data['quota_context'].update(start=first + 'T00:00:00Z', end=last + 'T12:00:00Z')
    data['generation_options'] = {'mode': 'rebalance'}
    [session] = opportunities(data, (first, '08:00'))
    session.update(start=first + 'T08:00:00' + offset, end=first + 'T12:00:00' + offset)
    session['participants'] = [{'id': uid('movable'), 'shift_id': session['id'], 'person_id': pid,
        'start': session['start'], 'end': session['end'], 'fixed': False, 'participation': 'staff',
        'team_lead': False, 'overtime': False, 'revision': 1}]
    policy(data, {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 2,
                  'starts_on': first, 'ends_on': last}, {'person_id': pid})
    [short] = quota_shortfalls(data)
    assert (short['required'], short['possible'], short['series_ids']) == (2, 1, [])
    policy(data, {'kind': 'restriction', 'weekdays': [6], 'start_time': clock, 'end_time': '03:30'},
           {'person_id': pid}, name='real-sunday')
    before = copy.deepcopy(data)
    assert candidate_evidence(copy.deepcopy(data), pid, session)['eligible_and_available']
    assert quota_shortfalls(data) == [short]
    assert generate(data, 10, deterministic=True)['status'] == 'requirements_conflict'
    assert data == before and getattr(data, 'read_quality', None) == getattr(before, 'read_quality', None)


@pytest.mark.parametrize('metric,amount', [('duties', 2), ('scheduled_hours', 8)])
def test_malformed_booked_presence_cannot_prove_a_shortage(working_data, metric, amount):
    data, pid = working_data
    booked = duty(data, pid, '2026-09-29')
    booked['locked'] = True
    data['shifts'] = [booked]
    data['focus_ids'] = [booked['id']]
    policy(data, {'kind': 'block_quota', 'comparison': 'minimum', 'metric': metric, 'amount': amount,
                  'starts_on': data['workspace']['starts_on'], 'ends_on': data['workspace']['ends_on']},
           {'person_id': pid})
    [short] = quota_shortfalls(data)
    assert (short['required'], short['possible']) == (amount, amount / 2)
    booked['participants'][0]['segments'] = {'invalid': True}
    before = copy.deepcopy(data)
    assert quota_shortfalls(data) == []
    checked = evaluate(data)
    assert not checked['quota_report']['complete']
    assert any(f['code'] == 'QUOTA_PRESENCE_INVALID' for f in finding_observations(checked))
    assert data == before


def test_chained_overlaps_still_allow_both_outer_duties_at_the_daily_limit(working_data):
    data, pid = working_data
    first, _, last = opportunities(data, *(('2026-09-29', start) for start in ('08:00', '10:00', '12:00')))
    policy(data, {'kind': 'max_hours', 'window': 'day', 'hours': 8}, {'person_id': pid}, name='daily')
    quota(data, pid, **exact(2))
    assert quota_shortfalls(data) == []
    result = solve(data)
    assert not structural(result)
    assert result['status'] == 'candidate_feasible' and result['validation']['valid']
    assert {a['shift_id'] for a in result['additions'] if a['participant']['person_id'] == pid} == {
        first['id'], last['id']}


@pytest.mark.parametrize('kind', ['approved_leave', 'protected_time'])
def test_partial_unavailability_blocks_only_the_overlapping_opportunity(working_data, kind):
    data, pid = working_data
    sessions = opportunities(data, ('2026-09-29', '08:00'), ('2026-09-29', '13:00'))
    data['availability'] = [{'id': uid(kind), 'person_id': pid, 'kind': kind,
                             'start': '2026-09-29T09:00:00+02:00', 'end': '2026-09-29T10:00:00+02:00'}]
    rule = quota(data, pid, **exact(2))
    assert [candidate_evidence(data, pid, s)['eligible_and_available'] for s in sessions] == [False, True]
    _, rows = report(data)
    assert by_comparison(rows, rule)['minimum']['proration']['working_days'] == 5
    assert_shortage(data, pid, rule, 2, 1)


def test_an_ordinary_place_cannot_supply_a_lead_turn_without_the_skill(working_data):
    data, pid = working_data
    skill = next(iter(data['capabilities']))
    type_definition(data, lead={'minimum': 0, 'capability_ids': [skill]})
    [session] = opportunities(data, ('2026-09-29', '08:00'))
    data['grants'] = [g for g in data['grants'] if g['person_id'] != pid]
    assert candidate_evidence(data, pid, session)['eligible_and_available']
    rule = quota(data, pid, metric='lead_turns', **exact(1))
    assert_shortage(data, pid, rule, 1, 0)


def test_individual_surplus_does_not_prove_joint_feasibility(working_data):
    data, _ = working_data
    sessions = opportunities(data, ('2026-09-29', '08:00'), ('2026-09-30', '08:00'))
    for session in sessions:
        type_definition({**data, 'shifts': [session]}, requirements=[{'minimum': 0, 'maximum': 1}])
    people = list(data['people'])[:3]
    assert len(people) == 3
    for index, pid in enumerate(people):
        quota(data, pid, name=f'shared-seat-{index}', amount=1)
        assert all(candidate_evidence(data, pid, s)['eligible_and_available'] for s in sessions)
    # Each person has two options for one duty, but three people cannot share two places.
    assert quota_shortfalls(data) == []
    result = solve(data)
    assert not structural(result)
    assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE')


@pytest.mark.parametrize('missing,code', [
    ('calendar', 'QUOTA_PRORATION_UNRESOLVED'),
    ('context', 'QUOTA_CONTEXT_MISSING'),
])
def test_missing_demand_inputs_never_prove_a_shortage(working_data, missing, code):
    data, pid = working_data
    opportunities(data, ('2026-09-29', '08:00'))
    quota(data, pid, **exact(2))
    if missing == 'calendar':
        data['department']['operating_calendar_id'] = uid('absent-calendar')
    else:
        data['quota_context']['complete'] = False
    checked = evaluate(data)
    assert not checked['quota_report']['complete'] and not checked['quota_report']['rows']
    assert code in {f['code'] for f in checked['findings']}
    assert quota_shortfalls(data) == []
    result = solve(data)
    assert not structural(result)
    assert (result['status'], result['solver_status']) == ('invalid_inputs', 'UNKNOWN')
    assert code in {issue['code'] for issue in result['issues']}


def test_rotation_calendar_closes_thursdays_without_changing_session_capacity(working_data):
    from .test_workload_review_controls import _clinic, _rotation

    data, pid, _, rule, cap = clinic_block(working_data, exact(18, proration_basis='rotation_weekdays'))
    clinic = _clinic(data, 'shorter-week', (6, 0, 1, 2))
    _rotation(data, pid, clinic, '2026-09-27', '2026-10-25')
    _, rows = report(data)
    for row in by_comparison(rows, rule).values():
        days = row['proration']
        assert (days['working_days'], days['full_working_days'], row['amount']) == (14, 20, 13)
        assert {d['date'] for d in days['excluded_dates'] if d['reason'] == 'rotation_calendar_closed'} == {
            '2026-10-01', '2026-10-08', '2026-10-15'}
    proof = assert_shortage(data, pid, rule, 13, 3)
    assert proof['blocked_dates'] == [{'date': day, 'code': 'MAX_HOURS', 'rule_id': cap['id']} for day in CLINICS]


@pytest.mark.parametrize('scenario', ['no_role', 'missing_skill', 'lost_skill', 'fixed_ordinary', 'promotable', 'fixed_lead'])
def test_lead_credit_on_an_existing_seat_requires_real_promotion_or_a_booked_lead(working_data, scenario):
    from .test_finding_causes import finding

    data, pid = working_data
    data['generation_options'] = {'mode': 'rebalance'}
    if scenario != 'no_role':
        skills = [next(iter(data['capabilities']))] if scenario in ('missing_skill', 'lost_skill') else []
        type_definition(data, lead={'minimum': 0, 'capability_ids': skills})
    data['grants'] = [g for g in data['grants'] if g['person_id'] != pid]
    [session] = opportunities(data, ('2026-09-29', '08:00'))
    session['participants'] = [{'id': uid('ordinary-seat'), 'shift_id': session['id'], 'person_id': pid,
                                'start': session['start'], 'end': session['end'], 'participation': 'staff',
                                'overtime': False, 'fixed': scenario.startswith('fixed'),
                                'team_lead': scenario in ('fixed_lead', 'lost_skill'), 'revision': 1}]
    rule = quota(data, pid, metric='lead_turns', **exact(1))
    if scenario in ('promotable', 'fixed_lead'):
        assert not quota_shortfalls(data)
        result = solve(data)
        assert result['status'] == 'candidate_feasible' and result['validation']['valid']
        assert by_comparison(result['validation']['quota_report']['rows'], rule)['minimum']['actual'] == 1
    else:
        if scenario == 'lost_skill':
            _, saved = report(data)
            assert by_comparison(saved, rule)['minimum']['actual'] == 1
        else:
            assert finding(data)['cause']['possible'] == 0
        assert_shortage(data, pid, rule, 1, 0)
