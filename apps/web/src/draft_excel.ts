/** A draft working copy is scoped on download. On return only the workbook identifies the draft. */
import {ApiError,command,downloadBlob,draftGridSource,knownRevision,onSessionReset,ownErrors,request,sessionChanged,UnconfirmedSave} from './api.js';
import {dateRange,dateValue,lastDayIncluded,lastIncludedDate,shiftDay} from './date_picker.js';
import {announce,badge,bidi,button,dayRange,departmentTimeZone,download,el,errorWords,field,formatDate,inlineCheck,note,notify,plural,refused,ROLE_REFUSED,withIcon} from './dom.js';
import {excelReturnPicker} from './excel_return.js';
import {DRAFT_GRID_DOWNLOAD_PATH,DRAFT_GRID_MAX_DAYS,DRAFT_GRID_PREVIEW_PATH,DRAFT_GRID_REMOVE,SCORE_CHECK_LIMITS,
  type BulkApplyResult,type DraftGridChange,type DraftGridInput,type DraftGridIssue,type DraftGridPreview,type LiveChange,type ScheduleExportDraft} from './generated.js';
import {focusShown} from './issue_marker.js';
import {readTimeout,settle,skeleton,timedOutWords} from './loading.js';
import {monthStart} from './schedule_data.js';
import {EXCEL_PAGE_SIZE} from './schedule_excel_selection.js';
import type {ServerExportRota} from './schedule_export.js';
import {dockPanel} from './side_panel.js';
import {renderPager} from './table_view.js';
import {TERMS} from './terms.js';

type Options={permitted:()=>boolean;refresh:()=>Promise<void>}&(
  {mode:'download';current:()=>ServerExportRota|null;day:string}|
  {mode:'review';published:()=>void});
const ACTION={add:'Add',replace:'Replace',remove:'Remove'} satisfies Record<DraftGridChange['action'],string>;
const NEW_COPY='Keep your edited file. Download the current draft and copy across only the edits you still want.';
const WRONG_FILE=`Choose a draft grid (.xlsx) from ${TERMS.workInExcel}. Report exports can’t be brought back.`;
const MOVED='The draft changed. Refresh Schedule and download a new copy.';

function row(item:DraftGridIssue|DraftGridChange){
  const cell=el('strong',{},bidi(item.cell_ref??'Workbook'));
  if(!('action' in item))return el('li',{},cell,el('span',{},bidi(item.message)));
  return el('li',{},
    el('div',{class:'pc-state-line'},cell,badge(ACTION[item.action],item.action==='remove'?'warn':'neutral')),
    el('span',{},bidi([formatDate(item.date),item.hours].join(' · '))),
    el('span',{class:'muted'},bidi([item.duty,item.location,item.services].filter(Boolean).join(' · '))),
    el('dl',{},el('dt',{},'Before'),el('dd',{},bidi(item.before??'Open place')),
      el('dt',{},'After'),el('dd',{},bidi(item.after??'Open place'))));
}

function group(label:string,items:DraftGridIssue[]|DraftGridChange[]){
  if(!items.length)return null;
  const list=el('ul',{class:'excel-rows','aria-label':label}),pager=el('div');
  const show=(start:number)=>{
    const page=items.slice(start,start+EXCEL_PAGE_SIZE).map(row),end=start+page.length;
    list.replaceChildren(...page);
    const move=(to:number)=>{
      show(to);
      focusShown(list.firstElementChild as HTMLElement);
      list.scrollIntoView({block:'start'});
    };
    renderPager(pager,{status:`${start+1}–${end} of ${items.length}`,statusRole:true,hasPrevious:start>0,hasNext:end<items.length,
      onPrevious:()=>move(start-EXCEL_PAGE_SIZE),onNext:()=>move(end)});
    const status=pager.querySelector<HTMLElement>('[role=status]');
    if(status)status.dir='auto';
  };
  show(0);
  return el('details',{open:true},el('summary',{},label),list,pager);
}

