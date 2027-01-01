/** An export's own layout as plain data: a grid of any rows by any columns, people with a bar per duty, or a list
 *  (PrintSettings.layout). It reads the sessions the Schedule already drew (schedule_print.ts PrintData), so it holds
 *  nothing the reader cannot see, and one result feeds the preview, print, PNG and HTML (export_render.ts) and the CSV.
 *  Every session in range is drawn or counted in `hidden`, never lost. */
import {collator,plural,toLocal,WEEKDAYS} from './dom.js';
import {bucketsOf,byValue} from './schedule_axes.js';
import {ABSENT_WORD,ROLE_GAP_WORDS,UNCOUNTED,staffingTally,type RoleGap} from './planner_logic.js';
import {teamGroups} from './planner_teams.js';
import {fullNameOf,paperLabels,shortCode} from './person_label.js';
import {PLANNER_TIME_AXES,PRINT_CALENDAR_AXES,PRINT_COLOUR_LABELS,PRINT_COVERAGE_KEYS,PRINT_DIMENSIONS,PRINT_SORT_LABELS,PRINT_TEAM_KEYS,VIEW_PROPERTIES,VIEW_PROPERTY_DEFINITIONS,
  type PersonLabel,type PrintLayout,type ViewProperty} from './generated.js';
import type {PrintData,PrintParticipant,PrintSession} from './schedule_print.js';
import type {TimeAxis} from './schedule_dimensions.js';
import type {Row} from './types.js';

export type Layout=Required<Omit<PrintLayout,'title'|'properties'|'label'>>&{title:string|null;properties:ViewProperty[]|null;label:PersonLabel|null};
export type Axis=Layout['columns'];
export type PrintDim=Exclude<Layout['group_by'],'none'>;
export type FieldKey=ViewProperty['key'];

const TIME=new Set<string>(PLANNER_TIME_AXES.map(([k])=>k));
const DIMS=new Map<string,typeof PRINT_DIMENSIONS[number]>(PRINT_DIMENSIONS.map(d=>[d.key,d]));
export const isTimeAxis=(k:string):k is TimeAxis=>TIME.has(k);
export const isPersonDim=(k:string)=>!!DIMS.get(k)?.person;
/** An axis in words, as many ("Duty types", "Days") or as one of them ("Duty type"). */
export const axisName=(k:string,many=true):string=>{const d=DIMS.get(k);if(!d)return many||!isTimeAxis(k)?PLANNER_TIME_AXES.find(([t])=>t===k)?.[1]||'Duties':{day:'Day',week:'Week',weekday:'Weekday',month:'Month'}[k];
  return many?d.many[0].toUpperCase()+d.many.slice(1):d.label;};

// ---- What a layout may be ----
/** Whether rows and columns make a grid that says something (the contract's own rule, PrintLayout). */
export function axesFit(rows:string,columns:string):boolean{
  if(rows===columns)return false;
  if(rows==='none')return columns!=='type'&&columns!=='time';
  return !(isTimeAxis(rows)&&isTimeAxis(columns))||PRINT_CALENDAR_AXES.some(([a,b])=>a===rows&&b===columns||b===rows&&a===columns);
}
const BASE:Layout={kind:'grid',title:null,rows:'none',columns:'day',group_by:'none',cells:'cards',sort:'name',colour_by:'type',properties:null,label:null,coverage:true,closed:true,totals:true,compact:false,bars:'hour',overnight:true};
/** The sheets offered first, ready to use as they are; Customise changes any of them from there. */
export const LAYOUTS:{key:string;name:string;layout:Layout;person:boolean}[]=[
  {key:'services',name:'Services by day',layout:{...BASE,group_by:'service',sort:'time'},person:false},
  {key:'days',name:'Daily rota',layout:{...BASE,rows:'day',columns:'service',sort:'time',compact:true},person:false},
  {key:'calendar',name:'Calendar',layout:{...BASE,rows:'week',columns:'weekday',sort:'time',compact:true},person:false},
  {key:'people',name:'People by day',layout:{...BASE,compact:true,rows:'person',group_by:'rank'},person:true},
  {key:'bars',name:'Coverage bars',layout:{...BASE,kind:'bars',rows:'person',colour_by:'service'},person:true},
  {key:'totals',name:'Totals',layout:{...BASE,rows:'person',columns:'type',group_by:'rank',cells:'counts'},person:true},
  {key:'list',name:'List',layout:{...BASE,kind:'list',sort:'time'},person:false},
];
const FIELDS:FieldKey[]=['time','code','duty','service','location','people','lead','overtime','supervisor','tags','open','places','hours'];
const DEFAULTS:Record<'sessions'|'compact'|'person'|'personCompact'|'bars'|'counts'|'list',FieldKey[]>={
  sessions:['time','duty','people','lead','supervisor','open'],compact:['code','time','people','lead','supervisor','open'],person:['code','time','lead','supervisor','open'],personCompact:['code','time','lead','supervisor','open'],bars:['code','supervisor','open'],counts:['hours'],
  list:['time','duty','service','location','people','lead','supervisor','open']};
/** The fields this layout can say, in the order given (its own defaults until chosen): what the axes already say, and
 *  what a person's own row makes plain, is left out rather than said twice. `data`: as CSV, where a duty is no use
 *  without its times, which a page of bars draws. */
export function fieldsOf(l:Layout,data=false):{key:FieldKey;on:boolean}[]{
  const byPerson=l.rows==='person'||l.columns==='person',kind=l.kind==='bars'?'bars':l.kind==='list'?'list':l.cells==='counts'?'counts':byPerson?l.compact?'personCompact':'person':l.compact?'compact':'sessions';
  const said=new Set<string>([l.rows,l.kind==='grid'?l.columns:'',l.group_by]);
  // Bars say one kind of code: their coverage's letters, or the duty's where a group's heading says the coverage.
  const can=(k:FieldKey)=>kind==='counts'?k==='hours'&&l.rows==='person'
    :!(k==='duty'&&(said.has('type')||l.kind==='grid'&&l.rows==='none')||k==='service'&&said.has('service')||k==='location'&&said.has('location')||k==='time'&&said.has('time')||k==='people'&&byPerson||k==='tags'&&said.has('tag'));
  const saved=l.properties||[],have=new Set(saved.map(p=>p.key)),on=new Set<string>(DEFAULTS[kind].filter(k=>k!=='code'||kind!=='bars'||l.group_by===l.colour_by));
  if(kind==='bars'&&data)on.add('time');
  const out=[...saved.map(p=>({key:p.key,on:p.on!==false})),...[...DEFAULTS[kind],...FIELDS.filter(k=>!DEFAULTS[kind].includes(k))].filter(k=>!have.has(k)).map(key=>({key,on:on.has(key)}))].filter(f=>FIELDS.includes(f.key)&&can(f.key));
  // Left to its default among chosen fields (chosenFields), the bars' Time keeps its usual place.
  const at=out.findIndex(f=>f.key==='time');if(kind==='bars'&&saved.length&&!have.has('time')&&at>=0)out.splice(DEFAULTS.bars.length,0,...out.splice(at,1));
  return out;
}
/** The fields to keep once `chosen` was switched or moved. The bars' Time, whose default is not the same as a page and as
 *  data, is kept only once chosen itself, so another field's choice does not carry it from one format to the other. */
