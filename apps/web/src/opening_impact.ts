/** One draft, calendar and date set. Only the server decides which occurrences may change. */
import {command,request,sessionRefusal} from './api.js';
import {dateRange,dateValue,lastDayIncluded,lastIncludedDate} from './date_picker.js';
import {area,badge,bidi,button,CAPABILITY,el,field,formatDay,formatDutySpan,formDialog,inlineCheck,
  labelOf,note,notify,plural,refusalWords,select,table,whenPageMounts,whenPressEnds} from './dom.js';
import {draftImpactSection,holdDraftSubmit,refreshAfterDraftSave} from './draft_impact.js';
import {editableDraft} from './draft_kinds.js';
import {all,options,unrestrictedEdits} from './form_facts.js';
import type {Context} from './forms.js';
import {REASON_LIMITS,type OpeningImpact,type OpeningPreview,type OpeningReconcile,type OpeningResult,
  type OperatingCalendarDefinition} from './generated.js';
import {validOpeningPreview} from './opening_checks.js';
import {openingActions,openingReasons} from './opening_labels.js';
import {fullNameOf} from './person_label.js';
import {renderPager} from './table_view.js';
import type {WorkspaceData} from './types.js';

// Current rules and saved closures suggest defaults. Never-created sessions have no client-visible proof.
function openingRules(ctx:Context,data:WorkspaceData){
  const rules=new Map<string,Set<string>>();
  function add(calendar:string,set:string){
    if(!rules.has(calendar))rules.set(calendar,new Set());
    rules.get(calendar)!.add(set);
  }
  for(const calendar of all(ctx,'operating_calendars')){
    const hours:OperatingCalendarDefinition=calendar.definition;
    for(const rule of hours.date_set_rules||[])add(calendar.id,rule.date_set_id);
  }
  for(const s of data.shifts){
    const snapshot='series_snapshot' in s&&s.series_snapshot;
    const proof=snapshot&&typeof snapshot==='object'&&'opening_closure' in snapshot&&snapshot.opening_closure;
    if(!s.context&&proof&&typeof proof==='object'&&'calendar_id' in proof&&'date_set_id' in proof
        &&typeof proof.calendar_id==='string'&&typeof proof.date_set_id==='string')add(proof.calendar_id,proof.date_set_id);
  }
  return rules;
}

function openingChoice(label:string,choices:ReturnType<typeof options>,linked?:{has(id:string):boolean}){
  const known=choices.filter(choice=>linked?.has(choice.value));
  if(!known.length||known.length===choices.length)return select(label,choices);
  const other=choices.filter(choice=>!linked?.has(choice.value));
  return select(label,[...known.map(choice=>({...choice,group:'Linked to a rule or closure'})),
    ...other.map(choice=>({...choice,group:'Other'}))],known.length===1?known[0].value:'');
}

function occurrences(ctx:Context,rows:OpeningImpact[]){
  const series=new Map(all(ctx,'recurring_series').map(s=>[s.id,s]));
  const people=new Map(ctx.catalogues.people.map(p=>[p.id,p]));
  const zone=ctx.me.organisation.timezone,grid=el('div'),pager=el('div'),size=20;
  function show(first:number){
    const slice=rows.slice(first,first+size);
    grid.replaceChildren(table(['Session','Draft change','People and source'],slice.map(row=>{
      const day=row.occurrence_on&&formatDay(row.occurrence_on,'UTC',true);
      const span=formatDutySpan(row.start,row.end,zone,{weekday:true,year:true});
      const label=day&&!span.startsWith(day)?`Occurrence ${day} · ${span}`:span;
      return [
        el('div',{},el('strong',{},bidi(row.series_id?labelOf(series.get(row.series_id)):'No recurring session')),
          el('div',{},label)),
        el('div',{},badge(openingActions[row.action],row.action==='review'?'warn':'neutral'),
          ...row.reasons.map(code=>el('div',{},openingReasons[code]||code))),
        row.participants.length?el('div',{},...row.participants.map(p=>el('div',{},bidi(fullNameOf(people.get(p.person_id))),
          ' · ',p.source?.replaceAll('_',' ')||'Unknown source',p.fixed?' ':'',p.fixed?badge('Fixed','warn'):null))):'Unassigned',
      ];
    })));
    renderPager(pager,{status:`${first+1}–${first+slice.length} of ${rows.length}`,statusRole:true,
      hasPrevious:first>0,hasNext:first+size<rows.length,onPrevious:()=>show(first-size),onNext:()=>show(first+size)});
  }
  show(0);
  return el('details',{},el('summary',{},plural(rows.length,'affected session')),grid,pager);
}

