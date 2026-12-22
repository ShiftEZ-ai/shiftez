import {abortSlot,ApiError,UnavailableChange,reopenForReview,knownRevision,latestSignal,onSessionChange,onSessionReset,request,sessionKey,signingOutNow,staleSessionInputs} from './api.js';
import {alive,bidi,button,el,formatDutySpan,hasAccess,note,readFailed,select,type Choice,type Field} from './dom.js';
import {recoveryAccountKey} from './signin_recovery.js';
import type {Context} from './forms.js';
import type {LiveChange,LiveScope,SupervisorOptionsInput,SupervisorOptionsResult} from './generated.js';
import {working} from './loading.js';
import type {Row} from './types.js';

export type MatchesSeat=(assignment:string,person:string)=>boolean;

/** Only an authoritative, unconfigured type can skip the check. A saved definition may still require supervision. */
export function unsupervised(ctx:Context,typeId:string,shift?:Row){
  const current=ctx.catalogues.assignment_types?.find(t=>t.id===typeId)?.definition;
  const saved=shift?.assignment_type_id===typeId?shift?.type_snapshot:undefined;
  return !!current&&!current.supervision&&(!saved||!!saved.definition&&!saved.definition.supervision);
}

/** What the answer rests on. The server clears the trainee's own link before it decides (supervisor_choices), so choosing
 *  among the people already judged, or clearing the link, asks nothing new. Every other proposed value counts. */
const questionOf=(value:SupervisorOptionsInput)=>JSON.stringify(!value.shift?value:{...value,shift:{...value.shift,
  participants:(value.shift.participants||[]).map(p=>p.person_id===value.trainee_person_id?{...p,supervisor_person_id:null}:p)}});

let supervisorSlotSequence=0;

