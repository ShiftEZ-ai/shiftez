/** A file supplies proposed additions only. The server reads the sheet, resolves people and
 *  binds each choice to its original row. Only the shared bulk preview can submit them. */
import {ApiError,onSessionChange,request,sessionChanged,sessionKey} from './api.js';
import {bulkSettings,bulkWork} from './bulk.js';
import type {BulkBody} from './bulk_change.js';
import {csvText} from './csv_text.js';
import {lastIncludedDate} from './date_picker.js';
import {area,bidi,button,check,dayRange,disabledWhy,download,el,field,holdAfterPress,
  note,phoneQuery,plural,select,weekdayNames,withIcon} from './dom.js';
import {BULK_LIMITS,REQUEST_FILE_COLUMNS,REQUEST_FILE_KINDS,REQUEST_FILE_PATH,REQUEST_FILE_REASON_LIMITS,
  SCORE_CHECK_LIMITS,type RequestFileItem,type RequestFileReview,type RequestFileRow} from './generated.js';
import {bulkChanges} from './openers.js';
import {spanParts} from './request_words.js';
import {dockPanel,type Dock} from './side_panel.js';
import {renderMorePager} from './table_view.js';
import {requestTypeWord} from './terms.js';
import {asUtf8} from './text_file.js';
import {wishKindLabel} from './wish_words.js';

const fileLimit=SCORE_CHECK_LIMITS.file_bytes;
const size=`${fileLimit/1024/1024} MiB`;
type Source={file:File;columns?:string[]};
type Matched=RequestFileRow&{item:RequestFileItem;fingerprint:string;person:string};
const matched=(r:RequestFileRow):r is Matched=>!!(r.item&&r.person&&r.fingerprint&&!r.problem);

function template(){
  const save=()=>download(new Blob(['\ufeff',csvText([[...REQUEST_FILE_COLUMNS]])],{type:'text/csv;charset=utf-8'}),'requests.csv');
  return el('div',{class:'bulk-form'},
    el('div',{class:'actions'},withIcon(button('Download CSV template',save,'secondary small'),'download')),
    el('details',{},el('summary',{},'How to fill in the file'),
      el('ul',{},
        el('li',{},'Use one sheet. Enter “me” or a person’s short code, then both dates as YYYY-MM-DD.'),
        el('li',{},'Kind · ',bidi(REQUEST_FILE_KINDS.join(', '),{dir:'ltr'})),
        el('li',{},'For a wish, enter points and leave both times blank.'),
        el('li',{},'For other entries, use HH:MM. For a whole day use 00:00 to 24:00. Weekly entries repeat on the first day’s weekday.'),
        el('li',{},'For leave, include the leave type’s short code.'))));
}

function describe(row:Matched,zone:string){
  const p=row.item.payload;
  if('points' in p)return [wishKindLabel(p.kind),dayRange(p.first_day,p.last_day),plural(p.points,'point')].join(' · ');
  if('weekdays' in p)return [`Unavailable every ${weekdayNames(p.weekdays)}`,`${p.start_time}–${p.end_time}`,
    dayRange(p.starts_on,lastIncludedDate(p.ends_on))].join(' · ');
  return [row.leave_type||requestTypeWord(p.kind),spanParts(p.start,p.end,zone).join(' ')].join(' · ');
}

/** Unrecognised headings never come back to the browser. Ask by position and preserve
 *  exact matches, requiring every column once before asking the server again. */
function mapColumns(input:string[],read:(columns:string[])=>Promise<void>){
  const choices=REQUEST_FILE_COLUMNS.map(value=>({value,label:value}));
  const fields=input.map((name,i)=>select(`Column ${String.fromCharCode(65+i)}`,choices,name));
  const values=()=>fields.map(f=>f.input.value);
  const go=button('Check columns',()=>read(values()),'primary');
  const update=()=>{
    const names=new Set(values()),missing=REQUEST_FILE_COLUMNS.filter(c=>!names.has(c));
    disabledWhy(go,missing.length?`Choose each column once. Missing ${missing.join(', ')}.`:'');
  };
  for(const f of fields)f.input.addEventListener('change',update);
  const root=el('div',{class:'bulk-form'},el('h3',{},'Match columns in file order'),...fields.map(f=>f.wrap),el('div',{class:'bulk-foot'},go));
  update();
  return root;
}

