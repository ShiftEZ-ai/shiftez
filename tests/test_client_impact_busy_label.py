"""One status per action: a cover change pressed before its impact was worked out first checks the impact, and its
busy button says so ("Checking impact…", as the status line says "Checking the impact"); it reads "Saving…" only once
the write starts. A save whose impact is already shown says only "Saving…"; a result to read stops the save and gives
the button back. Real compiled dom.ts, loading.ts and configuration_impact.ts in Node, through the one form submit
handler (formInto), with the small fake DOM and virtual clock of the toast test (no real waits)."""
import json
import subprocess

from .test_client_toast_save import CLOCK, FAKE_DOM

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
    script = FAKE_DOM + CLOCK + SCRIPT.replace('DOM', json.dumps((client_modules / 'dom.js').as_uri()), 1).replace(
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


def test_catalogue_save_is_independent_of_optional_impact_and_reports_staffing_proposals(client_modules):
    script = FAKE_DOM + CLOCK + r"""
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
