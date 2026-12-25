/** Configuration › Auto-schedule & scoring: the department defaults every run starts from. The first tab is what an admin
 *  decides, each with what it leads to in plain words: what matters most, what a run may change, how long it may take.
 *  The numbers behind them are on Fine tuning. Words are in settings_defs.ts, rows in settings_rows.ts; one run's own
 *  choices are the run card's (generation_options.ts holds what both use). */
import {armed,button,formButton,confirmAction,duration,el,field,formatDate,historyDialog,icon,notify,probeValidity,tabs,whenPageMounts,type Choice} from './dom.js';
import {command,get} from './api.js';
import {GENERATION_CONTROL_DEFAULTS,GENERATION_FILL_FIELDS,GENERATION_STOP_FIELDS,GENERATION_TIME_FIELDS,MAX_SCORE_INPUT,MAX_WISH_POINTS,SCORE_WEIGHT_HELP,SCORE_WEIGHT_LABELS,STRENGTH_LABELS,WISH_PRIORITY_FIELDS,type GenerationOptions} from './generated.js';
import {CONFLICT_COST,DEFAULT_PRESET,GENERATION_CHOICES,PRESETS,animationFields,animationSettings,type TimeKey,type Weights} from './generation_options.js';
import {drawnBase} from './settings_base.js';
import {fieldChanges,markDefaults} from './settings_changes.js';
import {AUTO_GROUPS,defOf,same,type Values} from './settings_defs.js';
import {draw,type Base,type Revision,type SettingsHost} from './settings_pages.js';
import {cardChoices,choiceControl,durationControl,numberControl,numbersControl,selectControl,type SettingControl,type SettingEntry} from './settings_rows.js';
import {SHARE_TONES,runTimeline,shareBar,type RunTime,type Share} from './settings_visuals.js';
import type {Row} from './types.js';
import {wishTypeSettingsFields} from './wishes.js';

const KIND='auto_schedule',d=(key:string)=>defOf(KIND,key),PARTS=Object.entries(SCORE_WEIGHT_LABELS) as [string,string][];
const lower=(s:string)=>s[0].toLowerCase()+s.slice(1),list=(words:string[],type:'conjunction'|'disjunction'='conjunction')=>new Intl.ListFormat('en-GB',{type}).format(words);
const OWN='own';

/** The parts of the score by weight, heaviest first; parts of equal weight stand together. */
function ranks(w:Weights):string[][]{
  const out:{n:number;labels:string[]}[]=[];
  for(const [key,label] of PARTS){const n=Number(w[key])||0,at=out.find(x=>x.n===n);if(at)at.labels.push(label);else out.push({n,labels:[label]});}
  return out.filter(x=>x.n>0).sort((a,b)=>b.n-a.n).map(x=>x.labels);
}
/** "Coverage matters most, then rules & targets, then fairness." and what does not count at all. */
export function prioritiesInWords(w:Weights):string{
  const [first,...rest]=ranks(w);if(!first)return '';
  const off=PARTS.filter(([k])=>!(Number(w[k])>0)).map(([,label])=>lower(label));
  return [list(first.map((x,i)=>i?lower(x):x)),first.length>1?' matter most equally':' matters most',...rest.map(r=>`, then ${list(r.map(lower))}${r.length>1?' equally':''}`),'.',
    off.length?` ${list(off).replace(/^./,c=>c.toUpperCase())} ${off.length>1?'do':'does'} not count.`:''].join('');
}
/** When a run ends, in one or two sentences. */
export function timeInWords(v:RunTime):string{
  if([v.search,v.max,v.stall,v.fairness].some(Number.isNaN))return '';
  const early=[v.stall?`after ${duration(v.stall)} without a better schedule${v.fairness>v.stall?` (${duration(v.fairness)} while fair shares still improve)`:''}`:'',
    v.gap===''?'':`within ${v.gap}% of the best possible`,v.score===''?'':`at score ${v.score}`].filter(Boolean);
  return `A run searches for up to ${duration(v.search*60)}${early.length?`, and stops sooner ${list(early,'disjunction')}`:', and uses all of it unless the best possible schedule is found'}. Add time can extend it to ${duration(v.max*60)} in all.`;
}

