"""Explicit eligible-duty bounds use one planned reference across a split quota window."""
import pytest

from packages.domain.cp_sat import generate
from packages.domain.validation import evaluate
from tests.rota_strategies import policy, uid
from tests.test_blank_dated import on, world
from tests.test_exact_workload_proration import exact

pytestmark = pytest.mark.unit


def split_week(days, *, issued=False):
    data = world(range(days))
    data['workspace'].update(starts_on=on(1), ends_on=on(7))
    first = uid('first-fragment')
    data['shifts'][0]['workspace_id'] = first
    data['focus_ids'] = data['focus_ids'][1:]
    data['quota_context']['planned_publication_intervals'] = [(on(0), on(1))]
    if issued:
        data['quota_context']['publications'] = [
            {'publication_id': uid('issued'), 'sequence': 1, 'workspace_id': first}]
    else:
        data['context_draft'] = {'id': first, 'content_revision': 1, 'starts_on': on(0), 'ends_on': on(1)}
    data['policies'] = [policy('linked quota', {
        'kind': 'block_quota', 'starts_on': on(0), 'ends_on': on(7), 'metric': 'duties',
        'proration_basis': 'eligible_duty_days', **exact(days)})]
    return data


def checked_bounds(data):
    report = evaluate(data)['quota_report']
    assert report['complete']
    assert {r['comparison'] for r in report['rows']} == {'minimum', 'maximum'}
    return report['rows']


def assert_strict_solution(data, rows):
    result = generate(data, 5, deterministic=True, feasibility_only=True)
    assert result['status'] == 'candidate_feasible', result.get('solver_status')
    assert result['solver_status'] in {'OPTIMAL', 'FEASIBLE'}
    assert result['validation']['valid']
    assert result['validation']['quota_report']['rows'] == rows


@pytest.mark.parametrize('days,issued', [(4, False), (2, True)], ids=['linked', 'issued'])
def test_nominal_days_include_the_planned_neighbour_once(days, issued):
    data = split_week(days, issued=issued)
    rows = checked_bounds(data)
    for row in rows:
        detail = row['proration']
        assert (detail['working_days'], detail['full_working_days']) == (days, days)
        assert detail['eligible_dates'] == [on(day) for day in range(days)]
        assert (row['actual'], row['amount'], row['status'], detail['commitments']) == (days, days, 'met', 1)
    assert_strict_solution(data, rows)


def test_linked_leave_reduces_both_bounds_once_in_checker_and_strict_solver():
    data = split_week(4)
    data['shifts'][-1]['participants'] = []
    data['availability'] = [{'id': uid('leave'), 'person_id': uid('p0'), 'kind': 'approved_leave',
                             'start': on(3) + 'T00:00:00+00:00', 'end': on(4) + 'T00:00:00+00:00'}]
    rows = checked_bounds(data)
    for row in rows:
        detail = row['proration']
        assert (detail['working_days'], detail['full_working_days']) == (3, 4)
        assert (row['actual'], row['amount'], row['status']) == (3, 3, 'met')
    assert_strict_solution(data, rows)


def three_drafts(*, gap, leave=None, target=4):
    days = [0, 1, 2, 3, 5, 6] if gap else [0, 1, 3, 5, 6]
    data = world(days)
    shifts = dict(zip(days, data['shifts'], strict=True))
    first, middle = uid('first'), uid('middle')
    first_end = on(2 if gap else 3)
    data['workspace'].update(starts_on=on(5), ends_on=on(7), context_draft_id=middle)
    data['context_draft'] = {
        'id': middle, 'content_revision': 1, 'starts_on': on(3), 'ends_on': on(5),
        'coverage_version': 2, 'quota_since': on(0) + 'T00:00:00+00:00',
        'history': [{'id': first, 'content_revision': 1, 'starts_on': on(0), 'ends_on': first_end}]}
    data['quota_context']['planned_publication_intervals'] = [(on(3), on(5)), (on(0), first_end)]
    data['focus_ids'] = [shifts[d]['id'] for d in (5, 6)]
    shifts[0]['workspace_id'] = first
    shifts[1]['workspace_id'] = uid('unrelated')
    shifts[3]['workspace_id'] = middle
    if gap:
        shifts[2].update(workspace_id=first, participants=[])
    if leave is not None:
        shifts[leave]['participants'] = []
        data['availability'] = [{'id': uid('leave'), 'person_id': uid('p0'), 'kind': 'approved_leave',
                                 'start': on(leave) + 'T00:00:00+00:00', 'end': on(leave + 1) + 'T00:00:00+00:00'}]
    data['policies'] = [policy('chain', {
        'kind': 'block_quota', 'starts_on': on(0), 'ends_on': on(7), 'metric': 'duties',
        'proration_basis': 'eligible_duty_days', **exact(target)})]
    return data


