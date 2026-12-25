"""The questions Rules answers (ask_words.ts, rule_answers.ts), run in the real client: a search reads as it is asked (night, nights,
"what are our rules about nights?") and never inside other words; a person's answer puts what must hold first, in the
line's own sentence with only the numbers that hold for them; a change sets apart exactly the words that differ; a
safety rule's lock says which lines it covers."""
import json

import pytest

from apps.api.services.rule_catalogue import _safety_reason
from packages.contracts import schemas as s
from packages.contracts.rule_catalogue import RULE_CATALOGUE_V2

from .test_client_rule_line_note import _run_node
from .test_client_rule_statements import NAMES, RANK, SCRIPT, any_of, n, tree


def answers(client_modules, body, payload=None):
    words, module = (json.dumps((client_modules / name).as_uri()) for name in ('ask_words.js', 'rule_answers.js'))
    return _run_node(client_modules, SCRIPT + f'const ask={{...await import({words}),...await import({module})}};\n' + body, {'names': NAMES, **(payload or {})})


@pytest.mark.parametrize(('query', 'text', 'found'), [
    ('nights', 'Night on-call: at most 3 people', True),
    ('night', 'Friday nights', True),
    ('What are our rules about nights?', 'Night on-call: at most 3 people', True),
    ('duty', 'at most 5 duties per week', True),
    ('duties', 'one duty a day', True),
    ('ENT', 'at most 4 patients in the department', False),
    ('ent', 'ENT: at least 1 person', True),
    ('5', 'at most 50 hours', False),
    ('5', 'at most 5 duties', True),
    ('resident ent', 'Resident: at most 4 duties per calendar week at ENT', True),
    ('resident ent', 'Resident: at most 4 duties per calendar week', False),
    ('rules', 'the rules of the house', True),
    ('#fast', 'only #fast people', True),
    ('weekend (', 'one weekend (Fri to Sun)', True),
])
def test_a_search_reads_the_question_as_it_is_asked(client_modules, query, text, found):
    got = answers(client_modules, 'console.log(JSON.stringify(ask.askMatcher(payload.q).all(payload.t)));', {'q': query, 't': text})
    assert got is found


def test_a_change_sets_apart_only_the_words_that_differ(client_modules):
    pairs = [['at most 5 duties a week at ENT', 'at most 3 duties a week at ENT'], ['same', 'same'],
             ['at most 5 duties', 'at most 5 duties at ENT'], ['Everyone: at most 5', 'Resident: at most 4']]
    got = answers(client_modules, "console.log(JSON.stringify(payload.pairs.map(([a,b])=>{const r=ask.changedWords(a,b);return r&&[a.slice(...r[0]),b.slice(...r[1])];})));", {'pairs': pairs})
    assert got == [['5', '3'], None, ['', 'at ENT'], ['Everyone: at most 5', 'Resident: at most 4']]


def test_every_always_mandatory_kind_is_told_as_something_that_must_hold(client_modules):
    kinds = sorted(s.ALWAYS_MANDATORY_KINDS)
    got = answers(client_modules, "console.log(JSON.stringify(payload.kinds.map(kind=>ask.personPart({kind,applies:true,severity:'mandatory'}))));", {'kinds': kinds})
    assert set(got) <= {'must', 'session'}, dict(zip(kinds, got))