export function chosenFields(l:Layout,next:{key:FieldKey;on:boolean}[],chosen:FieldKey,data:boolean):ViewProperty[]{
  const was=fieldsOf(l,data).find(f=>f.key==='time')?.on,stored=!!l.properties?.some(p=>p.key==='time');
  const keep=(on:boolean)=>chosen==='time'?on===was||on!==data:stored;  // moved, or switched away from this format's default
  return next.filter(f=>l.kind!=='bars'||f.key!=='time'||keep(f.on)).map(f=>({key:f.key,on:f.on}));
}
/** The fields that change something here: as data, the marks of a person's own row or column hold no tags. */
export const usefulFields=(l:Layout,data:boolean)=>fieldsOf(l,data).filter(f=>!(data&&f.key==='tags'&&byOnePerson(l)));
const byOnePerson=(l:Layout)=>l.rows==='person'||l.kind==='grid'&&l.columns==='person';
/** The switches that change something here (`status`: whether the sheet may say what is closed). */
export function flagsOf(l:Layout,data:boolean,status:boolean):('coverage'|'totals'|'closed'|'compact'|'overnight')[]{
  const grid=l.kind==='grid',counts=l.cells==='counts',person=[l.rows,grid?l.columns:'',l.group_by].some(isPersonDim);
  // On a sheet its head adds them up in every layout; a data file says them only at a count or a day.
  return [...(!data||l.kind!=='list'&&!(grid&&(isPersonDim(l.columns)||isTimeAxis(l.rows)&&!counts))&&!(counts&&person)?['coverage'] as const:[]),
    ...(l.kind!=='list'&&(l.rows==='person'||counts)&&!(data&&l.kind==='bars')?['totals'] as const:[]),...(status?['closed'] as const:[]),
    ...(grid&&!counts&&!(data&&byOnePerson(l))?['compact'] as const:[]),...(l.kind==='bars'?['overnight'] as const:[])];
}
/** The layout as data: the fields shown for it and no other, each cell in full. */
export const csvForm=(l:Layout):Layout=>({...l,compact:false,properties:fieldsOf(l,true)});
/** Names a field here: "People" and the contract's own words. */
export const fieldName=(k:FieldKey)=>VIEW_PROPERTY_DEFINITIONS[k as keyof typeof VIEW_PROPERTY_DEFINITIONS].label.replace(/ \(.*\)$/,'');

/** A stored layout as a whole, valid one; one this version cannot draw is null (the view as on screen). */
export function normaliseLayout(raw:PrintLayout|null|undefined):Layout|null{
  if(!raw||typeof raw!=='object')return null;
  const axis=(v:unknown)=>typeof v==='string'&&(DIMS.has(v)||isTimeAxis(v)),flag=(v:unknown)=>v!==false;
  const kind=raw.kind??'grid',cells=raw.cells??'cards';if(!['grid','bars','list'].includes(kind)||!['cards','counts'].includes(cells))return null;
  const l:Layout={...BASE,kind,cells,title:typeof raw.title==='string'&&raw.title.trim()?raw.title.trim().slice(0,160):null,
    rows:raw.rows==='none'||axis(raw.rows)?raw.rows!:BASE.rows,columns:axis(raw.columns)?raw.columns!:BASE.columns,
    group_by:typeof raw.group_by==='string'&&DIMS.has(raw.group_by)?raw.group_by:'none',
    sort:raw.sort&&Object.hasOwn(PRINT_SORT_LABELS,raw.sort)?raw.sort:BASE.sort,colour_by:raw.colour_by&&Object.hasOwn(PRINT_COLOUR_LABELS,raw.colour_by)?raw.colour_by:BASE.colour_by,
    coverage:flag(raw.coverage),closed:flag(raw.closed),totals:flag(raw.totals),compact:raw.compact===true,bars:raw.bars==='day'?'day':'hour',overnight:flag(raw.overnight),
    label:raw.label&&Array.isArray(raw.label.parts)&&raw.label.parts.length?raw.label:null};
  if(Array.isArray(raw.properties)){const seen=new Set<string>();
    l.properties=raw.properties.filter(p=>p&&(VIEW_PROPERTIES as readonly string[]).includes(p.key)&&!seen.has(p.key)&&!!seen.add(p.key)).map(p=>({...p,on:p.on!==false}));}
  if(kind==='bars'){l.rows='person';l.columns='day';l.cells='cards';if(!(PRINT_COVERAGE_KEYS as readonly string[]).includes(l.colour_by))l.colour_by='service';
    if(l.group_by!=='none'&&!(PRINT_TEAM_KEYS as readonly string[]).includes(l.group_by))l.group_by=l.colour_by as PrintDim;}
  else if(kind==='list'){l.columns='day';l.cells='cards';if(l.rows!=='person')l.rows='none';
    if(l.rows==='none'&&isPersonDim(l.group_by))l.group_by='none';}
  else{if(!axesFit(l.rows,l.columns))return null;if(l.group_by===l.rows||l.group_by===l.columns)l.group_by='none';}
  return l;
}
export const sameLayout=(a:PrintLayout|null|undefined,b:PrintLayout|null|undefined)=>JSON.stringify(normaliseLayout(a))===JSON.stringify(normaliseLayout(b));
/** Changes a layout by one choice and settles what no longer fits, so any choice offered gives a layout that draws. */
export function changeLayout(l:Layout,next:Partial<Layout>):Layout{
  const out={...l,...next};
  if(out.kind==='grid'){
    if(!axesFit(out.rows,out.columns)){
      if('columns' in next&&!('rows' in next))out.rows=axesFit(l.columns,out.columns)?l.columns as Layout['rows']:axesFit('none',out.columns)?'none':'person';
      else out.columns=out.rows!=='none'&&l.rows!=='none'&&axesFit(out.rows,l.rows)?l.rows as Axis:axesFit(out.rows,'day')?'day':'type';}
    if(out.group_by===out.rows||out.group_by===out.columns)out.group_by='none';}
  if(out.kind==='bars'&&'colour_by' in next&&l.group_by===l.colour_by)out.group_by=out.colour_by as PrintDim;
  // Fields chosen for one kind of cell are not another's.
  if(('rows' in next||'columns' in next||'cells' in next||'compact' in next)&&JSON.stringify(fieldsOf({...l,properties:null}))!==JSON.stringify(fieldsOf({...out,properties:null})))out.properties=null;
  return normaliseLayout(out as PrintLayout)!;
}
/** The layout that says what a view shows on screen, for a format that draws its own table (HTML). */
export function layoutOfView(v:{mode?:string|null;rows?:string|null;columns?:string|null;cells?:string|null;group_by?:string|null;sort_by?:string|null;colour_by?:string|null;range?:string|null;properties?:ViewProperty[]|null}):Layout{
  const known=(k:string|null|undefined)=>!!k&&(DIMS.has(k)||isTimeAxis(k)),mode=v.mode||'week',group=v.group_by&&DIMS.has(v.group_by)?v.group_by:'none';
  const month=mode==='month'||mode==='week'&&v.range==='month';
  const raw:PrintLayout=mode==='list'?{kind:'list',sort:'time'}
    :mode==='person'?{rows:'person',group_by:group as PrintDim|'none'}
    :mode==='timeline'?{rows:(known(v.rows)?v.rows:'person') as Layout['rows'],columns:(known(v.columns)?v.columns:'day') as Axis,cells:v.cells==='counts'?'counts':'cards',group_by:group as PrintDim|'none'}
    :mode==='coverage'?{rows:(known(v.rows)?v.rows:'type') as Layout['rows'],columns:(known(v.columns)?v.columns:'day') as Axis,cells:'counts'}
    :month?{rows:'week',columns:'weekday',sort:'time',properties:v.properties||undefined}
    :{rows:'none',columns:(known(v.columns)?v.columns:'day') as Axis,group_by:group as PrintDim|'none',sort:v.sort_by==='type'?'name':'time',properties:v.properties||undefined};
  const colour=v.colour_by&&Object.hasOwn(PRINT_COLOUR_LABELS,v.colour_by)?v.colour_by as Layout['colour_by']:'type';
  // A view's own properties speak of its cards, where people always show: here they are a field.
  if(raw.properties)raw.properties=[...raw.properties.filter(p=>p.key!=='people'&&p.key!=='label'),{key:'people',on:true}];
  return normaliseLayout({...raw,colour_by:colour})||normaliseLayout({...raw,rows:'none',columns:'day',colour_by:colour})!;
}
/** The title a layout gives itself: "People by day", "Services by weekday", "Coverage bars", "Session list". */
export function layoutTitle(l:Layout):string{
  if(l.title)return l.title;
  if(l.kind==='list')return l.rows==='person'?'Duties by person':'Session list';
  if(l.kind==='bars')return 'Coverage bars';
  if(isTimeAxis(l.rows)&&isTimeAxis(l.columns))return 'Calendar';
  if(l.rows==='day'&&l.columns==='service')return 'Daily rota';
  return `${axisName(l.rows==='none'&&l.group_by!=='none'?l.group_by:l.rows)} by ${axisName(l.columns,false).toLowerCase()}`;
}

