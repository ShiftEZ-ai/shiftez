import {departmentWeekend,weekdayOptions,el,badge,field,select,check,multiPick,button,note,table,plural,dayRange,formatDate,type Choice} from './dom.js';
import {working} from './loading.js';import {dateRange,dateValue,lastDayIncluded,lastIncludedDate} from './date_picker.js';
import {request} from './api.js';
import {conditionBuilder,orderedTrees,type ConditionField} from './conditions.js';
import {WEEKEND_START_DEFAULT,WEEKEND_DAYS_DEFAULT,GOAL_WINDOWS,MAX_SCORE_INPUT} from './generated.js';
import {RULE_CATALOGUE_V2} from './generated_tables.js';
import type {Conditions,PersonAmount,BalanceGoal,FairnessViewSettings} from './generated.js';

/** The Balance goal sentence: "Count WHAT for WHO over PERIOD aiming for AIM, strength S" (who is the rule scope). */
/** Every measure a fair share goal or the Fairness page counts, named once (the contract's enums: a measure added there
 *  fails the build until it is named here). Sentences use them in lower case. */
export const METRIC_WORDS:Record<BalanceGoal['metric']|NonNullable<FairnessViewSettings['metric']>,string>={duties:'Duties',hours:'Hours',session_units:'Session units',
  weekends:'Weekends worked',overtime_duties:'Overtime duties',overtime_hours:'Overtime hours',lead_turns:'Team lead turns',supervision:'Trainee sessions supervised',
  pair_exposure:'Duties shared with a partner',workload:'Workload',wishes_granted:'Wish points granted',wishes_declined:'Wish points declined',wishes_submitted:'Wish points asked for'};
/** The measures the Balance goal sentence offers (workload has its own built-in goal). */
export const GOAL_METRICS:Choice[]=(['duties','hours','session_units','weekends','overtime_duties','overtime_hours','lead_turns','supervision','pair_exposure'] as const)
  .map(value=>({value,label:METRIC_WORDS[value].toLowerCase()}));
export const GOAL_PERIODS:Choice[]=[{value:'rota',label:'this rota'},{value:'rolling',label:'the last N days'},{value:'month',label:'the calendar month'},
  {value:'quarter',label:'the quarter'},{value:'year',label:'the year'},{value:'block',label:'each person’s rotation block'},{value:'custom',label:'these dates'}];
const AIMS:Choice[]=[{value:'equal_share',label:'an equal share'},{value:'target',label:'a target each'},{value:'max_min',label:'lifting whoever is furthest below their share'}];
const PAIR_AIM:Choice[]=[{value:'min_per_pair',label:'at least N with each partner'}];
const LEAD_AIMS:Choice[]=Object.entries(RULE_CATALOGUE_V2.find(entry=>entry.id==='fair_share')?.setting_option_labels?.aim||{})
  .map(([value,label])=>({value,label}));
const aimsFor=(metric:string)=>metric==='pair_exposure'?PAIR_AIM:metric==='lead_turns'?[...AIMS,...LEAD_AIMS]:AIMS;
/** Advisory strength, shared with the rule form. */
export const STRENGTHS:Choice[]=['low','medium','high','critical'].map(v=>({value:v,label:v[0].toUpperCase()+v.slice(1)}));
/** Offered hours share only overtime (the contract refuses it elsewhere); a new overtime goal suggests it. */
const SHARES:Choice[]=[{value:'available_days',label:'days available in the department'},{value:'equal',label:'equally per person'},{value:'offered',label:'overtime each person offered'}];
const OVERTIME=['overtime_duties','overtime_hours'];

/** Singular forms for Fairness API units and the goal labels used in rule sentences. */
export const UNIT_ONE:Record<string,string>={duties:'duty',units:'unit',weekends:'weekend','overtime duties':'overtime duty','lead turns':'lead turn',
  'trainee sessions supervised':'trainee session supervised','sessions together':'session together','preference points':'preference point',
  hours:'hour','session units':'session unit','weekends worked':'weekend worked','overtime hours':'overtime hour',
  'team lead turns':'team lead turn','duties shared with a partner':'duty shared with a partner'};
