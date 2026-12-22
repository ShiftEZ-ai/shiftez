/** A rule at a glance (the Rules list): the number that holds for everyone, then the first two groups with a number of
 *  their own, then how many lines are left. A row never explains: what a chip cannot say exactly (several groups, more
 *  settings, words) is counted, and the sentences are one press away. Nothing is worked out about who wins. */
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
export type GlanceLine={line:RuleLine;asks:Ask[];label:string;says:string;broad:boolean;/** Whether it is about people or about sessions. */side:'who'|'where';/** The strength of every number that binds it, its own or a broader line's. */held:Held[]};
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
/** A chip is read at a glance: two things at most ("ENT · Mon"), and short. */
const LABEL_MAX=24,LABEL_PARTS=2;
/** One plain name: a single "is" on one value. Several names, an exception, a choice or a comparison take a sentence. */
const oneName=(t:RuleLine['who'])=>{const c=t?.conditions?.length===1?t.conditions[0]:null;
  return !!c&&!('conditions' in c)&&c.value==null&&c.values.length===1&&!c.entry_names?.length&&!negativeOp(c.op)&&['any','all','is',undefined].includes(c.op as string|undefined);};
/** Whom, where and when a line is about, all of it, when that is short enough for a chip ("ENT · Mon"); else ''. */
function labelOf(w:Words,l:RuleLine,names:Namer,side:'who'|'where'):string{
  const sides=[side,side==='who'?'where':'who'] as const,named=sides.filter(k=>l[k]?.conditions?.length);
  if(hasEach(l.who)||hasEach(l.where)||named.some(k=>!oneName(l[k])))return '';
  const when=everyDay(l)&&fullDay(l)?'':everyDay(l)?`${l.start_time||'00:00'}–${l.end_time||'24:00'}`:w.daysText(l),valid=w.validText(l);
  const parts=[...named.map(k=>w.scopeWords(l[k],k,names,false,1)),when,valid==='Always'?'':valid].filter(Boolean),said=parts.join(' · ');
  return parts.length>LABEL_PARTS||said.length>LABEL_MAX?'':said;
}
/** `st`: its sentence; `plain`: the sentence its number and time alone would make. Where the two differ, or a setting is
 *  listed beside it, the line says more than a number: it gets no chip and is no usual limit. */
export function glanceLine(w:Words,e:RuleCatalogueEntry,line:RuleLine,st:Statement,plain:Statement,names:Namer,rule:Settings={},day=''):GlanceLine{
  // Begun, with no end: its start date is behind it, and it simply applies.
  const l=line.starts_on&&day&&line.starts_on<=day?{...line,starts_on:null}:line;
  const exact=st.what===plain.what&&st.tail===plain.tail&&!st.subject&&!st.facts.length;
  return {line,side:st.side,asks:asksOf(w,e,l,st,rule),label:exact?labelOf(w,l,names,st.side):'',says:w.statementText(st,line,names,3)+st.facts.map(([k,v])=>` · ${k}: ${v}`).join(''),held:st.levels.flatMap(x=>heldAt(x.level)),
    broad:exact&&!l.who?.conditions?.length&&!l.where?.conditions?.length&&everyDay(l)&&fullDay(l)&&w.validText(l)==='Always'};
}
/** The line with its number and time alone, for `glanceLine`'s `plain`. */
export const plainLine=(l:RuleLine):RuleLine=>({...l,who:null,where:null,settings:{},calendar_entry_id:null,apply_max_deficit:undefined} as RuleLine);
/** `lines`: those to show, in the order they are read; `today`: whether a line holds now (others are only counted);
 *  `people`: how many it reaches today, as the server counts them. */