/** A single pending or answered question for this form. Only an adopted account can resume its typed values. */
export function supervisorReads(form:HTMLFormElement,ctx:Context,rota:Row,mode:'add'|'edit'|'move',managed:()=>boolean,ordinary=()=>false){
  const workspace=rota.id,opening=rota.revision;
  const readSlot=`supervisor-options:${++supervisorSlotSequence}`;
  // D-139: only a new session without a choice, answer, preview or queued write can follow an Undo.
  let pinned:number|undefined=mode==='add'?undefined:opening,problem='';
  const latest=()=>Math.max(opening,rota.revision,knownRevision(workspace)??0);
  const revision=()=>pinned??latest();
  const sessionTarget=mode==='add'?'Add session':'the session';
  const reopen=mode==='move'?'The rota changed. Reopen Move to check the sessions again.'
    :`The rota changed. Reopen ${sessionTarget} to check the participants again.`;
  const account=ctx.me.identity_id&&ctx.me.department?.id?recoveryAccountKey(ctx.me):undefined;
  const lifetime=new AbortController(),{signal}=lifetime;
  let generation=sessionKey(),queued=false;
  type Asked={question:string;signal:AbortSignal;answer:Promise<SupervisorOptionsResult>;configured?:boolean};
  // `aside`: the question of the values before a local edit. It settles nothing unless the new values ask it again.
  let last:Asked|undefined,aside:Asked|undefined;
  const drop=()=>{if(aside){abortSlot(readSlot,aside.signal);aside=undefined;}};
  const clear=()=>{drop();if(last){abortSlot(readSlot,last.signal);last=undefined;}else abortSlot(readSlot);};
  const setAside=()=>{if(last){drop();aside=last;last=undefined;}};
  const authorised=()=>!signal.aborted&&form.isConnected&&!signingOutNow()&&generation===sessionKey()
    &&!!ctx.me&&(!account||!!ctx.me.department&&account===recoveryAccountKey(ctx.me)&&ctx.permits('shift.update'));
  const valid=()=>!problem&&authorised();
  const canCheckReceipt=()=>!!account&&authorised();
  const stale=()=>form.dispatchEvent(new Event('supervisors-stale'));
  form.addEventListener('supervisors-stale',clear);
  const requireReopen=(message=reopen)=>{
    if(!problem){problem=message;stale();}
    return problem;
  };
  const requireAccess=()=>{
    if(revision()<latest())requireReopen();
    if(problem)throw new Error(problem);
    if(!valid())throw new Error(`Reopen ${sessionTarget} to continue.`);
  };
  const pin=(expected=revision())=>{
    pinned??=expected;
    if(expected!==pinned)requireReopen();
    requireAccess();
  };
  const pause=()=>{generation=-1;stale();};
  const dispose=()=>{clear();lifetime.abort();};
  signal.addEventListener('abort',onSessionReset(dispose),{once:true});
  const refresh=()=>{
    if(!valid()||queued)return;
    queued=true;
    stale();
    queueMicrotask(()=>{
      queued=false;
      if(valid())form.dispatchEvent(new Event('credentials-changed'));
    });
  };
  window.addEventListener('session-expired',pause,{signal,capture:true});
  const unsubscribe=onSessionChange(me=>{
    if(!me){pause();return;}
    if(!account||!me.department||recoveryAccountKey(me)!==account||!hasAccess(me.roles,'shift.update'))return;
    generation=sessionKey();
    // resumeAs installs the verified account after adopting the new binding.
    queueMicrotask(refresh);
  });
  signal.addEventListener('abort',unsubscribe,{once:true});
  window.addEventListener('rota-revision',e=>{
    const w=(e as CustomEvent).detail;
    if(workspace===w.id&&pinned!==undefined&&w.revision>pinned)requireReopen();
  },{signal});
  window.addEventListener('reads-forgotten',e=>{
    const {scopes,changes,answered,steady}=(e as CustomEvent<{
      scopes:ReadonlySet<LiveScope>|null;changes:readonly LiveChange[]|null;answered:boolean;steady:string;
    }>).detail;
    if(!valid()){pause();return;}
    if(!managed()){drop();return;}
    // `steady`: nothing was named, the roles and scheduling inputs are the ones held, and the page reads the rota again
    // now. Only the rota can have moved, and that read then stops this form (rota-revision above).
    if(steady===workspace&&last&&pinned!==undefined)return;
    // A pending request already waits for a catalogue rebuild. Do not restart that wait.
    if(answered&&last&&last.configured===undefined)return;
    const ids=changes?.filter(c=>c.scope==='workspace').map(c=>c.id);
    if(!scopes||scopes.has('workspace')&&(!ids?.length||ids.includes(null)||ids.includes(workspace))
      ||scopes.has('people')||scopes.has('catalogue')||scopes.has('rules')||scopes.has('access')||scopes.has('availability')){
      refresh();
    }
  },{signal});
  window.addEventListener('rota-saved',e=>{
    if(managed()&&(e as CustomEvent).detail?.kind==='grant.undo_create')refresh();
  },{signal});
  const current=()=>last?.configured!==undefined&&valid();
  // The catalogue can settle an ordinary duty without a request. For any other, only a current answer can.
  const unconfigured=()=>ordinary()||last?.configured===false&&valid();
  const conflict=(error:unknown,fingerprint?:string)=>{
    const changed=staleSessionInputs(error,fingerprint);
    if(!valid())return changed?'The earlier changes were not saved.':undefined;
    if(error instanceof UnavailableChange)return requireReopen(error.message);
    if(error instanceof ApiError&&error.code==='STALE_REVISION')return requireReopen();
    if(changed)return requireReopen(`${changed} Reopen ${mode==='move'?'Move':sessionTarget} to check who can work.`);
  };
  const read=async(value:SupervisorOptionsInput)=>{
    pin(value.expected_revision);
    const question=questionOf(value);
    if(!last&&aside?.question===question){last=aside;aside=undefined;}
    if(last?.question===question)return last.answer;
    clear();
    const reqSignal=latestSignal(readSlot);
    const answer=request<SupervisorOptionsResult>('/api/planner/supervisor-options',{
      method:'POST',question:true,signal:reqSignal,body:JSON.stringify(value)}).then(result=>{
      if(result.workspace_id!==workspace||result.expected_revision!==value.expected_revision||
        result.trainee_person_id!==value.trainee_person_id)throw new Error('The supervisor check does not match this session.');
      if(typeof result.supervision_configured!=='boolean'||typeof result.is_trainee!=='boolean'||
        !Array.isArray(result.eligible_ids)||!Array.isArray(result.decisions)||
        (!result.supervision_configured&&result.is_trainee)||
        (!result.is_trainee&&(result.eligible_ids.length||result.decisions.length)))
        throw new Error('The supervisor check is incomplete.');
      const eligible=new Set(result.eligible_ids),seen=new Set<string>();
      for(const {supervisor_person_id:id,eligible:allowed,intervals} of result.decisions){
        if(typeof id!=='string'||!id.trim()||seen.has(id)||allowed!==eligible.has(id)||
          !Array.isArray(intervals)||!intervals.length||intervals.some(i=>typeof i.eligible!=='boolean'||allowed&&!i.eligible))
          throw new Error('The supervisor check is inconsistent.');
        seen.add(id);
      }
      if(eligible.size!==result.eligible_ids.length||result.eligible_ids.some(id=>!seen.has(id)))
        throw new Error('The supervisor check is inconsistent.');
      asked.configured=result.supervision_configured;
      return result;
    });
    const asked:Asked={question,signal:reqSignal,answer};
    last=asked;
    try{return await answer;}catch(error){
      if(aside===asked)aside=undefined;
      if(last===asked){
        if(error instanceof ApiError&&error.status===404&&error.code==='NOT_FOUND')
          requireReopen(new UnavailableChange(reopenForReview(mode==='move'?'Move':sessionTarget),true).message);
        else conflict(error);
        clear();
      }
      throw error;
    }
  };
  return {read,clear,setAside,current,unconfigured,conflict,valid,canCheckReceipt,requireAccess,dispose,granted:refresh,mode,revision,pin,requireReopen,sessionTarget,
    problem:()=>problem,refreshing:()=>queued&&valid()};
}

