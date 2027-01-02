/** Close sessions whose usual people are away (approved mockup, issue 2474): the server proposes a draft's sessions
 *  whose usual people are all away (GET /api/workspaces/{id}/closure-proposal); the planner reviews, unticks any to
 *  keep, gives one reason and closes the ticked ones with the existing session Close: one change, one Undo. A session
 *  a cover line still counts starts unticked; ticking it stays allowed, and the consequence is said before the confirm. */
import {el,area,field,button,badge,icon,plural,readFailed,table,checkTarget,armed,disabledWhy,inlineCheck,formatDay,formatTime,labelOf} from './dom.js';
import {dateRange,dateValue,lastDayIncluded,setDateValue,lastIncludedDate} from './date_picker.js';
import {dockPanel} from './side_panel.js';
import {get,reconcileClosures,command,UnavailableChange,ApiError,ownUnconfirmedNow,UNCONFIRMED_MESSAGE} from './api.js';
import {fullNameOf} from './person_label.js';
import {awayReason,type AwayPerson} from './planner_logic.js';
import {checkTree} from './check_tree.js';
import {REASON_LIMITS,type ScheduleSession} from './generated.js';
import type {Context} from './forms.js';
import type {Row} from './types.js';

export const CLOSE_AWAY_LABEL='Close sessions whose usual people are away';
export const CLOSE_AWAY_PUBLISHED='Closing published sessions is an amendment: open a draft first.';

type ClosureResult={
  closed_shift_ids?:string[];reopened_shift_ids?:string[];closure_review_shift_ids?:string[];
  auto_closed_shift_ids?:string[];auto_reopened_shift_ids?:string[];auto_closure_review_shift_ids?:string[];
};
/** Explicit reconciliation and generation can each change the draft, including reopening only. */
export function closureNotice(result:ClosureResult){
  const closed=result.closed_shift_ids?.length||result.auto_closed_shift_ids?.length;
  const reopened=result.reopened_shift_ids?.length||result.auto_reopened_shift_ids?.length;
  const review=result.closure_review_shift_ids?.length||result.auto_closure_review_shift_ids?.length;
  const words=[closed&&`${plural(closed,'session')} closed`,reopened&&`${plural(reopened,'session')} reopened`,
    review&&`Review ${plural(review,'session')} on the rota`].filter(Boolean).join(' · ');
  return words?{words,tone:review?'warning':'success'}:null;
}

type Line={kind:string;rule_id:string|null;name:string;line:number|null;minimum:number;pooled:boolean};
type Proposed=Pick<ScheduleSession,'start'|'end'|'service_ids'|'assignment_type_id'|'location_id'>&{
  shift_id:string;away:AwayPerson[];required_by:Line[];selected:boolean;
  closure_allowed?:boolean;auto_close_eligible?:boolean;auto_close_review?:string;closure_policy_id?:string|null;closure_policy_name?:string|null;
};

function lineWords(l:Line){
  const rule=l.name+(l.line==null?'':` · line ${l.line+1}`);
  let label='Duty requirement applies',one='person',many='people';
  switch(l.kind){
    case 'cover': label='Cover rule applies';break;
    case 'staffing': label='Staffing minimum applies';break;
    case 'capability': label='Skill required';one='qualified person';many='qualified people';break;
    case 'supervision': label='Supervision required';one='qualified supervisor';many='qualified supervisors';break;
    case 'leadership': label='Team lead required';one='qualified team lead';many='qualified team leads';break;
  }
  return `${label} · ${rule}: at least ${plural(l.minimum,one,many)}`;
}

