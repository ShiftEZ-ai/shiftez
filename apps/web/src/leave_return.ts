import {ApiError,request,sessionChanged} from './api.js';
import type {BulkRun,BulkItem} from './bulk_change.js';
import {parseDay} from './date_picker.js';
import {area,button,dayRange,el,field,formDialog,helpButton,notify,plural,select} from './dom.js';
import {SCORE_CHECK_LIMITS,type LeaveReturnLine} from './generated.js';
import {readFile,type FileTable} from './sheet_paste.js';
import {tableRows,toTable} from './table_text.js';
import {asUtf8} from './text_file.js';

const original=['Staff number','Leave type','From','Until','Action'];
const amendments=['New from','New until','New type'];
const columns=[...original,...amendments];
type Matched={person:string;row:number;item:BulkItem & {target_id:string}};

function pastedTable(text:string){
  const rows=tableRows(text),first=rows.findIndex(cells=>cells.some(c=>c.trim()));
  return {header:rows[first]||[],rows:rows.slice(first+1).map((cells,i)=>({number:first+i+2,cells,problems:{}}))};
}

export function leaveLines(source:Pick<FileTable,'header'|'rows'>|string){
  const {header,rows}=typeof source==='string'?pastedTable(source):source;
  const names=header.map(h=>h.trim().toLowerCase());
  const index=(label:string)=>names.indexOf(label.toLowerCase());
  if(original.some(label=>index(label)<0)||new Set(names).size!==names.length||
    names.some(name=>!columns.some(label=>label.toLowerCase()===name)))
    throw new Error('Use the leave column headings once each. Keep private reasons out of this sheet.');
  const lines=rows.flatMap<LeaveReturnLine>(({number:row,cells,problems})=>{
    const problem=Object.values(problems)[0];
    if(problem)throw new Error(`Row ${row}: ${problem}`);
    if(Object.keys(cells).some(c=>Number(c)>=header.length&&cells[Number(c)].trim()))
      throw new Error(`Row ${row}: remove cells with no heading.`);
    const get=(label:string)=>(cells[index(label)]||'').trim();
    const action=get('Action').toLowerCase();
    if(!action&&!amendments.some(get))return [];
    if(action!=='amend'&&action!=='withdraw')throw new Error(`Row ${row}: enter Amend or Withdraw in Action.`);
    if(!get('Staff number')||!get('Leave type'))throw new Error(`Row ${row}: enter the staff number and original leave type.`);
    const day=(label:string)=>{
      const raw=get(label),value=parseDay(raw);
      const numeric=/^(\d{1,2})[/.\-](\d{1,2})[/.\-]\d{4}$/.exec(raw);
      if(!value||numeric&&+numeric[1]<=12&&+numeric[2]<=12&&+numeric[1]!==+numeric[2])
        throw new Error(`Row ${row}: use YYYY-MM-DD for ${label}.`);
      return value;
    };
    return [{row,action,staff_number:get('Staff number'),leave_type:get('Leave type'),first:day('From'),last:day('Until'),
      new_first:get('New from')?day('New from'):undefined,new_last:get('New until')?day('New until'):undefined,
      new_type:get('New type')||undefined}];
  });
  if(!lines.length)throw new Error('Enter Amend or Withdraw in Action for the rows to change.');
  return lines;
}

type Review=Pick<BulkRun,'body'|'labelOf'|'reviewNote'|'destructive'>;

