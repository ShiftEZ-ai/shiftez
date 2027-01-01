"""Somebody else changed the very session that is being edited: what was typed and what the rota has now stand side by side,
one line for each thing they changed, and the person decides (duty_choice.ts)."""
import json

import pytest

from tests.test_client_draft_move import run_node
from tests.test_client_duty_now import form

COMPARE = r"""
globalThis.window=Object.assign(globalThis.window||new EventTarget(),{setTimeout,clearTimeout});
const {compareSessions}=await import(PLANNER_WEEK.replace('planner_week','duty_choice'));
const {DUTY_FIELDS}=await import(PLANNER_WEEK.replace('planner_week','duty_now'));
const list=(...names)=>names.map(n=>({id:n,name:'Name '+n,display_name:'Person '+n}));
const here={me:{organisation:{timezone:'UTC'}},catalogues:{people:list('p1','p2','p3'),locations:list('l1','l2','l3'),services:list('c1','c2'),
  assignment_types:[{id:'t1',name:'Name t1',definition:{fields:[{key:'room',label:'Room'},{key:'late',label:'Late'}]}},{id:'t2',name:'Name t2'}]}};
const start='2026-10-05T08:00:00Z',end='2026-10-05T12:00:00Z';
const p=(id,more={})=>({id:'a-'+id,revision:1,person_id:id,start,end,participation:'staff',...more});
const was={id:'s1',revision:3,start,end,assignment_type_id:'t1',location_id:'l1',service_ids:['c1'],attributes:{room:'1'},participants:[p('p1'),p('p2')]};
// Whoever is on it for the whole session stays so when its times change, as in the form and on the server.
const next=change=>{const s={...was,...change};return change.participants?s:{...s,participants:s.participants.map(x=>({...x,start:s.start,end:s.end}))};};
const cmp=(mine,now)=>compareSessions(here,was,next(mine),next(now));
const pick=s=>Object.fromEntries(Object.keys(DUTY_FIELDS).map(k=>[k,DUTY_FIELDS[k].read(s)]));
const out={};
"""


def compare(client_modules, body):
    return run_node(client_modules, COMPARE + body + "\nconsole.log(JSON.stringify(out));process.exit(0);\n")


def test_only_what_they_changed_is_asked_and_only_what_both_changed_is_left_open(client_modules):
    got = compare(client_modules, r"""
const c=cmp({location_id:'l2',end:'2026-10-05T13:00:00Z'},{location_id:'l3',assignment_type_id:'t2'});
out.lines=c.differences;out.kept=c.kept;
const same=cmp({location_id:'l2'},{location_id:'l2'});
out.end=[['2026-10-05T13:00:00Z','2026-10-05T14:00:00Z'],['2026-10-05T13:00:00Z','2026-10-06T01:00:00Z']].map(([a,b])=>cmp({end:a},{end:b}).differences[0]).map(d=>[d.yours,d.now]);out.same=[same.differences,same.kept];
""")
    assert got['lines'] == [
        {'key': 'assignment_type_id', 'label': 'Duty type', 'yours': 'Name t1', 'now': 'Name t2', 'both': False},
        {'key': 'location_id', 'label': 'Location', 'yours': 'Name l2', 'now': 'Name l3', 'both': True}]
    assert got['kept'] == ['End']
    assert got['end'] == [['13:00', '14:00'], ['5 Oct 2026, 13:00', '6 Oct 2026, 01:00']], 'the day is said only where it differs'
    assert got['same'] == [[], []], 'both typed the same: nothing to ask'


VALUES = {
    'start': ('2026-10-05T07:00:00Z', '2026-10-05T07:30:00Z'), 'end': ('2026-10-05T13:00:00Z', '2026-10-05T14:00:00Z'),
    'assignment_type_id': ('t2', 't3'), 'location_id': ('l2', 'l3'), 'service_ids': (['c2'], ['c1', 'c2']),
    'attributes': ({'room': '2'}, {'room': '3'}),
}


