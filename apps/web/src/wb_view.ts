/** The view of the new Schedule and Rules: one object holds every option, and this file alone knows how it is saved.
 *  A saved view keeps today's fields (TableViewDefinition) wherever they can say it, so it opens in today's page too;
 *  `extra` holds only what they cannot. */
import {joinFilter,splitFilter,type TableColumns} from './table_view.js';
import {normalSearch} from './search.js';
import {DIMENSIONS,isDim,isTime,type Dim,type TimeAxis} from './schedule_dimensions.js';
import {RANGE_NAMES} from './schedule_data.js';
import type {SchedRange} from './schedule.js';
import {PLANNER_TEAM_ROWS_DEFAULT,PLANNER_PERSON_DISPLAY_DEFAULT,type Conditions,type PersonLabel,type PlannerTotal,type PlannerViewSettings,type SearchOptions,type TableViewDefinition,type ViewProperty} from './generated.js';
import {isWbIcon,type WbIcon} from './wb_icons.js';
import {readyViews} from './ready_views.js';
import type {LoadForm,LoadNumber} from './load_bar.js';

export const HUES=['teal','sky','violet','amber','slate','indigo','pink','green','brown','magenta'] as const;
/** A tint a view may give a value: the class duty-<hue>. Coral is left out, because it means a problem. */
export type Hue=typeof HUES[number];
/** `duty`: a duty type at one place and time, which is what today's Week draws as a row; only rows are that. */
export type WbDim=Dim|'team'|'part'|'status'|'date'|'duty';
export type WbColumn=TimeAxis|WbDim;
export type WbStatus='breaks'|'open'|'improve'|'away'|'overtime'|'lead'|'locked'|'staffed';
export type Dir='asc'|'desc';
export type SortField='time'|'service'|'type'|'location'|'trouble'|'filled'|'name'|'rank'|'duties'|'hours'|'code'|'people';
export type ColourRule={hue:Hue;when:Conditions};
export type Palette=Partial<Record<WbDim,Record<string,{hue?:Hue;icon?:WbIcon}>>>;
export type Density='compact'|'cosy'|'roomy';

export type Axes=Pick<ScheduleView,'rows'|'columns'|'group'|'then'|'cells'|'range'>;
export interface ScheduleView{
  layout:'grid'|'people'|'hours'|'month'|'year'|'coverage'|'board'|'list';
  range:SchedRange;/** Length of a custom range. */days:number;
  rows:WbDim|'none';columns:WbColumn;group:WbDim|'none';then:WbDim|'none';cells:'names'|'codes'|'counts';
  search:string;searchOptions:SearchOptions|null;filter:Conditions|null;
  /** The quick filters: a session with any of these (`all`: every one of them). None is no filter. */status:WbStatus[];statusMatch:'any'|'all';
  personDisplay:'person'|'team'|'duty';
  sort:{key:SortField;dir:Dir}[];
  groupOrder:'own'|'az'|'trouble'|'most';groupDir:Dir;/** Then by's own order. */thenDir:Dir;ownOrder:string[];hiddenGroups:string[];hideEmpty:boolean;
  /** Which groups are open, and `flipped`: those opened or closed by hand against it. */open:'all'|'trouble'|'none';flipped:string[];
  closed:'quiet'|'marks'|'counts'|'off';
  /** Null: the layout's own defaults (schedule_item.ts propertiesOf). */props:ViewProperty[]|null;
  label:PersonLabel|null;rankMark:'none'|'letter'|'icon';
  head:{count:boolean;trouble:boolean;away:boolean;wish:boolean};rowHead:{icon:boolean;time:boolean;place:boolean;load:boolean};
  colour:'type'|'service'|'part'|'rank'|'person'|'tag'|'none';colourTags:string[];colourRules:ColourRule[];palette:Palette;
  /** Pixels; null is automatic. */size:{density:Density;text:number|null;column:number|null;head:number|null;row:'fit'|'same'};
  bench:{on:'always'|'auto'|'off';pos:'bottom'|'right';/** Per cent of the page. */height:number;width:number;sort:'few'|'name'|'rank';group:'rank'|'fit'|'none';show:'all'|'can';follow:boolean};
  /** Monday 0 … Sunday 6; null: every day, the department's week start. */weekdays:number[]|null;weekStart:number|null;
  window:{start:string;end:string}|null;shadeWeekends:boolean;
  layers:{draft:boolean;leave:boolean;wishes:boolean;rotations:boolean;mine:boolean;mode:'edit'|'side'|'overlay';/** Two drafts: only the days and duties that differ. */onlyDiff:boolean};
  /** The axes each other layout was left with: going back to one finds them again. */axes:Partial<Record<ScheduleView['layout'],Axes>>;
  monthShow:'names'|'diff'|'marks'|'rows';yearShow:'fix'|'fill'|'away';
  staffing:boolean;/** Trainees a team shows before "+N"; 0: the supervisor and how many. */teamRows:number;totals:PlannerTotal[]|null;/** A person's totals: as a bar, a number or both, and what the number says (load_bar.ts). */totalForm:LoadForm;totalNumber:LoadNumber;columnsShown:TableColumns;
}
export interface RulesView{
  layout:'ladder'|'table'|'week';mode:'rules'|'attention'|'acknowledged';
  search:string;searchOptions:SearchOptions|null;filter:Conditions|null;quick:('safety'|'advisory'|'recent'|'waiting')[];
  sort:{key:string;dir:Dir}[];
  group:'topic'|'family'|'strength'|'state'|'none';ownOrder:string[];hiddenGroups:string[];shut:string[];open:string[];
  show:{reach:boolean;when:boolean;strength:boolean;replaces:boolean;note:boolean;question:boolean;where:boolean};
  nav:{width:number;icon:boolean;count:boolean;warn:boolean};side:{on:boolean;width:number};
  size:{density:Density;text:number|null};columnsShown:TableColumns;
}
export type WbView=ScheduleView|RulesView;
/** What a view is called and who may change it, beside its options. */
export interface ViewMeta{id:string;name:string;icon:WbIcon;scope:'personal'|'department';locked:boolean;/** Can be saved over by this person. */canEdit:boolean;
  /** Came with the product: saving a change to it makes a view of your own. */builtin:boolean;revision?:number;/** Somebody else changed it since it was put on screen. */changed?:boolean;/** Somebody else deleted it: what is on screen can be saved as a new one. */gone?:boolean}
