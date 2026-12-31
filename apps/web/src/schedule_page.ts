/** The interactive schedule page: the program inside the exported file. It reads the one object beside it (page_data.ts)
 *  and draws it, with no other source: nothing is fetched, and every name is put in as text. The build bundles this
 *  module and csv_text.ts into the one script the file carries, so it imports values from there alone. What is not in the object is
 *  not offered: no people, no Staff; no places counted, no Coverage. */
import type {PageData,PageSession,PageSeat,PageSpan} from './page_data.js';
import {csvText} from './csv_text.js';

type Kid=Node|string|number|null|undefined|false|Kid[];
type View='grid'|'staff'|'cover';
interface State{view:View;span:'week'|'month';group:string;people:string;names:'full'|'short'|'last';colour:'service'|'duty';max:number;sort:'name'|'hours';quick:string;q:string;on:Record<string,string[]>}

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
const PATHS={left:'M10 3 5 8l5 5',right:'m6 3 5 5-5 5',filter:'M2 4h12M4.5 8h7M7 12h2',view:'M2 5h6M12 5h2M2 11h2M8 11h6M10 3v4M6 9v4',save:'M8 2v8m0 0 3-3m-3 3L5 7M3 13h10',theme:'M13 9.5A5.5 5.5 0 0 1 6.5 3 5.5 5.5 0 1 0 13 9.5Z',find:'M7 12A5 5 0 1 0 7 2a5 5 0 0 0 0 10Zm3.6-1.4L14 14',close:'m4 4 8 8m0-8-8 8',fold:'m4 6 4 4 4-4',print:'M4 6V2h8v4M4 12H2V6h12v6h-2M4 9.5h8V14H4z',more:'M3 8h.01M8 8h.01M13 8h.01',warn:'M8 2 14.5 13.5h-13L8 2ZM8 6.5v3M8 11.6h.01'};
function icon(k:keyof typeof PATHS):SVGElement{const s=document.createElementNS(SVG,'svg'),p=document.createElementNS(SVG,'path');s.setAttribute('viewBox','0 0 16 16');s.setAttribute('aria-hidden','true');p.setAttribute('d',PATHS[k]);s.append(p);return s;}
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
const MARKS:Record<string,[string,string]>={L:['TL','Team lead'],S:['Sup','Supervisor'],T:['Tr','Trainee'],O:['OT','Overtime'],E:['E','External'],A:['absent','Absent on this duty'],N:['NC','Not counted: does not fill a place']};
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
const FIRST:State={view:'grid',span:'week',group:D.services.length?'service':'none',people:has.rank?'rank':'none',names:'full',colour:D.services.length?'service':'duty',max:4,sort:'name',quick:'',q:'',on:{}};
const views:View[]=['grid',...(has.people?['staff' as const]:[]),...(has.cover?['cover' as const]:[])];
const quicks:[string,string,(s:PageSession)=>boolean][]=[['','Everything',()=>true],...(has.open?[['open','Open places',(s:PageSession)=>!!s.o] as [string,string,(s:PageSession)=>boolean]]:[]),
  ...GAPS.map(g=>['gap:'+g,g,(s:PageSession)=>s.g===g] as [string,string,(s:PageSession)=>boolean]),
  ...(D.kinds.some(k=>k.night)?[['night','Nights',(s:PageSession)=>!!kindOf(s)?.night] as [string,string,(s:PageSession)=>boolean]]:[]),...(D.sessions.some(s=>weekend(s.d))&&D.sessions.some(s=>!weekend(s.d))?[['weekend','Weekend',(s:PageSession)=>weekend(s.d)] as [string,string,(s:PageSession)=>boolean]]:[]),
  ...((r:string[])=>r.length>1&&r.length<6?r.map(k=>['rank:'+k,k,(s:PageSession)=>(s.w||[]).some(w=>D.people[w.p].r===k)] as [string,string,(s:PageSession)=>boolean]):[])([...new Set(D.people.map(p=>p.r||'').filter(Boolean))].sort(collate.compare))];
/** What a browser kept may be of another file, or damaged: each choice is taken only where this file has it. */
const one=<T>(v:unknown,of:readonly T[],or:T):T=>of.includes(v as T)?v as T:or;
const settle=(kept_:unknown):State=>{const x=(kept_&&typeof kept_==='object'?kept_:{}) as Record<string,unknown>,chosen=(x.on&&typeof x.on==='object'?x.on:{}) as Record<string,unknown>,on:Record<string,string[]>={};
  for(const f of FACETS){const at=chosen[f.key],v=Array.isArray(at)?f.values.filter(y=>at.includes(y)):[];if(v.length)on[f.key]=v;}
  return {view:one(x.view,views,FIRST.view),span:D.days.length<=7?'week':one(x.span,['week','month'],FIRST.span),group:one(x.group,groups().map(g=>g[0]),FIRST.group),people:one(x.people,teams().map(g=>g[0]),FIRST.people),names:one(x.names,['full','short','last'],FIRST.names),
    colour:one(x.colour,['service','duty'],FIRST.colour),max:one(x.max,[1,2,4,99],FIRST.max),sort:one(x.sort,['name','hours'],FIRST.sort),quick:one(x.quick,quicks.map(k=>k[0]),''),q:'',on};};
function groups():[string,string][]{return [...(D.services.length?[['service','Service'] as [string,string]]:[]),...(D.places.length?[['place','Location'] as [string,string]]:[]),...(D.kinds.length?[['duty','Duty'] as [string,string]]:[]),['none','No groups']];}
function teams():[string,string][]{return [...(has.rank?[['rank','Rank'] as [string,string]]:[]),...(has.programme?[['programme','Programme'] as [string,string]]:[]),['none','No groups']];}
let U:State=settle(kept<unknown>('view',{}));
const folded=new Set<string>(),phone=matchMedia('(max-width:700px)');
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

