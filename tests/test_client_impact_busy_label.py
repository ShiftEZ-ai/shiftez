"""One status per action: a cover change pressed before its impact was worked out first checks the impact, and its
busy button says so ("Checking impact…", as the status line says "Checking the impact"); it reads "Saving…" only once
the write starts. A save whose impact is already shown says only "Saving…"; a result to read stops the save and gives
the button back. Real compiled dom.ts, loading.ts and configuration_impact.ts in Node, through the one form submit
handler (formInto), with the toast test's small fake DOM on the virtual clock (no real waits)."""
import json
import subprocess

from .client_clock import RUNNING_CLOCK
from .test_client_toast_save import FAKE_DOM

SCRIPT = r"""
N.prototype.scrollIntoView=function(){};
globalThis.window=globalThis;const t=new EventTarget();
window.addEventListener=t.addEventListener.bind(t);window.removeEventListener=t.removeEventListener.bind(t);window.dispatchEvent=t.dispatchEvent.bind(t);
// Each request waits for the test to answer it: held[path] answers the oldest one.
const held={};let sent=[];
globalThis.fetch=(path,options)=>{const c=JSON.parse(options.body);sent.push(path==='/api/commands'?c.kind:'preview');
  return new Promise(done=>{(held[path]??=[]).push(r=>done(new Response(JSON.stringify(r),{headers:{'Content-Type':'application/json'}})));});};
const answer=(path,r)=>held[path].shift()(r);
const dom=await import(DOM);const impact=await import(IMPACT);
const harmless={source_fingerprint:'fp-1',impacts:[],workspace_count:0,scope:'Scope',message:'Checked'};
const warning={...harmless,workspace_count:1,impacts:[{name:'Sample rota',status:'Draft',introduced:[{severity:'warning',code:'W',message:'Sample warning'}],
  resolved:[],before_error_count:0,after_error_count:0,before_warning_count:0,after_warning_count:1}]};
// One form as a configuration dialog builds it: the impact step, then the shared footer's Save.
const open=()=>{const box=new N('div');body.append(box);let closed=false;
  dom.formInto(box,()=>{closed=true;box.remove();},()=>{},form=>{form.reportValidity=()=>true;form.checkValidity=()=>true;
    const save=impact.configurationImpact(form,()=>({kind:'eligibility.end',payload:{reason:'End permission'}}),{cover:true});
    return async()=>{await save();};});
  const form=box.querySelector('form'),submit=form.querySelector('.form-footer').children.at(-1),status=()=>form.querySelector('.configuration-impact-output').textContent;
  // Every label the busy button shows, with the status line beside it at that moment.
  const seen=[],put=submit.replaceChildren.bind(submit);
  submit.replaceChildren=(...ns)=>{put(...ns);if(submit.firstChild?.classList.contains('spinner'))seen.push([submit.textContent,status()]);};
  return {form,submit,status,seen,closed:()=>closed};};
const busyNow=s=>s.submit.getAttribute('aria-busy')==='true';
const out={};

// (a) Save at once: the check runs first, then the write.
let a=open();a.form.dispatchEvent(new Event('submit'));
await until('checking label',()=>a.submit.classList.contains('is-busy')&&held['/api/catalogue/preview']?.length);
out.checking={label:a.submit.textContent,status:a.status()};
answer('/api/catalogue/preview',harmless);
await until('write sent',()=>held['/api/commands']?.length);
out.writing={label:a.submit.textContent,status:a.status()};
answer('/api/commands',{id:'record-1'});
await until('closed',()=>a.closed());
out.a={seen:a.seen,sent};sent=[];

// (b) The impact already worked out (the automatic check after the pause), then Save: only the save wording.
let b=open();
await until('auto check',()=>held['/api/catalogue/preview']?.length);answer('/api/catalogue/preview',harmless);
await until('shown',()=>b.form.querySelector('.configuration-impact').getAttribute('data-impact-state')==='clean');
const auto=sent;sent=[];b.form.dispatchEvent(new Event('submit'));
await until('write sent',()=>held['/api/commands']?.length);
await until('saving label',()=>b.submit.classList.contains('is-busy'));
out.b={label:b.submit.textContent};
answer('/api/commands',{id:'record-2'});
await until('closed',()=>b.closed());
out.b.seen=b.seen;out.b.auto=auto;out.b.sent=sent;sent=[];

// (c) Save at once, and the check finds something to read: no write, and the button is given back.
let c=open();c.form.dispatchEvent(new Event('submit'));
await until('checking label',()=>c.submit.classList.contains('is-busy')&&held['/api/catalogue/preview']?.length);
answer('/api/catalogue/preview',warning);
await until('released',()=>!busyNow(c));
out.c={seen:c.seen,sent,label:c.submit.textContent,disabled:c.submit.disabled,closed:c.closed(),
  error:c.form.querySelector('.form-footer').parentElement.textContent.includes('Check the configuration impact above, then save.')};
console.log(JSON.stringify(out));
"""


