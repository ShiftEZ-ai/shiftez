/** The one client mapping of the published-rota change contract (maintenance, build/contracts/maintenance: replace / swap / mark
 *  absent / move / add / cancel on a published rota, its one hidden change list (D12), urgent routing (D5) and staff
 *  "Can't make it" (D13)). Every screen imports from here, so when the contract changes only this file moves. */
import {ApiError,command,get,pageReadSignal,request} from './api.js';
import {notify,toLocal} from './dom.js';
import type {Context} from './forms.js';
import {fillOptions} from './candidates.js';
import type {ChangeDiff,Row} from './types.js';
import type {PublicationReviewChange,StagedPublicationChange,WorkedDutyEvidence} from './generated.js';
import {replacementWords} from './replacement_words.js';
import {ABSENCE_CATEGORIES,ABSENCE_CATEGORY_LABELS,ABSENCE_OPEN_POINT_KINDS,type AbsenceReportInput,type DutyHandover,type PublicationChangeReach,type ApprovalWarning} from './generated.js';

export type AbsenceOpenPointKind=typeof ABSENCE_OPEN_POINT_KINDS[number];
/** One mandatory open point that a standalone absence leaves open, ordered supervision -> team_lead -> skill -> place (#4952). */
export interface AbsenceOpenPoint{id:string;point_kind:AbsenceOpenPointKind;label:string;code:string;sentence:string;
  shift_id?:string|null;shift_ids?:string[];person_id?:string|null;person_name?:string|null;
  start?:string|null;end?:string|null;rule_id?:string|null;rule_name?:string|null;
  duty_label?:string|null;evidence_hash:string;finding_key:string;}

export type ChangeKind=StagedPublicationChange['kind'];
export type ChangeStatus=StagedPublicationChange['status'];
export type Urgency='urgent'|'routine';
/** One change of a publication's list. The changed sessions (and the changed people's other duties) are what is checked,
 *  never the whole published rota (D11). */
export interface PublishedChange extends StagedPublicationChange{
  target_shift_id?:string|null;target_assignment_id?:string|null;reason?:string;handover?:DutyHandover|null;created_at:string;
  /** The sessions it changed, with who was on them before and after (still readable after an urgent subset publishes). */
  sessions?:{id:string;start:string;end:string;location_id:string;service_ids:string[];before_person_ids:string[];after_person_ids:string[];cancelled:boolean}[];
  /** The new person's role on the duty, decided by the server from their rank and skills; null when nobody comes to it. */
  role?:'staff'|'trainee'|'supervisor'|null;
  /** Who supervises that person, when they are a trainee there. */
  supervisor_person_id?:string|null;
  /** The person who left worked overtime there, and the new one does not. */
  overtime_left?:boolean;
  /** Swap and Move: who comes to each session, with their own role there and who supervises them. */
  joined?:{person_id:string;role:'staff'|'trainee'|'supervisor';supervisor_person_id?:string|null;
    /** Several may since the rota changed: the planner has not chosen one yet. */
    supervisor_open?:boolean}[];
  /** The change's own Must fix: mandatory findings of the scoped check on its sessions or people (the finding shape). */
  must_fix?:Row[];
  /** Open points left by an absence-only change, ordered supervision -> team_lead -> skill -> place (#4952). */
  absence_open_points?:AbsenceOpenPoint[];
  /** How a submitted change was sent and when (maintenance); null once withdrawn, absent on older rows. */
  urgency?:Urgency|null;submitted_at?:string|null;
  /** SW-06 (maintenance): a sent change an approver returned — who, when and why. Still `submitted` until the coordinator takes
   *  the set back (withdraw), which makes it editable and undoable again. */
  returned?:{by_name?:string|null;at:string;reason:string}|null;
  /** Another change of this rota was published first: this one goes on, on the session as it is now (`session_changed`), had
   *  been sent and must be sent again (`send_again`), or ended (`ended`: why, and its sessions as they are now). */
  send_again?:boolean;
  ended?:{code:string;message:string;at:string;dismissed?:boolean;sessions:{id:string;start:string;end:string;person_ids:string[]}[]};
  reach?:PublicationChangeReach}
export const isWorkedDuty=(c:PublicationReviewChange)=>c.correction_kind==='worked_duty';