/** What the server's fields cannot say about a view: options, and the tab's icon and lock. */
export type WbExtra={basis?:string;view?:Record<string,unknown>;icon?:WbIcon;locked?:boolean;/** The built-in view it stands in for. */replaces?:string};

const noColumns=():TableColumns=>({hidden:[],order:[],wrap:[]});
export const scheduleDefaults=():ScheduleView=>({layout:'grid',range:'week',days:7,rows:'duty',columns:'day',group:'service',then:'none',cells:'names',
  search:'',searchOptions:null,filter:null,status:[],statusMatch:'any',personDisplay:PLANNER_PERSON_DISPLAY_DEFAULT,sort:[],
  groupOrder:'own',groupDir:'asc',thenDir:'asc',ownOrder:[],hiddenGroups:[],hideEmpty:true,open:'all',flipped:[],closed:'quiet',props:null,label:null,rankMark:'none',
  head:{count:true,trouble:true,away:true,wish:true},rowHead:{icon:true,time:true,place:false,load:true},
  colour:'type',colourTags:[],colourRules:[],palette:{},size:{density:'cosy',text:null,column:null,head:null,row:'fit'},
  bench:{on:'always',pos:'bottom',height:40,width:360,sort:'few',group:'rank',show:'all',follow:true},
  weekdays:null,weekStart:null,window:null,shadeWeekends:true,layers:{draft:true,leave:true,wishes:true,rotations:true,mine:false,mode:'edit',onlyDiff:true},
  axes:{},monthShow:'names',yearShow:'fix',staffing:true,teamRows:PLANNER_TEAM_ROWS_DEFAULT,totals:null,totalForm:'both',totalNumber:'of',columnsShown:noColumns()});
export const rulesDefaults=():RulesView=>({layout:'ladder',mode:'rules',search:'',searchOptions:null,filter:null,quick:[],sort:[],
  group:'topic',ownOrder:[],hiddenGroups:[],shut:[],open:[],show:{reach:true,when:true,strength:true,replaces:true,note:false,question:false,where:true},
  nav:{width:224,icon:true,count:true,warn:true},side:{on:true,width:312},size:{density:'cosy',text:null},columnsShown:noColumns()});

