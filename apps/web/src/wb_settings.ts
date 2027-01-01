/** The settings of a view, beside the page they change: every option of the Schedule and of Rules, a page for each topic.
 *  The page behind follows each choice at once; nothing is saved until Save. */
import {check,CAPABILITY,colourOf,el,field,formDialog,keepFocus,notify,openerOf,returnFocus,untilLeft,weekOrder,WEEKDAYS,type Child,type Choice,type Opener} from './dom.js';
import {conditionBuilder,conditionsText,type BuilderOptions,type ConditionField} from './conditions.js';
import {splitFilter,type SearchOptionsSpec} from './table_view.js';
import {timeInput} from './date_picker.js';
import {FORM_NAMES,ITEM_DRAWS,PROPERTY_FORMS,PROPERTY_NAMES,propertiesOf,type ItemSurface,type PropKey} from './schedule_item.js';
import {labelBody} from './label_editor.js';
import type {LabelPart} from './person_label.js';
import {totalsOf} from './planner_totals.js';
import {LOAD_FORMS,LOAD_NUMBERS,type LoadForm,type LoadNumber} from './load_bar.js';
import {LABEL_PART_DEFINITIONS,PLANNER_COLOUR_TAG_LIMIT,PLANNER_PERSON_DISPLAYS,PLANNER_TEAM_ROWS_DEFAULT,PLANNER_TEAM_ROWS_LIMIT,PLANNER_TOTALS_LIMIT,type Conditions,type PersonLabel,type PlannerTotal,type ViewProperty} from './generated.js';
import {RANGE_NAMES} from './schedule_data.js';
import type {SchedRange} from './schedule.js';
import {TIME_AXES} from './schedule_dimensions.js';
import type {Row} from './types.js';
import {isWbIcon,wbIcon,type WbIcon} from './wb_icons.js';
import {attempt,chipChoice,chipToggle,colourPicker,dragList,eyeButton,groupHead,iconPicker,segmentRow,selectRow,settingsRow,sliderRow,tiles,toggleRow,valueMark,wbButton,wbIconButton} from './wb_controls.js';
import {STATUS_FILTERS,takenBy,WB_DIMS,wbDim} from './wb_dim_defs.js';
import type {Dims} from './wb_dims.js';
import {canonical,setAxis,setLayout,setRange,swapAxes,type Density,type Hue,type RulesView,type ScheduleView,type SortField,type WbDim,type WbView} from './wb_view.js';
import type {ViewStore} from './wb_store.js';

export const SCHEDULE_LAYOUTS:readonly {key:ScheduleView['layout'];label:string;icon:WbIcon;tip:string}[]=[
  {key:'grid',label:'Grid',icon:'layout-grid',tip:'Duties down, days across'},{key:'people',label:'People',icon:'users',tip:'One row for each person'},
  {key:'hours',label:'Hours',icon:'chart-gantt',tip:'A day by the clock'},{key:'month',label:'Month',icon:'calendar',tip:'A calendar month'},
  {key:'year',label:'Year',icon:'calendar-range',tip:'Every day of the year'},{key:'coverage',label:'Coverage',icon:'chart-no-axes-column',tip:'Places filled of places needed'},
  {key:'board',label:'Board',icon:'columns-3',tip:'Cards in columns'},{key:'list',label:'List',icon:'list',tip:'A table of sessions'}];
/** What Rules are grouped by, in words ('' for nothing): what to settle is always grouped by the issue. */
export const rulesGroupName=(v:RulesView)=>v.group==='none'?'':v.mode!=='rules'?'Issue':({topic:'Topic',family:'Family',strength:'Strength',state:'State'} as const)[v.group];
export const RULES_LAYOUTS:readonly {key:RulesView['layout'];label:string;icon:WbIcon;tip:string}[]=[
  {key:'ladder',label:'Side list',icon:'panel-right',tip:'Rules at the side, one open'},{key:'table',label:'Table',icon:'table-2',tip:'Every rule in one table'},{key:'week',label:'Week map',icon:'calendar-days',tip:'What holds on each weekday'}];
/** Coverage counts places, which only people who plan may read. */
export const layoutsFor=(page:'schedule'|'rules',planner:boolean)=>page==='rules'?RULES_LAYOUTS:SCHEDULE_LAYOUTS.filter(l=>planner||l.key!=='coverage');

export type GroupWords=(field:string,values:string[])=>string|null;
/** What a page gives the toolbar. */
export interface ToolsHost{planner:boolean;
  search:{label:string;placeholder?:string;/** Why there is no search in this layout. */off?:()=>string;options?:Omit<SearchOptionsSpec,'value'|'set'>};
  fields:()=>ConditionField[];builder?:BuilderOptions;
  /** A filter's values in one phrase ("Cohort 1, 16 people"), or null where each is said on its own. */groupWords?:GroupWords;
  /** How many are shown of how many there are in view, and what they are called. */counts:()=>{shown:number;of:number;noun:[string,string]}}

/** Conditions in words, a group of people by its own name. */
export function treeWords(tree:Conditions|null|undefined,fields:ConditionField[],group?:GroupWords):string{
  const of=(k:string)=>fields.find(f=>f.key===k);
  return (tree?.conditions||[]).map(c=>!('conditions' in c)&&(c.op||'any')==='any'&&c.value==null&&group?.(c.field,c.values)
    ||conditionsText({match:'all',conditions:[c]},(k,x)=>of(k)?.choices.find(y=>y.value===x)?.label||'Unavailable',k=>of(k)?.label||k)).join(tree?.match==='any'?' or ':' · ');}
/** What a filter says in a few words: the quick ones, then the rest. */
export function filterWords(store:ViewStore<any>,fields:ConditionField[],group?:GroupWords):string{
  const v=store.view as WbView;
  const quick=v.layout in {ladder:1,table:1,week:1}?(v as RulesView).quick.map(q=>QUICK_RULES.find(x=>x.key===q)!.name):(v as ScheduleView).status.map(s=>STATUS_FILTERS.find(x=>x.key===s)!.name);
  return [...quick,treeWords(v.filter,fields,group)].filter(Boolean).join(', ');}
/** The weekdays a view leaves out, and the hours it is cut to, in words. */
export const daysHidden=(v:ScheduleView)=>v.weekdays?weekOrder().filter(d=>!v.weekdays!.includes(d)).map(d=>WEEKDAYS[d].slice(0,3)).join(', '):'';
export const QUICK_RULES:readonly {key:RulesView['quick'][number];name:string;icon:WbIcon}[]=[{key:'safety',name:'Safety',icon:'lock'},{key:'advisory',name:'Advisory and targets',icon:'target'},{key:'waiting',name:'Waiting for approval',icon:'hourglass'},{key:'recent',name:'Recently changed',icon:'history'}];
const SORT_NAMES:Record<string,string>={time:'Time',service:'Service',type:'Duty type',location:'Location',trouble:'Needs fixing',filled:'Places filled',name:'Name',rank:'Rank',duties:'Duties',hours:'Hours',code:'Short code',people:'People',reach:'People reached',lines:'Lines',attention:'To settle',own:'Own order',
  where:'Lines by where',measure:'Lines by measure',period:'Lines by period',numbers:'Lines by numbers',days:'Lines by days',valid:'Lines by valid'};
