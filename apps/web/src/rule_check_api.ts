/** The one client mapping of the governance/rules contract (maintenance, build/contracts/maintenance; README B3–B5 until a field
 *  is published): a line's relation to the broader line with the same where, its effect on the drafts its dates overlap,
 *  reach over the line's own dates, the relax seed, the approver's review and one-step activation. Screens import from
 *  here, so a contract change moves only this file. */
import {get,request,command,serverChecking,rotaMeta,rotaWhole} from './api.js';
import {compareCheckedAt} from './edit_delta.js';
import {couldntLoad} from './dom.js';
import type {AdjustmentRowEffect,RuleLeavers,RuleLine,RuleLineEffectInput,PromoteAdjustmentInput,PromoteAdjustmentSeed,RotaSummary} from './generated.js';
import type {Row} from './types.js';

/** How a line stands against the broader line with the same where: it takes over (`overrides`), or both apply and why. */
export type Relation={line_id:string;line_no:number;overrides:boolean;both_apply?:boolean;reason:null|'strength_differs'|'settings_differ'|'where_differs'|'safety';
  fix:null|'match_strength'|'match_settings';default_severity?:Record<string,string>;
  /** The stricter value that applies to this line when both lines remain active. */
  effective_numbers?:Record<string,number|null>;
  /** When this line overrides a broader line for all its people only until an end date, the day that broader line holds again. */
  holds_again_from?:string|null;
  /** maintenance: with `fix: match_settings`, the broader line's effective settings this line may take (copied as they are). */default_settings?:Record<string,unknown>};
/** One draft whose dates overlap the line: what problems the change adds or clears. `status` and `started_at` come from the
 *  check job (elapsed time only, never an estimate). */
export type Effect={workspace_id:string;name:string;status?:string;clears?:number;adds?:number;effect?:'clears'|'adds'|'no_change';
  job_id?:string|null;started_at?:string|null;created_at?:string|null;revision?:number;
  /** The number of problems in the approval comparison, which also checks staffing and candidate availability. */
  new_or_worse_count?:number;summary?:string|null;requires_acknowledgement?:boolean;
  /** Why activation is refused after a finished check (rule_effects review), or null. */
  activation_blocker?:'RULE_INTRODUCES_CONFLICT'|'RULE_CHECK_FAILED'|'RULE_CHECK_UNRESOLVED'|null;
  /** Server verdict on whether a rota adjustment clears the row it was opened from (#4935). */
  row_effect?:AdjustmentRowEffect|null};
/** The rule check (POST /api/rules/catalogue/{id}/check): `relations` by edited line id. */
export type Checked={relations?:Record<string,Relation>};
export const relationOf=(c:Checked|null|undefined,lineId:string):Relation|null=>c?.relations?.[lineId]??null;
/** An unsaved line's effect on the drafts its dates overlap (maintenance POST /api/rules/catalogue/{id}/effect): that one line
 *  over the active rule, nothing saved; one Effect row per draft. */
type EffectRow=Omit<Effect,'effect'>&{effect:{status:string;clears:number;adds:number;effect:Effect['effect']}};
export const lineEffect=(catalogueId:string,body:RuleLineEffectInput,signal?:AbortSignal)=>request<{effects:Record<string,EffectRow[]>}>(
  `/api/rules/catalogue/${encodeURIComponent(catalogueId)}/effect`,{method:'POST',question:true,signal,body:JSON.stringify(body)})
  .then(r=>(r.effects[body.line.id]||[]).map(x=>({...x,...x.effect}) as Effect));

const RUNNING=['queued','running','checking'];
export const effectRunning=(x:Effect)=>RUNNING.includes(x.status||'');
/** The one wording of a check that has not started (a job in the queue, or one a panel has just asked for): it waits.
 *  Only a check that is running reads as checking. Empty for every other status. */
export const waitingWord=(status?:string|null)=>status==='queued'?'Waiting to check':'';
/** The job workers as the rota's summary reports them (GET /summary): alive or not, and the heartbeat window (the
 *  server's setting) within which a live worker picks a queued check up. */
export type CheckWorker=Pick<RotaSummary,'worker_liveness'|'worker_heartbeat_max_age_seconds'>;
/** How long a queued check may wait before it reads as not started: the heartbeat window while a worker runs; none when
 *  no worker answers (nothing can start it); no bound while the workers are not known (it waits). */
export const checkBoundMs=(worker?:CheckWorker|null)=>!worker?Infinity:worker.worker_liveness==='running'?worker.worker_heartbeat_max_age_seconds*1000:0;
/** A check nobody is running: its job failed (or was refused), or it has waited in the queue past the bound. */
export const checkUnfinished=(status?:string|null,waitedMs=0,worker?:CheckWorker|null)=>status==='failed'||status==='queued'&&waitedMs>=checkBoundMs(worker);
/** Does a check line (the first check's, or a re-check's beside the kept counts: the same line) offer Cancel? Only while
 *  the check is a job the server can stop (queued or running); never the synchronous check, which has no job (UX-FIX-A). */