/** Count every correction in the submitted revision, even those past Show all. Only a tick on
 *  a rendered duty can confirm it. A rejection returns the rota without confirming history. */
export function workedDutyReview(diff?:ChangeDiff|null){
  const ids=(diff?.sessions||[]).flatMap(s=>(s.changes||[]).filter(isWorkedDuty).map(c=>c.id));
  const expected=new Set(ids.filter((id):id is string=>!!id)),confirmed=new Set<string>();
  const pending=()=>expected.size!==ids.length?replacementWords().unavailable:
    confirmed.size===ids.length?'':replacementWords().pending(confirmed.size,ids.length);
  return {pending,confirm(id:string,checked:boolean){if(checked&&expected.has(id))confirmed.add(id);else confirmed.delete(id);},
    payload(rejected:number):WorkedDutyEvidence{
      if(rejected||!ids.length)return {};
      const missing=pending();if(missing)throw new Error(missing);
      return {worked_duty_ids:[...expected]};
    }};
}

/** Whether an urgent approval route is configured (D5): Urgent is offered only when `active`. */
export interface UrgentRoute{active:boolean;approver_count:number}
/** The publication's hidden change list: its draft workspace (null before the first change) and its changes. */
export interface ChangeSet{workspace:Row|null;changes:PublishedChange[];urgent_route:UrgentRoute;
  /** Every problem that stops the list from being sent, at its published session: also one of somebody no change touches. */
  stopping?:Row[];
  /** Open points left by an absence-only change, ordered supervision -> team_lead -> skill -> place (#4952). */
  absence_open_points?:AbsenceOpenPoint[];
  /** Whether an absence alone can be sent before somebody covers it (department Setting 2, #4952). */
  absence_can_publish_uncovered?:boolean}
export interface ChangeCommand{kind:ChangeKind;shift_id:string;assignment_id?:string;person_id?:string;target_shift_id?:string;
  target_assignment_id?:string;supervisor_person_id?:string|null;supervisors?:Record<string,string>;absence_reason?:string;reason:string;handover?:DutyHandover}
/** A change's reply: the hidden workspace (its revision binds the next change), the scoped check (summary) and the
 *  findings it added. */
export interface ChangeReply{workspace:Row;change:PublishedChange;changes:PublishedChange[];validation?:Row;issues?:{added:Row[]};urgent_route:UrgentRoute;stopping?:Row[];absence_open_points?:AbsenceOpenPoint[];absence_can_publish_uncovered?:boolean}

/** What a refused swap or move asks (SUPERVISOR_CHOICE_REQUIRED): each trainee who comes, and who may supervise them. */
export type SupervisorQuestion={shift_id:string;person_id:string;supervisor_person_ids:string[]};
export const supervisorQuestions=(error:unknown):SupervisorQuestion[]=>error instanceof ApiError&&error.code==='SUPERVISOR_CHOICE_REQUIRED'
  ?(error.details as {choices?:SupervisorQuestion[]}|undefined)?.choices||[]:[];

const at=(publication:string)=>`/api/publications/${encodeURIComponent(publication)}`;
/** Kept out of shared helpers: the hidden workspace's revision is the change list's (expected_revision). */
const revisionOf=(set:{workspace?:Row|null})=>set.workspace?.revision as number|undefined;

export const pendingChanges=(publication:string)=>get<ChangeSet>(at(publication)+'/pending-changes',{fresh:true});
/** One change; the server creates or reuses the publication's hidden draft (D12). The first change needs no revision. */
export const makeChange=(publication:string,change:ChangeCommand,set?:{workspace?:Row|null})=>
  command<ChangeReply>('publication.change',{...change},publication,set?revisionOf(set):undefined);
export const undoChange=(publication:string,id:string,set:{workspace?:Row|null},reason='Undo')=>
  command<{workspace:Row;changes:PublishedChange[];stopping?:Row[]}>('publication.change.undo',{change_id:id,reason},publication,revisionOf(set));
/** Sends changes for approval: omitted ids send every unsent change; a subset must be urgent (D12). */
export const submitChanges=(publication:string,o:{ids?:string[];urgency:Urgency;reason:string},set:{workspace?:Row|null})=>
  command<{workspace:Row;changes:PublishedChange[];approval_warning?:ApprovalWarning}>('publication.changes.submit',{...(o.ids?{change_ids:o.ids}:{}),urgency:o.urgency,reason:o.reason},publication,revisionOf(set));
