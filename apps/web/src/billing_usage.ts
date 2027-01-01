/** The period belongs to the organisation. Only pagination.total covers all its jobs. */
import {abortSlot,latestSignal,onSessionChange,request,sessionKey} from './api.js';
import {lastDay} from './billing_account.js';
import {alive,button,couldntLoad,dayRange,duration,el,factLine,failedNote,plural,ruleFacts,statusLabel,type Child} from './dom.js';
import type {JobInput,OrganisationUsage,UsageMetric} from './generated.js';
import {reveal,settle,skeleton} from './loading.js';
import {TERMS} from './terms.js';

// The breakdown keys are open strings. Only known job and status words belong on the page.
const kinds:Record<JobInput['kind'],string>&Record<string,string>={
  generation:TERMS.autoSchedule,validation:TERMS.rotaCheck,feasibility:'Feasibility check',fill_options:'Fill options',
  score_check:'Score check',catalogue_proof:'Catalogue check',planner_preview:'Planner preview',
  generation_sequence:'Auto-schedule sequence',merge_preview:'Merge preview',merge_apply:'Merge',swap_audience:'Swap audience',
};
const states=new Set(['queued','running','succeeded','completed','failed','cancelled']);
const count=(n:unknown):n is number=>typeof n==='number'&&Number.isSafeInteger(n)&&n>=0;

function times(metric:UsageMetric,jobs:number){
  const valid=(n:number,seconds:number|null)=>count(n)&&(n?seconds!==null&&Number.isFinite(seconds)&&seconds>=0:seconds===null);
  if(!valid(metric.measured,metric.total)||!valid(metric.estimated,metric.estimated_total)
    ||!count(metric.missing)||metric.measured+metric.estimated+metric.missing!==jobs)throw new Error('Invalid job times');
  const parts:string[]=[];
  if(metric.total!==null)parts.push(`${duration(metric.total)} (${metric.measured} measured)`);
  if(metric.estimated_total!==null)parts.push(`${duration(metric.estimated_total)} (${metric.estimated} estimated)`);
  if(metric.missing)parts.push(`${metric.missing} unknown`);
  return factLine(parts);
}

type Page={from:string;to:string;offset:number;limit:number};
function results(u:OrganisationUsage,asked:Page|undefined,load:(page:Page)=>void){
  const {starts_on:from,ends_on:to}=u.period,{total,limit,offset,has_more}=u.pagination;
  const day=(date:string)=>/^\d{4}-\d{2}-\d{2}$/.test(date)&&new Date(date).toISOString().slice(0,10)===date;
  if(!day(from)||!day(to)||from>=to||!count(total)||!count(limit)||!limit||!count(offset)
    ||!count(u.jobs)||!count(u.retries)||u.jobs!==Math.min(limit,Math.max(0,total-offset))||has_more!==(offset+limit<total)
    ||offset!==(asked?.offset??0)||asked&&(from!==asked.from||to!==asked.to||limit!==asked.limit)){
    throw new Error('Invalid usage page');
  }
  const summary=ruleFacts([['Period',dayRange(from,lastDay(to))],['Jobs this period',el('strong',{},total.toLocaleString())]]);
  if(!total)return [summary];
  const page=(at:number)=>load({from,to,limit,offset:at});
  const nav=el('div',{class:'actions'},offset?button('Previous',()=>page(Math.max(0,offset-limit))):null,
    has_more?button('Next',()=>page(offset+limit)):null);
  if(!u.jobs)return [summary,nav];
  const facts:[string,Child][]=[];
  let jobs=0;
  for(const [kind,rows] of Object.entries(u.by_kind_status)){
    const statuses=Object.entries(rows).map(([state,n])=>{
      if(!count(n))throw new Error('Invalid job count');
      jobs+=n;
      return `${n} ${states.has(state)?statusLabel(state).toLowerCase():'other'}`;
    });
    facts.push([Object.hasOwn(kinds,kind)?kinds[kind]:'Other jobs',factLine(statuses)]);
  }
  if(jobs!==u.jobs)throw new Error('Incomplete job breakdown');
  const range=u.jobs>1?`Jobs ${(offset+1).toLocaleString()}–${(offset+u.jobs).toLocaleString()}`:`Job ${(offset+1).toLocaleString()}`;
  return [summary,el('h4',{},factLine(['This page',range,plural(u.retries,'retry')])),ruleFacts(facts),
    ruleFacts([['Queue time',times(u.queue_seconds,u.jobs)],['Preparation time',times(u.preparation_seconds,u.jobs)],
      ['Search time',times(u.search_seconds,u.jobs)]]),nav];
}

export function jobUsage(current:()=>boolean){
  const slot='billing-job-usage',session=sessionKey();
  const area=el('section',{id:slot,'aria-label':'Job usage',hidden:true,tabindex:-1,'aria-live':'polite'});
  const toggle=button('Usage history for jobs',()=>{
    if(!area.hidden){abortSlot(slot);return;}
    if(!current()||session!==sessionKey()||!alive(area))return;
    const signal=latestSignal(slot);
    const close=()=>abortSlot(slot,signal),off=onSessionChange(close);
    signal.addEventListener('abort',()=>{
      off();area.hidden=true;area.replaceChildren();toggle.setAttribute('aria-expanded','false');
    },{once:true});
    window.addEventListener('session-expired',close,{signal});
    toggle.setAttribute('aria-expanded','true');area.hidden=false;
    const load=async(page?:Page)=>{
      if(signal.aborted||!current()||!alive(area))return;
      const wait=skeleton('lines','Loading job usage…');
      const paging=area.contains(document.activeElement);
      area.replaceChildren(wait);if(paging)area.focus();
      const query=page?'?'+new URLSearchParams({from:page.from,to:page.to,limit:String(page.limit),offset:String(page.offset)}):'';
      // An explicit GET keeps these on-demand reads out of the app's saved first reads.
      let content:HTMLElement[];
      try{
        const usage=await request<OrganisationUsage>('/api/billing/usage'+query,{method:'GET',signal,quiet:true});
        content=results(usage,page,load);
      }catch(e){
        if(signal.aborted||!current()||!alive(wait))return;
        content=[failedNote(couldntLoad('job usage'),e,()=>void load(page),'job usage')];
      }
      const shown=await settle(wait);
      if(signal.aborted||!current()||!alive(wait))return;
      area.replaceChildren(...content);if(shown)reveal(area);
    };
    void load();
  },'secondary',{'aria-expanded':'false','aria-controls':slot});
  return el('div',{},el('div',{class:'actions'},toggle),area);
}