export const checkCancellable=(job?:{status:string}|null)=>job?.status==='queued'||job?.status==='running';
/** What a check nobody is running offers, beside its words. */
export const CHECK_AGAIN='Check again';
/** Why a draft's Submit waits (one reason from the save's start to the current revision's complete check),
 *  and why they still wait once that check stopped. */
export const CHECK_WAIT='Waits for the rota check',CHECK_INCOMPLETE='Needs a complete check';
/** #3846: a save checked in full on the server whose results this page is still reading (its sessions are drawn
 *  provisionally from the save): no check is owed or offered, the gates stay held, and a failed read offers Retry.
 *  The failed words are dom.ts couldntLoad (DL-045) as a compact label: no full stop, since menu, footer and Fix gate
 *  put " · Retry" or nothing after them. */
export const CHECK_RESULTS_LOADING='Check finished · awaiting results',CHECK_RESULTS_FAILED=couldntLoad('the check results').slice(0,-1),
  CHECK_RESULTS_WAIT='Waits for the check results';
/** #3816: a check ended while its redraw waits for an open form. The rota's rules, people or availability moved on from
 *  what is drawn: Submit waits until that is loaded. Or the check was cancelled elsewhere. */
export const CHECK_NEWER='Newer rota information to load',CHECK_NEWER_WAIT='Waits for newer rota information',CHECK_CANCELLED='Check cancelled';
/** Keeps one continuous start timestamp across saving and checking so elapsed time never steps backwards when the
 *  server's `stale_since` arrives after the save's duration. */
export function checkClockStart(
  localSaveStart:number|null|undefined,
  serverStaleSince:string|number|null|undefined,
  fallback=0,
):number{
  const local=typeof localSaveStart==='number'&&Number.isFinite(localSaveStart)&&localSaveStart>0?localSaveStart:0;
  const parsed=typeof serverStaleSince==='number'?serverStaleSince:serverStaleSince?Date.parse(serverStaleSince):NaN;
  const server=Number.isFinite(parsed)&&parsed>0?parsed:0;
  if(local&&server)return Math.min(local,server);
  return local||server||fallback;
}
/** Tracks a rota's active save-to-check start timestamp so state 1 (saving) hands off smoothly into state 2 (checking)
 *  and resets once checks settle or a new unrelated save cycle begins. */
export function createSaveCheckClock(){
  let active:{rota:string;started:number}|null=null;
  return {
    start(rota:string,now=Date.now()):number{
      if(!rota)return now;
      if(active?.rota===rota){active.started=Math.min(active.started,now);return active.started;}
      active={rota,started:now};return now;
    },
    since(rota:string,serverStaleSince?:string|number|null,fallback=0):number{
      const local=active?.rota===rota?active.started:0;
      const picked=checkClockStart(local,serverStaleSince,fallback);
      if(local&&picked&&picked<local)active={rota,started:picked};
      return picked;
    },
    clear(rota?:string){if(!rota||active?.rota===rota)active=null;},
  };
}
/** DL-018 + Master 10 Nov 2026, the one automatic fallback: should the page take a check over (stop its queued job,
 *  then run the check itself)? Only a job still queued at the bound (at once when no worker answers), and once: never
 *  a check that is running (it is being served), never one that ended, never again for a job or rota version already
 *  taken over (`attempted`). */
export const checkTakeover=(status:string|undefined,waitedMs:number,attempted:boolean,worker?:CheckWorker|null)=>!attempted&&status==='queued'&&checkUnfinished(status,waitedMs,worker);
/** The reason of the job.cancel a take-over sends, kept in the audit log: fixed and recognisable, so Operations can
 *  count how often no worker started a check in time (the fallback must not hide that). */
export const CHECK_TAKEN_OVER='Check not started in time: run by the page';
/** The take-over's stop: the job is set aside only if it is still queued (job.cancel only_if_queued, audited with
 *  CHECK_TAKEN_OVER). `cancelled: false`: a worker started it meanwhile; the page follows that job and runs no check. */
export const takeOverJob=(id:string)=>command<{cancelled:boolean;job:Row}>('job.cancel',{reason:CHECK_TAKEN_OVER,only_if_queued:true},id);
/** A check refused for the person's own access (the command's 403, or a job the worker failed for it): the reason is
 *  said and no "Check again" is offered, since the person cannot run one (DL-018). */
export const checkRefused=(code?:string,status?:number)=>status===403||code==='FORBIDDEN'||code==='ACCESS_REVOKED';
/** The ONE map of a stopped check job's error code to its reason when that reason adds a fact the "Check again"
 *  beside it does not (DL-018 Rule 1: "run it again" is that button, so it is not repeated). Planner and Rules
 *  review both read `checkStoppedWords` here (a new code is added once). */