def test_a_save_says_it_is_checking_the_impact_until_it_writes(client_modules):
    script = FAKE_DOM + RUNNING_CLOCK + SCRIPT.replace('DOM', json.dumps((client_modules / 'dom.js').as_uri()), 1).replace(
        'IMPACT', json.dumps((client_modules / 'configuration_impact.js').as_uri()), 1)
    result = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    got = json.loads(result.stdout)
    # (a) While checking, the button and the status line say the same step; the save wording comes with the write.
    assert got['checking'] == {'label': 'Checking impact…', 'status': 'Checking the impact. Nothing has been saved.'}
    assert got['writing']['label'] == 'Saving…' and 'Checking the impact' not in got['writing']['status']
    assert [label for label, _ in got['a']['seen']] == ['Checking impact…', 'Saving…']
    for label, status in got['a']['seen']:  # never "Saving…" beside "Checking the impact. Nothing has been saved."
        assert ('Checking' in label) == ('Checking the impact' in status), (label, status)
    assert got['a']['sent'] == ['preview', 'eligibility.end']
    # (b) Already worked out: straight to the save wording, no second check.
    assert got['b']['label'] == 'Saving…'
    assert [label for label, _ in got['b']['seen']] == ['Saving…']
    assert got['b']['auto'] == ['preview'] and got['b']['sent'] == ['eligibility.end']
    # (c) Something to read: stopped before saving, the button back as it was, the reason said.
    assert [label for label, _ in got['c']['seen']] == ['Checking impact…']
    assert got['c'] == {**got['c'], 'sent': ['preview'], 'label': 'Save', 'disabled': False, 'closed': False, 'error': True}


