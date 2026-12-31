/** The interactive schedule page: the program inside the exported file. It reads the one object beside it (page_data.ts)
 *  and draws it, with no other source: nothing is fetched, and every name is put in as text. The build bundles this
 *  module with csv_text.ts and wb_icons.ts into the one script the file carries, so it imports values from those two alone. What is not in the object is
 *  not offered: no people, no Staff; no places counted, no Coverage. */
import type {PageData,PageSession,PageSeat,PageSpan} from './page_data.js';
import {csvText} from './csv_text.js';
import {wbIcon,type WbIcon} from './wb_icons.js';

type Kid=Node|string|number|null|undefined|false|Kid[];
type View='grid'|'staff'|'cover';
interface State{view:View;span:'week'|'month';group:string;people:string;names:'full'|'short'|'last';colour:'service'|'duty';max:number;sort:string;sort2:string;then:string;gthen:string;lines:string;cover:string;two:'half'|'stack';clock:'off'|'on';/** What the last column counts; which figures stand in the bar. */side:string;sum:string[];/** Two kinds of duty told apart: their names, and the duties of the first (null: those its name is in). */pair:[string,string];first:string[]|null;/** Orders of the reader's own, by what they order: marks, never names. */mine:Record<string,string[]>;/** The view chosen: one that comes with the page, or one of the reader's own. */tab:string;cells:'full'|'medium'|'compact';wrap:'wrap'|'line';phone:'list'|'table';rows:'roomy'|'dense';hide:string[];quick:string;q:string;on:Record<string,string[]>}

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
  close:'x',fold:'chevron-down',shut:'fold-vertical',spread:'unfold-vertical',reset:'rotate-ccw',leave:'palmtree',grip:'grip-vertical',up:'chevron-up',down:'chevron-down',all:'ellipsis',star:'star',bin:'trash-2',first:'panel-top',last:'panel-bottom',save:'file-spreadsheet',print:'printer',theme:'moon',warn:'triangle-alert'} as const satisfies Record<string,WbIcon>;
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
const hue=(s:PageSession)=>U.colour==='service'&&s.s!==undefined?D.services[s.s].h:kindOf(s)?.h||'slate';
/** A person's own times and hours on a session where they are not there for all of it, else the session's. */
const spansOf=(s:PageSession,w?:PageSeat):PageSpan[]=>w?.v||(s.a?[s as PageSpan]:[]),hoursOf=(s:PageSession,w?:PageSeat)=>w?.h??s.h??0,nightOf=(s:PageSession,w:PageSeat)=>w.i===undefined?!!kindOf(s)?.night:!!w.i;
const time=(s:PageSession,w?:PageSeat)=>spansOf(s,w).map(x=>`${x.a}–${x.b}${x.z?` +${plural((x.e||0)-(x.f||0),'day')}`:''}`).join(', ');
/** The date so many after a day of the page; the last day somebody is still on a duty (one that ends at midnight is over). */
const dateOf=(d:number,on=0)=>new Date(Date.parse(D.days[d]+'T12:00:00Z')+on*864e5).toISOString().slice(0,10),lastDay=({s,w}:Duty)=>s.d+Math.max(0,...spansOf(s,w).map(x=>(x.e||0)-(x.b==='00:00'?1:0)));
/** The department's own marks as the app draws them, with what only this page has to say. */
const MARKS:Record<string,[string,string]>={...D.marks,A:['absent','Absent on this duty'],N:['NC','Not counted: does not fill a place']};
const folds=new Map<string,string>(),fold=(s:string)=>{let f=folds.get(s);if(f===undefined)folds.set(s,f=s.normalize('NFKD').replace(/\p{M}/gu,'').toLowerCase());return f;};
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
/** What can be filtered by: only what the object has, and more than one of. */
const FACETS=([['service','Service',(s:PageSession)=>[service(s)]],['duty','Duty',(s:PageSession)=>[duty(s)]],['place','Location',(s:PageSession)=>[place(s)]],
  ['rank','Rank',(s:PageSession)=>(s.w||[]).map(w=>D.people[w.p].r||'')],['programme','Programme',(s:PageSession)=>(s.w||[]).map(w=>D.people[w.p].g||'')],['tag','Tag',(s:PageSession)=>(s.w||[]).flatMap(w=>(D.people[w.p].t||[]).map(t=>t[0]))]] as [string,string,(s:PageSession)=>string[]][])
  .map(([key,label,of])=>({key,label,of,values:[...new Set(D.sessions.flatMap(of))].filter(Boolean).sort(collate.compare)})).filter(f=>f.values.length>1);

// ---- What the reader chose ----
const FIRST:State={view:'grid',span:D.days.length>14?'month':'week',group:D.services.length?'service':'none',people:has.rank?'rank':'none',names:'full',colour:D.services.length?'service':'duty',max:4,sort:'name',sort2:'none',then:'none',gthen:'none',lines:'time',cover:'name',two:'half',clock:'off',side:has.hours?'hours':'duties',sum:['services','one','two','covered'],pair:['Clinics','Shifts'],first:null,mine:{},tab:'grid',cells:'full',wrap:'wrap',phone:'list',rows:'roomy',hide:[],quick:'',q:'',on:{}};
const views:View[]=['grid',...(has.people?['staff' as const]:[]),...(has.cover?['cover' as const]:[])];
const quicks:[string,string,(s:PageSession)=>boolean][]=[['','Everything',()=>true],...(has.open?[['open','Open places',(s:PageSession)=>!!s.o] as [string,string,(s:PageSession)=>boolean]]:[]),
  ...GAPS.map(g=>['gap:'+g,g,(s:PageSession)=>s.g===g] as [string,string,(s:PageSession)=>boolean]),
  ...(D.kinds.some(k=>k.night)?[['night','Nights',(s:PageSession)=>!!kindOf(s)?.night] as [string,string,(s:PageSession)=>boolean]]:[]),...(D.sessions.some(s=>weekend(s.d))&&D.sessions.some(s=>!weekend(s.d))?[['weekend','Weekend',(s:PageSession)=>weekend(s.d)] as [string,string,(s:PageSession)=>boolean]]:[]),
  ...((r:string[])=>r.length>1&&r.length<6?r.map(k=>['rank:'+k,k,(s:PageSession)=>(s.w||[]).some(w=>D.people[w.p].r===k)] as [string,string,(s:PageSession)=>boolean]):[])([...new Set(D.people.map(p=>p.r||'').filter(Boolean))].sort(collate.compare))];
/** What a reader may leave out of the view; what is open or missing always stays. */
const PARTS=([['time','Times',has.time],['place','Locations',D.places.length>0],['marks','Roles',D.sessions.some(s=>s.w?.some(w=>/[LSTOE]/.test(w.m||'')))],['away','Away',!!D.away]] as [string,string,boolean][]).filter(p=>p[2]);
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
interface Setting{key:'span'|'phone'|'cells'|'wrap'|'group'|'gthen'|'lines'|'cover'|'people'|'then'|'sort'|'sort2'|'two'|'clock'|'side'|'names'|'max'|'colour'|'rows';label:string;options:[string|number,string][];part:'Arrange'|'Look'|'Figures';when:()=>boolean;/** A choice another row has taken already. */taken?:()=>string}
/** The words of the app's own sorts; *My order* is by hand. */
const PEOPLE_SORTS:[string,string][]=[['name','Name A–Z'],['name_desc','Name Z–A'],...(has.hours?[['hours_desc','Most hours first'],['hours_asc','Fewest hours first']] as [string,string][]:[]),['duties_desc','Most duties first'],['side_desc','Last column, most first'],['side_asc','Last column, fewest first'],['first','First on duty']],MINE:[string,string]=['own','My order'],NONE:[string,string]=['none','None'];
const SETTINGS:Setting[]=[
  {key:'span',part:'Arrange',label:'Period',options:D.days.length>7?[['week','Week'],['month','Month']]:[],when:()=>true},
  {key:'phone',part:'Arrange',label:'Layout',options:[['list','List'],['table','Columns']],when:()=>phone.matches},
  {key:'cells',part:'Arrange',label:'Columns',options:[['full','Wide'],['medium','Balanced'],['compact','Fit screen']],when:()=>!listed()&&(U.span==='month'||phone.matches)},
  {key:'group',part:'Arrange',label:'Group by',options:groups(),when:()=>U.view!=='staff'},
  {key:'gthen',part:'Arrange',label:'Then by',options:[...groups().slice(0,-1),NONE],when:()=>U.view==='grid'&&U.group!=='none'&&!listed(),taken:()=>U.group},
  {key:'lines',part:'Arrange',label:'Sort by',options:[['time','Time'],['type','Duty type'],...(has.open||has.gap?[['open','Open places first']] as [string,string][]:[]),MINE],when:()=>U.view==='grid'&&!listed()},
  {key:'cover',part:'Arrange',label:'Sort by',options:[['name','Name A–Z'],['open','Least filled first'],MINE],when:()=>U.view==='cover'&&!listed()},
  {key:'people',part:'Arrange',label:'Group by',options:teams(),when:()=>U.view==='staff'},
  {key:'then',part:'Arrange',label:'Then by',options:[...teams().slice(0,-1),NONE],when:()=>U.view==='staff'&&U.people!=='none',taken:()=>U.people},
  {key:'sort',part:'Arrange',label:'Sort by',options:[...PEOPLE_SORTS,MINE],when:()=>U.view==='staff'},
  {key:'sort2',part:'Arrange',label:'Then sort by',options:[...PEOPLE_SORTS,NONE],when:()=>U.view==='staff'&&U.sort!=='own',taken:()=>U.sort},
  {key:'two',part:'Look',label:'Two in a day',options:has.time?[['half','Morning, afternoon'],['stack','One after another']]:[],when:()=>U.view==='staff'&&!listed()},
  {key:'side',part:'Figures',label:'Last column',options:has.people?SIDES.filter(x=>x.ok).map(x=>[x.key,x.label]):[],when:()=>U.view==='staff'},
  {key:'clock',part:'Look',label:'Start times',options:has.time?[['off','Hidden'],['on','Shown']]:[],when:()=>U.view==='staff'&&!listed()&&!tight()},
  {key:'names',part:'Look',label:'Names',options:[['full','Full name'],['short','A. Surname'],['last','Surname']],when:()=>has.people&&U.view!=='cover'},
  {key:'max',part:'Look',label:'Names in a session',options:[[1,'1'],[2,'2'],[4,'4'],[99,'All']],when:()=>U.view==='grid'&&has.people&&!tight()&&!listed()},
  {key:'colour',part:'Look',label:'Colour',options:D.services.length&&D.kinds.length?[['service','Service'],['duty','Duty']]:[],when:()=>U.view!=='cover'},
  {key:'rows',part:'Look',label:'Size',options:[['roomy','Normal'],['dense','Small']],when:()=>!listed()&&U.view!=='cover'},
  {key:'wrap',part:'Look',label:'Long text',options:[['wrap','Wrap'],['line','One line']],when:()=>!listed()&&U.view!=='cover'&&!tight()}];
