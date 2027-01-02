"""Whole date-set occurrence commitments in the rule editor, checker and solver."""
from copy import deepcopy
from datetime import date
from itertools import combinations

import pytest
from pydantic import ValidationError

from packages.contracts.rule_catalogue import workload_fields
from packages.contracts.schemas import BlockQuota, CatalogueRule, WorkloadPeriod
from packages.domain.cp_sat import generate
from packages.domain.date_sets import occurrence_windows
from packages.domain.quotas import applicable_policies, quota_identity
from packages.domain.rule_map import reach
from packages.domain.time import local_midnight
from packages.domain.validation import evaluate
from .rota_strategies import DEPARTMENT, policy, uid
from .test_blank_dated import on, world

pytestmark = pytest.mark.unit
SET, ENTRY = uid('dates'), uid('entry')
IDENTITY = {'set_id': SET, 'entry_id': ENTRY}
PERIOD = {'kind': 'date_set_occurrence', 'date_set_id': SET}
RULE = {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'range', 'amount': 3, 'maximum_amount': 3,
        'starts_on': on(0), 'repeat': True, 'window_alignment': PERIOD['kind'], 'date_set_id': SET}


def span(first=4, last=10, **changes):
    return {'id': ENTRY, 'name': 'Seven dates', 'first_day': on(first), 'last_day': on(last), **changes}


def rota(days, *, placed=True, duty='day'):
    data = world(days, placed=placed, duty=duty)
    data['date_sets'] = {SET: {'id': SET, 'department_id': DEPARTMENT, 'active': True, 'name': 'Shared',
                               'entries': [span()]}}
    data['policies'] = [policy('Occurrence', RULE)]
    return data


def rows(data):
    return evaluate(data, quota_only=True)['quota_report']['rows']


def test_typed_workload_period_round_trip_and_exact_mandatory_bounds():
    raw = {'kind': 'catalogue', 'catalogue_version': 2, 'id': 'workload_limit', 'on': True,
           'lines': [{'id': uid('line'), 'measure': 'duties', 'period': {**PERIOD, 'repeat': True, 'starts_on': on(0), 'ends_on': None},
                      'numbers': {side: {'value': 3, 'level': 'mandatory'} for side in ('min', 'max')}}]}
    stored = CatalogueRule.model_validate(raw).model_dump(mode='json')
    line, = stored['lines']
    assert workload_fields(stored, line)['period'] == raw['lines'][0]['period']
    data = rota([4, 5, 10])
    data['policies'] = [policy('Catalogue', stored)]
    assert sorted((r['comparison'], r['actual'], r['status']) for r in rows(data)) == [
        ('maximum', 3, 'met'), ('minimum', 3, 'met')]


@pytest.mark.parametrize('fields', [{'date_set_id': None}, {'window_alignment': 'calendar_week'},
                                    {'window_days': 7}, {'proration_bounds': 'both'}, {'metric': 'scheduled_hours'},
                                    {'target_amount': 3}, {'window_anchor_on': on(0)}])
def test_ambiguous_counting_contracts_are_refused(fields):
    with pytest.raises(ValidationError):
        BlockQuota.model_validate({**RULE, **fields})


def test_other_periods_cannot_retain_a_date_set():
    with pytest.raises(ValidationError):
        WorkloadPeriod.model_validate({**PERIOD, 'kind': 'calendar_week'})


def test_exactly_three_of_seven_across_weeks_with_an_independent_cap():
    data = rota(range(4, 11), placed=False)
    before = deepcopy(data)
    result = generate(data, 5, feasibility_only=True)
    assert data == before
    assert result['status'] == 'candidate_feasible', result.get('issues')
    report = result['validation']['quota_report']
    assert report['complete'] and len(report['rows']) == 2
    for row in report['rows']:
        assert (row['actual'], row['amount'], row['starts_on'], row['ends_on']) == (3, 3, on(4), on(11))
        assert row['occurrence'] == IDENTITY
    data['policies'].append(policy('All work cap', {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum',
                                                   'amount': 2, 'starts_on': on(0), 'ends_on': on(14)}))
    capped = generate(data, 5, feasibility_only=True)
    assert capped['status'] == 'requirements_conflict' and capped['solver_status'] == 'INFEASIBLE', capped