function review(data:DraftGridPreview,apply:()=>Promise<void>){
  const {source,source_name,range,timezone,unchanged,issues,warnings,changed,command:batch}=data;
  const counts=[plural(changed.length,'change'),plural(issues.length,'blocker'),plural(warnings.length,'warning')];
  const removals=changed.filter(c=>c.action==='remove').length;
  const grid=batch?.payload&&draftGridSource(batch.kind,batch.payload);
  const ready=changed.length&&!issues.length&&batch?.expected_fingerprint&&grid?.id===source.id&&grid.revision===source.revision;
  const result=el('div',{class:'excel-review'},
    el('div',{class:'excel-scope'},el('strong',{},bidi(source_name),' · Draft'),
      el('span',{},bidi(dayRange(range.start,lastIncludedDate(range.end))),' · ',bidi(timezone),` · Revision ${source.revision}`)),
    el('div',{class:'pc-state-line'},badge(counts[0],'neutral','',{dir:'auto'}),
      issues.length?badge(counts[1],'err','',{dir:'auto'}):null,
      warnings.length?badge(counts[2],'warn','',{dir:'auto'}):null,
      !issues.length?badge(`${unchanged} unchanged`,'neutral','',{dir:'auto'}):null),
    issues.length?note(issues.some(i=>i.code==='wrong_draft')?NEW_COPY:'Correct the workbook and choose it again. No changes applied.','warning'):null,
    group('Blockers',issues),
    warnings.length?note('You can save a draft with warnings. Resolve them before submitting.','warning'):null,
    group('Warnings',warnings),
    group('Changes',changed),
    !issues.length&&!changed.length?el('strong',{},'No changes in this workbook'):null,
    ready?el('div',{class:'excel-scope'},
      el('span',{},bidi(source_name),' · ',bidi(`${removals?plural(removals,'removal')+' · ':''}One Undo`)),
      el('div',{},button(`Apply ${counts[0]} to draft`,apply,'primary'))):
      changed.length&&!issues.length?note('The whole batch could not be verified. Check the draft and choose the file again.','warning'):null);
  return {result,summary:counts.join(' · ')};
}

function downloadDates(rota:ServerExportRota,day:string){
  const {starts_on,ends_on}=rota,bounds={required:true,min:starts_on,max:lastIncludedDate(ends_on)};
  const anchor=day>=starts_on&&day<ends_on?day:starts_on;
  const start=[starts_on,monthStart(anchor)].sort()[1],end=[ends_on,monthStart(anchor,1),shiftDay(start,DRAFT_GRID_MAX_DAYS)].sort()[0];
  const first=field('First day','date',start,bounds),last=field('Last day (included)','date',end,bounds);
  lastDayIncluded(last.input);
  const dates=dateRange(`Duty start dates · up to ${DRAFT_GRID_MAX_DAYS} days`,first,last,{maxDays:DRAFT_GRID_MAX_DAYS});
  dates.dataset.lookup='';
  const check=inlineCheck(last,()=>{
    const a=dateValue(first.input),b=dateValue(last.input);
    return a&&b&&b>shiftDay(a,DRAFT_GRID_MAX_DAYS)?`Choose at most ${DRAFT_GRID_MAX_DAYS} days.`:'';
  });
  for(const event of ['input','change'])first.input.addEventListener(event,check);
  const range=()=>first.input.reportValidity()&&last.input.reportValidity()?{start:dateValue(first.input),end:dateValue(last.input)}:null;
  return {dates,range};
}

