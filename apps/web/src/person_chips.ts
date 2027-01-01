/** Who a person is, in chips (rank, programme, rotation, cohort, tags), from the lists this reader holds: for the hover
 *  card (person_summary.ts), the Schedule's name card and the person card. Needs only dom.ts, so any screen may use it. */
import {bidi,el,icon,tagChip,rankColour,labelOf,holdsLists,overflowMore,departmentToday,formatDate,type IconName} from './dom.js';
import {placedOn} from './dated_facts.js';
import type {Row,Catalogues} from './types.js';

export type Named={id:string;name:string};
export type MainFacts={ranks:Named[];programmes:Named[];rotations:Named[];cohorts:Named[];tags:string[]};

export const named=(rows:unknown):Named[]=>((rows||[]) as Row[]).map(r=>({id:String(r.id),name:String(r.name||'')})).filter(r=>r.name).sort((a,b)=>a.name.localeCompare(b.name));
/** From the lists in the browser (rank, programme, rotation, cohort, tags as the server projected them for today); null
 *  for a reader without lists, or a person they do not hold. Another `day`: the dated records on that day (tags have no
 *  dates). Where only the short lists are held, as on Home, that day's facts are left out. */
export function listFacts(c:Catalogues,id:string,person?:Row,day=''):MainFacts|null{
  const p=person||(holdsLists(c)?((c.people||[]) as Row[]).find(x=>x.id===id):undefined);
  if(!holdsLists(c)||!p)return null;
  const of=(kind:string,ids:unknown)=>{const held=new Set((ids||[]) as string[]);
    return ((c[kind]||[]) as Row[]).filter(r=>held.has(r.id)).map(r=>({id:String(r.id),name:labelOf(r)}));};
  const then=day&&day!==departmentToday()?placedOn(c,day)(p):null;
  return {ranks:of('categories',then?then.ranks:p.current_category_ids),programmes:of('programmes',then?then.programmes:p.current_programme_ids),
    rotations:of('rotation_types',then?then.rotations:p.current_rotation_type_ids),cohorts:of('cohorts',then?then.cohorts:p.current_cohort_ids),tags:[...((p.tags||[]) as string[])]};
}
/** Programme, rotation and cohort would look alike: each has its own icon, and says its kind in its tip and name. */
const KIND:Record<'programme'|'rotation'|'cohort',[IconName,string,string]>={programme:['book','Programme','violet'],rotation:['route','Rotation','slate'],cohort:['people','Cohort','slate']};
export function kindChip(kind:keyof typeof KIND,name:string):HTMLElement{
  const [mark,word,hue]=KIND[kind];
  return el('span',{class:`tag-chip kind-chip duty-${hue}`,'data-lg-self':'','data-tip':`${word}: ${name}`},icon(mark),el('span',{class:'sr-only'},word+': '),el('span',{class:'chip-text'},bidi(name)));
}
export const rankChip=(r:Named)=>el('span',{class:`role-chip duty-${rankColour(r.id)}`,'data-lg-self':''},el('span',{class:'sr-only'},'Rank: '),el('span',{class:'chip-text'},bidi(r.name)));
/** Rank first, then programme, rotation and cohort; null when there is nothing to say. */
export function whoChips(f:MainFacts,cohort=true):HTMLElement|null{
  const chips=[...f.ranks.map(rankChip),...f.programmes.map(x=>kindChip('programme',x.name)),...f.rotations.map(x=>kindChip('rotation',x.name)),...(cohort?f.cohorts.map(x=>kindChip('cohort',x.name)):[])];
  return chips.length?el('div',{class:'who-chips'},...chips):null;
}
/** How many tags fill two rows of the hover card (its inner width, a chip's padding and about 7 px a letter), leaving
 *  room for "+N" when some do not fit. */
export function tagsInTwoRows(tags:readonly string[],width=276):number{
  const wide=(t:string)=>Math.min(width,16+t.length*7),fit=(more:number)=>{let row=1,x=0,n=0;
    for(const t of tags){const w=wide(t);if(x&&x+4+w>width-(row===2?more:0)){if(++row>2)break;x=0;}x+=(x?4:0)+w;n++;}return n;};
  const all=fit(0);return all===tags.length?all:Math.max(1,fit(40));
}
/** The tags as chips; `two`: two rows, then "+N" (the hover card; the person card lists them all). */
export function tagChips(tags:readonly string[],two=false):HTMLElement|null{
  if(!tags.length)return null;
  const n=two?tagsInTwoRows(tags):tags.length;
  return el('div',{class:'who-chips'},...tags.slice(0,n).map(tagChip),n<tags.length?overflowMore(tags.length-n,['tag','tags'],{as:'span'}):null);
}
/** "on 14 Oct", the year only when it is not this one. */
const onDay=(day:string)=>{const said=formatDate(day);return 'on '+(day.slice(0,4)===departmentToday().slice(0,4)?said.replace(/ \d{4}$/,''):said);};
/** The same chips as the head of a duty's card on a person's name (the Week, and every layout of the new look), as they are
 *  on the duty's `day`; the day is said once, and only where they are not today's. Null when the reader's lists say
 *  nothing of them. */
export function whoHead(c:Catalogues,id:string,day:string):HTMLElement|null{
  const f=listFacts(c,id,undefined,day),who=f&&whoChips(f,false),now=who&&listFacts(c,id);
  if(who&&now&&who.textContent!==whoChips(now,false)?.textContent)who.append(el('small',{class:'pc-since'},onDay(day)));
  const chips=f?[who,tagChips(f.tags,true)].filter((n):n is HTMLElement=>!!n):[];
  return chips.length?el('div',{class:'hc-who'},...chips):null;
}