// ---- Drawing ----
const main=el('main',{class:'wrap',tabindex:-1}),quickRow=el('div',{class:'quick'}),strip=el('div',{class:'week'}),keyRow=el('div',{class:'key'}),title=el('b',{'aria-live':'polite'});
const marks=(w:PageSeat)=>[...[...(w.m||'')].filter(m=>MARKS[m]).map(m=>el('em',{class:m==='A'?'gone':undefined,'data-tip':MARKS[m][1]},MARKS[m][0])),w.n?el('em',{class:'gone'},w.n):null];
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
function band(k:string,text:string,note:string,h=''):HTMLElement{const open=!folded.has(U.view+k);
  return el('div',{class:'band '+h,'data-band':k},el('button',{type:'button','aria-expanded':open,on:{click:()=>{if(open)folded.add(U.view+k);else folded.delete(U.view+k);draw();$<HTMLButtonElement>(`[data-band="${CSS.escape(k)}"] button`)?.focus();}}},icon('fold'),h?el('i'):null,el('bdi',{},text),el('small',{},note)));}
function heading(d:number,count:boolean):HTMLElement{const mo=U.span==='month',xs=count?D.sessions.filter(s=>s.d===d&&s.q):[],need=xs.reduce((a,s)=>a+s.q![1],0),open=D.sessions.reduce((a,s)=>a+(s.d===d?s.o||0:0),0),gaps=count?gapWords(D.sessions.filter(s=>s.d===d)):[];
  return el('div',{class:'h'+(weekend(d)?' we':'')+(mo?' mo':'')+(d===today?' now':''),'data-day':d,role:'columnheader','aria-label':[fmt(d,{weekday:'long',day:'numeric',month:'long'}),...gaps].join(', '),'data-tip':gaps.join(' · ')||undefined},
    el('span',{class:'d'},el('b',{},fmt(d,{day:'numeric'})),fmt(d,{weekday:mo?'narrow':'short'}),!mo&&count&&open?el('span',{class:'lack'},`${open} open${gaps.length?' !':''}`):!mo&&gaps.length?el('span',{class:'lack'},'!'):null),count&&need?el('div',{class:'fill'+(open?' short':gaps.length?' gap':''),vars:{'--p':Math.max(0,100-open/need*100)+'%'}}):null);}
const frame=(cls:string,first:number,col:number,last:number,corner:string,ds:number[],count:boolean)=>el('div',{class:'g '+cls,role:'table',vars:{'--n':ds.length,'--first':first+'px','--col':col+'px','--last':last+'px'}},el('div',{class:'h c0',role:'columnheader'},corner),ds.map(d=>heading(d,count)));
const groupKey=(s:PageSession):[string,string]=>U.group==='service'?[service(s)||'No service',s.s===undefined?'':D.services[s.s].h]:U.group==='place'?[place(s)||'No location','']:U.group==='duty'?[duty(s),kindOf(s)?.h||'']:['',''];

/** Rows drawn since the last choice, by what is in them: a search moves those that stay the same and draws only the others. */
let rows=new Map<string,HTMLElement[]>(),rowsOf='';const numberOf=new Map(D.sessions.map((s,i)=>[s,i]));
const row=(id:string,make:()=>HTMLElement[]):HTMLElement[]=>{let r=rows.get(id);if(!r){if(rows.size>3000)rows.clear();rows.set(id,r=make());}return r;};
/** A month's square: how many work on it, or its code where nothing is said of people. */
const square=(s:PageSession,d:number):HTMLElement=>{const n=working(s),off=(s.w||[]).some(gone),who=s.x==='closed'?'Closed':whoWords(s,w=>label(w.p)+[w.v?` (${time(s,w)})`:'',gone(w)?' (absent)':'',w.m?.includes('N')?' (not counted)':'',w.n?` (${w.n})`:''].join(''),', ')||'No one',open=s.o?`${s.o} open`:s.g&&!s.gs?s.g:'';
  return el('button',{type:'button',class:`k ${tone(s)}${kindOf(s)?.night?' night':''}${lacks(s)?' lacks':''}${off?' part':''}`,'data-of':d,'data-tip':[duty(s),has.who?who:'',open].filter(Boolean).join(' · '),
    'aria-label':`${duty(s)}, ${fmt(d,{day:'numeric',month:'long'})}`+(has.who?`: ${who}`:'')+(open?`, ${open}`:''),on:{click:()=>sessionWindow(s)}},!has.who?code(s):s.kept||s.more?(n||'')+'+':n||(s.o||off?'0':'–'));};
function grid():HTMLElement{
  const ds=shownDays(),mo=U.span==='month',g=frame('grid',212,mo?30:138,0,'Duty',ds,true),within=new Set(ds),all=D.sessions.filter(s=>within.has(s.d)&&passes(s));
  const by=new Map<string,{h:string;list:PageSession[]}>();for(const s of all){const [k,h]=groupKey(s);if(!by.has(k))by.set(k,{h,list:[]});by.get(k)!.list.push(s);}
  for(const [k,{h,list}] of [...by].sort((a,b)=>collate.compare(a[0],b[0]))){
    if(U.group!=='none'){g.append(band(k,k,plural(list.length,'session'),h));if(folded.has(U.view+k))continue;}
    // One line for each duty at its time and place, in the order of the day.
    const lines=new Map<string,PageSession[]>();for(const s of list){const id=[s.a||'',duty(s),time(s),place(s),U.group==='service'?'':service(s)].join('|');lines.set(id,[...(lines.get(id)||[]),s]);}
    const q=fold(U.q.trim());
    for(const [id,xs] of [...lines].sort((a,b)=>collate.compare(a[0],b[0]))){const f=xs[0],make=()=>[
      el('div',{class:'r',role:'rowheader'},el('b',{},U.group==='duty'?place(f)||service(f)||duty(f):duty(f)),time(f)?el('small',{},time(f)):null,U.group!=='service'&&service(f)?el('small',{},service(f)):null,U.group!=='place'&&U.group!=='duty'&&place(f)?el('small',{},place(f)):null),
      ...ds.map(d=>el('div',{class:'c'+(weekend(d)?' we':''),role:'cell'},xs.filter(s=>s.d===d).map(s=>mo?square(s,d):block(s,says(s,U.max)))))];
      // Where a name was searched for, the others are dimmed: such a row is drawn for that search alone.
      g.append(...(mo||!q||xs.every(s=>finds(s,q))?row([k,id,...xs.map(s=>numberOf.get(s))].join('|'),make):make()));}}
  return all.length?g:nothing();}

