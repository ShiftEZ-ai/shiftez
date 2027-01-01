import {el,select,area,field,check,plural,button,armed,notify,announce,formDialog,latestReading,formatDate,type Choice} from './dom.js';
import {asUtf8} from './text_file.js';
import {parseDay} from './date_picker.js';
import {ApiError,command,pasteCapacity,request,sessionChanged,sessionKey,requireSession} from './api.js';
import {pasteLayout,type MappingScope,type MappingView,type PasteScope,type Use} from './sheet_mapping.js';
import {BULK_LIMITS,SCORE_CHECK_LIMITS,TIME_RESOLVE_BATCH_MAX,type TimeResolveBatchResult} from './generated.js';
import type {SheetField,SheetRow} from './sheet.js';

import {parseTable,splitValues} from './table_text.js';
import {bulkSettings} from './bulk.js';
/** How names are compared when matching: case, accents, a leading # and repeated spaces do not count. */
export const fold=(s:string)=>s.normalize('NFD').replace(/[̀-ͯ]/g,'').trim().toLowerCase().replace(/^#/,'').replace(/\s+/g,' ');
// Tiers: an exact label, across every choice (a tag's label #name is unique even when another tag is named "#name");
// an exact value; then a folded match (case, accents, #) (Cafe vs Café). Each tier counts only when it names ONE record:
// two clinics called "Clinic" (or two mentors of one name) are 'ambiguous', never the first of them.
type Chosen=Choice|'ambiguous'|undefined;
function choose(choices:Choice[],s:string):Chosen{
  const k=fold(s),tiers:((c:Choice)=>boolean)[]=[c=>c.label===s,c=>c.value===s,c=>c.value===s.replace(/^#/,''),c=>fold(c.label)===k||fold(c.value)===k];
  for(const fits of tiers){const hits=choices.filter(fits);if(!hits.length)continue;return new Set(hits.map(c=>c.value)).size===1?hits[0]:'ambiguous';}
  return undefined;
}
const dayWithTime=(raw:string)=>{const m=/^(.+?)[T ]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/.exec(raw.trim());return !!m&&!!parseDay(m[1]);};
const found=(c:Chosen):c is Choice=>!!c&&c!=='ambiguous';
/** Why a pasted value is not read (the dialog's line note): it names several records, or none; a day with a time. */
export const unreadWhy=(f:SheetField,raw:string)=>f.kind==='date'&&dayWithTime(raw)?'has a time: enter only the day':(f.kind==='select'?[raw.trim()]:f.kind==='multi'?splitValues(raw):[]).some(p=>choose(f.choices||[],p)==='ambiguous')
  ?'names more than one record (choose it in the cell)':'not recognised';

/** A typed or pasted text as the field's value (null: not recognised). Dates are read day first (31/12/2026), as
 *  the shared date field reads them; choices by their name or code. */
export function readValue(f:SheetField,raw:string):{value:unknown}|null{
  const s=raw.trim();
  if(f.kind==='number'&&raw!==''){
    // Accept decimal numbers with optional thousands groups. Never coerce stray commas, spaces or JS literals.
    if(!/^[+-]?(?:(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?$/.test(s))return null;
    const n=Number(s.replace(/,/g,''));
    return (f.integer?Number.isSafeInteger(n):Number.isFinite(n))?{value:n}:null;
  }
  if(!s)return f.required?null:{value:f.kind==='multi'?[]:f.kind==='toggle'?false:null};
  // A last day included is stored as the day after (ends_on), as the shared date field's lastDayIncluded does.
  if(f.kind==='date'){const d=parseDay(s);if(!d)return null;if(!f.lastDay)return {value:d};const x=new Date(d+'T12:00:00Z');x.setUTCDate(x.getUTCDate()+1);return {value:x.toISOString().slice(0,10)};}
  if(f.kind==='toggle'){const yes=/^(yes|y|true|1|on)$/i.test(s);return yes||/^(no|n|false|0|off)$/i.test(s)?{value:yes}:null;}
  if(f.kind==='select'){const c=choose(f.choices||[],s);return found(c)?{value:c.value}:null;}
  // Each value as the Sheet copies it (table_text joinValues): a known one by its exact name first ("#student" is the tag
  // student, kept), a new one (tags) by its own name without the "#".
  if(f.kind==='multi'){const parts=splitValues(s),hits=parts.map(p=>choose(f.choices||[],p));
    if(hits.includes('ambiguous'))return null;
    return hits.every(found)?{value:hits.map(c=>(c as Choice).value)}:f.creatable?{value:parts.map((p,i)=>found(hits[i])?(hits[i] as Choice).value:p.replace(/^#/,''))}:null;}
  return f.maxLength&&s.length>f.maxLength?null:{value:s};
}

type Edit={row:SheetRow;key:string;value:unknown};
/** What pasted lines change. A blank cell leaves the saved value alone (`blanks`: how many do) unless `clear`; a required
 *  value is never cleared. Lines that give one record different values change nothing (`clashes`: line → what differs). */
export function lineEdits(lines:{cells:string[];row?:SheetRow}[],columns:{field:SheetField;cell:number}[],clear:boolean,
  differs:(row:SheetRow,key:string,value:unknown)=>boolean){
  const cells=new Map<string,{row:SheetRow;f:SheetField;value:unknown;raw:string;blank:boolean}>(),clashes=new Map<number,string>(),
    said=new Map<string,Set<string>>(),named=new Map<string,number[]>();let blanks=0;
  lines.forEach(({cells:line,row},i)=>{if(!row)return;named.set(row.id,[...(named.get(row.id)||[]),i]);
    for(const {field:f,cell} of columns){const raw=(line[cell]||'').trim(),blank=!raw,v=readValue(f,raw);if(!v)continue;
      if(blank&&!clear){if(differs(row,f.key,v.value))blanks++;continue;}
      const at=JSON.stringify([row.id,f.key]),had=cells.get(at);
      if(!had)cells.set(at,{row,f,value:v.value,raw,blank});
      else if(JSON.stringify(had.value)!==JSON.stringify(v.value)){const words=said.get(row.id)||new Set();
        words.add(`${f.label}: ${had.raw||'blank'} or ${raw||'blank'}`);said.set(row.id,words);}}});
  for(const [id,words] of said)for(const i of named.get(id)!)clashes.set(i,[...words].join(' · '));
  const kept=[...cells.values()].filter(c=>!said.has(c.row.id)&&differs(c.row,c.f.key,c.value));
  return {edits:kept.map(({row,f,value}):Edit=>({row,key:f.key,value})),cleared:kept.filter(c=>c.blank).length,blanks,clashes};
}
/** One pasted line: its record (matched), its candidates (several match), and values that were not recognised; a line
 *  added as a new record also holds the values it is created with. */
type LeaveFinding={duplicate?:boolean;problem?:string;retraction?:{token:string;date:string|null};
  overlaps?:{type:string;starts_on:string;ends_on:string}[]};
export type FileTable={sheet:string;sheets:string[];header:string[];rows:{number:number;cells:Record<number,string>;problems:Record<number,string>;
  types?:Record<number,'number'|'date'|'toggle'>}[];
  date_columns:number[];findings?:string[];codes?:{code:string;days:number}[]};
export function readFile(file:File,sheet?:string,column?:string){
  return uploadTable('/api/bulk/leave-file',file,sheet,column);
}
function uploadTable(path:string,file:File,sheet?:string,column?:string){
  const formData=new FormData();formData.set('file',file);
  if(sheet)formData.set('sheet',sheet);
  if(column!==undefined)formData.set('person_column',column);
  return request<FileTable>(path,{method:'POST',body:formData,question:true});
}
// Excel can strip leading zeroes or convert an identifier to a day. Only use a typed cell for its intended field.
function fileProblem(row:FileTable['rows'][number]|undefined,col:number,field:SheetField){
  const type=row?.types?.[col];
  return row?.problems[col]||(type&&type!==field.kind
    ?'Excel changed the cell type. Format as Text and re-enter the original value, including any leading zeros.':'');
}
type Line={cells:string[];text:string;found:SheetRow[];bad:string[];values?:Record<string,unknown>;leave?:LeaveFinding;number?:number;skip?:boolean};
type LeaveTypeChoice={id:string;name:string;short_code:string};
export const LEAVE_IMPORT_NOTE='This only adds leave. Leave that is not in the file stays as it is.';
const NOT_LEAVE='not-leave';
/** Add rows: each pasted line is a new record of the type, opened in the bulk-change review before anything is saved.
 *  `named`: the field the server's name matcher reads (a person, by name or staff number); `resolve` matches it. */
export type AddRows={fields:SheetField[];named?:string;resolve?:(names:string[])=>Promise<{line:string;ids:string[]}[]>;
  leaveFile?:{types:LeaveTypeChoice[]};create:(records:Record<string,unknown>[],retractions?:Record<number,string>)=>Promise<void>};

/**
 * Paste from Excel (artboard B3): a header row and data rows are read, each pasted column goes to a field (the shared
 * picker) and is either a key that finds the row ("Match rows", e.g. staff number + clinic) or the new value. Lines that
 * find no record, or two, are listed (two: choose which, with the shared picker); dates are read day first. "Stage N
 * changes" stages the values like typed edits. Remembering and sharing are separate from staging.
 */
export function pasteDialog(o:{scope:PasteScope;noun:[string,string];fields:SheetField[];candidates:()=>Promise<SheetRow[]>;
  /** Columns that name the record or its person (name, staff number, short code): matched by the server's name
   *  matcher (`resolve`: each pasted line → the ids it names), never compared here. */
  identity?:(key:string)=>boolean;resolve?:(names:string[])=>Promise<{line:string;ids:string[]}[]>;resolveRows?:(ids:string[])=>Promise<SheetRow[]>;
  text:(row:SheetRow,key:string)=>string;title:(row:SheetRow)=>string;differs:(row:SheetRow,key:string,value:unknown)=>boolean;
  /** `clashes`: how many lines were left out because they give one record different values. */stage:(edits:Edit[],clashes:number)=>void;
  /** A type whose pasted lines may also be added as new records (no fields to change: only that). */add?:AddRows}){
  const canAddFile=o.scope.collection!=='availability'||!!o.add?.leaveFile;
  const intro=`Paste columns for ${o.noun[1]} with headings. Nothing is saved yet.`;
  formDialog('Paste from Excel',intro,form=>{
    const pasted=area('Pasted','',5);pasted.input.placeholder='Staff number\tClinic\tLast day\n10423\tWalk-in North\t31/12/2026';
    const mapping=el('div',{class:'span-2 sheet-paste-map'}),summary=el('p',{class:'matrix-summary span-2',role:'status','aria-live':'polite'}),problems=el('div',{class:'span-2 table-scroll'});
    // Change rows (match each line to a record and stage its new values) or Add rows (each line a new record).
    let adding=!o.fields.length&&!!o.add;
    const mode=o.add&&o.fields.length?select('Mode',[{value:'change',label:'Change rows'},{value:'add',label:'Add rows'}],'change'):null;
    const file=field('Choose a file (XLSX, CSV or TSV)','file','',{accept:'.csv,.tsv,.xlsx'});
    file.wrap.hidden=adding&&!canAddFile;
    const leaveNote=el('p',{class:'muted span-2',hidden:!adding||!o.add?.leaveFile},LEAVE_IMPORT_NOTE);
    const fileStatus=el('div',{class:'span-2'}),fileError=el('p',{class:'field-error',role:'alert'});
    let source:File|null=null,table:FileTable|null=null,uploading=false,uploadId=0;
    let grid=false,gridTable:FileTable|null=null,personColumn='';
    const mappedCodes=new Map<string,string>();
    const leaveTypes=o.add?.leaveFile?.types||[];
    const included=new Map<number,string>();
    fileError.id=`${file.input.id}-error`;file.input.setAttribute('aria-describedby',fileError.id);file.wrap.append(fileError);
    const clearing=check('Blank cells clear the value',false);clearing.wrap.hidden=true;
    clearing.input.addEventListener('change',()=>{reviewPage=0;drawResult();});
    const memory=el('div',{class:'span-2',role:'status'}),session=sessionKey();
    memory.hidden=true;
    form.append(...(mode?[mode.wrap]:[]),pasted.wrap,file.wrap,fileStatus,...(o.add?.leaveFile?[leaveNote]:[]),mapping,memory,clearing.wrap,summary,problems);
    const leaveUpload=()=>!!(source&&adding&&o.add?.leaveFile);
    const fieldsNow=()=>adding?(leaveUpload()?o.add!.fields.filter(f=>f.key!=='kind')
      .map(f=>f.key==='leave_type_id'?{...f,required:true}:f):o.add!.fields):o.fields;
    const named=()=>adding?o.add!.named:undefined;
    let by=new Map(fieldsNow().map(f=>[f.key,f]));
    // Add rows: a required field no column gives takes one value for every line (Type, Private note).
    const every=new Map<string,string>();
    let rows:SheetRow[]|null=null,header:string[]=[],data:string[][]=[],goes:string[]=[],uses:Use[]=[],lines:Line[]=[],showMatched=false;
    let visibleRows:number=BULK_LIMITS.sample_rows,visibleCodes:number=BULK_LIMITS.sample_rows,reviewPage=0;
    mode?.input.addEventListener('change',()=>{adding=mode.input.value==='add';leaveNote.hidden=!adding;
      file.wrap.hidden=adding&&!canAddFile;clearFile();forget();void analyse();});
    // A record chosen for an ambiguous line holds only while that line reads the same and the record is still one of its
    // candidates; a new mapping clears every choice.
    const picked=new Map<number,{cells:string;id:string}>();
    const choice=(l:Line,i:number)=>{const p=picked.get(i);return p&&p.cells===JSON.stringify(l.cells)?l.found.find(r=>r.id===p.id):undefined;};
    const guessField=(h:string)=>{const k=fold(h),hit=(f:SheetField)=>[f.label,f.key.replace(/^\w+\.|_/g,' '),...(f.lastDay?['last day','until']:[]),
      ...(leaveUpload()&&f.key==='start'?['from','start date']:[]),...(leaveUpload()&&f.key==='end'?['end','end date']:[]),
      ...(leaveUpload()&&f.key==='leave_type_id'?['leave type','type']:[]),
      ...(f.key===named()?['name','display name','staff number','short code']:[])].map(fold);
      const exact=fieldsNow().filter(f=>hit(f).includes(k));
      const matches=exact.length?exact:fieldsNow().filter(f=>k.length>2&&hit(f).some(x=>x.startsWith(k)));
      return source&&!leaveUpload()&&matches.length>1?'':matches[0]?.key||'';};
    // Keys (what finds the row) by default: related and read-only fields and choices (a clinic); other fields are values.
    // A line added as a new record has no keys: every column is a value.
    const guessUse=(key:string):Use=>{const f=by.get(key);return !f?'':adding?'value':!f.editable||f.related||f.kind==='select'?'match':'value';};
    const submit=()=>form.querySelector<HTMLButtonElement>('button[type=submit]');
    const changes=()=>lineEdits(lines.map((l,i)=>({cells:l.cells,row:l.bad.length?undefined:l.found.length===1?l.found[0]:choice(l,i)})),
      goes.flatMap((key,cell)=>uses[cell]==='value'?[{field:by.get(key)!,cell}]:[]),clearing.input.checked,o.differs);
    // The new records of the lines read in full, each with its person when one is named (chosen, for a name of several).
    const proposed=(l:Line,i:number)=>{const n=named();if(l.skip||l.bad.length||!l.values)return null;if(!n)return l.values;
      const r=l.found.length===1?l.found[0]:choice(l,i);return r?{...l.values,[n]:r.id}:null;};
    const records=()=>lines.flatMap((l,i)=>{const value=proposed(l,i),token=l.leave?.retraction?.token;
      if(!value||leaveUpload()&&(!l.leave||l.leave.duplicate||token&&included.get(i)!==token))return [];
      return [{value,token}];});
    // Stage waits for the paste to be read: while lines are being matched (or typing has not settled) they are stale.
    const reads=latestReading(pasted.input);let reading=false;
    const currentRead=(mine:number)=>session===sessionKey()&&reads.current(mine);
    const hold=()=>{reading=true;memory.hidden=true;const b=submit();if(b)b.disabled=true;};
    // Results of an earlier text (its lines and their choice lists) are gone once the text changes or its reading fails:
    // Stage can only ever take the lines of the text now pasted (a choice still holds for a line that reads the same).
    const forget=()=>{lines=[];problems.replaceChildren();const b=submit();if(b){b.disabled=true;b.textContent=adding?'Review 0 new rows':'Stage 0 changes';}};
    function clearFile(){source=null;table=null;gridTable=null;grid=false;mappedCodes.clear();uploading=false;uploadId++;
      included.clear();fileStatus.replaceChildren();fileError.textContent='';mapping.replaceChildren();memory.replaceChildren();
      header=[];data=[];goes=[];uses=[];layout=undefined;every.clear();
      file.input.dispatchEvent(new Event('input'));clearing.input.checked=false;clearing.wrap.hidden=true;picked.clear();}
    async function loadFile(sheet?:string){
      if(!source||session!==sessionKey())return;
      window.clearTimeout(timer);picked.clear();every.clear();mappedCodes.clear();
      if(leaveUpload())every.set('private_reason','Leave spreadsheet import');
      clearing.input.checked=false;clearing.wrap.hidden=true;memory.replaceChildren();data=[];
      const mine=++uploadId;reads.start();hold();forget();mapping.replaceChildren();table=null;header=[];included.clear();
      showMatched=false;visibleRows=BULK_LIMITS.sample_rows;visibleCodes=BULK_LIMITS.sample_rows;
      grid=false;gridTable=null;
      uploading=true;fileError.textContent='';summary.replaceChildren('Reading the spreadsheet…');
      try{
        const limit=SCORE_CHECK_LIMITS.file_bytes;
        if(source.size>limit)throw new Error(`The file must be at most ${limit/1024/1024} MiB.`);
        const read=await asUtf8(source);if(mine!==uploadId||session!==sessionKey()||!form.isConnected)return;source=read.file;
        const query=new URLSearchParams({collection:o.scope.collection,mode:adding?'add':'change'});
        const reply=await (leaveUpload()?readFile(source,sheet):uploadTable('/api/bulk/sheet-file?'+query,source,sheet));
        if(mine!==uploadId||session!==sessionKey()||!form.isConnected)return;
        table=reply;uploading=false;
        const worksheet=reply.sheets.length>1?select('Worksheet',reply.sheets.map(name=>({value:name,label:name})),reply.sheet):null;
        worksheet?.input.addEventListener('change',()=>void loadFile(worksheet.input.value));
        if(!leaveUpload()){
          // Keep the picker (and keyboard focus) across successful and refused worksheet changes.
          if(!sheet)fileStatus.replaceChildren(read.shown,...(worksheet?[worksheet.wrap]:[]));
          if(!reply.sheet){summary.replaceChildren('Choose a worksheet.');return;}
          const headings=reply.header.map(fold);
          if(headings.includes('')||new Set(headings).size!==headings.length){
            table=null;
            fileError.textContent='Give each column a distinct heading.';summary.replaceChildren();return;}
          void analyse();return;
        }
        grid=reply.date_columns.filter(col=>col>0).length*2>reply.header.length-1&&reply.date_columns.length>0;
        const layout=select('Rows are',[{value:'rows',label:'One leave per row'},
          {value:'grid',label:'One person per row, a column for each day'}],grid?'grid':'rows');
        const hints=el('div',{hidden:!grid},el('p',{class:'muted'},'Each run of days with the same code is one leave; an empty day ends it.'),
          el('p',{class:'muted'},'Days marked only by colour are not read; add a code.'));
        layout.input.addEventListener('change',()=>{grid=layout.input.value==='grid';hints.hidden=!grid;
          uploadId++;uploading=false;header=[];gridTable=null;fileError.textContent='';picked.clear();included.clear();
          if(grid)startGrid();else void analyse();});
        fileStatus.replaceChildren(el('p',{class:'muted'},source.name+(reply.sheet==='CSV'?'':` · ${reply.sheet}`)),read.shown,
          ...(worksheet?[worksheet.wrap]:[]),...(reply.header.length?[layout.wrap,hints]:[]));
        if(!reply.header.length)fileError.textContent='This file has no header row.';
        if(grid)startGrid();else void analyse();
      }catch(e){if(mine!==uploadId||sessionChanged(e))return;uploading=false;reading=false;
        fileError.textContent=e instanceof ApiError&&e.status===413?`The file must be at most ${SCORE_CHECK_LIMITS.file_bytes/1024/1024} MiB.`:(e as Error).message;
        summary.replaceChildren();}
    }
    function startGrid(){
      const col=table?.header.findIndex(h=>guessField(h)===named())??-1;
      personColumn=col<0?'':String(col);
      void loadGrid();
    }
    async function loadGrid(){
      if(!source||!table||session!==sessionKey())return;
      const mine=++uploadId;reads.start();hold();forget();gridTable=null;
      uploading=false;picked.clear();included.clear();fileError.textContent='';
      drawGridMapping();
      if(!table.date_columns.some(col=>String(col)!==personColumn)){
        fileError.textContent='No column header reads as a date. Put a date over each day column.';summary.replaceChildren();return;
      }
      if(!personColumn){summary.replaceChildren('Choose the column that names the person.');return;}
      uploading=true;summary.replaceChildren('Reading the day columns…');
      try{
        const reply=await readFile(source,table.sheet,personColumn);
        if(mine!==uploadId)return;
        gridTable=reply;uploading=false;
        const exact=new Map<string,string|null>();
        for(const type of leaveTypes)for(const key of [type.name.toLowerCase(),type.short_code.toLowerCase()]){
          if(key)exact.set(key,exact.has(key)&&exact.get(key)!==type.id?null:type.id);
        }
        for(const {code} of reply.codes||[]){
          if(mappedCodes.has(code))continue;
          mappedCodes.set(code,exact.get(code.toLowerCase())||'');
        }
        drawGridMapping();void analyse();
      }catch(e){if(mine!==uploadId||sessionChanged(e))return;uploading=false;fileError.textContent=(e as Error).message;summary.replaceChildren();}
    }
    file.input.addEventListener('change',()=>{
      const selected=file.input.files?.[0];
      // Keep the File and its visible name, but let the picker fire again for a corrected file of the same name.
      file.input.value='';
      if(adding&&!canAddFile)return;
      if(!selected){clearFile();forget();void analyse();return;}
      source=selected;pasted.input.value='';fileStatus.replaceChildren();void loadFile();
    });
    let layout:Awaited<ReturnType<typeof pasteLayout>>,saved:Partial<Record<MappingScope,MappingView>>={},unavailable=false,extraCells=false,edited=false;
    async function readMapping(headings:string[],mine:number){
      const next=await pasteLayout(o.scope,adding,fieldsNow(),headings,fold,o.identity,named());
      if(!next||!currentRead(mine))return;
      requireSession(session);
      const views=await o.scope.read(next.table_key);
      if(!currentRead(mine))return;
      requireSession(session);
      const suggestions=next.suggestions(views);
      return suggestions?{layout:next,...suggestions}:{unavailable:true};
    }
    function showMemory(refocus?:MappingScope){
      let focus:HTMLButtonElement|undefined;
      memory.hidden=true;
      if(leaveUpload()||reading||!data.length)return;
      if(unavailable){memory.replaceChildren('Saved columns unavailable. Check each column.');memory.hidden=false;return;}
      if(!layout)return;
      const current=layout;
      const actions:(HTMLElement|string)[]=[];
      const add=(item:HTMLElement|string)=>{if(actions.length)actions.push(' · ');actions.push(item);};
      function controls(scope:MappingScope){
        const shared=scope==='department',previous=saved[scope],paste=current.encode(goes,uses,scope);
        const editable=!shared||(previous?previous.can_edit:o.scope.share);
        const changed=previous&&(!paste||previous.definition.paste.columns.some((col,i)=>
          col?.field!==paste.columns[i]?.field||col?.use!==paste.columns[i]?.use));
        if(previous){
          const label=shared?'Department columns':'Saved columns';
          if(!changed)add(label);
          else if(shared||saved.department)add(button(shared?'Preview department columns':'Preview saved columns',()=>{
            const proposal=current.restore(previous);
            if(!proposal||layout!==current)return;
            ({goes,uses}=proposal);edited=true;picked.clear();reviewPage=0;drawMapping();void analyse();
          },'',{class:'link-button'}));
          else add(label+' edited');
          if(editable){
            const remove=button(shared?'Remove department columns':'Forget columns',async()=>{
              requireSession(session);
              await command('table_view.delete',{},previous.id,previous.revision);
              if(layout===current){delete saved[scope];showMemory();announce(shared?'Department columns removed.':'Columns forgotten.');}
            },'',{class:'link-button'});
            add(shared?armed(remove,'Confirm removal?'):remove);
          }
        }
        if(editable&&submit()?.disabled===false&&paste&&(!previous||changed)){
          const label=shared?(previous?'Update department columns':'Share columns with department')
            :(previous?'Update saved columns':'Remember columns');
          const payload={scope,table_key:current.table_key,name:shared?current.sharedName:current.name,definition:{paste}};
          const remember=async(trigger:HTMLButtonElement,confirmation?:string):Promise<void>=>{
            requireSession(session);
            try{
              const {view}=await command<{view:MappingView}>(previous?'table_view.update':'table_view.create',
                payload,previous?.id,previous?.revision,confirmation);
              if(layout===current){saved[scope]=view;showMemory();}
            }catch(e){
              const offer=!previous&&pasteCapacity(e,confirmation);
              if(!offer)throw e;
              if(reading||!memory.contains(trigger))return;
              if(offer.available){showMemory(scope);announce('Space is available. Save the columns again.');return;}
              const replaceLabel=offer.recover?'Replace oldest department layout':shared?'Replace my oldest shared layout':'Replace oldest layout';
              const replace:HTMLButtonElement=armed(button(replaceLabel,()=>remember(replace,offer.token),'ghost small'),'Confirm replacement?');
              memory.replaceChildren(offer.recover?'This removes another editor’s oldest department layout, even if hidden from you. This cannot be undone. ':
                shared?'Department layouts full. Replacing yours affects colleagues. ':
                'Layout limit reached for this list and mode. Your oldest layout may be from a previous role. ',replace);
              replace.focus();
            }
          };
          const save=button(label,()=>remember(save),'',{class:'link-button'});
          if(refocus===scope)focus=save;
          add(shared?armed(save,previous?'Replace for department?':'Share with colleagues with the same roles and fields?'):save);
        }
      }
      controls('personal');controls('department');
      memory.replaceChildren(...actions);memory.hidden=!actions.length;focus?.focus();
    }
    async function analyse(){
      if(uploading||session!==sessionKey()||source&&!table?.sheet)return;
      by=new Map(fieldsNow().map(f=>[f.key,f]));
      if(grid&&!gridTable)return;
      const active=grid?gridTable:table;
      const mine=reads.start(),t=source?[active?.header||[],...(active?.rows||[]).map(row=>{
        const cells:string[]=[];for(const [c,value] of Object.entries(row.cells))cells[Number(c)]=value;return cells;
      })]:parseTable(pasted.input.value),headings=t[0]||[],body=t.slice(1);
      const extra=!source&&body.some(row=>row.length>headings.length);
      const changedHeadings=JSON.stringify(headings)!==JSON.stringify(header);
      const fresh=changedHeadings||extra!==extraCells;
      if(!grid&&fresh){
        if(changedHeadings)edited=false;
        if(!edited){goes=headings.map(guessField);uses=goes.map(guessUse);}
        picked.clear();reviewPage=0;
        layout=undefined;saved={};unavailable=false;memory.hidden=true;memory.replaceChildren();
        if(!leaveUpload()&&!extra&&headings.length){
          // Commit the heading identity only once this reading wins. An edit while waiting starts a new lookup.
          if(changedHeadings){header=[];mapping.replaceChildren();}
          hold();forget();summary.replaceChildren('Checking saved columns…');
          let result;
          try{result=await readMapping(headings,mine);}
          catch(e){if(sessionChanged(e))return;result={unavailable:true};}
          if(!currentRead(mine))return;
          if(result&&'layout' in result){
            layout=result.layout;saved=result.saved;
            if(result.proposal&&!edited)({goes,uses}=result.proposal);
          }else unavailable=!!result;
        }
      }
      header=headings;data=body;extraCells=extra;
      if(grid)goes=[named()||'','leave_type_id','start','end'];
      else if(fresh)drawMapping();
      if(source&&!leaveUpload()&&!goes.some(Boolean)){
        reading=false;forget();memory.hidden=true;summary.replaceChildren('Choose the fields for these columns.');return;}
      if(source&&!leaveUpload()){
        const duplicate=fieldsNow().find(f=>goes.indexOf(f.key)!==goes.lastIndexOf(f.key));
        if(duplicate){reading=false;forget();memory.hidden=true;summary.replaceChildren(`Map only one column to ${duplicate.label}.`);return;}
      }
      if(adding)return addLines(mine);
      const keys=goes.map((k,c)=>uses[c]==='match'?c:-1).filter(c=>c>=0);
      // Names, staff numbers and codes go to the server's one name matcher (one call per such column: each pasted
      // line → the records it names); other keys (a clinic) are read as the field's own values.
      const matchCols=o.resolve?keys.filter(c=>o.identity?.(goes[c])):[],other=keys.filter(c=>!matchCols.includes(c));
      const said:Map<string,string[]>[]=[];
      if(rows&&matchCols.length){summary.replaceChildren('Matching names…');hold();
        try{for(const c of matchCols){const vals=[...new Set(data.map((r,i)=>fileProblem(table?.rows[i],c,by.get(goes[c])!)?'':(r[c]||'').trim()).filter(Boolean))];const all:{line:string;ids:string[]}[]=[];
          const chunks=Math.ceil(vals.length/500);
          for(let i=0;i<vals.length;i+=500){const batch=vals.slice(i,i+500);all.push(...await o.resolve!(batch));if(chunks>1)summary.replaceChildren(`Matching ${Math.min(i+batch.length,vals.length).toLocaleString()} / ${vals.length.toLocaleString()}…`);if(!currentRead(mine))return;}
          said.push(new Map(all.map(m=>[m.line,m.ids] as [string,string[]])));}}
        catch(e){if(sessionChanged(e))return;if(currentRead(mine)){reading=false;forget();summary.replaceChildren(el('span',{class:'field-error'},(e as Error).message));}return;}}
      // Only the latest reading of the text now pasted may enable Stage.
      if(!currentRead(mine))return;
      const index=new Map<string,SheetRow[]>(),byId=new Map((rows||[]).map(r=>[r.id,r]));
      if(matchCols.length&&o.resolveRows){try{
        const ids=[...new Set(said.flatMap(x=>[...x.values()].flat()))].filter(id=>!byId.has(id));
        for(let i=0;i<ids.length;i+=500){const found=await o.resolveRows(ids.slice(i,i+500));for(const row of found)byId.set(row.id,row);if(!currentRead(mine))return;}
      }catch(e){if(sessionChanged(e))return;if(currentRead(mine)){reading=false;forget();summary.replaceChildren(el('span',{class:'field-error'},(e as Error).message));}return;}}
      reading=false;
      // Compare days in storage form, including the exclusive end of a last-day field, never its display label.
      const matchFields=other.map(c=>({c,f:by.get(goes[c])!}));
      const rowKey=(r:SheetRow)=>JSON.stringify(matchFields.map(({f})=>f.kind==='date'?r[f.key]??null:fold(o.text(r,f.key))));
      if(rows&&other.length&&!matchCols.length)for(const r of rows){const k=rowKey(r);index.set(k,[...(index.get(k)||[]),r]);}
      lines=data.map((cells,i)=>{
        const fileRow=table?.rows[i],bad=goes.flatMap((key,c)=>{
          if(!key)return [];
          const f=by.get(key)!,raw=cells[c]||'',problem=fileProblem(fileRow,c,f);
          if(problem)return [`${f.label}: ${problem}`];
          if(fileRow&&uses[c]==='match'&&!raw.trim())return [`${f.label}: required to match a row`];
          return uses[c]==='value'&&raw.trim()&&!readValue(f,raw)?[`${f.label}: “${raw}” ${unreadWhy(f,raw)}`]:[];
        });
        const key=JSON.stringify(matchFields.map(({c,f})=>{
          const raw=cells[c]||'';
          if(f.kind!=='date')return fold(raw);
          const day=readValue(f,raw);
          if(!day&&raw.trim()&&!fileProblem(fileRow,c,f))bad.push(`${f.label}: “${raw}” ${unreadWhy(f,raw)}`);
          return day?.value;
        }));
        let found:SheetRow[]=[];
        if(!bad.length&&matchCols.length){const sets=matchCols.map((c,n)=>new Set(said[n]?.get((cells[c]||'').trim())||[]));
          found=[...sets[0]].filter(id=>sets.every(x=>x.has(id))).map(id=>byId.get(id)).filter((r):r is SheetRow=>!!r)
            .filter(r=>rowKey(r)===key);}
        else if(!bad.length&&other.length)found=index.get(key)||[];
        return {cells,number:fileRow?.number,text:keys.map(c=>cells[c]||'').join(' · '),found,bad};});
      // A line that now reads differently, or no longer offers the chosen record, drops its choice.
      for(const i of [...picked.keys()])if(!lines[i]||!choice(lines[i],i))picked.delete(i);
      drawResult();}
    /** Add rows: each line's values read as the fields read them, its person by the server's name matcher. */
    async function addLines(mine:number){
      const n=named(),c=n?goes.indexOf(n):-1;let said=new Map<string,string[]>();
      const name=(cells:string[])=>c>=0?(cells[c]||'').trim():leaveUpload()&&n?(every.get(n)||'').trim():'';
      if((leaveUpload()||c>=0)&&o.add!.resolve){
        const vals=[...new Set(data.map((cells,i)=>c>=0&&fileProblem((grid?gridTable:table)?.rows[i],c,by.get(goes[c])!)?'':name(cells)).filter(Boolean))];
        if(vals.length){summary.replaceChildren('Matching names…');hold();
          try{const all:{line:string;ids:string[]}[]=[];const chunks=Math.ceil(vals.length/500);for(let i=0;i<vals.length;i+=500){const batch=vals.slice(i,i+500);all.push(...await o.add!.resolve(batch));if(chunks>1)summary.replaceChildren(`Matching ${Math.min(i+batch.length,vals.length).toLocaleString()} / ${vals.length.toLocaleString()}…`);if(!currentRead(mine))return;}
            said=new Map(all.map(m=>[m.line,m.ids] as [string,string[]]));}
          catch(e){if(sessionChanged(e))return;if(currentRead(mine)){reading=false;forget();summary.replaceChildren(el('span',{class:'field-error'},(e as Error).message));}return;}}}
      if(!currentRead(mine))return;
      reading=false;
      const labels=new Map(by.get(n||'')?.choices?.map(x=>[x.value,x.label]));
      lines=data.map((cells,i)=>{const values:Record<string,unknown>=leaveUpload()?{kind:'recorded_leave'}:{},bad:string[]=[];
        const fileRow=(grid?gridTable:table)?.rows[i];
        const code=grid?(cells[1]||''):'';
        const text=grid?[name(cells),code,`${formatDate(cells[2],'UTC')} – ${formatDate(cells[3],'UTC')}`].join(' · '):name(cells)||cells.join(' · ');
        if(grid&&mappedCodes.get(code)===NOT_LEAVE)return {cells,text,found:[],bad,skip:true,number:fileRow?.number};
        for(const f of fieldsNow()){const col=goes.indexOf(f.key),raw=grid&&f.key==='leave_type_id'?(mappedCodes.get(code)||''):
          col>=0?cells[col]||'':every.get(f.key)||'';
          const problem=col>=0&&fileProblem(fileRow,col,f);
          if(problem){bad.push(`${f.label}: ${problem}`);continue;}
          if(f.key===n)continue;
          const v=readValue(f,raw);
          if(!v)bad.push(grid&&f.key==='leave_type_id'?'Code not matched.':leaveUpload()&&f.key==='leave_type_id'&&raw.trim()?
            'No leave type named like this.':`${f.label}: ${raw.trim()?`“${raw}” ${unreadWhy(f,raw)}`:'required'}`);
          // A blank optional value is left to the record's own default.
          else if(v.value!==null)values[f.key]=v.value;}
        if(leaveUpload()&&values.start&&values.end&&String(values.start)>=String(values.end))bad.push('Until must be on or after From.');
        const found=(said.get(name(cells))||[]).map(id=>({id,revision:0,title:labels.get(id)||id}));
        return {cells,text,found,bad,values,number:fileRow?.number};});
      for(const i of [...picked.keys()])if(!lines[i]||!choice(lines[i],i))picked.delete(i);
      if(leaveUpload()){
        const candidates=lines.flatMap((l,i)=>{const value=proposed(l,i);return value?[{line:l,value}]:[];});
        if(candidates.length){
          hold();summary.replaceChildren('Checking existing leave…');
          try{
            const local=(day:unknown)=>`${String(day)}T00:00`;
            const locals=[...new Set(candidates.flatMap(({value})=>[local(value.start),local(value.end)]))];
            const byLocal=new Map<string,string>();
            for(let i=0;i<locals.length;i+=TIME_RESOLVE_BATCH_MAX){
              const batch=locals.slice(i,i+TIME_RESOLVE_BATCH_MAX);
              // A day of leave is a whole day: the server resolves every one, also where a clock change moves midnight.
              const {instants}=await request<TimeResolveBatchResult>('/api/time/resolve',{method:'POST',question:true,
                body:JSON.stringify({locals:batch,whole_day:true})});
              if(!currentRead(mine))return;
              batch.forEach((day,index)=>{const at=instants[index];if(at)byLocal.set(day,at);});
            }
            candidates.forEach(({value})=>{value.start=byLocal.get(local(value.start));value.end=byLocal.get(local(value.end));});
            const checked:LeaveFinding[]=[];
            const cfg=await bulkSettings();
            const leaveChunk=Math.max(1,Math.min(500,cfg.settings.bulk_max_items,cfg.settings.bulk_chunk_size||500));
            for(let i=0;i<candidates.length;i+=leaveChunk){const batch=candidates.slice(i,i+leaveChunk);
              const found=await request<LeaveFinding[]>('/api/bulk/leave-file/check',{method:'POST',question:true,
                body:JSON.stringify(batch.map(({value:{person_id,leave_type_id,start,end}})=>({person_id,leave_type_id,start,end})))});
              checked.push(...found);summary.replaceChildren(`Checking ${Math.min(i+batch.length,candidates.length).toLocaleString()} / ${candidates.length.toLocaleString()}…`);if(!currentRead(mine))return;}
            if(!currentRead(mine))return;
            checked.forEach((finding,i)=>{const {line,value}=candidates[i];line.values=value;line.leave=finding;if(finding.problem)line.bad.push(finding.problem);});
          }catch(e){if(sessionChanged(e)||!currentRead(mine))return;reading=false;forget();summary.replaceChildren(el('span',{class:'field-error'},(e as Error).message));return;}
        }
        reading=false;
      }
      drawResult();}
    function drawGridMapping(){
      if(!table)return;
      const person=select('Person column',table.header.flatMap((label,col)=>table!.date_columns.includes(col)?[]:
        [{value:String(col),label:label||`Column ${col+1}`}]),personColumn,false,'Choose the person column');
      person.input.addEventListener('change',()=>{personColumn=person.input.value;void loadGrid();});
      const choices=[...leaveTypes.map(type=>({value:type.id,label:type.name})),{value:NOT_LEAVE,label:'Not leave'}];
      const codes=gridTable?.codes||[];
      const codeFields=codes.slice(0,visibleCodes).map(({code,days})=>{
        const entry=select(`Leave type for code ${code}`,choices,mappedCodes.get(code)||'',false,'Choose a leave type');
        entry.wrap.querySelector('label')?.classList.add('sr-only');
        entry.input.addEventListener('change',()=>{mappedCodes.set(code,entry.input.value);void analyse();});
        return el('div',{},el('p',{},`${code} · ${plural(days,'day')}`),entry.wrap);
      });
      const more=codes.length>visibleCodes?button('Show more codes',()=>{visibleCodes+=BULK_LIMITS.sample_rows;drawGridMapping();},'',{class:'link-button'}):null;
      const privateNote=fieldsNow().find(f=>f.key==='private_reason');
      mapping.replaceChildren(person.wrap,...(gridTable?.findings||[]).map(message=>el('p',{class:'field-error'},message)),
        ...codeFields,...(more?[more]:[]),...(gridTable&&privateNote?[everyField(privateNote)]:[]));
    }
    function everyField(f:SheetField){
      const label=`${f.label} for every row`;
      const x=f.key!==named()&&f.choices?.length?select(label,f.choices,every.get(f.key)||''):field(label,'text',every.get(f.key)||'');
      if(x.input.value&&!every.has(f.key))every.set(f.key,x.input.value);
      if(x.input instanceof HTMLSelectElement)x.input.addEventListener('change',()=>{every.set(f.key,x.input.value);void analyse();});
      else x.input.addEventListener('input',()=>{every.set(f.key,x.input.value);reads.start();hold();window.clearTimeout(timer);timer=window.setTimeout(analyse,150);});
      return x.wrap;
    }
    function drawMapping(){
      if(!header.length)return mapping.replaceChildren();
      const fieldChoices:Choice[]=[{value:'',label:'Not used'},...fieldsNow().map(f=>({value:f.key,label:f.label,group:f.related?'Related (read-only)':'Fields',hint:f.editable?'':'read-only'}))];
      // Add rows: one value for every line for each required field no column gives.
      const unmapped=adding?fieldsNow().filter(f=>(f.required||leaveUpload()&&f.key===named())&&(leaveUpload()||f.key!==named())&&!goes.includes(f.key)):[];
      const forEvery=unmapped.map(everyField);
      mapping.replaceChildren(el('div',{class:'dt-pop-label'},'Columns'),el('div',{class:'table-scroll'},el('table',{class:'plain-table'},
        el('thead',{},el('tr',{},el('th',{scope:'col'},source?'File column':'Pasted column'),el('th',{scope:'col'},'Goes to'),...(adding?[]:[el('th',{scope:'col'},'Used for')]))),
        el('tbody',{},...header.map((h,c)=>{
          const to=select(`${h} goes to`,fieldChoices,goes[c],false,'Not used');to.wrap.querySelector('label')!.classList.add('sr-only');
          const f=by.get(goes[c]);
          const use=select(`${h} used for`,[{value:'match',label:'Match rows'},{value:'value',label:'New value',disabled:!f?.editable}],uses[c]||'match');use.wrap.querySelector('label')!.classList.add('sr-only');
          use.wrap.hidden=!f;
          to.input.addEventListener('change',()=>{edited=true;goes[c]=to.input.value;picked.clear();reviewPage=0;uses[c]=guessUse(goes[c]);drawMapping();void analyse();});
          use.input.addEventListener('change',()=>{edited=true;uses[c]=use.input.value as Use;picked.clear();reviewPage=0;void analyse();});
          return el('tr',{},el('td',{class:'mono'},h),el('td',{},to.wrap),...(adding?[]:[el('td',{},use.wrap)]));})))),...forEvery);}
    function drawResult(){
      clearing.wrap.hidden=true;
      if(adding)return drawAdded();
      const {edits,cleared,blanks,clashes}=changes(),n=reading?0:edits.length,b=submit();if(b){b.textContent=`Stage ${plural(n,'change')}`;b.disabled=!n;}
      showMemory();
      if(!data.length){summary.replaceChildren(header.length?'Add the rows under the header row.':'Paste the cells here, with the header row first.');return problems.replaceChildren();}
      if(!goes.some((_,c)=>uses[c]==='match')){summary.replaceChildren('Choose at least one column that matches rows (e.g. staff number).');return problems.replaceChildren();}
      if(!rows){summary.replaceChildren('Reading the records…');return problems.replaceChildren();}
      clearing.wrap.hidden=!blanks&&!clearing.input.checked;
      const matched=lines.filter((l,i)=>!l.bad.length&&!clashes.has(i)&&(l.found.length===1||!!choice(l,i))),missing=lines.filter(l=>!l.bad.length&&!l.found.length),many=lines.filter(l=>!l.bad.length&&l.found.length>1),bad=lines.filter(l=>l.bad.length);
      const copy=button('Copy not found',async()=>{try{await navigator.clipboard.writeText(missing.map(l=>l.cells.join('\t')).join('\n'));notify(`${plural(missing.length,'line')} copied.`);}catch{notify('Copying is blocked here; select the lines below and copy them.','error');}},'',{class:'link-button'});
      const show=button(showMatched?'Hide matched':'Show matched',()=>{showMatched=!showMatched;reviewPage=0;drawResult();},'',{class:'link-button','aria-pressed':String(showMatched)});
      summary.replaceChildren(el('b',{},String(matched.length)),` ${matched.length===1?'row':'rows'} matched · `,el('b',{},String(missing.length)),' not found · ',el('b',{},String(many.length)),` ${many.length===1?'matches':'match'} more than one record · dates read as day/month/year`,
        ...(bad.length?[' · ',el('b',{},String(bad.length)),' not read']:[]),
        ...(cleared?[' · ',el('b',{},String(cleared)),` ${cleared===1?'value':'values'} will be cleared`]:[]),
        ...(clashes.size?[' · ',el('b',{},String(clashes.size)),' lines give one record different values']:[]),
        ...(matched.length?[' · ',show]:[]),...(missing.length?[' · ',copy]:[]));
      const listed=lines.map((l,i)=>({l,i})).filter(({l,i})=>l.found.length!==1&&!choice(l,i)||l.bad.length||clashes.has(i)||showMatched);
      const pages=Math.max(1,Math.ceil(listed.length/100));
      reviewPage=Math.max(0,Math.min(reviewPage,pages-1));
      const reviewRows=listed.slice(reviewPage*100,(reviewPage+1)*100);
      const reviewPager=listed.length>100?el('div',{class:'dt-pager'},button('Previous',()=>{reviewPage=Math.max(0,reviewPage-1);drawResult();},'secondary small',{disabled:reviewPage===0,why:'First review page'}),el('span',{class:'muted',role:'status'},`Page ${reviewPage+1} of ${pages}`),button('Next',()=>{reviewPage=Math.min(pages-1,reviewPage+1);drawResult();},'secondary small',{disabled:reviewPage>=pages-1,why:'Last review page'})):null;
      problems.replaceChildren(...(listed.length?[el('table',{class:'plain-table sheet-paste-lines','aria-label':source?'File rows to check':'Pasted lines to check'},el('thead',{},el('tr',{},el('th',{scope:'col'},source?'File row':'Pasted row'),el('th',{scope:'col'},'Status'),el('th',{scope:'col'},'Details'))),el('tbody',{},...reviewRows.map(({l,i})=>{
        const row=l.found.length===1?l.found[0]:choice(l,i);
        let state:HTMLElement,why:Node|string;
        if(l.bad.length){state=el('span',{class:'matrix-cell own'},'Not read');why=l.bad.join(' · ');}
        else if(!l.found.length){state=el('span',{class:'matrix-cell own'},'Not found');why=`No ${o.noun[0]} with these values`;}
        else if(l.found.length>1&&!row){state=el('span',{class:'matrix-cell overlap'},`${l.found.length} records`);
          const which=select(`Which record for ${l.text}`,l.found.map(r=>({value:r.id,label:o.title(r)+' · '+goes.map(k=>o.text(r,k)).filter(Boolean).join(' · ')})),'',false,'Skip this line');which.wrap.querySelector('label')!.classList.add('sr-only');
          which.input.addEventListener('change',()=>{const r=l.found.find(x=>x.id===which.input.value);if(r){picked.set(i,{cells:JSON.stringify(l.cells),id:r.id});reviewPage=0;drawResult();}});why=which.wrap;}
        else if(clashes.has(i)){state=el('span',{class:'matrix-cell own'},'Same record');why=`${o.title(row!)} · ${clashes.get(i)}`;}
        else{state=el('span',{class:'matrix-cell has'},'Matched');why=o.title(row!);}
        return el('tr',{},el('td',{class:'mono'},source?`${l.number} · ${l.text}`:l.text||l.cells.join(' · ')),el('td',{},state),el('td',{class:'muted'},why));}))),...(reviewPager?[reviewPager]:[])]:[]));}
    /** Add rows: how many lines are new records, which are not read, and which name no person or several (choose one). */
    function showReviewCount(){
      const n=reading?0:records().length,b=submit();if(b){b.textContent=`Review ${plural(n,'new row')}`;b.disabled=!n;}
      return n;
    }
    function drawAdded(){
      const n=showReviewCount();
      showMemory();
      if(!data.length){summary.replaceChildren(source?(header.length?'This worksheet has no rows.':''):
        header.length?'Add the rows under the header row.':'Paste the cells here, with the header row first.');return problems.replaceChildren();}
      const who=named()?by.get(named()!):undefined;
      if(who&&!goes.includes(who.key)&&(!leaveUpload()||!every.get(who.key)?.trim())){summary.replaceChildren(`Choose the column that names the ${who.label.toLowerCase()}.`);return problems.replaceChildren();}
      const missingField=source&&fieldsNow().find(f=>f.required&&!goes.includes(f.key)&&!every.get(f.key)?.trim());
      if(missingField){summary.replaceChildren(`Choose the column for ${missingField.label.toLowerCase()}, or give one value for every row.`);return problems.replaceChildren();}
      const bad=lines.filter(l=>l.bad.length);
      const missing=who?lines.filter(l=>!l.skip&&!l.bad.length&&!l.found.length):[],many=who?lines.filter((l,i)=>!l.bad.length&&l.found.length>1&&!choice(l,i)):[];
      const indexed=lines.map((l,i)=>({l,i}));
      const needsCheck=({l,i}:typeof indexed[number])=>l.skip||l.bad.length||who&&l.found.length!==1&&!choice(l,i)
        ||l.leave?.duplicate||l.leave?.retraction||l.leave?.overlaps?.length;
      const matched=source?indexed.filter(row=>!needsCheck(row)):[];
      const listed=source?[...indexed.filter(needsCheck),...(showMatched?matched:[])]:indexed;
      const shown=source?listed.slice(0,visibleRows):listed;
      const show=button(showMatched?'Hide matched':'Show matched',()=>{showMatched=!showMatched;reviewPage=0;drawAdded();},'',{class:'link-button','aria-expanded':String(showMatched)});
      const duplicates=source?lines.filter(l=>l.leave?.duplicate).length:0;
      const unmatchedDays=grid?(gridTable?.codes||[]).reduce((total,code)=>total+(mappedCodes.get(code.code)?0:code.days),0):0;
      summary.replaceChildren(el('b',{},String(n)),' new · ',el('b',{},String(bad.length)),' not read',
        ...(who?[' · ',el('b',{},String(missing.length)),' not found · ',el('b',{},String(many.length)),` ${many.length===1?'names':'name'} more than one ${who.label.toLowerCase()}`]:[]),
        ...(unmatchedDays?[` · ${plural(unmatchedDays,'day')} not read · code not matched`]:[]),
        ...(duplicates?[' · ',el('b',{},String(duplicates)),' already there']:[]),' · dates read as day/month/year',
        ...(matched.length?[' · ',show]:[]));
      const more=source&&shown.length<listed.length?button('Show more rows',()=>{visibleRows+=BULK_LIMITS.sample_rows;drawAdded();},'',{class:'link-button'}):null;
      problems.replaceChildren(...(shown.length?[el('table',{class:'plain-table sheet-paste-lines','aria-label':source?'File rows to check':'Pasted lines to check'},
        ...(source?[el('thead',{},el('tr',{},...['File row',who?.label||'Values','Status','Details'].map(label=>el('th',{scope:'col'},label))))]:[]),
        el('tbody',{},...shown.map(({l,i})=>{
        const row=l.found.length===1?l.found[0]:choice(l,i);let state:HTMLElement,why:Node|string;
        const overlaps=l.leave?.overlaps?.length?el('ul',{},...l.leave.overlaps.map(leave=>el('li',{},`${leave.type} · ${leave.starts_on} to ${leave.ends_on}`))):null;
        if(l.skip){state=el('span',{class:'role-chip import-same'},'Not leave');why='';}
        else if(l.bad.length){state=el('span',{class:'matrix-cell own'},'Not read');why=l.bad.join(' · ');}
        else if(who&&!l.found.length){state=el('span',{class:'matrix-cell own'},'Not found');why=`No ${who.label.toLowerCase()} with this name or number`;}
        else if(who&&!row){state=el('span',{class:'matrix-cell overlap'},`${l.found.length} matches`);
          const which=select(`Which ${who.label.toLowerCase()} for ${l.text}`,l.found.map(r=>({value:r.id,label:String(r.title)})),'',false,'Skip this line');which.wrap.querySelector('label')!.classList.add('sr-only');
          which.input.addEventListener('change',()=>{const r=l.found.find(x=>x.id===which.input.value);
            if(r)picked.set(i,{cells:JSON.stringify(l.cells),id:r.id});else picked.delete(i);
            if(leaveUpload())void analyse();else drawResult();});why=which.wrap;}
        else if(l.leave?.duplicate){state=el('span',{class:'role-chip import-same'},'Already there');why='Same leave type and days.';}
        else if(l.leave?.retraction){const {token,date}=l.leave.retraction;
          state=el('span',{class:'role-chip import-same'},'Retracted before');
          const again=check('Add again',included.get(i)===token);
          again.input.setAttribute('aria-label',`Add again, file row ${l.number}: ${l.text}`);
          again.input.addEventListener('change',()=>{if(again.input.checked)included.set(i,token);else included.delete(i);
            summary.firstElementChild?.replaceChildren(String(showReviewCount()));});
          why=el('div',{},el('p',{},date?`Retracted on ${formatDate(date,'UTC')}.`:'The retraction date is unavailable.'),again.wrap,overlaps);}
        else if(overlaps){state=el('span',{class:'matrix-cell overlap'},'Overlapping leave');why=overlaps;}
        else{state=el('span',{class:'matrix-cell has'},'New');why=row?String(row.title):'';}
        return el('tr',{},...(source?[el('td',{class:'mono'},String(l.number??''))]:[]),el('td',{class:'mono'},l.text),
          el('td',{},state),el('td',{class:'muted'},why));})))]:[]),...(more?[more]:[]));}
    let timer=0;
    // A new paste invalidates any reading still in flight at once (its reply is for the old text and is dropped).
    pasted.input.addEventListener('input',()=>{if(source)clearFile();
      reads.start();hold();forget();window.clearTimeout(timer);timer=window.setTimeout(analyse,150);});
    // The records of the current filter are read once, for matching (the paste may name any of them, not only those shown).
    o.candidates().then(r=>{rows=r;void analyse();},e=>{summary.replaceChildren(el('span',{class:'field-error'},(e as Error).message));});
    queueMicrotask(drawResult);
    return async()=>{requireSession(session);if(reading)throw new Error('Still reading the pasted lines; try again in a moment.');
      if(adding){const r=records();if(!r.length)throw new Error('Nothing to add: no line is ready.');
        const retractions=leaveUpload()?Object.fromEntries(r.flatMap(({token},index)=>token?[[index,token]]:[])):undefined;
        await o.add!.create(r.map(({value})=>value),retractions);return;}
      const {edits:e,clashes}=changes();if(!e.length)throw new Error('Nothing to stage: no matched row has a new value.');o.stage(e,clashes.size);announce(`${plural(e.length,'change')} staged · not saved yet.`);};
  },!o.fields.length&&o.add?'Review 0 new rows':'Stage 0 changes');
}