@pytest.mark.parametrize('field', VALUES)
def test_each_field_goes_on_with_the_side_that_was_chosen(client_modules, field):
    mine, now = VALUES[field]
    got = compare(client_modules, f"const f='{field}',mine={json.dumps(mine)},now={json.dumps(now)};" + r"""
const c=cmp({[f]:mine},{[f]:now}),key=c.differences[0].key;
out.lines=c.differences.map(d=>[d.key,d.both]);
out.yours=c.merged(new Map([[key,'yours']]))[f];out.now=c.merged(new Map([[key,'now']]))[f];
// Nobody else touched it: what was typed goes on without a question.
out.typed=cmp({[f]:mine},{}).merged(new Map())[f];out.theirs=cmp({},{[f]:now}).merged(new Map())[f];
""")
    assert got['lines'] == [['attributes.room' if field == 'attributes' else field, True]]
    assert (got['yours'], got['now'], got['typed'], got['theirs']) == (mine, now, mine, now)


def test_people_are_compared_one_by_one(client_modules):
    got = compare(client_modules, r"""
// Typed: p2 becomes a trainee under p1. They: p1 off, p3 on, p2 kept assigned.
const c=cmp({participants:[p('p1'),p('p2',{participation:'trainee',supervisor_person_id:'p1'})]},
  {participants:[{...p('p2',{fixed:true}),revision:2},p('p3')]});
out.lines=c.differences;
const people=s=>s.participants.map(x=>[x.person_id,x.participation,!!x.fixed,x.id,x.revision]).sort();
out.now=people(c.merged(new Map([['person.p1','now'],['person.p2','now'],['person.p3','now']])));
out.yours=people(c.merged(new Map([['person.p1','yours'],['person.p2','yours'],['person.p3','yours']])));
""")
    assert [(d['label'], d['yours'], d['now'], d['both']) for d in got['lines']] == [
        ('Person p1', 'Staff member', 'Not on it', False),
        ('Person p2', 'Trainee · Supervised by Person p1', 'Staff member · Keep assigned', True),
        ('Person p3', 'Not on it', 'Staff member', False)]
    assert got['now'] == [['p2', 'staff', True, 'a-p2', 2], ['p3', 'staff', False, 'a-p3', 1]]
    assert got['yours'] == [['p1', 'staff', False, '', 0], ['p2', 'trainee', False, 'a-p2', 2]]


def test_new_times_of_the_session_are_no_change_of_each_person_on_it(client_modules):
    got = compare(client_modules, r"""
const later={start:'2026-10-05T09:00:00Z',end};
const c=cmp({location_id:'l2'},{start:later.start,participants:[{...p('p1'),...later},{...p('p2'),...later}]});
out.lines=c.differences.map(d=>d.key);out.kept=c.kept;
out.people=c.merged(new Map([['start','now']])).participants.map(x=>[x.person_id,x.start]);
""")
    assert got == {'lines': ['start'], 'kept': ['Location'],
                   'people': [['p1', '2026-10-05T09:00:00Z'], ['p2', '2026-10-05T09:00:00Z']]}


def test_the_chosen_side_brings_its_own_times(client_modules):
    """What a line says is what goes on: never the role of one side with the hours of the other."""
    got = compare(client_modules, r"""
const part={start:'2026-10-05T09:00:00Z',end,segments:[{start:'2026-10-05T09:00:00Z',end:'2026-10-05T10:00:00Z'},{start:'2026-10-05T11:00:00Z',end}]};
const c=cmp({participants:[p('p1',{participation:'supervisor'}),p('p2')]},{participants:[p('p1',part),p('p2')]});
out.lines=c.differences.map(d=>[d.yours,d.now]);
const p1=side=>{const x=c.merged(new Map([['person.p1',side]])).participants.find(x=>x.person_id==='p1');return [x.participation,x.start,x.segments.length];};
out.yours=p1('yours');out.now=p1('now');
""")
    assert got['lines'] == [['Supervisor', 'Staff member · 09:00–10:00, 11:00–12:00']]
    assert got['yours'] == ['supervisor', '2026-10-05T08:00:00Z', 0]
    assert got['now'] == ['staff', '2026-10-05T09:00:00Z', 2]