interface Load{h:number;n:number;parts:{k:string;h:string;hours:number;n:number;note:string}[];goal?:NonNullable<PageData['goal']>[number]}
function loadOf(p:number):Load{const m=new Map<string,Load['parts'][number]>();let h=0,n=0;for(const {s,w} of byPerson[p]){if(s.x==='closed'||gone(w))continue;n++;h+=hoursOf(s,w);const k=duty(s)+'|'+service(s),x=m.get(k)||{k:duty(s),h:hue(s),hours:0,n:0,note:service(s)};x.hours+=hoursOf(s,w);x.n++;m.set(k,x);}
  return {h,n,parts:[...m.values()].sort((a,b)=>b.hours-a.hours||b.n-a.n),goal:goalOf.get(p)};}
function mix(l:Load):HTMLElement{const sum=l.parts.reduce((a,x)=>a+(has.hours?x.hours:x.n),0)||1,have=l.goal?l.goal[1]:sum,top=Math.max(have,l.goal?.[2]||0)*1.04||1;
  return el('div',{class:'mix','aria-hidden':'true'},l.parts.map(x=>el('i',{class:x.h,vars:{'--w':(has.hours?x.hours:x.n)/sum*have/top*100+'%'}})),l.goal?el('u',{vars:{left:l.goal[2]/top*100+'%'}}):null);}
const over=(l:Load)=>!!l.goal&&l.goal[1]-l.goal[2]>1e-9,round=(n:number)=>String(Math.round(n*10)/10);
function staffList():[string,number[]][]{const q=fold(U.q.trim()),ds=new Set(shownDays()),narrowed=!!U.quick||Object.keys(U.on).length>0,by=new Map<string,number[]>(),hours=D.people.map((_,p)=>U.sort==='hours'?loadOf(p).h:0);
  D.people.forEach((x,p)=>{if(q&&!hit(p,q)&&!byPerson[p].some(({s})=>ds.has(s.d)&&finds(s,q)))return;if(narrowed&&!byPerson[p].some(({s})=>ds.has(s.d)&&passes(s)))return;
    const k=U.people==='rank'?x.r||'No rank':U.people==='programme'?x.g||'No programme':'';by.set(k,[...(by.get(k)||[]),p]);});
  return [...by].sort((a,b)=>collate.compare(a[0],b[0])).map(([k,ps])=>[k,ps.sort((a,b)=>hours[b]-hours[a]||collate.compare(label(a),label(b)))]);}
function staff():HTMLElement{
  const ds=shownDays(),mo=U.span==='month',first=ds[0],end=ds.at(-1)!,list=staffList(),narrowed=!!U.quick||Object.keys(U.on).length>0;if(!list.length)return nothing();
  const g=frame('staff',212,mo?30:92,150,'Person',ds,false);g.append(el('div',{class:'h c9',role:'columnheader'},has.hours?D.goal?'Hours, target':'Hours':'Duties'));
  for(const [k,ps] of list){if(U.people!=='none'){g.append(band(k,k,String(ps.length)));if(folded.has(U.view+k))continue;}
    const make=(p:number)=>{const out:HTMLElement[]=[],l=loadOf(p),rots=(rotOf.get(p)||[]).filter(r=>r[1]<=end&&r[2]>=first),skip=new Set<number>();
      out.push(el('button',{type:'button',class:'r',on:{click:()=>personWindow(p)}},el('b',{},name(p)),rots.map(r=>el('small',{class:'where '+r[4]},el('i'),r[3]))));
      for(const d of ds){if(skip.has(d))continue;const xs=byPerson[p].filter(x=>x.s.d===d),z=(awayOf.get(p)||[]).find(([a,b])=>d>=a&&d<=b),ro=rots.find(r=>d>=r[1]&&d<=r[2]);
        if(z&&!xs.length){let e=d;while(e<Math.min(z[1],end)&&!byPerson[p].some(x=>x.s.d===e+1))e++;for(let i=d;i<=e;i++)skip.add(i);
          out.push(el('div',{class:'c',role:'cell',vars:{'grid-column':'span '+(e-d+1)}},el('div',{class:'rib','data-tip':'Away',role:'img','aria-label':`Away, ${fmt(d,{day:'numeric',month:'long'})} to ${fmt(e,{day:'numeric',month:'long'})}`},e-d>(mo?1:-1)?'Away':'')));continue;}
        out.push(el('div',{class:'c'+(weekend(d)?' we':'')+(ro?` ro${d===Math.max(first,ro[1])?' from':''}${d===Math.min(end,ro[2])?' to':''}`:''),role:'cell'},ro?el('i',{class:'line '+ro[4],'data-tip':ro[3]}):null,
          xs.map(({s,w})=>{const off=gone(w),said=[off?MARKS.A[1]:'',w.m?.includes('N')?MARKS.N[1]:'',w.n||''];return el('button',{type:'button',class:`k ${tone(s)}${nightOf(s,w)?' night':''}${off?' gone':''}${w.n?' need':''}${narrowed&&!passes(s)?' dim':''}`,'data-of':d,'data-tip':[duty(s),service(s),time(s,w),...said].filter(Boolean).join(' · '),'aria-label':[duty(s),service(s),time(s,w),fmt(d,{day:'numeric',month:'long'}),...said].filter(Boolean).join(', '),on:{click:()=>sessionWindow(s)}},el('bdi',{},mo?code(s):duty(s)),off&&!mo?el('em',{},MARKS.A[0]):null,w.n&&!mo?el('em',{},w.n):null);})));}
      out.push(el('div',{class:'load',role:'cell'},mix(l),el('b',{class:over(l)?'over':undefined,'data-tip':l.goal?`${round(l.goal[1])} of ${round(l.goal[2])} h · ${l.goal[3]}`:undefined},over(l)?icon('warn'):null,round(l.goal?l.goal[1]:has.hours?l.h:l.n))));return out;};
    for(const p of ps)g.append(...(narrowed?make(p):row(String(p),()=>make(p))));}
  return g;}