// ---- The layout drawn ----
export interface Person{id:string;name:string;full:string;marks:('lead'|'ot'|'ext'|'sup'|'tr')[];tags:{name:string;colour:string}[];depth:number;state:''|'absent'|'leaving'|'proposed';/** What is wrong with who supervises them; `open`: a place nobody fills. */problem?:{words:string;open:boolean};/** Fills no place, where the sheet counts them. */uncounted?:boolean}
/** One thing drawn in a cell: a session (its people inside) or one person's duty on it. */
export interface Item{id:string;state:'duty'|'open'|'role'|'none'|'closed';context:boolean;hue:string;colourKey:string;colourName:string;colourCode:string;/** Its coverage inside a bar: its code as the app writes it, and two letters where that has no room. */letter:string;short:string;code:string;typeName:string;
  start:string;end:string;hours:number;date:string;facts:{key:FieldKey|'date';text:string}[];people:Person[]|null;others:number;self:Person|null;lead:string;open:number;/** Everyone needed is there, but not a team lead or a skill. */role:RoleGap|null;/** Its row, column or group says so already. */role_said:boolean;/** Those of `open` its people say in words (Needs supervisor). */said:number;/** On published paper, how many here fill no place. */out:number;fields:FieldKey[];
  /** All a sheet shows or could show of it but its day: days join into one only where this is the same. */same:string}
export interface Column{key:string;head:string;sub:string;label:string;weekend:boolean;
  /** Its short name beside a cell of its own (a phone's list). */brief?:string;
  /** A day no duty here starts on, drawn because one runs into it. */tail?:boolean}
/** `known`: how many of its sessions have a recorded cover; with none of them, the figure is not known. */
export interface Cover{have:number;need:number;/** Of the needed ones, and people beyond what their own session needs; someone there while a place stays open is neither. */filled:number;over:number;/** On duty and filling none, said here where no card beside it says so. */out:number;/** Not counted where open places are off. */open:number;/** Every place is filled, and nothing is missing beside the number. */full:boolean;/** What sessions with every place filled still lack. */roles:RoleGap[];/** How many of them lack each. */lacking:Record<RoleGap,number>;sessions:number;known:number}
export interface Bar{item:Item;day:string;left:number;width:number;lane:number}
/** Days in a row a person gives one coverage, as one bar: `share` of the row's height (1 of 2 where a day has two
 *  duties), from its first day over `days` of them and `into` the one after, where the last of them ends. */
export interface Block{days:string[];items:Item[];lane:number;share:number;into:number;overnight:boolean}
/** The most days that keep their hours: past them a bar of hours is a sliver. */
export const HOUR_BAR_DAYS=8;
/** Colours a coverage takes when another has its own already; slate stays for what is closed, coral and pink come last. */
const BAR_HUES=['teal','amber','violet','sky','magenta','green','indigo','brown','pink','coral'];
/** A duty that works on into the next morning; one that ends soon after midnight is that evening's. */
const OVERNIGHT=3/24;
export interface Line{key:string;name:string;full:string;code:string;facts:{key:FieldKey|'date';text:string}[];hue:string;pseudo:boolean;cells:Map<string,Item[]>;duties:number;hours:number;bars:Bar[];lanes:number}
export interface Group{key:string;name:string;hue:string;code:string;lines:Line[];cover:(Cover|null)[]|null;sessions:number}
export interface LayoutModel{layout:Layout;title:string;rowHead:string;groupHead:string;columns:Column[];groups:Group[];fields:FieldKey[];
  /** Whole-range cover by column, when the groups cannot carry it. */cover:(Cover|null)[]|null;
  /** Its counts and marks are of a check that is out of date. */old:boolean;
  /** Everyone on a duty here, and the places of the whole range filled of needed: only when the check speaks for every session. */
  people:number;filled:Cover|null;
  total:number;drawn:number;hidden:{closed:number};earlier:number;zone:string;days:ReadonlySet<string>;personRows:boolean;weekStart:number;
  /** What a session no one is on says. */none:string;
  /** Bars over a longer range, or by choice, fill their days instead of their hours, and days in a row join into one. */dayBars:boolean;
  /** Whether it may say what is published and what is closed. */status:boolean}

const HOUR=36e5,DAY=864e5;
const addDay=(d:string,n:number)=>new Date(Date.parse(d+'T12:00:00Z')+n*DAY).toISOString().slice(0,10);
// One formatter per form of a date: making one costs more than a thousand uses, and a month at scale words every cell.
const formats=new Map<string,Intl.DateTimeFormat>();
const dayFmt=(d:string,o:Intl.DateTimeFormatOptions)=>{const k=JSON.stringify(o);let f=formats.get(k);if(!f)formats.set(k,f=new Intl.DateTimeFormat('en-GB',{...o,timeZone:'UTC'}));return f.format(new Date(d+'T12:00:00Z'));};
export const dayWords=(d:string)=>`${dayFmt(d,{weekday:'short'})} ${dayFmt(d,{day:'numeric',month:'short'})}`;
/** Where an instant falls, in days from day `from` and the part of its day its clock says: on a day the clocks change a
 *  bar still starts and ends under its own times, and its hours are the hours worked. */
export function dayAt(iso:string,from:string,zone:string):number{
  const local=toLocal(iso,zone);
  return Math.round((Date.parse(local.slice(0,10))-Date.parse(from))/DAY)+(Number(local.slice(11,13))*60+Number(local.slice(14,16)))/1440;
}
/** A stretch of time by the department's clock: when it begins and ends, how many dates later that is, and whether it runs a day or more. */
export function timeParts(start:string,end:string,zone:string):{from:string;to:string;days:number;long:boolean}{
  const a=toLocal(start,zone),b=toLocal(end,zone),days=Math.round((Date.parse(b.slice(0,10))-Date.parse(a.slice(0,10)))/DAY);
  return {from:a.slice(11),to:b.slice(11),days,long:days>0&&Date.parse(end)-Date.parse(start)>=DAY};
}
/** "20:00–08:00"; a duty of a day or more says how much longer it runs ("08:00–08:00 +1 day"). */
export function timeWords(start:string,end:string,zone:string):string{
  const t=timeParts(start,end,zone);return `${t.from}–${t.to}${t.long?` +${plural(t.days,'day')}`:''}`;
}
export const hoursWords=(h:number)=>`${Math.round(h*10)/10} h`;

/** When it is worked: a person's recorded segments when they have them (a gap between two is not worked), else their span. */
export const workedSpans=(s:PrintSession,p:PrintParticipant|null):readonly {start:string;end:string}[]=>p?.segments?.length?p.segments:[{start:p?.start||s.start,end:p?.end||s.end}];
export const workedHours=(s:PrintSession,p:PrintParticipant|null):number=>workedSpans(s,p).reduce((a,x)=>a+(Date.parse(x.end)-Date.parse(x.start))/HOUR,0);

const PSEUDO={open:['~open','Open places'],lead:['~role-lead',ROLE_GAP_WORDS.lead],role:['~role-role',ROLE_GAP_WORDS.role],none:['~none','No one assigned'],closed:['~zclosed','Closed']} as const;
type Unit={s:PrintSession;p:PrintParticipant|null;state:Item['state']};
type Value={key:string;name:string;hue?:string;code?:string;order?:string;pseudo?:boolean};
/** `status` off: nothing says what is published or closed. A closed session would then read as one that is on, so it is
 *  left out and counted with those the layout leaves out. */
