import {relationshipForm,shiftForm} from './openers.js';
import {LEGEND_ORDER,legendMark,markOrder,markTag,type Legend,phoneQuery,el,legend,icon,iconButton,withIcon,badge,popover,field,area,select,distinct,button,note,empty,sectionHead,table,formDialog,formInto,showDialog,confirmAction,notify,labelOf,formatDate,formatDay,formatTime,toLocal,plural,routineReason,bidi,type Choice,type Tone,hostLegend,PAGE_WHY} from './dom.js';
import {LEVEL_WORDS} from './issue_marker.js';
import {fullNameOf} from './person_label.js';
import {get} from './api.js';
import {calendarPeriod,filterShifts,touchesAnyDay,isWeekend,isClosed,absentFrom,awayOn,usualAbsenceWords,coverageProjection,coverageText,ownDutyCoverage,staffingTally,staffingWords,waitingWords,type StaffingTally,type PlanRange,heldCheck,findingsNow,coverageNow,coverageIndex,outOfDate,checkWords,waitsForCheck,coverageRowsOf,hasCheck,paperCounts} from './planner_logic.js';
import {scheduleFacts,type Trouble} from './schedule_facts.js';
import {checkNow,checkShown,draftImpact} from './draft_impact.js';
import {type Context} from './forms.js';
import {supervisorChoice,supervisorReads,unsupervised,type MatchesSeat} from './supervisor_options.js';
import {selectSearch} from './picker.js';
import type {PlannerSession,Row,WorkspaceData} from './types.js';
import {ABSENT_WORD,SESSION_STATE_LABELS,type Command,type PlannerViewDefinition} from './generated.js';
import {personPill} from './person_pill.js';
import {plannerPanels,weekGrid,patchWeekGrid,dayAgenda,sessionItems,showPairs,teamLayout,drawnPeople,periodNav,periodTitle,coverOf,openPlaces,type WeekHooks,markWeekend,uncountedNote,lockMark,waitMark} from './planner_week.js';
import {dataTable,type Column} from './table_view.js';
import {workbenchOn} from './wb_switch.js';
import {weekLayoutNow,weekView,dutyColour} from './week_state.js';
import {teamParts,teamGroups} from './planner_teams.js';
import {teamView,teamProblem,problemSaid,rankOn} from './team_view.js';
import {pillList,columnSizing} from './table_menu.js';
import {coverageCell} from './planner_logic.js';
import {peopleTimeline} from './planner_people.js';
import {scoreChange} from './score.js';
import {compareDetail} from './fairness.js';
import {tag} from './planner_rules.js';
import {clashesOf,sessionNow} from './double_booking.js';
import {dayTitle} from './rota_rule_words.js';
import {scheduleEmpty,scheduleEmptyWords} from './schedule.js';
import {issueGlyph,SEVERITY_WORDS} from './issue_marker.js';


function describe(ctx:Context,shift:Row|null){
  if(!shift)return 'No session';
  const zone=ctx.me.organisation.timezone;
  const people=shift.participants.flatMap((p:Row,i:number)=>[i?', ':'',bidi(fullNameOf(ctx.catalogues.people.find(person=>person.id===p.person_id)))]);
  return el('span',{},bidi(shift.type_snapshot.name),` · ${formatDate(shift.start,zone)} ${formatTime(shift.start,zone)} → ${formatDate(shift.end,zone)} ${formatTime(shift.end,zone)} · `,...(people.length?people:['Unstaffed']),` · ${shift.cancelled?'Closed · '+(shift.cancellation_reason||'Reason not recorded'):'Open'} · ${shift.locked?'Locked':'Unlocked'}`);
}

function impactTable(ctx:Context,changes:Row[]){
  return table(['Difference','Before','After','Changed fields'],changes.map(change=>[
    change.kind,describe(ctx,change.before),describe(ctx,change.after),change.fields.join(', ')||'Whole session']));
}

function openForMove(data:WorkspaceData,cover:ReturnType<typeof coverOf>,shift:Row):number{
  const c=cover.get(shift.id);
  if(c)return openPlaces(c);
  if(data.workspace.validation)return 0;
  const reqs=(shift.type_snapshot?.definition?.requirements||[]) as Row[];
  const min=reqs.reduce((n,r)=>Math.max(n,Number(r.minimum||0)),0);
  return Math.max(0,min-(shift.participants||[]).length);
}

function moveSource(data:WorkspaceData,assignmentId:string,hint?:PlannerSession){
  const holds=(s:PlannerSession)=>!s.context&&(s.participants||[]).some(p=>p.id===assignmentId);
  const source=hint&&holds(hint)?hint:data.shifts.find(holds)||null;
  const seat=source?(source.participants||[]).find(p=>p.id===assignmentId)||null:null;
  return {source,seat};
}

function isMoveTargetEligible(data:WorkspaceData,cover:ReturnType<typeof coverOf>,source:Row,seat:{person_id:string},target:Row):boolean{
  return !target.context&&target.id!==source.id&&!target.locked&&!isClosed(target)
    &&!(target.participants||[]).some((p:{person_id:string})=>p.person_id===seat.person_id)
    &&openForMove(data,cover,target)>0;
}

// Edits and optimistic saves replace the draft or its shifts. A pending check can also end in the same
// revision, changing the effective rows without replacing the validation. Never keep a source or target decision.
function moveCoverage(data:WorkspaceData,sourceId:string){
  const {workspace,shifts,participantsFiltered}=data,{id,revision,status}=workspace,check=heldCheck(workspace);
  const n=shifts.length,rows=check.coverage.length,findings=check.findings.length;
  // Month cells can contain a full day's sessions. Find the rows once per drag, then read the live
  // rows at those positions. A single check (e.g. a drop on one place) needs no index.
  let positions:Map<string,number>|undefined;
  const at=(id:string)=>{
    if(!positions){positions=new Map();for(const [i,s] of shifts.entries())if(!s.context)positions.set(s.id,i);}
    return shifts[positions.get(id)??-1];
  };
  return {cover:coverOf(data),at,sourceId,current:(d:WorkspaceData)=>d===data&&d.workspace===workspace&&workspace.id===id&&workspace.revision===revision
    &&workspace.status===status&&d.shifts===shifts&&shifts.length===n&&d.participantsFiltered===participantsFiltered
    &&heldCheck(workspace)===check&&check.coverage.length===rows&&check.findings.length===findings};
}

/** Whether a dragged draft assignment can drop onto an open-place session target (mirrors planning.move guards). */
export function canDropMoveTarget(data:WorkspaceData,assignmentId:string,targetShiftId:string,hover?:{coverage?:ReturnType<typeof moveCoverage>}):boolean{
  if(!assignmentId||!targetShiftId)return false;
  const prior=hover?.coverage?.current(data)?hover.coverage:undefined;
  const {source,seat}=moveSource(data,assignmentId,prior?.at(prior.sourceId));
  if(!source||!seat||source.locked||isClosed(source))return false;
  const hint=prior?.at(targetShiftId);
  const target=hint?.id===targetShiftId&&!hint.context?hint:data.shifts.find(s=>!s.context&&s.id===targetShiftId);
  if(!target)return false;
  if(hover&&!prior)hover.coverage=moveCoverage(data,source.id);
  return isMoveTargetEligible(data,hover?.coverage?.cover??coverOf(data),source,seat,target);
}