/** A complete view from some of its options: a nested object keeps the defaults it does not name. */
export function withDefaults<V extends WbView>(base:V,part:Record<string,unknown>|undefined):V{
  const out=structuredClone(base) as unknown as Record<string,unknown>,plain=(x:unknown):x is Record<string,unknown>=>!!x&&typeof x==='object'&&!Array.isArray(x);
  for(const [k,v] of Object.entries(part||{})){if(!Object.hasOwn(out,k)||v===undefined)continue;
    // The palette, a filter and a label are whole values, never merged into the default's.
    out[k]=plain(v)&&plain(out[k])&&k!=='palette'&&k!=='axes'?{...out[k],...structuredClone(v)}:structuredClone(v);}
  return out as unknown as V;
}
/** The same text for the same value, whatever order the server returns its keys in. */
export const canonical=(x:unknown):string=>JSON.stringify(x,(_,v)=>v&&typeof v==='object'&&!Array.isArray(v)?Object.fromEntries(Object.entries(v).filter(([,y])=>y!==undefined).sort(([a],[b])=>a<b?-1:1)):v)??'null';

// ---- Schedule: today's fields ⇄ the view
type Planner=PlannerViewSettings;
const RANGE:Record<string,SchedRange>={week:'week',month:'month',person:'2weeks',list:'month',coverage:'week',timeline:'month',year:'year'};
const SORT_IN:Record<string,SortField>={type:'type',place:'location',hours:'hours',code:'code'};
const PEOPLE_SORT:Record<string,{key:SortField;dir:Dir}>={hours_desc:{key:'hours',dir:'desc'},hours_asc:{key:'hours',dir:'asc'},name:{key:'name',dir:'asc'},name_desc:{key:'name',dir:'desc'}};
const savedFilters=(p:Partial<Planner>)=>{const out:Record<string,string[]>={...(p.filters||{})};
  // An older view kept one place, duty type and person.
  for(const [k,v] of [['location_ids',p.location_id],['assignment_type_ids',p.assignment_type_id],['person_ids',p.person_id]] as const)if(v&&!out[k]?.length)out[k]=[v];
  return out;};
