"""Submit, Publish and Approve as they are (app.ts publishDialog and rotaReviewSummary, governance.ts approvalDialog), left by
their own buttons and opened again; and the unsaved-changes question where a popover and a window lie over each other.
Compiled client in Node on a small page with real event order (window_page.mjs). Synthetic data only."""
import os
from pathlib import Path
import subprocess

HERE = Path(__file__).resolve().parent


def run(client_modules, script):
    names = ''.join(f"import * as {name} from {(HERE / file).as_uri()!r};\n" for name, file in (('P', 'window_page.mjs'), ('W', 'review_windows.mjs')))
    result = subprocess.run(['node', '--input-type=module', '-e', names + "import assert from 'node:assert/strict';\n" + script
                             + "\nassert.deepEqual(P.failures,[]);process.exit(0);"],
                            env={**os.environ, 'CLIENT': str(client_modules)}, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_everything_entered_in_the_real_windows_comes_back_as_it_was_left(client_modules):
    """Each window names every field it holds, so a new or renamed one that is not kept fails here."""
    run(client_modules, r"""
const {type,choose,press,settle}=P,draft='discard:'+JSON.stringify(['d2','Draft d2','2026-10-04','2026-10-11']),item=id=>({id,kind:'adjustment',reason:'Because',source:{}}),notice={rule_id:'r9',id:'r9',name:'Rule 9',effect:'none'},fit=['fit:amend','fit:date','fit:replace_from','fit:start_after'];
const windows={
  submit:{now:{conflict:true},holds:[...fit,'gap-a','gap-b','gaps','note'],out:d=>W.button(d,'Open Fix list')},
  publish:{now:{status:'approved',gaps:[],conflict:true,drafts:['d2']},holds:[draft,...fit,'note'],out:d=>W.button(d,'Compare')},
  approve:{now:{status:'submitted',gaps:[],items:[item('i1'),item('i2')],delegations:[{id:'del1',expires_at:'2026-12-30T10:00:00Z'}]},
    holds:['accept:i1','accept:i2','authority','note','reject:i1','reject:i2','why:i1','why:i2'],out:d=>d.querySelectorAll('button').find(b=>/^Open Rule/.test(b.getAttribute('aria-label')||''))}};
const at=(mode,more={})=>{const s=W.now({...windows[mode].now,...more});s.read.fix.rule_notices=[notice];return s;},open=(mode,more)=>W.open(mode,at(mode,more));
const leave=async(mode,d)=>{press(windows[mode].out(d));await settle();assert.ok(!d.isConnected,mode);};
for(const mode of Object.keys(windows)){
  let d=await open(mode);const f=name=>W.field(d,name);
  assert.deepEqual(Object.keys(W.show(d)).sort(),windows[mode].holds,mode);
  if(mode==='approve'){f('accept:i1').click();f('reject:i2').click();type(f('why:i2'),'not this');f('authority').value='del1';f('authority').dispatchEvent(new Event('change',{bubbles:true}));}
  else{type(f('fit:date'),'12 Oct 2026');choose(f('fit:start_after'));}  // the date chooses its option; then another one is chosen
  if(mode==='submit'){choose(f('gaps'));type(f('gap-a'),'why a');type(f('gap-b'),'why b');}
  if(mode==='publish')choose(f(draft));
  type(f('note'),'my note');await settle();
  const left=W.show(d),says=W.primary(d).textContent;await leave(mode,d);
  d=await open(mode);await settle();
  assert.deepEqual(W.show(d),left,mode);if(mode!=='submit')assert.equal(W.primary(d).textContent,says,mode);  // Submit's names what was touched last
  assert.equal(W.dom.askDirtyDialog(()=>{}),true,mode);  // unsaved again: Close asks
  W.closeAll();W.api.clearSessionState();
}
// Discarding a draft was decided for its name and days as shown: with others it is asked again.
{
  let d=await open('publish');choose(W.field(d,draft));type(W.field(d,'note'),'my note');await leave('publish',d);
  d=await open('publish',{drafts:[{id:'d2',ends_on:'2026-10-18'}]});const shown=W.show(d),name=Object.keys(shown).find(n=>n.startsWith('discard:'));
  assert.notEqual(name,draft);assert.deepEqual([shown[name],shown.note],[false,'my note']);W.closeAll();W.api.clearSessionState();
}
// The reasons wait while one gap that cannot be acknowledged hides their fields; so they do when their gap is gone. Discard changes and Submit end the wait.
const safety={revision:5,check:'c2',conflict:false,gaps:[['a','e1'],['b','e1'],['s','e1',{acknowledgeable:false,safety:true}]]},fixed={revision:6,check:'c3',conflict:false};
for(const [then,back] of [['leave',true],['discard',false],['send',false]]){
  let d=await open('submit',{conflict:false});choose(W.field(d,'gaps'));type(W.field(d,'gap-a'),'why a');type(W.field(d,'note'),'my note');await leave('submit',d);
  d=await open('submit',then==='send'?{...safety,gaps:[]}:safety);assert.deepEqual(W.show(d),{note:'my note'});await settle();
  if(then==='send'){d.querySelector('form').dispatchEvent(new Event('submit',{cancelable:true}));await settle();assert.ok(!d.isConnected);assert.equal(W.sent.at(-1)[0],'workspace.submit');}
  else if(then==='discard'){W.dom.askDirtyDialog(()=>{});W.button(d,'Discard changes').click();await settle();assert.ok(!d.isConnected);}else await leave('submit',d);
  d=await open('submit',fixed);
  assert.deepEqual([W.field(d,'gap-a').value,W.field(d,'note').value,W.field(d,'gaps').checked],back?['why a','my note',false]:['','',false],then);W.closeAll();W.api.clearSessionState();
}
""")


def test_escape_reaches_the_window_on_top_and_a_discarded_popover_leaves_its_window_unchanged(client_modules):
    run(client_modules, r"""
const {type,press,escape,settle}=P,dom=W.dom,main=document.querySelector('#main');
/** A button on `host`; the function it returns opens its popover and types in it. */
const cell=host=>{let field,panel;const b=dom.button('Cell',()=>dom.popover(b,(p,close)=>{panel=p;field=dom.el('input',{'aria-label':'Cell'});field.value='1';p.append(field,dom.button('Apply',close));},{label:'Cell',edits:true}));host.append(b);
  return ()=>{press(b);type(field,'7');return panel;};};
const win=more=>dom.formDialog('Window','',form=>{form.append(dom.el('textarea',{}));more?.(form);return async()=>{};}).dialog;
const says=(root,words)=>root.querySelectorAll('button').find(b=>b.textContent===words);
// A window over a changed popover: Escape closes the window; the popover still asks, and answers.
let panel=cell(main)(),top,open;const add=dom.button('Add',()=>{top=win();});main.append(add);press(add);await settle();
assert.ok(panel.isConnected&&top.isConnected);escape();await settle();
assert.ok(!top.isConnected);assert.ok(panel.isConnected);says(panel,'Discard changes').click();assert.ok(!panel.isConnected);
// A popover on an unchanged window: discarded, it is one question; kept by its own button, the window has changed.
let went=0;top=win(form=>{open=cell(form);});panel=open();assert.ok(top.contains(panel));dom.askDirtyDialog(()=>went++);says(panel,'Discard changes').click();await settle();
assert.equal(went,1);assert.equal(top.querySelector('.unsaved-bar'),null);dom.closeDialogs();
top=win(form=>{open=cell(form);});panel=open();says(panel,'Apply').click();assert.ok(!panel.isConnected);
assert.equal(dom.askDirtyDialog(()=>went++),true);assert.equal(went,1);dom.closeDialogs();
""")
