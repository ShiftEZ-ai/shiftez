/** Both rule editors use inclusive dates on screen and exclusive ends on the wire. */
import {button,el,field} from './dom.js';
import {dateRange,dateValue,lastDayIncluded} from './date_picker.js';
import {QUOTA_FTE,type QuotaFtePeriod} from './generated.js';

export function contractPeriods(periods:readonly QuotaFtePeriod[]=[]){
  const list=el('div',{}),rows=new Map<HTMLElement,()=>QuotaFtePeriod>();
  const add=button('Add FTE period',()=>append().focus(),'secondary small');
  const sync=()=>{add.disabled=rows.size>=QUOTA_FTE.limit;};
  function append(period?:QuotaFtePeriod){
    const first=field('First day','date',period?.starts_on??'',{required:true});
    const last=field('Last day','date',period?.ends_on??'',{required:true});
    lastDayIncluded(last.input);
    const fraction=field('FTE','number',period?.fte_ratio??'',{required:true,min:QUOTA_FTE.min,max:QUOTA_FTE.max,step:'any'});
    const remove=button('Remove period',()=>{
      rows.delete(row);row.remove();sync();add.focus();
    },'ghost small');
    const row=el('div',{class:'form-grid'},dateRange('Contract dates',first,last),fraction.wrap,remove);
    rows.set(row,()=>({starts_on:dateValue(first.input),ends_on:dateValue(last.input),fte_ratio:Number(fraction.input.value)}));
    list.append(row);sync();
    return first.input;
  }
  for(const period of periods)append(period);
  const wrap=el('div',{class:'field rc-tree-field span-2',role:'group','aria-label':QUOTA_FTE.label},
    el('span',{class:'rc-tree-label'},QUOTA_FTE.label),list,add,el('small',{class:'hint'},QUOTA_FTE.help));
  return {wrap,read:()=>Array.from(rows.values(),read=>read())};
}
