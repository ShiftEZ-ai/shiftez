// The leave and availability forms: a staff member asks for leave without loading the forms that edit the department.
import {runBulk} from './openers.js';
import {fullNameOf} from './person_label.js';
import {button,dayRange,CAPABILITY,departmentToday,el,field,area,select,check,multi,formDialog,note,notify,toLocal,spanLabel,alive,unavailableNote,plural,announce,reportError,startsDay,readFailed} from './dom.js';
import {readOutcome,command,get,instant,previewLeave,sessionChanged} from './api.js';
import {plainCode,leaveTypes,leaveTypeName,leaveTypesUnread,setLeaveTypes} from './findings.js';
import {allRows,issueList} from './issue_marker.js';
import {ISSUE_LIST_LIMIT,MAX_DUTY_DURATION_MINUTES,type LeaveSimulationInput,type LeaveSimulation,type LeaveQuotaValue} from './generated.js';
import {quotaUnits} from './quotas.js';
import {mayDecide} from './independence.js';
import {dateRange,dateValue,setDateValue,lastIncludedDate} from './date_picker.js';
import {addDays} from './planner_logic.js';
import {REQUEST_FORM_KINDS,LEAVE_RECORD_KINDS,peopleChoices,options,all} from './form_facts.js';
import type {Choice} from './dom.js';
import type {PairedWindows} from './generated.js';
import type {Row,PersonRow} from './types.js';
import type {Context} from './forms.js';

export function lookup(ctx:Context,kind:'people',id:string):PersonRow|undefined;
export function lookup(ctx:Context,kind:string,id:string):Row|undefined;
export function lookup(ctx:Context,kind:string,id:string):Row|undefined{return all(ctx,kind).find(r=>r.id===id);}
/** The one leave Type control: the shared picker over the department's active types, required. */
export function leaveTypePicker(current?:Row,paired?:Partial<PairedWindows>){
  // A paired quota always requires an explicit, duty-blocking choice, even with only one active type.
  const value=String(paired?.leave_type_id||current?.leave_type_id||'');
  const active=():Choice[]=>leaveTypes().filter(t=>!paired||t.active===true&&t.counts_as_unavailable===true).map(t=>({value:String(t.id),label:String(t.name),hint:t.counts_as_unavailable===false?'Does not block duties':undefined})),choices=active();
  const missing=value&&!choices.some(c=>c.value===value);
  if(missing&&!paired)choices.push({value,label:leaveTypeName(current!)||'Archived leave type'});
  const type=select(paired?'Approved request type':'Type',choices,paired&&missing?'':value,true,undefined,!paired);
  // Nothing to choose says why: the types could not be read (with Retry), or there are none yet (#1379).
  const say=(error:unknown):HTMLElement=>{const said=error?readFailed('leave types',error,()=>void get<{leave_types:Row[]}>('/api/leave-types',{fresh:true}).then(r=>{setLeaveTypes(r.leave_types);
      for(const c of active())if(paired||c.value!==value)type.input.append(el('option',{value:c.value,...(c.hint?{'data-hint':c.hint}:{})},c.label));
      if(active().length)said.remove();else said.replaceWith(say(null));},e=>{if(!sessionChanged(e))said.replaceWith(say(e));}),'leave types')
    :el('small',{class:'hint'},paired?'An admin must add a leave type that blocks duties.':'No leave types yet. An admin adds them in Configuration › Leave types.');return said;};
  if(!leaveTypes().length||paired&&!choices.length)type.wrap.append(say(leaveTypesUnread()));
  return type;
}
/** Prefill: the planner opens this for a person and day it already knows. */
/** Record leave for a person (staff ask for leave from Requests › New request). `_requestOnly` is kept for callers. */
export function availabilityForm(ctx:Context,_requestOnly=false,prefill:{person_id?:string;day?:string}={}){
  formDialog('Record leave','Record it even if it leaves a gap; the gap then shows in the schedule. Published rotas are not changed automatically.',
    form=>availabilityFields(ctx,form,false,prefill),'Record leave');
}
/** What a leave record is recorded as (AvailabilityUpdate's kinds; approved leave comes from a decided request). */
const RECORD_AS=[{value:'recorded_leave',label:'Leave'},{value:'off_duty',label:'Day off'},{value:'actual_absence',label:'Actual absence'},{value:'external_commitment',label:'External commitment'},{value:'protected_time',label:'Protected time'}];
/** Change one leave record (availability.update, the command the Bulk editor's Leave & availability runs, so single
 *  edit and Bulk agree): only the fields changed are sent; the reply's Undo is offered. */