/** The server owns the decision, including attendance gaps, skill dates and restricted reasons.
 * Keep a rejected selection visible until the user replaces or clears it. Never choose a substitute. */
export function supervisorChoice(form:HTMLFormElement,ctx:Context,field:Field<HTMLSelectElement>,
  reads:ReturnType<typeof supervisorReads>,active:(refused:boolean)=>boolean,proposed:()=>Promise<SupervisorOptionsInput|null>,closeList:()=>void,
  grant:(person:Row)=>void,participantName:(id:string)=>string|undefined,retainedLink=()=>false,replaced=()=>false,
  matchesSeat?:(seats:MatchesSeat)=>boolean){
  const {input,wrap}=field;
  const status=el('span',{class:'sr-only',id:input.id+'-status','aria-live':'polite'});
  const details=el('div',{class:'supervisor-options'});
  wrap.append(status,details);
  input.setAttribute('aria-describedby',[input.getAttribute('aria-describedby'),status.id].filter(Boolean).join(' '));
  const focusNearby=()=>{
    const nearby=details.querySelector('button')||Array.from(form.querySelectorAll<HTMLInputElement|HTMLSelectElement|HTMLTextAreaElement>('select,input,textarea'))
      .find(field=>field!==input&&field.type!=='hidden'&&!field.disabled&&!field.closest('[hidden]'));
    nearby?.focus();
  };
  let controller:AbortController|undefined,eligible=new Set<string>(),pending=Promise.resolve();
  let managed=false,trainee:boolean|undefined;
  // Only the checked link survives parking, never the list of people or reasons.
  let parked=false,checked=false,refused='',confirmation='';
  const explicit=input.required;
  const refusal='Cannot keep this supervisor. Choose an eligible supervisor or clear the link.';
  const needsChoice=()=>!!refused&&(!checked||!confirmation);
  const heldLabel=()=>replaced()?'Previous supervisor':'Supervisor selected';
  const release=()=>{
    if(!refused)return;
    refused='';confirmation='';
    form.dispatchEvent(new Event('supervisor-edited'));
  };
  // The shared picker sends input before change. Check the choice before the form refreshes its options.
  for(const event of ['input','change'])input.addEventListener(event,()=>{
    if(!reads.valid())return;
    if(input.value&&reads.mode==='add')reads.pin();
    if(!refused||input.value===refused)return;
    if(input.value?reads.current()&&eligible.has(input.value)&&participantName(input.value):!explicit)release();
  });
  const retained=()=>!refused&&retainedLink();
  const blocked=()=>!!input.value&&(replaced()||!retained()&&!checked);
  function ready(){
    if(replaced()||needsChoice())return false;
    if(!managed)return true;
    if(parked)return !blocked();
    if(trainee===undefined)return false;
    if(!input.value)return !trainee||!explicit;
    return retained()||trainee&&eligible.has(input.value)&&!!participantName(input.value);
  }
  const check=async()=>{
    reads.requireAccess();
    if(replaced())throw new Error('Clear the previous participant’s supervisor link or choose a supervisor.');
    if(needsChoice())throw new Error(managed?refusal:'Clear the refused supervisor link before continuing.');
    if(!managed)return;
    if(parked){
      if(blocked())throw new Error('Check the supervisor link for the other participant before saving.');
      return;
    }
    if(trainee!==undefined&&(!reads.current()||eligible.has(input.value)&&!participantName(input.value)))refresh();
    const wait=pending;
    await wait;
    if(wait!==pending||!reads.valid())throw new Error('Check the current supervisor choice before saving.');
    if(!managed&&reads.unconfigured())return;
    if(trainee===undefined||!reads.current())throw new Error('Check supervisor options before saving.');
    if(!ready())throw new Error(trainee?'Choose an eligible named supervisor.':'Clear the previous supervisor link.');
  };
  // A held id survives a refresh. Its name and reasons never outlive the answer that disclosed them.
  function mask(){
    closeList();
    controller?.abort();
    eligible.clear();
    status.textContent='';
    details.replaceChildren();
    trainee=undefined;
    const held=input.value;
    input.removeAttribute('aria-busy');
    input.removeAttribute('title');
    input.replaceChildren(el('option',{value:held,selected:true},held?heldLabel():'Choose…'));
    input.value=held;
    return held;
  }
  const offerClear=(message:string)=>{
    const clear=button('Clear supervisor link',()=>{
      if(!clear.isConnected||!reads.valid())return;
      const focused=document.activeElement===clear;
      input.value='';input.dispatchEvent(new Event('change',{bubbles:true}));
      if(focused&&!managed){
        if(!input.disabled&&!wrap.hidden)input.focus();
        else focusNearby();
      }
    },'secondary small');
    details.append(note(message,'warning'),clear);
  };
  const refuseLegacy=()=>{
    mask();wrap.hidden=false;input.disabled=true;
    offerClear('Cannot keep this supervisor. Clear the link to continue.');
  };
  const stale=(event:Event)=>{
    checked=false;
    const seats=(event as CustomEvent<MatchesSeat|undefined>).detail;
    if(seats||!reads.refreshing())confirmation='';
    if(seats&&matchesSeat?.(seats))refused=input.value;
    const focused=document.activeElement===input||details.contains(document.activeElement);
    if(!reads.valid()){
      mask();
      if(focused)focusNearby();
      input.disabled=true;return;
    }
    if(reads.mode==='move'&&(seats||wrap.hidden&&!!input.value)){
      // A retained link must be repaired in the session editor, not in Move.
      mask();input.disabled=true;wrap.hidden=true;
      if(focused)focusNearby();
      return;
    }
    if(!managed&&refused){refuseLegacy();return;}
    if(!managed){if(!reads.unconfigured()){mask();input.disabled=true;}return;}
    if(parked){
      if(refused){wrap.hidden=false;details.replaceChildren(note(refusal,'warning'));}
      return;
    }
    mask();
    if(wrap.hidden&&!input.value)return;
    wrap.hidden=false;
    const checkAgain=button('Check again',()=>{if(reads.valid()&&alive(checkAgain))refresh();},'secondary small');
    details.append(note(refused?'Cannot keep this supervisor. Check again to see eligible choices.':'Supervisor options changed.','warning'),checkAgain);
    if(focused)focusNearby();
    input.disabled=true;
  };
  form.addEventListener('supervisors-stale',stale);
  const refresh=({defer=false,typing=false,changed=true}={})=>{
    if(!reads.valid()&&form.isConnected)return;
    if(changed||!defer)checked=false;
    parked=defer;
    input.hidden=false;
    const label=wrap.querySelector('label');
    if(label)label.hidden=false;
    const previous=managed,hidden=wrap.hidden&&!input.value;
    managed=active(!!refused);
    if(!managed){
      if(refused){refuseLegacy();return;}
      if(replaced()){
        mask();input.disabled=true;wrap.hidden=false;
        offerClear('The participant changed. Clear the previous supervisor link.');
        return;
      }
      if(!reads.unconfigured())mask();
      controller?.abort();
      checked=false;
      details.replaceChildren();
      input.removeAttribute('aria-busy');
      // No request will answer here, so a hold from an earlier check or sign-in ends now.
      if(reads.unconfigured())form.dispatchEvent(new Event('supervisors-ready'));
      return;
    }
    const refocus=!!document.activeElement&&details.contains(document.activeElement);
    const held=mask();
    if(refocus){input.disabled=false;input.focus();}
    wrap.hidden=previous&&hidden;
    // Keep keyboard focus on the select while its only option is the held value.
    input.disabled=document.activeElement!==input;
    input.setAttribute('aria-busy','true');
    if(parked){
      // Preserve the actual link, including the option to clear it. No names from an older roster are offered.
      input.removeAttribute('aria-busy');
      wrap.hidden=!held;
      input.disabled=!held;
      input.replaceChildren(el('option',{value:''},'Not specified'));
      if(held)input.append(el('option',{value:held,selected:true,disabled:true},heldLabel()));
      input.value=held;
      if(needsChoice())details.append(note(refusal,'warning'));
      else if(blocked())details.append(note('Check this link before saving.','warning'));
      return;
    }
    const stop=controller=new AbortController();
    const current=()=>!stop.signal.aborted&&reads.valid()&&input.isConnected;
    // A pair of input/change events can describe one edit. Invalidate both immediately, read only the latest.
    pending=Promise.resolve().then(async()=>{
      if(!current())return;
      if(typing){
        await new Promise<void>(done=>{
          const timer=window.setTimeout(done,300);
          stop.signal.addEventListener('abort',()=>{window.clearTimeout(timer);done();},{once:true});
        });
        if(!current())return;
      }
      const body=await proposed();
      if(!current())return;
      if(!body){
        reads.clear();input.removeAttribute('aria-busy');
        if(document.activeElement===input)focusNearby();
        input.disabled=true;return;
      }
      details.replaceChildren(working('Checking supervisors…'));
      const answer=await reads.read(body);
      if(!current())return;
      const latest=await proposed();
      if(!current())return;
      if(!reads.current()||!latest||questionOf(latest)!==questionOf(body))throw new Error('The session changed. Check supervisors again.');
      if(!answer.supervision_configured&&reads.mode!=='move'){
        // One checked participant establishes the configuration for the entire proposed session.
        form.dispatchEvent(new Event('supervision-unconfigured'));
        form.dispatchEvent(new Event('supervisors-ready'));
        return;
      }
      input.removeAttribute('aria-busy');
      if(!answer.is_trainee){
        if(document.activeElement===input)focusNearby();
        input.disabled=true;
        trainee=false;confirmation='';
        details.replaceChildren();
        wrap.hidden=!held;
        if(held)offerClear('This person no longer needs a named supervisor.');
        form.dispatchEvent(new Event('supervisors-ready'));
        return;
      }
      const choices:Choice[]=[],lines=el('div',{});
      let peopleRef=ctx.catalogues.people,peopleById=new Map(peopleRef.map(p=>[p.id,p]));
      const person=(id:string)=>{if(ctx.catalogues.people!==peopleRef){peopleRef=ctx.catalogues.people;peopleById=new Map(peopleRef.map(p=>[p.id,p]));}return peopleById.get(id);};
      const next=new Set<string>();
      for(const decision of answer.decisions){
        const id=decision.supervisor_person_id,row=person(id);
        const label=participantName(id);
        if(!id||!row||!label||id===body.trainee_person_id||replaced()&&id===held)continue;
        if(decision.eligible){
          next.add(id);
          choices.push({value:id,label});
        }
        const entry=el('details',{},el('summary',{},bidi(label),' · '+(next.has(id)?'Eligible':'Unavailable')));
        for(const interval of decision.intervals){
          const when=formatDutySpan(interval.start,interval.end,ctx.me.organisation.timezone);
          entry.append(el('p',{},when+' · '+(interval.eligible?'Eligible':'Unavailable')),
            ...interval.reasons.map(r=>el('p',{},r.message)));
        }
        const repair=decision.eligible===false&&decision.intervals.some(i=>i.reasons.some(r=>r.credential_remediable===true));
        if(repair&&answer.can_manage_credentials===true&&row&&ctx.permits('grant.create')){
          const give=button('Grant skill to ',()=>{
            const visible=person(id);
            if(!current())return;
            if(!reads.current()||!visible||!ctx.permits('grant.create')||participantName(id)!==label){refresh();return;}
            grant(visible);
          },'secondary small');
          give.append(bidi(label));
          entry.append(give);
        }
        lines.append(entry);
      }
      const rejected=held&&!next.has(held);
      if(rejected)choices.push({value:held,label:replaced()?heldLabel():'Unavailable supervisor',disabled:true});
      const options=select('Named supervisor',choices,held,explicit,explicit?'Choose…':'Not specified',false).input;
      input.replaceChildren(...Array.from(options.children));
      input.value=held;
      input.disabled=false;
      wrap.hidden=false;
      eligible=next;
      checked=next.has(held);
      if(!checked||held!==refused||confirmation!==body.trainee_person_id)confirmation='';
      trainee=true;
      details.replaceChildren();
      if(replaced())offerClear('The participant changed. Clear the link to check the previous supervisor again.');
      else if(needsChoice()){
        const label=checked&&held===refused&&participantName(held);
        const warning=note(label?'Choose this supervisor again or select another option.':refusal,'warning');
        details.append(warning);
        if(label){
          // The picker ignores selecting its current value. Bind this action to the visible answer.
          const choose=button('Choose ',()=>{
            if(!choose.isConnected||!current()||!reads.current()||held!==refused||input.value!==held||replaced())return;
            if(!person(held)||participantName(held)!==label){refresh();return;}
            confirmation=body.trainee_person_id;
            input.dispatchEvent(new Event('change',{bubbles:true}));
            form.dispatchEvent(new Event('supervisor-edited'));
            warning.remove();choose.remove();
            status.textContent='Supervisor chosen.';
            input.focus();
          },'secondary small');
          choose.append(bidi(label),' again');
          details.append(choose);
        }
      }else if(rejected)details.append(note(explicit?'Choose another supervisor.':'Check the saved link, choose another supervisor or clear it.','warning'));
      if(!next.size&&!replaced())details.append(el('p',{},'No eligible supervisor for this session.'));
      details.append(lines);
      status.textContent=replaced()?'Previous supervisor link needs confirmation.':needsChoice()?refusal:rejected?'Supervisor unavailable.':next.size?'Supervisor options ready.':'No eligible supervisor.';
      form.dispatchEvent(new Event('supervisors-ready'));
    }).catch(error=>{
      if(!current())return;
      const focused=document.activeElement===input;
      mask();
      confirmation='';reads.clear();
      form.dispatchEvent(new Event('supervisor-check-failed'));
      details.replaceChildren(readFailed('supervisor options',error,()=>refresh(),'supervisor options'));
      if(focused)focusNearby();
      input.disabled=true;
      wrap.hidden=false;
    });
  };
  const inspect=async(button:HTMLButtonElement)=>{
    const wait=pending;
    await wait;
    if(wait!==pending||parked||!button.isConnected||!reads.valid())return;
    if(trainee===false&&!input.value){
      wrap.hidden=false;
      input.hidden=true;
      const label=wrap.querySelector('label');
      if(label)label.hidden=true;
      details.replaceChildren(el('span',{role:'status'},'No named supervisor needed.'));
    }else if(document.activeElement===button){
      if(!input.disabled)input.focus();
      else details.querySelector('button')?.focus();
    }
  };
  return {refresh,ready,check,inspect,available:()=>managed,canReuse:()=>!parked&&!needsChoice()&&reads.current(),
    dispose:()=>{release();controller?.abort();form.removeEventListener('supervisors-stale',stale);}};
}
