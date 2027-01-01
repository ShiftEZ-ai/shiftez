/** A working copy of one publication. The server identifies a returned file, even when the grid has moved on.
 * The only writes here are the browser's download and the server's export audit. */
import {ApiError,downloadBlob,onSessionReset,request,sessionChanged} from './api.js';
import {lastIncludedDate} from './date_picker.js';
import {agree,announce,badge,bidi,button,dayRange,download,el,errorWords,formatDutySpan,note,notify,refused,ROLE_REFUSED,withIcon} from './dom.js';
import {CONTINUITY_DOWNLOAD_PATH,CONTINUITY_PREVIEW_PATH,type ContinuityIssue,type ContinuityPreview,type ContinuityRow,
  type ContinuityUpload,type LiveChange,type ScheduleExportPublished} from './generated.js';
import {focusShown} from './issue_marker.js';
import {readTimeout,settle,skeleton,timedOutWords} from './loading.js';
import type {ServerExportRota} from './schedule_export.js';
import {dockPanel} from './side_panel.js';
import {renderMorePager} from './table_view.js';
import {TERMS} from './terms.js';

const ACTION={replace:'Replace',absent:'Absent',extra:'Extra cover'} satisfies Record<ContinuityRow['action'],string>;
const BLOCKER={
  no_current_publication:'No current publication. Check which rota now covers these dates.',
  pending_review:'Changes are awaiting review. Wait for the decision, then check the file again.',
  unsent_changes:'Open the unsent changes in Schedule and finish that list first.',
} satisfies Record<NonNullable<ContinuityPreview['stage_blocker']>,string>;
const DECISION={
  absence_or_not_absent:'Decide whether to record an absence.',
  absence_category:'Choose an absence category in Schedule.',
} satisfies Record<NonNullable<ContinuityRow['required_decision']>,string>;
const scope=(name:string,start:string,source:ScheduleExportPublished,end=source.in_force_until)=>el('div',{class:'excel-scope'},
  el('strong',{},bidi(name)),el('span',{},bidi(dayRange(start,lastIncludedDate(end))),' · ',`Version ${source.sequence}`));

function change(row:ContinuityRow,zone:string){
  const linked=row.related_rows.filter(n=>n!==row.row);
  const when=formatDutySpan(row.start,row.end,zone,{viewerZone:null,sameDaySep:' · '});
  const where=[row.duty,row.location,row.services].filter(Boolean).join(' · ');
  return el('li',{},
    el('div',{class:'pc-state-line'},el('strong',{},`Row ${row.row} · ${ACTION[row.action]}`),
      row.timing==='ended'?badge('Ended','neutral'):row.timing==='in_progress'?badge('In progress','info'):null),
    row.message?el('strong',{},bidi(row.message)):null,
    el('span',{},bidi(when)),el('span',{class:'muted'},bidi(where)),
    el('dl',{},el('dt',{},'Before'),el('dd',{},bidi(row.before??(row.action==='extra'?'Existing team':'Unknown'))),
      el('dt',{},'After'),el('dd',{},bidi(row.after??(row.action==='absent'?'Absent':'Unknown')))),
    row.required_decision?el('span',{},bidi(DECISION[row.required_decision])):null,
    row.changed.length?el('span',{},'Changed since download · ',bidi(row.changed.map(field=>field.replaceAll('_',' ')).join(', '))):null,
    linked.length?el('span',{},'Linked rows · ',bidi(linked.join(', '))):null,
    row.swap_id?el('span',{},el('a',{class:'link-button',href:'#requests?open='+encodeURIComponent(row.swap_id),
      target:'_blank',rel:'noopener','aria-label':`Open swap in new tab for row ${row.row} in Requests`},'Open swap in new tab')):null);
}

function swapSteps(steps:string){
  const text=el('p',{},bidi(steps));
  const copy=button('Copy swap steps',async()=>{
    try{await navigator.clipboard.writeText(steps);notify('Swap steps copied.');}
    catch{notify('Copying is blocked. Select the steps above and copy them.','warning');}
  },'secondary small');
  return el('details',{},el('summary',{},'Swap steps for staff'),text,withIcon(copy,'copy'));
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
    const next=rows.slice(start,start+20).map(r=>'action' in r?change(r,zone):problem(r));
    list.append(...next);
    const shown=list.childElementCount;
    renderMorePager(pager,{show:shown<rows.length,status:`Showing ${shown} of ${rows.length}`,label:'Show more',onMore:more});
    if(start)focusShown(next[0]);
  };
  if(open)more();else section.addEventListener('toggle',()=>{if(section.open&&!list.childElementCount)more();});
  return section;
}

