"""A counting period reads dated person facts at its own start instant."""

from datetime import date

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.domain import cp_sat, generation
from packages.domain.quotas import adds_to_count, quota_contribution
from packages.domain.time import aware, union_hours
from packages.domain.validation import evaluate


def _rank_change(h, person):
    rank_b = h.configure('categories', {'name': 'Synthetic rank B', 'starts_on': '2020-01-01'})['record']
    with transaction(h.app.state.engine, write=True) as db:
        row = next(r for r in db.scalars(select(m.Membership))
                   if r.person_id == person and r.department_id == h.seed['department_id'])
        row.ends_on = date(2026, 10, 4)
    h.command('coordinator', 'membership.create', {
        'person_id': person, 'category_id': rank_b['id'], 'starts_on': '2026-10-04'})
    return {'category_ids': [rank_b['id']]}


def test_post_midnight_rank_hours_are_consistent_in_check_solvers_and_person_card(h):
    person = h.seed['people'][0]
    scope = _rank_change(h, person)
    typ = h.configure('assignment_types', {
        'name': 'Synthetic overnight quota duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': []}})['record']['id']
    workspace = h.workspace('Synthetic post-midnight quota', '2026-10-03', '2026-10-11')
    workspace = h.shift(workspace, start='2026-10-03T20:00:00+02:00', end='2026-10-04T08:00:00+02:00',
                        typ=typ, people=[person])['workspace']
    open_tuesday = h.shift(workspace, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00',
                           typ=typ, people=[])['workspace']
    weekly = h.policy({'kind': 'max_hours', 'hours': 10, 'window': 'week'}, scope)
    bounded = h.policy({
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'metric': 'scheduled_hours', 'comparison': 'range', 'amount': 0, 'maximum_amount': 10,
        'window_alignment': 'calendar_week'}, scope)
    fixed = h.policy({
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'metric': 'scheduled_hours', 'comparison': 'maximum', 'amount': 10,
        'window_alignment': 'fixed', 'window_days': 7}, scope)

    snapshot = h.snapshot(workspace)
    checked = evaluate(snapshot)
    quota_rows = checked['quota_report']['rows']
    bounded_rows = [row for row in quota_rows if row['policy_id'] == bounded['id']]
    fixed_row = next(row for row in quota_rows if row['policy_id'] == fixed['id'])
    assert {(row['comparison'], row['actual'], row['amount'], row['status']) for row in bounded_rows} == {
        ('minimum', 8.0, 0.0, 'met'), ('maximum', 8.0, 10.0, 'met')}
    assert (fixed_row['actual'], fixed_row['status']) == (8.0, 'met')
    assert not any(f['rule_id'] == weekly['id'] for f in checked['findings'])

    greedy = generation.generate(snapshot, 10, deterministic=True)
    cp = cp_sat.generate(snapshot, 10)
    for result in (greedy, cp):
        rows = result['validation']['quota_report']['rows']
        assert {row['actual'] for row in rows if row['policy_id'] in {bounded['id'], fixed['id']}} == {8.0}
        assert all(a['participant']['person_id'] != person or a['shift_id'] != open_tuesday['id']
                   for a in result.get('additions') or ())

    card = h.get('coordinator', f'/api/people/{person}/workload?on=2026-10-06&workspace_id={workspace["id"]}')
    rota = next(period for period in card['periods'] if period['key'] == 'this_rota')
    card_rows = [row for row in rota['quotas'] if row['policy_id'] in {bounded['id'], fixed['id']}]
    assert {row['actual'] for row in card_rows} == {8.0}


@pytest.mark.parametrize('rule', [
    {'metric': 'scheduled_hours', 'comparison': 'range', 'amount': 0, 'maximum_amount': 10,
     'window_alignment': 'calendar_week', 'kind': 'block_quota'},
    {'metric': 'scheduled_hours', 'comparison': 'maximum', 'amount': 10,
     'window_alignment': 'fixed', 'window_days': 7, 'kind': 'block_quota'},
], ids=['range-0-to-10', 'fixed-at-most-10'])
def test_schedulers_refuse_open_post_midnight_cap_breach(h, rule):
    person = h.seed['people'][0]
    scope = _rank_change(h, person)
    typ = h.configure('assignment_types', {
        'name': 'Synthetic open overnight quota duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': []}})['record']['id']
    workspace = h.workspace('Synthetic open post-midnight quota', '2026-10-03', '2026-10-11')
    workspace = h.shift(workspace, start='2026-10-03T20:00:00+02:00', end='2026-10-04T08:00:00+02:00',
                        typ=typ, people=[person])['workspace']
    open_tuesday = h.shift(workspace, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00',
                           typ=typ, people=[])['workspace']
    h.policy({**rule, 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}, scope)
    snapshot = h.snapshot(open_tuesday)

    for engine in (cp_sat.generate, generation.generate):
        result = engine(snapshot, 10, deterministic=True)
        assert result['status'] in {'candidate_feasible', 'candidate_with_gaps'}, (engine.__module__, result)
        additions = [a for a in result.get('additions') or () if a['shift_id'] == open_tuesday['shifts'][-1]['id']]
        assert all(a['participant']['person_id'] != person for a in additions), (engine.__module__, result)


