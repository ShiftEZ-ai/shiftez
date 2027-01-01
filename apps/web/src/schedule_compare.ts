/** Two drafts side by side, or one over the other: what each still has to fix, the sessions they differ in, and one press
 *  to work in the other one or merge it session by session. The page draws each grid; this says what differs. */
import {mustWords,couldWords} from './fix_list.js';
import {toLocal,el,emptyLine,button,iconButton,icon,plural} from './dom.js';
import {segment} from './view_settings.js';
import {draftDifferences,scheduleFacts,type Difference} from './schedule_facts.js';
import type {DraftMarks,Marked} from './schedule_layout.js';
import {waitMark} from './planner_week.js';
import {waitSays,hasCheck,isClosed,outOfDate} from './planner_logic.js';
import type {Row,WorkspaceData} from './types.js';

export type CompareMode='side'|'overlay';
export interface CompareSide{name:string;/** "Made by Auto-schedule", "Draft of A. Demo". */from?:string;data:WorkspaceData;/** Its counts, as the footer says them. */health?:{must:number;could:number}|null;/** The sessions the view's filters keep; unset, all of them. */shown?:readonly Row[]}
export interface CompareOptions{mine:CompareSide;other:CompareSide;mode:CompareMode;only:boolean;zone:string;/** The days on screen, and how the period is said ("this week"). */days:readonly string[];period:string;
  setMode:(mode:CompareMode)=>void;setOnly:(only:boolean)=>void;close:()=>void;/** Open the other draft for editing. */open?:()=>void;/** Merge session by session (drafts.ts). */merge?:()=>void;
  /** Draws one draft's sessions as the open view does. */draw:(host:HTMLElement,side:'mine'|'other',sessions:readonly Row[],marks:DraftMarks)=>void}
export interface Compared{/** Session ids of each side that differ, with the people only that side has. */mine:Map<string,Marked>;other:Map<string,Marked>;/** Sessions that differ, each pair once. */count:(within?:(day:string)=>boolean)=>number}

/** Keep just the last pairing for one open comparison. Edits can change rows in place, even within
 *  a revision. Check the ordered inputs to draftDifferences, including list boundaries for duplicate keys.
 *  Keep primitive values only: counts, dates in the current zone and the rows themselves are read afresh. */
export function draftPairing():typeof draftDifferences{
  const snapshot=(s:Row)=>({id:s.id,type:s.assignment_type_id,place:s.location_id,start:s.start,end:s.end,closed:isClosed(s),
    services:[...(s.service_ids||[])],people:((s.participants||[]) as Row[]).map(p=>p.person_id)});
  type Snapshot=ReturnType<typeof snapshot>;
  const same=(list:readonly Row[],saved:Snapshot[])=>{
    if(list.length!==saved.length)return false;
    for(let i=0;i<list.length;i++){
      const s=list[i],v=saved[i],services=s.service_ids||[],people=s.participants||[];
      if(s.id!==v.id||s.assignment_type_id!==v.type||s.location_id!==v.place||s.start!==v.start||s.end!==v.end||
        isClosed(s)!==v.closed||services.length!==v.services.length||people.length!==v.people.length)return false;
      for(let j=0;j<services.length;j++)if(services[j]!==v.services[j])return false;
      for(let j=0;j<people.length;j++)if(people[j].person_id!==v.people[j])return false;
    }
    return true;
  };
  let last:{mine:Snapshot[];other:Snapshot[];differences:Map<string,Difference>}|undefined;
  return (mine,other)=>{
    if(!last||!same(mine,last.mine)||!same(other,last.other)){
      last={mine:mine.map(snapshot),other:other.map(snapshot),differences:draftDifferences(mine,other)};
    }
    return last.differences;
  };
}

export function compareDrafts(mine:readonly Row[],other:readonly Row[],dayOf:(s:Row)=>string,found=draftDifferences(mine,other)):Compared{
  const a=new Map<string,Marked>(),b=new Map<string,Marked>(),seen=new Map<Difference,string>();
  const mark=(d:Difference,people:string[],side:'this'|'other'):Marked=>({people:new Set(people),only:d.only===side,moved:!!d.moved});
  for(const s of mine){const d=found.get(String(s.id));if(d){a.set(String(s.id),mark(d,d.leaves,'this'));seen.set(d,dayOf(s));}}
  for(const s of other){const d=found.get(String(s.id));if(d){b.set(String(s.id),mark(d,d.joins,'other'));if(!seen.has(d))seen.set(d,dayOf(s));}}
  return {mine:a,other:b,count:within=>within?[...seen.values()].filter(within).length:seen.size};
}
/** A session both drafts have, drawn a second time where the other one has it. */
export const THEIRS='other:';
/** One draft over the other: this draft's sessions with the other's own people put in beside them. A session only the
 *  other has, or has at another time or place, is drawn too. */