/** What a goal counts and over when, in words: "trainee sessions supervised over the calendar month". */
export function goalMeasure(rule:Record<string,any>,amount?:number|null){
  const metric=goalMetric(rule.metric);
  return (amount===1?UNIT_ONE[metric]||metric:metric)+goalOver(rule);
}
export const goalMetric=(metric:string)=>(METRIC_WORDS[metric as keyof typeof METRIC_WORDS]||metric).toLowerCase();
function goalOver(rule:Record<string,any>):string{
  // Only an omitted rule period takes the measure default. A null period on a request is unresolved.
  const defaults=rule.period===undefined&&GOAL_WINDOWS[rule.metric as BalanceGoal['metric']];
  if(defaults)rule=rule.period_days==null&&rule.period_months==null?{...rule,...defaults}:{...rule,period:defaults.period};
  return goalPeriodWords(rule,'sentence');
}
const PERIOD_LABEL:Record<string,string>={rota:'This rota',week:'Week',month:'Calendar month',quarter:'Quarter',year:'Year',block:'Rotation block'};
export const goalDates=(first:string,end:string,zone?:string)=>`${formatDate(first,zone)} – ${formatDate(lastIncludedDate(end),zone)}`;
/** A period in a goal sentence or as a standalone Fairness label. Ends are exclusive in both. */
export function goalPeriodWords(rule:Record<string,any>,style:'sentence'|'label',zone?:string):string{
  const label=style==='label';
  const {period,period_days:days,period_months:months,starts_on:first,ends_on:end}=rule;
  if(period==='rolling'){
    if((days==null)===(months==null))return label?'Rolling window':'';
    const n=days??months,unit=days!=null?'day':'month';
    return (label?'Last ':' over the last ')+(n===1?unit:plural(n,unit));
  }
  if(period==='custom'){
    if(!first||!end)return label?'Custom dates':'';
    return label?goalDates(first,end,zone):' over '+dayRange(first,lastIncludedDate(end));
  }
  if(period==='since')return first?(label?'Since ':' since ')+formatDate(first,zone):label?'Since a date':'';
  if(period==='all_history')return label?'All history':' over all history';
  if(label)return PERIOD_LABEL[period]||'';
  const words=GOAL_PERIODS.find(c=>c.value===period)?.label;
  return words?' over '+words:'';
}
/** The strict aim (checked against the contract's aims). */
export const RANKED_TURNS:BalanceGoal['aim']='tiered_turns';
/** Beside a stored strict order this version cannot write: what it blocks and the way out (the server refuses with the same). */
export const RANKED_OFF='Read-only in this version: ranked fair turns are switched off. Drafts cannot be scheduled or changed while this rule is active; to continue, retire it, then use Refresh draft baseline on each open draft.';
/** What ranked fair turns count: supervised links per named supervisor, or duties once per service group. */
export const RANKED_METRICS:Choice[]=[{value:'pair_exposure',label:'Named supervisor'},{value:'duties',label:'Service group'}];
/** The measure picker in a strict order's words, "Count turns by · Named supervisor / Service group"; its usual words otherwise.
 *  `root` holds the picker and its label (`usual`). */