export function availabilityEditForm(ctx:Context,r:Row,done:()=>Promise<void>|void){
  const zone=ctx.me.organisation.timezone;
  formDialog('Change leave record','Published rotas are not changed automatically.',form=>{  // a behaviour fact, as on Record leave
    const kinds=RECORD_AS.some(k=>k.value===r.kind)?RECORD_AS:[...RECORD_AS,{value:String(r.kind),label:r.kind==='approved_leave'?'Approved leave':String(r.kind).replaceAll('_',' ')}];
    const kind=select('Record as',kinds,String(r.kind)),leaveType=leaveTypePicker(r);
    const was={start:toLocal(String(r.start),zone),end:toLocal(String(r.end),zone)};
    const start=field('Unavailable from','datetime-local',was.start,{required:true}),end=field('Unavailable until','datetime-local',was.end,{required:true});
    const reason=area('Reason','');reason.input.required=true;reason.input.minLength=3;reason.input.maxLength=500;reason.wrap.classList.add('span-2');
    const checkReason=()=>{const trimmed=reason.input.value.trim();reason.input.setCustomValidity(reason.input.value&&trimmed.length<3?(trimmed?'At least 3 characters':'Add a reason'):'');};
    reason.input.addEventListener('input',checkReason);
    const isLeave=()=>[...LEAVE_RECORD_KINDS,'approved_leave'].includes(kind.input.value);
    const sync=()=>{leaveType.wrap.hidden=!isLeave();leaveType.input.disabled=!isLeave();};kind.input.addEventListener('change',sync);sync();
    form.append(kind.wrap,leaveType.wrap,start.wrap,end.wrap,reason.wrap);
    return async()=>{
      // A time left as it was keeps its stored instant (one that a clock change repeats cannot be read back from its clock).
      const [from,until]=await Promise.all([dateValue(start.input)===was.start?String(r.start):instant(dateValue(start.input)),dateValue(end.input)===was.end?String(r.end):instant(dateValue(end.input))]);
      const type=isLeave()?leaveType.input.value||null:null;
      const patch:Record<string,unknown>={...(kind.input.value!==r.kind?{kind:kind.input.value}:{}),...(Date.parse(from)!==Date.parse(String(r.start))?{start:from}:{}),
        ...(Date.parse(until)!==Date.parse(String(r.end))?{end:until}:{}),...(type!==(r.leave_type_id||null)?{leave_type_id:type}:{})};
      if(!Object.keys(patch).length)throw new Error('Nothing changed.');
      const result=await command<{warnings?:string[]}>('availability.update',{...patch,reason:reason.input.value},String(r.id),Number(r.revision));
      notify(['Leave record changed.',...(result.warnings?.length?['Warning:',...result.warnings]:[])].join(' '),result.warnings?.length?'warning':'success');await done();
    };
  },'Save');
}
export function availabilityFields(ctx:Context,form:HTMLElement,requestOnly:boolean,prefill:{person_id?:string;person_ids?:string[];day?:string;kinds?:string[];edit?:Row}={}){
    const edit=prefill.edit;
    const canChoose=ctx.permits(CAPABILITY.COORDINATOR);
    const people=canChoose?all(ctx,'people'):[{id:ctx.me.person_id!,revision:1,display_name:ctx.me.display_name}];
    const person=select('Person',canChoose?peopleChoices(ctx):options(people),prefill.person_id||ctx.me.person_id||'');
    // Coordinators record the same leave, day off or commitment for several people in one go.
    const many=canChoose&&!requestOnly?multi('People',peopleChoices(ctx),prefill.person_ids||(prefill.person_id?[prefill.person_id]:[]),'Choose one or more people'):null;
    const day=prefill.day||departmentToday();
    const zone=ctx.me.organisation.timezone,initialStart=edit?toLocal(edit.start,zone):`${day}T08:00`,initialEnd=edit?toLocal(edit.end,zone):`${day}T16:00`;
    const start=field(requestOnly?'Request from':'Unavailable from','datetime-local',initialStart,{required:true}),end=field(requestOnly?'Request until':'Unavailable until','datetime-local',initialEnd,{required:true});
    const kinds=REQUEST_FORM_KINDS.filter(k=>!prefill.kinds||prefill.kinds.includes(k.value));
    const requestKind=select('Request type',kinds,edit?.kind||kinds[0].value);
    const kind=select('Record as',RECORD_AS,'recorded_leave');
    // Leave says which leave it is, from the department's active types (Configuration › Leave types); never free text.
    const leaveType=leaveTypePicker(edit);
    const isLeave=()=>requestOnly?requestKind.input.value==='leave':LEAVE_RECORD_KINDS.includes(kind.input.value);
    const reason=area('Reason',edit?.private_reason||'');reason.input.required=true;reason.input.minLength=3;reason.input.maxLength=1000;
    const privacy=el('small',{class:'hint',id:reason.input.id+'-hint'},'Private · no patient information');reason.wrap.append(privacy);reason.input.setAttribute('aria-describedby',privacy.id);
    if(many&&ctx.me.person_id&&mayDecide(ctx.me,'request.decide',true)){
      const own=ctx.me.person_id,reasonLabel=reason.wrap.querySelector('label')!;
      const message='Your leave is self-approved only if it can be recorded without separate review.';
      const approval=el('div',{},message);approval.hidden=true;
      const showApproval=()=>{const self=many.values().includes(own);if(approval.hidden===!self)return;
        approval.hidden=!self;reasonLabel.textContent=self?'Reason for self-approval':'Reason';
        if(self&&approval.isConnected)announce(message,true);};
      reason.wrap.prepend(approval);
      many.wrap.addEventListener('change',showApproval);showApproval();
    }
    // Whole days (most leave): pick dates only; it runs from the first day's start to the end of the last day.
    const editAllDay=!!edit&&initialStart<initialEnd&&atLocalMidnight(edit.start,zone)&&atLocalMidnight(edit.end,zone);
    const allDay=check('All day',editAllDay);
    // All day swaps the two times for one range of days (the shared date picker), carrying the days across.
    const first=field('First day','date',initialStart.slice(0,10),{required:true});
    const last=field('Last day','date',editAllDay?lastIncludedDate(initialEnd):initialEnd.slice(0,10),{required:true}),days=dateRange('Dates',first,last);
    const sync=()=>{const on=allDay.input.checked;days.hidden=!on;start.wrap.hidden=end.wrap.hidden=on;
      for(const f of [first,last])f.input.disabled=!on;for(const f of [start,end])f.input.disabled=on;};
    const put=(f:{input:HTMLInputElement},v:string)=>{if(!v||dateValue(f.input)===v)return;setDateValue(f.input,v);f.input.dispatchEvent(new Event('change',{bubbles:true}));};
    // Switching keeps the dates typed so far (and the times, when switching back).
    let times=['08:00','16:00'];
    allDay.input.addEventListener('change',()=>{
      if(allDay.input.checked){const s=dateValue(start.input),e=dateValue(end.input);times=[s.slice(11)||times[0],e.slice(11)||times[1]];put(first,s.slice(0,10));put(last,e.slice(0,10));}
      else{put(start,`${dateValue(first.input)}T${times[0]}`);put(end,`${dateValue(last.input)}T${times[1]}`);}
      sync();
    });sync();
    // On a new request, moving the first day moves the last by the same number of days (never before it).
    const follow=(a:{input:HTMLInputElement},b:{input:HTMLInputElement},date:(v:string)=>string,set:(v:string,d:string)=>string)=>{let was=date(dateValue(a.input));
      a.input.addEventListener('change',()=>{const now=date(dateValue(a.input)),bVal=dateValue(b.input),end=date(bVal);if(!now||!was||!end){was=now;return;}
        const shift=Math.round((Date.parse(now)-Date.parse(was))/864e5),moved=shiftDays(end,shift);
        if(shift)put(b,set(bVal,moved<now?now:moved));was=now;});};
    const shiftDays=(d:string,n:number)=>{const x=new Date(d+'T12:00:00Z');x.setUTCDate(x.getUTCDate()+n);return x.toISOString().slice(0,10);};
    if(!edit){follow(first,last,v=>v,(_,d)=>d);follow(start,end,v=>v.slice(0,10),(v,d)=>d+v.slice(10));}
    const lead=[...(many?[many.wrap]:canChoose&&!edit?[person.wrap]:[]),...(requestOnly?(kinds.length>1?[requestKind.wrap]:[]):[kind.wrap]),leaveType.wrap];
    // From and until stay side by side: All day takes the whole row unless a field before it fills the other half.
    const syncType=()=>{const on=isLeave();leaveType.wrap.hidden=!on;leaveType.input.disabled=!on;
      allDay.wrap.classList.toggle('span-2',lead.filter(x=>x!==many?.wrap&&!x.hidden).length%2===0);};  // People (many) is a whole row
    // Leave starts as whole days and other kinds as times, until the person sets All day themselves.
    let chosen=!!edit;allDay.input.addEventListener('change',e=>{if(e.isTrusted)chosen=true;});
    const follows=()=>{if(chosen||allDay.input.checked===isLeave())return;allDay.input.checked=isLeave();allDay.input.dispatchEvent(new Event('change'));};
    requestKind.input.addEventListener('change',syncType);kind.input.addEventListener('change',syncType);syncType();
    for(const k of [requestKind,kind])k.input.addEventListener('change',follows);follows();
    const nextDay=(d:string)=>{const x=new Date(d+'T12:00:00Z');x.setUTCDate(x.getUTCDate()+1);return x.toISOString().slice(0,10);};
    const dates=()=>{
      const whole=allDay.input.checked;
      const fDay=dateValue(first.input),lDay=dateValue(last.input);
      const from=whole?fDay&&fDay+'T00:00':dateValue(start.input);
      const until=whole?lDay&&nextDay(lDay)+'T00:00':dateValue(end.input);
      const saved=whole===editAllDay?edit:undefined;
      return {from,until,whole,savedStart:saved&&from===initialStart?String(saved.start):undefined,
        savedEnd:saved&&until===initialEnd?String(saved.end):undefined};
    };
    const fields=()=>({person:String(edit?.person_id||person.input.value),...dates(),
      kind:requestOnly?requestKind.input.value:kind.input.value,leaveType:isLeave()?leaveType.input.value:null});
    const clash=requestOnly?requestClash(ctx,form,fields,edit?.id):null;
    form.append(...lead,allDay.wrap,start.wrap,end.wrap,days,reason.wrap,...(clash?[clash.wrap]:[]));
    if(many)leavePreview(ctx,form,()=>({...fields(),people:many.values()}),isLeave);
    return async()=>{
      const input=fields(),ids=many?many.values():[input.person],private_reason=reason.input.value;
      if(!ids.length)throw new Error('Choose at least one person.');
      const range=await resolveRequestInterval(input);
      if(clash&&await clash.duplicate(input,range))throw new Error(input.person===ctx.me.person_id?'You already asked for exactly this. Open it under Requests instead of sending it again.':'This person already has exactly this request. Open it under Requests instead of sending it again.');
      const common={...range,private_reason,kind:input.kind,leave_type_id:input.leaveType};
      if(ids.length>1){
        await runBulk({collection:'availability',noun:['leave record','leave records'],message:n=>`Saved for ${plural(n,'person','people')}. Review pending requests and staffing gaps.`,onDone:()=>ctx.refresh(),
          body:{item_kind:'availability.record',common,items:ids.map(id=>({payload:{person_id:id}})),reason:'Leave recorded for several people'}});return;}
      const result=await command<{message:string;approval_required?:boolean;warnings?:string[]}>(edit?'request.edit':requestOnly?'request.create':'availability.record',{person_id:ids[0],...common},edit?.id,edit?.revision);
      if(result.approval_required)notify(result.message);
      else notify(requestOnly?[edit?'Request updated. It is still waiting for a decision.':'Request submitted, not yet approved.',...(result.warnings?.length?['Warning:',...result.warnings]:[])].join(' '):'Leave recorded. Check the rota for gaps and arrange cover.',requestOnly&&result.warnings?.length?'warning':undefined);
      await ctx.refresh();};
}
type RequestDates={from:string;until:string;whole:boolean;savedStart?:string;savedEnd?:string};
const atLocalMidnight=(value:string,zone:string)=>value.slice(16)===':00+00:00'&&startsDay(value,zone);
async function resolveRequestInterval({from,until,whole,savedStart,savedEnd}:RequestDates){
  const [start,end]=await Promise.all([savedStart??instant(from,whole),savedEnd??instant(until,whole)]);
  return {start,end};
}
/** Only the recording form can inspect a rota. Its private reason never enters this read. */
function leavePreview(ctx:Context,form:HTMLElement,read:()=>RequestDates&{people:string[];kind:string;leaveType:string|null},isLeave:()=>boolean){
  const zone=ctx.me.organisation.timezone;
  const choice=el('div',{class:'span-2'}),results=el('div',{class:'field span-2','aria-live':'polite'});
  let revision=0,rota:HTMLSelectElement|undefined;
  const preview=button('Preview impact',async()=>{
    const input=read(),turn=++revision;
    const current=()=>turn===revision&&alive(box);
    results.replaceChildren();
    if(!input.people.length)throw new Error('Choose at least one person.');
    if(!input.leaveType)throw new Error('Choose a leave type.');
    if(!input.from||!input.until)throw new Error('Choose the start and end dates.');
    const range=await resolveRequestInterval(input);
    if(!current())return;
    if(!(Date.parse(range.start)<Date.parse(range.end)))throw new Error('End must follow start.');
    if(!rota){
      // A session whose last hours overlap the leave may start on the preceding rota.
      const start=toLocal(new Date(Date.parse(range.start)-MAX_DUTY_DURATION_MINUTES*60000).toISOString(),zone).slice(0,10);
      const end=addDays(toLocal(new Date(Date.parse(range.end)-1).toISOString(),zone).slice(0,10),1);
      const choices:Choice[]=[];
      for(;;){
        const page=await get<{workspaces:Row[];has_more:boolean}>(`/api/workspaces?current_only=true&start=${start}&end=${end}&offset=${choices.length}`,{fresh:true});
        if(!current())return;
        for(const w of page.workspaces)choices.push({value:w.id,label:`${w.name} · ${w.status} · ${dayRange(w.starts_on,lastIncludedDate(w.ends_on))}`});
        if(!page.has_more)break;
      }
      if(!choices.length){results.append(note('No rotas to check for these dates.'));return;}
      const picker=select('Rota to preview',choices,choices.length===1?choices[0].value:'',false,'Choose a rota');
      rota=picker.input;
      choice.replaceChildren(picker.wrap);
      rota.addEventListener('change',()=>{revision++;results.replaceChildren();if(rota?.value)preview.click();});
    }
    if(!rota.value){rota.focus();return;}
    const body:LeaveSimulationInput={...range,person_ids:input.people,leave_type_id:input.leaveType,kind:input.kind as LeaveSimulationInput['kind']};
    const impact=await previewLeave(rota.value,body);
    if(current())results.replaceChildren(...impactRows(ctx,impact));
  },'secondary small');
  const box=el('div',{class:'form-grid'},choice,preview,results);
  const reset=(e?:Event)=>{
    if(e?.target instanceof HTMLTextAreaElement||e?.target instanceof Node&&box.contains(e.target))return;
    box.hidden=!isLeave();
    revision++;rota=undefined;choice.replaceChildren();results.replaceChildren();
  };
  form.addEventListener('change',reset);form.addEventListener('input',reset);reset();form.append(box);
}