function cover():HTMLElement{
  const ds=shownDays(),mo=U.span==='month',within=new Set(ds),xs=D.sessions.filter(s=>within.has(s.d)&&s.q&&passes(s));if(!xs.length)return nothing();
  const g=frame('cover',212,mo?30:92,110,groups().find(x=>x[0]===U.group)![1].replace('No groups','Everything'),ds,true);g.append(el('div',{class:'h c9',role:'columnheader'},'Filled'));
  const by=new Map<string,{h:string;list:PageSession[]}>();for(const s of xs){const [k,h]=groupKey(s);if(!by.has(k))by.set(k,{h,list:[]});by.get(k)!.list.push(s);}
  const cell=(list:PageSession[])=>{const have=list.reduce((a,s)=>a+s.q![0],0),need=list.reduce((a,s)=>a+s.q![1],0),open=list.reduce((a,s)=>a+(s.o||0),0),gaps=gapWords(list),lack=open>0||have<need,short=lack||gaps.length>0;
    return {have,need,short,node:!list.length?null:el('div',{class:'q'+(short?' short':have>need?' over':''),'data-tip':`${have} of ${need} places filled${open?` · ${open} open`:have>need?` · ${have-need} over`:''}${gaps.map(g=>' · '+g).join('')}`},mo&&!short&&have===need?el('i',{role:'img','aria-label':'All places filled'}):mo?lack?String(open||need-have):gaps.length?'!':'+'+(have-need):`${have}/${need}${gaps.length?' !':''}`)};};
  for(const [k,{h,list}] of [...by].sort((a,b)=>collate.compare(a[0],b[0]))){const all=cell(list);
    g.append(el('div',{class:'r '+h,role:'rowheader'},el('b',{},h?el('i',{class:'dot'}):null,k||'Everything')),...ds.map(d=>el('div',{class:'c'+(weekend(d)?' we':''),role:'cell','data-of':d},cell(list.filter(s=>s.d===d)).node)),
      el('div',{class:'load',role:'cell'},el('div',{class:'mix'},el('i',{class:all.short?'coral':'green',vars:{'--w':Math.min(100,all.have/Math.max(1,all.need)*100)+'%'}})),el('b',{},Math.round(all.have/Math.max(1,all.need)*100)+'%')));}
  return g;}
const nothing=()=>el('p',{class:'none'},'Nothing here. ',el('button',{type:'button',class:'reset',on:{click:reset}},'Show everything'));

/** A phone reads one day at a time, or its people as a list; a grid of days would be too small to read or press. */
function agenda(d:number):HTMLElement{const box=el('div',{class:'list'}),all=D.sessions.filter(s=>s.d===d&&passes(s)),by=new Map<string,{h:string;list:PageSession[]}>();
  for(const s of all){const [k,h]=groupKey(s);if(!by.has(k))by.set(k,{h,list:[]});by.get(k)!.list.push(s);}
  for(const [k,{h,list}] of [...by].sort((a,b)=>collate.compare(a[0],b[0])))box.append(k?el('h3',{class:h},h?el('i'):null,el('bdi',{},k)):'',...list.sort((a,b)=>(a.a||'').localeCompare(b.a||'')).map(s=>el('button',{type:'button',class:'s '+tone(s),on:{click:()=>sessionWindow(s)}},el('strong',{},el('span',{},el('i',{class:'dot'}),duty(s)),el('small',{},time(s))),
    U.view==='cover'?el('span',{},s.q?`${s.q[0]} of ${s.q[1]} places filled`:'',s.g?[' ',el('b',{class:'open'},s.g)]:null):has.people||has.open||has.gap?names(s,99):null,place(s)?el('small',{class:'at'},place(s)):null)));
  return all.length?box:nothing();}
function roll():HTMLElement{const box=el('div',{class:'list'}),list=staffList();for(const [k,ps] of list)box.append(k?el('h3',{},k,el('small',{},String(ps.length))):'',...ps.map(p=>{const l=loadOf(p);return el('button',{type:'button',class:'one',on:{click:()=>personWindow(p)}},el('b',{},name(p)),mix(l),el('span',{class:over(l)?'over':undefined},over(l)?icon('warn'):null,l.goal?`${round(l.goal[1])} of ${round(l.goal[2])} h`:has.hours?round(l.h)+' h':plural(l.n,'duty','duties')));}));return list.length?box:nothing();}

