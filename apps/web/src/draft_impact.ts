import {reportError,probeValidity,validationSummary,el,button,note,table,dateUnits,formatDate,formatTime,labelOf,namesWords} from './dom.js';
import {LEVEL_WORDS} from './issue_marker.js';
import {fullNameOf} from './person_label.js';
import {request,command,ApiError} from './api.js';
import type {Command} from './generated.js';
import type {Context} from './forms.js';
import type {Row} from './types.js';
import {findingNumbers,mandatoryFindingsRemain} from './findings.js';
import {missingSetup} from './setup_guide.js';

// ponytail: the engine's overlap finding ends with the rota's next step (validation.py TIME_OVERLAP), matched as text;
// once a finding carries its next step apart, drop this.
const CANCEL_STEP=/; cancel one occurrence$/;
/** `exchange`: a refused exchange changed nothing, so an overlap's "cancel one occurrence" is no next step there. */
export function previewFindings(ctx:Context,findings:Row[],shiftIds:string[],exchange=false){
  const relevant=findings.filter(f=>shiftIds.includes(f.shift_id)),other=findings.filter(f=>!shiftIds.includes(f.shift_id));
  const rows=(items:Row[])=>table(['Person','When','Issue'],items.map(f=>[
    f.person_id?fullNameOf(ctx.catalogues.people.find(p=>p.id===f.person_id)):'Rota',
    f.start?dateUnits([formatDate(f.start,ctx.me.organisation.timezone)+' '+formatTime(f.start,ctx.me.organisation.timezone)]):'Period rule',
    (f.severity==='error'?LEVEL_WORDS.must:LEVEL_WORDS.could)+': '+[exchange&&f.code==='TIME_OVERLAP'?String(f.message).replace(CANCEL_STEP,''):f.message,findingNumbers(f)].filter(Boolean).join(' · ')]));
  // Both shown under their own heading: the checks on the sessions changed first, then the rest of the rota's.
  return el('div',{},relevant.length?el('section',{class:'preview-findings'},el('h4',{},`Checks for changed sessions · ${relevant.length}`),rows(relevant)):null,
    other.length?el('section',{class:'preview-findings'},el('h4',{},`Other rota checks · ${other.length}`),rows(other)):null);
}

/** Preview summary banner for single-session (`prompt=true`) and bulk (`prompt=false`) draft changes. */
export function draftImpactSummary(counts:{added:number;removed:number;changed:number},errorCount:number,prompt=true):string{
  const changes=`${counts.added} added, ${counts.removed} removed, ${counts.changed} changed`;
  const remaining=mandatoryFindingsRemain(errorCount);
  return prompt
    ?`Not saved yet: review what this changes, then Save. ${changes}; ${remaining}.`
    :`Not saved yet. ${changes}. ${remaining}.`;
}

