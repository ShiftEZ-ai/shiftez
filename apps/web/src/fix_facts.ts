// The Fix list as read from the server, and its words: counted on Home and in every footer without the list's own page
// (fix_list.ts).
import {formatDate,departmentDateTime,departmentTimeZone,duration} from './dom.js';
import {get,keptRead,forgetInflight,ApiError} from './api.js';
import {compareCheckedAt} from './edit_delta.js';
import {checkRuntimeMs} from './job_state_api.js';
import {isClosed} from './planner_logic.js';
import {FIX_ACTION_LABELS} from './generated.js';
import type {KeptReadOptions} from './api.js';
import type {Row} from './types.js';
import type {FixListDetail,FixListLean} from './generated.js';
import type {FixCause,FixLevel,FixList,FixSummary,ReviewItem,FixDelta} from './fix_list.js';

/** Fix kinds done in place by Assign (the Fix list's fill box), not by opening another step. */
export const ASSIGN_KINDS=new Set<string>(['assign','assign_supervisor']);
const held=new Map<string,{list?:FixList}>();
export const deferredEvidence=new WeakMap<FixCause,()=>Promise<void>>(),deferredLists=new WeakMap<FixList,()=>Promise<void>>();
const CHANGED='The Fix list changed; refresh it before opening details';
const fixPath=(id:string,group?:string|null)=>`/api/workspaces/${encodeURIComponent(id)}/fix-list?${group?'group_version_id='+encodeURIComponent(group)+'&':''}`;
/** Row facts (LEAD-UIUX, 8 Nov 2026): THE one place the lean view (`view=lean`) becomes the Fix list every surface draws.
 *  A lean row carries what a collapsed row shows and does (sentence, Safety / New, its line, its action and scope, its
 *  sessions and finding keys); what only Show evidence needs is empty here until that cause's detail lands (causeDetail).
 *  A field moved between the lean and detail views changes here only. */
type LeanCause=FixListLean['causes'][number];
// A lean scope's dates are one object, the client's scope (FixScope) has them at its top; a scope without shift_ids
// works on the cause's own sessions (the lean view need not send that list a second time).
const leanAction=(c:LeanCause,a:LeanCause['action'])=>({...a,scope:{...a.scope,...a.scope?.dates,
  shift_ids:a.scope?.shift_ids??c.shift_ids}});
const rowFacts=(l:FixListLean):FixList=>({...l,summary:l.summary as FixSummary,review_items:l.review_items as ReviewItem[]|undefined,
  causes:l.causes.map(c=>({evidence:[],who:[],missing:[],...c,
    // Every finding key, the per-session ones included once (session_findings), however the lean view sends them.
    finding_keys:[...new Set([...c.finding_keys||[],...Object.values(c.session_findings||{})])],
    // Its first rule and binding line (line_id, slot: tests/test_fix_list_row_facts.py), the rest with the detail.
    rule_lines:c.rule_id?[{rule_id:c.rule_id,line:c.line??null,line_id:c.line_id??null,slot:c.slot??null,
      source_kind:c.source_kind??undefined,policy_revision:c.policy_revision??null,comparison:c.comparison??null,
      catalogue_id:c.catalogue_id??null,adjustable:c.adjustable??null,exception_allowed:c.exception_allowed??null}]:[],
    action:leanAction(c,c.action),fixes:(c.fixes||[]).map(f=>leanAction(c,f))}) as unknown as FixCause)});
/** One cause's detail (its evidence, rule lines, who), read once per [rota, revision, fingerprint, cause] through api.ts
 *  keptRead: a second Show evidence, or the row drawn again, reads nothing. */
const DETAILS:KeptReadOptions={byId:['workspace'],cap:64};
const detailRead=(id:string,group:string|null|undefined,l:FixList,cause:string)=>{
  const q=['view=detail','cause_id='+encodeURIComponent(cause),...(l.revision!=null?['revision='+l.revision]:[]),...(l.fingerprint?['fingerprint='+encodeURIComponent(l.fingerprint)]:[])].join('&');
  return keptRead(`${id}|${l.revision??''}|${l.fingerprint??''}|${cause}|${group||''}`,()=>get<FixListDetail>(fixPath(id,group)+q).then(d=>d.cause as unknown as FixCause),DETAILS).p;};
/** The rota moved on since the list was read (the revision or fingerprint guard, or the cause is gone): read the lean
 *  list again, then that cause's detail once under it. */
export const STALE=new Set(['STALE_REVISION','STALE_INPUTS','FIX_LIST_CHANGED','NOT_FOUND']);
async function causeDetail(id:string,group:string|null|undefined,l:FixList,cause:string):Promise<FixCause>{
  try{return await detailRead(id,group,l,cause);}
  catch(error){if(!(error instanceof ApiError&&STALE.has(error.code)))throw error;
    const fresh=await readFixList(id,group);if(!fresh.causes.some(c=>c.id===cause))throw new Error(CHANGED);
    return detailRead(id,group,fresh,cause);}
}
/** Detach any pre-edit read too, even if it completes after the new one. */
export function forgetFixList(id:string,revision:number){
  if(Number(held.get(id)?.list?.revision)>revision)return;
  held.delete(id);
  forgetInflight(fixPath(id)+'view=lean');
}
// A current check can replace another at the same revision, even with identical totals.
const fitsDraft=(l:FixList,w?:Row|null,pageList?:FixList)=>(!w?.id||l.workspace_id===w.id)&&
  (w?.revision==null||l.revision===w.revision)&&
  (pageList?l===pageList:w?.validation_current!==true||!w.validation?.fingerprint||w.validation.fingerprint===l.fingerprint);
