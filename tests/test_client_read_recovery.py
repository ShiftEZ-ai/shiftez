"""Run the compiled forms, panels and tables with controlled replies and debounce timers."""
import json
import subprocess

from tests.test_client_collection_scroll_paging import COLLECTION_DOM
from tests.test_client_reach_list_repaint import CLONE


def run(client_modules, case):
    script = COLLECTION_DOM + f"const base={json.dumps(client_modules.as_uri() + '/')};" + r"""
import assert from 'node:assert/strict';
const mod=file=>import(new URL(file,base));
const RealDate=Date;
globalThis.Date=class extends RealDate {
  constructor(...args){super(...(args.length?args:['2026-10-08T10:00:00Z']));}
  static now(){return Date.parse('2026-10-08T10:00:00Z');}
};
const timers=new Map();let seq=0;
window.setTimeout=(fn,ms)=>{timers.set(++seq,{fn,ms});return seq;};
window.clearTimeout=id=>timers.delete(id);
const tick=async ms=>{for(const [id,t] of [...timers])if(t.ms===ms){timers.delete(id);t.fn();}await settle();};
const fail=(status=500)=>new Response(JSON.stringify({error:{code:'READ_ERROR',message:'Try again later.'}}),
  {status,headers:{'content-type':'application/json'}});
// Until what a test waits for is there: never a number of turns. A command's body is hashed off the event loop (api.ts
// bodyId), so on a busy machine any number of turns can pass first. `run` ends the script if it never comes; this says what.
const until=async met=>{for(const end=performance.now()+15000;!met();await new Promise(r=>setImmediate(r)))
  assert.ok(performance.now()<end,'Never came: '+met+'\n'+document.body.textContent);await settle();};
const hold=()=>{let send;const promise=new Promise(resolve=>send=resolve);return {promise,send};};
const retry=async(root,what)=>{
  const button=root.querySelectorAll('button').find(b=>b.getAttribute('aria-label')==='Retry loading '+what);
  assert.ok(button&&!button.closest('[hidden]'),root.textContent);
  button.click();await settle();
};
const named=(root,name)=>root.querySelectorAll('input,select').find(n=>n.getAttribute('name')===name);
const change=(field,value)=>{field.value=value;field.dispatchEvent(new Event('change',{bubbles:true}));};
const clear=root=>assert.ok(!root.querySelector('.read-unavailable'),root.textContent);
const matches=N.prototype.matches;
N.prototype.matches=function(s){
  const input=s.match(/^input\[value="?([\w-]+)"?\]$/);
  return input?this.tagName==='INPUT'&&this.value===input[1]:matches.call(this,s);
};
const main=document.createElement('main');main.id='main';body.append(main);
const api=await mod('api.js'),dom=await mod('dom.js'),picker=await mod('date_picker.js');
// A busy button shows its spinner after 300 ms and then keeps it, and stays disabled, for at least 400 ms: on a slow
// machine a test's next press or automatic check met a disabled button and did nothing. Here no work counts as slow.
{
  const {SHOW_AFTER}=await mod('loading.js'),start=globalThis.setTimeout;
  globalThis.setTimeout=(run,ms,...rest)=>ms===SHOW_AFTER?0:start(run,ms,...rest);
}
ctx.me.person_id='p1';ctx.me.roles=['staff'];ctx.me.display_name='Staff 01';
ctx.permits=(...ks)=>ks.some(k=>dom.hasAccess(ctx.me.roles,k));
""" + case + """
await settle();assert.deepEqual(failures,[]);process.exit(0);
"""
    result = subprocess.run(['node', '--expose-gc', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr


def test_rota_retries_overlap_and_prior_rota_without_replacing_draft_or_using_late_metadata(client_modules):
    run(client_modules, r"""
const {workspaceForm}=await mod('forms.js');
const earlier=hold(),overlap=hold();
let mode='error';
const rota=id=>({id,name:id,starts_on:'2026-09-01',ends_on:'2026-10-01',status:'published'});
globalThis.fetch=async path=>{
  if(path.includes('copy_starts_on'))return mode==='error'?fail():json({previous_workspace_id:mode==='empty'?null:mode});
  if(path.includes('view=compact'))return mode==='old'?earlier.promise:mode==='metadata'?fail():json({workspace:rota(mode)});
  if(path.includes('/overlaps'))return mode==='error'?fail():mode==='old'?overlap.promise:
    json({publications:[],drafts:mode==='empty'?[]:[{name:'Current draft'}],suggested_name:'Auto'});
  return json({workspaces:[],coverage_gaps:[],has_more:false});
};
await workspaceForm(ctx,undefined,{starts_on:'2026-11-01',ends_on:'2026-12-01'});await settle();
const dialog=document.querySelector('dialog'),name=named(dialog,'Rota name'),source=named(dialog,'Previous rota');
assert.equal(dialog.querySelectorAll('.read-unavailable').length,2);
change(name,'My draft');mode='metadata';
await retry(dialog,'the previous rota');
assert.match(dialog.textContent,/previous rota.*Retry/);
mode='old';await retry(dialog,'the previous rota');await retry(dialog,'the rota overlap check');
mode='recent';change(named(dialog,'First day'),'2026-11-02');await settle();
assert.equal(source.value,'recent');assert.match(dialog.textContent,/Current draft/);
earlier.send(json({workspace:rota('old')}));overlap.send(fail());await settle();
assert.equal(source.value,'recent');assert.equal(name.value,'My draft');clear(dialog);
mode='empty';change(named(dialog,'First day'),'2026-11-03');await settle();
assert.doesNotMatch(dialog.textContent,/Current draft/);assert.equal(source.value,'');clear(dialog);
""")


def test_policy_date_requires_evidence_and_retry_never_overwrites_input(client_modules):
    run(client_modules, r"""
const {policyForm}=await mod('forms.js');
let answer=()=>fail();
globalThis.fetch=async path=>path.includes('capabilities')?json({rule_kinds:['max_shifts'],always_mandatory_kinds:[]}):answer();
const open=async(scope={})=>{
  await policyForm(ctx,'',scope);await settle();
  const dialog=document.querySelectorAll('dialog').at(-1);
  return [dialog,named(dialog,'Effective from')];
};
const [dialog,start]=await open();
assert.ok(start.required);assert.equal(picker.dateValue(start),'');
const planned=()=>json({workspaces:['2026-10-05','2026-10-02'].map(starts_on=>({starts_on,ends_on:'2026-11-01',status:'draft'}))});
answer=planned;await retry(dialog,'the suggested start date');clear(dialog);
assert.equal(picker.dateValue(start),'2026-10-02');
assert.match(start.closest('.date-range').querySelector('.date-summary').textContent,/2 Oct/);
answer=()=>fail();const [second,manual]=await open();
const pending=hold();answer=()=>pending.promise;await retry(second,'the suggested start date');
change(manual,'2026-10-15');pending.send(planned());await settle();
assert.equal(picker.dateValue(manual),'2026-10-15');clear(second);
answer=()=>json({workspaces:[]});const [empty,today]=await open();
assert.equal(picker.dateValue(today),'2026-10-08');clear(empty);
answer=()=>fail();const [scoped,explicit]=await open({starts_on:'2026-09-30'});
assert.equal(picker.dateValue(explicit),'2026-09-30');clear(scoped);
""")


def test_request_checks_recover_independently_and_preserve_confirmed_clashes(client_modules):
    run(client_modules, r"""
const {availabilityFields}=await mod('forms.js');
let mode='dates';
const pending=hold();
const start='2026-10-08T08:00:00+00:00',end='2026-10-08T16:00:00+00:00';
globalThis.fetch=async path=>{
  if(path.includes('/time/resolve'))return mode==='dates'?fail():json({instant:decodeURIComponent(path).includes('08:00')?start:end});
  if(path.includes('/calendar?'))return mode==='calendar'?fail():json({events:mode==='empty'?[]:[
    {kind:'duty',id:'d1',person_id:'p1',label:'Duty A',location_name:'Room A',start,end}]});
  if(mode==='held')return pending.promise;
  return mode==='requests'?fail():json({items:mode==='empty'?[]:[
    {source:'request',id:'r1',kind:'meeting',start,end}]});
};
availabilityFields(ctx,main,true,{day:'2026-10-08',kinds:['meeting']});
await tick(400);
const clash=main.querySelector('.request-clash');
mode='requests';await retry(clash,'the request dates');
assert.match(clash.textContent,/Duty A/);assert.doesNotMatch(clash.textContent,/already asked/);
mode='calendar';await retry(clash,'duplicate or overlapping requests');
assert.match(clash.textContent,/already asked/);assert.doesNotMatch(clash.textContent,/No duty/);
mode='empty';await retry(clash,'duties on these dates');clear(clash);
assert.match(clash.textContent,/No duty/);assert.doesNotMatch(clash.textContent,/already asked/);
mode='held';const last=named(main,'Request until');
change(last,'2026-10-09');await tick(400);
change(last,'2026-10-10');pending.send(fail());await settle();
assert.equal(clash.textContent,'');
""")


def test_counting_window_discards_old_warnings_before_debounce_and_retries(client_modules):
    run(client_modules, r"""
const {countFields}=await mod('rule_catalogue.js');
const warning={counting_end:'2026-10-12',validity_end:null},read=[],pending=hold();
let check=()=>pending.promise;
const root=countFields({measures:['duties'],periods:['fixed','rolling']},
  {measure:'duties',period:{kind:'fixed',days:7}},true,read,()=>check(),warning);
main.append(root);
const warn=root.querySelector('.rc-count-end');
assert.match(warn.textContent,/Counting ends/);
change(named(root,'Period'),'rolling');assert.equal(warn.hidden,true);
await tick(300);
change(named(root,'Last day (included)'),'2026-10-20');read.forEach(f=>f());
pending.send(warning);await settle();assert.equal(warn.hidden,true);
check=async()=>{throw new Error('Unavailable');};await tick(300);
assert.equal(warn.hidden,false);assert.doesNotMatch(warn.textContent,/Counting ends/);
check=async()=>warning;await retry(root,'the counting window check');await tick(300);
assert.match(warn.textContent,/Counting ends/);clear(root);
check=async()=>null;read.forEach(f=>f());assert.equal(warn.textContent,'');await tick(300);
assert.equal(warn.hidden,true);clear(root);
check=async()=>{throw new api.ApiError('PAGE_LEFT','Left',0);};read.forEach(f=>f());await tick(300);
clear(root);
""")


def test_quota_counts_read_metric_and_period_from_canonical_block_settings(client_modules):
    """The inspector uses settings.block_quota, while flat fields remain a legacy fallback."""
    run(client_modules, r"""
const {countFields}=await mod('rule_catalogue.js');
const root=countFields({measures:['duties','scheduled_hours'],periods:['calendar_week','calendar_month','rolling']},
  {numbers:{min:{value:1,level:'mandatory'}},settings:{block_quota:{metric:'duties',window_alignment:'calendar_month'} }},false,[]);
main.append(root);await settle();
assert.equal(named(root,'Measure').value,'duties');
assert.equal(named(root,'Period').value,'calendar_month');
""")


def test_quota_period_round_trips_whole_blocks_and_rolling_windows(client_modules):
    run(client_modules, r"""
const {countFields}=await mod('rule_catalogue.js');
const dates={starts_on:'2026-09-01',ends_on:'2026-12-01'};
for(const [window,period] of [
  [{window_alignment:'rolling'},{kind:'block'}],
  [{window_days:null},{kind:'block'}],
  [{window_alignment:'rolling',window_days:7},{kind:'rolling',days:7}],
]){
  const line={numbers:{min:{value:2}},settings:{block_quota:{metric:'duties',...window,...dates}}};
  const read=[],root=countFields({measures:['duties'],periods:['block','rolling']},line,true,read);
  main.append(root);
  assert.equal(named(root,'Period').value,period.kind);
  assert.equal(named(root,'Period days').required,period.kind==='rolling');
  read.forEach(f=>f());
  assert.equal(line.measure,'duties');
  assert.deepEqual(line.period,{...period,...dates});
}
""")


def test_overtime_retry_adds_the_kind_and_checks_dates_without_sending(client_modules):
    run(client_modules, r"""
const {requestsPage}=await mod('requests.js');
let mode='error',sent=0;
const held=hold();
globalThis.fetch=async path=>{
  if(path.includes('/overtime-eligibility')){
    if(mode==='error'||mode==='dates'&&path.includes('ends_on=2026-10-09'))return fail();
    if(mode==='hold')return held.promise;
    const eligible=mode!=='none';
    return json({eligible,offers:eligible?[{starts_on:'2026-10-08'}]:[],choices:{services:[],assignment_types:[]}});
  }
  if(path.includes('/commands'))sent++;
  if(path.includes('/requests/all'))return json({items:[],total:0,offset:0,limit:100,has_more:false,counts:{stages:{},to_decide:0}});
  return json({views:[],balances:[]});
};
const open=async()=>{
  await requestsPage(ctx,main,{query:new URLSearchParams('new=1&type=overtime'),setQuery(){},showDay(){}});
  await settle();return document.querySelectorAll('dialog').at(-1);
};
const dialog=await open();
assert.ok(!dialog.querySelector('input[value="overtime"]'));
mode='dates';await retry(dialog,'overtime eligibility');
assert.ok(dialog.querySelector('input[value="overtime"]').checked);
const form=dialog.querySelector('form'),text=form.querySelector('textarea');text.value='Keep this note';
assert.match(form.textContent,/overtime eligibility for these dates/);
form.dispatchEvent(new Event('submit',{cancelable:true}));await settle();assert.equal(sent,0);
mode='none';await retry(form,'overtime eligibility for these dates');
assert.match(form.textContent,/no overtime rule/);clear(form);
const modeField=named(form,'Offer');
mode='ok';change(modeField,'dates');await settle();
assert.match(form.textContent,/Overtime rules cover/);assert.equal(text.value,'Keep this note');
mode='hold';change(modeField,'dates');await settle();change(modeField,'weekly');
held.send(fail());await settle();clear(form);assert.doesNotMatch(form.textContent,/Overtime rules cover/);
mode='ok';change(modeField,'weekly');
form.querySelectorAll('input[type=checkbox]').filter(n=>/^[0-6]$/.test(n.value)).forEach(n=>{n.checked=true;});
const [from,to]=['Starting','Ending (included)'].map(n=>named(form,n));
for(const [last,says] of [['11 Oct 2026',/11 Oct(?: 2026)?: no/],['12 Oct 2026',/ and 1 more day: no/],['13 Oct 2026',/ and 2 more days: no/]]){
  change(from,'8 Oct 2026');change(to,last);await settle();assert.match(form.textContent,says,last);}
assert.equal(sent,0);
dialog.remove();main.replaceChildren();mode='none';api.readAfresh();
const ineligible=await open();clear(ineligible);assert.ok(!ineligible.querySelector('input[value="overtime"]'));
""")


def test_feedback_keeps_direct_link_and_retries_original_and_duplicates_separately(client_modules):
    run(client_modules, r"""
const {feedbackPage,installFeedback}=await mod('feedback.js');
installFeedback({zone:()=>'UTC',pageLabel:()=> 'Home',me:()=>ctx.me,pageInfo:()=>({route:'#feedback'})});
const row=id=>({id,kind:'problem',status:'new',message:'Report '+id,route:'#home',occurrences:1,created_at:'2026-10-08T09:00:00Z'});
let direct=404,original=false,linked=false;
globalThis.fetch=async path=>{
  if(path.includes('/feedback/target'))return direct?fail(direct):json({...row('target'),duplicate_of:'original'});
  if(path.includes('/feedback/original'))return original?json(row('original')):fail();
  if(path.includes('duplicate_of='))return linked?json({rows:[row('other')],total:1}):fail();
  return json({rows:[],total:0,views:[]});
};
const query=new URLSearchParams('open=target&q=keep');
for(const [status,words] of [[404,/Report not found/],[403,/Not available for your role/],[500,/Retry/]]){
  main.replaceChildren();direct=status;
  await feedbackPage(main,{mine:false,query,triage:false,github:false});await settle();
  assert.match(main.textContent,words);
  assert.equal(query.toString(),'open=target&q=keep');
  if(status!==500)assert.doesNotMatch(main.textContent,/Retry/);
}
direct=0;await retry(main,'this report');clear(main);
const links=document.querySelector('.fb-links');
assert.equal(links.querySelectorAll('.read-unavailable').length,2);
original=true;await retry(links,'the original report');
assert.match(links.textContent,/Report original/);assert.match(links.textContent,/Retry/);
linked=true;await retry(links,'linked reports');clear(links);
assert.match(links.textContent,/Report original/);assert.match(links.textContent,/Report other/);
""")


def test_related_selection_stays_pending_until_the_full_scope_answers(client_modules):
    run(client_modules, r"""
const bulk=await mod('bulk.js'),children=await mod('bulk_children.js'),table=await mod('table_view.js');
bulk.setBulkContext({...bulk.bulkContext(),permits:()=>true});
const key=ids=>table.selectionKey('related-memberships',children.parentSelection({collection:'people',ids}));
location.hash='#people/related/memberships?parent=people&of=a,b';
bulk.keepSelection(key(['a','b']),['first','later','removed']);
let scope='failed';
globalThis.fetch=async(path,options)=>{
  if(!path.includes('/bulk/rows'))return json({views:[],count:3});
  const request=JSON.parse(options.body);
  if(request.columns)return scope==='failed'?fail():json({rows:scope==='partial'?[{id:'first'}]:[{id:'first'},{id:'later'}],count:2});
  return json({rows:[{id:'first'}],count:2});
};
await children.relatedPage(main,'memberships');await settle();
main.querySelector('.dt-parent').click();await settle();
document.querySelectorAll('.menu-item').find(b=>b.textContent.includes('Remove b')).click();await settle();
assert.match(main.textContent,/selection is pending/);
assert.deepEqual(bulk.keptSelection(key(['a'])),[]);
scope='partial';await retry(main,'related records');assert.match(main.textContent,/selection is pending/);
assert.deepEqual(bulk.keptSelection(key(['a'])),[]);
scope='ready';await retry(main,'related records');clear(main);
assert.deepEqual(bulk.keptSelection(key(['a'])),['first','later']);
""")


def test_staged_work_reports_known_counts_recovers_and_drops_session_replies(client_modules):
    run(client_modules, r"""
const bulk=await mod('bulk.js'),{stagedNotice}=await mod('openers.js');
let answer=()=>fail();
globalThis.fetch=async()=>answer();
const show=async(own,review)=>{
  bulk.setBulkContext({...bulk.bulkContext(),stagedCount:()=>own,reviewCount:()=>review,identity:()=> 'me'});
  const box=stagedNotice({collection:'contact_types'});main.append(box);await settle();return box;
};
assert.equal((await show(0,0)).hidden,true);
const box=await show(1,1);assert.equal(box.hidden,false);
assert.match(box.textContent,/kept changes and pending reviews/);
const item={payload:{item_kind:'catalogue.update',items:[{}]},expires_at:'2026-10-09T01:00:00Z'};
answer=()=>json({items:[{...item,id:'a',owner_id:'me'},{...item,id:'b',owner_id:'other',status:'waiting'}]});
await retry(box,'kept changes and pending reviews');clear(box);
assert.match(box.textContent,/Resolve/);assert.match(box.textContent,/Review/);
answer=()=>fail();const other=await show(0,1);assert.match(other.textContent,/pending reviews/);
answer=()=>json({items:[]});await retry(other,'pending reviews');assert.equal(other.hidden,true);clear(other);
const late=hold();answer=()=>late.promise;const old=await show(1,0);
api.clearSessionState();late.send(fail());await settle();assert.equal(old.hidden,true);clear(old);
""")


def test_catalogue_previews_retry_the_same_line_and_keep_write_warnings(client_modules):
    run(client_modules, r"""
const {lineEffect}=await mod('rule_check_api.js');
const {checkLines,checkBeforeProposing}=await mod('rule_catalogue.js');
const line={id:'line',measure:'duties',period:{kind:'calendar_week'},numbers:{max:{value:1,level:'mandatory'}},settings:{}};
const e={id:'workload_limit',catalogue_version:2},draft={on:true,lines:[line],day:'2026-10-08'};
const effect=()=>lineEffect(e.id,{catalogue_version:2,line});
const check=()=>checkLines(e,{...draft,reach_preview:false});
const sent=[],checked={issues:[],warnings:[],duplicates:[],overlaps:[]};
let drop='effect';
globalThis.fetch=async(path,opts)=>{
  const endpoint=path.split('/').pop();
  sent.push([endpoint,JSON.parse(opts.body)]);
  if(endpoint===drop)throw new TypeError('No response');
  return json(endpoint==='effect'?{effects:{line:[]}}:checked);
};
const lostEffect=await effect().catch(err=>err);
assert.deepEqual(await check(),checked);
assert.deepEqual(sent[0][1].line,sent[1][1].lines[0]);
drop='check';
assert.deepEqual(await effect(),[]);
let retried;
const propose=()=>checkBeforeProposing([{e,body:draft}],()=>{retried=propose();});
assert.equal(await propose(),null); // A proposal needs a fresh check even after a successful one.
const toast=document.querySelector('.toast');
assert.equal(lostEffect.code,'READ_UNAVAILABLE');
assert.doesNotMatch(lostEffect.message,/may have been saved/i);
assert.match(toast.textContent,/Nothing was proposed.*Connection lost/);
assert.doesNotMatch(toast.textContent,/may have been saved/i);
drop='';
toast.querySelector('.toast-action').click();
assert.deepEqual(await retried,[checked]);
assert.deepEqual(sent.map(([endpoint])=>endpoint),['effect','check','effect','check','check']);
assert.deepEqual(sent[0],sent[2]);assert.deepEqual(sent[1],sent[3]);assert.deepEqual(sent[3],sent[4]);
drop='commands';
await assert.rejects(api.request('/api/commands',{method:'POST',body:JSON.stringify({kind:'rule.propose'})}),
  {code:'NETWORK_UNCERTAIN',message:/may have been saved/i});
""")


def test_catalogue_previews_reject_late_replies_and_keep_session_binding(client_modules):
    run(client_modules, r"""
const {checkLines}=await mod('rule_catalogue.js'),{lineEffect}=await mod('rule_check_api.js');
const {READ_TIMEOUT}=await mod('loading.js');
globalThis.setTimeout=window.setTimeout;globalThis.clearTimeout=window.clearTimeout;
globalThis.fetch=async()=>new Response('{}',{headers:{'X-Session-Id':'session'}});
await api.request('/api/me');
const entry={id:'workload_limit',catalogue_version:2},line={id:'line',numbers:{max:{value:2}}};
const {previewBulk}=await mod('bulk_change.js');
const quota=()=>previewBulk({item_kind:'person.workload.propose',items:[{payload:{line}}],reason:'Check personal quota settings'});
for(const preview of [()=>checkLines(entry,{on:true,lines:[line]}),()=>lineEffect(entry.id,{catalogue_version:2,line}),quota]){
  const late=hold();
  let headers;
  globalThis.fetch=async(path,opts)=>{headers=opts.headers;return late.promise;};
  const answer=preview();
  await tick(READ_TIMEOUT);
  late.send(json({effects:{line:[]}}));
  await assert.rejects(answer,{code:'READ_TIMEOUT'});
  assert.equal(headers.get('X-Session-Id'),'session');
  assert.ok(headers.get('X-CSRF-Token'));
}
globalThis.fetch=async()=>{throw new TypeError('No response');};
await assert.rejects(quota(),{code:'READ_UNAVAILABLE'});
globalThis.fetch=async()=>new Response(JSON.stringify({error:{code:'RULE_CHECK_FAILED',message:'Review this line.'}}),{status:422});
await assert.rejects(lineEffect(entry.id,{catalogue_version:2,line}),{code:'RULE_CHECK_FAILED',status:422});
""")


def test_catalogue_conversion_preview_retries_the_selected_date_and_ignores_older_replies(client_modules):
    run(client_modules, CLONE + r"""
const {ruleCataloguePage}=await mod('rule_catalogue.js'),{RULE_CATALOGUE_V2}=await mod('generated_tables.js');
const entry={...RULE_CATALOGUE_V2.find(e=>e.id==='team_leads'),catalogue_version:2,legacy_leads:1,reach:{},people:0};
ctx.me.roles=['coordinator'];ctx.me.catalogue_version=2;
const earlier=hold(),sent=[];
let answer=()=>earlier.promise;
globalThis.fetch=async(path,opts)=>{
  if(path.includes('/detail?'))return json({entry,day:'2026-10-08'});
  if(opts.method==='POST'){sent.push([path,JSON.parse(opts.body)]);return answer();}
  return json({workspaces:[],views:[]});
};
await ruleCataloguePage(ctx,main,{parts:[entry.id],openTag(){},navigate(){}});
main.querySelectorAll('button').find(b=>b.textContent.includes('Convert into this rule')).click();
await settle();
const dialog=document.querySelector('dialog'),date=named(dialog,'Effective from');
answer=()=>{throw new TypeError('No response');};
change(date,'2026-11-01');await settle();
assert.doesNotMatch(dialog.textContent,/may have been saved/i);
answer=()=>json({duplicates:[],issues:[],lines:[],legacy_lead_conversion:null});
await retry(dialog,'the conversion preview');
earlier.send(fail());await settle();
assert.match(dialog.textContent,/No duty type sets its own lead/);
assert.equal(picker.dateValue(date),'2026-11-01');
assert.equal(sent[1][1].legacy_effective_on,'2026-11-01');
assert.deepEqual(sent[1],sent[2]);
answer=()=>fail(503);
change(date,'2026-12-01');await settle();
assert.match(dialog.textContent,/Try again later/);
assert.equal(dialog.querySelector('.read-failed'),null);
assert.ok(sent.every(([path])=>path==='/api/rules/catalogue/team_leads/check'));
""")


def test_cached_read_restores_connection_and_clears_the_status_strip(client_modules):
    run(client_modules, r"""
const {globalStatusStrip}=await mod('status_strip.js');
const strip=globalStatusStrip(ctx.me,'UTC',()=>{});main.append(strip);
const health=[],sent=[];
let clears=0;
window.addEventListener('server-health',e=>health.push(e.detail));
window.addEventListener('api-status-clear',()=>clears++);
const path='/api/catalogues',tag='"v1"';
const replies=[new Response('{}',{headers:{ETag:tag}}),null,new Response(null,{status:304}),
  ...[429,503].map(status=>new Response('{}',{status,headers:{'Retry-After':'0'}})),new Response(null,{status:304})];
globalThis.fetch=async(url,opts)=>{
  sent.push([url,opts.headers.get('If-None-Match')]);
  const reply=replies.shift();if(!reply)throw new TypeError('Connection lost');return reply;
};
const kept=await api.get(path);
clears=0;
await assert.rejects(api.get(path),{code:'READ_UNAVAILABLE'});
assert.equal(api.serverHealth(),'down');assert.match(strip.textContent,/Connection lost/);
for(const [attempts,done] of [[3,2],[6,3]]){
  assert.equal(await api.get(path),kept);
  assert.deepEqual([api.readsAsked(),api.readsDone()],[attempts,done]);
  assert.deepEqual([api.serverHealth(),clears,strip.hidden],['ok',1,true]);
  assert.deepEqual(health.splice(0),['down','ok']);
  clears=0;
}
assert.deepEqual(sent,[[path,null],...Array(5).fill([path,tag])]);
""")


def test_late_and_quiet_revalidations_preserve_newer_status(client_modules):
    run(client_modules, r"""
const {globalStatusStrip}=await mod('status_strip.js');
const strip=globalStatusStrip(ctx.me,'UTC',()=>{});main.append(strip);
const path='/api/catalogues',late=hold(),same=()=>new Response(null,{status:304});
globalThis.fetch=async()=>new Response('{}',{headers:{ETag:'"v1"'}});
const kept=await api.get(path);
globalThis.fetch=async url=>{if(url===path)return late.promise;throw new TypeError('Connection lost');};
const older=api.get(path);
await assert.rejects(api.get('/api/other'),{code:'READ_UNAVAILABLE'});
late.send(same());
assert.equal(await older,kept);
assert.equal(api.serverHealth(),'down');assert.match(strip.textContent,/Connection lost/);
const delayed=hold();
globalThis.fetch=async url=>url===path?delayed.promise:fail(403);
const beforeDenied=api.get(path);
await assert.rejects(api.get('/api/restricted'),{status:403});
delayed.send(same());
assert.equal(await beforeDenied,kept);
assert.match(strip.textContent,/restricted/);
globalThis.fetch=async()=>same();
assert.equal(await api.get(path,{quiet:true}),kept);
assert.match(strip.textContent,/restricted/);
const aborted=hold(),stop=new AbortController();
globalThis.fetch=async()=>aborted.promise;
const left=api.request(path,{signal:stop.signal});
stop.abort();aborted.send(same());
await assert.rejects(left,{code:'PAGE_LEFT'});
assert.match(strip.textContent,/restricted/);
const stale=hold();
globalThis.fetch=async()=>stale.promise;
const previous=api.request(path);
api.clearSessionState();stale.send(same());
await assert.rejects(previous,{code:'SESSION_CHANGED'});
assert.match(strip.textContent,/restricted/);
""")


def test_occurrence_period_keeps_the_selected_set_and_clears_it_when_switching(client_modules):
    run(client_modules, r"""
const {countFields,wire}=await mod('rule_catalogue.js'),{RULE_CATALOGUE_V2}=await mod('generated_tables.js');
const entry=RULE_CATALOGUE_V2.find(e=>e.id==='workload_limit');
const line={id:'one',numbers:{min:{value:3},max:{value:3}},settings:{block_quota:{
  metric:'duties',window_alignment:'date_set_occurrence',date_set_id:'first'}}};
const read=[],root=countFields(entry,line,true,read,undefined,null,undefined,{},
  [{name:'First',id:'first'},{name:'Second',id:'second'}]);
main.append(root);
const set=named(root,'Date set'),period=named(root,'Period');
assert.equal(period.value,'date_set_occurrence');assert.equal(set.value,'first');assert.equal(set.required,true);
change(set,'second');read.forEach(f=>f());
assert.deepEqual(wire([line],[])[0].period,{kind:'date_set_occurrence',date_set_id:'second'});
const independent=named(root,'Require separate duties for this minimum');
assert.ok(!independent.checked);
independent.checked=true;read.forEach(f=>f());
assert.deepEqual(wire([line],[])[0].period,{kind:'date_set_occurrence',date_set_id:'second',independent_minimum:true});
change(period,'calendar_week');read.forEach(f=>f());
const changed=wire([line],[])[0];
assert.equal(set.required,false);
assert.deepEqual(changed.period,{kind:'calendar_week'});
assert.deepEqual(changed.settings.block_quota,{});
""")