const settle=(kept_:unknown):State=>{const x=(kept_&&typeof kept_==='object'?kept_:{}) as Record<string,unknown>,chosen=(x.on&&typeof x.on==='object'?x.on:{}) as Record<string,unknown>,on:Record<string,string[]>={};
  for(const f of FACETS){const at=chosen[f.key],v=Array.isArray(at)?f.values.filter(y=>at.includes(y)):[];if(v.length)on[f.key]=v;}
  return {...FIRST,...Object.fromEntries(SETTINGS.map(s=>[s.key,one(x[s.key],s.options.map(o=>o[0]),FIRST[s.key])])),view:one(x.view,views,FIRST.view),
    hide:Array.isArray(x.hide)?PARTS.map(p=>p[0]).filter(k=>(x.hide as unknown[]).includes(k)):[],quick:one(x.quick,quicks.map(k=>k[0]),''),q:'',on,tab:typeof x.tab==='string'?x.tab:one(x.view,views,FIRST.view),
    sum:Array.isArray(x.sum)?FIGURES.map(f=>f.key).filter(k=>(x.sum as unknown[]).includes(k)):FIRST.sum,first:Array.isArray(x.first)?DUTIES.filter(k=>(x.first as unknown[]).includes(k)):null,
    pair:Array.isArray(x.pair)&&x.pair.length===2&&x.pair.every(w=>typeof w==='string'&&w.trim()&&w.length<=24)?x.pair as [string,string]:FIRST.pair,
    mine:Object.fromEntries(Object.entries(x.mine&&typeof x.mine==='object'?x.mine as Record<string,unknown>:{}).filter((e):e is [string,string[]]=>Array.isArray(e[1])&&e[1].length<5000&&e[1].every(k=>typeof k==='string')).slice(0,20))};};
function groups():[string,string][]{return [...(D.services.length?[['service','Service'] as [string,string]]:[]),...(D.places.length?[['place','Location'] as [string,string]]:[]),...(D.kinds.length?[['duty','Duty'] as [string,string]]:[]),...(D.kinds.length>1?[['pair',PAIR] as [string,string]]:[]),['none','No groups']];}
function teams():[string,string][]{return [...(has.rank?[['rank','Rank'] as [string,string]]:[]),...(has.programme?[['programme','Programme'] as [string,string]]:[]),...(has.tags?[['tag','Tag'] as [string,string]]:[]),...(D.services.length?[['service','Main service'] as [string,string]]:[]),['none','No groups']];}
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
function passes(s:PageSession):boolean{const q=fold(U.q.trim());
  return (quicks.find(k=>k[0]===U.quick)?.[2]||(()=>true))(s)&&FACETS.every(f=>!U.on[f.key]||f.of(s).some(v=>U.on[f.key].includes(v)))&&(!q||finds(s,q)||(s.w||[]).some(w=>hit(w.p,q)));}

// ---- Order ----
/** What is ordered by hand is kept by a short one-way mark of its words: a browser's store names no one. */
const markOf=(words:string)=>{let h=2166136261;for(const c of words){h^=c.codePointAt(0)!;h=Math.imul(h,16777619);}return (h>>>0).toString(36);};
const places=new WeakMap<string[],Map<string,number>>(),placeOf=(scope:string,words:string)=>{const list=U.mine[scope];if(!list)return 1e9;let at=places.get(list);if(!at)places.set(list,at=new Map(list.map((k,i)=>[k,i])));return at.get(markOf(words))??1e9;};
/** Whether the view shown is in the reader's own order: then its rows and groups can be moved. */
const byHand=()=>(U.view==='staff'?U.sort:U.view==='grid'?U.lines:U.cover)==='own';
const rankAt=(r:string)=>{const i=(D.ranks||[]).indexOf(r.split(' + ')[0]);return i<0?1e6:i;};
/** Groups: the reader's order, else the department's for ranks, else by name; those without one last. */
const byGroup=(kind:string)=>(a:string,b:string)=>(byHand()?placeOf('by:'+kind,a)-placeOf('by:'+kind,b):0)||Number(/^No /.test(a))-Number(/^No /.test(b))||(kind==='rank'?rankAt(a)-rankAt(b):0)||collate.compare(a,b);
/** The service somebody has the most of. */
const mainService=D.people.map((_,p)=>{const n=new Map<string,number>();for(const {s,w} of byPerson[p])if(!gone(w)&&service(s))n.set(service(s),(n.get(service(s))||0)+(hoursOf(s,w)||1));return [...n].sort((a,b)=>b[1]-a[1]||collate.compare(a[0],b[0]))[0]?.[0]||'';});
const teamOf=(kind:string,p:number)=>kind==='rank'?D.people[p].r||'No rank':kind==='programme'?D.people[p].g||'No programme':kind==='tag'?(D.people[p].t||[]).map(x=>x[0]).join(' + ')||'No tag':kind==='service'?mainService[p]||'No service':'';
/** People in the order chosen, over the days shown. */
function byPeople(ds:Set<number>):(a:number,b:number)=>number{const loads=new Map<number,Load>(),of=(p:number)=>{let l=loads.get(p);if(!l)loads.set(p,l=loadOf(p,ds));return l;},hours=(p:number)=>{const l=of(p);return l.goal?l.goal[1]:l.h;};
  const first=(p:number)=>{const x=byPerson[p].find(y=>ds.has(y.s.d)&&!gone(y.w));return x?x.s.d*1e4+Number((spansOf(x.s,x.w)[0]?.a||'0').replace(':','')):1e9;},named=(a:number,b:number)=>collate.compare(label(a),label(b));
  const ways:Record<string,(a:number,b:number)=>number>={name:named,name_desc:(a,b)=>named(b,a),hours_desc:(a,b)=>hours(b)-hours(a),hours_asc:(a,b)=>hours(a)-hours(b),duties_desc:(a,b)=>of(b).n-of(a).n,side_desc:(a,b)=>sideOf(b,ds).sort-sideOf(a,ds).sort,side_asc:(a,b)=>sideOf(a,ds).sort-sideOf(b,ds).sort,first:(a,b)=>first(a)-first(b),own:(a,b)=>placeOf('people',D.people[a].n)-placeOf('people',D.people[b].n)};
  return (a,b)=>ways[U.sort]?.(a,b)||ways[U.sort2]?.(a,b)||named(a,b);}
const lineOf=(s:PageSession,kinds:string[])=>[s.a||'',duty(s),time(s),place(s),kinds.includes('service')?'':service(s)].join('|');

// ---- Drawing ----
const main=el('main',{class:'wrap',tabindex:-1}),quickRow=el('div',{class:'quick'}),strip=el('div',{class:'week'}),keyRow=el('div',{class:'key'}),sum=el('div',{class:'sum'}),sumPlace=el('div',{class:'at'}),keyBox=el('aside',{class:'keybox',id:'key','aria-label':'Key',hidden:true}),
  keyButton=el('button',{type:'button',class:'ib','aria-label':'Key','data-tip':'Key','aria-expanded':false,'aria-controls':'key',on:{click:()=>{hideTip();showKey(keyBox.hidden);}}},icon('key'));
