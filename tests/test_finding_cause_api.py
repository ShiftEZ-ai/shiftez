"""Cause contracts reach operator APIs without changing checks, privacy or Undo."""
import copy
import json
from datetime import date, timedelta

import pytest
from sqlalchemy import func, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.issues import issue_key
from apps.api.services.leave_disclosure import staff_overlap_labels
from packages.contracts.schemas import FindingCause
from .test_series_reconciliation import template
from .test_timeline_layers import stored_publication


def minimum(h, people, *, severity='mandatory', scoped=False):
    scope = {'person_ids': people, 'service_id': h.seed['services'][0]}
    if scoped:
        scope.update(location_id=h.seed['locations'][0], weekdays=[6], start_time='08:00', end_time='12:00')
    return h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 1,
        'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'assignment_type_ids': [h.seed['type']]},
        scope, severity=severity)


def stored_state(h, workspace):
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, workspace['id'])
        return (row.revision, copy.deepcopy(row.validation),
                db.scalar(select(func.count()).select_from(m.AuditEvent)),
                db.scalar(select(func.count()).select_from(m.CommandReceipt)))


def clock_change_draft(h, first, field, clock, pattern):
    from .test_audit_availability_dst import ZONE

    sunday = date.fromisoformat(first)
    previous, tuesday, last = [(sunday + timedelta(days=n)).isoformat() for n in (-7, 2, 7)]
    who = h.seed['people'][0]
    typ = h.configure('assignment_types', {'name': 'Open session', 'starts_on': '2020-01-01',
                      'definition': {'requirements': []}})['record']['id']
    days = [{'weekday': 6, 'start_time': '00:30', 'end_time': '04:30'}]
    days[0][field + '_time'] = clock
    if pattern == 'later_date':
        days.append({'weekday': 2, 'start_time': '08:00', 'end_time': '12:00'})
    # The transition is outside the saved week or the first year of an ongoing series.
    definition = {'timezone': ZONE, 'anchor': previous, 'days': days, 'service_ids': [h.seed['services'][0]]}
    if pattern == 'resolved':
        template(h, starts_on=previous, ends_on=first, definition=definition)
        choice = '2027-11-07T06:30:00Z' if clock == '01:30' else '2027-03-14T07:30:00Z'
        definition = {**definition, 'time_overrides': {first: {field: choice}}}
    if pattern == 'ongoing':
        previous = '2026-11-02' if clock == '01:30' else '2026-03-09'
    series = template(h, starts_on=previous, ends_on=None if pattern == 'ongoing' else first,
                      assignment_type_id=h.seed['type'] if pattern == 'unrelated' else typ,
                      definition=definition)
    current = template(h, starts_on=first, ends_on=None, assignment_type_id=typ, days=(3,))
    rule = h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 2,
                     'assignment_type_ids': [typ], 'starts_on': first, 'ends_on': last}, {'person_id': who})
    draft = h.shift(h.workspace(start=first, end=last), typ=typ, people=[],
                    start=tuesday + 'T08:00:00+02:00', end=tuesday + 'T12:00:00+02:00')['workspace']
    return draft, series, current, rule


