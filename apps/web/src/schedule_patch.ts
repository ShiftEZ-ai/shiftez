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

/** Fast structural equality for plain JSON-like shift, finding, coverage, and option values (zero string allocation). */
export function deepEqual(a:unknown,b:unknown):boolean{
  if(a===b)return true;
  if(a==null||b==null||typeof a!=='object'||typeof b!=='object')return false;
  if(Array.isArray(a)){
    if(!Array.isArray(b)||a.length!==b.length)return false;
    for(let i=0;i<a.length;i++)if(!deepEqual(a[i],b[i]))return false;
    return true;
  }
  if(Array.isArray(b))return false;
  const oa=a as Record<string,unknown>,ob=b as Record<string,unknown>;
  const ka=Object.keys(oa),kb=Object.keys(ob);
  if(ka.length!==kb.length)return false;
  for(let i=0;i<ka.length;i++){
    const k=ka[i];
    if(!Object.prototype.hasOwnProperty.call(ob,k)||!deepEqual(oa[k],ob[k]))return false;
  }
  return true;
}

function sameOptionalValue(a:unknown,b:unknown):boolean{
  if(a===b)return true;
  if(a==null&&b==null)return true;
  return deepEqual(a??null,b??null);
}

/** Direct structural comparison covering every field in `shiftRenderSignature` without JSON.stringify allocations. */
export function sameShiftRender(a:Row,b:Row):boolean{
  if(a===b)return true;
  if(a.start!==b.start||a.end!==b.end||a.assignment_type_id!==b.assignment_type_id
    ||a.type_revision!==b.type_revision||a.location_id!==b.location_id
    ||!!a.locked!==!!b.locked||!!a.cancelled!==!!b.cancelled||!!a.closed!==!!b.closed
    ||(a.cancellation_reason??null)!==(b.cancellation_reason??null)
    ||(a.closure_reason??null)!==(b.closure_reason??null)
    ||(a.uncounted_people??0)!==(b.uncounted_people??0)
    ||!!a.context!==!!b.context
    ||(a.saving??null)!==(b.saving??null)
    ||!!a.leave_status_unknown!==!!b.leave_status_unknown)return false;
  if(!deepEqual(a.service_ids,b.service_ids))return false;
  if(!sameOptionalValue(a.participants??[],b.participants??[]))return false;
  if(!sameOptionalValue(a.attributes,b.attributes))return false;
  if(!sameOptionalValue(a.double_booking_conflicts,b.double_booking_conflicts))return false;
  if(!sameOptionalValue(a.absence_reports,b.absence_reports))return false;
  if(!sameOptionalValue(a.usual_assignee_unavailability,b.usual_assignee_unavailability))return false;
  if(!sameOptionalValue(a.supervisor_count,b.supervisor_count))return false;
  if(!sameOptionalValue(a.trainee_count,b.trainee_count))return false;
  if(!sameOptionalValue(a.pairing_credit,b.pairing_credit))return false;
  if(!sameOptionalValue(a.supervisor_shortfalls,b.supervisor_shortfalls))return false;
  if(!sameOptionalValue(a.own_approved_leave_ids,b.own_approved_leave_ids))return false;
  if(!sameOptionalValue(a.approvedLeaveFor,b.approvedLeaveFor))return false;
  return true;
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
    let first='';
    if(f.shift_id){first=String(f.shift_id);put(first,f);}
    const affected=f.detail?.affected_shift_ids;
    if(Array.isArray(affected)&&affected.length){
      const seen=affected.length>1?new Set<string>(first?[first]:[]):null;
      for(const raw of affected){
        const id=String(raw);
        if(seen){if(!seen.has(id)){seen.add(id);put(id,f);}}
        else if(id!==first)put(id,f);
      }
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
  return deepEqual(a,b);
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
    if(ps!==ns&&!sameShiftRender(ps,ns)){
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
    for(const [id,a] of pf){
      const b=nf.get(id);
      if(!b||!deepEqual(a,b))changedShiftIds.add(id);
    }
    for(const id of nf.keys())if(!pf.has(id))changedShiftIds.add(id);
  }

  const prevCov=coverageNow(pw),nextCov=coverageNow(nw);
  if(prevCov!==nextCov){
    const pc=indexCoverageByShift(prevCov),nc=indexCoverageByShift(nextCov);
    for(const [id,a] of pc){
      const b=nc.get(id);
      if(!b||!deepEqual(a,b))changedShiftIds.add(id);
    }
    for(const id of nc.keys())if(!pc.has(id))changedShiftIds.add(id);
  }

  const prevStale=outOfDate(pw),nextStale=outOfDate(nw);
  if(prevStale!==nextStale){
    for(const id of prevStale)if(!nextStale.has(id))changedShiftIds.add(id);
    for(const id of nextStale)if(!prevStale.has(id))changedShiftIds.add(id);
  }

  for(const id of changedShiftIds){
    const ps=prevById.get(id),ns=nextById.get(id);
    if(ps){const d=dayOf(ps);if(inPeriod.has(d))changedDays.add(d);}
    if(ns){const d=dayOf(ns);if(inPeriod.has(d))changedDays.add(d);}
  }
  return {structural:false,changedShiftIds,changedDays,addedIds,removedIds};
}

/** Returns the IDs of untouched shifts whose displayed short-name label changed because a participant edit
 *  altered disambiguation across the period (e.g. adding a second "Dr. Smith" expands an existing "D. Smith"
 *  elsewhere on the grid). Callers can repaint just those few affected cells in place instead of redrawing the
 *  entire grid. */
export function displayedNameChangedShiftIds(
  prevShifts:readonly Row[],
  nextShifts:readonly Row[],
  people:ReadonlyMap<string,Row>,
  isPrint:boolean,
  changedShiftIds?:ReadonlySet<string>,
):Set<string>{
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
  const renamed=new Set<string>();
  for(const id of b.seen){
    if(!a.seen.has(id))continue;
    const p=people.get(id);
    if(p&&labelA(p)!==labelB(p))renamed.add(id);
  }
  const affected=new Set<string>();
  if(!renamed.size)return affected;
  for(const s of nextShifts){
    const sid=String(s.id);
    if(changedShiftIds?.has(sid))continue;
    for(const p of (s.participants||[]) as Row[]){
      if((p.person_id&&renamed.has(String(p.person_id)))||(p.supervisor_person_id&&renamed.has(String(p.supervisor_person_id)))){
        affected.add(sid);
        break;
      }
    }
  }
  return affected;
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
  return displayedNameChangedShiftIds(prevShifts,nextShifts,people,isPrint,changedShiftIds).size===0;
}

/** Weakly-registered live patcher attached to a mounted `#schedule-view` (or layout root) so GC always
 *  collects old views immediately when detached. */
export type SchedulePatchFn=(input:unknown)=>boolean;
const patchers=new WeakMap<Element,SchedulePatchFn>();
export function registerSchedulePatcher(host:Element,patch:SchedulePatchFn):void{patchers.set(host,patch);}
export function getSchedulePatcher(host:Element|null|undefined):SchedulePatchFn|undefined{return host?patchers.get(host):undefined;}