def test_every_three_day_combination_meets_the_same_window_after_a_move():
    for first in (4, 6):
        data = rota(range(first, first + 7))
        data['date_sets'][SET]['entries'] = [span(first, first + 6)]
        for chosen in combinations(data['shifts'], 3):
            report = rows({**data, 'shifts': list(chosen), 'focus_ids': [s['id'] for s in chosen]})
            assert len(report) == 2 and all(r['actual'] == 3 and r['status'] == 'met' for r in report)


def test_duty_starts_decide_overnights_and_ordinary_quotas_keep_counting():
    data = rota([3, 4, 7, 10, 11], duty='night')
    data['policies'].append(policy('Ordinary', {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum',
                                               'amount': 4, 'starts_on': on(0), 'ends_on': on(14)}))
    report = rows(data)
    assert sorted((r['actual'], r['status']) for r in report) == [(3, 'met'), (3, 'met'), (5, 'above_maximum')]
    data['shifts'][2]['cancelled'] = True
    assert sorted((r['actual'], r['status']) for r in rows(data)) == [(2, 'below_minimum'), (2, 'met'), (4, 'met')]


def test_context_draft_is_counted_once_with_no_restart_at_the_boundary():
    data = rota([4, 5, 9])
    data['workspace']['starts_on'] = on(7)
    data['context_draft'] = {'id': uid('earlier'), 'content_revision': 2, 'starts_on': on(0), 'ends_on': on(7)}
    for shift in data['shifts'][:2]:
        shift['workspace_id'] = data['context_draft']['id']
    data['focus_ids'] = [data['shifts'][-1]['id']]
    report = rows(data)
    assert len(report) == 2
    for row in report:
        assert (row['actual'], row['amount'], row['status']) == (3, 3, 'met')
        assert row['proration']['tentative_commitments'] == 2
    data['quota_context']['start'] = on(7) + 'T00:00:00Z'
    assert not evaluate(data)['quota_report']['complete']


def test_moving_renaming_and_removing_one_off_entries():
    data = rota([4, 5, 6])
    original = rows(data)
    source = data['date_sets'][SET]
    source['entries'] = [span(7, 13, name='Moved')]
    moved = rows(data)
    assert list(map(quota_identity, moved)) == list(map(quota_identity, original))
    assert all(r['actual'] == 0 and r['starts_on'] == on(7) for r in moved)
    source['entries'] = []
    assert not applicable_policies(data)


def test_native_recurrence_year_survives_cross_year_overrides_and_one_off_moves():
    data = rota([])
    source = data['date_sets'][SET]
    for repeat, year, start in [('yearly_gregorian', 2026, '2026-01-01'), ('yearly_hijri', 1446, '1446-09-01')]:
        source['entries'] = [span(repeat=repeat, first_day=start, last_day=start,
                                  overrides=[{'year': year, 'first_day': on(4), 'last_day': on(10)}])]
        assert occurrence_windows(data, SET, date.fromisoformat(on(7)), date.fromisoformat(on(8))) == [
            (date.fromisoformat(on(4)), date.fromisoformat(on(11)), {**IDENTITY, 'year': year})]
    for year in (2026, 2027):
        source['entries'] = [span(first_day=f'{year}-01-01', last_day=f'{year}-01-01')]
        assert occurrence_windows(data, SET, date(year, 1, 1), date(year, 1, 2))[0][2] == IDENTITY


@pytest.mark.parametrize('change', [None, {'active': False}, {'department_id': uid('foreign')}, {'entries': None},
                                    {'entries': [span(id=None)]}, {'entries': [span(), span(12, 13)]},
                                    {'entries': [span(), span(9, 12, id=uid('other'))]},
                                    {'entries': [span(4, 370)]}, {'entries': [span(last_day='9999-12-31')]}])
