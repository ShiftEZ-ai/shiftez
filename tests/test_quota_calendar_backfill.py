"""Expanded quotas retain their original counting windows throughout the dual-read period."""
from copy import deepcopy
from uuid import uuid4

import pytest

from apps.api.errors import Problem
from apps.api.services.accounting_calendars import quota_calendar_plan
from packages.contracts.schemas import PolicyDefinition
from packages.domain.quotas import applicable_policies
from .test_rule_catalogue_guard import catalogue, line


ORG = {'id': str(uuid4()), 'timezone': 'America/New_York', 'week_start': 6}
DEPT = str(uuid4())
WORK = {'department_id': DEPT, 'starts_on': '2028-02-26', 'ends_on': '2028-03-14'}
FIXED = {'window_alignment': 'fixed', 'window_days': 4, 'window_anchor_on': '2028-02-23'}


def direct(**changes):
    rule = {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 3,
            'starts_on': '2028-02-24', 'repeat': True, **FIXED, **changes}
    return {'id': str(uuid4()), 'kind': 'block_quota', 'department_id': DEPT, 'status': 'active',
            'active': True, 'revision': 3, 'starts_on': '2028-01-01', 'ends_on': None,
            'definition': PolicyDefinition.model_validate({'rule': rule}).model_dump(mode='json')}


def grouped(**changes):
    row = catalogue('other_counts_per_period', line(
        starts_on='2028-02-26', numbers={'max': {'value': 3}, 'min': {'value': 1}},
        settings={'block_quota': changes}),
        settings={'block_quota': {'metric': 'duties', 'repeat': True, 'starts_on': '2028-02-23', **FIXED}})
    row['department_id'] = DEPT
    row['definition'] = PolicyDefinition.model_validate(row['definition']).model_dump(mode='json')
    return row


def plan(policies, existing=()):
    return quota_calendar_plan(policies, ORG, DEPT, existing, {})


def stored(value, **changes):
    return {**value.model_dump(mode='json'), 'organisation_id': ORG['id'], 'id': str(uuid4()), **changes}


def evaluated(policies, rows=()):
    data = {'workspace': WORK, 'organisation': ORG, 'policies': policies,
            'accounting_calendars': {row['id']: row for row in rows}}
    return applicable_policies(data)


def without_links(copies):
    clean = deepcopy(copies)
    for row in clean:
        row.pop('_calendar_week_start', None)
        row['definition']['rule'].pop('accounting_calendar_id', None)
    return clean


def test_existing_anchors_share_one_row_by_phase_across_direct_and_catalogue():
    policies = [direct(), direct(window_anchor_on='2028-02-27', amount=5), grouped(),
                grouped(window_anchor_on=None)]
    before = deepcopy(policies)
    [value] = plan(policies)
    assert value.kind == 'fixed_cycle' and value.cycle_days == 4 and str(value.anchor_on) == '2028-02-23'
    assert value.department_id == DEPT and value.timezone == ORG['timezone']
    row = stored(value)
    assert plan(policies, [row]) == []
    linked = evaluated(policies, [row])
    assert {p['id'] for p in linked} == {p['id'] for p in policies}
    assert {p['definition']['rule']['accounting_calendar_id'] for p in linked} == {row['id']}
    assert without_links(linked) == evaluated(policies)
    assert policies == before


@pytest.mark.parametrize('changes', [
    {'repeat': False, 'ends_on': '2028-03-11', 'prorate_partial_windows': True},
    {'window_anchor_on': None, 'starts_on': '2028-02-28'},
    {'window_alignment': 'calendar_week', 'window_days': None, 'window_anchor_on': None},
    {'window_alignment': 'calendar_month', 'window_days': None, 'window_anchor_on': None},
])
def test_exact_periods_and_full_windows_across_leap_day_and_dst(changes):
    policies = [direct(**changes)]
    [value] = plan(policies)
    row = stored(value)
    old = evaluated(policies)
    linked = evaluated(policies, [row])
    assert old and without_links(linked) == old
    assert all(p['definition']['rule']['accounting_calendar_id'] == row['id'] for p in linked)
    if value.kind == 'weekly':
        assert value.week_start == 6
        assert linked[0]['_quota_full_window'] == ('2028-02-20', '2028-02-27')
    if value.kind == 'calendar_month':
        assert linked[0]['_quota_full_window'] == ('2028-02-01', '2028-03-01')


