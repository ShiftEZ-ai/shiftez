import type {Row,WorkspaceData} from './types.js';
import {LIVE_EDIT_SESSIONS,SCHEDULE_DETAIL_FIELDS,type LiveChange,type LiveEdit,type LiveScope,type ScheduleParticipant,type ScheduleSession,type WorkspacePartPage} from './generated.js';

function withoutDetail(row:Row,fields:readonly string[]):Row{
  const kept={...row};
  for(const key of fields)delete kept[key];
  return kept;
}
const scheduleParticipant=(row:Row)=>withoutDetail(row,SCHEDULE_DETAIL_FIELDS.participant) as unknown as ScheduleParticipant;
export const scheduleSession=(row:Row):ScheduleSession=>({
  ...withoutDetail(row,SCHEDULE_DETAIL_FIELDS.session),participants:(row.participants||[]).map(scheduleParticipant),
}) as ScheduleSession;
const scheduleCoverage=(rows:Row[])=>rows.map(row=>withoutDetail(row,SCHEDULE_DETAIL_FIELDS.coverage));


/** Another person's edit carried on a workspace pulse change (PERF remote-watcher 1f08c8059): the same compact fields
 *  as the edit's own reply, so it is applied through the same path (applyEditDelta via app.ts patchDraft, which needs the
 *  held draft at the delta's base revision). Without its scoped findings and coverage it is partial: null, read whole. */
export function remoteEdit(c:LiveChange):Row|null{
  const x=c as unknown as Row,d=x.delta as EditDelta|undefined;
  return c.scope==='workspace'&&!!c.id&&x.workspace_reread_required!==true&&d&&x.workspace&&x.health&&Array.isArray(d.findings?.items)&&Array.isArray(d.coverage?.items)?x:null;
}

/** A pulse's changes with this page's own rota check taken out (PERF slice c: the worker names the check's job on its
 *  workspace change, and settle applies that job's delta). `own` says whether a change is that check landing. `skip`:
 *  the check was all the pulse said and nobody's activity moved, so nothing is read; otherwise the remaining changes
 *  (someone's edit to the same rota among them) are handled as usual. */
export function withoutOwnCheck(changes:LiveChange[]|null,own:(c:LiveChange)=>boolean,moved:boolean):{changes:LiveChange[]|null;skip:boolean}{
  if(!changes)return {changes,skip:false};
  const rest=changes.filter(c=>!own(c));
  return {changes:rest,skip:rest.length<changes.length&&!rest.length&&!moved};
}

/** Whether a live pulse touches any catalogue list scope (`listScopes`) outside this tab's own writes (or an
 *  unspecified activity move where anything may have changed). Used to mark held catalogues stale when the open page
 *  does not reload them immediately. */
export function hasListChange(
  changes:readonly LiveChange[]|null,
  own:(c:LiveChange)=>boolean,
  listScopes:readonly LiveScope[],
  moved:boolean,
):boolean{
  if(!changes)return moved;
  return changes.some(c=>!own(c)&&listScopes.includes(c.scope));
}

/** Catalogue keys (`<kind>:<id>`) referenced by schedule shifts that are absent from `catalogues` and not already
 *  recorded in `checked` as absent or inaccessible for this session. */
export function missingCatalogueRefs(
  shifts:readonly Pick<ScheduleSession,'service_ids'|'location_id'|'assignment_type_id'|'participants'>[],
  catalogues:Partial<Record<'services'|'locations'|'assignment_types'|'people',readonly {id:string}[]>>,
  checked?:ReadonlySet<string>,
):string[]{
  if(!shifts.length)return [];
  const have=(kind:'services'|'locations'|'assignment_types'|'people')=>new Set((catalogues[kind]||[]).map(r=>r.id));
  const services=have('services'),locations=have('locations'),types=have('assignment_types'),people=have('people');
  const missing=new Set<string>();
  const need=(kind:string,id:string|null|undefined,known:Set<string>)=>{
    if(!id||known.has(id))return;
    const key=`${kind}:${id}`;
    if(!checked?.has(key))missing.add(key);
  };
  for(const s of shifts){
    need('locations',s.location_id,locations);
    need('assignment_types',s.assignment_type_id,types);
    for(const sid of s.service_ids||[])need('services',sid,services);
    for(const p of s.participants||[]){
      need('people',p.person_id,people);
      need('people',p.supervisor_person_id,people);
    }
  }
  return [...missing];
}

export interface EditDeltaQuotas {
  person_ids?:string[];rows:Row[];complete?:boolean;metric_version?:string|null;timezone?:string|null;
  basis?:string|null;fingerprint?:string|null;source_state?:string|null;empty_policy_ids?:string[]|null;absent?:boolean;
}

/** A draft edit's delta (edit, Undo and Redo replies: build/handoff/EDIT-DELTA.md): what changed from `base_revision`
 * to `revision`. Findings, coverage and quota rows are replaced inside their scope, never merged by guess. */
