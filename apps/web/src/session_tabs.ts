/** What the session panel shows beside the session itself: the same session on other days, and what changed on it. */
import {bidi,el,emptyLine,formatDate,formatDay,formatTime,toLocal,alive,readFailed} from './dom.js';
import {get} from './api.js';
import {skeleton} from './loading.js';
import {isClosed} from './planner_logic.js';
import {detailsChip,detailsChips} from './details.js';
import type {Context} from './forms.js';
import type {Row} from './types.js';

/** The same duty at the same place, clinics and start time on the other days, in time order. */
export function sameOnOtherDays<T extends Row>(shifts:readonly T[],s:Row,zone:string):T[]{
  const type=s.assignment_type_id??null,place=s.location_id??null,services:string[]=[...(s.service_ids??[])].sort();
  const time=(x:Row)=>toLocal(x.start,zone).slice(11,16),mine=time(s);
  return shifts.filter(x=>{
    if(x.id===s.id||(x.assignment_type_id??null)!==type||(x.location_id??null)!==place)return false;
    const ids:string[]=x.service_ids??[];
    if(ids.length!==services.length)return false;
    const sorted=ids.length>1?[...ids].sort():ids;
    return services.every((id,i)=>id===sorted[i])&&time(x)===mine;
  }).sort((a,b)=>String(a.start).localeCompare(String(b.start)));
}
type OtherDaysOptions={name:(id:string)=>string;open:(shift:Row)=>void};
export function otherDays(ctx:Context,shifts:readonly Row[],s:Row,o:OtherDaysOptions):HTMLElement{
  const zone=ctx.me.organisation.timezone;
  return otherDaysList(sameOnOtherDays(shifts,s,zone),zone,o);
}
export function otherDaysList(list:readonly Row[],zone:string,o:OtherDaysOptions):HTMLElement{
  if(!list.length)return emptyLine('Not on another day of this rota');
  return el('ul',{class:'st-days'},...list.map(x=>{
    const day=formatDay(x.start,zone),time=`${formatTime(x.start,zone)}–${formatTime(x.end,zone)}`,people=((x.participants||[]) as Row[]).filter(p=>p.person_id);
    const b=el('button',{type:'button',class:'st-day','aria-label':`${day} ${time}${isClosed(x)?', closed':''}`},el('b',{},day),el('span',{},time+(isClosed(x)?' · closed':'')));
    b.addEventListener('click',()=>o.open(x));
    return el('li',{},b,people.length?detailsChips(people.map(p=>detailsChip({kind:'person',id:String(p.person_id)},o.name(p.person_id),{icon:null})),['person','people'],6)
      :el('small',{class:'muted'},'Nobody assigned'));}));
}

/** What changed on one session, newest first (the rota's own edits), with who and why. */
export const sessionChanges=(ctx:Context,workspace:string,shift:string)=>changes(ctx,`/api/workspaces/${workspace}/shifts/${shift}/history`,'No recorded changes to this session yet');
/** The same for every session of a day, each under its session's name (`session` draws it: a removed one opens nothing). */
export const dayChanges=(ctx:Context,workspace:string,day:string,session:(s:Row)=>Node)=>
  changes(ctx,`/api/workspaces/${workspace}/days/${day}/history`,'No recorded changes on this day yet',session);
function changes(ctx:Context,url:string,none:string,session?:(s:Row)=>Node):HTMLElement{
  const box=el('div',{}),zone=ctx.me.organisation.timezone;
  const read=()=>{box.replaceChildren(skeleton('lines','Loading changes…'));
    get<Row>(url).then(r=>{if(!alive(box))return;
      const entries=r.entries as Row[];
      box.replaceChildren(entries.length?el('ol',{class:'history-list'},...entries.map(e=>el('li',{class:e.undone?'undone':''},session&&e.session?el('div',{class:'det-chips'},session(e.session)):'',el('strong',{},bidi(e.changes.join(' · '))),
        el('small',{},[formatDate(e.at,zone),formatTime(e.at,zone),e.by,e.reason&&!/^(Edit|Create) session$/.test(e.reason)?e.reason:'',e.undone?'undone':''].filter(Boolean).join(' · '))))):emptyLine(none),
        r.partial?el('p',{class:'hint'},'Showing changes from the last 60 edits to this rota.'):'');
    },e=>{if(alive(box))box.replaceChildren(readFailed('the changes',e,read,'the changes'));});};
  read();return box;
}
