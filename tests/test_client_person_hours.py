"""The person card sets hours against a limit only over that limit's own window (person_hours.ts), in Node: a weekly limit
beside a rota's total, and limits per month, per block and over rolling days. Synthetic rules only."""
import json

import pytest

from .test_client_app_fragments import node
from .test_client_bidi import DOM_GLOBALS


def limit(actual, maximum, start, end, name='Synthetic limit', kind='max_hours'):
    at = lambda x: x if 'T' in x else x + 'T00:00:00Z'
    return {'policy_id': name, 'policy_name': name, 'kind': kind, 'start': at(start), 'end': at(end), 'actual': actual, 'maximum': maximum}


def period(key, start, end, hours, *limits):
    return {'key': key, 'starts_on': start, 'ends_on': end, 'totals': {'hours': hours}, 'limits': list(limits)}


def week(*limits):
    return period('this_week', '2026-12-20', '2026-12-27', 40, *limits)


def month(*limits):
    return period('this_month', '2026-12-01', '2027-01-01', 120, *limits)


def rota(*limits):
    return period('this_rota', '2026-11-29', '2027-01-10', 160, *limits)


CASES = {
    # The rota holds 160 hours; the week's limit counts the week's 40. "160 of 48" broke no limit.
    'a weekly limit beside a rota': ([week(limit(40, 48, '2026-12-20', '2026-12-27')), rota(limit(40, 48, '2026-12-20', '2026-12-27'),
                                      limit(47, 48, '2026-12-06', '2026-12-13'))], [40, 48, 'this week']),
    'over the weekly limit': ([week(limit(52, 48, '2026-12-20', '2026-12-27')), rota()], [52, 48, 'this week']),
    'a monthly limit': ([month(limit(120, 180, '2026-12-01', '2027-01-01')), rota()], [120, 180, 'this month']),
    'a limit for each block': ([rota(limit(75, 90, '2026-12-13', '2026-12-27'))], [75, 90, '13 Dec 2026 – 26 Dec 2026']),
    # It starts and ends at 08:00: the day it ends on still counts.
    'rolling days': ([rota(limit(44, 60, '2026-12-18T08:00:00Z', '2026-12-25T08:00:00Z'))], [44, 60, '18 Dec 2026 – 25 Dec 2026']),
    'one day': ([week(limit(8, 13, '2026-12-24', '2026-12-25'))], [8, 13, '24 Dec 2026']),
    'two in force, the nearer one': ([week(limit(40, 48, '2026-12-20', '2026-12-27')), month(limit(120, 122, '2026-12-01', '2027-01-01'))],
                                     [120, 122, 'this month']),
    # Nothing in force now: the total and its period alone, never a maximum from another week or a limit on duties.
    'none in force today': ([rota(limit(47, 48, '2026-12-06', '2026-12-13'), limit(3, 5, '2026-12-20', '2026-12-27', kind='max_duties'))],
                            [160, None, 'this rota']),
    'no rota': ([month()], [120, None, 'this month']),
    'no workload': ([], None),
}


@pytest.fixture(scope='module')
def session_unit_words(client_modules):
    return node(DOM_GLOBALS + f"""
const m=await import({json.dumps((client_modules / 'person_hours.js').as_uri())});
console.log(JSON.stringify([0,1,4,1.5].map(m.sessionUnitWords)));""")


@pytest.mark.parametrize('value,expected', [(0, '0 units'), (1, '1 unit'), (4, '4 units'), (1.5, '1.5 units')])
def test_session_unit_words_are_shared_for_people_views(session_unit_words, value, expected):
    """The compact card and People detail drawer consume one formatter for these exact labels."""
    assert session_unit_words[[0, 1, 4, 1.5].index(value)] == expected


@pytest.fixture(scope='module')
def answers(client_modules):
    return node(DOM_GLOBALS + f"""
const m=await import({json.dumps((client_modules / 'person_hours.js').as_uri())}),cases={json.dumps({k: v[0] for k, v in CASES.items()})};
console.log(JSON.stringify(Object.fromEntries(Object.entries(cases).map(([k,periods])=>{{
  const x=m.hoursNow({{workload:{{periods}}}},'UTC',Date.parse('2026-12-24T09:00:00Z'));return [k,x&&[x.hours,x.maximum,x.period]];}}))));""")


@pytest.mark.parametrize('case', CASES)
def test_hours_are_those_of_the_limit_in_force(answers, case):
    assert answers[case] == CASES[case][1]