export function rankedMeasure(root:HTMLElement,usual:string,strict:boolean){
  const input=root.querySelector('select');if(!input)return;
  for(const label of root.querySelectorAll<HTMLElement>('label,.rc-tree-label')){
    const words=label.firstChild;
    if(words&&[usual,'Count turns by'].includes(words.textContent||''))words.textContent=strict?'Count turns by':usual;}
  for(const {value,label} of RANKED_METRICS){
    const option=[...input.options].find(o=>o.value===value);if(!option)continue;
    option.dataset.words??=option.textContent||'';option.textContent=strict?label:option.dataset.words;}
}
export const TURN_PERIODS:Choice[]=[{value:'week',label:'Each week'},{value:'month',label:'Each calendar month'},{value:'rota',label:'Each rota'}];
export const HISTORY_UNITS:Choice[]=[{value:'',label:'No history'},{value:'days',label:'Days'},{value:'weeks',label:'Weeks'},{value:'months',label:'Months'}];
const HISTORY_MAX:Record<string,number>={days:366,weeks:52,months:12};
const MONTH_NAMES=['January','February','March','April','May','June','July','August','September','October','November','December'];
const utc=(day:string)=>new Date(day+'T00:00:00Z'),isoDay=(d:Date)=>d.toISOString().slice(0,10);
const plusDays=(day:string,n:number)=>{const d=utc(day);d.setUTCDate(d.getUTCDate()+n);return isoDay(d);};
/** Calendar months later (or earlier), keeping the day of month where it exists (31 January + 1 month = 28/29 February). */
const plusMonths=(day:string,n:number)=>{const d=utc(day),y=d.getUTCFullYear(),m=d.getUTCMonth()+n;
  return isoDay(new Date(Date.UTC(y,m,Math.min(d.getUTCDate(),new Date(Date.UTC(y,m+1,0)).getUTCDate()))));};
/** The turn period containing `day` and the history before it, as inclusive local dates; the same arithmetic as the
 *  server (packages/domain/fairness.turn_periods and turn_history). A rota period needs the rota's dates. */
export function turnRanges(rule:Record<string,any>,day:string,weekStart:number,rota?:{first:string;end:string}){
  let start:string,end:string;
  if(rule.turn_period==='week'){start=plusDays(day,-(((utc(day).getUTCDay()+6)%7-weekStart+7)%7));end=plusDays(start,7);}
  else if(rule.turn_period==='month'){start=day.slice(0,8)+'01';end=plusMonths(start,1);}
  else if(rota){start=rota.first;end=rota.end;}
  else return null;
  const n=Number(rule.history_length)||0;
  const from=!n?null:rule.history_unit==='months'?plusMonths(start,-n):plusDays(start,-n*(rule.history_unit==='weeks'?7:1));
  return {period:[start,plusDays(end,-1)] as [string,string],history:from?[from,plusDays(start,-1)] as [string,string]:null};
}
/** "12–18 October", "14 September–11 October": local dates without a year, as review and both editors show them. */
export function turnDates([first,last]:[string,string]):string{
  const day=(d:string)=>Number(d.slice(8)),month=(d:string)=>MONTH_NAMES[Number(d.slice(5,7))-1];
  if(first===last)return `${day(first)} ${month(first)}`;
  return first.slice(0,7)===last.slice(0,7)?`${day(first)}–${day(last)} ${month(last)}`:`${day(first)} ${month(first)}–${day(last)} ${month(last)}`;
}
export function turnRangeWords(ranges:{period:[string,string];history:[string,string]|null}):string[]{
  return [`Turn period · ${turnDates(ranges.period)}`,ranges.history?`History · ${turnDates(ranges.history)}`:'History · None'];
}
/** How a ranked line restarts and looks back, in words: "Each week, with 28 days of history before it". */
export function turnSettingWords(rule:Record<string,any>):string{
  const period=TURN_PERIODS.find(c=>c.value===rule.turn_period)?.label||'Each rota';
  const n=Number(rule.history_length)||0,unit=String(rule.history_unit||'day').replace(/s$/,'');
  return `${period}, ${n?`with ${plural(n,unit)} of history before it`:'with no history'}`;
}
/** "Turn period" and "History to include": adjacent, strict-only controls, with the dates they resolve to now.
 *  Read-only shows the stored choice; `read` then returns it unchanged. */
