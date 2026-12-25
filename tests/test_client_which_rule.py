"""Which rule applies? and a person's week on the Rules page say of each number of a line whether it holds: an approved
exception can lift a line's minimum or maximum and leave its target. The server's own answer for such a line, and every other
mix of lifted numbers made from it, drawn by the compiled page in Node."""
from itertools import combinations
import json
import os
import subprocess

from apps.api import models as m
from apps.api.db import transaction
from .test_client_toast_save import FAKE_DOM
from .test_one_reach_answer import among, number, tree
from .test_rule_catalogue_api import approve, line, propose

FIRST, LAST, DAYS = '2026-10-04', '2026-10-11', 7
SLOTS = ('min', 'max', 'target')
BLOCK = {'measure': 'duties', 'period': {'kind': 'block', 'starts_on': FIRST, 'ends_on': LAST}}
PAGE = "import fs from 'node:fs';" + FAKE_DOM + r"""
for(const k of ['HTMLButtonElement','HTMLInputElement','HTMLSelectElement','HTMLTextAreaElement','HTMLDialogElement','HTMLDetailsElement','SVGElement'])globalThis[k]=N;
globalThis.window=globalThis;const t=new EventTarget();
window.addEventListener=t.addEventListener.bind(t);window.removeEventListener=t.removeEventListener.bind(t);window.dispatchEvent=t.dispatchEvent.bind(t);
Object.assign(N.prototype,{setCustomValidity(v){this.bad=v;},checkValidity(){return !this.bad;},reportValidity(){return !this.bad;},select(){},blur(){},showPopover(){},hidePopover(){},
  toggleAttribute(k,on){(on??!this.hasAttribute(k))?this.setAttribute(k,''):this.removeAttribute(k);},insertBefore(n,b){if(b)b.before(n);else this.append(n);return n;}});
const beside=(n,by)=>{const k=n.parentElement?.kids||[];return k[k.indexOf(n)+by]||null;};
Object.defineProperties(N.prototype,{validity:{get(){return {valid:!this.bad,badInput:false,valueMissing:false};}},options:{get(){return this.all().filter(k=>k.tagName==='OPTION');}},
  parentNode:{get(){return this.parentElement;}},previousSibling:{get(){return beside(this,-1);}},nextSibling:{get(){return beside(this,1);}}});
globalThis.getComputedStyle=()=>({overflowX:'visible',getPropertyValue:()=>''});globalThis.CSS={escape:String};globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};globalThis.sessionStorage=globalThis.localStorage;
const {client,entries,people,answers:given,line}=JSON.parse(fs.readFileSync(process.env.WHICH_RULE,'utf8'));
const answers=new Map(),held=new Map();   // a held read is answered when its release is called
globalThis.fetch=async path=>{const p=String(path);if(held.has(p))await new Promise(go=>held.set(p,go));const a=answers.get(p);
  return new Response(JSON.stringify(a??{}),{status:a?200:404,headers:{'Content-Type':'application/json'}});};
const load=n=>import(`${client}/${n}.js`);await load('wb_rules');
const [check,week,rc,dom,api,labels]=await Promise.all(['wb_rules_check','wb_rules_week','rule_catalogue','dom','api','person_label'].map(load));labels.useNames({person:id=>people.find(p=>p.id===id)});
const settle=async()=>{for(let i=0;i<8;i++)await new Promise(r=>setTimeout(r,0));};
const all=(n,f)=>[...(f(n)?[n]:[]),...n.children.flatMap(k=>all(k,f))],tag=t=>n=>n.tagName===t,cls=c=>n=>n.classList.contains(c);
dom.setWeekStart(6,'Etc/GMT-2');
const ctx={me:{roles:['coordinator'],identity_id:'i',department:{id:'d',display_settings:{}},organisation:{week_start:6,timezone:'Etc/GMT-2'}},
  catalogues:{people,policies:[],exceptions:[],services:[],categories:[],tags:[],programmes:[],memberships:[],assignment_types:[],recurring_series:[]},
  permits:()=>true,refresh:async()=>{},navigate(){}};
const shown=entries.entries.filter(e=>e.rule).map(e=>({e,lines:rc.linesOf(e).map(line=>({line})),hit:false}));
const list={all:entries.entries,names:{label:()=>'value',tag:()=>undefined},data:entries,on:e=>!!e.rule,groups:rows=>[{id:'g',name:'',rows}],totalChanges:()=>0,lines:rc.linesOf};
const desk={list:()=>list,current:()=>'',open(){},asked:()=>check.askedNow(),view:()=>({}),matched:()=>null,order:()=>null,findings:()=>[]};
const asks=(person,day,more)=>`/api/policies/applies?person_id=${encodeURIComponent(person)}&day=${day}&${more}`;
function panel(person,day){const p=check.whichRule(ctx,desk,()=>{},()=>{});body.replaceChildren(p.root);
  all(p.root,tag('SELECT'))[0].value=person;const d=all(p.root,tag('INPUT')).at(-1);d.value=day;d.setAttribute('value',day);p.start();return p;}
"""
MIXES = PAGE + r"""
const out={};
for(const [mix,{day,answer,days}] of Object.entries(given)){
  api.readAfresh();api.forgetReads(null);check.forgetAsked();week.forgetWeek();answers.clear();
  answers.set(asks(people[0].id,day,'partial=true'),answer);answers.set(asks(people[0].id,day,'days=7'),{days});
  const root=panel(people[0].id,day).root;await settle();
  const press=all(root,cls('wr-num'))[0],item=press.parentElement;
  const numbers=(n,off=false)=>n.tagName==='SMALL'?[]:n.tagName==='#TEXT'?[...n.textContent.matchAll(/\d+/g)].map(m=>[Number(m[0]),off]):n.childNodes.flatMap(k=>numbers(k,off||n.tagName==='S'));
  const mark=check.askedNow()?.lines.get(line)??null;
  const map=week.weekMap({...ctx,catalogues:{...ctx.catalogues,people:people.slice(0,1)}},desk,shown);body.replaceChildren(map);
  const button=all(map,n=>n.tagName==='BUTTON'&&n.textContent==='A person')[0];button.click();await settle();
  out[mix]={rows:all(root,cls('wr-num')).map(n=>numbers(n)),blank:/↰/.test(root.textContent),numbers:Object.fromEntries(numbers(press)),said:press.getAttribute('aria-label'),strengths:all(item,cls('rc-level')).map(n=>n.textContent),
    struckStrengths:all(item,tag('S')).flatMap(n=>all(n,cls('rc-level'))).length,exception:/Approved exception/.test(item.textContent),mark,
    week:all(map,cls('wr-item')).filter(n=>n.textContent.startsWith('Workload limit')).map(n=>all(n,cls('wr-item-count'))[0].textContent)};
}
console.log(JSON.stringify(out));process.exit(0);
"""
LATE = PAGE + r"""
const [day]=Object.values(given).map(x=>x.day),answer=(who)=>({rules:[{policy_id:'p',name:who,kind:'max_duties',severity:'mandatory',applies:true,rule:{kind:'max_duties',maximum:3,window:'day'},own_line:{id:'line of '+who,line:0,slot:'max'},overridden_by:null,why:''}],incomplete:[]});
const [a,b]=people.map(p=>asks(p.id,day,'partial=true'));answers.set(a,answer('first'));answers.set(b,answer('second'));held.set(a,null);
const now=()=>{const x=check.askedNow();return x&&[x.name,...x.lines.keys()];},out=[];
panel(people[0].id,day);await settle();out.push(now());          // the first person's answer is still on its way
panel(people[1].id,day);await settle();out.push(now());          // drawn again: somebody else is asked about and answered
held.get(a)();await settle();out.push(now());                    // the first answer comes late
api.readAfresh();api.forgetReads(null);held.set(b,null);panel(people[1].id,day);await settle();check.forgetAsked();held.get(b)();await settle();out.push(now());   // signed out meanwhile
console.log(JSON.stringify(out));process.exit(0);
"""


