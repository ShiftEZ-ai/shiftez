import {probeValidity,el,button,iconButton,popover,note,notify,table,plural,formatDate,formatTime,departmentTimeZone,area,formDialog,armed} from './dom.js';
import {dateEffects,hasDateEffects,validDateEffects} from './date_effects.js';
import {ApiError,request,command} from './api.js';
import {REASON_LIMITS,type Command,type CatalogueConflictDetails,type TimelineConflict} from './generated.js';
import {routeHash} from './routes.js';
import {busyAs} from './loading.js';
import {CHECK_AGAIN} from './rule_check_api.js';
import {completeDateEntries} from './date_set_entries.js';
import {dockPanel} from './side_panel.js';
import type {Row} from './types.js';

export type Impact={count?:number;sessions?:Row[]};
export type Impacts={published_impact?:Impact;draft_impact?:Impact;cover_limited?:boolean};
type SavedConfiguration=CatalogueConflictDetails & Row & Impacts & {staffing_proposal?:unknown;message?:string};
type PreviewBinding={source_fingerprint:string};
const INCOMPLETE_DATE_CHECK='The date check was incomplete. Check again before saving.';

function completeFindingChanges(i:Row){
  // finding_index expands grouped children, collapses duplicate outcomes and excludes re-citations
  // from the change lists. Compare their own counts, never the difference of visible totals.
  const indexed=i.introduced_count!==undefined||i.resolved_count!==undefined;
  if(indexed&&(i.introduced_count!==i.introduced.length||i.resolved_count!==i.resolved.length))return false;
  const report=i.proposed_validation;
  if(report&&(report.error_count!==i.after_error_count||report.warning_count!==i.after_warning_count))return false;
  const explained=(from:'before'|'after',to:'before'|'after',changes:Row[])=>{
    const errors=i[from+'_error_count'],warnings=i[from+'_warning_count'];
    const nextErrors=i[to+'_error_count'],nextWarnings=i[to+'_warning_count'];
    const has=(severity:string)=>changes.some(f=>f.severity===severity);
    if(!nextErrors&&(has('error')||!nextWarnings&&has('warning')))return false;
    // A warning can be grouped under an existing mandatory conflict. Without indexed counts
    // (older servers), require direct evidence of any increase in the corresponding list.
    return (nextErrors<=errors||has('error')||indexed&&errors>0)&&
      (nextWarnings<=warnings||has('warning')||indexed&&(errors>0||warnings>0));
  };
  return explained('before','after',i.introduced)&&explained('after','before',i.resolved);
}

function completeDatePreview(result:Row,c:Command){
  const count=(n:number)=>Number.isSafeInteger(n)&&n>=0;
  const findings=(list:unknown)=>Array.isArray(list)&&list.every(f=>typeof f?.message==='string'&&!!f.message.trim()&&
    (f.severity==='error'||f.severity==='warning'||f.severity==='info'));
  const proposed=result?.proposed;
  const copying=c.kind==='date_set.copy_next_year';
  if(copying){
    const source=result?.copy_source;
    if(!c.target_id||source?.id!==c.target_id||source.revision!==c.expected_revision||source.year!==c.payload?.year||
       proposed?.id===c.target_id||proposed?.active!==true||typeof proposed.name!=='string'||!proposed.name||
       (c.payload?.name&&proposed.name!==c.payload.name))return false;
  }
  return result?.preview===true&&result.committed===false&&result.contract==='catalogue-impact-v1'&&
    typeof result.source_fingerprint==='string'&&/^[a-f0-9]{64}$/.test(result.source_fingerprint)&&
    result.partial===false&&count(result.workspace_count)&&count(result.session_count)&&
    typeof proposed?.id==='string'&&!!proposed.id&&completeDateEntries(proposed.entries,copying)&&
    (copying||c.kind==='catalogue.create'?result.before===null&&proposed.revision===1:
      !!c.target_id&&result.before?.id===c.target_id&&result.before.revision===c.expected_revision&&
      proposed.id===c.target_id&&proposed.revision===result.before.revision+1)&&
    Array.isArray(result.impacts)&&result.impacts.length<=result.workspace_count&&result.impacts.every((i:Row)=>
      typeof i?.workspace_id==='string'&&typeof i.name==='string'&&typeof i.status==='string'&&
      [i.before_error_count,i.after_error_count,i.before_warning_count,i.after_warning_count].every(count)&&
      findings(i.introduced)&&findings(i.resolved)&&completeFindingChanges(i)&&validDateEffects(i));
}