const CHECK_STOPPED_REASONS=new Map<string,string>([['ACCESS_REVOKED','your role cannot run it']]);
export const checkMissedStart=(code?:string)=>code==='CHECK_NOT_STARTED';
/** The words for a check JOB that stopped (DL-018, D-064, one state one verb across Planner and Rules review):
 *  "The check stopped · <reason>" when the reason adds a fact the Check again beside it does not (every access
 *  refusal reads as ACCESS_REVOKED), else "The check stopped." alone. The synchronous check's refusal keeps the
 *  server's own words. */
export const checkStoppedWords=(code?:string,status?:number)=>{
  if(checkMissedStart(code))return CHECK_NOT_STARTED;
  const why=CHECK_STOPPED_REASONS.get(checkRefused(code,status)?'ACCESS_REVOKED':code||'');
  return why?`The check stopped · ${why}`:'The check stopped.';};
/** The id of the line above the grid that says why a check stopped: a pill disabled for it points here (DL-007). */
export const CHECK_STOPPED_WHY='check-stopped-why';
/** DL-024: did a check JOB that ended stop the rota's check? Failed: yes. Cancelled by anyone but this person (their
 *  Cancel, or the take-over from any page on the rota, CHECK_TAKEN_OVER, a reason the page may not be told): only when
 *  the rota's check, read after it ended, is not `current`; a current one means nothing stopped (its result shows, no
 *  banner, no pill). */
export const checkEndedStopped=(status?:string,current=false)=>status==='failed'||status==='cancelled'&&!current;
/** DL-024: is the rota's check current, read after its job was set aside? A failed read is "not current": the page cannot
 *  show the rota as checked, so it says the check stopped and offers Check again (Design Lead, 10 Nov 2026). */
export const rotaCheckCurrent=(id:string)=>rotaWhole(id)
  .then(d=>d.workspace?.validation_current===true,()=>false);
/** A rota's check in words, from its JOB's own status (Master, 10 Nov 2026; never from a reply's scope). DL-018, one
 *  state one verb: queued → "Waiting to check" (the same queued rule), past the bound → it hasn't started (the person's
 *  view, not the system's "picked up"); running → "Checking the rota"; failed (refused included) → "Check stopped", as
 *  the line above the grid says ("The check stopped after m:ss"). A cancelled job has no words of its own: whether it
 *  stopped is decided by the caller (app.ts: the person's own Cancel reads "Not checked"; any other, checkEndedStopped),
 *  which words a stopped one as `checkingWords('failed')`, so the words stay here alone. Empty when no job state is known: nothing claims a check.
 *  `waitedMs`: time in the queue. */
export const checkingWords=(status?:string|null,waitedMs=0,worker?:CheckWorker|null)=>status==='failed'?'Check stopped'
  :status==='queued'?(checkUnfinished(status,waitedMs,worker)?CHECK_NOT_STARTED:waitingWord(status)):status==='running'?'Checking the rota':'';
// One worker can finish and the next check land within the same millisecond.
const laterCheck=(checked?:string|null,attempt?:string|null)=>!!checked&&!!attempt&&
  Number.isFinite(Date.parse(checked))&&Number.isFinite(Date.parse(attempt))&&compareCheckedAt(checked,attempt)>0;
/** A missed start is terminal even when this reader has no worker probe or timer. */
export const summaryCheckWords=(s?:{checking?:boolean;check_status?:string|null;check_queued_at?:string|null;checked_at?:string|null}|null)=>
  s?.check_status==='not_started'&&!laterCheck(s.checked_at,s.check_queued_at)?CHECK_NOT_STARTED:
  serverChecking(null,s)?checkingWords(s!.check_status,s!.check_queued_at?Date.now()-Date.parse(s!.check_queued_at):0):'';
/** Whether a FixSummary describes a check actively in flight (not idle, stale, stopped, or terminal). */
export const activeSummaryCheck=(s?:{checking?:boolean;check_stop?:unknown;stale?:boolean;check_status?:string|null}|null)=>
  !!s?.checking&&!s.check_stop&&!s.stale&&(!s.check_status||s.check_status==='queued'||s.check_status==='running');
/** Its check runs, stopped or is out of date: nothing it counted says that all is well. */
export const summaryWaits=(s:GateSummary&{check_stop?:unknown})=>!!s.check_stop||summaryGateCheck(s).kind!=='idle';
/** Whether a rota's last check answers for it as it is now: the ONE question the footer, the Fix list and Year ask of the
 *  rota as read (whole, a window or compact). An amendment's check is current when its own changes were checked. */
export const checkHolds=(d?:{workspace?:Row|null;health?:{fresh?:unknown}|null}|null)=>
  !!d?.workspace&&(d.workspace.validation_current===true||!!d.workspace.base_publication_id&&d.health?.fresh===true);
/** A check that never started, said once: checkingWords past the bound, and a take-over that failed too. */
export const CHECK_NOT_STARTED="Check hasn't started";
/** What the Fix list gate says of a rota's check: the ONE model shared by `fixGate`, the Fix list page and the
 *  Schedule's docked Fix panel. Only `waiting` and `running` show a spinner; `unstarted`, `stopped` and `stale` show a
 *  warning state without a spinner (and Check again for draft coordinators unless refused). */
