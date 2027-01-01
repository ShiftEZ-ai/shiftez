"""Run the actual shared date save with a valid fingerprint and damaged comparison responses."""
import json
import subprocess

from .client_clock import RUNNING_CLOCK
from .test_client_toast_save import FAKE_DOM


def test_date_previews_bind_only_complete_comparisons(client_modules):
    script = FAKE_DOM + RUNNING_CLOCK + r"""
N.prototype.scrollIntoView=function(){};
globalThis.window=globalThis;
const events=new EventTarget();
for(const name of ['addEventListener','removeEventListener','dispatchEvent'])window[name]=events[name].bind(events);
const {configurationImpact}=await import(IMPACT);
const entry={id:'day',name:'Day off',repeat:'once',first_day:'2027-01-01',last_day:'2027-01-01',
  overrides:[],last_day_of_month:false,start_year:null,fixed_duration:false};
const error={severity:'error',message:'Mandatory conflict'};
const warning={severity:'warning',message:'Warning'};
const rota={workspace_id:'w',name:'Draft',status:'draft',before_error_count:0,after_error_count:0,
  before_warning_count:0,after_warning_count:0,introduced:[],resolved:[],recited:[],date_effect_count:0,date_effect_counts:{}};
const source={id:'source',revision:2,year:2026},fp='b'.repeat(64);
async function attempt(kind,entries=[entry],comparison={}){
  const edit=kind==='catalogue.update',copy=kind==='date_set.copy_next_year';
  const value={name:'Holidays',active:true,entries:[entry]};
  const cmd={kind,...(edit||copy?{target_id:source.id,expected_revision:source.revision}:{}),
    payload:copy?{year:source.year}:{catalogue:'date_sets',value}};
  const result={preview:true,committed:false,contract:'catalogue-impact-v1',partial:false,source_fingerprint:fp,
    workspace_count:1,session_count:1,before:edit?{...value,...source}:null,...(copy?{copy_source:source}:{}),
    proposed:{...value,id:edit?source.id:'new',revision:edit?3:1,entries},impacts:[{...rota,...comparison}]};
  const sent=[];
  globalThis.fetch=async(path,options)=>{
    const preview=path==='/api/catalogue/preview';
    if(!preview)sent.push(JSON.parse(options.body).expected_fingerprint===fp?'bound':'unbound');
    return new Response(JSON.stringify(preview?result:{}),{headers:{'Content-Type':'application/json'}});
  };
  const form=new N('form');form.reportValidity=()=>true;body.append(form);
  const save=configurationImpact(form,()=>cmd);
  const steps=[];
  for(let n=0;n<2;n++){
    try{await save();}catch(e){if(e.message&&!e.message.includes('Check the configuration impact'))throw e;}
    const state=form.querySelector('.configuration-impact').getAttribute('data-impact-state');
    steps.push([state,...sent]);
    if(sent.length)break;
  }
  form.remove();
  return steps;
}
const out={};
const cancellation={year:2027,cancelled:true};
const annual={...entry,repeat:'yearly_gregorian',overrides:[cancellation]};
for(const kind of ['date_set.copy_next_year','catalogue.create','catalogue.update']){
  const run=(...args)=>attempt(kind,...args);
  out[kind]={
    healthy:await run(),empty:await run([]),nullEntry:await run([null]),duplicateId:await run([entry,entry]),
    recurring:await run([{...entry,repeat:'yearly_hijri',first_day:'1447-09-01',last_day:'1447-09-30',
      last_day_of_month:true,overrides:[{year:1447,first_day:'2026-02-18',last_day:'2026-03-19'}]}]),
    badDate:await run([{...entry,last_day:'2027-02-31'}]),
    badOverride:await run([{...entry,overrides:[null]}]),
    cancelled:await run([annual]),
    cancelledOnce:await run([{...entry,overrides:[cancellation]}]),
    cancelledMixed:await run([{...annual,overrides:[{...cancellation,first_day:entry.first_day,last_day:entry.last_day}]}]),
    cancelledFalse:await run([{...annual,overrides:[{...cancellation,cancelled:false}]}]),
    cancelledExtra:await run([{...annual,overrides:[{...cancellation,other:true}]}]),
    cancelledInvalidYear:await run([{...annual,overrides:[{...cancellation,year:0}]}]),
    cancelledTwice:await run([{...annual,overrides:[cancellation,cancellation]}]),
    movedOnce:await run([{...entry,overrides:[{year:2027,first_day:entry.first_day,last_day:entry.last_day}]}]),
    lostEffects:await run(undefined,{date_effect_count:1}),
    aggregate:await run(undefined,{date_effect_count:1,date_effect_counts:{suspend:1}}),
    lostErrors:await run(undefined,{after_error_count:2}),
    impossible:await run(undefined,{after_error_count:2,introduced_count:0,resolved_count:0}),
    contradictory:await run(undefined,{introduced:[error]}),
    mismatchedReport:await run(undefined,{proposed_validation:{error_count:1,warning_count:0}}),
    lostWarnings:await run(undefined,{after_warning_count:2}),
    wrongSeverity:await run(undefined,{after_error_count:2,introduced:[warning]}),
    lostResolution:await run(undefined,{before_error_count:1}),
    truncated:await run(undefined,{before_error_count:1,after_error_count:1,introduced_count:1,resolved_count:1,resolved:[error]}),
    grouped:await run(undefined,{after_error_count:2,introduced:[error],introduced_count:1,resolved_count:0}),
    derived:await run(undefined,{after_error_count:1,introduced:[error,warning]}),
    duplicate:await run(undefined,{before_error_count:1,after_error_count:2,introduced_count:0,resolved_count:0}),
    recited:await run(undefined,{before_error_count:1,after_error_count:1,recited:[{code:'RULE',finding_key:fp}]}),
    replacement:await run(undefined,{before_error_count:1,after_error_count:1,introduced:[error],resolved:[error]}),
  };
}
console.log(JSON.stringify(out));
""".replace('IMPACT', json.dumps((client_modules / 'configuration_impact.js').as_uri()))
    result = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    blocked = [['error'], ['error']]
    saved = [['findings', 'bound']]
    reviewed = [['findings'], ['findings', 'bound']]
    expected = dict.fromkeys(('nullEntry', 'duplicateId', 'badDate', 'badOverride', 'lostErrors', 'lostWarnings',
                              'cancelledOnce', 'cancelledMixed', 'cancelledFalse', 'cancelledExtra',
                              'cancelledInvalidYear', 'cancelledTwice',
                              'impossible', 'contradictory', 'mismatchedReport',
                              'wrongSeverity', 'lostResolution', 'truncated'), blocked)
    expected.update(lostEffects=blocked, aggregate=reviewed, healthy=saved, empty=saved, recited=saved, grouped=reviewed, derived=reviewed,
                    duplicate=reviewed, replacement=reviewed)
    assert json.loads(result.stdout) == {
        'date_set.copy_next_year': {**expected, 'recurring': blocked, 'cancelled': blocked, 'movedOnce': blocked},
        'catalogue.create': {**expected, 'recurring': saved, 'cancelled': saved, 'movedOnce': saved},
        'catalogue.update': {**expected, 'recurring': saved, 'cancelled': saved, 'movedOnce': saved},
    }
