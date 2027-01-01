/** Configuration › Plan & billing (the Billing manager's): the organisation's plan, its use against the limits, and the
 *  plans to choose from. Configuration › Plans (the Developer's): the plans every organisation can choose.
 *  Prices are whole numbers of the currency's smallest unit; a choice names the revision that was read, so the server
 *  refuses it when the price changed meanwhile. */
import {alive,area,badge,button,check,confirmAction,el,empty,factLine,field,footerStatus,formButton,formDialog,formatDate,note,notify,opensForm,plural,roleLabel,ruleFacts,sectionHead,select,table,withIcon,type Child} from './dom.js';
import {command,get} from './api.js';
import {kindLabel} from './config_kinds.js';
import {accountParts,billingRows,checkoutArrived,detailsForm,invoiceSettingsForm,lastDay,onlinePaymentForm} from './billing_account.js';
import {digits,money} from './money.js';
import {PERMISSIONS,PLAN_COUNT_LIMITS,PLAN_FIELD_LIMITS,PLAN_LIMITS,PLAN_QUOTA_LIMITS,type BillingAccount,type BillingOverview,type BillingPlan,type BillingPlanInput,type BillingPlanList,type InvoiceSettingsReply,type PlanTerms} from './generated.js';

type Limit=keyof typeof PLAN_LIMITS;
const LIMITS=Object.keys(PLAN_LIMITS) as Limit[];
type Quota=keyof typeof PLAN_QUOTA_LIMITS;
const QUOTAS=Object.keys(PLAN_QUOTA_LIMITS) as Quota[];
const JOB_QUOTAS='Job quotas',NO_LIMIT='No limit';
/** A trial this close to its end is a warning. */
const WARN_DAYS=7,DAY=86_400_000;
const EVERY={month:'a month',year:'a year'} as const;

/** "SAR 500.00 a month + SAR 15.00 for each active person". */
export function priceWords(t:PlanTerms):string{
  const person=t.person_price_minor||0;
  if(!t.price_minor&&!person)return 'Free';
  const each=person?`${money(person,t.currency)} for each active person`:'';
  return t.price_minor?`${money(t.price_minor,t.currency)} ${EVERY[t.interval]}${each?' + '+each:''}`:`${each} ${EVERY[t.interval]}`;
}
/** What a period costs with this many active people. */
export const priceFor=(t:PlanTerms,people:number)=>t.price_minor+(t.person_price_minor||0)*people;
const limitWords=(t:PlanTerms,key:Limit|Quota)=>t.limits?.[key]==null?NO_LIMIT:t.limits[key].toLocaleString();
/** An agreement keeps its own terms, even when the catalogue still lists the same plan ID. */
function quotaFacts(t:PlanTerms):[string,string][]{
  return QUOTAS.some(k=>t.limits?.[k]!=null)
    ?QUOTAS.map(k=>[PLAN_QUOTA_LIMITS[k],limitWords(t,k)])
    :[[JOB_QUOTAS,NO_LIMIT]];
}
function planName(plan:BillingPlan,...marks:Child[]){
  return el('span',{class:'plan-name'},el('strong',{},plan.name),...marks,
    plan.description?el('span',{class:'muted'},plan.description):null,
    ...quotaFacts(plan).map(([label,value])=>el('span',{class:'muted'},label,' ',el('strong',{},value))));
}
const daysTo=(day:string,today:string)=>Math.round((Date.parse(day)-Date.parse(today))/DAY);

type BillingTone='ok'|'info'|'err'|'neutral'|'warn';
type BillingState = 'none'|'trial'|'trial_ended'|'active'|'ended'|'trialing'|'past_due'|'restricted'|'read_only'|'suspended'|'closed';
const STATUS:Record<string,[string,BillingTone]>={
  none:['No plan','neutral'],trial:['Trial','info'],trial_ended:['Trial ended','err'],active:['Active','ok'],ended:['Ended','err'],
  trialing:['Trial','info'],past_due:['Payment past due','err'],restricted:['Restricted','warn'],
  read_only:['Read only','err'],suspended:['Suspended','err'],closed:['Closed','neutral'],
};

