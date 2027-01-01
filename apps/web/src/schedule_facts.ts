/** What the Schedule's layouts (Month, Day by the hour, Year, Coverage, List, two drafts) say about a session or a day,
 *  read once per draw from the same check, absences and double bookings the grid reads. Pure: nothing here draws. */
import {coverOf,ownDutyNotice,OPEN_PLACE_CODES} from './planner_week.js';
import {clashesOf} from './double_booking.js';
import {ABSENCE_CODES,isCoverCode,absentFrom,findingAppliesTo,findingsNow,isClosed,outOfDate,staffingTally,type StaffingTally,hasCheck,capacityAbsenceProjection} from './planner_logic.js';
import {toLocal} from './dom.js';
import type {Finding,Row,WorkspaceData} from './types.js';

export type SessionState='fix'|'open'|'improve'|'ok'|'closed'|'unchecked';
/** The one thing to say about a session that needs someone, most urgent first. */
export type Trouble={kind:'away';person:string;/** Said to that person themselves, on a published duty. */own?:string}|{kind:'clash';person:string}|{kind:'lead'}|{kind:'supervisor';/** Who may work together: no gap in skills says it. */pairing?:boolean}|{kind:'open';count:number}|{kind:'rule';words:string;/** It is the gap in places or skills itself, not another broken rule. */gap?:boolean};
export interface SessionFacts{day:string;state:SessionState;must:Finding[];could:Finding[];away:ReadonlySet<string>;clashes:number;open:number;have:number;need:number;known:boolean;/** Changed since the last check (planner_logic outOfDate): never said to be fine. */old:boolean;trouble:Trouble|null;/** All of it, `trouble` first. */troubles:readonly Trouble[]}
export interface ScheduleFacts{of(session:Row):SessionFacts;tally(sessions:readonly Row[]):StaffingTally;byDay(sessions:readonly Row[]):Map<string,Row[]>;
  /** Sessions with something that must be fixed (an open place a rule requires is a finding too). */toFix(sessions:readonly Row[]):number}

const LEAD=new Set(['LEAD_GAP','LEAD_NOT_QUALIFIED']),SUPERVISOR=new Set(['SUPERVISION_GAP','SUPERVISION_LEVEL','SUPERVISION_PAIRING']);
const people=(s:Row)=>(s.participants||[]) as Row[];

/** Everything that needs someone on a session, each thing once, the most urgent first: someone away or in two places
 *  comes before the open place it causes. A place that names only the first says that there is more. */
export function troublesOf(s:Row,f:Pick<SessionFacts,'must'|'away'|'open'>,published=false):Trouble[]{
  const away=(person:string):Trouble=>{const own=ownDutyNotice(s,person,published);return {kind:'away',person,...(own?{own}:{})};};
  const booked=new Set(clashesOf(s).map(c=>String(c.person_id||'')).filter(Boolean));
  const said=(x:Finding)=>LEAD.has(x.code)||SUPERVISOR.has(x.code)||f.open>0&&OPEN_PLACE_CODES.has(x.code)||ABSENCE_CODES.includes(x.code)&&f.away.has(String(x.person_id))||x.code==='TIME_OVERLAP'&&booked.has(String(x.person_id));
  return [...people(s).filter(p=>f.away.has(String(p.person_id))).map(p=>away(String(p.person_id))),...[...booked].map((person):Trouble=>({kind:'clash',person})),
    ...(f.must.some(x=>LEAD.has(x.code))?[{kind:'lead'} as const]:[]),...(f.must.some(x=>SUPERVISOR.has(x.code))?[{kind:'supervisor' as const,...(f.must.some(x=>SUPERVISOR.has(x.code)&&!isCoverCode(x.code))?{pairing:true}:{})}]:[]),...(f.open?[{kind:'open' as const,count:f.open}]:[]),
    ...f.must.filter(x=>!said(x)).map((x):Trouble=>({kind:'rule',words:x.message,...(isCoverCode(x.code)?{gap:true}:{})})),
    // Published paper names nobody in two places (publishedPaper): it is said without a name.
    ...(!f.must.length&&!booked.size&&clashesOf(s).length?[{kind:'clash' as const,person:''}]:[])];
}

