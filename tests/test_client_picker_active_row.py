"""#4672: searched lists show the row you are on, and the keyboard keeps its place in them."""
from pathlib import Path
import re

from tests.test_client_read_recovery import run as run_dom

CSS = (Path(__file__).resolve().parents[1] / 'apps/web/public/assets/app.css').read_text(encoding='utf-8')


def test_the_active_row_has_one_look_with_an_outline_in_every_searched_list():
    rule = re.search(r':is\(\.picker-row,\.picker-group-toggle\)\.active,'
                     r':is\(\.palette-item,\.set-find-item\)\[aria-selected=true\]\{([^}]+)\}', CSS)
    assert rule and 'outline:2px solid var(--accent)' in rule[1] and 'background:var(--accent-soft)' in rule[1]
    # No second, weaker look beside it.
    assert not re.search(r'(?:\.picker-row\.active|\.picker-group-toggle\.active|\[aria-selected=true\])\{background:var\(--hover\)', CSS)


def test_choosing_a_group_keeps_the_keyboard_on_it(client_modules):
    run_dom(client_modules, r"""
const {openPicker}=await mod('picker.js');
const anchor=document.createElement('button');main.append(anchor);
const choices=Array.from({length:24},(_,i)=>({value:'p'+i,label:'Person '+i,group:i%2?'Seniors':'Juniors'}));
openPicker(anchor,main,{label:'People',choices,multiple:true,selected:new Set(),onPick(){},onToggle(){}});
const chip=name=>document.querySelectorAll('.picker-chip').find(c=>c.textContent.startsWith(name));
const before=chip('Seniors');before.focus();before.click();
assert.notEqual(chip('Seniors'),before);
assert.equal(chip('Seniors').getAttribute('aria-pressed'),'true');
assert.equal(document.activeElement,chip('Seniors'));
""")


def test_show_all_reaches_everyone_and_moves_to_the_first_new_person(client_modules):
    run_dom(client_modules, r"""
const pw=await mod('planner_week.js');
const people=(tone,n)=>Array.from({length:n},(_,i)=>({person_id:tone+i,display_name:`${tone} ${i}`,status:tone,week_hours:1,rota_hours:1,fills:true,
  findings:tone==='warn'?[{kind:'RULE',code:'X',message:'Advice',severity:'warning'}]:[]}));
const list=document.createElement('div'),search=document.createElement('input');main.append(list);
pw.candidateList({result:{candidates:[...people('ok',60),...people('warn',12)]},list,search,code:x=>x,replace:false,assign(){}});
const press=name=>list.querySelectorAll('button').find(b=>b.textContent===name).click();
assert.equal(list.querySelectorAll('.wk-cand.ok').length,8);
assert.equal(list.querySelectorAll('.wk-cand.warn').length,8);
press('Show all 12');
assert.equal(list.querySelectorAll('.wk-cand.warn').length,12);
assert.equal(document.activeElement.getAttribute('aria-label'),'Assign warn 8 with a warning');
search.value='';search.dispatchEvent(new Event('input',{bubbles:true}));
press('Show all 60');
assert.equal(list.querySelectorAll('.wk-cand.ok').length,60);
assert.equal(document.activeElement.getAttribute('aria-label'),'Assign ok 8');
assert.equal(list.querySelectorAll('button').some(b=>b.textContent.startsWith('Show all')),false);
""")


def test_the_command_menu_says_how_many_results_after_a_pause(client_modules):
    run_dom(client_modules, r"""
const {openPalette}=await mod('palette.js');
const said=()=>document.querySelector('#sr-live-polite')?.textContent||'';
openPalette(['Alpha one','Alpha two','Beta'].map(label=>({group:'Pages',label,icon:'search',run(){}})));
const input=document.querySelector('dialog.palette').querySelector('input');
const type=async q=>{input.value=q;input.dispatchEvent(new Event('input',{bubbles:true}));};
await tick(400);await tick(30);assert.equal(said(),'');
await type('al');await type('alpha');assert.equal(said(),'');
await tick(400);await tick(30);assert.equal(said(),'2 results');
await type('nothing like it');await tick(400);await tick(30);assert.equal(said(),'No matches');
""")
