/** One selection for the entire preview. Only the current page needs controls. */
import {bidi,button,check,el,isolate,plural,select} from './dom.js';
import {ABSENCE_CATEGORIES,PUBLICATION_CHANGE_LIMIT,type ContinuityChoice,type ContinuityRow} from './generated.js';
import {replacementWords} from './replacement_words.js';
import {renderPager} from './table_view.js';

export const EXCEL_PAGE_SIZE=20;
type Decision=NonNullable<ContinuityChoice['decision']>;
type Render=(row:ContinuityRow,zone:string)=>HTMLLIElement;
type Controls={box:HTMLInputElement;decision?:HTMLInputElement|HTMLSelectElement};

function available(r:ContinuityRow|undefined){
  if(r?.status!=='ready')return false;
  if(r.timing==='ended')return r.action==='replace'&&r.correction_kind==='worked_duty'&&
    r.required_decision==='worked_duty'&&!!r.after?.trim();
  return r.timing==='future'&&r.correction_kind==null&&r.required_decision!=='worked_duty';
}

export function chooseCover(rows:ContinuityRow[],zone:string,change:Render,stage:(choices:ContinuityChoice[])=>Promise<void>){
  const words=replacementWords(),categories=ABSENCE_CATEGORIES.map(value=>({value,label:words.categories[value]}));
  const byRow=new Map(rows.map(r=>[r.row,r]));
  const selected=new Set<number>(),decisions=new Map<number,Decision>();
  const group=(r:ContinuityRow)=>new Set([r.row,...r.related_rows]);
  const eligible=rows.filter(r=>{
    const linked=group(r);
    return linked.size<=PUBLICATION_CHANGE_LIMIT&&[...linked].every(n=>available(byRow.get(n)));
  });
  const ready=new Set(eligible.map(r=>r.row));
  const list=el('ul',{class:'excel-rows'}),pager=el('div');
  const count=el('strong',{role:'status',dir:'auto'}),warning=el('div',{role:'alert',dir:'auto'});
  const fields=new Map<number,Controls>();
  let start=0;
  const page=()=>rows.slice(start,start+EXCEL_PAGE_SIZE);
  const missing=()=>[...selected].filter(n=>byRow.get(n)?.required_decision&&!decisions.has(n));
  const next=button('Next decision',()=>{
    const n=missing()[0];if(n===undefined)return;
    show(Math.floor(rows.findIndex(r=>r.row===n)/EXCEL_PAGE_SIZE)*EXCEL_PAGE_SIZE);
    fields.get(n)?.decision?.focus();
  },'secondary small');
  const submit=button('Stage selected',async()=>{
    if(!selected.size||missing().length||selected.size>PUBLICATION_CHANGE_LIMIT)return;
    // Stable workbook order, independent of the order choices were made in.
    await stage(rows.filter(r=>selected.has(r.row)).map(({row})=>({row,decision:decisions.get(row)??null})));
  },'primary');
  const selectAll=eligible.length<=PUBLICATION_CHANGE_LIMIT;
  const bulk=button(selectAll?`Select all ${eligible.length}`:'Select page and linked rows',()=>{
    const targets=selectAll?eligible:page().filter(r=>ready.has(r.row));
    toggle(new Set(targets.flatMap(r=>[r.row,...r.related_rows])),true);
  },'secondary small');
  const clear=button('Clear selection',()=>toggle(selected,false),'ghost small');
  function refresh(){
    for(const [n,{box,decision}] of fields){
      box.checked=selected.has(n);
      if(decision){
        decision.disabled=!box.checked;
        if(decision instanceof HTMLInputElement)decision.checked=decisions.get(n)==='worked_duty';
        else if(!box.checked)decision.value='';
      }
    }
    const left=missing().length,away=selected.size-page().filter(r=>selected.has(r.row)).length;
    count.textContent=[`${selected.size} of ${rows.length} selected`,away?`${away} off page`:'',
      left?`${plural(left,'decision')} needed`:''].filter(Boolean).join(' · ');
    warning.hidden=!warning.textContent;next.hidden=!left;clear.disabled=!selected.size;submit.disabled=!selected.size||!!left;
    bulk.disabled=selectAll?selected.size===eligible.length:!page().some(r=>ready.has(r.row)&&!selected.has(r.row));
  }
  function toggle(numbers:Set<number>,on:boolean){
    warning.replaceChildren();
    if(on&&new Set([...selected,...numbers]).size>PUBLICATION_CHANGE_LIMIT){
      warning.textContent=`Select up to ${PUBLICATION_CHANGE_LIMIT} rows. Clear some rows first. Linked rows stay together.`;
    }else for(const n of numbers){
      if(on)selected.add(n);
      else{selected.delete(n);decisions.delete(n);}
    }
    refresh();
  }
  function item(r:ContinuityRow){
    const li=change(r,zone);
    if(!ready.has(r.row)){
      li.append(el('strong',{},group(r).size>PUBLICATION_CHANGE_LIMIT?
        `This linked group exceeds the limit of ${PUBLICATION_CHANGE_LIMIT} rows.`:'Check this duty and all linked rows before staging.'));
      return li;
    }
    const linked=group(r),label=linked.size===1?`Select row ${r.row}`:`Select row ${r.row} and ${plural(linked.size-1,'linked row')}`;
    const box=check(label);
    box.input.addEventListener('change',()=>toggle(linked,box.input.checked));
    li.append(box.wrap);
    const controls:Controls={box:box.input};
    if(r.required_decision==='worked_duty'){
      const field=check(words.confirmWorked(r.row,isolate(r.after!)));
      field.input.autocomplete='off';
      field.input.addEventListener('change',()=>{
        if(selected.has(r.row)&&field.input.checked)decisions.set(r.row,'worked_duty');
        else decisions.delete(r.row);
        refresh();
      });
      controls.decision=field.input;
      li.append(field.wrap);
    }else if(r.required_decision){
      const options=r.required_decision==='absence_or_not_absent'?[{value:'not_absent' as const,label:words.none},...categories]:categories;
      const field=select(`Absence · Row ${r.row}`,options,decisions.get(r.row),true,'',false);
      field.input.addEventListener('change',()=>{
        const answer=options.find(o=>o.value===field.input.value);
        if(answer)decisions.set(r.row,answer.value);else decisions.delete(r.row);
        refresh();
      });
      controls.decision=field.input;
      li.append(field.wrap);
    }
    fields.set(r.row,controls);
    return li;
  }
  function show(offset:number,focus=false){
    start=offset;fields.clear();
    const visible=page();
    list.replaceChildren(...visible.map(item));
    renderPager(pager,{status:`${start+1}–${start+visible.length} of ${rows.length}`,statusRole:true,
      hasPrevious:start>0,hasNext:start+EXCEL_PAGE_SIZE<rows.length,onPrevious:()=>show(start-EXCEL_PAGE_SIZE,true),onNext:()=>show(start+EXCEL_PAGE_SIZE,true)});
    refresh();
    const range=pager.querySelector<HTMLElement>('[role=status]');
    if(range)range.dir='auto';
    if(focus){const first=list.firstElementChild as HTMLElement;first.tabIndex=-1;first.focus();}
  }
  show(0);
  return el('section',{class:'excel-review','aria-label':'Changed rows','data-lookup':''},
    el('div',{class:'pc-state-line'},el('strong',{},'Changed'),eligible.length?bulk:null,eligible.length?clear:null),
    rows.length>PUBLICATION_CHANGE_LIMIT?el('span',{class:'muted'},bidi(`Up to ${PUBLICATION_CHANGE_LIMIT} rows per change list.`)):null,
    list,rows.length>EXCEL_PAGE_SIZE?pager:null,eligible.length?el('footer',{class:'form-footer pc-state-line'},warning,count,next,submit):null);
}
