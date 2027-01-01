/** A record list as one short line each: colour, name, at most two chips, one number and small marks on the right. The
 *  usual answer is silent (in force, in person, any location), so what is set stands out; a unit is in the heading, once. */
import {button,el,icon,type IconName} from './dom.js';
import {placesOf,staffNeeded} from './form_facts.js';
import type {Row} from './types.js';

/** The lists drawn this way. The columns the line stands for stay in Properties, Filter, Group and Sort. */
export const SHORT_LISTS:Record<string,{hidden:string[];group?:string;/** The column drawn as a number, and its heading. */number?:[string,number]}>={
  services:{hidden:['code','c0','c1','status']},
  assignment_types:{hidden:['c0','c2','status'],number:['Staff needed',1]},
  locations:{hidden:['code','c0','status'],group:'c0',number:['At a time',1]},
  leave_types:{hidden:['status']},
};
export interface Fact{text:string;icon?:IconName;/** Read before the text where the icon alone says it. */says?:string}
/** The opening hours most services keep (two or more): said once above the list, so a row names only hours that differ. */
export function usualHours(kind:string,rows:Row[]):string{
  const count=new Map<string,number>();
  if(kind==='services')for(const r of rows)if(r.active!==false&&r.calendar_id)count.set(String(r.calendar_id),(count.get(String(r.calendar_id))||0)+1);
  const [id,n]=[...count].sort((a,b)=>b[1]-a[1]||a[0].localeCompare(b[0]))[0]||['',0];
  return n>1?id:'';
}
/** What is set on this record, most telling first; `usual`: the opening hours the list already says;
 *  `unsaid`: most have no mode yet, so one that has says it. */
export function factsOf(kind:string,row:Row,nameOf:(kind:string,id:string)=>string,usual='',unsaid=false):Fact[]{
  const d=(row.definition||{}) as Row,out:Fact[]=[];
  if(kind==='services'){
    if(row.mode==='virtual')out.push({text:'Virtual',icon:'monitor'});
    if(row.mode==='physical'&&unsaid)out.push({text:'In person',icon:'people'});
    if(row.calendar_id&&row.calendar_id!==usual)out.push({text:nameOf('operating_calendars',String(row.calendar_id)),icon:'clock',says:'Opening hours'});
  }
  if(kind==='assignment_types'){
    if(d.default_timing)out.push({text:`${d.default_timing.start_time}–${d.default_timing.end_time}`,icon:'clock',says:'Session hours'});
    for(const id of (d.allowed_location_type_ids||[]) as string[])out.push({text:nameOf('location_types',id),icon:'pin',says:'Only in'});
  }
  if(kind==='locations'&&row.parent_id)out.push({text:nameOf('locations',String(row.parent_id)),icon:'layers',says:'Inside'});
  return out;
}
/** What planning needs and this record does not say. */
export interface Missing{text:string;/** The same in a word or two, in the row's mark. */short:string;/** The filter that lists the records without it. */filter:[string,string]}
export const missingOf=(kind:string,row:Row):Missing[]=>kind!=='services'?[]:[...(row.mode==='physical'||row.mode==='virtual'?[]:[{text:'Mode not set',short:'Mode',filter:['c0','Not specified']} as Missing]),...(row.calendar_id?[]:[{text:'Opening hours not set',short:'Hours',filter:['c1','Not set']} as Missing])];
/** The same gaps over the whole list, each once with how many records have it; `most`: more than half have it, so the
 *  rows stay silent about it and the line above lists them. */
export function gapsOf(kind:string,rows:Row[]):(Missing&{count:number;most:boolean})[]{
  const out=new Map<string,Missing&{count:number;most:boolean}>(),live=rows.filter(r=>r.active!==false);
  for(const m of live.flatMap(r=>missingOf(kind,r))){const x=out.get(m.text)||{...m,count:0,most:false};x.count++;x.most=x.count>live.length/2;out.set(m.text,x);}
  return [...out.values()];
}
/** What the list says once, above itself: the gaps, each a button that lists those records, and the hours most of them keep. */
export const saidOnce=(gaps:(Missing&{count:number})[],show:(m:Missing)=>void,hours=''):HTMLElement|null=>gaps.length||hours?el('div',{class:'rec-once'},
  ...gaps.map(g=>{const b=button(`${g.text} · ${g.count}`,()=>show(g),'rec-gap',{'data-tip':'Show them'});b.prepend(icon('alert'));b.append(icon('chevronRight'));return b;}),
  hours?el('p',{class:'rec-usual'},icon('clock'),el('span',{},'Usual hours: ',el('b',{},hours))):null):null;
const CHIPS=2;
export function factChips(facts:Fact[],mark:HTMLElement|null=null):HTMLElement{
  const rest=facts.slice(CHIPS);
  return el('span',{class:'rec-chips'},...facts.slice(0,CHIPS).map(f=>el('span',{class:'rec-chip','data-tip':f.says?`${f.says} ${f.text}`:undefined},f.icon?icon(f.icon):null,f.says?el('span',{class:'sr-only'},f.says+' '):null,el('span',{class:'rec-chip-text'},f.text))),
    rest.length?el('span',{class:'rec-more','data-tip':rest.map(f=>f.text).join(', ')},`+${rest.length}`,el('span',{class:'sr-only'},' more: '+rest.map(f=>f.text).join(', '))):null,mark);
}
/** The mark where a record still needs something: what, in a word; in full when pointed at or read aloud. */
export const needsMark=(missing:Missing[]):HTMLElement|null=>missing.length?el('span',{class:'rec-needs','data-tip':missing.map(m=>m.text).join(' · ')},icon('alert'),el('span',{'aria-hidden':'true'},missing.map(m=>m.short).join(', ')),el('span',{class:'sr-only'},missing.map(m=>m.text).join(', '))):null;
/** One number, its unit in the heading; what else it asks for (skills, supervision) is a mark with its words. */
export function numberCell(kind:string,row:Row):HTMLElement{
  if(kind==='locations')return el('span',{class:'rec-number'},String(row.capacity));
  const words=staffNeeded(row),extra=words.split(' · ').slice(1);
  return el('span',{class:'rec-number'},el('span',{class:'sr-only'},words),el('span',{'aria-hidden':'true',class:placesOf(row)?undefined:'muted'},placesOf(row)?String(placesOf(row)):'No minimum'),
    extra.length?el('span',{class:'rec-extra','aria-hidden':'true','data-tip':extra.join(' · ')},icon('star')):null);
}
/** How many people a record is used by, as a mark and a number; the words are its name. */
export const peopleMark=(count:number):HTMLElement=>el('span',{class:'rec-people'},icon('people'),String(count));