def test_a_persons_answer_uses_the_lines_own_words_and_only_the_numbers_that_hold(client_modules):
    line = {'id': 'l1', 'who': RANK, 'numbers': {'min': n(1), 'max': n(4)}, 'measure': 'duties', 'period': {'kind': 'calendar_week'}}
    rule = {'kind': 'max_duties', 'maximum': 4, 'window': 'week'}
    base = {'policy_id': 'p1', 'name': 'Workload limit', 'severity': 'mandatory', 'applies': True, 'rule': rule, 'overridden_by': [], 'overrides': []}
    rules = [
        {**base, 'policy_id': 'p2', 'name': 'Preferred people', 'kind': 'allocation_preference', 'severity': 'advisory', 'rule': {'kind': 'allocation_preference', 'priority': 3}, 'why': 'its priority'},
        {**base, 'kind': 'max_duties', 'own_line': {'id': 'l1', 'line': 0, 'slot': 'max'}, 'why': 'Line 1 of this rule: its max'},
        {**base, 'policy_id': 'p3', 'name': 'Old hours', 'kind': 'max_hours', 'applies': False, 'rule': {'kind': 'max_hours', 'hours': 40, 'window': 'week'}, 'why': 'Replaced for this person by “New hours”'},
    ]
    got = answers(client_modules, r"""
const e={...entry('workload_limit'),rule:{id:'p1',status:'active',definition:{rule:{kind:'catalogue',id:'workload_limit',lines:[full(payload.line)],settings:{}}}},reach:{}};
const all=(root,test)=>{const out=[];const walk=x=>{for(const k of x.kids||[]){if(k.tagName&&test(k))out.push(k);walk(k);}};walk(root);return out;};
const show=entries=>{const root=ask.personRules(ctx,{name:'Ana Sá',rules:payload.rules,entries});return all(root,k=>(k.attrs.class||k.className||'').split(' ').includes('ra-part')).map(k=>k.textContent);};
console.log(JSON.stringify([show([e]),show(undefined)]));""", {'line': line, 'rules': rules})
    known, unread = got
    assert [part.split('.')[0] for part in known][0].startswith('Must hold for Ana Sá')
    assert 'Resident: at most 4 duties per calendar week' in known[0]
    assert 'at least 1' not in known[0] and 'between' not in known[0]  # its minimum holds for others, not for this person
    assert known[1].startswith('Order and fair share') and known[2].startswith('Replaced for them')
    assert 'New hours' in known[2]
    # Without the rule itself read, the server's own reason says which line it is.
    assert 'Line 1 of this rule: its max' in unread[0]


def test_rules_the_server_could_not_work_out_are_named_and_nothing_says_that_none_applies(client_modules):
    wish = {'policy_id': 'p2', 'name': 'Preferred people', 'kind': 'allocation_preference', 'severity': 'advisory', 'applies': True, 'overridden_by': [],
            'overrides': [], 'rule': {'kind': 'allocation_preference', 'priority': 3}, 'why': 'its priority'}
    got = answers(client_modules, """console.log(JSON.stringify([[[],[]],[[],['Clinic quota']],[payload.rules,[]],[payload.rules,['Clinic quota']]]
  .map(([rules,unsettled])=>ask.personRules(ctx,{name:'Ana Sá',rules,unsettled}).textContent)));""", {'rules': [wish]})
    nothing, nothing_known, some, some_known = got
    named, none, no_limit = '1 rule could not be worked out for this day: Clinic quota', 'No rules apply', 'No department rule sets a limit'
    assert none in nothing and named not in nothing
    assert named in nothing_known and none not in nothing_known
    assert no_limit in some and named not in some
    assert named in some_known and no_limit not in some_known and 'None of the rules worked out sets a limit' in some_known


def test_a_safety_rules_lock_says_which_lines_it_covers(client_modules):
    hard, wish = {'id': 'a', 'numbers': {'min': n(2)}}, {'id': 'b', 'numbers': {'target': n(3, 'medium')}, 'who': tree(any_of('category_ids', 'c-res'))}
    got = answers(client_modules, r"""
const e=entry('people_per_session');
console.log(JSON.stringify(payload.sets.map(ls=>{const b=ruleCatalogue.safetyMark(e,ls.map(full));return [b.textContent,b.attrs['aria-label'].split('. ')[0]];})));""", {
        'sets': [[hard], [hard, wish], [wish]],
        # As the server sends the entry: each slot of a safety kind with its reason.
        'numbers': {'people_per_session': {k: [{**slot, 'mandatory_reason': reason} if (reason := _safety_reason(slot)) else slot for slot in slots]
                                           for k, slots in next(e for e in RULE_CATALOGUE_V2 if e['id'] == 'people_per_session')['numbers'].items()}}})
    assert got == [['Safety', 'Safety · always mandatory'], ['1 line', 'Safety · 1 of 2 lines locked'], ['Safety · preferences only'] * 2]


