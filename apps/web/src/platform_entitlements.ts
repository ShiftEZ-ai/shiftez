/** Read-only, organisation-local snapshot for the operator's open detail panel. */
import {pageReadSignal,request,sessionChanged} from './api.js';
import {alive,badge,el,factLine,formatDate,ruleFacts,unavailableNote,type BadgeTone,type Child} from './dom.js';
import {PLAN_LIMITS,type PlatformEntitlements,type PlatformQuota,type PlatformQuotaUsage,type PlatformSubscription} from './generated.js';
import {skeleton} from './loading.js';

const SUBSCRIPTION:Record<PlatformEntitlements['status'],[string,BadgeTone]>={
  none:['No subscription','neutral'],trial:['Trial','info'],trial_ended:['Trial ended','warn'],
  active:['Active','ok'],ended:['Ended','warn'],
};
const JOBS={
  solver_jobs:'Auto-schedule jobs per period',ai_jobs:'AI jobs per period',api_jobs:'API jobs per period',
} satisfies Record<Exclude<keyof PlatformQuotaUsage,keyof typeof PLAN_LIMITS>,string>;

function agreement(s:PlatformSubscription){
  const facts:[string,Child][]=[
    ['Plan ID',el('bdi',{},s.plan_id)],['Subscription revision',s.revision],
    ['Billing interval',s.interval==='month'?'Monthly':'Yearly'],['Started',formatDate(s.started_on)],
  ];
  if(s.trial_ends_on)facts.push(['Trial end',formatDate(s.trial_ends_on)]);
  if(s.activated_on)facts.push(['Activated',formatDate(s.activated_on)]);
  if(s.ends_on)facts.push(['Plan end',formatDate(s.ends_on)]);
  return el('details',{},el('summary',{},'Subscription details'),ruleFacts(facts));
}

function quota({used,limit,remaining}:PlatformQuota){
  const count=used.toLocaleString();
  const total=limit===null?`${count} used`:`${count} of ${limit.toLocaleString()}`;
  return factLine([el('strong',{},total),limit===null?(remaining===null?'No limit':'No set limit'):null,
    remaining===null?null:`${remaining.toLocaleString()} left`,
    limit!==null&&used>=limit?badge(used>limit?'Over limit':'At limit','warn'):null]);
}

function counters(labels:typeof PLAN_LIMITS|typeof JOBS,usage:PlatformQuotaUsage){
  return el('dl',{class:'request-facts'},...Object.entries(labels).flatMap(([key,label])=>[
    el('dt',{},label),el('dd',{},quota(usage[key as keyof PlatformQuotaUsage])),
  ]));
}

function snapshot(p:PlatformEntitlements){
  const expired=p.status==='trial_ended'||p.status==='ended';
  return el('div',{class:'plan-uses'},
    factLine([p.subscription?'Subscription':null,badge(...SUBSCRIPTION[p.status]),p.paused?badge('Organisation paused','warn'):null]),
    p.subscription?agreement(p.subscription):null,
    el('h3',{},factLine(['People and departments',expired?badge('No additions','warn'):null])),
    el('span',{class:'muted'},`Local date ${formatDate(p.today)}`),
    counters(PLAN_LIMITS,p.usage),
    el('h3',{},'Job period'),
    ruleFacts([['Local start',formatDate(p.job_period_starts_on)],['Local end (exclusive)',formatDate(p.job_period_ends_on)]]),
    counters(JOBS,p.usage));
}

export function planUsage(organisationId:string,path:string){
  const body=el('div',{'aria-live':'polite'});
  const fold=el('details',{},el('summary',{},'Plan and usage'),body);
  const load=async()=>{
    if(!fold.open||!alive(fold))return;
    const waiting=skeleton('line','Loading plan and usage…');
    body.replaceChildren(waiting);
    // A close, retry or panel replacement retires this request's own loading node.
    const current=()=>fold.open&&alive(waiting);
    try{
      const plan=await request<PlatformEntitlements>(path,{method:'GET',signal:pageReadSignal()});
      if(!current())return;
      if(plan.organisation_id!==organisationId)throw new Error('The organisation did not match.');
      body.replaceChildren(snapshot(plan));
    }catch(e){
      if(current()&&!sessionChanged(e))body.replaceChildren(unavailableNote('plan and usage',e,
        {what:'plan and usage',compact:true,retry:()=>void load()}));
    }
  };
  fold.addEventListener('toggle',()=>{if(fold.open)void load();else body.replaceChildren();});
  return fold;
}