export interface EditDelta {
  base_revision:number;revision:number;stale?:boolean;base_evaluated_at?:string|null;
  shifts?:Row[];removed_shift_ids?:string[];
  assignments?:Row[];removed_assignment_ids?:string[];
  findings?:{shift_ids?:string[];person_ids?:string[];items:Row[]};
  coverage?:{shift_ids?:string[];person_ids?:string[];items:Row[]};
  quota_report?:EditDeltaQuotas|null;
  current_fingerprint?:string;current_input_revision?:number;current_availability_revision?:number;
}

export interface CompleteCheckVerdict {
  workspace_id:string;revision:number;content_revision:number;
  input_revision:number;availability_revision:number;
  fingerprint:string;matches_queued_inputs:boolean;
}

export interface CompleteCheckDelta {
  kind:'complete_check';workspace_id:string;revision:number;stale?:boolean;partial?:boolean;
  current_fingerprint?:string;current_input_revision?:number;current_availability_revision?:number;
  checked_inputs?:CompleteCheckVerdict|null;
  can_undo?:boolean;undo_edit?:Row|null;can_redo?:boolean;reviewer_involved?:boolean;
  review_items?:Row[];planning_context?:Row|null;linked_summary?:Row|null;
  validation:Row;health?:WorkspaceData['health']|null;
}

/** A stamp's fraction past the millisecond, in microseconds: `.654129` gives 129; `.654`, `.654000` or none give 0. */
const subMillisecond=(s:string)=>Number((/\.\d{3}(\d{0,3})/.exec(s)?.[1]||'').padEnd(3,'0'));
export function compareCheckedAt(a:unknown,b:unknown):number{
  if(!a&&!b)return 0;
  if(!a)return -1;
  if(!b)return 1;
  // One instant has many spellings: the lean Fix list says Z, the detail +00:00, and a fraction may be padded or
  // dropped. The instant decides, then its microseconds.
  const sa=String(a),sb=String(b),ta=Date.parse(sa),tb=Date.parse(sb);
  if(Number.isFinite(ta)&&Number.isFinite(tb))return ta-tb||subMillisecond(sa)-subMillisecond(sb);
  return sa<sb?-1:sa>sb?1:0;
}

/** Chooses the newer full draft copy when an earlier whole-rota read resolves after an edit or completed check. */
export function keepNewerDraft(held:WorkspaceData|undefined,incoming:WorkspaceData):WorkspaceData{
  if(!held||held.partial||String(held.workspace.id)!==String(incoming.workspace.id))return incoming;
  const heldRev=Number(held.workspace.revision),nextRev=Number(incoming.workspace.revision);
  if(heldRev>nextRev)return held;
  if(nextRev>heldRev)return incoming;
  const heldInputs=Number(held.current_input_revision??0),nextInputs=Number(incoming.current_input_revision??0);
  const heldAvail=Number(held.current_availability_revision??0),nextAvail=Number(incoming.current_availability_revision??0);
  if(nextInputs>heldInputs||nextAvail>heldAvail)return incoming;
  if(heldInputs>nextInputs||heldAvail>nextAvail)return held;
  if(held.current_fingerprint!==incoming.current_fingerprint)return incoming;
  const heldV=held.workspace.validation,nextV=incoming.workspace.validation;
  const heldCurrent=held.workspace.validation_current===true&&heldV?.scope!=='command_changes';
  const nextCurrent=incoming.workspace.validation_current===true&&nextV?.scope!=='command_changes';
  if(heldCurrent&&!nextCurrent)return held;
  if(nextCurrent&&!heldCurrent)return incoming;
  return compareCheckedAt(heldV?.evaluated_at,nextV?.evaluated_at)>0?held:incoming;
}

/** A finished check's envelope when it is the complete, current check of this whole copy's revision, never older than the
 *  check the copy holds; else null. Whose content and inputs it checked is the caller's to compare (by fingerprint). */
function finishedCheck(copy:WorkspaceData|null|undefined,reply:Row|null|undefined):CompleteCheckDelta|null{
  const d=reply?.delta as CompleteCheckDelta|undefined;
  if(!copy||copy.partial||!d||d.kind!=='complete_check'||d.stale!==false||d.partial||!d.validation||!d.health?.summary
    ||String(d.workspace_id)!==String(copy.workspace.id)||Number(d.revision)!==Number(copy.workspace.revision)
    ||!Array.isArray(d.validation.findings)||!Array.isArray(d.validation.coverage))return null;
  const previous=copy.workspace.validation,fingerprint=d.current_fingerprint??d.validation.fingerprint;
  if(!fingerprint||d.validation.fingerprint!==fingerprint
    ||previous?.evaluated_at&&(!d.validation.evaluated_at||compareCheckedAt(d.validation.evaluated_at,previous.evaluated_at)<0))return null;
  return d;
}
/** Matches a finished check delta to `held` safely enough to apply in place (#3996): either an exact canonical
 *  fingerprint match, or an upgrade of a pending save (`scope === 'command_changes'`) backed by the server's explicit
 *  `checked_inputs` verdict and strict revision/input/drift guards. Any uncertainty returns null for a full reload. */