def drawn(client_modules, script, tmp_path, **facts):
    given = tmp_path/f'given-{len(list(tmp_path.glob("given-*")))}.json'
    given.write_text(json.dumps({'client': client_modules.as_uri(), **facts}), encoding='utf-8')
    ran = subprocess.run(['node', '--input-type=module', '-'], input=script, capture_output=True, text=True, timeout=30, env={**os.environ, 'WHICH_RULE': str(given)})
    assert not ran.returncode, ran.stderr[-1500:]
    return json.loads(ran.stdout)


def limited(h, lines, *people):
    """One Workload limit with these lines, and for each of these people an approved exception for all of its days."""
    limit = approve(h, propose(h, 'workload_limit', lines, catalogue_version=2, acknowledged=[row['id'] for row in lines])['record'])
    with transaction(h.app.state.engine, write=True) as db:  # a rule converted from an older one can allow exceptions
        stored = db.get(m.Policy, limit['id'])
        stored.definition = {**stored.definition, 'exception_allowed': True}
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    for person in people:
        asked = h.command('coordinator', 'exception.create', {'policy_id': limit['id'], 'person_id': person, 'starts_on': FIRST, 'ends_on': LAST, 'reason': 'Synthetic exception'})['record']
        h.command('approver', 'exception.approve', {'reason': 'Synthetic exception'}, asked['id'], asked['revision'])
    return limit['id'], {**h.get('coordinator', '/api/rules/catalogue?version=2&include_hidden=true'), 'day': FIRST}