/** Why a drop on a cell with these sessions moves nobody ('' when it was put back where it came from). */
export function dropWords(data:WorkspaceData,assignmentId:string,ids:string[]):string{
  const {source,seat}=moveSource(data,assignmentId);
  if(!source||!seat||ids.includes(String(source.id)))return '';
  if(source.locked)return 'Unlock this session before moving someone from it.';
  const here=data.shifts.filter(s=>ids.includes(String(s.id))),own=here.filter(s=>!s.context);
  if(!here.length)return 'No session here. Drop on a session with an open place, or on a person to exchange.';
  if(!own.length)return 'Not part of this draft, so nobody can be moved here.';
  if(own.every(isClosed))return 'This session is closed. Reopen it first.';
  if(own.every(s=>s.locked||isClosed(s)))return 'This session is locked. Unlock it first.';
  if(own.some(s=>(s.participants||[]).some((p:{person_id:string})=>p.person_id===seat.person_id)))return 'Already works in this session.';
  return 'No open place here. Drop on a person to exchange.';
}

/** Eligible unlocked open destination sessions in the same draft, sorted chronologically and grouped by day. */
export function moveTargetOptions(ctx:Context,data:WorkspaceData,assignmentId:string):{source:Row|null;seat:{id:string;person_id:string}|null;choices:Choice[]}{
  const {source,seat}=moveSource(data,assignmentId);
  if(!source||!seat)return {source:null,seat:null,choices:[]};
  if(source.locked||isClosed(source))return {source,seat,choices:[]};
  const cover=coverOf(data),zone=ctx.me.organisation.timezone;
  const locations=new Map((ctx.catalogues.locations||[]).map(l=>[l.id,l]));
  const dayByIso=new Map<string,string>(),timeByIso=new Map<string,string>();
  const dayOf=(iso:string)=>{let d=dayByIso.get(iso);if(d===undefined){d=formatDay(iso,zone);dayByIso.set(iso,d);}return d;};
  const timeOf=(iso:string)=>{let t=timeByIso.get(iso);if(t===undefined){t=formatTime(iso,zone);timeByIso.set(iso,t);}return t;};
  const choices=data.shifts
    .filter(s=>isMoveTargetEligible(data,cover,source,seat,s))
    .sort((a,b)=>{
      const as=String(a.start),bs=String(b.start);
      if(as!==bs)return as<bs?-1:1;
      const ai=String(a.id),bi=String(b.id);
      return ai<bi?-1:ai>bi?1:0;
    })
    .map(s=>{
      const place=labelOf(locations.get(s.location_id));
      const open=openForMove(data,cover,s);
      const day=dayOf(s.start);
      return {
        value:String(s.id),
        label:`${day} · ${timeOf(s.start)}–${timeOf(s.end)} · ${s.type_snapshot.name}${place?' · '+place:''}`,
        group:day,
        hint:open>0?plural(open,'open place'):undefined,
      };
    });
  return {source,seat,choices};
}