/** Whole percents of a mix, in the contract's order; none while no part counts. */
export function sharesOf(w:Weights):Share[]{const total=PARTS.reduce((n,[k])=>n+(Number(w[k])||0),0);
  return PARTS.map(([key,label])=>({key,label,pct:total?Math.round((Number(w[key])||0)/total*100):0}));}
/** What matters most: the contract's mixes, each drawn as the bar it makes; the chosen one large, with its parts named;
 *  and the five numbers only for a mix of the department's own. */
function prioritiesControl(value:Weights,recommended:Weights):SettingControl{
  const presets=[{key:'recommended',label:'Recommended',weights:recommended},...PRESETS.filter(p=>p.weights&&p.key!==DEFAULT_PRESET).map(p=>({...p,weights:p.weights as Weights}))];
  const matching=(w:Weights)=>presets.find(p=>PARTS.every(([k])=>Number(p.weights[k])===Number(w[k])))?.key||OWN;
  const top=(w:Weights)=>ranks(w).slice(0,2).map(r=>list(r.map(lower))).join(', then ').replace(/^./,c=>c.toUpperCase());
  const parts=PARTS.map(([key,label],i)=>{
    const f=field(`${label} weight`,'number',value[key]??0,{required:true,min:0,max:MAX_SCORE_INPUT,step:1}),share=el('span',{class:'weight-share',id:`${f.input.id}-share`}),help=(SCORE_WEIGHT_HELP as Record<string,string>)[key];
    f.input.setAttribute('aria-describedby',`${share.id} ${f.input.id}-help`);f.wrap.querySelector('label')!.classList.add('sr-only');
    return {key,input:f.input,share,node:el('li',{'data-tip':help},el('span',{class:`share-dot duty-${SHARE_TONES[i]}`,'aria-hidden':'true'}),el('b',{},label),share,el('span',{class:'sr-only',id:`${f.input.id}-help`},help),f.wrap)};});
  const read=():Weights=>Object.fromEntries(parts.map(p=>[p.key,Number(p.input.value)]));
  const problem=el('p',{class:'weights-total warn-text',role:'status'});
  const put=(w:Weights)=>{for(const p of parts)p.input.value=String(w[p.key]??0);};
  const pictureOf=(w:Weights)=>{const b=shareBar('small');b.paint(sharesOf(w));return b.node;},big=shareBar(),mine=shareBar('small');
  const cards=cardChoices([...presets.map(p=>({value:p.key,label:p.label,line:top(p.weights),picture:pictureOf(p.weights)})),{value:OWN,label:'Your own mix',line:'Set the five numbers yourself',picture:mine.node}],matching(value),key=>{
    const p=presets.find(x=>x.key===key);if(p)put(p.weights);paint();});
  const node=el('div',{class:'prio',role:'group'},cards.node,el('div',{class:'prio-whole'},big.node,el('ul',{class:'prio-parts score-weights'},...parts.map(p=>p.node))),problem,
    el('p',{class:'prio-fixed'},icon('lock'),'Safety, must rules and required places always come first.'));
  let own=value;
  const paint=()=>{
    const mix=cards.chosen()===OWN,wrong=parts.some(p=>!probeValidity(p.input)&&!p.input.validity.customError),now=wrong?{}:read(),shares=sharesOf(now),total=shares.some(x=>x.pct>0);
    parts[0].input.setCustomValidity(total||wrong?'':'Give at least one part of the score a weight.');
    if(mix)own=now;big.paint(shares);mine.paint(sharesOf(own));
    parts.forEach((p,i)=>{p.share.textContent=total?shares[i].pct+'%':'';p.input.disabled=!mix;p.input.parentElement!.hidden=!mix;p.node.classList.toggle('off',total&&!shares[i].pct);});
    node.classList.toggle('prio-own',mix);
    problem.textContent=wrong?`Each weight is a whole number from 0 to ${MAX_SCORE_INPUT}.`:total?'':'Give at least one part a weight.';problem.hidden=!problem.textContent;};
  for(const p of parts)p.input.addEventListener('input',paint);
  paint();
  return {node,named:node,wide:true,inputs:()=>[...cards.inputs,...parts.map(p=>p.input)],read,valid:()=>cards.chosen()!==OWN||parts.every(p=>probeValidity(p.input)),
    write:v=>{put(v as Weights);cards.set(matching(v as Weights));paint();node.dispatchEvent(new Event('change',{bubbles:true}));},
    say:v=>presets.find(p=>p.key===matching(v as Weights))?.label||PARTS.map(([k,label])=>`${label} ${(v as Weights)[k]}`).join(', ')};
}