def _dated_dimension_case(kind, *, change=True, target='new', crossing=True, comparison='maximum', new_ends=None):
    person, department, duty_type = 'p', 'd', 't'
    period_start = aware('2026-10-04T00:00:00+02:00')
    period_end = aware('2026-10-11T00:00:00+02:00')
    duty_start = aware('2026-10-03T20:00:00+02:00') if crossing else aware('2026-10-06T08:00:00+02:00')
    duty_end = aware('2026-10-04T08:00:00+02:00') if crossing else aware('2026-10-06T12:00:00+02:00')
    old, new = f'{kind}-old', f'{kind}-new'
    data = {
        'organisation': {'timezone': 'Etc/GMT-2', 'week_start': 6},
        'workspace': {'id': 'w', 'department_id': department, 'starts_on': '2026-10-03', 'ends_on': '2026-10-11'},
        'people': {person: {'id': person, 'active': True, 'tags': []}},
        'types': {duty_type: {'id': duty_type, 'department_id': department}},
        'locations': {}, 'shifts': [], 'memberships': [], 'grants': [], 'programme_memberships': [],
        'rotations': [], 'categories': {}, 'capabilities': {}, 'programmes': {}, 'cohorts': {}, 'rotation_types': {},
    }
    scope = {}
    if kind == 'rank':
        data['categories'] = {old: {'id': old, 'active': True}, new: {'id': new, 'active': True}}
        data['memberships'] = ([
            {'person_id': person, 'department_id': department, 'category_id': old, 'starts_on': '2020-01-01', 'ends_on': '2026-10-04'},
            {'person_id': person, 'department_id': department, 'category_id': new, 'starts_on': '2026-10-04',
             **({'ends_on': new_ends} if new_ends else {})}]
            if change else [{'person_id': person, 'department_id': department, 'category_id': new if target == 'new' else old,
                             'starts_on': '2020-01-01'}])
        scope = {'category_ids': [new if target == 'new' else old]}
    elif kind == 'skill':
        data['capabilities'] = {old: {'id': old, 'active': True}, new: {'id': new, 'active': True}}
        data['grants'] = [
            {'person_id': person, 'department_id': department, 'capability_id': old, 'service_id': None,
             'starts_on': '2020-01-01', 'ends_on': '2026-10-04', 'revoked': False},
            {'person_id': person, 'department_id': department, 'capability_id': new, 'service_id': None,
             'starts_on': '2026-10-04', 'ends_on': None, 'revoked': False}]
        scope = {'capability_ids': [new]}
    elif kind == 'programme':
        data['programmes'] = {old: {'id': old, 'active': True}, new: {'id': new, 'active': True}}
        data['programme_memberships'] = [
            {'person_id': person, 'programme_id': old, 'starts_on': '2020-01-01', 'ends_on': '2026-10-04'},
            {'person_id': person, 'programme_id': new, 'starts_on': '2026-10-04', 'ends_on': None}]
        scope = {'programme_id': new}
    else:
        data['rotation_types'] = {new: {'id': new, 'active': True}}
        data['programmes'] = {'programme': {'id': 'programme', 'active': True}}
        data['cohorts'] = {
            'cohort-old': {'id': 'cohort-old', 'active': True, 'programme_id': 'programme'},
            new: {'id': new, 'active': True, 'programme_id': 'programme'}}
        data['rotations'] = [
            {'person_id': person, 'rotation_type_id': new, 'cohort_id': 'cohort-old',
             'starts_on': '2020-01-01', 'ends_on': '2026-10-04'},
            {'person_id': person, 'rotation_type_id': new, 'cohort_id': new,
             'starts_on': '2026-10-04', 'ends_on': None}]
        scope = {'conditions': {'match': 'all', 'conditions': [
            {'field': 'cohort_ids', 'op': 'any', 'values': [new]}]}}
    policy = {'id': 'q', 'department_id': department, 'status': 'active', 'active': True,
              'definition': {'scope': scope, 'severity': 'mandatory', 'rule': {
                  'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
                  'metric': 'scheduled_hours', 'comparison': comparison, 'amount': 10,
                  'assignment_type_ids': [], 'participation': [], 'overtime': 'include'}}}
    shift = {'id': 's', 'workspace_id': 'w', 'assignment_type_id': duty_type, 'service_ids': [], 'location_id': None,
             'start': duty_start.isoformat(), 'end': duty_end.isoformat(), 'type_snapshot': {'definition': {}}}
    participant = {'id': 'a', 'person_id': person, 'start': duty_start.isoformat(), 'end': duty_end.isoformat(),
                   'participation': 'staff', 'overtime': False}
    contribution = quota_contribution(data, policy, person, shift, participant, [], period_start, period_end)
    return union_hours(contribution['intervals']) if contribution else 0