/** Move one unlocked draft placement atomically (draft.move) with live preview, stale fingerprint guard and single Undo. */
export function moveAssignmentDialog(ctx:Context,data:WorkspaceData,assignmentId:string,targetShiftId=''){
  const {source,seat,choices}=moveTargetOptions(ctx,data,assignmentId);
  if(!source||!seat){notify('This assignment is no longer in the draft.','warning');return;}
  if(source.locked){notify('Unlock this session before moving someone from it.','warning');return;}
  if(isClosed(source)){notify('Reopen this session before moving someone from it.','warning');return;}
  if(!choices.length){notify('No unlocked session with an open place is available in this draft.','info');return;}
  const personName=fullNameOf((ctx.catalogues.people||[]).find(p=>p.id===seat.person_id));
  const zone=ctx.me.organisation.timezone;
  const sourcePlace=labelOf((ctx.catalogues.locations||[]).find(l=>l.id===source.location_id));
  const fromLine=[bidi(personName),` · ${formatDay(source.start,zone)} · `,bidi(source.type_snapshot.name),` ${formatTime(source.start,zone)}–${formatTime(source.end,zone)}`,...(sourcePlace?[' · ',bidi(sourcePlace)]:[])];
  if(targetShiftId&&!choices.some(c=>c.value===targetShiftId)){
    notify('This session no longer has an available place.','warning');return;
  }
  showDialog(['Move ',bidi(personName)],'',(body,close,tryClose,onClose)=>formInto(body,close,tryClose,form=>{
    const from=el('div',{class:'field span-2'},el('span',{class:'field-label'},'From'),el('strong',{},...fromLine));
    const deferTargets=choices.length>80&&typeof window!=='undefined'&&typeof requestAnimationFrame==='function';
    const distinctChoices=deferTargets?distinct(choices):choices;
    const initialChoices=deferTargets?(targetShiftId?distinctChoices.filter(c=>c.value===targetShiftId):[]):choices;
    const target=select('Move to session',initialChoices,targetShiftId,true,'Not specified',!deferTargets);
    target.wrap.classList.add('span-2');
    if(deferTargets){
      let populated=false,frame=0,timer=0;
      const events=['mousedown','touchstart','click','keydown'] as const;
      const detach=()=>{
        if(frame){cancelAnimationFrame(frame);frame=0;}
        if(timer){clearTimeout(timer);timer=0;}
        for(const type of events)window.removeEventListener(type,beforeOpen,true);
      };
      const populate=()=>{
        if(populated)return;
        populated=true;
        detach();
        if(!target.input.isConnected)return;
        const current=target.input.value,nodes:Node[]=[];
        if(!current&&!distinctChoices.some(c=>c.value===''))nodes.push(el('option',{value:'',disabled:true,hidden:true,selected:true},'Choose…'));
        const groups=new Map<string,HTMLElement>();
        for(const c of distinctChoices){
          const placed=c.group&&c.groupOrder!==undefined;
          const option=el('option',{value:c.value,selected:c.value===current,disabled:!!c.disabled,...(c.hint?{'data-hint':c.hint}:{}),...(c.divider?{'data-divider':''}:{}),
            ...(placed?{'data-group':c.group!,'data-group-order':String(c.groupOrder)}:{})},c.label);
          if(!c.group||placed){nodes.push(option);continue;}
          let g=groups.get(c.group);if(!g){g=el('optgroup',{label:c.group});groups.set(c.group,g);nodes.push(g);}
          g.append(option);
        }
        target.input.replaceChildren(...nodes);
        target.input.value=current;
      };
      const beforeOpen=(e:Event)=>{const n=e.target;if(n===target.input||(n instanceof Node&&target.wrap.contains(n)))populate();};
      for(const type of events)window.addEventListener(type,beforeOpen,true);
      frame=requestAnimationFrame(()=>{frame=0;timer=window.setTimeout(populate,0);});
      onClose(()=>{populated=true;detach();});
    }
    const reason=area('Change reason','',2);reason.input.maxLength=500;
    const named=select('Named supervisor',[],'',true,'Choose…',false);
    let destination=target.input.value;
    // Move checks retained links at both ends. Changing the moving person's choices cannot repair them.
    const blocked=new Map<string,string[]>();
    let unmatched=false;
    const repair=el('div',{'aria-live':'polite'});
    target.wrap.append(repair);
    const reads=supervisorReads(form,ctx,data.workspace,'move',()=>decision.available()||blocked.size>0||unmatched,()=>ordinary(),
      {opened:()=>[source,...data.shifts.filter(s=>!s.context&&s.id===target.input.value&&s.id!==source.id)]});
    onClose(reads.dispose);
    const ordinary=()=>{const shift=data.shifts.find(s=>s.id===destination);return !!shift&&unsupervised(ctx,shift.assignment_type_id,shift);};
    const needsRepair=()=>unmatched||blocked.has(source.id)||blocked.has(destination);
    const showRepair=()=>{
      repair.replaceChildren();
      if(!needsRepair())return;
      const warning=note('','warning');
      for(const id of [source.id,destination]){
        const names=(blocked.get(id)??[]).flatMap(personId=>{
          const person=ctx.catalogues.people.find(row=>row.id===personId);
          return person?[bidi(fullNameOf(person))]:[];
        });
        if(names.length)warning.append(`Edit the ${id===source.id?'source':'destination'} session to repair the saved supervisor link for `,
          ...names.flatMap((name,i)=>i?[', ',name]:[name]),'. ');
      }
      if(!warning.textContent)warning.append('Check the saved supervisor links in both sessions. ');
      warning.append('Then reopen Move.');
      repair.append(warning);
    };
    form.addEventListener('supervisors-stale',event=>{
      const seats=(event as CustomEvent<MatchesSeat|undefined>).detail;
      if(seats&&reads.valid()){
        const matches=(session?:Row):string[]=>(session?.participants||[]).filter((p:Row)=>
          p.id!==assignmentId&&p.person_id&&seats(p.id,p.person_id)).map((p:Row)=>p.person_id);
        const origin=matches(source);
        if(origin.length)blocked.set(source.id,origin);
        const targetSeats=matches(data.shifts.find(s=>s.id===destination));
        if(targetSeats.length)blocked.set(destination,targetSeats);
        if(!origin.length&&!targetSeats.length)unmatched=true;
      }else{
        // The catalogue can still contain a name after its authority expires. Keep only the block.
        for(const id of blocked.keys())blocked.set(id,[]);
      }
      showRepair();
    });
    const validTarget=()=>destination===target.input.value
      &&canDropMoveTarget(data,assignmentId,destination);
    const supervisorName=(id:string)=>{
      const target=data.shifts.find(s=>s.id===destination);
      const person=ctx.catalogues.people.find(p=>p.id===id);
      return person&&target?.participants.some(p=>p.person_id===id)?fullNameOf(person):undefined;
    };
    const decision=supervisorChoice(form,ctx,named,reads,()=>{
      if(destination!==target.input.value){reads.clear();destination=target.input.value;named.input.value='';}
      showRepair();
      const managed=!!destination&&!needsRepair()&&!ordinary();
      named.wrap.hidden=!managed;
      if(!managed)named.input.disabled=true;
      return managed;
    },async()=>{
      reads.requireAccess();
      if(!validTarget())throw new Error('Choose a session with an open place.');
      return {workspace_id:data.workspace.id,expected_revision:reads.revision(),trainee_person_id:seat.person_id,
        shift_id:destination,move_assignment_id:assignmentId};
    },selectSearch(named.input,()=>undefined),who=>relationshipForm(ctx,'grant',who,reads.granted),supervisorName);
    form.append(from,target.wrap,named.wrap);
    for(const event of ['input','change','credentials-changed'])form.addEventListener(event,e=>{
      if(e.type==='credentials-changed')reads.clear();
      if(destination!==target.input.value||e.type==='credentials-changed')decision.refresh();
    });
    decision.refresh();
    const save=draftImpact(form,ctx,async()=>{
      if(!target.input.value)throw new Error('Choose the session to move to.');
      await reads.settled();
      if(needsRepair())throw new Error('Repair the saved supervisor link, then reopen Move.');
      await decision.check();
      reads.requireAccess();
      if(!validTarget())throw new Error('Choose a session with an open place.');
      return {kind:'draft.move',expected_revision:reads.revision(),payload:{
        workspace_id:data.workspace.id,assignment_id:assignmentId,target_shift_id:target.input.value,
        ...(!named.wrap.hidden&&named.input.value?{supervisor_person_id:named.input.value}:{}),reason:routineReason(reason.input.value),
      }};
    },'quiet',()=>[source.id,target.input.value].filter(Boolean),undefined,()=>!!target.input.value&&!needsRepair()&&decision.ready(),reads);
    form.append(reason.wrap);
    return async()=>{await save();notify(`${personName} moved to the selected session.`);};
  },'Move'));
}

const BULK_VERBS:Readonly<Record<string,string>>={cancel:'Close',reopen:'Reopen',remove:'Remove',lock:'Lock',unlock:'Unlock',unassign:'Clear people from',refresh_types:'Use current settings for'};
export function bulkImpactDialog(ctx:Context,data:WorkspaceData,ids:string[],action:string,after:()=>void){
  const unique=[...new Set(ids)];
  const title=action==='release_unavailable'?'Prepare automatic cover':`${BULK_VERBS[action]||'Change'} ${plural(unique.length,'session')}`;
  const description=action==='release_unavailable'?'Remove only assignments affected by recorded absence or an external rotation. Sessions remain open; other fixed assignments stay protected. Then run auto-schedule to find eligible cover.':action==='cancel'?'Closed sessions stay visible with your reason and do not count as worked or filled duties. Do not include private leave details.':'Changes this draft only. Nothing is published.';
  formDialog(title,description,form=>{
    const reason=area(action==='cancel'?'Closure reason':'Change reason','',3);reason.input.required=true;reason.input.minLength=3;reason.input.maxLength=500;
    form.append(reason.wrap);
    const save=draftImpact(form,ctx,()=>({kind:'shift.action',expected_revision:data.workspace.revision,
      payload:{workspace_id:data.workspace.id,shift_ids:unique,action,reason:reason.input.value}}),'first',()=>unique);
    form.append(note('A draft can be saved with issues. Its must fix issues are cleared before review.'));
    return async()=>{
      // Pressed before the check was there: it is shown first, and the next press saves what was seen.
      if(!checkShown(form)){await checkNow(form);throw new Error(checkShown(form)?'Look at what this changes, then press again.':'Nothing was saved.');}
      await save();notify('Draft changes saved and checked. Nothing published.');after();
    };
  },title);
}

/** Two rotas side by side: scores, score parts and the sessions that differ. Neither rota changes. The Schedule's
 *  Side by side mode draws it in place; `other` is the rota compared with (picked here too). */