type Bag=Record<string,unknown>;
const at=(o:Bag,path:string)=>path.split('.').reduce<unknown>((x,k)=>(x as Bag|undefined)?.[k],o);
/** The department's generation_defaults as its rows hold them (one path per row; the two preference weights are one row). */
function valuesOf(o:GenerationOptions,extension:number):Values{
  const s=(o.scoring||{}) as Bag,keys=['balance_measure','mode','on_conflict','search_minutes','stop_without_improvement_seconds','max_search_minutes','fairness_plateau_seconds','allocation_order','overtime_penalty','shortlist_width',
    'fill_tier_time_share','first_round_fill_time_share','pair_limit_max_opportunities','diagnostic_seconds','scoring.fairness_worst_off_emphasis','scoring.desired_cover_factor','scoring.wish_budget_points',
    'scoring.wish_period','scoring.wish_debt_cap','scoring.wish_priority_decay','scoring.wish_granted_credit','scoring.wish_history_periods'];
  // In one order whoever wrote them, so a set equal to its default reads as its default.
  const ordered=(of:object,v:unknown)=>Object.fromEntries(Object.keys(of).map(k=>[k,Number((v as Weights|undefined)?.[k])||0]));
  return {...Object.fromEntries(keys.map(k=>[k,at(o as unknown as Bag,k)])),'scoring.weights':ordered(SCORE_WEIGHT_LABELS,s.weights),'scoring.strengths':ordered(STRENGTH_LABELS,s.strengths),target_gap_percent:o.target_gap_percent??'',target_score:o.target_score??'',extension_minutes:extension,
    'scoring.preferences_blend':{mean:s.preferences_mean_weight,worst:s.preferences_worst_weight}};
}
/** Only what changed, back in the contract's shape: the server merges it over the saved defaults, so a setting nobody
 *  touched keeps following its own default. */
export function changedOptions(was:Values,now:Values):GenerationOptions|null{
  const out:Bag={},scoring:Bag={};
  for(const [key,v] of Object.entries(now)){if(key==='extension_minutes'||same(was[key],v))continue;
    if(key==='scoring.preferences_blend'){const b=v as {mean:number;worst:number};scoring.preferences_mean_weight=b.mean;scoring.preferences_worst_weight=b.worst;}
    else if(key.startsWith('scoring.'))scoring[key.slice(8)]=v;else out[key]=v===''?null:v;}
  if(Object.keys(scoring).length)out.scoring=scoring;
  return Object.keys(out).length?out as unknown as GenerationOptions:null;
}