function key():void{const codes=new Map<string,{c:string;n:string;night?:1}>();if(U.view==='staff'||U.span==='month')for(const k of D.kinds)if(k.c&&k.n&&!codes.has(k.c+k.n))codes.set(k.c+k.n,k as {c:string;n:string});
  const seen=new Set(D.sessions.flatMap(s=>(s.w||[]).flatMap(w=>[...(w.m||'')])));
  keyRow.replaceChildren(...[U.view==='staff'?[...codes.values()].map(k=>el('span',{},el('b',{class:'code'+(k.night?' night':'')},k.c),k.n)):[],
    U.view!=='cover'&&U.view==='staff'&&U.colour==='service'?D.services.map(s=>el('span',{class:s.h},el('i'),el('bdi',{},s.n))):[],
    U.view==='grid'&&(U.span==='week'||phone.matches)?[...seen].filter(m=>MARKS[m]).map(m=>el('span',{},el('b',{class:'code'},MARKS[m][0]),MARKS[m][1])):seen.has('A')&&!phone.matches&&U.view!=='cover'?el('span',{},el('b',{class:'code '+(U.view==='staff'?'gone':'part')},el('bdi',{},U.view==='staff'?'D':'2')),U.view==='staff'?MARKS.A[1]:'Someone on it is absent'):[],
    U.view==='grid'&&U.span==='month'&&!phone.matches?el('span',{},el('b',{class:'code'},'3'),'People on it'):null,has.open&&U.view!=='staff'?el('span',{},el('b',{class:'openkey'+(U.span==='month'&&!phone.matches?U.view==='cover'?' soft':' firm':'')},U.span==='month'&&!phone.matches?'1':'1 open'),'Open places'):null,
    // In the month's squares the edge alone says it; everywhere else the mark or the words do.
    has.gap&&U.view!=='staff'&&!phone.matches?el('span',{},el('b',{class:'openkey'+(U.span!=='month'?'':U.view==='cover'?' soft':' firm')},U.span==='month'&&U.view==='grid'?'3':'!'),GAPS.join(' · ')):null,
    U.view==='staff'&&U.span==='month'&&D.sessions.some(s=>s.w?.some(w=>w.n))?el('span',{},el('b',{class:'code need'},'D'),'Supervisor missing or over their limit'):null,
    U.view==='staff'&&D.away?el('span',{},el('i',{class:'hatch'}),'Away'):null,U.view==='staff'&&D.rot?el('span',{},el('i',{class:'rule'}),'Rotation'):null,U.view==='staff'&&D.goal?el('span',{},el('i',{class:'aim'}),'Target'):null].flat().filter((x):x is HTMLElement=>!!x));}
function draw():void{
  label=shortened();const ds=shownDays();if(!ds.includes(picked))picked=ds.includes(today)?today:ds[0];
  const now=JSON.stringify([{...U,q:''},ds[0],phone.matches]);if(now!==rowsOf){rows.clear();rowsOf=now;}
  for(const b of document.querySelectorAll<HTMLElement>('[data-view]'))b.setAttribute('aria-checked',String(b.dataset.view===U.view));
  for(const b of document.querySelectorAll<HTMLElement>('[data-span]'))b.setAttribute('aria-checked',String(b.dataset.span===U.span));
  title.textContent=U.span==='month'?fmt(ds[0],{month:'long',year:'numeric'}):ds.length>1?`${fmt(ds[0],{day:'numeric',...(D.days[ds[0]].slice(5,7)===D.days[ds.at(-1)!].slice(5,7)?{}:{month:'short'})})} – ${fmt(ds.at(-1)!,{day:'numeric',month:'short'})}`:fmt(ds[0],{day:'numeric',month:'short'});
  $<HTMLButtonElement>('.step .ib').disabled=!step();$<HTMLButtonElement>('.step .ib:last-child').disabled=step()===steps().length-1;
  const within=new Set(ds),chosen=Object.entries(U.on).flatMap(([k,vs])=>vs.map(v=>[k,v] as const));
  quickRow.replaceChildren(...quicks.map(([k,t,f])=>el('button',{type:'button',class:'q','aria-pressed':U.quick===k,on:{click:()=>set({quick:k})}},t,k?el('small',{},String(D.sessions.filter(s=>within.has(s.d)&&f(s)).length)):null)),
    ...saved.map((v,i)=>el('span',{class:'q mine'},el('button',{type:'button',on:{click:()=>{U=settle(v.state);keep('view',U);draw();}}},v.name),el('button',{type:'button',class:'x','aria-label':'Remove '+v.name,on:{click:()=>{saved=saved.filter((_,n)=>n!==i);keep('saved',saved);draw();}}},'×'))),
    ...(chosen.length||U.q?[el('i',{class:'vr'}),...(U.q?[chip(`“${U.q}”`,()=>{input.value='';set({q:''});})]:[]),...chosen.map(([k,v])=>chip(v,()=>toggle(k,v))),el('button',{type:'button',class:'reset',on:{click:reset}},'Reset')]:[]));
  const count=$('.count');count.textContent=String(chosen.length);count.hidden=!chosen.length;
  strip.hidden=!phone.matches||U.view==='staff';if(!strip.hidden){strip.replaceChildren(...ds.map(d=>el('button',{type:'button','aria-pressed':d===picked,'aria-label':fmt(d,{weekday:'long',day:'numeric',month:'long'}),on:{click:()=>{picked=d;draw();}}},fmt(d,{weekday:'short'}),el('b',{},fmt(d,{day:'numeric'})),el('u',{class:D.sessions.some(s=>s.d===d&&lacks(s))?'short':undefined}))));strip.querySelector('[aria-pressed=true]')?.scrollIntoView({block:'nearest',inline:'center'});}
  const y=main.scrollTop,x=main.scrollLeft;main.replaceChildren(phone.matches?U.view==='staff'?roll():agenda(picked):U.view==='grid'?grid():U.view==='staff'?staff():cover());main.scrollTop=y;main.scrollLeft=x;key();}