function review(data:ContinuityPreview){
  const {source,source_name,starts_on,target,timezone,issues,held,changed,recorded,unchanged,stage_blocker}=data;
  const attention=issues.length+held.length;
  const counts=[`${attention} ${agree(attention)} attention`,`${changed.length} changed`,`${recorded.length} already recorded`];
  const result=el('div',{class:'excel-review'},scope(source_name,starts_on,source,data.ends_on),
    el('div',{class:'muted'},target?`Current version ${target.sequence} · `:'',bidi(timezone)),
    el('div',{class:'pc-state-line'},...counts.map((label,i)=>badge(label,i===0&&attention?'warn':'neutral','',{dir:'auto'}))),
    stage_blocker?note(BLOCKER[stage_blocker],'warning'):null,
    data.swap_steps?swapSteps(data.swap_steps):null,
    group('Needs attention',[...issues,...held],timezone,true),
    changed.length?el('span',{},bidi('Screened for review only. Proposed changes still need to be checked together.')):null,
    group('Changed',changed,timezone,true),
    !attention&&!changed.length?el('strong',{},recorded.length?'No new changes':'No changes in this workbook'):null,
    group('Already recorded',recorded,timezone,false),
    unchanged?el('details',{},el('summary',{},`Unchanged · ${unchanged}`),el('p',{},'Rows without edits stay as published.')):null);
  return {result,summary:counts.join(' · ')};
}

const WRONG_FILE=`Choose the .xlsx file from ${TERMS.workInExcel}. Report exports can’t be brought back.`;
const MOVED=`Check the current published rota and reopen ${TERMS.workInExcel}.`;
const STALE='The schedule changed. Choose the file again to check it against the latest rota.';
const SAVE_IN_SCHEDULE='Enter changes in Schedule to save them.';
type Current=()=>ServerExportRota|null;
export function excelPanel(mode:'download'|'preview',permitted:()=>boolean,current:Current){
  if(!permitted())return;
  let dispose:()=>void;
  const returning=mode==='preview';
  dockPanel({key:'schedule-excel',className:'excel-panel',title:returning?TERMS.bringChangesBack:TERMS.workInExcel,
    sub:returning?'Preview only · No changes saved':'Whole published rota · Filters don’t apply',
    onClose:()=>dispose?.(),build:({body})=>{
      body.dataset.feedbackSkip='';
      const life=new AbortController();
      let active:AbortController|undefined;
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
          el('span',{},bidi(`Edit Covering and Action in Excel. “${TERMS.bringChangesBack}” only shows a preview. ${SAVE_IN_SCHEDULE}`)),
          el('div',{},withIcon(button('Download working copy (.xlsx)',save,'primary'),'download')),result);
        return;
      }
      const picker=el('input',{type:'file',accept:'.xlsx',autocomplete:'off','aria-label':'Working copy (.xlsx)'});
      const check=async(file:ContinuityUpload['file'])=>{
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
          const shown=review(data);
          result.replaceChildren(el('div',{class:'excel-filename muted'},bidi(file.name)),shown.result);
          announce(shown.summary,true);
        }catch(e){
          if(!fresh()||sessionChanged(e))return;
          cancel();
          if(refused(e)){stop(ROLE_REFUSED);return;}
          const wrong=e instanceof ApiError&&(e.code==='INVALID_WORKBOOK'||e.status===404||e.status===409);
          result.replaceChildren(note(wrong?WRONG_FILE:errorWords(e)||'Couldn’t check the workbook. Choose the file again.','error'));
        }
      };
      picker.addEventListener('change',()=>{
        const file=picker.files?.[0];
        picker.value='';
        if(file)void check(file);
      });
      const choose=withIcon(button('Choose Excel file',()=>picker.click(),'primary'),'upload');
      body.append(el('span',{},bidi(`Choose a file from ${TERMS.workInExcel}. ${SAVE_IN_SCHEDULE}`)),el('div',{},choose),result);
    }});
}