function impactRows(ctx:Context,result:LeaveSimulation){
  const rows:HTMLElement[]=[el('strong',{},'Preview only · No leave or notes saved')];
  const area={cover:'Cover',supervision:'Supervision',unavailable:'Duty during leave'};
  const changes=(label:string,items:LeaveSimulation['after'])=>{
    if(!items.length)return;
    rows.push(el('div',{},label),issueList(items.map(f=>{
      const handover=f.code==='HANDOVER_OVERLAP';
      const words=handover?'Handover too short':plainCode(f.code)||area[f.area];
      const amount=f.available!=null&&f.required!=null?`${f.available} of ${f.required}${handover?' continuous minutes':''}`:'';
      const where=[f.start&&spanLabel(f.start,f.end,ctx.me.organisation.timezone),amount].filter(Boolean).join(' · ');
      return {severity:f.severity,code:f.code,words,where};
    }),{label,interactive:false,limit:ISSUE_LIST_LIMIT,expand:true}));
  };
  if(result.rules_note)rows.push(note(result.rules_note,'warning'));
  changes('With leave',result.after);
  changes('Before leave',result.before);
  if(!result.counts_as_unavailable)rows.push(note('This leave type does not block duties.'));
  if(result.rules_note)return rows;
  if(result.counts_as_unavailable&&!result.after.length&&!result.before.length)rows.push(note('No change to cover or supervision warnings.'));
  if(!result.quotas_complete)rows.push(note('Quota check incomplete. Check the rota before deciding.','warning'));
  else if(!result.quota_changes.length)rows.push(el('small',{class:'muted'},'No quota changes'));
  else{
    const names=new Map(all(ctx,'people').map(p=>[p.id,fullNameOf(p)]));
    const value=(q:LeaveQuotaValue|null)=>q?`${q.actual} of ${q.amount} · ${q.status.replaceAll('_',' ')}`:'Does not apply';
    rows.push(el('div',{},'Quota changes'),allRows(result.quota_changes.map(q=>()=>el('li',{},
      [names.get(q.person_id),dayRange(q.starts_on,lastIncludedDate(q.ends_on)),quotaUnits[q.metric],q.comparison].join(' · '),
      el('div',{},`${value(q.before)} → ${value(q.after)}`))),ISSUE_LIST_LIMIT,'request-duty-list'));
  }
  return rows;
}