/** Keep rendering bounded even for a large file. Only rows actually shown can be chosen. */
function rowTable<T>(label:string,headers:string[],rows:T[],draw:(r:T)=>HTMLTableRowElement){
  const body=el('tbody'),more=el('div');
  let shown=0;
  const append=()=>{
    const next=rows.slice(shown,shown+BULK_LIMITS.sample_rows).map(draw);
    body.append(...next);
    if(shown&&next.length){
      const focus=next[0].querySelector('input')||next[0];
      if(focus===next[0])focus.tabIndex=-1;
      focus.focus();
    }
    shown+=next.length;
    renderMorePager(more,{show:shown<rows.length,status:`${shown} of ${rows.length}`,label:'Show more',onMore:append});
  };
  append();
  return el('div',{class:'table-scroll'},el('table',{class:'plain-table sheet-paste-lines','aria-label':label},
    el('thead',{},el('tr',{},...headers.map(h=>el('th',{scope:'col'},h)))),body),more);
}

function privateReason(row:number){
  const reason=area(`Private reason for row ${row}`,'',2);
  const {input}=reason,{min,max}=REQUEST_FILE_REASON_LIMITS;
  input.required=true;
  input.minLength=min;
  input.maxLength=max;
  input.autocomplete='off';
  input.spellcheck=false;
  input.dataset.private='';
  input.dataset.noRecovery='';
  input.addEventListener('input',()=>input.setCustomValidity([...input.value.trim()].length<min?`Enter at least ${min} characters.`:''));
  reason.wrap.append(el('small',{class:'hint'},'Visible to approvers · no patient information'));
  return reason;
}

type Picked={row:Matched;reason?:HTMLTextAreaElement};
function batch(picked:Picked[]):BulkBody{
  return {reason:'Request file import',
    request_import:picked.map(({row})=>({row:row.row,fingerprint:row.fingerprint})),
    items:picked.map(({row,reason})=>({item_kind:row.item.item_kind,
      payload:{...row.item.payload,...(reason?{private_reason:reason.value.trim()}:{})}}))};
}

function reviewRows(d:Dock,review:RequestFileReview,again:()=>void,done:()=>unknown){
  const {rows,timezone}=review,problems=rows.filter(r=>!matched(r)),matches=rows.filter(matched);
  const root=el('div',{class:'bulk-form','data-feedback-skip':''});
  if(problems.length)root.append(el('h3',{dir:'auto'},`${problems.length} skipped · check these rows`),
    rowTable('Skipped rows',['Row','Problem'],problems,r=>el('tr',{},el('th',{scope:'row'},String(r.row)),
      el('td',{dir:'auto'},r.problem||'This row could not be verified.'))));
  if(!matches.length)return root;

  const selected=new Map<number,Picked>();
  const status=el('span',{class:'muted',role:'status',dir:'auto'}),error=el('div',{role:'alert',tabindex:-1});
  const next=holdAfterPress(button('Preview',()=>bulkWork(preview),'primary'),()=>!selected.size);
  const sync=()=>{
    error.replaceChildren();
    status.textContent=`${selected.size} selected · ${rows.length-selected.size} skipped`;
    disabledWhy(next,selected.size?'':'Select rows to preview.',[],undefined,true);
  };
  const table=()=>rowTable('Matched rows',['Include','Person','Entry'],matches,row=>{
    const choose=check(`Row ${row.row}`),entry=el('td',{},bidi(describe(row,timezone)));
    choose.input.addEventListener('change',()=>{
      if(choose.input.checked){
        const reason=row.item.item_kind==='request.create'?privateReason(row.row):null;
        if(reason)entry.append(reason.wrap);
        selected.set(row.row,{row,reason:reason?.input});
      }else{
        selected.delete(row.row);
        entry.querySelector('.field')?.remove();
      }
      sync();
    });
    return el('tr',{},el('td',{},choose.wrap),el('td',{},bidi(row.person)),entry);
  });
  const matchedRows=el('div');
  if(problems.length){
    const show=button(`Show matched (${matches.length})`,()=>{
      matchedRows.replaceChildren(table());
      matchedRows.querySelector('input')?.focus();
    },'secondary small');
    matchedRows.append(show);
  }else matchedRows.append(table());
  root.append(el('h3',{dir:'auto'},`${matches.length} matched · ${timezone}`),matchedRows,error,
    el('div',{class:'bulk-foot'},status,el('span',{class:'grow'}),next));
  sync();
  return root;

  async function preview(){
    const picked=[...selected.values()].sort((a,b)=>a.row.row-b.row.row);
    if(!picked.length||picked.some(p=>p.reason&&!p.reason.reportValidity()))return;
    const session=sessionKey(),current=()=>root.isConnected&&session===sessionKey();
    const body=batch(picked);
    root.inert=true;
    error.replaceChildren();
    try{
      const bulk=await bulkChanges.load();
      if(!current())return;
      const result=await bulk.previewBulk(body);
      if(!current())return;
      // A request file cannot use the generic partial-apply, staging or resolution paths.
      const items=result.items||[];
      if(!result.source_fingerprint||items.length!==picked.length||items.some((item,i)=>item.index!==i))
        throw new Error('Could not verify every selected row. Review the file again.');
      const blocked=items.filter(i=>i.result!=='ready'&&i.result!=='waiting');
      if(blocked.length){
        error.append(rowTable('Rows to check',['Row','Problem'],blocked,i=>el('tr',{},
          el('th',{scope:'row'},String(picked[i.index].row.row)),el('td',{},i.issues?.[0]?.message||'Leave this row out and try again.'))));
        return;
      }
      const sourceRows=picked.map(({row})=>({record:`Row ${row.row} · ${row.person}`,change:describe(row,timezone)}));
      d.close();
      bulk.openBulkPreview({body,collection:'requests',noun:['entry','entries'],title:'Import requests',sourceRows,
        reviewNote:'Requests and weekly changes go for approval. Wishes are added straight away.',
        back:{label:'Review file again',run:again},message:n=>`${plural(n,'wish','wishes')} added`,onDone:done},result);
    }catch(e){
      if(!current()||sessionChanged(e))return;
      error.append(note((e as Error).message,'error'));
      if(e instanceof ApiError&&e.code.startsWith('STALE_')){
        selected.clear();
        error.append(button('Review file again',()=>{d.close();again();},'secondary'));
        matchedRows.replaceChildren();
        status.replaceChildren();
        next.hidden=true;
      }
    }finally{
      root.inert=false;
      if(error.childElementCount)error.focus();
    }
  }
}