export function coverLines(r:Impacts, zone=departmentTimeZone(), committed=false){
  // SW-24: name the person once and show each duty and its time. Extra rows open in place.
  const part=(g:Impact|undefined,one:string,many:string,draft=false)=>{const list=g?.sessions||[],n=Number(g?.count||list.length);if(!n)return [];
    const who=new Set(list.map(x=>x.person).filter(Boolean)),only=who.size===1?[...who][0]:'';
    const items=list.map((x,i)=>el('li',{hidden:i>=10},[draft?x.rota_name:'',only?'':x.person,x.type,x.start?`${formatDate(String(x.start),zone)} ${formatTime(String(x.start),zone)}`:''].filter(Boolean).join(' · ')));
    const rest=el('li',{class:'muted'}),more=list.length>10?button(`Show ${list.length-10} more`,()=>{items.forEach(x=>{x.hidden=false;});more!.parentElement!.remove();},'link-button'):null;
    if(more)rest.append(more);
    else if(n>list.length)rest.append(button(`Open schedule (${n})`,()=>{location.hash=routeHash('schedule');},'link-button'));
    return [note(`${only?only+'’s ':''}${plural(n,one,many)} ${committed?'affected.':'would need cover:'}`,'warning'),el('ul',{class:'impact-list'},...items,...(rest.childNodes.length?[rest]:[]))];};
  const lines=[...part(r.published_impact,'published duty','published duties'),...part(r.draft_impact,'duty in a draft','duties in drafts',true)];
  // SW3-D-27: nothing affected is said too (an empty preview read as not worked out).
  if(r.cover_limited)return [...lines,note('This preview can only show duties on your schedule.','info')];
  return lines.length?lines:[note('No duties need cover.','info')];
}

/** Format a credential save's published-impact notice (shared by grant.create, grant.revoke, grant.update_dates,
 *  eligibility.end and eligibility.update_dates). */
export function publishedImpactDetails(message:string,result?:Impacts,kind:'grant'|'eligibility'='grant'){
  const list=result?.published_impact?.sessions||[],hit=Number(result?.published_impact?.count||list.length||0);
  const duties=plural(hit,'published duty','published duties');
  const impact=kind==='grant'?`${duties} affected.`:`${duties} now need${hit===1?'s':''} cover.`;
  return {hit,text:hit?`${message} ${impact} The coordinators are told.`:message,tone:(hit?'warning':'success') as 'warning'|'success',
    hasPanel:kind==='grant'&&list.length>0};
}
/** Announce a credential change and, for grants with affected published duties, offer the shared docked panel. */
export function notifyPublishedImpact(message:string,result?:Impacts,kind:'grant'|'eligibility'='grant',zone=departmentTimeZone()){
  const {text,tone,hasPanel}=publishedImpactDetails(message,result,kind);
  const next=hasPanel&&result?{label:'View affected duties',run:(trigger:HTMLButtonElement)=>dockPanel({key:'affected-duties',
    trigger:new WeakRef(trigger),title:'Affected published duties',
    build:({body})=>{body.append(...coverLines(result,zone,true));}})}:undefined;
  notify(text,tone,undefined,undefined,next,{undoOnWarning:true});
}

export function coverConfirmation(title:string,description:string,label:string,read:(reason:string)=>Command,onSaved:(result:Row&Impacts)=>void|Promise<void>,
  options:{requireReason?:boolean;armed?:boolean;verb?:string;intro?:Node;ready?:()=>Promise<unknown>}={}){
  const requireReason=options.requireReason!==false;
  const d=formDialog(title,description,form=>{
    if(options.intro)form.append(options.intro);
    const reason=area('Reason','');reason.input.maxLength=REASON_LIMITS.max;
    if(requireReason){reason.input.required=true;reason.input.minLength=REASON_LIMITS.min;}
    else reason.input.placeholder='Optional note, recorded in the history';
    form.append(reason.wrap);
    let result:(Row&Impacts)|undefined;
    const save=configurationImpact(form,()=>read(reason.input.value.trim()),{cover:true,onSaved:reply=>{result=reply;}});
    return async()=>{if(options.ready)await options.ready();await save();if(result)await onSaved(result);};
  },label);
  if(options.armed){const submit=d.dialog.querySelector<HTMLButtonElement>('button[type=submit]');if(submit)armed(submit,`Confirm ${(options.verb||label).toLowerCase()}?`);}
  return d;
}