function entries(v:Values,factory:Values,parts:{search:(c:ReturnType<typeof durationControl>)=>void}):SettingEntry[]{
  const n=(k:string)=>v[k] as number,time=(k:TimeKey)=>durationControl(d(k),n(k),GENERATION_TIME_FIELDS[k]),choices=GENERATION_CHOICES as Record<string,Choice[]>;
  const pick=(k:string)=>selectControl(d(k),v[k],choices[k]),name=(k:string,value:string)=>choices[k].find(c=>c.value===value)!.label;
  const number=(k:string,f:{min:number|null;max?:number|null;integer?:boolean},o:{required?:boolean;none?:string}={})=>numberControl(d(k),v[k],{min:f.min??0,...(f.max!=null?{max:f.max}:{}),step:f.integer===false?'any':1,...o});
  const search=time('search_minutes');parts.search(search);
  const rows:[string,SettingControl][]=[
    ['scoring.weights',prioritiesControl(v['scoring.weights'] as Weights,factory['scoring.weights'] as Weights)],
    ['balance_measure',pick('balance_measure')],
    ['mode',choiceControl(d('mode'),v.mode,[{value:'fill_gaps',label:name('mode','fill_gaps'),line:'Only open places are filled.'},
      {value:'rebalance',label:name('mode','rebalance'),line:'People may move. Locked, kept and published stay.'}])],
    ['on_conflict',choiceControl(d('on_conflict'),v.on_conflict,[{value:'report',label:name('on_conflict','report'),line:'Nothing is scheduled. You see the clash.'},
      {value:'continue_flagged',label:name('on_conflict','continue_flagged'),line:CONFLICT_COST}])],
    ['search_minutes',search],['stop_without_improvement_seconds',time('stop_without_improvement_seconds')],['max_search_minutes',time('max_search_minutes')],
    ['fairness_plateau_seconds',time('fairness_plateau_seconds')],
    ...(['target_gap_percent','target_score'] as const).map((k):[string,SettingControl]=>[k,number(k,GENERATION_STOP_FIELDS[k],{required:false,none:'Off'})]),
    ['extension_minutes',time('extension_minutes')],
    ['allocation_order',pick('allocation_order')],
    ['overtime_penalty',number('overtime_penalty',{min:1,max:MAX_SCORE_INPUT})],
    ['scoring.strengths',numbersControl(d('scoring.strengths'),v['scoring.strengths'] as Weights,Object.entries(STRENGTH_LABELS).map(([key,label])=>({key,label,name:`${label} strength (×)`})),{min:1,max:MAX_SCORE_INPUT})],
    ['scoring.fairness_worst_off_emphasis',number('scoring.fairness_worst_off_emphasis',{min:0,max:1,integer:false})],
    ['scoring.desired_cover_factor',number('scoring.desired_cover_factor',{min:0,max:1,integer:false})],
    ['scoring.preferences_blend',numbersControl(d('scoring.preferences_blend'),v['scoring.preferences_blend'] as Weights,[{key:'mean',label:'Average',name:'Average preference weight'},{key:'worst',label:'Least satisfied',name:'Least satisfied preference weight'}],{min:0,max:MAX_SCORE_INPUT})],
    ['shortlist_width',number('shortlist_width',{min:0,max:20})],
    ...(['fill_tier_time_share','first_round_fill_time_share'] as const).map((k):[string,SettingControl]=>[k,number(k,GENERATION_FILL_FIELDS[k])]),
    ['pair_limit_max_opportunities',number('pair_limit_max_opportunities',{min:1,max:1000000})],
    ['diagnostic_seconds',time('diagnostic_seconds')],
    ['scoring.wish_budget_points',number('scoring.wish_budget_points',{min:0,max:MAX_WISH_POINTS})],
    ['scoring.wish_period',pick('scoring.wish_period')],
    ['scoring.wish_debt_cap',number('scoring.wish_debt_cap',{min:1,max:MAX_SCORE_INPUT,integer:false})],
    ...(['wish_priority_decay','wish_granted_credit','wish_history_periods'] as const).map((k):[string,SettingControl]=>[`scoring.${k}`,number(`scoring.${k}`,WISH_PRIORITY_FIELDS[k])]),
  ];
  return rows.map(([k,c])=>[k,c,{fallback:factory[k],shown:k==='scoring.weights'}]);  // Recommended is the first of its cards
}