/** Every waiting or approved leave/other request of one person, page by page (the API pages at 200): a copy at row 201
 *  is still a copy. */
async function allRequests(person:string):Promise<Row[]>{
  const out:Row[]=[];
  for(;;){const page=await get<Row>('/api/requests/all?'+new URLSearchParams({person_id:person,type:'leave,other',status:'waiting,approved',limit:'200',offset:String(out.length)}));
    const items=(page.items||[]) as Row[];out.push(...items);if(items.length<200||out.length>=(page.total??0))return out;}
}
/** Exclusive calendar day windows (at most `maxDays` each) covering a request interval for /api/calendar reads; null if
 *  the span exceeds the read cap so callers never report an unchecked tail as free of duties. */
export function calendarWindows(from:string,until:string,endsAtMidnight:boolean,maxDays=31):{start:string;end:string}[]|null{
  const startDay=from.slice(0,10),rawEnd=until.slice(0,10);
  const endDay=endsAtMidnight?rawEnd:addDays(rawEnd,1);
  if(!startDay||!endDay||endDay<=startDay)return [];
  const out:{start:string;end:string}[]=[];
  for(let cur=startDay;cur<endDay;){
    if(out.length>=20)return null;
    const step=addDays(cur,maxDays);
    const next=step<endDay?step:endDay;
    out.push({start:cur,end:next});
    cur=next;
  }
  return out;
}
/** Published duties of `personId` overlapping [start, end), deduplicated across calendar windows and ordered by start. */
export function overlappingPublishedDuties(events:readonly Row[],personId:string,start:string,end:string):Row[]{
  const lo=Date.parse(start),hi=Date.parse(end);
  if(!(lo<hi))return [];
  const seen=new Set<string>(),out:Row[]=[];
  for(const e of events){
    if(e.kind!=='duty'||e.person_id!==personId||e.cancelled)continue;
    const a=Date.parse(String(e.start)),b=Date.parse(String(e.end));
    if(!(a<hi&&b>lo))continue;
    const key=JSON.stringify([e.source_id||'',e.id]);
    if(seen.has(key))continue;
    seen.add(key);out.push(e);
  }
  return out.sort((a,b)=>Date.parse(String(a.start))-Date.parse(String(b.start)));
}
/** Before a request is sent (R-05): the person's own duties and open requests its dates overlap, read again a moment
 *  after the dates change, and whether it is an exact copy of one already waiting or approved (Send then refuses it). */