export function buildLayout(data:PrintData,layout:Layout,status=true):LayoutModel{
  const zone=data.timezone,l=layout,inRange=new Set(data.days),sessions=data.sessions.filter(s=>inRange.has(s.day)).sort((a,b)=>a.start.localeCompare(b.start)||collator.compare(a.type_name,b.type_name)||collator.compare(a.location_name,b.location_name)||a.id.localeCompare(b.id));
  // A reader without coverage has no places to say: a shared layout's field for them is left out, not drawn empty.
  const offered=fieldsOf(l).filter(f=>f.key!=='places'||data.tallies),fields=offered.filter(f=>f.on).map(f=>f.key),has=(k:FieldKey)=>fields.includes(k),grid=l.kind==='grid';
  const axes=[l.rows,grid?l.columns:'',l.group_by],byPerson=l.kind==='bars'||axes.some(isPersonDim),personItems=l.rows==='person'||grid&&l.columns==='person';
  const showOpen=offered.some(f=>f.key==='open')?has('open'):true;

  // Names: the view's label or the layout's own, told apart where two people would read the same. Someone on a draft
  // whose record is gone has the screen's words for one, whatever the label, and never an id.
  const row=(id:string):Row=>{const p=data.people[id];return {id,revision:0,display_name:fullNameOf(p as Row|undefined),short_code:p?.short_code||'',pager:p?.pager||'',staff_number:p?.staff_number||''};};
  const rows=new Map<string,Row>();for(const id of [...(data.everyone||[]),...sessions.flatMap(s=>[...s.participants,...(s.proposed_additions||[])].map(p=>p.person_id))])if(!rows.has(id))rows.set(id,row(id));
  const label=paperLabels(rows.values(),l.label||data.label),names=new Map<string,string>(),same=new Map<string,string[]>();
  for(const [id,r] of rows){const n=data.people[id]&&label(r)||r.display_name!;names.set(id,n);same.set(n,[...(same.get(n)||[]),id]);}
  for(const [n,ids] of same)if(ids.length>1){const codes=ids.map(id=>shortCode(rows.get(id))),plain=new Set(codes).size===ids.length&&codes.every(c=>c&&c!=='—');
    [...ids].sort().forEach((id,i)=>names.set(id,`${n} (${plain?codes[ids.indexOf(id)]:i+1})`));}

  // Who fills no place says so wherever a count beside them would else contradict the names.
  const counted=!!data.tallies&&!!data.checked&&(l.coverage||has('open')||has('places'));
  const person=(s:PrintSession,p:PrintParticipant,depth=0,state:Person['state']=p.absent?'absent':p.proposed_remove?'leaving':''):Person=>{
    const marks:Person['marks']=[];
    if(!s.context){if(p.team_lead&&has('lead'))marks.push('lead');if(p.overtime&&has('overtime'))marks.push('ot');if(p.external)marks.push('ext');
      if(has('supervisor')&&p.participation==='supervisor')marks.push('sup');if(has('supervisor')&&p.participation==='trainee')marks.push('tr');}
    return {id:p.person_id,name:names.get(p.person_id)!,full:data.people[p.person_id]?.display_name||names.get(p.person_id)!,marks,tags:has('tags')?(data.people[p.person_id]?.tags||[]).map(t=>({name:t.name,colour:t.colour})):[],depth,state,...(p.team_problem&&!s.context&&has('supervisor')?{problem:p.team_problem}:{}),...(p.uncounted&&!s.context&&counted?{uncounted:true}:{})};};
  const people=(s:PrintSession,only:PrintParticipant[]|null):Person[]=>{
    const list=only||s.participants,out=has('supervisor')?teamGroups(list).flatMap(team=>team.map(e=>person(s,e.p,team.length>1?Math.min(1,e.depth):0))):list.map(p=>person(s,p));
    return [...out,...(only?[]:(s.proposed_additions||[]).map(a=>person(s,{id:'',person_id:a.person_id,start:s.start,end:s.end},0,'proposed')))];};
  // A short code two things here share ("JTL" for two theatre lists) is numbered, so a code alone always says which.
  const told=(of:(s:PrintSession)=>[string,string,string])=>{const by=new Map<string,Map<string,string>>();for(const s of sessions){const [id,code,name]=of(s);if(code)by.set(code,(by.get(code)||new Map()).set(id,name));}
    const out=new Map<string,string>();for(const [code,ids] of by)[...ids].sort((a,b)=>collator.compare(a[1],b[1])||a[0].localeCompare(b[0])).forEach(([id],i)=>out.set(id,ids.size>1?`${code}-${i+1}`:code));
    return (s:PrintSession)=>out.get(of(s)[0])||'';};
  const typeId=(s:PrintSession)=>s.type_id||s.type_name,codeOf=told(s=>[typeId(s),s.type_code,s.type_name]);
  const calendar=[l.rows,l.columns].includes('week')&&[l.rows,l.columns].includes('weekday');
  // A range of one week has one date to a weekday: its heading says it, not every card. One day is in the sheet's own title.
  const dated=new Map(data.days.length<=7?data.days.map(d=>[String((new Date(d+'T12:00:00Z').getUTCDay()+6)%7),dayWords(d).split(' ').slice(1).join(' ')]):[]);
  const daySaid=!grid||l.rows==='day'||l.columns==='day'||calendar||data.days.length===1||dated.size>0&&(l.rows==='weekday'||l.columns==='weekday');
  const by=l.colour_by,colourId=(s:PrintSession)=>by==='type'?typeId(s):by==='service'?s.service_ids.join('+'):by==='location'?s.location_id:s.part?.key||'';
  const colourName=(s:PrintSession)=>by==='type'?s.type_name:by==='service'?s.service_name:by==='location'?s.location_name:s.part?.name||'No time';
  const colourCode=by==='type'?codeOf:told(s=>[colourId(s),s.codes?.[by]||'',colourName(s)]),colourOf=(s:PrintSession)=>({colourKey:colourId(s),colourName:colourName(s),colourCode:colourCode(s)});
  // Bars are read by colour, so on their sheet no two coverages share one while there is another free: the one with most
  // sessions keeps its own. Each has its code as the app writes it, and two letters, as many as a day of a month holds:
  // that code where it is no longer, else two of its name.
  const long=data.days.length>HOUR_BAR_DAYS,letterOf=new Map<string,string>(),hueOf=new Map<string,string>();
  if(l.kind==='bars'){const used=new Set<string>(),all=[...new Map(sessions.map(s=>[colourId(s),{name:colourName(s),code:by==='type'?s.type_code:s.codes?.[by]||'',hue:s.hues?.[by]||s.colour,n:0}]))].sort((a,b)=>collator.compare(a[1].name,b[1].name)||a[0].localeCompare(b[0]));
    const of=new Map(all);for(const s of sessions)of.get(colourId(s))!.n++;
    const taken=new Set<string>(),most=[...all].sort((a,b)=>b[1].n-a[1].n),spare:string[]=[];
    for(const [id,{hue}] of most)if(!taken.has(hue)){taken.add(hue);hueOf.set(id,hue);}else spare.push(id);
    // Past the last free one they go round again, so no colour is on more coverages than it must be.
    const free=BAR_HUES.filter(h=>!taken.has(h)&&!(h==='sky'&&taken.has('blue'))),again=[...free,...BAR_HUES.filter(h=>!free.includes(h))];
    spare.forEach((id,i)=>hueOf.set(id,free[i]||again[(i-free.length)%again.length]));
    for(const [id,{code}] of all)if(/^[\p{L}\p{N}]{2}$/u.test(code)&&!all.some(x=>x[0]!==id&&x[1].code===code)){used.add(code);letterOf.set(id,code);}
    for(const [id,{name}] of all)if(!letterOf.has(id)){const w=name.match(/[\p{L}\p{N}]+/gu)||['?'],from=(w.length>1?w.map(x=>[...x][0]).join(''):w[0]),short=[...from].slice(0,2).join('').toUpperCase();
      let c=short;for(let n=2;used.has(c);n++)c=[...short][0]+n;used.add(c);letterOf.set(id,c);}}
  const openOf=(s:PrintSession)=>s.context||s.closed?0:s.open_known??s.open_places??0;
  // Nobody is told twice: a missing supervisor that a name here already says is not said of the session again.
  const lacksOf=(s:PrintSession):RoleGap|null=>s.context||s.closed||openOf(s)?null:s.role_known||null;
  const roleOf=(s:PrintSession)=>s.role_said&&has('supervisor')&&(personItems||l.kind==='bars'||has('people'))?null:lacksOf(s);
  const item=(u:Unit,only:PrintParticipant[]|null=null):Item=>{
    const {s,p}=u,start=p?.start||s.start,end=p?.end||s.end,hours=workedHours(s,p),facts:Item['facts']=[];
    if(grid&&!daySaid)facts.push({key:'date',text:dayWords(s.day)});
    const own=l.rows==='none'&&grid;  // a line per duty says these in its heading
    for(const k of fields){
      if(k==='time'&&!own)facts.push({key:k,text:timeWords(start,end,zone)});
      else if(k==='code'&&s.type_code)facts.push({key:k,text:codeOf(s)});
      else if(k==='duty')facts.push({key:k,text:s.type_name});
      else if(k==='service'&&!own)facts.push({key:k,text:s.service_name});
      else if(k==='location'&&!own)facts.push({key:k,text:s.location_name});
      else if(k==='hours'&&!own)facts.push({key:k,text:hoursWords(hours)});
      else if(k==='places'&&data.tallies&&data.checked&&s.cover&&!s.closed&&!s.context)facts.push({key:k,text:`${s.cover.available}/${s.cover.required} places`});}
    const sup=p?.supervisor_person_id&&has('supervisor')?names.get(p.supervisor_person_id)||'':'',lead=sup&&p?.supervisor_absent?`${sup} (${STATE_WORDS.absent})`:sup;
    const alike=JSON.stringify([typeId(s),s.service_ids,s.location_id,timeWords(start,end,zone),hours,facts.filter(f=>f.key!=='date'),openOf(s),roleOf(s),!!p?.team_lead,!!p?.overtime,!!p?.external,p?.participation,p?.supervisor_person_id,!!p?.supervisor_absent,p?.team_problem?.words,!!p?.uncounted,s.uncounted_people||0]);
    const on=!personItems&&l.kind!=='bars'&&u.state!=='closed'&&has('people')?people(s,only):null;
    return {id:s.id,same:alike,state:u.state,context:!!s.context&&status,hue:s.closed?'slate':hueOf.get(colourId(s))||s.hues?.[by]||s.colour,...colourOf(s),letter:!long&&colourCode(s)||letterOf.get(colourId(s))||'',short:letterOf.get(colourId(s))||'',code:codeOf(s),typeName:s.type_name,start,end,hours,date:s.day,facts,fields,
      people:on,said:on?.some(x=>x.problem?.open)?s.open_said||0:0,out:on&&!byPerson&&counted?s.uncounted_people||0:0,others:!p&&has('people')?s.hidden_count||0:0,
      self:p?person(s,p,0,p.absent?'absent':p.proposed_remove?'leaving':p.id?'':'proposed'):null,lead,open:showOpen&&u.state!=='closed'&&(u.state==='open'||!byPerson)?openOf(s):0,
      role:showOpen&&(u.state==='role'||!byPerson)?roleOf(s):null,role_said:byPerson&&l.kind!=='list'};};

  // A session, or one person's duty on it when any axis is a person's; its open places and a session no one is on stay in
  // sight as rows of their own.
  const hidden={closed:0},units:Unit[]=[];
  for(const s of sessions){
    if(s.closed){if(l.closed&&status)units.push({s,p:null,state:'closed'});else hidden.closed++;continue;}
    if(!byPerson){units.push({s,p:null,state:s.participants.length||s.proposed_additions?.length?'duty':'none'});continue;}
    const on:PrintParticipant[]=[...s.participants,...(s.proposed_additions||[]).map(a=>({id:'',person_id:a.person_id,start:s.start,end:s.end}))];
    for(const p of on)units.push({s,p,state:'duty'});
    if(showOpen&&openOf(s))units.push({s,p:null,state:'open'});else if(showOpen&&roleOf(s))units.push({s,p:null,state:'role'});else if(!on.length)units.push({s,p:null,state:'none'});
  }

  const time=(k:TimeAxis)=>bucketsOf(data.days,k,data.week_start,zone),timeOf=new Map<string,ReturnType<typeof bucketsOf>>();
  const buckets=(k:TimeAxis)=>{let b=timeOf.get(k);if(!b)timeOf.set(k,b=time(k));return b;};
  const pseudo=(state:Item['state'],s:PrintSession):Value=>{const [key,name]=PSEUDO[state==='role'?roleOf(s)||'role':state as 'open'];return {key,name:state==='none'&&data.people_partial?'People not shown':name,pseudo:true};};
  const values=(k:string,u:Unit):Value[]=>{
    const {s,p}=u;
    if(isTimeAxis(k)){const b=buckets(k),key=b.of(s.day);return [{key,name:k==='day'?dayWords(key):k==='week'?`Week of ${dayWords(key).split(' ').slice(1).join(' ')}`:(b.list.find(x=>x.key===key)?.label||key)+(k==='weekday'&&!calendar&&dated.has(key)?' '+dated.get(key):''),order:key}];}
    if(k==='none')return [{key:[s.type_id||s.type_name,s.time,has('location')?s.location_id:'',has('service')?s.service_ids.join('+'):''].join('|'),name:s.type_name,order:l.sort==='time'?s.time:'',code:s.type_code,hue:s.hues?.type||s.colour}];
    if(k==='type')return [{key:s.type_id||s.type_name,name:s.type_name||'No duty type',hue:s.hues?.type||s.colour,code:s.type_code}];
    if(k==='service')return [{key:s.service_ids.join('+')||'-',name:s.service_name||'No service',hue:s.hues?.service||data.service_hues?.[s.service_ids[0]],code:s.codes?.service}];
    if(k==='location')return [{key:s.location_id||'-',name:s.location_name||'No location',hue:s.hues?.location,code:s.codes?.location}];
    if(k==='time')return [{key:s.time,name:s.time,order:s.time}];
    if(k==='time_of_day')return [{key:s.part?.key||'-',name:s.part?.name||'No time',order:s.part?.start||'~',hue:s.hues?.time_of_day,code:s.part?.key}];
    if(!p)return [pseudo(u.state,s)];
    if(k==='person')return [{key:p.person_id,name:names.get(p.person_id)!,code:data.people[p.person_id]?.short_code}];
    const held=(p.dims?.[k as 'rank']||[]).filter(Boolean);
    // One row a person, so someone in two teams is under both names at once rather than under the first alone.
    if(l.kind==='bars'&&held.length>1){const all=[...held].sort(collator.compare);return [{key:JSON.stringify(all),name:all.join(' + ')}];}
    return held.length?held.map(v=>({key:v,name:v})):[{key:'-',name:DIMS.get(k)!.empty}];};
  // Over people's bars the gaps lead; everywhere else they follow.
  const place=(v:Value)=>!v.pseudo?0:l.kind==='bars'&&v.key!==PSEUDO.closed[0]?-1:1;
  const order=(a:Value,b:Value,way=1)=>place(a)-place(b)||(a.pseudo&&b.pseudo?Number(a.key===PSEUDO.none[0])-Number(b.key===PSEUDO.none[0]):0)||(a.pseudo?a.key.localeCompare(b.key):0)||(a.order||'').localeCompare(b.order||'')||Number(a.name.startsWith('No '))-Number(b.name.startsWith('No '))||way*collator.compare(a.name,b.name)||byValue(a.key,b.key);

  // Columns: every date of the range, or the values there are.
  const colAxis=grid?l.columns:'day',found=new Map<string,Value>();
  if(!isTimeAxis(colAxis))for(const u of units)for(const v of values(colAxis,u))if(!found.has(v.key))found.set(v.key,v);
  const weekend=(d:string)=>data.weekend_days.includes((new Date(d+'T12:00:00Z').getUTCDay()+6)%7);
  const columns:Column[]=isTimeAxis(colAxis)?buckets(colAxis).list.map(b=>colAxis==='day'?dayColumn(b.key,weekend(b.key),(l.kind==='bars'||l.cells==='counts')&&data.days.length>10)
      :colAxis==='weekday'?{key:b.key,head:WEEKDAYS[Number(b.key)],sub:calendar?'':dated.get(b.key)||'',label:[WEEKDAYS[Number(b.key)],calendar?'':dated.get(b.key)].filter(Boolean).join(' '),weekend:data.weekend_days.includes(Number(b.key))}:{key:b.key,head:b.head,sub:b.sub,label:b.label,weekend:false})
    :[...found.values()].sort((a,b)=>order(a,b)).map(v=>({key:v.key,head:v.name,sub:'',label:v.name,weekend:false}));

  // Group, then line, then column. Only a grid may repeat a duty, under each tag or programme a person holds.
  const groups=new Map<string,{v:Value;lines:Map<string,{v:Value;units:Map<string,Unit[]>;all:Unit[]}>}>(),once=<T>(list:T[])=>grid?list:list.slice(0,1);
  units.forEach((u,n)=>{
    for(const g of l.group_by==='none'?[{key:'',name:''} as Value]:once(values(l.group_by,u))){
      let group=groups.get(g.key);if(!group)groups.set(g.key,group={v:g,lines:new Map()});
      const at=String(n).padStart(6,'0'),named=l.sort.startsWith('name')?(u.p&&names.get(u.p.person_id))||(l.rows==='person'?'':u.s.type_name):'';
      const lines=l.kind==='list'?[{key:at,name:named,order:named?'':at} as Value]:values(l.rows,u);
      for(const r of once(lines)){
        let line=group.lines.get(r.key);if(!line)group.lines.set(r.key,line={v:r,units:new Map(),all:[]});line.all.push(u);
        for(const c of isTimeAxis(colAxis)?[{key:buckets(colAxis).of(u.s.day)}]:values(colAxis,u))line.units.set(c.key,[...(line.units.get(c.key)||[]),u]);}}});
  const drawnIds=new Set<string>(),mergeable=byPerson&&!personItems;
  const items=(list:Unit[]):Item[]=>{
    for(const u of list)drawnIds.add(u.s.id);
    if(!mergeable||l.kind!=='grid')return list.map(u=>item(u));
    // Rows by rank, say: a session once, with those of its people the row is about.
    const seen=new Map<string,Unit[]>();for(const u of list)seen.set(u.s.id+u.state,[...(seen.get(u.s.id+u.state)||[]),u]);
    return [...seen.values()].map(us=>({...item({...us[0],p:null},us[0].state==='duty'?us.map(u=>u.p!):null),self:null}));};
  const canCover=l.coverage&&!!data.tallies&&!!data.checked&&l.cells!=='counts'&&l.kind!=='list'&&!(grid&&isPersonDim(l.columns))&&!(grid&&isTimeAxis(l.rows));
  const cover=(list:Unit[]):Cover|null=>{const own=[...new Map(list.map(u=>[u.s.id,u.s])).values()].filter(s=>!s.closed&&!s.context);if(!own.length)return null;
    const known=own.filter(s=>s.cover),t=staffingTally(known.map(s=>s.cover!));const each=(f:(need:number,have:number)=>number)=>known.reduce((a,s)=>a+f(s.cover!.required,s.cover!.available),0);
    return {have:t.have,need:t.need,filled:showOpen?t.filled:each(Math.min),over:each((n,h)=>Math.max(0,h-n)),out:known.length&&(byPerson||l.cells==='counts')?own.reduce((a,s)=>a+(s.uncounted_people||0),0):0,open:showOpen?t.open:0,...lack(own,!t.open&&t.have>=t.need),sessions:own.length,known:known.length};};
  /** A day is full only where nothing is missing beside the number either; with open places off it only loses its tick. */
  const lack=(own:readonly PrintSession[],full:boolean):Pick<Cover,'full'|'roles'|'lacking'>=>{const lacking={lead:0,role:0};let any=false;
    for(const s of own){const r=lacksOf(s);if(r){any=true;if(showOpen)lacking[r]++;}}
    return {full:full&&!any,lacking,roles:(['lead','role'] as const).filter(r=>lacking[r])};};
  const coverBy=(list:Unit[])=>{const by=new Map<string,Unit[]>();for(const u of list)for(const c of isTimeAxis(colAxis)?[{key:buckets(colAxis).of(u.s.day)}]:values(colAxis,u))by.set(c.key,[...(by.get(c.key)||[]),u]);
    return columns.map(c=>cover(by.get(c.key)||[]));};
  const countCover=l.cells==='counts'&&l.coverage&&!byPerson&&!!data.tallies&&!!data.checked;
  const rowFacts=(s:PrintSession)=>fields.flatMap((k):{key:FieldKey;text:string}[]=>k==='time'?[{key:k,text:s.time}]:k==='location'?[{key:k,text:s.location_name}]:k==='service'?[{key:k,text:s.service_name}]:k==='hours'?[{key:k,text:hoursWords((Date.parse(s.end)-Date.parse(s.start))/HOUR)}]:[]);
  const out:Group[]=[...groups.values()].sort((a,b)=>order(a.v,b.v)).map(({v,lines})=>{
    const made=[...lines.values()].map(({v:r,units:cells,all}):Line&{v:Value}=>{
      const live=all.filter(u=>u.state==='duty'),bars=l.kind==='bars'?barsOf(all.map(u=>({u,i:items([u])[0]})),data.days[0],zone):{bars:[],lanes:0};
      return {v:r,key:r.key,name:r.name,full:l.rows==='person'?data.people[r.key]?.display_name||r.name:r.name,code:r.code||'',hue:r.hue||'',pseudo:!!r.pseudo,facts:l.rows==='none'&&grid?rowFacts(all[0].s):[],
        cells:l.kind==='bars'?new Map():new Map([...cells].map(([k,us])=>[k,items(us)])),duties:live.length,hours:live.reduce((a,u)=>a+workedHours(u.s,u.p),0),...bars};});
    const byHours=l.rows==='person'&&l.sort.startsWith('hours')?(l.sort==='hours_asc'?1:-1):0;
    made.sort((a,b)=>place(a.v)-place(b.v)||byHours*(a.hours-b.hours)||order(a.v,b.v,l.sort==='name_desc'&&!isTimeAxis(l.rows)?-1:1));
    const all=[...lines.values()].flatMap(x=>x.all),own=canCover&&l.group_by!=='none'&&!isPersonDim(l.group_by);
    return {key:v.key,name:v.name,hue:l.group_by===by||l.group_by==='type'?v.hue||'':'',code:v.code||'',lines:made.map(({v:_,...x})=>x),cover:own?coverBy(all):null,sessions:new Set(all.map(u=>u.s.id)).size};});
  const total=sessions.length,live=sessions.filter(s=>!s.closed),whole=l.coverage&&data.tallies&&data.checked?cover(live.map(s=>({s,p:null,state:'duty'}))):null;
  if(drawnIds.size+hidden.closed!==total)throw new Error(`Export completeness mismatch: ${drawnIds.size} drawn and ${hidden.closed} not shown of ${total} sessions.`);
  // The head adds up who is not counted from the figures this sheet shows, each session once: more would point, by
  // subtraction, at the sessions that show none.
  const range=canCover&&(l.group_by==='none'||isPersonDim(l.group_by))?coverBy(units):null;
  if(whole){const at=new Map(live.map(s=>[s.id,s.uncounted_people||0])),cards=new Set(out.flatMap(g=>g.lines.flatMap(x=>[...x.cells.values()].flat().filter(i=>i.out).map(i=>i.id))));
    const bands=(byPerson||l.cells==='counts')&&(countCover||!!range||out.some(g=>g.cover));
    whole.out=[...bands?at.keys():cards].reduce((a,id)=>a+(at.get(id)||0),0);}
  if(countCover)for(const g of out)for(const line of g.lines)(line as Line&{covers?:Map<string,Cover|null>}).covers=new Map([...groups.get(g.key)!.lines.get(line.key)!.units].map(([k,us])=>[k,cover(us)]));
  return {layout:l,title:layoutTitle(l),rowHead:l.kind==='list'?'':l.rows==='none'?'Duty':axisName(l.rows,false),groupHead:l.group_by==='none'?'':axisName(l.group_by,false),columns,groups:out,fields,
    cover:range,people:byPerson||has('people')?new Set(live.flatMap(s=>s.participants.filter(p=>!p.absent).map(p=>p.person_id))).size:0,filled:whole&&whole.known===whole.sessions&&whole.need>0?whole:null,total,drawn:drawnIds.size,hidden,earlier:l.kind==='bars'?data.earlier||0:0,zone,days:inRange,personRows:l.rows==='person',weekStart:data.week_start,none:data.people_partial?'People not shown':PSEUDO.none[1],dayBars:l.kind==='bars'&&(l.bars==='day'||data.days.length>HOUR_BAR_DAYS),status,old:!!data.check_old};
}
/** A count cell's places filled of needed, where the reader's coverage is what the count says. */
export const coverOfCell=(line:Line,key:string):Cover|null=>(line as Line&{covers?:Map<string,Cover|null>}).covers?.get(key)||null;
/** A day's column: its weekday and date (the month where it begins, or on the first). */
export function dayColumn(d:string,weekend:boolean,narrow:boolean,tail=false):Column{
  return {key:d,head:dayFmt(d,{weekday:narrow?'narrow':'short'}),sub:narrow&&!tail&&d.slice(8)!=='01'?String(Number(d.slice(8))):dayFmt(d,{day:'numeric',month:'short'}),label:dayFmt(d,{weekday:'long',day:'numeric',month:'long',year:'numeric'}),brief:dayWords(d),weekend,...(tail?{tail}:{})};
}
/** A person's bars at their true start and end, in days; those that overlap go one below another, each once. */
function barsOf(list:{u:Unit;i:Item}[],from:string,zone:string):{bars:Bar[];lanes:number}{
  const ends:number[]=[],bars=list.map(({u,i})=>{const a=dayAt(i.start,from,zone),b=dayAt(i.end,from,zone),day=u.s.day,start=dayAt(i.start,day,zone);return {item:i,day,left:start,width:Math.max(0,b-a),from:a,to:b};})
    .sort((a,b)=>a.from-b.from||a.to-b.to||a.item.id.localeCompare(b.item.id));
  const out=bars.map(({from:a,to:b,...bar})=>{let lane=ends.findIndex(e=>e<=a+1e-9);if(lane<0)lane=ends.length;ends[lane]=b;return {...bar,lane};});
  return {bars:out,lanes:ends.length};
}
/** Whether a duty works through to the next morning, by the clock. */
export const isOvernight=(i:Item,zone:string)=>i.state!=='closed'&&dayAt(i.end,i.date,zone)>=1+OVERNIGHT;
/** A line's bars over whole days, for the days a page draws: neighbours alike in all a sheet could say of them are one, so
 *  a joined bar hides no other place, service, duty or time. Open places of one coverage are one a day, their number added
 *  up, and join the next day's only where those are the same ones. Every item is in exactly one block. A bar's length is
 *  whole days, never its hours: with `nights`, one that works on into a morning is half a day longer, whenever it ends. */
