// How the Week grid is drawn, as the person or a saved view chose it: read from an address before the grid (planner_week.ts)
// has loaded.
import type {GridLook} from './planner_week.js';
import {phoneQuery,typeColour} from './dom.js';
import {PLANNER_TEAM_ROWS_DEFAULT} from './generated.js';
import type {Dim} from './schedule_dimensions.js';
import type {Row} from './types.js';
import type {SortKey} from './table_view.js';
import type {ViewProperty,PlannerTotal} from './generated.js';

export const dutyColour=(shift:Row)=>typeColour(shift.assignment_type_id,shift.type_snapshot?.definition?.colour);
/** The Week grid's groups are the session dimensions (Group by and Then by); person dimensions belong to the grid layouts. */
export const SESSION_GROUPS:Dim[]=['service','type','location','time'];
export const isSessionGroup=(k:string):k is Dim=>(SESSION_GROUPS as string[]).includes(k);
/** Collapsed group heads: saved with the view (PlannerViewSettings.collapsed, SI-35). */
export const collapsed=new Set<string>();
export const weekView={/** The new look's dressing; null: today's. Never saved. */look:null as GridLook|null,/** Whom the grid just drawn has a row for, those in closed groups included (an export counts them); null: its rows are not people. */rowPeople:null as string[]|null,/** The sessions it left out for being wholly outside the view's hours. */outside:null as string[]|null,/** The sessions the view just drawn has on the page, folded ones and "+N more" too: what "Shown here" saves; null: not drawn yet, or no list of sessions. */kept:null as string[]|null,props:null as ViewProperty[]|null,/** People's totals after the days (PlannerViewSettings.totals; null: Hours). */totals:null as PlannerTotal[]|null,/** Trainee rows a team shows before "+N more" (PlannerViewSettings.team_rows). */teamRows:PLANNER_TEAM_ROWS_DEFAULT as number,/** Staffing numbers shown (PlannerViewSettings.staffing; false hides them). */staffing:true,/** People × Days rows one line high (PlannerViewSettings.row_height 'same'); print always fits content. */sameRows:false,onlyOpen:false,onlyIssues:false,compact:false,/** Drawn for print: every person in a month's cells and every row of the List (no "+N more", no pages). */forPrint:false,groupBy:'service' as Dim|'none',/** Then by: a second session dimension inside each group (the view's `subgroup`). */thenBy:'none' as Dim|'none',sortBy:'time' as 'time'|'type'|'place'|'hours'|'code',colourBy:'type' as 'type'|'service'|'role'|'person'|'tag'|'time_of_day',
  /** Colour by tag: the viewer's tag ids in priority order (PlannerViewSettings.colour_tags); the first one a person holds wins. */colourTags:[] as string[],
  /** Each grouping level's own order (PlannerViewSettings.group_sort): [dimension, 'desc'] turns that level round. */groupSort:[] as SortKey[],
  /** Resized parts of a Schedule grid (PlannerViewSettings.widths: row_heading, date, cell), px. */widths:{} as Record<string,number>,
  /** Told when a grip gives a new width (the page keeps it with the view); undefined back to automatic. */onWidth:null as ((key:string,w:number|undefined)=>void)|null,
  /** Search › Show (PlannerViewSettings.person_display) for a picked person: whom the renderers draw. Never applied to
   *  the data: a shift keeps every participant for panels, checks and commands. */personView:null as {people:string[];display:'person'|'team'|'duty'}|null,
  /** SW3-A-31: the people the Schedule search names, drawn first in their cells (order only). */matchPeople:[] as string[]};
/** The group (and Then by) heads the Schedule drew last, for Collapse all in the toolbar's Group. */
export const shownGroups:string[]=[];
/** List or grid for a week: phones default to the day list, larger screens to the grid. The viewer's pick holds for this visit,
 *  shared by the published rota and the planner (chosen from View settings › Calendar layout). */
let weekLayout:''|'grid'|'agenda'='';
export const weekLayoutNow=():'grid'|'agenda'=>weekLayout||(phoneQuery.matches?'agenda':'grid');
export const setWeekLayout=(next:'grid'|'agenda')=>{weekLayout=next;};