/** #3846: `results` (a spinner) and `results-failed` (a warning with Retry, `retryResults`): the save on screen was checked
 *  in full on the server and its results are being read (resultsLoading in app.ts, the footer's `refreshing`): never
 *  Check again, which would only repeat that check. */
export type FixGateCheckKind='idle'|'waiting'|'running'|'unstarted'|'stopped'|'stale'|'results'|'results-failed';
/** `owner`: the check (its key) whose status the spinner says, so a status change rewrites only its own words. */
export interface FixGateCheck{kind:FixGateCheckKind;words:string;refused?:boolean;describedBy?:string;running?:boolean;owner?:string;checkAgain?:(button?:HTMLButtonElement)=>unknown;retryResults?:()=>unknown}
/** A gate kind shown with a spinner (the list under it is busy). */
export const gateBusy=(kind?:FixGateCheckKind|null)=>kind==='waiting'||kind==='running'||kind==='results';
/** A gate kind that says the last check's answer is not the rota's (stopped, never started, out of date, not read). */
export const gateWarns=(kind?:FixGateCheckKind|null)=>!!kind&&kind!=='idle'&&!gateBusy(kind);
/** The footer and gate controls that say a save's check results are being read; Retry hands the focus to the next one. */
export const CHECK_RESULTS_FOCUS='check-results';
export interface FixGateCheckLive{manual?:boolean;autoChecking?:boolean;stalled?:boolean;unstarted?:boolean;stopped?:boolean;refused?:boolean;
  describedBy?:string;cancelled?:boolean;words?:string;status?:string|null;provisionalStatus?:string|null;partial?:boolean;jobsRead?:boolean}
export interface FixGateCheckOptions{current?:boolean;checked?:boolean;worker?:CheckWorker|null;live?:FixGateCheckLive;now?:number}
type GateSummary={checking?:boolean;check_status?:string|null;check_queued_at?:string|null;checking_words?:string;checked_at?:string|null;stale?:boolean};
export function summaryGateCheck(
  s?:GateSummary|null,
  opts?:FixGateCheckOptions,
):FixGateCheck{
  const now=opts?.now??Date.now(),live=opts?.live;
  const status=s?.check_status||undefined,waited=s?.check_queued_at?Math.max(0,now-Date.parse(s.check_queued_at)):0;
  if(live?.manual)return {kind:'running',words:checkingWords('running'),running:true};
  if(live?.unstarted||live?.stalled)return {kind:'unstarted',words:CHECK_NOT_STARTED};
  if(live?.autoChecking){
    const w=live.words||checkingWords(live.status)||checkingWords('running');
    return {kind:live.status==='queued'||w===waitingWord('queued')?'waiting':'running',words:w};
  }
  if(live?.stopped)return {kind:'stopped',words:checkingWords('failed'),refused:!!live.refused,describedBy:live.refused?live.describedBy:undefined};
  if(live?.cancelled)return {kind:'stale',words:'Not checked'};
  if(live?.provisionalStatus==='queued')return {kind:'waiting',words:waitingWord('queued')};
  if(live?.provisionalStatus==='running')return {kind:'running',words:checkingWords('running')};
  const superseded=!s?.checking&&opts?.current!==false&&(s?.check_queued_at?laterCheck(s.checked_at,s.check_queued_at):opts?.current===true);
  if(status==='not_started'&&!superseded)return {kind:'unstarted',words:CHECK_NOT_STARTED};
  if(live?.partial){
    if(status==='running'&&s?.checking!==false)return {kind:'running',words:s?.checking_words||checkingWords('running')};
    if(status==='queued'&&s?.checking!==false){
      return checkUnfinished('queued',waited,opts?.worker)?{kind:'unstarted',words:CHECK_NOT_STARTED}:{kind:'waiting',words:s?.checking_words||waitingWord('queued')};
    }
    if(checkEndedStopped(status,opts?.current===true))return {kind:'stopped',words:checkingWords('failed')};
    if(!live.jobsRead)return {kind:'waiting',words:waitingWord('queued')};
    return s?.checking?{kind:'unstarted',words:CHECK_NOT_STARTED}:{kind:'stale',words:'Needs a check'};
  }
  if(status==='running'&&s?.checking!==false)return {kind:'running',words:s?.checking_words||checkingWords('running')};
  if(status==='queued'&&s?.checking!==false){
    return checkUnfinished('queued',waited,opts?.worker)?{kind:'unstarted',words:CHECK_NOT_STARTED}:{kind:'waiting',words:s?.checking_words||waitingWord('queued')};
  }
  if(!superseded&&checkEndedStopped(status,opts?.current===true))return {kind:'stopped',words:checkingWords('failed')};
  if(s?.checking){
    const w=s.checking_words||summaryCheckWords(s);
    if(w===waitingWord('queued'))return {kind:'waiting',words:w};
    if(w===checkingWords('running'))return {kind:'running',words:w};
    if(w===checkingWords('failed'))return {kind:'stopped',words:w};
    return {kind:'unstarted',words:CHECK_NOT_STARTED};
  }
  if(s?.checking_words===CHECK_NOT_STARTED)return {kind:'unstarted',words:CHECK_NOT_STARTED};
  if(s?.checking_words===checkingWords('failed'))return {kind:'stopped',words:checkingWords('failed')};
  if(opts?.checked===false||s?.checked_at===null&&opts?.checked!==true)return {kind:'stale',words:'Not checked'};
  if(opts?.current===false||s?.stale)return {kind:'stale',words:'Needs a check'};
  return {kind:'idle',words:''};
}
/** The recorded end a gate in this state shows: the failed check it reports stopped, or the succeeded check its counts
 *  come from (never one a later check replaced). Null when the summary records no end. */
