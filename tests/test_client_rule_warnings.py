"""What the server says about a rule's lines (rule_warnings.ts and where the Rules pages use it), run in the real client:
lines no session can meet together, the field a refusal is about, the days a reach counted, and dates relative to the duty,
each with the field absent too, for a server that does not send it."""
import json

from .test_client_rule_answers import answers
from .test_client_rule_line_note import _run_node
from .test_client_rule_statements import NIGHT, RANK, n

PAIR = {'kind': 'cannot_be_met', 'lines': [0, 1], 'line_ids': ['l-min', 'l-max'], 'need': 3, 'limit': 2,
        'message': 'Lines 1 and 2 cannot both be met: line 1 needs at least 3 people, and line 2 allows at most 2 people. Change one of them.'}


def warnings(client_modules, body, payload):
    module = json.dumps((client_modules / 'rule_warnings.js').as_uri())
    return _run_node(client_modules, f'const w=await import({module});\n' + body, payload)


def test_a_pair_no_session_can_meet_is_found_from_either_line(client_modules):
    got = warnings(client_modules, """
const xs=w.impossibleRules({impossible:[payload.pair]},null,()=>'people_per_session');
console.log(JSON.stringify([['l-min','l-max','l-other'].map(id=>w.impossibleFor(xs,id).length),xs[0].catalogue_id,w.impossibleWords(xs[0].kind).title,
  w.impossibleRules({},null,()=>'x'),w.impossibleRules({},{never_matches:[{rule_id:'p1',line_id:'l9',line_ref:4,sentence:'Line 4 can never apply'}]},()=>'x').map(x=>[x.kind,x.lines,x.line_ids]),
  w.otherConflicts([{line_ids:['l-max','l-min']},{line_ids:['a','b']}],xs).length,w.otherConflicts([{line_ids:['l-max','l-min']}],[]).length,[{impossible:[]},{},null].map(w.saysImpossible)]));""", {'pair': {**PAIR, 'rule_id': 'p1'}})
    assert got == [[1, 1, 0], 'people_per_session', 'These lines cannot both be met', [], [['never_matches', [3], ['l9']]], 1, 1, [True, False, False]]


def test_a_refusal_points_at_its_line_and_field(client_modules):
    lines = [{'id': 'a'}, {'id': 'b'}]
    cases = [[{'field': 'rule.catalogue.lines.1.numbers.max', 'message': 'Line 2: change the maximum'}], [{'field': 'lines.0.who', 'lines': [0], 'line_ids': ['b'], 'message': 'Who names a rank'}],
             [{'field': 'definition.rule', 'message': 'no line'}], [{'lines': [0], 'line_ids': ['b'], 'message': 'same line'}], [{'field': 'lines.7.numbers.min', 'message': 'gone'}], None, 'not a list']
    got = warnings(client_modules, 'console.log(JSON.stringify(payload.cases.map(d=>{const at=w.refusedAt(d,payload.lines);return at&&[at.lineId,at.part,at.message];})));', {'cases': cases, 'lines': lines})
    # The id says which line it is when the path was counted on another list; with neither, nothing is guessed.
    assert got == [['b', 'numbers.max', 'Line 2: change the maximum'], ['b', 'who', 'Who names a rank'], None, ['b', '', 'same line'], None, None, None]
    issues = [{'field': 'rule.catalogue.lines.1.numbers.max', 'message': 'too high'}, {'field': 'lines.1.settings', 'code': 'SUPERVISION_READ_ONLY', 'message': 'read-only'}, {'field': 'lines.0.where', 'message': 'other line'}]
    parts = warnings(client_modules, 'console.log(JSON.stringify(w.issuesByPart(payload.issues,1)));', {'issues': issues})
    assert parts == [{'part': 'numbers.max', 'message': 'too high'}, {'part': 'settings', 'message': 'read-only'}]


def test_the_days_a_reach_counted_are_said_when_they_are_not_today(client_modules):
    answers_ = [{'starts_on': '2026-12-22', 'ends_on': '2026-12-23'}, {'starts_on': '2027-01-04', 'ends_on': '2027-01-05'}, {'starts_on': '2026-12-20', 'ends_on': '2026-12-27'}, {}, None]
    got = warnings(client_modules, """
const last=e=>new Date(Date.parse(e+'T12:00:00Z')-86400000).toISOString().slice(0,10);
console.log(JSON.stringify(payload.answers.map(r=>w.countedDays(r,'2026-12-22',d=>d,last))));""", {'answers': answers_})
    assert got == ['', 'on 2027-01-04', '2026-12-20 – 2026-12-26', '', '']


def test_a_stored_date_relative_to_the_duty_is_recognised_and_still_reads(client_modules):
    conditions = json.dumps((client_modules / 'conditions.js').as_uri())
    tree = {'match': 'all', 'conditions': [{'field': 'date', 'op': 'within', 'values': [], 'value': {'kind': 'relative', 'token': 'duty_week'}}]}
    today = {'match': 'all', 'conditions': [{'field': 'date', 'op': 'is', 'values': [], 'value': '2027-01-04'}]}
    got = _run_node(client_modules, f'const c=await import({conditions});console.log(JSON.stringify([c.dutyDated(payload.tree),c.dutyDated([null,payload.today]),c.conditionsText(payload.tree,(f,v)=>v)]));', {'tree': tree, 'today': today})
    assert got[:2] == [True, False] and "duty's week" in got[2]


def test_a_preference_belongs_to_its_line_not_to_the_safety_rule_beside_it(client_modules):
    """Rest between duties: "avoid within 3 days" is only preferred and says so on its own line; the rest line stays locked."""
    avoid = {'id': 'avoid', 'who': RANK, 'numbers': {'apply': n(level='high')}, 'settings': {'shift_succession': {'mode': 'avoid', 'from_type_ids': ['t-night'], 'to_type_ids': ['t-night'], 'within_days': 3}}}
    got = answers(client_modules, r"""
const e=entry('duty_spacing');e.numbers=payload.numbers;const ls=[payload.rest,payload.avoid].map(full);
console.log(JSON.stringify([ls.map(l=>ruleCatalogue.lockedLine(e,l)),ls.map(l=>ruleCatalogue.lineStatement(ctx,e,l,names).levels.map(x=>x.level)),ruleCatalogue.safetyWords(e,ls).text]));""", {
        'rest': {'id': 'rest', 'numbers': {'min': n(11)}, 'where': NIGHT}, 'avoid': avoid, 'numbers': slots('duty_spacing')})
    assert got == [[True, False], [['mandatory'], ['high']], 'Safety · 1 of 2 lines locked']


def slots(entry_id):
    from apps.api.services.rule_catalogue import _safety_reason
    from packages.contracts.rule_catalogue import RULE_CATALOGUE_V2
    entry = next(e for e in RULE_CATALOGUE_V2 if e['id'] == entry_id)
    return {k: [{**slot, 'mandatory_reason': reason} if (reason := _safety_reason(slot)) else slot for slot in xs] for k, xs in entry['numbers'].items()}
