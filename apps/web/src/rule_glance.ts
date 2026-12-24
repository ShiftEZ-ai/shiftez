/** A rule at a glance (the Rules list): each of its numbers once, tight to loose, with who has it, then how many lines are
 *  left. A row never explains: what a step cannot say exactly (several groups, more settings, words) is counted, and the
 *  sentences are one press away. Nothing is worked out about who wins. */
import {el,icon,plural,type Child,type IconName} from './dom.js';
import {markMatches,type Asked} from './ask_words.js';
import type {ruleMark,statementText,scopeWords,daysText,validText,slotOf,measureWords,choiceWords,Statement,Namer} from './rule_catalogue.js';
import {RULE_KIND_DEFAULTS} from './generated.js';
import type {RuleCatalogueEntry,RuleLine} from './generated.js';
import {hasEach,negativeOp} from './conditions.js';
import {TERMS,VARIES} from './terms.js';

type Body=Record<string,any>;
type Settings=Record<string,Body>;
/** The catalogue's own words for a line, handed in by the list (rule_catalogue.ts): one wording, and no import cycle. */
export type Words={ruleMark:typeof ruleMark;statementText:typeof statementText;scopeWords:typeof scopeWords;daysText:typeof daysText;validText:typeof validText;slotOf:typeof slotOf;measureWords:typeof measureWords;choiceWords:typeof choiceWords};
/** One thing a line asks: a number (`text`, `lo`, `hi`: null where open) with its `unit`; words have neither end. `pref`:
 *  only a preference; `null`: its strength could not be read. */
export type Ask={text:string;unit:string;lo:number|null;hi:number|null;pref:boolean|null};
/** `label`: the one group, place or time the line is about ('' when it takes more than that to say). */
export type GlanceLine={line:RuleLine;asks:Ask[];label:string;says:string;broad:boolean;/** The strength of every number that binds it, its own or a broader line's. */held:Held[]};
/** `none`: its strength could not be read. */
type Held='must'|'pref'|'off'|'none';
export type Chip={text:string;unit:string;pref:boolean|null;label:string;lines:GlanceLine[]};
/** `main`: the number for everyone, null when there is none. */
export type Glance={main:Ask|null;mainLines:GlanceLine[];chips:Chip[];/** Every line, as given. */lines:GlanceLine[]};

// Never the menu's icon for another subject (the house is Home): a rule is not a place to go.
const ICONS:Record<string,IconName>={people_per_session:'people',team_leads:'star',handover_overlap:'swap',companion_cover:'together',absence_closure:'leave',
  supervision:'eye',spread_evenly:'layers',supervision_continuity:'pin',workload_limit:'clipboard',days_in_a_row:'timeline',days_off_together:'sun',weekends_in_a_row:'timeline',
  weekend_shape:'sun',shift_order:'sort',duty_spacing:'moon',consecutive_duty_days:'timeline',rest_after_duty_run:'moon',rest_after_series:'moon',travel_between_places:'route',
  together_apart:'fork',duty_alternation:'redo',allocation_order:'sort',preferences:'target',fair_share:'scale'};
export const ruleIcon=(id:string):IconName=>ICONS[id]||'rules';