def test_every_field_of_a_session_is_a_line_or_stops_the_form(client_modules):
    """A field the box does not know would be taken from one side without a word."""
    got = compare(client_modules, r"""
const other={start:'2026-10-05T07:00:00Z',end:'2026-10-05T13:00:00Z',assignment_type_id:'t2',location_id:'l2',service_ids:['c2'],attributes:{room:'9'},
  participants:[],cancelled:true,locked:true};
out.unknown=Object.keys(DUTY_FIELDS).filter(k=>!(k in other));
out.silent=Object.keys(DUTY_FIELDS).filter(k=>!compareSessions(here,was,was,{...was,[k]:other[k]}).differences.length);
""")
    assert got == {'unknown': [], 'silent': ['cancelled', 'locked']}, 'a closed or locked session cannot be edited at all'


BOX = r"""
const box=()=>document.querySelector('.duty-choice'),choice=(label,side)=>box().querySelectorAll('[role=radiogroup]')
  .find(g=>g.getAttribute('aria-label')===label).querySelectorAll('[role=radio]').find(b=>b.dataset.value===side);
const go=()=>box().querySelectorAll('button').find(b=>b.textContent==='Continue and check');
const latest=()=>document.querySelectorAll('form').at(-1),end=()=>picker.dateValue(named(latest(),'Session end'));
"""


@pytest.mark.parametrize('heard_first', [True, False])
@pytest.mark.parametrize('side', ['yours', 'now'])
def test_both_changed_the_end_and_the_chosen_one_is_saved_after_its_check(client_modules, heard_first, side):
    form(client_modules, 'shift.update', f"const heardFirst={json.dumps(heard_first)},side='{side}';" + BOX + r"""
elsewhereSaved(()=>{duty().end='2026-10-05T13:00:00Z';});
if(heardFirst)await heard();else submit(form);
await until(()=>box());
assert.match(box().textContent,/This session changed\. Nothing of yours is saved yet\./);
assert.equal(document.activeElement,box().querySelector('h3'),'the focus goes to the question');
assert.equal(typed(),before);assert.ok(go().disabled);
const once=writes.length;submit(form);await settle();assert.equal(writes.length,once,'nothing is saved before the choice');
choice('End',side).click();assert.ok(!go().disabled);go().click();await settle();
assert.equal(box(),null);assert.equal(form.isConnected,false);
assert.equal(end(),side==='yours'?before:'2026-10-05T13:00');assert.equal(writes.length,once,'Continue saves nothing');
await tick(50);await tick(900);await until(()=>previews.at(-1)?.expected_revision===5);
submit(latest());await until(()=>writes.length>once&&!document.querySelectorAll('form').length);
assert.equal(writes.at(-1).expected_revision,5);assert.equal(writes.at(-1).payload.end.slice(0,16),side==='yours'?before:'2026-10-05T13:00');
""")


def test_their_change_stands_unless_the_person_takes_it_back(client_modules):
    form(client_modules, 'shift.update', BOX + r"""
const gone=duty().participants.at(-1).person_id;
elsewhereSaved(()=>{duty().participants.pop();});
await heard();await until(()=>box());
assert.ok(!go().disabled,'nothing is open: their change stands');assert.match(box().textContent,/Kept as you typed: End/);
go().click();await settle();submit(latest());await until(()=>writes.length===1);
assert.ok(!writes[0].payload.participants.some(p=>p.person_id===gone));assert.equal(writes[0].payload.end.slice(0,16),before);
""")


def test_an_untouched_form_shows_the_session_as_it_is_now_without_a_question(client_modules):
    form(client_modules, 'shift.update', BOX + r"""
picker.setDateValue(field,'2026-10-04T12:00');field.dispatchEvent(new Event('change',{bubbles:true}));await settle();
elsewhereSaved(()=>{duty().end='2026-10-04T13:00:00Z';});
await heard();await until(()=>end()==='2026-10-04T13:00');
assert.equal(box(),null);assert.equal(end(),'2026-10-04T13:00');assert.match(document.body.textContent,/You see it as it is now/);
""")


