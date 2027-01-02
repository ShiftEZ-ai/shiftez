import {keepSections,settlesItself,holdAfterPress,whenPressEnds,disabledWhy,bidi,reportError,probeValidity,validationSummary,el,button,note,table,dateUnits,formatDate,formatTime,labelOf,namesWords,type Child} from './dom.js';
import {LEVEL_WORDS} from './issue_marker.js';
import {NOT_DRAFT,canonicalJson,draftEnded,dutyNow,isStaleDraftError,rotaClosed} from './duty_now.js';
import {fullNameOf} from './person_label.js';
import {neverSent,maybeSavedKind,mayLackOwnSave,SAVED_WITHOUT_EDITS,UNCONFIRMED_MESSAGE,abortSlot,get,latestSignal,request,command,ownErrors,rotaMeta,ApiError,sessionRefusal,staleSessionInputs,UnavailableChange,UnconfirmedSave} from './api.js';
import type {Command} from './generated.js';
import type {Context} from './forms.js';
import type {supervisorReads,MatchesSeat} from './supervisor_options.js';
import type {SavingTurn} from './saving_shown.js';
import type {Row} from './types.js';
import {findingNumbers} from './findings.js';
import {changeEffect,changeLines,effectLines,effectWords,sinceSeen,type Effect} from './change_effect.js';
import {leftOutList,missingSetup,type LeftOut} from './setup_guide.js';
import {repeatedNote,type RepeatedTime} from './repeated_times.js';

// ponytail: the engine's overlap finding ends with the rota's next step (validation.py TIME_OVERLAP), matched as text;
// once a finding carries its next step apart, drop this.
const CANCEL_STEP=/; cancel one occurrence$/;
/** The checks behind a refusal. `exchange`: a refused exchange changed nothing, so an overlap's "cancel one occurrence" is
 *  no next step there. */
export function previewFindings(ctx:Context,findings:Row[],exchange=false){
  const peopleById=new Map(ctx.catalogues.people.map(p=>[p.id,p]));
  const rows=(items:Row[])=>table(['Person','When','Issue'],items.map(f=>[
    f.person_id?fullNameOf(peopleById.get(f.person_id)):'Rota',
    f.start?dateUnits([formatDate(f.start,ctx.me.organisation.timezone)+' '+formatTime(f.start,ctx.me.organisation.timezone)]):'Period rule',
    (f.severity==='error'?LEVEL_WORDS.must:LEVEL_WORDS.could)+': '+[exchange&&f.code==='TIME_OVERLAP'?String(f.message).replace(CANCEL_STEP,''):f.message,findingNumbers(f)].filter(Boolean).join(' · ')]));
  return el('section',{class:'preview-findings'},el('h4',{},`Checks for changed sessions · ${findings.length}`),rows(findings));
}

/** The one line a check leads with: nothing is saved, and which issues are new or solved. */
export const draftImpactSummary=(effect:Effect)=>`Not saved yet. ${effectWords(effect)}`;

/** Plain wording when the read-only preview fails (busy, timeout, network): never conflated with a failed save. */
export function previewUnavailableWords(message?:string,first=false):string{
  const detail=String(message||'').trim();
  // A bulk change is only saved once its check was seen.
  if(first)return 'Could not be checked. Press again to try.'+(detail?' '+detail:'');
  return 'Preview unavailable — nothing has been saved. You can still save directly or calculate the preview again.'+(detail?' '+detail:'');
}

const transientPreview=(error:unknown)=>error instanceof ApiError&&(error.status===0||error.status>=500
  ||[408,429].includes(error.status)||error.code==='DATABASE_READ_TIMEOUT'||error.code==='COMMAND_WRITE_TIMEOUT'
  ||error.code==='PREVIEW_NOT_RECEIVED'||error.code==='RULES_UPDATING');

/** formInto closes the editor immediately after this event. A read failure cannot undo a confirmed write. */
export function refreshAfterSave(form:HTMLFormElement,ctx:Context,failure:string){
  form.addEventListener('rota-form-saved',()=>{
    void Promise.resolve().then(()=>ctx.refresh()).catch(error=>reportError(error,failure));
  },{once:true});
}
const findingSignature=(f:Row)=>{
  const {technical:_t,...rest}=f;
  return canonicalJson({
    ...rest,
    severity:f.severity??null,
    code:f.code??null,
    rule_id:f.rule_id??null,
    shift_id:f.shift_id??null,
    person_id:f.person_id??null,
    start:f.start??null,
    end:f.end??null,
    availability_id:f.availability_id??null,
    message:f.technical??f.message??null,
    detail:f.detail??null,
  });
};
const sortedFindingSignatures=(findings:unknown)=>
  (Array.isArray(findings)?(findings as Row[]):[]).map(findingSignature).sort();
const sameStringList=(a:string[],b:string[])=>a.length===b.length&&a.every((v,i)=>v===b[i]);
type PreviewSnapshot={valid:boolean;errorCount:number;warningCount:number;findings:string[];counts:string;changes:string;concerns:string[]};
const stripVolatile=(row:Row|null|undefined)=>{
  if(!row)return null;
  const {updated_at:_u,revision:_r,...rest}=row;
  return rest;
};
/** Findings the server works out from one session alone: too few or too many people, a missing skill or lead, with no person
 *  and no rule in them (validation.py). On a session this change does not touch they cannot come from it. */
const OWN_STAFFING=new Set(['COVERAGE_GAP','COVERAGE_TARGET','OPEN_EXTRA_COVER','CAPABILITY_GAP','DISTINCT_PERSON_GAP','LEAD_GAP','MAXIMUM_PARTICIPANTS','SURPLUS_COVER']);
/** The findings this change may have to do with: all but those that certainly belong to other sessions. In a busy rota the
 *  list differs at every save; what is in doubt counts as this change's own. */