const short=(n:number)=>String(Math.round(n*100)/100).replace('-','−');
const PERIOD:Record<string,string>={calendar_week:'week',calendar_month:'month',calendar_year:'year',academic_year:'academic year'};
/** What a number counts, unless the rule's own name says it ("Days in a row": 5, not 5 days). */
function unitOf(w:Words,e:RuleCatalogueEntry,l:RuleLine,kind:string,body:Body):string{
  const each=(p:string)=>p?` / ${p}`:'';
  if(e.measures&&l.measure){const p=l.period,what=/hours/.test(l.measure)?'h':l.measure==='duties'?'':w.measureWords(l.measure);
    return what+each(!p?'':p.kind==='rolling'?`${p.days} days`:p.kind==='fixed'?`${p.days}-day block`:p.kind==='block'?'period':PERIOD[p.kind]||p.kind.replaceAll('_',' '));}
  if(['min_rest','rest_after_duty_run'].includes(kind))return 'h';
  if(kind==='balance_goal')return body.metric?w.choiceWords('metric',String(body.metric)).toLowerCase():'';
  if(kind==='spread_evenly')return 'apart';
  const unit=e.unit||'';if(unit==='minutes')return 'min';if(unit==='priority'||e.id==='team_leads')return '';
  return e.name.toLowerCase().includes(unit.replace(/s$/,''))?'':unit;
}
/** A line that sets no number, in one or two words. */
function wordFor(w:Words,e:RuleCatalogueEntry,kind:string,b:Body):string{
  switch(kind){
    case 'restriction':return 'No duties';
    case 'absence_closure':return b.allow_closure===false?'Stay open':'May close';
    case 'forbidden_transition':return 'Not the next day';
    case 'shift_succession':return b.mode==='forward'?'In order':b.mode==='avoid'?`Not within ${plural(Number(b.within_days??1),'day')}`:`${plural(Number(b.rest_days??2),'day')} off`;
    case 'together_apart':return b.mode==='apart'?'Apart':b.mode==='together'?'Together':'Not chosen';
    case 'duty_alternation':return b.alternation_unit==='session'?'By session':'By day';
    case 'balance_goal':return b.metric?w.choiceWords('metric',String(b.metric)):'Shared';
    case 'weekend_shape':return w.choiceWords('shape',String(b.shape??''))||'Set';
    case 'staffing_combinations':return 'Best mix';
    case 'supervision_limit':return 'Some ranks only';
    default:return 'On';
  }
}
const heldAt=(level:string|null):Held[]=>!level?['none']:level.startsWith(VARIES)?level.slice(VARIES.length+1).split(',').flatMap(x=>x?heldAt(x):['none'] as Held[])
  :level==='mandatory'?['must']:level==='off'?['off']:['critical','high','medium','low','advisory'].includes(level)?['pref']:['none'];
const HELD:[Held,string][]=[['must',TERMS.mustHold],['pref',TERMS.onlyPreferred],['off','switched off'],['none','of unknown strength']];
/** The strength in words ("must hold"; "some must hold, some only preferred"): an outline alone says it to no one who
 *  cannot see it, or does not know it. */
export function heldSays(xs:readonly GlanceLine[]):string{
  const said=HELD.filter(([k])=>xs.some(x=>x.held.includes(k))).map(([,words])=>words);
  return said.length>1?said.map(w=>`some ${w}`).join(', '):said[0]||'';
}
const withHeld=(text:string,xs:readonly GlanceLine[])=>{const held=heldSays(xs);return held?`${text} (${held})`:text;};
/** What a line asks: what must hold and what is only preferred apart, so neither is drawn as the other. */
function asksOf(w:Words,e:RuleCatalogueEntry,l:RuleLine,st:Statement,rule:Settings):Ask[]{
  const level=new Map(st.levels.map(x=>[x.key,x.level])),value=(k:string)=>l.numbers?.[k]?.value??null;
  const strength=(k:string)=>{const v=level.get(k)??l.numbers?.[k]?.level??null,held=heldAt(v);return held.length>1||!['must','pref'].includes(held[0])?null:held[0]==='pref';};
  const body=(k:string):[string,Body]=>{const s=w.slotOf(e,k,l,rule);return s?[s.kind,{...RULE_KIND_DEFAULTS[s.kind],...e.default_settings?.[s.kind],...rule[s.kind],...(l.settings as Settings)?.[s.kind],...s.fixed} as Body]:['',{}];};
  const out:Ask[]=[];
  for(const pref of [false,true,null] as const){
    const own=['min','max'].filter(k=>value(k)!==null&&strength(k)===pref),lo=own.includes('min')?value('min'):null,hi=own.includes('max')?value('max'):null;
    if(!own.length)continue;
    const [kind,b]=body(own[own.length-1]),unit=unitOf(w,e,l,kind,b);
    out.push({lo,hi,unit,pref,text:lo!==null&&hi!==null?lo===hi?short(lo):`${short(lo)}–${short(hi)}`:hi!==null?hi===0?'0':`≤ ${short(hi)}`:`≥ ${short(lo!)}`});
  }
  if(value('target')!==null){const [kind,b]=body('target'),t=value('target')!;out.push({lo:t,hi:t,unit:unitOf(w,e,l,kind,b),pref:strength('target'),text:`≈ ${short(t)}`});}
  for(const k of ['priority','session_priority','lead_priority'])if(value(k)!==null){const v=value(k)!;out.push({lo:null,hi:null,unit:k==='lead_priority'?'as lead':'',pref:strength(k),text:(v>0?'+':'')+short(v)});}
  if(l.numbers&&'apply' in l.numbers){const [kind,b]=body('apply');out.push({lo:null,hi:null,unit:'',pref:strength('apply'),text:wordFor(w,e,kind,b)});}
  return out.length?out:[{lo:null,hi:null,unit:'',pref:null,text:'—'}];
}
const fullDay=(l:RuleLine)=>(!l.start_time||l.start_time==='00:00')&&(!l.end_time||l.end_time==='24:00');
const everyDay=(l:RuleLine)=>(l.weekdays?.length||7)===7;
const LABEL_MAX=30;
/** One plain name: a single "is" on one value. Several names, an exception, a choice or a comparison take a sentence. */
const oneName=(t:RuleLine['who'])=>{const c=t?.conditions?.length===1?t.conditions[0]:null;
  return !!c&&!('conditions' in c)&&c.value==null&&c.values.length===1&&!c.entry_names?.length&&!negativeOp(c.op)&&['any','all','is',undefined].includes(c.op as string|undefined);};