/** "Weights 35 / 25 / 40 / 10 / 5 · tiers 1 / 3 / 10 / 30" in the contract's order (SCORE_WEIGHT_LABELS, STRENGTH_LABELS). */
const versionWords=(v:Row)=>`${PARTS.map(([k])=>v.weights?.[k]??'–').join(' / ')} · tiers ${Object.keys(STRENGTH_LABELS).map(k=>v.strengths?.[k]??'–').join(' / ')}`;
/** The score's weights and tiers are versioned (score_settings_versions): who, when and why, with Restore (an older
 *  version comes back as a new one, audited, with its own Undo). */
function scoreHistory(host:SettingsHost,department:string,zone:string){let latest:Row|null=null;
  historyDialog('Score settings history','Weights · tiers',async offset=>{
    const r=await get<{versions:Row[];has_more:boolean}>(`/api/score-settings?history=true&limit=100&offset=${offset}`);if(!offset)latest=r.versions[0]||null;
    return {more:r.has_more,versions:r.versions.map(v=>({version:Number(v.revision),saved:formatDate(String(v.effective_from||v.created_at),zone),actor_id:v.actor_id||undefined,reason:String(v.reason||''),
      value:versionWords(v.definition||{}),restore:v.id===latest?.id?undefined:(close:()=>void)=>confirmAction(`Restore version ${v.revision}`,'Scores of existing rotas are recalculated with these weights and tiers.',async reason=>{
        const reply=await command<Row>('score.settings.rollback',{version_id:v.id,reason},department,Number(latest!.revision));close();notify('Score settings restored.');await host.saved(reply);},'Restore')}))};},
  'Each saved change of the score’s part weights and tier values.');}

/** The tab last shown: a save or Discard draws the page again on the same one. Timing's settings are now a decision. */
let shownTab='decides';
const tabOf=(asked:string)=>asked==='timing'?'decides':asked;
export interface AutoscheduleHost extends SettingsHost{/** The draft's Score review, its own tab. */review:()=>HTMLElement;zone:string;/** The tab the address asks for. */asked?:string}