type BillingRecord=Record<string,unknown>;
const recordOf=(value:unknown):BillingRecord=>value&&typeof value==='object'&&!Array.isArray(value)?value as BillingRecord:{};
const billingRecord=(value:unknown)=>recordOf(value) as BillingRecord;
const optionalString=(value:unknown)=>typeof value==='string'&&value.trim()?value.trim():null;
const lifecycleOf=(overview:BillingOverview):BillingState=>{
  const subscription=billingRecord(overview.subscription);
  const value=optionalString(subscription.lifecycle_state)||optionalString(subscription.state)||optionalString(billingRecord(overview).lifecycle_state);
  return (value&&value in STATUS?value:overview.status) as BillingState;
};
const safeExternalUrl=(value:unknown)=>{
  const url=optionalString(value);if(!url)return null;
  try{return /^https?:$/i.test(new URL(url).protocol)?url:null;}catch{return null;}
};

/** Estimate the first period after a mid-period plan change. The server remains authoritative for the invoice. */
export function prorationEstimate(overview:BillingOverview,plan:BillingPlan):number|null{
  const current=overview.subscription,starts=current?.period_starts_on,ends=current?.period_ends_on;
  if(!current||!starts||!ends||current.plan_id===plan.id)return null;
  const total=Date.parse(ends)-Date.parse(starts),remaining=Math.max(0,Date.parse(ends)-Date.parse(overview.today));
  if(!Number.isFinite(total)||!Number.isFinite(remaining)||total<=0)return null;
  return Math.round(priceFor(plan,overview.usage.people.used)*Math.min(1,remaining/total));
}
const recoveryState=(state:BillingState)=>state==='past_due'||state==='restricted'||state==='read_only'||state==='suspended';


function usageHistory(overview:BillingOverview):HTMLElement[]{
  const rows=(billingRecord(overview).usage_history);
  if(!Array.isArray(rows)||!rows.length)return [];
  const values=rows.map(row=>{
    const item=billingRecord(row),date=optionalString(item.date)||optionalString(item.as_of)||optionalString(item.period_start);
    const people=Number(item.people??item.active_people),departments=Number(item.departments);
    return {date,people,departments};
  }).filter(row=>!!row.date&&Number.isFinite(row.people)&&Number.isFinite(row.departments));
  return values.length?[el('h3',{},'Usage history'),billingRows(['Date','Active people','Departments'],values.map(row=>[formatDate(row.date!),row.people.toLocaleString(),row.departments.toLocaleString()]))]:[];
}
function usageSummary(overview:BillingOverview):HTMLElement[]{
  const summary=recordOf(billingRecord(overview).usage_summary),period=optionalString(summary.period),headline=optionalString(summary.headline);
  if(!period&&!headline)return [];
  return [el('h3',{},'Usage summary'),el('section',{class:'panel'},ruleFacts([[period?'Period':'Summary',period||headline!],...(period&&headline?[['Summary',headline] as [string,Child]]:[])]))];
}

function useRow(label:string,used:number,limit:number|null):HTMLElement{
  const words=limit===null?used.toLocaleString():`${used.toLocaleString()} of ${limit.toLocaleString()}`;
  return el('div',{class:'plan-use'},el('span',{},label),el('strong',{},words),
    limit===null?null:el('progress',{max:limit,value:Math.min(used,limit),'aria-label':`${label}: ${words}`,class:used>=limit?'full':''}));
}