/** Whom, where and when a line is about, all of it, when that is short enough for a chip ("ENT · Mon"); else ''. */
function labelOf(w:Words,l:RuleLine,names:Namer,side:'who'|'where'):string{
  const sides=[side,side==='who'?'where':'who'] as const,named=sides.filter(k=>l[k]?.conditions?.length);
  if(hasEach(l.who)||hasEach(l.where)||named.some(k=>!oneName(l[k])))return '';
  const when=everyDay(l)&&fullDay(l)?'':everyDay(l)?`${l.start_time||'00:00'}–${l.end_time||'24:00'}`:w.daysText(l),valid=w.validText(l);
  const said=[...named.map(k=>w.scopeWords(l[k],k,names,false,1)),when,valid==='Always'?'':valid].filter(Boolean).join(' · ');
  return said.length>LABEL_MAX?'':said;
}
/** `st`: its sentence; `plain`: the sentence its number and time alone would make. Where the two differ, or a setting is
 *  listed beside it, the line says more than a number: it gets no chip and is no usual limit. */
export function glanceLine(w:Words,e:RuleCatalogueEntry,line:RuleLine,st:Statement,plain:Statement,names:Namer,rule:Settings={},day=''):GlanceLine{
  // Begun, with no end: its start date is behind it, and it simply applies.
  const l=line.starts_on&&day&&line.starts_on<=day?{...line,starts_on:null}:line;
  const exact=st.what===plain.what&&st.tail===plain.tail&&!st.subject&&!st.facts.length;
  return {line,asks:asksOf(w,e,l,st,rule),label:exact?labelOf(w,l,names,st.side):'',says:w.statementText(st,line,names,3)+st.facts.map(([k,v])=>` · ${k}: ${v}`).join(''),held:st.levels.flatMap(x=>heldAt(x.level)),
    broad:exact&&!l.who?.conditions?.length&&!l.where?.conditions?.length&&everyDay(l)&&fullDay(l)&&w.validText(l)==='Always'};
}
/** The line with its number and time alone, for `glanceLine`'s `plain`. */
export const plainLine=(l:RuleLine):RuleLine=>({...l,who:null,where:null,settings:{},calendar_entry_id:null,apply_max_deficit:undefined} as RuleLine);
/** `lines`: those to show, in the order they are read; `today`: whether a line holds now (others are only counted). */
export function glanceOf(lines:GlanceLine[],today:(l:RuleLine)=>boolean=()=>true):Glance{
  const all=lines.filter(x=>today(x.line)).flatMap(x=>x.asks.map(ask=>({x,ask}))).filter(y=>(y.ask.lo!==null||y.ask.hi!==null)&&y.ask.pref!==null);
  const broad=all.filter(y=>y.x.broad),first=broad.find(y=>!y.ask.pref)||broad[0],aim=(a:Ask)=>a.text.startsWith('≈');
  // Lines for everyone that count the same thing as strongly are one limit: a fewest and a most read "1–3". Two different
  // numbers for everyone are no usual limit, and none is shown.
  let main:Ask|null=null,mine:typeof all=[];
  if(first){
    mine=broad.filter(y=>y.ask.unit===first.ask.unit&&y.ask.pref===first.ask.pref&&aim(y.ask)===aim(first.ask));
    const ends=(k:'lo'|'hi')=>[...new Set(mine.flatMap(y=>y.ask[k]??[]))],lo=ends('lo'),hi=ends('hi');
    if(lo.length<2&&hi.length<2&&(!lo.length||!hi.length||lo[0]<=hi[0]))main=aim(first.ask)?first.ask:{...first.ask,lo:lo[0]??null,hi:hi[0]??null,text:lo.length&&hi.length?lo[0]===hi[0]?short(lo[0]):`${short(lo[0])}–${short(hi[0])}`:first.ask.text};
    else mine=[];
  }
  const chips=new Map<string,Chip>();
  for(const {x,ask} of all){
    if(mine.some(y=>y.ask===ask)||!x.label||main&&ask.text===main.text&&ask.unit===main.unit&&ask.pref===main.pref)continue;
    // A line that also asks something else says more than a chip can.
    if(x.asks.length>1)continue;
    const k=JSON.stringify([x.label,ask.text,ask.unit,ask.pref]),c=chips.get(k)||{text:ask.text,unit:ask.unit,pref:ask.pref,label:x.label,lines:[]};
    if(!c.lines.includes(x))c.lines.push(x);chips.set(k,c);
  }
  return {main,mainLines:[...new Set(mine.map(y=>y.x))],chips:[...chips.values()],lines};
}
/** One number of the rule and everyone it stands for, in the order tight to loose. `every`: it holds for everyone.
 *  `tint`: 1 (tightest) to 6; 0 where the numbers of the rule cannot be compared that way (ranges, one number alone). */