export function dayBlocks(line:Line,days:readonly string[],zone:string,nights=true):Block[]{
  const by=new Map<string,Item[]>(),out:(Block&{key:string;last:string})[]=[];for(const b of line.bars)by.set(b.day,[...(by.get(b.day)||[]),b.item]);
  const night=(i:Item)=>nights&&isOvernight(i,zone),like=(i:Item)=>JSON.stringify([i.colourKey,i.state,i.context,night(i),i.self?.state||'']);
  const all=(x:readonly Item[])=>x.map(i=>i.same).sort().join();
  let before:(Block&{key:string;last:string})[]=[];
  for(const [n,day] of days.entries()){
    const own=by.get(day)||[],slots:{key:string;items:Item[]}[]=[];
    for(const i of line.pseudo?[...own].sort((a,b)=>collator.compare(a.colourName,b.colourName)):own){const key=like(i),had=line.pseudo&&slots.find(s=>s.key===key);if(had)had.items.push(i);else slots.push({key,items:[i]});}
    const next=n>0&&addDay(days[n-1],1)===day;
    before=slots.map((s,lane)=>{const b=before[lane];
      if(next&&b&&b.key===s.key&&b.share===slots.length&&b.last===all(s.items)){b.days.push(day);b.items.push(...s.items);return b;}
      const made={key:s.key,last:all(s.items),days:[day],items:[...s.items],lane,share:slots.length,into:0,overnight:night(s.items[0])};out.push(made);return made;});}
  // A duty of more days fills them; a night's end shows in the next morning. Neither where something else is drawn there.
  for(const b of out)if(b.items.some(i=>isOvernight(i,zone))){const last=b.days.at(-1)!,left=Math.max(...b.items.filter(i=>i.date===last).map(i=>dayAt(i.end,last,zone)))-1,whole=Math.floor(left+1e-9);
    for(let n=1;n<=whole+1;n++){const after=addDay(last,n);if(!days.includes(after)||by.has(after))break;b.into+=n<=whole?1:nights&&left-whole>=OVERNIGHT?.5:0;}}
  return out;
}
/** The columns of a page of bars: its days, and each day one of its bars runs into, so none is cut at the edge. */
export function barColumns(m:LayoutModel,days:readonly Column[]):Column[]{
  if(m.dayBars)return [...days];
  const have=new Map(days.map(c=>[c.key,c]));
  for(const g of m.groups)for(const line of g.lines)for(const b of line.bars){if(!have.get(b.day)||have.get(b.day)!.tail)continue;
    for(let n=1;n<b.left+b.width-1e-9;n++){const d=addDay(b.day,n);if(!have.has(d)){have.set(d,dayColumn(d,false,days.length>10,true));}}}
  return [...have.values()].sort((a,b)=>a.key.localeCompare(b.key));
}
/** Duties that run in from the day before, which a sheet of bars does not draw. Closed sessions left out are counted in the
 *  line that says what a file lacks (export_filtered.ts). */
