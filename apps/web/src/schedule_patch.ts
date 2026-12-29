/** Targeted in-place Schedule patching: computes the exact set of sessions and days affected by a draft edit
 *  or validation settle so Schedule renderers (weekGrid, monthLayout) can replace only changed cells/day cards
 *  in O(1) DOM work instead of rebuilding the entire 830-session grid. Any structural, bulk, or uncertain
 *  change fails closed and falls back to a full redraw. */
import {toLocal} from './dom.js';
import {coverageNow,findingsNow,hasCheck,outOfDate} from './planner_logic.js';
import {distinctNames,paperLabels} from './person_label.js';
import type {Row,WorkspaceData} from './types.js';

export interface ScheduleDiff {
  /** True when the change cannot be patched safely in place (must fall back to full redraw). */
  structural:boolean;
  /** Session IDs whose shift record, findings, coverage, or waiting-for-check state changed. */
  changedShiftIds:Set<string>;
  /** Local YYYY-MM-DD days inside `days` touched by any changed session. */
  changedDays:Set<string>;
  /** Session IDs added in `next`. */
  addedIds:Set<string>;
  /** Session IDs removed from `prev`. */
  removedIds:Set<string>;
}

/** Deterministic render signature for one shift: covers every field any Schedule renderer reads from a shift row. */
export function shiftRenderSignature(s:Row):string{
  return JSON.stringify([
    s.start,s.end,s.assignment_type_id,s.type_revision,s.location_id,s.service_ids,
    !!s.locked,!!s.cancelled,!!s.closed,s.cancellation_reason??null,s.closure_reason??null,
    s.uncounted_people??0,!!s.context,s.attributes??null,s.participants??[],s.saving??null,
    s.double_booking_conflicts??null,s.absence_reports??null,s.usual_assignee_unavailability??null,
    s.supervisor_count??null,s.trainee_count??null,s.pairing_credit??null,s.supervisor_shortfalls??null,
    s.own_approved_leave_ids??null,s.approvedLeaveFor??null,!!s.leave_status_unknown,
  ]);
}

function indexFindingsByShift(findings:readonly Row[]):Map<string,Row[]>{
  const out=new Map<string,Row[]>();
  const put=(id:string,f:Row)=>{const l=out.get(id);if(l)l.push(f);else out.set(id,[f]);};
  for(const f of findings){
    const seen=new Set<string>();
    if(f.shift_id){const id=String(f.shift_id);seen.add(id);put(id,f);}
    const affected=f.detail?.affected_shift_ids;
    if(Array.isArray(affected))for(const raw of affected){
      const id=String(raw);
      if(!seen.has(id)){seen.add(id);put(id,f);}
    }
  }
  return out;
}

function indexCoverageByShift(coverage:readonly Row[]):Map<string,Row[]>{
  const out=new Map<string,Row[]>();
  for(const c of coverage){
    if(c.shift_id==null)continue;
    const id=String(c.shift_id),l=out.get(id);
    if(l)l.push(c);else out.set(id,[c]);
  }
  return out;
}

function sameOptionalJson(a:unknown,b:unknown):boolean{
  if(a===b)return true;
  if(!a&&!b)return true;
  if(Array.isArray(a)&&Array.isArray(b)&&a.length===0&&b.length===0)return true;
  if(!a||!b)return false;
  return JSON.stringify(a)===JSON.stringify(b);
}

/** Compares two WorkspaceData snapshots for the visible `days` period and returns the exact changed shift IDs
 *  and days, or `{structural: true}` whenever a full redraw is required. Never mutates inputs. */