let title='';
const marks=(w:PageSeat)=>[...[...(w.m||'')].filter(m=>MARKS[m]&&(shows('marks')||'AN'.includes(m))).map(m=>el('em',{class:m==='A'?'gone':undefined,'data-tip':MARKS[m][1]},MARKS[m][0])),w.n?el('em',{class:'gone'},w.n):null];
function names(s:PageSession,max:number):Kid[]{const q=fold(U.q.trim()),own=!!q&&!finds(s,q),all=s.w||[];
  // Found people come first, so a match is never behind "+2".
  const list=own?[...all].sort((a,b)=>Number(hit(b.p,q))-Number(hit(a.p,q))):all;
  return [...list.slice(0,max).map(w=>el('span',{class:own&&!hit(w.p,q)?'dim':gone(w)?'gone':undefined},name(w.p),w.v?el('small',{},time(s,w)):null,marks(w))),
    all.length+(s.more||0)>Math.min(max,all.length)?el('span',{class:'more'},'+'+(all.length+(s.more||0)-Math.min(max,all.length))):null,
    s.kept?el('span',{class:'more'},NOT_SHOWN):s.x==='none'?el('span',{class:'more'},'No one'):s.x==='closed'?el('span',{class:'more'},'Closed'):s.x==='published'?el('span',{class:'more'},'Published'):null,s.o?el('b',{class:'open'},`${s.o} open`):s.g&&!s.gs?el('b',{class:'open'},s.g):null,s.u?el('span',{class:'more','data-tip':'On duty without filling a place'},`${s.u} not counted`):null];}
const tone=(s:PageSession)=>s.x==='closed'?'slate off':hue(s);
/** Without anyone to name, a block says its duty. */
const says=(s:PageSession,max:number):Kid[]=>{const n=names(s,max);return n.flat(9).some(Boolean)?n:[el('span',{},duty(s))];};
const block=(s:PageSession,...kids:Kid[])=>el('button',{type:'button',class:'s '+tone(s),'data-of':s.d,'data-tip':[duty(s),time(s),place(s)].filter(Boolean).join(' · '),on:{click:()=>sessionWindow(s)}},el('i',{class:'dot'}),kids);
/** What can be moved says which order it is in, its mark there, and beside whom it stays. */
const movable=(scope:string,words:string,within='')=>byHand()?{'data-own':scope,'data-key':markOf(words),'data-in':within,'data-words':words,'aria-keyshortcuts':'Alt+ArrowUp Alt+ArrowDown'}:{};
const grip=()=>byHand()?el('span',{class:'grip','data-tip':'Drag, press, or Alt and arrows'},icon('grip')):null;
function band(k:string,text:string,note:string,h='',o:{sub?:boolean;kind?:string;within?:string}={}):HTMLElement{const open=!folded.has(U.view+k);
  return el('div',{class:'band '+h+(o.sub?' under':''),'data-band':k,...(o.kind?movable('by:'+o.kind,text,o.within):{})},el('button',{type:'button','aria-expanded':open,on:{click:()=>{if(open)folded.add(U.view+k);else folded.delete(U.view+k);draw();$<HTMLButtonElement>(`[data-band="${CSS.escape(k)}"] button`)?.focus();}}},o.kind?grip():null,icon('fold'),h?el('i'):null,el('bdi',{},text),el('small',{},note)));}
function heading(d:number,count:boolean):HTMLElement{const mo=tight(),xs=count?D.sessions.filter(s=>s.d===d&&s.q):[],need=xs.reduce((a,s)=>a+s.q![1],0),open=D.sessions.reduce((a,s)=>a+(s.d===d?s.o||0:0),0),gaps=count?gapWords(D.sessions.filter(s=>s.d===d)):[];
  return el('div',{class:'h'+(weekend(d)?' we':'')+(mo?' mo':'')+(d===today?' now':''),'data-day':d,role:'columnheader','aria-label':[fmt(d,{weekday:'long',day:'numeric',month:'long'}),...gaps].join(', '),'data-tip':gaps.join(' · ')||undefined},
    el('span',{class:'d'},el('b',{},fmt(d,{day:'numeric'})),fmt(d,{weekday:mo?'narrow':'short'}),!mo&&count&&open?el('span',{class:'lack'},String(open),el('span',{class:'said-open'},' open'),gaps.length?' !':''):!mo&&gaps.length?el('span',{class:'lack'},'!'):null),count&&need?el('div',{class:'fill'+(open?' short':gaps.length?' gap':''),vars:{'--p':Math.max(0,100-open/need*100)+'%'}}):null);}
const firstCol=()=>phone.matches?116:212;
/** As many whole days as there is room for: no column stands cut at the edge. */
const whole=(least:number,rest:number)=>{const room=main.clientWidth-rest;return room<least?least:Math.floor(room/Math.max(1,Math.floor(room/least))*100)/100;};
const frame=(cls:string,first:number,least:number,last:number,corner:Kid,ds:number[],count:boolean,col=whole(least,first+(phone.matches?0:last)))=>el('div',{class:'g '+cls+(last?' ends':'')+(tight()?' tight':'')+(U.rows==='dense'?' dense':'')+(U.wrap==='line'?' line1':'')+(col<128?' mid':''),role:'table',vars:{'--n':ds.length,'--first':first+'px','--col':col+'px','--last':last+'px'}},el('div',{class:'h c0',role:'columnheader'},corner),ds.map(d=>heading(d,count)));
const groupKey=(s:PageSession,kind=U.group):[string,string]=>kind==='service'?[service(s)||'No service',s.s===undefined?'':D.services[s.s].h]:kind==='place'?[place(s)||'No location','']:kind==='duty'?[duty(s),kindOf(s)?.h||'']:kind==='pair'?[U.pair[isFirst(s)?0:1],'']:['',''];

/** Rows drawn since the last choice, by what is in them: a search moves those that stay the same and draws only the others. */
let rows=new Map<string,HTMLElement[]>(),rowsOf='';const numberOf=new Map(D.sessions.map((s,i)=>[s,i]));
const row=(id:string,make:()=>HTMLElement[]):HTMLElement[]=>{let r=rows.get(id);if(!r){if(rows.size>3000)rows.clear();rows.set(id,r=make());}return r;};
/** A month's square: how many work on it, or its code where nothing is said of people. */
const square=(s:PageSession,d:number):HTMLElement=>{const n=working(s),off=(s.w||[]).some(gone),who=s.x==='closed'?'Closed':whoWords(s,w=>label(w.p)+[w.v?` (${time(s,w)})`:'',gone(w)?' (absent)':'',w.m?.includes('N')?' (not counted)':'',w.n?` (${w.n})`:''].join(''),', ')||'No one',open=s.o?`${s.o} open`:s.g&&!s.gs?s.g:'';
  return el('button',{type:'button',class:`k ${tone(s)}${kindOf(s)?.night?' night':''}${lacks(s)?' lacks':''}${off?' part':''}`,'data-of':d,'data-tip':[duty(s),has.who?who:'',open].filter(Boolean).join(' · '),
    'aria-label':`${duty(s)}, ${fmt(d,{day:'numeric',month:'long'})}`+(has.who?`: ${who}`:'')+(open?`, ${open}`:''),on:{click:()=>sessionWindow(s)}},!has.who?code(s):s.kept||s.more?(n||'')+'+':n||(s.o||off?'0':'–'));};
/** Who is away, a line above the duties: names by day, never why. With a filter it would say who is away of whom, so it is not there. */
const AWAY='\nAway',awayOn=(d:number,q='')=>(D.away||[]).filter(([p,a,b])=>d>=a&&d<=b&&(!q||hit(p,q))).map(x=>x[0]).sort((a,b)=>collate.compare(label(a),label(b)));
function awayRows(ds:number[],q:string):HTMLElement[]{const on=ds.map(d=>awayOn(d,q)),n=new Set(on.flat()).size;if(!n||!shows('away')||U.quick||Object.keys(U.on).length)return [];
  const head=band(AWAY,'Away',plural(n,'person','people'));head.classList.add('leave');head.querySelector('svg')!.after(icon('leave'));if(folded.has(U.view+AWAY))return [head];
  return [head,el('div',{class:'r',role:'rowheader','aria-label':'Away'}),...ds.map((d,i)=>{const ps=on[i],max=tight()?0:Math.min(3,U.max);return el('div',{class:'c out'+(weekend(d)?' we':''),role:'cell','data-tip':ps.length?ps.map(p=>label(p)).join(', '):undefined},ps.length?tight()?el('span',{class:'n'},String(ps.length)):[ps.slice(0,max).map(p=>el('button',{type:'button',class:'who-out',on:{click:()=>personWindow(p)}},name(p))),ps.length>max?el('span',{class:'more'},'+'+(ps.length-max)):null]:null);})];}