export function glanceOf(lines:GlanceLine[],today:(l:RuleLine)=>boolean=()=>true,people:(l:RuleLine)=>number=()=>0):Glance{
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
  // The first two are what a row shows: what must hold before what is preferred, then what holds for the most people.
  const reach=(c:Chip)=>Math.max(0,...c.lines.map(x=>people(x.line)));
  const order=[...chips.values()].sort((a,b)=>Number(!!a.pref)-Number(!!b.pref)||reach(b)-reach(a));
  return {main,mainLines:[...new Set(mine.map(y=>y.x))],chips:order,lines};
}
/** Lines neither the number nor a drawn chip stands for. With those, always every line of the rule. */
export function beyond(g:Glance,shown:number,total:number):number{
  // A line for everyone that asks for more than the number is not told by it alone.
  return total-new Set([...g.mainLines.filter(x=>x.asks.length===1),...g.chips.slice(0,shown).flatMap(c=>c.lines)]).size;
}
export const CHIPS_SHOWN=2;
/** Sentences a tip or a row's name says before it counts the rest: opening the row reads them all. */
const SAID=3;
/** Whom the usual limit is for: a rule about people says everyone, one about sessions every session. */
const usualFor=(g:Glance)=>g.mainLines[0]?.side==='where'?'Every session':'Everyone';
/** The number and its chips, as the row draws them. How many chips fit is the width's to say (app.css): each width has its
 *  own count of what it leaves out. */
export function glanceNodes(w:Words,g:Glance,total:number,asked?:Asked|null):HTMLElement[]{
  const a=g.main,tip=(xs:GlanceLine[])=>[...xs.slice(0,SAID).map(x=>withHeld(x.says,[x])),...(xs.length>SAID?[`${withHeld(plural(xs.length-SAID,'more line'),xs.slice(SAID))}: open the row to read ${xs.length-SAID===1?'it':'them'}`]:[])].join('\n');
  const chip=(cls:string,label:HTMLElement,ask:Pick<Ask,'text'|'unit'|'pref'>,lines:GlanceLine[],unit:string)=>w.ruleMark(el('span',{class:`rg-chip ${cls}${ask.pref?' is-pref':''}`,'data-tip':tip(lines)},label,
    el('span',{class:'rg-value'},el('b',{},ask.text),unit?el('small',{},' ',unit.trim()):'')),ask.pref?'preferred':'must');
  const group=(c:Chip,i:number)=>{const name=el('span',{class:'rg-name'},c.label);if(asked)markMatches(name,asked);
    // The unit is said by the usual limit; a group says its own only where it counts something else.
    return chip('rg-group'+(i?' rg-second':''),name,c,c.lines,c.unit&&c.unit!==a?.unit?c.unit:'');};
  const drawn=Math.min(CHIPS_SHOWN,g.chips.length),rest=(n:number,after:string)=>{const left=beyond(g,n,total);return left?[el('span',{class:'rg-more','data-after':after},!a&&!n?asked?'':plural(left,'line'):`+${left}`)]:[];};
  return [el('span',{class:'rg-chips'},a?chip('is-usual',el('span',{class:'rg-name'},usualFor(g)),a,g.mainLines,a.unit):'',...g.chips.slice(0,drawn).map(group),...rest(drawn,'all'),...(drawn>1?rest(1,'1'):[]))];
}
/** The row in words, for its accessible name: the first sentences, each with its strength, how many more lines there are
 *  and with what strength, and that opening the row (`open`: it is) reads every one. */
export function glanceSays(g:Glance,total:number,open=false):string{
  const all=[...new Set([...g.mainLines,...g.chips.flatMap(c=>c.lines),...g.lines])],xs=all.slice(0,SAID),more=total-xs.length;
  return [...xs.map((x,i)=>withHeld((!i&&g.main?'Usual limit: ':'')+x.says,[x])),...(more>0?[withHeld(plural(more,'more line'),all.slice(SAID)),...(open?[]:[`Open to read all ${total}`])]:[])].join('. ');
}
export const glanceIcon=(id:string)=>el('span',{class:'rg-icon','aria-hidden':'true'},icon(ruleIcon(id)));
