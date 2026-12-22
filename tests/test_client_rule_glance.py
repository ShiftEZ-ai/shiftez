"""A rule's row on the Rules list (rule_glance.ts), run in the real client: the number for everyone, the first groups with a
number of their own, and a count of every line those do not tell. It never makes up a usual limit, never draws a preference
as a must, and never shows a chip that says less than its line does."""
import json

from .test_client_rule_line_note import _run_node
from .test_client_rule_statements import NAMES, NIGHT, RANK, SCRIPT, any_of, n, tree

ENT = tree(any_of('service_ids', 's-ent'))
NURSE = tree(any_of('category_ids', 'c-nur'))


def glance(client_modules, entry, lines, shown=2, idle=(), people=None):
    """[limit, unit, preferred], the drawn chips, and what is counted beside them."""
    glance_js = json.dumps((client_modules / 'rule_glance.js').as_uri())
    lines = [{'id': f'l{i}', **line} for i, line in enumerate(lines)]
    return _run_node(client_modules, SCRIPT + f'const G=await import({glance_js});' + r"""
const e=entry(payload.entry),told=l=>ruleCatalogue.lineStatement(ctx,e,l,names);
const ls=payload.lines.map(full).map(l=>G.glanceLine(ruleCatalogue,e,l,told(l),told(G.plainLine(l)),names,{},'2026-12-22'));
const g=G.glanceOf(ls,l=>!payload.idle.includes(l.id),l=>payload.people[l.id]||0),drawn=g.chips.slice(0,payload.shown);
console.log(JSON.stringify({main:g.main&&[g.main.text,g.main.unit.trim(),g.main.pref],chips:drawn.map(c=>[c.label,c.text,c.pref]),rest:G.beyond(g,payload.shown,ls.length),
  told:new Set([...g.mainLines,...drawn.flatMap(c=>c.lines)].map(x=>x.line.id)).size,says:G.glanceSays(g,ls.length),text:clientDom.el('p',{},...G.glanceNodes(ruleCatalogue,g,ls.length)).textContent}));""",
                     {'names': NAMES, 'entry': entry, 'lines': lines, 'shown': shown, 'idle': list(idle), 'people': people or {}})


def test_the_limit_for_everyone_then_the_groups_that_differ(client_modules):
    got = glance(client_modules, 'people_per_session', [
        {'numbers': {'min': n(1)}}, {'numbers': {'max': n(3)}}, {'numbers': {'max': n(6)}, 'where': ENT},
        {'numbers': {'target': n(2, 'medium')}, 'where': NIGHT}, {'numbers': {'max': n(9)}, 'where': tree(any_of('service_ids', 's-ped'))}])
    assert got['main'] == ['1–3', '', False]  # a fewest and a most for everyone are one limit
    assert got['chips'] == [['ENT', '≤ 6', False], ['Paediatrics', '≤ 9', False]] and got['rest'] == 1  # musts first; the preference is counted
    assert 'Every session: at least 1 person per session' in got['says']  # the sentence, in the row's accessible name


def test_no_usual_limit_is_made_up(client_modules):
    """Groups' numbers with none for everyone, two different numbers for everyone, or words: the limit stays empty."""
    groups = glance(client_modules, 'days_in_a_row', [{'numbers': {'max': n(4)}, 'who': RANK}, {'numbers': {'max': n(6)}, 'who': NURSE}])
    assert groups['main'] is None and groups['chips'] == [['Resident', '≤ 4', False], ['Nurse', '≤ 6', False]]
    two = glance(client_modules, 'duty_spacing', [{'numbers': {'min': n(9)}}, {'numbers': {'min': n(12)}}])
    assert two['main'] is None and two['chips'] == [] and two['text'] == '2 lines'
    # A start date behind it is no condition; one ahead, or an end, is.
    begun, ahead, ending = (glance(client_modules, 'days_in_a_row', [{'numbers': {'max': n(5)}, **dates}]) for dates in (
        {'starts_on': '2026-10-03'}, {'starts_on': '2027-01-03'}, {'starts_on': '2026-10-03', 'ends_on': '2027-02-01'}))
    assert begun['main'] == ['≤ 5', '', False] and ahead['main'] is None and ending['main'] is None
    # As the server stores a monthly count: that it starts again each month is what "per month" says.
    monthly = glance(client_modules, 'workload_limit', [{'numbers': {'max': n(16)}, 'measure': 'duties', 'period': {'kind': 'calendar_month'}, 'starts_on': '2026-10-03',
                                                         'settings': {'block_quota': {'window_alignment': 'calendar_month', 'repeat': True}}}])
    assert monthly['main'] == ['≤ 16', '/ month', False]
    words = glance(client_modules, 'absence_closure', [{'numbers': {'apply': n()}}])
    assert words['main'] is None and words['text'] == '1 line'
    # A number with a setting it does not tell is not the usual limit either.
    extra = glance(client_modules, 'people_per_session', [{'numbers': {'max': n(3)}, 'settings': {'maximum_participants': {'overflow_maximum': 2}}}])
    assert extra['main'] is None and extra['rest'] == 1


