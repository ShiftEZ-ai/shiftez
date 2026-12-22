"""A refused rule names the line and the field, and says what to do. Codes, statuses and what is refused stay the same."""
import uuid
from datetime import date

import pytest

from apps.api import models as m
from apps.api.db import transaction
from .test_rule_catalogue_api import line, person, propose

WEEK = {'measure': 'duties', 'period': {'kind': 'calendar_week'}}


def tree(field, *values):
    return {'match': 'all', 'conditions': [{'field': field, 'op': 'any', 'values': [*values]}]}


def limit(most, **fields):
    return line(numbers={'max': {'value': most}}, **WEEK, **fields)


def check(h, catalogue_id, lines):
    reply = h.client('coordinator').post(f'/api/rules/catalogue/{catalogue_id}/check', json={'catalogue_version': 2, 'lines': lines})
    assert reply.status_code == 200, reply.text
    return reply.json()


@pytest.mark.parametrize('catalogue_id,good,bad,name,said', [
    ('workload_limit', limit(5), {'numbers': {'max': {'value': 100000}}, **WEEK}, 'max',
     'Line 2: change the maximum. It must be less than or equal to 500'),
    ('workload_limit', limit(5), {'numbers': {'max': {'value': 2.5}}, **WEEK}, 'max',
     'Line 2: change the maximum. It must be a valid integer, without a fraction'),
    ('people_per_session', line(numbers={'min': {'value': 1}}), {'numbers': {'min': {'value': -1}}}, 'min',
     'Line 2: change the minimum. It must be greater than or equal to 1'),
    ('duty_spacing', line(numbers={'min': {'value': 11}}), {'numbers': {'min': {'value': 500}}}, 'min',
     'Line 2: change the minimum. It must be less than or equal to 168'),
])
def test_a_number_outside_its_limits_names_its_line_and_number(h, catalogue_id, good, bad, name, said):
    lines = [good, line(who=person(h.seed['people'][0]), **bad)]
    [issue] = check(h, catalogue_id, lines)['issues']
    assert (issue['field'], issue['message']) == (f'rule.catalogue.lines.1.numbers.{name}', said)
    refused = propose(h, catalogue_id, lines, catalogue_version=2, status=422)['error']
    assert refused['code'] == 'SOLVER_RULE_INCOMPATIBLE' and refused['details'] == [issue]


@pytest.mark.parametrize('fields,said', [
    ({'where': tree('tags', 'x')}, 'Where cannot filter on: tags. Remove it or put it in Who'),
    ({'who': tree('service_ids', 'x')}, 'Who cannot filter on: service_ids. Remove it or put it in Where'),
    ({'starts_on': '2027-02-01', 'ends_on': '2027-01-01'}, 'A line must end after it starts. Choose a later end date or an earlier start date'),
])
def test_a_line_that_cannot_be_read_says_what_to_change(h, fields, said):
    lines = [limit(5), limit(4, **fields)]
    [issue] = check(h, 'workload_limit', lines)['issues']
    assert (issue['field'], issue['message']) == ('rule.catalogue.lines.1', said)
    refused = propose(h, 'workload_limit', lines, catalogue_version=2, status=422)['error']
    assert [(x['field'], x['message']) for x in refused['details']] == [('lines.1', f'Value error, {said}')]