export function draftExcelPanel(options:Options){
  if(!options.permitted())return;
  let dispose:()=>void;
  const returning=options.mode==='review';
  dockPanel({key:'schedule-excel',className:'excel-panel',title:returning?TERMS.bringChangesBack:TERMS.workInExcel,
    sub:returning?'Review before applying · Draft only':'Draft grid · Filters don’t apply',
    onClose:()=>dispose?.(),build:({body,close})=>{
      body.dataset.feedbackSkip='';
      const life=new AbortController(),result=el('div');
      let active:{controller:AbortController;file:File}|undefined,source:ScheduleExportDraft|undefined,saving=false,moved=false;
      const cancel=()=>{active?.controller.abort();active=undefined;};
      const reset=onSessionReset(()=>{dispose();body.replaceChildren();});
      dispose=()=>{cancel();life.abort();reset();};
      const message=(words:string,action?:HTMLButtonElement)=>{
        const hadFocus=result.contains(document.activeElement)||saving,text=note(words,'warning');
        result.replaceChildren(text);
        if(action)result.append(action);
        if(hadFocus){text.tabIndex=-1;text.focus();}
        announce(words);
      };
      const refresh=()=>button('Refresh Schedule',()=>{close();return options.refresh();});
      const stop=(words:string,action?:HTMLButtonElement)=>{
        const hadFocus=body.contains(document.activeElement);
        dispose();body.replaceChildren(result);message(words,action);
        if(hadFocus){result.tabIndex=-1;result.focus();}
      };
      const allowed=()=>{
        if(life.signal.aborted||!body.isConnected)return false;
        if(!options.permitted()){stop(ROLE_REFUSED);return false;}
        return true;
      };
      const offerRecheck=()=>{
        if(!active)return;
        const {file}=active;
        cancel();
        message('The draft changed. Review your edits again before applying.',button('Check file again',()=>check(file)));
      };
      const stale=()=>{
        moved=true;
        if(saving)return;
        if(returning)offerRecheck();else stop(MOVED,refresh());
      };
      window.addEventListener('live-changes',event=>{
        if(!allowed()||returning&&!active)return;
        const changes=(event as CustomEvent<LiveChange[]|null>).detail;
        if(!changes||changes.some(c=>c.scope==='workspace'?!source||!c.id||c.id===source.id:
          ['availability','people','catalogue','rules','settings','access'].includes(c.scope)))stale();
      },{signal:life.signal});
      if(!allowed())return;
      if(options.mode==='download'){
        const rota=options.current();
        if(!rota||rota.source.kind!=='draft'){stop(MOVED,refresh());return;}
        source=rota.source;
        const draft=source,{dates,range}=downloadDates(rota,options.day);
        const same=()=>{
          const next=options.current()?.source;
          return next?.kind==='draft'&&next.id===draft.id&&next.revision===draft.revision;
        };
        const save=async()=>{
          if(!allowed())return;
          if(!same()){stop(MOVED,refresh());return;}
          const days=range();
          if(!days)return;
          result.replaceChildren();
          const limit=readTimeout(DRAFT_GRID_DOWNLOAD_PATH),timeout=AbortSignal.timeout(limit);
          const signal=AbortSignal.any([life.signal,timeout]);
          const input:DraftGridInput={source:draft,range:days};
          dates.inert=true;
          try{
            const file=await downloadBlob(DRAFT_GRID_DOWNLOAD_PATH,{method:'POST',body:input,signal});
            if(!allowed())return;
            if(!same()){stop(MOVED,refresh());return;}
            download(file.blob,file.filename||'Draft grid.xlsx');
          }catch(e){
            if(!allowed())return;
            if(timeout.aborted){message(timedOutWords(limit));return;}
            if(sessionChanged(e))return;
            if(refused(e)){stop(ROLE_REFUSED);return;}
            if(e instanceof ApiError&&[404,409].includes(e.status)){stop(MOVED,refresh());return;}
            message(errorWords(e)||'Download failed. Try again.');
          }finally{dates.inert=false;}
        };
        body.append(el('div',{class:'excel-scope'},el('strong',{},bidi(rota.name)),el('span',{},bidi(`Revision ${draft.revision} · ${departmentTimeZone()}`))),
          dates,el('span',{},'Use a Staff label or short code. Type ',bidi(DRAFT_GRID_REMOVE,{dir:'ltr'}),' to remove an assignment. Clearing a name won’t remove it.'),
          el('div',{},withIcon(button('Download working copy (.xlsx)',save,'primary'),'download')),result);
        return;
      }

      const mode=excelReturnPicker('draft',options.published);
      const picker=el('input',{type:'file',accept:'.xlsx',autocomplete:'off','aria-label':'Draft grid (.xlsx)'});
      const choose=withIcon(button('Choose Excel file',()=>picker.click()),'upload');
      const check=async(file:File)=>{
        if(saving||!allowed())return;
        cancel();source=undefined;moved=false;
        if(!file.size||!file.name.toLowerCase().endsWith('.xlsx')){message(WRONG_FILE);return;}
        if(file.size>SCORE_CHECK_LIMITS.file_bytes){message(`Choose a file up to ${SCORE_CHECK_LIMITS.file_bytes/1024/1024} MiB.`);return;}
        active={controller:new AbortController(),file};
        const {signal}=active.controller;
        const fresh=()=>!signal.aborted&&allowed();
        const loading=skeleton('lines','Checking workbook…');
        if(result.contains(document.activeElement)){result.tabIndex=-1;result.focus();}
        result.replaceChildren(loading);
        const form=new FormData();
        form.set('file',file);
        try{
          const data=await request<DraftGridPreview>(DRAFT_GRID_PREVIEW_PATH,{method:'POST',body:form,question:true,signal});
          await settle(loading);
          if(!fresh())return;
          source=data.source;
          const current=()=>fresh()&&!moved&&(knownRevision(data.source.id)??0)<=data.source.revision;
          if(!current()){stale();return;}
          const apply=async()=>{
            const batch=data.command;
            if(saving||!batch||!fresh())return;
            if(!current()){stale();return;}
            saving=true;mode.inert=true;choose.disabled=true;
            let saved:BulkApplyResult;
            try{
              saved=await ownErrors(()=>command<BulkApplyResult>(batch.kind,batch.payload,batch.target_id??undefined,
                batch.expected_revision??undefined,batch.expected_fingerprint??undefined,current));
            }catch(e){
              if(!fresh())return;
              if(refused(e)){stop(ROLE_REFUSED);return;}
              if(e instanceof UnconfirmedSave){
                cancel();message(e.message,refresh());return;
              }
              if(!current()||e instanceof ApiError&&['STALE_PREVIEW','STALE_REVISION','PREVIEW_REQUIRED'].includes(e.code)){
                offerRecheck();return;
              }
              if(sessionChanged(e))return;
              cancel();
              message(errorWords(e)||'Check the draft before trying again.',refresh());return;
            }finally{saving=false;mode.inert=false;choose.disabled=false;}
            const total=new Set(data.changed.map(c=>c.item_index)).size;
            if(!life.signal.aborted)close();
            if(saved.counts?.changed!==total||!saved.undo||saved.undo_partial){
              notify('Check the draft before continuing. The server did not confirm every change and one Undo.','warning');
            }else{
              const warnings=saved.warnings?.length||data.warnings.length;
              notify(`${plural(data.changed.length,'change')} applied to the draft.${warnings?' Check warnings before submitting.':''}`,
                warnings?'warning':'success',undefined,undefined,undefined,{undoOnWarning:true});
            }
            await options.refresh();
          };
          const shown=review(data,apply);
          result.replaceChildren(el('div',{class:'excel-filename muted'},bidi(file.name)),shown.result);
          announce(shown.summary,true);
        }catch(e){
          if(!fresh()||sessionChanged(e))return;
          cancel();
          if(refused(e)){message('Choose a workbook for a draft you can edit.');return;}
          if(e instanceof ApiError&&e.code==='INVALID_WORKBOOK'){
            message(WRONG_FILE,button('Switch to published rota',options.published));return;
          }
          if(e instanceof ApiError&&e.code==='STALE_REVISION'){message(NEW_COPY,refresh());return;}
          message(errorWords(e)||'Couldn’t check the workbook. Choose the file again.');
        }
      };
      picker.addEventListener('change',()=>{
        const file=picker.files?.[0];picker.value='';
        if(file)void check(file);
      });
      body.append(mode,el('span',{},bidi(`Choose a draft grid from ${TERMS.workInExcel}. Edits in hidden rows count too.`)),el('div',{},choose),result);
    }});
}
