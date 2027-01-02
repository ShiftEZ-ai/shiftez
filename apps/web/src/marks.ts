/** Pure canonical marks, legend types and status labels shared by the app UI (`dom.ts`), paper sheets (`schedule_print.ts`,
 *  `export_render.ts`) and standalone exports (`schedule_page.ts`, `page_data.ts`). Zero imports and zero DOM dependencies. */

/** One legend registry entry (shared contract for marks, services, duties, days and status).
 *  `short`: a service's pill label, a duty code, or a mark's short code. `colour`: a palette token name. */
export type LegendKind='service'|'duty'|'mark'|'day'|'status';
export type LegendItem={kind:LegendKind;key:string;label:string;short:string;colour:string;on?:boolean;order?:number};
export type LegendMarkItem=LegendItem&{kind:'mark';on:boolean;order:number};
export type LegendMarkPatch={kind?:'mark';key:string;short?:string;label?:string;colour?:string;on?:boolean;order?:number};
export type MarkMode='icons'|'letters'|'off';

export const LEGEND_KIND_ORDER:LegendKind[]=['service','duty','mark','day','status'];
export const LEGEND_KIND_TITLE:Record<LegendKind,string>={service:'Services',duty:'Duty',mark:'Marks',day:'Days',status:'Status'};
/** Single-source band order for legend() entries so meanings stay grouped regardless of draw order:
 *  duty/colour swatches first ([0, 1)), then marks/tags ([1, 2)), codes (2), states (3), layers (4), day cues (5). */
export const LEGEND_ORDER=Object.freeze({colour:0,mark:1,code:2,state:3,layer:4,day:5});

const DEFAULT_LEGEND_MARKS=[
  {kind:'mark',key:'tr',short:'TR',label:'Trainee',colour:'violet',on:true,order:0},
  {kind:'mark',key:'sup',short:'SUP',label:'Supervisor',colour:'teal',on:true,order:1},
  {kind:'mark',key:'lead',short:'TL',label:'Team lead',colour:'indigo',on:true,order:2},
  {kind:'mark',key:'ot',short:'OT',label:'Overtime',colour:'amber',on:true,order:3},
] as const satisfies readonly LegendMarkItem[];
export type MarkKey=typeof DEFAULT_LEGEND_MARKS[number]['key'];

/** Immutable defaults for the shared legend mark registry (one source for marks and legends). */
export const LEGEND_MARK_DEFAULTS:readonly Readonly<LegendMarkItem>[]=Object.freeze(DEFAULT_LEGEND_MARKS.map(m=>Object.freeze({...m})));
/** Someone from outside, as every sheet and the saved page mark them; no department changes this one. */
export const EXTERNAL_MARK:Readonly<LegendMarkItem>=Object.freeze({kind:'mark',key:'ext',short:'E',label:'External',colour:'slate',on:true,order:4});
/** Assigned and not there, beside a name on paper and in standalone exports. */
export const ABSENT_MARK:Readonly<LegendMarkItem>=Object.freeze({kind:'mark',key:'absent',short:'absent',label:'Absent on this duty',colour:'slate',on:true,order:5});
/** Assigned without filling a place (not eligible / mandatory restriction), beside a name on a draft or as a count on published paper. */
export const UNCOUNTED='not counted';
export const OVER_KEY='More people than needed: 5 for 2 places';
export const UNCOUNTED_KEY='On duty without filling a place';
export const NC:Readonly<LegendMarkItem>=Object.freeze({kind:'mark',key:'nc',short:'NC',label:'Not counted: does not fill a place',colour:'slate',on:true,order:5});

/** Seat mark code letters used in exported page data, mapped to their canonical registry keys. */
export const PAGE_MARK_KEYS={L:'lead',O:'ot',S:'sup',T:'tr'} as const satisfies Record<string,MarkKey>;
/** Fixed page-level marks (absent on duty, uncounted) in `[short, label]` form for standalone exported schedule pages. */
export const PAGE_FIXED_MARKS:Readonly<Record<'A'|'N',readonly [string,string]>>=Object.freeze({
  A:Object.freeze([ABSENT_MARK.short,ABSENT_MARK.label] as const),
  N:Object.freeze([NC.short,NC.label] as const),
});
/** Sort slot for tag marks inside legend(): strictly inside the marks band (1, 2), preserving effective order. */
export const markOrder=(m:Pick<LegendMarkItem,'order'>)=>1+(Math.max(-999,Math.min(999,m.order))+1000)/2000;