function matchFinishedCheck(held:WorkspaceData|undefined,reply:Row|null|undefined,inputsMoved=false):CompleteCheckDelta|null{
  const d=finishedCheck(held,reply);
  if(!held||!d)return null;
  if(held.current_fingerprint&&d.validation.fingerprint===held.current_fingerprint)return d;
  if(inputsMoved||held.inputs_behind||typeof held.current_fingerprint!=='string'||held.current_fingerprint===''
    ||held.workspace.base_publication_id||held.workspace.status!=='draft'||held.workspace.archived_at
    ||held.workspace.validation?.scope!=='command_changes'||held.wishes?.length)return null;
  const v=d.checked_inputs,rev=held.workspace.revision,contentRev=held.workspace.content_revision;
  const inRev=held.current_input_revision,availRev=held.current_availability_revision;
  if(!v||v.matches_queued_inputs!==true||String(v.workspace_id)!==String(held.workspace.id)
    ||typeof rev!=='number'||!Number.isFinite(rev)||typeof d.revision!=='number'||d.revision!==rev||v.revision!==rev
    ||typeof contentRev!=='number'||!Number.isFinite(contentRev)||v.content_revision!==contentRev
    ||typeof inRev!=='number'||!Number.isFinite(inRev)||typeof availRev!=='number'||!Number.isFinite(availRev)
    ||typeof d.current_input_revision!=='number'||typeof d.current_availability_revision!=='number'
    ||d.current_input_revision!==inRev||d.current_availability_revision!==availRev
    ||v.input_revision!==inRev||v.availability_revision!==availRev
    ||typeof d.current_fingerprint!=='string'||d.current_fingerprint===''
    ||d.validation.fingerprint!==d.current_fingerprint||v.fingerprint!==d.current_fingerprint)return null;
  return d;
}
/** Applies a terminal complete-check envelope to the held full rota. A partial,
 * stale or missing envelope must use the authoritative workspace read. */
export function applyCheckDelta(held:WorkspaceData|undefined,reply:Row|null|undefined,inputsMoved=false):WorkspaceData|null{
  const d=matchFinishedCheck(held,reply,inputsMoved);
  if(!held||!d)return null;
  const validation={...withoutDetail(d.validation,SCHEDULE_DETAIL_FIELDS.check),coverage:scheduleCoverage(d.validation.coverage)};
  const {undo_change_id:_undoChangeId,...baseWorkspace}=held.workspace;
  const {check_behind:_checkBehind,...copy}=held;  // the findings are this check's from here on
  const workspace={
    ...baseWorkspace,
    ...(typeof d.can_undo==='boolean'?{can_undo:d.can_undo,undo_edit:d.undo_edit??null}:{}),
    validation,
    validation_current:true,
  };
  return {
    ...copy,
    workspace,
    health:d.health??undefined,
    current_fingerprint:String(d.current_fingerprint??d.validation.fingerprint),
    ...(typeof d.current_input_revision==='number'?{current_input_revision:d.current_input_revision}:{}),
    ...(typeof d.current_availability_revision==='number'?{current_availability_revision:d.current_availability_revision}:{}),
    ...(typeof d.can_redo==='boolean'?{can_redo:d.can_redo}:{}),
    ...(typeof d.reviewer_involved==='boolean'?{reviewer_involved:d.reviewer_involved}:{}),
    ...(d.review_items!==undefined?{review_items:d.review_items}:{}),
    ...(d.planning_context!==undefined?{planning_context:d.planning_context,linked_summary:d.linked_summary}:{}),
  };
}
/** What a finished check says about the rota on screen (`shown`). Only `current` proves the screen; `newer`: the rota's
 *  inputs moved on from what is drawn. A copy drawn from this page's own save has no fingerprint of its own to compare:
 *  none, or the reply's provisional one while its check is pending. Its revision and both input revisions name it. */
export function checkOfShown(shown:WorkspaceData|null|undefined,reply:Row|null|undefined):'current'|'newer'|'unproven'{
  const d=reply?.delta as CompleteCheckDelta|undefined;
  if(!shown||d?.kind!=='complete_check'||String(d.workspace_id)!==String(shown.workspace.id)
    ||Number(d.revision)!==Number(shown.workspace.revision))return 'unproven';
  const inputs=(x:{current_input_revision?:unknown;current_availability_revision?:unknown})=>
    [x.current_input_revision,x.current_availability_revision].every(n=>typeof n==='number')?`${x.current_input_revision}:${x.current_availability_revision}`:'';
  const fingerprint=d.current_fingerprint??d.validation?.fingerprint;
  const own=!shown.current_fingerprint||shown.workspace.validation?.scope==='command_changes';
  const [mine,its]=own?[inputs(shown),inputs(d)]:[shown.current_fingerprint,fingerprint];
  if(d.stale===true||shown.inputs_behind||mine&&its&&mine!==its)return 'newer';
  return mine&&its&&finishedCheck(shown,reply)?'current':'unproven';
}