function grid(ds=shownDays()):HTMLElement{
  const mo=tight(),g=frame('grid',firstCol(),mo?(phone.matches?26:28):wideOr(phone.matches?124:138,92),0,'Duty',ds,true),within=new Set(ds),all=D.sessions.filter(s=>within.has(s.d)&&passes(s));
  const parted=(xs:PageSession[],kind:string):[string,{h:string;list:PageSession[]}][]=>{const by=new Map<string,{h:string;list:PageSession[]}>();for(const s of xs){const [k,h]=groupKey(s,kind);if(!by.has(k))by.set(k,{h,list:[]});by.get(k)!.list.push(s);}return [...by].sort((a,b)=>byGroup(kind)(a[0],b[0]));};
  const q=fold(U.q.trim()),then=U.gthen!==U.group&&U.group!=='none'?U.gthen:'none',said=[U.group,then];
  // One line for each duty at its time and place, in the order chosen; those alike in the order of the day.
  const lines=(list:PageSession[],k:string)=>{const of=new Map<string,PageSession[]>();for(const s of list){const id=lineOf(s,said);of.set(id,[...(of.get(id)||[]),s]);}
    const short=(xs:PageSession[])=>xs.reduce((a,s)=>a+(s.o||0)+(s.g?1:0),0),way=(a:[string,PageSession[]],b:[string,PageSession[]])=>U.lines==='own'?placeOf('lines',k+a[0])-placeOf('lines',k+b[0]):U.lines==='type'?collate.compare(duty(a[1][0]),duty(b[1][0])):U.lines==='open'?short(b[1])-short(a[1]):0;
    for(const [id,xs] of [...of].sort((a,b)=>way(a,b)||collate.compare(a[0],b[0]))){const f=xs[0],own=movable('lines',k+id,k),make=()=>[
      el('div',{class:'r',role:'rowheader',...own,'data-words':own['data-own']?duty(f):undefined,tabindex:own['data-own']?0:undefined},grip(),el('b',{},said.includes('duty')?place(f)||service(f)||duty(f):duty(f)),shows('time')&&time(f)?el('small',{},time(f)):null,!said.includes('service')&&service(f)?el('small',{},service(f)):null,shows('place')&&!said.includes('place')&&!said.includes('duty')&&place(f)?el('small',{},place(f)):null),
      ...ds.map(d=>el('div',{class:'c'+(weekend(d)?' we':''),role:'cell'},xs.filter(s=>s.d===d).map(s=>mo?square(s,d):block(s,says(s,U.max)))))];
      // Where a name was searched for, the others are dimmed: such a row is drawn for that search alone.
      g.append(...(mo||!q||xs.every(s=>finds(s,q))?row([k,id,...xs.map(s=>numberOf.get(s))].join('|'),make):make()));}};
  g.append(...awayRows(ds,q));
  for(const [k,{h,list}] of parted(all,U.group)){
    if(U.group!=='none'){g.append(band(k,k,plural(list.length,'session'),h,{kind:U.group}));if(folded.has(U.view+k))continue;}
    if(then==='none'){lines(list,k);continue;}
    for(const [k2,x] of parted(list,then)){const at=k+'\n'+k2;g.append(band(at,k2,plural(x.list.length,'session'),x.h,{sub:true,kind:then,within:k}));if(!folded.has(U.view+at))lines(x.list,at);}}
  return all.length?g:nothing();}

interface Load{h:number;n:number;parts:{k:string;h:string;hours:number;n:number;note:string}[];goal?:NonNullable<PageData['goal']>[number]}
/** Of the days asked for; a target is set for the whole rota, so beside one the hours are of all of it. */
function loadOf(p:number,ds?:Set<number>):Load{const m=new Map<string,Load['parts'][number]>();let h=0,n=0;for(const {s,w} of byPerson[p]){if(s.x==='closed'||gone(w)||ds&&!D.goal&&!ds.has(s.d))continue;n++;h+=hoursOf(s,w);const k=duty(s)+'|'+service(s),x=m.get(k)||{k:duty(s),h:hue(s),hours:0,n:0,note:service(s)};x.hours+=hoursOf(s,w);x.n++;m.set(k,x);}
  return {h,n,parts:[...m.values()].sort((a,b)=>b.hours-a.hours||b.n-a.n),goal:goalOf.get(p)};}
const loadSum=(l:Load)=>l.parts.reduce((a,x)=>a+(has.hours?x.hours:x.n),0);
/** `most`: the longest bar beside it, so that two bars can be compared. */
function mix(l:Load,most=0):HTMLElement{const sum=loadSum(l)||1,have=l.goal?l.goal[1]:sum,top=l.goal?Math.max(have,l.goal[2])*1.04||1:Math.max(most,have);
  // Beside others a bar has one piece for each colour; a person's own window lists every duty.
  const pieces=new Map<string,number>();l.parts.forEach((x,i)=>{const k=most?x.h:x.h+' '+i;pieces.set(k,(pieces.get(k)||0)+(has.hours?x.hours:x.n));});
  return el('div',{class:'mix','aria-hidden':'true'},[...pieces].map(([k,v])=>el('i',{class:k.split(' ')[0],vars:{'--w':v/sum*have/top*100+'%'}})),l.goal?el('u',{vars:{left:l.goal[2]/top*100+'%'}}):null);}
const over=(l:Load)=>!!l.goal&&l.goal[1]-l.goal[2]>1e-9,round=(n:number)=>String(Math.round(n*10)/10);
interface Side{/** The figures as they are written, one or two. */says:string[];/** The pieces of its bar. */bar:[string,number][];sort:number;tip:string}
/** What the last column says of a person over the days asked for: hours as they are drawn everywhere, or a count of duties. */
function sideOf(p:number,ds:Set<number>):Side{const kind=SIDES.find(x=>x.key===U.side)||SIDES[1],mine=byPerson[p].filter(({s,w})=>s.x!=='closed'&&!gone(w)&&ds.has(s.d)),hues=(of:(x:Duty)=>number):[string,number][]=>{const by=new Map<string,number>();for(const x of mine)by.set(hue(x.s),(by.get(hue(x.s))||0)+of(x));return [...by];};
  if(kind.two){const [a,b,test]=kind.two(),n=mine.filter(test).length,m=mine.length-n;return {says:[String(n),String(m)],bar:[['one',n],['two',m]],sort:n+m/1e4,tip:`${n} ${a.toLowerCase()} · ${m} ${b.toLowerCase()}`};}
  if(kind.key==='services'){const n=new Set(mine.map(x=>service(x.s)).filter(Boolean)).size;return {says:[String(n)],bar:hues(()=>1),sort:n,tip:plural(n,'service')};}
  if(kind.key==='hours'){const l=loadOf(p,ds);return {says:[round(l.goal?l.goal[1]:l.h)],bar:hues(x=>hoursOf(x.s,x.w)),sort:l.goal?l.goal[1]:l.h,tip:l.goal?`${round(l.goal[1])} of ${round(l.goal[2])} h · ${l.goal[3]}`:round(l.h)+' h'};}
  return {says:[String(mine.length)],bar:hues(()=>1),sort:mine.length,tip:plural(mine.length,'duty','duties')};}
const barOf=(x:Side,most:number)=>el('div',{class:'mix','aria-hidden':'true'},x.bar.filter(b=>b[1]>0).map(([h,n])=>el('i',{class:h,vars:{'--w':n/Math.max(1e-9,most)*100+'%'}}))),barSum=(x:Side)=>x.bar.reduce((a,b)=>a+b[1],0);
/** Its head: one word that sorts, or two, each beside its colour. */
const sideHead=():Kid=>{const kind=SIDES.find(x=>x.key===U.side)||SIDES[1],two=kind.two?.();return sorter(two?[two[0],two[1]]:kind.key==='hours'&&D.goal?'Hours, target':kind.label,U.side==='hours'?['hours_desc','hours_asc']:['side_desc','side_asc']);};
interface Team{k:string;sub:string;ps:number[];/** People in the whole group. */n:number}
function staffList(days=shownDays()):Team[]{const q=fold(U.q.trim()),ds=new Set(days),narrowed=!!U.quick||Object.keys(U.on).length>0,by=new Map<string,Map<string,number[]>>(),then=U.people!=='none'&&U.then!==U.people?U.then:'none';
  D.people.forEach((_,p)=>{if(q&&!hit(p,q)&&!byPerson[p].some(({s})=>ds.has(s.d)&&finds(s,q)))return;if(narrowed&&!byPerson[p].some(({s})=>ds.has(s.d)&&passes(s)))return;
    const k=teamOf(U.people,p),k2=teamOf(then,p);if(!by.has(k))by.set(k,new Map());const at=by.get(k)!;at.set(k2,[...(at.get(k2)||[]),p]);});
  const order=byPeople(ds);
  return [...by].sort((a,b)=>byGroup(U.people)(a[0],b[0])).flatMap(([k,subs])=>{const n=[...subs.values()].reduce((a,x)=>a+x.length,0);return [...subs].sort((a,b)=>byGroup(then)(a[0],b[0])).map(([sub_,ps])=>({k,sub:sub_,ps:ps.sort(order),n}));});}