function requestClash(ctx:Context,form:HTMLElement,read:()=>RequestDates&{person:string;kind:string;leaveType:string|null},excluded?:string){
  const wrap=el('div',{class:'span-2 request-clash','aria-live':'polite'}),zone=ctx.me.organisation.timezone;
  let asked=0,timer=0,seen='';
  const look=async(x=read(),resolved?:Awaited<ReturnType<typeof resolveRequestInterval>>)=>{
    if(!resolved&&!alive(wrap))return false;
    const fingerprint=JSON.stringify(x);
    if(!resolved&&fingerprint===seen)return false;
    seen=fingerprint;const turn=++asked;
    const retry=()=>{seen='';void look().catch(reportError);};
    const unavailable=(name:string,error:unknown)=>unavailableNote(name,error,{retry,what:name,compact:true});
    const interval=await readOutcome(async()=>x.person&&x.from&&x.until?(resolved??resolveRequestInterval(x)):null);
    if(interval.status==='unavailable'){
      if(turn===asked&&alive(wrap))wrap.replaceChildren(unavailable('the request dates',interval.error));
      return null;
    }
    const range=interval.data;
    const lo=range?Date.parse(range.start):NaN,hi=range?Date.parse(range.end):NaN;
    if(!range||!(lo<hi)){if(turn===asked&&alive(wrap))wrap.replaceChildren();return false;}
    const endsAtMidnight=atLocalMidnight(range.end,zone);
    const windows=calendarWindows(x.from,x.until,endsAtMidnight);
    const readCalendar=async():Promise<Row[]|null>=>{
      if(!windows)return null;
      if(!windows.length)return [];
      const pages=await Promise.all(windows.map(days=>get<Row>('/api/calendar?'+new URLSearchParams({...days,person_id:x.person}))));
      return pages.flatMap(p=>(p?.events||[]) as Row[]);
    };
    const [calendar,requests]=await Promise.all([readOutcome(readCalendar),readOutcome(()=>allRequests(x.person))]);
    const events=calendar.status==='unavailable'?null:calendar.data;
    // Request records and resolved times use the same UTC ISO format, including fractional seconds.
    const mine=requests.status==='unavailable'?[]:requests.data.filter(r=>r.id!==excluded&&(r.source==='request'||r.source==='availability'));
    // Only the server can rule out a duplicate when its preview is unavailable.
    const copy=requests.status==='unavailable'?null:mine.some(r=>r.source==='request'&&r.kind===x.kind&&(r.leave_type_id??null)===(x.leaveType||null)&&r.start===range.start&&r.end===range.end);
    if(turn!==asked||!alive(wrap))return copy;
    const over=(r:Row)=>Date.parse(String(r.start))<hi&&Date.parse(String(r.end))>lo;
    // Only a duty still to come can need cover: the approver's list counts the same (services/availability.py `_impact`).
    const all=events?overlappingPublishedDuties(events,x.person,range.start,range.end):[],now=Date.now();
    const duties=hi>now?all.filter(d=>Date.parse(String(d.end))>now):[],past=all.length-duties.length;
    const others=mine.filter(over);
    const when=(r:Row)=>spanLabel(r.start,r.end,zone);
    // Filing for someone else (a coordinator): the notes name them, never "you".
    const own=x.person===ctx.me.person_id,name=own?'':fullNameOf(lookup(ctx,'people',x.person))||'This person';
    const dutyRows=allRows(duties.map(d=>()=>el('li',{},`${when(d)} · ${d.label} · ${d.location_name}`)),3,'request-duty-list');
    wrap.replaceChildren(...(copy?[note(own?'You already asked for exactly this, so it cannot be sent again.':`${name} already has exactly this request, so it cannot be sent again.`,'warning')]:[]),
      ...(requests.status==='unavailable'?[unavailable('duplicate or overlapping requests',requests.error)]:[]),
      calendar.status==='unavailable'?unavailable('duties on these dates',calendar.error):duties.length?el('div',{},
        note(own?`On these dates you have ${plural(duties.length,'duty','duties')}. If it is approved, your coordinator arranges cover.`
          :`On these dates ${name} has ${plural(duties.length,'duty','duties')}. If it is approved, arrange cover.`,'warning'),dutyRows)
        :note(events?past?`${own?'Your':name+'’s'} ${past===1?'duty on these dates is':'duties on these dates are'} already over: no cover is needed.`
            :(own?'No duty of yours on these dates.':`${name} has no duty on these dates.`):own?'Your duties on these dates could not be checked.':`${name}’s duties on these dates could not be checked.`,'info'),
      ...(others.length&&!copy?[note(`${own?'You already have':name+' already has'} ${plural(others.length,'request')} on these dates: ${others.slice(0,3).map(r=>`${leaveTypeName(r)||'Request'} ${when(r)}`).join('; ')}.`,'info')]:[]));
    return copy;
  };
  const later=()=>{
    window.clearTimeout(timer);
    if(seen&&JSON.stringify(read())!==seen){++asked;seen='';wrap.replaceChildren();}
    timer=window.setTimeout(()=>void look().catch(reportError),400);
  };
  form.addEventListener('change',later);form.addEventListener('input',later);later();
  return {wrap,duplicate:look};
}
