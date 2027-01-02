"""Search and late events during real Fill options jobs, with controlled server answers and timers."""
import json

import pytest

from tests.test_client_read_recovery import run
from tests.test_client_supervisor_options import SUPERVISION

FILL = SUPERVISION + r"""
const pw=await mod('planner_week.js'),shift=session('duty',[]),days=['2026-10-04'];
ctx.me.roles=['coordinator'];
workspace.validation={findings:[],coverage:[{shift_id:shift.id,required:1,scheduled:0,
  places_open:1,places_needed:1,places_filled:0,status:'gap'}]};
const data={workspace,shifts:[shift],wishes:[]},hooks={
  name:p=>p?.display_name||'',code:p=>p?.id||'',details:()=>{},dnd:n=>n,editable:true,fresh:true,selected:new Set(),
  onSelect:()=>{},refresh:async()=>{},live:()=>data,exchange:()=>{},move:()=>{}};
const reads=[],statuses=[],supervisors=[];
globalThis.fetch=async(path,opts={})=>{
  if(path.startsWith('/api/availability?'))return json({availability:[]});
  if(path==='/health/service')return json({});
  if(path.startsWith('/api/planner/fill-options')){
    const q=JSON.parse(opts.body),reply=hold();
    (q.supervisor_person_id?supervisors:reads).push(reply);
    return reply.promise;
  }
  if(path.startsWith('/api/jobs/'))return json({job:statuses.shift()});
  writes.push([path,opts.body]);return fail(422);
};
let jobId='job';
const submitJob=async(id='job')=>{
  jobId=id;reads.at(-1).send(json({job:{id,kind:'fill_options',status:'queued'}}));await settle();
};
const next=async(status,fields)=>{
  statuses.push({id:jobId,kind:'fill_options',status,...fields});
  window.dispatchEvent(new CustomEvent('jobs-changed',{detail:[jobId]}));await settle();
  assert.equal(statuses.length,0);
};
const row=id=>({person_id:id,display_name:'Synthetic '+id,status:'ok',findings:[]});
const result=(...candidates)=>({workspace_id:workspace.id,workspace_revision:workspace.revision,shift_id:shift.id,
  source_fingerprint:'current',slot:{...at,participation:'staff',overtime:false,segments:[]},candidates});
const page=(...rows)=>next('running',{progress:{result:{...result(...rows),provisional_page:true}}});
const reject=()=>next('failed',{error_code:'STALE_INPUTS'});
const input=()=>main.querySelector('.wk-search,.wg-find');
const type=q=>{input().value=q;input().dispatchEvent(new Event('input',{bubbles:true}));};
const again=()=>main.querySelectorAll('button').find(b=>b.textContent==='Try again');
const said=()=>document.querySelector('#sr-live-polite')?.textContent||'';
"""

OPEN_PANEL = FILL + r"""
const openPanel=async issue=>{
  pw.queueFill(workspace.id,shift.id,undefined,issue);
  main.append(pw.weekGrid(ctx,data,data.shifts,{days,page:0,unit:'week'},()=>{},hooks));await settle();
  assert.equal(reads.length,1);
};
const list=()=>main.querySelector('.wk-cands');
const names=()=>list().querySelectorAll('.wk-cand').map(c=>c.querySelector('strong').textContent);
"""
PANEL = OPEN_PANEL + "await openPanel();"


def test_announce_preserves_both_live_regions_and_checks_freshness_at_delivery(client_modules):
    run(client_modules, r"""
dom.announce('Problem');
dom.announce('New range',true);
await tick(30);
const urgent=document.querySelector('#sr-live'),polite=document.querySelector('#sr-live-polite');
assert.equal(urgent.getAttribute('aria-live'),'assertive');
assert.equal(polite.getAttribute('aria-live'),'polite');
assert.equal(urgent.textContent,'Problem');
assert.equal(polite.textContent,'New range');
let current=true;
dom.announce('Current problem',false,()=>true);
dom.announce('Outdated count',true,()=>current);
current=false;
await tick(30);
assert.equal(urgent.textContent,'Current problem');
assert.equal(polite.textContent,'');
""")


def test_rejected_page_cannot_be_searched_or_announced(client_modules):
    run(client_modules, PANEL + r"""
await submitJob();await page(row('p1'));
assert.deepEqual(names(),['Synthetic p1']);
const assign=list().querySelector('.wk-cand').querySelector('button');
assert.equal(assign.disabled,false);
type('p1');await reject();
assert.ok(again());assert.deepEqual(names(),[]);
type('Synthetic');
assert.deepEqual(names(),[]);assert.ok(again());assert.match(list().textContent,/rota changed/);
assign.click();await tick(400);await tick(30);assert.equal(said(),'');
assert.equal(reads.length,1);assert.deepEqual(writes,[]);
""")