def said_of(h, person, policy_id):
    """The server's answer of this rule for the person: on the first day, and for each day of the week."""
    path = f'/api/policies/applies?person_id={person}&day={FIRST}'
    rows = [said for said in h.get('coordinator', path + '&partial=true')['rules'] if said['policy_id'] == policy_id]
    return rows, h.get('coordinator', f'{path}&days={DAYS}')['days']


def one_line(h):
    """One line, 1 to 4 duties with a target of 2, and an approved exception for all of its days: the server's answers."""
    person, row = h.seed['people'][0], line(numbers={'min': number(1), 'target': number(2, 'high'), 'max': number(4)}, **BLOCK)
    policy_id, entries = limited(h, [row], person)
    rows, days = said_of(h, person, policy_id)
    assert {said['own_line']['id'] for said in rows} == {row['id']}
    return person, entries, rows, days


def each_slot(rows):
    """The line's answer with one row for each of its numbers, as when their strengths differ."""
    out = {}
    for row in rows:
        rule = row['rule']
        for slot in row['own_line']['slot'].split('+'):
            comparison, amount = {'min': ('minimum', rule['amount']), 'max': ('maximum', rule.get('maximum_amount') or rule['amount']), 'target': ('target', rule['amount'])}[slot]
            bare = {key: value for key, value in rule.items() if key not in ('maximum_amount', 'target_amount', 'target_strength')}
            out[slot] = {**row, 'rule': {**bare, 'comparison': comparison, 'amount': amount}, 'own_line': {**row['own_line'], 'slot': slot}}
    return out