export function scheduleFacts(data:WorkspaceData,zone:string):ScheduleFacts{
  const cover=coverOf(data),status=data.workspace.status,dated=!!data.old_check,checked=hasCheck(data.workspace)&&!dated;
  const found=new Map<string,Finding[]>(),stale=outOfDate(data.workspace);
  for(const f of findingsNow(data.workspace) as unknown as Finding[]){
    const shared=Array.isArray(f.detail?.affected_shift_ids)?f.detail.affected_shift_ids.map(String):[];
    for(const id of new Set([...(f.shift_id?[String(f.shift_id)]:[]),...shared]))if(findingAppliesTo(f as unknown as Row,id)){const l=found.get(id);if(l)l.push(f);else found.set(id,[f]);}
  }
  const known=new Map<Row,SessionFacts>();
  const of=(s:Row):SessionFacts=>{
    const kept=known.get(s);if(kept)return kept;
    const mine=found.get(String(s.id))||[],must=mine.filter(f=>f.severity==='error'),could=mine.filter(f=>f.severity!=='error');
    const capacity=capacityAbsenceProjection(s),closed=isClosed(s)||capacity?.session_state==='closed_session',c=closed?undefined:cover.get(s.id),old=!closed&&!s.context&&stale.has(String(s.id)),away=absentFrom(s,status,mine),clashes=clashesOf(s).length;
    const counts=!!c&&!dated&&(checked&&!old||c.required>0);
    const base={day:toLocal(s.start,zone).slice(0,10),must,could,away,clashes,open:c?.open||0,have:c&&counts?Math.max(0,c.available):people(s).length-away.size,need:dated?0:c?.required||0,known:counts,old};
    const urgent=must.length||clashes||away.size;
    const state:SessionState=closed?'closed':capacity?.state==='unfilled_capacity'?'open':capacity?.state==='unavailable_staff'?'fix':urgent?'fix':base.open||c?.gap?'open':old?'unchecked':could.length?'improve':!checked?'unchecked':'ok';
    const troubles=closed?[]:troublesOf(s,base,!!s.context||status==='published'),facts:SessionFacts={...base,state,trouble:troubles[0]||null,troubles};
    known.set(s,facts);return facts;
  };
  return {of,
    tally:list=>{const live=list.filter(s=>!isClosed(s));const t=staffingTally(live.map(s=>cover.get(s.id)),live.length);
      return dated?{...t,have:live.reduce((n,s)=>n+of(s).have,0),need:0,filled:0,over:false,pct:0}:t;},
    byDay:list=>{const out=new Map<string,Row[]>();for(const s of list){const d=of(s).day,l=out.get(d);if(l)l.push(s);else out.set(d,[s]);}return out;},
    toFix:list=>list.reduce((n,s)=>n+Number(of(s).state==='fix'),0)};
}

/** A trouble in a few words. `name`: the person as the view names them; `me`: who reads it. */
export function troubleWords(t:Trouble,name:(id:string)=>string,me?:string|null):string{
  switch(t.kind){
    case 'away':return t.own&&t.person===me?t.own:`${name(t.person)} away`;
    case 'clash':return t.person?`${name(t.person)} in two places`:'Double-booked';
    case 'lead':return 'No team lead';
    case 'supervisor':return 'No supervisor';
    case 'open':return `${t.count} open`;
    case 'rule':return t.words;
  }
}

/** One stretch of the day with the same number of people on duty and needed (minutes from the day's midnight). */
export interface Staffed{from:number;to:number;have:number;need:number;short:number}
/** People on duty against places needed through a day: the steps drawn above the hours. A shortfall on one session is
 *  never hidden by extra people on another at the same time. */
export function onDuty(items:readonly {from:number;to:number;have:number;need:number;open:number}[],from:number,to:number):Staffed[]{
  const cuts=[...new Set([from,to,...items.flatMap(i=>[i.from,i.to])])].filter(m=>m>=from&&m<=to).sort((a,b)=>a-b),out:Staffed[]=[];
  for(let i=0;i+1<cuts.length;i++){
    const now=items.filter(x=>x.from<=cuts[i]&&x.to>=cuts[i+1]),sum=(k:'have'|'need'|'open')=>now.reduce((n,x)=>n+x[k],0);
    const step={from:cuts[i],to:cuts[i+1],have:sum('have'),need:sum('need'),short:sum('open')},last=out.at(-1);
    if(last&&last.have===step.have&&last.need===step.need&&last.short===step.short)last.to=step.to;else out.push(step);
  }
  return out;
}

/** What two versions of the same rota differ in, by session id: who joins and who leaves. */
export interface Difference{joins:string[];leaves:string[];only?:'this'|'other';moved?:boolean}
/** Sessions are paired by id first, then by what, where and when they are: a copied draft has ids of its own. */
export function draftDifferences(mine:readonly Row[],other:readonly Row[]):Map<string,Difference>{
  const key=(s:Row)=>[s.assignment_type_id,s.location_id,Date.parse(s.start),Date.parse(s.end),[...(s.service_ids||[])].sort().join()].join('|');
  const byId=new Map(other.map(s=>[String(s.id),s])),left=new Set(other),byKey=new Map<string,Row[]>(),out=new Map<string,Difference>(),pairs:[Row,Row|undefined][]=[];
  for(const s of mine){const o=byId.get(String(s.id));if(o)left.delete(o);}
  for(const o of left){const k=key(o),l=byKey.get(k);if(l)l.push(o);else byKey.set(k,[o]);}
  for(const s of mine){const o=byId.get(String(s.id))||byKey.get(key(s))?.shift();if(o)left.delete(o);pairs.push([s,o]);}
  const ids=(s:Row)=>isClosed(s)?[]:people(s).map(p=>String(p.person_id));
  for(const [a,b] of pairs){
    if(!b){out.set(String(a.id),{joins:[],leaves:ids(a),only:'this'});continue;}
    const x=ids(a),y=ids(b),joins=y.filter(p=>!x.includes(p)),leaves=x.filter(p=>!y.includes(p)),moved=key(a)!==key(b)||isClosed(a)!==isClosed(b);
    if(!joins.length&&!leaves.length&&!moved)continue;
    const d:Difference={joins,leaves,...(moved?{moved}:{})};
    out.set(String(a.id),d);if(a.id!==b.id)out.set(String(b.id),d);
  }
  for(const o of left)out.set(String(o.id),{joins:ids(o),leaves:[],only:'other'});
  return out;
}
