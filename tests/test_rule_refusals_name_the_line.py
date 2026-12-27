"""A refused number names its line and field, and the check says what the proposal would refuse. What is refused stays the same."""
import re

import pytest

from .test_rule_catalogue_api import line, person, propose

WEEK = {'measure': 'duties', 'period': {'kind': 'calendar_week'}}


def check(h, catalogue_id, lines):
    reply = h.client('coordinator').post(f'/api/rules/catalogue/{catalogue_id}/check', json={'catalogue_version': 2, 'lines': lines})
    assert reply.status_code == 200, reply.text
    return reply.json()


@pytest.mark.parametrize('catalogue_id,good,bad,name,said', [
    ('workload_limit', {'numbers': {'max': {'value': 5}}, **WEEK}, {'numbers': {'max': {'value': 100000}}, **WEEK}, 'max',
     'Line 2: change the maximum. It must be less than or equal to 500'),
    ('workload_limit', {'numbers': {'max': {'value': 5}}, **WEEK}, {'numbers': {'max': {'value': 2.5}}, **WEEK}, 'max',
     'Line 2: change the maximum. It must be a whole number'),
    ('people_per_session', {'numbers': {'min': {'value': 1}}}, {'numbers': {'min': {'value': -1}}}, 'min',
     'Line 2: change the minimum. It must be greater than or equal to 1'),
    ('duty_spacing', {'numbers': {'min': {'value': 11}}}, {'numbers': {'min': {'value': 500}}}, 'min',
     'Line 2: change the minimum. It must be less than or equal to 168'),
])
def test_a_number_outside_its_limits_names_its_line_and_field(h, catalogue_id, good, bad, name, said):
    lines = [line(**good), line(who=person(h.seed['people'][0]), **bad)]
    [issue] = check(h, catalogue_id, lines)['issues']
    assert (issue['field'], issue['message']) == (f'rule.catalogue.lines.1.numbers.{name}', said)
    refused = propose(h, catalogue_id, lines, catalogue_version=2, status=422)['error']
    assert refused['code'] == 'SOLVER_RULE_INCOMPATIBLE' and refused['details'] == [issue]


def refused(h, catalogue_id, *numbers, **more):
    """{line: [message]} of the check of lines with these numbers, one person each: what the page puts beside each line."""
    lines = [line(who=person(h.seed['people'][n]), numbers={key: {'value': value} for key, value in one.items()}, **more) for n, one in enumerate(numbers)]
    said = {}
    for issue in check(h, catalogue_id, lines)['issues']:
        said.setdefault(int(re.search(r'lines\.(\d+)', issue['field'])[1]) + 1, []).append(issue['message'])  # as the page finds the line
    return said


def test_every_refused_number_is_told_at_once_beside_its_own_line(h):
    most = 'Line {}: change the maximum. It must be less than or equal to 500'
    assert refused(h, 'workload_limit', {'max': 501}, {'max': 5}, {'max': 600}, **WEEK) == {1: [most.format(1)], 3: [most.format(3)]}
    assert refused(h, 'people_per_session', {'min': 200, 'max': 300}, {'max': 5}, {'min': 5, 'max': 2}) == {
        1: ['Line 1: change the minimum. It must be less than or equal to 100', 'Line 1: change the maximum. It must be less than or equal to 100'],
        3: ['The maximum is below the minimum: no session could meet it.']}
    assert refused(h, 'people_per_session', {'min': 5, 'max': 2}, {'max': 5}, {'max': 101}) == {
        1: ['The maximum is below the minimum: no session could meet it.'], 3: ['Line 3: change the maximum. It must be less than or equal to 100']}


def test_a_number_no_line_may_hold_names_its_line_and_its_true_limit(h):
    """Above 1,000,000 the number was refused before anybody knew its line; "at most 1000000" would only be refused again."""
    most = 'Line {}: change the maximum. It must be less than or equal to 500'
    assert refused(h, 'workload_limit', {'max': 2_000_000}, {'max': 5}, {'max': 501}, **WEEK) == {1: [most.format(1)], 3: [most.format(3)]}
    assert refused(h, 'workload_limit', {'max': 501}, {'max': 5}, {'max': -200_000}, **WEEK) == {
        1: [most.format(1)], 3: ['Line 3: change the maximum. It must be greater than or equal to 0']}
    # Where a line may hold up to 1,000,000, that is the limit told.
    assert refused(h, 'allocation_order', {'session_priority': 2_000_000}) == {
        1: ['Line 1: change the session priority. It must be less than or equal to 1000000']}


def test_a_read_only_line_is_named_in_the_check_and_refused_as_before(h):
    def order(settings):
        return line(numbers={'session_priority': {'value': 10, 'level': 'mandatory'}}, settings={'allocation_preference': settings})
    lines = [order({}), {**order({'strict_weekly_group': 2}), 'who': person(h.seed['people'][0])}]
    [issue] = [x for x in check(h, 'allocation_order', lines)['issues'] if x['code'] == 'SUPERVISION_READ_ONLY']
    assert (issue['field'], issue['message']) == ('lines.1.settings', (
        'Line 2: weekly rounds and individual spread settings are read-only in this version, '
        'so this rule cannot be changed here. Keep the existing rule as it is'))
    refused = propose(h, 'allocation_order', lines, catalogue_version=2, status=409)['error']
    assert (refused['code'], refused['message']) == (
        'SUPERVISION_READ_ONLY', 'Weekly rounds and individual spread settings are read-only in this version. Keep the existing rule unchanged.')


def test_a_read_only_line_not_saved_yet_is_named_by_its_place(h):
    unsaved = {'numbers': {'session_priority': {'value': 10, 'level': 'mandatory'}}, 'settings': {'allocation_preference': {'strict_weekly_group': 2}}}
    assert ['lines.0.settings'] == [x['field'] for x in check(h, 'allocation_order', [unsaved])['issues'] if x['code'] == 'SUPERVISION_READ_ONLY']