export function comparePanel(ctx:Context,data:WorkspaceData,body:HTMLElement,other='',picked?:(id:string)=>void,
  /** Drawn between the picker and the differences: the two rotas themselves, told which one is compared. */drawn?:{host:HTMLElement;show:(id:string)=>unknown}){
  {
    let workspaceOffset=0,differenceOffset=0;
    const directory=el('div',{}),result=el('div',{});body.append(directory,drawn?.host||'',result);
    const choose=async()=>{
      const page=await get<{workspaces:Row[];total:number;has_more:boolean}>(`/api/workspaces?limit=50&offset=${workspaceOffset}`);
      const others=page.workspaces.filter(w=>w.id!==data.workspace.id);
      if(!others.length&&!workspaceOffset){directory.replaceChildren(empty('No other rota yet','Create or publish another rota to compare with this one.',null,'layers'));return;}
      // Opens on the rota before this one (or another rota of the same period), the usual comparison.
      const before=others.find(w=>w.id===other)||others.filter(w=>w.starts_on<=data.workspace.starts_on).sort((a,b)=>String(b.starts_on).localeCompare(String(a.starts_on)))[0]||others[0];
      const picker=select('Compare with',others.map(w=>({value:w.id,label:`${w.name} · ${w.status}`})),before?.id||'');
      const compare=async(reset=false)=>{
        if(reset)differenceOffset=0;if(!picker.input.value)return;if(reset)drawn?.show(picker.input.value);
        const value=await get<Row>(`/api/workspaces/${data.workspace.id}/compare?other_id=${picker.input.value}&limit=50&offset=${differenceOffset}`);
        const paged=value.has_more||differenceOffset>0;
        result.replaceChildren(sectionHead(`${value.before.name} → ${value.after.name}`,`${value.counts.added} added · ${value.counts.removed} removed · ${value.counts.changed} changed · ${value.unchanged} unchanged`),
          scoreChange(value.scores?.before,value.scores?.after)||el('p',{class:'muted'},'Check both rotas to compare their schedule scores.'),
          compareDetail(value.scores?.detail,value.before.name,value.after.name)||'',
          value.scores?.before&&value.scores?.after&&!(value.scores.before.fresh&&value.scores.after.fresh)?el('p',{class:'muted'},'A score is from an older check; check the rota again for a current score.'):'');
        if(!value.scope_matches)result.append(note('These rotas cover different dates. Keep this in mind when comparing sessions.','warning'));
        if(value.ambiguous_pairing)result.append(note('Some duplicate sessions could not be matched reliably. They appear as additions and removals.','warning'));
        result.append(el('h3',{},'Sessions'),value.changes.length?impactTable(ctx,value.changes):empty('No session differences','Rota settings and approval status are not compared here.'),
          // Paging only when there is more than one page.
          paged?el('div',{class:'actions'},el('span',{},`${value.total} differences`),
            button('Previous',()=>{differenceOffset=Math.max(0,differenceOffset-50);return compare();},'small',{disabled:differenceOffset===0,why:PAGE_WHY.first}),
            button('Next',()=>{differenceOffset+=50;return compare();},'small',{disabled:!value.has_more,why:PAGE_WHY.last})):'');
      };
      // Choosing a rota compares straight away; the first one is compared on opening.
      picker.input.addEventListener('change',()=>{picked?.(picker.input.value);void compare(true).catch(error=>result.replaceChildren(note((error as Error).message,'error',error)));});
      directory.replaceChildren(el('div',{class:'toolbar'},picker.wrap),
        page.has_more||workspaceOffset>0?el('div',{class:'actions'},el('span',{},`${page.total} rotas · page ${workspaceOffset/50+1}`),
          button('Previous rotas',()=>{workspaceOffset=Math.max(0,workspaceOffset-50);return choose();},'small',{disabled:workspaceOffset===0,why:PAGE_WHY.first}),
          button('Next rotas',()=>{workspaceOffset+=50;return choose();},'small',{disabled:!page.has_more,why:PAGE_WHY.last})):'');
      await compare(true);
    };
    void choose().catch(error=>directory.replaceChildren(note((error as Error).message,'error',error)));
  }
}

/** Between what is known of a session in the List and that its check is out of date. */
const WAITS=' · ';
/** The new look's List (`?look=new`) also says how full each session is and how long it lasts, in columns like any other.
 *  Paper and its file never say how full from an old check, as no sheet does. */
function listNumbers(data:WorkspaceData,fresh?:boolean):Column<Row>[]{
  const cover=coverOf(data),checked=weekView.forPrint?paperCounts(data.workspace,fresh):hasCheck(data.workspace),tally=(s:Row)=>staffingTally([cover.get(s.id)],1);
  const filled=(s:Row)=>{const t=tally(s);return isClosed(s)||!checked||!t.need?'':`${t.have}/${t.need}`;};
  const hours=(s:Row)=>Math.round((new Date(s.end).getTime()-new Date(s.start).getTime())/36e3)/100;
  return [{key:'filled',label:'Filled',num:true,text:filled,sort:s=>{const t=tally(s);return checked&&t.need?t.have/t.need:-1;},cell:s=>filled(s)||'—'},
    {key:'hours',label:'Hours',num:true,text:s=>String(hours(s)),sort:hours,cell:s=>String(hours(s))}];
}

/** Incremental in-place patch for the week/month grid view; returns false to fail closed to a full redraw. */
export function patchScheduleView(ctx:Context,target:HTMLElement,data:WorkspaceData,filters:PlannerViewDefinition,layout:string,range:PlanRange,week:WeekHooks,fixed?:ReturnType<typeof calendarPeriod>,dryRun=false,planOut?:{commit?:()=>boolean}):boolean{
  if(layout!=='week'||phoneQuery.matches&&weekLayoutNow()==='agenda')return false;
  const zone=ctx.me.organisation.timezone,period=fixed||calendarPeriod(data.workspace,range,0,ctx.me.organisation.week_start);
  const gaps=new Set(coverageNow(data.workspace).filter(r=>r.status==='gap').map(r=>r.shift_id)),errs=new Set(findingsNow(data.workspace).filter((f:Row)=>f.severity==='error'&&f.shift_id).map((f:Row)=>f.shift_id));
  const visible=filterShifts(data.shifts,ctx.catalogues,filters).filter(s=>(range==='rota'||touchesAnyDay(s,period.days,zone))&&(waitsForCheck(data.workspace,s)||(!weekView.onlyOpen||gaps.has(s.id))&&(!weekView.onlyIssues||errs.has(s.id))));
  const innerPlan=planOut?{} as {commit?:()=>boolean}:undefined;
  const patched=patchWeekGrid(target,ctx,data,visible,week,dryRun,innerPlan);
  if(patched&&dryRun&&planOut&&innerPlan?.commit){
    let run:(()=>boolean)|null=innerPlan.commit;
    let keptIds:string[]|null=visible.map(s=>String(s.id));
    innerPlan.commit=undefined;
    planOut.commit=()=>{
      const fn=run,ids=keptIds;
      run=null;keptIds=null;
      if(!fn)return false;
      const ok=fn();
      if(ok&&ids)weekView.kept=ids;
      return ok;
    };
  }
  if(patched&&!dryRun)weekView.kept=visible.map(s=>String(s.id));
  return patched;
}

