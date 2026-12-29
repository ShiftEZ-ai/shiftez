// The timeline's windows and dates, read by lists that offer it as a layout without drawing it (timeline.ts).
import {weekOrder,plural} from './dom.js';
import {lastIncludedDate} from './date_picker.js';
import type {Zoom} from './timeline.js';

/** What each zoom shows (its window) and where a dragged bar snaps. Week: 13 weeks by week, weekends shaded;
 *  Month: 6 months by week; Quarter: 9 months by month; Year: 12 months by month. */
export const SHOWS:Record<Zoom,{weeks?:number;months?:number;snap:'day'|'week'|'month'}>={week:{weeks:13,snap:'day'},month:{months:6,snap:'week'},quarter:{months:9,snap:'week'},year:{months:12,snap:'month'}};
export const dayNumber=(day:string)=>Math.round(Date.parse(day.slice(0,10)+'T00:00:00Z')/864e5);
export const dayOf=(n:number)=>new Date(n*864e5).toISOString().slice(0,10);
export const plusDays=(day:string,n:number)=>dayOf(dayNumber(day)+n);
export const plusMonths=(day:string,n:number)=>{const [y,m]=day.split('-').map(Number),t=y*12+m-1+n;return `${Math.floor(t/12)}-${String(t%12+1).padStart(2,'0')}-01`;};
/** Server weekday numbers: Monday 0 … Sunday 6. */
export const weekday=(day:string)=>(new Date(day+'T00:00:00Z').getUTCDay()+6)%7;
const FMT_CACHE=new Map<string,Intl.DateTimeFormat>();
export const fmt=(day:string,o:Intl.DateTimeFormatOptions)=>{const key=`${o.weekday||''}|${o.day||''}|${o.month||''}|${o.year||''}`;
  let f=FMT_CACHE.get(key);if(!f){f=new Intl.DateTimeFormat('en-GB',{...o,timeZone:'UTC'});FMT_CACHE.set(key,f);}
  return f.format(new Date(day+'T12:00:00Z')).replace('Sept','Sep');};  // three-letter months everywhere
export const shortDay=(day:string)=>fmt(day,{day:'numeric',month:'short'});
/** "1 Oct – 30 Nov 2026" (the year once when both share it), from a start and the day after the last. */
export const spanWords=(a:string,b:string)=>{const last=lastIncludedDate(b);return `${shortDay(a)}${a.slice(0,4)===last.slice(0,4)?'':' '+a.slice(0,4)} – ${shortDay(last)} ${last.slice(0,4)}`;};
export const lengthWords=(a:string,b:string)=>{const d=dayNumber(b)-dayNumber(a);return d>=14?`${Math.round(d/7)} wk`:plural(d,'day');};
/** The first day of the department week (its first weekday) that holds a day. */
export const weekStartOf=(day:string)=>plusDays(day,-((weekday(day)-weekOrder()[0]+7)%7));
/** The window a zoom shows from a day: weeks start on the department's first weekday, months on the 1st. */
export function timelineWindow(zoom:Zoom,from:string){
  const s=SHOWS[zoom];
  const start=s.weeks?weekStartOf(from):from.slice(0,7)+'-01';
  const end=s.weeks?plusDays(start,s.weeks*7):plusMonths(start,s.months!);
  const last=lastIncludedDate(end);
  const label=s.weeks?`${fmt(start,{day:'numeric',month:'short',year:'numeric'})} – ${fmt(last,{day:'numeric',month:'short',year:'numeric'})}`
    :`${fmt(start,{month:'short',year:'numeric'})} – ${fmt(last,{month:'short',year:'numeric'})}`;
  /** Previous or next: a week at week zoom, a month otherwise. */
  const step=(n:number)=>s.weeks?plusDays(start,7*n):plusMonths(start,n);
  return {start,end,label,step};
}
/** The axis's calendar periods from `start` to `end` (exclusive), each [start, end): weeks from the department's week
 *  start, months from the 1st, cut at both ends. One helper for every date axis (the timeline's head, Who's available). */
export function units(start:string,end:string,unit:'week'|'month'|'quarter'){
  const out:[string,string][]=[];let d=unit==='week'?weekStartOf(start):start.slice(0,7)+'-01';
  if(unit==='quarter')d=plusMonths(d,-((Number(d.slice(5,7))-1)%3));
  while(d<end){const n=unit==='week'?plusDays(d,7):plusMonths(d,unit==='quarter'?3:1);out.push([d<start?start:d,n>end?end:n]);d=n;}
  return out;
}
