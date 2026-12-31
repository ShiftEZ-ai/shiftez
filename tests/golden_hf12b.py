"""Golden witness for the five generic HF-12B rule primitives."""
from packages.domain.conditions import active_rules
from packages.domain.supervision_continuity import cadence_steps
from tests.golden_checks import register_check


@register_check
def check_hf12b_primitives(data, ids, spec):
    """Read every new field through the normal active-rule and cadence paths."""
    policies = {row['id']: row for row in data['policies']}
    rules = {row['definition']['rule']['kind']: row['definition']['rule']
             for row in policies.values() if row.get('definition', {}).get('rule', {}).get('kind') in {
                 'block_quota', 'day_pairing_limit', 'weekday_rotation', 'slot_fairness', 'supervision_continuity'}}
    assert {'block_quota', 'day_pairing_limit', 'weekday_rotation', 'slot_fairness', 'supervision_continuity'} <= rules.keys()

    quota = rules['block_quota']
    assert quota['adjust_mode'] == 'offset' and quota['adjust_by'] == -1
    assert quota['adjust_weekdays'] == [0]
    assert quota['adjust_start_time'] == '08:00' and quota['adjust_end_time'] == '12:00'
    assert quota['adjust_when']['conditions'][0]['field'] == 'assignment_type_ids'

    pair = rules['day_pairing_limit']
    assert pair['maximum'] == 1 and pair['window_weeks'] == 2
    assert pair['first_start_time'], pair['first_end_time']
    assert pair['second_start_time'], pair['second_end_time']
    assert pair['first_where']['conditions'][0]['field'] == pair['second_where']['conditions'][0]['field'] == 'assignment_type_ids'

    assert rules['weekday_rotation'] == {'kind': 'weekday_rotation'}
    assert rules['slot_fairness']['avoid_consecutive_weeks'] and rules['slot_fairness']['tolerance_units'] == 1

    cadence = rules['supervision_continuity']
    assert cadence_steps(cadence) == [(7, 1, 25), (14, 1, 75)]
    assert {copy['definition']['rule']['kind'] for copy in active_rules(data['policies'])} >= rules.keys()
    return {'assertions': {'quota_adjustment', 'day_pairing', 'weekday_rotation', 'slot_fairness', 'stepped_cadence'},
            'bindings': {'quota_hf12b': 1, 'pair_hf12b': 1, 'weekday_hf12b': 1,
                         'slot_hf12b': 1, 'cadence_hf12b': 1}}
