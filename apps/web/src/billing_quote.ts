/** A plan change estimate belongs to just one open confirmation, even on a second visit to the same plan. */
import {ApiError,onSessionChange,pageReadSignal,request} from './api.js';
import {lastDay} from './billing_account.js';
import {button,closeDialog,confirmAction,dayRange,el,failedNote,formatDate,formatTime,ruleFacts} from './dom.js';
import type {BillingPlan,BillingPlanQuote,LiveChange,Subscription} from './generated.js';
import {money} from './money.js';

const changed='Billing details changed. Refresh the plans and choose again.';
const unavailable='Couldn’t verify the estimate. Close this window and choose the plan again.';
const day=(s:string)=>typeof s==='string'&&/^\d{4}-\d\d-\d\d$/.test(s)&&Number.isFinite(Date.parse(s))&&new Date(s).toISOString().slice(0,10)===s;
function instant(s:string){
  return typeof s==='string'&&day(s.slice(0,10))&&/^T(?:[01]\d|2[0-3]):\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)$/.test(s.slice(10))
    &&Number.isFinite(Date.parse(s));
}
function validQuote(q:BillingPlanQuote,plan:BillingPlan,row:Subscription){
  return q&&q.plan_id===plan.id&&q.plan_revision===plan.revision&&q.subscription_id===row.id&&q.subscription_revision===row.revision
    &&q.currency===plan.currency&&day(q.period_starts_on)&&day(q.period_ends_on)&&q.period_starts_on<q.period_ends_on
    &&instant(q.quoted_at)&&[q.charges_minor,q.unused_credit_minor,q.tax_minor,q.amount_minor].every(Number.isSafeInteger)
    &&q.charges_minor>=0&&q.unused_credit_minor>=0
    &&BigInt(q.amount_minor)===BigInt(q.charges_minor)-BigInt(q.unused_credit_minor)+BigInt(q.tax_minor);
}

function estimate(q:BillingPlanQuote){
  const amount=(minor:number)=>money(minor,q.currency);
  return ruleFacts([
    [q.amount_minor<0?'Estimated invoice credit':'Estimated invoice total',el('strong',{},amount(q.amount_minor))],
    ['As of',el('time',{datetime:q.quoted_at},`${formatDate(q.quoted_at,'UTC')} ${formatTime(q.quoted_at,'UTC')} UTC`)],
    ['First period',dayRange(q.period_starts_on,lastDay(q.period_ends_on))],['Charges',amount(q.charges_minor)],
    ['Unused credit',amount(q.unused_credit_minor)],['Tax',amount(q.tax_minor)],
  ]);
}

function problem(e:unknown){
  if(e instanceof ApiError){
    if(e.status===401)return 'Sign in again to check this estimate.';
    if(e.code==='INVOICES_PENDING')return 'Invoicing is still in progress. Choose the plan again when it finishes.';
    if(e.status===404||e.code==='STALE_REVISION'||e.code==='PLAN_UNAVAILABLE'||e.code==='PLAN_UNCHANGED')return changed;
    if(e.status===409)return e.message;
  }
  return unavailable;
}

export function confirmPlanChange(plan:BillingPlan,row:Subscription,today:string,fullPrice:number,terms:HTMLElement,
    current:()=>boolean,save:(reason:string)=>Promise<void>,reload:()=>Promise<void>){
  const query=new URLSearchParams({plan_revision:String(plan.revision),subscription_id:row.id,subscription_revision:String(row.revision)});
  const path=`/api/billing/plans/${encodeURIComponent(plan.id)}/quote?${query}`;
  const status=el('div',{role:'status','aria-atomic':'true'},'Getting the invoice estimate…');
  const summary=el('div',{class:'span-2'},terms,status);
  const stop=new AbortController(),page=pageReadSignal();
  let shown:BillingPlanQuote|null=null,invalid=false;
  confirmAction(`Choose ${plan.name}`,'You agree to the plan price. The estimate may change and excludes your existing balance.',async reason=>{
    // People, tax and the day can change without changing either revision. Never transfer consent to new figures.
    const seen=shown;
    if(!seen||!active())throw new Error(changed);
    const noteBefore=note.value;
    const latest=await read();
    if(!latest||!active())throw new Error('');
    if(seen.unused_credit_minor!==latest.unused_credit_minor||seen.tax_minor!==latest.tax_minor
        ||seen.amount_minor!==latest.amount_minor||seen.period_ends_on!==latest.period_ends_on){
      show(latest);
      throw new Error('The estimate changed. Review it before choosing the plan again.');
    }
    if(note.value!==noteBefore)throw new Error('Your note changed. Check it and choose the plan again.');
    try{await save(reason);}
    catch(e){
      // The form reports command errors. Retire this estimate even when the outcome is uncertain.
      if(active())invalidate(problem(e),e,false);
      throw e;
    }
  },'Choose plan',summary,true);
  const form=summary.closest('form')!,dialog=summary.closest('dialog')!;
  const submit=form.querySelector<HTMLButtonElement>('button.primary[type=submit]')!,note=form.querySelector('textarea')!;
  submit.disabled=true;
  const close=()=>closeDialog(dialog);
  const active=()=>{
    if(invalid||!dialog.open||!dialog.isConnected)return false;
    if(current())return true;
    close();return false;
  };
  const off=onSessionChange(close);
  page.addEventListener('abort',close,{signal:stop.signal});
  dialog.addEventListener('close',()=>{off();stop.abort();},{once:true});
  function invalidate(message:string,error?:unknown,announce=true){
    invalid=true;shown=null;submit.disabled=true;submit.hidden=true;
    status.replaceChildren(...announce?[failedNote(message,error)]:[]);
    if(message===changed)status.append(button('Refresh plans',async()=>{await reload();close();},'secondary'));
  }
  function show(q:BillingPlanQuote){
    shown=q;status.replaceChildren(estimate(q));
  }
  async function read(){
    try{
      // Explicit GET bypasses kept and in-flight replies, including an earlier dialog for this plan.
      const q=await request<BillingPlanQuote>(path,{method:'GET',cache:'no-store',signal:stop.signal});
      if(!active())return null;
      if(!validQuote(q,plan,row))invalidate(unavailable);
      else if(q.period_starts_on!==today||q.charges_minor!==fullPrice)invalidate(changed);
      else return q;
    }catch(e){if(active())invalidate(problem(e),e);}
    return null;
  }
  window.addEventListener('live-changes',e=>{
    const changes=(e as CustomEvent<LiveChange[]|null>).detail;
    if(active()&&(!changes||changes.some(c=>['people','settings','access'].includes(c.scope))))invalidate(changed);
  },{signal:stop.signal});
  void read().then(q=>{if(q&&active()){show(q);submit.disabled=false;}});
  return close;
}
