/** A working copy of one publication. The server identifies a returned file, even when the grid has moved on.
 * Only an explicit selection can enter the publication's unsent change list. */
import {ApiError,downloadBlob,onSessionReset,request,sessionChanged,stageWorkbook,UnconfirmedSave} from './api.js';
import {lastIncludedDate} from './date_picker.js';
import {agree,announce,badge,bidi,button,dayRange,download,el,errorWords,formatDutySpan,note,refused,ROLE_REFUSED,withIcon} from './dom.js';
import {CONTINUITY_DOWNLOAD_PATH,CONTINUITY_PREVIEW_PATH,type ContinuityIssue,type ContinuityPreview,type ContinuityRow,
  type ContinuityChoice,type ContinuityStaged,type ContinuityUpload,type LiveChange,type ScheduleExportPublished} from './generated.js';
import {excelReturnPicker} from './excel_return.js';
import {focusShown} from './issue_marker.js';
import {readTimeout,settle,skeleton,timedOutWords} from './loading.js';
import {replacementWords} from './replacement_words.js';
import type {ServerExportRota} from './schedule_export.js';
import {chooseCover,EXCEL_PAGE_SIZE} from './schedule_excel_selection.js';
import {dockPanel} from './side_panel.js';
import {renderMorePager} from './table_view.js';
import {TERMS} from './terms.js';

const ACTION={replace:'Replace',absent:'Absent',extra:'Extra cover'} satisfies Record<ContinuityRow['action'],string>;
const BLOCKER={
  no_current_publication:'No current publication. Check which rota now covers these dates.',
  pending_review:'Changes are awaiting review. Wait for the decision, then check the file again.',
  unsent_changes:'Open the unsent changes in Schedule and finish that list first.',
} satisfies Record<NonNullable<ContinuityPreview['stage_blocker']>,string>;
const scope=(name:string,start:string,source:ScheduleExportPublished,end=source.in_force_until)=>el('div',{class:'excel-scope'},
  el('strong',{},bidi(name)),el('span',{},bidi(dayRange(start,lastIncludedDate(end))),' · ',`Version ${source.sequence}`));

function change(row:ContinuityRow,zone:string){
  const linked=row.related_rows.filter(n=>n!==row.row);
  const worked=row.correction_kind==='worked_duty',words=replacementWords();
  const when=formatDutySpan(row.start,row.end,zone,{viewerZone:null,sameDaySep:' · '});
  const where=[row.duty,row.location,row.services].filter(Boolean).join(' · ');
  return el('li',{},
    el('div',{class:'pc-state-line'},el('strong',{},`Row ${row.row} · ${ACTION[row.action]}`),
      row.timing?badge(words.timing[row.timing],row.timing==='future'?'neutral':'info'):null),
    row.message?el('strong',{},bidi(row.message)):null,
    el('span',{},bidi(when)),el('span',{class:'muted'},bidi(where)),
    el('dl',{},el('dt',{},worked?words.scheduled:'Before'),el('dd',{},bidi(row.before??(row.action==='extra'?'Existing team':'Unknown'))),
      el('dt',{},worked?words.worker:'After'),el('dd',{},bidi(row.after??(row.action==='absent'?'Absent':'Unknown')))),
    row.changed.length?el('span',{},'Changed since download · ',bidi(row.changed.map(field=>field.replaceAll('_',' ')).join(', '))):null,
    linked.length?el('span',{},'Linked rows · ',bidi(linked.join(', '))):null);
}
function problem(issue:ContinuityIssue){
  return el('li',{},el('strong',{},issue.row===null?'Workbook':`Row ${issue.row}`),el('span',{},bidi(issue.message)));
}