def test_each_number_of_a_line_is_struck_out_when_an_exception_lifts_it_and_only_then(h, client_modules, tmp_path):
    person, entries, rows, days = one_line(h)
    line_id, amounts = rows[0]['own_line']['id'], {'min': 1, 'max': 4, 'target': 2}
    whole = {**next(row['exception'] for row in rows if row.get('exception')), 'whole': True}
    # What the server says of this line: the exception lifts its limits, never its target.
    by_server = {slot for row in rows if row.get('exception', {}).get('whole') for slot in row['own_line']['slot'].split('+')}
    assert by_server == {'min', 'max'} and {slot for row in rows for slot in row['own_line']['slot'].split('+')} == set(SLOTS)
    slots, answers = each_slot(rows), {'server': {'day': FIRST, 'answer': {'rules': rows, 'incomplete': []}, 'days': days}}
    lifted = {'server': by_server}
    for mix in (set(some) for n in range(4) for some in combinations(SLOTS, n)):
        name = '+'.join(slot for slot in SLOTS if slot in mix) or 'none'
        lifted[name] = mix
        said = [{**{key: value for key, value in slots[slot].items() if key != 'exception'}, **({'exception': whole} if slot in mix else {})} for slot in SLOTS]
        in_week = [{'policy_id': rows[0]['policy_id'], 'line_id': line_id, 'state': 'holds', **({'lifted': True} if slot in mix else {})} for slot in SLOTS]
        answers[name] = {'day': FIRST, 'answer': {'rules': said, 'incomplete': []}, 'days': [{**day, 'lines': in_week} for day in days]}
    seen = drawn(client_modules, MIXES, tmp_path, entries=entries, people=[{'id': person, 'display_name': 'Person 1', 'revision': 1, 'active': True}], answers=answers, line=line_id)
    assert list(seen) == list(lifted) and len(seen) == 9
    for name, mix in lifted.items():
        page, holds = seen[name], set(SLOTS) - mix
        assert page['numbers'] == {str(amounts[slot]): slot in mix for slot in SLOTS}, (name, page)
        # A strength stands beside what holds, and only there.
        assert ('Mandatory' in page['strengths']) == bool(holds & {'min', 'max'}), (name, page)
        assert any(word != 'Mandatory' for word in page['strengths']) == ('target' in holds), (name, page)
        assert not page['struckStrengths'] and page['exception'] == bool(mix), (name, page)
        # Read aloud, a struck number is said to be lifted.
        assert ('(lifted)' in page['said']) == bool(mix), (name, page)
        # The card's mark and the week: the line is theirs while one of its numbers holds.
        assert page['mark'] == ('wins' if holds else None) and page['week'] == (['1'] if holds else []), (name, page)


def test_a_number_from_a_broader_line_is_said_by_the_line_that_gives_it(h, client_modules, tmp_path):
    """A line that sets only a target, or only a maximum, takes the rest from everyone's line. An exception lifts minimum and
    maximum wherever they come from, and leaves a target: each is said by the line that sets it. Without an exception the same
    holds for a number that another line of their own replaces."""
    aims, longer, both = h.seed['people'][:3]
    lines = [line(numbers={'min': number(1), 'target': number(2, 'high'), 'max': number(4)}, **BLOCK),
             line(numbers={'target': number(3, 'high')}, who=tree(among('person_ids', aims)), **BLOCK),
             line(numbers={'max': number(5)}, who=tree(among('person_ids', longer)), **BLOCK),
             line(numbers={'min': number(2)}, who=tree(among('person_ids', both)), **BLOCK),
             line(numbers={'max': number(6)}, who=tree(among('person_ids', both)), **BLOCK)]
    policy_id, entries = limited(h, lines, aims, longer)
    expected = {aims: [[[1, True], [4, True]], [[3, False]]], longer: [[[1, True], [2, False]], [[5, True]]], both: [[[2, False]], [[2, False]], [[6, False]]]}

    def shown(person, answer):
        said, days = answer
        return drawn(client_modules, MIXES, tmp_path, entries=entries, people=[{'id': person, 'display_name': 'Person', 'revision': 1, 'active': True}],
                     answers={'server': {'day': FIRST, 'answer': {'rules': said, 'incomplete': []}, 'days': days}}, line=lines[0]['id'])['server']
    for person, rows in expected.items():
        seen = shown(person, said_of(h, person, policy_id))
        assert sorted(seen['rows']) == sorted(rows) and not seen['blank'], (person, seen)
    # With nothing lifted, a line still says the numbers it takes from the broader one.
    said, days = said_of(h, aims, policy_id)
    seen = shown(aims, ([{key: value for key, value in row.items() if key != 'exception'} for row in said], days))
    assert sorted(seen['rows']) == [[[1, False], [4, False]], [[1, False], [4, False], [3, False]]] and seen['blank'], seen


def test_an_older_answer_that_comes_late_changes_neither_whom_the_cards_name_nor_their_mark(client_modules, tmp_path):
    people = [{'id': f'person-{n}', 'display_name': f'Person {n}', 'revision': 1, 'active': True} for n in (1, 2)]
    seen = drawn(client_modules, LATE, tmp_path, entries={'entries': [], 'day': FIRST}, people=people, answers={'day': {'day': FIRST}}, line='')
    assert seen == [None, ['Person 2', 'line of second'], ['Person 2', 'line of second'], None]