def test_escape_at_the_question_asks_before_it_drops_what_was_typed(client_modules):
    form(client_modules, 'shift.update', BOX + r"""
elsewhereSaved(()=>{duty().end='2026-10-05T13:00:00Z';});await heard();await until(()=>box());
box().querySelector('h3').dispatchEvent(Object.assign(new Event('keydown',{bubbles:true,cancelable:true}),{key:'Escape'}));await settle();
assert.ok(form.isConnected);assert.equal(typed(),before);assert.match(document.body.textContent,/Not saved\. Close anyway\?/);
""")


def test_a_third_change_while_the_person_chooses_asks_again(client_modules):
    """The choice was made against a version that is no longer the rota's. Nothing of the newest one is overwritten unseen."""
    form(client_modules, 'shift.update', BOX + r"""
elsewhereSaved(()=>{duty().end='2026-10-05T13:00:00Z';});await heard();await until(()=>box());
ctx.catalogues.locations.push({...ctx.catalogues.locations[0],id:'elsewhere',name:'Elsewhere'});
elsewhereSaved(()=>{duty().location_id='elsewhere';});
choice('End','yours').click();go().click();await settle();
submit(latest());await until(()=>box());
assert.match(box().textContent,/Location/);assert.ok(!sent().includes(6));assert.equal(end(),before,'what was chosen before is kept');
go().click();await settle();submit(latest());await until(()=>!document.querySelectorAll('form').length);
const saved=writes.at(-1);assert.equal(saved.expected_revision,6);
assert.deepEqual([saved.payload.end.slice(0,16),saved.payload.location_id],[before,'elsewhere']);
""")


def test_a_press_right_after_the_choice_waits_for_the_check_of_it(client_modules):
    form(client_modules, 'shift.update', BOX + r"""
elsewhereSaved(()=>{duty().end='2026-10-05T13:00:00Z';});await heard();await until(()=>box());
findings=()=>[{code:'REST',severity:'error',message:'Too little rest now.',shift_id:shifts[0].id,person_id:'p1'}];
choice('End','yours').click();go().click();submit(latest());
await until(()=>/Too little rest now/.test(latest().textContent));
await settle();await quiet();
assert.deepEqual(writes,[],'that press saves nothing, then or later');assert.match(latest().textContent,/Nothing was saved|Not saved yet/);
submit(latest());await until(()=>writes.length===1);assert.deepEqual(sent(),[5]);
""")


@pytest.mark.parametrize('why', ['removed', 'locked', 'submitted'])
@pytest.mark.parametrize('heard_first', [True, False])
def test_a_form_that_can_only_stop_says_why_where_the_person_looks(client_modules, why, heard_first):
    """Heard while typing: at the top, for the check stands at the end of a long form. Refused on a press: beside Save as well."""
    form(client_modules, 'shift.update', f"const why='{why}',heardFirst={json.dumps(heard_first)};" + BOX + r"""
const words={removed:/no longer in the rota/g,locked:/changed: its lock/g,submitted:/no longer a draft/g}[why];
elsewhereSaved(all=>{if(why==='removed')all.splice(all.indexOf(duty()),1);if(why==='locked')duty().locked=true;});if(why==='submitted')rota.status='submitted';
if(heardFirst)await heard();else submit(form);
const place=()=>form.children[0],beside=()=>form.querySelector('.form-footer');
await until(()=>place().textContent.match(words)&&(heardFirst||beside().textContent.match(words)));await settle();
assert.match(place().textContent,words);if(!heardFirst)assert.match(beside().textContent,words);assert.equal(typed(),before);
assert.ok(!document.querySelectorAll('button').some(b=>b.textContent==='Continue and check'));
let copied='';Object.defineProperty(globalThis.navigator,'clipboard',{value:{writeText:async text=>{copied=text;}},configurable:true});
const copy=()=>place().querySelectorAll('button').find(b=>b.textContent==='Copy what you typed');
await until(copy);copy().click();await settle();assert.match(copied,/^End: .*11:30$/,'only what was typed');
""")
