/** The interactive schedule page: the program inside the exported file. It reads the one object beside it (page_data.ts)
 *  and draws it, with no other source: nothing is fetched, and every name is put in as text. The build bundles this
 *  module with csv_text.ts, wb_icons.ts, ready_views.ts and load_bar.ts into the one script the file carries, so it imports values from those alone. What is not in the object is
 *  not offered: no people, no Staff; no places counted, no Coverage. */
import type {PageData,PageSession,PageSeat,PageSpan} from './page_data.js';
import {csvText} from './csv_text.js';
import {wbIcon,type WbIcon} from './wb_icons.js';
import {markOf,plainWords,readyViews} from './ready_views.js';
import {LOAD_FORMS,LOAD_NUMBERS,loadBar,loadCard,loadNumber,loadText,loadWords,undivided,type LoadForm,type LoadNumber,type LoadPart,type PersonLoad} from './load_bar.js';

type Kid=Node|string|number|null|undefined|false|Kid[];
type View='grid'|'staff'|'cover';
/** One step of a sort: by what, and whether the other way round. */
interface Rule{by:string;desc?:boolean}
/** A colour of the reader's own for whatever has one of these values, before the colour everything else has. */
interface Paint{p:string;v:string[];h:string}
/** `sorts`: none for a view is an order by hand. `on`: the values a property is narrowed to; `not`: those where it is any but these. `hues`, `hidden`,
 *  `mine`: by one-way marks, never names. `tab`: the view chosen, one that comes with the page or the reader's own. `pair`, `first`: two kinds of
 *  duty told apart, by name, and the duties of the first (null: those its name is in). `side`, `bar`, `num`: what
 *  the last column counts and how it says it. `sum`: the figures of the bar. */
interface State{view:View;span:'week'|'month';group:string;gthen:string;people:string;then:string;gsort:string;sorts:Record<View,Rule[]>;on:Record<string,string[]>;not:string[];hidden:string[];
  colour:string;hues:Record<string,string>;paints:Paint[];names:'full'|'short'|'last';max:number;two:'half'|'stack';clock:'off'|'on';cells:'full'|'medium'|'compact';wrap:'wrap'|'line';phone:'list'|'table';rows:'roomy'|'dense';hide:string[];
  side:string;bar:LoadForm;num:LoadNumber;sum:string[];pair:[string,string];first:string[]|null;mine:Record<string,string[]>;tab:string;q:string}

