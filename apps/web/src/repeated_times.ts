import {el,formatDay,note,notify,plural} from './dom.js';
import {dockPanel} from './side_panel.js';

/** A start or end that a copy or "Move by days" put on a time that comes twice; the first was taken (planning.py
 *  session_repeats). A session's form offers the second for its own times, not for a break; a leave record's form does not. */
export type RepeatedTime={shift_id?:string;workspace_id?:string;starts_on?:string;part?:'break';name:string;date:string;time:string};
/** One sentence for each time, with how many it concerns. `saved`: there is something to open. */
export function repeatedWords(rows:readonly RepeatedTime[],saved=true):string{
  const times=new Map<string,RepeatedTime[]>();
  for(const r of rows){const key=r.date+r.time+(r.part||''),same=times.get(key);if(same)same.push(r);else times.set(key,[r]);}
  return [...times.values()].map(same=>{const [{date,time,shift_id,part}]=same,n=same.length;
    return `${time} comes twice on ${formatDay(date)}. The first is used for ${part?'a break in ':''}${plural(n,shift_id?'session':'leave record')}${shift_id&&!part&&saved?`; open ${n>1?'one':'it'} to choose the second`:''}.`;}).join(' ');
}
export function repeatedNote(rows:readonly RepeatedTime[]=[],saved=true):HTMLElement[]{
  if(!rows.length)return [];
  const link=(r:RepeatedTime)=>`#schedule/week/${r.starts_on}?edit=${encodeURIComponent(r.workspace_id!)}&shift=${encodeURIComponent(r.shift_id!)}&panel=session`;
  return [el('div',{class:'left-out'},note(repeatedWords(rows,saved),'info'),saved?el('ul',{},...rows.map(r=>{const name=`${r.name} · ${formatDay(r.date)} ${r.time}`;
    return el('li',{},r.shift_id?el('a',{href:link(r),class:'link-button'},name):name);})):null)];
}
/** The message after a save; with such a time it stays, and Show lists the records. */
export function sayRepeated(message:string,rows:readonly RepeatedTime[]=[]):void{
  if(!rows.length){notify(message);return;}
  notify(`${message.replace(/\.?$/,'.')} ${repeatedWords(rows)}`,'warning',undefined,undefined,
    {label:'Show',run:()=>dockPanel({key:'repeated-times',title:'Times that come twice',build:({body})=>{body.append(...repeatedNote(rows));}})},{undoOnWarning:true,stay:true});
}