function patchSessions(held:WorkspaceData,rows:Row[],removed:string[]){
  const gone=new Set(removed.map(String)),byId=new Map<string,ScheduleSession>();
  for(const s of held.shifts)if(!gone.has(String(s.id)))byId.set(String(s.id),s);
  for(const s of rows)byId.set(String(s.id),scheduleSession(s));
  return byId;
}
// The server's order (snapshots.workspace_shifts): start, then id.
const orderedSessions=(byId:Map<string,ScheduleSession>)=>[...byId.values()].sort((a,b)=>String(a.start).localeCompare(String(b.start))||String(a.id).localeCompare(String(b.id)));
type ShownWindow={ids:Set<string>;overlaps:(row:Row)=>boolean};
/** Replace the held check rows inside the delta's scope, respecting the displayed window. */
function replaceScoped(held:Row[]|undefined,part:{shift_ids?:string[];person_ids?:string[];items?:Row[]}|null|undefined,findings=false,shown?:ShownWindow){
  if(!part||!Array.isArray(part.items))return held;
  const shifts=new Set(part.shift_ids||[]),people=new Set(part.person_ids||[]);
  const inScope=(row:Row)=>shifts.has(String(row.shift_id))||!!row.person_id&&people.has(String(row.person_id))
    ||findings&&Array.isArray(row.detail?.affected_shift_ids)&&row.detail.affected_shift_ids.some((id:unknown)=>shifts.has(String(id)));
  const items=shown?part.items.filter(row=>findings?findingShown(row,shown):shown.ids.has(String(row.shift_id))&&shown.overlaps(row)):part.items;
  return [...(held||[]).filter(row=>!inScope(row)),...items];
}
/** As in workspace_detail.part, session links take priority. An unlinked observation must overlap the
 *  displayed dates unless it has no time bounds, in which case it applies to the whole rota. */
function findingShown(finding:Row,shown:ShownWindow):boolean{
  return observations(finding).some(o=>{const related=relatedSessions(o);return related.length?related.some(id=>shown.ids.has(id)):shown.overlaps(o);});
}
/** An abbreviated derived finding takes its parent's context (packages/domain/validation.py finding_observations). */
function observations(f:Row):Row[]{
  const children=f.detail?.derived_findings;if(!Array.isArray(children))return [f];
  const {derived_findings:_children,...detail}=f.detail,context={...f,detail};
  return [context,...children.flatMap((c:Row)=>observations(['shift_id','person_id','rule_id'].every(k=>k in c)?c:{...context,...c}))];
}
const relatedSessions=(o:Row):string[]=>[...(Array.isArray(o.detail?.affected_shift_ids)?o.detail.affected_shift_ids:[]),...(o.shift_id?[o.shift_id]:[])].map(String);

/** Which check a rota shows, as an edit names the checks it leads from and to (planning.py check_name). */
const checkName=(w:Row):string=>{const v=w.validation as Row|null|undefined;return `${v?.evaluated_at||''}/${v?.fingerprint||''}`;};
/** Two edits of one rota named in a row, as one; null when the second does not follow the first, a check ended between
 *  them, or they name too many. */
export function joinedEdit(first:LiveEdit|null|undefined,then:LiveEdit|null|undefined):LiveEdit|null{
  if(!first||!then||first.revision!==then.base_revision||first.check!==then.base_check)return null;
  const shift_ids=[...new Set([...first.shift_ids,...then.shift_ids])];
  return shift_ids.length>LIVE_EDIT_SESSIONS?null:{...then,base_revision:first.base_revision,base_check:first.base_check,shift_ids};
}
/** What to ask for once an edit is named on a week held (`parts?part=edit`): its sessions, and those the week shows as
 *  overlapping one of them, which may no longer. Null: the edit was made on another week than this, or a check ended since it
 *  was read, which changed more than the edit names. It is read whole. */
export function editedSessions(held:WorkspaceData|undefined,edit:LiveEdit|null|undefined):string[]|null{
  if(!held?.partial||!edit||held.workspace.status!=='draft'||held.workspace.base_publication_id
    ||Number(held.workspace.revision)!==edit.base_revision||checkName(held.workspace)!==edit.base_check)return null;
  const named=new Set(edit.shift_ids);
  for(const s of held.shifts as unknown as Row[])if((s.double_booking_conflicts as Row[]|undefined)?.some(c=>named.has(String(c.other_shift_id))))named.add(String(s.id));
  return named.size>2*LIVE_EDIT_SESSIONS?null:[...named];
}
/** The week held with the answer to `editedSessions` put in: the sessions, cover and findings it speaks for are replaced
 *  whole, the rota's outline is the answer's, and the rest stays. It is then what readWindow would read. Null when the
 *  answer is of another revision or other scheduling inputs, or a check has ended since the edit: what stays would be of
 *  an older check than the outline says. That is read whole. */