export const hiddenWords=(m:LayoutModel):string=>m.earlier&&m.layout.overnight?earlierWords(m.earlier):'';
const earlierWords=(n:number)=>`${plural(n,'session')} of the day before ${n===1?'runs':'run'} on into the first day and ${n===1?'is':'are'} not drawn.`;
/** The same for the dialog, which says it with that switch off too. */
export const leftOut=(ms:readonly LayoutModel[]):string=>ms[0]?.earlier?earlierWords(ms[0].earlier):'';

/** A sheet in one line: how many sessions and people, and the places filled of needed where the check says so for all. */
export const sheetFacts=(m:LayoutModel):string=>!m.total?'':[plural(m.drawn,'session'),m.people?plural(m.people,'person','people'):'',
  // Never more filled than needed: who is beyond that is said as such, so a day over does not hide one that is short.
  m.filled?`${m.filled.filled} of ${m.filled.need} places filled${m.filled.open?` · ${m.filled.open} open`:''}${m.filled.over?` · ${m.filled.over} more than needed`:''}${m.filled.out?` · ${m.filled.out} ${UNCOUNTED}`:''}${lackWords(m.filled).map(w=>' · '+w).join('')}`:''].filter(Boolean).join(' · ');
/** "2 need a team lead": how many sessions with every place filled still lack one. */
export const lackWords=(c:Cover):string[]=>c.roles.map(r=>`${c.lacking[r]} ${lower(c.lacking[r]===1?ROLE_GAP_WORDS[r]:ROLE_GAP_WORDS[r].replace('Needs','Need'))}`);
const lower=(t:string)=>t[0].toLowerCase()+t.slice(1);