export function requestFile(done:()=>unknown,previous?:Source){
  if(phoneQuery.matches)return;
  const session=sessionKey();
  let detach:(()=>void)|undefined;
  dockPanel({key:'request-file',title:'Import requests',className:'bulk-panel',width:720,onClose:()=>detach?.(),build:d=>{
    // A newly authenticated session must choose the file and enter its own private reasons.
    detach=onSessionChange(d.close);
    const file=field('Request file','file','',{accept:'.xlsx,.csv,.tsv'}),limits=el('small',{class:'hint'},`XLSX, CSV or TSV · up to ${size}`);
    file.wrap.append(limits);
    file.wrap.dataset.feedbackSkip='';
    const stage=el('div',{class:'bulk-form'}),status=el('div',{role:'status',dir:'auto'});
    d.body.append(template(),file.wrap,el('small',{class:'muted',dir:'auto'},'Keep private reasons and decisions out of the file.'),status,stage);
    let turn=0;
    void bulkSettings().then(({settings})=>{
      if(d.body.isConnected)limits.append(` · ${settings.bulk_max_items.toLocaleString()} rows`);
    },e=>{if(!sessionChanged(e)&&d.body.isConnected)limits.append(' · Row limit unavailable');});

    async function load({file:source,columns}:Source){
      const mine=++turn,current=()=>d.body.isConnected&&mine===turn&&sessionKey()===session;
      stage.replaceChildren();
      status.textContent='Checking the file…';
      try{
        if(source.size>fileLimit){
          status.replaceChildren(note(`Choose a file up to ${size}.`,'error'));
          return;
        }
        const read=await asUtf8(source);
        if(!current())return;
        const data=new FormData();
        data.set('file',read.file);
        if(columns)data.set('columns',JSON.stringify(columns));
        const review=await request<RequestFileReview>(REQUEST_FILE_PATH,{method:'POST',question:true,body:data});
        if(!current())return;
        status.textContent=`${plural(review.rows.length,'row')} checked`;
        const again=()=>{if(sessionKey()===session)requestFile(done,{file:source,columns});};
        stage.append(reviewRows(d,review,again,done));
      }catch(e){
        if(!current()||sessionChanged(e))return;
        status.replaceChildren();
        const headings=e instanceof ApiError&&e.code==='REQUEST_FILE_COLUMNS'?(e.details as {columns?:string[]})?.columns:null;
        if(headings?.length===REQUEST_FILE_COLUMNS.length&&!columns){
          stage.append(mapColumns(headings,chosen=>load({file:source,columns:chosen})));
        }else if(headings){
          stage.append(note((e as Error).message,'error'),bidi(REQUEST_FILE_COLUMNS.join(' · '),{dir:'ltr'}));
        }else stage.append(note((e as Error).message,'error'),button('Check file again',()=>load({file:source,columns}),'secondary'));
      }
    }
    file.input.addEventListener('change',()=>{
      const source=file.input.files?.[0];
      if(source)void load({file:source});
      else{turn++;stage.replaceChildren();status.replaceChildren();}
    });
    if(previous){
      const transfer=new DataTransfer();
      transfer.items.add(previous.file);
      file.input.files=transfer.files;
      file.input.dispatchEvent(new Event('input'));
      void load(previous);
    }
  }});
}
