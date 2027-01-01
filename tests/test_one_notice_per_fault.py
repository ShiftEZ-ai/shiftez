"""One fault of a rule has one notice: cannot be read before damaged before run out before no number before only recommends."""
from itertools import combinations
from typing import get_args

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import rule_numbers
from apps.api.services.rule_catalogue import with_blocks
from apps.api.services.rule_numbers import one_each
from packages.contracts.schemas import DutyRelativeDateNotice
from .test_advice_only import rule, store
from .test_block_limit_dates import WEEK, limit, today  # noqa: F401
from .test_rule_catalogue_api import person
from .test_rule_damage import store as store_row

IDENT, START = 'workload_limit', '2026-01-10'  # a limit over one block from then on ends on 10 Jan 2027
ORDER = ('unreadable', 'damaged', 'ran_out', 'no_number', 'advice_only')


def notice(effect, rule_id='r'):
    return {'rule_id': rule_id, 'effect': effect}


@pytest.mark.parametrize('cause,result', combinations(ORDER, 2))
def test_the_cause_is_said_and_not_what_follows_from_it(cause, result):
    for found in ([notice(cause), notice(result)], [notice(result), notice(cause)]):
        assert one_each(found) == [notice(cause)]
    beside = [notice(cause), notice(result, 'another rule')]
    assert one_each(beside) == beside


def test_other_faults_of_the_same_rule_are_all_said():
    """An end that is still to come is no damage, and a date that does nothing is a line's own."""
    found = [notice(effect) for effect in ('damaged', 'runs_out', 'never', 'every_date')]
    assert one_each(found) == found
    twice = [notice('ran_out'), notice('ran_out')]  # two lines
    assert one_each(twice) == twice


def test_of_a_rule_that_cannot_be_read_nothing_else_is_said():
    every = [effect for effect in get_args(DutyRelativeDateNotice.model_fields['effect'].annotation) if effect != 'unreadable']
    assert {'never', 'runs_out', 'damaged', 'advice_only'} <= {*every}
    healthy = notice('never', 'another rule')
    assert one_each([*map(notice, every), notice('unreadable'), healthy]) == [notice('unreadable'), healthy]


def lines(h, *names):
    one = person(h.seed['people'][0])
    made = {'block': limit(), 'none': limit(None, **WEEK), 'advice': {**limit(**WEEK, who=one), 'numbers': {'max': {'value': 3, 'level': 'medium'}}}}
    return with_blocks(IDENT, {}, [made[name] for name in names], START, 2)


# What is stored beside the lines: a switch as text, or a field that only a newer version may know.
BROKEN = {'damaged': {'on': 'true'}, 'unreadable': {'unknown_field': 1}, None: {}}
# (the day, the lines, how it is broken, what would be said): the first of them is.
STORED = [
    *((day, names, broken, (broken, *others)) for broken in ('unreadable', 'damaged') for day, names, others in (
        ('2027-03-01', ('block',), ('ran_out',)), ('2026-10-05', ('none',), ('no_number',)), ('2026-10-05', ('none', 'advice'), ('advice_only',)),
        ('2027-03-01', ('block', 'none', 'advice'), ('ran_out', 'advice_only')))),
    ('2027-03-01', ('block', 'none'), None, ('ran_out', 'no_number')), ('2027-03-01', ('block', 'none', 'advice'), None, ('ran_out', 'advice_only'))]


def pages(h, rota):
    """{page: the effects it says}."""
    home = [n for item in h.get('coordinator', '/api/home')['attention'] if item['key'] == 'rule_problems' for n in item['sample']]
    [listed] = [row for row in h.get('coordinator', '/api/workspaces')['workspaces'] if row['id'] == rota['id']]
    found = {'home': home, 'rules': h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices'], 'rota list': listed.get('rule_notices', []),
             'fix list': h.get('coordinator', f"/api/workspaces/{rota['id']}/fix-list")['rule_notices']}
    return {page: sorted(n['effect'] for n in notices) for page, notices in found.items()}


def put(h, names, broken=None):
    return store(h, {**rule(*lines(h, *names), ident=IDENT), **BROKEN[broken]})


@pytest.mark.parametrize('day,names,broken,each', STORED, ids=lambda value: '+'.join(map(str, value)) if isinstance(value, tuple) else str(value))
def test_every_page_says_one(h, today, monkeypatch, day, names, broken, each):  # noqa: F811
    today(day)
    put(h, names, broken)
    rota = h.workspace(start='2027-03-07' if day > '2027' else '2026-10-11', end='2027-03-14' if day > '2027' else '2026-10-18')
    assert pages(h, rota) == dict.fromkeys(('home', 'rules', 'rota list', 'fix list'), [each[0]])
    with monkeypatch.context() as patch, transaction(h.app.state.engine) as db:  # without the rule of one, each of them is there
        from apps.api.services.duty_relative import department_notices, independence
        patch.setattr(rule_numbers, 'one_each', lambda found: found)
        assert {n['effect'] for n in department_notices(db, h.seed['department_id'], independence.today(db, h.seed['department_id']))} == {*each}


@pytest.mark.parametrize('names,follows', [(('block', 'none'), 'no_number'), (('block', 'none', 'advice'), 'advice_only')])
def test_a_rota_after_the_end_hears_of_the_end_and_not_of_what_is_left(h, today, monkeypatch, names, follows):  # noqa: F811
    """Planned before the limit ends, for days after it."""
    today('2027-01-05')
    put(h, names)
    rota = h.workspace(start='2027-01-10', end='2027-01-17')
    assert pages(h, rota) == dict.fromkeys(('home', 'rules', 'rota list', 'fix list'), ['runs_out'])
    with monkeypatch.context() as patch, transaction(h.app.state.engine) as db:
        from apps.api.services.duty_relative import rota_notices
        patch.setattr(rule_numbers, 'one_each', lambda found: found)
        [found] = rota_notices(db, h.seed['department_id'], [db.get(m.Workspace, rota['id'])]).values()
        assert {n['effect'] for n in found} == {'runs_out', follows}


@pytest.mark.parametrize('effect,broken', [('damaged', {'overtime_duty_cap': '2'}), ('unreadable', {'unknown_field': 1})])
def test_a_broken_personal_limit_without_a_number_says_one_on_the_page_of_its_person(h, monkeypatch, effect, broken):
    ident = h.seed['people'][0]
    [line] = with_blocks(IDENT, {}, [limit(None, **WEEK)], START, 2)
    store_row(h, {'catalogue_id': IDENT, 'catalogue_version': 2, 'line': {key: value for key, value in line.items() if key != 'who'}, **broken}, m.SchedulingFact)

    def said():
        return sorted(n['effect'] for n in h.get('coordinator', f'/api/people/{ident}/scheduling-facts')['rule_notices'])
    assert said() == [effect]
    monkeypatch.setattr(rule_numbers, 'one_each', lambda found: found)
    assert said() == sorted([effect, 'no_number'])


def test_an_end_still_to_come_is_not_said_of_a_rule_that_cannot_be_read(h, today):  # noqa: F811
    today('2027-01-05')
    rota = h.workspace(start='2027-01-07', end='2027-01-14')
    for broken, said in ((None, ['runs_out']), ('damaged', ['damaged', 'runs_out']), ('unreadable', ['unreadable'])):
        ident = put(h, ('block',), broken)
        assert pages(h, rota) == dict.fromkeys(('home', 'rules', 'rota list', 'fix list'), said)
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Policy, ident)
            row.status, row.active = 'retired', False