export function summaryCheckEnd(
  s:{check_status?:string|null;check_started_at?:string|null;check_completed_at?:string|null;checked_at?:string|null}|null|undefined,
  kind:FixGateCheckKind,
):{failed:boolean;started:string|null;completed:string}|null{
  const status=s?.check_status,completed=s?.check_completed_at;
  if(!s||!completed)return null;
  const failed=kind==='stopped'&&status==='failed';
  const succeeded=kind==='idle'&&status==='succeeded'&&!laterCheck(s.checked_at,completed);
  return failed||succeeded?{failed,started:s.check_started_at??null,completed}:null;
}
/** The one polite line a settled check says ("Rota checked: 1 cleared. 2 must fix left."); `cleared`: must-fix causes
 *  this check cleared, `must`: those left. */
export const checkSettledWords=(cleared:number,must:number)=>cleared
  ?`Rota checked: ${cleared} cleared. ${must?`${must} must fix left.`:'Nothing must be fixed.'}`
  :`Rota checked: ${must?`${must} must fix.`:'Nothing must be fixed.'}`;
/** A draft's effect in words with its badge tone; null while it is still being checked (the caller shows elapsed time). */
export function effectWords(x:Effect):{text:string;tone:'ok'|'warn'|'err'|'neutral'}|null{
  // A later check can fail without clearing an already proven conflict.
  if(x.activation_blocker==='RULE_INTRODUCES_CONFLICT')return {text:'Makes this rota impossible',tone:'err'};
  if(effectRunning(x))return null;
  if(x.status==='failed')return {text:'Check failed',tone:'err'};
  if(x.status==='not_checked')return {text:'Not checked',tone:'neutral'};
  if(x.status==='unresolved')return {text:'Check incomplete',tone:'warn'};
  // A stopped or non-ready check established nothing (never "No change").
  if(x.status&&x.status!=='ready')return {text:checkingWords('failed'),tone:'warn'};
  // A finished check that still refuses activation says why, never "No change" beside a disabled Approve.
  if(x.activation_blocker==='RULE_CHECK_FAILED')return {text:'Check failed',tone:'err'};
  if(x.activation_blocker)return {text:'Check incomplete',tone:'warn'};
  if(x.row_effect){
    if(x.row_effect.status==='no_number_clears_row')return {text:'No number clears this row',tone:'warn'};
    if(x.row_effect.status==='does_not_clear_row')return {text:'Would not clear this row',tone:'warn'};
    if(x.row_effect.status==='unresolved')return {text:'Check incomplete',tone:'warn'};
    if(x.row_effect.status==='clears_row'&&!x.new_or_worse_count&&!x.adds&&!x.clears)return {text:'Clears this row',tone:'ok'};
  }
  const adds=x.new_or_worse_count||x.adds;
  if(adds)return {text:`Adds ${adds} problem${adds===1?'':'s'}`,tone:'err'};
  if(x.clears)return {text:`Clears ${x.clears} problem${x.clears===1?'':'s'}`,tone:'ok'};
  return {text:'No change',tone:'neutral'};
}
/** The server's message (and next step, when no number can clear the row) for an adjustment that would not clear the
 *  row it was opened from; null when it clears the row or has nothing to warn about. The client makes no rule of its own. */
export const rowEffectText=(r?:AdjustmentRowEffect|null):string|null=>!r||r.status==='clears_row'?null
  :[r.message,r.next_step].filter(Boolean).join(' ')||null;
/** Whether every draft has a completed effect comparison. */
export const effectReady=(rows:Effect[])=>rows.every(x=>!x.status||x.status==='ready');
/** A draft whose check can be run again: not finished, or finished and still refused (a proven conflict stays until the rule changes). */
export const effectRecheckable=(x:Effect)=>x.activation_blocker!=='RULE_INTRODUCES_CONFLICT'&&(x.status!=='ready'||!!x.activation_blocker);

/** The relation as one sentence around its link ("line 4"): `lead` + link + `tail`, its tone and its one fix.
 *  `subject`: who this line names ("Marta Turner"); `broader`: the broader line in words ("Internship ≥ 1"); `strength`: the
 *  number whose strength differs, both strengths in words; `differs`: what else keeps them apart (the reason `where_differs`
 *  stands for place, days and hours alike); `still`: what the broader line still asks ("Marta Turner still needs 1 duty"). */