/** `group`: the scheduling group's effective version the causes are classified for (P2-BE group_version_id). Opens on
 *  the lean view only; details load per cause (loadDetail). A list a live update forgot while it was read (forgetFixList:
 *  an approval's own update, seconds after the page opened) never fails its asker, who pressed Publish or opened the list:
 *  they get the newer list already held, else it is read again. A rota that keeps changing stops after `again` reads. */
export const readFixList=(id:string,group?:string|null,w?:Row|null,again=3):Promise<FixList>=>{
  const path=fixPath(id,group),slot:{list?:FixList}=held.get(id)||{};
  if(!group)held.set(id,slot);
  return get<FixListLean>(path+'view=lean').then(lean=>{
    if(!group&&slot!==held.get(id)){const now=held.get(id)?.list;if(now)return now;if(again>0)return readFixList(id,group,w,again-1);throw new Error(CHANGED);}
    const l=rowFacts(lean);
    // A fresh read can legitimately supersede an earlier check of this revision.
    if(l.workspace_id!==id||w?.revision!=null&&l.revision!==w.revision)throw new Error(CHANGED);
    const apply=(cause:FixCause,full:FixCause)=>{Object.assign(cause,full);deferredEvidence.delete(cause);};
    for(const cause of l.causes){let pending:Promise<void>|undefined;
      deferredEvidence.set(cause,()=>pending||=causeDetail(id,group,l,cause.id).then(full=>apply(cause,full)).catch(error=>{pending=undefined;throw error;}));}
    // Search includes evidence text: hydrate once for the collection, never one request per row.
    deferredLists.set(l,async()=>{const full=await get<FixList>(path+'view=full');if(full.revision!==l.revision)throw new Error(CHANGED);
      const byId=new Map(full.causes.map(c=>[c.id,c]));
      for(const cause of l.causes){const f=byId.get(cause.id);if(!f)throw new Error(CHANGED);apply(cause,f);}deferredLists.delete(l);});
    if(!group)slot.list=l;return l;});
};
/** The Fix list this page last read for the rota, while it is still the check `s` describes (F-10: the footer popover
 *  opens on it at once instead of reading it again). */
export const heldFixList=(id:string,s:FixSummary,w?:Row|null,pageList?:FixList):FixList|null=>{const l=held.get(id)?.list;
  return l&&fitsDraft(l,w,pageList)&&compareCheckedAt(l.summary.checked_at,s.checked_at)===0&&l.summary.must===s.must&&l.summary.could===s.could?l:null;};
/** The rota's Fix list this page last read (whole rota), or null. */
export const lastFixList=(id:string)=>held.get(id)?.list||null;
/** The Fix list wherever the server attached it (a rota summary, a Home item, a lifecycle reply), or null. */
export const fixListOf=(x:unknown):Partial<FixList>|null=>(x as Row|null|undefined)?.workspace_reread_required===true
  ?null:(x as {fix_list?:Partial<FixList>}|null|undefined)?.fix_list||null;
export const fixSummaryOf=(x:unknown):FixSummary|null=>fixListOf(x)?.summary||null;
export const actionLabel=(c:FixCause)=>c.action?(c.action.kind==='choose_cover'&&c.action.scope?.classification==='duties_during_approved_leave'?'Find cover / replace':FIX_ACTION_LABELS[c.action.kind]||'Open'):'';
/** The recorded end of a background check, independent of when the page learned about it. */
export function checkTiming(status?:string|null,started?:string|null,completed?:string|null,lead=status==='failed'?'Failed':'Finished'):string{
  if((status!=='failed'&&status!=='succeeded')||!completed||!Number.isFinite(Date.parse(completed)))return '';
  const ms=checkRuntimeMs(started,completed);
  return `${lead} ${departmentDateTime(completed)}`+(ms===null?'':` · ran for ${duration(ms/1000)}`);
}
/** "Checked 2 min ago", from the server's checked_at (never the client's clock for anything but the distance). */
export function checkedAgo(iso:string|null|undefined,word='Checked'){
  if(!iso)return '';const m=Math.round((Date.now()-Date.parse(iso))/6e4);
  return `${word} ${m<1?'just now':m<60?`${m} min ago`:m<1440?`${Math.round(m/60)} h ago`:formatDate(iso,departmentTimeZone())}`;
}
export const mustWords=(n:number)=>`${n} must fix`;
export const couldWords=(n:number)=>`${n} could improve`;
/** A mandatory session breach whose default action only opens the rule (e.g. a safety rule such as minimum rest):
 *  returns an unlocked, open session and the affected person's assignment so the coordinator can replace them directly. */