@pytest.mark.parametrize('first,clock,kind', [
    ('2027-11-07', '01:30', 'ambiguous'), ('2027-03-14', '02:30', 'nonexistent'),
])
@pytest.mark.parametrize('pattern,field', [
    ('unrelated', 'start'), ('unresolved', 'start'), ('unresolved', 'end'), ('later_date', 'end'),
    ('resolved', 'start'), ('ongoing', 'start'),
])
def test_one_saved_duty_forces_recurring_hint_lookup_across_clock_changes(h, first, clock, kind, pattern, field):
    from packages.domain.cp_sat import generate
    from packages.domain.finding_causes import quota_shortfalls
    from packages.domain.time import aware
    from packages.domain.validation import evaluate, finding_observations
    from .test_mandatory_quota_capacity import structural
    from .test_planning_context import post
    from .test_series_overlap_api import preview, save, value_of
    from .test_series_reconciliation import materialise

    draft, series, current, rule = clock_change_draft(h, first, field, clock, pattern)
    who = h.seed['people'][0]
    source = h.snapshot(draft)
    if pattern == 'resolved':
        # Exercise continuation across templates independently of database ID order.
        source['recurring_series'].sort(key=lambda row: row['assignment_type_id'] != h.seed['type'])
        assert source['recurring_series'][0]['assignment_type_id'] == h.seed['type']
    before, stored = copy.deepcopy(source), stored_state(h, draft)
    [session] = source['shifts']
    assert not session['participants'] and not session['locked']
    expected = [series['id']] if pattern in {'later_date', 'resolved'} else []
    code = 'RECURRING_SESSIONS_ENDED' if expected else 'PERSON_MINIMUM_SHORTFALL'
    [short] = post(h, draft, 'readiness')['shortfalls']
    assert (short['rule_ids'], short['person_ids'], short['required'], short['possible'],
            short['code'], short['series_ids']) == ([rule['id']], [who], 2, 1, code, expected)
    assert quota_shortfalls(source) == [short]
    [finding] = [f for f in finding_observations(evaluate(source))
                 if f['code'] == 'QUOTA_BELOW_MINIMUM' and f['rule_id'] == rule['id']]
    cause = finding['cause']
    assert (cause['sessions_found'], cause['required'], cause['possible']) == (1, 2, 1)
    [hint] = finding['fix_hints']
    # The ongoing Thursday pattern can be expanded independently of a personal extension.
    nominal = {(current['id'], 'expand')}
    if expected:
        nominal.add((series['id'], 'extend'))
    assert hint['action'] == 'add_sessions'
    assert {(row['id'], row['action']) for row in hint['matching_series']} == nominal
    result = generate(source, 10, deterministic=True)
    assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE')
    assert any(issue['code'] == code and {'rule_id': rule['id'], 'person_id': who} in issue['samples']
               for issue in result['precheck_issues'])
    [proof] = structural(result)
    assert (proof['rule_id'], proof['person_id'], proof['required'], proof['available_upper_bound']) == (
        rule['id'], who, 2, 1)
    assert source == before and getattr(source, 'read_quality', None) == getattr(before, 'read_quality', None)
    assert stored_state(h, draft) == stored

    if pattern == 'ongoing':
        refused = h.command('coordinator', 'series.expand', {'workspace_id': draft['id'], 'series_id': series['id']},
                            revision=draft['revision'], status=422)['error']
        assert refused['code'] == 'SERIES_TIME_UNRESOLVED'
        assert stored_state(h, draft) == stored
        return
    value = {**value_of(series), 'ends_on': draft['ends_on']}
    review = preview(h, value, series)
    if pattern == 'resolved':
        assert not review.get('unresolved_times')
        extended = save(h, value, series, review['conflict_token'])['record']
        saved = h.snapshot(materialise(h, extended, draft))
        [added] = [s for s in saved['shifts'] if s.get('series_id') == series['id']]
        assert added['occurrence_on'] == first
        assert aware(added[field]) == aware(value['definition']['time_overrides'][first][field])
        assert not quota_shortfalls(saved)
        return
    [issue] = review['unresolved_times']
    assert (issue['occurrence_on'], issue['field'], issue['time']['kind'], issue['time']['time']) == (
        first, field, kind, clock)
    refused = save(h, value, series, review['conflict_token'], status=422)['error']
    assert refused['code'] == 'SERIES_TIME_UNRESOLVED' and refused['details']['unresolved_times'] == [issue]