VISIBILITY_SCRIPT = r"""
N.prototype.scrollIntoView=function(){};
globalThis.window=globalThis;const t=new EventTarget();
window.addEventListener=t.addEventListener.bind(t);window.removeEventListener=t.removeEventListener.bind(t);window.dispatchEvent=t.dispatchEvent.bind(t);
const held={};let sent=[];
globalThis.fetch=(path,options)=>{const c=JSON.parse(options.body);sent.push(path==='/api/commands'?c.kind:'preview');
  return new Promise(done=>{(held[path]??=[]).push((r,status=200)=>done(new Response(JSON.stringify(r),{status,headers:{'Content-Type':'application/json'}})));});};
const answer=(path,r,status=200)=>held[path].shift()(r,status);
const dom=await import(DOM);const impact=await import(IMPACT);
const clean={source_fingerprint:'fp-clean',impacts:[],workspace_count:0,partial:false,inventory_only:false,scope:'Scope',message:'Checked'};
const inventoryClean={...clean,inventory_only:true};
const conflict={...clean,source_fingerprint:'fp-conflict',workspace_count:1,impacts:[{name:'Sample rota',status:'draft',
  introduced:[{severity:'error',code:'MANDATORY_CONFLICT',message:'Sample mandatory conflict.'}],
  resolved:[],before_error_count:0,after_error_count:1,before_warning_count:0,after_warning_count:0}]};
const stoppedCover={source_fingerprint:'fp-partial',cover_preview:true,partial:true};
const open=()=>{const box=new N('div');body.append(box);
  dom.formInto(box,()=>{box.remove();},()=>{},form=>{form.reportValidity=()=>true;form.checkValidity=()=>true;
    const save=impact.configurationImpact(form,()=>({kind:'grant.revoke',payload:{reason:'Revoke grant'}}),{cover:true});
    return async()=>{await save();};});
  const form=box.querySelector('form'),sec=form.querySelector('.configuration-impact'),
    output=sec.querySelector('.configuration-impact-output'),
    action=sec.querySelector('.configuration-impact-body').children.at(-1),
    submit=form.querySelector('.form-footer').children.at(-1);
  const snap=()=>({state:sec.getAttribute('data-impact-state'),hidden:sec.hidden,text:output.textContent,
    actionHidden:action.hidden,actionDisabled:action.disabled,actionText:action.textContent,
    actionIsIconOnly:action.classList.contains('icon-button')||!!action.querySelector('svg'),
    hasHelp:!!sec.querySelector('button[aria-label="What this preview checks"]')});
  return {form,sec,output,action,submit,snap};};
const out={};

// 1. Clean check (and inventory_only clean check): idle -> visible while checking -> hidden when clean (no "Configuration checked." or bare reload icon).
let a=open();
out.idle=a.snap();
await until('checking',()=>held['/api/catalogue/preview']?.length);
out.checking=a.snap();
answer('/api/catalogue/preview',clean);
await until('clean',()=>a.snap().state==='clean');
out.clean=a.snap();
let inv=open();
await until('inv check',()=>held['/api/catalogue/preview']?.length);
answer('/api/catalogue/preview',inventoryClean);
await until('inv clean',()=>inv.snap().state==='clean');
out.inventoryClean=inv.snap();

// 2. Non-empty findings (mandatory conflict): visible row with full findings and visibly labeled "Check again" button.
let b=open();
await until('b check',()=>held['/api/catalogue/preview']?.length);
answer('/api/catalogue/preview',conflict);
await until('b findings',()=>b.snap().state==='findings');
out.findings=b.snap();

// 3. Failed check (HTTP 500): visible error notice with visibly labeled "Check again", and clicking it retries.
let c=open();
await until('c check',()=>held['/api/catalogue/preview']?.length);
answer('/api/catalogue/preview',{error:{code:'INTERNAL',message:'Preview service unavailable.'}},500);
await until('c error',()=>c.snap().state==='error');
out.failed=c.snap();
c.action.click();
await until('c retry',()=>held['/api/catalogue/preview']?.length);
out.retrying=c.snap();
answer('/api/catalogue/preview',clean);
await until('c recovered',()=>c.snap().state==='clean');
out.recovered=c.snap();

// 4. Stopped/incomplete cover check (cover_preview + partial): stays visible with warning and "Check again".
let d=open();
await until('d check',()=>held['/api/catalogue/preview']?.length);
answer('/api/catalogue/preview',stoppedCover);
await until('d stopped',()=>d.snap().state==='error');
out.stoppedCover=d.snap();

// 5. STALE_PREVIEW on save after clean hidden check reveals "Check again", then recheck hides and focuses Save.
let e=open();
await until('e check',()=>held['/api/catalogue/preview']?.length);
answer('/api/catalogue/preview',clean);
await until('e clean',()=>e.snap().state==='clean');
e.form.dispatchEvent(new Event('submit'));
await until('e save',()=>held['/api/commands']?.length);
answer('/api/commands',{error:{code:'STALE_PREVIEW',message:'Inputs changed. Recalculate configuration impact.'}},409);
await until('e stale',()=>e.snap().state==='stale');
out.stale=e.snap();
e.action.focus();
e.action.click();
await until('e recheck',()=>held['/api/catalogue/preview']?.length);
answer('/api/catalogue/preview',clean);
await until('e clean again',()=>e.snap().state==='clean');
out.staleRecovered={...e.snap(),saveFocused:document.activeElement===e.submit};

console.log(JSON.stringify(out));
"""


def test_configuration_impact_row_hides_when_clean_and_labels_check_again(client_modules):
    script = FAKE_DOM + RUNNING_CLOCK + VISIBILITY_SCRIPT.replace('DOM', json.dumps((client_modules / 'dom.js').as_uri()), 1).replace(
        'IMPACT', json.dumps((client_modules / 'configuration_impact.js').as_uri()), 1)
    result = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    got = json.loads(result.stdout)
    # Idle and clean checks stay hidden with no "Configuration checked." row and no icon-only reload button.
    assert got['idle']['hidden'] is True and got['idle']['state'] == 'idle'
    assert got['checking'] == {
        'state': 'checking', 'hidden': False, 'text': 'Checking the impact. Nothing has been saved.',
        'actionHidden': True, 'actionDisabled': True, 'actionText': 'Check again', 'actionIsIconOnly': False, 'hasHelp': False,
    }
    for key in ('clean', 'inventoryClean'):
        assert got[key]['hidden'] is True and got[key]['state'] == 'clean'
        assert got[key]['text'] == '' and 'Configuration checked' not in got[key]['text']
        assert got[key]['actionHidden'] is True and got[key]['actionIsIconOnly'] is False and got[key]['hasHelp'] is False
    # Non-empty findings keep the row visible with the conflict details and labeled "Check again".
    assert got['findings']['hidden'] is False and got['findings']['state'] == 'findings'
    assert '1 active rota checked.' in got['findings']['text']
    assert '1 new mandatory conflict. Review before saving.' in got['findings']['text']
    assert 'Sample mandatory conflict.' in got['findings']['text']
    assert got['findings']['actionHidden'] is False and got['findings']['actionDisabled'] is False
    assert got['findings']['actionText'] == 'Check again' and got['findings']['actionIsIconOnly'] is False
    # Failed preview check stays visible with error text and labeled "Check again", which retries cleanly.
    assert got['failed']['hidden'] is False and got['failed']['state'] == 'error'
    assert 'Preview service unavailable.' in got['failed']['text']
    assert got['failed']['actionHidden'] is False and got['failed']['actionDisabled'] is False
    assert got['failed']['actionText'] == 'Check again' and got['failed']['actionIsIconOnly'] is False
    assert got['retrying']['hidden'] is False and got['retrying']['state'] == 'checking'
    assert got['recovered']['hidden'] is True and got['recovered']['state'] == 'clean'
    # Stopped/incomplete cover check stays visible with warning and labeled "Check again".
    assert got['stoppedCover']['hidden'] is False and got['stoppedCover']['state'] == 'error'
    assert 'The full duty impact could not be checked.' in got['stoppedCover']['text']
    assert got['stoppedCover']['actionHidden'] is False and got['stoppedCover']['actionText'] == 'Check again'
    # Stale preview on Save surfaces labeled "Check again"; rechecking cleanly hides the row and focuses Save.
    assert got['stale']['hidden'] is False and got['stale']['state'] == 'stale'
    assert 'Impact preview is out of date.' in got['stale']['text']
    assert got['stale']['actionHidden'] is False and got['stale']['actionText'] == 'Check again'
    assert got['staleRecovered']['hidden'] is True and got['staleRecovered']['state'] == 'clean'
    assert got['staleRecovered']['saveFocused'] is True