/** The whole program: its page is asked for only when it runs, so the module loads without one (not indented, one function is the file). */
function page():void{
const D=JSON.parse(document.getElementById('page-data')!.textContent!) as PageData;
const root=document.documentElement,SVG='http://www.w3.org/2000/svg';
const $=<T extends HTMLElement=HTMLElement>(s:string)=>document.querySelector<T>(s)!;
function el(tag:string,attrs:Record<string,unknown>={},...kids:Kid[]):HTMLElement{
  const n=document.createElement(tag);
  for(const [k,v] of Object.entries(attrs)){if(v===undefined||v===null||v===false&&!k.startsWith('aria-'))continue;
    if(k==='on')for(const [e,f] of Object.entries(v as Record<string,EventListener>))n.addEventListener(e,f);
    else if(k==='vars')for(const [p,x] of Object.entries(v as Record<string,string|number>))n.style.setProperty(p,String(x));
    else n.setAttribute(k,v===true&&!k.startsWith('aria-')?'':String(v));}
  const add=(x:Kid):void=>{if(Array.isArray(x))x.forEach(add);else if(x!==null&&x!==undefined&&x!==false&&x!=='')n.append(x instanceof Node?x:String(x));};
  add(kids);return n;}
/** The Schedule's own icons (wb_icons.ts), by what they stand for here. */
const ICONS={grid:'layout-grid',staff:'users',cover:'chart-no-axes-column',week:'calendar-range',month:'calendar-days',left:'chevron-left',right:'chevron-right',find:'search',filter:'filter',view:'sliders-horizontal',key:'circle-question-mark',
  close:'x',fold:'chevron-down',shut:'fold-vertical',spread:'unfold-vertical',reset:'rotate-ccw',leave:'palmtree',grip:'grip-vertical',up:'chevron-up',down:'chevron-down',all:'ellipsis',star:'star',bin:'trash-2',first:'panel-top',last:'panel-bottom',save:'file-spreadsheet',print:'printer',theme:'moon',warn:'triangle-alert',
  sort:'arrow-up-down',group:'rows-3',colour:'palette',show:'eye',hide:'eye-off',figures:'gauge',layout:'columns-3',go:'chevron-right',plus:'plus',tick:'check',with:'corner-down-right',
  service:'service',role:'user-check',duty:'briefcase',place:'map-pin',rank:'award',programme:'graduation-cap',tag:'hash',team:'network',part:'sun',status:'circle-alert',day:'calendar',pair:'columns-2',rot:'repeat',name:'type',time:'clock',hours:'hourglass'} as const satisfies Record<string,WbIcon>;
const icon=(k:keyof typeof ICONS)=>wbIcon(ICONS[k]);
/** What this browser remembers for its reader; the page works the same without it (a private window, a blocked store).
 *  Every page opened from disk may share one store, so views are kept under their own department's mark, or not at all. */
const KEY='schedule-page:',slot=(key:string)=>key==='theme'?key:D.store?D.store+':'+key:'';
const kept=<T>(key:string,or:T):T=>{try{return slot(key)&&JSON.parse(localStorage.getItem(KEY+slot(key))||'null')||or;}catch{return or;}};
const keep=(key:string,v:unknown)=>{try{if(slot(key))localStorage.setItem(KEY+slot(key),JSON.stringify(v));}catch{/* not kept */}};

// ---- What the object says ----
const dates=D.days.map(d=>new Date(d+'T12:00:00Z')),FMT=new Map<string,string[]>();
// Each form of all days is worded once: a month of 150 people asks for them thousands of times.
const fmt=(d:number,o:Intl.DateTimeFormatOptions)=>{const k=JSON.stringify(o);let f=FMT.get(k);if(!f){const w=new Intl.DateTimeFormat('en-GB',{timeZone:'UTC',...o});FMT.set(k,f=dates.map(x=>w.format(x)));}return f[d];};
const weekday=(d:number)=>(dates[d].getUTCDay()+6)%7,weekend=(d:number)=>D.weekend.includes(weekday(d));
const has={people:D.people.length>0,open:D.sessions.some(s=>s.o),cover:D.sessions.some(s=>s.q),gap:D.sessions.some(s=>s.g),time:D.sessions.some(s=>s.a),hours:D.sessions.some(s=>s.h),rank:D.people.some(p=>p.r),programme:D.people.some(p=>p.g),tags:D.people.some(p=>p.t),
  // Something is said of who is on: named, counted, or that they are not shown.
  who:D.people.length>0||D.sessions.some(s=>s.x==='none'||s.kept||s.more)};
const plural=(n:number,one:string,many=one+'s')=>`${n} ${n===1?one:many}`;
const collate=new Intl.Collator(undefined,{numeric:true});
const kindOf=(s:PageSession)=>s.k===undefined?undefined:D.kinds[s.k];
const duty=(s:PageSession)=>kindOf(s)?.n||kindOf(s)?.c||'Session',code=(s:PageSession)=>kindOf(s)?.c||duty(s).slice(0,2),service=(s:PageSession)=>s.s===undefined?'':D.services[s.s].n,place=(s:PageSession)=>s.l===undefined?'':D.places[s.l];
/** A person's own times and hours on a session where they are not there for all of it, else the session's. */
const spansOf=(s:PageSession,w?:PageSeat):PageSpan[]=>w?.v||(s.a?[s as PageSpan]:[]),hoursOf=(s:PageSession,w?:PageSeat)=>w?.h??s.h??0,nightOf=(s:PageSession,w:PageSeat)=>w.i===undefined?!!kindOf(s)?.night:!!w.i;
const time=(s:PageSession,w?:PageSeat)=>spansOf(s,w).map(x=>`${x.a}–${x.b}${x.z?` +${plural((x.e||0)-(x.f||0),'day')}`:''}`).join(', ');
/** The date so many after a day of the page; the last day somebody is still on a duty (one that ends at midnight is over). */
const dateOf=(d:number,on=0)=>new Date(Date.parse(D.days[d]+'T12:00:00Z')+on*864e5).toISOString().slice(0,10),lastDay=({s,w}:Duty)=>s.d+Math.max(0,...spansOf(s,w).map(x=>(x.e||0)-(x.b==='00:00'?1:0)));
/** The department's own marks as the app draws them, with what only this page has to say. */
const MARKS:Record<string,[string,string,string?]>={...D.marks,A:['absent','Absent on this duty'],N:['NC','Not counted: does not fill a place']};
const folds=new Map<string,string>(),fold=(s:string)=>{let f=folds.get(s);if(f===undefined)folds.set(s,f=plainWords(s));return f;};
/** Assigned and not there: marked wherever they stand, and not counted as working. */
const gone=(w:PageSeat)=>!!w.m?.includes('A'),goneFrom=(s:PageSession,p:number)=>!!s.w?.some(w=>w.p===p&&gone(w)),working=(s:PageSession)=>(s.w||[]).filter(w=>!gone(w)).length;
/** Who is on a session, in words: as a tip, for a screen reader and in the CSV. */
const whoWords=(s:PageSession,of:(w:PageSeat)=>string,between:string)=>[...(s.w||[]).map(of),s.more?`+${plural(s.more,'other')}`:'',s.u?`${s.u} not counted`:'',s.kept?NOT_SHOWN:''].filter(Boolean).join(between);
/** Everyone needed is there, and still a team lead or a skill is missing: never drawn as full, and counted in words. */
const GAPS=[...new Set(D.sessions.map(s=>s.g||'').filter(Boolean))].sort(),lacks=(s:PageSession)=>!!s.o||!!s.g;
const gapWords=(xs:PageSession[])=>GAPS.flatMap(g=>{const n=xs.filter(s=>s.g===g).length;return n?[`${n} ${(n===1?g:g.replace('Needs','Need')).toLowerCase()}`]:[];});
const NOT_SHOWN='People not shown';
/** A person's duties: a session and their own seat on it, from which everything said of them is read. */
interface Duty{s:PageSession;w:PageSeat}
const byPerson:Duty[][]=D.people.map(()=>[]);for(const s of D.sessions)for(const w of s.w||[])byPerson[w.p].push({s,w});
const awayOf=new Map<number,[number,number][]>(),rotOf=new Map<number,NonNullable<PageData['rot']>>(),goalOf=new Map((D.goal||[]).map(g=>[g[0],g]));
for(const [p,a,b] of D.away||[])awayOf.set(p,[...(awayOf.get(p)||[]),[a,b]]);
for(const r of D.rot||[])rotOf.set(r[0],[...(rotOf.get(r[0])||[]),r]);
const collated=(a:string,b:string)=>collate.compare(a,b);
/** The team somebody is in on one session: the supervisor recorded for them there, themselves when they supervise there, else none. Never inferred. */
const headOf=(s:PageSession,w:PageSeat)=>w.s!==undefined?w.s:s.w?.some(x=>x.s===w.p)?w.p:undefined;
const roleOf=(s:PageSession,w:PageSeat):''|'sup'|'tr'=>w.s!==undefined||w.m?.includes('T')?'tr':w.m?.includes('S')||headOf(s,w)===w.p?'sup':'';
/** Everything a session, or somebody on it, can be grouped, sorted, narrowed and coloured by: one table, in the app's own words and icons
 *  (wb_dim_defs.ts). `who`: said of a person; `fixed`: the same on all their duties. Only what the object has is offered. */
interface Prop{key:string;label:string;icon:keyof typeof ICONS;who?:boolean;fixed?:boolean;/** What is said of whatever has none. */none:string;of:(s:PageSession,w:PageSeat)=>(string|undefined)[];order?:readonly string[];hue?:(v:string)=>string|undefined;values:string[]}
/** What somebody is on one duty, by the department's own marks: overtime, team lead, supervisor, trainee, external. */
const ROLES=['O','L','S','T','E'].filter(m=>D.marks?.[m]);
const HUES=['teal','sky','violet','magenta','amber','coral','green','indigo','pink','brown','slate'];
const [MORNING,AFTERNOON,NIGHT]=['Morning','Afternoon','Night'],[OPEN,FILLED,CLOSED]=['Open places','Filled','Closed'],[WORKDAY,WEEKEND]=['Weekdays','Weekend'];
const PROPS:Prop[]=([
  {key:'service',label:'Service',icon:'service',none:'No service',of:s=>[service(s)],hue:v=>D.services.find(x=>x.n===v)?.h},
  {key:'duty',label:'Duty',icon:'duty',none:'No duty',of:s=>[s.k===undefined?'':duty(s)],hue:v=>D.kinds.find(k=>(k.n||k.c)===v)?.h},
  {key:'place',label:'Location',icon:'place',none:'No location',of:s=>[place(s)]},
  {key:'part',label:'Time of day',icon:'part',none:'No time',of:s=>[!s.a?'':kindOf(s)?.night?NIGHT:s.a>=(D.noon||'12:00')?AFTERNOON:MORNING],order:[MORNING,AFTERNOON,NIGHT],hue:v=>({[MORNING]:'amber',[AFTERNOON]:'sky',[NIGHT]:'indigo'})[v]},
  {key:'day',label:'Day',icon:'day',none:'No day',of:s=>[weekend(s.d)?WEEKEND:WORKDAY],order:[WORKDAY,WEEKEND]},
  {key:'status',label:'Status',icon:'status',none:'Not checked',of:s=>[s.x==='closed'?CLOSED:s.o?OPEN:s.g||(s.q?s.q[0]<s.q[1]?OPEN:FILLED:'')],order:[OPEN,...GAPS,FILLED,CLOSED],hue:v=>v===FILLED?'green':v===CLOSED?'slate':v===OPEN?'coral':'amber'},
  {key:'rank',label:'Rank',icon:'rank',who:true,fixed:true,none:'No rank',of:(_,w)=>[D.people[w.p].r],order:D.ranks},
  {key:'programme',label:'Programme',icon:'programme',who:true,fixed:true,none:'No programme',of:(_,w)=>[D.people[w.p].g]},
  {key:'tag',label:'Tag',icon:'tag',who:true,fixed:true,none:'No tag',of:(_,w)=>(D.people[w.p].t||[]).map(t=>t[0]),hue:v=>D.people.flatMap(p=>p.t||[]).find(t=>t[0]===v)?.[1]},
  {key:'role',label:'Role',icon:'role',who:true,none:'No role',of:(_,w)=>ROLES.filter(m=>w.m?.includes(m)).map(m=>MARKS[m][1]),order:ROLES.map(m=>MARKS[m][1]),hue:v=>ROLES.map(m=>MARKS[m]).find(m=>m[1]===v)?.[2]},
  {key:'team',label:'Supervision team',icon:'team',who:true,none:'No team',of:(s,w)=>{const h=headOf(s,w);return [h===undefined?'':D.people[h].n];}}] as Omit<Prop,'values'>[])
  .map(p=>{const vs=new Set<string>(),at=(v:string)=>{const i=(p.order||[]).indexOf(v.split(' + ')[0]);return i<0?1e6:i;};
    for(const s of D.sessions)for(const w of p.who?s.w||[]:[{p:-1}])for(const v of valsOf(p,s,w))vs.add(v);
    return {...p,values:[...vs].sort((a,b)=>Number(!a)-Number(!b)||at(a)-at(b)||collated(a,b))};}).filter(p=>p.values.some(Boolean));
function valsOf(p:Pick<Prop,'of'>,s:PageSession,w:PageSeat):string[]{const v=p.of(s,w).filter((x):x is string=>!!x);return v.length?v:[''];}
const propOf=(key:string)=>PROPS.find(p=>p.key===key),splits=(p?:Prop)=>!!p&&p.values.length>1,SIFT=PROPS.filter(splits);
/** A value as a choice holds it: a person by a mark (a browser's store names no one), everything else by its words. */
const idOf=(p:Prop,v:string)=>p.key==='team'&&v?markOf(v):v,saysOf=(p:Prop,v:string)=>v||p.none;
// ---- What the reader chose ----
const FIRST:State={view:'grid',span:D.days.length>14?'month':'week',group:D.services.length?'service':'none',gthen:'none',people:has.rank?'rank':'none',then:'none',gsort:'set',sorts:{grid:[{by:'time'}],staff:[{by:'name'}],cover:[{by:'name'}]},on:{},not:[],hidden:[],colour:D.services.length?'service':'duty',hues:{},paints:[],
  names:'full',max:4,two:'half',clock:'off',cells:'full',wrap:'wrap',phone:'list',rows:'roomy',hide:['rank','programme','tag'],side:has.hours?'hours':'duties',bar:'both',num:'of',sum:['services','one','two','covered'],pair:['Clinics','Shifts'],first:null,mine:{},tab:'grid',q:''};
const views:View[]=['grid',...(has.people?['staff' as const]:[]),...(has.cover?['cover' as const]:[])];
/** What a reader may leave out of the view; what is open or missing always stays. */
const PARTS=([['time','Times',has.time],['place','Location',D.places.length>0],['team','Supervision teams',!!propOf('team')],['marks','Roles',D.sessions.some(s=>s.w?.some(w=>/[LOE]/.test(w.m||'')))],['rank','Rank',has.rank],['programme','Programme',has.programme],['tag','Tags',has.tags],['away','Away',!!D.away],['rot','Rotations',!!D.rot]] as [string,string,boolean][]).filter(p=>p[2]);
/** Stands for both names of the two kinds, which are the reader's to change. */
const PAIR='\npair',pairWords=(w:string)=>w===PAIR?`${U.pair[0]} and ${U.pair[1].toLowerCase()}`:w;
/** The two kinds: a duty is of the first when it is ticked, or, until any is, when the first's own name is in it. */
const DUTIES=[...new Set(D.sessions.map(duty))].sort(collate.compare),stem=(w:string)=>fold(w.trim()).replace(/s$/,''),ofFirst=(name_:string)=>U.first?U.first.includes(name_):!!stem(U.pair[0])&&fold(name_).includes(stem(U.pair[0]));
const isFirst=(s:PageSession)=>ofFirst(duty(s)),paired=()=>DUTIES.some(ofFirst)&&!DUTIES.every(ofFirst);
/** What the last column can count of a person's duties. `split`: into two, this and the rest. */
const SIDES:{key:string;label:string;ok:boolean;two?:()=>[string,string,(x:Duty)=>boolean]}[]=[{key:'hours',label:'Hours',ok:has.hours||!!D.goal},{key:'duties',label:'Duties',ok:true},{key:'services',label:'Services',ok:D.services.length>1},
  {key:'pair',label:PAIR,ok:DUTIES.length>1,two:()=>[...U.pair,x=>isFirst(x.s)]},{key:'nights',label:'Nights and days',ok:D.kinds.some(k=>k.night),two:()=>['Nights','Days',x=>nightOf(x.s,x.w)]},{key:'weekend',label:'Weekends and weekdays',ok:D.weekend.length>0,two:()=>['Weekend','Weekdays',x=>weekend(x.s.d)]},{key:'none',label:'None',ok:true}];
/** The figures of the bar, each of the days and sessions shown: how many, and of how many where that is known. */
const covered=(xs:PageSession[]):[number,number]=>{const known=xs.filter(s=>s.q);return [known.filter(s=>!lacks(s)&&s.q![0]>=s.q![1]).length,known.length];};
const FIGURES:{key:string;label:()=>string;ok:boolean;of:(xs:PageSession[])=>[number,number?]|null}[]=[
  {key:'services',label:()=>'Services',ok:D.services.length>0,of:xs=>[new Set(xs.map(s=>s.s).filter(x=>x!==undefined)).size]},
  {key:'one',label:()=>U.pair[0],ok:DUTIES.length>1,of:xs=>{if(!paired())return null;const own=xs.filter(isFirst);return has.cover?covered(own):[own.length];}},
  {key:'two',label:()=>U.pair[1],ok:DUTIES.length>1,of:xs=>{if(!paired())return null;const own=xs.filter(s=>!isFirst(s));return has.cover?covered(own):[own.length];}},
  {key:'covered',label:()=>has.cover?'All sessions':'Sessions',ok:true,of:xs=>has.cover?covered(xs):[xs.length]},
  {key:'open',label:()=>'Open places',ok:has.open,of:xs=>[xs.reduce((a,s)=>a+(s.o||0),0)]},
  {key:'people',label:()=>'People on duty',ok:has.people,of:xs=>[new Set(xs.flatMap(s=>(s.w||[]).filter(w=>!gone(w)).map(w=>w.p))).size]},
  {key:'away',label:()=>'People away',ok:!!D.away,of:()=>{const ds=shownDays();return [new Set(ds.flatMap(d=>awayOn(d))).size];}}];
/** What a browser kept may be of another file, or damaged: each choice is taken only where this file has it. */
const one=<T>(v:unknown,of:readonly T[],or:T):T=>of.includes(v as T)?v as T:or;
/** Every choice a reader has over how it is drawn, in one table: the View window offers it, Reset restores it, and what a
 *  browser kept is checked against it. A row is offered while it changes something in the view shown (`when`). */
interface Setting{key:'span'|'phone'|'cells'|'wrap'|'group'|'gthen'|'people'|'then'|'gsort'|'two'|'clock'|'side'|'bar'|'num'|'names'|'max'|'colour'|'rows';label:string;options:[string|number,string][];part:'layout'|'show'|'group'|'colour'|'last';when:()=>boolean}
const NONE:[string,string]=['none','None'],asked=(who:boolean,...keys:string[])=>PROPS.filter(p=>!!p.who===who&&(!keys.length||keys.includes(p.key))).map((p):[string,string]=>[p.key,p.label]);
const GROUPS:[string,string][]=[...asked(false,'service','place','duty','part'),...(D.kinds.length>1?[['pair',PAIR] as [string,string]]:[]),NONE],TEAMS:[string,string][]=[...asked(true),...(D.services.length?[['service','Main service'] as [string,string]]:[]),NONE];
const SETTINGS:Setting[]=[
  {key:'span',part:'layout',label:'Period',options:D.days.length>7?[['week','Week'],['month','Month']]:[],when:()=>true},
  {key:'phone',part:'layout',label:'Layout',options:[['list','List'],['table','Columns']],when:()=>phone.matches},
  {key:'cells',part:'layout',label:'Columns',options:[['full','Wide'],['medium','Balanced'],['compact','Fit screen']],when:()=>!listed()&&(U.span==='month'||phone.matches)},
  {key:'rows',part:'layout',label:'Size',options:[['roomy','Normal'],['dense','Small']],when:()=>!listed()&&U.view!=='cover'},
  {key:'wrap',part:'layout',label:'Long text',options:[['wrap','Wrap'],['line','One line']],when:()=>!listed()&&U.view!=='cover'&&!tight()},
  {key:'two',part:'layout',label:'Two in a day',options:has.time?[['half','By half day'],['stack','Stacked']]:[],when:()=>U.view==='staff'&&!listed()},
  {key:'names',part:'show',label:'Names',options:[['full','Full'],['short','A. Surname'],['last','Surname']],when:()=>has.people&&U.view!=='cover'},
  {key:'max',part:'show',label:'Names in a session',options:[[1,'1'],[2,'2'],[4,'4'],[99,'All']],when:()=>U.view==='grid'&&has.people&&!tight()&&!listed()},
  {key:'clock',part:'show',label:'Start times',options:has.time?[['off','Hidden'],['on','Shown']]:[],when:()=>U.view==='staff'&&!listed()&&!tight()},
  {key:'group',part:'group',label:'Group by',options:GROUPS,when:()=>U.view!=='staff'},{key:'gthen',part:'group',label:'Then by',options:GROUPS,when:()=>U.view==='grid'&&U.group!=='none'&&!listed()},
  {key:'people',part:'group',label:'Group by',options:TEAMS,when:()=>U.view==='staff'},{key:'then',part:'group',label:'Then by',options:TEAMS,when:()=>U.view==='staff'&&U.people!=='none'},
  {key:'gsort',part:'group',label:'Order',options:[['set','Default'],['za','Z–A'],['size','Largest'],['own','My order']],when:()=>grouped()!=='none'},
  {key:'colour',part:'colour',label:'Colour by',options:[...PROPS.map((p):[string,string]=>[p.key,p.label]),NONE],when:()=>true},
  {key:'side',part:'last',label:'Count',options:has.people?SIDES.filter(x=>x.ok).map(x=>[x.key,x.label]):[],when:()=>U.view==='staff'},
  {key:'bar',part:'last',label:'Show as',options:LOAD_FORMS,when:()=>U.view==='staff'&&U.side!=='none'},
  {key:'num',part:'last',label:'Number',options:D.goal?LOAD_NUMBERS:[],when:()=>U.view==='staff'&&U.side==='hours'&&U.bar!=='bar'}];
/** What each view can be sorted by. */
const SORTS:Record<View,[string,string,keyof typeof ICONS][]>={grid:[['time','Time','time'],['duty','Duty','duty'],...(D.places.length?[['place','Location','place'] as [string,string,'place']]:[]),...(has.open||has.gap?[['open','Open places','status'] as [string,string,'status']]:[])],
  staff:[['name','Name','name'],...PROPS.filter(p=>p.key==='rank'||p.key==='programme').map((p):[string,string,keyof typeof ICONS]=>[p.key,p.label,p.icon]),...(has.hours?[['hours','Hours','hours'] as [string,string,'hours']]:[]),['duties','Duties','duty'],['side','Last column','figures'],...(has.time?[['first','First on duty','time'] as [string,string,'time']]:[])],
  cover:[['name','Name','name'],['open','Share filled','figures']]};
const texts=(x:unknown,most:number):string[]=>Array.isArray(x)?x.filter((k):k is string=>typeof k==='string').slice(0,most):[],object=(x:unknown)=>(x&&typeof x==='object'&&!Array.isArray(x)?x:{}) as Record<string,unknown>;
/** A view kept by a page of the day before has its quick filter as a word of its own. */
const fromQuick=(k:unknown):[string,string]|null=>typeof k!=='string'||!k?null:k==='open'?['status',OPEN]:k==='night'?['part',NIGHT]:k==='weekend'?['day',WEEKEND]:k.startsWith('gap:')?['status',k.slice(4)]:k.startsWith('rank:')?['rank',k.slice(5)]:null;
const settle=(kept_:unknown):State=>{const x=object(kept_),chosen=object(x.on),sorts=object(x.sorts),hues=object(x.hues),on:Record<string,string[]>={},quick=fromQuick(x.quick);if(quick)chosen[quick[0]]=[quick[1]];
  for(const p of SIFT){const at=texts(chosen[p.key],5000),v=p.values.map(y=>idOf(p,y)).filter(y=>at.includes(y));if(v.length)on[p.key]=v;}
  const rules=(v:View):Rule[]=>Array.isArray(sorts[v])?(sorts[v] as unknown[]).map(object).filter((r,i,all)=>SORTS[v].some(o=>o[0]===r.by)&&all.findIndex(y=>y.by===r.by)===i).map(r=>({by:r.by as string,...(r.desc===true?{desc:true}:{})})):FIRST.sorts[v];
  const paints=(Array.isArray(x.paints)?x.paints:[]).map(object).flatMap((r):Paint[]=>{const p=propOf(String(r.p)),v=p?p.values.map(y=>idOf(p,y)).filter(y=>texts(r.v,5000).includes(y)):[];return p&&HUES.includes(r.h as string)?[{p:p.key,v,h:r.h as string}]:[];}).slice(0,20);
  return {...FIRST,...Object.fromEntries(SETTINGS.map(s=>[s.key,one(x[s.key],s.options.map(o=>o[0]),FIRST[s.key])])),view:one(x.view,views,FIRST.view),sorts:{grid:rules('grid'),staff:rules('staff'),cover:rules('cover')},
    on,not:texts(x.not,50).filter(k=>k in on),hidden:texts(x.hidden,500),hues:Object.fromEntries(Object.entries(hues).filter((e):e is [string,string]=>HUES.includes(e[1] as string)).slice(0,500)),paints,
    hide:Array.isArray(x.hide)&&x.sorts?PARTS.map(p=>p[0]).filter(k=>(x.hide as unknown[]).includes(k)):FIRST.hide,q:'',tab:typeof x.tab==='string'?x.tab:one(x.view,views,FIRST.view),
    sum:Array.isArray(x.sum)?FIGURES.map(f=>f.key).filter(k=>(x.sum as unknown[]).includes(k)):FIRST.sum,first:Array.isArray(x.first)?DUTIES.filter(k=>(x.first as unknown[]).includes(k)):null,
    pair:Array.isArray(x.pair)&&x.pair.length===2&&x.pair.every(w=>typeof w==='string'&&w.trim()&&w.length<=24)?x.pair as [string,string]:FIRST.pair,
    mine:Object.fromEntries(Object.entries(object(x.mine)).filter((e):e is [string,string[]]=>Array.isArray(e[1])&&e[1].length<5000&&e[1].every(k=>typeof k==='string')).slice(0,20))};};

let U:State=settle(kept<unknown>('view',{}));
const folded=new Set<string>(),phone=matchMedia('(max-width:700px)');
/** A month is drawn as a week is, and scrolls sideways; Fit screen has all its days at once, in numbers and codes. */
const tight=()=>U.cells==='compact'&&(U.span==='month'||phone.matches);
const wideOr=(wide:number,balanced:number)=>U.cells==='medium'&&(U.span==='month'||phone.matches)?balanced:wide;
const shows=(k:string)=>!U.hide.includes(k);
/** A phone reads a list, unless its reader asks for the columns. */
const listed=()=>phone.matches&&U.phone==='list';
/** Weeks as the department counts them, each clipped to the page's days. */
const weeks:[number,number][]=[];D.days.forEach((_,d)=>{if(!d||weekday(d)===D.week)weeks.push([d,d]);else weeks.at(-1)![1]=d;});
const months:[number,number][]=[];D.days.forEach((x,d)=>{if(!d||x.slice(0,7)!==D.days[d-1].slice(0,7))months.push([d,d]);else months.at(-1)![1]=d;});
// Today where the department is, not where the file is read.
const nowIs=Object.fromEntries(new Intl.DateTimeFormat('en-GB',{timeZone:D.zone,year:'numeric',month:'2-digit',day:'2-digit'}).formatToParts(new Date()).map(x=>[x.type,x.value])),today=D.days.indexOf(`${nowIs.year}-${nowIs.month}-${nowIs.day}`);
let at=Math.max(0,today),picked=at;
const steps=()=>U.span==='month'?months:weeks,step=()=>Math.max(0,steps().findIndex(([a,b])=>at>=a&&at<=b)),range=()=>steps()[step()];
const shownDays=()=>{const [a,b]=range();return Array.from({length:b-a+1},(_,i)=>a+i);};
const old=kept<unknown>('saved',[]);let saved=(Array.isArray(old)?old as {name:string;state:unknown}[]:[]).filter(v=>v&&typeof v.name==='string'&&v.state).slice(0,20);
const nameWords=(p:number)=>{const full=D.people[p].n;if(U.names==='full')return full;const w=full.split(/\s+/);if(w.length<2)return full;return U.names==='last'?w.slice(1).join(' '):`${[...w[0]][0]}. ${w.slice(1).join(' ')}`;};
// Two people the short form makes one read by their full names.
const shortened=()=>{const n=new Map<string,number>();D.people.forEach((_,p)=>{const w=nameWords(p);n.set(w,(n.get(w)||0)+1);});return (p:number)=>{const w=nameWords(p);return n.get(w)!>1?D.people[p].n:w;};};
let label=shortened();const name=(p:number)=>el('bdi',{},label(p));
const finds=(s:PageSession,q:string)=>[duty(s),service(s),place(s)].some(x=>fold(x).includes(q)),hit=(p:number,q:string)=>fold(D.people[p].n).includes(q);
/** What the view is narrowed to, of the session and of whoever is on it; read once for each drawing. */
let ofSession:Prop[]=[],ofPerson:Prop[]=[];
const meets=(p:Prop,s:PageSession,w:PageSeat)=>valsOf(p,s,w).some(v=>U.on[p.key].includes(idOf(p,v)))!==U.not.includes(p.key),NOBODY:PageSeat={p:-1};
const fits=(s:PageSession)=>ofSession.every(p=>meets(p,s,NOBODY)),fitsOn=(s:PageSession,w:PageSeat)=>ofPerson.every(p=>meets(p,s,w)),narrowed=()=>ofSession.length+ofPerson.length>0;
const grouped=()=>U.view==='staff'?U.people:U.group,hiddenMark=(kind:string,name_:string)=>markOf(kind+'\n'+name_),hidden=(kind:string,name_:string)=>U.hidden.length>0&&U.hidden.includes(hiddenMark(kind,name_));
/** A day's head counts what the view is narrowed to; words searched for and a folded group leave it as it is. */
const inView=(s:PageSession)=>fits(s)&&(!ofPerson.length||(s.w||[]).some(w=>fitsOn(s,w)));
function passes(s:PageSession,aside=false):boolean{const q=fold(U.q.trim());
  return inView(s)&&(aside||U.view==='staff'||U.group==='none'||!hidden(U.group,groupKey(s)[0]))&&(!q||finds(s,q)||(s.w||[]).some(w=>hit(w.p,q)));}
/** Somebody is in the view with a duty of these days that fits, or, where only what is always true of them is asked, by that alone. */
const passesOne=(p:number,ds:Set<number>)=>{const {s,w}=byPerson[p][0];return ofPerson.every(x=>!x.fixed||meets(x,s,w))&&(!ofSession.length&&ofPerson.every(x=>x.fixed)||byPerson[p].some(x=>ds.has(x.s.d)&&fits(x.s)&&fitsOn(x.s,x.w)));};

// ---- Colour ----
const hueKey=(p:string,v:string)=>markOf(p+'\n'+v);
/** Its own hue, the reader's before the department's; whatever has neither takes the next of the list, in the order of its values. */
const hueOf=(p:Prop,v:string)=>U.hues[hueKey(p.key,v)]||p.hue?.(v)||(v?HUES[p.values.indexOf(v)%(HUES.length-1)]:'slate');
const painted=(s:PageSession,w?:PageSeat)=>U.paints.find(r=>{const p=propOf(r.p)!;return r.v.length>0&&(!p.who||!!w)&&valsOf(p,s,w||NOBODY).some(v=>r.v.includes(idOf(p,v)));})?.h;
let byColour:Prop|undefined;
const hue=(s:PageSession,w?:PageSeat):string=>{const own=painted(s,w);if(own)return own;const p=byColour;return !p||p.who&&!w?'slate':hueOf(p,valsOf(p,s,w||NOBODY)[0]);};

// ---- Order ----
const places=new WeakMap<string[],Map<string,number>>(),placeOf=(scope:string,words:string)=>{const list=U.mine[scope];if(!list)return 1e9;let at=places.get(list);if(!at)places.set(list,at=new Map(list.map((k,i)=>[k,i])));return at.get(markOf(words))??1e9;};
/** Without a sort, the rows of a view stand as its reader puts them. */
const byHand=()=>!U.sorts[U.view].length;
const rankAt=(r:string)=>{const i=(D.ranks||[]).indexOf(r.split(' + ')[0]);return i<0?1e6:i;};
/** Groups: the reader's order, the other way round or the largest first; else a property's own order, then by name. Those without one last. */
const byGroup=(kind:string,size?:(k:string)=>number)=>(a:string,b:string)=>{const none=Number(/^No /.test(a))-Number(/^No /.test(b)),p=propOf(kind),at=(v:string)=>p?.order?p.values.indexOf(v):0;
  return (U.gsort==='own'?placeOf('by:'+kind,a)-placeOf('by:'+kind,b):0)||none||(U.gsort==='size'&&size?size(b)-size(a):0)||(U.gsort==='za'?-1:1)*(at(a)-at(b)||collated(a,b));};
/** The service somebody has the most of. */
const mainService=D.people.map((_,p)=>{const n=new Map<string,number>();for(const {s,w} of byPerson[p])if(!gone(w)&&service(s))n.set(service(s),(n.get(service(s))||0)+(hoursOf(s,w)||1));return [...n].sort((a,b)=>b[1]-a[1]||collated(a[0],b[0]))[0]?.[0]||'';});
/** Somebody's groups. In a supervision team they stand with the duties they have in it, so in each team they are in. */
const teamsOf=(kind:string,p:number,ds:Set<number>):string[]=>{if(kind==='none')return [''];if(kind==='service')return [mainService[p]||'No service'];const x=propOf(kind)!;
  if(!x.fixed){const own=[...new Set(byPerson[p].filter(y=>ds.has(y.s.d)).flatMap(y=>valsOf(x,y.s,y.w)))];return (own.length?own:['']).map(v=>saysOf(x,v));}
  const {s,w}=byPerson[p][0];return [valsOf(x,s,w).map(v=>saysOf(x,v)).join(' + ')];};
/** By each step of the sort in turn; alike in all of them, by name. */
const inTurn=<T>(rules:Rule[],ways:Record<string,(a:T,b:T)=>number>,last:(a:T,b:T)=>number)=>(a:T,b:T)=>{for(const r of rules){const n=ways[r.by]?.(a,b)||0;if(n)return r.desc?-n:n;}return last(a,b);};
/** A row of Staff: somebody, and the team or role whose duties alone it has, if it stands in one. */
interface Who{p:number;t?:string;/** The role whose duties alone it has. */r?:string}
const dutiesOf=({p,t,r}:Who)=>t===undefined&&r===undefined?byPerson[p]:byPerson[p].filter(({s,w})=>([['team',t],['role',r]] as const).every(([k,v])=>v===undefined||valsOf(propOf(k)!,s,w).some(x=>saysOf(propOf(k)!,x)===v)));
/** People in the order chosen, over the days shown. */
function byPeople(ds:Set<number>):(a:Who,b:Who)=>number{const loads=new Map<Who,PersonLoad>(),of=(x:Who)=>{let l=loads.get(x);if(!l)loads.set(x,l=loadOf(x,ds));return l;},n=(x:Who)=>D.people[x.p];
  const first=(x:Who)=>{const y=dutiesOf(x).find(z=>ds.has(z.s.d)&&!gone(z.w));return y?y.s.d*1e4+Number((spansOf(y.s,y.w)[0]?.a||'0').replace(':','')):1e9;},named=(a:Who,b:Who)=>collated(label(a.p),label(b.p));
  if(byHand())return (a,b)=>placeOf('people',n(a).n)-placeOf('people',n(b).n)||named(a,b);
  return inTurn(U.sorts.staff,{name:named,rank:(a,b)=>rankAt(n(a).r||'')-rankAt(n(b).r||'')||collated(n(a).r||'\uffff',n(b).r||'\uffff'),programme:(a,b)=>collated(n(a).g||'\uffff',n(b).g||'\uffff'),hours:(a,b)=>of(a).have-of(b).have,duties:(a,b)=>timesOf(of(a))-timesOf(of(b)),side:(a,b)=>sideOf(a,ds).have-sideOf(b,ds).have||twinOf(sideOf(a,ds))-twinOf(sideOf(b,ds)),first:(a,b)=>first(a)-first(b)},named);}
const lineOf=(s:PageSession,kinds:string[])=>[s.a||'',duty(s),time(s),place(s),kinds.includes('service')?'':service(s)].join('|');
// ---- Drawing ----
const main=el('main',{class:'wrap',tabindex:-1}),pills=el('div',{class:'pills',hidden:true}),strip=el('div',{class:'week'}),keyRow=el('div',{class:'key'}),sum=el('div',{class:'sum'}),sumPlace=el('div',{class:'at'}),keyBox=el('aside',{class:'keybox',id:'key','aria-label':'Key',hidden:true}),
  keyButton=el('button',{type:'button',class:'ib','aria-label':'Key','data-tip':'Key','aria-expanded':false,'aria-controls':'key',on:{click:()=>{hideTip();showKey(keyBox.hidden);}}},icon('key'));
let title='';
const marks=(w:PageSeat)=>[...[...(w.m||'')].filter(m=>MARKS[m]&&'AN'.includes(m)).map(m=>el('em',{class:m==='A'?'gone':undefined,'data-tip':MARKS[m][1]},MARKS[m][0])),w.n?el('em',{class:'gone'},w.n):null];
/** Overtime, team lead and external stand small and raised at the end of a name, each in its own colour. Who supervises is seen from the pill. */
const RAISED=ROLES.filter(m=>!'ST'.includes(m)),raised=(m:string,tip_=MARKS[m][1])=>el('sup',{class:'mk '+(MARKS[m][2]||'slate'),'data-tip':tip_},MARKS[m][0]);
const marksOf=(w:PageSeat)=>shows('marks')?RAISED.filter(m=>w.m?.includes(m)):[];
/** Beside a person: what they are on any of these duties, and on how many. */
const marksOver=(xs:Duty[])=>{const n=new Map<string,number>();for(const {w} of xs)if(!gone(w))for(const m of marksOf(w))n.set(m,(n.get(m)||0)+1);return [...n].map(([m,x])=>raised(m,`${MARKS[m][1]} · ${plural(x,'duty','duties')}`));};
/** What a reader asked to see of somebody beside their name, less what their group says already. */
const about=(p:number)=>{const x=D.people[p],in_=U.view==='staff'?[U.people,U.then]:[];return [shows('rank')&&!in_.includes('rank')?x.r:'',shows('programme')&&!in_.includes('programme')?x.g:'',...(shows('tag')&&!in_.includes('tag')?(x.t||[]).map(y=>'#'+y[0]):[])].filter(Boolean).join(' · ');};
/** Each person on a session is one pill, as in the app: a supervisor in bold, and beneath them, one step in on a line, the trainees recorded as theirs. */
function names(s:PageSession,max:number):Kid[]{const q=fold(U.q.trim()),own=!!q&&!finds(s,q),all=s.w||[],lit=(w:PageSeat)=>(!own||hit(w.p,q))&&fitsOn(s,w);
  // Found people come first, with their team, so a match is never behind "+2".
  const found=(w:PageSeat)=>{const h=headOf(s,w);return Number(all.some(x=>(x===w||h!==undefined&&headOf(s,x)===h)&&lit(x)));},list=own||ofPerson.length?[...all].sort((a,b)=>found(b)-found(a)):all;
  return [...list.slice(0,max).map((w,i)=>{const team=shows('team'),role=team?roleOf(s,w):'',under=team&&w.s!==undefined&&list.slice(0,i).some(x=>x.p===w.s),said=about(w.p);
      return el('span',{class:'p '+tone(s,w)+(role?' '+role:'')+(under?' in':'')+(!lit(w)?' dim':'')+(gone(w)?' gone':''),'data-tip':role==='tr'&&w.s!==undefined?`${label(w.p)}, with ${label(w.s)}`:undefined},name(w.p),marksOf(w).map(m=>raised(m)),said?[' ',el('small',{},said)]:null,w.v?[' ',el('small',{},time(s,w))]:null,marks(w));}),
    all.length+(s.more||0)>Math.min(max,all.length)?el('span',{class:'more'},'+'+(all.length+(s.more||0)-Math.min(max,all.length))):null,
    s.kept?el('span',{class:'more'},NOT_SHOWN):s.x==='none'&&!s.o?el('span',{class:'more'},'No one'):s.x==='closed'?el('span',{class:'more'},'Closed'):s.x==='published'?el('span',{class:'more'},'Published'):null,s.o?el('b',{class:'open'},`${s.o} open`):s.g&&!s.gs?el('b',{class:'open'},s.g):null,s.u?el('span',{class:'more','data-tip':'On duty without filling a place'},`${s.u} not counted`):null];}
const tone=(s:PageSession,w?:PageSeat)=>s.x==='closed'?'slate off':hue(s,w);
/** Without anyone to name, a block says its duty. */
const says=(s:PageSession,max:number):Kid[]=>{const n=names(s,max);return n.flat(9).some(Boolean)?n:[el('span',{class:'p '+tone(s)},duty(s))];};
const block=(s:PageSession,...kids:Kid[])=>el('button',{type:'button',class:'s','data-of':s.d,'data-tip':[duty(s),time(s),place(s)].filter(Boolean).join(' · '),on:{click:()=>sessionWindow(s)}},kids);
/** What can be moved says which order it is in, its mark there, and beside whom it stays. Moved out of a sort, the rows keep the order they stood in. */
const movable=(scope:string,words:string,within='')=>({'data-own':scope,'data-key':markOf(words),'data-in':within,'data-words':words,'aria-keyshortcuts':'Alt+ArrowUp Alt+ArrowDown'});
const grip=()=>el('span',{class:'grip','data-tip':'Drag to move, press for more'},icon('grip'));
function band(k:string,text:string,note:string,h='',o:{sub?:boolean;kind?:string;within?:string}={}):HTMLElement{const open=!folded.has(U.view+k);
  return el('div',{class:'band '+h+(o.sub?' under':''),'data-band':k,...(o.kind?movable('by:'+o.kind,text,o.within):{})},el('button',{type:'button','aria-expanded':open,on:{click:()=>{if(open)folded.add(U.view+k);else folded.delete(U.view+k);draw();$<HTMLButtonElement>(`[data-band="${CSS.escape(k)}"] button`)?.focus();}}},o.kind?grip():null,icon('fold'),o.kind&&propOf(o.kind)?icon(propOf(o.kind)!.icon):null,el('bdi',{class:h?'tag':undefined},text),el('small',{},note)));}
function heading(d:number,count:boolean):HTMLElement{const mo=tight(),on=D.sessions.filter(s=>s.d===d&&inView(s)),xs=count?on.filter(s=>s.q):[],need=xs.reduce((a,s)=>a+s.q![1],0),open=on.reduce((a,s)=>a+(s.o||0),0),gaps=count?gapWords(on):[];
  return el('div',{class:'h'+(weekend(d)?' we':'')+(mo?' mo':'')+(d===today?' now':''),'data-day':d,role:'columnheader','aria-label':[fmt(d,{weekday:'long',day:'numeric',month:'long'}),...gaps].join(', '),'data-tip':gaps.join(' · ')||undefined},
    el('span',{class:'d'},el('b',{},fmt(d,{day:'numeric'})),fmt(d,{weekday:mo?'narrow':'short'}),!mo&&count&&open?el('span',{class:'lack'},String(open),el('span',{class:'said-open'},' open'),gaps.length?' !':''):!mo&&gaps.length?el('span',{class:'lack'},'!'):null),count&&need?el('div',{class:'fill'+(open?' short':gaps.length?' gap':''),vars:{'--p':Math.max(0,100-open/need*100)+'%'}}):count&&has.cover?el('div',{class:'fill nil'}):null);}
const firstCol=()=>phone.matches?116:212;
/** As many whole days as there is room for: no column stands cut at the edge. */
const whole=(least:number,rest:number)=>{const room=main.clientWidth-rest;return room<least?least:Math.floor(room/Math.max(1,Math.floor(room/least))*100)/100;};
const frame=(cls:string,first:number,least:number,last:number,corner:Kid,ds:number[],count:boolean,col=whole(least,first+(phone.matches?0:last)))=>el('div',{class:'g '+cls+(last?' ends':'')+(tight()?' tight':'')+(U.rows==='dense'?' dense':'')+(byHand()?' own':'')+(U.wrap==='line'?' line1':'')+(col<128?' mid':''),role:'table',vars:{'--n':ds.length,'--first':first+'px','--col':col+'px','--last':last+'px'}},el('div',{class:'h c0',role:'columnheader'},corner),ds.map(d=>heading(d,count)));
/** A session's group: its name, and its colour where colour says the same. */
function groupKey(s:PageSession,kind=U.group):[string,string]{if(kind==='pair')return [U.pair[isFirst(s)?0:1],''];const p=propOf(kind);if(!p)return ['',''];const v=valsOf(p,s,NOBODY)[0];return [saysOf(p,v),v?hueOf(p,v):''];}

/** Rows drawn since the last choice, by what is in them: a search moves those that stay the same and draws only the others. */
/** What a tip draws where words are not enough. */
const CARDS=new WeakMap<Element,()=>HTMLElement>();
let rows=new Map<string,HTMLElement[]>(),rowsOf='';const numberOf=new Map(D.sessions.map((s,i)=>[s,i]));
const row=(id:string,make:()=>HTMLElement[]):HTMLElement[]=>{let r=rows.get(id);if(!r){if(rows.size>3000)rows.clear();rows.set(id,r=make());}return r;};
/** A month's square: how many work on it, or its code where nothing is said of people. */
const square=(s:PageSession,d:number):HTMLElement=>{const n=working(s),off=(s.w||[]).some(gone),who=s.x==='closed'?'Closed':whoWords(s,w=>label(w.p)+[w.v?` (${time(s,w)})`:'',gone(w)?' (absent)':'',w.m?.includes('N')?' (not counted)':'',w.n?` (${w.n})`:''].join(''),', ')||'No one',open=s.o?`${s.o} open`:s.g&&!s.gs?s.g:'';
  return el('button',{type:'button',class:`k ${tone(s)}${kindOf(s)?.night?' night':''}${lacks(s)?' lacks':''}${off?' part':''}`,'data-of':d,'data-tip':[duty(s),has.who?who:'',open].filter(Boolean).join(' · '),
    'aria-label':`${duty(s)}, ${fmt(d,{day:'numeric',month:'long'})}`+(has.who?`: ${who}`:'')+(open?`, ${open}`:''),on:{click:()=>sessionWindow(s)}},!has.who?code(s):s.kept||s.more?(n||'')+'+':n||(s.o||off?'0':'–'));};
/** Who is away, a line above the duties: names by day, never why. With a filter it would say who is away of whom, so it is not there. */
const AWAY='\nAway',awayOn=(d:number,q='')=>(D.away||[]).filter(([p,a,b])=>d>=a&&d<=b&&(!q||hit(p,q))).map(x=>x[0]).sort((a,b)=>collate.compare(label(a),label(b)));
function awayRows(ds:number[],q:string):HTMLElement[]{const on=ds.map(d=>awayOn(d,q)),n=new Set(on.flat()).size;if(!n||!shows('away')||narrowed())return [];
  // One row as any other: its name folds it to a number a day.
  const shut=folded.has(U.view+AWAY),most=tight()||shut?0:Math.min(3,U.max);
  return [el('div',{class:'r away',role:'rowheader','data-band':AWAY},el('button',{type:'button','aria-expanded':!shut,on:{click:()=>{if(shut)folded.delete(U.view+AWAY);else folded.add(U.view+AWAY);draw();$<HTMLButtonElement>('.r.away button')?.focus();}}},icon('fold'),icon('leave'),el('b',{},'Away'),el('small',{},String(n)))),
    ...ds.map((d,i)=>{const ps=on[i];return el('div',{class:'c out'+(weekend(d)?' we':''),role:'cell','data-tip':ps.length?ps.map(p=>label(p)).join(', '):undefined},!ps.length?null:most?[ps.slice(0,most).map(p=>el('button',{type:'button',class:'p slate',on:{click:()=>personWindow(p)}},name(p))),ps.length>most?el('span',{class:'more'},'+'+(ps.length-most)):null]:el('span',{class:'n'},String(ps.length)));})];}
function grid(ds=shownDays()):HTMLElement{
  const mo=tight(),g=frame('grid',firstCol(),mo?(phone.matches?26:28):wideOr(phone.matches?124:138,92),0,'Duty',ds,true),within=new Set(ds),all=D.sessions.filter(s=>within.has(s.d)&&passes(s));
  const parted=(xs:PageSession[],kind:string):[string,{h:string;list:PageSession[]}][]=>{const by=new Map<string,{h:string;list:PageSession[]}>();for(const s of xs){const [k,h]=groupKey(s,kind);if(!by.has(k))by.set(k,{h,list:[]});by.get(k)!.list.push(s);}const order=byGroup(kind,k=>by.get(k)!.list.length);return [...by].sort((a,b)=>order(a[0],b[0]));};
  const q=fold(U.q.trim()),then=U.gthen!==U.group&&U.group!=='none'?U.gthen:'none',said=[U.group,then];
  // One line for each duty at its time and place, in the order chosen; those alike in the order of the day.
  const lines=(list:PageSession[],k:string)=>{const of=new Map<string,PageSession[]>();for(const s of list){const id=lineOf(s,said);of.set(id,[...(of.get(id)||[]),s]);}
    const short=(xs:PageSession[])=>xs.reduce((a,s)=>a+(s.o||0)+(s.g?1:0),0),way=byHand()?(a:[string,PageSession[]],b:[string,PageSession[]])=>placeOf('lines',k+a[0])-placeOf('lines',k+b[0]):inTurn<[string,PageSession[]]>(U.sorts.grid,{time:(a,b)=>collated(time(a[1][0]),time(b[1][0])),duty:(a,b)=>collated(duty(a[1][0]),duty(b[1][0])),place:(a,b)=>collated(place(a[1][0]),place(b[1][0])),open:(a,b)=>short(a[1])-short(b[1])},()=>0);
    for(const [id,xs] of [...of].sort((a,b)=>way(a,b)||collated(a[0],b[0]))){const f=xs[0],own=movable('lines',k+id,k),make=()=>[
      el('div',{class:'r',role:'rowheader',...own,'data-words':duty(f),tabindex:0},grip(),el('b',{},said.includes('duty')?place(f)||service(f)||duty(f):duty(f)),shows('time')&&time(f)?el('small',{},time(f)):null,!said.includes('service')&&service(f)?el('small',{},service(f)):null,shows('place')&&!said.includes('place')&&!said.includes('duty')&&place(f)?el('small',{},place(f)):null),
      ...ds.map(d=>el('div',{class:'c'+(weekend(d)?' we':''),role:'cell'},xs.filter(s=>s.d===d).map(s=>mo?square(s,d):block(s,says(s,U.max)))))];
      // Where a name was searched for, the others are dimmed: such a row is drawn for that search alone.
      g.append(...(mo||!ofPerson.length&&(!q||xs.every(s=>finds(s,q)))?row([k,id,...xs.map(s=>numberOf.get(s))].join('|'),make):make()));}};
  g.append(...awayRows(ds,q));
  for(const [k,{h,list}] of parted(all,U.group)){
    if(U.group!=='none'){g.append(band(k,k,plural(list.length,'session'),h,{kind:U.group}));if(folded.has(U.view+k))continue;}
    if(then==='none'){lines(list,k);continue;}
    for(const [k2,x] of parted(list,then)){const at=k+'\n'+k2;g.append(band(at,k2,plural(x.list.length,'session'),x.h,{sub:true,kind:then,within:k}));if(!folded.has(U.view+at))lines(x.list,at);}}
  return all.length?g:nothing();}

/** A person's duties that count, of the days asked for; a target is set for the whole rota, so beside one the hours are of all of it. */
const counted=(who:Who,ds?:Set<number>)=>dutiesOf(who).filter(({s,w})=>s.x!=='closed'&&!gone(w)&&(!ds||ds.has(s.d)));
function partsOf(mine:Duty[],by:(x:Duty)=>[string,string?],hue_:(x:Duty)=>string,n:(x:Duty)=>number,says:(n:number)=>string):LoadPart[]{
  const m=new Map<string,LoadPart&{times:number}>();for(const x of mine){const [words,note]=by(x);if(!words)continue;const k=words+'|'+(note||''),p=m.get(k)||{words,...(note?{note}:{}),hue:hue_(x),n:0,times:0};p.n+=n(x);p.times++;m.set(k,p);}
  return [...m.values()].map(p=>({...p,says:says(p.n)}));}
const hueAt=(x:Duty)=>hue(x.s,x.w),byDuty=(x:Duty):[string,string?]=>[duty(x.s),service(x.s)],timesOf=(l:PersonLoad)=>(l.also||l).parts.reduce((a,x)=>a+(x.times||0),0);
/** Somebody's hours over the days asked for, against their target where the page has one. The check counts a target's hours itself: they
 *  are these duties' only where the target is of every duty and the two come to the same. Otherwise each stands on its own. Where the
 *  page has no hours, only a target says any: whoever has none has their duties counted, never nought hours. */
function loadOf(who:Who,ds?:Set<number>):PersonLoad{const goal=goalOf.get(who.p),mine=counted(who,D.goal?undefined:ds),parts=partsOf(mine,byDuty,hueAt,x=>has.hours?hoursOf(x.s,x.w):1,n=>has.hours?loadNumber(n)+' h':''),sum=parts.reduce((a,x)=>a+x.n,0);
  const shown:PersonLoad=has.hours?{name:'Hours',unit:'h',have:sum,parts}:{name:'Duties',unit:'',have:mine.length,parts};
  if(!goal)return has.hours?shown:{name:'Hours',unit:'h',have:0,parts:[],unknown:true,also:shown};
  const {note,full,some}=goal[4]||{},target={amount:goal[2],over:goal[1]-goal[2]>1e-9,period:goal[3],...(note?{note}:{}),...(full?{full}:{})},same=has.hours&&!some&&Math.abs(sum-goal[1])<.05;
  return {name:'Hours',unit:'h',have:goal[1],target,...(same?{parts}:{parts:undivided(),also:has.hours?{...shown,name:'Shown here'}:shown})};}
/** What the last column counts of a person over the days asked for: a part for each duty, or its two kinds. */
function sideOf(who:Who,ds:Set<number>):PersonLoad{const kind=SIDES.find(x=>x.key===U.side)||SIDES[1],two=kind.two?.();
  if(kind.key==='hours')return loadOf(who,ds);
  const mine=counted(who,ds),each=()=>1;
  if(two){const [a,b,test]=two,n=mine.filter(test).length;return {name:pairWords(kind.label),unit:'',have:mine.length,parts:[{words:a,hue:'one',n,says:String(n)},{words:b,hue:'two',n:mine.length-n,says:String(mine.length-n)}]};}
  const parts=kind.key==='services'?partsOf(mine,x=>[service(x.s)],hueAt,each,()=>''):partsOf(mine,byDuty,hueAt,each,()=>'');
  return {name:kind.label,unit:'',have:kind.key==='services'?parts.length:mine.length,parts};}
/** Two kinds are said as two figures, each in its own colour. */
const twinOf=(l:PersonLoad)=>l.parts[0]?.hue==='one'?l.parts[0].n:0,isTwin=()=>!!SIDES.find(x=>x.key===U.side)?.two;
const figures_=(l:PersonLoad):Kid[]=>isTwin()?l.parts.map(p=>el('b',{class:p.hue},p.says)):[el('b',{class:l.target?.over?'over':undefined},l.target?.over?icon('warn'):null,loadText(l,U.num))];
/** A bar with nothing in it says its figure. */
const drawnLoad=(l:PersonLoad,most:number,joined=false):Kid[]=>{const bare=!l.have&&!l.target,says=U.bar==='bar'&&!bare?null:figures_(l);return [U.bar==='number'||bare&&(U.bar==='bar'||l.unknown)?null:loadBar(el,l,most),says&&joined?el('span',{},says):says];};
/** Its head: what is counted, one word or two, each beside its colour; it opens all there is to choose of the column. */
const sideHead=():Kid=>{const kind=SIDES.find(x=>x.key===U.side)||SIDES[1],two=kind.two?.(),[r]=U.sorts.staff,by=U.side==='hours'?'hours':'side',on=r?.by===by;return el('button',{type:'button',class:'sorter'+(on?' on':''),'aria-haspopup':'dialog','data-tip':'Count, look and order',on:{click:(e:Event)=>openPanel('last',e.currentTarget as HTMLElement)}},two?[two[0],two[1]].map((w,i)=>el('span',{class:'twin'},el('i',{class:i?'two':'one'}),w)):kind.label,icon(on&&!r.desc?'up':'down'));};
interface Team{k:string;sub:string;ps:Who[];/** People in the whole group. */n:number;/** The group is a supervision team and its supervisor heads the rows: their name is not said above them again. */led:boolean}
function staffList(days=shownDays(),aside=false):Team[]{const q=fold(U.q.trim()),ds=new Set(days),by=new Map<string,Map<string,Who[]>>(),then=U.people!=='none'&&U.then!==U.people?U.then:'none',heads=(x:Who)=>Number(D.people[x.p].n===x.t);
  D.people.forEach((_,p)=>{if(q&&!hit(p,q)&&!byPerson[p].some(({s})=>ds.has(s.d)&&finds(s,q)))return;if(narrowed()&&!passesOne(p,ds))return;
    for(const k of teamsOf(U.people,p,ds)){if(!aside&&hidden(U.people,k))continue;if(!by.has(k))by.set(k,new Map());const at=by.get(k)!;
      for(const k2 of teamsOf(then,p,ds)){const of=(kind:string)=>U.people===kind?k:then===kind?k2:undefined,t=of('team'),r=of('role');at.set(k2,[...(at.get(k2)||[]),{p,...(t===undefined?{}:{t}),...(r===undefined?{}:{r})}]);}}});
  const order=byPeople(ds),count=(m:Map<string,Who[]>)=>[...m.values()].reduce((a,x)=>a+x.length,0),groups=byGroup(U.people,k=>count(by.get(k)!));
  return [...by].sort((a,b)=>groups(a[0],b[0])).flatMap(([k,subs])=>{const inner=byGroup(then,k2=>subs.get(k2)!.length);
    return [...subs].sort((a,b)=>inner(a[0],b[0])).map(([sub_,ps])=>({k,sub:sub_,ps:ps.sort((a,b)=>heads(b)-heads(a)||order(a,b)),n:count(subs),led:(then==='team'||U.people==='team'&&then==='none')&&ps.some(heads)}));});}
/** A head of the table that sorts by it: pressed again, the other way. */
const sorter=(words:string|[string,string],by:string,most=false)=>{const [r]=U.sorts.staff,on=r?.by===by,name_=typeof words==='string'?words:words.join(', ');return el('button',{type:'button',class:'sorter'+(on?' on':''),'data-tip':'Sort by '+name_.toLowerCase(),on:{click:()=>set({sorts:{...U.sorts,staff:[{by,...((on?!r.desc:most)?{desc:true}:{})}]}})}},typeof words==='string'?words:words.map((w,i)=>el('span',{class:'twin'},el('i',{class:i?'two':'one'}),w)),on?icon(r.desc?'down':'up'):null);};
/** Which half of the day a duty is in: 1 before the afternoon begins, 2 after, 3 both (it goes on for two hours or more past it). */
const NOON=D.noon||'12:00',LATE=String(Number(NOON.slice(0,2))+2).padStart(2,'0')+NOON.slice(2);
const halfOf=({s,w}:Duty):0|1|2|3=>{const v=spansOf(s,w)[0];if(!v)return 0;return v.a>=NOON||v.f?2:(v.e||0)>(v.f||0)||v.b>LATE?3:1;};
const CODE=Math.min(54,Math.max(30,12+8*Math.max(0,...D.kinds.map(k=>(k.c||'').length))));
/** Whoever somebody is with on a duty, as their pill says it: a trainee their supervisor, a supervisor their trainees. Beside the team's own rows it is seen. */
const mates=(s:PageSession,w:PageSeat)=>!shows('team')?[]:w.s!==undefined?[w.s]:(s.w||[]).filter(x=>x.s===w.p).map(x=>x.p);
function staff(ds=shownDays()):HTMLElement{
  const mo=tight(),first=ds[0],end=ds.at(-1)!,list=staffList(ds),inside=new Set(ds),sides=new Map(list.flatMap(x=>x.ps).map(x=>[x,sideOf(x,inside)])),most=Math.max(1,...[...sides.values()].map(x=>x.have)),last_=U.side!=='none',few=narrowed();if(!list.length)return nothing();
  const g=frame('staff',firstCol(),mo?(phone.matches?Math.min(CODE,32):CODE):wideOr(118,90),last_?isTwin()?148:U.side==='hours'&&D.goal&&U.bar==='both'?152:120:0,sorter('Person','name'),ds,false);if(last_)g.append(el('div',{class:'h c9',role:'columnheader'},sideHead()));let last='\n';
  const colour=(kind:string,k:string)=>{const p=propOf(kind);return p&&p.values.includes(k)?hueOf(p,k):'';};
  for(const {k,sub:under,ps,n,led} of list){const at=under?k+'\n'+under:k;
    if(U.people!=='none'){if(last!==k){last=k;if(!led||under)g.append(band(k,k,String(n),colour(U.people,k),{kind:U.people}));}if(folded.has(U.view+k))continue;if(under){if(!led)g.append(band(at,under,String(ps.length),colour(U.then,under),{sub:true,kind:U.then,within:k}));if(folded.has(U.view+at))continue;}}
    const make=(who:Who)=>{const {p,t:team}=who,mine=dutiesOf(who),out:HTMLElement[]=[],x9=sides.get(who)!,rots=shows('rot')?(rotOf.get(p)||[]).filter(r=>r[1]<=end&&r[2]>=first):[],said=about(p);
      out.push(el('button',{type:'button',class:'r'+(!led?'':D.people[p].n===team?' lead':who===ps.at(-1)?' under':' under goes-on'),...movable('people',D.people[p].n,at),on:{click:()=>personWindow(p)}},grip(),el('b',{},name(p),marksOver(mine.filter(x=>inside.has(x.s.d)))),said?el('small',{},said):null));
      const on=(d:number)=>mine.filter(x=>x.s.d===d),halved=U.two==='half'&&ds.some(d=>{const hs=on(d).map(halfOf);return hs.length>1&&hs.includes(1)&&hs.includes(2)&&!hs.includes(3)&&!hs.includes(0);});
      const chip_=({s,w}:Duty)=>{const off=gone(w),role=shows('team')?roleOf(s,w):'',withs=mates(s,w),signs=marksOf(w),notes=[withs.length?(role==='tr'?'With ':'Supervising ')+withs.map(x=>label(x)).join(', '):'',...signs.map(m=>MARKS[m][1]),off?MARKS.A[1]:offOn(s.d)?'Away on this day':'',w.m?.includes('N')?MARKS.N[1]:'',w.n||''];
        return el('button',{type:'button',class:`k ${tone(s,w)}${role?' '+role:''}${nightOf(s,w)?' night':''}${off?' gone':''}${w.n?' need':''}${few&&!(fits(s)&&fitsOn(s,w))?' dim':''}${!mo&&(off||w.n)?' tall':''}${!mo&&!led&&withs.length?' duo':''}${offOn(s.d)&&!off?' clash':''}${signs.length?' marked':''}`,vars:signs.length?{'--m':signs.length}:undefined,'data-of':s.d,'data-with':(s.w||[]).length>1?numberOf.get(s):undefined,'data-tip':[duty(s),service(s),time(s,w),...notes].filter(Boolean).join(' · '),'aria-label':[duty(s),service(s),time(s,w),fmt(s.d,{day:'numeric',month:'long'}),...notes].filter(Boolean).join(', '),on:{click:()=>sessionWindow(s)}},
        el('bdi',{},!mo&&U.clock==='on'&&spansOf(s,w)[0]?el('small',{},spansOf(s,w)[0].a+' '):null,mo?code(s):duty(s)),signs.length?el('span',{class:'mks'},signs.map(m=>raised(m))):null,!mo&&!led&&withs.length?el('small',{class:'mate'},icon(role==='tr'?'with':'team'),el('bdi',{},label(withs[0])),withs.length>1?el('span',{},'+'+(withs.length-1)):null):null,off&&!mo?el('em',{},MARKS.A[0]):null,w.n&&!mo?el('em',{},w.n):null);};
      // Who has a morning and an afternoon on one day has both halves on every day, so a free one is seen.
      const cell=(xs:Duty[]):Kid=>{const hs=xs.map(halfOf);if(!halved||!xs.length)return xs.map(chip_);
        if(hs.some(h=>!h||h===3))return el('span',{class:'whole'},xs.map(chip_));
        return [1,2].map(h=>el('span',{class:'half'},xs.filter((_,i)=>hs[i]===h).map(chip_)));};
      // Over so many cells, with the lines between them.
      const across=(n:number)=>`calc(${n*100}% + ${n-1}px)`;
      // A rotation is a band over its days, drawn from the cell it begins in; every cell of the row leaves it its room.
      const aways=shows('away')?(awayOf.get(p)||[]).filter(([a,b])=>b>=first&&a<=end):[],runs=(d:number)=>rots.filter(r=>Math.max(first,r[1])===d).map(r=>{const b=Math.min(end,r[2]);return el('span',{class:`rot ${r[4]}${r[1]<first?' before':''}${r[2]>end?' after':''}`,'data-tip':`Rotation · ${r[3]}`,vars:{'--w':across(b-d+1)}},icon('rot'),el('bdi',{},r[3]));});
      const alone=rots.length>0&&!aways.length&&!mine.some(x=>inside.has(x.s.d)),room=rots.length&&!alone?' rr':alone?' alone':'',heads=led&&D.people[p].n===team?' led':'';
      const offOn=(d:number)=>aways.some(([a,b])=>d>=a&&d<=b),free=(d:number)=>offOn(d)&&!mine.some(x=>x.s.d===d);
      // A band for each run of days away without a duty; a duty on such a day keeps its own pill, marked.
      const leave=(d:number):Kid=>{if(!free(d)||d>first&&free(d-1))return null;let e=d;while(e<end&&free(e+1))e++;const n=e-d+1;
        return el('span',{class:'off',role:'img','data-tip':'Away','aria-label':`Away, ${fmt(d,{day:'numeric',month:'long'})} to ${fmt(e,{day:'numeric',month:'long'})}`,vars:{'--w':across(n)}},icon('leave'),n>(mo?2:0)?el('span',{},'Away'):null);};
      for(const d of ds)out.push(el('div',{class:'c'+(weekend(d)?' we':'')+(halved?' halves':'')+room+heads,role:'cell'},runs(d),leave(d),cell(on(d))));
      if(last_){const b=el('button',{type:'button','aria-haspopup':'dialog','aria-label':`${label(p)}, ${loadWords(x9)}`,on:{click:(e:Event)=>loadPanel(p,x9,e.currentTarget as HTMLElement)}},drawnLoad(x9,most));CARDS.set(b,()=>loadCard(el,x9));out.push(el('div',{class:'load'+(isTwin()?' pair':'')+' as-'+U.bar+heads,role:'cell'},b));}
      return out;};
    for(const x of ps)g.append(...(few?make(x):row(`${x.p}|${x.t??''}|${x.r??''}|${led}|${x===ps.at(-1)}`,()=>make(x))));}
  return g;}

function cover(ds=shownDays()):HTMLElement{
  const mo=tight(),within=new Set(ds),xs=D.sessions.filter(s=>within.has(s.d)&&s.q&&passes(s));if(!xs.length)return nothing();
  const g=frame('cover',firstCol(),mo?28:wideOr(104,72),120,U.group==='none'?'Everything':pairWords(GROUPS.find(x=>x[0]===U.group)![1]),ds,true);g.append(el('div',{class:'h c9',role:'columnheader'},'Filled'));
  const by=new Map<string,{h:string;list:PageSession[]}>();for(const s of xs){const [k,h]=groupKey(s);if(!by.has(k))by.set(k,{h,list:[]});by.get(k)!.list.push(s);}
  // One more than needed here fills no place there: with a place open, only filled places are counted.
  const cell=(list:PageSession[])=>{const all=list.reduce((a,s)=>a+s.q![0],0),need=list.reduce((a,s)=>a+s.q![1],0),open=list.reduce((a,s)=>a+(s.o||0),0),filled=list.reduce((a,s)=>a+Math.min(s.q![0],s.q![1]),0),gaps=gapWords(list),lack=open>0||filled<need,have=lack?filled:all,short=lack||gaps.length>0;
    return {filled,need,short,node:!list.length?null:el('div',{class:'q'+(short?' short':have>need?' over':''),'data-tip':`${have} of ${need} places filled${open?` · ${open} open`:have>need?` · ${have-need} over`:''}${gaps.map(g=>' · '+g).join('')}`},mo&&!short&&have===need?el('i',{role:'img','aria-label':'All places filled'}):mo?lack?String(open||need-have):gaps.length?'!':'+'+(have-need):`${have}/${need}${gaps.length?' !':''}`)};};
  const share=(list:PageSession[])=>{const x=cell(list);return x.filled/Math.max(1,x.need);};
  const alike=byGroup(U.group,k=>by.get(k)!.list.length),way=byHand()?(a:string,b:string)=>placeOf('by:'+U.group,a)-placeOf('by:'+U.group,b)||alike(a,b):inTurn<string>(U.sorts.cover,{name:alike,open:(a,b)=>share(by.get(a)!.list)-share(by.get(b)!.list)},alike);
  for(const [k,{h,list}] of [...by].sort((a,b)=>way(a[0],b[0]))){const all=cell(list);
    g.append(el('div',{class:'r '+h,role:'rowheader',...movable('by:'+U.group,k),tabindex:0},grip(),el('b',{},h?el('i',{class:'dot'}):null,k||'Everything')),...ds.map(d=>el('div',{class:'c'+(weekend(d)?' we':''),role:'cell','data-of':d},cell(list.filter(s=>s.d===d)).node)),
      el('div',{class:'load',role:'cell'},loadBar(el,{name:'',unit:'',have:all.filled,parts:[{words:'',hue:all.short?'coral':'green',n:1}],target:{amount:Math.max(1,all.need),over:false}}),el('b',{},Math.floor(all.filled/Math.max(1,all.need)*100)+'%')));}
  return g;}
/** Says why it is empty, and offers the way back only where there is one. */
const nothing=()=>{const less=!!U.q||narrowed()||U.hidden.length>0;return el('div',{class:'none'},icon(less?'filter':'week'),el('p',{},less?'No session matches the filter in these days.':'No sessions in these days.'),less?el('button',{type:'button',class:'btn edge',on:{click:reset}},'Clear filter'):null);};

/** A phone reads one day at a time, or its people as a list; a grid of days would be too small to read or press. */
function agenda(d:number):HTMLElement{const box=el('div',{class:'list'}),all=D.sessions.filter(s=>s.d===d&&passes(s)),by=new Map<string,{h:string;list:PageSession[]}>();
  for(const s of all){const [k,h]=groupKey(s);if(!by.has(k))by.set(k,{h,list:[]});by.get(k)!.list.push(s);}
  const order=byGroup(U.group,k=>by.get(k)!.list.length);
  for(const [k,{h,list}] of [...by].sort((a,b)=>order(a[0],b[0])))box.append(k?el('h3',{class:h},h?el('i'):null,el('bdi',{},k)):'',...list.sort((a,b)=>(a.a||'').localeCompare(b.a||'')).map(s=>el('button',{type:'button',class:'s '+tone(s),on:{click:()=>sessionWindow(s)}},el('strong',{},el('span',{},duty(s)),shows('time')?el('small',{},time(s)):null),
    U.view==='cover'?el('span',{},s.q?`${s.q[0]} of ${s.q[1]} places filled`:'',s.g?[' ',el('b',{class:'open'},s.g)]:null):has.people||has.open||has.gap?names(s,99):null,shows('place')&&place(s)?el('small',{class:'at'},place(s)):null)));
  const off=narrowed()||!shows('away')?[]:awayOn(d,fold(U.q.trim()));if(off.length)box.append(el('h3',{class:'leave'},icon('leave'),'Away',el('small',{},String(off.length))),el('div',{class:'outs'},off.map(p=>el('button',{type:'button',class:'who-out',on:{click:()=>personWindow(p)}},name(p)))));
  return all.length||off.length?box:nothing();}
function roll():HTMLElement{const box=el('div',{class:'list'+(byHand()?' own':'')}),list=staffList(),inside=new Set(shownDays()),sides=new Map(list.flatMap(x=>x.ps).map(x=>[x,sideOf(x,inside)])),most=Math.max(1,...[...sides.values()].map(x=>x.have));
  for(const {k,sub:under,ps,led} of list)box.append(k&&!led?el('h3',{},[k,under].filter(Boolean).join(' · '),el('small',{},String(ps.length))):'',...ps.map(who=>{const {p}=who,x=sides.get(who)!,said=about(p);
    return el('button',{type:'button',class:'person'+(!led?'':D.people[p].n===who.t?' lead':' under'),...movable('people',D.people[p].n,k+'\n'+under),on:{click:()=>personWindow(p)}},el('b',{},grip(),name(p),marksOver(dutiesOf(who).filter(x=>inside.has(x.s.d))),said?el('small',{},said):null),U.side==='none'?null:drawnLoad(x,most,true));}));
  return list.length?box:nothing();}

/** What the marks, codes and colours drawn now mean, a list for each. Words that stand in the view itself are not said again. */
function keys():[string,HTMLElement[]][]{const mo=tight(),table=!listed(),ds=new Set(shownDays()),xs=D.sessions.filter(s=>ds.has(s.d)&&passes(s)),at=U.view,month=mo&&table,
    seen=new Set(xs.flatMap(s=>(s.w||[]).flatMap(w=>[...(w.m||'')]))),mark=(cls:string,sign:string,text:string)=>el('span',{},el('b',{class:cls},sign),text);
  const codes=new Map<string,HTMLElement>(),hues=new Map<string,HTMLElement>();
  if(at==='staff'&&month)for(const k of [...new Set(xs.map(kindOf))])if(k?.c&&k.n)codes.set(k.c+' '+k.n,el('span',{},el('b',{class:'code'+(k.night?' night':'')},el('bdi',{},k.c)),el('bdi',{},k.n)));
  const p=byColour;if(p&&at!=='cover'&&!(at==='grid'&&U.group===p.key))for(const s of xs)for(const w of p.who?s.w||[]:[NOBODY])for(const v of valsOf(p,s,w).slice(0,1))if(v&&!hues.has(v))hues.set(v,el('span',{class:hueOf(p,v)},el('i'),el('bdi',{},v)));
  for(const r of U.paints)if(r.v.length&&at!=='cover'){const q=propOf(r.p)!,words=q.values.filter(v=>r.v.includes(idOf(q,v))).map(v=>saysOf(q,v)).join(', ');hues.set('\n'+words,el('span',{class:r.h},el('i'),el('bdi',{},words)));}
  const sorted=(m:Map<string,HTMLElement>)=>[...m].sort((a,b)=>collated(a[0],b[0])).map(x=>x[1]),open=has.open&&at!=='staff'&&(at!=='cover'||table),
    roles=new Set(at==='cover'||month||!shows('team')?[]:xs.flatMap(s=>(s.w||[]).map(w=>roleOf(s,w)))),
    marks=[roles.has('sup')?el('span',{class:'slate'},el('b',{class:'p sup'},'Name'),'Supervisor'):null,roles.has('tr')?el('span',{class:'slate'},el('b',{class:'p tr'},'Name'),'Trainee, beneath their supervisor'):null,at!=='cover'&&!(at==='grid'&&month)&&shows('marks')?RAISED.filter(m=>seen.has(m)).map(m=>el('span',{},raised(m),MARKS[m][1])):[],at==='grid'&&!month?[...seen].filter(m=>MARKS[m]&&'AN'.includes(m)).map(m=>mark('code',MARKS[m][0],MARKS[m][1])):seen.has('A')&&table&&at!=='cover'?[at==='staff'?mark('code gone','D',MARKS.A[1]):mark('code part','2','Someone on it is absent')]:[],
      at==='grid'&&month?mark('code','3','People on it'):null,open?mark('openkey'+(month?at==='cover'?' soft':' firm':''),month?'1':'1 open','Open places'):null,
      // In the compact squares the edge alone says it; everywhere else the mark or the words do.
      has.gap&&at!=='staff'&&table?mark('openkey'+(month?at==='cover'?' soft':' firm':''),month&&at==='grid'?'3':'!',GAPS.join(' · ')):null,
      at==='staff'&&month&&xs.some(s=>s.w?.some(w=>w.n))?mark('code need','D','Supervisor missing or over their limit'):null,
      at==='staff'&&table&&D.away&&shows('away')?el('span',{class:'slate'},el('i',{class:'offkey'}),'Away'):null,at==='staff'&&table&&main.querySelector('.k.clash')?mark('code clash','D','Duty on a day away'):null,at==='staff'&&table&&main.querySelector('.half')?el('span',{},el('i',{class:'halfkey'}),`Above: before ${NOON} · below: after · between: both`):null,at==='staff'&&table&&D.rot&&shows('rot')?el('span',{class:'violet'},el('i',{class:'offkey'}),'Rotation'):null,at==='staff'&&D.goal?el('span',{},el('i',{class:'aim'}),'Target'):null].flat().filter((x):x is HTMLElement=>!!x);
  return ([['Marks',marks],['Duties',sorted(codes)],['Colours',sorted(hues)]] as [string,HTMLElement[]][]).filter(x=>x[1].length);}
/** The key is opened from the foot and stands beside the schedule, which can still be read and moved; paper has all of it. */
function key():void{const parts=keys();keyRow.replaceChildren(...parts.map(([,xs])=>el('div',{},xs)));
  keyBox.replaceChildren(el('header',{},el('h2',{},'Key'),el('button',{type:'button',class:'ib shut','aria-label':'Close key',on:{click:()=>{showKey(false);keyButton.focus();}}},icon('close'))),...parts.map(([t,xs])=>el('div',{class:'keys'},parts.length>1?el('small',{},t):null,xs.map(x=>x.cloneNode(true)))),el('p',{},madeOf()));}
const madeOf=()=>[`Made ${D.made}`+(D.by?' by '+D.by:''),D.rev!==undefined?`Revision ${D.rev}`:''].filter(Boolean).join(' · ');
function showKey(on:boolean):void{keyBox.hidden=!on;keyButton.setAttribute('aria-expanded',String(on));}
/** How much of the shown days is covered: only sessions whose places are counted can be, and the tip says how many are not. */
function sums():void{const ds=new Set(shownDays()),xs=D.sessions.filter(s=>ds.has(s.d)&&s.x!=='closed'&&passes(s));
  // All of them beside their two kinds would be said twice.
  const list=FIGURES.filter(f=>f.ok&&U.sum.includes(f.key)&&!(f.key==='covered'&&paired()&&U.sum.includes('one')&&U.sum.includes('two')&&U.sum===FIRST.sum)).flatMap(f=>{const n=f.of(xs);return n?[{f,n}]:[];});
  const said=({f,n:[n,of]}:typeof list[number])=>of===undefined?`${n} ${f.label().toLowerCase()}`:`${n} of ${of} ${f.label().toLowerCase()} covered`;
  sum.replaceChildren(...list.map(x=>el('span',{class:'figure','data-tip':said(x)},el('span',{},x.f.label()),x.n[1]===undefined?null:el('i',{class:'meter','aria-hidden':'true',vars:{'--p':x.n[0]/Math.max(1,x.n[1])*100+'%'}}),el('span',{},el('b',{},String(x.n[0])),x.n[1]===undefined?null:`/${x.n[1]}`))));sum.hidden=!list.length;
  // What the bar has no room for is told by the figure before it, never cut.
  if(!phone.matches){const kids=[...sum.children] as HTMLElement[];while(kids.length>1&&sum.offsetWidth>sumPlace.clientWidth){const off=kids.pop()!;off.remove();kids.at(-1)!.dataset.tip+=' · '+off.dataset.tip;}}}
const monthWords=(d:number)=>fmt(d,{month:'long',year:'numeric'}),daysWords=(ds:number[])=>ds.length>1?`${fmt(ds[0],{day:'numeric',...(D.days[ds[0]].slice(5,7)===D.days[ds.at(-1)!].slice(5,7)?{}:{month:'short'})})} – ${fmt(ds.at(-1)!,{day:'numeric',month:'short'})}`:fmt(ds[0],{day:'numeric',month:'short'});
let placed='';
function draw():void{
  ofSession=SIFT.filter(p=>!p.who&&U.on[p.key]);ofPerson=SIFT.filter(p=>p.who&&U.on[p.key]);byColour=propOf(U.colour);
  label=shortened();const ds=shownDays();if(!ds.includes(picked))picked=ds.includes(today)?today:ds[0];
  const now=JSON.stringify([{...U,q:''},ds[0],phone.matches]),place_=[U.view,U.span,U.cells,ds[0],listed()].join();if(now!==rowsOf){rows.clear();rowsOf=now;}
  drawTabs();datePick.value=`${U.span} ${step()}`;
  title=U.span==='month'?monthWords(ds[0]):daysWords(ds);
  $<HTMLButtonElement>('.step .ib').disabled=!step();$<HTMLButtonElement>('.step .ib:last-child').disabled=step()===steps().length-1;
  pillRow();
  strip.hidden=!listed()||U.view==='staff';if(!strip.hidden){strip.replaceChildren(...ds.map(d=>el('button',{type:'button','aria-pressed':d===picked,'aria-label':fmt(d,{weekday:'long',day:'numeric',month:'long'}),on:{click:()=>{picked=d;draw();}}},fmt(d,{weekday:'short'}),el('b',{},fmt(d,{day:'numeric'})),el('u',{class:D.sessions.some(s=>s.d===d&&lacks(s)&&inView(s))?'short':undefined}))));strip.querySelector('[aria-pressed=true]')?.scrollIntoView({block:'nearest',inline:'center'});}
  const y=main.scrollTop,x=main.scrollLeft;main.replaceChildren(listed()?U.view==='staff'?roll():agenda(picked):table());if(phone.matches)main.prepend(sum);else sumPlace.append(sum);main.scrollTop=y;main.scrollLeft=x;key();sums();
  // A month opens at the day the reader was on, not at its first.
  if(placed!==place_){placed=place_;const day=main.querySelector<HTMLElement>(`.h[data-day="${at}"]`);main.scrollLeft=day?day.offsetLeft-firstCol():0;}}
const table=(ds?:number[]):HTMLElement=>U.view==='grid'?grid(ds):U.view==='staff'?staff(ds):cover(ds);
function set(next:Partial<State>):void{Object.assign(U,next);keep('view',{...U,q:''});draw();}
function reset():void{input.value='';set({q:'',on:{},not:[],hidden:[]});}
const flip=(list:readonly string[],v:string)=>list.includes(v)?list.filter(x=>x!==v):[...list,v];
function toggle(k:string,v:string):void{const on={...U.on,[k]:flip(U.on[k]||[],v)};if(!on[k].length)delete on[k];set({on,not:U.not.filter(x=>x in on)});}
/** Few by name, many by number. */
const brief=(xs:string[])=>xs.length<3?xs.join(', '):`${xs[0]} +${xs.length-1}`;
const chosenOf=(p:Prop)=>p.values.filter(v=>U.on[p.key]?.includes(idOf(p,v))).map(v=>saysOf(p,v)),filterWords=(p:Prop)=>(U.not.includes(p.key)?'not ':'')+brief(chosenOf(p));
const sortWords=()=>{const rs=U.sorts[U.view],named=rs.map(r=>SORTS[U.view].find(x=>x[0]===r.by)![1]);return rs.length?brief(named):MINE;};
/** Every group of the days shown, those hidden too: its name, its colour and how much is in it. */
function groupsNow():[string,string,number][]{const kind=grouped(),out=new Map<string,[string,string,number]>();if(kind==='none')return [];
  if(U.view==='staff'){const p=propOf(kind);for(const x of staffList(shownDays(),true))out.set(x.k,[x.k,p?.values.includes(x.k)?hueOf(p,x.k):'',x.n]);return [...out.values()];}
  const ds=new Set(shownDays());for(const s of D.sessions)if(ds.has(s.d)&&(U.view!=='cover'||s.q)&&passes(s,true)){const [k,h]=groupKey(s),x=out.get(k)||[k,h,0];x[2]++;out.set(k,x);}
  const order=byGroup(kind,k=>out.get(k)![2]);return [...out.values()].sort((a,b)=>order(a[0],b[0]));}
/** Below the bar, and only while something is sorted, narrowed or hidden: each says what it does, and a press changes it there. */
function pillRow():void{const pill_=(k:keyof typeof ICONS,words:string,page:string)=>{const b=el('button',{type:'button',class:'chip on','aria-haspopup':'dialog',on:{click:()=>openPanel(page,b)}},icon(k),el('bdi',{},words),icon('fold'));return b;};
  const rs=U.sorts[U.view],sorted=JSON.stringify(rs)!==JSON.stringify(FIRST.sorts[U.view]),sifted=[...ofSession,...ofPerson],away=U.hidden.length?groupsNow().filter(g=>hidden(grouped(),g[0])).length:0,any=sorted||sifted.length>0||away>0||!!U.q;
  pills.hidden=!any;pills.replaceChildren(...(any?[U.q?el('span',{class:'chip'},icon('find'),el('bdi',{},U.q),el('button',{type:'button','aria-label':'Remove '+U.q,on:{click:()=>{input.value='';set({q:''});}}},icon('close'))):'',
    sorted?pill_(!rs.length?'grip':rs.length>1?'sort':rs[0].desc?'down':'up',sortWords(),'sort'):'',...sifted.map(p=>pill_(p.icon,`${p.label}: ${filterWords(p)}`,'where\n'+p.key)),away?pill_('hide',plural(away,'group')+' hidden','group'):'',
    SIFT.length?el('button',{type:'button',class:'add','aria-label':'Add filter','aria-haspopup':'dialog',on:{click:(e:Event)=>openPanel('filter',e.currentTarget as HTMLElement)}},icon('plus'),'Filter'):'',el('button',{type:'button',class:'reset',on:{click:()=>{input.value='';set({q:'',on:{},not:[],hidden:[],sorts:{...U.sorts,[U.view]:FIRST.sorts[U.view]}});}}},'Reset')]:[]));
  for(const [n,at] of [['.sift',sifted.length],['.sorts',sorted?Math.max(1,rs.length):0]] as [string,number][]){const c=document.querySelector<HTMLElement>(n+' .count');if(c){c.textContent=String(at);c.hidden=!at;}}}

// ---- Windows ----
const dialog=el('dialog',{on:{click:(e:Event)=>{if(e.target===dialog)dialog.close();}}}) as HTMLDialogElement;
const closeButton=()=>el('button',{type:'button',class:'ib shut','aria-label':'Close',on:{click:()=>dialog.close()}},icon('close'));
function open(cls:string,...kids:Kid[]):void{hideTip();showKey(false);dialog.className=cls;dialog.replaceChildren(el('div',{class:'pane'},...kids));if(!dialog.open)dialog.showModal();dialog.querySelector('.pane')!.scrollTop=0;}
const tag=(t:string,h:string)=>el('span',{class:'tag '+h},el('bdi',{},t));
function sessionWindow(s:PageSession):void{open('side',el('header',{},el('div',{},el('h2',{},duty(s)),el('p',{},[fmt(s.d,{weekday:'long',day:'numeric',month:'long'}),time(s)].filter(Boolean).join(' · ')),service(s)?tag(service(s),D.services[s.s!].h):null,s.x==='closed'?tag('Closed','slate'):s.x==='published'?tag('Published','slate'):null),closeButton()),
  place(s)||s.q||lacks(s)?el('div',{class:'sec facts'},place(s)?el('div',{},el('small',{},'Location'),el('bdi',{},place(s))):null,s.q?el('div',{},el('small',{},'Places filled'),`${s.q[0]} of ${s.q[1]}`):null,s.o?el('div',{},el('small',{},'Open'),el('b',{class:'open'},String(s.o))):null,s.g?el('div',{},el('small',{},'Also needed'),el('b',{class:'open'},s.g.replace(/^Needs (.)/,(_,c:string)=>c.toUpperCase()))):null):null,
  has.who?el('div',{class:'sec'},(s.w||[]).map(w=>el('button',{type:'button',class:'up'+(w.s!==undefined?' under':'')+(gone(w)?' gone':''),on:{click:()=>personWindow(w.p)}},el('span',{},el('b',{},el('bdi',{},D.people[w.p].n),RAISED.filter(m=>w.m?.includes(m)).map(m=>raised(m))),el('small',{},[w.v?time(s,w):'',D.people[w.p].r,...[...(w.m||'')].map(m=>MARKS[m]?.[1]),w.n].filter(Boolean).join(' · '),w.s!==undefined?[' · with ',el('bdi',{},D.people[w.s].n),goneFrom(s,w.s)?' (absent)':'']:null)),icon('right'))),s.more?el('p',{class:'more'},'+'+plural(s.more,'other')):null,s.kept?el('p',{class:'more'},NOT_SHOWN):!s.w?.length&&!s.more&&s.x!=='closed'?el('p',{class:'more'},'No one'):null):null);}
/** The card of a person's bar, kept open: it leads to the person, and to what the column counts and how. */
function loadPanel(p:number,l:PersonLoad,by:HTMLElement):void{near(by);open('menu',el('header',{},el('h2',{},name(p)),closeButton()),el('div',{class:'sec'},loadCard(el,l)),
  el('div',{class:'tiles'},tile('Open '+label(p),'Person','staff',()=>personWindow(p)),tile('Count, look and order','Column','figures',()=>openPanel('last',by))));delete dialog.dataset.at;}
function personWindow(p:number):void{const o=D.people[p],mine=byPerson[p],ds=shownDays(),month=months[Math.max(0,months.findIndex(([a,b])=>ds[0]>=a&&ds[0]<=b))],pad=(weekday(month[0])-D.week+7)%7;
  const by=new Map<number,Duty[]>();for(const x of mine)by.set(x.s.d,[...(by.get(x.s.d)||[]),x]);const next=mine.filter(x=>lastDay(x)>=Math.max(ds[0],today));
  open('side',el('header',{},el('div',{},el('h2',{},el('bdi',{},o.n)),o.r||o.g?el('p',{},[o.r,o.g].filter(Boolean).join(' · ')):null,(o.t||[]).map(([t,h])=>tag('#'+t,h))),closeButton()),
    el('div',{class:'sec'},loadCard(el,has.hours||D.goal?loadOf({p}):{name:'Duties',unit:'',have:counted({p}).length,parts:partsOf(counted({p}),byDuty,hueAt,()=>1,()=>'')})),
    el('div',{class:'sec'},el('div',{class:'cal'},Array.from({length:7},(_,i)=>el('span',{},new Intl.DateTimeFormat('en-GB',{weekday:'narrow',timeZone:'UTC'}).format(new Date(Date.UTC(2024,0,1+(D.week+i)%7))))),Array.from({length:pad},()=>el('span')),
      Array.from({length:month[1]-month[0]+1},(_,i)=>{const d=month[0]+i,xs=by.get(d)||[],away=(awayOf.get(p)||[]).some(([a,b])=>d>=a&&d<=b);return el(xs.length?'button':'div',{...(xs.length?{type:'button',on:{click:()=>sessionWindow(xs[0].s)},'aria-label':`${fmt(d,{day:'numeric',month:'long'})}: ${xs.map(({s,w})=>[duty(s),time(s,w)].filter(Boolean).join(' ')+(gone(w)?' (absent)':'')).join(', ')}`}:{}),class:xs.length?`on ${tone(xs[0].s,xs[0].w)}${nightOf(xs[0].s,xs[0].w)?' night':''}${gone(xs[0].w)?' gone':''}`:away?'away':undefined},fmt(d,{day:'numeric'}),xs.length?el('b',{},el('bdi',{},code(xs[0].s)),xs.length>1?'+':''):null);}))),
    el('div',{class:'sec'},next.slice(0,6).map(({s,w})=>el('button',{type:'button',class:'up'+(gone(w)?' gone':''),on:{click:()=>sessionWindow(s)}},el('time',{},el('b',{},fmt(s.d,{day:'numeric'})),fmt(s.d,{weekday:'short'})),el('span',{},el('b',{},el('bdi',{},duty(s))),el('small',{},[time(s,w),service(s),gone(w)?MARKS.A[1]:''].filter(Boolean).join(' · '))))),!next.length?el('p',{class:'more'},'No duties from here on'):null),
    el('div',{class:'acts'},el('button',{type:'button',class:'btn',on:{click:()=>{dialog.close();input.value=o.n;set({q:o.n});}}},icon('filter'),el('span',{},'Show only')),el('button',{type:'button',class:'btn',on:{click:()=>csv(mine.flatMap(({s,w})=>spansOf(s,w).length?spansOf(s,w).map(x=>({s,x})):[{s}]),o.n)}},icon('save'),el('span',{},'Calendar (CSV)'))));}

// ---- Menus ----
/** One window for every choice, beside whatever opened it. It has pages: a line says its value and opens its own page, a choice is taken at once in
 *  the schedule behind it, and a page more goes back the way it came. */
let trail:string[]=[];const MINE='My order';
const near=(by:HTMLElement)=>{const r=by.getBoundingClientRect();dialog.style.setProperty('--x',Math.max(8,Math.min(innerWidth-330,r.right-34<innerWidth/2?r.left:r.right-320))+'px');dialog.style.setProperty('--y',r.bottom+6+'px');};
function openPanel(page:string,by:HTMLElement):void{near(by);trail=[page];paint();}
function paint(to?:string):void{const at=trail.at(-1)!,[kind,...rest]=at.split('\n'),f=to??(document.activeElement as HTMLElement|null)?.dataset?.f,was=dialog.open&&dialog.dataset.at===at?dialog.querySelector('.pane')!.scrollTop:0,[title_,...body]=PAGES[kind](...rest);
  open('menu',el('header',{},trail.length>1?el('button',{type:'button',class:'ib','aria-label':'Back',on:{click:()=>paint(trail.pop())}},icon('left')):null,el('h2',{},title_),closeButton()),...body);dialog.dataset.at=at;dialog.querySelector('.pane')!.scrollTop=was;
  (f?dialog.querySelector<HTMLElement>(`[data-f="${CSS.escape(f)}"]`):null)?.focus();}
const go=(page:string)=>()=>{trail.push(page);paint(page);},put=(next:Partial<State>)=>{set(next);paint();};
const sec=(...kids:Kid[])=>kids.flat(9).some(Boolean)?el('div',{class:'sec'},kids):null;
/** A line that opens a page and says what is chosen there. */
const line=(k:keyof typeof ICONS,words:string,value:Kid,page:string)=>el('button',{type:'button',class:'mi','data-f':page,on:{click:go(page)}},icon(k),el('span',{},words),el('span',{class:'val'},value),icon('go'));
/** One of a list, ticked. */
const choice=(words:Kid,on:boolean,act:()=>void,f:string,k?:keyof typeof ICONS|null)=>el('button',{type:'button',class:'mi','aria-pressed':on,'data-f':f,on:{click:act}},k?icon(k):null,el('span',{},words),on?icon('tick'):null);
const eye=(words:Kid,name_:string,on:boolean,act:()=>void,note:Kid=null)=>el('button',{type:'button',class:'mi eye'+(on?'':' unseen'),role:'switch','aria-checked':on,'aria-label':name_,'data-f':name_,on:{click:act}},el('span',{},words),note?el('small',{},note):null,icon(on?'show':'hide'));
/** A few ways side by side. */
const ways=(label_:string,of:[string|number,string][],now:unknown,take:(v:never)=>void)=>el('div',{class:'ways'+(of.length>3?' many':''),role:'group','aria-label':label_},el('small',{},label_),el('span',{},of.map(([v,words])=>el('button',{type:'button','aria-pressed':now===v,'data-f':label_+v,on:{click:()=>take(v as never)}},words))));
const settings=(part:Setting['part'],...keys:string[])=>SETTINGS.filter(s=>s.part===part&&(!keys.length||keys.includes(s.key))&&s.options.length>1&&s.when()),set1=(s:Setting)=>ways(s.label,s.options,U[s.key],v=>put({[s.key]:v} as Partial<State>)),pickOf=(s:Setting)=>pairWords(s.options.find(o=>o[0]===U[s.key])?.[1]||'');
/** Several of a list; a long one is searched. */
function several(label_:string,list:{v:string;t:string;n?:number;h?:string}[],on:(v:string)=>boolean,act:(v:string)=>void):HTMLElement{
  const rows_=list.map(r=>el('label',{class:'mi check'},el('input',{type:'checkbox',checked:on(r.v),'data-f':label_+r.v,on:{change:()=>act(r.v)}}),el('bdi',{class:r.h?'tag '+r.h:undefined},r.t),r.n===undefined?null:el('small',{},String(r.n))));
  const seek=list.length>8?el('input',{type:'search',class:'seek',placeholder:'Search','aria-label':'Find in '+label_,value:sought.get(label_)||'',on:{input:(e:Event)=>{sought.set(label_,(e.target as HTMLInputElement).value);look();}}}):null,look=()=>{const q=fold((sought.get(label_)||'').trim());list.forEach((r,i)=>{rows_[i].hidden=!!seek&&!fold(r.t).includes(q);});};look();
  return el('div',{class:'several',role:'group','aria-label':label_},seek,rows_);}
const sought=new Map<string,string>();
const valueList=(p:Prop,on:(id:string)=>boolean,act:(id:string)=>void)=>{const n=new Map<string,number>(),ds=new Set(shownDays());for(const s of D.sessions)if(ds.has(s.d))for(const v of new Set((p.who?s.w||[]:[NOBODY]).flatMap(w=>valsOf(p,s,w))))n.set(v,(n.get(v)||0)+1);
  return several(p.label,p.values.map(v=>({v:idOf(p,v),t:saysOf(p,v),n:n.get(v)||0,h:v?hueOf(p,v):undefined})),on,act);};
const palette=(now:string,take:(h:string)=>void)=>el('div',{class:'hues',role:'group','aria-label':'Colour'},HUES.map(h=>el('button',{type:'button',class:h,'aria-label':h[0].toUpperCase()+h.slice(1),'aria-pressed':now===h,'data-f':'hue '+h,'data-tip':h[0].toUpperCase()+h.slice(1),on:{click:()=>take(h)}},now===h?icon('tick'):null)));
const rulesNow=()=>U.sorts[U.view],setRules=(rs:Rule[])=>put({sorts:{...U.sorts,[U.view]:rs}}),setPaint=(i:number,next:Partial<Paint>)=>put({paints:U.paints.map((r,n)=>n===i?{...r,...next}:r)});
const shownParts=()=>PARTS.filter(p=>shows(p[0]));
const PAGES:Record<string,(...of:string[])=>Kid[]>={
  view:()=>['View settings',sec(line('layout','Layout',settings('layout').slice(0,2).map(pickOf).filter(Boolean).join(', '),'layout'),line('show','Show',String(shownParts().length),'show'),SIFT.length?line('filter','Filter',brief([...ofSession,...ofPerson].map(p=>p.label)),'filter'):null,line('sort','Sort',sortWords(),'sort'),
      settings('group').length?line('group','Group',pairWords((U.view==='staff'?TEAMS:GROUPS).find(o=>o[0]===grouped())![1]),'group'):null,U.view==='cover'?null:line('colour','Colour',byColour?.label||'None','colour'),line('figures','Figures',String(U.sum.length),'figures')),el('div',{class:'tiles'},...actions())],
  layout:()=>['Layout',sec(settings('layout').map(set1))],
  show:()=>['Show',sec(settings('show').map(set1)),sec(PARTS.map(([v,t])=>eye(t,t,shows(v),()=>put({hide:flip(U.hide,v)}))))],
  filter:()=>['Filter',sec(SIFT.map(p=>line(p.icon,p.label,U.on[p.key]?filterWords(p):'','where\n'+p.key)))],
  where:key=>{const p=propOf(key)!;return [p.label,sec(ways('Is',[['is','Any of'],['not','None of']],U.not.includes(key)?'not':'is',(v:string)=>{if(U.on[key])put({not:v==='not'?[...U.not.filter(k=>k!==key),key]:U.not.filter(k=>k!==key)});})),sec(valueList(p,id=>!!U.on[key]?.includes(id),id=>{toggle(key,id);paint();})),
      U.on[key]?el('div',{class:'acts'},el('button',{type:'button',class:'btn','data-f':'clear',on:{click:()=>{const on={...U.on};delete on[key];put({on,not:U.not.filter(k=>k!==key)});}}},'Clear')):null];},
  sort:()=>{const rs=rulesNow(),of=SORTS[U.view];return ['Sort',sec(rs.map((r,i)=>{const [,words,k]=of.find(x=>x[0]===r.by)!;return el('div',{class:'rule'},el('button',{type:'button',class:'mi','data-f':'sortby\n'+i,on:{click:go('sortby\n'+i)}},icon(k),el('span',{},words)),
      el('button',{type:'button',class:'way','aria-label':`${words}: ${r.desc?'descending':'ascending'}`,'data-f':'way'+i,on:{click:()=>setRules(rs.map((x,n)=>n===i?{by:x.by,...(x.desc?{}:{desc:true})}:x))}},icon(r.desc?'down':'up'),r.desc?'Descending':'Ascending'),
      i?el('button',{type:'button',class:'ib','aria-label':`Move ${words.toLowerCase()} up`,'data-tip':'Swap with the one above','data-f':'up'+i,on:{click:()=>setRules(rs.map((x,n)=>n===i-1?r:n===i?rs[i-1]:x))}},icon('sort')):null,el('button',{type:'button',class:'ib','aria-label':'Remove '+words.toLowerCase(),'data-f':'off'+i,on:{click:()=>setRules(rs.filter(x=>x!==r))}},icon('close')));}),
      rs.length<of.length?el('button',{type:'button',class:'mi soft','data-f':'sortby\n'+rs.length,on:{click:go('sortby\n'+rs.length)}},icon('plus'),el('span',{},'Add sort')):null),sec(choice(MINE,!rs.length,()=>{if(!rs.length)return;const own=U.view==='staff'?['people']:U.view==='grid'?['lines']:['by:'+U.group];set({mine:{...U.mine,...Object.fromEntries(own.filter(k=>!U.mine[k]).map(k=>[k,standing(k)]))}});setRules([]);},'own','grip'))];},
  sortby:i=>['Sort by',sec(SORTS[U.view].filter(x=>!rulesNow().some((r,n)=>r.by===x[0]&&n!==Number(i))).map(([by,words,k])=>choice(words,rulesNow()[Number(i)]?.by===by,()=>{const rs=[...rulesNow()];rs[Number(i)]={by,...(['hours','duties','side','open'].includes(by)?{desc:true}:{})};trail.pop();setRules(rs);},by,k)))],
  group:()=>{const [by,...more]=settings('group'),all=groupsNow(),kind=grouped(),on=all.filter(g=>!hidden(kind,g[0])),hide=(ks:string[],off:boolean)=>{const ms=ks.map(k=>hiddenMark(kind,k));put({hidden:[...U.hidden.filter(m=>!ms.includes(m)),...(off?ms:[])]});};
    return ['Group',sec(line('group','Group by',pickOf(by),'by\n'+by.key),more.filter(s=>s.key!=='gsort').map(s=>line('group',s.label,pickOf(s)==='None'||U[s.key]===kind?'None':pickOf(s),'by\n'+s.key)),more.filter(s=>s.key==='gsort').map(s=>set1({...s,options:kind==='team'?s.options.slice(0,3):s.options}))),
      all.length>1?sec(el('div',{class:'cap'},'Groups',el('button',{type:'button','data-f':'all',on:{click:()=>hide(all.map(g=>g[0]),on.length>0)}},on.length?'Hide all':'Show all')),all.map(([k,h,n])=>eye(el('bdi',{class:h?'tag '+h:undefined},k),k,!hidden(kind,k),()=>hide([k],!hidden(kind,k)),String(n)))):null];},
  by:key=>{const s=SETTINGS.find(x=>x.key===key)!,first_=key==='gthen'?U.group:key==='then'?U.people:'';return [s.label,sec(s.options.filter(o=>o[0]!==first_||o[0]==='none').map(([v,words])=>choice(pairWords(words),U[s.key]===v,()=>{trail.pop();put({[s.key]:v} as Partial<State>);},String(v),propOf(String(v))?.icon||(v==='pair'?'pair':v==='service'?'service':null))))];},
  colour:()=>{const p=byColour,at=(r:Paint)=>{const q=propOf(r.p)!;return `${q.label}: ${brief(q.values.filter(v=>r.v.includes(idOf(q,v))).map(v=>saysOf(q,v)))||'…'}`;};return ['Colour',sec(line('colour','Colour by',p?.label||'None','by\ncolour')),
      p?sec(p.values.filter(Boolean).map(v=>el('button',{type:'button',class:'mi','data-f':`hue\n${v}`,on:{click:go(`hue\n${v}`)}},el('i',{class:'swatch '+hueOf(p,v)}),el('span',{},el('bdi',{},v)),icon('go')))):null,
      sec(el('div',{class:'cap'},'Colour rules'),U.paints.map((r,i)=>el('div',{class:'rule'},el('button',{type:'button',class:'mi','data-f':'paint\n'+i,on:{click:go('paint\n'+i)}},el('i',{class:'swatch '+r.h}),el('span',{},el('bdi',{},at(r)))),el('button',{type:'button',class:'ib','aria-label':'Remove '+at(r),on:{click:()=>put({paints:U.paints.filter((_,n)=>n!==i)})}},icon('close')))),
        el('button',{type:'button',class:'mi soft','data-f':'painted',on:{click:go('painted')}},icon('plus'),el('span',{},'Add rule')))];},
  hue:v=>{const p=byColour!,k=hueKey(p.key,v);return [v,sec(palette(hueOf(p,v),h=>{trail.pop();put({hues:{...U.hues,[k]:h}});})),U.hues[k]?el('div',{class:'acts'},el('button',{type:'button',class:'btn',on:{click:()=>{const hues={...U.hues};delete hues[k];trail.pop();put({hues});}}},'Reset')):null];},
  painted:()=>['Colour when',sec(PROPS.map(p=>choice(p.label,false,()=>{const i=U.paints.length;trail.pop();trail.push('paint\n'+i);put({paints:[...U.paints,{p:p.key,v:[],h:HUES[(i*3+5)%HUES.length]}]});},p.key,p.icon)))],
  paint:i=>{const n=Number(i),r=U.paints[n],p=propOf(r.p)!;return [p.label,sec(palette(r.h,h=>setPaint(n,{h}))),sec(valueList(p,id=>r.v.includes(id),id=>setPaint(n,{v:flip(r.v,id)})))];},
  last:()=>{const [count,...how]=settings('last'),by=U.side==='hours'?'hours':'side',[r]=U.sorts.staff,order=(words:string,desc:boolean)=>choice(words,r?.by===by&&!!r.desc===desc,()=>put({sorts:{...U.sorts,staff:[{by,...(desc?{desc:true}:{})}]}}),words,desc?'down':'up');
    return ['Last column',sec(line('figures',count.label,pickOf(count),'by\n'+count.key)),sec(how.map(set1)),U.side==='none'?null:sec(order('Most first',true),order('Fewest first',false))];},
  figures:()=>['Figures',sec(settings('last').length?line('figures','Last column',pickOf(settings('last')[0]),'last'):null),sec(el('div',{class:'cap'},'In the bar'),FIGURES.filter(f=>f.ok).map(f=>eye(f.label(),f.label(),U.sum.includes(f.key),()=>put({sum:flip(U.sum,f.key)})))),
    DUTIES.length>1?sec(el('div',{class:'cap'},'Told apart'),el('div',{class:'names2'},[0,1].map(i=>el('input',{type:'text',maxlength:24,value:U.pair[i],'aria-label':i?'Name of the second kind':'Name of the first kind','data-f':'pair'+i,on:{change:(e:Event)=>{const v=(e.target as HTMLInputElement).value.trim();if(!v)return;const pair=[...U.pair] as [string,string];pair[i]=v;put({pair});}}}))),
      line('pair',U.pair[0]+' are',`${DUTIES.filter(ofFirst).length} of ${DUTIES.length}`,'first')):null],
  first:()=>[U.pair[0]+' are',sec(several('Duties',DUTIES.map(v=>({v,t:v})),ofFirst,v=>put({first:flip(DUTIES.filter(ofFirst),v)})))]};
const tile=(name_:string,short:string,k:keyof typeof ICONS,act:()=>void)=>el('button',{type:'button',class:'tile','aria-label':name_,on:{click:act}},icon(k),short);
const actions=()=>{const all=[...document.querySelectorAll<HTMLElement>('[data-band]')].map(b=>U.view+b.dataset.band),shut=all.length>0&&all.every(k=>folded.has(k));
  return [all.length?tile(shut?'Open all':'Collapse all',shut?'Open':'Collapse',shut?'spread':'shut',()=>{all.forEach(k=>shut?folded.delete(k):folded.add(k));draw();paint();}):null,
    tile('Reset view','Reset','reset',()=>{folded.clear();put({...FIRST,view:U.view,tab:shownTab().own?U.view:U.tab,span:U.span,q:U.q,on:U.on,not:U.not});}),
    tile('Save what is shown (CSV)','CSV','save',()=>{const ds=shownDays(),all=D.sessions.filter(s=>ds.includes(s.d)),list=all.filter(s=>passes(s));csv(list.map(s=>({s,x:spansOf(s)[0]})),'schedule',list.length<all.length);}),
    tile('Print','Print','print',()=>{dialog.close();setTimeout(()=>print());}),tile('Light or dark','Theme','theme',turn)];};
/** What a file's name may not hold. */
const NOT_IN_NAMES=/[\\/:*?"<>|\p{C}]/gu;
/** The rows shown, through the app's one CSV writer: what a spreadsheet would run stays text. Each row is a stretch of time with its
 *  own dates; beside a session's, whoever is there for a part of it has theirs. A draft, and what is left out here or before, are in its name. */
function csv(list:{s:PageSession;x?:PageSpan}[],what:string,fewer=false):void{
  const cols:[string,boolean,(s:PageSession,x?:PageSpan)=>string][]=[['Date',true,(s,x)=>dateOf(s.d,x?.f)],['Start',has.time,(_,x)=>x?.a||''],['End date',has.time,(s,x)=>x?dateOf(s.d,x.e):''],['End',has.time,(_,x)=>x?.b||''],['Duty',D.kinds.length>0,duty],['Service',D.services.length>0,service],['Location',D.places.length>0,place],
    ['People',has.who,s=>whoWords(s,w=>D.people[w.p].n+(w.v||w.m||w.n?` (${[w.v?time(s,w):'',...[...w.m||''].map(m=>MARKS[m]?.[1]),w.n].filter(Boolean).join(', ')})`:''),'; ')],['Open places',has.open,s=>s.o?String(s.o):''],['Also needed',has.gap,s=>s.g||''],
    // A closed session has no one on it, and would else read as one nobody works.
    ['Status',D.sessions.some(s=>s.x==='closed'||s.x==='published'),s=>s.x==='closed'?'Closed':s.x==='published'||!D.draft?'Published':'Draft']],on=cols.filter(c=>c[1]);
  const url=URL.createObjectURL(new Blob(['\uFEFF'+csvText([on.map(c=>c[0]),...list.map(({s,x})=>on.map(c=>c[2](s,x)))])],{type:'text/csv;charset=utf-8'})),a=el('a',{href:url,download:`${what.replace(NOT_IN_NAMES,'-').slice(0,80)}${D.draft?' (draft, not published)':''}${D.left||fewer?' filtered':''}.csv`}) as HTMLAnchorElement;
  a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}

// ---- Moving by hand: drag a row or a group by its handle, press the handle, or Alt and the arrows ----
const said=el('div',{class:'said-only','aria-live':'polite'});
const beside=(n:HTMLElement)=>[...main.querySelectorAll<HTMLElement>('[data-own]')].filter(x=>x.dataset.own===n.dataset.own&&x.dataset.in===n.dataset.in);
/** Everything of one order as it stands, also what a filter hides: moving one leaves all the others where they are. */
function standing(scope:string):string[]{const kind=scope.slice(3),ds=new Set(shownDays()),seen=[...main.querySelectorAll<HTMLElement>(`[data-own="${CSS.escape(scope)}"]`)].map(n=>n.dataset.key!);
  if(scope==='people')return D.people.map((_,p):Who=>({p})).sort(byPeople(ds)).map(x=>markOf(D.people[x.p].n));
  if(scope==='lines')return [...new Set([...seen,...(U.mine.lines||[])])];
  const all=[...new Set(U.view==='staff'?D.people.flatMap((_,p)=>teamsOf(kind,p,ds)):D.sessions.map(s=>groupKey(s,kind)[0]))].sort(byGroup(kind)).map(markOf);return ownOrder(scope)?all:[...new Set([...seen,...all])];}
/** Whether these stand in the reader's own order now. */
const ownOrder=(scope:string)=>scope.startsWith('by:')&&U.view!=='cover'?U.gsort==='own':byHand();
function place_(n:HTMLElement,to:number):HTMLElement|null{const list=beside(n),from=list.indexOf(n),at=Math.max(0,Math.min(list.length-1,to));if(at===from)return n;
  const scope=n.dataset.own!,key=n.dataset.key!,next=standing(scope).filter(k=>k!==key),by=next.indexOf(list[at].dataset.key!);next.splice(at>from?by+1:by,0,key);
  // The first move takes the rows out of their sort, as they stand.
  set({mine:{...U.mine,[scope]:next},...(ownOrder(scope)?{}:scope.startsWith('by:')&&U.view!=='cover'?{gsort:'own'}:{sorts:{...U.sorts,[U.view]:[]}})});said.textContent=`${n.dataset.words} is ${at+1} of ${list.length}`;
  return [...main.querySelectorAll<HTMLElement>('[data-own]')].find(x=>x.dataset.own===scope&&x.dataset.key===key&&x.dataset.in===n.dataset.in)||null;}
const focusOf=(n:HTMLElement|null)=>(n?.matches('.band')?n.querySelector('button'):n)?.focus();
function moveMenu(n:HTMLElement):void{near(n.querySelector<HTMLElement>('.grip')||n);const list=beside(n),at=list.indexOf(n),go=(to:number)=>{const next=place_(n,to);if(next)moveMenu(next);};
  open('menu',el('header',{},el('h2',{},el('bdi',{},n.dataset.words!)),closeButton()),el('div',{class:'sec'},`${at+1} of ${list.length}`),el('div',{class:'tiles'},tile('Move first','First','first',()=>go(-1)),tile('Move up','Up','up',()=>go(at-1)),tile('Move down','Down','down',()=>go(at+1)),tile('Move last','Last','last',()=>go(list.length))));}
let held:{n:HTMLElement;y:number;moved:boolean;to:number}|null=null;
const marksOff=()=>main.querySelectorAll('.drop-above,.drop-below,.held').forEach(x=>x.classList.remove('drop-above','drop-below','held'));
main.addEventListener('pointerdown',e=>{const g=(e.target as Element).closest<HTMLElement>('.grip'),n=g?.closest<HTMLElement>('[data-own]');if(!g||!n||e.button)return;e.preventDefault();hideTip();g.setPointerCapture(e.pointerId);held={n,y:e.clientY,moved:false,to:-1};});
main.addEventListener('pointermove',e=>{if(!held)return;if(!held.moved&&Math.abs(e.clientY-held.y)<5)return;held.moved=true;hideTip();marksOff();held.n.classList.add('held');
  const box=main.getBoundingClientRect(),list=beside(held.n),from=list.indexOf(held.n);if(e.clientY<box.top+70)main.scrollTop-=14;else if(e.clientY>box.bottom-40)main.scrollTop+=14;
  let to=list.findIndex(x=>{const r=x.getBoundingClientRect();return e.clientY<r.top+r.height/2;});if(to<0)to=list.length;held.to=to>from?to-1:to;
  if(held.to!==from)list[held.to].classList.add(held.to>from?'drop-below':'drop-above');});
main.addEventListener('pointerup',()=>{const h=held;held=null;marksOff();if(!h)return;if(!h.moved)moveMenu(h.n);else if(h.to>=0)focusOf(place_(h.n,h.to));});
main.addEventListener('pointercancel',()=>{held=null;marksOff();});
// The handle stands inside the row's own button, which opens the person.
main.addEventListener('click',e=>{if((e.target as Element).closest('.grip')){e.stopPropagation();e.preventDefault();}},true);
main.addEventListener('keydown',e=>{if(!e.altKey||e.key!=='ArrowUp'&&e.key!=='ArrowDown')return;const n=(e.target as Element).closest<HTMLElement>('[data-own]');if(!n)return;e.preventDefault();focusOf(place_(n,beside(n).indexOf(n)+(e.key==='ArrowUp'?-1:1)));});

// ---- Tips: one, on hover, on focus and on a tap that opens nothing ----
const tip=el('div',{class:'tip',role:'tooltip',hidden:true});
function hideTip():void{tip.hidden=true;}
function showTip(n:Element|null):void{const t=n?.closest<HTMLElement>('[data-tip],.load>button');if(!t){hideTip();return;}const card=CARDS.get(t);tip.classList.toggle('card',!!card);tip.replaceChildren(card?card():t.dataset.tip!);tip.hidden=false;(t.closest('dialog')||document.body).append(tip);
  const r=t.getBoundingClientRect(),b=tip.getBoundingClientRect();tip.style.setProperty('left',Math.max(8,Math.min(innerWidth-b.width-8,r.left+r.width/2-b.width/2))+'px');tip.style.setProperty('top',(r.top>b.height+14?r.top-b.height-6:r.bottom+6)+'px');}
/** Who is on the same session, wherever they stand: seen together while one of them is pointed at. */
let shown_='';function together(n:Element|null):void{const at=n?.closest<HTMLElement>('[data-with]')?.dataset.with||'';if(at===shown_)return;shown_=at;main.querySelectorAll('.together').forEach(x=>x.classList.remove('together'));if(at)main.querySelectorAll(`[data-with="${at}"]`).forEach(x=>x.classList.add('together'));}
root.addEventListener('pointerover',e=>{if(e.pointerType==='mouse'){showTip(e.target as Element);together(e.target as Element);}});root.addEventListener('focusin',e=>{if((e.target as Element).matches?.(':focus-visible')){showTip(e.target as Element);together(e.target as Element);}});root.addEventListener('focusout',hideTip);
root.addEventListener('click',e=>{const t=e.target as Element;if(!t.closest?.('button,a,input,label,summary'))showTip(t);});

// ---- The page ----
function turn():void{const dark=root.dataset.theme?root.dataset.theme==='dark':matchMedia('(prefers-color-scheme:dark)').matches;root.dataset.theme=dark?'light':'dark';keep('theme',root.dataset.theme);}
const theme=kept<string>('theme','');if(theme==='dark'||theme==='light')root.dataset.theme=theme;
const input=el('input',{type:'search',placeholder:'Search','aria-label':'Search',autocomplete:'off'}) as HTMLInputElement;let typing=0;
input.addEventListener('input',()=>{clearTimeout(typing);typing=window.setTimeout(()=>set({q:input.value}),90);});
/** The views: those that come with the page, then the reader's own. Up to three favourites are tabs; the rest are a press away. */
const VIEW_WORDS:Record<View,string>={grid:'Grid',staff:'People',cover:'Coverage'},TABS=6;
/** `on`: what a view that comes with the page is narrowed to. */
interface Tab{id:string;name:string;view:View;own:boolean;on?:Record<string,string[]>}
/** The app's ready views of what this schedule has (ready_views.ts). */
const READY:Tab[]=((of?:Prop)=>readyViews((of?.values||[]).flatMap(v=>v.split(' + ')).filter(Boolean),splits(propOf('role'))&&MARKS.O?MARKS.O[0]:'').map((v):Tab=>({id:v.id,name:v.name,view:v.rows==='people'?'staff':'grid',own:false,
  on:v.services?{service:of!.values.filter(x=>x.split(' + ').some(s=>v.services!.includes(s)))}:{role:[MARKS.O[1]]}})))(propOf('service'));
const allTabs=():Tab[]=>[...views.map(v=>({id:v as string,name:VIEW_WORDS[v],view:v,own:false})),...READY,...saved.map(v=>({id:'my:'+v.name,name:v.name,view:settle(v.state).view,own:true}))];
let stars=((x:unknown)=>Array.isArray(x)?x.filter((k):k is string=>typeof k==='string'):[...views,...READY.map(x=>x.id)])(kept<unknown>('stars',null));
const starred=()=>allTabs().filter(x=>stars.includes(x.id)).slice(0,TABS),/** Narrowed to something else by its reader, it is no longer that view. */
  standsAs=(x:Tab)=>x.view===U.view&&Object.entries(x.on||{}).every(([k,v])=>!U.not.includes(k)&&v.length===U.on[k]?.length&&v.every(y=>U.on[k].includes(y))),shownTab=()=>allTabs().find(x=>x.id===U.tab&&standsAs(x))||allTabs().find(x=>x.id===U.view)!;
const tabRow=el('nav',{class:'tabs','aria-label':'Views'}),moreViews=el('button',{type:'button',class:'ib','aria-label':'All views','data-tip':'All views','aria-haspopup':'dialog',on:{click:()=>viewsMenu()}},icon('all'));
function openTab(x:Tab):void{const own=saved.find(v=>x.own&&'my:'+v.name===x.id);if(!own){const was=READY.find(y=>y.id===U.tab&&standsAs(y)),on=Object.fromEntries(Object.entries(U.on).filter(([k])=>!was?.on?.[k]));
    // What a ready view is narrowed to goes with it; everything else the reader chose stays.
    set({view:x.view,tab:x.id,on:{...on,...x.on},not:U.not.filter(k=>k in on&&!x.on?.[k])});return;}U={...settle(own.state),tab:x.id};input.value='';keep('view',U);draw();}
function drawTabs():void{const on=shownTab(),list=starred();if(!list.some(x=>x.id===on.id))list.push(on);if(phone.matches)while(list.length>3)list.splice(list.at(-1)!.id===on.id?-2:-1,1);
  tabRow.replaceChildren(...list.map(x=>el('button',{type:'button',class:'tab','aria-current':x.id===on.id?'true':undefined,'aria-label':x.name,on:{click:()=>openTab(x)}},icon(x.view),el('span',{class:'w'},el('bdi',{},x.name)))));
  // That it is a draft never gives way to a tab: those without room are behind the last button, the one shown never is.
  const whose_=document.querySelector<HTMLElement>('.who'),cut=()=>!!whose_&&[whose_,...whose_.children].some(n=>n.scrollWidth>n.clientWidth+1);
  if(!phone.matches)for(let i=tabRow.children.length-1;i>=0&&tabRow.children.length>2&&cut();i--)if(list[i].id!==on.id)tabRow.children[i].remove();}
/** What a saved view holds beside its name and the words searched for. */
const kernel=(s:State)=>JSON.stringify({...s,q:'',tab:''});
function viewsMenu():void{const on=shownTab(),text=el('input',{type:'text',maxlength:40,placeholder:'Save as a new view','aria-label':'Name this view'}) as HTMLInputElement,full=starred().length>=TABS;
  const put=(n:string)=>{saved=[...saved.filter(v=>v.name!==n),{name:n,state:{...U,q:''}}].slice(-20);keep('saved',saved);U.tab='my:'+n;if(starred().length<TABS&&!stars.includes(U.tab)){stars=[...stars,U.tab];keep('stars',stars);}keep('view',{...U,q:''});draw();viewsMenu();},save=()=>{const n=text.value.trim();if(n)put(n);else text.focus();};
  near(moreViews);
  const mine=saved.find(v=>on.own&&'my:'+v.name===on.id),changed=!!mine&&kernel(settle(mine.state))!==kernel(U);
  open('menu views',el('header',{},el('h2',{},'Views'),closeButton()),el('div',{class:'sec'},allTabs().map(x=>{const star=stars.includes(x.id),held=!star&&full;return el('div',{class:'view'+(x.id===on.id?' on':'')},
      el('button',{type:'button',class:'open-view','aria-current':x.id===on.id?'true':undefined,on:{click:()=>{openTab(x);dialog.close();}}},icon(x.view),el('bdi',{},x.name)),
      x.own?el('button',{type:'button',class:'ib','aria-label':'Delete '+x.name,'data-tip':'Delete',on:{click:()=>{saved=saved.filter(v=>'my:'+v.name!==x.id);stars=stars.filter(k=>k!==x.id);keep('saved',saved);keep('stars',stars);draw();viewsMenu();}}},icon('bin')):null,
      el('button',{type:'button',class:'ib star','aria-pressed':star,'aria-disabled':held?'true':undefined,'aria-label':'Favourite: '+x.name,'data-tip':held?`Up to ${TABS} favourites`:star?'Remove from tabs':'Show as a tab',on:{click:()=>{if(held)return;stars=star?stars.filter(k=>k!==x.id):[...stars,x.id];keep('stars',stars);draw();viewsMenu();}}},icon('star')));})),
    changed?el('div',{class:'sec save'},el('button',{type:'button',class:'btn edge wide',on:{click:()=>put(mine!.name)}},'Save changes to ',el('bdi',{},mine!.name))):null,
    el('div',{class:'sec save'},text,el('button',{type:'button',class:'btn edge','aria-label':'Save view',on:{click:save}},'Save')));
  text.addEventListener('keydown',e=>{if(e.key==='Enter')save();});}
const ranges=(kind:State['span'],label_:string,of:[number,number][],words:(r:[number,number])=>string)=>el('optgroup',{label:label_},of.map((r,i)=>el('option',{value:`${kind} ${i}`},words(r))));
const datePick=el('select',{'aria-label':'Dates',on:{change:()=>{const [kind,i]=datePick.value.split(' '),span=kind as State['span'],[a]=(span==='month'?months:weeks)[Number(i)];at=picked=a;set({span});}}},
  D.days.length>7?ranges('month',months.length>1?'Months':'Month',months,([a])=>phone.matches?fmt(a,{month:'short',year:'numeric'}):monthWords(a)):null,ranges('week',weeks.length>1?'Weeks':'Week',weeks,([a,b])=>daysWords(Array.from({length:b-a+1},(_,i)=>a+i)))) as HTMLSelectElement;
const tool=(name_:string,k:keyof typeof ICONS,page:string,cls='')=>{const b=el('button',{type:'button',class:'ib '+cls,'aria-label':name_,'data-tip':name_,'aria-haspopup':'dialog',on:{click:()=>openPanel(page,b)}},icon(k),el('span',{class:'count',hidden:true}));return b;};
const move=(by:number)=>{const n=steps()[step()+by];if(n){at=n[0];picked=at;draw();}};
/** A schedule named after its first layout (Month) would name the wrong one here, so its department stands alone. */
const heading_=/^(Day|Week|Month|Year)$/.test(D.title||'')&&D.dept?'':D.title;
/** A long name gives way; that it is a draft never does. */
const state=()=>D.draft?el('span',{class:'draft'},D.plan?[el('bdi',{},D.plan),el('span',{class:'sep'},' · ')]:null,el('span',{},['Draft, not published',D.check].filter(Boolean).join(' · '))):D.status||D.check?el('span',{},D.status,D.status&&D.check?' · ':'',D.check?el('strong',{class:'draft'},D.check):null):null,whose=()=>el('bdi',{},[heading_,D.dept].filter(Boolean).join(' · ')||'Schedule');
/** On paper alone: on screen the key and when it was made are behind the bar's last button. */
const foot=el('footer',{class:'foot'},el('b',{},[`Made ${D.made}`,D.by].filter(Boolean).join(' by ')),D.rev!==undefined?el('b',{},`Revision ${D.rev}`):null,D.note?el('b',{class:'lack'},D.note):null,keyRow);
// Whoever is sent the page must see that it is not everything: above the schedule here, and on every printed page.
const left=()=>D.left?el('p',{class:'left'},el('bdi',{},D.left)):null;
document.body.replaceChildren(el('div',{class:'bar'},el('div',{class:'who'},el('b',{},whose()),state()||(D.period?el('span',{},D.period):null)),
    tabRow,moreViews,sumPlace,
    el('div',{class:'step'},el('button',{type:'button',class:'ib','aria-label':'Earlier',on:{click:()=>move(-1)}},icon('left')),el('span',{class:'box plain'},datePick,icon('fold')),el('button',{type:'button',class:'ib','aria-label':'Later',on:{click:()=>move(1)}},icon('right'))),
    el('label',{class:'find'},icon('find'),input,el('kbd',{},'/')),SIFT.length?tool('Filter','filter','filter','sift'):null,tool('Sort','sort','sort','sorts'),tool('View settings','view','view'),keyButton),
  pills,
  left()||'',D.note?el('p',{class:'left lack'},D.note):'',strip,main,foot,keyBox,dialog,tip,said);
root.addEventListener('keydown',e=>{if(e.key==='Escape'){hideTip();if(!dialog.open&&!keyBox.hidden){showKey(false);keyButton.focus();return;}}if(dialog.open||e.ctrlKey||e.metaKey||e.altKey)return;const typed=e.target===input;
  if(e.key==='/'&&!typed){e.preventDefault();input.focus();input.select();}else if(e.key==='Escape'&&typed){if(input.value){input.value='';set({q:''});}else input.blur();}
  else if(!typed&&!(e.target as Element).closest?.('select,.wrap')&&e.key==='ArrowRight')move(1);else if(!typed&&!(e.target as Element).closest?.('select,.wrap')&&e.key==='ArrowLeft')move(-1);});
/** Paper has the whole view, light, whatever is on screen. A table of one column holds it, because its heading is the one
 *  thing a browser repeats: every page says whose schedule it is, its dates, that it is a draft, and its days.
 *  Its foot is inside too, or the key could end on a page that says none of it. */
addEventListener('beforeprint',()=>{hideTip();if(main.querySelector('.sheet'))return;
  // A month that scrolls does not fit a sheet: each of its weeks starts one, drawn beside the rows on screen.
  const was=[...main.childNodes],days=shownDays(),wide=U.span==='month'&&!tight(),parts=wide?weeks.map(([a,b])=>days.filter(d=>d>=a&&d<=b)).filter(ds=>ds.length):[days],shown=rows;
  const drawn=parts.map(ds=>{rows=new Map();return {ds,body:table(ds)};}).filter(x=>x.body.classList.contains('g'));rows=shown;if(!drawn.length)return;
  main.replaceChildren(...drawn.map(({ds,body},i)=>{const head=body.cloneNode(false) as HTMLElement;head.append(...[...body.children].filter(x=>x.classList.contains('h')));
    return el('table',{class:'sheet',role:'presentation'},el('thead',{},el('tr',{},el('td',{},el('div',{class:'top'},el('b',{},whose()),el('span',{},wide?daysWords(ds):title),state()),left(),head))),el('tbody',{},el('tr',{},el('td',{},body)),i===drawn.length-1?el('tr',{},el('td',{},foot)):null));}));
  addEventListener('afterprint',()=>{main.replaceChildren(...was);main.after(foot);},{once:true});});
phone.addEventListener('change',draw);draw();
// The columns are of the window's width.
let wide_=main.clientWidth,later=0;addEventListener('resize',()=>{clearTimeout(later);later=window.setTimeout(()=>{if(main.clientWidth!==wide_&&!main.querySelector('.sheet')){wide_=main.clientWidth;rows.clear();draw();}},120);});
}
if(typeof document!=='undefined')page();