def test_later_hint_preserves_cancellation_and_non_clock_errors(h, monkeypatch):
    from packages.domain.cp_sat import generate
    from packages.domain.finding_causes import quota_shortfalls
    from packages.domain.quota_capacity import DutyCapacity
    from packages.domain.solver_control import Cancelled
    from .test_mandatory_quota_capacity import structural

    draft, ended, _, _ = clock_change_draft(h, '2027-03-14', 'start', '02:30', 'later_date')
    source = h.snapshot(draft)
    before = copy.deepcopy(source)
    visited = []

    def probe(capacity, policy, pid, shift, a, b):
        assert (shift['series_id'], shift['occurrence_on']) == (ended['id'], '2027-03-17')
        visited.append(shift['id'])
        capacity.check()
        raise ValueError('Invalid projected credit')

    def cancel():
        if visited:
            raise Cancelled()

    monkeypatch.setattr(DutyCapacity, 'extension_opportunity', probe)
    with pytest.raises(Cancelled):
        quota_shortfalls({**source, '_check_budget': cancel})
    assert len(visited) == 1
    visited.clear()
    result = generate(source, 10, deterministic=True, cancelled=lambda: bool(visited))
    assert len(visited) == 1
    assert (result['status'], result['solver_status']) == ('cancelled', 'UNKNOWN')
    assert not result['additions'] and not result['removals'] and not structural(result)
    with pytest.raises(ValueError, match='Invalid projected credit'):
        quota_shortfalls(source)
    assert source == before and getattr(source, 'read_quality', None) == getattr(before, 'read_quality', None)