export function turnSettings(given:Record<string,any>,options:{readOnly:boolean;weekStart:number;today:string}){
  const period=select('Turn period',TURN_PERIODS,String(given.turn_period||'week'));
  const unit=select('History to include',HISTORY_UNITS,given.history_length?String(given.history_unit||'days'):'',false);
  const length=field('Length of history','number',String(given.history_length||28),{min:1,max:366,step:1,required:true});
  const resolved=el('p',{class:'hint','aria-live':'polite'});
  const sync=()=>{
    length.wrap.hidden=!unit.input.value;length.input.disabled=options.readOnly||length.wrap.hidden;
    length.input.max=String(HISTORY_MAX[unit.input.value]||366);
    const ranges=turnRanges(current(),options.today,options.weekStart);
    resolved.textContent=ranges?'Now: '+turnRangeWords(ranges).join('. ')+'.':'Each rota is its own turn period; history ends the day before it starts.';
  };
  const current=()=>options.readOnly?{...given}:{turn_period:period.input.value,
    history_length:unit.input.value?Number(length.input.value):0,...(unit.input.value?{history_unit:unit.input.value}:{})};
  for(const input of [period.input,unit.input,length.input]){input.disabled=options.readOnly;input.addEventListener('change',sync);}
  sync();
  return {root:el('div',{class:'goal-line span-2'},period.wrap,unit.wrap,length.wrap,resolved),
    read:()=>({turn_period:current().turn_period,history_length:current().history_length,
      ...(current().history_length?{history_unit:current().history_unit}:{})})};
}
/** Ranked fair turns in words: a strict order, never a strength or a weighted aim. */
export function rankedSentence(rule:Record<string,any>,name:(kind:string,id:string)=>string):string{
  const by=rule.metric==='pair_exposure'?'Named supervisor (supervised links only)'
    :'Service group (a duty once)'+(rule.service_ids?.length?': '+rule.service_ids.map((id:string)=>name('services',id)).join(', '):'');
  const tiers=(rule.tiers||[]).length;
  return `Ranked fair turns · Strict order · Fewest turns first within each tier. Count turns by ${by}; ${plural(tiers,'tier')}. ${turnSettingWords(rule)}.`;
}
/** One plain sentence for a saved goal (rule lists and summaries). */
export function goalSentence(rule:Record<string,any>,name:(kind:string,id:string)=>string):string{
  if(rule.aim===RANKED_TURNS)return rankedSentence(rule,name);
  const what=goalMetric(rule.metric)+(rule.assignment_type_ids?.length?' of '+rule.assignment_type_ids.map((id:string)=>name('assignment_types',id)).join(', '):'')
    +(rule.service_ids?.length?' at '+rule.service_ids.map((id:string)=>name('services',id)).join(', '):'');
  const over=goalOver(rule);
  const own=Object.keys(rule.person_amounts||{}).length,others=own?` (${own} ${own===1?'person has':'people have'} their own)`:'';
  const aim=rule.aim==='min_per_pair'?`at least ${rule.amount} with each partner${others}`:rule.aim==='target'?`a target of ${rule.amount??'a set amount'} each${others}`
    :rule.aim==='max_min'?'lifting whoever is furthest below their share':`an equal share${rule.share_by==='equal'?'':rule.share_by==='offered'?' (pro rata to overtime offered)':' (pro rata to days available)'}`;
  const leadAim=LEAD_AIMS.find(choice=>choice.value===rule.aim);
  return `Count ${what}${over}, aiming for ${aim}.${leadAim?` ${leadAim.label}.`:''} History from published rotas counts.`;
}

/** The sentence builder. `strength` is the form's own strength select, kept in step both ways. `perPerson` makes the
 *  rule-template per-person table (forms.ts perPersonEditor) for own targets. */