function readSchedule(d:Partial<TableViewDefinition>):ScheduleView{
  const v=scheduleDefaults(),p:Partial<Planner>=d.planner||{},mode=p.mode||'week';
  v.range=(p.range&&RANGE_NAMES.some(([k])=>k===p.range)?p.range as SchedRange:RANGE[mode])||'week';if(p.days)v.days=p.days;
  const columns=p.columns||'day';v.columns=columns;v.cells=p.cells==='counts'?'counts':'names';
  v.group=p.group_by||'service';v.then=p.subgroup||'none';
  if(mode==='year'){v.layout='year';v.range='year';}
  // Today's List has a group and sort of its own, which no view keeps: the group saved with it is the grid's.
  else if(mode==='list'){if(v.group!=='none'||v.then!=='none')v.axes.grid={rows:v.rows,columns:v.columns,group:v.group,then:v.then,cells:v.cells,range:'week'} as Axes;v.layout='list';v.group=v.then='none';}
  else if(mode==='coverage'){v.layout='coverage';v.cells='counts';v.rows=p.coverage?.rows||p.rows||'type';v.columns=p.coverage?.columns||p.columns||'day';}
  else if(mode==='person'){v.layout='people';v.rows='person';v.group=['rank','tag','team','none'].includes(p.group_by||'')?p.group_by!:'rank';}
  else if(mode==='timeline'){v.rows=isDim(p.rows)?p.rows:'person';v.layout=v.rows==='person'?'people':'grid';if(v.cells!=='counts')v.cells='codes';}
  else if(columns==='day'&&v.cells==='names'&&v.range==='day')v.layout='hours';
  else if(columns==='day'&&v.cells==='names'&&v.range==='month'||mode==='month')v.layout='month';
  // A row's own dimension never groups it as well.
  if(v.group===v.rows)v.group='none';if(v.then===v.rows||v.then===v.group)v.then='none';
  v.search=p.search||'';v.searchOptions=normalSearch(p.search_options)||null;v.filter=joinFilter(savedFilters(p),d.conditions);
  if(p.only_open)v.status.push('open');if(p.only_issues)v.status.push('breaks');if(v.status.length>1)v.statusMatch='all';
  if(p.person_display)v.personDisplay=p.person_display;
  v.sort=mode==='list'?[]:mode==='person'?[PEOPLE_SORT[p.people_sort||'hours_desc']]:SORT_IN[p.sort_by||'']?[{key:SORT_IN[p.sort_by!],dir:p.sort_by==='hours'?'desc':'asc'}]:[];
  for(const [k,dir] of p.group_sort||[])if(dir==='desc'){if(k===v.group)v.groupDir='desc';else if(k===v.then)v.thenDir='desc';}
  // Coverage keeps axes of its own beside the grid's.
  if(mode!=='coverage'&&p.coverage&&(p.coverage.rows||p.coverage.columns))v.axes.coverage={rows:p.coverage.rows||'type',columns:p.coverage.columns||'day',group:'none',then:'none',cells:'counts',range:'week'} as Axes;
  if(p.collapsed?.length)v.flipped=[...p.collapsed];
  if(p.properties?.length)v.props=structuredClone(p.properties);if(p.label)v.label=structuredClone(p.label);
  v.colour=p.colour_by==='role'?'rank':p.colour_by==='time_of_day'?'part':p.colour_by||'type';v.colourTags=[...(p.colour_tags||[])];
  v.size={...v.size,density:(p.density||(p.compact?'compact':''))==='compact'?'compact':'cosy',row:p.row_height==='same'?'same':'fit',column:p.widths?.date??null,head:p.widths?.row_heading??null};
  v.weekdays=p.weekdays?.length&&p.weekdays.length<7?[...p.weekdays].sort():null;v.weekStart=p.week_start??null;v.window=p.time_window||null;
  const l=p.layers;if(l)v.layers={...v.layers,draft:l.draft!==false,leave:l.leave!==false,rotations:l.rotations!==false,mine:!!l.mine,mode:l.mode||'edit'};
  if(p.staffing===false)v.staffing=false;if(p.team_rows)v.teamRows=p.team_rows;if(p.totals?.length)v.totals=structuredClone(p.totals);
  v.columnsShown={hidden:[...(d.hidden||[])],order:[...(d.order||[])],wrap:[...(d.wrap||[])],...(d.widths?{widths:{...d.widths}}:{})};
  return v;
}
function writeSchedule(v:ScheduleView):Partial<TableViewDefinition>{
  const dim=(x:string):Dim|null=>isDim(x)?x:null,{filters,conditions}=splitFilter(v.filter),first=v.sort[0];
  const people=v.rows==='person',mode:Planner['mode']=v.layout==='year'?'year':v.layout==='list'?'list':v.layout==='coverage'?'coverage':v.layout==='hours'||v.layout==='month'||v.layout==='board'?'week'
    :people?(v.cells==='codes'?'timeline':'person'):v.cells==='codes'&&dim(v.rows)?'timeline':'week';
  const rows=mode==='timeline'?dim(v.rows):mode==='person'?'person':mode==='coverage'?null:null;
  const columns=v.layout==='grid'||v.layout==='people'?(isTime(v.columns)||isDim(v.columns)?v.columns:'day'):'day';
  // Rows, a category as columns, the group and Then by are different dimensions (the server refuses a repeat).
  const taken=new Set<string>([...(rows?[rows]:[]),columns]),free=(x:string)=>x!=='none'&&!taken.has(x);
  const allowed=mode==='person'?['rank','tag','team']:[...DIMENSIONS.map(d=>d.key as string),'team'];
  const by=v.layout==='list'&&v.group==='none'&&v.then==='none'&&v.axes.grid||v;
  const group=(free(by.group)&&allowed.includes(by.group)?by.group:'none') as NonNullable<Planner['group_by']>;taken.add(group);
  const then=dim(by.then)&&free(by.then)?by.then as Dim:null;
  const sorted=([...(v.groupDir==='desc'&&isDim(group)?[[group,'desc']]:[]),...(v.thenDir==='desc'&&then?[[then,'desc']]:[])]) as NonNullable<Planner['group_sort']>;
  const sort=people?'time':first?.key==='type'?'type':first?.key==='location'?'place':first?.key==='code'?'code':'time';
  const peopleSort=mode==='person'&&first?(Object.keys(PEOPLE_SORT) as NonNullable<Planner['people_sort']>[]).find(k=>PEOPLE_SORT[k].key===first.key&&PEOPLE_SORT[k].dir===first.dir):undefined;
  const own=mode==='coverage'?v:v.axes.coverage,cover=own?{rows:dim(own.rows)||'type' as const,columns:isTime(own.columns)||isDim(own.columns)?own.columns:'day' as const}:null;
  const widths={...(v.size.column?{date:v.size.column}:{}),...(v.size.head?{row_heading:v.size.head}:{})};
  const planner:Planner={mode,range:mode==='year'||v.range==='year'?null:v.layout==='hours'?'day':v.layout==='month'?'month':v.range,search:v.search,search_options:v.searchOptions,filters,
    group_by:group,rows:rows==='person'&&mode==='person'?null:rows,columns:columns==='day'?null:columns,subgroup:then,cells:v.cells==='counts'&&mode!=='coverage'?'counts':null,
    ...(cover&&cover.rows!==cover.columns&&(cover.rows!=='type'||cover.columns!=='day')?{coverage:cover}:{}),
    collapsed:v.open==='all'&&v.flipped.length?v.flipped.slice(0,200):null,sort_by:sort,people_sort:peopleSort??null,
    group_sort:sorted.length?sorted:null,widths:Object.keys(widths).length?widths:null,
    colour_by:v.colour==='rank'?'role':v.colour==='part'?'time_of_day':v.colour==='none'?'type':v.colour,colour_tags:v.colourTags.length?v.colourTags:null,
    density:v.size.density==='compact'?'compact':'comfortable',row_height:v.size.row==='same'?'same':null,team_rows:!v.teamRows||v.teamRows===PLANNER_TEAM_ROWS_DEFAULT?null:v.teamRows,staffing:v.staffing?null:false,
    only_open:v.status.length===1?v.status[0]==='open':v.statusMatch==='all'&&v.status.includes('open'),only_issues:v.status.length===1?v.status[0]==='breaks':v.statusMatch==='all'&&v.status.includes('breaks'),
    person_display:v.personDisplay===PLANNER_PERSON_DISPLAY_DEFAULT?null:v.personDisplay,label:v.label,properties:v.props,totals:v.totals,
    weekdays:v.weekdays,week_start:v.weekStart,time_window:v.window,days:v.range==='custom'?v.days:null,
    layers:{draft:v.layers.draft,leave:v.layers.leave,mine:v.layers.mine,mode:v.layers.mode,rotations:v.layers.rotations}};
  return {...(conditions?{conditions:conditions as TableViewDefinition['conditions']}:{}),...v.columnsShown,planner};
}
// ---- Rules: today's fields ⇄ the view
const RULE_GROUP:Record<string,RulesView['group']>={question:'topic',family:'family',level:'strength',state:'state','':'none'};
function readRules(d:Partial<TableViewDefinition>):RulesView{
  const v=rulesDefaults();v.mode=d.rules?.mode||'rules';v.open=[...(d.rules?.open||[])];
  v.search=d.q||'';v.searchOptions=normalSearch(d.search_options)||null;v.filter=joinFilter(d.filters||{},d.conditions);
  if(d.group!==undefined)v.group=RULE_GROUP[d.group]??'topic';
  v.sort=[...(d.sort?[d.sort]:[]),...(d.then_sort||[])].map(([key,dir])=>({key,dir}));
  v.columnsShown={hidden:[...(d.hidden||[])],order:[...(d.order||[])],wrap:[...(d.wrap||[])],...(d.widths?{widths:{...d.widths}}:{})};
  return v;
}
function writeRules(v:RulesView):Partial<TableViewDefinition>{
  const {filters,conditions}=splitFilter(v.filter),sort=v.sort.map(s=>[s.key,s.dir] as [string,Dir]);
  return {q:v.search,...(v.searchOptions?{search_options:v.searchOptions}:{}),filters,...(conditions?{conditions:conditions as TableViewDefinition['conditions']}:{}),
    group:({topic:'question',family:'family',strength:'level',state:'state',none:''} as const)[v.group],sort:sort[0]||null,...(sort.length>1?{then_sort:sort.slice(1)}:{}),...v.columnsShown,rules:{mode:v.mode,open:v.open}};
}
const read=(page:'schedule'|'rules',d:Partial<TableViewDefinition>):WbView=>page==='schedule'?readSchedule(d):readRules(d);
/** The options today's page can change: when it did, what `extra` said of them no longer holds. */
const SHARED:Record<'schedule'|'rules',string[]>={schedule:['layout','range','days','rows','columns','group','then','cells','status','statusMatch','sort','flipped','open','colour','size','filter','groupDir','thenDir','axes','teamRows'],rules:['group','sort','mode','filter']};
/** A short digest (cyrb53, not for security): the view as today's fields said it when `extra` was written. */
const digest=(text:string)=>{let a=0xdeadbeef,b=0x41c6ce57;for(let i=0;i<text.length;i++){const c=text.charCodeAt(i);a=Math.imul(a^c,2654435761);b=Math.imul(b^c,1597334677);}
  a=Math.imul(a^(a>>>16),2246822507)^Math.imul(b^(b>>>13),3266489909);b=Math.imul(b^(b>>>16),2246822507)^Math.imul(a^(a>>>13),3266489909);
  return (4294967296*(2097151&b)+(a>>>0)).toString(16);};