export function diffScheduleData(prev:WorkspaceData,next:WorkspaceData,days:readonly string[],zone:string):ScheduleDiff{
  const changedShiftIds=new Set<string>(),changedDays=new Set<string>(),addedIds=new Set<string>(),removedIds=new Set<string>();
  const structural=():ScheduleDiff=>({structural:true,changedShiftIds,changedDays,addedIds,removedIds});
  const pw=prev.workspace,nw=next.workspace;
  if(!pw||!nw||pw.id!==nw.id||pw.status!==nw.status||!!pw.archived_at!==!!nw.archived_at)return structural();
  if(pw.starts_on!==nw.starts_on||pw.ends_on!==nw.ends_on)return structural();
  if(pw.base_publication_id!==nw.base_publication_id)return structural();
  if(!!prev.partial||!!next.partial)return structural();
  // Unchecked <-> checked changes day-header bars and wording across the entire grid.
  if(hasCheck(pw)!==hasCheck(nw))return structural();
  if(!sameOptionalJson(prev.wishes,next.wishes)||!sameOptionalJson(prev.date_set_markers,next.date_set_markers))return structural();

  const inPeriod=new Set(days),dayOf=(s:Row)=>toLocal(s.start,zone).slice(0,10);
  const prevById=new Map<string,Row>(),nextById=new Map<string,Row>();
  for(const s of prev.shifts)prevById.set(String(s.id),s);
  for(const s of next.shifts)nextById.set(String(s.id),s);

  for(const [id,ps] of prevById){
    const ns=nextById.get(id);
    if(!ns){
      removedIds.add(id);changedShiftIds.add(id);
      if(inPeriod.has(dayOf(ps)))return structural();
      continue;
    }
    if(ps!==ns&&shiftRenderSignature(ps)!==shiftRenderSignature(ns)){
      changedShiftIds.add(id);
      const pd=dayOf(ps),nd=dayOf(ns);
      if(pd!==nd&&(inPeriod.has(pd)||inPeriod.has(nd)))return structural();
    }
  }
  for(const [id,ns] of nextById){
    if(!prevById.has(id)){
      addedIds.add(id);changedShiftIds.add(id);
      if(inPeriod.has(dayOf(ns)))return structural();
    }
  }

  const prevFindings=findingsNow(pw),nextFindings=findingsNow(nw);
  if(prevFindings!==nextFindings){
    const pf=indexFindingsByShift(prevFindings),nf=indexFindingsByShift(nextFindings);
    for(const id of new Set([...pf.keys(),...nf.keys()])){
      const a=pf.get(id),b=nf.get(id);
      if(a!==b&&JSON.stringify(a??[])!==JSON.stringify(b??[]))changedShiftIds.add(id);
    }
  }

  const prevCov=coverageNow(pw),nextCov=coverageNow(nw);
  if(prevCov!==nextCov){
    const pc=indexCoverageByShift(prevCov),nc=indexCoverageByShift(nextCov);
    for(const id of new Set([...pc.keys(),...nc.keys()])){
      const a=pc.get(id),b=nc.get(id);
      if(a!==b&&JSON.stringify(a??[])!==JSON.stringify(b??[]))changedShiftIds.add(id);
    }
  }

  const prevStale=outOfDate(pw),nextStale=outOfDate(nw);
  for(const id of new Set([...prevStale,...nextStale])){
    if(prevStale.has(id)!==nextStale.has(id))changedShiftIds.add(id);
  }

  for(const id of changedShiftIds){
    const ps=prevById.get(id),ns=nextById.get(id);
    if(ps){const d=dayOf(ps);if(inPeriod.has(d))changedDays.add(d);}
    if(ns){const d=dayOf(ns);if(inPeriod.has(d))changedDays.add(d);}
  }
  return {structural:false,changedShiftIds,changedDays,addedIds,removedIds};
}

/** Returns false if short-name disambiguation changed for any person appearing on an untouched shift
 *  (e.g. assigning a second "Dr. Smith" forces another "D. Smith" elsewhere on the grid to expand). */
export function sameDisplayedNames(
  prevShifts:readonly Row[],
  nextShifts:readonly Row[],
  people:ReadonlyMap<string,Row>,
  isPrint:boolean,
  changedShiftIds?:ReadonlySet<string>,
):boolean{
  const collect=(list:readonly Row[])=>{
    const seen=new Set<string>(),rows:Row[]=[];
    for(const s of list)for(const p of (s.participants||[]) as Row[]){
      for(const raw of [p.person_id,p.supervisor_person_id]){
        if(!raw)continue;
        const id=String(raw);
        if(seen.has(id))continue;
        seen.add(id);
        const row=people.get(id);
        if(row)rows.push(row);
      }
    }
    return {seen,rows};
  };
  const a=collect(prevShifts),b=collect(nextShifts);
  const labeler=isPrint?paperLabels:distinctNames;
  const labelA=labeler(a.rows),labelB=labeler(b.rows);
  // Check every person on an untouched shift (or all shared people if changedShiftIds omitted).
  const untouched=new Set<string>();
  if(changedShiftIds){
    for(const s of nextShifts){
      if(changedShiftIds.has(String(s.id)))continue;
      for(const p of (s.participants||[]) as Row[]){
        if(p.person_id)untouched.add(String(p.person_id));
        if(p.supervisor_person_id)untouched.add(String(p.supervisor_person_id));
      }
    }
  }else{
    for(const id of b.seen)if(a.seen.has(id))untouched.add(id);
  }
  for(const id of untouched){
    const p=people.get(id);
    if(!p)continue;
    if(labelA(p)!==labelB(p))return false;
  }
  return true;
}

/** Weakly-registered live patcher attached to a mounted `#schedule-view` (or layout root) so GC always
 *  collects old views immediately when detached. */
export type SchedulePatchFn=(input:unknown)=>boolean;
const patchers=new WeakMap<Element,SchedulePatchFn>();
export function registerSchedulePatcher(host:Element,patch:SchedulePatchFn):void{patchers.set(host,patch);}
export function getSchedulePatcher(host:Element|null|undefined):SchedulePatchFn|undefined{return host?patchers.get(host):undefined;}