def test_loading_and_failed_queries_survive_repeated_retry(client_modules):
    run(client_modules, PANEL + r"""
type('p1');reads[0].send(fail(422));await settle();
again().click();await settle();
assert.equal(input().value,'p1');assert.equal(reads.length,2);
reads[1].send(fail(422));await settle();type(' s2 ');
again().click();await settle();
assert.equal(input().value,' s2 ');assert.equal(reads.length,3);
await submitJob();await page(row('s2'),row('p1'));
assert.deepEqual(names(),['Synthetic s2']);type('p1');
assert.deepEqual(names(),['Synthetic p1']);assert.ok(list().querySelector('.fix-still'));
await page(row('s3'));type('Synthetic');
assert.equal(list().querySelectorAll('.fix-still').length,1);
await next('succeeded',{result:result(row('s3'))});
const paints=[],replace=list().replaceChildren;
list().replaceChildren=function(...nodes){replace.apply(this,nodes);paints.push(names());};
type('s');
assert.deepEqual(paints,[['Synthetic s3']]);assert.equal(list().querySelector('.fix-still'),null);
await tick(400);await tick(30);assert.equal(said(),'1 can work this session');
assert.equal(reads.length,3);assert.deepEqual(writes,[]);
""")


@pytest.mark.parametrize('outcome', ['failed', 'succeeded'])
def test_late_supervisor_reply_cannot_restore_a_page(client_modules, outcome):
    run(client_modules, PANEL + f"const outcome='{outcome}';" + r"""
await submitJob();
await page({...row('p1'),supervision:{choices:[{supervisor_person_id:'s1',display_name:'Synthetic s1'}]}});
type('Synthetic');change(list().querySelector('select'),'s1');await settle();
assert.equal(supervisors.length,1);
await tick(400);
if(outcome==='failed')await reject();else await next('succeeded',{result:result(row('s2'))});
supervisors[0].send(json(result(row('p1'))));await settle();
assert.deepEqual(names(),outcome==='failed'?[]:['Synthetic s2']);
assert.equal(!!again(),outcome==='failed');await tick(30);assert.equal(said(),'');
assert.deepEqual(writes,[]);
""")


BENCH = r"""
const bench=await mod('wb_bench.js'),grid=document.createElement('div');
N.prototype.scrollTo=function({top}){this.scrollTop=top;};
main.append(grid,bench.peopleBench({ctx,data,days,hooks,grid,dayOf:()=>days[0],hour:()=>8,time:()=>'08:00'},0));
const choose=async()=>{assert.ok(bench.choosePlace(workspace.id,shift.id));await settle();};
const puts=()=>main.querySelectorAll('.wg-put');
"""


@pytest.mark.parametrize('overlap', [False, True])
def test_bench_cannot_replay_panel_rejection_even_on_redraw(client_modules, overlap):
    run(client_modules, PANEL + BENCH + f"const overlap={json.dumps(overlap)};" + r"""
await submitJob();await page(row('p1'));
let old;
if(overlap){
  await choose();assert.equal(puts().length,1);old=puts()[0];
}
await reject();assert.ok(again());
if(!overlap)await choose();
assert.equal(puts().length,0);old?.click();
const searchAndEnd=()=>{
  const box=main.querySelector('.wg-find');
  box.value='Synthetic';box.dispatchEvent(new Event('input',{bubbles:true}));
  const end=new Event('keydown');end.key='End';main.querySelector('.wg-pscroll').dispatchEvent(end);
  assert.equal(puts().length,0);assert.equal(reads.length,2);assert.deepEqual(writes,[]);
};
searchAndEnd();
await choose(); // Rejoins the same pending consumer. Its initial page must be retired too.
searchAndEnd();
reads[1].send(json(result(row('s2'))));await settle();
assert.deepEqual(puts().map(b=>b.getAttribute('aria-label')),['Put Synthetic s2 here']);
assert.ok(again());assert.equal(reads.length,2);assert.deepEqual(writes,[]);
""")


