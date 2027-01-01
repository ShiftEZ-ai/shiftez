/** Static workbench dimension metadata (labels, icons, status filters), split from wb_dims.ts so Rules tabs/settings
 *  never pull in Schedule renderers (planner_week.ts) or Forms (forms.ts). */
import {DIMENSIONS} from './schedule_dimensions.js';
import type {WbIcon} from './wb_icons.js';
import type {ScheduleView,WbDim,WbStatus} from './wb_view.js';

/** `key` is what a view saves; `person` is read from the person on the duty, as on that day. */
export type WbDimension={key:WbDim;label:string;many:string;icon:WbIcon;person:boolean;/** The value nothing has. */empty:string};
const ICONS:Record<string,WbIcon>={type:'tag',service:'service',location:'map-pin',time:'clock',person:'user',rank:'award',programme:'graduation-cap',tag:'hash'};
const cap=(s:string)=>s[0].toUpperCase()+s.slice(1);
export const WB_DIMS:readonly WbDimension[]=[
  ...DIMENSIONS.map(d=>({key:d.key as WbDim,label:d.label,many:cap(d.many),icon:ICONS[d.key],person:d.person,empty:d.empty})),
  {key:'duty',label:'Duty',many:'Duties',icon:'briefcase',person:false,empty:'No duty'},
  {key:'team',label:'Supervision team',many:'Supervision teams',icon:'network',person:true,empty:'No team'},
  {key:'part',label:'Time of day',many:'Times of day',icon:'sun',person:false,empty:'No time'},
  {key:'status',label:'Status',many:'Statuses',icon:'circle-alert',person:false,empty:'Not checked'},
  {key:'date',label:'Day',many:'Days',icon:'calendar',person:false,empty:'No day'}];
export const wbDim=(key:WbDim)=>WB_DIMS.find(d=>d.key===key)!;
/** What a session is said to be when it is grouped by status, worst first. */
export const STATUS_GROUPS:readonly {key:string;name:string;icon:WbIcon}[]=[{key:'breaks',name:'Must fix',icon:'triangle-alert'},{key:'open',name:'Needs cover',icon:'circle-alert'},
  {key:'improve',name:'Could improve',icon:'info'},{key:'closed',name:'Closed',icon:'door-closed'},{key:'staffed',name:'Staffed',icon:'check'}];
/** The quick filters, in the order they are offered. */
export const STATUS_FILTERS:readonly {key:WbStatus;name:string;icon:WbIcon}[]=[{key:'breaks',name:'Breaks a rule',icon:'triangle-alert'},{key:'open',name:'Open places',icon:'plus'},
  {key:'improve',name:'Could improve',icon:'info'},{key:'away',name:'Someone is away',icon:'palmtree'},{key:'overtime',name:'Overtime',icon:'clock-plus'},{key:'lead',name:'Team lead',icon:'star'},{key:'locked',name:'Locked',icon:'lock'},{key:'staffed',name:'Fully staffed',icon:'check'}];
/** The quick filters that say something of one person on a session: where rows are people, whoever it is not true of is left out. */
export const STATUS_OF_PERSON:Partial<Record<WbStatus,'overtime'|'team_lead'>>={overtime:'overtime',lead:'team_lead'};
/** Whether a person dimension has no value because nobody is on the place, not because the person has none. */
export const OPEN_NAMED=new Set<WbDim>(['person','rank']);
/** The dimensions a view may still choose for `slot`: rows, columns, the group and Then by are never the same one. */
export const takenBy=(v:ScheduleView,slot:'rows'|'columns'|'group'|'then')=>(key:string)=>key!=='none'&&(['rows','columns','group','then'] as const).some(s=>s!==slot&&v[s]===key);