/** Takes the set under review back into the list (unsent again); one set per publication is in review at a time.
 *  Its reply is the pending list (the hidden workspace again). */
export const withdrawChanges=(publication:string,set:{workspace?:Row|null},reason='Withdrawn by the coordinator')=>
  command<ChangeSet>('publication.changes.withdraw',{reason},publication,revisionOf(set));
/** A session's slot (type, place, start, end, services): how the server pairs an issued session with its copy. */
export const slot=(r:Row)=>[r.assignment_type_id,r.location_id,Date.parse(r.start),Date.parse(r.end),[...(r.service_ids||[])].sort().join(',')].join('|');
/** Who can take over (or join) a published session: `publication.changes.prepare` makes (or reuses) the hidden draft and
 *  returns its sessions; the issued session and person are found in it by slot (as the server pairs them), then the
 *  ordinary fill-options answers for that copy (candidates carry `override_allowed`). The change itself still names the
 *  issued ids. Returns the candidates and the prepared set (its revision binds the change). */
export async function replaceOptions(publication:string,issued:Row,assignment:Row|undefined,set:{workspace?:Row|null}){
  const ready=await command<ChangeSet&{shifts:Row[]}>('publication.changes.prepare',{reason:'Prepare a change to the published rota'},publication,revisionOf(set));
  const copies=ready.shifts.filter(r=>slot(r)===slot(issued));
  if(copies.length!==1)throw new Error('This session changed since it was published. Reload the schedule.');
  const copy=copies[0],same=(a:string,b:string)=>Date.parse(a)===Date.parse(b);
  const who=assignment?(copy.participants as Row[]).find(p=>p.person_id===assignment.person_id&&same(p.start||copy.start,assignment.start||issued.start)&&same(p.end||copy.end,assignment.end||issued.end)):undefined;
  if(assignment&&!who)throw new Error('This person is no longer on the session. Reload the schedule.');
  const result=await fillOptions({workspace_id:ready.workspace!.id,shift_id:copy.id,
    expected_revision:ready.workspace!.revision,...(who?{replace_assignment_id:who.id}:{})}) as Row;
  return {result,set:ready as ChangeSet};
}
/** Staff "Can't make it" on their own published duty (D13): a request the coordinators see. Its `category` is what
 *  deciders may read (department `leave_reason_display`); `reason` stays private. */
export const reportAbsence=(value:Pick<AbsenceReportInput,'publication_id'|'assignment_id'|'reason'|'category'|'note'|'document_reference'>)=>
  command<{record:Row;warnings:Row[];message:string}>('request.create',{kind:'absence_report',...value});
/** Home and notifications may have been open since a different publication was in force. */
export async function openAbsenceReplacement(ctx:Context,requestId:string){
  const signal=pageReadSignal();
  const {replace_action:duty}=await request<{replace_action:{shift_id:string;assignment_id:string;start:string}|null}>(
    '/api/requests/'+encodeURIComponent(requestId)+'/absence-replacement',{signal});
  if(signal.aborted)return;
  if(!duty){
    notify('This report no longer has a current duty to replace.','info');
    await ctx.refresh();
    return;
  }
  const day=toLocal(duty.start,ctx.me.organisation.timezone).slice(0,10);
  const query=new URLSearchParams({edit:'none',shift:duty.shift_id,replace:duty.assignment_id});
  ctx.navigate(`schedule/week/${day}?${query}`);
}
export type AbsenceCategory=typeof ABSENCE_CATEGORIES[number];
/** A category as the contract words it (ABSENCE_CATEGORY_LABELS). */
export const absenceCategoryWord=(c:AbsenceCategory)=>ABSENCE_CATEGORY_LABELS[c];
/** An absence's reason and note as the server disclosed them to this reader, one line: a contract category (any case)
 *  reads as its word, any other text as sent; what the server withheld leaves no separator. */
export const absenceWords=(reason?:string|null,note?:string|null)=>{
  const said=(reason||'').trim(),category=ABSENCE_CATEGORIES.find(c=>c===said.toLowerCase());
  return [category?absenceCategoryWord(category):said,(note||'').trim()].filter(Boolean).join(' · ');};
export const absenceReportSettings=()=>get<{document_required:boolean;revision:number}>('/api/absence-report-settings');