/** `focusBack`: the menu button that opened the panel, as drawn now (a close and the page's redraw replace it). */
export function closureProposalPanel(ctx:Context,w:Row,focusBack:()=>HTMLElement|null|undefined){
  const zone=ctx.me.organisation.timezone,last=lastIncludedDate(String(w.ends_on));
  const named=(kind:string,id:string)=>labelOf((ctx.catalogues[kind]||[]).find(r=>r.id===id));
  const person=(id:string)=>fullNameOf(ctx.catalogues.people.find(p=>p.id===id));
  dockPanel({key:'close-away',title:CLOSE_AWAY_LABEL,width:820,onClose:()=>queueMicrotask(()=>focusBack()?.focus()),build:({body,close})=>{
    // Pre-filled with the draft's dates and kept inside them (the server clamps too).
    const from=field('From','date',String(w.starts_on),{required:true,min:String(w.starts_on),max:last});
    const until=field('Until (included)','date',String(w.ends_on),{required:true,min:String(w.starts_on),max:last});lastDayIncluded(until.input);
    const status=el('p',{class:'muted',role:'status','aria-live':'polite'}),list=el('div',{});
    const defaultReason='Usual people away',reason=area('Reason',defaultReason,2);
    reason.input.required=true;reason.input.minLength=REASON_LIMITS.min;reason.input.maxLength=REASON_LIMITS.max;
    inlineCheck(reason,()=>{const v=reason.input.value.trim();return !v?'Give a reason.':v.length<REASON_LIMITS.min?`Give a reason (${REASON_LIMITS.min} characters or more).`:'';});
    const warning=el('p',{id:'close-away-warning'}),actions=el('div',{class:'actions'});
    const foot=el('div',{class:'bulk-foot'},el('div',{class:'grow'},reason.wrap,warning,actions));
    const policy=el('div',{class:'actions','aria-live':'polite'});policy.hidden=true;
    body.append(dateRange('Period',from,until),status,policy,list,foot);
    const isDraft=w.status==null||w.status==='draft';
    let reopen=0,review=0;
    // Keep a lost answer out of the write path, including after a date or selection change.
    let uncertain=ownUnconfirmedNow(w.id);
    let rows:Proposed[]=[],filter:''|'ready'|'required'='',serial=0,applying=false,refused='';
    const ticked=new Set<string>();
    const blocked=(r:Proposed)=>r.closure_allowed===false;
    const readyToClose=(r:Proposed)=>!blocked(r)&&!r.required_by.length&&!r.auto_close_review;
    function drawSelection(){
      if(uncertain){
        status.textContent=UNCONFIRMED_MESSAGE;
        body.replaceChildren(status,actions);
        actions.replaceChildren(button('Check the rota',()=>{
          close();window.dispatchEvent(new CustomEvent('rota-recheck'));
        },'secondary'));
        return;
      }
      const n=ticked.size,count=plural(n,'session'),kept=rows.filter(r=>ticked.has(r.shift_id)&&!readyToClose(r));
      const lines=kept.flatMap(r=>r.required_by);
      const words=[
        lines.some(l=>l.kind==='cover'&&!l.pooled)?'Closing this session removes it from its own cover check.':'',
        lines.some(l=>l.kind==='cover'&&l.pooled)?'The rota checks cover across the sessions left open in this group. It reports a must-fix if at least one stays open and their combined cover is below the minimum. If all are closed, this rule reports no gap.':'',
        lines.some(l=>l.kind!=='cover')?'Closing this session removes it from the listed duty requirements.':'',
      ].filter(Boolean).join(' ');
      if(rows.length){
        const summary=`${plural(rows.length,'session has','sessions have')} every usual person away. ${n===1?'1 is':n+' are'} ticked. Nothing closes until you confirm.`
          +(kept.length?` Rules apply to ${plural(kept.length,'selected session')}. ${words}`:'');
        if(status.textContent!==summary)status.textContent=summary;
      }
      warning.textContent=words;warning.hidden=!words;
      const go=button(`Close ${count}`,async()=>{
        if(!reason.input.reportValidity())return;
        await apply(()=>command('shift.action',{workspace_id:w.id,shift_ids:[...ticked],action:'cancel',reason:reason.input.value.trim()},undefined,w.revision));
      },'primary',words?{'aria-describedby':warning.id}:{});
      // An empty reason is said on its field (inlineCheck) and holds the primary.
      disabledWhy(go,applying?'Closing sessions…':refused?refused:!n?'Tick at least one session.':reason.input.validationMessage?'Give a reason.':'');
      armed(go,`Confirm close ${count}?`);
      const autoEligible=isDraft&&rows.some(r=>r.auto_close_eligible===true);
      const reconcile=autoEligible||reopen?button(reopen?'Apply closure policy':'Apply policy closures',()=>apply(()=>{
        const params=new URLSearchParams({
          expected_revision:String(w.revision),
          starts_on:dateValue(from.input),
          ends_on:dateValue(until.input),
        });
        const why=reason.input.value.trim();
        if(why.length>=REASON_LIMITS.min&&!(reopen&&why===defaultReason))params.set('reason',why);
        return reconcileClosures(String(w.id),params);
      }),'secondary'):null;
      if(reconcile)disabledWhy(reconcile,applying?'Applying policy closures…':refused?refused:'');
      foot.hidden=!rows.length&&!reconcile;
      actions.replaceChildren(...(rows.length?[go]:[]),...(reconcile?[reconcile]:[]));
    }
    async function apply(save:()=>Promise<unknown>){
      if(applying||uncertain||refused)return;
      applying=true;drawSelection();
      try{await save();}
      catch(e){
        if(e instanceof ApiError&&e.code==='SAVE_UNCONFIRMED'){uncertain=true;return;}
        if(e instanceof UnavailableChange)refused=e.message;
        throw e;
      }finally{applying=false;drawSelection();}
      close();await ctx.refresh();focusBack()?.focus();
    }
    function draw(){
      if(!rows.length){status.textContent=reopen||review?'':'No session in this period has every usual person away.';list.replaceChildren();drawSelection();return;}
      const ready=rows.filter(readyToClose),kept=rows.filter(r=>!readyToClose(r));
      const tile=(key:'ready'|'required',label:string,count:number,glyph:'check'|'alert',tone:string)=>{
        const b=el('button',{type:'button',class:`bulk-tile ${tone}`,'aria-pressed':String(filter===key)},icon(glyph),el('strong',{},String(count)),el('span',{},label));
        b.addEventListener('click',()=>{filter=filter===key?'':key;draw();});return b;};
      const box=(r:Proposed)=>{
        const b=el('input',{type:'checkbox',checked:ticked.has(r.shift_id),disabled:blocked(r),'aria-label':`Close ${formatDay(r.start,zone)} ${formatTime(r.start,zone)}`,'aria-describedby':'close-away-'+r.shift_id});
        b.addEventListener('change',()=>{
          if(blocked(r))b.checked=false;
          if(b.checked)ticked.add(r.shift_id);else ticked.delete(r.shift_id);
        });return b;};
      // One stacked cell per session (its time, clinic and duty, usual people and any cover line): two columns at every width.
      const cell=(r:Proposed)=>el('div',{id:'close-away-'+r.shift_id},el('strong',{},`${formatDay(r.start,zone)} · ${formatTime(r.start,zone)}–${formatTime(r.end,zone)}`),
        el('div',{class:'muted'},[...r.service_ids.map(id=>named('services',id)),named('assignment_types',r.assignment_type_id),named('locations',r.location_id)].join(' · ')),
        ...r.away.map(a=>el('div',{},`${person(a.person_id)} — ${awayReason(a)}`)),
        ...(blocked(r)?[el('div',{},badge(`Closure disallowed by policy${r.closure_policy_name?' · '+r.closure_policy_name:''}`,'err'))]:[]),
        ...(r.auto_close_eligible===true?[el('div',{},badge(`Auto-close policy${r.closure_policy_name?' · '+r.closure_policy_name:''}`,'info'))]:[]),
        ...(r.auto_close_review?[el('div',{},badge(r.auto_close_review,'warn'))]:[]),
        ...r.required_by.map(l=>el('div',{},badge(lineWords(l),'warn'))));
      const group=(title:string,items:Proposed[],all?:HTMLInputElement)=>{
        const boxes=items.map(box);
        const grid=table([all?checkTarget(all):el('span',{class:'sr-only'},'Close'),'Session'],items.map((r,i)=>[checkTarget(boxes[i]),cell(r)]));
        if(all)checkTree(all,boxes);
        return el('section',{},el('h3',{},`${title} (${items.length})`),grid);};
      // Select all covers the Ready rows only: it never ticks a still-required session.
      const all=ready.length?el('input',{type:'checkbox','aria-label':`Select all ${plural(ready.length,'ready session')}`}) as HTMLInputElement:undefined;
      list.replaceChildren(el('div',{class:'bulk-tiles',role:'group','aria-label':'Show sessions'},tile('ready','Ready to close',ready.length,'check','ok'),tile('required','Rules apply',kept.length,'alert','warn')),
        ...(filter!=='required'&&ready.length?[group('Ready to close',ready,all)]:[]),
        ...(filter!=='ready'&&kept.length?[group('Rules apply',kept)]:[]));
      drawSelection();
    }
    async function read(){
      if(uncertain){drawSelection();return;}
      const mine=++serial;rows=[];reopen=review=0;policy.hidden=true;policy.replaceChildren();refused='';ticked.clear();list.replaceChildren();drawSelection();
      const a=dateValue(from.input),b=dateValue(until.input);
      if(!from.input.checkValidity()||!until.input.checkValidity()||a>=b){
        status.textContent='Choose a period within the draft.';return;
      }
      status.textContent='Reading sessions…';
      try{
        const whole=a===w.starts_on&&b===w.ends_on;
        const value=await get<{ends_on:string;sessions:Proposed[];reopen_shift_ids?:string[];closure_review_shift_ids?:string[]}>(`/api/workspaces/${encodeURIComponent(String(w.id))}/closure-proposal?starts_on=${encodeURIComponent(a)}&ends_on=${encodeURIComponent(b)}`,{fresh:true});
        if(mine!==serial||uncertain)return;
        if(whole&&value.ends_on<w.ends_on){
          from.input.max=until.input.max=lastIncludedDate(value.ends_on);
          setDateValue(until.input,value.ends_on);until.input.dispatchEvent(new Event('input'));
        }
        if(isDraft){
          reopen=value.reopen_shift_ids?.length||0;
          review=value.closure_review_shift_ids?.length||0;
          policy.hidden=!reopen&&!review;
          if(reopen)policy.append(badge(`${plural(reopen,'session')} to reopen`,'info'));
          if(review)policy.append(badge(`Review ${plural(review,'session')} on the rota`,'warn'));
        }
        rows=value.sessions;for(const r of rows)if(r.selected&&readyToClose(r))ticked.add(r.shift_id);draw();
      }catch(e){if(mine!==serial||uncertain)return;status.textContent='';list.replaceChildren(readFailed('sessions',e,()=>void read()));}
    }
    // Select all dispatches a change for each checkbox. Draw once after the whole selection has changed.
    let drawing=false;
    list.addEventListener('change',()=>{if(!drawing){drawing=true;queueMicrotask(()=>{drawing=false;drawSelection();});}});
    reason.input.addEventListener('input',drawSelection);
    for(const f of [from,until])f.input.addEventListener('change',()=>void read());
    void read();
  }});
}