export async function billingPage(target:HTMLElement,current:()=>boolean){
  const read=()=>Promise.all([get<BillingOverview>('/api/billing'),get<BillingAccount>('/api/billing/account')]);
  let [b,account]=await read();if(!current())return;
  const body=el('div',{class:'billing'});target.append(body);
  const reload=async()=>{const next=await read();if(!alive(body))return;[b,account]=next;draw();};
  /** What the choice costs now, and that a trial costs nothing. */
  function choose(plan:BillingPlan,trial:boolean){
    const cost=money(priceFor(plan,b.usage.people.used),plan.currency),running=b.status==='trial';
    const preview=recordOf(billingRecord(b).proration_preview),previewPlan=optionalString(preview.plan_id);
    const serverPreview=!trial&&(!previewPlan||previewPlan===plan.id)&&Number.isFinite(Number(preview.amount_minor))?Number(preview.amount_minor):null;
    const prorated=trial?null:serverPreview??prorationEstimate(b,plan);
    const ends=running&&b.subscription?.trial_ends_on?formatDate(b.subscription.trial_ends_on):plural(plan.trial_days||0,'day');
    const facts:[string,Child][]=trial?[['Trial',running?`Until ${ends}`:ends],['Price after it, if you choose the plan',priceWords(plan)]]
      :[['Price',priceWords(plan)],[`With ${plural(b.usage.people.used,'active person','active people')}`,`${cost} ${EVERY[plan.interval]}`],...(prorated===null?[]:[['Proration preview',`${money(prorated,plan.currency)} for the remaining period`] as [string,Child]]),['Starts','Today']];
    facts.push(...quotaFacts(plan));
    confirmAction(trial?`Try ${plan.name}`:`Choose ${plan.name}`,trial?'Nothing is charged, and the trial never becomes a paid plan by itself.':'You agree to this price for the organisation.',async reason=>{
      await command('billing.plan.choose',{trial,subscription_revision:b.subscription?.revision??null,reason},plan.id,plan.revision);
      notify(trial?`${plan.name} trial started.`:`${plan.name} chosen.`);await reload();
    },trial?'Start trial':'Choose plan',ruleFacts(facts),true);
  }
  const change=(kind:'end'|'resume')=>async(reason:string)=>{const row=b.subscription!;
    await command('billing.subscription.'+kind,{reason},row.id,row.revision);notify(kind==='end'?'The plan is set to end.':'The plan continues.');await reload();};
  function notices():HTMLElement[]{
    const late=account.invoices.filter(i=>i.status==='overdue');
    return [...late.length?[note(`${late.length===1?`Invoice ${late[0].number} is`:`${late.length} invoices are`} overdue.`,'error')]:[],...planNotices()];
  }
  function planNotices():HTMLElement[]{
    const row=b.subscription,state=lifecycleOf(b);if(!row)return [];
    if(recoveryState(state)){
      const dunning=recordOf(billingRecord(b).dunning),grace=optionalString(dunning.grace_ends_on),message=optionalString(dunning.message);
      return [note(message||`Payment is past due. ${grace?`Resolve it by ${formatDate(grace)} to restore full access.`:'Resolve it to restore full access.'}`,'error')];
    }
    if(state==='closed')return [note('This organisation is closed. Existing data is retained and no new plan changes can be made.','warning')];
    if(b.status==='trial'&&row.trial_ends_on){const left=daysTo(row.trial_ends_on,b.today);
      return left<=WARN_DAYS?[note(`The trial ends in ${plural(left,'day')}. Choose a plan to keep adding people and departments.`,'warning')]:[];}
    if(b.status==='trial_ended'||b.status==='ended')
      return [note(`The ${b.status==='ended'?'plan':'trial'} has ended. Everything already here keeps working; choose a plan to add people or departments.`,'error')];
    return row.ends_on?[note(`The plan ends on ${formatDate(row.ends_on)}.`,'warning')]:[];
  }
  function draw(){
    const row=b.subscription,state=lifecycleOf(b),[words,tone]=STATUS[state]||STATUS.none,live=b.status==='active'&&state==='active',terms=row?.terms;
    const dunning=recordOf(billingRecord(b).dunning),portal=safeExternalUrl(billingRecord(b).portal_url)||safeExternalUrl(dunning.portal_url),recoveryUrl=safeExternalUrl(dunning.recovery_url);
    const recoveryActions=Array.isArray(dunning.recovery_actions)?dunning.recovery_actions.map(action=>{
      const item=recordOf(action),url=safeExternalUrl(item.url);return url?el('a',{href:url,target:'_blank',rel:'noopener noreferrer',class:'button secondary'},optionalString(item.label)||'Resolve payment'):null;
    }).filter(Boolean):[];
    const closure=recordOf(billingRecord(b).closure),closureControls=recordOf(billingRecord(b).closure_controls),canClose=(closure.can_close===true||closureControls.can_close===true||billingRecord(b).can_close===true)&&!!row&&state!=='closed';
    const transition=(to_state:'active'|'closed')=>async(reason:string)=>{
      await command('billing.subscription.transition',{to_state,transition_key:crypto.randomUUID(),reason},row!.id,row!.revision);
      notify(to_state==='closed'?'The organisation is closed.':'The subscription is active again.');await reload();
    };
    const recover=recoveryState(state)&&row?formButton('Restore access',()=>confirmAction('Restore access','Confirm that the payment issue has been resolved.',transition('active'),'Restore access'), 'primary'):null;
    const close=canClose?formButton('Close organisation',()=>confirmAction('Close organisation?','The organisation will keep its data, but no new subscription changes can be made.',transition('closed'),'Close organisation'),'secondary'):null;
    const actions:Child[]= [recover,close,portal?el('a',{href:portal,target:'_blank',rel:'noopener noreferrer',class:'button secondary'},'Billing portal'):null,
      recoveryUrl?el('a',{href:recoveryUrl,target:'_blank',rel:'noopener noreferrer',class:'button secondary'},'Resolve payment'):null,...recoveryActions,...(live&&row?[row.ends_on?formButton('Keep the plan',()=>confirmAction('Keep the plan','It continues at the same price.',change('resume'),'Keep plan',undefined,true),'primary')
      :withIcon(formButton('End plan',()=>confirmAction('End the plan',`It stays until ${formatDate(row.period_ends_on!)}. After that nobody can be added until a plan is chosen.`,change('end'),'End plan')),'close')]:[])].filter(Boolean);
    const facts:[string,Child][]=[['Plan',el('span',{class:'plan-name'},terms?.name||'None',' ',badge(words,tone))]];
    if(terms)facts.push(['Price',priceWords(terms)]);
    if(b.status==='trial'&&row)facts.push(['Trial ends',formatDate(row.trial_ends_on!)]);
    if(live&&row&&terms)facts.push([`This ${terms.interval}, with ${plural(b.usage.people.used,'active person','active people')}`,money(priceFor(terms,b.usage.people.used),terms.currency)],
      ['Current period',factLine([`${formatDate(row.period_starts_on!)} to ${formatDate(lastDay(row.period_ends_on!))}`])]);
    if(terms)facts.push(...quotaFacts(terms));
    const rows=b.plans.map(p=>{
      const same=!!row&&row.plan_id===p.id,on=same&&(b.status==='trial'||live);
      const tries=(p.trial_days||0)>0&&(b.trial_available||b.status==='trial'&&!same);
      const different=on&&terms&&QUOTAS.some(k=>(terms.limits?.[k]??null)!==(p.limits?.[k]??null));
      return [planName(p,on?badge('Current','draft'):null,different?badge('Quotas differ','info'):null),
        priceWords(p),...LIMITS.map(k=>limitWords(p,k)),
        el('div',{class:'actions'},tries?opensForm(button('Start trial',()=>choose(p,true),'small',{'aria-label':`Start a trial of ${p.name}`})):null,
          same&&live?null:opensForm(button('Choose',()=>choose(p,false),'small',{'aria-label':`Choose ${p.name}`})))];});
    body.replaceChildren(sectionHead(kindLabel('billing'),'',formButton('Billing details',()=>detailsForm(account,reload)),...actions),...notices(),
      el('section',{class:'panel'},ruleFacts(facts)),
      el('h3',{},'Use'),el('section',{class:'panel plan-uses'},...LIMITS.map(k=>useRow(PLAN_LIMITS[k],b.usage[k].used,b.usage[k].limit)),useRow('Auto-schedule runs this month',b.auto_schedule_runs,null)),...usageSummary(b),...usageHistory(b),
      el('h3',{},'Plans'),rows.length?billingRows(['Plan','Price',...LIMITS.map(k=>PLAN_LIMITS[k]),''],rows)
        :empty('No plans to choose yet',`A ${roleLabel(PERMISSIONS['billing.plans'][0])} adds them.`,null,'layers'),...accountParts(account,true));
  }
  draw();
  // Back from the provider's page, or a page left open: its answer may be here before its notice is.
  if(account.checkout_open)void checkoutArrived().then(async came=>{if(came&&alive(body)){notify('Payment received.');await reload();}},()=>{});
}