const basisOf=(page:'schedule'|'rules',v:WbView)=>digest(canonical(SHARED[page].map(k=>(v as unknown as Record<string,unknown>)[k])));
/** Options today's fields hold whole, so nothing more is kept of them. */
const HELD=new Set(['search','searchOptions','filter','personDisplay','props','label','colourTags','weekdays','weekStart','window','staffing','totals','columnsShown']);
/** A saved view as an open one. */
export function fromSaved(page:'schedule',d:Partial<TableViewDefinition>,extra?:WbExtra):ScheduleView;
export function fromSaved(page:'rules',d:Partial<TableViewDefinition>,extra?:WbExtra):RulesView;
export function fromSaved(page:'schedule'|'rules',d:Partial<TableViewDefinition>,extra?:WbExtra):WbView;
export function fromSaved(page:'schedule'|'rules',d:Partial<TableViewDefinition>,extra?:WbExtra):WbView{
  const base=read(page,d),more={...(extra?.view||{})};
  if(extra?.basis!==basisOf(page,base))for(const k of SHARED[page])delete more[k];
  return withDefaults(base,more);
}
/** An open view as saved: today's fields, and in `extra` each option they read back differently. */
export function toSaved(page:'schedule'|'rules',view:WbView):{definition:Partial<TableViewDefinition>;extra:Pick<WbExtra,'basis'|'view'>}{
  const definition=page==='schedule'?writeSchedule(view as ScheduleView):writeRules(view as RulesView);
  const back=read(page,definition) as unknown as Record<string,unknown>,more:Record<string,unknown>={};
  for(const [k,v] of Object.entries(view))if(!HELD.has(k)&&canonical(v)!==canonical(back[k]))more[k]=structuredClone(v);
  // A colour rule that says nothing yet is not saved.
  if(more.colourRules)more.colourRules=(more.colourRules as ColourRule[]).filter(r=>r.when.conditions.length);
  return {definition,extra:{basis:basisOf(page,back as unknown as WbView),view:more}};
}
/** `extra` in the saved definition, and read from it: what is not set is null there. */
export const withExtra=(page:'schedule'|'rules',definition:Partial<TableViewDefinition>,x:WbExtra):Partial<TableViewDefinition>=>({...definition,
  look:{locked:!!x.locked,...(x.icon?{icon:x.icon}:{}),...(x.replaces?{replaces:x.replaces}:{}),...(x.basis?{basis:x.basis}:{}),...(x.view&&Object.keys(x.view).length?{[page]:x.view}:{})} as TableViewDefinition['look']});