/** One view engine: a layout (calendar grid, people, coverage or list) over one range of days. Month and week are the same grid. */
export function scheduleView(ctx:Context,target:HTMLElement,data:WorkspaceData,filters:PlannerViewDefinition,layout:string,range:PlanRange,page:number,onPage:(page:number)=>void,week:WeekHooks,fixed?:ReturnType<typeof calendarPeriod>,
  /** Filters applied before (the Schedule's): People then lists only the people they keep. */filtered=false){
  // The Schedule passes its own period (any days, not bounded by one rota).
  const zone=ctx.me.organisation.timezone,period=fixed||calendarPeriod(data.workspace,range,page,ctx.me.organisation.week_start);
  const v=data.workspace.validation;
  const gaps=new Set(coverageNow(data.workspace).filter(r=>r.status==='gap').map(r=>r.shift_id)),errs=new Set(findingsNow(data.workspace).filter((f:Row)=>f.severity==='error'&&f.shift_id).map((f:Row)=>f.shift_id));
  const visible=filterShifts(data.shifts,ctx.catalogues,filters).filter(s=>(range==='rota'||touchesAnyDay(s,period.days,zone))&&(waitsForCheck(data.workspace,s)||(!weekView.onlyOpen||gaps.has(s.id))&&(!weekView.onlyIssues||errs.has(s.id))));
  // The List and a phone's day list have them all; Week, People and Coverage then say themselves what they draw.
  weekView.kept=visible.map(s=>String(s.id));
  // Every planner layout registers the same panel owner; published renderers never enter this path.
  const narrowed=!!(filtered||filters.search||filters.location_id||filters.assignment_type_id||filters.person_id||weekView.onlyOpen||weekView.onlyIssues);
  const withPanels=(body:HTMLElement)=>{
    const nav=body.querySelector<HTMLElement>('.wk-nav')||target.querySelector<HTMLElement>('.wk-nav');
    if(!week||!nav)return body;
    const panelLayout=el('div',{class:'wk-layout'},el('div',{class:'wk-content'},body));
    return plannerPanels(ctx,data,period,week,nav,panelLayout).root;
  };
  if(layout==='coverage'||layout==='week'){
    // Phones read the calendar day by day by default; Agenda / Grid is chosen inside View settings (never the toolbar).
    const phone=layout==='week'&&phoneQuery.matches;
    target.append(layout==='coverage'?withPanels(coverageMatrix(ctx,data,visible,period,onPage,week.fill,week))
      :phone&&weekLayoutNow()==='agenda'?dayAgenda(ctx,visible,period,onPage,week!,{data,add:week?.editable?day=>shiftForm(ctx,data,undefined,{day}):undefined})
      :weekGrid(ctx,data,visible,period,onPage,week!));
    return;
  }
  if(layout==='person'){
    target.append(periodNav(periodTitle(period,zone),period.unit,period,onPage,`${zone} · ${visible.length} matching sessions`));
    target.append(withPanels(peopleTimeline(ctx,data,visible,week,narrowed,period.days)));
    return;
  }
  target.append(periodNav(periodTitle(period,zone),period.unit,period,onPage,`${zone} · ${visible.length} matching sessions`));
    // List: every session as one table row (the shared table), selectable into the planner's session bar.
    // A double booking is a state of its own (the same clashesOf the grid's mark reads), never "Covered" (S-07).
    // Someone absent on it (the grid's absent chip, absentFrom) is never "Covered" either: a printed or CSV copy must not
    // show an absent doctor covering a clinic (SW3-C-02).
    const old=outOfDate(data.workspace),findingsOf=new Map<string,Row[]>();for(const f of findingsNow(data.workspace)){
      const ids=[...(f.shift_id?[String(f.shift_id)]:[]),...(Array.isArray(f.detail?.affected_shift_ids)?f.detail.affected_shift_ids.map(String):[])];
      for(const id of new Set(ids))findingsOf.set(id,[...findingsOf.get(id)||[],f]);
    }
    const absentOf=(s:Row)=>absentFrom(s,data.workspace.status,findingsOf.get(s.id)||[]);
    // An error counts for every session it names, also for those it only shares (a handover, a quota): none of them is "Covered".
    const failed=(s:Row)=>(findingsOf.get(s.id)||[]).some(f=>f.severity==='error');
    const facts=week.checks===false?null:scheduleFacts(data,zone);
    const current=!!v&&week.fresh!==false&&!(old.size&&weekView.forPrint),coverRows=(s:Row)=>coverageRowsOf(data.workspace,s.id);
    const coverage=(s:Row)=>coverageProjection(coverRows(s),findingsOf.get(s.id)||[],current&&!old.has(String(s.id)));
    const found=(s:Row)=>s.cancelled?'Closed':sessionNow(s,absentOf(s))||(week.checks===false?ownDutyCoverage(coverRows(s),current):!v?'Unknown':(c=>old.has(String(s.id))&&!failed(s)?c.headcount?coverageText(c):'':failed(s)&&!c.headcount&&!c.qualification?LEVEL_WORDS.must:coverageText(c))(coverage(s)));
    // Changed since the check: said beside whatever is known without it, so the row never looks fine.
    const waits=(s:Row)=>old.has(String(s.id))&&!s.cancelled&&week.checks!==false?checkWords(data.workspace):'',status=(s:Row)=>[found(s),waits(s)].filter(Boolean).join(WAITS);
    // One state is named, the worst; what else is wrong with the session is counted after it. A gap counts once: the open
    // place an absence leaves is that absence, named or counted, and one a missing skill or supervisor leaves is that gap;
    // places open beyond those are one more. Two people away or double-booked carry their count in the lead word.
    const tells=(said:string,t:Trouble,away:number,qualOpen:number)=>t.kind==='away'?said.startsWith('Absent'):t.kind==='clash'?said==='Double-booked':t.kind==='open'?t.count<=away+qualOpen||said.includes('gap'):t.kind==='rule'?t.gap===true&&said.includes('gap'):said.includes('qualification gap')&&!(t.kind==='supervisor'&&t.pairing);
    const state=(s:Row)=>{
      const f=facts?.of(s);
      if(!f?.troubles.length)return status(s);
      const said=found(s),tr=f.troubles,away=f.away.size;
      const hasQual=tr.some(t=>t.kind==='lead'||t.kind==='supervisor'||t.kind==='rule'&&t.gap===true),qualOpen=hasQual?coverage(s).qualification:0;
      const clashes=tr.filter(t=>t.kind==='clash').length;
      const lead=said===SESSION_STATE_LABELS.double_booked&&clashes>1?`${clashes} double-booked`:said===SESSION_STATE_LABELS.absent&&away>1?`${away} absent · needs cover`:said;
      const n=tr.filter(t=>!tells(said,t,away,qualOpen)).length-Number(said===LEVEL_WORDS.must);
      return [lead,n>0?`${n} more`:'',waits(s)].filter(Boolean).join(WAITS);};
    const toneOf=(said:string):Tone|''=>{const [state]=said.split(WAITS);return state==='Closed'||state==='Unknown'?'':state==='Double-booked'||/^\d+ double-booked$/.test(state)||state.startsWith('Mandatory qualification')||state===LEVEL_WORDS.must?'err':state==='Covered'?'ok':state.startsWith('Mandatory headcount')||state.startsWith('Advisory')||state.startsWith('Absent')||/^\d+ absent\b/.test(state)||/^\d+ places? open$/.test(state)?'warn':'';};
    // People, places and clinics by id, once per draw: every row's columns (text, facet, sort, cell) name them.
    const byId=(list:Row[]|undefined)=>new Map((list||[]).map(r=>[r.id,r]));
    const placesById=byId(ctx.catalogues.locations),servicesById=byId(ctx.catalogues.services),peopleById=byId(ctx.catalogues.people);
    const place=(s:Row)=>labelOf(placesById.get(s.location_id));
    const services=(s:Row)=>(s.service_ids as string[]).map(id=>labelOf(servicesById.get(id)));
    const nameOf=(id:string)=>week?.name(peopleById.get(id))||'';
    // One pill per supervision team (planner_teams.ts): the supervisor once, their trainees with them; the shared TL mark.
    // The List's key: each duty's colour and the TL mark, as in every other layout (S-15), stamped on the marks drawn.
    // The table draws, pages, groups and appends rows itself: the key follows what it draws now (dom.ts legend `follow`).
    const key=legend('Key'),mark=key.mark,keyed:Legend=key;
    const hue=<T extends Element>(n:T,s:Row)=>mark(n,'c:t:'+s.assignment_type_id,'duty-'+dutyColour(s),s.type_snapshot.name,0);
    const leadMark=legendMark('lead');
    const led=<T extends Element>(n:T,p:Row)=>{const sw=p.team_lead&&leadMark.on?markTag('lead'):null;return sw?mark(n,'tag:lead',sw,leadMark.label,markOrder(leadMark)):n;};
    const tl=(p:Row,s?:Row)=>(p.team_lead&&leadMark.on?' '+leadMark.short:'')+(s&&absentOf(s).has(p.person_id)?` (${ABSENT_WORD})`:'');
    // A person display (Search › Show) leaves others out: they are counted, never dropped silently.
    const errorsOn=(s:Row)=>(pid:string)=>(findingsOf.get(s.id)||[]).filter(f=>f.person_id===pid&&f.severity==='error');
    // Its text is also the file's: a trainee without a supervisor says so there, as the marker says it here.
    const alone=(s:Row,shown:Row[])=>teamGroups(shown,s.participants as Row[]).map(t=>{const p=teamProblem(t,s.participants as Row[],errorsOn(s));return p&&p.kind!=='elsewhere'?` (${problemSaid(p)})`:'';});
    const who=(s:Row)=>{const d=drawnPeople(s),said=showPairs()?alone(s,d.shown):[];return [...(showPairs()?teamParts(d.shown,nameOf,p=>tl(p,s),s.participants as Row[]).map((x,i)=>x+said[i]):d.shown.map(p=>nameOf(p.person_id)+tl(p,s))),...(d.hidden.length?[`+${d.hidden.length} others`]:[]),usualAbsenceWords(s)];};
    // The People cell: one short pill per person, a supervision team as one one-line team box (team_view.ts), the first
    // few then "+N" (the numbered list); the relationship in words stays in the box's name and the searchable text.
    // Not one pill of team prose, which made the column thousands of pixels wide.
    const fullOf=(id:string)=>fullNameOf(peopleById.get(id));
    // People per pill: a team box holds its team (pillList's "+N" counts people).
    const pillCounts=(s:Row)=>{const d=drawnPeople(s);return showPairs()?teamGroups(d.shown,s.participants as Row[]).map(t=>t.length):d.shown.map(()=>1);};
    const pills=(s:Row)=>{const d=drawnPeople(s),day=toLocal(s.start,zone).slice(0,10),errs=errorsOn(s);
      // The one person pill (person_pill.ts, D78), in the session's tint.
      const pill=(p:Row)=>led(hue(personPill({label:nameOf(p.person_id)+tl(p,s),full:fullOf(p.person_id),hue:dutyColour(s)}),s),p);
      // A lone person keeps their ordinary pill; only a team (or a pairing problem) is a one-line group.
      return teamGroups(d.shown,s.participants as Row[]).flatMap(t=>{const problem=showPairs()?teamProblem(t,s.participants as Row[],errs):null;
        return !showPairs()||t.length===1&&!problem?t.map(e=>pill(e.p)):[hue(teamView(t,{density:'row',key:keyed,nameOf:id=>nameOf(id)||'Named supervisor',fullName:id=>fullOf(id)||'Named supervisor',
        rankOf:id=>rankOn(ctx.catalogues,id,day),problem,words:weekView.forPrint,layout:teamLayout(),hue:dutyColour(s),
        member:e=>led(personPill({label:nameOf(e.p.person_id)+tl(e.p,s),full:fullOf(e.p.person_id)}),e.p)}),s)];});};
    // The planner's toolbar owns search, filters and saved views for every layout; this table offers Group and Sort.
    const listFiltered=!!(filtered||filters.search||filters.location_id||filters.assignment_type_id||(filters.person_id&&!week?.mine)||weekView.onlyOpen||weekView.onlyIssues);
    const columns:Column<Row>[]=[
      {key:'when',label:'When',sort:s=>String(s.start),facet:s=>formatDate(s.start,zone),text:s=>formatDate(s.start,zone),cell:s=>el('div',{class:'swap-duty'},el('strong',{},formatDate(s.start,zone)),el('small',{class:'muted mono'},`${formatTime(s.start,zone)}–${formatTime(s.end,zone)}`))},
      {key:'duty',label:'Duty',text:s=>s.type_snapshot.name,facet:s=>s.type_snapshot.name,cell:s=>el('span',{class:'lane-name'},hue(el('span',{class:`lane-dot duty-${dutyColour(s)}`,'aria-hidden':'true'}),s),el('span',{class:'truncate'},bidi(s.type_snapshot.name)))},
      {key:'place',label:'Place',text:place,facet:place,cell:s=>place(s)?bidi(place(s)):''},
      {key:'service',label:'Service',text:s=>services(s).join(' '),facet:services,cell:s=>{const list=services(s);return list.length?el('span',{},...list.flatMap((name,i)=>[i?', ':'',bidi(name)])):'';}},
      {key:'people',label:'People',text:s=>who(s).filter(Boolean).join(' '),sort:s=>s.participants.length,cell:s=>el('div',{},s.participants.length?pillList(pills(s),{label:['person','people'],shown:3,rest:{count:drawnPeople(s).hidden.length,open:()=>week?.details(s)},counts:pillCounts(s)}):el('span',{class:'muted'},'No one yet'),usualAbsenceWords(s)?el('small',{class:'muted'},usualAbsenceWords(s)):'',s.uncounted_people?uncountedNote(key,s.uncounted_people):'')},
      {key:'status',label:'Status',text:state,facet:status,cell:s=>s.locked?el('span',{class:'tag-row'},badge(state(s),toneOf(state(s))),badge('Locked')):badge(state(s),toneOf(state(s)))},
      ...(workbenchOn('schedule')?listNumbers(data,week.fresh):[]),
    ];
    const list=dataTable<Row>({id:'planner-list',noun:['session','sessions'],rows:visible,rowId:s=>s.id,toolbar:false,pageSize:weekView.forPrint?Math.max(visible.length,1):undefined,print:weekView.forPrint,
      // The same words as every Schedule view (schedule.ts scheduleEmpty, S-01); the table's card has no button.
      empty:(e=>[e.title,e.kind==='create'?e.line||`Use ${week!.create} to add one.`:e.line] as [string,string])(scheduleEmptyWords(period.unit,{filtered:listFiltered,hooks:week,published:data.workspace.status==='published'})),defaults:{sort:['when','asc']},
      selection:week?.editable?{set:week.selected,changed:week.onSelect}:undefined,
      columns,...weekView.look?.list?.(columns,visible),
      onOpen:s=>week?.details(s),
      // Each row is a session for the rule highlight; exception markers sit in its first cell.
      decorate:(s,n)=>{n.dataset.session=s.id;n.dataset.person=(s.participants as Row[]).map(p=>p.person_id).join(' ');n.querySelector('td:not(.dt-check)')?.classList.add('rk-mark-slot');tag(n,{kind:'session',shift:s.id,label:s.type_snapshot.name},{own:true});},
      rowActions:s=>[{label:'Open session',icon:'rules',run:()=>week?.details(s)},...(gaps.has(s.id)&&week?.fill?[{label:'Fill open place',icon:'people' as const,run:()=>week.fill!(s)}]:[])]});
    key.follow([hostLegend(list.root,key)]);  // and the rule map's exception marks in its rows are this key's
    week?.onTable?.({group:list.parts.group,sort:list.parts.sort,view:list.parts.view,columns:columns.slice(1).map(({key,label})=>({key,label}))});
    target.append(withPanels(el('section',{class:'panel'},list.root,key.root)));
}
const dutyClass=dutyColour;
/** Week view: one row (lane) per duty type, one column per day. Each day header shows sessions and open places. */
/** Coverage view: duty types × days. Each cell shows places filled / places needed; short cells lead straight to filling. */
function coverageMatrix(ctx:Context,data:WorkspaceData,visible:Row[],period:ReturnType<typeof calendarPeriod>,onPage:(page:number)=>void,fill:((shift:Row)=>void)|undefined,hooks:WeekHooks){
  const zone=ctx.me.organisation.timezone;
  // One count of places for the Week grid and this view (planner_week coverOf: the check's places_*, R-2).
  const cover=coverOf(data),gapIds=new Set([...cover].filter(([,c])=>c.gap).map(([id])=>id));
  const checked=weekView.forPrint?paperCounts(data.workspace,hooks.fresh):hasCheck(data.workspace);  // paper never prints an old check's places
  const coverageByShift=checked&&hooks.checks!==false?coverageIndex(coverageNow(data.workspace)):new Map<string,Row[]>();
  const old=outOfDate(data.workspace),findingsOf=new Map<string,Row[]>();
  for(const f of findingsNow(data.workspace)){
    const ids=[...(f.shift_id?[String(f.shift_id)]:[]),...(Array.isArray(f.detail?.affected_shift_ids)?f.detail.affected_shift_ids.map(String):[])];
    for(const id of new Set(ids))findingsOf.set(id,[...findingsOf.get(id)||[],f]);
  }
  // The same issues the Week grid marks: a blocking rule finding or a double booking is never "Fully staffed" (S-35).
  const names=new Map(ctx.catalogues.people.map(p=>[String(p.id),p])),awayOf=(s:Row)=>awayOn(s,String(data.workspace.status),findingsOf.get(s.id)||[],id=>fullNameOf(names.get(id)));
  const broken=new Set([...findingsNow(data.workspace).filter((f:Row)=>f.severity==='error'&&f.shift_id).map((f:Row)=>f.shift_id),
    ...data.shifts.filter(s=>clashesOf(s).length||awayOf(s)).map(s=>s.id)]);
  // Without a check that counts them, sessions are only counted, never "staffed".
  const staffed=(items:Row[],t:StaffingTally,gaps:number)=>checked&&t.need?`${t.have}/${t.need}`:checked&&!t.old?`${items.length-gaps}/${items.length}`:plural(items.length,'session');
  const count=(items:Row[])=>staffingTally(items.map(s=>cover.get(s.id)),items.length);
  // Same rows as the week grid: duty · time · place, so a short cell points at one kind of session.
  const types=new Map<string,{name:string;sub:string;colour:string;shifts:Row[]}>();
  const hhmm=(s:Row)=>`${formatTime(s.start,zone)}–${formatTime(s.end,zone)}`;
  for(const s of visible.filter(s=>!s.cancelled)){const k=`${s.assignment_type_id}|${hhmm(s)}|${s.location_id}`;if(!types.has(k))types.set(k,{name:s.type_snapshot.name,sub:`${hhmm(s)} · ${labelOf(ctx.catalogues.locations.find(l=>l.id===s.location_id))}`,colour:dutyClass(s),shifts:[]});types.get(k)!.shifts.push(s);}
  const rows=[...types.values()].sort((a,b)=>a.name.localeCompare(b.name)||a.sub.localeCompare(b.sub));
  const weekShifts=rows.flatMap(r=>r.shifts.filter(s=>period.days.includes(toLocal(s.start,zone).slice(0,10))));
  weekView.kept=weekShifts.map(s=>String(s.id));  // after its last filter: a cancelled session has no place in it
  const totalCell=(items:Row[])=>{
    if(!items.length)return el('td',{class:'cov-total'},'—');
    const t=count(items),gaps=items.filter(s=>gapIds.has(s.id)).length,mark=t.old&&hooks.checks!==false?waitMark(data.workspace,key,t.old):null;
    // A short day or duty says its gap in words too, so it reads at a glance.
    if(checked&&t.need&&(t.short||gaps))return el('td',{class:'cov-total'},el('span',{class:'short'},`${t.have}/${t.need}`),mark,el('small',{class:'short'},t.open?`${t.open} open`:'Role gap'));
    const label=checked&&t.need?el('span',{class:t.short||gaps?'short':t.over?'over':t.old?'':'ok'},staffed(items,t,gaps)):staffed(items,t,gaps);
    return el('td',{class:'cov-total'},label,mark);};
  const dayLabel=(day:string)=>new Intl.DateTimeFormat('en-GB',{weekday:'short',day:'numeric',timeZone:'UTC'}).format(new Date(day+'T12:00:00Z'));
  const strip=periodNav(periodTitle(period,zone),period.unit,period,onPage,
    checked?'People assigned against people required, per duty and day. Select a short cell to see who can fill it.':'Sessions per duty and day. Run a rota check to see places filled against places needed.');
  const table=el('table',{class:'coverage-table'},el('caption',{class:'sr-only'},'Coverage by duty type and day'),
    el('thead',{},el('tr',{},el('th',{scope:'col'},'Duty'),...period.days.map(d=>tag(el('th',{scope:'col',class:isWeekend(d)?'weekend':''},dayLabel(d)),{kind:'day',label:dayTitle(d),day:d,days:[d],shifts:weekShifts.filter(s=>toLocal(s.start,zone).slice(0,10)===d).map(s=>s.id)},{pin:true})),el('th',{scope:'col',class:'cov-total'},'Total'))));
  const body=el('tbody',{}),key=legend('Key');
  hostLegend(table,key);  // the rule map's exception marks on its day and duty heads are this key's entries
  for(const th of table.querySelectorAll('thead th.weekend'))markWeekend(key,th);  // a weekend column's shading is its entry
  rows.forEach((row,i)=>{
    // The duty's name once, on its first row; the rows after it read only their time and place (still named to a reader).
    const again=i>0&&rows[i-1].name===row.name;
    const tr=el('tr',{class:again?'cov-again':''},tag(el('th',{scope:'row',title:`${row.name} · ${row.sub}`},el('span',{class:again?'cov-name sr-only':'cov-name'},key.mark(el('span',{class:`lane-dot duty-${row.colour}`,'aria-hidden':'true'}),'t:'+row.shifts[0].assignment_type_id,'duty-'+row.colour,row.name,LEGEND_ORDER.day+(i+1)/1000),el('span',{class:'clamp-2'},bidi(row.name))),el('small',{class:'cov-sub clamp-2'},bidi(row.sub))),{kind:'row',type:row.shifts[0].assignment_type_id,location:row.shifts[0].location_id,label:row.name,sub:row.sub,shifts:row.shifts.map(s=>s.id)},{pin:true}));
    for(const day of period.days){
      const items=row.shifts.filter(s=>toLocal(s.start,zone).slice(0,10)===day),gaps=items.filter(s=>gapIds.has(s.id)).length,t=count(items);
      // Every place filled but still short: a missing team lead, skill or supervisor, never counted as an open place (TL-02).
      const roleOnly=checked&&gaps>0&&t.need>0&&!t.short;
      const isShort=gaps>0||t.short,isOver=checked&&!isShort&&t.over;
      const labels:string[]=checked&&hooks.checks!==false?[...new Set(items.flatMap(s=>coverageProjection(s.id!=null?coverageByShift.get(String(s.id))||[]:[],findingsOf.get(s.id)||[],hooks.fresh!==false&&!old.has(String(s.id))).labels))]:['Unknown'];
      const awayWords=[...new Set(items.map(usualAbsenceWords).filter(Boolean))],gone=hooks.checks===false?[]:items.flatMap(s=>awayOf(s)||[]),booked=items.some(s=>clashesOf(s).length);
      if(booked)labels.unshift('Double-booked');
      if(awayWords.length||gone.length)labels.push(...awayWords,...new Set(gone.map(x=>x.words)));
      const stateWords=labels.join(' | ');
      // The cell leads with its gap in words; a covered one is a quiet tick and count (planner_logic coverageCell).
      const says=coverageCell(t,labels,gaps,checked),filled=staffed(items,t,gaps);
      // Somebody away or in two places comes before the gap, and never drops it.
      const lead=[gone.length?`${gone.reduce((n,x)=>n+x.count,0)} away`:'',booked?'Double-booked':'',says.lead].filter(Boolean).join(' · ');
      const shown=[lead,[filled,says.note,...awayWords].filter(Boolean).join(' · ')].filter(Boolean).join(' ');
      const what=(checked&&t.need?staffingWords(t):checked&&!t.old?`${items.length-gaps} of ${items.length} sessions staffed`:`${plural(items.length,'session')}${t.old&&hooks.checks!==false?' · '+waitingWords(t.old,t.ended):''}`)+(stateWords?` · ${stateWords}`:'')+(roleOnly?' · a team lead, skill or supervisor is missing':'');
      const locked=weekView.forPrint?0:items.filter(s=>s.locked&&!s.context).length,lockedWords=locked?locked>1?`${locked} locked`:'locked':'';
      const td=(n=>isWeekend(day)?markWeekend(key,n):n)(el('td',{class:isWeekend(day)?'weekend':''})),issue=items.some(s=>broken.has(s.id));
      // The cell is the drawn mark of its state and its issue (dom.ts legend `mark`).
      // A must fix in the cell (a broken rule or a double booking): the shared issue mark (D78) and its key entry.
      const kind=!items.length?'none':isShort||says.kind==='role'?'short':says.kind==='advisory'?'advisory':isOver?'over':says.kind==='covered'?'full':'full unchecked';
      const state=(n:HTMLElement)=>{if(issue)key.mark(n,'issue:error',issueGlyph('error'),SEVERITY_WORDS.error);
        if(!items.length)return key.mark(n,'none',el('span',{class:'cov-key none','aria-hidden':'true'}),'No session');
        if(says.kind==='covered')return lead?n:key.mark(n,'full',el('span',{class:'cov-key full','aria-hidden':'true'},icon('check')),'Covered');
        if(says.kind==='unchecked')return key.mark(n,'unchecked',el('span',{class:'cov-key unchecked','aria-hidden':'true'},'n/n'),'Places filled, not checked');
        return key.mark(n,says.kind==='role'?'short-role':says.kind,el('span',{class:'cov-key '+kind,'aria-hidden':'true'}),({role:'Role gap: needs a team lead, skill or supervisor',short:'Open: needs people',advisory:'Advisory gap',over:'Overfilled'})[says.kind]);};
      if(!items.length){td.append(state(el('span',{class:'cov-cell none','aria-label':`${row.name}, ${formatDate(day,zone)}: no sessions`},'—')));}
      else{
        const cell=state(tag(el('button',{type:'button',class:'cov-cell '+kind+(issue?' issue':''),'data-session':items.map(s=>s.id).join(' '),'data-person':items.flatMap(s=>(s.participants as Row[]).map(p=>p.person_id)).join(' '),'aria-label':`${row.name}, ${formatDate(day,zone)}: ${shown}, ${what}${lockedWords?`, ${lockedWords}`:''}${issue?', must fix':''}${gaps&&fill?'. Select to fill.':''}`,'data-tip':[what,lockedWords].filter(Boolean).join(' · ')},
          ...(lead?[el('strong',{},lead),' ']:says.kind==='covered'?[icon('check')]:[]),el('span',{},[filled,says.note,...awayWords].filter(Boolean).join(' · ')),issue?issueGlyph('error'):'',locked?lockMark(key,locked):'',t.old?waitMark(data.workspace,key,t.old):''),{kind:'row',type:items[0].assignment_type_id,location:items[0].location_id,label:row.name,shifts:items.map(s=>s.id)},{own:true}));
        const open=items.filter(s=>gapIds.has(s.id));
        cell.addEventListener('click',()=>{if(open.length===1&&fill){fill(open[0]);return;}popover(cell,(panel,close)=>{panel.classList.add('cov-popover');panel.append(el('div',{class:'popover-head'},el('strong',{},row.name),el('small',{},formatDate(day,zone)+' · '+what)),
          ...(fill&&open.length?[el('div',{class:'cov-fill'},...open.map(s=>button(`Fill ${formatTime(s.start,zone)}–${formatTime(s.end,zone)} · ${labelOf(ctx.catalogues.locations.find(l=>l.id===s.location_id))}`,()=>{close();fill(s);},'primary small')))]:[]),
          // The cell's sessions, each the one session item (sessionItems), with its own key; one opens the session panel.
          ...(()=>{const k=legend('Key'),item=sessionItems(ctx,hooks,{data,days:[day],key:k,sessions:items});
            return [el('ul',{class:'ag-list cov-list'},...items.map(s=>{const n=item(s,day);n.addEventListener('click',close);return el('li',{},n);})),k.root];})());},{label:`${row.name} sessions on ${formatDate(day,zone)}`});});
        td.append(cell);
      }
      tr.append(td);
    }
    tr.append(totalCell(row.shifts.filter(s=>period.days.includes(toLocal(s.start,zone).slice(0,10)))));
    body.append(tr);
  });
  // Totals per day and for the week.
  if(rows.length>1)body.append(el('tr',{class:'cov-sum'},el('th',{scope:'row'},'All duties'),...period.days.map(day=>totalCell(weekShifts.filter(s=>toLocal(s.start,zone).slice(0,10)===day))),totalCell(weekShifts)));
  table.append(body);
  // A fixed day matrix: nothing to sort, filter or hide, so no column menus at all (not built and then removed; X-18);
  // its columns resize like every table's, never reordered.
  columnSizing(table,{reorder:false});
  const filtered=(hooks?.unfiltered||data.shifts).some(s=>!s.cancelled&&period.days.includes(toLocal(s.start,zone).slice(0,10)));
  return el('div',{class:'cov'},strip,rows.length?el('div',{class:'table-scroll'},table):scheduleEmpty(period.unit,{filtered,hooks,published:data.workspace.status==='published'}),key.root);
}
