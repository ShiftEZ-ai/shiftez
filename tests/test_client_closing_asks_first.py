"""Nothing typed is lost to a window that closes: a changed popover asks before Escape, a press beside it, another popover
or another page closes it; Submit and its like keep their answers while they open something else; and Add rank opens over
the form it was asked from. Compiled client in Node. Synthetic data only."""
import json
import re

import pytest

from .test_client_read_recovery import run

POPOVERS = r"""
const opener=name=>{const b=dom.el('button',{type:'button'},name);main.append(b);return b;};
const open=(anchor,options={})=>{let field;dom.popover(anchor,panel=>{field=dom.el('input',{'aria-label':'Number'});field.value='1';panel.append(field);},{label:anchor.textContent,...options});
  return {field,panel:field.parentElement};};
const type=(field,words)=>{field.value=words;field.dispatchEvent(new Event('input',{bubbles:true}));};
// This page's document hears nothing by itself: keep what a popover listens for, and tell it.
const heard=new Set();document.addEventListener=(type,fn)=>heard.add([type,fn]);
document.removeEventListener=(type,fn)=>{for(const x of heard)if(x[0]===type&&x[1]===fn)heard.delete(x);};
const tell=(type,more={})=>{for(const [t,fn] of [...heard])if(t===type)fn({type,target:document.body,preventDefault(){},stopPropagation(){},...more});};
const beside=()=>tell('pointerdown'),escape=()=>tell('keydown',{key:'Escape'});
const asks=panel=>panel.isConnected&&!!panel.querySelector('.unsaved-bar');
const press=(panel,words)=>panel.querySelectorAll('button').find(b=>b.textContent===words).click();
const first=opener('First'),second=opener('Second');
"""


def test_a_changed_popover_without_a_form_asks_before_it_closes(client_modules):
    run(client_modules, POPOVERS + r"""
for(const close of [beside,escape]){
  const {field,panel}=open(first,{edits:true});type(field,'7');close();
  assert.ok(asks(panel));assert.equal(field.value,'7');
  press(panel,'Keep editing');assert.ok(panel.isConnected&&!asks(panel));
  close();press(panel,'Discard changes');assert.ok(!panel.isConnected);
}
// Unchanged, or one whose controls act at once (a filter), closes as before.
const same=open(first,{edits:true});beside();assert.ok(!same.panel.isConnected);
const filter=open(first);type(filter.field,'7');beside();assert.ok(!filter.panel.isConnected);
""")


def test_another_popover_or_page_waits_for_the_answer(client_modules):
    run(client_modules, POPOVERS + r"""
let {field,panel}=open(first,{edits:true});type(field,'7');
// A press on the next button: the press beside asks, and its click opens nothing over the question.
beside();dom.popover(second,p=>p.append(dom.el('p',{},'Second panel')),{label:'Second'});
assert.ok(asks(panel));assert.ok(!document.body.textContent.includes('Second panel'));
press(panel,'Discard changes');
assert.ok(!panel.isConnected);assert.ok(document.body.textContent.includes('Second panel'));
dom.closePopover();
({field,panel}=open(first,{edits:true}));let went=0;
assert.equal(dom.askDirtyDialog(()=>went++),false);  // unchanged: the page may change
type(field,'8');
assert.equal(dom.askDirtyDialog(()=>went++),true);assert.ok(asks(panel));assert.equal(went,0);
press(panel,'Keep editing');assert.equal(field.value,'8');assert.equal(went,0);
dom.askDirtyDialog(()=>went++);press(panel,'Discard changes');assert.equal(went,1);assert.ok(!panel.isConnected);
""")


def test_a_typed_keyed_popover_survives_a_read_that_removes_its_button(client_modules):
    run(client_modules, POPOVERS + r"""
const {field,panel}=open(first,{key:'answer',edits:true});type(field,'keep this answer');
first.remove();dom.closeOrphanPopover();
assert.ok(panel.isConnected);assert.equal(field.value,'keep this answer');
escape();assert.ok(panel.isConnected&&asks(panel));
press(panel,'Keep editing');assert.equal(field.value,'keep this answer');
escape();press(panel,'Discard changes');assert.ok(!panel.isConnected);
const clean=open(second,{key:'answer'});second.remove();dom.closeOrphanPopover();assert.ok(!clean.panel.isConnected);
""")