@pytest.mark.parametrize('gap,leave', [(False, None), (True, None), (True, 0), (True, 3), (True, 6)],
                         ids=['continuous', 'gap', 'leave-first', 'leave-middle', 'leave-current'])
def test_eligible_days_across_two_predecessors(gap, leave):
    data = three_drafts(gap=gap, leave=leave)
    if gap and leave is None:
        # Only the calendar fraction changes here. Four duties times 6/7 rounds to three.
        data['shifts'][-1]['participants'] = []
    rows = checked_bounds(data)
    expected = 3 if gap else 4
    for row in rows:
        detail = row['proration']
        assert detail['eligible_dates'] == [on(d) for d in (0, 3, 5, 6) if d != leave]
        assert (detail['working_days'], detail['full_working_days']) == (4 if leave is None else 3, 4)
        assert detail['commitments'] == (1 if leave in (0, 3) else 2)
        if gap:
            assert (detail['planned_days'], detail['window_days']) == (6, 7)
        assert (detail['effective_minimum'], detail['effective_maximum']) == (expected, expected)
        assert (row['actual'], row['amount'], row['status']) == (expected, expected, 'met')
    assert_strict_solution(data, rows)


@pytest.mark.parametrize('target,bound,code', [(4, 3, 'QUOTA_ABOVE_MAXIMUM'), (6, 5, 'QUOTA_BELOW_MINIMUM')])
def test_three_drafts_reject_impossible_bounds(target, bound, code):
    data = three_drafts(gap=True, target=target)
    # Require both current duties, fixing the total at four with the two earlier commitments.
    for revision in [*data['types'].values(), *(shift['type_snapshot'] for shift in data['shifts'])]:
        revision['definition']['requirements'][0]['minimum'] = 1
    check = evaluate(data)
    assert [f['code'] for f in check['findings'] if f['severity'] == 'error'] == [code]
    assert {row['amount'] for row in check['quota_report']['rows']} == {bound}
    result = generate(data, 5, deterministic=True, feasibility_only=True)
    assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE')


@pytest.mark.parametrize('boundary', ['rule', 'policy'])
def test_planned_dates_still_respect_effective_start_and_exclusive_end(boundary):
    data = split_week(4)
    [quota] = data['policies']
    rule = quota['definition']['rule']
    rule['window_alignment'] = 'calendar_week'
    (rule if boundary == 'rule' else quota).update(starts_on=on(1), ends_on=on(3))
    for row in checked_bounds(data):
        detail = row['proration']
        assert detail['eligible_dates'] == [on(1), on(2)]
        assert (row['actual'], detail['working_days'], detail['full_working_days']) == (2, 2, 2)


def test_unrelated_draft_in_a_planned_period_does_not_add_a_duty_day():
    data = split_week(4)
    data['shifts'][0]['workspace_id'] = uid('unrelated')
    for row in checked_bounds(data):
        detail = row['proration']
        assert detail['eligible_dates'] == [on(1), on(2), on(3)]
        assert (row['actual'], detail['working_days'], detail['full_working_days']) == (3, 3, 3)


def test_unplanned_gap_between_issued_and_current_work_is_not_a_reference_day():
    data = split_week(4, issued=True)
    data['workspace']['starts_on'] = on(2)
    data['focus_ids'] = data['focus_ids'][1:]
    # An unassigned session beyond the publication's planned interval is no evidence for the gap.
    data['shifts'][1].update(workspace_id=data['shifts'][0]['workspace_id'], participants=[])
    for row in checked_bounds(data):
        detail = row['proration']
        assert detail['eligible_dates'] == [on(0), on(2), on(3)]
        assert (detail['working_days'], detail['full_working_days']) == (3, 3)
        assert (detail['planned_days'], detail['window_days']) == (6, 7)


@pytest.mark.parametrize('linked', [False, True], ids=['single-rota', 'later-draft'])
def test_minimum_keeps_the_same_reference_when_the_last_duty_moves_to_a_linked_draft(linked):
    data = world(range(4))
    data['workspace']['ends_on'] = on(7)
    if linked:
        data['workspace']['ends_on'] = on(3)
        data['context_draft'] = {'id': uid('later'), 'content_revision': 1, 'starts_on': on(3), 'ends_on': on(7)}
        data['quota_context']['planned_publication_intervals'] = [(on(3), on(7))]
        data['shifts'][-1]['workspace_id'] = uid('later')
        data['focus_ids'].pop()
    data['policies'] = [policy('minimum', {
        'kind': 'block_quota', 'starts_on': on(0), 'ends_on': on(7), 'metric': 'duties',
        'comparison': 'minimum', 'amount': 4, 'proration_basis': 'eligible_duty_days', 'proration_bounds': 'both'})]
    [row] = evaluate(data)['quota_report']['rows']
    detail = row['proration']
    assert (detail['working_days'], detail['full_working_days']) == (4, 4)
    assert (row['actual'], row['amount'], row['status']) == (4, 4, 'met')