export function relationText(r:Relation,o:{subject:string;broader:string;strength?:{label:string;theirs:string;mine:string}|null;differs?:string;still?:string;holdsAgain?:string}):
  {warn:boolean;lead:string;link:string;tail:string;fix:string|null}{
  const link=`line ${r.line_no}`;
  if(r.overrides)return {warn:false,lead:'Overrides ',link,tail:` for ${o.subject} · ${o.broader} at the same clinics${o.holdsAgain?` (${link} holds again from ${o.holdsAgain})`:''}`,fix:null};
  if(r.reason==='safety')return {warn:true,lead:'Does not override ',link,tail:': safety lines all apply, so the stricter number binds.',fix:null};
  const why=r.reason==='strength_differs'&&o.strength?`its ${o.strength.label} is ${o.strength.theirs}, this one ${o.strength.mine}`
    :r.reason==='settings_differ'?'its settings differ':r.reason==='where_differs'&&o.differs||'they differ';
  const fix=r.fix==='match_strength'&&o.strength?`Make it ${o.strength.theirs}`:r.fix==='match_settings'&&r.default_settings?`Use line ${r.line_no}’s settings`:null;
  return {warn:true,lead:'Does not override ',link,tail:`: ${why}. Both apply${o.still?`, so ${o.still}`:''}.`,fix};
}

const datesOverlap=(a:Pick<RuleLine,'starts_on'|'ends_on'>,b:Pick<RuleLine,'starts_on'|'ends_on'>)=>
  !(a.ends_on&&b.starts_on&&a.ends_on<=b.starts_on)&&!(b.ends_on&&a.starts_on&&b.ends_on<=a.starts_on);
const coversDates=(a:Pick<RuleLine,'starts_on'|'ends_on'>,b:Pick<RuleLine,'starts_on'|'ends_on'>)=>
  (!a.starts_on||!!b.starts_on&&a.starts_on<=b.starts_on)&&(!a.ends_on||!!b.ends_on&&b.ends_on<=a.ends_on);

/** D8: the strength a new line's number starts with — the single constant strength of overlapping broader lines with
 *  the same where, days and hours that cover all of this line's dates; 'inherit' when overlapping broader lines vary
 *  across dates or do not cover every date; null when no overlapping broader line sets that number. */
export function broaderStrengthChoice(line:RuleLine,lines:readonly RuleLine[],key:string,tier:(l:RuleLine)=>number):string|null{
  const same=(a:RuleLine,b:RuleLine)=>JSON.stringify(a.where||null)===JSON.stringify(b.where||null)
    &&JSON.stringify([...(a.weekdays?.length?a.weekdays:[0,1,2,3,4,5,6])].sort())===JSON.stringify([...(b.weekdays?.length?b.weekdays:[0,1,2,3,4,5,6])].sort())
    &&(a.start_time||'00:00')===(b.start_time||'00:00')&&(a.end_time||'24:00')===(b.end_time||'24:00');
  const t=tier(line);
  const broader=lines.filter(l=>l.id!==line.id&&tier(l)<t&&l.numbers?.[key]&&(key==='apply'||l.numbers[key].value!=null)&&same(l,line)&&datesOverlap(l,line));
  if(!broader.length)return null;
  const levels=new Set(broader.map(l=>l.numbers[key].level===undefined?'mandatory':l.numbers[key].level));
  if(levels.has(null)||levels.size>1)return 'inherit';
  const only=[...levels][0]!;
  if(!broader.some(l=>coversDates(l,line)))return 'inherit';
  return only;
}

export function broaderStrength(line:RuleLine,lines:readonly RuleLine[],key:string,tier:(l:RuleLine)=>number):string|null{
  const chosen=broaderStrengthChoice(line,lines,key,tier);
  return chosen==='inherit'?null:chosen;
}

// ---- Reach over the line's own dates (B3) ----
/** A saved line's reach over its own dates: the server reads them from the line when no period is given (maintenance). */
export const lineReachPath=(policyId:string,lineId:string,day:string)=>
  `/api/policies/reach?details=true&policy_id=${encodeURIComponent(policyId)}&line_id=${encodeURIComponent(lineId)}&day=${day}`;

// ---- Relax for this person (B4) ----
/** The row an adjustment form was opened from (Fix list cause and/or finding keys), checked by the server (#4935). */
export type AdjustmentRowTarget={cause_id?:string;finding_keys?:string[]};
export type RelaxTarget={rule_id:string;person_id:string;person_name?:string;binding_line_id:string;binding_line_no?:number;
  /** The blocker's number slot when the line has several (the server infers it only when unambiguous). */number?:string;
  week_from?:string;week_to?:string;workspace_id:string;workspace_name?:string;workspace_revision?:number;relax_allowed?:boolean;
  cause_id?:string;finding_keys?:string[]};