export function extraOf(page:'schedule'|'rules',d:Partial<TableViewDefinition>):WbExtra{const l=d.look;if(!l)return {};
  const set=(o:unknown)=>Object.fromEntries(Object.entries(o||{}).filter(([,v])=>v!==null&&v!==undefined)),view:Record<string,unknown>=set(l[page]);
  if(view.axes)view.axes=set(view.axes);
  if(view.palette)view.palette=Object.fromEntries(Object.entries(set(view.palette)).map(([d,of])=>[d,Object.fromEntries(Object.entries(of as object).map(([k,v])=>[k,set(v)]))]));
  return {view,locked:!!l.locked,...(l.icon&&isWbIcon(l.icon)?{icon:l.icon}:{}),...(l.replaces?{replaces:l.replaces}:{}),...(l.basis?{basis:l.basis}:{})};}

// ---- the views that come with the product
export type BuiltIn<V>={id:string;name:string;icon:WbIcon;/** Needs draft planning. */planner?:boolean;view:V};
const sched=(id:string,name:string,icon:WbIcon,part:Record<string,unknown>={},planner=false):BuiltIn<ScheduleView>=>({id,name,icon,planner,view:withDefaults(scheduleDefaults(),part)});
const rule=(id:string,name:string,icon:WbIcon,part:Record<string,unknown>={}):BuiltIn<RulesView>=>({id,name,icon,view:withDefaults(rulesDefaults(),part)});
const off={on:'off'},DUTIES_AND_HOURS:PlannerTotal[]=[{key:'duties',on:true},{key:'hours',on:true}];
/** The views asked for by what the department has, as the exported page has them too (ready_views.ts). */
const ready=(services:readonly {id:string;name:string}[],overtime:string)=>readyViews(services.map(s=>s.name),overtime).map(v=>sched(v.id,v.name,v.overtime?'clock-plus':'service',{...(v.overtime?{status:['overtime']}:{}),
  ...(v.services?{filter:{match:'all',conditions:[{field:'service_ids',op:'any',values:services.filter(s=>v.services!.includes(s.name)).map(s=>s.id)}]}}:{}),
  ...(v.rows==='people'?{layout:'people',rows:'person',group:'rank',range:'2weeks',cells:'codes',bench:off,sort:[{key:'name',dir:'asc'}],totals:DUTIES_AND_HOURS}:{})},v.rows==='people'));