const chip=(t:string,off:()=>void)=>el('span',{class:'chip'},el('bdi',{},t),el('button',{type:'button','aria-label':'Remove '+t,on:{click:off}},'×'));
function set(next:Partial<State>):void{Object.assign(U,next);keep('view',{...U,q:''});draw();}
function toggle(k:string,v:string):void{const now=U.on[k]||[],next={...U.on,[k]:now.includes(v)?now.filter(x=>x!==v):[...now,v]};if(!next[k].length)delete next[k];set({on:next});}
function reset():void{input.value='';set({q:'',quick:'',on:{}});}

// ---- Windows ----
const dialog=el('dialog',{on:{click:(e:Event)=>{if(e.target===dialog)dialog.close();}}}) as HTMLDialogElement;
const closeButton=()=>el('button',{type:'button',class:'ib shut','aria-label':'Close',on:{click:()=>dialog.close()}},icon('close'));
function open(cls:string,...kids:Kid[]):void{hideTip();dialog.className=cls;dialog.replaceChildren(el('div',{class:'pane'},...kids));if(!dialog.open)dialog.showModal();dialog.querySelector('.pane')!.scrollTop=0;}
const tag=(t:string,h:string)=>el('span',{class:'tag '+h},el('bdi',{},t));
function sessionWindow(s:PageSession):void{open('side',el('header',{},el('div',{},el('h2',{},duty(s)),el('p',{},[fmt(s.d,{weekday:'long',day:'numeric',month:'long'}),time(s)].filter(Boolean).join(' · ')),service(s)?tag(service(s),D.services[s.s!].h):null,s.x==='closed'?tag('Closed','slate'):s.x==='published'?tag('Published','slate'):null),closeButton()),
  place(s)||s.q||lacks(s)?el('div',{class:'sec facts'},place(s)?el('div',{},el('small',{},'Location'),el('bdi',{},place(s))):null,s.q?el('div',{},el('small',{},'Places filled'),`${s.q[0]} of ${s.q[1]}`):null,s.o?el('div',{},el('small',{},'Open'),el('b',{class:'open'},String(s.o))):null,s.g?el('div',{},el('small',{},'Also needed'),el('b',{class:'open'},s.g.replace(/^Needs (.)/,(_,c:string)=>c.toUpperCase()))):null):null,
  has.who?el('div',{class:'sec'},(s.w||[]).map(w=>el('button',{type:'button',class:'up'+(w.s!==undefined?' under':'')+(gone(w)?' gone':''),on:{click:()=>personWindow(w.p)}},el('span',{},el('b',{},el('bdi',{},D.people[w.p].n)),el('small',{},[w.v?time(s,w):'',D.people[w.p].r,...[...(w.m||'')].map(m=>MARKS[m]?.[1]),w.n].filter(Boolean).join(' · '),w.s!==undefined?[' · with ',el('bdi',{},D.people[w.s].n),goneFrom(s,w.s)?' (absent)':'']:null)),icon('right'))),s.more?el('p',{class:'more'},'+'+plural(s.more,'other')):null,s.kept?el('p',{class:'more'},NOT_SHOWN):!s.w?.length&&!s.more&&s.x!=='closed'?el('p',{class:'more'},'No one'):null):null);}
function personWindow(p:number):void{const o=D.people[p],l=loadOf(p),mine=byPerson[p],ds=shownDays(),month=months[Math.max(0,months.findIndex(([a,b])=>ds[0]>=a&&ds[0]<=b))],pad=(weekday(month[0])-D.week+7)%7;
  const by=new Map<number,Duty[]>();for(const x of mine)by.set(x.s.d,[...(by.get(x.s.d)||[]),x]);const next=mine.filter(x=>lastDay(x)>=Math.max(ds[0],today));
  open('side',el('header',{},el('div',{},el('h2',{},el('bdi',{},o.n)),o.r||o.g?el('p',{},[o.r,o.g].filter(Boolean).join(' · ')):null,(o.t||[]).map(([t,h])=>tag('#'+t,h))),closeButton()),
    el('div',{class:'sec'},el('div',{class:'nums'},el('b',{class:over(l)?'over':undefined},round(l.goal?l.goal[1]:has.hours?l.h:l.n)),el('span',{},l.goal?`of ${round(l.goal[2])} h · ${l.goal[3]}`:has.hours?'h':l.n===1?'duty':'duties'),over(l)?el('strong',{class:'warn'},icon('warn'),`${round(l.goal![1]-l.goal![2])} h over`):null,has.hours||l.goal?el('span',{class:'right'},plural(l.n,'duty','duties')):null),mix(l),
      el('div',{class:'leg'},l.parts.map(x=>[el('i',{class:x.h}),el('span',{},x.k,x.note?[' ',el('small',{},x.note)]:null),el('small',{},x.n+' ×'),el('b',{},has.hours?round(x.hours)+' h':'')]))),
    el('div',{class:'sec'},el('div',{class:'cal'},Array.from({length:7},(_,i)=>el('span',{},new Intl.DateTimeFormat('en-GB',{weekday:'narrow',timeZone:'UTC'}).format(new Date(Date.UTC(2024,0,1+(D.week+i)%7))))),Array.from({length:pad},()=>el('span')),
      Array.from({length:month[1]-month[0]+1},(_,i)=>{const d=month[0]+i,xs=by.get(d)||[],away=(awayOf.get(p)||[]).some(([a,b])=>d>=a&&d<=b);return el(xs.length?'button':'div',{...(xs.length?{type:'button',on:{click:()=>sessionWindow(xs[0].s)},'aria-label':`${fmt(d,{day:'numeric',month:'long'})}: ${xs.map(({s,w})=>[duty(s),time(s,w)].filter(Boolean).join(' ')+(gone(w)?' (absent)':'')).join(', ')}`}:{}),class:xs.length?`on ${tone(xs[0].s)}${nightOf(xs[0].s,xs[0].w)?' night':''}${gone(xs[0].w)?' gone':''}`:away?'away':undefined},fmt(d,{day:'numeric'}),xs.length?el('b',{},el('bdi',{},code(xs[0].s)),xs.length>1?'+':''):null);}))),
    el('div',{class:'sec'},next.slice(0,6).map(({s,w})=>el('button',{type:'button',class:'up'+(gone(w)?' gone':''),on:{click:()=>sessionWindow(s)}},el('time',{},el('b',{},fmt(s.d,{day:'numeric'})),fmt(s.d,{weekday:'short'})),el('span',{},el('b',{},el('bdi',{},duty(s))),el('small',{},[time(s,w),service(s),gone(w)?MARKS.A[1]:''].filter(Boolean).join(' · '))))),!next.length?el('p',{class:'more'},'No duties from here on'):null),
    el('div',{class:'acts'},el('button',{type:'button',class:'btn',on:{click:()=>{dialog.close();input.value=o.n;set({q:o.n});}}},icon('filter'),el('span',{},'Show only')),el('button',{type:'button',class:'btn',on:{click:()=>csv(mine.flatMap(({s,w})=>spansOf(s,w).length?spansOf(s,w).map(x=>({s,x})):[{s}]),o.n)}},icon('save'),el('span',{},'Calendar (CSV)'))));}