/** D16: the rota-scoped adjustment (workspace.rule_adjust, line/person/period scope); the person supplies the amount. */
export type Adjustment={policy_id:string;mode:'set'|'off'|'clear';amount?:number;line_id?:string;number?:string;person_id?:string;starts_on?:string;ends_on?:string};
/** The read-only prefill: the person line from the binding line (its where, settings and strength; the person; the
 *  blocker dates) for the department rule, and D16's `adjustment` seed for this rota (the default action). */
export type RelaxSeed={catalogue_id:string;catalogue_version:number;expected_policy_id:string;expected_revision:number;
  binding_line_id:string;binding_line_no:number;line:RuleLine;lines:RuleLine[];needs_approval:boolean;scope?:'rota';adjustment?:Adjustment};
/** A rota adjustment as a department proposal (ROTA-RULES-BE): the adjusted line with this rota's number, the rule's lines
 *  with it applied, and its relation; read-only (nothing is proposed until the line panel proposes it), stricter-only for
 *  a safety kind. */
export const promoteSeed=(policyId:string,input:PromoteAdjustmentInput)=>request<PromoteAdjustmentSeed>(`/api/policies/${encodeURIComponent(policyId)}/promote-adjustment`,
  {method:'POST',body:JSON.stringify(input)});
export const relaxSeed=(t:RelaxTarget)=>request<RelaxSeed>(`/api/policies/${encodeURIComponent(t.rule_id)}/relax`,{method:'POST',
  body:JSON.stringify({workspace_id:t.workspace_id,person_id:t.person_id,binding_line_id:t.binding_line_id,number:t.number,starts_on:t.week_from,ends_on:t.week_to})});

/** Applies the adjustment to the draft at once (checks and auto-schedule use it); reviewed with the rota (D16). */
export const applyAdjustment=(workspaceId:string,revision:number,a:Adjustment,amount:number,reason:string)=>command('workspace.rule_adjust',
  {...a,mode:'set',amount,reason},workspaceId,revision);
/** One person the same adjustment could be made for, ranked by the server (a checked greedy lower bound, never a proof). */
export type RankedFit={person_id:string;display_name:string;eligible_open_places:number;shift_ids:string[];cleared_checks:number;new_must_checks:number};
export type AdjustmentPreview={revision:number;effect:{status:'ready'|'unresolved';clears:number;adds:number;effect:string;summary:string};
  row_effect?:AdjustmentRowEffect|null;
  ranked_fit?:{candidates:RankedFit[];excluded:{person_id:string;code:string}[]}};
/** D16: what the adjustment would do to this draft, nothing saved (POST /api/workspaces/{id}/adjustment-effect); with
 *  `fit`, the same adjustment ranked for each of those people; with `target`, whether it clears the row opened from. */
export const previewAdjustment=(workspaceId:string,revision:number,a:Adjustment,amount:number,reason:string,fit:string[]=[],target?:AdjustmentRowTarget,signal?:AbortSignal)=>
  request<AdjustmentPreview>(`/api/workspaces/${encodeURIComponent(workspaceId)}/adjustment-effect`,
    {method:'POST',signal,body:JSON.stringify({expected_revision:revision,adjustment:{...a,mode:'set',amount,reason},
      ...(fit.length?{fit_person_ids:fit}:{}),
      ...(target?.cause_id?{cause_id:target.cause_id}:{}),
      ...(target?.finding_keys?.length?{finding_keys:target.finding_keys}:{})})});
/** The preview as the one Effect row of the rota it applies to. */
export const adjustmentEffect=(workspaceId:string,name:string,revision:number,a:Adjustment,amount:number,reason:string,target?:AdjustmentRowTarget,signal?:AbortSignal)=>
  previewAdjustment(workspaceId,revision,a,amount,reason,[],target,signal)
  .then(r=>[{workspace_id:workspaceId,name,revision:r.revision,status:r.effect.status,clears:r.effect.clears,adds:r.effect.adds,
    effect:(r.effect.adds?'adds':r.effect.clears?'clears':'no_change') as Effect['effect'],
    row_effect:r.row_effect??null}] as Effect[]);
/** The workspace's revision when the caller has none (the adjustment is saved against it). */
// The compact detail: the whole rota (megabytes on a real month) is never read for one number.
export const workspaceRevision=(id:string)=>rotaMeta(id).then(r=>r.workspace.revision);

// ---- Rule pickers: active choices only, with how many are hidden (maintenance) ----
export type ActiveChoices={services?:{id:string}[];locations?:{id:string}[];assignment_types?:{id:string}[];
  inactive_count?:{services?:number;locations?:number;assignment_types?:number}};
let active:Promise<ActiveChoices>|null=null;
export const activeChoices=(read:typeof get=get)=>active??=read<ActiveChoices>('/api/catalogues?active_only=true&include=services&include=locations&include=assignment_types').catch(err=>{active=null;throw err;});
export const forgetActiveChoices=()=>{active=null;};