export const scheduleBuiltIns=(planner:boolean,services:readonly {id:string;name:string}[]=[],overtime='OT'):BuiltIn<ScheduleView>[]=>[
  sched('week','Week','calendar-days'),
  sched('cover','Needs cover','circle-alert',{status:['open','breaks']},true),
  sched('rank','People by rank','users',{layout:'people',rows:'person',group:'rank',range:'2weeks',cells:'codes',bench:off,hideEmpty:false,sort:[{key:'name',dir:'asc'}],totals:DUTIES_AND_HOURS},true),
  sched('wall','Weekly wall','monitor',{bench:off,size:{density:'compact'},rowHead:{time:false}}),
  sched('day','Day','chart-gantt',{layout:'hours',range:'day',bench:off}),
  // After the everyday views, which keep their places in the tab bar: what has no room there is in All views.
  ...ready(services,overtime),
  sched('teams','Supervision','network',{layout:'people',rows:'person',group:'team',range:'2weeks',bench:off,sort:[{key:'hours',dir:'desc'}],totals:DUTIES_AND_HOURS},true),
  sched('month','Month','calendar',{layout:'month',range:'month',bench:off}),
  sched('coverage','Coverage','chart-no-axes-column',{layout:'coverage',rows:'type',cells:'counts',range:'2weeks',bench:off},true),
  sched('year','Year','calendar-range',{layout:'year',range:'year',bench:off}),
  sched('list','List','list',{layout:'list',range:'month',group:'none',bench:off}),
].filter(b=>planner||!b.planner);
export const rulesBuiltIns=():BuiltIn<RulesView>[]=>[
  rule('rules','All rules','list'),rule('attention','To settle','triangle-alert',{mode:'attention'}),
  rule('safety','Safety','shield-check',{quick:['safety']}),rule('advisory','Advisory and targets','target',{quick:['advisory']}),
  rule('waiting','Waiting for approval','hourglass',{quick:['waiting']}),rule('recent','Recently changed','history',{quick:['recent']}),
  rule('table','Table','table-2',{layout:'table',side:{on:false}}),rule('map','Week map','calendar-days',{layout:'week'}),
  rule('acknowledged','Acknowledged','check',{mode:'acknowledged'})];
/** The icon a view shows until someone chooses one. */
export const layoutIcon=(v:WbView):WbIcon=>({grid:'layout-grid',people:'users',hours:'chart-gantt',month:'calendar',year:'calendar-range',coverage:'chart-no-axes-column',board:'columns-3',list:'list',ladder:'list',table:'table-2',week:'calendar-days'} as const)[v.layout];

// ---- changing the shape of a view: what depends on it follows
type Layout=ScheduleView['layout'];
const personal=(d:string)=>['person','rank','programme','tag','team'].includes(d);
/** What a layout starts with when the view was never in it. */
function firstAxes(v:ScheduleView,layout:Layout):Partial<Axes>{
  const group=v.group,duties=group!=='none'&&!personal(group);
  switch(layout){
    case 'grid':return {rows:'duty',columns:'day',cells:'names',group:duties?group:'service'};
    case 'people':return {rows:'person',columns:'day',cells:'codes',group:personal(group)&&group!=='person'?group:'rank'};
    case 'coverage':return {rows:'type',columns:'day',cells:'counts',group:duties&&group!=='type'?group:'service'};
    case 'board':return {rows:'none',columns:'status',cells:'names',group:'none',then:'none'};
    case 'hours':return {group:group==='none'?'service':group,range:'day'};
    case 'month':return {range:'month'};
    case 'year':return {range:'year'};
    case 'list':return {group:'none',then:'none'};
    default:return {};}
}
/** Turns the view to another layout. Each layout keeps the axes it was left with. */
export function setLayout(v:ScheduleView,layout:Layout){
  if(layout===v.layout)return;
  const {rows,columns,group,then,cells,range}=v,kept=v.axes[layout];v.axes={...v.axes,[v.layout]:{rows,columns,group,then,cells,range}};delete v.axes[layout];
  const wide=layout==='month'||layout==='year',only=v.layout==='month'||v.layout==='year'||v.layout==='hours';
  Object.assign(v,kept||firstAxes(v,layout));v.layout=layout;
  if(!kept&&only&&!wide&&layout!=='hours')v.range=layout==='list'?'month':'week';
  if(v.group!==group){v.ownOrder=[];v.hiddenGroups=[];v.flipped=[];}
  tidy(v);
}
/** Turns the view back to the layout it was `saved` with. The rows, columns and groups it was left with there come back,
 *  or the saved ones; the other layout, with the order of its people, was the change that ends. */