// ---- Words (CSV cells, accessible names) ----
export const STATE_WORDS:Record<Exclude<Person['state'],''>,string>={absent:ABSENT_WORD,leaving:'leaving',proposed:'proposed'};
/** A session of which nothing chosen is known here: it is still counted, and its name stays out. */
export const UNSAID='Session';
export const openWords=(n:number)=>`${n} open ${n===1?'place':'places'}`;
/** What is said of a person here after their name and marks: a state, a missing supervisor. */
export const saidOf=(p:Person):string[]=>[p.state?STATE_WORDS[p.state]:'',p.uncounted?UNCOUNTED:'',p.problem?.words||''].filter(Boolean);
export const personWords=(p:Person,mark:(k:Person['marks'][number])=>string)=>{const said=[...p.marks.map(mark),...saidOf(p)].filter(Boolean);
  return [p.name,...p.tags.map(t=>'#'+t.name)].join(' ')+(said.length?` (${said.join(', ')})`:'');};
/** The open places a card still has to say: one its people say in words is not said twice. */
export const openLeft=(i:Item):number=>Math.max(0,i.open-i.said);
/** An item in one line: its facts, its people, what is open, and any state, in the fields' order. */
export function itemWords(i:Item,mark:(k:Person['marks'][number])=>string,none:string=PSEUDO.none[1]):string{
  const parts:string[]=i.facts.map(f=>f.text);
  if(i.people?.length)parts.push(i.people.map(p=>personWords(p,mark)).join(', '));
  if(i.others)parts.push(`+${plural(i.others,'other')}`);
  if(i.out)parts.push(`${i.out} ${UNCOUNTED}`);
  if(i.self){const own=[...i.self.marks.map(mark),...saidOf(i.self)].filter(Boolean);if(own.length)parts.push(own.join(', '));}
  if(i.lead)parts.push('with '+i.lead);
  if(openLeft(i))parts.push(openWords(openLeft(i)));else if(i.role&&!i.role_said)parts.push(ROLE_GAP_WORDS[i.role]);else if(i.state==='none')parts.push(none);
  if(i.state==='closed')parts.push('Closed');
  if(i.context)parts.push('published');
  return parts.join(' · ')||UNSAID;
}
/** Places filled of needed, as drawn; a file of data says "3 of 4", which no spreadsheet turns into a date. */
export const coverWords=(c:Cover|null,data=false)=>!c?'':c.known?data?[`${c.have} of ${c.need}`,...(c.out?[`${c.out} ${UNCOUNTED}`]:[]),...lackWords(c)].join(', '):`${c.have}/${c.need}`:data?'Not known':'?';