/** A head of the table that sorts by it: pressed again, the other way. */
const sorter=(words:string|[string,string],ways:[string,string])=>{const on=ways.indexOf(U.sort),name_=typeof words==='string'?words:words.join(', ');return el('button',{type:'button',class:'sorter'+(on<0?'':' on'),'data-tip':'Sort by '+name_.toLowerCase(),on:{click:()=>set({sort:ways[on===0?1:0]})}},typeof words==='string'?words:words.map((w,i)=>el('span',{class:'twin'},el('i',{class:i?'two':'one'}),w)),on<0?null:icon(ways[on].endsWith('_desc')?'down':'up'));};
/** Which half of the day a duty is in: 1 before the afternoon begins, 2 after, 3 both (it goes on for two hours or more past it). */
const NOON=D.noon||'12:00',LATE=String(Number(NOON.slice(0,2))+2).padStart(2,'0')+NOON.slice(2);
const halfOf=({s,w}:Duty):0|1|2|3=>{const v=spansOf(s,w)[0];if(!v)return 0;return v.a>=NOON||v.f?2:(v.e||0)>(v.f||0)||v.b>LATE?3:1;};
const CODE=Math.min(54,Math.max(30,12+8*Math.max(0,...D.kinds.map(k=>(k.c||'').length))));
function staff(ds=shownDays()):HTMLElement{
  const mo=tight(),first=ds[0],end=ds.at(-1)!,list=staffList(ds),inside=new Set(ds),sides=D.people.map((_,p)=>sideOf(p,inside)),most=Math.max(1,...sides.map(barSum)),last_=U.side!=='none',narrowed=!!U.quick||Object.keys(U.on).length>0;if(!list.length)return nothing();
  const g=frame('staff',firstCol(),mo?(phone.matches?Math.min(CODE,32):CODE):wideOr(118,90),last_?(SIDES.find(x=>x.key===U.side)?.two?148:120):0,sorter('Person',['name','name_desc']),ds,false);if(last_)g.append(el('div',{class:'h c9',role:'columnheader'},sideHead()));let last='\n';
  for(const {k,sub:under,ps,n} of list){const at=under?k+'\n'+under:k;
    if(U.people!=='none'){if(last!==k){last=k;g.append(band(k,k,String(n),'',{kind:U.people}));}if(folded.has(U.view+k))continue;if(under){g.append(band(at,under,String(ps.length),'',{sub:true,kind:U.then,within:k}));if(folded.has(U.view+at))continue;}}
    const make=(p:number)=>{const out:HTMLElement[]=[],x9=sides[p],rots=(rotOf.get(p)||[]).filter(r=>r[1]<=end&&r[2]>=first);
      out.push(el('button',{type:'button',class:'r',...movable('people',D.people[p].n,at),on:{click:()=>personWindow(p)}},grip(),el('b',{},name(p))));
      const on=(d:number)=>byPerson[p].filter(x=>x.s.d===d),halved=U.two==='half'&&ds.some(d=>{const hs=on(d).map(halfOf);return hs.length>1&&hs.includes(1)&&hs.includes(2)&&!hs.includes(3)&&!hs.includes(0);});
      const chip_=({s,w}:Duty)=>{const off=gone(w),said=[off?MARKS.A[1]:offOn(s.d)?'Away on this day':'',w.m?.includes('N')?MARKS.N[1]:'',w.n||''];return el('button',{type:'button',class:`k ${tone(s)}${nightOf(s,w)?' night':''}${off?' gone':''}${w.n?' need':''}${narrowed&&!passes(s)?' dim':''}${!mo&&(off||w.n)?' tall':''}${offOn(s.d)&&!off?' clash':''}`,'data-of':s.d,'data-tip':[duty(s),service(s),time(s,w),...said].filter(Boolean).join(' · '),'aria-label':[duty(s),service(s),time(s,w),fmt(s.d,{day:'numeric',month:'long'}),...said].filter(Boolean).join(', '),on:{click:()=>sessionWindow(s)}},
        el('bdi',{},!mo&&U.clock==='on'&&spansOf(s,w)[0]?el('small',{},spansOf(s,w)[0].a+' '):null,mo?code(s):duty(s)),off&&!mo?el('em',{},MARKS.A[0]):null,w.n&&!mo?el('em',{},w.n):null);};
      // Who has a morning and an afternoon on one day has both halves on every day, so a free one is seen.
      const cell=(xs:Duty[]):Kid=>{const hs=xs.map(halfOf);if(!halved||!xs.length)return xs.map(chip_);
        if(hs.some(h=>!h||h===3))return el('span',{class:'whole'},xs.map(chip_));
        return [1,2].map(h=>el('span',{class:'half'},xs.filter((_,i)=>hs[i]===h).map(chip_)));};
      // Over so many cells, with the lines between them.
      const across=(n:number)=>`calc(${n*100}% + ${n-1}px)`;
      // A rotation is a band over its days, drawn from the cell it begins in; every cell of the row leaves it its room.
      const runs=(d:number)=>rots.filter(r=>Math.max(first,r[1])===d).map(r=>{const b=Math.min(end,r[2]);return el('span',{class:`rot ${r[4]}${r[1]<first?' before':''}${r[2]>end?' after':''}`,'data-tip':`Rotation · ${r[3]}`,vars:{'--w':across(b-d+1)}},el('bdi',{},r[3]));});
      const room=rots.length?' rr':'';
      const offs=(awayOf.get(p)||[]).filter(([a,b])=>b>=first&&a<=end),offOn=(d:number)=>offs.some(([a,b])=>d>=a&&d<=b),free=(d:number)=>offOn(d)&&!byPerson[p].some(x=>x.s.d===d);
      // A band for each run of days away without a duty; a duty on such a day keeps its own pill, marked.
      const leave=(d:number):Kid=>{if(!free(d)||d>first&&free(d-1))return null;let e=d;while(e<end&&free(e+1))e++;const n=e-d+1;
        return el('span',{class:'off',role:'img','data-tip':'Away','aria-label':`Away, ${fmt(d,{day:'numeric',month:'long'})} to ${fmt(e,{day:'numeric',month:'long'})}`,vars:{'--w':across(n)}},icon('leave'),n>(mo?2:0)?el('span',{},'Away'):null);};
      for(const d of ds)out.push(el('div',{class:'c'+(weekend(d)?' we':'')+(halved?' halves':'')+room,role:'cell'},runs(d),leave(d),cell(on(d))));
      if(last_){const l=U.side==='hours'?loadOf(p,inside):null,much=!!l&&over(l);out.push(el('div',{class:'load'+(x9.says.length>1?' pair':''),role:'cell','data-tip':x9.tip},l?.goal?mix(l):barOf(x9,most),x9.says.map((n,i)=>el('b',{class:much?'over':x9.says.length>1?i?'two':'one':undefined},much?icon('warn'):null,n))));}
      return out;};
    for(const p of ps)g.append(...(narrowed?make(p):row(String(p),()=>make(p))));}
  return g;}

function cover(ds=shownDays()):HTMLElement{
  const mo=tight(),within=new Set(ds),xs=D.sessions.filter(s=>within.has(s.d)&&s.q&&passes(s));if(!xs.length)return nothing();
  const g=frame('cover',firstCol(),mo?28:wideOr(104,72),120,groups().find(x=>x[0]===U.group)![1].replace('No groups','Everything'),ds,true);g.append(el('div',{class:'h c9',role:'columnheader'},'Filled'));
  const by=new Map<string,{h:string;list:PageSession[]}>();for(const s of xs){const [k,h]=groupKey(s);if(!by.has(k))by.set(k,{h,list:[]});by.get(k)!.list.push(s);}
  // One more than needed here fills no place there: with a place open, only filled places are counted.
  const cell=(list:PageSession[])=>{const all=list.reduce((a,s)=>a+s.q![0],0),need=list.reduce((a,s)=>a+s.q![1],0),open=list.reduce((a,s)=>a+(s.o||0),0),filled=list.reduce((a,s)=>a+Math.min(s.q![0],s.q![1]),0),gaps=gapWords(list),lack=open>0||filled<need,have=lack?filled:all,short=lack||gaps.length>0;
    return {filled,need,short,node:!list.length?null:el('div',{class:'q'+(short?' short':have>need?' over':''),'data-tip':`${have} of ${need} places filled${open?` · ${open} open`:have>need?` · ${have-need} over`:''}${gaps.map(g=>' · '+g).join('')}`},mo&&!short&&have===need?el('i',{role:'img','aria-label':'All places filled'}):mo?lack?String(open||need-have):gaps.length?'!':'+'+(have-need):`${have}/${need}${gaps.length?' !':''}`)};};
  const share=(list:PageSession[])=>{const x=cell(list);return x.filled/Math.max(1,x.need);};
  for(const [k,{h,list}] of [...by].sort((a,b)=>(U.cover==='open'?share(a[1].list)-share(b[1].list):0)||byGroup(U.group)(a[0],b[0]))){const all=cell(list);
    g.append(el('div',{class:'r '+h,role:'rowheader',...movable('by:'+U.group,k),tabindex:byHand()?0:undefined},grip(),el('b',{},h?el('i',{class:'dot'}):null,k||'Everything')),...ds.map(d=>el('div',{class:'c'+(weekend(d)?' we':''),role:'cell','data-of':d},cell(list.filter(s=>s.d===d)).node)),
      el('div',{class:'load',role:'cell'},el('div',{class:'mix'},el('i',{class:all.short?'coral':'green',vars:{'--w':all.filled/Math.max(1,all.need)*100+'%'}})),el('b',{},Math.floor(all.filled/Math.max(1,all.need)*100)+'%')));}
  return g;}
/** Says why it is empty, and offers the way back only where there is one. */
const nothing=()=>{const narrowed=!!U.q||!!U.quick||Object.keys(U.on).length>0;return el('div',{class:'none'},icon(narrowed?'filter':'week'),el('p',{},narrowed?'No session matches the filter in these days.':'No sessions in these days.'),narrowed?el('button',{type:'button',class:'btn edge',on:{click:reset}},'Clear filter'):null);};

/** A phone reads one day at a time, or its people as a list; a grid of days would be too small to read or press. */
function agenda(d:number):HTMLElement{const box=el('div',{class:'list'}),all=D.sessions.filter(s=>s.d===d&&passes(s)),by=new Map<string,{h:string;list:PageSession[]}>();
  for(const s of all){const [k,h]=groupKey(s);if(!by.has(k))by.set(k,{h,list:[]});by.get(k)!.list.push(s);}
  for(const [k,{h,list}] of [...by].sort((a,b)=>collate.compare(a[0],b[0])))box.append(k?el('h3',{class:h},h?el('i'):null,el('bdi',{},k)):'',...list.sort((a,b)=>(a.a||'').localeCompare(b.a||'')).map(s=>el('button',{type:'button',class:'s '+tone(s),on:{click:()=>sessionWindow(s)}},el('strong',{},el('span',{},el('i',{class:'dot'}),duty(s)),shows('time')?el('small',{},time(s)):null),
    U.view==='cover'?el('span',{},s.q?`${s.q[0]} of ${s.q[1]} places filled`:'',s.g?[' ',el('b',{class:'open'},s.g)]:null):has.people||has.open||has.gap?names(s,99):null,shows('place')&&place(s)?el('small',{class:'at'},place(s)):null)));
  const off=U.quick||Object.keys(U.on).length||!shows('away')?[]:awayOn(d,fold(U.q.trim()));if(off.length)box.append(el('h3',{class:'leave'},icon('leave'),'Away',el('small',{},String(off.length))),el('div',{class:'outs'},off.map(p=>el('button',{type:'button',class:'who-out',on:{click:()=>personWindow(p)}},name(p)))));
  return all.length||off.length?box:nothing();}
