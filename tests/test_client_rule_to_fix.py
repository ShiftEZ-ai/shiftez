"""Rules › To fix (rule_to_fix.ts), run in the real client: issues that ask the same are one row, no issue is lost or shown
twice, an order of tightness is only claimed where there is one, and a choice for numbers that cannot be met changes
exactly those numbers or is not offered at all."""
import json

from .test_client_rule_line_note import _run_node


def run(client_modules, body, payload):
    return _run_node(client_modules, f"const F=await import({json.dumps((client_modules / 'rule_to_fix.js').as_uri())});" + body, payload)


def most(n, who='', where='', unit='/ week', pref=False):
    return {'asks': [{'text': f'≤ {n}', 'unit': unit, 'lo': None, 'hi': n, 'pref': pref}], 'who': who, 'where': where, 'when': '', 'lock': False}


def issue(i, kind, lines, rule='workload_limit', people=16):
    return {'id': f'x{i}', 'kind': kind, 'catalogue_id': rule, 'lines': list(range(len(lines))), 'line_ids': [f'l{i}-{n}' for n in range(len(lines))],
            'people': people, 'facts': {}, 'fixes': [], 'say': lines}


GROUPS = """
const groups=F.fixGroups(payload.issues,{kind:x=>x.kind,level:k=>['blocks','impossible','duplicate'].includes(k)?'must':'could',
  order:['duplicate','shadowed','both','nobody','impossible','blocks'],lines:x=>x.say});
console.log(JSON.stringify(groups.map(g=>({kind:g.kind,section:g.section,ids:g.issues.map(x=>x.id),places:g.places,people:F.peopleWords(g.issues)}))));"""


def test_the_same_question_at_many_places_is_one_row(client_modules):
    issues = [issue(n, 'both', [most(4, 'Resident', f'Clinic {n}'), most(5, 'Practice programme', f'Clinic {n}')]) for n in range(11)]
    issues.append(issue(11, 'both', [most(4, 'Resident', 'Clinic 1'), most(6, 'Practice programme', 'Clinic 1')], people=3))  # another number
    issues.append(issue(12, 'both', [most(4, 'Resident', 'Clinic 1'), most(5, 'Practice programme', 'Clinic 1')], rule='duty_spacing'))  # another rule
    issues.append(issue(13, 'both', [most(4, 'Resident', 'Clinic 1'), most(5, 'Practice programme', 'Clinic 1', pref=True)]))  # only preferred
    issues += [issue(14, 'nobody', [most(3, 'Cohort A')]), issue(15, 'nobody', [most(2, 'Cohort B')], rule='duty_spacing', people=None)]
    issues += [issue(16, 'impossible', [most(2)]), issue(17, 'impossible', [most(2)]), issue(18, 'a_new_kind', []), issue(19, 'shadowed', [most(8, 'Resident')])]
    got = run(client_modules, GROUPS, {'issues': issues})
    assert sorted(i for g in got for i in g['ids']) == sorted(x['id'] for x in issues)  # each issue once
    big = got[[len(g['ids']) for g in got].index(11)]
    assert big['kind'] == 'both' and big['places'] == [f'Clinic {n}' for n in range(11)] and big['people'] == '16 people'
    assert [len(g['ids']) for g in got if g['kind'] == 'both'] == [11, 1, 1, 1]
    # What must be fixed first; a kind this client does not know is still a row; what is fine as it is comes last.
    assert [g['section'] for g in got] == ['must', 'must', 'look', 'look', 'know', 'know', 'know', 'know', 'know']
    nobody = next(g for g in got if g['kind'] == 'nobody')
    assert len(nobody['ids']) == 2 and nobody['people'] == ''  # one of them does not say how many


def test_tightness_is_claimed_only_where_numbers_compare(client_modules):
    least = {**most(0), 'asks': [{'text': '≥ 20 h', 'unit': 'h', 'lo': 20, 'hi': None, 'pref': False}]}
    less = {**least, 'asks': [{**least['asks'][0], 'lo': 8}]}
    pairs = [[most(5), most(4)], [less, least], [most(5), least], [most(5), most(4, unit='/ month')], [most(5)], [most(4), most(4)]]
    assert run(client_modules, 'console.log(JSON.stringify(payload.map(F.tints)));', pairs) == [[5, 1], [5, 1], [0, 0], [0, 0], [0], [1, 1]]


def test_a_choice_changes_its_numbers_and_nothing_else_or_is_not_offered(client_modules):
    stored = {'a': {'numbers': {'min': {'value': 3, 'level': 'mandatory'}, 'target': {'value': 4, 'level': 'high'}}}, 'b': {'numbers': {'max': {'value': 2, 'level': 'mandatory'}}}}
    lower = {'kind': 'lower', 'recommended': False, 'ops': [], 'lines': [{'line_id': 'a', 'number': 'min', 'from': 3, 'to': 2}]}
    both = {**lower, 'kind': 'raise', 'lines': [{'line_id': 'b', 'number': 'max', 'from': 2, 'to': 3}, {'line_id': 'a', 'number': 'target', 'from': 4, 'to': 3}]}
    old, gone, none = {**lower, 'lines': [{**lower['lines'][0], 'from': 5}]}, {**lower, 'lines': [{**lower['lines'][0], 'line_id': 'z'}]}, {**lower, 'lines': []}
    got = run(client_modules, """const before=JSON.stringify(payload.stored),of=id=>payload.stored[id];
console.log(JSON.stringify({fixes:payload.fixes.map(f=>F.choiceFix(f,of)?.ops??null),words:payload.fixes.map(F.choiceWords),kept:JSON.stringify(payload.stored)===before}));""",
              {'stored': stored, 'fixes': [lower, both, old, gone, none]})
    assert got['fixes'][0] == [{'line_id': 'a', 'numbers': {'min': {'value': 2, 'level': 'mandatory'}, 'target': {'value': 4, 'level': 'high'}}}]
    assert got['fixes'][1] == [{'line_id': 'b', 'numbers': {'max': {'value': 3, 'level': 'mandatory'}}},
                               {'line_id': 'a', 'numbers': {'min': {'value': 3, 'level': 'mandatory'}, 'target': {'value': 3, 'level': 'high'}}}]
    assert got['fixes'][2:] == [None, None, None] and got['kept']
    assert got['words'][:2] == ['Lower 3 → 2', 'Raise 2 → 3 in 2 lines'] and got['words'][4] == 'Change a number…'