export function applyEditedPart(held:WorkspaceData,edit:LiveEdit,page:WorkspacePartPage):WorkspaceData|null{
  const d=page.detail as unknown as WorkspaceData|null|undefined;
  if(page.part!=='edit'||!d||!page.shift_ids||!page.findings||page.has_more||page.revision!==edit.revision
    ||Number(d.workspace.revision)!==edit.revision||d.workspace.status!=='draft'||checkName(d.workspace)!==edit.check
    ||d.current_input_revision!==held.current_input_revision||d.current_availability_revision!==held.current_availability_revision)return null;
  const named=new Set(page.shift_ids),old=held.workspace.validation,now=d.workspace.validation;
  const byId=new Map(held.shifts.filter(s=>!named.has(String(s.id))).map(s=>[String(s.id),s]));
  for(const s of page.items)byId.set(String(s.id),s as unknown as ScheduleSession);
  const touched=(f:Row)=>observations(f).some(o=>{const related=relatedSessions(o);return !related.length||related.some(id=>named.has(id));});
  const validation=now?{...now,
    findings:[...((old?.findings||[]) as Row[]).filter(f=>!touched(f)),...page.findings],
    coverage:[...((old?.coverage||[]) as Row[]).filter(c=>!named.has(String(c.shift_id))),...page.coverage]}:now;
  return {...d,shifts:orderedSessions(byId),wishes:page.wishes as WorkspaceData['wishes'],workspace:{...d.workspace,validation},partial:true} as WorkspaceData;
}

function patchQuotaReport(held:Record<string,unknown>|null|undefined,patch:EditDeltaQuotas|null|undefined):Record<string,unknown>|undefined{
  if(!patch)return held??undefined;
  if(patch.absent)return undefined;
  const people=new Set((patch.person_ids||[]).map(String));
  const kept=((held?.rows||[]) as Row[]).filter(r=>!people.has(String(r.person_id)));
  const rows=[...kept,...(patch.rows||[])].sort((a,b)=>
    String(a.display_name||'').toLowerCase().localeCompare(String(b.display_name||'').toLowerCase())
    ||String(a.person_id||'').localeCompare(String(b.person_id||''))
    ||String(a.policy_id||'').localeCompare(String(b.policy_id||''))
    ||String(a.starts_on||'').localeCompare(String(b.starts_on||''))
    ||String(a.comparison||'').localeCompare(String(b.comparison||'')));
  const meta:Record<string,unknown>={};
  for(const k of ['metric_version','timezone','basis','fingerprint','source_state','empty_policy_ids'] as const){
    if(patch[k]!==undefined&&patch[k]!==null)meta[k]=patch[k];
  }
  return {...(held||{}),...meta,complete:patch.complete??held?.complete??true,rows};
}

/** The draft as the server now has it, from the copy held and the reply's delta; null when it cannot be applied exactly
 *  (no delta, stale, a different revision, only a window held, no current fingerprint): the caller reads the rota whole. */