def test_a_chip_never_says_less_than_its_line(client_modules):
    """Several groups, a line that asks two things, more settings: counted, not cut short to one group and one number."""
    got = glance(client_modules, 'people_per_session', [
        {'numbers': {'max': n(4)}, 'where': tree(any_of('service_ids', 's-ent', 's-ped'))},
        {'numbers': {'min': n(1), 'target': n(2, 'low')}, 'where': NIGHT},
        {'numbers': {'min': n(2)}, 'where': ENT, 'settings': {'minimum_cover': {'credit_conditions': RANK, 'credit_minimum_others': 1}}}])
    assert got['chips'] == [] and got['rest'] == 3


def test_a_preference_is_not_drawn_as_a_must_and_every_line_is_counted(client_modules):
    lines = [{'numbers': {'max': n(5)}}, {'numbers': {'max': n(5)}, 'who': RANK}, {'numbers': {'max': n(4, 'high')}, 'who': NURSE},
             {'numbers': {'max': n(2)}, 'who': tree(any_of('category_ids', 'c-int'))}, {'numbers': {'max': n(3)}, 'who': tree(any_of('category_ids', 'c-con'))}]
    for shown in (0, 1, 2):
        got = glance(client_modules, 'days_in_a_row', lines, shown, idle=['l3'])
        assert got['told'] + got['rest'] == len(lines)
    # The same number as everyone's says nothing new; one that does not hold today is only counted.
    assert got['chips'] == [['Consultant', '≤ 3', False], ['Nurse', '≤ 4', True]] and got['rest'] == 2
    only_wish = glance(client_modules, 'days_in_a_row', [{'numbers': {'max': n(5, 'medium')}}])
    assert only_wish['main'] == ['≤ 5', '', True]


def test_a_chip_says_who_where_and_when_or_is_counted(client_modules):
    """"ENT ≤ 6" for a line that holds on Mondays only would be a limit the rule does not set."""
    monday, evening = {'weekdays': [0]}, {'start_time': '16:00', 'end_time': '20:00'}
    got = glance(client_modules, 'people_per_session', [
        {'numbers': {'max': n(6)}, 'where': ENT, **monday}, {'numbers': {'max': n(3)}, 'who': RANK, 'where': NIGHT},
        {'numbers': {'max': n(2)}, 'where': ENT, 'who': RANK, **monday, **evening}, {'numbers': {'max': n(9)}, 'where': tree(any_of('service_ids', 's-ent', op='none'))},
        {'numbers': {'max': n(8)}, **monday}], shown=9)
    assert got['main'] is None
    assert sorted(got['chips']) == sorted([['Mon', '≤ 8', False], ['ENT · Mon', '≤ 6', False], ['Night on-call · Resident', '≤ 3', False]])
    assert got['rest'] == 2
    # A name is a name, whatever is in it: brackets or "or" in one never read as several.
    got = glance(client_modules, 'days_in_a_row', [{'numbers': {'max': n(3)}, 'who': tree(any_of('person_ids', 'p-odd'))}])
    assert got['chips'] == [['Kit (test) or Kay', '≤ 3', False]] and 'Kit (test) or Kay: at most 3' in got['says']
    # A handover's number is about its own clinic and duties, which only its sentence says.
    handover = glance(client_modules, 'handover_overlap', [{'numbers': {'min': n(15)}, 'settings': {'handover_overlap': {
        'service_id': 's-ent', 'from_type_id': 't-day', 'from_start': '08:00', 'to_type_id': 't-night', 'to_start': '20:00'}}}])
    assert handover['main'] is None and handover['text'] == '1 line'


def test_the_two_chips_are_the_limits_that_matter_to_the_most_people(client_modules):
    """What must hold before what is only preferred, then the most people; the rest is counted."""
    lines = [{'numbers': {'max': n(value, level)}, 'who': tree(any_of('category_ids', rank))} for value, level, rank in (
        (7, 'high', 'c-con'), (3, 'mandatory', 'c-res'), (5, 'mandatory', 'c-nur'), (4, 'mandatory', 'c-int'))]
    got = glance(client_modules, 'days_in_a_row', lines, people={'l0': 90, 'l1': 4, 'l2': 40, 'l3': 12})
    assert got['chips'] == [['Nurse', '≤ 5', False], ['Intern', '≤ 4', False]] and got['rest'] == 2


def test_the_usual_limit_is_the_first_chip_and_says_whom_it_is_for(client_modules):
    """One place to look: everyone's number, then the groups; a rule about sessions says "Every session"."""
    people = glance(client_modules, 'days_in_a_row', [{'numbers': {'max': n(6)}}, {'numbers': {'max': n(4)}, 'who': RANK}])
    assert people['text'] == 'Everyone≤ 6Resident≤ 4' and people['says'].startswith('Usual limit: Everyone: at most 6 days in a row (must hold). Resident: ')
    sessions = glance(client_modules, 'people_per_session', [{'numbers': {'min': n(1)}}, {'numbers': {'min': n(2)}, 'where': tree(any_of('service_ids', 's-ent', 's-ped'))}])
    assert sessions['text'] == 'Every session≥ 1+1' and sessions['says'].startswith('Usual limit: Every session: ')
    none = glance(client_modules, 'days_in_a_row', [{'numbers': {'max': n(4)}, 'who': RANK}])
    assert none['text'] == 'Resident≤ 4' and 'Usual limit' not in none['says']