export async function plansPage(target:HTMLElement,current:()=>boolean){
  const read=()=>Promise.all([get<BillingPlanList>('/api/billing/plans').then(x=>x.plans),
    get<InvoiceSettingsReply>('/api/billing/settings')]);
  let [plans,setup]=await read();if(!current())return;
  const body=el('div',{class:'billing'}),count=el('span',{class:'muted'});
  target.append(sectionHead(kindLabel('billing_plans'),'',formButton('Invoice settings',()=>invoiceSettingsForm(setup.settings,reload)),formButton('Online payment',()=>onlinePaymentForm(setup,reload)),withIcon(formButton('Add plan',()=>edit(null),'primary'),'plus')),body,footerStatus(count));
  const reload=async()=>{const next=await read();if(!alive(body))return;[plans,setup]=next;draw();};
  function draw(){
    count.textContent=plural(plans.length,'plan');
    body.replaceChildren(plans.length?table(['Plan','Price',...LIMITS.map(k=>PLAN_LIMITS[k]),'Trial',''],plans.map(p=>[
      planName(p,p.available?null:badge('Not offered','neutral')),
      priceWords(p),...LIMITS.map(k=>limitWords(p,k)),p.trial_days?plural(p.trial_days,'day'):'None',
      el('div',{class:'actions'},formButton('Edit',()=>edit(p),'small',{'aria-label':`Edit ${p.name}`}))]))
      :empty('No plans yet','Until an organisation has a plan, nothing is limited.',null,'layers'),
      ...setup.settings||!plans.length?[]:[note('A plan with a price can be chosen once the invoice settings are saved.','warning')]);
  }
  function edit(p:BillingPlan|null){
    formDialog(p?`Edit ${p.name}`:'Add plan',p?'Organisations already on this plan keep the terms they agreed to.':'',form=>{
      const shown=(minor:number|undefined,currency:string)=>((minor||0)/10**digits(currency)).toFixed(digits(currency));
      const name=field('Name','text',p?.name||'',{required:true,maxLength:160}),about=field('Description','text',p?.description||'',{maxLength:PLAN_FIELD_LIMITS.description});
      const currency=select('Currency',((Intl as unknown as {supportedValuesOf?:(k:string)=>string[]}).supportedValuesOf?.('currency')||['SAR','USD','EUR','GBP']).map(c=>({value:c,label:c})),p?.currency||'');
      const interval=select('Billed',[{value:'month',label:'Every month'},{value:'year',label:'Every year'}],p?.interval||'month');
      const amount=(label:string,minor?:number)=>field(label,'number',p?shown(minor,p.currency):'0',{required:true,min:0,step:'any'});
      const price=amount('Price',p?.price_minor),person=amount('Price for each active person',p?.person_price_minor);
      const countField=(key:Limit|Quota,label:string)=>{
        const initial=String(p?.limits?.[key]??'');
        return {key,initial,...field(label,'number',initial,{...PLAN_COUNT_LIMITS,step:1,placeholder:NO_LIMIT})};
      };
      const limits=LIMITS.map(k=>countField(k,`Most ${PLAN_LIMITS[k].toLowerCase()}`));
      const quotas=QUOTAS.map(k=>countField(k,PLAN_QUOTA_LIMITS[k]));
      const trial=field('Trial days','number',p?.trial_days||0,{required:true,min:0,max:PLAN_FIELD_LIMITS.trial_days,step:1}),offered=check('Offer to organisations',p?.available??false),reason=area('Reason','',2);
      reason.input.required=true;reason.input.minLength=3;reason.input.maxLength=500;
      form.append(name.wrap,about.wrap,currency.wrap,interval.wrap,price.wrap,person.wrap,...limits.map(l=>l.wrap),
        el('fieldset',{class:'form-section'},el('legend',{},JOB_QUOTAS),el('div',{class:'form-grid'},...quotas.map(q=>q.wrap))),
        trial.wrap,offered.wrap,reason.wrap);
      return async()=>{
        const unit=10**digits(currency.input.value),minor=(input:HTMLInputElement|HTMLTextAreaElement|HTMLSelectElement)=>Math.round(Number(input.value)*unit);
        // Saving replaces all limits. Keep omitted and unknown keys distinct from an explicit clear.
        const nextLimits={...p?.limits};
        for(const {key,initial,input} of [...limits,...quotas]){
          if(input.value!==initial||(!p&&key in PLAN_LIMITS))nextLimits[key]=input.value===''?null:Number(input.value);
        }
        const value:BillingPlanInput={name:name.input.value,description:about.input.value,currency:currency.input.value,interval:interval.input.value as 'month'|'year',
          price_minor:minor(price.input),person_price_minor:minor(person.input),trial_days:Number(trial.input.value),limits:nextLimits,
          available:(offered.input as HTMLInputElement).checked,reason:reason.input.value.trim()};
        await command('billing.plan.save',{...value},p?.id,p?.revision);notify('Plan saved.');await reload();};
    },'Save plan');
  }
  draw();
}