export function applyEditDelta(held:WorkspaceData|undefined,reply:Row|null|undefined):WorkspaceData|null{
  if(reply?.workspace_reread_required===true)return null;
  const d=reply?.delta as EditDelta|undefined,w=reply?.workspace as Row|undefined;
  // An amendment's change list (change_diff) is the server's to recompute: read it whole.
  // A provisional draft patched only from committed shift rows (current_fingerprint === '') holds stale
  // findings/coverage outside the last edit and must never be upgraded to an authoritative check by a delta.
  if(!held||held.partial||held.current_fingerprint===''||held.workspace.base_publication_id||!d||d.stale||!w||!d.current_fingerprint)return null;
  if(Number(held.workspace.revision)!==Number(d.base_revision)||Number(w.revision)!==Number(d.revision))return null;
  // The findings held come from another check than the one this save was compared with (it ended on the server unread
  // here). What changed between the two is in no delta, so a save checked in full cannot be drawn from it. While this
  // save's own check is pending the copy is only marked: that check brings the findings whole.
  const checkBehind=held.check_behind||d.base_evaluated_at!==undefined&&compareCheckedAt(d.base_evaluated_at,held.workspace.validation?.evaluated_at)!==0;
  if(checkBehind&&((w.validation||reply!.validation) as Row|undefined)?.scope!=='command_changes')return null;
  const byId=patchSessions(held,d.shifts||[],d.removed_shift_ids||[]);
  // Assignments on their own: each lands in its session (by shift_id); a session not held means the copy is incomplete.
  const leaving=new Set(d.removed_assignment_ids||[]);
  const joining=new Map<string,ScheduleParticipant[]>();for(const a of d.assignments||[]){const k=String(a.shift_id);joining.set(k,[...(joining.get(k)||[]),scheduleParticipant(a)]);}
  for(const k of joining.keys())if(!byId.has(k))return null;
  // A session sent whole is taken as it is: assignment patches for it are not applied on top (EDIT-DELTA.md).
  const whole=new Set((d.shifts||[]).map(s=>String(s.id)));
  if(leaving.size||joining.size)for(const [id,s] of byId){if(whole.has(id))continue;
    const add=joining.get(id),drop=(s.participants||[]).some(p=>leaving.has(String(p.id)));if(!add&&!drop)continue;
    const ids=new Set((add||[]).map(a=>String(a.id)));
    byId.set(id,{...s,participants:[...(s.participants||[]).filter(p=>!leaving.has(String(p.id))&&!ids.has(String(p.id))),...(add||[])]});
  }
  const shifts=orderedSessions(byId);
  const old=held.workspace.validation||{};
  // A check may finish between two edits while its result is still unread here. Keep every session named by
  // that earlier pending check marked until the newest check is read. Its scoped findings are already authoritative
  // for the first edit, so an overlapping finding in the later delta must not resurrect one that edit cleared.
  const previousStaleIds=new Set((checkBehind&&Array.isArray(old.stale_shift_ids)?old.stale_shift_ids:[]).map(String));
  const incomingFindings=checkBehind&&d.findings?.items
    ?{...d.findings,items:d.findings.items.filter(f=>!observations(f).some(o=>relatedSessions(o).some(id=>previousStaleIds.has(id))))}
    :d.findings;
  const findings=replaceScoped(old.findings,incomingFindings,true),coverage=replaceScoped(old.coverage,d.coverage&&{...d.coverage,items:scheduleCoverage(d.coverage.items)});
  const quotaReport=patchQuotaReport(old.quota_report,d.quota_report);
  // The reply's workspace carries the check as a summary (counts, fingerprint); the held findings, coverage and quota rows, patched, stay.
  // (serialization.compact_reply puts it on the workspace, or beside it as `validation`).
  // Provisional check fields belong only to the reply that carries them, never inherited from an earlier provisional check.
  const summary=(w.validation||reply!.validation||{}) as Row;
  // A save checked at once leaves nothing of the earlier score: the reply's own, or none until the rota is read again.
  const {scope:_scope,stale_since:_staleSince,stale_shift_ids:_staleShifts,counted_shift_ids:_counted,quota_report:_oldQuota,score:earlier,...base}=old;
  const staleShiftIds=checkBehind
    ?[...new Set([...previousStaleIds,...(Array.isArray(summary.stale_shift_ids)?summary.stale_shift_ids.map(String):[])])]
    :Array.isArray(summary.stale_shift_ids)?summary.stale_shift_ids:undefined;
  const validation={...base,...(summary.scope==='command_changes'&&earlier!==undefined?{score:earlier}:{}),...withoutDetail(summary,SCHEDULE_DETAIL_FIELDS.check),findings,coverage,...(staleShiftIds?.length?{stale_shift_ids:staleShiftIds}:{}),...(quotaReport!==undefined?{quota_report:quotaReport}:{})};
  const hasCurrent=summary.scope==='command_changes'||typeof w.validation_current==='boolean'||typeof held.workspace.validation_current==='boolean';
  const current=summary.scope==='command_changes'?false
    :typeof w.validation_current==='boolean'?w.validation_current
    :Boolean(summary.fingerprint&&summary.fingerprint===d.current_fingerprint&&!summary.scope);
  // The reply names the inputs the save met. Ones that moved before it are not in this copy, whatever revision it now names.
  const behind=held.inputs_behind||([[d.current_input_revision,held.current_input_revision],[d.current_availability_revision,held.current_availability_revision]] as const)
    .some(([now,was])=>typeof now==='number'&&now!==was);
  return {...held,...(behind?{inputs_behind:true}:{}),...(checkBehind?{check_behind:true}:{}),workspace:{...held.workspace,...w,validation,...(hasCurrent?{validation_current:current}:{})},health:reply?.health,shifts,current_fingerprint:d.current_fingerprint,
    current_input_revision:d.current_input_revision??held.current_input_revision,current_availability_revision:d.current_availability_revision??held.current_availability_revision,
    ...(typeof reply?.can_redo==='boolean'?{can_redo:reply.can_redo}:{})};
}

/** #3846: the reply's delta when it is the edit's own account of exactly this copy's revision: its sessions are whole (a
 *  fix action's top-level rows are abbreviated: captured labels, no overlap flags), and its findings and coverage match
 *  the sessions it names. Null for no delta, a stale one, another base, or one about assignments (its sessions are not
 *  the ones changed): those rows lack the sessions' current details until the rota is read again. */