/** Build only the first screenful of each group. Keep the workbook row numbers when problems come first. */
function group(title:string,rows:(ContinuityIssue|ContinuityRow)[],zone:string,open:boolean){
  if(!rows.length)return null;
  const list=el('ul',{class:'excel-rows'}),pager=el('div'),section=el('details',{open},
    el('summary',{},title),list,pager);
  const more=()=>{
    const start=list.childElementCount;
    const next=rows.slice(start,start+EXCEL_PAGE_SIZE).map(r=>'action' in r?change(r,zone):problem(r));
    list.append(...next);
    const shown=list.childElementCount;
    renderMorePager(pager,{show:shown<rows.length,status:`Showing ${shown} of ${rows.length}`,label:'Show more',onMore:more});
    if(start)focusShown(next[0]);
  };
  if(open)more();else section.addEventListener('toggle',()=>{if(section.open&&!list.childElementCount)more();});
  return section;
}

type OpenChanges=(publication:string,day:string)=>void;
function review(data:ContinuityPreview,stage:(rows:ContinuityChoice[])=>Promise<void>,open:OpenChanges){
  const {source,source_name,starts_on,target,timezone,issues,held,changed,recorded,unchanged,stage_blocker}=data;
  const attention=issues.length+held.length;
  const counts=[`${attention} ${agree(attention)} attention`,`${changed.length} changed`,`${recorded.length} already recorded`];
  const result=el('div',{class:'excel-review'},scope(source_name,starts_on,source,data.ends_on),
    el('div',{class:'muted'},target?`Current version ${target.sequence} · `:'',bidi(timezone)),
    el('div',{class:'pc-state-line'},...counts.map((label,i)=>badge(label,i===0&&attention?'warn':'neutral','',{dir:'auto'}))),
    stage_blocker?note(BLOCKER[stage_blocker],'warning'):null,
    stage_blocker&&target?el('div',{},button('Review published changes',()=>open(target.id,starts_on))):null,
    group('Needs attention',[...issues,...held],timezone,true),
    changed.length&&target&&!stage_blocker?chooseCover(changed,timezone,change,stage):group('Changed',changed,timezone,true),
    !attention&&!changed.length?el('strong',{},recorded.length?'No new changes':'No changes in this workbook'):null,
    group('Already recorded',recorded,timezone,false),
    unchanged?el('details',{},el('summary',{},`Unchanged · ${unchanged}`),el('p',{},'Rows without edits stay as published.')):null);
  return {result,summary:counts.join(' · ')};
}

function staged(data:ContinuityPreview,saved:ContinuityStaged,open:OpenChanges){
  const {staged_rows,unselected_rows,held_rows,issue_rows,publication_id}=saved;
  const rows=(title:string,numbers:(number|null)[],all:(ContinuityIssue|ContinuityRow)[])=>{
    const included=new Set(numbers);
    return group(`${title} · ${numbers.length}`,all.filter(r=>included.has(r.row)),data.timezone,false);
  };
  const {timing}=replacementWords(),selected=new Set(staged_rows);
  const confirmed=data.changed.filter(r=>selected.has(r.row));
  const day=confirmed.find(r=>r.row===staged_rows[0])?.date??data.starts_on;
  const past=confirmed.filter(r=>r.timing==='ended').length;
  const future=confirmed.filter(r=>r.timing==='future').length;
  return el('div',{class:'excel-review'},scope(data.source_name,data.starts_on,data.target??data.source),
    el('strong',{role:'status'},bidi(`${staged_rows.length} staged · Nothing sent for approval`)),
    el('div',{class:'pc-state-line'},
      past?badge(`${timing.ended} · ${past}`,'info','',{dir:'auto'}):null,
      future?badge(`${timing.future} · ${future}`,'neutral','',{dir:'auto'}):null),
    el('div',{},button('Review changes or undo',()=>open(publication_id,day),'primary')),
    rows('Needs attention',issue_rows,data.issues),rows('Held',held_rows,data.held),
    rows('Not selected',unselected_rows,data.changed),group(`Staged · ${staged_rows.length}`,confirmed,data.timezone,false),
    group(`Already recorded · ${data.recorded.length}`,data.recorded,data.timezone,false));
}