function concerning(result:Row,sessions:string[]):Row[]{
  const own=new Set([...sessions,...((result.impact?.changes||[]) as Row[]).flatMap(c=>[c.before_id,c.after_id,c.before?.id,c.after?.id]).filter(Boolean).map(String)]);
  return ((result.validation?.findings||[]) as Row[]).filter(f=>!(OWN_STAFFING.has(String(f.code))&&f.shift_id&&!own.has(String(f.shift_id))
    &&!f.person_id&&!f.rule_id&&!f.detail?.affected_shift_ids&&!f.detail?.overlap));
}
const snapshotPreview=(result:Row,sessions:string[]=[]):PreviewSnapshot=>{
  const v=(result.validation||{}) as Row;
  const findings=Array.isArray(v.findings)?(v.findings as Row[]):[];
  const changes=Array.isArray(result.impact?.changes)?(result.impact.changes as Row[]):[];
  return {
    valid:Boolean(v.valid),
    errorCount:Number(v.error_count??findings.filter(f=>f.severity==='error').length),
    warningCount:Number(v.warning_count??findings.filter(f=>f.severity==='warning').length),
    findings:sortedFindingSignatures(findings),
    concerns:sortedFindingSignatures(concerning(result,sessions)),
    counts:canonicalJson(result.impact?.counts??null),
    changes:canonicalJson(changes.map(r=>({
      kind:r.kind??null,
      before_id:r.before_id??null,
      after_id:r.after_id??null,
      fields:Array.isArray(r.fields)?[...r.fields].sort():[],
      before:stripVolatile(r.before),
      after:stripVolatile(r.after),
    }))),
  };
};
const samePreview=(a:PreviewSnapshot,b:PreviewSnapshot)=>
  a.valid===b.valid&&a.errorCount===b.errorCount&&a.warningCount===b.warningCount
  &&sameStringList(a.findings,b.findings)&&a.counts===b.counts&&a.changes===b.changes;
export function refreshAfterDraftSave(form:HTMLFormElement,ctx:Context){
  refreshAfterSave(form,ctx,'Draft saved. Could not refresh the rota. ');
}

export function draftImpactSection(form:HTMLFormElement,calculate:HTMLButtonElement,output:HTMLElement){
  form.append(el('section',{class:'span-2 form-section'},el('h3',{},'What this changes'),calculate,output));
}

export function holdDraftSubmit(form:HTMLFormElement,reason:string){
  const submit=form.querySelector('.form-footer')?.querySelector<HTMLButtonElement>('button.primary');
  form.dataset.submitReason=reason;
  if(submit&&!submit.hasAttribute('aria-busy'))disabledWhy(submit,reason,[],undefined,true);
}
// Without a picker, neither recalculation nor another press of Save can repair this proposal.
export function stopDraftImpact(form:HTMLFormElement,calculate:HTMLButtonElement,output:HTMLElement,message:string){
  disabledWhy(holdAfterPress(calculate,()=>true),message,[],undefined,true);
  holdDraftSubmit(form,message);
  whenPressEnds(form,()=>output.replaceChildren(note(message,'error')));
}

let previewSlotSequence=0;
/** A form whose check comes before its save, by itself: it has nothing to fill in but the reason, which changes no check. */
export type CheckFirst='first';
const checks=new WeakMap<HTMLFormElement,{shown:()=>boolean;run:()=>Promise<void>}>();
/** Whether this form shows a check of exactly the values in it: any edit takes it away. */
export const checkShown=(form:HTMLFormElement)=>!!checks.get(form)?.shown();
/** Checks this form now (or waits for the check on its way). */
export const checkNow=async(form:HTMLFormElement)=>{await checks.get(form)?.run();};
const NO_REASON_YET='Checked before the reason';
/** What to say when one of these was sent for a rota that has changed since, without a check of it on screen before the press.
 *  Sent again it can undo or replace what another planner did meanwhile, or do it a second time, and its check finds nothing
 *  wrong with that: so the new check is shown and waits for a press. '' for every other change. */
const unseenHarm=({kind,payload}:Command):string=>
  kind==='draft.swap'?'The rota changed before this exchange was checked, so nothing was saved. These two may have been exchanged already. See below what would change now, and save again only if you still want it.'
  :kind==='shift.copy'?'The rota changed before this copy was checked, so nothing was saved. Another planner may have made the same copy. Close this and look at the rota first. Copy again only if these sessions are missing.'
  :kind==='series.reconcile'&&payload?.replace_modified?'The rota changed before this update was checked, so nothing was saved. Another planner may have changed these sessions, and this update would replace that. See below what would change now, and save again only if you still want it.'
  :'';
const EDITED_MEANWHILE='The rota changed, and you edited this meanwhile. The earlier changes were not saved. Save again to save what is here now.';
const NOT_SENT='Your sign-in was renewed before this change was sent, so nothing was saved. Save again to send it.';
/** The server executes the same mutation inside a rolled-back savepoint.
 * Async local-time resolution and form changes must finish before a preview
 * becomes applicable. A failed mutation retains api.ts's exact retry receipt.
 */
/** `focus`: the sessions this change touches, whose checks lead a refusal (H-03). `without`: the form takes these people
 *  out and saves (the session editor, after a refusal that names them); `byReason`: a reason could still admit them elsewhere. `live`: true checks by itself after each change; 'quiet' does
 *  too and offers its button only while no check is on screen; `CheckFirst` checks as it opens (the form refuses to save
 *  without, by `checkShown`). */
