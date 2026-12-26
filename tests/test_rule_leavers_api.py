"""The check of a rule change and the approver's review say who leaves a mandatory line, counted by the server."""
from .test_browser_rule_catalogue_v2 import line, v2_rule
from .test_rule_catalogue_conflicts import person, rank

WEEK = {'measure': 'duties', 'period': {'kind': 'calendar_week'}}


def cap(value, level='mandatory', **more):
    return line({'max': {'value': value, 'level': level}}, **WEEK, **more)


def check(h, lines, role='coordinator', **more):
    response = h.client(role).post('/api/rules/catalogue/workload_limit/check', json={'catalogue_version': 2, 'lines': lines, **more})
    assert response.status_code == 200, response.text
    return response.json()['leavers']


def test_the_check_and_the_review_name_who_leaves_a_mandatory_line(h):
    one = h.seed['people'][0]
    everyone, wish = cap(5), cap(6, 'high', who=person(one))
    rule = v2_rule(h, 'workload_limit', [everyone])
    without = {**everyone, 'who': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'none', 'values': [one]}]}}
    found = check(h, [without, wish])
    assert found['complete'] and found['join'] == []
    [row] = found['leave']
    assert (row['line_id'], row['number'], row['after'], row['person_ids']) == (everyone['id'], 'max', 'wish', [one])
    assert row['now'] == [{'line_id': wish['id'], 'number': 'max', 'level': 'high'}]
    assert check(h, [everyone, wish]) == {'complete': True, 'leave': [], 'join': []}
    off = check(h, [everyone], on=False)
    assert [(r['after'], one in r['person_ids'], r['people']) for r in off['leave']] == [('nothing', True, len(off['leave'][0]['person_ids']))]

    proposed = h.command('coordinator', 'rule.propose', {'catalogue_id': 'workload_limit', 'catalogue_version': 2, 'expected_policy_id': rule['id'],
        'expected_revision': rule['revision'], 'lines': [without, wish], 'settings': {}, 'reason': 'Synthetic change'})['record']
    review = h.get('approver', f"/api/policies/{proposed['id']}/review")
    assert review['leavers'] == found
    # A link to the rule, or to the proposal that waits, gives the same answer.
    linked = '/api/rules/catalogue/workload_limit/detail?version=2&policy_id='
    assert h.get('approver', linked + proposed['id'])['check']['leavers'] == found
    assert h.get('approver', linked + rule['id'])['check']['leavers'] == {'complete': True, 'leave': [], 'join': []}


def test_who_leaves_a_rank_line_that_ends_earlier_is_told_with_the_day(h):
    seniors = cap(4, who=rank(h.seed['category']))
    v2_rule(h, 'workload_limit', [seniors])
    [row] = check(h, [{**seniors, 'ends_on': '2027-06-01'}])['leave']
    assert row['after'] == 'nothing' and row['days'] == [{'starts_on': '2027-06-01', 'ends_on': None}]