export function ownLayout(v:ScheduleView,saved:ScheduleView){
  const {layout,rows,columns,group,then,cells,range}=saved,was=v.layout,by=v.group;if(layout===was)return;
  v.axes={[layout]:{rows,columns,group,then,cells,range},...v.axes};setLayout(v,layout);delete v.axes[was];
  if(was==='people')v.sort=structuredClone(saved.sort);
  if(v.group!==by&&v.group===group)Object.assign(v,structuredClone({ownOrder:saved.ownOrder,hiddenGroups:saved.hiddenGroups,flipped:saved.flipped}));
}
/** No two of rows, columns, group and Then by are the same thing, and a grid always has something to draw. */
function tidy(v:ScheduleView,last?:'rows'|'columns'|'group'|'then'){
  const same=(a:string,b:string)=>a!=='none'&&(a===b||a==='date'&&isTime(b)||b==='date'&&isTime(a)||a==='duty'&&b==='type'||a==='type'&&b==='duty');
  const grid=v.layout==='grid'||v.layout==='people'||v.layout==='coverage';
  if(grid&&same(v.rows,v.columns)){const other=(['type','service','location'] as const).find(d=>!same(d,v.group)&&!same(d,last==='columns'?v.columns:v.rows))!;
    if(last==='columns')v.rows=other;else v.columns=isTime(v.columns)?other:'day';if(same(v.rows,v.columns))v.columns='day';}
  if(v.group!=='none'&&(grid&&(same(v.group,v.rows)||same(v.group,v.columns))))v.group='none';
  if(v.then!=='none'&&(same(v.then,v.group)||grid&&(same(v.then,v.rows)||same(v.then,v.columns))))v.then='none';
  if(v.group==='none'&&v.then!=='none'){v.group=v.then;v.then='none';}
  if(grid&&v.rows==='none'&&v.group==='none'&&isTime(v.columns))v.rows='type';
}
/** Chooses what the rows, columns, group or Then by are. */
export function setAxis(v:ScheduleView,slot:'rows'|'columns'|'group'|'then',key:string){
  if(v[slot]===key)return;(v as unknown as Record<string,string>)[slot]=key;
  if(slot==='group'){v.ownOrder=[];v.hiddenGroups=[];v.flipped=[];if(key==='none')v.then='none';}
  // A duty card needs a day to stand in: over anything longer, cells count.
  if(slot==='columns'&&isTime(key)&&key!=='day'&&v.cells==='names')v.cells='counts';
  tidy(v,slot);
  if(v.layout==='grid'&&v.rows==='person')v.layout='people';else if(v.layout==='people'&&v.rows!=='person')v.layout='grid';
}
/** What runs down now runs across, and the other way round. */
export function swapAxes(v:ScheduleView){const {rows,columns}=v;
  v.rows=isTime(columns)?'date':columns;v.columns=rows==='date'?'day':rows==='none'||rows==='duty'?(rows==='duty'?'type':'day'):rows;
  if(v.layout==='people'||v.layout==='grid')v.layout=v.rows==='person'?'people':'grid';tidy(v,'rows');}
/** Chooses the period; a month or year view turns to the grid for a shorter one. */
export function setRange(v:ScheduleView,range:SchedRange){
  if(v.layout==='year'&&range!=='year'||v.layout==='month'&&range!=='month')setLayout(v,range==='month'?'month':'grid');
  if(range==='year')setLayout(v,'year');v.range=range;}
