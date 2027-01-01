/** The Schedule's time columns and value order, shared by its grid (schedule_grid.ts) and its exports (export_layout.ts).
 *  A leaf: it imports no Schedule module, so an export never joins their import cycle. */
import {formatDate,WEEKDAYS} from './dom.js';
import {addDays,isWeekend} from './planner_logic.js';
import type {TimeAxis} from './schedule_dimensions.js';

export type Bucket={key:string;head:string;sub:string;label:string;weekend:boolean;today?:boolean};
/** "No …" values sort last; the rest by name (`way` −1: Z → A, a group level's own order). */
export const byValue=(a:string,b:string,way=1)=>Number(a.startsWith('No '))-Number(b.startsWith('No '))||way*a.localeCompare(b);
const DAY_MONTH_FMT=new Intl.DateTimeFormat('en-GB',{day:'numeric',month:'short',timeZone:'UTC'});
const MONTH_SHORT_FMT=new Intl.DateTimeFormat('en-GB',{month:'short',timeZone:'UTC'});
const MONTH_YEAR_FMT=new Intl.DateTimeFormat('en-GB',{month:'long',year:'numeric',timeZone:'UTC'});
const WEEKDAY_NARROW_FMT=new Intl.DateTimeFormat('en-GB',{weekday:'narrow',timeZone:'UTC'});
const WEEKDAY_SHORT_FMT=new Intl.DateTimeFormat('en-GB',{weekday:'short',timeZone:'UTC'});

/** Time columns: each day; each week (from the view's week start); each weekday shown, all weeks folded; each month. */
export function bucketsOf(days:string[],columns:TimeAxis,weekStart:number,zone:string,today=''):{list:Bucket[];of:(day:string)=>string}{
  const dow=(d:string)=>(new Date(d+'T12:00:00Z').getUTCDay()+6)%7;  // Monday 0 … Sunday 6
  const fmt=(d:string,f:Intl.DateTimeFormat)=>f.format(new Date(d+'T12:00:00Z'));
  if(columns==='week'){
    const first=(d:string)=>addDays(d,-((dow(d)-weekStart+7)%7)),keys=[...new Set(days.map(first))];
    return {of:first,list:keys.map(k=>({key:k,head:'Week of',sub:fmt(k,DAY_MONTH_FMT),label:`Week of ${formatDate(k,zone)}`,weekend:false}))};
  }
  if(columns==='weekday'){
    const keys=[...new Set(days.map(dow))].sort((a,b)=>(a-weekStart+7)%7-(b-weekStart+7)%7);
    return {of:d=>String(dow(d)),list:keys.map(k=>({key:String(k),head:WEEKDAYS[k].slice(0,3),sub:'',label:`Every ${WEEKDAYS[k]}`,weekend:false}))};
  }
  if(columns==='month'){
    const keys=[...new Set(days.map(d=>d.slice(0,7)))];
    return {of:d=>d.slice(0,7),list:keys.map(k=>({key:k,head:fmt(k+'-15',MONTH_SHORT_FMT),sub:k.slice(0,4),label:fmt(k+'-15',MONTH_YEAR_FMT),weekend:false}))};
  }
  const wd=days.length>10?WEEKDAY_NARROW_FMT:WEEKDAY_SHORT_FMT;
  return {of:d=>d,list:days.map(d=>({key:d,head:fmt(d,wd),sub:String(Number(d.slice(8))),label:formatDate(d,zone),weekend:isWeekend(d),today:d===today}))};
}