def test_missing_overlapping_or_unbounded_windows_block_check_and_solver(change):
    data = rota([4, 5, 6])
    data['workspace']['ends_on'] = on(7)  # overlap may lie entirely in the next draft
    if change is None:
        data['date_sets'].clear()
    else:
        data['date_sets'][SET].update(change)
    assert_invalid_occurrence(data)


@pytest.mark.parametrize('field', ['department_id', 'active', 'id'])
def test_occurrence_evidence_requires_explicit_set_identity_ownership_and_activity(field):
    data = rota([4, 5, 6])
    del data['date_sets'][SET][field]
    assert_invalid_occurrence(data)


@pytest.mark.parametrize('change', [None, [], {'active': 'false'}, {'active': 1}, {'id': [SET]}, {'name': ['set']},
                                    {'entries': [None]}, {'entries': [span(id=1)]}, {'entries': [span(id=[ENTRY])]},
                                    {'entries': [{k: v for k, v in span().items() if k != 'id'}]},
                                    {'entries': [span(id=' ')]}, {'entries': [span(name=['entry'])]},
                                    {'entries': [span(name=' ')]}, {'entries': [span(last_day_of_month='false')]}])
def test_malformed_occurrence_evidence_is_unresolved_before_counting(change):
    data = rota([4, 5, 6])
    data['date_sets'][SET] = {**data['date_sets'][SET], **change} if isinstance(change, dict) else change
    assert_invalid_occurrence(data)


@pytest.mark.parametrize('catalogue', [None, []])
def test_invalid_date_set_catalogue_blocks_occurrence_quota(catalogue):
    assert_invalid_occurrence({**rota([4, 5, 6]), 'date_sets': catalogue})


def test_broken_unrelated_set_does_not_invalidate_a_valid_occurrence():
    data = rota([4, 5, 6])
    data['date_sets'][uid('unrelated')] = None
    report = evaluate(data)['quota_report']
    assert report['complete'] and [r['actual'] for r in report['rows']] == [3, 3]


def assert_invalid_occurrence(data):
    checked = evaluate(data)
    assert not checked['quota_report']['complete'] and not checked['quota_report']['rows']
    assert any(f['code'] == 'QUOTA_CONTEXT_MISSING' for f in checked['findings'])
    refused = generate(data, 5, feasibility_only=True)
    assert refused['status'] == 'invalid_inputs'
    assert {issue['code'] for issue in refused['issues']} == {'QUOTA_CONTEXT_MISSING'}


def test_reach_preview_and_live_mandatory_rules_follow_changed_entries():
    from apps.api.workspace_baselines import bind_todays_lists

    data = rota([4, 5, 6])
    actual = deepcopy(data['date_sets'])
    actual[SET]['entries'] = [span(6, 12)]
    bind_todays_lists(data, ({'date_sets': actual}, {'date_sets': {SET}}, ()))
    assert [(r['actual'], r['starts_on']) for r in rows(data)] == [(1, on(6)), (1, on(6))]
    fresh = rota([4, 5, 6])
    fresh['date_sets'] = actual
    before = deepcopy(fresh)
    preview = reach(fresh, fresh['policies'], *(local_midnight(date.fromisoformat(on(n)), 'UTC') for n in (0, 14)),
                    details=True)
    assert fresh == before
    lines = preview['details'][uid('Occurrence')]['lines']
    counts = [c for line in lines for person in line['people'] for c in person['counts']]
    assert len(counts) == 2
    for count in counts:
        assert count['occurrence'] == IDENTITY
        assert (count['starts_on'], count['ends_on'], count['amount'], count['actual']) == (on(6), on(13), 3, 1)