function roll():HTMLElement{const box=el('div',{class:'list'}),list=staffList(),inside=new Set(shownDays()),sides=D.people.map((_,p)=>sideOf(p,inside)),most=Math.max(1,...sides.map(barSum));for(const {k,sub:under,ps} of list)box.append(k?el('h3',{},[k,under].filter(Boolean).join(' · '),el('small',{},String(ps.length))):'',...ps.map(p=>{const x=sides[p],l=U.side==='hours'?loadOf(p,inside):null,much=!!l&&over(l);return el('button',{type:'button',class:'person',...movable('people',D.people[p].n,k+'\n'+under),on:{click:()=>personWindow(p)}},el('b',{},grip(),name(p)),U.side==='none'?null:[l?.goal?mix(l):barOf(x,most),el('span',{class:much?'over':undefined},much?icon('warn'):null,x.says.length>1?x.says.map((n,i)=>el('b',{class:i?'two':'one'},n)):x.tip.split(' · ')[0])]);}));return list.length?box:nothing();}

/** What the marks, codes and colours drawn now mean, a list for each. Words that stand in the view itself are not said again. */
function keys():[string,HTMLElement[]][]{const mo=tight(),table=!listed(),ds=new Set(shownDays()),xs=D.sessions.filter(s=>ds.has(s.d)&&passes(s)),at=U.view,month=mo&&table,
    seen=new Set(xs.flatMap(s=>(s.w||[]).flatMap(w=>[...(w.m||'')]))),mark=(cls:string,sign:string,text:string)=>el('span',{},el('b',{class:cls},sign),text);
  const codes=new Map<string,HTMLElement>(),hues=new Map<string,HTMLElement>();
  if(at==='staff'&&month)for(const k of [...new Set(xs.map(kindOf))])if(k?.c&&k.n)codes.set(k.c+' '+k.n,el('span',{},el('b',{class:'code'+(k.night?' night':'')},el('bdi',{},k.c)),el('bdi',{},k.n)));
  if(at==='staff'&&U.colour==='service')for(const i of new Set(xs.map(s=>s.s)))if(i!==undefined)hues.set(D.services[i].n,el('span',{class:D.services[i].h},el('i'),el('bdi',{},D.services[i].n)));
  const sorted=(m:Map<string,HTMLElement>)=>[...m].sort((a,b)=>collate.compare(a[0],b[0])).map(x=>x[1]),open=has.open&&at!=='staff'&&(at!=='cover'||table),
    marks=[at==='grid'&&!month?[...seen].filter(m=>MARKS[m]&&(shows('marks')||'AN'.includes(m))).map(m=>mark('code',MARKS[m][0],MARKS[m][1])):seen.has('A')&&table&&at!=='cover'?[at==='staff'?mark('code gone','D',MARKS.A[1]):mark('code part','2','Someone on it is absent')]:[],
      at==='grid'&&month?mark('code','3','People on it'):null,open?mark('openkey'+(month?at==='cover'?' soft':' firm':''),month?'1':'1 open','Open places'):null,
      // In the compact squares the edge alone says it; everywhere else the mark or the words do.
      has.gap&&at!=='staff'&&table?mark('openkey'+(month?at==='cover'?' soft':' firm':''),month&&at==='grid'?'3':'!',GAPS.join(' · ')):null,
      at==='staff'&&month&&xs.some(s=>s.w?.some(w=>w.n))?mark('code need','D','Supervisor missing or over their limit'):null,
      at==='staff'&&table&&D.away?el('span',{},el('i',{class:'offkey'}),'Away'):null,at==='staff'&&table&&main.querySelector('.k.clash')?mark('code clash','D','Duty on a day away'):null,at==='staff'&&table&&main.querySelector('.half')?el('span',{},el('i',{class:'halfkey'}),`Above: before ${NOON} · below: after · between: both`):null,at==='staff'&&table&&D.rot?el('span',{},el('i',{class:'rule'}),'Rotation'):null,at==='staff'&&D.goal?el('span',{},el('i',{class:'aim'}),'Target'):null].flat().filter((x):x is HTMLElement=>!!x);
  return ([['Marks',marks],['Duties',sorted(codes)],['Services',sorted(hues)]] as [string,HTMLElement[]][]).filter(x=>x[1].length);}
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
  label=shortened();const ds=shownDays();if(!ds.includes(picked))picked=ds.includes(today)?today:ds[0];
  const now=JSON.stringify([{...U,q:''},ds[0],phone.matches]),place_=[U.view,U.span,U.cells,ds[0],listed()].join();if(now!==rowsOf){rows.clear();rowsOf=now;}
  drawTabs();datePick.value=`${U.span} ${step()}`;
  title=U.span==='month'?monthWords(ds[0]):daysWords(ds);
  $<HTMLButtonElement>('.step .ib').disabled=!step();$<HTMLButtonElement>('.step .ib:last-child').disabled=step()===steps().length-1;
  const chosen=Object.entries(U.on).flatMap(([k,vs])=>vs.map(v=>[k,v] as const));
  const quick=quicks.find(k=>k[0]&&k[0]===U.quick),narrowed=chosen.length||U.q||quick;quickRow.hidden=!narrowed;
  quickRow.replaceChildren(...(narrowed?[...(U.q?[chip(`“${U.q}”`,()=>{input.value='';set({q:''});})]:[]),...(quick?[chip(quick[1],()=>set({quick:''}))]:[]),...chosen.map(([k,v])=>chip(v,()=>toggle(k,v))),el('button',{type:'button',class:'reset',on:{click:reset}},'Reset')]:[]));
  const count=$('.count'),n=chosen.length+Number(!!quick);count.textContent=String(n);count.hidden=!n;
  strip.hidden=!listed()||U.view==='staff';if(!strip.hidden){strip.replaceChildren(...ds.map(d=>el('button',{type:'button','aria-pressed':d===picked,'aria-label':fmt(d,{weekday:'long',day:'numeric',month:'long'}),on:{click:()=>{picked=d;draw();}}},fmt(d,{weekday:'short'}),el('b',{},fmt(d,{day:'numeric'})),el('u',{class:D.sessions.some(s=>s.d===d&&lacks(s))?'short':undefined}))));strip.querySelector('[aria-pressed=true]')?.scrollIntoView({block:'nearest',inline:'center'});}
  const y=main.scrollTop,x=main.scrollLeft;main.replaceChildren(listed()?U.view==='staff'?roll():agenda(picked):table());if(phone.matches)main.prepend(sum);else sumPlace.append(sum);main.scrollTop=y;main.scrollLeft=x;key();sums();
  // A month opens at the day the reader was on, not at its first.
  if(placed!==place_){placed=place_;const day=main.querySelector<HTMLElement>(`.h[data-day="${at}"]`);main.scrollLeft=day?day.offsetLeft-firstCol():0;}}
const table=(ds?:number[]):HTMLElement=>U.view==='grid'?grid(ds):U.view==='staff'?staff(ds):cover(ds);
const chip=(t:string,off:()=>void)=>el('span',{class:'chip'},el('bdi',{},t),el('button',{type:'button','aria-label':'Remove '+t,on:{click:off}},icon('close')));
function set(next:Partial<State>):void{Object.assign(U,next);keep('view',{...U,q:''});draw();}
function toggle(k:string,v:string):void{const now=U.on[k]||[],next={...U.on,[k]:now.includes(v)?now.filter(x=>x!==v):[...now,v]};if(!next[k].length)delete next[k];set({on:next});}
function reset():void{input.value='';set({q:'',quick:'',on:{}});}

// ---- Windows ----
const dialog=el('dialog',{on:{click:(e:Event)=>{if(e.target===dialog)dialog.close();}}}) as HTMLDialogElement;
const closeButton=()=>el('button',{type:'button',class:'ib shut','aria-label':'Close',on:{click:()=>dialog.close()}},icon('close'));
function open(cls:string,...kids:Kid[]):void{hideTip();showKey(false);dialog.className=cls;dialog.replaceChildren(el('div',{class:'pane'},...kids));if(!dialog.open)dialog.showModal();dialog.querySelector('.pane')!.scrollTop=0;}
const tag=(t:string,h:string)=>el('span',{class:'tag '+h},el('bdi',{},t));
function sessionWindow(s:PageSession):void{open('side',el('header',{},el('div',{},el('h2',{},duty(s)),el('p',{},[fmt(s.d,{weekday:'long',day:'numeric',month:'long'}),time(s)].filter(Boolean).join(' · ')),service(s)?tag(service(s),D.services[s.s!].h):null,s.x==='closed'?tag('Closed','slate'):s.x==='published'?tag('Published','slate'):null),closeButton()),
  place(s)||s.q||lacks(s)?el('div',{class:'sec facts'},place(s)?el('div',{},el('small',{},'Location'),el('bdi',{},place(s))):null,s.q?el('div',{},el('small',{},'Places filled'),`${s.q[0]} of ${s.q[1]}`):null,s.o?el('div',{},el('small',{},'Open'),el('b',{class:'open'},String(s.o))):null,s.g?el('div',{},el('small',{},'Also needed'),el('b',{class:'open'},s.g.replace(/^Needs (.)/,(_,c:string)=>c.toUpperCase()))):null):null,
  has.who?el('div',{class:'sec'},(s.w||[]).map(w=>el('button',{type:'button',class:'up'+(w.s!==undefined?' under':'')+(gone(w)?' gone':''),on:{click:()=>personWindow(w.p)}},el('span',{},el('b',{},el('bdi',{},D.people[w.p].n)),el('small',{},[w.v?time(s,w):'',D.people[w.p].r,...[...(w.m||'')].map(m=>MARKS[m]?.[1]),w.n].filter(Boolean).join(' · '),w.s!==undefined?[' · with ',el('bdi',{},D.people[w.s].n),goneFrom(s,w.s)?' (absent)':'']:null)),icon('right'))),s.more?el('p',{class:'more'},'+'+plural(s.more,'other')):null,s.kept?el('p',{class:'more'},NOT_SHOWN):!s.w?.length&&!s.more&&s.x!=='closed'?el('p',{class:'more'},'No one'):null):null);}