// ---- Menus ----
const choice=(label_:string,k:keyof State,o:[string|number,string][])=>o.length<2?null:el('div',{class:'field'},el('small',{},label_),el('div',{class:'seg',role:'radiogroup','aria-label':label_},o.map(([v,t])=>el('button',{type:'button',role:'radio','aria-checked':U[k]===v,on:{click:(e:Event)=>{set({[k]:v} as Partial<State>);for(const b of (e.currentTarget as HTMLElement).parentElement!.children)b.setAttribute('aria-checked',String(b===e.currentTarget));}}},t))));
function filterMenu():void{open('menu',el('header',{},el('h2',{},'Filter'),closeButton()),FACETS.map(f=>{const n=new Map<string,number>();for(const s of D.sessions)for(const v of new Set(f.of(s)))n.set(v,(n.get(v)||0)+1);
  return el('details',{class:'sec',open:f.values.length<9||!!U.on[f.key]},el('summary',{},f.label),f.values.map(v=>el('label',{class:'check'},el('input',{type:'checkbox',checked:!!U.on[f.key]?.includes(v),on:{change:()=>toggle(f.key,v)}}),el('bdi',{},v),el('small',{},String(n.get(v))))));}),
  el('div',{class:'acts'},el('button',{type:'button',class:'btn',on:{click:()=>{reset();filterMenu();}}},'Reset'),el('button',{type:'button',class:'btn main',on:{click:()=>dialog.close()}},'Done')));}
function viewMenu():void{const text=el('input',{type:'text',maxlength:40,placeholder:'Name this view','aria-label':'Name this view'}) as HTMLInputElement;
  const save=()=>{const n=text.value.trim();if(!n){text.focus();return;}saved=[...saved.filter(v=>v.name!==n),{name:n,state:{...U,q:''}}].slice(-20);keep('saved',saved);dialog.close();draw();};
  const all=()=>[...document.querySelectorAll<HTMLElement>('[data-band]')].map(b=>U.view+b.dataset.band),bands=!phone.matches&&all().length>0;
  open('menu',el('header',{},el('h2',{},'View'),closeButton()),el('div',{class:'sec'},U.view==='staff'?choice('Group by','people',teams()):choice('Group by','group',groups()),has.people?choice('Names','names',[['full','Full'],['short','A. Short'],['last','Last']]):null,
    U.view==='grid'&&has.people?choice('Names in a session','max',[[1,'1'],[2,'2'],[4,'4'],[99,'All']]):null,U.view==='staff'?choice('Sort','sort',[['name','Name'],['hours',has.hours?'Hours':'Duties']]):null,D.services.length&&D.kinds.length?choice('Colour','colour',[['service','Service'],['duty','Duty']]):null,
    bands?el('div',{class:'two'},el('button',{type:'button',class:'btn edge',on:{click:()=>{all().forEach(k=>folded.add(k));draw();}}},'Collapse all'),el('button',{type:'button',class:'btn edge',on:{click:()=>{folded.clear();draw();}}},'Open all')):null),
    el('div',{class:'sec save'},text,el('button',{type:'button',class:'btn main',on:{click:save}},'Save view')),
    el('div',{class:'sec rows'},...actions()));text.addEventListener('keydown',e=>{if(e.key==='Enter')save();});}
const actions=()=>[el('button',{type:'button',class:'row',on:{click:()=>{const ds=shownDays(),all=D.sessions.filter(s=>ds.includes(s.d)),list=all.filter(passes);csv(list.map(s=>({s,x:spansOf(s)[0]})),'schedule',list.length<all.length);}}},icon('save'),'Save what is shown (CSV)'),el('button',{type:'button',class:'row',on:{click:()=>{dialog.close();setTimeout(()=>print());}}},icon('print'),'Print'),el('button',{type:'button',class:'row',on:{click:turn}},icon('theme'),'Light or dark')];
/** The rows shown, through the app's one CSV writer: what a spreadsheet would run stays text. Each row is a stretch of time with its
 *  own dates; beside a session's, whoever is there for a part of it has theirs. A draft, and what is left out here or before, are in its name. */