const CHECK='Calculate draft impact before applying.';
const CHANGED='The draft or its settings changed. Reopen Review opening hours.';
export function openingImpactDialog(ctx:Context,data:WorkspaceData,current:()=>boolean,setUpRun:(id:string)=>void){
  const w=data.workspace,revision=w.revision;
  const allowed=()=>ctx.permits(CAPABILITY.COORDINATOR)&&unrestrictedEdits(data)===true&&data.workspace.status==='draft'&&!data.workspace.archived_at
    &&editableDraft(data.workspace,ctx.me.identity_id)&&!data.partial&&data.workspace.revision===revision&&current();
  if(!allowed())throw new Error(CHANGED);
  const rules=openingRules(ctx,data);
  const calendars=options(all(ctx,'operating_calendars')),dateSets=options(all(ctx,'date_sets'));
  if(!calendars.length||!dateSets.length){notify('Review requires opening hours and a date set in Configuration.','info');return;}
  formDialog('Review opening hours',`All affected recurring sessions in ${w.name}. Only this draft changes.`,form=>{
    const calendar=openingChoice('Opening hours',calendars,rules);
    const sets=()=>{
      const field=openingChoice('Date set',calendar.input.value?dateSets:[],rules.get(calendar.input.value));
      field.input.disabled=!calendar.input.value;
      return field;
    };
    let dates=sets();
    calendar.input.addEventListener('change',()=>{
      const next=sets();dates.wrap.replaceWith(next.wrap);dates=next;
    });
    const bounds={min:w.starts_on,max:lastIncludedDate(w.ends_on),required:true};
    const from=field('From','date',w.starts_on,bounds),until=field('Until (included)','date',w.ends_on,bounds);
    lastDayIncluded(until.input);
    const reason=area('Change reason','',2);
    reason.input.required=true;reason.input.minLength=REASON_LIMITS.min;reason.input.maxLength=REASON_LIMITS.max;
    inlineCheck(reason,()=>reason.input.value.trim().length<REASON_LIMITS.min?`Give a reason (${REASON_LIMITS.min} characters or more).`:'');
    form.append(calendar.wrap,dates.wrap,dateRange('Dates',from,until),reason.wrap);
    refreshAfterDraftSave(form,ctx);
    const read=()=>({kind:'series.reconcile',expected_revision:revision,payload:{
      workspace_id:w.id,calendar_id:calendar.input.value,date_set_id:dates.input.value,
      from_on:dateValue(from.input),until_on:dateValue(until.input),reason:reason.input.value.trim(),
    } satisfies OpeningReconcile});
    const output=el('div',{class:'span-2'}),status=el('div',{role:'status'}),details=el('div');
    output.append(status,details);
    let shown='',fingerprint='',saving=false,checking:AbortController|undefined;
    const reset=()=>{
      checking?.abort();checking=undefined;shown=fingerprint='';holdDraftSubmit(form,CHECK);
      status.replaceChildren();details.replaceChildren();
    };
    whenPageMounts(form,()=>{reset();form.closest('dialog')?.addEventListener('close',reset,{once:true});});
    for(const event of ['input','change','credentials-changed'])form.addEventListener(event,reset);
    const calculate=button('Calculate draft impact',async()=>{
      if(saving)return;
      reset();
      if(!form.reportValidity())return;
      if(!allowed()){status.append(note(CHANGED,'warning'));return;}
      const cmd=read(),body=JSON.stringify(cmd),controller=checking=new AbortController();
      const still=()=>checking===controller&&form.isConnected&&body===JSON.stringify(read());
      try{
        const p=await request<OpeningPreview>('/api/planner/preview',{method:'POST',question:true,body,signal:controller.signal});
        if(!still())return;
        if(!allowed()||p?.source_revision!==revision)throw new Error(CHANGED);
        if(!validOpeningPreview(p,cmd.payload,revision)
          ||p.opening_impact.some(row=>row.reasons.some(code=>!Object.hasOwn(openingReasons,code))))
          throw new Error('Incomplete opening review. Calculate draft impact again.');
        const {closed_count:close,reopened_count:reopen,review_count:review}=p.counts;
        const rows=p.opening_impact;
        const list=rows.length?occurrences(ctx,rows):null;
        whenPressEnds(form,()=>{
          if(!still())return;
          if(!allowed()){status.append(note(CHANGED,'warning'));return;}
          form.dispatchEvent(new Event('impact-calculated'));
          status.append(note(list?`Not saved yet. ${close} to close · ${reopen} to reopen · ${review} held for review`:'No affected sessions in these dates.',review?'warning':'info'));
          const {error_count,warning_count}=p.validation;
          if(error_count||warning_count)details.append(el('p',{class:'hint'},`Draft after changes · ${error_count} must fix · ${warning_count} warnings`));
          if(list)details.append(list);
          if(close+reopen>0&&list){
            shown=body;fingerprint=p.source_fingerprint;holdDraftSubmit(form,'');
          }else holdDraftSubmit(form,'No sessions can close or reopen.');
        });
      }catch(error){
        if(!still())return;
        const refusal=sessionRefusal(error,cmd.kind,cmd.payload,true);
        status.append(note(refusalWords(refusal,form),'error',refusal));
      }
    });
    draftImpactSection(form,calculate,output);
    return async()=>{
      const cmd=read(),body=JSON.stringify(cmd);
      const valid=()=>!!fingerprint&&shown===body&&body===JSON.stringify(read())&&form.isConnected&&allowed();
      if(saving)throw new Error('');
      if(!valid()){reset();throw new Error(allowed()?CHECK:CHANGED);}
      saving=true;
      try{
        const result=await command<OpeningResult>(cmd.kind,cmd.payload,undefined,revision,fingerprint,valid);
        notify(`Draft only. ${result.closed_count} closed · ${result.reopened_count} reopened · ${result.review_count} held for review`,
          'success',undefined,undefined,{label:'Auto-schedule',run:()=>setUpRun(w.id)});
      }catch(error){reset();throw error;}
      finally{saving=false;}
    };
  },'Apply to draft');
}