def test_a_line_for_other_dates_is_not_listed_as_a_fault(client_modules):
    """Matching nobody today is a fault only when the line does not name its own dates; one that does is said apart."""
    dates = {'field': 'date', 'op': 'between', 'value': ['2027-01-04', '2027-01-10']}
    lines = [{'id': 'plain', 'who': tree(any_of('category_ids', 'c-res'))}, {'id': 'dated', 'where': tree(dates)},
             {'id': 'nested', 'where': tree({'match': 'any', 'conditions': [dates, any_of('service_ids', 's-1')]})},
             {'id': 'holiday', 'where': tree(any_of('date_set_ids', 'd-1'))},
             {'id': 'except', 'where': tree(any_of('date_set_ids', 'd-1', op='none'))}]  # covers today: a fault
    module = json.dumps((client_modules / 'rules_tree.js').as_uri())
    got = answers(client_modules, f'const rulesTree=await import({module});' + r"""
const on=(kind,...line_ids)=>rulesTree.onlyOtherDates({kind,line_ids},payload.lines);
console.log(JSON.stringify([on('nobody','plain'),on('nobody','dated'),on('nobody','nested'),on('nobody','holiday'),on('nobody','except'),on('nobody','dated','plain'),on('nobody','gone'),on('both','dated')]));""", {'lines': lines})
    assert got == [False, True, True, True, False, False, False, False]


def test_every_session_of_the_day_is_in_the_answer(client_modules):
    """The day's counts add up to the whole day; an answer the page does not know is one the check did not give, never
    dropped."""
    groups = ['free', 'rule', 'not_eligible', 'not_eligible', 'unavailable', 'assigned', None, 'something_new']
    got = answers(client_modules, 'console.log(JSON.stringify(ask.dayCounts(payload.groups.map(g=>g??undefined))));', {'groups': groups})
    assert [(x['group'], x['count']) for x in got] == [('free', 1), ('assigned', 1), ('rule', 1), ('unavailable', 1), ('not_eligible', 2), ('', 2)]
    assert sum(x['count'] for x in got) == len(groups)
    assert got[-1]['words'] == 'no answer'


def test_a_day_with_more_sessions_than_one_check_takes_speaks_only_of_those_checked(client_modules):
    got = answers(client_modules, "console.log(JSON.stringify([[0,200,40],[3,200,1],[0,9,0],[1,1,0]].map(x=>ask.dayVerdict('Sam Reeder','4 Jan 2027',...x))));", {})
    assert got == ['Sam Reeder can’t be put on any other of the 200 checked on 4 Jan 2027; 40 more are not checked.',
                   'Sam Reeder can work 3 of the 200 checked on 4 Jan 2027; 1 more is not checked.',
                   'Sam Reeder can’t be put on any other session on 4 Jan 2027.', 'Sam Reeder can work 1 of 1 session on 4 Jan 2027.']


def test_two_lines_that_read_alike_say_what_sets_them_apart(client_modules):
    """Same sentence, different settings: the settings are listed beside it. Same line twice: the second says so."""
    plain = {'id': 'a', 'numbers': {'min': n(1)}, 'note': 'first'}
    beside = {'id': 'b', 'numbers': {'min': n(1)}, 'settings': {'minimum_cover': {'credit_conditions': RANK, 'credit_minimum_others': 1}}}
    got = answers(client_modules, r"""
const lines=payload.lines.map(full),again=ruleCatalogue.repeatedLines(lines);
console.log(JSON.stringify(lines.map(l=>{const st=ruleCatalogue.lineStatement(ctx,entry('people_per_session'),l,names);
  return [ruleCatalogue.statementText(st,l,names),clientDom.el('p',{},ruleCatalogue.besideLine(st.facts,again.get(l.id))).textContent];})));""",
                  {'lines': [plain, beside, {**plain, 'id': 'c', 'note': 'again'}, {**plain, 'id': 'd', 'numbers': {'min': n(1, 'medium')}}]})
    assert {text for text, _ in got} == {'Every session: at least 1 person per session'}
    assert [facts for _, facts in got] == ['', 'Counts only alongside others: Rank is ResidentOthers needed on the duty: 1', 'Same as line 1', '']