export function leaveChanges(staged:ReadonlyMap<string,unknown>,review:(run:Review)=>Promise<unknown>){
  formDialog('Leave changes from Excel','Use Amend or Withdraw for recorded leave. Blank actions and missing rows leave records unchanged.',form=>{
    const pasted=area('Paste rows with headings','',4),file=field('Choose a file','file','',{accept:'.xlsx,.csv,.tsv'});
    const status=el('div',{class:'span-2',role:'status'});
    const template=toTable([columns]);
    const headings=el('div',{},columns.join(' · '));
    const copy=button('Copy headings',async()=>{
      try{await navigator.clipboard.writeText(template);notify('Headings copied.');}
      catch{
        const text=area('Headings',template,2);text.input.readOnly=true;
        headings.replaceChildren(text.wrap);text.input.select();notify('Press Ctrl C to copy the headings.','info');
      }
    },'link-button');
    const help=helpButton('About leave columns',
      'Use the original staff number as Text, leave type or code and dates (YYYY-MM-DD). Until includes the last day. Fill only the new values that change.');
    form.append(el('div',{class:'span-2'},headings,copy,help,el('p',{class:'muted'},'Keep private reasons out of the sheet.')),
      pasted.wrap,file.wrap,status);
    let generation=0,table:FileTable|undefined;
    pasted.input.addEventListener('input',()=>{generation++;file.input.value='';table=undefined;status.replaceChildren();});
    async function load(sheet?:string){
      const mine=++generation,source=file.input.files?.[0];
      table=undefined;status.replaceChildren();
      if(!source)return;
      pasted.input.value='';status.textContent='Reading the spreadsheet…';
      try{
        const limit=SCORE_CHECK_LIMITS.file_bytes;
        if(source.size>limit)throw new Error(`Choose a file of at most ${limit/1024/1024} MiB.`);
        const read=await asUtf8(source);
        if(mine!==generation||!form.isConnected)return;
        const result=await readFile(read.file,sheet,undefined,true);
        if(mine!==generation||!form.isConnected)return;
        table=result;
        const worksheet=result.sheets.length>1?select('Worksheet',result.sheets.map(name=>({value:name,label:name})),result.sheet):null;
        worksheet?.input.addEventListener('change',()=>void load(worksheet.input.value));
        status.replaceChildren(read.shown,worksheet?.wrap||'',plural(result.rows.length,'row'));
      }catch(e){
        if(mine===generation&&!sessionChanged(e))status.replaceChildren(el('p',{class:'field-error',role:'alert'},(e as Error).message));
      }
    }
    file.input.addEventListener('change',()=>void load());
    return async()=>{
      if(file.input.files?.length&&!table)throw new Error('Wait for the file to load or choose another file.');
      const mine=generation,lines=leaveLines(table||pasted.input.value);
      const matched=await request<Matched[]>('/api/bulk/leave-file/changes',{method:'POST',question:true,body:JSON.stringify(lines)});
      if(mine!==generation||!form.isConnected)throw new Error('The spreadsheet changed. Review it again.');
      const byRow=new Map(lines.map(line=>[line.row,line]));
      const labels=new Map<string,string>();
      for(const {person,row,item} of matched){
        if(staged.has(item.target_id))throw new Error(`Row ${row}: review or discard the edits in the Bulk editor first.`);
        const line=byRow.get(row)!;
        const action=line.action==='withdraw'?'Withdraw':'Amend';
        labels.set(item.target_id,`${action} · ${person} (${line.staff_number}) · ${line.leave_type} · ${dayRange(line.first,line.last)}`);
      }
      const withdrawals=lines.filter(line=>line.action==='withdraw').length;
      const body={items:matched.map(r=>r.item),leave_return:true,reason:'Leave spreadsheet changes'};
      try{
        await review({body,labelOf:id=>labels.get(id)||'',
          reviewNote:[plural(lines.length-withdrawals,'amendment'),plural(withdrawals,'withdrawal')].join(' · '),
          destructive:withdrawals>0});
      }catch(e){
        if(e instanceof ApiError&&e.code==='LEAVE_CONFLICT'){
          const index=(e.details as {failed_index?:number})?.failed_index;
          if(index!==undefined&&matched[index])throw new Error(`Row ${matched[index].row}: ${e.message}`);
        }
        throw e;
      }
    };
  },'Review changes');
}