export function overlaid(mine:readonly Row[],other:readonly Row[],found:Compared,differences=draftDifferences(mine,other)):{sessions:Row[];marks:Map<string,Marked>}{
  const marks=new Map(found.mine),sessions=[...mine],theirs=new Map<Difference,Row>(),nobody=new Set<string>();
  for(const s of other){const d=differences.get(String(s.id));if(d)theirs.set(d,s);}
  const alone=(s:Row,d:Difference)=>{const id=String(s.id),key=marks.has(id)?THEIRS+id:id;sessions.push(key===id?s:{...s,id:key});
    marks.set(key,{people:nobody,joined:new Set((s.participants as Row[]).map(p=>String(p.person_id))),only:d.only==='other',moved:!!d.moved});};
  mine.forEach((s,n)=>{const d=differences.get(String(s.id)),o=d&&theirs.get(d);if(!d||!o)return;theirs.delete(d);
    if(d.moved){alone(o,d);return;}
    const joined=new Set(d.joins);if(!joined.size)return;
    sessions[n]={...s,participants:[...s.participants,...(o.participants as Row[]).filter(p=>joined.has(String(p.person_id)))]};
    marks.set(String(s.id),{...marks.get(String(s.id))!,joined});});
  for(const [d,s] of theirs)alone(s,d);
  return {sessions,marks};
}
export function compareLayout(host:HTMLElement,o:CompareOptions,pair=draftDifferences):Compared{
  const own=(d:WorkspaceData)=>d.shifts.filter(s=>!s.context),a=o.mine.shown||own(o.mine.data),b=o.other.shown||own(o.other.data);
  const differences=pair(a,b);
  const keep=(list:readonly Row[])=>o.only?list.filter(s=>differences.has(String(s.id))):list;
  const mine=keep(a),other=keep(b),found=compareDrafts(mine,other,s=>toLocal(s.start,o.zone).slice(0,10),differences);
  const shown=new Set(o.days),here=found.count(d=>shown.has(d)),all=found.count();
  const side=(x:CompareSide)=>{
    // Prefer the footer's counts. Only a stale check needs a tally to count sessions still waiting.
    const checked=hasCheck(x.data.workspace);
    let old=0,fix=x.health?.must??0,better=x.health?.could??0;
    if(checked&&(!x.health||outOfDate(x.data.workspace).size)){
      const list=own(x.data),facts=scheduleFacts(x.data,o.zone);
      old=facts.tally(list).old;
      fix=x.health?.must??facts.toFix(list);
      better=x.health?.could??list.filter(s=>facts.of(s).state==='improve').length;
    }
    return el('span',{class:'wl-side'},el('b',{class:'truncate'},x.name),!checked?el('span',{class:'muted'},'Not checked yet'):!fix&&old?null:el('span',{class:fix?'wl-fix':'wl-okay'},icon(fix?'alert':'check'),mustWords(fix)),checked&&old?el('span',{class:'muted'},waitMark(x.data.workspace,null,old),' '+waitSays(x.data.workspace,old)):null,
      checked&&better?el('small',{},couldWords(better)):null,x.from?el('small',{},x.from):null);};
  const toggle=el('input',{type:'checkbox',class:'switch',role:'switch',checked:o.only}) as HTMLInputElement,only=el('label',{class:'wl-only'},toggle,'Only what differs');
  toggle.addEventListener('change',()=>o.setOnly(toggle.checked));
  const act=[o.merge?button('Merge…',o.merge,'secondary small'):null,o.open?button(`Open ${o.other.name}`,o.open,'small'):null];
  const bar=el('div',{class:'wl-compare-bar'},side(o.mine),o.mode==='overlay'?el('span',{class:'muted'},'and'):null,o.mode==='overlay'?side(o.other):null,el('span',{class:'grow'}),
    el('span',{class:'wl-compare-tools'},el('small',{role:'status'},here===all?`${plural(all,'session')} ${all===1?'differs':'differ'}`:`${plural(here,'session')} ${here===1?'differs':'differ'} ${o.period}, ${all} in all`),
    ...segment('Show',[['side','Both'],['overlay','Overlay']],o.mode,k=>o.setMode(k as CompareMode)),only,...(o.mode==='overlay'?act:[]),iconButton('Close comparison','close',o.close)));
  const called=(here:string,there:string,by:Map<string,Marked>):DraftMarks=>({by,here:'Only in '+here,there:'Only in '+there}),root=el('div',{class:'wl-compare '+o.mode},bar);
  const first=el('div',{class:'wl-compare-grid'});root.append(first);
  host.replaceChildren(root);
  if(!here&&o.only){first.append(emptyLine(all?`Nothing differs ${o.period}.`:'These two drafts are the same.'));return found;}
  if(o.mode==='overlay'){const both=overlaid(mine,other,found,differences);o.draw(first,'mine',both.sessions,called(o.mine.name,o.other.name,both.marks));return found;}
  o.draw(first,'mine',mine,called('this draft',o.other.name,found.mine));
  const second=el('div',{class:'wl-compare-grid'});root.append(el('div',{class:'wl-compare-bar second'},side(o.other),el('span',{class:'grow'}),...act),second);o.draw(second,'other',other,called('this draft',o.mine.name,found.other));
  return found;
}
