"""A gap that a rule finds on the draft's lists and again on today's is one gap, in an open draft as after a refresh."""
import json

import pytest

from packages.domain.validation import finding_observations

from .test_mandatory_rule_after_draft import FRIDAY
from .test_rule_catalogue_api import approve, line, propose
from .test_todays_lists import worked

RULES = {'a missing team lead': ('team_leads', 1, 'LEAD_GAP'), 'too few people': ('people_per_session', 3, 'SCOPED_COVERAGE_GAP')}


@pytest.mark.parametrize('about', RULES)
def test_a_list_that_got_one_more_day_counts_no_gap_twice(h, about):
    catalogue_id, minimum, code = RULES[about]
    days = [{'name': 'Synthetic day', 'first_day': '2026-10-09', 'last_day': '2026-10-09'}]
    dates = h.configure('date_sets', {'name': 'Synthetic days', 'entries': days})['record']
    rule = approve(h, propose(h, catalogue_id, [line(where={'conditions': [{'field': 'date_set_ids', 'op': 'any', 'values': [dates['id']]}]},
                                                     numbers={'min': {'value': minimum, 'level': 'mandatory'}})], catalogue_version=2)['record'])
    rota = worked(h, [FRIDAY])

    def gaps():
        rows = h.lifecycle(h.detail(rota)['workspace'], 'validate')['validation']['findings']
        return [row for row in finding_observations({'findings': rows}) if row['code'] == code]
    before = gaps()
    h.configure('date_sets', {'name': 'Synthetic days', 'entries': [*days, {'name': 'One more', 'first_day': '2026-11-09', 'last_day': '2026-11-09'}]},
                dates['id'], dates['revision'])
    after = gaps()
    rota = h.refresh_draft_baseline(h.detail(rota)['workspace'])
    refreshed = gaps()
    assert [len(rows) for rows in (before, after, refreshed)] == [1, 1, 1]
    assert '_current_safety_scope' not in json.dumps(after)
    assert {hint['prefill']['rule_id'] for row in after for hint in row.get('fix_hints') or [] if (hint.get('prefill') or {}).get('rule_id')} <= {rule['id']}


def test_two_different_gaps_of_one_rule_both_stay(h):
    """One line wants two people and another three, on the same duty: two gaps, before and after a list has changed."""
    days = [{'name': 'Synthetic day', 'first_day': '2026-10-09', 'last_day': '2026-10-09'}]
    dates = h.configure('date_sets', {'name': 'Synthetic days', 'entries': days})['record']
    wanted = [line(where={'conditions': [{'field': 'date_set_ids', 'op': 'any', 'values': [dates['id']]}, *extra]},
                   numbers={'min': {'value': minimum, 'level': 'mandatory'}})
              for minimum, extra in ((2, []), (3, [{'field': 'service_ids', 'op': 'any', 'values': [h.seed['services'][0]]}]))]
    approve(h, propose(h, 'people_per_session', wanted, catalogue_version=2)['record'])
    rota = worked(h, [FRIDAY])

    def missing():
        found = h.lifecycle(h.detail(rota)['workspace'], 'validate')['validation']
        return sorted(row['detail']['required'] - row['detail']['available'] for row in finding_observations(found) if row['code'] == 'SCOPED_COVERAGE_GAP')
    assert missing() == [1, 2]
    h.configure('date_sets', {'name': 'Synthetic days', 'entries': [*days, {'name': 'One more', 'first_day': '2026-11-09', 'last_day': '2026-11-09'}]},
                dates['id'], dates['revision'])
    assert missing() == [1, 2]


def test_scoped_cover_callback_emits_cp_sat_floor_key_for_both_readings(h):
    """The scoped-cover hook passes the exact 1-part staffing_policy_key so CP-SAT floor joins match both readings."""
    from apps.api.workspace_baselines import _distinct_live_policy
    from packages.domain import cp_sat
    from packages.domain.conditions import active_rules
    from packages.domain.validation import counting_views, evaluate, staffing_policy_key
    from tests.test_coverage_tier_loop import tier_loop_data
    from tests.test_engine_workload_review import policy as synthetic_policy

    data = tier_loop_data(h)
    shift = data['shifts'][0]
    policy = synthetic_policy(data, {'kind': 'minimum_cover', 'minimum': 2, 'aggregation': 'service_group'},
                              {'service_ids': shift['service_ids']})
    live = _distinct_live_policy({**policy, '_current_safety_scope': True})
    data['policies'].extend([policy, live])

    captured_gaps = []

    def record(finding, _, key, lead):
        captured_gaps.append({**finding, '_scoped_cover_key': key, '_lead_source': lead})
        return True

    validation = evaluate({**data, '_on_scoped_cover_gap': record})
    reported = [row for row in finding_observations(validation) if row['code'] == 'SCOPED_COVERAGE_GAP']
    assert len(reported) == 1 and reported[0]['rule_id'] == policy['id']
    # CP-SAT builds floor keys from counting_views(data, active_rules(...)); the hook must emit those exact 1-part keys.
    views = counting_views(data, active_rules([policy, live], context=data))
    expected_keys = [staffing_policy_key(item) for item in views]
    assert [row['_scoped_cover_key'] for row in captured_gaps] == expected_keys
    floor_rows = [
        {'shift_id': shift['id'], 'code': 'SCOPED_COVERAGE_GAP', 'minimum': 2, 'minutes': 240, 'weight': 1,
         'start': shift['start'], 'end': shift['end'], 'rule_id': policy['id'],
         '_scoped_cover_key': key}
        for key in expected_keys
    ]
    deficit = cp_sat._required_coverage_deficit({**validation, '_coverage_floor_rows': floor_rows,
                                                 '_scoped_cover_gaps': captured_gaps})
    # Empty 4-hour duty with minimum 2: 2 seats * 240 minutes for each of the two readings.
    assert deficit == 960