const WRONG_FILE=`Choose the .xlsx file from ${TERMS.workInExcel}. Report exports can’t be brought back.`;
const MOVED=`Check the current published rota and reopen ${TERMS.workInExcel}.`;
const STALE='The schedule changed. Choose the file again to check it against the latest rota.';
type Current=()=>ServerExportRota|null;
export function excelPanel(mode:'download'|'preview',permitted:()=>boolean,current:Current,open:OpenChanges,showDraft?:()=>void){
  if(!permitted())return;
  let dispose:()=>void;
  const returning=mode==='preview';
  dockPanel({key:'schedule-excel',className:'excel-panel',title:returning?TERMS.bringChangesBack:TERMS.workInExcel,
    sub:returning?'Review edits before staging':'Whole published rota · Filters don’t apply',
    onClose:()=>dispose?.(),build:({body})=>{
      body.dataset.feedbackSkip='';
      const life=new AbortController();
      let active:AbortController|undefined,staging=false,moved=false;
      const cancel=()=>{active?.abort();active=undefined;};
      const reset=onSessionReset(()=>{dispose();body.replaceChildren();});
      dispose=()=>{cancel();life.abort();reset();};
      const result=el('div');
      const stop=(words:string)=>{
        dispose();
        const hadFocus=body.contains(document.activeElement),message=note(words,'warning');
        body.replaceChildren(message);
        if(hadFocus){message.tabIndex=-1;message.focus();}
        announce(words);
      };
      const allowed=()=>{
        if(life.signal.aborted)return false;
        if(!permitted()){stop(ROLE_REFUSED);return false;}
        return true;
      };
      const live=(event:Event)=>{
        if(!allowed())return;
        const changes=(event as CustomEvent<LiveChange[]|null>).detail;
        if(returning){
          if(active&&(!changes||changes.some(c=>!['inbox','feedback','jobs'].includes(c.scope)))){
            if(staging){moved=true;return;}
            const hadFocus=result.contains(document.activeElement);
            cancel();result.replaceChildren(note(STALE,'warning'));announce(STALE);
            if(hadFocus)choose.focus();
          }
        }else if(!changes||changes.some(c=>c.scope==='publication'))stop(MOVED);
      };
      window.addEventListener('live-changes',live,{signal:life.signal});
      if(!allowed())return;
      if(!returning){
        const rota=current(),source=rota?.source;
        if(!rota||source?.kind!=='published'){stop(MOVED);return;}
        const same=()=>{
          const next=current()?.source;
          return next?.kind==='published'&&next.id===source.id&&next.sequence===source.sequence&&next.in_force_until===source.in_force_until;
        };
        const save=async()=>{
          if(!allowed())return;
          if(!same()){stop(MOVED);return;}
          result.replaceChildren();
          const limit=readTimeout(CONTINUITY_DOWNLOAD_PATH),timeout=AbortSignal.timeout(limit);
          const signal=AbortSignal.any([life.signal,timeout]);
          try{
            const file=await downloadBlob(CONTINUITY_DOWNLOAD_PATH,{method:'POST',body:source,signal});
            if(!body.isConnected||life.signal.aborted||!allowed())return;
            if(!same()){stop(MOVED);return;}
            download(file.blob,file.filename||'Working rota.xlsx');
          }catch(e){
            if(!body.isConnected||life.signal.aborted||sessionChanged(e))return;
            if(refused(e)){stop(ROLE_REFUSED);return;}
            if(e instanceof ApiError&&[404,409].includes(e.status)){stop(MOVED);return;}
            result.replaceChildren(note(timeout.aborted?timedOutWords(limit):errorWords(e)||'Download failed. Try again.','error'));
          }
        };
        body.append(scope(rota.name,rota.starts_on,source),
          el('span',{},bidi(`Edit Covering and Action in Excel. Keep absence reasons out of the file. Choose them in “${TERMS.bringChangesBack}”.`)),
          el('div',{},withIcon(button('Download working copy (.xlsx)',save,'primary'),'download')),result);
        return;
      }
      const switchMode=showDraft?excelReturnPicker('published',showDraft):null;
      if(switchMode)body.append(switchMode);
      const picker=el('input',{type:'file',accept:'.xlsx',autocomplete:'off','aria-label':'Working copy (.xlsx)'});
      const check=async(file:ContinuityUpload['file'],again=false)=>{
        cancel();
        if(!allowed())return;
        if(!file.size||!file.name.toLowerCase().endsWith('.xlsx')){
          result.replaceChildren(note(WRONG_FILE,'warning'));announce(WRONG_FILE);return;
        }
        active=new AbortController();
        const {signal}=active;
        const fresh=()=>!signal.aborted&&body.isConnected&&allowed();
        const loading=skeleton('lines','Checking workbook…');
        result.replaceChildren(loading);
        const form=new FormData();
        form.set('file',file);
        try{
          const data=await request<ContinuityPreview>(CONTINUITY_PREVIEW_PATH,{method:'POST',body:form,question:true,signal});
          await settle(loading);
          if(!fresh())return;
          const status=el('div');
          const stage=async(rows:ContinuityChoice[])=>{
            const target=data.target;
            if(staging||!fresh()||!target||data.stage_blocker)return;
            if(switchMode)switchMode.inert=true;
            staging=true;moved=false;choose.disabled=true;shown.result.inert=true;
            const saving=el('div',{role:'status',tabindex:-1},'Checking selected changes together…');
            status.replaceChildren(saving);saving.focus();
            try{
              const saved=await stageWorkbook(file,{fingerprint:data.fingerprint,rows},()=>fresh()&&!moved);
              if(!fresh())return;
              cancel();
              result.replaceChildren(staged(data,saved,open));
              result.querySelector('button')?.focus();
            }catch(e){
              if(!fresh())return;
              if(refused(e)){stop(ROLE_REFUSED);return;}
              if(e instanceof UnconfirmedSave||e instanceof ApiError&&e.status>=500){
                cancel();
                result.replaceChildren(note(errorWords(e)||'Check the change list before trying again.','warning'),
                  button('Review published changes',()=>open(target.id,data.starts_on)));
                result.querySelector('button')?.focus();return;
              }
              if(moved||e instanceof ApiError&&[404,409,428].includes(e.status)){
                void check(file,true);return;
              }
              if(sessionChanged(e))return;
              const message=note(`Nothing staged. ${errorWords(e)||'Check your selection.'}`,'error');
              message.tabIndex=-1;saving.replaceWith(message);message.focus();
            }finally{
              if(switchMode)switchMode.inert=false;
              staging=false;choose.disabled=false;shown.result.inert=false;saving.remove();
            }
          };
          const shown=review(data,stage,open);
          result.replaceChildren(status,el('div',{class:'excel-filename muted'},bidi(file.name)),shown.result);
          if(again){
            const message=note('The schedule changed. Review the updated rows and select again.','warning');
            message.tabIndex=-1;status.append(message);message.focus();
          }
          announce(shown.summary,true);
        }catch(e){
          if(!fresh()||sessionChanged(e))return;
          cancel();
          if(refused(e)){stop(ROLE_REFUSED);return;}
          const wrong=e instanceof ApiError&&(e.code==='INVALID_WORKBOOK'||e.status===404||e.status===409);
          result.replaceChildren(note(wrong?WRONG_FILE:errorWords(e)||'Couldn’t check the workbook. Choose the file again.','error'));
          if(wrong&&showDraft)result.append(button('Switch to draft grid',showDraft));
        }
      };
      picker.addEventListener('change',()=>{
        const file=picker.files?.[0];
        picker.value='';
        if(file)void check(file);
      });
      const choose=withIcon(button('Choose Excel file',()=>picker.click()),'upload');
      body.append(el('span',{},bidi(`Choose a file from ${TERMS.workInExcel}. Edits in rows hidden by Excel filters count too.`)),el('div',{},choose),result);
    }});
}