export const sortName=(key:string)=>SORT_NAMES[key]||key;

/** Saves what is on screen as a new view, under a name the person gives. */
export const saveAs=(store:ViewStore<any>)=>formDialog('New view','',form=>{const name=field('View name','text','',{required:true,maxLength:160});form.append(name.wrap);
  const shared=store.canShare?check('Everyone can see it',false):null;if(shared)form.append(shared.wrap);return ()=>store.saveAs(name.input.value.trim(),!!shared?.input.checked);},'Save view');
export const copyLink=async(store:ViewStore<any>)=>{try{await navigator.clipboard.writeText(store.link());notify('Link to this view copied.');}catch{notify('Could not copy the link. Your browser does not allow it here.','warning');}};
/** What a page gives its settings, beside what the toolbar needs. Everything is read when drawn. */
export interface SettingsHost extends ToolsHost{
  /** The groups the view may order or hide (the Schedule's come from `dims`). */groups?:()=>{key:string;name:string;icon:WbIcon|null;hue?:string;count:number}[];
  dims?:()=>Dims;sessions?:()=>Row[];
  /** The label the view uses while it has none of its own, a person's name written with a label, and one part of it. */
  label?:{now:()=>PersonLabel;preview:(label:PersonLabel)=>string;part:(part:LabelPart,label:PersonLabel)=>string};
  /** Person tags, for Colour by tag. */tags?:()=>Row[];
  totals?:{choices:()=>Choice[];name:(key:string)=>string;hint:(key:string)=>string};
  /** Monday 0 … Sunday 6. */weekStart?:number;
  /** Whether this page and person can draw a detail. */supports?:(key:PropKey)=>boolean;
  /** Which draft, whose duties: what only the page knows about layers, above the view's own. */layers?:(body:HTMLElement)=>void;
  /** The columns of a List or Table. */columns?:()=>{key:string;label:string}[];
  /** What Rules may be sorted by. */sorts?:readonly string[]}
const isNode=(x:Child):x is HTMLElement=>x instanceof HTMLElement;
type Panel={page:string;/** Reached from another page of the settings, so Escape goes back to it. */inside:boolean;/** What opened the settings: it has the keyboard again when they close. */opener:Opener|null;listeners:Set<()=>void>;draw:()=>void};
const panels=new WeakMap<ViewStore<any>,Panel>();
const panelOf=(store:ViewStore<any>):Panel=>{let p=panels.get(store);if(!p)panels.set(store,p={page:'',inside:false,opener:null,listeners:new Set(),draw:()=>{}});return p;};
/** The settings page that is open ('' none). */
export const settingsPage=(store:ViewStore<any>)=>panelOf(store).page;
/** Opens a page of the settings; '' closes them. */
export function openSettings(store:ViewStore<any>,page='main',inside=false){const p=panelOf(store);if(p.page===page)return;if(!p.page)p.opener=openerOf(document.activeElement as HTMLElement|null);p.inside=inside;p.page=page;p.draw();for(const f of [...p.listeners])f();}
export const onSettings=(store:ViewStore<any>,f:()=>void)=>{const p=panelOf(store);p.listeners.add(f);return ()=>void p.listeners.delete(f);};

const TITLES:Record<string,string>={main:'View settings',axes:'Rows and columns',days:'Days',filter:'Filter',group:'Group',sort:'Sort',details:'Details',names:'Names',heads:'Headings',colour:'Colour',icons:'Icons and colours',size:'Size',bench:'People panel',layers:'Leave, wishes, drafts',teams:'Supervision teams',totals:'Totals for each person',columns:'Columns',nav:'Side list'};
const UP:Record<string,string>={names:'details',heads:'details',teams:'details',icons:'colour'};
const DENSITY:readonly [Density,string][]=[['compact','Small'],['cosy','Normal'],['roomy','Large']];
const BENCH:Record<ScheduleView['bench']['on'],string>={always:'Always',auto:'When fixing',off:'Off'};
/** What a layout's items are, for what they can say (schedule_item.ts ITEM_DRAWS). */
/** The view's properties as the new look draws them: supervision teams joined until the view says otherwise. */
export const propsOf=(saved:ScheduleView['props'],surface:ItemSurface)=>propertiesOf(saved,surface).map(p=>p.key==='supervisor'&&!saved?.some(x=>x.key==='supervisor')?{...p,form:'box' as const}:p);
export const surfaceOf=(v:ScheduleView):ItemSurface=>v.layout==='people'||v.cells==='codes'?'chip':v.layout==='month'?'pill':v.layout==='hours'?'bar':v.layout==='list'||v.layout==='coverage'?'agenda':'card';
const PROP_ICONS:Record<PropKey,WbIcon>={label:'user',time:'clock',lead:'crown',overtime:'clock-plus',supervisor:'network',open:'plus',rule:'info',code:'type',location:'map-pin',duty:'tag',service:'service',hours:'hourglass',places:'percent',tags:'hash',people:'users',leave:'palmtree'};
const SORT_WAYS:Record<string,[string,string]>={time:['Early','Late'],trouble:['First','Last'],filled:['Low','High'],duties:['Few','Many'],hours:['Few','Many'],people:['Few','Many'],lines:['Few','Many'],reach:['Few','Many'],attention:['Few','Many'],rank:['Own order','Reversed']};
const moveTo=<T>(list:readonly T[],keys:readonly string[],key:(x:T)=>string)=>keys.map(k=>list.find(x=>key(x)===k)!).filter(Boolean);