/** Findings counted once per cause: the same code AND explanation (one code can carry different explanations, e.g.
 *  "Morning cover" and "Night cover"), within `by` (a rota), most frequent first. */
export function groupCauses<F extends {code?:string|null;message:string}>(found:F[],by:(f:F)=>string=()=>''):{f:F;n:number}[]{
  const causes=new Map<string,{f:F;n:number}>();
  for(const f of found){const k=JSON.stringify([by(f),f.code||'',f.message]),c=causes.get(k);if(c)c.n++;else causes.set(k,{f,n:1});}
  return [...causes.values()].sort((a,b)=>b.n-a.n);
}
/** A rotation saved over leave (allowed, but a clash): the save says so, explains it and opens the Programmes timeline,
 *  where the clash is drawn and the leave or the rotation can be moved. One message for the whole save. */
function leaveClashes(found:TimelineConflict[]){
  if(!found.length)return;
  const said=[...new Set(found.map(f=>f.message))];
  notify(`Saved with ${plural(found.length,'leave clash','leave clashes')}: ${said.join(' ')} The rotation and the leave both stay; move one of them on the Programmes timeline.`,
    'warning',{label:'Open timeline',run:()=>{location.hash=routeHash('programmes',['board']);}});
}

/** Cover losses and shared date edits need a current, fingerprint-bound preview. */
export function configurationImpact(form:HTMLFormElement,read:()=>Command|Command[],{
  cover=false,previous:was,names,finalize=c=>c,onSaved,series,stale,
}:{cover?:boolean;previous?:Row|(()=>Row|undefined);names?:()=>string[];finalize?:(c:Command)=>Command;onSaved?:(result:SavedConfiguration)=>void;
   series?:{confirmed:(token:string)=>Promise<boolean>;refused:(error:unknown)=>boolean};
   /** The record moved on while the form was open: true when the form now shows it (two_editors.ts). */stale?:(error:unknown)=>Promise<boolean>}={}){
  // A catalogue edit can also end or shorten a record (catalogue_preview.ends_record).
  const before=()=>typeof was==='function'?was():was;
  const needsCover=(values:Command[])=>{const previous=before();return cover||!!previous&&values.some(({payload})=>{
    const next=(payload?.value||{}) as Row;
    return ['active','department_available'].some(k=>previous[k]!==false&&next[k]===false)
      ||['ends_on','inactive_from'].some(k=>next[k]&&(!previous[k]||next[k]<previous[k]))
      ||previous.starts_on&&next.starts_on>previous.starts_on;
  });};
  const output=el('div',{class:'configuration-impact-output','aria-live':'polite'});
  const many=()=>{const r=read();return Array.isArray(r)?r:[r];};
  const changesDates=(c:Command)=>c.kind.startsWith('date_set.')||
    (c.kind==='catalogue.create'||c.kind==='catalogue.update')&&c.payload?.catalogue==='date_sets';
  let captured='',previews:PreviewBinding[]=[],harmless=false;
  const clearPreview=()=>{captured='';previews=[];harmless=false;};
  const show=(result:any,into:HTMLElement)=>{
    if(result.cover_preview&&result.published_impact)into.append(...coverLines(result));
    if(result.staffing_approval_required)
      into.append(note('This change reduces a staffing limit. Saving sends the complete version for independent approval.','warning'));
    if(!result.impacts)return;
    // Quiet clean checks with no active rota impacts or partial scope stay hidden so forms carry no no-op status row.
    if(!result.partial&&!result.impacts.length)return;
    const scope=iconButton('What this preview checks','help',()=>popover(scope,panel=>{
      panel.append(el('p',{},result.scope),el('p',{},result.message));
      if(result.inventory_only)panel.append(el('p',{},'Saving this configuration does not create or update duties.'));
    },{label:'What this preview checks'}),{class:'bare'});
    const introduced=result.impacts.flatMap((r:any)=>r.introduced.map((f:any)=>({...f,rota:r.name})));
    const errors=introduced.filter((f:any)=>f.severity==='error'),warnings=introduced.filter((f:any)=>f.severity==='warning');
    const resolved=result.impacts.reduce((n:number,r:any)=>n+r.resolved.length,0);
    const remainingErrors=result.impacts.reduce((n:number,r:any)=>n+r.after_error_count,0),remainingWarnings=result.impacts.reduce((n:number,r:any)=>n+r.after_warning_count,0);
    const checked=result.partial?'Impact not calculated.':`${plural(result.workspace_count,'active rota')} checked.`;
    into.append(el('div',{class:'actions'},el('p',{class:'configuration-impact-status'},checked+
      (result.impacts.length&&!introduced.length&&!resolved?' No finding changes.':'')),scope));
    if(result.partial)into.append(note(`${plural(result.session_count,'upcoming session')} in ${plural(result.workspace_count,'rota')} are more than this check covers. Each rota is still validated.`,'warning'));
    if(!result.impacts.length)return;
    // Finding identity matters: replacing one mandatory error with another can leave the totals unchanged.
    if(errors.length){
      // One line per cause and rota ("November block · Book the complete configured duration · 155 sessions"), not
      // one per session: the same root cause repeated hundreds of times hid what to change.
      const conflicts=note(`${errors.length} new mandatory conflict${errors.length===1?'':'s'}. Review before saving.`,'error');
      conflicts.append(el('ul',{},...groupCauses(errors as any[],f=>f.rota).map(({f,n})=>el('li',{},`${f.rota} · ${f.message}${n>1?` · ${plural(n,'time')}`:''}`))));into.append(conflicts);
    }
    const changes=[warnings.length?`${warnings.length} new warning${warnings.length===1?'':'s'}`:'',resolved?`${resolved} finding${resolved===1?'':'s'} resolved`:''].filter(Boolean);
    if(changes.length)into.append(el('p',{class:'configuration-impact-status'},changes.join(' · ')+'.'));
    const remaining=[remainingErrors?`${remainingErrors} mandatory conflict${remainingErrors===1?' remains':'s remain'}`:'',remainingWarnings?`${remainingWarnings} warning${remainingWarnings===1?' remains':'s remain'}`:''].filter(Boolean);
    if(remaining.length)into.append(el('p',{class:'configuration-impact-status'},remaining.join(' · ')+'.'));
    // Shown, not folded away: what each rota's check was before and after, then each finding that came or went.
    const comparison=el('section',{class:'configuration-impact-comparison'},el('h4',{},'Rota comparison'),
      table(['Rota','State','Errors before → after','Warnings before → after'],result.impacts.map((r:any)=>[r.name,r.status,`${r.before_error_count} → ${r.after_error_count}`,`${r.before_warning_count} → ${r.after_warning_count}`])));
    // One row per change and cause, with how often (500 sessions of one cause are one row, not 500: AD-8).
    const grouped=(change:string,found:any[])=>groupCauses(found).map(({f,n})=>[change,n>1?`${f.message} · ${plural(n,'time')}`:f.message]);
    if(result.impacts.some(hasDateEffects))comparison.append(el('p',{},'Saving updates the dates only. Review draft changes separately.'));
    for(const impact of result.impacts){
      if(hasDateEffects(impact))comparison.append(dateEffects(impact));
      if(impact.introduced.length||impact.resolved.length)comparison.append(el('div',{},el('h4',{},impact.name+' · finding changes'),
        table(['Change','Explanation'],[...grouped('Introduced',impact.introduced),...grouped('Resolved',impact.resolved)])));
    }
    into.append(comparison);
  };
  let running:Promise<void>|null=null,timer=0,inputVersion=0;
  const run=async(asked:boolean)=>{
    if(!(asked?form.reportValidity():probeValidity(form)))return;
    if(running){await running;if(captured===JSON.stringify(many()))return;}
    // An automatic run keeps the completed impact for these values; Check again still refreshes it.
    if(!form.isConnected||!asked&&(!needsCover(many())||captured===JSON.stringify(many())))return;
    running=calculateNow(asked);try{await running;}finally{running=null;}
  };
  // A form closed before the pause ends asks nothing (AD-9).
  const soon=()=>{window.clearTimeout(timer);timer=window.setTimeout(()=>{if(form.isConnected)void run(false);},500);};
  const calculate=button(CHECK_AGAIN,()=>run(true),'secondary small');
  const section=el('section',{class:'span-2 form-section configuration-impact'},el('h3',{class:'sr-only'},'Review configuration consequences'),
    el('div',{class:'configuration-impact-body'},output,calculate));
  const submitButton=()=>[...form.querySelectorAll<HTMLButtonElement>('button')].find(b=>b.getAttribute('type')==='submit')||null;
  const setState=(state:'idle'|'checking'|'clean'|'findings'|'error'|'stale',showAction:boolean)=>{
    section.setAttribute('data-impact-state',state);
    const optional=!cover&&(state==='idle'||state==='clean');
    const visible=optional||state!=='idle'&&state!=='clean';
    calculate.textContent=optional?'Preview impact':CHECK_AGAIN;
    calculate.hidden=!optional&&!showAction;
    section.hidden=!visible;
    if(!visible)output.style.removeProperty('min-height');
  };
  setState('idle',false);
  async function calculateNow(asked:boolean){
    clearPreview();
    const version=inputVersion,values=many(),body=JSON.stringify(values),labels=names?.()||[];
    const recheckFocused=asked&&document.activeElement===calculate;
    calculate.disabled=true;
    if(!values.length){output.replaceChildren(note('Choose at least one person first.','warning'));setState('findings',false);calculate.disabled=false;return;}
    // The result never shrinks the form under the pointer (an armed button above would move away): the space it
    // took is kept until the values change. Checking is one line, like the plainest result.
    if(!section.hidden)output.style.setProperty('min-height',output.offsetHeight+'px');
    output.replaceChildren(el('p',{class:'configuration-impact-status'},'Checking the impact. Nothing has been saved.'));
    setState('checking',false);
    try{
      const results=[];
      for(const value of values){
        results.push(await request<any>('/api/catalogue/preview',{method:'POST',body:JSON.stringify(value)}));
        if(!form.isConnected)return;
        if(version!==inputVersion||JSON.stringify(many())!==body){output.replaceChildren();setState('idle',false);return;}
      }
      if(series){
        const matched=await series.confirmed(results[0].conflict_token);
        if(!form.isConnected||version!==inputVersion||JSON.stringify(many())!==body){
          output.replaceChildren();setState('idle',false);return;
        }
        if(!matched){
          output.replaceChildren(note('Double bookings could not be confirmed. Check again before saving.','warning'));
          setState('error',true);return;
        }
      }
      if(results.some((r,i)=>changesDates(values[i])&&!completeDatePreview(r,values[i]))){
        output.replaceChildren(note(INCOMPLETE_DATE_CHECK,'warning'));setState('error',true);return;}
      if(results.some(r=>r.cover_preview&&r.partial)){
        output.replaceChildren(note('The full duty impact could not be checked. Nothing has been saved.','warning'));setState('error',true);return;}
      output.replaceChildren();
      if(results.length===1)show(results[0],output);
      else{
        output.append(el('p',{class:'configuration-impact-status'},`${results.length} records will be saved.`));
        // One labelled section per record with impacts, partial scope, cover loss or approval notice to review.
        results.forEach((r,i)=>{const part=el('section',{class:'configuration-impact-record'},el('h4',{},labels[i]||`Record ${i+1}`));show(r,part);if(part.childNodes.length>1)output.append(part);});
      }
      if(output.childNodes.length)setState('findings',true);
      else{
        if(!cover)output.append(el('p',{class:'configuration-impact-status'},'No rota changes found.'));
        setState('clean',false);
      }
      // Publish the binding only once the entire comparison rendered successfully.
      harmless=results.every((r,n)=>!r.partial&&!r.cover_limited&&!r.published_impact?.count&&!r.draft_impact?.count
        &&(!changesDates(values[n])||r.impacts.every((i:Row)=>i.after_error_count<=i.before_error_count&&i.after_warning_count<=i.before_warning_count))
        &&(!r.impacts||r.impacts.every((i:any)=>!i.introduced.length&&!hasDateEffects(i))));
      previews=results.map(({source_fingerprint})=>({source_fingerprint}));
      captured=body;
      const noPublishedCoverLoss=results.every(r=>r.cover_preview&&!r.cover_limited&&r.published_impact?.count===0);
      form.dispatchEvent(new CustomEvent('impact-calculated',{detail:{noPublishedCoverLoss,asked}}));
    }catch(error){
      clearPreview();
      if(version!==inputVersion||JSON.stringify(many())!==body){output.replaceChildren();setState('idle',false);return;}
      if(await stale?.(error)){output.replaceChildren();setState('idle',false);return;}
      series?.refused(error);output.replaceChildren(note((error as Error).message,'error',error));setState('error',true);
    }
    finally{
      calculate.disabled=false;
      if(recheckFocused&&(!document.activeElement||document.activeElement===document.body||document.activeElement===calculate)){
        if(!section.hidden&&!calculate.hidden)calculate.focus({preventScroll:true});
        else submitButton()?.focus({preventScroll:true});
      }
    }
  }
  form.append(section);
  // A change event without a new value (leaving a field) keeps the impact shown.
  const invalidate=()=>{if(captured&&captured===JSON.stringify(many()))return;
    output.style.removeProperty('min-height');
    if(captured||section.getAttribute('data-impact-state')==='error'){
      const hadVisible=!section.hidden;
      clearPreview();
      if(cover&&hadVisible){output.replaceChildren(note('Values changed: working out the impact again.'));setState('checking',false);}
      else{output.replaceChildren();setState('idle',false);}
    }
    if(cover||before())soon();};
  form.addEventListener('input',invalidate);form.addEventListener('change',invalidate);
  // A change on the other side of a booking can invalidate even an unchanged proposal.
  if(series)form.addEventListener('configuration-inputs-changed',()=>{inputVersion++;clearPreview();invalidate();});
  if(cover)soon();
  return async()=>{
    // The form's busy Save (dom.ts formInto) says the step it is on, as the status line here does: checking, then saving.
    const values=many(),submit=form.querySelector<HTMLButtonElement>('button[type=submit][aria-busy]');
    const required=needsCover(values)||values.some(changesDates);
    if(required&&(!previews.length||JSON.stringify(values)!==captured)){
      // Save before the impact was shown (or while it was still being worked out, as on a slow server right after the
      // last keystroke): work it out now. A harmless result for exactly these values saves on this same click; anything
      // to read (a new conflict or warning, a partial check) is shown first and needs a second click.
      busyAs(submit,'Checking impact…');window.clearTimeout(timer);await run(true);
      const current=captured===JSON.stringify(values)&&captured===JSON.stringify(many())&&previews.length===values.length;
      // Not worked out (the check itself says why, e.g. a server rule such as the one-year limit): no second, generic error.
      if(!current){output.scrollIntoView({block:'nearest'});throw new Error('');}
      if(!harmless)throw new Error('Check the configuration impact above, then save.');}
    busyAs(submit);
    let n=0;const clashes:TimelineConflict[]=[];let staffingMessage='';
    for(const [i,value] of values.entries()){
      // Each prior write changes the shared inputs of the next preview.
      try{
        let preview=required?previews[i]:undefined;
        if(required&&i>0){
          const refreshed=await request<Row&PreviewBinding>('/api/catalogue/preview',{method:'POST',body:JSON.stringify(value)});
          if(changesDates(value)&&!completeDatePreview(refreshed,value))throw new Error(INCOMPLETE_DATE_CHECK);
          preview=refreshed;
        }
        const sent=finalize(value);
        const saved=await command<SavedConfiguration>(sent.kind,
          sent.payload,sent.target_id??undefined,sent.expected_revision??undefined,preview?.source_fingerprint);
        n++;
        if(saved?.staffing_proposal)staffingMessage=saved.message||'Staffing change sent for independent approval.';
        clashes.push(...saved?.rotation_leave_conflicts||[]);
        onSaved?.(saved);
      }
      catch(e){
        if(series?.refused(e)||e instanceof ApiError&&e.code==='STALE_PREVIEW'){
          clearPreview();
          output.replaceChildren(el('p',{class:'configuration-impact-status'},'Impact preview is out of date.'));
          setState('stale',true);
        }
        if(values.length===1){if(await stale?.(e))throw new Error('');throw e;}
        clearPreview();leaveClashes(clashes);throw new Error(`${n} of ${values.length} saved. Stopped: ${(e as Error).message}`);
      }
    }
    leaveClashes(clashes);
    return {count:n,staffingMessage};
  };
}
