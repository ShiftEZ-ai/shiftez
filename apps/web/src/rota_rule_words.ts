// Words the rota's rules share with other pages, without its rules panel (planner_rules.ts).
import type {Num} from './planner_rules.js';

/** The rota's workload targets dock (app.ts): rules for this rota are this panel's, the server's rule map. */
export const ROTA_TARGETS='Workload targets for this rota';
const DAY_TITLE_FMT=new Intl.DateTimeFormat('en-GB',{weekday:'long',day:'numeric',month:'short',timeZone:'UTC'});
/** "Monday 5 Oct": a day as the panel names it. */
export const dayTitle=(day:string)=>DAY_TITLE_FMT.format(new Date(day+'T12:00:00Z'));
// ---- Words ------------------------------------------------------------------------------------------------------
const unitWord=(n:Num)=>n.unit==='hours'?'h':n.unit==='minutes'?'min':n.value===1&&n.maximum==null?n.unit==='people'?'person':n.unit.replace(/ies$/,'y').replace(/s$/,''):n.unit;
export const numOne=(v:number)=>Number.isInteger(v)?String(v):v.toFixed(1);
const numRange=(n:Num)=>`${numOne(n.value)}${n.maximum!=null?`–${numOne(n.maximum)}`:""}`;
export const numText=(n:Num|null)=>n?`${numRange(n)} ${unitWord(n)}`.trim():"";
/** The live value when it differs from the number shown (a safety rule's map may already show the live value). */
export const bindsNow=(n:Num|null,binds?:number|null)=>n&&binds!=null&&binds!==n.value?binds:null;
export const both=(n:Num,binds:number)=>`${numRange(n)}, now binds ${numText({...n,value:binds,maximum:null})}`;
/** The same as a sentence for secondary text; nothing when the captured number still binds. */
export const bindsNote=(n:Num|null,binds?:number|null)=>{const v=bindsNow(n,binds);return v!=null?`Captured ${both(n!,v)}.`:'';};