@pytest.mark.parametrize('first,second', [('advisory', 'advisory'), ('mandatory', 'advisory'), ('advisory', 'mandatory')])
def test_advisory_occurrences_never_exclude_duties_needed_for_a_mandatory_minimum(first, second):
    data = rota([4, 5, 6], placed=False)
    other = uid('second')
    data['date_sets'][other] = {**data['date_sets'][SET], 'id': other}
    minimum = {**RULE, 'comparison': 'minimum', 'amount': 1, 'maximum_amount': None}
    data['policies'] = [
        policy('Ordinary', {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum',
                            'amount': 3, 'starts_on': on(0), 'ends_on': on(14)}),
        policy('First', minimum, severity=first),
        policy('Second', {**minimum, 'date_set_id': other}, severity=second),
    ]
    assigned = evaluate({**data, 'shifts': rota([4, 5, 6])['shifts']})
    solved = generate(data, 5, feasibility_only=True)
    assert solved['status'] == 'candidate_feasible', solved.get('issues')
    assert len(solved['additions']) == 3
    for checked in (assigned, solved['validation']):
        report = checked['quota_report']
        assert report['complete'] and len(report['rows']) == 3
        assert all(r['actual'] == 3 and r['status'] == 'met' for r in report['rows'])
        assert not any(f['code'] == 'QUOTA_CONTEXT_MISSING' for f in checked['findings'])


def test_different_sets_cannot_both_claim_one_duty_but_disjoint_occurrences_can():
    data = rota([4, 5, 6])
    other = uid('second')
    data['date_sets'][other] = {**data['date_sets'][SET], 'id': other}
    data['policies'].append(policy('Second', {**RULE, 'date_set_id': other}))
    checked = evaluate(data)
    assert not checked['quota_report']['complete']
    assert any(f['detail'].get('reason') == 'ambiguous_occurrence_credit' for f in checked['findings'])
    result = generate(data, 5, feasibility_only=True)
    assert result['status'] == 'requirements_conflict'
    data['date_sets'][other]['entries'] = [span(11, 17)]
    data['shifts'] = rota([4, 5, 6, 11, 12, 13])['shifts']
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    report = evaluate(data)['quota_report']
    assert report['complete'] and len(report['rows']) == 4
    assert all(r['actual'] == 3 and r['status'] == 'met' for r in report['rows'])


def test_solve_only_the_balance_after_linked_draft_commitments():
    data = rota([4, 5, 8, 9, 10])
    data['workspace']['starts_on'] = on(7)
    data['context_draft'] = {'id': uid('earlier'), 'content_revision': 2, 'starts_on': on(0), 'ends_on': on(7)}
    for shift in data['shifts'][:2]:
        shift['workspace_id'] = data['context_draft']['id']
    for shift in data['shifts'][2:]:
        shift['participants'] = []
    data['focus_ids'] = [s['id'] for s in data['shifts'][2:]]
    result = generate(data, 5, feasibility_only=True)
    assert result['status'] == 'candidate_feasible', result.get('issues')
    assert len(result['additions']) == 1
    assert [r['actual'] for r in result['validation']['quota_report']['rows']] == [3, 3]


def test_open_occurrences_keep_their_reference_without_calendar_data_for_grouping():
    from packages.domain.conditions import active_rules
    from packages.domain.rule_groups import expanded_copies, plan

    first = policy('One', RULE)
    second = policy('Two', {**RULE, 'date_set_id': uid('another')})
    assert expanded_copies(active_rules([first])) != expanded_copies(active_rules([{**second, 'id': first['id']}]))
    assert not plan([first, second])


def test_exclusive_midnight_is_local_even_in_a_short_day():
    from packages.domain.quotas import period_bounds

    data = rota([])
    data['workspace'].update(starts_on='2028-03-12', ends_on='2028-03-13')
    data['date_sets'][SET]['entries'] = [span(first_day='2028-03-12', last_day='2028-03-12')]
    windows = applicable_policies(data)
    assert len(windows) == 2
    for window in windows:
        start, end = period_bounds(window, 'America/New_York')
        assert (start.isoformat(), end.isoformat()) == ('2028-03-12T05:00:00+00:00', '2028-03-13T04:00:00+00:00')


