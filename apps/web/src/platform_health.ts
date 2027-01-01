/** Console › Health. One observation at a time, without joining organisation or billing records. */
import {get,newest,sessionChanged} from './api.js';
import {
  alive,badge,button,duration,el,factLine,formatDate,formatTime,keptListFailed,plural,ruleFacts,
  sectionHead,statusLabel,table,viewOnlyBadge,type Child,
} from './dom.js';
import {PLAN_LIMITS,type ConsoleJobs,type ConsoleOrganisation,type ConsoleOverview,type ConsolePlan} from './generated.js';
import {renderPager} from './table_view.js';

const PATH='/api/console/overview';
const age=(seconds:number|null)=>seconds===null?'Unknown':duration(seconds);

function serviceFacts(data:ConsoleOverview){
  const {build,worker_state:w,rate_limits:rates}=data;
  const faults=Object.entries(data.operational_faults);
  const health=w.worker_health==='healthy'?badge('Healthy','ok'):badge('Health unknown','warn');
  return ruleFacts([
    ['Build',factLine([
      `Release ${build.deployed_release_id}`,build.version!==build.deployed_release_id&&`API ${build.version}`,
      `Commit ${build.commit??'unknown'}`,`Image ${build.image_digest??'unknown'}`,
    ])],
    ['Workers',factLine([
      health,`${w.workers_running} running`,w.worker_liveness!=='running'&&statusLabel(w.worker_liveness),
      w.worker_health_reason==='unreported_version'&&'Version not reported',
      w.worker_last_seen_age_seconds!==null?`Last seen ${duration(w.worker_last_seen_age_seconds)} ago`:
        w.worker_liveness!=='never_seen'&&'Last seen unknown',
    ])],
    ['Operational faults',faults.length?factLine(faults.map(([code,count])=>
      el('span',{},statusLabel(code),' ',badge(String(count),'err')))):'None recorded'],
    ['Rate pressure',factLine([plural(rates.active_counters,'active counter'),`Peak ${plural(rates.peak_hits,'hit')}`])],
  ]);
}

function planUsage(plan:ConsolePlan|null){
  if(!plan)return badge('Unknown','warn');
  const keys=Object.keys(PLAN_LIMITS) as (keyof typeof PLAN_LIMITS)[];
  return el('div',{},el('strong',{},plan.status==='none'?'No plan':statusLabel(plan.status)),
    plan.plan_id&&el('div',{},el('small',{class:'mono'},plan.plan_id)),
    ...keys.map(key=>{
      const {used,limit}=plan.usage[key];
      const words=limit===null?`${used} · No limit`:`${used} of ${limit}`;
      return el('div',{},PLAN_LIMITS[key],' ',limit!==null&&used>limit?badge(words,'warn'):words);
    }));
}

function stuckJobs(j:ConsoleJobs):Child{
  // Recovery can overlap an expired lease. Keep each signal separate.
  const signals=[
    j.expired_running_job_leases&&plural(j.expired_running_job_leases,'expired lease'),
    j.running_jobs_without_lease_start&&`${j.running_jobs_without_lease_start} without a lease start`,
    j.jobs_waiting_for_recovery&&`${j.jobs_waiting_for_recovery} waiting for recovery`,
  ].filter((s):s is string=>!!s);
  return signals.length?el('div',{},...signals.map(s=>el('div',{},badge(s,'warn')))):'None';
}

function failures(count:number,period:string){
  const words=`${count} failed ${period}`;
  return count?badge(words,'warn'):el('small',{},words);
}
function organisationRow({id,paused,jobs:j,delivery:d,plan}:ConsoleOrganisation):Child[]{
  return [
    el('div',{},paused?badge('Paused','warn'):badge('Active','ok'),el('div',{},el('small',{class:'mono'},id))),
    el('div',{},factLine([`${j.queued} queued`,`${j.running} running`]),
      j.queued>0&&el('div',{},`Oldest ${age(j.oldest_queued_job_age_seconds)}`),
      failures(j.failed_jobs_24h,'in 24 h')),
    stuckJobs(j),
    el('div',{},factLine([`${d.due} due`,`${d.retrying} retrying`]),
      d.due>0&&el('div',{},`Lag ${age(d.lag_seconds)}`),
      failures(d.failed_enqueued_24h,'(queued in last 24 h)')),
    planUsage(plan),
  ];
}

export async function platformHealthPage(target:HTMLElement,zone:string){
  if(!alive(target))return;
  // The page shell owns the initial skeleton, refusal and Retry. Later reads keep the last confirmed page.
  const first=await get<ConsoleOverview>(PATH,{fresh:true});
  if(!alive(target))return;
  const service=el('section',{class:'panel'}),observed=el('span',{class:'muted'}),status=el('div',{role:'status'});
  const pager=el('div'),rows=el('div');
  const read=newest((after?:string)=>get<ConsoleOverview>(after?`${PATH}?${new URLSearchParams({after_id:after})}`:PATH,{fresh:true}));
  // Only commit cursor history on success. Refresh and retry never infer a cursor from the rows.
  let cursors:string[]=[];
  const load=async(path:string[])=>{
    status.replaceChildren('Updating health…');
    let data:ConsoleOverview|undefined;
    try{data=await read(path.at(-1));}
    catch(error){
      if(!sessionChanged(error)&&alive(target))keptListFailed(status,'platform health',error,()=>void load(path));
      return;
    }
    if(!data||!alive(target))return;
    const fromPager=pager.contains(document.activeElement);
    cursors=path;
    draw(data);
    if(fromPager)rows.querySelector<HTMLElement>('.table-scroll')?.focus();
    status.replaceChildren(el('span',{class:'sr-only'},`Health updated. Page ${cursors.length+1}.`));
  };
  function draw(data:ConsoleOverview){
    const {observed_at:at,next_after_id:next}=data;
    observed.textContent=`${statusLabel(data.environment)} · ${data.database_backend} · ${formatDate(at,zone)} ${formatTime(at,zone)}`;
    service.replaceChildren(serviceFacts(data));
    rows.replaceChildren(table(['Organisation ID','Jobs','Stuck jobs','Delivery','Plan and usage'],
      data.organisations.map(organisationRow),cursors.length?'No more organisations.':'No organisations to show.'));
    renderPager(pager,{status:`Page ${cursors.length+1}`,hasPrevious:cursors.length>0,hasNext:next!==null,
      onPrevious:()=>load(cursors.slice(0,-1)),onNext:()=>next&&load([...cursors,next])});
  }
  const header=sectionHead('Service health','',observed,viewOnlyBadge(),button('Refresh',()=>load(cursors)));
  target.append(el('div',{},header,status,service,sectionHead('Organisations','',pager),rows));
  draw(first);
}