function personWindow(p:number):void{const o=D.people[p],l=loadOf(p),mine=byPerson[p],ds=shownDays(),month=months[Math.max(0,months.findIndex(([a,b])=>ds[0]>=a&&ds[0]<=b))],pad=(weekday(month[0])-D.week+7)%7;
  const by=new Map<number,Duty[]>();for(const x of mine)by.set(x.s.d,[...(by.get(x.s.d)||[]),x]);const next=mine.filter(x=>lastDay(x)>=Math.max(ds[0],today));
  open('side',el('header',{},el('div',{},el('h2',{},el('bdi',{},o.n)),o.r||o.g?el('p',{},[o.r,o.g].filter(Boolean).join(' · ')):null,(o.t||[]).map(([t,h])=>tag('#'+t,h))),closeButton()),
    el('div',{class:'sec'},el('div',{class:'nums'},el('b',{class:over(l)?'over':undefined},round(l.goal?l.goal[1]:has.hours?l.h:l.n)),el('span',{},l.goal?`of ${round(l.goal[2])} h · ${l.goal[3]}`:has.hours?'h in all':`${l.n===1?'duty':'duties'} in all`),over(l)?el('strong',{class:'warn'},icon('warn'),`${round(l.goal![1]-l.goal![2])} h over`):null,has.hours||l.goal?el('span',{class:'right'},plural(l.n,'duty','duties')):null),mix(l),
      el('div',{class:'leg'},l.parts.map(x=>[el('i',{class:x.h}),el('span',{},x.k,x.note?[' ',el('small',{},x.note)]:null),el('small',{},x.n+' ×'),el('b',{},has.hours?round(x.hours)+' h':'')]))),
    el('div',{class:'sec'},el('div',{class:'cal'},Array.from({length:7},(_,i)=>el('span',{},new Intl.DateTimeFormat('en-GB',{weekday:'narrow',timeZone:'UTC'}).format(new Date(Date.UTC(2024,0,1+(D.week+i)%7))))),Array.from({length:pad},()=>el('span')),
      Array.from({length:month[1]-month[0]+1},(_,i)=>{const d=month[0]+i,xs=by.get(d)||[],away=(awayOf.get(p)||[]).some(([a,b])=>d>=a&&d<=b);return el(xs.length?'button':'div',{...(xs.length?{type:'button',on:{click:()=>sessionWindow(xs[0].s)},'aria-label':`${fmt(d,{day:'numeric',month:'long'})}: ${xs.map(({s,w})=>[duty(s),time(s,w)].filter(Boolean).join(' ')+(gone(w)?' (absent)':'')).join(', ')}`}:{}),class:xs.length?`on ${tone(xs[0].s)}${nightOf(xs[0].s,xs[0].w)?' night':''}${gone(xs[0].w)?' gone':''}`:away?'away':undefined},fmt(d,{day:'numeric'}),xs.length?el('b',{},el('bdi',{},code(xs[0].s)),xs.length>1?'+':''):null);}))),
    el('div',{class:'sec'},next.slice(0,6).map(({s,w})=>el('button',{type:'button',class:'up'+(gone(w)?' gone':''),on:{click:()=>sessionWindow(s)}},el('time',{},el('b',{},fmt(s.d,{day:'numeric'})),fmt(s.d,{weekday:'short'})),el('span',{},el('b',{},el('bdi',{},duty(s))),el('small',{},[time(s,w),service(s),gone(w)?MARKS.A[1]:''].filter(Boolean).join(' · '))))),!next.length?el('p',{class:'more'},'No duties from here on'):null),
    el('div',{class:'acts'},el('button',{type:'button',class:'btn',on:{click:()=>{dialog.close();input.value=o.n;set({q:o.n});}}},icon('filter'),el('span',{},'Show only')),el('button',{type:'button',class:'btn',on:{click:()=>csv(mine.flatMap(({s,w})=>spansOf(s,w).length?spansOf(s,w).map(x=>({s,x})):[{s}]),o.n)}},icon('save'),el('span',{},'Calendar (CSV)'))));}

// ---- Menus ----
const pick=(s:Setting,again:()=>void)=>{const id='set-'+s.key,options=s.options.filter(o=>!s.taken||o[0]!==s.taken()),box=el('select',{id,on:{change:()=>{const v=options[(box as HTMLSelectElement).selectedIndex][0];set({[s.key]:v} as Partial<State>);again();document.getElementById(id)?.focus();}}},options.map(([v,t])=>el('option',{value:v,selected:U[s.key]===v},pairWords(t))));return el('div',{class:'set'},el('label',{for:id},s.label),el('span',{class:'box'},box,icon('fold')));};
/** Several of a list: closed it is one line that says what is chosen; a long list is searched. */
function several(label_:string,rows:{v:string;t:string;n?:number}[],on:()=>readonly string[],flip:(v:string)=>void,none:string,/** What is chosen narrows nothing. */plain=false):HTMLElement{
  const said=el('span',{class:'said'}),say=()=>{const at=rows.filter(r=>on().includes(r.v));said.textContent=!at.length?none:at.length===rows.length?'All':at.length<3?at.map(r=>r.t).join(', '):`${at.length} of ${rows.length}`;said.classList.toggle('some',!plain&&at.length>0&&at.length<rows.length);};
  const list=rows.map(r=>el('label',{class:'check'},el('input',{type:'checkbox',checked:on().includes(r.v),on:{change:()=>{flip(r.v);say();}}}),el('bdi',{},r.t),r.n===undefined?null:el('small',{},String(r.n))));
  const seek=rows.length>8?el('input',{type:'search',class:'seek',placeholder:'Find','aria-label':'Find in '+label_,on:{input:(e:Event)=>{const q=fold((e.target as HTMLInputElement).value.trim());rows.forEach((r,i)=>{list[i].hidden=!fold(r.t).includes(q);});}}}):null;say();
  return el('details',{class:'several',name:'several'},el('summary',{class:'set'},el('span',{},label_),el('span',{class:'box'},said,icon('fold'))),el('div',{class:'options',role:'group','aria-label':label_},seek,list));}
const pill=(text:string,on:boolean,act:()=>void,n?:number)=>el('button',{type:'button',class:'q','aria-pressed':on,on:{click:act}},text,n===undefined?null:el('small',{},String(n)));
function filterMenu():void{const ds=new Set(shownDays()),xs=D.sessions.filter(s=>ds.has(s.d));
  open('menu',el('header',{},el('h2',{},'Filter'),closeButton()),quicks.length>1?el('div',{class:'sec quicks'},quicks.map(([k,t,f])=>pill(t,U.quick===k,()=>{set({quick:k});filterMenu();},k?xs.filter(f).length:undefined))):null,
    FACETS.length?el('div',{class:'sec sets'},FACETS.map(f=>{const n=new Map<string,number>();for(const s of xs)for(const v of new Set(f.of(s)))n.set(v,(n.get(v)||0)+1);return several(f.label,f.values.map(v=>({v,t:v,n:n.get(v)||0})),()=>U.on[f.key]||[],v=>toggle(f.key,v),'All');})):null,
    el('div',{class:'acts'},el('button',{type:'button',class:'btn',on:{click:()=>{reset();filterMenu();}}},'Reset'),el('button',{type:'button',class:'btn main',on:{click:()=>dialog.close()}},'Done')));}