export async function autoscheduleSection(target:HTMLElement,host:AutoscheduleHost,current:()=>boolean){
  const factoryOptions=(await get<{generation_defaults:GenerationOptions}>('/api/policies/capabilities')).generation_defaults;if(!current())return;
  const {department:dept,organisation:org}=host.me(),base:Base&{org:Revision}={dept:drawnBase(dept),org:drawnBase(org)};
  const merged={...factoryOptions,...dept.generation_defaults,scoring:{...factoryOptions.scoring,...(dept.generation_defaults as GenerationOptions|undefined)?.scoring}} as GenerationOptions;
  // Add time's suggested step on a running search: a department run control (generation_controls), not a solve input.
  const step=GENERATION_CONTROL_DEFAULTS.extension_minutes,saved=valuesOf(merged,(dept as Row).display_settings?.generation_controls?.extension_minutes??step),factory=valuesOf(factoryOptions,step);
  let search!:ReturnType<typeof durationControl>,now=saved,show=(_:string)=>{},touched=()=>{};
  const list=entries(saved,factory,{search:c=>{search=c;}}),control=(k:string)=>list.find(([key])=>key===k)![1];
  // The kinds of wish and the live animation build their own fields; they are saved with the rows.
  const wishes=wishTypeSettingsFields((dept as Row).wish_settings?.types),motion=animationFields(animationSettings(dept),()=>{paintMotion();touched();});
  const wishEdits=fieldChanges([wishes.panel]),motionEdits=fieldChanges([motion.root]),paintMotion=markDefaults([motion.root],[animationFields(animationSettings(undefined),()=>{}).root]);
  // The bars say it to the eye; these say it to a screen reader, as it changes.
  const most=el('p',{class:'set-lead sr-only','aria-live':'polite'}),time=el('p',{class:'set-lead sr-only','aria-live':'polite'}),runs=runTimeline(time);
  const weigh=()=>!same(now['scoring.weights'],saved['scoring.weights']);
  draw(target,host,{kind:KIND,what:'auto-schedule defaults',title:'Save auto-schedule defaults',button:'Save defaults',confirm:'Save defaults',done:'Auto-schedule defaults saved.',
    says:()=>[changedOptions(saved,now)?'New auto-schedule runs start from these.':'',wishEdits().length?'New wishes follow the kinds of wish set here.':'',motionEdits().length?'Auto-schedule shows its changes this way from the next run.':'',
      now.extension_minutes!==saved.extension_minutes?`Add time suggests ${duration(Number(now.extension_minutes)*60)}.`:'',weigh()?'Scores of existing rotas are recalculated with the new weights.':''].filter(Boolean).join(' '),
    saved,entries:list,leads:{[AUTO_GROUPS.most]:most,[AUTO_GROUPS.time]:runs.node},
    check:v=>{now=v;
      search.bound({max:Number(v.max_search_minutes)});
      const strengths=control('scoring.strengths').inputs(),grows=strengths.every((x,i)=>!i||Number(x.value)>=Number(strengths[i-1].value));
      strengths[strengths.length-1].setCustomValidity(grows?'':'Strengths must not decrease from low to critical.');
      const [mean,worst]=control('scoring.preferences_blend').inputs();mean.setCustomValidity(Number(mean.value)+Number(worst.value)?'':'Give the average or the least satisfied person a weight.');
      const said=prioritiesInWords(control('scoring.weights').valid()?v['scoring.weights'] as Weights:{});if(most.textContent!==said)most.textContent=said;
      const lasts:RunTime={search:Number(v.search_minutes),max:Number(v.max_search_minutes),stall:Number(v.stop_without_improvement_seconds),fairness:Number(v.fairness_plateau_seconds),gap:v.target_gap_percent as number|'',score:v.target_score as number|''},ends=timeInWords(lasts);
      runs.paint(lasts);if(time.textContent!==ends)time.textContent=ends;},
    extra:{changes:()=>[...wishEdits(),...motionEdits()],valid:()=>{const wrong=wishes.panel.querySelector<HTMLInputElement>('input:invalid');
      if(wrong){show('preferences');return wrong.reportValidity();}
      if(motion.root.querySelector('input:invalid'))show('animation');return motion.valid();}},
    actions:(rows,paint)=>{touched=paint;return [armed(button('Reset to recommended',()=>{rows.reset();paint();},'ghost small'),'Reset all?'),formButton('History',()=>scoreHistory(host,base.dept.id,host.zone),'ghost small')];},
    layout:rows=>{
      if(host.asked)shownTab=tabOf(host.asked);
      const panel=(tab:string,...after:Node[])=>()=>{const node=rows.panel(tab);node.append(...after);return node;};
      const node=tabs('Auto-schedule settings',[['decides','Main choices',panel('decides')],['advanced','Fine tuning',panel('advanced')],['preferences','Staff wishes',panel('preferences',wishes.panel)],
        ['animation','Animation',()=>el('section',{class:'panel'},motion.root)],['score','Score review',()=>el('section',{class:'panel'},host.review())]],shownTab,k=>{shownTab=k;});
      node.classList.add('auto-settings');show=tab=>node.querySelector<HTMLElement>(`[role=tab][id$="-${tab}-tab"][aria-selected=false]`)?.click();
      // An older link to Timing opens at how long a run may take.
      if(host.asked==='timing')whenPageMounts(node,()=>node.querySelector(`[data-group="${AUTO_GROUPS.time}"]`)?.scrollIntoView({block:'start'}));
      return {node,open:show};},
    command:'department.settings',base,
    send:(v,reason)=>{const defaults=changedOptions(saved,v);
      return command<Row>('department.settings',{department_name:dept.name,department_revision:base.dept.revision,organisation_name:org.name,timezone:org.timezone,week_start:org.week_start,
        ...(defaults?{generation_defaults:defaults}:{}),...(wishEdits().length?{wish_settings:wishes.value()}:{}),...(motionEdits().length?{autoschedule_animation:motion.value()}:{}),
        ...(v.extension_minutes!==saved.extension_minutes?{generation_controls:{extension_minutes:v.extension_minutes}}:{}),reason},base.dept.id,base.org.revision);},
    at:[dept.updated_at]});
}
