"""An exception asked for from what the check found covers the whole period the limit counts (findings.ts countedDays), and
the check then holds nothing against it. One day of that period, as the app asked for before, changes nothing."""
import json
import uuid
from datetime import date, timedelta

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.schemas import safety_rule
from packages.domain.validation import evaluate
from .test_client_codes_and_credentials import run
from .test_client_read_recovery import run as run_dom

REASON = 'Synthetic exception over a whole period'
WEEK = {'measure': 'duties', 'period': {'kind': 'calendar_week'}}


def rule_with_lines(h, entry, lines):
    """A rule with lines that allows exceptions, as a move of older rules that all allowed them leaves it."""
    asked = h.command('coordinator', 'rule.propose', {'catalogue_id': entry, 'catalogue_version': 2, 'lines': lines, 'reason': REASON})['record']
    rule = h.command('approver', 'policy.activate', {'reason': 'Independent review'}, asked['id'], asked['revision'])['record']
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, rule['id'])
        row.definition = {**row.definition, 'exception_allowed': True}
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    return rule


def line(most, **more):
    return {'id': str(uuid.uuid4()), 'numbers': {'max': {'value': most, 'level': 'mandatory'}}, **more}


RULES = {
    'hours in a week': lambda h: h.policy({'kind': 'max_hours', 'hours': 24, 'window': 'week'}, exception=True),
    'duties in a week': lambda h: h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'week'}, exception=True),
    'days in a row': lambda h: h.policy({'kind': 'max_consecutive_days', 'maximum': 3}, exception=True),
    'weekends in a row': lambda h: h.policy({'kind': 'max_consecutive_weekends', 'maximum': 1}, exception=True),
    'a workload limit with lines': lambda h: rule_with_lines(h, 'workload_limit', [line(3, **WEEK)]),
    'days in a row with lines': lambda h: rule_with_lines(h, 'days_in_a_row', [line(3)]),
}
# Monday 5 to Friday 9 October, or two weekends one after the other.
WORKDAYS, WEEKENDS = ('05', '06', '07', '08', '09'), ('09', '10', '16', '17')


@pytest.mark.parametrize('name', RULES)
def test_the_period_of_the_finding_is_what_an_exception_must_cover(h, client_modules, name):
    rule, person = RULES[name](h), h.seed['people'][0]
    w = h.workspace(start='2026-10-04', end='2026-10-25')
    for day in WEEKENDS if 'weekends' in name else WORKDAYS:
        w = h.shift(w, f'2026-10-{day}T08:00:00+02:00', f'2026-10-{day}T16:00:00+02:00')['workspace']

    def found():
        return [f for f in evaluate(h.snapshot(w))['findings'] if f['rule_id'] == rule['id'] and f['person_id'] == person]

    def excepted(starts, ends):
        asked = h.command('coordinator', 'exception.create', {'policy_id': rule['id'], 'person_id': person, 'starts_on': starts,
                                                              'ends_on': ends, 'reason': REASON})['record']
        return h.command('approver', 'exception.approve', {'reason': REASON}, asked['id'], asked['revision'])['record']

    broken = found()
    assert broken and all(f['severity'] == 'error' and f['start'] and f['end'] for f in broken)
    days = run(client_modules, 'findings.js', 'm.countedDays(input.found,input.zone)',
               {'found': broken[:1], 'zone': h.snapshot(w)['organisation']['timezone']})
    one_day = excepted(days['from'], str(date.fromisoformat(days['from']) + timedelta(days=1)))
    assert [f['code'] for f in found()] == [f['code'] for f in broken], 'one day of it changes nothing'
    h.command('approver', 'exception.end', {'reason': REASON}, one_day['id'], one_day['revision'])
    excepted(days['from'], days['to'])
    assert [f['code'] for f in found() if (f['start'], f['end']) == (broken[0]['start'], broken[0]['end'])] == ['RULE_EXCEPTION'], days


@pytest.mark.parametrize('found,said', [
    ([('MAX_HOURS', '2027-06-14T00:00:00Z', '2027-06-21T00:00:00Z')], ('2027-06-14', '2027-06-21', '14–20 Jun 2027, the whole week')),
    ([('CONSECUTIVE_DAYS', '2027-06-14T00:00:00Z', '2027-06-19T00:00:00Z')], ('2027-06-14', '2027-06-19', '14–18 Jun 2027, all 5 days in a row')),
    ([('QUOTA_ABOVE_MAXIMUM', '2027-06-01T00:00:00Z', '2027-07-01T00:00:00Z')], ('2027-06-01', '2027-07-01', '1–30 Jun 2027, the whole month')),
    # A period by the clock ends on the day it reaches into.
    ([('MAX_HOURS', '2027-06-14T20:00:00Z', '2027-06-15T20:00:00Z')], ('2027-06-14', '2027-06-16', '14–15 Jun 2027, all 2 days')),
    # The same limit counted over two periods that overlap: one exception for both.
    ([('MAX_HOURS', '2027-06-14T00:00:00Z', '2027-06-21T00:00:00Z'), ('MAX_HOURS', '2027-06-16T00:00:00Z', '2027-06-23T00:00:00Z')],
     ('2027-06-14', '2027-06-23', '14–22 Jun 2027, all 9 days')),
    ([('UNAVAILABLE', None, None)], None),
], ids=['a week', 'a run', 'a month', 'by the clock', 'two periods', 'no time'])
def test_the_period_is_said_in_words(client_modules, found, said):
    rows = [{'code': code, 'start': start, 'end': end} for code, start, end in found]
    got = run(client_modules, 'findings.js', 'm.countedDays(input,"UTC")', rows)
    assert (got and (got['from'], got['to'], got['words'])) == said


LINES = {
    'workload_limit': [{'max': 5}, {'min': 2, 'max': 5}, {'apply': None}],
    'duty_spacing': [{'min': 11}, {'apply': None}],
    'people_per_session': [{'min': 1}, {'max': 3}, {'apply': None}],
    'days_in_a_row': [{'max': 5}],
}
SETTINGS = {'duty_spacing': [{}, {'shift_succession': {'from_type_ids': ['a'], 'to_type_ids': ['b']}}, {'forbidden_transition': {}}]}


def test_app_and_server_agree_on_the_rules_that_may_have_an_exception(client_modules):
    rules = [{'kind': 'catalogue', 'id': entry, 'catalogue_version': 2, 'settings': whole, 'lines': [
                {'id': 'l', 'settings': own, 'numbers': {k: {'value': v} for k, v in numbers.items()}} for numbers in lines]}
             for entry, all_lines in LINES.items() for lines in [[x] for x in all_lines] + [all_lines]
             for own in SETTINGS.get(entry, [{}]) for whole in SETTINGS.get(entry, [{}])]
    rules += [{'kind': kind} for kind in ('max_hours', 'max_duties', 'min_rest', 'restriction', 'max_consecutive_duty_days', 'max_consecutive_days')]
    server = [safety_rule({'rule': rule}) for rule in rules]
    assert True in server and False in server
    run_dom(client_modules, "const {neverExcepted}=await mod('form_facts.js');assert.deepEqual(%s.map(rule=>neverExcepted(rule)),%s);" % (json.dumps(rules), json.dumps(server)))