function csv(list:{s:PageSession;x?:PageSpan}[],what:string,fewer=false):void{
  const cols:[string,boolean,(s:PageSession,x?:PageSpan)=>string][]=[['Date',true,(s,x)=>dateOf(s.d,x?.f)],['Start',has.time,(_,x)=>x?.a||''],['End date',has.time,(s,x)=>x?dateOf(s.d,x.e):''],['End',has.time,(_,x)=>x?.b||''],['Duty',D.kinds.length>0,duty],['Service',D.services.length>0,service],['Location',D.places.length>0,place],
    ['People',has.who,s=>whoWords(s,w=>D.people[w.p].n+(w.v||w.m||w.n?` (${[w.v?time(s,w):'',...[...w.m||''].map(m=>MARKS[m]?.[1]),w.n].filter(Boolean).join(', ')})`:''),'; ')],['Open places',has.open,s=>s.o?String(s.o):''],['Also needed',has.gap,s=>s.g||''],
    // A closed session has no one on it, and would else read as one nobody works.
    ['Status',D.sessions.some(s=>s.x==='closed'||s.x==='published'),s=>s.x==='closed'?'Closed':s.x==='published'||!D.draft?'Published':'Draft']],on=cols.filter(c=>c[1]);
  const url=URL.createObjectURL(new Blob(['\uFEFF'+csvText([on.map(c=>c[0]),...list.map(({s,x})=>on.map(c=>c[2](s,x)))])],{type:'text/csv;charset=utf-8'})),a=el('a',{href:url,download:`${what.replace(/[\\/:*?"<>|\p{C}]/gu,'-').slice(0,80)}${D.draft?' (draft, not published)':''}${D.left||fewer?' filtered':''}.csv`}) as HTMLAnchorElement;
  a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}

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
const seg=(k:'view'|'span',o:[string,string][],c='')=>el('div',{class:'seg '+c,role:'radiogroup','aria-label':k==='view'?'View':'Days'},o.map(([v,t])=>el('button',{type:'button',role:'radio',['data-'+k]:v,on:{click:()=>set({[k]:v} as Partial<State>)}},t)));
const move=(by:number)=>{const n=steps()[step()+by];if(n){at=n[0];picked=at;draw();}};
const state=()=>D.draft?el('span',{class:'draft'},[D.plan,'Draft, not published',D.check].filter(Boolean).join(' · ')):D.status||D.check?el('span',{},D.status,D.status&&D.check?' · ':'',D.check?el('strong',{class:'draft'},D.check):null):null,whose=()=>el('bdi',{},[D.title,D.dept].filter(Boolean).join(' · ')||'Schedule');
const foot=el('footer',{class:'foot'},el('b',{},[`Made ${D.made}`,D.by].filter(Boolean).join(' by ')),D.rev!==undefined?el('b',{},`Revision ${D.rev}`):null,D.note?el('b',{class:'lack'},D.note):null,keyRow);
// Whoever is sent the page must see that it is not everything: above the schedule here, and on every printed page.
const left=()=>D.left?el('p',{class:'left'},el('bdi',{},D.left)):null;
document.body.replaceChildren(el('div',{class:'bar'},el('div',{class:'who'},el('b',{},whose()),state()||(D.period?el('span',{},D.period):null)),
    views.length>1?seg('view',views.map(v=>[v,{grid:'Grid',staff:'Staff',cover:'Coverage'}[v]] as [string,string])):null,D.days.length>7?seg('span',[['week','Week'],['month','Month']],'period'):null,
    el('div',{class:'step'},el('button',{type:'button',class:'ib','aria-label':'Earlier',on:{click:()=>move(-1)}},icon('left')),title,el('button',{type:'button',class:'ib','aria-label':'Later',on:{click:()=>move(1)}},icon('right'))),el('span',{class:'grow'}),
    el('label',{class:'find'},icon('find'),input,el('kbd',{},'/')),FACETS.length?el('button',{type:'button',class:'btn','aria-label':'Filter','aria-haspopup':'dialog',on:{click:filterMenu}},icon('filter'),el('span',{class:'w'},'Filter'),el('span',{class:'count',hidden:true})):el('span',{class:'count',hidden:true}),
    el('button',{type:'button',class:'btn','aria-label':'View','aria-haspopup':'dialog',on:{click:viewMenu}},icon('view'),el('span',{class:'w'},'View'))),
  left()||'',quickRow,strip,main,foot,dialog,tip);
root.addEventListener('keydown',e=>{if(e.key==='Escape')hideTip();if(dialog.open||e.ctrlKey||e.metaKey||e.altKey)return;const typed=e.target===input;
  if(e.key==='/'&&!typed){e.preventDefault();input.focus();input.select();}else if(e.key==='Escape'&&typed){if(input.value){input.value='';set({q:''});}else input.blur();}
  else if(!typed&&!(e.target as Element).closest?.('[role=radiogroup],.wrap')&&e.key==='ArrowRight')move(1);else if(!typed&&!(e.target as Element).closest?.('[role=radiogroup],.wrap')&&e.key==='ArrowLeft')move(-1);});
/** Paper has the whole view, light, whatever is on screen. A table of one column holds it, because its heading is the one
 *  thing a browser repeats: every page says whose schedule it is, its dates, that it is a draft, and its days.
 *  Its foot is inside too, or the key could end on a page that says none of it. */
addEventListener('beforeprint',()=>{hideTip();if(main.querySelector('.sheet'))return;
  const was=[...main.childNodes],drawn=phone.matches?U.view==='staff'?staff():U.view==='cover'?cover():grid():main.firstElementChild!;if(!drawn.classList.contains('g'))return;
  const body=drawn.cloneNode(true) as HTMLElement,head=body.cloneNode(false) as HTMLElement;head.append(...[...body.children].filter(x=>x.classList.contains('h')));
  main.replaceChildren(el('table',{class:'sheet',role:'presentation'},el('thead',{},el('tr',{},el('td',{},el('div',{class:'top'},el('b',{},whose()),el('span',{},title.textContent),state()),left(),head))),el('tbody',{},el('tr',{},el('td',{},body)),el('tr',{},el('td',{},foot)))));
  addEventListener('afterprint',()=>{main.replaceChildren(...was);main.after(foot);},{once:true});});
phone.addEventListener('change',draw);draw();
}
if(typeof document!=='undefined')page();
