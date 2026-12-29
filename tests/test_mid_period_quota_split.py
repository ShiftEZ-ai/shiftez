"""Regression coverage for mid-period line precedence and monthly quota windows."""

from packages.domain.validation import evaluate
from packages.domain.cp_sat import generate as cp_sat_generate
from packages.domain.generation import generate as bounded_generate
from packages.domain.rule_map import rule_map

from .test_rule_catalogue_api import approve, line, person, propose


def test_mid_period_rotation_line_does_not_split_monthly_quota(h):
    person_id = h.seed['people'][0]
    category = h.configure('categories', {'name': 'Synthetic resident', 'starts_on': '2026-01-01'})['record']
    h.command('coordinator', 'membership.create', {
        'person_id': person_id, 'category_id': category['id'], 'starts_on': '2026-01-01',
    })
    programme = h.configure('programmes', {'name': 'Synthetic programme', 'starts_on': '2026-01-01'})['record']
    h.configure('programme_memberships', {
        'person_id': person_id, 'programme_id': programme['id'], 'starts_on': '2026-01-01', 'ends_on': '2027-01-01',
    })
    cohort = h.configure('cohorts', {
        'name': 'Synthetic cohort', 'programme_id': programme['id'], 'starts_on': '2026-01-01', 'ends_on': '2027-01-01',
    })['record']
    rotation_type = h.configure('rotation_types', {'name': 'Synthetic ICU', 'starts_on': '2026-01-01'})['record']
    rotation = h.configure('rotations', {
        'person_id': person_id, 'cohort_id': cohort['id'], 'rotation_type_id': rotation_type['id'],
        'starts_on': '2026-10-04', 'ends_on': '2026-10-18',
    })['record']

    broad = line(
        who={'conditions': [{'field': 'category_ids', 'values': [category['id']]}]},
        numbers={'max': {'value': 4, 'level': 'mandatory'}},
    )
    narrow = line(
        who={'match': 'all', 'conditions': [
            {'field': 'person_ids', 'values': [person_id]},
            {'field': 'rotation_type_ids', 'values': [rotation_type['id']]},
        ]},
        numbers={'max': {'value': 4, 'level': 'mandatory'}},
    )
    checked = h.client('coordinator').post('/api/rules/catalogue/duties_per_month/check',
                                           json={'lines': [broad, narrow]})
    assert checked.status_code == 200, checked.text
    policy = approve(h, propose(h, 'duties_per_month', [broad, narrow],
                                acknowledged=[broad['id'], narrow['id']])['record'])

    workspace = h.workspace(start='2026-10-01', end='2026-11-01')
    for day in ('2026-10-04', '2026-10-05', '2026-10-06', '2026-10-07',
                '2026-10-18', '2026-10-19', '2026-10-20', '2026-10-21'):
        workspace = h.shift(workspace, start=f'{day}T08:00:00+02:00', end=f'{day}T12:00:00+02:00',
                            people=[person_id])['workspace']

    result = evaluate(h.snapshot(workspace))
    rows = [row for row in result['quota_report']['rows'] if row['policy_id'] == policy['id']]
    assert len(rows) == 2
    assert sorted(row['actual'] for row in rows) == [4, 8]
    assert any(f['code'] == 'QUOTA_ABOVE_MAXIMUM' for f in result['findings'])

    open_workspace = h.workspace(start='2026-10-01', end='2026-11-01')
    for day in ('2026-10-04', '2026-10-05', '2026-10-06', '2026-10-07',
                '2026-10-18', '2026-10-19', '2026-10-20', '2026-10-21'):
        open_workspace = h.shift(open_workspace, start=f'{day}T08:00:00+02:00', end=f'{day}T12:00:00+02:00',
                                 people=[])['workspace']
    data = h.snapshot(open_workspace)
    data['eligibilities'] = [row for row in data['eligibilities'] if row['person_id'] == person_id]
    for generate in (cp_sat_generate, bounded_generate):
        generated = generate(data, 5, feasibility_only=True) if generate is cp_sat_generate else generate(data, 5)
        assert generated['status'] in {'requirements_conflict', 'candidate_with_gaps'}, generated
    assert any(row['id'] == policy['id'] for row in rule_map(data)['rules'])

    full_data = h.snapshot(workspace)
    for row in full_data['rotations']:
        if row['id'] == rotation['id']:
            row['ends_on'] = '2026-11-01'
    full_data['shifts'] = full_data['shifts'][:4]
    full_data['focus_ids'] = [row['id'] for row in full_data['shifts']]
    full_result = evaluate(full_data)
    full_rows = [row for row in full_result['quota_report']['rows'] if row['policy_id'] == policy['id']]
    assert sorted(row['actual'] for row in full_rows) == [4, 4]
    assert not any(f['code'] == 'QUOTA_ABOVE_MAXIMUM' for f in full_result['findings'])