/** Plain wording when the read-only preview fails (busy, timeout, network): never conflated with a failed save. */
export function previewUnavailableWords(message?:string):string{
  const detail=String(message||'').trim();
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
export function refreshAfterDraftSave(form:HTMLFormElement,ctx:Context){
  refreshAfterSave(form,ctx,'Draft saved. Could not refresh the rota. ');
}

/** The server executes the same mutation inside a rolled-back savepoint.
 * Async local-time resolution and form changes must finish before a preview
 * becomes applicable. A failed mutation retains api.ts's exact retry receipt.
 */
/** `focus`: the sessions this change touches, whose checks lead a refusal (H-03). `without`: the form takes these people
 *  out and saves (the session editor, after PERSON_UNAVAILABLE). */
export function draftImpact(form:HTMLFormElement,ctx:Context,read:()=>Command|Promise<Command>,live=false,focus:()=>string[]=()=>[],without?:(people:string[])=>void,ready?:()=>boolean){
  refreshAfterDraftSave(form,ctx);
  const output=el('div',{class:'span-2','aria-live':'polite'});
  let captured='',fingerprint='',epoch=0,running:Promise<void>|null=null,saving=false;
  let stopPreview:AbortController|null=null,cancelLive=()=>{};
  let inFlightSave:Promise<Row>|null=null,retryAttempt:{body:string;fingerprint:string|undefined}|null=null;
  const abortPreview=()=>{cancelLive();if(stopPreview){stopPreview.abort();stopPreview=null;}};
  // H-03: the values the server refused (a swap that would double-book someone). Asking again gives the same answer, so
  // Save sends nothing and brings the refusal already shown back into view, said again to a screen reader (the same alert,
  // inserted anew), never a second copy (an empty message: the form adds none). Changed values clear it.
  let refused='';
  const stillRefused=(now:string)=>{if(refused!==now)return;
    const said=output.querySelector('[role=alert]');if(said)output.prepend(said);
    output.scrollIntoView({block:'nearest'});throw new Error('');};
  const describe=(row:Row|null)=>{
    if(!row)return 'None';
    const zone=ctx.me.organisation.timezone;
    const names=row.participants.map((p:Row)=>fullNameOf(ctx.catalogues.people.find(person=>person.id===p.person_id))+(p.segments?.length?' [presence '+p.segments.map((part:Row)=>formatTime(part.start,zone)+'–'+formatTime(part.end,zone)).join('; ')+']':'')).join(', ')||'Unassigned';
    const location=labelOf(ctx.catalogues.locations.find(item=>item.id===row.location_id));
    return `${formatDate(row.start,zone)} ${formatTime(row.start,zone)} → ${formatDate(row.end,zone)} ${formatTime(row.end,zone)} · ${location} · ${names}${row.cancelled?' · Closed':''}${row.locked?' · Locked':''}`;
  };
  // One calculation at a time: asking again while one runs queues one more run after it (overlapping runs could
  // leave the form with no usable result).
  let again=false;
  const calc=()=>{
    if(saving||!form.isConnected)return running||Promise.resolve();
    if(running){again=true;return running;}
    running=(async()=>{do{again=false;await run();}while(again&&!saving&&form.isConnected);})().finally(()=>{running=null;});
    return running;};
  const calculate=button('Calculate draft impact',calc,'secondary');
  async function run(){
    if(saving||!form.isConnected)return;
    if(!form.reportValidity()){const summary=validationSummary(form);if(summary)output.replaceChildren(note(summary,'error'));return;}
    captured='';fingerprint='';refused='';const started=epoch;let body='';
    const stop=new AbortController();stopPreview=stop;
    const obsolete=()=>stop.signal.aborted||saving||!form.isConnected||started!==epoch;
    output.replaceChildren(note('Calculating from current server inputs. Nothing has been saved.'));
    try{
      const value=await read();body=JSON.stringify(value);
      if(obsolete())return;
      const result=await request<Row>('/api/planner/preview',{method:'POST',question:true,body,signal:stop.signal});
      if(obsolete())return;
      const current=JSON.stringify(await read());
      if(obsolete())return;
      if(current!==body){output.replaceChildren(note('Values changed during calculation. Recalculate the draft impact.','warning'));return;}
      captured=body;fingerprint=result.source_fingerprint;
      form.dispatchEvent(new Event('impact-calculated'));
      // A preview is neutral (never success green): nothing is saved until Save.
      output.replaceChildren(note(draftImpactSummary(result.impact.counts,result.validation.error_count),result.validation.valid?'info':'warning'),
        table(['Change','Before','After','Changed fields'],result.impact.changes.map((r:Row)=>[r.kind,describe(r.before),describe(r.after),r.fields.join(', ')||'Whole session'])));
      if(result.validation.findings.length)output.append(previewFindings(ctx,result.validation.findings,result.impact.changes.flatMap((r:Row)=>[r.before_id,r.after_id].filter(Boolean))));
    }catch(error){
      // Discard aborted, superseded, or post-save preview errors so a late preview never overwrites newer state.
      if(obsolete()||(error instanceof ApiError&&error.code==='PAGE_LEFT'))return;
      // Busy, timeout, 5xx or network preview failures never block Save and never look like a failed save.
      if(transientPreview(error)){
        const warn=note(previewUnavailableWords((error as Error).message),'warning');
        warn.classList.add('preview-unavailable');
        output.replaceChildren(warn);
        return;
      }
      // A refusal (4xx) of these values: said with the checks on the sessions changed first, the first one in the lead.
      // For the values still in the form (a stray input event during the read is no change), as a preview's result is.
      const said=error instanceof ApiError&&error.status>=400&&error.status<500&&!!body&&JSON.stringify(await Promise.resolve(read()).catch(()=>null))===body;
      if(obsolete())return;
      const findings:Row[]=said?((error.details as {findings?:Row[]}|undefined)?.findings||[]).filter(f=>f.severity==='error'):[];
      // A clash is kept on either of its two sessions: one on the other session counts too (detail.overlap).
      // D65: a refusal sends only the findings the change introduced (no detail.overlap): when none names a changed session
      // itself (the clash sits on the other duty of the person moved), they are still the change's own checks.
      const ids=focus(),near=findings.filter(f=>ids.includes(f.shift_id)||ids.includes(f.detail?.overlap?.other_shift_id)),touching=near.length?near:findings;
      if(said)refused=body;
      // The server's refusal as sent (it names the blocker first); who and when are in the checks under it.
      const missing=error instanceof ApiError&&error.code==='SERVICE_REQUIRED'&&!form.querySelector('.missing-setup')?missingSetup(ctx,'services'):null;
      output.replaceChildren(note((error as Error).message,'error',error),...(missing?[missing]:[]),...saveWithout(error),...(touching.length?[previewFindings(ctx,touching,touching.map(f=>f.shift_id),['draft.swap','draft.move'].includes(JSON.parse(body).kind))]:[]));
    }finally{if(stopPreview===stop)stopPreview=null;}
  }
  // RUL-E04: PERSON_UNAVAILABLE names who only the fill panel's reason can admit (details.people, in the server's order);
  // this form has no reason, so it offers to save without them.
  const saveWithout=(error:unknown)=>{const ids=without&&error instanceof ApiError&&error.code==='PERSON_UNAVAILABLE'?((error.details as {people?:string[]}|undefined)?.people||[]):[];
    return ids.length?[button(`Save without ${namesWords(ids.map(id=>fullNameOf(ctx.catalogues.people.find(p=>p.id===id))))}`,()=>without!(ids),'secondary small')]:[];};
  const invalidate=()=>{
    epoch++;refused='';
    const wasCalculating=!!stopPreview;abortPreview();
    if(captured){captured='';fingerprint='';output.replaceChildren(note('Values changed. Recalculate draft impact.','warning'));}
    else if(wasCalculating)output.replaceChildren(note('Values changed during calculation. Recalculate the draft impact.','warning'));
    else if(output.querySelector('.notice.error,.preview-unavailable'))output.replaceChildren();
  };
  form.addEventListener('input',invalidate);form.addEventListener('change',invalidate);
  // Live mode: recalculate a moment after each change while the form is valid. Still nothing is saved.
  let soon=()=>{};
  if(live){let timer=0;cancelLive=()=>{window.clearTimeout(timer);timer=0;};soon=()=>{cancelLive();timer=window.setTimeout(()=>{if(!saving&&form.isConnected&&!calculate.disabled&&(!ready||ready())&&probeValidity(form))calculate.click();},900);};
    form.addEventListener('input',soon);form.addEventListener('change',soon);window.setTimeout(soon,50);}
  // participants-changed: a participant added or removed, or a people list that finished loading (a retry too). Only a
  // change to what would be sent counts: a list that loaded and changed nothing keeps the preview, refusal or validation
  // error shown or on its way (a run in flight reads the form again before it shows anything). Anything else checks again.
  form.addEventListener('participants-changed',async()=>{
    const was=epoch;if(running)await running.catch(()=>{});
    if(was!==epoch||running||(!captured&&!refused&&!probeValidity(form)))return;
    const now=await Promise.resolve().then(read).then(value=>JSON.stringify(value),()=>'');
    if(was!==epoch||running||(now?now===captured||now===refused:!captured&&!refused))return;
    invalidate();soon();});
  form.append(el('section',{class:'span-2 form-section'},el('h3',{},'What this changes'),calculate,output));
  return async()=>{
    // D-077: a draft edit saves on one press. The preview is optional: the server refuses what it will not admit, keeps
    // the rest as findings that block submission, and the edit is undoable. A preview on screen for exactly these values
    // sends its fingerprint (what you saw is what you save); otherwise none. Live recalculation does not start meanwhile.
    if(inFlightSave)return inFlightSave;
    saving=true;
    if(stopPreview&&!captured)output.replaceChildren();
    abortPreview();
    const started=epoch;
    inFlightSave=Promise.resolve().then(read).then(async value=>{
      const now=JSON.stringify(value);stillRefused(now);
      // An unchanged retry after an unanswered or failed (5xx, network) attempt sends that attempt's fingerprint, even
      // when the preview since then is gone or newer: the fingerprint is part of the command, so the same values give
      // the same command and api.ts reuses its Idempotency-Key. If the first attempt was in fact saved, the server then
      // answers with that save's receipt instead of refusing a changed reuse of the key (IDEMPOTENCY_CONFLICT) or
      // saving twice. A refusal (4xx) or a change of values ends the attempt, and the next save sends the preview now
      // on screen (#3846).
      const sameRetry=retryAttempt?.body===now?retryAttempt:null;
      const seen=!running&&started===epoch&&!!fingerprint&&now===captured;
      const saveFingerprint=sameRetry?sameRetry.fingerprint:(seen?fingerprint:undefined);
      retryAttempt={body:now,fingerprint:saveFingerprint};
      const reply:Row=await command(value.kind,value.payload,value.target_id??undefined,value.expected_revision??undefined,saveFingerprint).catch(error=>{
        if(error instanceof ApiError&&error.status>0&&error.status<500)retryAttempt=null;
        // Said where a preview says it, with who to save without; an empty message: the form adds no second copy.
        const who=saveWithout(error);if(!who.length)throw error;
        output.replaceChildren(note((error as Error).message,'error',error),...who);refused=now;output.scrollIntoView({block:'nearest'});throw new Error('');});
      retryAttempt=null;
      return reply;
    }).finally(()=>{saving=false;inFlightSave=null;});
    return inFlightSave;
  };
}