export function exactEditDelta(held:WorkspaceData|undefined,reply:Row|null|undefined):EditDelta|null{
  if(reply?.workspace_reread_required===true)return null;
  const d=reply?.delta as EditDelta|null|undefined,w=reply?.workspace as Row|undefined;
  return !!held&&!!w&&!!d&&d.stale!==true&&Number(d.base_revision)===Number(held.workspace.revision)&&Number(d.revision)===Number(w.revision)
    &&Array.isArray(d.shifts)&&!d.assignments?.length&&!d.removed_assignment_ids?.length?d:null;
}
const hasAuditedOverride=(p:Row)=>typeof p.override_reason==='string'&&p.override_reason.trim().length>=3;
const ABSENCE_CONFLICT_CODES=new Set(['UNAVAILABLE','EXTERNAL_ROTATION']);
function provisionalPresentCount(shift:Row):number{
  const participants=(shift.participants||[]) as Row[];
  const reported=new Set(((shift.absence_reports||[]) as Row[]).map(r=>String(r.person_id)));
  const overlap=new Set(((shift.double_booking_conflicts||[]) as Row[]).filter(c=>String(c.code)==='TIME_OVERLAP').map(c=>String(c.person_id)));
  const absent=new Set(((shift.double_booking_conflicts||[]) as Row[]).filter(c=>ABSENCE_CONFLICT_CODES.has(String(c.code))).map(c=>String(c.person_id)));
  return participants.filter(p=>{
    const pid=String(p.person_id);
    if(reported.has(pid)||overlap.has(pid))return false;
    if(!absent.has(pid))return true;
    return hasAuditedOverride(p);
  }).length;
}
function requiredMinimumOf(shift:Row):number{
  const reqs=shift.type_snapshot?.definition?.requirements;
  if(!Array.isArray(reqs))return 0;
  return reqs.reduce((max:number,r:Row)=>Math.max(max,Math.max(0,Number(r?.minimum)||0)),0);
}
function isRealCoverageRow(cov:Row):boolean{
  return 'required' in cov||'available_eligible' in cov||'places_open' in cov||'status' in cov;
}
function patchCommittedCoverage(held:WorkspaceData,oldCoverage:Row[]|undefined,rows:Row[],removed:string[],reply:Row,overlaps:(row:Row)=>boolean):Row[]{
  const gone=new Set(removed.map(String));
  const changedById=new Map<string,Row>(rows.map(s=>[String(s.id),s]));
  const affected=new Set<string>([...gone,...changedById.keys()]);
  const replyDelta=reply.delta as EditDelta|null|undefined;
  const matchingDelta=!!replyDelta&&replyDelta.stale!==true
    &&Number(replyDelta.base_revision)===Number(held.workspace.revision)
    &&Number(replyDelta.revision)===Number(reply.workspace?.revision);
  const serverItems=matchingDelta&&Array.isArray(replyDelta.coverage?.items)
    ?scheduleCoverage(replyDelta.coverage!.items)
    :Array.isArray(reply.coverage)?scheduleCoverage(reply.coverage as Row[]):null;
  if(serverItems){
    const scope=matchingDelta&&replyDelta.coverage?.shift_ids?.length?replyDelta.coverage:{shift_ids:[...affected],person_ids:[],items:serverItems};
    const shown=held.partial?{ids:new Set([...held.shifts.map(s=>String(s.id)),...rows.map(s=>String(s.id))].filter(id=>!gone.has(id))),overlaps}:undefined;
    return replaceScoped(oldCoverage,{...scope,items:serverItems},false,shown)||[];
  }
  const priorShiftById=new Map<string,Row>((held.shifts||[]).map(s=>[String(s.id),s as unknown as Row]));
  const seenShifts=new Set<string>();
  const kept:Row[]=[];
  for(const cov of oldCoverage||[]){
    const sid=String(cov.shift_id);
    if(gone.has(sid))continue;
    const s=changedById.get(sid);
    if(!s){kept.push(cov);continue;}
    seenShifts.add(sid);
    if(!isRealCoverageRow(cov)){kept.push(cov);continue;}
    const scheduled=(s.participants||[]).length;
    if(s.cancelled||s.closed){
      kept.push({...cov,start:s.start,end:s.end,scheduled,available_eligible:0,required:0,places_needed:0,places_filled:0,places_open:0,status:s.closed?'closed':'cancelled'});
      continue;
    }
    const present=provisionalPresentCount(s);
    const priorShift=priorShiftById.get(sid);
    if(priorShift&&String(priorShift.start)===String(s.start)&&String(priorShift.end)===String(s.end)){
      const oldPresent=provisionalPresentCount(priorShift);
      const delta=present-oldPresent;
      const required=Math.max(0,Number(cov.required??(cov.status==='gap'?1:0)));
      const needed=Math.max(required,Number(cov.places_needed??required));
      const baseAvail=cov.available_eligible!=null?Number(cov.available_eligible):oldPresent;
      const available=Math.min(present,Math.max(0,baseAvail+delta));
      const open=Math.max(0,needed-available);
      const filled=Math.max(0,needed-open);
      const status=needed===0&&required===0?(cov.status==='not_staffed'?'not_staffed':'covered'):open>0?'gap':'covered';
      kept.push({...cov,scheduled,available_eligible:available,places_needed:needed,places_filled:filled,places_open:open,status});
      continue;
    }
    const required=requiredMinimumOf(s);
    const open=Math.max(0,required-present);
    const filled=Math.max(0,required-open);
    kept.push({...cov,start:s.start,end:s.end,scheduled,available_eligible:present,required,places_needed:required,places_filled:filled,places_open:open,
      status:required===0?'not_staffed':open>0?'gap':'covered'});
  }
  for(const [sid,s] of changedById){
    if(seenShifts.has(sid))continue;
    if(held.partial&&!priorShiftById.has(sid)&&!overlaps(s))continue;
    if(!s.cancelled&&!s.closed&&!Array.isArray(s.type_snapshot?.definition?.requirements))continue;
    const scheduled=(s.participants||[]).length;
    if(s.cancelled||s.closed){
      kept.push({shift_id:s.id,start:s.start,end:s.end,scheduled,available_eligible:0,required:0,places_needed:0,places_filled:0,places_open:0,status:s.closed?'closed':'cancelled'} as unknown as Row);
      continue;
    }
    const present=provisionalPresentCount(s);
    const required=requiredMinimumOf(s);
    const open=Math.max(0,required-present);
    const filled=Math.max(0,required-open);
    kept.push({shift_id:s.id,start:s.start,end:s.end,scheduled,available_eligible:present,required,places_needed:required,places_filled:filled,places_open:open,
      status:required===0?'not_staffed':open>0?'gap':'covered'} as unknown as Row);
  }
  return kept;
}