// ---- The approver's decision (B5) ----
export const USE_CHECKS='Use completed checks for approval';
/** A proposal's relation and effect, only for drafts whose dates overlap its changed lines (rule_effects.review). */
export type Review={policy_id:string;relations:Record<string,Relation>;effect:Effect[];ready:boolean;weakens_safety?:boolean;pending_retirement_ids?:string[];
  /** Whom the proposal takes out of, or brings under, a mandatory line. */leavers?:RuleLeavers;
  /** Conditions for an approval bound to the checks shown. */can_decide?:boolean;requires_acknowledgement?:boolean;
  /** Why no check was needed (maintenance: lines only of people who left before them), said instead of an empty effect. */summary?:string|null};
const proposalReviewPath=(policyId:string)=>`/api/policies/${encodeURIComponent(policyId)}/review`;
export const proposalReview=(policyId:string)=>get<Review>(proposalReviewPath(policyId));
export async function proposalProtection(policyId:string,replaces:readonly string[],signal:AbortSignal){
  const result=await request<Required<Pick<Review,'policy_id'|'weakens_safety'>>&Pick<Review,'pending_retirement_ids'>>(proposalReviewPath(policyId),
    {method:'POST',question:true,body:JSON.stringify({replaces_ids:replaces}),signal});
  if(result?.policy_id!==policyId||typeof result.weakens_safety!=='boolean')throw new Error('Safety protection result unavailable.');
  return result;
}
/** Starts the effect check of one overlapping draft (the existing feasibility job, this rule's change only). */
export const checkEffect=(policyId:string,revision:number,x:Effect)=>command('job.create',
  {workspace_id:x.workspace_id,kind:'feasibility',rule_changes:[{policy_id:policyId,expected_revision:revision}]},undefined,x.revision);
/** Approve and activate in one step (the existing policy.activate; its effect check jobs are the evidence). An
 *  independent approval sends no reason unless one is given (maintenance optional note); self-approval passes its reason. */
export const approveAndActivate=(policyId:string,revision:number,reason:string|null,rows:Effect[],acknowledge=false)=>command('policy.activate',
  {...(reason?{reason}:{}),...(rows.length?{check_job_ids:rows.map(x=>x.job_id).filter(Boolean)}:{}),...(acknowledge?{acknowledge_unresolved:true}:{})},policyId,revision);
/** Whether the check behind a rota's latest edit is over without an answer, as far as this page can know. `stopped`: the
 *  page saw it end. Only a page that may edit the draft follows its check; on any other it is over unless `live`, a queued
 *  or running check the page was told of: what had to be fixed shows again, with "Not checked since the last change". */
export const checkIsOver=(s:{draft:boolean;live:boolean;stopped:boolean})=>s.stopped||!s.draft&&!s.live;
/** What the Schedule footer says of a rota's check: the ONE decision (app.ts draws each kind). Only a check that is not
 *  current may say "Needs a check" (`stale` keeps the last counts beside Check now, `check-now` is that button alone,
 *  `needs-check` the read-only pill). A current check says its counts, or "Checked" while no Fix list summary is held
 *  (a check's finding counts are another unit than the footer's causes, so none stand in). A provisional check
 *  (scope command_changes) with its job listed says that job's words (`provisional`); with none listed it is "Waiting to
 *  check" until the rota's job list is read (`partial`, `jobsRead`); read with no live check job in it, nothing proves a
 *  check (D-062) and it is not current. `ended`: this page saw the rota's check end (stopped, refused, cancelled, or its
 *  take-over failed): no job is waited for, so the pill says that end (Check now's words), never "Waiting to check".
 *  `whole`: the whole rota is read (a window keeps its counts). */
export type FooterCheck='stalled'|'checking'|'provisional'|'not-checked'|'counts'|'waiting'|'checked'|'stale'|'check-now'|'needs-check'
  |'refreshing'|'refresh-failed';
/** `refreshing`: the save on screen was checked in full on the server and its results are being read (CHECK_RESULTS_LOADING);
 *  `refreshFailed`: that read failed (Retry reads it again). Neither offers Check now: the check already ran. */
export function footerCheck(s:{stalled:boolean;checking:boolean;provisional:boolean;checked:boolean;counts:boolean;
  current:boolean;partial:boolean;jobsRead:boolean;ended:boolean;whole:boolean;draft:boolean;refreshing?:boolean;refreshFailed?:boolean}):FooterCheck{
  if(s.stalled)return 'stalled';
  if(s.checking)return 'checking';
  if(s.provisional)return 'provisional';
  if(!s.current&&s.draft&&s.refreshFailed)return 'refresh-failed';
  if(!s.current&&s.draft&&s.refreshing)return 'refreshing';
  // Never checked (a draft just reopened or returned): opening it starts no check (#432), so a draft offers Check now.
  if(!s.checked)return s.draft?'check-now':'not-checked';
  if(s.partial&&!s.jobsRead&&!s.ended)return 'waiting';
  if(s.counts&&(s.current&&!s.partial||!s.whole))return 'counts';
  if(s.current&&!s.partial)return 'checked';
  return s.draft?s.counts?'stale':'check-now':'needs-check';
}
