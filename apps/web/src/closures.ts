/** Configuration › Places & services › Closures: the periods a location is shut (closure.create, update and remove).
 *  Whole days unless times are given; the end is stored as the moment it opens again. */
import {el,badge,check,empty,field,formButton,formDialog,formatDate,formatDay,formatTime,helpHeading,inlineCheck,labelOf,notify,sectionHead,select,toLocal,withIcon} from './dom.js';
import {command,instant} from './api.js';
import type {Context} from './forms.js';
import {createLabel,emptyLineOf,helpOf,kindLabel} from './config_kinds.js';
import {dateRange,dateValue} from './date_picker.js';
import {addDays} from './planner_logic.js';
import {dataTable} from './table_view.js';
import type {ClosureInput} from './generated.js';
import type {Row} from './types.js';

const day=(iso:string,zone:string)=>toLocal(iso,zone).slice(0,10),clock=(iso:string,zone:string)=>toLocal(iso,zone).slice(11,16);
/** The first moment of its local day, which is not 00:00 where the clocks change at midnight. */
const dayStarts=(iso:string,zone:string)=>day(new Date(Date.parse(iso)-1).toISOString(),zone)<day(iso,zone);
const wholeDays=(c:Row,zone:string)=>dayStarts(c.start,zone)&&dayStarts(c.end,zone);
/** The last day it is shut: the day before it opens again, for whole days. */
const lastDay=(c:Row,zone:string)=>wholeDays(c,zone)?addDays(day(c.end,zone),-1):day(c.end,zone);
function when(c:Row,zone:string){
  const a=day(c.start,zone),b=lastDay(c,zone);
  if(wholeDays(c,zone))return a===b?formatDate(a):`${formatDate(a)} – ${formatDate(b)}`;
  return `${formatDay(c.start,zone)} ${formatTime(c.start,zone)} – ${a===b?'':formatDay(c.end,zone)+' '}${formatTime(c.end,zone)}`;
}

export function closuresPage(target:HTMLElement,ctx:Context,zone:string,today:string){
  const rows=[...(ctx.catalogues.closures||[])],create=()=>withIcon(formButton(createLabel('closures'),()=>closureForm(ctx,zone,today),'primary'),'plus');
  target.append(sectionHead(helpHeading(el('h2',{},kindLabel('closures')),helpOf('closures',!rows.length)),'',rows.length?create():null));
  if(!rows.length){target.append(empty('No closures yet',emptyLineOf('closures'),create(),'calendar'));return;}
  const place=(c:Row)=>labelOf((ctx.catalogues.locations||[]).find(l=>l.id===c.location_id))||'Unknown location';
  const status=(c:Row)=>Date.parse(c.end)<=Date.now()?'Ended':Date.parse(c.start)<=Date.now()?'Closed now':'Upcoming';
  target.append(dataTable<Row>({id:'closures',noun:['closure','closures'],rows,rowId:c=>c.id,scroll:'page',searchLabel:'Search closures',searchPlaceholder:'Location or reason',
    columns:[{key:'location',label:'Location',text:place,facet:place,cell:c=>el('strong',{},place(c))},
      {key:'when',label:'Closed',text:c=>when(c,zone),sort:c=>String(c.start),cell:c=>when(c,zone)},
      {key:'reason',label:'Reason',text:c=>String(c.reason),cell:c=>String(c.reason)},
      {key:'status',label:'Status',text:status,facet:status,cell:c=>badge(status(c),status(c)==='Closed now'?'warn':status(c)==='Upcoming'?'info':'neutral')}],
    defaults:{sort:['when','desc']},
    rowButtons:c=>[formButton('Edit',()=>closureForm(ctx,zone,today,c),'secondary small',{'aria-label':`Edit closure of ${place(c)}, ${when(c,zone)}`})],
    rowActions:c=>[{label:'Remove closure',icon:'close',danger:true,run:async()=>{await command('closure.remove',{reason:'Location open again'},c.id,c.revision);notify('Closure removed.');await ctx.refresh();}}]}).root);
}

function closureForm(ctx:Context,zone:string,today:string,row?:Row){
  formDialog(row?'Edit closure':createLabel('closures'),'',form=>{
    const location=select('Location',(ctx.catalogues.locations||[]).filter(l=>l.active!==false||l.id===row?.location_id).map(l=>({value:l.id,label:labelOf(l)})),row?.location_id||'',true,'Choose a location');
    const from=field('First day closed','date',row?day(row.start,zone):today,{required:true}),until=field('Last day closed','date',row?lastDay(row,zone):today,{required:true});
    const whole=check('Whole days',!row||wholeDays(row,zone));
    const closes=field('Closes at','time',row?clock(row.start,zone):'08:00',{required:true}),opens=field('Opens again at','time',row?clock(row.end,zone):'17:00',{required:true});
    const reason=field('Reason','text',row?.reason||'',{required:true,minLength:3,maxLength:500,placeholder:'e.g. Building work'});reason.wrap.classList.add('span-2');
    const sync=()=>{for(const f of [closes,opens])f.wrap.hidden=f.input.disabled=whole.input.checked;};whole.input.addEventListener('change',sync);sync();
    inlineCheck(opens,()=>!whole.input.checked&&dateValue(from.input)===dateValue(until.input)&&opens.input.value<=closes.input.value?'It opens before it closes.':'');
    form.append(location.wrap,dateRange('Closed',from,until),el('div',{class:'switch-group span-2'},whole.wrap),closes.wrap,opens.wrap,reason.wrap);
    return async()=>{
      const a=dateValue(from.input),b=dateValue(until.input),days=whole.input.checked;
      const [start,end]=await Promise.all([instant(days?`${a}T00:00`:`${a}T${closes.input.value}`,days),instant(days?`${addDays(b,1)}T00:00`:`${b}T${opens.input.value}`,days)]);
      const value:ClosureInput={location_id:location.input.value,start,end,reason:reason.input.value.trim()};
      await command(row?'closure.update':'closure.create',{...value},row?.id,row?.revision);
      notify(row?'Closure saved.':'Location closed for these dates.');await ctx.refresh();};
  },row?'Save closure':'Close location');
}
