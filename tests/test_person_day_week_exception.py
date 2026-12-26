"""Regression proof that a whole exception remains marked on the middle day of a week answer."""


def test_week_marks_a_whole_exception_in_the_middle(h):
    person = h.seed['people'][0]
    policy = h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'day'}, exception=True)
    asked = h.command('coordinator', 'exception.create', {'policy_id': policy['id'], 'person_id': person,
        'starts_on': '2026-10-05', 'ends_on': '2026-10-06', 'reason': 'Synthetic whole exception'})['record']
    h.command('approver', 'exception.approve', {'reason': 'Synthetic whole exception'}, asked['id'], asked['revision'])
    week = h.get('coordinator', f'/api/policies/applies?person_id={person}&day=2026-10-04&days=7&view=true')
    middle = next(day for day in week['days'] if day['day'] == '2026-10-05')
    assert any(row.get('lifted') for row in middle['lines'])