/** Applies committed shift rows from a draft-edit receipt when `applyEditDelta` cannot patch findings/coverage
 *  authoritatively (e.g. bounded delta omitted on a large rota, or a windowed draft). Always marks validation
 *  non-current and clears `current_fingerprint` so review stays blocked until authoritative validation finishes
 *  and the follow-up server read replaces provisional check data while rejecting any older revision. */
export function applyCommittedShiftRows(held:WorkspaceData|undefined,reply:Row|null|undefined,overlaps:(row:Row)=>boolean=()=>true):WorkspaceData|null{
  const w=reply?.workspace as Row|undefined;
  if(!held||!reply||reply.workspace_reread_required===true||!w||held.workspace.base_publication_id||w.base_publication_id||w.status!=='draft'||held.workspace.id!==w.id)return null;
  if(Number(w.revision)!==Number(held.workspace.revision)+1)return null;
  // #3846: a delta from exactly this copy's revision is the edit's own account (exactEditDelta). The rest stays the held,
  // older check: provisional.
  const d=exactEditDelta(held,reply),exact=!!d;
  const rows=exact?d!.shifts!:reply.shifts,removed=exact?d!.removed_shift_ids||[]:reply.removed_shift_ids;
  if(!Array.isArray(rows)||!Array.isArray(removed))return null;
  if(!rows.length&&!removed.length)return null;
  const shifts=orderedSessions(patchSessions(held,rows,removed));
  const old=held.workspace.validation||{};
  const summary=(w.validation||reply?.validation||{}) as Row;
  const {scope:_scope,stale_since:_staleSince,stale_shift_ids:_staleShifts,counted_shift_ids:_counted,quota_report:_oldQuota,...base}=old;
  // #3846: a window lists only the findings and coverage of the sessions it shows (readWindow); a delta's rows about others stay out.
  const shown=held.partial&&exact?{ids:new Set(shifts.filter(overlaps).map(s=>String(s.id))),overlaps}:undefined;
  const findings=exact?replaceScoped(old.findings,d!.findings,true,shown):old.findings;
  const coverage=exact
    ?replaceScoped(old.coverage,d!.coverage&&{...d!.coverage,items:scheduleCoverage(d!.coverage.items||[])},false,shown)
    :patchCommittedCoverage(held,old.coverage,rows,removed,reply,overlaps);
  const rawDelta=reply.delta as EditDelta|null|undefined;
  const quotaPatch=exact?d!.quota_report
    :rawDelta&&rawDelta.stale!==true&&Number(rawDelta.base_revision)===Number(held.workspace.revision)&&Number(rawDelta.revision)===Number(w.revision)
      ?rawDelta.quota_report:undefined;
  const quotaReport=quotaPatch?patchQuotaReport(old.quota_report,quotaPatch):old.quota_report;
  const validation={...base,...withoutDetail(summary,SCHEDULE_DETAIL_FIELDS.check),findings:findings||[],coverage:coverage||[],...(quotaReport!==undefined?{quota_report:quotaReport}:{})};
  return {
    ...held,
    workspace:{...held.workspace,...w,validation,validation_current:false},
    health:reply?.health??held.health,
    shifts,
    current_fingerprint:'',
  };
}

/** A decision advances only the copies at its base revision. Missing detail or a missed edit needs a fresh read. */
export function applyDecision(held:WorkspaceData|undefined,row:Row|undefined,window:WorkspaceData|undefined,reply:Row,known=0){
  const w=reply.workspace, detail=reply.approval_detail, progress=reply.review_progress;
  const revision=w.revision, base=reply.approval_base_revision;
  const latest=Math.max(known,held?.workspace.revision??0,row?.revision??0,window?.workspace.revision??0);
  if(latest>revision)return {
    draft:held?.workspace.revision===latest?held:undefined,
    row:row?.revision===latest?row:undefined,
    window:window?.workspace.revision===latest?window:undefined,
  };
  if(reply.publication_id||!['submitted','approved'].includes(w.status))return null;
  const follows=(prior:Row)=>prior.id===w.id&&prior.revision===base&&revision===base+1&&prior.content_revision===w.content_revision;
  const fields=detail?.workspace;
  let draft=held;
  if(held&&held.workspace.revision<revision){
    draft=undefined;
    if(!held.partial&&follows(held.workspace)&&fields&&progress&&held.current_fingerprint===detail.current_fingerprint){
      const {validation,validation_current,review_items,approvals,current_fingerprint,current_input_revision,
        current_availability_revision}=detail;
      draft={...held,workspace:{...held.workspace,...fields,review_snapshot:detail.review_snapshot,validation,validation_current},review_progress:progress,
        approvals,review_items,current_fingerprint,current_input_revision,current_availability_revision,
        ...(detail.planning_context?{planning_context:detail.planning_context,linked_summary:detail.linked_summary}:{})};
    }
  }
  const nextRow=!row||row.revision>=revision?row:follows(row)&&fields
    ?{...row,...fields,health:detail.health}:undefined;
  return {draft,row:nextRow,window:window&&window.workspace.revision>=revision?window:undefined};
}