/** The list's column beside its number of open places: a team lead or a skill no one there has. */
const ALSO='Also needed';
/** The layout as rows of fields: a grid as drawn, each cell in words; bars and lists as one row per duty or session with
 *  its dates and times in columns of their own. */
export function layoutRows(m:LayoutModel,mark:(k:Person['marks'][number])=>string):string[][]{
  const l=m.layout,out:string[][]=[],note=hiddenWords(m),grouped=!!m.groupHead;
  if(l.kind==='grid'){
    const counts=l.cells==='counts',factKeys=l.rows==='none'?m.groups[0]?.lines[0]?.facts.map(f=>f.key as FieldKey)||[]:[];
    const totals=l.totals&&(m.personRows||counts)?[...(m.personRows?(counts?['Duties']:[]):['Total']),...(m.personRows&&(!counts||m.fields.includes('hours'))?['Hours']:[])]:[];
    out.push([...(grouped?[m.groupHead]:[]),m.rowHead,...factKeys.map(fieldName),...m.columns.map(c=>isTimeAxis(l.columns)?l.columns==='day'?c.key:c.label:c.head),...totals]);
    for(const g of m.groups){
      if(g.cover)out.push([g.name,'Places filled / needed',...factKeys.map(()=>''),...g.cover.map(c=>coverWords(c,true)),...totals.map(()=>'')]);
      for(const line of g.lines)out.push([...(grouped?[g.name]:[]),line.name,...line.facts.map(f=>f.text),
        ...m.columns.map(c=>{const list=line.cells.get(c.key)||[];return counts?countWords(line,c.key,list,true):list.map(i=>itemWords(i,mark,m.none)).join('; ');}),...totals.map(t=>t==='Hours'?String(Math.round(line.hours*10)/10):String(lineTotal(line)))]);
    }
    if(m.cover)out.push([...(grouped?['']:[]),'Places filled / needed',...factKeys.map(()=>''),...m.cover.map(c=>coverWords(c,true)),...totals.map(()=>'')]);
  }else{
    const people=l.kind==='bars'||l.rows==='person',timed=m.fields.includes('time'),facts=m.fields.filter(k=>!['time','open','people','lead','overtime','supervisor','tags'].includes(k));
    const covered=!!m.cover||m.groups.some(g=>g.cover);
    const colour=l.kind==='bars'&&!(l.colour_by==='type'&&facts.includes('duty'))&&l.colour_by!==l.group_by?[PRINT_COLOUR_LABELS[l.colour_by]]:[];
    out.push([...(grouped?[m.groupHead]:[]),...(people?['Person']:[]),...colour,...(timed?['Start date','Start','End date','End']:['Date']),...facts.map(fieldName),...(!people&&m.fields.includes('people')?['People']:[]),...(people?['Marks']:[]),...(m.fields.includes('open')?['Open places',...(people?[]:[ALSO])]:[]),...(m.status?['Status']:covered?['Places filled / needed']:[])]);
    for(const g of m.groups)for(const {line,i} of g.lines.flatMap(line=>[...line.bars.map(b=>b.item),...[...line.cells.values()].flat()].map(i=>({line,i})))){
      const a=toLocal(i.start,m.zone),b=toLocal(i.end,m.zone),said=new Map(i.facts.map(f=>[f.key,f.text]));
      const away=i.self?.state?STATE_WORDS[i.self.state]:'',own=i.self?[...i.self.marks.map(mark),i.lead&&'with '+i.lead,i.self.uncounted&&UNCOUNTED,i.self.problem?.words,!m.status&&away].filter(Boolean).join(', '):'';  // who is absent is always said
      out.push([...(grouped?[g.name]:[]),...(people?[i.self?i.self.name:line.name||(i.state==='open'?'Open places':i.role?ROLE_GAP_WORDS[i.role]:i.state==='closed'?'Closed':m.none)]:[]),...(colour.length?[i.colourName]:[]),
        ...(timed?[a.slice(0,10),a.slice(11),b.slice(0,10),b.slice(11)]:[i.date]),...facts.map(k=>said.get(k)||''),
        ...(!people&&m.fields.includes('people')?[[...(i.people||[]).map(p=>personWords(p,mark)),...(!m.status&&i.state==='none'?[m.none]:[]),...(i.others?[`+${plural(i.others,'other')}`]:[]),...(i.out?[`${i.out} ${UNCOUNTED}`]:[])].join('; ')]:[]),...(people?[own]:[]),
        ...(m.fields.includes('open')?[i.open?String(i.open):'',...(people?[]:[i.role?ROLE_GAP_WORDS[i.role]:''])]:[]),
        ...(m.status?[[i.state==='closed'?'Closed':i.state==='none'?m.none:'',away,i.context?'Published':''].filter(Boolean).join(', ')]:covered?['']:[])]);
    }
    const width=out[0].length;if(covered)for(const [name,cover] of [...m.groups.filter(g=>g.cover).map(g=>[g.name,g.cover!] as const),...(m.cover?[['All',m.cover] as const]:[])])
      cover.forEach((c,n)=>{if(!c)return;const r=[...(grouped?[name]:[]),'Places filled / needed',...colour.map(()=>''),m.columns[n].key];while(r.length<width)r.push('');r[width-1]=coverWords(c,true);out.push(r);});
  }
  if(note)out.push([note]);
  return out;
}
export const lineTotal=(line:Line)=>[...line.cells.values()].reduce((a,list)=>a+list.length,0);
/** A count cell: places filled / needed where coverage says them, else how many duties or sessions; nothing is blank. */
export function countWords(line:Line,key:string,list:Item[],data=false):string{
  if(!list.length)return '';const c=coverOfCell(line,key);
  return c?coverWords(c,data):String(list.length);
}
