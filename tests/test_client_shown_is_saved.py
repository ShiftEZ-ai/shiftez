"""What a field or a group tick shows is what the page keeps and sends, from the compiled client in Node. Synthetic data only."""
import json

import pytest

from .test_client_codes_and_credentials import run as read
from .test_client_read_recovery import run


@pytest.mark.parametrize('typed', ['0830', '830', '8:30', '08:30'])
def test_a_start_typed_any_accepted_way_is_the_start_that_is_saved(client_modules, typed):
    run(client_modules, f"const typed={json.dumps(typed)};" + r"""
const {timesOfDayPage}=await mod('times_of_day.js');let sent;
N.prototype.checkValidity=N.prototype.reportValidity=()=>true;
globalThis.fetch=async(path,o)=>{if(o?.body&&String(path).startsWith('/api/commands'))sent=JSON.parse(o.body);
  return json({department:{id:'d1',revision:2},views:[],defaults:{}});};
const department={id:'d1',revision:1,display_settings:{times_of_day:[{name:'Morning',code:'M',start:'07:00',colour:'teal'},{name:'Night',code:'N',start:'19:00',colour:'indigo'}]}};
timesOfDayPage(main,{department,saved:async()=>{},reload(){},discard(){},setLeave(){}});await settle();
const start=main.querySelectorAll('input').find(n=>n.getAttribute('name')==='Starts'),save=main.querySelectorAll('button').find(b=>b.textContent==='Save');
start.value=typed;start.dispatchEvent(new Event('input',{bubbles:true}));start.dispatchEvent(new Event('change',{bubbles:true}));
assert.equal(start.value,'08:30');assert.equal(save.disabled,false);
save.click();await settle();
const form=document.querySelector('dialog').querySelector('form');form.querySelector('textarea').value='Synthetic';
form.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));await until(()=>sent);
assert.deepEqual(sent.payload.times_of_day.map(t=>t.start),['08:30','19:00']);
""")


def test_an_evening_time_is_never_cut_to_a_morning(client_modules):
    """The field takes the text whole, so the reader of it can refuse what it does not know."""
    run(client_modules, r"""
const {timeInput}=picker,time=timeInput(dom.el('input',{}));
const most=time.getAttribute('maxlength')??time.getAttribute('maxLength')??(time.maxLength>0?time.maxLength:null);
assert.equal(most,null);
""")
    assert read(client_modules, 'date_picker.js', 'input.map(m.parseTime)', ['8:30 pm', '10:30 pm', '8:30 ', '8:30']) == [None, None, '08:30', '08:30']


def test_a_groups_tick_takes_the_whole_group_once(client_modules):
    """Also the people drawn under Recent or already chosen; the count beside the tick is the group's."""
    run(client_modules, r"""
const {openPicker}=await mod('picker.js');
globalThis.localStorage={getItem:key=>key==='rota.recent.People'?JSON.stringify(['p0','p2']):null,setItem(){},removeItem(){}};
const anchor=document.createElement('button');main.append(anchor);
const choices=Array.from({length:12},(_,i)=>({value:'p'+i,label:'Person '+i,group:i%2?'Seniors':'Juniors'}));
const juniors=['p0','p10','p2','p4','p6','p8'],selected=new Set(['p4']),told=[];
openPicker(anchor,main,{label:'People',choices,multiple:true,selected,onPick(){},onToggle:(values,on)=>told.push([on,values])});
const list=document.querySelector('.picker-list'),heads=()=>list.querySelectorAll('.picker-group').map(n=>n.textContent);
assert.ok(heads().some(t=>t.startsWith('Recent')),heads().join());assert.ok(heads().some(t=>t.startsWith('Chosen')),heads().join());
const all=name=>list.querySelectorAll('.picker-group-toggle').find(n=>n.getAttribute('aria-label')==='All in '+name);
assert.equal(all('Juniors').querySelector('.picker-count').textContent,'6');assert.equal(all('Juniors').getAttribute('aria-checked'),'mixed');
all('Juniors').click();
assert.deepEqual([...selected].sort(),juniors);assert.deepEqual([...told.at(-1)[1]].sort(),juniors);
assert.equal(list.querySelectorAll('.picker-row').length,12);  // each person is drawn once
all('Juniors').click();assert.deepEqual([...selected],[]);
// While searching there is one list without groups: its button takes all that is shown, recent people too.
const search=document.querySelector('.picker-search');search.value='Juniors';search.dispatchEvent(new Event('input',{bubbles:true}));await settle();
document.querySelector('.picker-actions').querySelectorAll('button').find(b=>b.textContent==='Select all 6 shown').click();
assert.deepEqual([...selected].sort(),juniors);
""")


def test_holding_backspace_does_not_remove_more_than_one_chosen_person(client_modules):
    """An initial Backspace removes one chip, while a repeated key leaves the remaining choices intact."""
    run(client_modules, r"""
const {openPicker}=await mod('picker.js');
const anchor=document.createElement('button');main.append(anchor);
const selected=new Set(['p1','p2']),changes=[];
openPicker(anchor,main,{label:'People',choices:Array.from({length:8},(_,i)=>({value:'p'+i,label:'Person '+i})),multiple:true,
  selected,onPick(){},onToggle:(values,on)=>changes.push([values,on])});
const search=document.querySelector('.picker-search');
const press=repeat=>{const e=new Event('keydown',{bubbles:true});Object.defineProperties(e,{key:{value:'Backspace'},repeat:{value:repeat}});search.dispatchEvent(e);};
press(true);assert.deepEqual([...selected],['p1','p2']);assert.deepEqual(changes,[]);
press(false);assert.deepEqual([...selected],['p1']);assert.deepEqual(changes,[[['p2'],false]]);
""")