export function draftImpact(form:HTMLFormElement,ctx:Context,read:(comparingRefusal?:boolean)=>Command|Promise<Command>,live:boolean|'quiet'|CheckFirst=false,focus:()=>string[]=()=>[],without?:(people:string[],byReason:boolean)=>void,ready?:()=>boolean,session?:ReturnType<typeof supervisorReads>,
  supervisorProblem?:(seats:MatchesSeat)=>string|undefined,endedSupervisor?:()=>(()=>string)|undefined,savingTurn?:(form:HTMLFormElement,value:Command)=>SavingTurn|null){
  refreshAfterDraftSave(form,ctx);settlesItself.add(form);
  const first=live==='first',auto=live===true||live==='quiet';
  // The reason is no part of what a check-first form checks: it is typed while the check is already on screen. Typed while
  // a save is on its way it is an edit like any other: that save never goes on by itself with the reason from before.
  const reasonOnly=(e:Event)=>first&&!saving&&!!(e.target as HTMLElement|null)?.matches?.('textarea');
  const checked=(v:Command):Command=>first?{...v,payload:{...v.payload,reason:NO_REASON_YET}}:v;
  const same=(v:Command)=>JSON.stringify(checked(v));
  const previewSlot=`planner-preview:${++previewSlotSequence}`;
  const reconcileSlot=`${previewSlot}:reconcile`;
  const reopenTarget=session?.mode==='move'?'Move':session?.sessionTarget;
  const output=el('div',{class:'span-2','aria-live':'polite'}),stopped=el('div',{class:'span-2'});
  let sections:ReturnType<typeof keepSections>=()=>{};  // what the reader opened in the last result, while the next one is on its way too
  /** What the check says, in its place: it pushes what is below it, so it goes in once no button of the form is held down. */
  const lay=(ask:boolean,said:(Node|string)[])=>whenPressEnds(form,()=>{if(output.querySelector('details'))sections=keepSections(output);
    output.replaceChildren(...said);sections(output);painted=fingerprint;offer(ask);}),paint=(...said:(Node|string)[])=>lay(true,said);
  /** A form that checks by itself needs its button only while there is no check to read. Never taken from under the focus. */
  const offer=(on:boolean)=>{if(live==='quiet'||first)calculate.hidden=!on&&document.activeElement!==calculate;};
  // `painted`: the check on screen. `atPress`: the one that was there as Save was pressed down; a check that lands under a
  // held button is drawn as it is let go, so that press has not seen it.
  let painted='',atPress:string|undefined;
  let captured='',fingerprint='',capturedPreview:PreviewSnapshot|null=null,epoch=0,running:Promise<void>|null=null,saving=false;
  let activePreviewSignal:AbortSignal|null=null,cancelLive=()=>{};
  let peopleRef:Row[]|null=null,peopleMap=new Map<string,Row>();
  const personById=(id:string)=>{const list=ctx.catalogues.people;if(list!==peopleRef){peopleRef=list;peopleMap=new Map(list.map(p=>[p.id,p]));}return peopleMap.get(id);};
  let inFlightSave:Promise<Row>|null=null,retryAttempt:{body:string;fingerprint:string|undefined}|null=null;
  let recovery:UnconfirmedSave|undefined,edits=0,reopen=false;
  // The last check on screen and the values it was for, whatever the rota's version: after the rota moved on, a save goes on
  // by itself only if the new check says the same.
  let reviewed:{values:string;preview:PreviewSnapshot}|null=null;
  const valuesOf=({expected_revision:_,...rest}:Command)=>canonicalJson(rest);
  // A form that follows the rota (session): it moved on, and nothing checked at the new version is on screen yet.
  let checkGone=false,rechecking=false,follows=0,saidTwin='';
  // The check is by far the server's most costly answer, and in a busy department news comes every few seconds: news alone
  // asks for none. `wanted`: an edit has asked for one that is not on screen yet. A save never goes without it.
  let wanted=auto;
  // The last save of this form without an answer: while it may be stored, the form never goes on by itself, edited or not.
  let mayBeStored:unknown;
  // A revision invalidates eligibility, but only an edit supersedes the values awaiting confirmation.
  const edited=()=>{edits++;recovery=undefined;};
  // Leaving a text area, often by pressing Save, reports a `change` for text that its `input` events already brought. When
  // the text is still that text, nothing is new: a check on screen stays, and so does the button being pressed. Every other
  // change is an edit: a date, a pick, a tick, or text that came without being typed.
  const typed=new WeakMap<EventTarget,string>(),left=new WeakSet<Event>();
  const track=(e:Event)=>{
    const field=e.target as HTMLTextAreaElement|null;
    if(!field?.matches?.('textarea'))return;
    if(e.type==='input'){typed.set(field,field.value);return;}
    if(typed.get(field)===field.value)left.add(e);
    typed.delete(field);
  };
  form.addEventListener('input',track);form.addEventListener('change',track);
  const onEdit=(run:()=>void)=>{for(const type of ['input','change'])form.addEventListener(type,e=>{if(!left.has(e))run();});};
  onEdit(edited);
  // After a refusal whose values can be changed, Save waits until other values have been checked.
  let unchecked=false;
  const holdSubmit=(reason:string)=>holdDraftSubmit(form,reason||(!unchecked?'':auto?'Change the supervisor or the day. Save opens once that is checked.':'Choose another day and calculate the draft impact. Save opens once that is checked.'));
  if(session){
    form.addEventListener('supervisors-stale',()=>{
      if(!session.valid()&&!session.problem())holdSubmit('Check your access to this rota.');
    });
    form.addEventListener('supervisor-check-failed',()=>holdSubmit('Check supervisor options to continue.'));
    form.addEventListener('supervisors-ready',()=>holdSubmit(''));
  }
  const showProblem=()=>{
    if(!session?.problem())return;
    const held=recovery;
    if(!held||!session.canCheckReceipt()){
      // Save handles its own refusal. A revision event alone may be the receipt of this very save.
      if(saving){holdSubmit(session.problem());paint();}
      else if(session.mode==='move'||session.asking())stopDraftImpact(form,calculate,output,session.problem());
      else{
        // The session form is long and its check stands at its end: why it stopped is said where it begins.
        paint();stopDraftImpact(form,calculate,stopped,session.problem());
        whenPressEnds(form,()=>{if(!form.contains(stopped)){form.prepend(stopped);form.dispatchEvent(new CustomEvent('session-stopped',{detail:stopped}));}});
      }
      return;
    }
    holdSubmit('');
    const check=button('Check save',()=>{
      if(check.isConnected&&held===recovery&&session.canCheckReceipt())form.requestSubmit();
    },'secondary small');
    paint(note('The rota changed. Check the earlier save without sending it again.','warning'),check);
  };
  const abortPreview=()=>{cancelLive();if(activePreviewSignal){const s=activePreviewSignal;activePreviewSignal=null;abortSlot(previewSlot,s);}};
  const twinNote=()=>{const said=session?.twin();if(!said||said===saidTwin)return [];saidTwin=said;return [note(said,'warning')];};
  if(session){
    session.hold({saving:()=>saving,unconfirmed:()=>!!recovery||!!maybeSavedKind(mayBeStored)});
    form.addEventListener('rota-moved',()=>{
      checkGone=checkGone||!!captured;rechecking=true;abortPreview();captured='';fingerprint='';capturedPreview=null;
      // Said only to somebody who loses the check they had on screen, or who waits for it.
      if(checkGone||saving)paint(note('The rota changed. Checking again…'));
    });
    form.addEventListener('rota-followed',()=>{
      follows++;
      if(session.problem()||!form.isConnected)return;
      if(session.waiting()){
        const check=button('Check again',()=>{session.asked();void session.follow(true).catch(()=>{});},'secondary small');
        paint(note(session.waiting(),'warning'),check);return;
      }
      if(saving)return;
      paint(...(checkGone?[note('The rota changed. This is checked again when you save.')]:[]),...twinNote());checkGone=false;
      if(running)again=true;else if(wanted)soon();
    });
  }
  // H-03: the values the server refused (a swap that would double-book someone). Asking again gives the same answer, so
  // Save sends nothing and brings the refusal already shown back into view, said again to a screen reader (the same alert,
  // inserted anew), never a second copy (an empty message: the form adds none). Changed values clear it.
  let refused='',supervisorRefusal:{body:string;edited:boolean}|undefined;
  const checkSupervisorRefusal=(body:string)=>{
    if(supervisorRefusal?.body===body&&!supervisorRefusal.edited)
      throw new Error('Choose an eligible supervisor before continuing.');
  };
  const stillRefused=(now:string)=>{checkSupervisorRefusal(now);if(refused!==now)return;
    const said=output.querySelector('[role=alert]');if(said)output.prepend(said);
    output.scrollIntoView({block:'nearest'});throw new Error('');};
  const checkAccess=(error:unknown,body:string)=>{
    if(!(error instanceof ApiError))return;
    const conflict=session?.conflict(error);
    if(conflict){
      error.message=conflict;
      return true;
    }
    if(!form.querySelector('.supervisor-options'))return;
    if(error.status===409&&error.code==='SUPERVISOR_UNAVAILABLE'){
      const seats=(error.details as {seats?:Row[]}|undefined)?.seats;
      const visible:MatchesSeat=(assignment,person)=>!!assignment&&!!person&&Array.isArray(seats)&&
        seats.some(seat=>seat?.assignment_id===assignment&&seat.person_id===person);
      const guidance=supervisorProblem?.(visible);
      if(supervisorProblem&&!guidance&&session){
        const links=session.mode==='add'?'supervisor links':'saved supervisor links';
        error.message+=' '+session.requireReopen(`Reopen ${reopenTarget} to check the ${links}.`);
        return true;
      }
      if(guidance)error.message+=' '+guidance;
      form.dispatchEvent(new CustomEvent('supervisors-stale',{detail:visible}));
      supervisorRefusal={body,edited:false};again=false;paint();
      return true;
    }else if([401,403,404].includes(error.status)||error.code==='STALE_REVISION')
      form.dispatchEvent(new Event('supervisors-stale'));
  };
  // Compared only with a check of the whole rota: a partial one (scope command_changes) says nothing about the rest of it.
  const effectOf=(id:string,revision:number,check:Row,changes:Row[])=>changeEffect(check.scope==='command_changes'?null:ctx.issuesAt?.(id,revision),check.findings||[],changes);
  const showChange=(kind:string,changes:Row[],effect:Effect)=>[changeLines(ctx,changes,['draft.move','shift.update','shift.create'].includes(kind)),effectLines(ctx,effect)];
  // Not found also answers a saved supervisor who has left by the new day: `ended` says so, found in the values sent.
  // They can be changed only while the rota is still open to this account as it was. Anything else is a real loss.
  const changeable=async(error:unknown,body:string,ended:(()=>string)|undefined)=>{
    if(!ended||!(error instanceof UnavailableChange)||error.code!=='NOT_FOUND')return undefined;
    const {payload,expected_revision}=JSON.parse(body) as Command;
    const rota=await rotaMeta(String(payload?.workspace_id),path=>get(path,{fresh:true})).then(meta=>meta.workspace as Row,()=>null);
    return rota?.status==='draft'&&rota.revision===expected_revision&&(!session||session.valid())?ended:undefined;
  };
  // Without a session the form keeps the rota revision it opened with. Once the rota has moved on, checks are made for the
  // newer revision (`checkedAt`), and a save uses it only for values whose check at that revision is on screen.
  let checkedAt:number|undefined;
  // How often one calculation has met a rota that had moved on again. In a busy department it ends instead of chasing it.
  const MOST_ROUNDS=3;
  let movedRounds=0;
  const atRevision=(value:Command):Command=>checkedAt===undefined?value:{...value,expected_revision:checkedAt};
  const readForCheck=async(comparingRefusal?:boolean)=>atRevision(await read(comparingRefusal));
  const movedOn=(error:unknown)=>!session&&error instanceof ApiError&&error.status===409&&['STALE_REVISION','STALE_PREVIEW','STALE_INPUTS'].includes(error.code);
  // A save whose outcome is unknown (no answer, a server fault, a session renewed meanwhile) may be in the rota already, sent
  // from here or from a form before this one. A form that shows the rota from before it never saves by itself: the rota may
  // have moved on through that very save (api.ts mayLackOwnSave).
  let unanswered:{save:UnconfirmedSave;body:string}|undefined;
  const noteOutcome=(error:unknown,body:string)=>{
    if(maybeSavedKind(error))mayBeStored=error;
    if(error instanceof UnconfirmedSave)unanswered={save:error,body};
  };
  /** Capture only whether an earlier save may have committed before this one queues. A reset forgets the receipt
   *  keys and callbacks, and dropping a queued retry says nothing about the earlier sending. */
  const renewalCheck=()=>{
    const earlier=!!maybeSavedKind(mayBeStored);
    return (error:unknown)=>!(error instanceof ApiError&&error.code==='SESSION_CHANGED')?error
      :neverSent(error)&&!earlier?new Error(NOT_SENT):new ApiError('SAVE_UNCONFIRMED',UNCONFIRMED_MESSAGE,0);
  };
  /** Edited since an unanswered save: its receipt says whether that one went through. Then nothing more is saved from here.
   *  The same values again need no question: they carry the same key, and the server answers them with that save. No receipt
   *  proves nothing, since the save may still be running. */
  const settleUnanswered=async(body:string)=>{
    const held=unanswered;if(!held||held.body===body)return;
    const saved=await held.save.checkReceipt(()=>form.isConnected&&held===unanswered).catch(()=>undefined);
    if(!saved)return;
    void Promise.resolve().then(()=>ctx.refresh()).catch(()=>{});
    stopForReopen(SAVED_WITHOUT_EDITS);
    throw new Error('');
  };
  /** The rota as it is now, or a form that is held because it can no longer be edited. */
  const draftNow=async(value:Command):Promise<Row>=>{
    const now=await dutyNow(String(value.payload?.workspace_id),[],undefined,error=>sessionRefusal(error,value.kind,value.payload,true));
    if(now.answer==='go')return now.workspace;
    void Promise.resolve().then(()=>ctx.refresh()).catch(()=>{});
    stopForReopen(now.said);throw new Error('');
  };
  // One calculation at a time: asking again while one runs queues one more run after it (overlapping runs could
  // leave the form with no usable result).
  let again=false,checking=-1;  // checking: the edit (epoch) whose values the latest run reads
  type Prepared={value:Command;body:string};
  const calc=(prepared?:Prepared)=>{
    if(reopen||saving||recovery||session?.problem()||!form.isConnected)return running||Promise.resolve();
    movedRounds=0;  // asked for anew
    if(running){again=true;return running;}
    running=(async()=>{do{again=false;await run(prepared);prepared=undefined;}while(again&&!saving&&form.isConnected);})().finally(()=>{running=null;});
    return running;};
  if(first)for(const type of ['pointerdown','keydown'])form.addEventListener(type,e=>{
    if((e.target as HTMLElement|null)?.closest?.('button')?.getAttribute('type')==='submit')atPress=painted;},true);
  checks.set(form,{shown:()=>{const seen=atPress??painted;atPress=undefined;return !!fingerprint&&painted===fingerprint&&seen===fingerprint;},
    run:()=>running||(fingerprint?Promise.resolve():calc())});
  const calculate=button(first?'Calculate impact':'Calculate draft impact',calc,'secondary');
  const stopForReopen=(message:string)=>{
    reopen=true;again=false;captured='';fingerprint='';capturedPreview=null;
    stopDraftImpact(form,calculate,output,message);
  };
  async function run(prepared?:Prepared){
    if(saving||!form.isConnected)return;
    if(!first&&!form.reportValidity()){const summary=validationSummary(form);if(summary)paint(note(summary,'error'));return;}
    captured='';fingerprint='';capturedPreview=null;refused='';const started=checking=epoch;let body='',ended:(()=>string)|undefined;
    const stopSignal=latestSignal(previewSlot);activePreviewSignal=stopSignal;
    const obsolete=()=>stopSignal.aborted||saving||!form.isConnected||started!==epoch;
    lay(false,[note('Checking what this changes. Nothing has been saved.')]);
    try{
      const value=prepared?.value??checked(await readForCheck());body=prepared?.body??JSON.stringify(value);
      if(obsolete())return;
      checkSupervisorRefusal(body);ended=endedSupervisor?.();
      session?.pin(value.expected_revision??undefined);
      const result=await request<Row>('/api/planner/preview',{method:'POST',question:true,body,signal:stopSignal})
        .catch(error=>{throw sessionRefusal(error,value.kind,value.payload,true,!!form.querySelector('.supervisor-options'));});
      if(obsolete())return;
      const current=same(await readForCheck());
      if(obsolete())return;
      if(current!==body){paint(note('Values changed during calculation. Recalculate the draft impact.','warning'));return;}
      captured=body;fingerprint=result.source_fingerprint;capturedPreview=snapshotPreview(result,session?.sessions());
      reviewed={values:valuesOf(value),preview:capturedPreview};rechecking=false;wanted=false;session?.asked();
      if(supervisorRefusal?.body===body)supervisorRefusal=undefined;
      if(unchecked){unchecked=false;holdSubmit('');}
      form.dispatchEvent(new Event('impact-calculated'));
      // A preview is neutral (never success green): nothing is saved until Save.
      const effect=effectOf(String(value.payload?.workspace_id),Number(value.expected_revision),result.validation,result.impact.changes);
      lay(false,[...twinNote(),note(draftImpactSummary(effect),effect.added.some(f=>f.severity==='error')||!effect.compared&&!result.validation.valid?'warning':'info'),
        ...leftOut(result),...showChange(value.kind,result.impact.changes,effect)]);
    }catch(error){
      // Discard aborted, superseded, or post-save preview errors so a late preview never overwrites newer state.
      if(obsolete()||(error instanceof ApiError&&error.code==='PAGE_LEFT'))return;
      if(session&&isStaleDraftError(error)&&error.status===409){
        await session.follow(true).catch(()=>{});
        if(!session.problem()&&!session.waiting())again=true;
        return;
      }
      let refusal=error;
      if(movedOn(error)&&body){
        const sent=JSON.parse(body) as Command;
        try{
          const {revision}=await draftNow(sent);
          if(obsolete())return;
          if(revision!==sent.expected_revision){
            checkedAt=revision;
            if(++movedRounds<MOST_ROUNDS){again=true;return;}
            // Nothing of the earlier rounds is on screen or held as checked, so a save starts from its own check.
            paint(note('The rota keeps changing. Nothing has been saved. Calculate again.','warning'));return;
          }
        }catch(e){if(reopen||obsolete())return;refusal=e;}
      }
      const closed=session?'':refusal instanceof UnavailableChange&&refusal!==error?refusal.message:rotaClosed(refusal);
      if(closed){stopForReopen(closed);return;}
      if(error instanceof UnavailableChange){
        const say=await changeable(error,body,ended);
        // A save started meanwhile gets its own answer. An edit does not undo a loss, and waits for a check of its own.
        if(saving||!form.isConnected)return;
        if(say){
          unchecked=true;holdSubmit('');
          if(obsolete()){soon();return;}
          refused=body;paint(note(say(),'error'));return;
        }
        if(session)session.requireReopen(error.message);else stopForReopen(error.message);
        return;
      }
      if(session&&draftEnded(error)){session.requireReopen(NOT_DRAFT);return;}
      // Busy, timeout, 5xx or network preview failures never block Save and never look like a failed save.
      if(transientPreview(error)){
        const warn=note(previewUnavailableWords((error as Error).message,first),'warning');
        warn.classList.add('preview-unavailable');
        paint(warn);
        return;
      }
      // A refusal (4xx) of these values: said with the checks on the sessions changed first, the first one in the lead.
      // For the values still in the form (a stray input event during the read is no change), as a preview's result is.
      const said=error instanceof ApiError&&error.status>=400&&error.status<500&&!!body
        &&await readForCheck(error.code==='SUPERVISOR_UNAVAILABLE').then(same,()=>'')===body;
      if(obsolete())return;
      const findings:Row[]=said?((error.details as {findings?:Row[]}|undefined)?.findings||[]).filter(f=>f.severity==='error'):[];
      // A clash is kept on either of its two sessions: one on the other session counts too (detail.overlap).
      // D65: a refusal sends only the findings the change introduced (no detail.overlap): when none names a changed session
      // itself (the clash sits on the other duty of the person moved), they are still the change's own checks.
      const ids=focus(),near=findings.filter(f=>ids.includes(f.shift_id)||ids.includes(f.detail?.overlap?.other_shift_id)),touching=near.length?near:findings;
      if(said&&!checkAccess(error,body))refused=body;
      if(said)form.dispatchEvent(new CustomEvent('impact-refused',{detail:error}));
      // The server's refusal as sent (it names the blocker first); who and when are in the checks under it.
      const missing=error instanceof ApiError&&error.code==='SERVICE_REQUIRED'&&!form.querySelector('.missing-setup')?missingSetup(ctx,'services'):null;
      paint(refusalNote(error),...(missing?[missing]:[]),...leftOutOf(error),...saveWithout(error),...(touching.length?[previewFindings(ctx,touching,['draft.swap','draft.move'].includes(JSON.parse(body).kind))]:[]));
    }finally{if(activePreviewSignal===stopSignal)activePreviewSignal=null;}
  }
  // Sessions that can't be added or copied: beside what a preview adds, or as the refusal when nothing else is left.
  const leftOut=(from:unknown):HTMLElement[]=>{const said=from as {left_out?:LeftOut[];repeated_times?:RepeatedTime[]}|undefined,rows=said?.left_out;
    return [...(rows?.length?[leftOutList(ctx,rows)]:[]),...repeatedNote(said?.repeated_times,false)];};
  const leftOutOf=(error:unknown)=>error instanceof ApiError?leftOut(error.details):[];
  const refusalNote=(error:unknown)=>{const rows=error instanceof ApiError?(error.details as {left_out?:LeftOut[]}|undefined)?.left_out:undefined;
    return note(rows?.length?`No sessions can be ${rows.some(r=>r.series_id)?'added':'copied'}.`:(error as Error).message,'error',error);};
  // RUL-E04: a refusal names who to leave out (details.people, in the server's order). PERSON_UNAVAILABLE: only the fill
  // panel's reason can admit them, and this form has none. EDIT_INVALID: no reason can.
  const saveWithout=(error:unknown)=>{const code=without&&error instanceof ApiError?error.code:'',ids=['PERSON_UNAVAILABLE','EDIT_INVALID'].includes(code)?(((error as ApiError).details as {people?:string[]}|undefined)?.people||[]):[];
    return ids.length?[button(`Save without ${namesWords(ids.map(id=>fullNameOf(personById(id))))}`,()=>without!(ids,code==='PERSON_UNAVAILABLE'),'secondary small')]:[];};
  const invalidate=()=>{
    if(reopen)return;
    epoch++;refused='';
    const wasCalculating=!!activePreviewSignal;abortPreview();
    if(session?.problem()){
      captured='';fingerprint='';capturedPreview=null;
      showProblem();
    }else if(captured){captured='';fingerprint='';capturedPreview=null;paint(note('Values changed. Recalculate draft impact.','warning'));}
    else if(wasCalculating)paint(note('Values changed during calculation. Recalculate the draft impact.','warning'));
    else if(output.querySelector('.notice.error,.preview-unavailable'))paint();
  };
  for(const type of ['input','change'])form.addEventListener(type,e=>{if(!left.has(e)&&!reasonOnly(e))invalidate();});
  form.addEventListener('credentials-changed',invalidate);
  form.addEventListener('supervisors-stale',invalidate);
  // A fresh choice permits a manual retry of the identical proposal.
  form.addEventListener('supervisor-edited',()=>{
    if(supervisorRefusal){supervisorRefusal.edited=true;invalidate();}
  });
  // Inspecting another row can retire a displayed result, never a dispatched proposal's refusal.
  for(const event of ['supervisor-inspected','supervisor-check-failed'])
    form.addEventListener(event,()=>{if(captured&&!saving)invalidate();});
  // Live mode: recalculate a moment after each change while the form is valid. Still nothing is saved.
  let soon=()=>{};
  if(auto){let timer=0;cancelLive=()=>{window.clearTimeout(timer);timer=0;};
    const check=async()=>{
      // The button was pressed meanwhile, and the result shown is of exactly these values.
      if(captured){const was=epoch,now=await readForCheck().then(same,()=>'');if(was!==epoch||running||now===captured)return;}
      if(saving||!form.isConnected||ready&&!ready()||!probeValidity(form))return;
      if(supervisorRefusal){
        // Only a different, ready proposal may resume automatic calculation.
        const started=epoch,previous=supervisorRefusal;
        const value=await Promise.resolve().then(()=>read()).catch(()=>null);
        if(!value||started!==epoch||previous!==supervisorRefusal||saving||running||!form.isConnected)return;
        const body=JSON.stringify(value);
        if(body===previous.body)return;
        // Pass this exact preflight through. The response still has to match a fresh read.
        await calc({value,body});
        return;
      }
      // A run of earlier values can still be on its way (a slow clock-time lookup): these are checked once it has ended, if
      // they can be by then and no later pause does it. Its spinner can still show, with the button disabled.
      if(running){if(checking!==epoch)void running.then(()=>{if(!timer)void check();});}
      else if(calculate.disabled)void calc();
      else calculate.click();
    };
    soon=()=>{wanted=true;cancelLive();timer=window.setTimeout(()=>{timer=0;void check();},900);};
    onEdit(soon);
    form.addEventListener('supervisors-ready',()=>{if(!running&&!saving&&!captured&&(wanted||!rechecking))soon();});
    form.addEventListener('rota-form-restored',()=>{if(!running&&!saving&&!captured&&(rechecking||wanted))soon();});window.setTimeout(soon,50);}
  if(first)window.setTimeout(()=>void calc(),50);
  // participants-changed: a participant added or removed, or a people list that finished loading (a retry too). Only a
  // change to what would be sent counts: a list that loaded and changed nothing keeps the preview, refusal or validation
  // error shown or on its way (a run in flight reads the form again before it shows anything). Anything else checks again.
  form.addEventListener('participants-changed',async event=>{
    // The picker emits change itself if a list redraw changes a selection.
    const listSettled=(event as CustomEvent<{listSettled:boolean}>).detail?.listSettled;
    if(!listSettled)edited();
    // A queued direct save needs no new preview. Adding or removing a row still invalidates it, even if the row is incomplete.
    if(saving){
      if(!listSettled)invalidate();
      return;
    }
    const was=epoch;if(running)await running.catch(()=>{});
    if(saving||was!==epoch||running)return;
    // With no result to compare, an async read could finish after Save and cancel that newer request.
    if(!captured&&!refused){if(probeValidity(form)){invalidate();soon();}return;}
    const now=await Promise.resolve().then(()=>read()).then(same,()=>'');
    if(saving||was!==epoch||running||(now?now===captured||now===refused:!captured&&!refused))return;
    invalidate();soon();});
  /** Without an answer the save may be stored: only its receipt says so, and it is never followed by a second sending. */
  const keepRecovery=(error:unknown,submitted:number)=>{
    if(!session||!(error instanceof UnconfirmedSave))return;
    mayBeStored=error;if(submitted!==edits)return;
    // “Not saved yet” is no longer known. Keep the original fingerprint only for a same-key retry.
    recovery=error;captured='';fingerprint='';capturedPreview=null;paint();showProblem();
  };
  // The rota moved on: check these values at its version as it is now, and save once more by itself only when that check says
  // what the person saw before (`before`), or finds nothing. A session form has compared its own sessions already
  // (session.follow), and `value` carries the version it found them unchanged at.
  const reconcileStaleDraft=async(value:Command,before:PreviewSnapshot|null,started:number,submitted=edits):Promise<Row>=>{
    // The retry is for the values that were sent. Once they are edited it stops: they save when the person presses again.
    const stillAsked=()=>{if(session?submitted!==edits:started!==epoch)throw new Error(EDITED_MEANWHILE);};
    const seen=!!before;
    const reconcileSignal=latestSignal(reconcileSlot);
    const hostDialog=typeof form.closest==='function'?form.closest('dialog'):null;
    const onDialogClose=()=>abortSlot(reconcileSlot,reconcileSignal);
    hostDialog?.addEventListener('close',onDialogClose,{once:true});
    try{
      const freshW=session?{id:String(value.payload?.workspace_id),revision:Number(value.expected_revision)} as Row:await draftNow(value);
      stillAsked();
      const freshCmd:Command={...value,expected_revision:freshW.revision};
      const preview=await request<Row>('/api/planner/preview',{method:'POST',question:true,body:JSON.stringify(checked(freshCmd)),signal:reconcileSignal})
        .catch(error=>{throw sessionRefusal(error,freshCmd.kind,freshCmd.payload,true,!!session&&!!form.querySelector('.supervisor-options'));});
      stillAsked();
      const freshSnap=snapshotPreview(preview,session?.sessions());
      // A review at a revision that has moved on again is made anew, never carried over.
      const maybeSaved=!session&&mayLackOwnSave(freshW.id,value.expected_revision??0),second=twinNote();
      const unseen=!seen&&freshW.revision!==value.expected_revision?unseenHarm(value):'';
      const changed=maybeSaved||!!unseen||second.length>0||checkedAt!==undefined&&value.expected_revision===checkedAt||(session
        // Its own sessions were compared already. Whatever is new waits for a press, except what certainly belongs to others.
        ?!!before&&before.changes!==freshSnap.changes||freshSnap.concerns.some(f=>!before?.concerns.includes(f))
        :before
        ?!samePreview(before,freshSnap)
        :(!freshSnap.valid||freshSnap.errorCount>0||freshSnap.warningCount>0||freshSnap.findings.length>0));
      if(changed){
        // What is drawn now is the check of these values at this revision: the next Save is for exactly that.
        if(!session)checkedAt=freshW.revision;
        captured=same(freshCmd);fingerprint=preview.source_fingerprint;capturedPreview=freshSnap;
        lay(false,[...(second.length?second:[
          note(maybeSaved
            ?'The rota changed, and an earlier save of yours could not be confirmed: it may be in the rota already. Look at the rota first, then save again only if it is missing.'
            :unseen
            ?unseen
            :seen
            ?'The rota changed while you were working and the draft impact no longer matches what you reviewed. Nothing was saved. Review the updated impact and try saving again.'
            :'The rota changed while you were working and this edit now has new checks to review. Nothing was saved. Review the updated impact and try saving again.','warning')]),
          ...leftOut(preview),
          ...showChange(freshCmd.kind,preview.impact.changes,before
            // What was not in the check they saw is why this waits: it leads, whoever's session it is on.
            ?sinceSeen(preview.validation.findings||[],preview.impact.changes,(was=>(f:Row)=>!was.has(findingSignature(f)))(new Set(before.findings)))
            :effectOf(freshW.id,freshW.revision,preview.validation,preview.impact.changes))]);
        reviewed={values:valuesOf(freshCmd),preview:freshSnap};rechecking=false;session?.asked();
        void Promise.resolve().then(()=>ctx.refresh()).catch(()=>{});
        throw new Error('');
      }
      if(session)retryAttempt={body:JSON.stringify(freshCmd),fingerprint:preview.source_fingerprint};
      const afterRenewal=renewalCheck();
      return await ownErrors(()=>command(freshCmd.kind,freshCmd.payload,freshCmd.target_id??undefined,freshW.revision,preview.source_fingerprint,
        session?()=>submitted===edits&&session.valid()&&!session.behind():undefined))
        .catch(error=>{if(session)keepRecovery(error,submitted);else noteOutcome(error,JSON.stringify(freshCmd));throw afterRenewal(error);});
    }catch(reconcileError){
      if(reconcileError instanceof Error&&reconcileError.message==='')throw reconcileError;
      const closed=reconcileError instanceof UnavailableChange?reconcileError.message:rotaClosed(reconcileError);
      if(closed){if(session)throw new Error(session.requireReopen(closed));stopForReopen(closed);throw new Error('');}
      if(session&&reconcileError instanceof ApiError&&!isStaleDraftError(reconcileError)&&checkAccess(reconcileError,JSON.stringify(value)))throw reconcileError;
      if(reconcileError instanceof ApiError&&reconcileError.status>=400&&reconcileError.status<500){
        stillAsked();
        if(reconcileError.status===409&&['STALE_REVISION','STALE_PREVIEW','STALE_INPUTS'].includes(reconcileError.code)){
          void Promise.resolve().then(()=>ctx.refresh()).catch(()=>{});
          throw new Error('The rota changed again while retrying, so nothing was saved. Look at the impact above, then save again.');
        }
        const findings:Row[]=((reconcileError.details as {findings?:Row[]}|undefined)?.findings||[]).filter(f=>f.severity==='error');
        paint(note(reconcileError.message,'error',reconcileError),
          ...(findings.length?[previewFindings(ctx,findings,['draft.swap','draft.move'].includes(value.kind))]:[]));
        void Promise.resolve().then(()=>ctx.refresh()).catch(()=>{});
        throw new Error('');
      }
      throw reconcileError;
    }finally{
      hostDialog?.removeEventListener('close',onDialogClose);
    }
  };
  draftImpactSection(form,calculate,output);
  return async()=>{
    // D-077: a draft edit saves on one press. The preview is optional: the server refuses what it will not admit, keeps
    // the rest as findings that block submission, and the edit is undoable. A preview on screen for exactly these values
    // sends its fingerprint (what you saw is what you save); otherwise none. Live recalculation does not start meanwhile.
    if(inFlightSave)return inFlightSave;
    saving=true;
    if(activePreviewSignal&&!captured)paint();
    abortPreview();
    let started=epoch;
    session?.asked();
    const held=recovery;
    if(session?.problem()&&held){
      const current=()=>held===recovery&&session.canCheckReceipt();
      inFlightSave=held.checkReceipt(current).then(result=>{
        if(!result){
          if(!current())throw held;
          throw new ApiError(held.code,`Couldn’t confirm whether it saved. Check the rota for your change before reopening ${reopenTarget}.`,held.status);
        }
        recovery=undefined;retryAttempt=null;
        return result;
      }).finally(()=>{saving=false;inFlightSave=null;});
      return inFlightSave;
    }
    const submitted=edits,followed=follows;
    inFlightSave=Promise.resolve().then(()=>read()).then(async asRead=>{
      // The form followed the rota while it was read: the values are the ones pressed, unless they were edited.
      if(session&&follows!==followed&&edits===submitted)started=epoch;
      const atNow=atRevision(asRead),value=started===epoch&&!!fingerprint&&same(atNow)===captured?atNow:asRead;
      const unchanged=session?()=>started===epoch&&session.valid()&&!session.behind():undefined;
      session?.pin(value.expected_revision??undefined);
      const now=JSON.stringify(value);
      await settleUnanswered(now);
      stillRefused(same(value));const ended=endedSupervisor?.();
      // An unchanged retry after an unanswered or failed (5xx, network) attempt sends that attempt's fingerprint, even
      // when the preview since then is gone or newer: the fingerprint is part of the command, so the same values give
      // the same command and api.ts reuses its Idempotency-Key. If the first attempt was in fact saved, the server then
      // answers with that save's receipt instead of refusing a changed reuse of the key (IDEMPOTENCY_CONFLICT) or
      // saving twice. A refusal (4xx) or a change of values ends the attempt, and the next save sends the preview now
      // on screen (#3846).
      const sameRetry=retryAttempt?.body===now?retryAttempt:null;
      const seen=!running&&started===epoch&&!!fingerprint&&same(value)===captured;
      // The rota moved on and its new check is not on screen: it comes before the save, and only a new finding waits for a press.
      const before=(of:Command)=>reviewed?.values===valuesOf(of)?reviewed.preview:null;
      const turn=savingTurn?.(form,value)||null;
      if(session&&rechecking&&!seen&&!sameRetry&&!turn?.waits)return await reconcileStaleDraft(value,before(value),started,submitted);
      const saveFingerprint=sameRetry?sameRetry.fingerprint:(seen?fingerprint:undefined);
      if(!sameRetry)recovery=undefined;
      retryAttempt={body:now,fingerprint:saveFingerprint};
      form.dispatchEvent(new CustomEvent('rota-form-sending',{detail:value}));
      const afterOwn=turn?()=>edits===submitted&&(!session||session.valid())&&turn.still():undefined;
      const afterRenewal=renewalCheck();
      const reply:Row=await command(value.kind,value.payload,value.target_id??undefined,value.expected_revision??undefined,saveFingerprint,unchanged,afterOwn,turn?.wait).catch(async error=>{
        if(error instanceof ApiError&&error.code==='HELD_BACK')throw error;
        if(error instanceof ApiError&&error.status>0&&error.status<500){retryAttempt=null;recovery=undefined;}
        if(!session){
          noteOutcome(error,now);
          const renewed=afterRenewal(error);if(renewed!==error)throw renewed;
        }
        if(error instanceof UnconfirmedSave){keepRecovery(error,submitted);throw error;}
        // Refused because the rota moved on, or never sent because it did while the save waited its turn: nothing is stored.
        if(session&&session.valid()&&error instanceof ApiError&&(isStaleDraftError(error)&&error.status===409||error.code==='PAGE_LEFT'&&!!error.message&&session.behind())){
          if(submitted!==edits)throw new Error(EDITED_MEANWHILE);
          await session.follow(true);
          if(session.problem()||session.waiting()){
            if(session.problem())disabledWhy(holdAfterPress(calculate,()=>true),session.problem(),[],undefined,true);
            throw new Error(session.problem()||session.waiting());
          }
          const next=await read();started=epoch;
          return await reconcileStaleDraft(next,before(next),started,submitted);
        }
        const say=await changeable(error,now,ended);
        if(say){
          unchecked=true;holdSubmit('');
          if(started!==epoch){soon();throw new Error('The earlier changes were not saved.');}
          paint(note(say(),'error'));refused=same(value);output.scrollIntoView({block:'nearest'});throw new Error('');
        }
        const closed=session?'':error instanceof UnavailableChange?error.message:rotaClosed(error);
        if(closed){stopForReopen(closed);throw new Error('');}
        // No change of the values makes it a draft again: the session form and Move hold Save too, until they are reopened.
        if(session&&draftEnded(error))session.requireReopen(NOT_DRAFT);
        const conflict=session?.conflict(error,saveFingerprint);
        if(conflict){
          if(session?.problem())disabledWhy(holdAfterPress(calculate,()=>true),conflict,[],undefined,true);
          throw new Error(conflict);
        }
        if(movedOn(error)&&typeof value.payload?.workspace_id==='string')return await reconcileStaleDraft(value,seen?capturedPreview:null,started);
        if(started===epoch&&(!session||session.valid()))checkAccess(error,now);
        if(session?.problem())throw new Error(session.problem());
        // Said where a preview says it, with what was left out or who to save without; an empty message: the form adds no second copy.
        const next=[...leftOutOf(error),...saveWithout(error)];if(!next.length)throw error;
        paint(refusalNote(error),...next);refused=same(value);output.scrollIntoView({block:'nearest'});throw new Error('');});
      retryAttempt=null;recovery=undefined;
      return reply;
    }).finally(()=>{saving=false;inFlightSave=null;})
      // A newer version heard while this save was on its way, which was not its own.
      .catch(error=>{session?.moved();if(session?.mode!=='move')showProblem();throw error;});
    return inFlightSave;
  };
}