def test_catalogue_save_is_independent_of_optional_impact_and_reports_staffing_proposals(client_modules):
    script = FAKE_DOM + RUNNING_CLOCK + r"""
globalThis.window=globalThis;
const events=new EventTarget();
for(const method of ['addEventListener','removeEventListener','dispatchEvent'])window[method]=events[method].bind(events);
const impact=await import(""" + json.dumps((client_modules / 'configuration_impact.js').as_uri()) + r""");
const requests=[];
let release;
const reply=r=>new Response(JSON.stringify(r),{headers:{'Content-Type':'application/json'}});
globalThis.fetch=async(path,options)=>{
  const value=JSON.parse(options.body);
  requests.push([path,value.kind,'expected_fingerprint' in value]);
  if(path==='/api/catalogue/preview')return new Promise(resolve=>{release=()=>resolve(reply({
    source_fingerprint:'preview',staffing_approval_required:true,impacts:[]}));});
  return reply(value.kind==='catalogue.update'?{staffing_proposal:{id:'pending'},message:'Sent for approval.'}:{record:{id:'new'}});
};
const results=[];
for(const kind of ['catalogue.create','catalogue.update','catalogue.update']){
  const form=new N('form');body.append(form);form.reportValidity=form.checkValidity=()=>true;
  let name='Sample';
  const save=impact.configurationImpact(form,()=>({kind,payload:{catalogue:'assignment_types',value:{name}}}),
    {previous:kind==='catalogue.update'?{name:'Old'}:undefined});
  name='Changed';form.dispatchEvent(new Event('input'));
  await new Promise(resolve=>setTimeout(resolve,600));
  const action=form.querySelector('.configuration-impact-body').children.at(-1);
  if(action.hidden||action.textContent!=='Preview impact')throw new Error('Missing preview action');
  if(kind==='catalogue.update'){
    release=null;action.click();await until('optional preview',()=>release);
    if(results.length===2){release();await until('staffing warning',()=>form.textContent.includes('reduces a staffing limit'));}
  }
  results.push(await save());form.remove();
  if(results.length===2)release();
}
// Ending the record still requires a current cover preview, even in a catalogue form.
const form=new N('form');body.append(form);form.reportValidity=form.checkValidity=()=>true;
const end=impact.configurationImpact(form,()=>({kind:'catalogue.update',payload:{catalogue:'assignment_types',value:{active:false}}}),
  {previous:{active:true}});
release=null;form.dispatchEvent(new Event('input'));
await until('automatic cover preview',()=>release);
const saving=end();release();await saving;
console.log(JSON.stringify({requests,results}));
"""
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    got = json.loads(done.stdout)
    assert got['requests'] == [['/api/commands', 'catalogue.create', False]] + [
        ['/api/catalogue/preview', 'catalogue.update', False],
        ['/api/commands', 'catalogue.update', False]] * 2 + [
        ['/api/catalogue/preview', 'catalogue.update', False], ['/api/commands', 'catalogue.update', True]]
    assert got['results'] == [{'count': 1, 'staffingMessage': ''}] + [
        {'count': 1, 'staffingMessage': 'Sent for approval.'}] * 2