def test_the_same_line_twice_names_both_lines_and_every_way_out(h):
    same = 'Lines 1 and 2 are the same line (what they count, who, where, days and dates overlap). Remove one, or change who, where or the days of one'
    for lines, said in (
            ([limit(5), limit(4)], same),
            ([limit(5, starts_on='2027-01-01', ends_on='2027-03-01'), limit(4, starts_on='2027-02-01')],
             same + ', or end line 1 before line 2 starts on 1 Feb 2027'),
            ([limit(4, starts_on='2027-02-01'), limit(5)], same + ', or end line 2 before line 1 starts on 1 Feb 2027')):
        [found] = check(h, 'workload_limit', lines)['duplicates']
        assert (found['lines'], found['line_ids'], found['message']) == ([0, 1], [x['id'] for x in lines], said)
        refused = propose(h, 'workload_limit', lines, catalogue_version=2, status=422)['error']
        assert (refused['code'], refused['message'], refused['details']) == ('DUPLICATE_LINES', said, [found])


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_a_record_the_department_does_not_have_names_its_line_and_field(database, request):
    h = request.getfixturevalue(database)
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Department(organisation_id=h.seed['organisation_id'], name='Other synthetic department')
        db.add(other)
        db.flush()
        foreign = m.Service(department_id=other.id, name='Other synthetic clinic', starts_on=date(2020, 1, 1))
        db.add(foreign)
        db.flush()
        foreign_id = foreign.id
    unknown = str(uuid.uuid4())
    for side, field, value, word in (('where', 'assignment_type_ids', unknown, 'duty type'), ('where', 'service_ids', unknown, 'clinic'),
                                     ('where', 'service_ids', foreign_id, 'clinic'), ('who', 'person_ids', unknown, 'person')):
        lines = [limit(5), limit(4, **{side: tree(field, value)})]
        refused = propose(h, 'workload_limit', lines, catalogue_version=2, status=404)['error']
        said = f'Line 2: {side.capitalize()} names a {word} this department does not have. Choose another or remove it'
        assert (refused['code'], refused['message']) == ('NOT_FOUND', said)
        assert refused['details'] == [{'lines': [1], 'line_ids': [lines[1]['id']], 'field': f'lines.1.{side}', 'code': 'NOT_FOUND', 'message': said}]


def test_a_read_only_setting_names_its_line_in_the_check_and_the_refusal(h):
    def order(settings):
        return line(numbers={'session_priority': {'value': 10, 'level': 'mandatory'}}, settings={'allocation_preference': settings})
    lines = [order({}), {**order({'strict_weekly_group': 2}), 'who': person(h.seed['people'][0])}]
    said = ('Line 2: weekly round and individual spread settings are read-only in this version. '
            'Remove them from this line, or keep the existing rule unchanged')
    [issue] = [x for x in check(h, 'allocation_order', lines)['issues'] if x['code'] == 'SUPERVISION_READ_ONLY']
    assert (issue['field'], issue['line_ids'], issue['message']) == ('lines.1.settings', [lines[1]['id']], said)
    refused = propose(h, 'allocation_order', lines, catalogue_version=2, status=409)['error']
    assert (refused['code'], refused['message'], refused['details']) == ('SUPERVISION_READ_ONLY', said, [issue])


def test_a_line_not_saved_yet_needs_no_id_to_be_named(h):
    """The editor checks a line before it has an id: every refusal still answers, and names it by its place."""
    order = {'numbers': {'session_priority': {'value': 10, 'level': 'mandatory'}}, 'settings': {'allocation_preference': {'strict_weekly_group': 2}}}
    week = {'numbers': {'max': {'value': 4}}, **WEEK}
    for catalogue_id, unsaved, code in (('allocation_order', order, 'SUPERVISION_READ_ONLY'),
                                        ('workload_limit', {**week, 'where': tree('service_ids', str(uuid.uuid4()))}, None),
                                        ('workload_limit', {**week, 'numbers': {'max': {'value': 100000}}}, None)):
        reply = h.client('coordinator').post(f'/api/rules/catalogue/{catalogue_id}/check', json={'catalogue_version': 2, 'lines': [unsaved]})
        assert reply.status_code < 500, reply.text
        if code:
            [issue] = [x for x in reply.json()['issues'] if x['code'] == code]
            assert (issue['field'], issue['lines'], issue['line_ids']) == ('lines.0.settings', [0], [])


@pytest.mark.parametrize('side,field,token', [('where', 'date', 'today'), ('where', 'date', 'this_month'), ('who', 'person_ids', 'me')])
def test_a_value_no_side_accepts_is_not_sent_to_the_other_side(h, side, field, token):
    leaf = {'field': field, 'op': 'within' if token == 'this_month' else 'is' if field == 'date' else 'any', 'value': {'kind': 'relative', 'token': token}}
    issues = check(h, 'workload_limit', [limit(5), limit(4, **{side: {'match': 'all', 'conditions': [leaf]}})])['issues']
    assert issues and all('put it in' not in issue['message'] for issue in issues), issues
