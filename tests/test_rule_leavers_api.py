"""The check of a rule change and the approver's review say who leaves a mandatory line, counted by the server."""
from copy import deepcopy

from apps.api import models as m
from apps.api.db import transaction
from .test_browser_rule_catalogue_v2 import line, v2_rule
from .test_rule_catalogue_api import approve, propose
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
    compact = check(h, [without, wish], reach_preview=False)
    assert compact == found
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


def test_companion_cover_preview_changes_one_line_and_persists_siblings_unchanged(h):
    alice, s1, s2 = h.seed['people'][0], *h.seed['services'][:2]
    s3 = (h.seed['services'][2] if len(h.seed['services']) > 2 else
          h.configure('services', {'name': 'Synthetic HF02 clinic', 'starts_on': '2020-01-01'})['record']['id'])
    services = [s1, s2, s3]
    broad = line(numbers={'min': {'value': 1, 'level': 'mandatory'}},
                 where={'conditions': [{'field': 'service_ids', 'values': services}]},
                 settings={'minimum_cover': {'when_person_ids': [h.seed['people'][1]]}})
    conditional = line(numbers={'min': {'value': 1, 'level': 'mandatory'}},
                       where={'conditions': [{'field': 'service_ids', 'values': [s1, s2]}]},
                       settings={'minimum_cover': {'when_person_ids': [alice]}})
    settings = {'minimum_cover': {'when_person_ids': [alice]}}
    current = v2_rule(h, 'companion_cover', [broad, conditional], settings=settings)
    before = deepcopy(current['definition']['rule']['lines'])
    narrowed = [before[0], {**before[1], 'where': {'conditions': [{'field': 'service_ids', 'values': [s1]}]}}]

    response = h.client('coordinator').post('/api/rules/catalogue/companion_cover/check',
                                            json={'catalogue_version': 2, 'lines': narrowed, 'settings': settings})
    assert response.status_code == 200, response.text
    found = response.json()['leavers']
    assert found['complete']
    assert [(row['line_id'], row['person_ids']) for row in found['leave']] == [(before[1]['id'], [alice])]

    proposed = propose(h, 'companion_cover', narrowed, revision=current['revision'], policy_id=current['id'], catalogue_version=2,
                       settings=settings)
    saved = approve(h, proposed['record'])
    after = saved['definition']['rule']['lines']
    assert after[0] == before[0]
    assert after[1]['where'] == {'match': 'all', 'conditions': [{'field': 'service_ids', 'op': 'any', 'values': [s1]}]}


def test_a_line_with_an_error_is_answered_with_its_issue_and_says_nothing_of_leavers(h, monkeypatch):
    """The early answers of the check name only the issue: who leaves is asked after it, and never stands in its way."""
    everyone = cap(5)
    rule = v2_rule(h, 'workload_limit', [everyone])
    below = {**everyone, 'numbers': {'min': {'value': 6, 'level': 'mandatory'}, 'max': {'value': 5, 'level': 'mandatory'}}}
    nobody = {**everyone, 'who': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': []}]}}

    def asked(*lines):
        response = h.client('coordinator').post('/api/rules/catalogue/workload_limit/check', json={'catalogue_version': 2, 'lines': lines})
        assert response.status_code == 200, response.text
        return response.json()
    for lines in ([below], [everyone, nobody], [everyone, {**everyone, 'numbers': {}}]):
        found = asked(*lines)
        assert found['issues'] and 'leavers' not in found
    twice = asked(everyone, {**everyone, 'id': line({})['id']})
    assert twice['duplicates'] and 'leavers' not in twice

    # A stored rule that is not valid today still opens, with its issue.
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, rule['id'])
        row.definition = {**row.definition, 'rule': {**row.definition['rule'], 'lines': [nobody]}}
    stored = f"/api/rules/catalogue/workload_limit/detail?version=2&policy_id={rule['id']}"
    opened = h.get('coordinator', stored)['check']
    assert opened['issues'] and 'leavers' not in opened
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, rule['id'])
        row.definition = {**row.definition, 'rule': {**row.definition['rule'], 'lines': [everyone]}}

    # The other early answer: a line that counts too many choices.
    def too_many(*_):
        raise ValueError('Too many choices')
    monkeypatch.setattr('packages.domain.conditions.check_definition_count_budget', too_many)
    assert [issue['message'] for issue in asked(everyone)['issues']] == ['Too many choices']
    opened = h.get('coordinator', stored)['check']
    assert [issue['message'] for issue in opened['issues']] == ['Too many choices'] and 'leavers' not in opened