export type Step={text:string;unit:string;pref:boolean|null;every:boolean;names:string[];lines:GlanceLine[];tint:number};
const TINTS=6;
/** A rule's numbers as steps: each number once, with all who have it. Only what a chip may say exactly (glanceOf); every
 *  other line is counted by `untold`. What must hold comes first, then what is preferred; nothing is said about who wins. */
export function stepsOf(g:Glance):Step[]{
  const steps=new Map<string,Step&{lo:number|null;hi:number|null}>();
  const add=(ask:Ask,name:string,every:boolean,lines:GlanceLine[])=>{
    const key=JSON.stringify([ask.text,ask.unit,ask.pref]),step=steps.get(key)||{text:ask.text,unit:ask.unit,pref:ask.pref,every:false,names:[],lines:[],tint:0,lo:ask.lo,hi:ask.hi};
    if(every)step.every=true;else if(!step.names.includes(name))step.names.push(name);
    for(const x of lines)if(!step.lines.includes(x))step.lines.push(x);
    steps.set(key,step);};
  if(g.main)add(g.main,'',true,g.mainLines);
  // Beside the usual limit, what else everyone has: a month beside a week, a wish beside a must.
  for(const x of g.lines)if(!g.mainLines.includes(x)&&x.broad&&x.asks.length===1&&x.asks[0].pref!==null&&(x.asks[0].lo!==null||x.asks[0].hi!==null))add(x.asks[0],'',true,[x]);
  for(const c of g.chips){const ask=c.lines[0].asks[0];add(ask,c.label,false,c.lines);}
  const all=[...steps.values()],units=[...new Set(all.map(x=>x.unit))],out:Step[]=[];
  for(const pref of [false,true])for(const unit of units){
    const same=all.filter(x=>x.unit===unit&&x.pref===pref),most=same.every(x=>x.lo===null&&x.hi!==null),least=same.every(x=>x.hi===null&&x.lo!==null);
    same.sort((a,b)=>most||!least?(a.hi??Infinity)-(b.hi??Infinity)||(b.lo??0)-(a.lo??0):b.lo!-a.lo!);
    same.forEach((x,i)=>out.push({text:x.text,unit:x.unit,pref:x.pref,every:x.every,names:x.names,lines:x.lines,tint:same.length>1&&(most||least)?1+Math.round(i*(TINTS-1)/(same.length-1)):0}));
  }
  return out;
}
/** Lines the first `shown` steps do not stand for. With those, always every line of the rule. */
export function untold(steps:readonly Step[],shown:number,total:number):number{
  return total-new Set(steps.slice(0,shown).flatMap(x=>x.lines).filter(x=>x.asks.length===1)).size;
}
/** How many steps a row draws where there is room, and where there is less (app.css, by the width of the list). */
export const STEPS_SHOWN=[6,4,2] as const;
const NAMED=2;
/** Sentences a tip or a row's name says before it counts the rest: opening the row reads them all. */
const SAID=3;
/** The numbers as the row draws them: what must hold is a filled block, a preference is round, outlined and says so. */
export function glanceNodes(w:Words,g:Glance,total:number,asked?:Asked|null):HTMLElement[]{
  // One unit for all of them is said once, before them; numbers that count different things each say their own.
  const steps=stepsOf(g),drawn=Math.min(STEPS_SHOWN[0],steps.length),unit=drawn>1&&steps.every(x=>x.unit===steps[0].unit)?steps[0].unit.trim():'',tip=(xs:GlanceLine[])=>[...xs.slice(0,SAID).map(x=>withHeld(x.says,[x])),...(xs.length>SAID?[`${withHeld(plural(xs.length-SAID,'more line'),xs.slice(SAID))}: open the row to read ${xs.length-SAID===1?'it':'them'}`]:[])].join('\n');
  const draw=(x:Step)=>{const who=[...(x.every?['everyone']:[]),...x.names],name=el('span',{class:'rg-name'},who.slice(0,NAMED).join(', ')+(who.length>NAMED?` +${who.length-NAMED}`:''));if(asked)markMatches(name,asked);
    return w.ruleMark(el('span',{class:'rg-step'+(x.pref?' is-pref':'')+((name.textContent||'').length<=12?' is-short':''),...(x.tint?{'data-tint':String(x.tint)}:{}),'data-tip':tip(x.lines)},x.pref?el('small',{},'prefer'):'',el('b',{},x.text),x.unit&&!unit?el('small',{},x.unit.trim()):'',name),x.pref?'preferred':'must_hold');};
  const rest=STEPS_SHOWN.map((n,at)=>({at,left:untold(steps,Math.min(n,drawn),total)})).filter(x=>x.left>0).map(x=>el('span',{class:'rg-more','data-after':String(x.at)},`+${x.left}`));
  return [el('span',{class:'rg-steps'},unit?el('small',{class:'rg-unit'},unit):'',...steps.slice(0,drawn).map(draw),
    ...(steps.length?rest:[total&&!asked?el('span',{class:'rg-none'},plural(total,'line')):'']))];
}
/** The row in words, for its accessible name: the first sentences, each with its strength, how many more lines there are
 *  and with what strength, and that opening the row (`open`: it is) reads every one. */
export function glanceSays(g:Glance,total:number,open=false):string{
  const all=[...new Set([...g.mainLines,...g.chips.flatMap(c=>c.lines),...g.lines])],xs=all.slice(0,SAID),more=total-xs.length;
  return [...xs.map(x=>withHeld(x.says,[x])),...(more>0?[withHeld(plural(more,'more line'),all.slice(SAID)),...(open?[]:[`Open to read all ${total}`])]:[])].join('. ');
}
export const glanceIcon=(id:string)=>el('span',{class:'rg-icon','aria-hidden':'true'},icon(ruleIcon(id)));