def test_recurring_quota_hints_with_unrelated_draft_staffing_drift(h):
    from packages.domain.finding_causes import quota_shortfalls
    from packages.domain.validation import evaluate, finding_observations
    from .test_draft_catalogue_safety import staffing
    from .test_overtime_extra_cover import extra_type

    staffing(h, 1, 3)
    extra = extra_type(h)
    regular_series = template(h, days=(0,), starts_on='2026-09-01', ends_on='2026-10-01')
    extra_series = template(h, days=(0,), assignment_type_id=extra['id'])
    who = h.seed['people'][0]
    scope = {'person_id': who, 'weekdays': [0]}
    minimum = {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 1,
               'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
    regular = h.policy({**minimum, 'overtime': 'exclude'}, scope)
    either = h.policy({**minimum, 'overtime': 'include'}, scope)
    # Sunday's real session needs the live safety overlay. Both minima select Monday only.
    draft = h.shift(h.workspace(), people=[])['workspace']
    staffing(h, 2, 3)
    data = h.snapshot(draft)
    assert data['_draft_type_safety']
    before = copy.deepcopy(data)
    checked = evaluate(data)
    assert any(f['code'] == 'COVERAGE_GAP' and f['detail']['required'] == 2 for f in checked['findings'])
    findings = {f['rule_id']: f for f in finding_observations(checked) if f['code'] == 'QUOTA_BELOW_MINIMUM'}
    for rule, expected in ((regular, {(regular_series['id'], 'extend')}),
                           (either, {(regular_series['id'], 'extend'), (extra_series['id'], 'expand')})):
        finding = findings[rule['id']]
        assert finding['severity'] == 'error' and finding['person_id'] == who
        assert (finding['cause']['required'], finding['cause']['possible']) == (1, 0)
        [hint] = finding['fix_hints']
        assert hint['action'] == 'add_sessions'
        assert {(row['id'], row['action']) for row in hint['matching_series']} == expected
    rows = quota_shortfalls(data)
    assert {row['rule_ids'][0]: row['series_ids'] for row in rows} == {
        regular['id']: [regular_series['id']], either['id']: [regular_series['id']]}
    assert data == before


def test_ended_series_checks_overtime_permission_on_each_occurrence(h):
    from packages.domain.finding_causes import quota_shortfalls
    from packages.domain.validation import prepare_assignment_trials

    who = h.seed['people'][0]
    series = template(h, days=(6, 0), starts_on='2026-09-01', ends_on='2026-10-01')
    # The first occurrence is Sunday. Only the following Monday has overtime permission.
    h.policy({'kind': 'allocation_overtime'}, {'person_id': who, 'weekdays': [0]}, severity='advisory')
    h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 1,
              'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'overtime': 'only'}, {'person_id': who})
    source = prepare_assignment_trials(h.snapshot(h.workspace()))
    before = copy.deepcopy(source)
    [short] = quota_shortfalls(source)
    assert (short['code'], short['series_ids']) == ('RECURRING_SESSIONS_ENDED', [series['id']])
    assert source == before


def ended_lead_draft(h, role, offer, *, usual=None, fixed=False, **type_options):
    from .governance_support import retire_rule
    from .test_overtime_extra_cover import extra_type

    who = h.seed['people'][0]
    lead = None
    if role != 'no_role':
        skill = h.configure('capabilities', {'name': 'Synthetic lead skill', 'starts_on': '2020-01-01'})['record']
        lead = {'minimum': 0, 'capability_ids': [skill['id']]}
        if role == 'qualified':
            # A Sunday offer and a Monday qualification cannot be combined.
            h.command('credentialer', 'grant.create', {'person_id': who, 'capability_id': skill['id'],
                      'starts_on': '2026-10-05', 'evidence': 'Synthetic qualification'})
    typ = extra_type(h, extra_cover=False, lead=lead, **type_options)['id']
    series = template(h, starts_on='2026-09-01', ends_on='2026-10-01', assignment_type_id=typ, definition={
        'timezone': 'Etc/GMT-2', 'anchor': '2026-10-04', 'service_ids': [h.seed['services'][0]],
        'days': [{'weekday': day, 'start_time': '08:00', 'end_time': '12:00'} for day in (6, 0)],
        'default_person_ids': [usual] if usual else [], 'usual_assignees_fixed': fixed})
    quota = {'kind': 'block_quota', 'amount': 1, 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
    if offer:
        cap = h.policy({**quota, 'metric': 'lead_turns', 'comparison': 'maximum'})
        standing = h.policy({'kind': 'allocation_overtime', 'required_policy_ids': [cap['id']]},
                            {'person_id': who, 'weekdays': [6 if offer == 'sunday' else 0]}, severity='advisory')
    minimum = h.policy({**quota, 'comparison': 'minimum', 'metric': 'duties' if offer else 'lead_turns',
                        'overtime': 'only' if offer else 'exclude'}, {'person_id': who})
    draft = h.workspace()
    if offer == 'withdrawn':
        retire_rule(h, standing, 'End synthetic overtime permission')
    source = h.snapshot(draft)
    if offer:
        assert any(cap['id'] in row['pins'] for row in source['_overtime_authority'])
        assert any(p['id'] == standing['id'] and p['status'] == 'active' for p in source['policies'])
        live = any(standing['id'] in row['sources'] for row in source['_overtime_current_offers'])
        assert live == (offer != 'withdrawn')
    return draft, series, minimum, source


def assert_extension(source, series, minimum, who, can_extend):
    from packages.domain.finding_causes import quota_shortfalls
    from packages.domain.validation import evaluate, finding_observations

    before = copy.deepcopy(source)
    [short] = quota_shortfalls(source)
    assert source == before
    assert getattr(source, 'read_quality', None) == getattr(before, 'read_quality', None)
    assert (short['rule_ids'], short['person_ids'], short['required'], short['possible']) == (
        [minimum['id']], [who], 1, 0)
    assert (short['code'], short['series_ids']) == (
        ('RECURRING_SESSIONS_ENDED', [series['id']]) if can_extend else ('PERSON_MINIMUM_SHORTFALL', []))
    # The general add-sessions selector describes the pattern independently of personal permission.
    [finding] = [f for f in finding_observations(evaluate(source)) if f.get('rule_id') == minimum['id']
                 and f['code'] == 'QUOTA_BELOW_MINIMUM']
    [hint] = finding['fix_hints']
    assert hint['action'] == 'add_sessions' and [s['id'] for s in hint['matching_series']] == [series['id']]
    assert source == before


def extend_ended(h, draft, series):
    from .test_series_overlap_api import preview, save, value_of

    value = {**value_of(series), 'ends_on': draft['ends_on']}
    review = preview(h, value, series)
    return save(h, value, series, review['conflict_token'])['record']


def expand_ended(h, draft, series):
    from .test_series_reconciliation import materialise

    return h.snapshot(materialise(h, extend_ended(h, draft, series), draft))


@pytest.mark.parametrize('role,offer,can_extend', [
    ('qualified', 'monday', True),
    ('qualified', 'sunday', False),
    ('qualified', 'withdrawn', False),
    ('missing_skill', 'monday', False),
    ('no_role', 'monday', False),
    ('qualified', None, True),
    ('missing_skill', None, False),
    ('no_role', None, False),
])
def test_ended_series_lead_credit_matches_editable_occurrences(h, role, offer, can_extend):
    from packages.domain.finding_causes import quota_shortfalls
    from packages.domain.quota_capacity import DutyCapacity

    draft, series, minimum, source = ended_lead_draft(h, role, offer)
    assert_extension(source, series, minimum, h.seed['people'][0], can_extend)
    saved = expand_ended(h, draft, series)
    assert len(saved['shifts']) == 2 and all(not s['participants'] for s in saved['shifts'])
    assert DutyCapacity(saved).editable == {s['id'] for s in saved['shifts']}
    before = copy.deepcopy(saved)
    rows = quota_shortfalls(saved)
    assert [(r['code'], r['series_ids'], r['possible']) for r in rows] == (
        [] if can_extend else [('PERSON_MINIMUM_SHORTFALL', [], 0)])
    assert saved == before
    assert getattr(saved, 'read_quality', None) == getattr(before, 'read_quality', None)


@pytest.mark.parametrize('booking,mode,offer,can_extend', [
    ('fixed', 'rebalance', 'monday', False),
    ('outsider', 'rebalance', None, False),
    ('fixed', 'rebalance', None, True),
    ('protected', 'rebalance', None, False),
    ('movable', None, 'monday', False),
    ('movable', 'fill_gaps', 'monday', False),
    ('movable', 'rebalance', 'monday', True),
    ('absent', 'rebalance', None, False),
    ('trainee', 'rebalance', None, True),
])
def test_personal_extension_matches_initial_booking_and_generation(h, booking, mode, offer, can_extend):
    from packages.domain.cp_sat import generate
    from packages.domain.finding_causes import quota_shortfalls
    from .test_generation_population import scope
    from .test_mandatory_quota_capacity import structural
    from .test_source_parity_series import leave

    who, other = h.seed['people'][:2]
    usual = other if booking in {'outsider', 'trainee'} else who
    fixed = booking != 'movable'
    options = {'requirements': [{'minimum': 1, 'maximum': 2}]}
    if booking == 'trainee':
        h.command('coordinator', 'membership.create', {'person_id': who, 'category_id': h.seed['trainee_category'],
                                                       'starts_on': '2020-01-01'})
        options['supervision'] = {'trainee_category_ids': [h.seed['trainee_category']],
                                  'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 1}
    draft, series, minimum, source = ended_lead_draft(h, 'qualified', offer, usual=usual, fixed=fixed, **options)
    if booking == 'absent':
        leave(h, start='2026-10-05T09:00:00+02:00', end='2026-10-05T10:00:00+02:00')
        source = h.snapshot(draft)
    settings = {'generation_options': {'mode': mode} if mode else {}}
    if booking == 'protected':
        # Keep the person in the quota audience before the first session exists.
        settings.update(generation_scope=scope('person_ids', who), applied_planning_population=[who])
    assert_extension({**source, **settings}, series, minimum, who, can_extend)
    saved = {**expand_ended(h, draft, series), **settings}
    assert len(saved['shifts']) == 2
    monday = next(s for s in saved['shifts'] if s['occurrence_on'] == '2026-10-05')
    if booking == 'absent':
        assert not monday['participants'] and monday['template_skipped'][0]['code'] == 'UNAVAILABLE'
    else:
        [original] = monday['participants']
        assert (original['person_id'], original['fixed'], original['participation'],
                original['team_lead'], original['overtime']) == (usual, fixed, 'staff', False, False)

    before = copy.deepcopy(saved)
    rows = quota_shortfalls(saved)
    assert [(r['code'], r['series_ids'], r['possible']) for r in rows] == (
        [] if can_extend else [('PERSON_MINIMUM_SHORTFALL', [], 0)])
    result = generate(saved, 10, deterministic=True)
    assert saved == before
    if can_extend:
        assert result['status'] == 'candidate_feasible' and result['validation']['valid']
        [choice] = [a['participant'] for a in result['additions']
                    if a['shift_id'] == monday['id'] and a['participant']['person_id'] == who]
        assert choice['team_lead'] and choice['overtime'] is bool(offer)
        if booking == 'fixed':
            assert choice == {**original, 'team_lead': True}
        if booking == 'trainee':
            assert choice['participation'] == 'trainee'
    else:
        assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE')
        [proof] = structural(result)
        assert (proof['rule_id'], proof['available_upper_bound']) == (minimum['id'], 0)


@pytest.mark.parametrize('calendar_owner,closed,partial,offer', [
    ('service', '2026-10-05', False, 'monday'),
    ('service', '2026-10-05', False, None),
    ('location', '2026-10-05', False, 'monday'),
    ('resource', '2026-10-05', False, None),
    ('service', '2026-10-04', False, 'monday'),
    ('service', '2026-10-05', True, 'monday'),
])
def test_personal_extension_requires_a_materialised_qualifying_date(h, calendar_owner, closed, partial, offer):
    from packages.domain.finding_causes import quota_shortfalls
    from packages.domain.validation import evaluate
    from .test_date_set_calendars import date_set, opening
    from .test_resources_calendars import attach, pool, update

    calendar = opening(h, date_set(h, closed, closed), attach_service=calendar_owner == 'service')
    options = {}
    if calendar_owner == 'location':
        attach(h, calendar)
    if calendar_owner == 'resource':
        resource = pool(h, calendar_id=calendar['id'])
        options['resources'] = [{'resource_pool_id': resource['id'], 'units': 1}]
    if partial:
        definition = copy.deepcopy(calendar['definition'])
        definition['date_set_rules'][0]['windows'] = [{'start_time': '09:00', 'end_time': '11:00'}]
        update(h, 'operating_calendars', calendar, definition=definition)
    draft, series, minimum, source = ended_lead_draft(h, 'qualified', offer, **options)
    can_extend = partial or closed != '2026-10-05'
    assert_extension(source, series, minimum, h.seed['people'][0], can_extend)
    saved = expand_ended(h, draft, series)
    assert {s['occurrence_on'] for s in saved['shifts']} == {
        day for day in ('2026-10-04', '2026-10-05') if partial or day != closed}
    assert [(r['possible'], r['series_ids']) for r in quota_shortfalls(saved)] == ([] if can_extend else [(0, [])])
    assert any(f['code'] == 'CALENDAR_CLOSED' for f in evaluate(saved)['findings']) == partial


def test_missing_sessions_contract_groups_people_and_suggests_existing_templates_without_writes(h):
    people = h.seed['people'][:2]
    active = template(h, days=(6,))
    inactive = template(h, days=(6,), active=False)
    expired = template(h, days=(6,), starts_on='2026-09-01', ends_on='2026-10-01')
    unrelated = template(h, days=(0,))
    policy = minimum(h, people, scoped=True)
    workspace = h.lifecycle(h.workspace(), 'validate')['workspace']
    check = h.detail(workspace)['workspace']['validation']
    findings = [f for f in check['findings'] if f['rule_id'] == policy['id']]
    assert {f['person_id'] for f in findings} == set(people)
    for finding in findings:
        cause = finding['cause']
        assert cause['code'] == 'no_candidate_sessions'
        assert (cause['sessions_found'], cause['eligible_people'], cause['places_available'], cause['days_in_window']) == (0, 0, 0, 7)
        assert cause['required'] == 1 and cause['possible'] == 0
        [hint] = finding['fix_hints']
        assert hint['action'] == 'add_sessions'
        prefill = hint['prefill']
        assert (prefill['starts_on'], prefill['ends_on']) == ('2026-10-04', '2026-10-11')
        assert prefill['assignment_type_ids'] == [h.seed['type']]
        assert prefill['service_ids'] == [h.seed['services'][0]]
        assert prefill['location_id'] == h.seed['locations'][0]
        assert (prefill['weekdays'], prefill['start_time'], prefill['end_time']) == ([6], '08:00', '12:00')
        matches = {item['id']: item for item in hint['matching_series']}
        assert {identity: item['action'] for identity, item in matches.items()} == {
            active['id']: 'expand', inactive['id']: 'reactivate', expired['id']: 'extend'}
        assert unrelated['id'] not in matches
        assert matches[inactive['id']]['active'] is False
        assert matches[expired['id']]['ends_on'] == '2026-10-01'
        assert all(item['revision'] >= 1 for item in matches.values())

    before = stored_state(h, workspace)
    summary = h.get('coordinator', f"/api/workspaces/{workspace['id']}/summary")
    assert stored_state(h, workspace) == before
    assert summary['issues']['blocking'] == check['error_count'] == 2
    [group] = summary['cause_groups']
    assert (group['code'], group['severity'], group['count']) == ('no_candidate_sessions', 'error', 2)
    assert set(group['person_ids']) == set(people) and group['rule_ids'] == [policy['id']]
    assert set(group['finding_keys']) == {issue_key(f) for f in findings}
    projected = {f['key']: f for f in summary['findings']}
    for finding in findings:
        projected_finding = projected[issue_key(finding)]
        assert projected_finding['person_id'] == finding['person_id']
        assert projected_finding['cause'] == FindingCause.model_validate(finding['cause']).model_dump(mode='json')
        assert projected_finding['fix_hints'] == finding['fix_hints']
        assert projected_finding['accepted'] is False
    h.get('staff', f"/api/workspaces/{workspace['id']}/summary", status=403)


def test_missing_session_fix_uses_existing_audited_session_command_and_undo(h):
    people = h.seed['people'][:2]
    policy = minimum(h, people)
    workspace = h.lifecycle(h.workspace(), 'validate')['workspace']
    before = stored_state(h, workspace)
    [hint] = next(f for f in before[1]['findings'] if f['rule_id'] == policy['id'])['fix_hints']
    prefill = hint['prefill']
    created = h.shift(workspace, people=people, typ=prefill['assignment_type_ids'][0])
    workspace = created['workspace']
    checked = h.lifecycle(workspace, 'validate')['workspace']
    assert not [f for f in checked['validation']['findings'] if f['rule_id'] == policy['id']]
    assert not h.get('coordinator', f"/api/workspaces/{workspace['id']}/summary")['cause_groups']
    assert stored_state(h, workspace)[2] > before[2]
    audit_count = stored_state(h, checked)[2]
    undone = h.command('coordinator', 'workspace.undo', {'reason': 'Restore missing-session test case'},
                       checked['id'], checked['revision'])['workspace']
    assert h.detail(undone)['shifts'] == []
    restored = [f for f in undone['validation']['findings'] if f['rule_id'] == policy['id']]
    assert len(restored) == 2 and all(f['cause']['code'] == 'no_candidate_sessions' for f in restored)
    assert stored_state(h, undone)[2] > audit_count


def test_leave_fix_hints_do_not_disclose_private_reasons_or_other_people_to_staff(h):
    absent = h.seed['people'][1]
    private_reason = 'Synthetic confidential reason for leave'
    policy = minimum(h, [absent], severity='advisory')
    h.command('coordinator', 'availability.record', {'person_id': absent, 'kind': 'recorded_leave',
        'leave_type': 'Annual leave', 'start': '2026-10-04T00:00:00+02:00',
        # leave four of five working days so the rounded minimum remains one and the cause stays visible.
        'end': '2026-10-08T00:00:00+02:00', 'private_reason': private_reason})
    workspace = h.shift(h.workspace(), people=[h.seed['people'][0]])['workspace']
    check = h.detail(workspace)['workspace']['validation']
    finding = next(f for f in check['findings'] if f['rule_id'] == policy['id'])
    assert finding['cause']['code'] == 'person_unavailable'
    assert [hint['action'] for hint in finding['fix_hints']] == ['open_leave']
    assert finding['fix_hints'][0]['prefill']['person_id'] == absent
    summary = h.get('coordinator', f"/api/workspaces/{workspace['id']}/summary")
    assert private_reason not in json.dumps({'check': check, 'summary': summary})
    assert 'Annual leave' not in json.dumps(finding['fix_hints'])
    published = h.publish(workspace)
    operator = h.get('coordinator', f"/api/publications/{published['publication_id']}/coverage")['evaluation']
    assert any(f.get('cause', {}).get('code') == 'person_unavailable' for f in operator['findings'])
    personal = h.get('staff', f"/api/publications/{published['publication_id']}/coverage")['evaluation']
    assert personal['findings'] == [] and not personal.get('cause_groups')
    assert private_reason not in json.dumps(personal)
    assert absent not in json.dumps(personal)


def test_staff_timeline_hides_recurring_template_fix_hints_without_changing_operator_evidence(h):
    own = h.seed['people'][0]
    private_name = 'Synthetic private recurring template'
    series = template(h, days=(6,), name=private_name)
    policy = minimum(h, [own], severity='advisory', scoped=True)
    url = '/api/timeline?start=2026-10-01&end=2026-11-01&layers=conflict'
    assert all(not person['conflicts'] for person in h.get('coordinator', url)['people'])
    checked = h.lifecycle(h.workspace(), 'validate')['workspace']
    stored_publication(h, findings=checked['validation']['findings'])

    def own_finding(body):
        person = next(person for person in body['people'] if person['id'] == own)
        return next(finding for finding in person['conflicts'] if finding['rule_id'] == policy['id'])

    operator = own_finding(h.get('coordinator', url))
    matches = [item for hint in operator['fix_hints'] for item in hint.get('matching_series', [])]
    assert any(item['id'] == series['id'] and item['name'] == private_name for item in matches)
    staff = h.get('staff', url)
    finding = own_finding(staff)
    assert finding['cause'] == operator['cause']
    assert finding['fix_hints'] and all(not hint.get('matching_series') for hint in finding['fix_hints'])
    assert private_name not in json.dumps(staff) and series['id'] not in json.dumps(staff)
    assert own_finding(h.get('coordinator', url)) == operator


def test_staff_template_projection_recurses_without_mutating_source():
    source = {'derived_findings': [{'fix_hints': [{'matching_series': [{'name': 'Private template'}]}]}]}
    original = copy.deepcopy(source)
    assert staff_overlap_labels(source) == {'derived_findings': [{'fix_hints': [{'matching_series': []}]}]}
    assert source == original


def test_fix_list_pages_real_findings_and_keeps_filter_and_sort(h):
    """Two unmet minimums on a real rota: one cause a page, the same filter and sort on each, and keys that add up."""
    people = h.seed['people'][:2]
    first, second = minimum(h, people), minimum(h, people[:1], scoped=True)
    workspace = h.lifecycle(h.workspace(), 'validate')['workspace']
    before = stored_state(h, workspace)
    path = f"/api/workspaces/{workspace['id']}/fix-list"
    full = h.get('coordinator', path)
    causes = [c for c in full['causes'] if c['level'] == 'must']
    rows = [row for cause in causes for row in cause['evidence']]
    assert {row['rule_id'] for row in rows} >= {first['id'], second['id']}
    asked, seen, cursor = 'view=lean&limit=1&level=must&sort=new', [], None
    while True:
        page = h.get('coordinator', f'{path}?{asked}' + (f'&cursor={cursor}' if cursor else ''))
        at = page['pagination']
        assert (at['level'], at['sort'], at['limit'], at['shown']) == ('must', 'new', 1, 1)
        assert (at['total'], at['raw_finding_count']) == (len(causes), len(rows)) and page['summary']['must'] == len(causes)
        seen += page['causes']
        cursor = at['next_cursor']
        if not at['has_more']:
            break
    assert cursor is None and sorted(c['id'] for c in seen) == sorted(c['id'] for c in causes)
    keys = {key for cause in seen for key in cause['canonical_finding_keys']}
    assert keys == {row['finding_key'] for row in rows} and len(keys) == at['unique_finding_key_count']
    assert at['merged_finding_count'] == len(rows) - len(keys) and at['deduplicated'] is (len(rows) > min(len(causes), len(keys)))
    assert not any('evidence' in cause for cause in seen)
    detail = h.get('coordinator', f"{path}?view=detail&cause_id={seen[0]['id']}")['cause']
    assert detail['evidence'] and {row['finding_key'] for row in detail['evidence']} == set(seen[0]['canonical_finding_keys'])
    assert stored_state(h, workspace) == before  # reading pages writes nothing
    h.get('staff', path + '?view=lean&limit=1', status=403)