def test_cadence_scope_transitions_and_edits_cannot_redirect_inline_rules():
    policies = [direct()]
    [value] = plan(policies)
    old = evaluated(policies)
    for change in [{'organisation_id': str(uuid4())}, {'department_id': str(uuid4())},
                   {'department_id': None}, {'timezone': 'UTC'}, {'effective_from': '2028-02-01'},
                   {'effective_to': '2028-03-05'}, {'cycle_days': 8}, {'anchor_on': '2028-02-24'}]:
        other = stored(value, slug='unrelated', **change)
        assert plan(policies, [other]) == [value]
        assert evaluated(policies, [other]) == old
    changed = stored(value, cycle_days=8)
    assert evaluated(policies, [changed]) == old
    with pytest.raises(Problem, match='already uses'):
        plan(policies, [changed])
    assert len(plan([direct(), direct(window_days=8), grouped(window_anchor_on='2028-02-24')])) == 3


def test_rolling_inactive_and_already_named_rules_stay_out_of_the_backfill():
    [value] = plan([direct()])
    named = stored(value, effective_from='2028-01-01')
    rows = [direct(window_alignment='rolling', window_anchor_on=None), {**direct(), 'status': 'proposed'},
            {**direct(), 'status': 'retired'}, {**grouped(), 'active': False},
            direct(accounting_calendar_id=named['id'])]
    assert plan(rows, [named]) == []
    with pytest.raises(Problem, match='Calendar not found'):
        plan(rows, [{**named, 'department_id': str(uuid4())}])
    with pytest.raises(Problem, match='Rule not found'):
        plan([{**direct(), 'department_id': str(uuid4())}])


@pytest.mark.parametrize('make', [direct, grouped])
def test_invalid_legacy_cadence_refuses_the_whole_plan(make):
    row = make()
    rule = row['definition']['rule']
    settings = rule if rule['kind'] == 'block_quota' else rule['settings']['block_quota']
    settings['window_days'] = 0
    with pytest.raises(Problem) as caught:
        plan([direct(), row])
    assert caught.value.code == 'INVALID_RULE_DEFINITION'


def test_minimal_comparison_snapshot_and_changed_first_weekday_keep_inline_reading():
    weekly = direct(window_alignment='calendar_week', window_anchor_on=None, window_days=None)
    [value] = plan([weekly])
    row = stored(value)
    for org in [{'id': ORG['id'], 'week_start': 6}, {**ORG, 'week_start': 0}]:
        data = {'workspace': WORK, 'organisation': org, 'policies': [weekly]}
        before = applicable_policies(data)
        assert before and applicable_policies({**data, 'accounting_calendars': {row['id']: row}}) == before


@pytest.mark.parametrize(('comparison', 'anchors'), [
    ('minimum', {'2028-02-24', '2028-02-26'}),
    ('maximum', {'2028-02-24'}),  # the two maxima count work together over the same whole periods
])
def test_fixed_person_lines_follow_the_effective_counting_periods(comparison, anchors):
    policy = direct(window_anchor_on=None, comparison=comparison)
    policy['definition'] = PolicyDefinition.model_validate({
        **policy['definition'], 'per_person': [
            {'person_id': str(uuid4()), 'amount': 2, 'starts_on': '2028-02-26', 'ends_on': '2028-03-11'}],
    }).model_dump(mode='json')
    old = evaluated([policy])
    assert {row['_quota_full_window'][0] for row in old if row['_quota_full_window'][0] <= WORK['starts_on']} == anchors
    calendars = [stored(value) for value in plan([policy])]
    assert {c['anchor_on'] for c in calendars} == anchors
    copies = evaluated([policy], calendars)
    assert {p['definition']['rule']['accounting_calendar_id'] for p in copies} == {c['id'] for c in calendars}
    assert without_links(copies) == old