def test_workload_relief_and_occurrence_require_separate_rules():
    from .test_exact_workload_proration import catalogue, exact

    relief = {'relief_date_set_id': SET}
    with pytest.raises(ValidationError, match='separate rules'):
        BlockQuota.model_validate({**RULE, **exact(3), **relief})
    source = catalogue({'min': {'value': 3}, 'max': {'value': 3}}, **relief)
    source['lines'][0]['settings'] = {'block_quota': {'window_alignment': PERIOD['kind'], 'date_set_id': SET}}
    with pytest.raises(ValidationError, match='separate rules'):
        CatalogueRule.model_validate(source)
    source.update(id='workload_limit', catalogue_version=2)
    source['lines'][0].update(settings={}, measure='duties', period={**PERIOD, 'repeat': True, 'starts_on': on(0)})
    with pytest.raises(ValidationError, match='separate rules'):
        CatalogueRule.model_validate(source)


@pytest.mark.parametrize('first,away,ordinary', [(5, False, 6), (5, True, 5), (9, False, 6), (None, False, 8)])
def test_shared_dates_relieve_regular_work_without_counting_event_duties_twice(first, away, ordinary):
    from .rota_strategies import with_places
    from .test_exact_workload_proration import exact

    data = rota(range(16), placed=False)
    data['workspace']['ends_on'] = on(16)
    data['date_sets'][SET]['entries'] = [span(first, first + 3)] if first is not None else []
    if away:  # Two ordinary days and one already exempt event day.
        data['availability'] = [{'id': uid('away'), 'person_id': uid('p0'), 'kind': 'approved_leave',
                                 'start': on(3) + 'T00:00:00Z', 'end': on(6) + 'T00:00:00Z'}]
    block = {'kind': 'block_quota', 'metric': 'duties', 'starts_on': on(0), 'ends_on': on(16)}
    event = 3 if first is not None else 0
    total = ordinary + event
    data['policies'] = [
        policy('Ordinary', {**block, **exact(8), 'proration_weekdays': list(range(7)), 'relief_date_set_id': SET}),
        policy('Occurrence', {**RULE, 'assignment_type_ids': [uid('day')]}),
        policy('All', {**block, 'comparison': 'maximum', 'amount': total}),
    ]
    solved = generate(data, 5, feasibility_only=True)
    assert solved['status'] == 'candidate_feasible', solved.get('issues')
    assert len(solved['additions']) == total
    placed = with_places(data, [(r['shift_id'], r['participant']['person_id']) for r in solved['additions']])
    report = evaluate(placed)['quota_report']
    assert report['complete'] and report['rows'] == solved['validation']['quota_report']['rows']
    preview = reach(placed, data['policies'], *(local_midnight(date.fromisoformat(on(n)), 'UTC') for n in (0, 16)),
                    details=True)
    for key, amount in [(uid('Ordinary'), ordinary), (uid('Occurrence'), event), (uid('All'), total)]:
        sides = ['maximum'] if key == uid('All') else ['maximum', 'minimum'] if amount else []
        checked = [r for r in report['rows'] if r['policy_id'] == key]
        shown = [c for line in preview['details'][key]['lines'] for person in line['people'] for c in person['counts']]
        for counts in (checked, shown):
            assert sorted(c['comparison'] for c in counts) == sides
            for count in counts:
                assert (count['actual'], count['amount'], count['status']) == (amount, amount, 'met')
                if key == uid('Occurrence'):
                    assert (count['starts_on'], count['ends_on'], count['occurrence']) == (on(first), on(first + 4), IDENTITY)
                if key == uid('Ordinary'):
                    facts = count['proration']
                    assert (facts['working_days'], facts['full_working_days']) == (ordinary * 2, 16)
    data['policies'][-1]['definition']['rule']['amount'] -= 1
    assert generate(data, 5, feasibility_only=True)['solver_status'] == 'INFEASIBLE'