/** The settings stand in three groups that fold; those opened stay open while the page is. */
const unfolded=new Set(['Arrange']);
function viewMenu():void{
  const part=(name_:Setting['part'],...more:Kid[])=>{const list=SETTINGS.filter(s=>s.part===name_&&s.options.length>1&&s.when()).map(s=>pick(s,viewMenu));if(!list.length&&!more.some(Boolean))return null;
    const box=el('details',{class:'sec folds',open:unfolded.has(name_)},el('summary',{},name_,icon('fold')),el('div',{class:'sets'},list,more)) as HTMLDetailsElement;box.addEventListener('toggle',e=>{if(e.target===box){if(box.open)unfolded.add(name_);else unfolded.delete(name_);}});return box;};
  open('menu',el('header',{},el('h2',{},'View settings'),closeButton()),part('Arrange'),
    part('Look',PARTS.length?several('Show',PARTS.map(([v,t])=>({v,t})),()=>PARTS.map(p=>p[0]).filter(shows),k=>set({hide:shows(k)?[...U.hide,k]:U.hide.filter(x=>x!==k)}),'Nothing more'):null),
    part('Figures',several('In the bar',FIGURES.filter(f=>f.ok).map(f=>({v:f.key,t:f.label()})),()=>U.sum,k=>set({sum:U.sum.includes(k)?U.sum.filter(x=>x!==k):[...U.sum,k]}),'Nothing',true),
      DUTIES.length>1?[el('div',{class:'set'},el('span',{},'Told apart'),el('span',{class:'names2'},[0,1].map(i=>el('input',{type:'text',maxlength:24,value:U.pair[i],'aria-label':i?'Name of the second kind':'Name of the first kind',on:{change:(e:Event)=>{const v=(e.target as HTMLInputElement).value.trim();if(!v)return;const pair=[...U.pair] as [string,string];pair[i]=v;set({pair});viewMenu();}}})))),
        several(U.pair[0]+' are',DUTIES.map(v=>({v,t:v})),()=>DUTIES.filter(ofFirst),v=>{const now=DUTIES.filter(ofFirst);set({first:now.includes(v)?now.filter(x=>x!==v):[...now,v]});},'None',true)]:null),
    el('div',{class:'tiles'},...actions()));}
const tile=(name_:string,short:string,k:keyof typeof ICONS,act:()=>void)=>el('button',{type:'button',class:'tile','aria-label':name_,on:{click:act}},icon(k),short);
const actions=()=>{const all=[...document.querySelectorAll<HTMLElement>('[data-band]')].map(b=>U.view+b.dataset.band),shut=all.length>0&&all.every(k=>folded.has(k));
  return [all.length?tile(shut?'Open all':'Collapse all',shut?'Open':'Collapse',shut?'spread':'shut',()=>{all.forEach(k=>shut?folded.delete(k):folded.add(k));draw();viewMenu();}):null,
    tile('Reset view','Reset','reset',()=>{folded.clear();set({...FIRST,view:U.view,tab:U.view,span:U.span,q:U.q,quick:U.quick,on:U.on});viewMenu();}),
    tile('Save what is shown (CSV)','CSV','save',()=>{const ds=shownDays(),all=D.sessions.filter(s=>ds.includes(s.d)),list=all.filter(passes);csv(list.map(s=>({s,x:spansOf(s)[0]})),'schedule',list.length<all.length);}),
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
function standing(scope:string):string[]{const kind=scope.slice(3),all=scope==='people'?D.people.map((_,p)=>p).sort(byPeople(new Set(shownDays()))).map(p=>D.people[p].n)
  :scope==='lines'?[...main.querySelectorAll<HTMLElement>('[data-own=lines]')].map(n=>n.dataset.key!):[...new Set(U.view==='staff'?D.people.map((_,p)=>teamOf(kind,p)):D.sessions.map(s=>groupKey(s,kind)[0]))].sort(byGroup(kind));
  return scope==='lines'?[...new Set([...all,...(U.mine.lines||[])])]:all.map(markOf);}
function place_(n:HTMLElement,to:number):HTMLElement|null{const list=beside(n),from=list.indexOf(n),at=Math.max(0,Math.min(list.length-1,to));if(at===from)return n;
  const scope=n.dataset.own!,key=n.dataset.key!,next=standing(scope).filter(k=>k!==key),by=next.indexOf(list[at].dataset.key!);next.splice(at>from?by+1:by,0,key);
  set({mine:{...U.mine,[scope]:next}});said.textContent=`${n.dataset.words} is ${at+1} of ${list.length}`;
  return [...main.querySelectorAll<HTMLElement>('[data-own]')].find(x=>x.dataset.own===scope&&x.dataset.key===key&&x.dataset.in===n.dataset.in)||null;}
const focusOf=(n:HTMLElement|null)=>(n?.matches('.band')?n.querySelector('button'):n)?.focus();
function moveMenu(n:HTMLElement):void{const list=beside(n),at=list.indexOf(n),go=(to:number)=>{const next=place_(n,to);if(next)moveMenu(next);};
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
function showTip(n:Element|null):void{const t=n?.closest<HTMLElement>('[data-tip]');if(!t){hideTip();return;}tip.textContent=t.dataset.tip!;tip.hidden=false;(t.closest('dialog')||document.body).append(tip);
  const r=t.getBoundingClientRect(),b=tip.getBoundingClientRect();tip.style.setProperty('left',Math.max(8,Math.min(innerWidth-b.width-8,r.left+r.width/2-b.width/2))+'px');tip.style.setProperty('top',(r.top>b.height+14?r.top-b.height-6:r.bottom+6)+'px');}
root.addEventListener('pointerover',e=>{if(e.pointerType==='mouse')showTip(e.target as Element);});root.addEventListener('focusin',e=>{if((e.target as Element).matches?.(':focus-visible'))showTip(e.target as Element);});root.addEventListener('focusout',hideTip);
root.addEventListener('click',e=>{const t=e.target as Element;if(!t.closest?.('button,a,input,label,summary'))showTip(t);});

// ---- The page ----
function turn():void{const dark=root.dataset.theme?root.dataset.theme==='dark':matchMedia('(prefers-color-scheme:dark)').matches;root.dataset.theme=dark?'light':'dark';keep('theme',root.dataset.theme);}
const theme=kept<string>('theme','');if(theme==='dark'||theme==='light')root.dataset.theme=theme;
const input=el('input',{type:'search',placeholder:'Search','aria-label':'Search',autocomplete:'off'}) as HTMLInputElement;let typing=0;
input.addEventListener('input',()=>{clearTimeout(typing);typing=window.setTimeout(()=>set({q:input.value}),90);});
/** The views: those that come with the page, then the reader's own. Up to three favourites are tabs; the rest are a press away. */
const VIEW_WORDS:Record<View,string>={grid:'Grid',staff:'Staff',cover:'Coverage'},TABS=3;
interface Tab{id:string;name:string;view:View;own:boolean}
const allTabs=():Tab[]=>[...views.map(v=>({id:v as string,name:VIEW_WORDS[v],view:v,own:false})),...saved.map(v=>({id:'my:'+v.name,name:v.name,view:settle(v.state).view,own:true}))];
let stars=((x:unknown)=>Array.isArray(x)?x.filter((k):k is string=>typeof k==='string'):views as string[])(kept<unknown>('stars',null));
const starred=()=>allTabs().filter(x=>stars.includes(x.id)).slice(0,TABS),shownTab=()=>allTabs().find(x=>x.id===U.tab&&x.view===U.view)||allTabs().find(x=>x.id===U.view)!;
const tabRow=el('nav',{class:'tabs','aria-label':'Views'}),moreViews=el('button',{type:'button',class:'ib','aria-label':'All views','data-tip':'All views','aria-haspopup':'dialog',on:{click:()=>viewsMenu()}},icon('all'));
function openTab(x:Tab):void{const own=saved.find(v=>x.own&&'my:'+v.name===x.id);if(!own){set({view:x.view,tab:x.id});return;}U={...settle(own.state),tab:x.id};input.value='';keep('view',U);draw();}
function drawTabs():void{const on=shownTab(),list=starred();if(!list.some(x=>x.id===on.id))list.push(on);
  tabRow.replaceChildren(...list.map(x=>el('button',{type:'button',class:'tab','aria-current':x.id===on.id?'true':undefined,'aria-label':x.name,on:{click:()=>openTab(x)}},icon(x.view),el('span',{class:'w'},el('bdi',{},x.name)))));}
/** What a saved view holds beside its name and the words searched for. */
const kernel=(s:State)=>JSON.stringify({...s,q:'',tab:''});
function viewsMenu():void{const on=shownTab(),text=el('input',{type:'text',maxlength:40,placeholder:'Save as a new view','aria-label':'Name this view'}) as HTMLInputElement,full=starred().length>=TABS;
  const put=(n:string)=>{saved=[...saved.filter(v=>v.name!==n),{name:n,state:{...U,q:''}}].slice(-20);keep('saved',saved);U.tab='my:'+n;if(starred().length<TABS&&!stars.includes(U.tab)){stars=[...stars,U.tab];keep('stars',stars);}keep('view',{...U,q:''});draw();viewsMenu();},save=()=>{const n=text.value.trim();if(n)put(n);else text.focus();};
  dialog.style.setProperty('--x',Math.max(8,moreViews.getBoundingClientRect().left-8)+'px');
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
const tool=(name_:string,k:keyof typeof ICONS,act:()=>void,...kids:Kid[])=>el('button',{type:'button',class:'ib','aria-label':name_,'data-tip':name_,'aria-haspopup':'dialog',on:{click:act}},icon(k),kids);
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
    tabRow,moreViews,quickRow,sumPlace,
    el('div',{class:'step'},el('button',{type:'button',class:'ib','aria-label':'Earlier',on:{click:()=>move(-1)}},icon('left')),el('span',{class:'box plain'},datePick,icon('fold')),el('button',{type:'button',class:'ib','aria-label':'Later',on:{click:()=>move(1)}},icon('right'))),
    el('label',{class:'find'},icon('find'),input,el('kbd',{},'/')),FACETS.length||quicks.length>1?tool('Filter','filter',filterMenu,el('span',{class:'count',hidden:true})):el('span',{class:'count',hidden:true}),tool('View settings','view',viewMenu),keyButton),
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