export function goalBuilder(given:Record<string,any>,choices:{types:Choice[];services:Choice[];partners:ConditionField[];within?:ConditionField[]},strength:HTMLSelectElement,
  perPerson:(rows:PersonAmount[])=>{wrap:HTMLElement;read:()=>PersonAmount[]},onChange?:()=>void,
  ranked?:{fields:ConditionField[];weekStart:number;today:string}){
  const g:Record<string,any>={metric:'duties',period:'month',aim:'equal_share',share_by:'available_days',pairing:'present',...(given.metric==='weekends'?{weekend_start:WEEKEND_START_DEFAULT,weekend_days:WEEKEND_DAYS_DEFAULT}:departmentWeekend()),distribution:'people',alternation_unit:'session',...given};
  // Ranked fair turns are offered only where this version may save them (`ranked` given), for their two counting units.
  const aimsHere=(metric:string):Choice[]=>[...aimsFor(metric),...(ranked&&RANKED_METRICS.some(c=>c.value===metric)?[{value:String(RANKED_TURNS),label:'Ranked fair turns'}]:[])];
  if(!given.share_by&&OVERTIME.includes(g.metric))g.share_by='offered';
  const metric=select('Count',GOAL_METRICS,g.metric);
  const types=multiPick('Duty types',choices.types.map(c=>({...c,tone:'place'})),g.assignment_type_ids||[],undefined,'any duty type');
  const services=multiPick('Clinics',choices.services.map(c=>({...c,tone:'place'})),g.service_ids||[],undefined,'any clinic');
  const period=select('Over',GOAL_PERIODS,g.period);
  const days=field('Days','number',g.period_days||28,{min:1,max:366,step:1,required:true});
  const from=field('From','date',g.starts_on||''),until=field('Until (included)','date',g.ends_on||'');lastDayIncluded(until.input);const dates=dateRange('Dates',from,until);
  const aim=select('Aiming for',aimsHere(g.metric),g.aim);
  const distribution=select('Share out',[{value:'people',label:'Across people'},{value:'share',label:'Share of duties'}],g.distribution==='share'?'share':'people');
  const within=conditionBuilder(choices.within||choices.partners,g.within||null,{context:'rule'});
  const targetShare=field('Target share (%)','number',g.target_share!=null?Math.round(Number(g.target_share)*10000)/100:50,{min:0,max:100,step:'any',required:true});
  const shareBound=select('Share bound',[{value:'target',label:'Target share'},{value:'maximum',label:'Maximum share (cap)'}],g.share_bound==='maximum'?'maximum':'target');
  const amount=field('Amount','number',g.amount??'',{min:0,max:100000,step:'any'});
  const own=perPerson(Object.entries(g.person_amounts||{}).map(([person_id,amount])=>({person_id,amount:Number(amount)})));
  const share=select('Share by',SHARES,g.share_by);
  const pairing=select('Together means',[{value:'present',label:'on the same session'},{value:'supervised',label:'named supervisor'}],g.pairing);
  const weekendStart=select('Weekend starts',weekdayOptions(),String(g.weekend_start));
  const weekendDays=field('Weekend days','number',g.weekend_days,{min:1,max:3,step:1,required:true});
  const partners=conditionBuilder(choices.partners,g.partners||null);
  const alternationUnit=select('Alternation unit',[{value:'session',label:'Each session'},{value:'day',label:'Whole day (AM + PM together)'}],g.alternation_unit==='day'?'day':'session');
  const sequenceStart=field('Sequence starts on','date',g.sequence_starts_on||'');
  const tolerancePercent=field('Leeway around the aim (%)','number',given.tolerance_percent!==undefined&&given.tolerance_percent!==10?given.tolerance_percent:'',{min:0,max:MAX_SCORE_INPUT,step:'any',placeholder:'10'});
  const toleranceUnits=field('Minimum leeway (units)','number',given.tolerance_units??'',{min:0,max:MAX_SCORE_INPUT,step:'any',placeholder:'Default'});
  const excludeFixed=check('Exclude people on fixed schedules',!!g.exclude_fixed_schedule);
  const ownStrength=select('Strength',STRENGTHS,strength.value||'medium');
  ownStrength.input.addEventListener('change',()=>{strength.value=ownStrength.input.value;strength.dispatchEvent(new Event('change',{bubbles:true}));});
  strength.addEventListener('change',()=>{if(ownStrength.input.value!==strength.value)ownStrength.input.value=strength.value;});
  const word=(text:string)=>el('span',{class:'goal-word'},text);
  const partnerRow=el('div',{class:'goal-line span-2'},word('with partners'),el('div',{class:'audience-conditions'},partners.root),pairing.wrap);
  const weekendRow=el('div',{class:'goal-line'},weekendStart.wrap,weekendDays.wrap);
  const withinRow=el('div',{class:'goal-line span-2'},word('duties in the share'),el('div',{class:'audience-conditions'},within.root),targetShare.wrap,shareBound.wrap);
  const leadRow=el('div',{class:'goal-line'},alternationUnit.wrap,sequenceStart.wrap);
  const toleranceRow=el('div',{class:'goal-line'},tolerancePercent.wrap,toleranceUnits.wrap);
  const tiers=ranked&&orderedTrees('Tier eligibility, in order',ranked.fields,(g.tiers||[]) as Conditions[],'tier'),turns=ranked&&turnSettings(g,{readOnly:false,weekStart:ranked.weekStart,today:ranked.today});
  const strict=el('div',{class:'span-2'},el('p',{class:'goal-word'},'Strict order · Fewest turns first within each tier'),
    ...(tiers?[tiers.wrap]:[]),...(turns?[turns.root]:[]));
  const windowLine=el('div',{class:'goal-line'},word('for the people in Scope, over'),period.wrap,days.wrap,dates);
  const aimLine=el('div',{class:'goal-line'},aim.wrap,distribution.wrap,amount.wrap,share.wrap,ownStrength.wrap);
  const fixedRow=el('div',{class:'goal-line'},excludeFixed.wrap);
  const root=el('div',{class:'goal-sentence span-2','data-goal-builder':''},
    el('div',{class:'goal-line'},metric.wrap,el('div',{class:'field'},el('span',{class:'pick-label'},'of duty types'),types.wrap),el('div',{class:'field'},el('span',{class:'pick-label'},'or at clinics'),services.wrap)),
    weekendRow,partnerRow,
    windowLine,aimLine,withinRow,leadRow,toleranceRow,strict,fixedRow,own.wrap,
    note('History from published rotas (the fairness ledger) counts toward the period. Shares are pro rata to days in the department, excluding leave and away rotations, or to the hours each person offered for overtime.'));
  const sync=()=>{
    const pair=metric.input.value==='pair_exposure',isRanked=aim.input.value===RANKED_TURNS;
    // A strict order counts only its two units: other measures are closed rather than swapping in a weighted aim.
    for(const option of metric.input.options)option.disabled=isRanked&&!RANKED_METRICS.some(c=>c.value===option.value);
    rankedMeasure(metric.wrap,'Count',isRanked);
    const wanted=aimsHere(metric.input.value),current=aim.input.value;
    if(wanted.length!==aim.input.options.length||wanted.some((choice,index)=>choice.value!==aim.input.options[index].value)){
      aim.input.replaceChildren(...wanted.map(c=>el('option',{value:c.value},c.label)));
      aim.input.value=wanted.some(c=>c.value===current)?current:wanted[0].value;
    }
    partnerRow.hidden=!pair;weekendRow.hidden=metric.input.value!=='weekends';
    days.wrap.hidden=period.input.value!=='rolling';days.input.disabled=days.wrap.hidden;
    dates.hidden=period.input.value!=='custom';from.input.required=until.input.required=!dates.hidden;
    amount.wrap.hidden=!['target','min_per_pair'].includes(aim.input.value);amount.input.required=!amount.wrap.hidden;own.wrap.hidden=amount.wrap.hidden;
    const canShare=metric.input.value==='duties'&&aim.input.value==='equal_share';
    distribution.wrap.hidden=!canShare;distribution.input.disabled=!canShare;if(!canShare)distribution.input.value='people';
    const isShare=canShare&&distribution.input.value==='share';
    withinRow.hidden=!isShare;targetShare.input.disabled=!isShare;targetShare.input.required=isShare;
    shareBound.input.disabled=!isShare;if(!isShare)shareBound.input.value='target';
    share.wrap.hidden=!amount.wrap.hidden||isShare;
    const isLead=aim.input.value==='least_used_lead';
    leadRow.hidden=!isLead;alternationUnit.input.disabled=sequenceStart.input.disabled=!isLead;
    const noTolerance=isRanked||aim.input.value==='min_per_pair';
    toleranceRow.hidden=noTolerance;tolerancePercent.input.disabled=toleranceUnits.input.disabled=noTolerance;
    strict.hidden=!isRanked;windowLine.hidden=fixedRow.hidden=isRanked;ownStrength.wrap.hidden=isRanked;
    if(isRanked){amount.wrap.hidden=share.wrap.hidden=own.wrap.hidden=true;amount.input.required=false;}
    pairing.input.disabled=isRanked;if(isRanked&&pair)pairing.input.value='supervised';
    const overtime=OVERTIME.includes(metric.input.value),offered=share.input.querySelector<HTMLOptionElement>('option[value="offered"]')!;
    offered.hidden=offered.disabled=!overtime;if(!overtime&&share.input.value==='offered')share.input.value='available_days';
    onChange?.();
  };
  for(const input of [metric.input,period.input,aim.input,distribution.input,shareBound.input])input.addEventListener('change',sync);
  metric.input.addEventListener('change',()=>{if(OVERTIME.includes(metric.input.value))share.input.value='offered';});
  sync();
  // A goal counts duty types or clinics, not both: choosing one closes the other.
  const trigger=(p:{wrap:HTMLElement})=>p.wrap.querySelector<HTMLButtonElement>('.pick-button')!;
  const close=(b:HTMLButtonElement,shut:boolean,tip:string)=>{b.disabled=shut;if(shut)b.dataset.tip=tip;else delete b.dataset.tip;};
  const exclusive=()=>{close(trigger(services),types.values().length>0,'Clear the duty types to count clinics instead');
    close(trigger(types),services.values().length>0,'Clear the clinics to count duty types instead');};
  for(const p of [types,services])p.wrap.addEventListener('change',exclusive);
  exclusive();
  const read=()=>{
    const m=metric.input.value,p=period.input.value,a=aim.input.value;
    if(a===RANKED_TURNS)return {kind:'balance_goal',metric:m,aim:a,period:'rota',tiers:tiers?.read()||[],...turns!.read(),
      // The duty types and clinics shown are kept for both units; the server says if a combination is unsupported.
      assignment_type_ids:types.values(),service_ids:services.values(),
      ...(m==='pair_exposure'?{partners:partners.read(),pairing:'supervised'}:{})};
    const isShare=m==='duties'&&a==='equal_share'&&distribution.input.value==='share';
    const isLead=a==='least_used_lead';
    const tolPct=a!=='min_per_pair'&&tolerancePercent.input.value!==''?Number(tolerancePercent.input.value):null;
    const tolUnits=a!=='min_per_pair'&&toleranceUnits.input.value!==''?Number(toleranceUnits.input.value):null;
    const seqStart=isLead?dateValue(sequenceStart.input):'';
    return {kind:'balance_goal',metric:m,assignment_type_ids:types.values(),service_ids:services.values(),
      ...(m==='pair_exposure'?{partners:partners.read(),pairing:pairing.input.value}:{}),
      ...(m==='weekends'?{weekend_start:Number(weekendStart.input.value),weekend_days:Number(weekendDays.input.value)}:{}),
      period:p,...(p==='rolling'?{period_days:Number(days.input.value)}:{}),...(p==='custom'?{starts_on:dateValue(from.input),ends_on:dateValue(until.input)}:{}),
      aim:a,...(['target','min_per_pair'].includes(a)?{amount:Number(amount.input.value),person_amounts:Object.fromEntries(own.read().map(r=>[r.person_id,r.amount]))}:{}),
      share_by:share.input.value,
      ...(isShare?{distribution:'share',within:within.read(),target_share:Math.round(Number(targetShare.input.value)*100)/10000,
        ...(shareBound.input.value==='maximum'?{share_bound:'maximum'}:{})}:{}),
      ...(excludeFixed.input.checked?{exclude_fixed_schedule:true}:{}),
      ...(isLead&&alternationUnit.input.value!=='session'?{alternation_unit:alternationUnit.input.value}:{}),
      ...(seqStart?{sequence_starts_on:seqStart}:{}),
      ...(tolPct!==null&&tolPct!==10?{tolerance_percent:tolPct}:{}),
      ...(tolUnits!==null?{tolerance_units:tolUnits}:{})};
  };
  return {root,read,ranked:()=>aim.input.value===RANKED_TURNS};
}