@pytest.mark.parametrize('kind', ['rank', 'skill', 'programme', 'cohort'])
def test_all_dated_person_dimensions_use_the_counting_period_start(kind):
    assert _dated_dimension_case(kind) == 8.0


def test_healthy_controls_keep_the_existing_duty_start_result():
    assert _dated_dimension_case('rank', change=False) == 8.0  # rank B all along
    assert _dated_dimension_case('rank', change=False, target='old') == 8.0  # rank A all along
    assert _dated_dimension_case('rank', crossing=False) == 4.0


def test_post_midnight_clock_scope_uses_whole_duty_start_and_rank_uses_counted_hours():
    saturday = {'weekdays': [5], 'start_time': '20:00', 'end_time': '08:00'}
    sunday = {'weekdays': [6], 'start_time': '20:00', 'end_time': '08:00'}
    for scope, expected in ((saturday, 8.0), (sunday, 0.0)):
        data = {
            'organisation': {'timezone': 'Etc/GMT-2', 'week_start': 6},
            'workspace': {'id': 'w', 'department_id': 'd', 'starts_on': '2026-10-03', 'ends_on': '2026-10-11'},
            'people': {'p': {'id': 'p', 'active': True, 'tags': []}},
            'types': {'t': {'id': 't', 'department_id': 'd'}}, 'locations': {}, 'shifts': [],
            'memberships': [
                {'person_id': 'p', 'department_id': 'd', 'category_id': 'old', 'starts_on': '2020-01-01', 'ends_on': '2026-10-04'},
                {'person_id': 'p', 'department_id': 'd', 'category_id': 'new', 'starts_on': '2026-10-04'}],
            'categories': {'old': {'id': 'old', 'active': True}, 'new': {'id': 'new', 'active': True}},
            'grants': [], 'programme_memberships': [], 'rotations': [], 'capabilities': {}, 'programmes': {},
            'cohorts': {}, 'rotation_types': {},
        }
        shift = {'id': 's', 'workspace_id': 'w', 'assignment_type_id': 't', 'service_ids': [], 'location_id': None,
                 'start': '2026-10-03T20:00:00+02:00', 'end': '2026-10-04T08:00:00+02:00',
                 'type_snapshot': {'definition': {}}}
        participant = {'id': 'a', 'person_id': 'p', 'start': shift['start'], 'end': shift['end'],
                       'participation': 'staff', 'overtime': False}
        policy = {'id': 'q', 'department_id': 'd', 'status': 'active', 'active': True,
                  'definition': {'scope': {**scope, 'category_ids': ['new']}, 'severity': 'mandatory', 'rule': {
                      'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
                      'metric': 'scheduled_hours', 'comparison': 'maximum', 'amount': 10,
                      'assignment_type_ids': [], 'participation': [], 'overtime': 'include'}}}
        credit = quota_contribution(data, policy, 'p', shift, participant, [],
                                    aware('2026-10-04T00:00:00+02:00'), aware('2026-10-11T00:00:00+02:00'))
        assert (union_hours(credit['intervals']) if credit else 0) == expected


def test_non_hours_metrics_do_not_split_a_duty_at_midnight():
    data = {
        'organisation': {'timezone': 'Etc/GMT-2', 'week_start': 6},
        'workspace': {'id': 'w', 'department_id': 'd', 'starts_on': '2026-10-03', 'ends_on': '2026-10-11'},
        'people': {'p': {'id': 'p', 'active': True, 'tags': []}}, 'types': {'t': {'id': 't', 'department_id': 'd'}},
        'locations': {}, 'shifts': [], 'memberships': [], 'grants': [], 'programme_memberships': [],
        'rotations': [], 'categories': {}, 'capabilities': {}, 'programmes': {}, 'cohorts': {}, 'rotation_types': {},
    }
    shift = {'id': 's', 'workspace_id': 'w', 'assignment_type_id': 't', 'service_ids': [], 'location_id': None,
             'start': '2026-10-03T20:00:00+02:00', 'end': '2026-10-04T08:00:00+02:00',
             'type_snapshot': {'definition': {}}}
    participant = {'id': 'a', 'person_id': 'p', 'start': shift['start'], 'end': shift['end'],
                   'participation': 'staff', 'overtime': False}
    policy = {'id': 'q', 'department_id': 'd', 'status': 'active', 'active': True,
              'definition': {'scope': {}, 'severity': 'mandatory', 'rule': {
                  'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
                  'metric': 'duties', 'comparison': 'maximum', 'amount': 10,
                  'assignment_type_ids': [], 'participation': [], 'overtime': 'include'}}}
    credit = quota_contribution(data, policy, 'p', shift, participant, [],
                                aware('2026-10-04T00:00:00+02:00'), aware('2026-10-11T00:00:00+02:00'))
    assert credit is not None and not credit['duty'] and not adds_to_count('duties', credit)


def test_minimum_requires_rank_to_hold_through_the_counted_post_midnight_hours():
    assert _dated_dimension_case('rank', comparison='minimum', new_ends='2026-10-04') == 0.0