def test_a_clean_keyed_filter_closes_after_a_redraw_without_asking(client_modules):
    run(client_modules, POPOVERS + r"""
const filter=open(first,{key:'filter'}),check=dom.el('input',{type:'checkbox'});filter.panel.append(check);check.click();
first.remove();dom.closeOrphanPopover();escape();
assert.ok(!filter.panel.isConnected);assert.ok(!asks(filter.panel));
""")


def test_setup_guide_add_ranks_asks_before_leaving_ticked_clinics(client_modules):
    run(client_modules, r"""
const guide=await mod('setup_guide.js');let opened=[];
ctx.me.roles=['admin'];ctx.catalogues={categories:[],services:[]};ctx.setup={can:()=>true,catalogue:k=>opened.push(k),page(){}};
dom.formDialog('Authorise clinics','',form=>{
  const clinic=dom.el('input',{'aria-label':'Clinic'});form.append(clinic,guide.missingSetup(ctx,'categories'));clinic.focus();
  return async()=>{};
},'Save');
const dialog=document.querySelector('dialog'),clinic=dialog.querySelector('input');clinic.value='Clinic A';clinic.dispatchEvent(new Event('input',{bubbles:true}));
dialog.querySelectorAll('button').find(b=>b.textContent==='Add ranks').click();
assert.ok(dialog.isConnected&&dialog.querySelector('.unsaved-bar'));
dialog.querySelectorAll('button').find(b=>b.textContent==='Discard changes').click();
assert.deepEqual(opened,['categories']);assert.ok(!dialog.isConnected);
""")


def test_answers_are_given_back_after_another_window_was_opened(client_modules):
    run(client_modules, r"""
const {closeKeeping,giveBack}=await mod('kept_answers.js');
let form,note,gap,accept;
const open=(key,gone=false)=>{const {dialog}=dom.formDialog('Submit','',f=>{form=f;
    note=dom.el('textarea',{'data-answer':'note'});gap=dom.el('textarea',{'data-answer':'gap-1'});note.value=gap.value='';
    accept=dom.el('button',{type:'button','aria-pressed':'false','data-answer':'accept:1'},'Accept');
    accept.addEventListener('click',()=>accept.setAttribute('aria-pressed','true'));
    f.append(note,...(gone?[]:[gap]),accept);return async()=>{};},'Submit');giveBack(form,key,'same');return dialog;};
let dialog=open('submit:w1:');
note.value='For the approver';gap.value='No cover that day';accept.click();
closeKeeping(form,'submit:w1:','same');assert.ok(!dialog.isConnected);
open('submit:w2:');assert.equal(note.value,'');dom.closeDialogs();  // another rota has its own
dialog=open('submit:w1:');
assert.deepEqual([note.value,gap.value,accept.getAttribute('aria-pressed')],['For the approver','No cover that day','true']);
// They are unsaved again: Close asks. Given back once, discarded for good.
assert.equal(dom.askDirtyDialog(()=>{}),true);dialog.querySelectorAll('button').find(b=>b.textContent==='Discard changes').click();
assert.ok(!dialog.isConnected);open('submit:w1:');assert.equal(note.value,'');dom.closeDialogs();
// A gap filled meanwhile drops its reason; the note stays.
open('submit:w1:');note.value='Kept';gap.value='Gone';closeKeeping(form,'submit:w1:','same');
open('submit:w1:',true);assert.equal(note.value,'Kept');
// Signed out: the next person gets none of it.
closeKeeping(form,'submit:w1:','same');api.clearSessionState();open('submit:w1:');assert.equal(note.value,'');
""")


def test_submit_and_its_like_never_drop_their_window(client_modules):
    """Every way out of the review (Fix list, Add session, a rule notice, Compare) goes through the one that keeps it."""
    app = (client_modules / 'app.js').read_text(encoding='utf-8')
    review = re.search(r'\nfunction rotaReviewSummary\(.*?\n\}\n', app, re.S).group(0)
    assert 'closeKeeping(form, answers, given)' in review and 'giveBack(form, answers, given)' in review and '.remove()' not in review
    assert 'const answers = `${mode}:${w.id}`' in review  # the words outlast a new revision in every mode
    publish = re.search(r'\nasync function publishDialog\(.*?\n\}\n', app, re.S).group(0)
    compare = re.search(r"button\('Compare', \(\) => \{(.*?)\}, 'secondary small'\)", publish, re.S).group(1)
    assert compare.strip().startswith('review.close();')