/** The panel. The page places it over its view; it is hidden until a page of it is opened. */
export function settingsPanel(store:ViewStore<any>,host:SettingsHost):HTMLElement{
  const panel=panelOf(store),root=el('aside',{class:'wb-panel',role:'dialog','aria-label':'View settings',tabindex:'-1'}),body=el('div',{class:'wb-panel-body'}),head=el('div',{class:'wb-panel-head'}),foot=el('div',{class:'wb-panel-foot'});
  let picking='',quiet=false,shown='';
  const S=()=>store.view as ScheduleView,R=()=>store.view as RulesView,schedule=store.page==='schedule';
  const go=(page:string)=>{picking='';openSettings(store,page,page!=='main');};
  const setS=(edit:(v:ScheduleView)=>void)=>store.change(edit as (v:any)=>void),setR=(edit:(v:RulesView)=>void)=>store.change(edit as (v:any)=>void);
  /** A change whose control already shows it: the panel is not drawn again under the pointer or the text being typed. */
  const quietly=(edit:(v:any)=>void)=>{quiet=true;try{store.change(edit);}finally{quiet=false;}foots();};

  // ---- parts several pages share
  const people=()=>S().layout!=='list'&&S().rows!=='none'&&S().rows!=='duty'&&wbDim(S().rows as WbDim).person;
  const grid=()=>S().layout==='grid'||S().layout==='people'||S().layout==='coverage';
  const dimChoices=(slot:'rows'|'columns'|'group'|'then'):Choice[]=>{const v=S(),taken=takenBy(v,slot),cover=v.layout==='coverage';
    const where=(k:string)=>v.rows===k?'already the rows':v.columns===k?'already the columns':v.group===k?'already the group':'already Then by';
    // A layout without rows and columns of its own never holds a choice back for them.
    const held=(k:string)=>grid()?taken(k):(slot==='group'?v.then:slot==='then'?v.group:'')===k;
    return WB_DIMS.filter(d=>(host.planner||!d.person)&&(!cover||!d.person)&&(d.key!=='duty'||slot==='rows')&&(d.key!=='date'||slot!=='columns')&&(d.key!=='status'||host.planner))
      .map(d=>({value:d.key,label:slot==='rows'||slot==='columns'?d.many:d.label,...(held(d.key)?{disabled:true,hint:where(d.key)}:{})}));};
  const axis=(slot:'rows'|'columns'|'group'|'then',label:string)=>selectRow(label,[...(slot==='columns'?TIME_AXES.map(([value,l])=>({value,label:l})):slot==='rows'&&S().layout==='people'?[]:[{value:'none',label:'None'}]),...dimChoices(slot)],S()[slot],k=>setS(v=>setAxis(v,slot,k)));
  const axesRows=():Child[]=>[...(grid()?[el('div',{class:'wb-axes'},axis('rows','Rows'),wbIconButton('Swap rows and columns','arrow-left-right',()=>setS(swapAxes),{cls:'small'}),axis('columns','Columns'))]:[]),
    ...(S().layout==='month'||S().layout==='year'?[]:[el('div',{class:'wb-axes'},axis('group','Group by'),el('span',{}),S().group==='none'?selectRow('Then by',[{value:'none',label:'None'}],'none',()=>{}):axis('then','Then by'))])];
  /** Month's rows are today's: they name or count, without codes. */
  const cells=():Child=>{const month=S().layout==='month'&&(S().monthShow==='names'||S().monthShow==='rows'),coded=!month||S().monthShow==='names';
    return grid()&&S().layout!=='coverage'||month?segmentRow<ScheduleView['cells']>('Cells show',[['names',people()?'Duties':'Names'],...(coded?[['codes','Codes']] as ['codes',string][]:[]),['counts','Counts']],
      coded||S().cells==='counts'?S().cells:'names',c=>setS(v=>{v.cells=c;if(c==='names'&&v.columns!=='day'&&TIME_AXES.some(([k])=>k===v.columns))v.columns='day';})):null;};
  const wide=()=>S().layout==='month'||S().layout==='year';
  const ranges=():Child=>chipChoice<string>('Period',RANGE_NAMES.map(([k,l])=>[k,l] as [string,string]),S().layout==='year'?'':S().range,k=>setS(v=>setRange(v,k as SchedRange)));
  const customDays=():Child=>S().range==='custom'&&!wide()?sliderRow('Days',{min:1,max:62,value:S().days},n=>quietly(v=>{v.days=n;})):null;
  const labelled=(text:string,...nodes:Child[])=>el('div',{class:'wb-pair'},el('span',{class:'wb-pair-name'},text),...nodes);
  const props=()=>propsOf(S().props,surfaceOf(S())),offered=(k:PropKey)=>k!=='label'&&ITEM_DRAWS[surfaceOf(S())].has(k)&&(host.supports?.(k)??true);
  /** How a team is drawn: under its supervisor, as one joined name, or the supervisor and how many. */
  const teamForms=()=>segmentRow<'tree'|'box'|'count'>('Supervision teams as',[['tree','List'],['box','Joined'],['count','Number']],S().teamRows===0?'count':props().find(p=>p.key==='supervisor')!.form as 'tree'|'box',f=>{
    const next=props().map(p=>p.key==='supervisor'&&f!=='count'?{...p,form:f}:p);setS(v=>{v.teamRows=f==='count'?0:v.teamRows||PLANNER_TEAM_ROWS_DEFAULT;v.props=canonical(next)===canonical(propsOf(null,surfaceOf(v)))?null:next;});});
  /** The list completed; when it says what the layout does by itself, the view names none. */
  const setProps=(next:ViewProperty[])=>setS(v=>{v.props=canonical(next)===canonical(propsOf(null,surfaceOf(v)))?null:next;});
  const toggleProp=(k:PropKey,on:boolean)=>setProps(props().map(p=>p.key===k?{...p,on}:p));
  const label=()=>S().label||host.label?.now()||{parts:['short'],separator:'dot',honorific:'dr'} as PersonLabel;
  const nameParts=(Object.entries(LABEL_PART_DEFINITIONS) as [LabelPart,{label:string;role:string}][]).filter(([,d])=>d.role==='name');
  const headCount=()=>[...Object.values(S().head),...Object.values(S().rowHead)].filter(Boolean).length;
  const filterPart=(keep:string,get:()=>Conditions|null,set:(v:any,next:Conditions|null)=>void)=>{const b=conditionBuilder(host.fields(),get(),{context:'filter',startEmpty:true,...host.builder,keep:`wb-${store.page}-${keep}`});b.root.classList.add('wb-filter');
    b.root.addEventListener('change',()=>quietly(v=>set(v,b.read())));return b.root;};
  const reorder=(keys:string[])=>store.change((v:any)=>{v.ownOrder=keys;if('groupOrder' in v)v.groupOrder='own';});
  const groupRows=()=>{const v=store.view,d=host.dims?.(),sessions=host.sessions?.()||[],counts=new Map<string,number>();
    let list=host.groups?.()||[];
    if(schedule&&d&&v.group!=='none'){for(const s of sessions)for(const k of d.sessionKeys(v.group,s))counts.set(k,(counts.get(k)||0)+1);
      list=d.ordered(v.group,d.all(v.group,sessions),k=>sessions.filter(s=>d.sessionKeys(v.group,s).includes(k))).map(k=>({key:k,name:d.name(v.group,k),icon:d.icon(v.group,k),hue:d.hue(v.group,k),count:counts.get(k)||0}));}
    if(!list.length)return [];
    const hidden:string[]=v.hiddenGroups;
    return [groupHead('Groups',wbButton(hidden.length?'Show all':'Hide all',null,()=>store.change((x:any)=>{x.hiddenGroups=hidden.length?[]:list.map(g=>g.key);}),{kind:'link'})),
      dragList('Groups',list.map(g=>({key:g.key,name:g.name,off:hidden.includes(g.key),row:[g.icon?valueMark(g.icon,g.hue||'slate'):g.hue?valueMark(null,g.hue):null,el('span',{class:'wb-order-name truncate'},g.name),el('small',{},String(g.count)),
        eyeButton(g.name,!hidden.includes(g.key),on=>store.change((x:any)=>{x.hiddenGroups=on?x.hiddenGroups.filter((k:string)=>k!==g.key):[...x.hiddenGroups,g.key];}))]})),reorder)];};
  const sortPage=(b:HTMLElement,keys:readonly string[])=>{const v=store.view,used:{key:string;dir:'asc'|'desc'}[]=v.sort,set=(next:typeof used)=>store.change((x:any)=>{x.sort=next;});
    if(used.length)b.append(dragList('Sort',used.map((s,i)=>({key:s.key,name:sortName(s.key),row:[el('span',{class:'wb-order-name'},sortName(s.key)),segmentRow<'asc'|'desc'>(`${sortName(s.key)}: direction`,(SORT_WAYS[s.key]||['A–Z','Z–A']).map((w,j)=>[j?'desc':'asc',w] as ['asc'|'desc',string]),s.dir,dir=>set(used.map((x,j)=>j===i?{...x,dir}:x))),wbIconButton(`Remove ${sortName(s.key)}`,'x',()=>set(used.filter(x=>x!==s)),{size:14,cls:'small'})]})),keys=>set(moveTo(used,keys,x=>x.key))));
    const left=keys.filter(k=>!used.some(s=>s.key===k));if(!left.length)return;
    b.append(groupHead(used.length?'Then by':'Sort by'),...left.map(k=>{const r=el('button',{type:'button',class:'wb-row','data-focus-key':'wb:sort:'+k},wbIcon('plus',14),el('span',{class:'wb-row-name'},sortName(k)));r.addEventListener('click',()=>set([...used,{key:k,dir:k==='hours'||k==='duties'?'desc':'asc'}]));return r;}));};
  const columnsPage=(b:HTMLElement)=>{const c=store.view.columnsShown,all=host.columns?.()||[],place=new Map<string,number>(c.order.map((k:string,i:number)=>[k,i])),list=all.map((x,i)=>({x,at:place.get(x.key)??1e3+i})).sort((a,b)=>a.at-b.at).map(x=>x.x),set=(part:object)=>store.change((v:any)=>{v.columnsShown={...v.columnsShown,...part};});
    b.append(dragList('Columns',list.map(x=>({key:x.key,name:x.label,off:c.hidden.includes(x.key),row:[el('span',{class:'wb-order-name'},x.label),eyeButton(x.label,!c.hidden.includes(x.key),on=>set({hidden:on?c.hidden.filter((k:string)=>k!==x.key):[...c.hidden,x.key]}))]})),order=>set({order})),
      toggleRow('Wrap long rows','text-wrap',all.length>0&&all.every(x=>c.wrap.includes(x.key)),on=>set({wrap:on?all.map(x=>x.key):[]})),...(c.widths&&Object.keys(c.widths).length?[wbButton('Reset column widths','rotate-ccw',()=>set({widths:undefined}),{kind:'link'})]:[]));};

  // ---- the pages
  const SCHEDULE:Record<string,(b:HTMLElement)=>void>={
    main(b){const v=S(),l=label(),chosen=l.parts.find(p=>nameParts.some(([k])=>k===p))||'';
      const teams=props().find(p=>p.key==='supervisor'),bench=v.layout==='grid'&&v.columns==='day'&&host.planner;
      b.append(tiles('Layout',layoutsFor('schedule',host.planner) as {key:ScheduleView['layout'];label:string;icon:WbIcon;tip:string}[],v.layout,k=>setS(x=>setLayout(x,k)),{cls:'eight'}),
        labelled('Period',ranges(),wbIconButton('Weekdays, week start and hours','sliders-horizontal',()=>go('days'),{size:14,cls:'small'})),...[customDays()].filter(isNode),...axesRows().filter(isNode),(cells()?labelled('Cells',cells()):''),
        ...(v.layout==='month'?[labelled('Days show',segmentRow<ScheduleView['monthShow']>('Each day shows',[['names','Names'],['diff','What differs'],['marks','Icons'],['rows','Rows']],v.monthShow,k=>setS(x=>{x.monthShow=k;})))]:[]),
        ...(v.layout==='year'&&host.planner?[labelled('Days show',segmentRow<ScheduleView['yearShow']>('Each day shows',[['fix','To fix'],['fill','Filled'],['away','Away']],v.yearShow,k=>setS(x=>{x.yearShow=k;})))]:[]),
        el('hr',{}),...(host.label?[labelled('Names',selectRow('How names are written',[...nameParts.map(([value,d])=>({value,label:d.label})),...(chosen?[]:[{value:'',label:'No name'}])],chosen,k=>setS(x=>{const now=label();x.label={...now,parts:chosen?now.parts.map(p=>p===chosen?k as LabelPart:p):[k as LabelPart,...now.parts]};}),{hideLabel:true}),el('span',{class:'wb-sample truncate'},host.label.preview(l)),wbIconButton('Rank, codes and what else a name says','sliders-horizontal',()=>go('names'),{size:14,cls:'small'}))]:[]),
        labelled('Rank',segmentRow<ScheduleView['rankMark']>('Rank mark',[['none','Off'],['letter','Letter'],['icon','Icon']],v.rankMark,k=>setS(x=>{x.rankMark=k;}))),
        labelled('Show',el('div',{class:'wb-chips'},...props().filter(p=>offered(p.key)).map(p=>chipToggle(PROPERTY_NAMES[p.key].replace(/ \(.*\)$/,''),!!p.on,on=>toggleProp(p.key,on),{icon:PROP_ICONS[p.key]}))),wbIconButton('Order and style','sliders-horizontal',()=>go('details'),{size:14,cls:'small'})),el('hr',{}),
        labelled('Colour',colourChips(),wbIconButton('Icons, colours and colour rules','sliders-horizontal',()=>go('colour'),{size:14,cls:'small'})),
        labelled('Size',segmentRow<Density>('Size',DENSITY,v.size.density,k=>setS(x=>{x.size.density=k;})),wbIconButton('Text, columns and rows','sliders-horizontal',()=>go('size'),{size:14,cls:'small'})),el('hr',{}),
        ...(host.planner||host.fields().length?[settingsRow('Filter','filter',filterWords(store,host.fields(),host.groupWords),()=>go('filter'))]:[]),settingsRow('Sort','arrow-up-down',v.sort.map(s=>sortName(s.key)).join(', '),()=>go('sort')),
        ...(wide()?[]:[settingsRow('Groups','layers',v.group==='none'?'None':({all:'All open',trouble:'Trouble open',none:'All closed'} as const)[v.open],()=>go('group'))]),settingsRow('Headings','rows-3',`${headCount()} shown`,()=>go('heads')),
        ...(teams&&offered('supervisor')?[settingsRow('Supervision teams','network',!teams.on?'Off':v.teamRows===0?'Number':teams.form==='box'?'Joined':'List',()=>go('teams'))]:[]),...(host.totals&&people()?[settingsRow('Totals for each person','gauge',`${totalsOf(v.totals).filter(t=>t.on!==false).length} shown`,()=>go('totals'))]:[]),
        ...(v.layout==='list'&&host.columns?[settingsRow('Columns','columns-3',v.columnsShown.hidden.length?`${v.columnsShown.hidden.length} hidden`:'',()=>go('columns'))]:[]),
        ...(bench?[settingsRow('People panel','panel-bottom',v.bench.on==='always'?v.bench.pos==='bottom'?'Below':'Right':BENCH[v.bench.on],()=>go('bench'))]:[]),
        settingsRow('Leave, wishes, drafts','square-stack',[v.layers.leave?'Leave':'',v.layers.wishes?'Wishes':'',v.layers.rotations?'Rotations':'',v.layers.mine?'My duties':''].filter(Boolean).join(', '),()=>go('layers')));},
    axes(b){b.append(...[...axesRows(),cells()].filter(isNode));},
    days(b){const v=S(),start=v.weekStart??host.weekStart??weekOrder()[0],on=v.weekdays||[0,1,2,3,4,5,6];
      b.append(...[ranges(),customDays()].filter(isNode),groupHead('Weekdays',v.weekdays?wbButton('Every day',null,()=>setS(x=>{x.weekdays=null;}),{kind:'link'}):null),
        el('div',{class:'wb-days',role:'group','aria-label':'Weekdays shown'},...Array.from({length:7},(_,i)=>(start+i)%7).map(d=>{const c=chipToggle(WEEKDAYS[d].slice(0,3),on.includes(d),yes=>setS(x=>{const next=yes?[...on,d]:on.filter(y=>y!==d);x.weekdays=next.length===7?null:next.sort();}),{why:on.length===1&&on.includes(d)?'At least one day stays.':''});c.setAttribute('aria-label',WEEKDAYS[d]);return c;})),
        selectRow('Week starts on',[{value:'',label:`As the department (${WEEKDAYS[host.weekStart??weekOrder()[0]]})`},...WEEKDAYS.map((label,i)=>({value:String(i),label}))],v.weekStart===null?'':String(v.weekStart),k=>setS(x=>{x.weekStart=k===''?null:Number(k);})),
        groupHead('Hours, in a day',v.window?wbButton('Whole day',null,()=>setS(x=>{x.window=null;}),{kind:'link'}):null),hours(),toggleRow('Shade weekends','square',v.shadeWeekends,yes=>setS(x=>{x.shadeWeekends=yes;})));},
    filter(b){const v=S();
      if(host.planner)b.append(el('div',{class:'wb-chips'},...STATUS_FILTERS.map(s=>chipToggle(s.name,v.status.includes(s.key),on=>setS(x=>{x.status=on?[...x.status,s.key]:x.status.filter(k=>k!==s.key);if(x.status.length<2)x.statusMatch='any';}),{icon:s.icon,lead:null}))),
        ...(v.status.length>1?[segmentRow<'any'|'all'>('Match',[['any','Any of these'],['all','All of these']],v.statusMatch,k=>setS(x=>{x.statusMatch=k;}))]:[]));
      b.append(filterPart('filter',()=>S().filter,(x,next)=>{x.filter=next;}));
      if(personPicked(v))b.append(groupHead('Show'),segmentRow<ScheduleView['personDisplay']>('Show',Object.entries(PLANNER_PERSON_DISPLAYS) as [ScheduleView['personDisplay'],string][],v.personDisplay,k=>setS(x=>{x.personDisplay=k;})));
      b.append(result());},
    sort(b){sortPage(b,(people()?['name','rank','code','duties','hours']:['time','service','type','location','code','hours',...(S().layout==='list'?['people']:[]),...(host.planner?['trouble','filled']:[])]) as SortField[]);},
    group(b){const v=S();b.append(el('div',{class:'wb-axes'},axis('group','Group by'),wbIconButton('Swap Group by and Then by','arrow-left-right',()=>setS(x=>{if(x.then==='none')return;const {group,then,groupDir,thenDir}=x;Object.assign(x,{group:then,then:group,groupDir:thenDir,thenDir:groupDir,ownOrder:[],hiddenGroups:[],flipped:[]});}),{cls:'small',why:v.then==='none'?'Choose Then by first.':''}),v.group==='none'?el('span',{}):axis('then','Then by')));
      if(v.group==='none')return;
      b.append(groupHead('Order'),segmentRow<ScheduleView['groupOrder']>('Order',[['own','Own'],['az','By name'],...(host.planner?[['trouble','Trouble']] as ['trouble',string][]:[]),['most','Most']],v.groupOrder,k=>setS(x=>{x.groupOrder=k;})),
        ...(v.groupOrder==='az'||v.groupOrder==='own'&&!v.ownOrder.length?[segmentRow<'asc'|'desc'>(`${wbDim(v.group).label}: direction`,v.groupOrder==='az'?[['asc','A–Z'],['desc','Z–A']]:[['asc','In order'],['desc','Reversed']],v.groupDir,k=>setS(x=>{x.groupDir=k;}))]:[]),
        ...(v.then==='none'?[]:[groupHead(`${wbDim(v.then).many} inside`),segmentRow<'asc'|'desc'>(`${wbDim(v.then).label}: direction`,[['asc','In order'],['desc','Reversed']],v.thenDir,k=>setS(x=>{x.thenDir=k;}))]),
        groupHead('Open'),segmentRow<ScheduleView['open']>('Open',[['all','All'],...(host.planner?[['trouble','Trouble']] as ['trouble',string][]:[]),['none','None']],v.open,k=>setS(x=>{x.open=k;x.flipped=[];})),
        groupHead('Closed groups show'),segmentRow<ScheduleView['closed']>('Closed groups show',[['quiet','Trouble'],['marks','Icons'],['counts','Counts'],['off','Nothing']],v.closed,k=>setS(x=>{x.closed=k;})),
        toggleRow('Hide empty groups','eye-off',v.hideEmpty,on=>setS(x=>{x.hideEmpty=on;})),...groupRows());},
    details(b){const now=props(),list=now.filter(p=>offered(p.key)),rest=now.filter(p=>!offered(p.key));
      b.append(settingsRow('Names','type',label().parts.map(p=>LABEL_PART_DEFINITIONS[p].label).join(', '),()=>go('names')),settingsRow('Headings','rows-3',`${headCount()} shown`,()=>go('heads')),
        groupHead('On each duty',wbButton(list.some(p=>p.on)?'Hide all':'Show all',null,()=>{const on=!list.some(p=>p.on);setProps(now.map(p=>offered(p.key)?{...p,on}:p));},{kind:'link'})),
        dragList('Details',list.map(p=>{const name=PROPERTY_NAMES[p.key],forms=PROPERTY_FORMS[p.key];return {key:p.key as string,name,off:!p.on,row:[wbIcon(PROP_ICONS[p.key]),el('span',{class:'wb-order-name truncate'},name),
          p.on&&p.key==='supervisor'?surfaceOf(S())==='chip'?null:teamForms():p.on&&forms.length>1?segmentRow(`${name} as`,forms.map(f=>[f,FORM_NAMES[f]] as [string,string]),p.form!,f=>setProps(now.map(x=>x===p?{...x,form:f as ViewProperty['form']}:x))):null,eyeButton(name,!!p.on,on=>toggleProp(p.key,on))]};}),
          keys=>setProps([...now.filter(p=>p.key==='label'),...moveTo(list,keys,x=>x.key),...rest.filter(p=>p.key!=='label')])));},
    names(b){if(!host.label)return;labelBody(b,{value:label,preview:host.label.preview,part:host.label.part,set:(next,focus)=>{setS(v=>{v.label=next;});if(focus)body.querySelector<HTMLElement>(focus)?.focus();}});
      if(S().label)b.append(wbButton('As the department','rotate-ccw',()=>setS(v=>{v.label=null;}),{kind:'link'}));
      b.append(groupHead('Rank mark'),segmentRow<ScheduleView['rankMark']>('Rank mark',[['none','Off'],['letter','Letter'],['icon','Icon']],S().rankMark,k=>setS(x=>{x.rankMark=k;})));},
    heads(b){const v=S(),h=(k:keyof ScheduleView['head'],name:string,i:WbIcon)=>toggleRow(name,i,v.head[k],on=>setS(x=>{x.head[k]=on;})),r=(k:keyof ScheduleView['rowHead'],name:string,i:WbIcon)=>toggleRow(name,i,v.rowHead[k],on=>setS(x=>{x.rowHead[k]=on;}));
      b.append(groupHead('Days'),...(host.planner?[h('count','Places filled','percent'),h('trouble','To fix','triangle-alert'),h('away','People away','palmtree'),h('wish','Staff wishes','heart')]:[]),groupHead('Rows'),r('icon','Icon','sunrise'),r('time','Time','clock'),r('place','Location','map-pin'),
        ...(host.planner?[r('load','Workload marks','gauge'),toggleRow('Staffing numbers on groups','percent',v.staffing,on=>setS(x=>{x.staffing=on;}))]:[]),...(host.totals&&people()?[settingsRow('Totals for each person','gauge','',()=>go('totals'))]:[]));},
    colour(b){const v=S();b.append(colourChips());
      if(v.colour!=='none')b.append(settingsRow('Icons and colours','palette',wbDim(v.colour==='rank'||v.colour==='part'||v.colour==='service'||v.colour==='type'?v.colour:'type').label,()=>go('icons')));
      if(v.colour==='tag')tagOrder(b);
      b.append(groupHead('Colour when'),...v.colourRules.map((r,i)=>el('div',{class:'wb-rule'},el('div',{class:'wb-inline'},colourPicker(`Colour ${i+1}`,r.hue,h=>setS(x=>{x.colourRules[i].hue=h;})),wbIconButton('Remove this colour rule','x',()=>setS(x=>{x.colourRules.splice(i,1);}),{size:14,cls:'small'})),
          filterPart(`colour-${i}`,()=>S().colourRules[i]?.when||null,(x,next)=>{if(x.colourRules[i])x.colourRules[i].when=next||{match:'all',conditions:[]};}))),
        wbButton('Add a colour rule','plus',()=>setS(x=>{x.colourRules.push({hue:'violet',when:{match:'all',conditions:[]}});}),{kind:'link'}),el('p',{class:'wb-note'},'The first rule that fits colours a duty. Coral is kept for problems.'));},
    icons(b){const v=S(),d=host.dims?.();if(!d)return;const dims=(['type','service','location','rank','part'] as WbDim[]).filter(k=>host.planner||k!=='rank');if(!dims.includes(iconsFor))iconsFor=dims[0];
      b.append(selectRow('Icons and colours for',dims.map(k=>({value:k,label:wbDim(k).many})),iconsFor,k=>{iconsFor=k as WbDim;picking='';draw();}));
      const set=(k:string,part:{hue?:Hue;icon?:WbIcon}|null)=>setS(x=>{const own={...x.palette[iconsFor]};if(part)own[k]={...own[k],...part};else delete own[k];x.palette={...x.palette,[iconsFor]:own};if(!Object.keys(own).length)delete x.palette[iconsFor];});
      for(const k of d.all(iconsFor).filter(Boolean)){const name=d.name(iconsFor,k),mark=d.icon(iconsFor,k),open=picking===k,hue=d.hue(iconsFor,k);
        const change=el('button',{type:'button',class:`wb-ib boxed duty-${hue}`,'aria-label':`Change ${name}`,'data-tip':'Change','aria-expanded':String(open),'data-focus-key':'wb:value:'+k},wbIcon(mark||'dot'));change.addEventListener('click',()=>{picking=open?'':k;draw();});
        b.append(el('div',{class:'wb-order-row'},change,el('span',{class:'wb-order-name truncate'},name),v.palette[iconsFor]?.[k]?wbIconButton(`${name}: back to usual`,'rotate-ccw',()=>set(k,null),{size:14,cls:'small'}):null));
        if(open)b.append(el('div',{class:'wb-pick'},colourPicker(`Colour of ${name}`,hue,h=>set(k,{hue:h})),iconPicker(`Icon of ${name}`,mark,i=>set(k,{icon:i}))));}},
    size(b){const v=S();b.append(segmentRow<Density>('Size',DENSITY,v.size.density,k=>setS(x=>{x.size.density=k;x.size.text=null;})),sliderRow('Text',{min:10,max:18,step:.5,value:v.size.text,auto:'Automatic',unit:' px',from:{compact:11,cosy:12,roomy:14}[v.size.density]},n=>n===null?setS(x=>{x.size.text=null;}):quietly(x=>{x.size.text=n;})),
        ...(grid()?[sliderRow('Columns',{min:34,max:400,step:2,value:v.size.column,auto:'Fit the screen',unit:' px',from:150},n=>n===null?setS(x=>{x.size.column=null;}):quietly(x=>{x.size.column=n;})),sliderRow('Headings',{min:96,max:400,step:2,value:v.size.head,auto:'Automatic',unit:' px',from:190},n=>n===null?setS(x=>{x.size.head=null;}):quietly(x=>{x.size.head=n;})),
          groupHead('Rows'),segmentRow<'fit'|'same'>('Row height',[['fit','Fit names'],['same','One line']],v.size.row,k=>setS(x=>{x.size.row=k;}))]:[]),el('p',{class:'wb-note'},'You can also drag any edge on the schedule.'));},
    bench(b){const v=S(),k=v.bench,set=(part:Partial<ScheduleView['bench']>)=>setS(x=>{Object.assign(x.bench,part);});
      if(v.layout!=='grid'||v.columns!=='day'){b.append(el('p',{class:'wb-note'},'Shown in a grid with days as columns.'));return;}
      b.append(tiles<ScheduleView['bench']['on']>('People panel',[{key:'off',label:'Off',icon:'x'},{key:'auto',label:'When fixing',icon:'triangle-alert'},{key:'always',label:'Always',icon:'eye'}],k.on,on=>set({on}),{cls:'three'}));if(k.on==='off')return;
      b.append(groupHead('Where'),segmentRow<'bottom'|'right'>('Where',[['bottom','Below'],['right','Right']],k.pos,pos=>set({pos})),k.pos==='bottom'?sliderRow('Height',{min:18,max:78,value:k.height,unit:' %'},n=>quietly(x=>{x.bench.height=n;})):sliderRow('Width',{min:280,max:560,step:4,value:k.width,unit:' px'},n=>quietly(x=>{x.bench.width=n;})),
        groupHead('Who'),segmentRow<'all'|'can'>('Who',[['all','Everyone'],['can','Who can work']],k.show,show=>set({show})),groupHead('Group'),segmentRow<ScheduleView['bench']['group']>('Group people',[['none','None'],['rank','Rank'],['fit','Who fits']],k.group,group=>set({group})),
        groupHead('Order'),segmentRow<ScheduleView['bench']['sort']>('Order people',[['few','Fewest duties'],['name','Name'],['rank','Rank']],k.sort,sort=>set({sort})),toggleRow('Follow what is selected','target',k.follow,follow=>set({follow})));},
    layers(b){const v=S(),l=(k:'leave'|'wishes'|'rotations'|'mine',name:string,i:WbIcon)=>toggleRow(name,i,v.layers[k],on=>setS(x=>{x.layers[k]=on;}));
      host.layers?.(b);b.append(...(host.planner?[l('leave','Leave','palmtree'),l('wishes','Staff wishes','heart'),l('rotations','Rotations and protected time','repeat')]:[]),l('mine','Only my duties','user'),
        ...(host.planner?[groupHead('Second draft'),segmentRow<ScheduleView['layers']['mode']>('Second draft',[['edit','Off'],['side','Side by side'],['overlay','Overlay']],v.layers.mode,k=>setS(x=>{x.layers.mode=k;})),...(v.layers.mode==='edit'?[]:[toggleRow('Only what differs','git-compare',v.layers.onlyDiff,on=>setS(x=>{x.layers.onlyDiff=on;}))])]:[]));},
    teams(b){const v=S(),p=props().find(x=>x.key==='supervisor')!;
      b.append(toggleRow('Show supervision teams','network',!!p.on,on=>toggleProp('supervisor',on)));if(!p.on)return;
      if(surfaceOf(v)!=='chip')b.append(groupHead('Drawn as'),teamForms());if(v.teamRows===0)return;
      b.append(sliderRow('Trainees shown',{min:1,max:PLANNER_TEAM_ROWS_LIMIT,value:v.teamRows},n=>quietly(x=>{x.teamRows=n;})),el('p',{class:'wb-note'},'The rest are behind “+N”. Press it to see everyone.'));},
    totals(b){const t=host.totals;if(!t)return;const v=S();b.append(segmentRow<LoadForm>('Show as',LOAD_FORMS,v.totalForm,k=>setS(x=>{x.totalForm=k;})),...(v.totalForm==='bar'?[]:[segmentRow<LoadNumber>('Number',LOAD_NUMBERS,v.totalNumber,k=>setS(x=>{x.totalNumber=k;}))]),groupHead('Count'));
      const list=totalsOf(S().totals).filter(x=>t.name(x.key)),set=(next:PlannerTotal[])=>setS(v=>{v.totals=canonical(totalsOf(next))===canonical(totalsOf(null))?null:next;});
      b.append(dragList('Totals',list.map(x=>({key:x.key,name:t.name(x.key),off:x.on===false,row:[el('span',{class:'wb-order-name truncate'},t.name(x.key),t.hint(x.key)?el('small',{},t.hint(x.key)):null),eyeButton(t.name(x.key),x.on!==false,on=>set(list.map(y=>y===x?{...y,on}:y)))]})),keys=>set(moveTo(list,keys,x=>x.key))));
      const more=t.choices().filter(c=>!list.some(x=>x.key===c.value));
      if(more.length&&list.length<PLANNER_TOTALS_LIMIT)b.append(selectRow('Add a total',[{value:'',label:'Choose'},...more],'',k=>{if(k)set([...list,{key:k,on:true}]);}));},
    columns:columnsPage};
  let iconsFor:WbDim='type';
  const personPicked=(v:ScheduleView)=>v.searchOptions?.reference?.kind==='people'||!!splitFilter(v.filter).filters.person_ids?.length;
  const result=()=>{const {shown:n,of,noun}=host.counts(),on=!!filterWords(store,host.fields(),host.groupWords);
    return el('div',{class:'wb-inline wb-result'},el('span',{role:'status'},`${n} of ${of} ${of===1?noun[0]:noun[1]}`),on?wbButton('Clear all',null,()=>store.change((v:any)=>{v.filter=null;if('status' in v)v.status=[];else v.quick=[];}),{kind:'link'}):null);};
  const colourChips=()=>{const v=S(),d=host.dims?.(),by:readonly ScheduleView['colour'][]=['type','service','part',...(host.planner?['rank','person',...(host.tags?.().length?['tag']:[])]:[])  as ScheduleView['colour'][],'none'];
    const onlyPeople='Only where each item is one person’s duty.',each=surfaceOf(v)!=='bar'&&surfaceOf(v)!=='agenda';
    return chipChoice<ScheduleView['colour']>('Colour by',by.map(k=>{if(k==='none')return [k,'Only trouble',wbIcon('triangle-alert',14)];
      const held=(k==='rank'||k==='person'||k==='tag')&&!each?onlyPeople:'',three=k==='tag'?(host.tags?.()||[]).slice(0,3).map(t=>colourOf(t)):(d?.all(k).filter(Boolean).slice(0,3)||[]).map(x=>d!.hue(k,x));
      return [k,wbDim(k).label,el('i',{class:'wb-swatches','aria-hidden':'true'},...three.map(h=>el('i',{class:'duty-'+h}))),held];}),v.colour,k=>setS(x=>{x.colour=k;}));};
  const tagOrder=(b:HTMLElement)=>{const v=S(),all=host.tags?.()||[],by=new Map(all.map(t=>[t.id,t])),chosen=v.colourTags,rest=all.filter(t=>t.active!==false&&!chosen.includes(t.id)),set=(ids:string[])=>setS(x=>{x.colourTags=ids;});
    const row=(id:string)=>{const t=by.get(id),name=t?'#'+t.name:'Removed tag',on=chosen.includes(id);return {key:id,name,off:!on,fixed:!on,row:[valueMark(null,t?colourOf(t):'slate'),el('span',{class:'wb-order-name truncate'},name),eyeButton(name,on,yes=>set(yes?[...chosen,id]:chosen.filter(x=>x!==id)),!on&&chosen.length>=PLANNER_COLOUR_TAG_LIMIT?`At most ${PLANNER_COLOUR_TAG_LIMIT} tags.`:'')]};};
    b.append(groupHead('The first tag a person has gives the colour'),dragList('Tags',[...chosen,...rest.map(t=>t.id)].map(row),keys=>set(keys.filter(k=>chosen.includes(k)))));};
  const hours=()=>{const w=S().window,box=(label:string,value:string,key:string)=>timeInput(el('input',{class:'wb-select','aria-label':label,value,'data-focus-key':'wb:'+key}));
    const from=box('From',w?.start||'','from'),to=box('To',w&&w.end!=='24:00'?w.end:'','to');from.placeholder='00:00';to.placeholder='24:00';
    // Left empty, a side is the day's own start or end.
    const send=()=>{if(!from.checkValidity()||!to.checkValidity())return;const start=from.value||'00:00',end=to.value||'24:00';
      if(end<=start){to.setCustomValidity('Enter a time after the start.');to.reportValidity();return;}
      setS(x=>{x.window=from.value||to.value?{start,end}:null;});};
    from.addEventListener('change',send);to.addEventListener('change',send);return el('div',{class:'wb-inline'},from,el('span',{},'to'),to);};
  const RULES:Record<string,(b:HTMLElement)=>void>={
    main(b){const v=R();b.append(tiles('Layout',RULES_LAYOUTS as {key:RulesView['layout'];label:string;icon:WbIcon;tip:string}[],v.layout,k=>setR(x=>{x.layout=k;}),{cls:'three'}),labelled('Size',segmentRow<Density>('Size',DENSITY,v.size.density,k=>setR(x=>{x.size.density=k;})),wbIconButton('Text and widths','sliders-horizontal',()=>go('size'),{size:14,cls:'small'})),el('hr',{}),
      settingsRow('Filter','filter',filterWords(store,host.fields(),host.groupWords),()=>go('filter')),settingsRow('Group','layers',rulesGroupName(v)||'None',()=>go('group')),...(v.mode!=='rules'?[]:[settingsRow('Sort','arrow-up-down',v.sort.map(s=>sortName(s.key)).join(', '),()=>go('sort'))]),el('hr',{}),
      settingsRow('Details','eye',`${Object.values(v.show).filter(Boolean).length} shown`,()=>go('details')),...(v.layout==='ladder'?[settingsRow('Side list','list','',()=>go('nav'))]:[]),...(v.layout==='table'&&host.columns?[settingsRow('Columns','columns-3',v.columnsShown.hidden.length?`${v.columnsShown.hidden.length} hidden`:'',()=>go('columns'))]:[]),
      ...(v.layout==='week'?[]:[toggleRow('Which rule applies?','user-check',v.side.on,on=>setR(x=>{x.side.on=on;}))]));},
    filter(b){const v=R();b.append(el('div',{class:'wb-chips'},...QUICK_RULES.map(q=>chipToggle(q.name,v.quick.includes(q.key),on=>setR(x=>{x.quick=on?[...x.quick,q.key]:x.quick.filter(k=>k!==q.key);}),{icon:q.icon}))),filterPart('filter',()=>R().filter,(x,next)=>{x.filter=next;}),result());},
    group(b){const settle=R().mode!=='rules';b.append(settle?chipChoice<string>('Group by',[['issue','Issue'],['none','None']],R().group==='none'?'none':'issue',k=>setR(x=>{x.group=k==='none'?'none':'topic';x.ownOrder=[];x.hiddenGroups=[];x.shut=[];})):chipChoice<RulesView['group']>('Group by',[['topic','Topic'],['family','Family'],['strength','Strength'],['state','State'],['none','None']],R().group,k=>setR(x=>{x.group=k;x.ownOrder=[];x.hiddenGroups=[];x.shut=[];})),...(R().group==='none'?[]:groupRows()));},
    sort(b){sortPage(b,host.sorts||['name','lines','reach','attention']);},
    details(b){const v=R();for(const [k,name,i] of [['reach','People reached','users'],['strength','Strength','shield-check'],['when','Days and dates','calendar'],['where','Clinics and places','map-pin'],['replaces','Number it replaces','undo-2'],['note','Note','pencil'],['question','The question it answers','info']] as [keyof RulesView['show'],string,WbIcon][])b.append(toggleRow(name,i,v.show[k],on=>setR(x=>{x.show[k]=on;})));},
    nav(b){const v=R();b.append(sliderRow('Width',{min:56,max:340,step:2,value:v.nav.width,unit:' px'},n=>quietly(x=>{x.nav.width=n;})),toggleRow('Icons','layout-grid',v.nav.icon,on=>setR(x=>{x.nav.icon=on;})),toggleRow('Number of lines','hash',v.nav.count,on=>setR(x=>{x.nav.count=on;})),toggleRow('To settle','triangle-alert',v.nav.warn,on=>setR(x=>{x.nav.warn=on;})),el('p',{class:'wb-note'},'Make it narrow to keep only the icons.'));},
    size(b){const v=R();b.append(segmentRow<Density>('Size',DENSITY,v.size.density,k=>setR(x=>{x.size.density=k;x.size.text=null;})),sliderRow('Text',{min:11,max:18,step:.5,value:v.size.text,auto:'Automatic',unit:' px',from:13},n=>n===null?setR(x=>{x.size.text=null;}):quietly(x=>{x.size.text=n;})),
      ...(v.layout==='ladder'?[sliderRow('Side list',{min:56,max:340,step:2,value:v.nav.width,unit:' px'},n=>quietly(x=>{x.nav.width=n;}))]:[]),...(v.side.on&&v.layout!=='week'?[sliderRow('Right panel',{min:270,max:520,step:2,value:v.side.width,unit:' px'},n=>quietly(x=>{x.side.width=n;}))]:[]));},
    columns:columnsPage};
  const PAGES=schedule?SCHEDULE:RULES;

  // ---- drawing
  function foots(){const m=store.meta;body.querySelector('.wb-result')?.replaceWith(result());foot.replaceChildren(...(store.dirty?[...(m.gone?[]:[wbButton('Undo changes',null,()=>store.discard())]),el('span',{class:'grow'}),wbButton('Save as new',null,()=>saveAs(store)),...(m.canEdit&&!m.changed&&!m.locked?[wbButton(m.scope==='department'&&!m.builtin&&!m.gone?'Save for everyone':'Save',null,()=>store.save(),{kind:'primary'})]:[])]
    :[wbIconButton('Copy link to this view','link',()=>copyLink(store)),wbIconButton('Duplicate view','copy',()=>store.duplicate()),wbIconButton('Back to how it came','history',()=>store.restore()),el('span',{class:'grow'}),el('small',{class:'wb-saved'},wbIcon('check',14),'Saved')]));}
  function draw(){const page=panel.page;root.hidden=!page;if(!page){shown='';return;}
    const known=PAGES[page]?page:'main',m=store.meta,top=known===shown?body.scrollTop:0,fresh=shown===''||known!==shown,had=root.contains(document.activeElement);shown=known;
    keepFocus(root,()=>{
      root.setAttribute('aria-label',TITLES[known]);
      const back=known==='main'?null:wbIconButton('Back','chevron-left',()=>go(UP[known]||'main'),{cls:'small'});
      head.replaceChildren(...[back,el('h2',{},TITLES[known]),el('span',{class:'grow'}),wbIconButton('Close','x',close,{cls:'small'})].filter(isNode));
      const inner=el('div',{class:'wb-page','data-settings':known});
      if(known==='main')inner.append(nameRow());
      PAGES[known](inner);
      // A locked view is shown as it is; one press lets it be changed.
      const lock:Child=m.locked?el('div',{class:'wb-locked'},wbIcon('lock',14),el('span',{},'This view is locked.'),wbButton('Unlock',null,()=>store.lock(false))):null;
      if(m.locked)inner.inert=true;
      body.replaceChildren(...[lock,inner].filter(isNode));foots();});
    body.scrollTop=top;
    if(had&&!fresh&&!root.contains(document.activeElement))root.focus({preventScroll:true});
    if(fresh&&!root.contains(document.activeElement))(body.querySelector<HTMLElement>('button:not([aria-disabled]),select,input')||root).focus({preventScroll:true});}
  function nameRow(){const m=store.meta,name=el('input',{type:'text',value:m.name,maxlength:160,'aria-label':'View name',disabled:!m.builtin&&!m.canEdit||!!m.gone,'data-focus-key':'wb:name'}) as HTMLInputElement;
    name.addEventListener('change',()=>{if(name.value.trim())attempt(()=>store.rename(name.value));else name.value=m.name;});
    const row=el('div',{class:'wb-name'},wbIconButton('Change icon',isWbIcon(m.icon)?m.icon:'layout-grid',()=>{picking=picking==='view'?'':'view';draw();},{cls:'boxed',size:18,attrs:{'aria-expanded':String(picking==='view')}}),name);
    return picking==='view'?el('div',{},row,iconPicker('Icon',m.icon,i=>{picking='';attempt(()=>store.setIcon(i));})):row;}
  function close(){go('');returnFocus(panel.opener);}
  root.append(head,body,foot);
  root.addEventListener('keydown',e=>{if(e.key!=='Escape'||e.defaultPrevented)return;e.stopPropagation();if(panel.inside)go(UP[panel.page]||'main');else close();});
  panel.draw=draw;
  untilLeft(root,store.on(()=>{if(!quiet&&panel.page)draw();}));
  draw();return root;
}