type PreviewRow={person_id:string;name:string;prior:number;planned:number;actual:number;expected:number;low:number;high:number|null;status:string;partner_name?:string;available_days?:number};

/** "Preview on current draft": each person's value now against their aim, on a chosen rota being planned.
 *  A ranked line has no preview (its proof is a whole-rota search): the server refuses it and says to check the draft. */
export function goalPreview(definition:()=>Record<string,unknown>,title:()=>string,workspaceId?:string){
  const pick=select('Draft rota',workspaceId?[{value:workspaceId,label:'This rota'}]:[],workspaceId||'',false,'Choose a draft rota');
  const out=el('div',{class:'goal-preview','aria-live':'polite'});
  let loaded=!!workspaceId;
  const load=async()=>{
    if(loaded)return;loaded=true;
    const list=await request<{workspaces:{id:string;name:string;status:string}[]}>('/api/workspaces?current_only=true&limit=100');
    for(const w of list.workspaces.filter(w=>w.status!=='published'))pick.input.append(el('option',{value:w.id},w.name));
  };
  pick.input.addEventListener('focus',()=>void load());pick.input.addEventListener('pointerdown',()=>void load());
  const run=async()=>{
    await load();
    if(!pick.input.value){const first=[...pick.input.options].find(o=>o.value);if(first)pick.input.value=first.value;}
    if(!pick.input.value){out.replaceChildren(note('No rota is being planned yet.'));return;}
    out.replaceChildren(working('Counting…'));
    try{
      const r=await request<{unit:string;score:number;people:PreviewRow[];pairs:PreviewRow[];history:boolean}>('/api/fairness/preview',
        {method:'POST',body:JSON.stringify({workspace_id:pick.input.value,definition:definition(),name:title()})});
      const status=(s:string)=>badge(({within:'On aim',below:'Below aim',above:'Above aim'} as Record<string,string>)[s]||s,s==='within'?'ok':'warn');
      const rows=r.pairs.length?r.pairs.map(p=>[p.name,p.partner_name||'',String(p.prior),String(p.planned),String(p.actual),`≥ ${p.expected}`,status(p.status)])
        :r.people.map(p=>[p.name,String(p.prior),String(p.planned),String(p.actual),`${p.expected} (${p.low}–${p.high??'…'})`,status(p.status)]);
      const head=r.pairs.length?['Person','Partner','History','This rota','Total','Aim','']:['Person','History','This rota','Total',`Aim (band) · ${r.unit}`,''];
      out.replaceChildren(el('p',{class:'goal-score'},`Goal score ${r.score} / 100`),table(head,rows,'Nobody matches this goal.'));
    }catch(error){out.replaceChildren(note((error as Error).message,'error',error));}
  };
  return el('div',{class:'span-2 goal-preview-box','data-step':'Preview'},el('div',{class:'goal-line'},pick.wrap,button('Preview on current draft',run,'secondary')),out);
}