def test_add_rank_keeps_the_clinics_chosen_and_reads_the_rank_once_saved(client_modules):
    run(client_modules, r"""
const {relationshipForm}=await mod('forms.js');
N.prototype.checkValidity=N.prototype.reportValidity=()=>true;
globalThis.fetch=async()=>json({record:{id:'m1',revision:1},impacts:[],views:[],items:[]});
ctx.me.roles=['admin','credentialer'];ctx.refresh=async()=>{ctx.catalogues.memberships=[{id:'m1',person_id:'p1',category_id:'r1',starts_on:'2020-01-01',ends_on:null}];};
Object.assign(ctx.catalogues,{people:[{id:'p1',display_name:'Staff 01'}],services:[{id:'s1',name:'Clinic A',active:true},{id:'s2',name:'Clinic B',active:true}],
  categories:[{id:'r1',name:'Resident',active:true}],memberships:[]});
relationshipForm(ctx,'eligibility',ctx.catalogues.people[0]);await settle();
const clinics=document.querySelector('dialog'),last=clinics.querySelectorAll('input').find(n=>n.getAttribute('name')?.startsWith('Last day'));
last.value='31/03/2027';
clinics.querySelectorAll('button').find(b=>b.textContent==='Add rank').click();await settle();
const dialogs=document.querySelectorAll('dialog');assert.equal(dialogs.length,2);assert.ok(clinics.isConnected);
dialogs.at(-1).querySelector('form').dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));
await until(()=>document.querySelectorAll('dialog').length===1);
assert.ok(clinics.isConnected);assert.equal(last.value,'31/03/2027');
assert.ok(!clinics.querySelectorAll('button').some(b=>b.textContent==='Add rank'&&!b.closest('[hidden]')),clinics.textContent);
""")


@pytest.mark.parametrize('mode', ['submit', 'approve', 'publish'])
def test_words_come_back_always_and_decisions_only_for_what_they_were_given_for(client_modules, mode):
    """The Fix list is opened from the window and something changes: the note is there, the tick is not (never for gaps
    nobody has seen). The real review of app.ts, with the lists it reads."""
    app = (client_modules / 'app.js').read_text(encoding='utf-8')
    given = re.search(r'given = (JSON\.stringify\(\[.*?\]\)), close = ', app, re.S).group(1)
    run(client_modules, f"const mode={json.dumps(mode)};const givenFor=(w,data,fix,o)=>{given};" + r"""
const {closeKeeping,giveBack}=await mod('kept_answers.js');
let form,note,box,accept;
const now=(more={})=>{const {revision=4,check='c1',gaps=[['a','1'],['b','1']],published=['p1']}=more;
  return givenFor({id:'w1',revision},{current_fingerprint:check},{fingerprint:check,causes:gaps.map(([id,evidence_hash])=>({id,evidence_hash,level:'must'}))},{starts_on:'2026-10-04',ends_on:'2026-10-11',publications:published.map(id=>({id}))});};
const open=given=>{dom.formDialog('Review','',f=>{form=f;note=dom.el('textarea',{'data-answer':'note'});note.value='';
    box=dom.el('input',{type:'checkbox','data-answer':'gaps'});box.type='checkbox';box.checked=false;
    accept=dom.el('button',{type:'button','aria-pressed':'false','data-answer':'accept:1'},'Accept');accept.addEventListener('click',()=>accept.setAttribute('aria-pressed','true'));
    f.append(note,box,accept);return async()=>{};},'Go on');giveBack(form,mode+':w1',given);};
for(const [what,then,back] of [['nothing changed',{},true],['another revision',{revision:5},false],['another check',{check:'c2'},false],['one gap more',{gaps:[['a','1'],['b','1'],['c','1']]},false],
    ['one gap less',{gaps:[['a','1']]},false],['another gap',{gaps:[['a','1'],['c','1']]},false],['the same gap, grown',{gaps:[['a','1'],['b','2']]},false],['another published rota',{published:['p2']},false]]){
  open(now());note.value='For the approver';box.checked=true;accept.click();closeKeeping(form,mode+':w1',now());
  open(now(then));
  assert.deepEqual([note.value,box.checked,accept.getAttribute('aria-pressed')],['For the approver',back,String(back)],what);dom.closeDialogs();
}
""")
