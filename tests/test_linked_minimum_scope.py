"""Auto-schedule must judge a shared minimum over its window, even with a single fixed contributor."""
import copy

import pytest

from packages.domain.cp_sat import generate
from packages.domain.validation import evaluate, finding_observations
from tests.rota_strategies import policy, uid
from tests.test_blank_dated import on, world

pytestmark = pytest.mark.unit


def shared_minimum(source='draft'):
    data = world(range(4))
    first = data['shifts'][0]
    data['workspace']['ends_on'] = on(7)
    if source == 'locked':
        first['locked'] = True
    else:
        first['workspace_id'] = uid('earlier')
        data['focus_ids'].remove(first['id'])
        data['workspace']['starts_on'] = on(1)
        data['quota_context']['planned_publication_intervals'] = [(on(0), on(1))]
        if source == 'draft':
            data['context_draft'] = {'id': first['workspace_id'], 'content_revision': 1}
        else:
            data['quota_context']['publications'] = [
                {'workspace_id': first['workspace_id'], 'publication_id': uid('issued'), 'sequence': 1}]
    data['generation_options'] = {'mode': 'rebalance'}
    data['policies'] = [policy('shared minimum', {
        'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 4,
        'starts_on': on(0), 'ends_on': on(7), 'proration_bounds': 'none'})]
    return data


@pytest.mark.parametrize('source', ['draft', 'publication', 'locked'])
def test_rebalance_does_not_publish_a_temporary_shortfall(source):
    data = shared_minimum(source)
    before = copy.deepcopy(data)
    progress = []
    result = generate(data, 5, deterministic=True, progress=progress.append)
    assert result['status'] == 'candidate_feasible'
    [row] = result['validation']['quota_report']['rows']
    assert (row['actual'], row['amount'], row['status']) == (4, 4, 'met')
    assert not result['additions'] and not result['removals']
    assert data == before
    assert not result.get('outside_scope_issues') and not result.get('issues')
    assert progress and not any(issue['code'] == 'QUOTA_BELOW_MINIMUM'
                                for update in progress for issue in update.get('precheck_issues', ()))


def test_a_missing_duty_leaves_one_real_shortfall_for_each_independent_rule():
    data = shared_minimum()
    data['policies'].append({**data['policies'][0], 'id': uid('independent')})
    data['shifts'][-1]['participants'] = []
    data['shifts'][-1]['locked'] = True
    before = copy.deepcopy(data)
    checked = evaluate(data)
    sources = {p['id'] for p in data['policies']}
    assert sorted((r['policy_id'], r['actual'], r['amount'], r['difference'])
                  for r in checked['quota_report']['rows']) == sorted((key, 3, 4, -1) for key in sources)
    assert generate(data, 5, deterministic=True)['status'] == 'requirements_conflict'
    result = generate(data, 5, deterministic=True, diagnostic_proposal=True)
    assert result['status'] == 'candidate_with_gaps'
    gaps = [f for f in finding_observations(result['validation']) if f['code'] == 'QUOTA_BELOW_MINIMUM']
    assert sorted((f['rule_id'], f['detail']['difference']) for f in gaps) == sorted((key, -1) for key in sources)
    assert not result.get('outside_scope_issues')
    assert not result['additions'] and not result['removals']
    assert data == before


def test_a_sole_credit_does_not_hide_an_unfillable_minimum_from_diagnostic_breaks():
    data = shared_minimum()
    for shift in data['shifts'][1:]:
        shift['participants'] = []
    data['eligibilities'] = []
    result = generate(data, 5, deterministic=True, diagnostic_proposal=True)
    assert result['status'] == 'candidate_with_gaps'
    [gap] = [f for f in result['validation']['findings'] if f['code'] == 'QUOTA_BELOW_MINIMUM']
    assert gap['detail']['difference'] == -3
    assert gap['detail']['affected_shift_ids'] == [data['shifts'][0]['id']]
    assert not gap.get('context')
    assert [row['rule_id'] for row in result['breaks']] == [data['policies'][0]['id']]
    assert 'ELIGIBILITY_MISSING' in {issue['code'] for issue in result['precheck_issues']}


def test_a_minimum_outside_the_selected_dates_stays_in_context():
    data = shared_minimum()
    data['policies'][0]['definition']['rule']['ends_on'] = on(2)
    data['shifts'][1]['participants'] = []
    data['generation_session_ids'] = [data['shifts'][2]['id']]
    result = generate(data, 5, deterministic=True)
    [gap] = result['outside_scope_issues']
    assert gap['code'] == 'QUOTA_BELOW_MINIMUM' and gap['context']
    assert gap['shift_id'] == data['shifts'][0]['id']
    assert gap['detail']['difference'] == -3


def test_locked_eligibility_failure_remains_when_the_minimum_is_met():
    data = shared_minimum('locked')
    for item in data['eligibilities']:
        item['starts_on'] = on(1)
    result = generate(data, 5, deterministic=True)
    assert result['status'] == 'candidate_with_gaps'
    [issue] = result['issues']
    assert issue['code'] == 'NOT_ELIGIBLE' and issue['shift_id'] == data['shifts'][0]['id']
    assert issue['protected'] and issue['severity'] == 'error'
    [row] = result['validation']['quota_report']['rows']
    assert (row['actual'], row['amount'], row['status']) == (4, 4, 'met')