export function replaceableSession(c:FixCause,shifts:readonly Row[],preferredShift?:string):{shift:Row;assignment:Row}|null{
  if(c.level!=='must'||c.action?.kind!=='open_line')return null;
  const pids=new Set([...(c.person_ids||[]),...(c.action?.scope?.person_ids||[]),...(c.evidence||[]).map(e=>e.person_id||'')].filter(Boolean));
  if(!pids.size)return null;
  const sids=new Set([...(c.shift_ids||[]),...(c.action?.scope?.shift_ids||[]),...(c.evidence||[]).flatMap(e=>[e.shift_id||'',...(e.shift_ids||[])])].filter(Boolean));
  if(!sids.size)return null;
  const matching=shifts.filter(s=>sids.has(String(s.id))&&!s.locked&&!isClosed(s)).sort((a,b)=>String(a.start).localeCompare(String(b.start)));
  if(!matching.length)return null;
  const ordered=[
    ...(preferredShift?matching.filter(s=>String(s.id)===preferredShift):[]),
    ...matching.filter(s=>String(s.id)!==preferredShift&&!!c.session_findings?.[String(s.id)]),
    ...matching.filter(s=>String(s.id)!==preferredShift&&!c.session_findings?.[String(s.id)]),
  ];
  for(const shift of ordered){
    const assignment=((shift.participants||[]) as Row[]).find(p=>pids.has(String(p.person_id))&&p.id);
    if(assignment)return {shift,assignment};
  }
  return null;
}
/** One page of Fix-list rows: the rows a screen draws at once, with Show 50 more / Show all N for longer lists. */
export const FIX_LIST_PAGE_SIZE=50;
export const byLevel=(l:FixList,level:FixLevel)=>l.causes.filter(c=>c.level===level);
/** Whether a list's causes are the ones `s` counts: a check view never lists causes of another check (issue 2429). */
export const agrees=(l:FixList,s:Pick<FixSummary,'must'|'could'|'checked_at'>,w?:Row|null)=>
  fitsDraft(l,w)&&compareCheckedAt(l.summary.checked_at,s.checked_at)===0&&byLevel(l,'must').length===s.must&&byLevel(l,'could').length===s.could;
export function applyFixDelta(l:FixList,d:FixDelta):FixList{
  // No baseline (LEAD-SCHEDULING, 7 Nov 2026: rota_summary's before_fix is None): cleared/new/changed are empty on
  // purpose and `causes` is every cause after the edit, so it is the list itself: its rows then agree with its
  // summary, causes it cleared go (their sessions become ✓) and new ones show. An edit that changed nothing has no causes.
  if(!d.cleared.length&&!d.new.length&&!d.changed.length&&d.causes.length){
    // The server lists them by id: the ones already shown keep their place, new ones follow (the next read orders all).
    const at=new Map(l.causes.map((c,i)=>[c.id,i])),place=(c:FixCause)=>at.get(c.id)??Infinity;
    return {...l,causes:[...d.causes].sort((a,b)=>place(a)-place(b)),summary:d.summary||l.summary};}
  const gone=new Set(d.cleared),upsert=new Map(d.causes.map(c=>[c.id,c]));
  const causes=l.causes.filter(c=>!gone.has(c.id)).map(c=>upsert.get(c.id)||c);
  for(const id of d.new){const c=upsert.get(id);if(!c||causes.some(x=>x.id===id))continue;
    const last=causes.map(x=>x.level).lastIndexOf(c.level);causes.splice(last<0?(c.level==='must'?0:causes.length):last+1,0,c);}
  return {...l,causes,summary:d.summary||l.summary};
}
/** The delta an edit's reply carries, or null. `complete`: it holds the changed causes themselves (FixListDelta), so it
 *  can stand for a read; a reply with only ids (cleared / new) can still be said, not applied. */
export const fixDeltaOf=(reply:unknown):(FixDelta&{complete:boolean})|null=>{
  if((reply as Row|null|undefined)?.workspace_reread_required===true)return null;
  const d=(reply as {fix_list_delta?:Partial<FixDelta>|null}|null|undefined)?.fix_list_delta;
  return d?{cleared:d.cleared||[],new:d.new||[],changed:d.changed||[],causes:d.causes||[],summary:d.summary||null,complete:Array.isArray(d.causes)&&Array.isArray(d.changed)}:null;};
/** R3: what a draft edit cleared and broke, in the edit's own message ("1 cleared · 1 new: he is now over Duties per
 *  period"), from the reply's fix_list_delta (its causes name the new ones). Nothing said without it. */
export function deltaWords(reply:unknown):string{
  const d=fixDeltaOf(reply);if(!d||!(d.cleared.length||d.new.length))return '';
  const first=d.causes.find(c=>c.id===d.new[0]);
  return [d.cleared.length?`${d.cleared.length} cleared`:'',d.new.length?`${d.new.length} new${first?`: ${first.sentence.replace(/[.\s]+$/,'')}`:''}`:''].filter(Boolean).join(' · ')+'.';  // ME-20: one period
}