def test_bench_loses_its_own_rows_when_finding_fallback_reports_the_shared_job_stale(client_modules):
    run(client_modules, OPEN_PANEL + "await openPanel({key:'finding',title:'Open place'});" + BENCH + r"""
await submitJob('issue');await next('failed',{error_code:'ISSUE_GONE'});
assert.equal(reads.length,2);
await choose();assert.equal(reads.length,3);
await submitJob('shared');await page(row('p1'));
assert.deepEqual(names(),[]);assert.equal(puts().length,1);
const old=puts()[0];
// The panel's first poll comes before the bench's next progress poll.
reads[1].send(json({job:{id:'shared',kind:'fill_options',status:'queued'}}));await settle();
statuses.push({id:'shared',kind:'fill_options',status:'failed',error_code:'STALE_INPUTS'});
await tick(1000);assert.ok(again());assert.equal(puts().length,0);
old.click();pw.stopAsking('panel');await choose();
await page(row('p1'));assert.equal(puts().length,0);
assert.equal(reads.length,3);assert.deepEqual(writes,[]);
""")


def test_fix_list_drops_borrowed_page_while_its_own_check_continues(client_modules):
    run(client_modules, PANEL + r"""
const fix=pw.inlineFill({data,shift,code:id=>id,stale:()=>{},done:()=>{},more:()=>{}});
main.append(fix);await settle();
reads[0].send(json({job:{id:'job',kind:'fill_options',status:'queued'}}));await settle();
await page(row('p1'));
const assign=fix.querySelector('.wk-cand').querySelector('button');
assert.equal(assign.disabled,false);await reject();assign.click();await settle();
assert.equal(fix.querySelector('.wk-cand'),null);assert.ok(again());assert.deepEqual(writes,[]);
await submitJob('fresh');await page(row('s2'));
assert.equal(fix.querySelector('.wk-cand').querySelector('strong').textContent,'Synthetic s2');
assert.deepEqual(names(),[]);assert.ok(again());
await next('succeeded',{result:result(row('s3'))});
assert.equal(fix.querySelector('.wk-cand').querySelector('strong').textContent,'Synthetic s3');
assert.equal(reads.length,2);assert.deepEqual(writes,[]);
""")


def test_bench_search_and_end_cannot_restore_rejected_rows(client_modules):
    run(client_modules, FILL + BENCH + r"""
await choose();
await submitJob();await page(...Array.from({length:30},(_,i)=>row(String(i))));
type('Synthetic');
const visible=main.querySelectorAll('.wg-put');
assert.equal(main.querySelector('.wg-pbody').getAttribute('aria-rowcount'),'31');
assert.ok(visible.length>0&&visible.length<30);await reject();assert.ok(again());
const scroller=main.querySelector('.wg-pscroll');
scroller.scrollTop=2000;scroller.clientHeight=500;scroller.dispatchEvent(new Event('scroll'));
const end=new Event('keydown');end.key='End';scroller.dispatchEvent(end);
assert.equal(main.querySelectorAll('.wg-put').length,0);
type('Synthetic 2');assert.ok(again());assert.equal(main.querySelectorAll('.wg-put').length,0);
visible[0].click();await settle();
assert.equal(reads.length,1);assert.deepEqual(writes,[]);
""")


def test_fix_list_preserves_check_again_after_failure(client_modules):
    run(client_modules, FILL + r"""
let checked=0;
main.append(pw.inlineFill({data,shift,code:id=>id,stale:()=>checked++,done:()=>{},more:()=>{}}));await settle();
await submitJob();await page(row('p1'));
const assign=main.querySelector('.wk-cand').querySelector('button');
assert.equal(assign.disabled,false);assert.ok(main.querySelector('.fix-still'));
await reject();assign.click();await settle();
assert.equal(main.querySelector('.wk-cand'),null);assert.equal(main.querySelector('.fix-still'),null);
main.querySelectorAll('button').find(b=>b.textContent==='Check again').click();
assert.equal(checked,1);assert.equal(reads.length,1);assert.deepEqual(writes,[]);
""")


def test_current_provisional_assignment_uses_checked_stamp_once(client_modules):
    run(client_modules, PANEL + r"""
await submitJob();await page({...row('p1'),assignment_stamp:'checked'},row('s2'));
const save=hold(),sent=hold(),serve=globalThis.fetch;
globalThis.fetch=async(path,opts)=>{
  if(path!=='/api/commands')return serve(path,opts);
  writes.push(JSON.parse(opts.body));sent.send();return save.promise;
};
const press=()=>list().querySelector('.wk-cand').querySelector('button').click();
type('p1');press();await sent.promise;
assert.equal(list().getAttribute('aria-busy'),'true');
type('s2');press();await settle();
assert.deepEqual(writes.map(q=>[q.kind,q.expected_revision,q.expected_fingerprint,q.payload.participants[0].person_id]),
  [['shift.update',4,'checked','p1']]);
save.send(fail(422));await settle();
assert.equal(list().getAttribute('aria-busy'),'false');assert.equal(writes.length,1);
""")
