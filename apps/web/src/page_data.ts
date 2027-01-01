/** What the interactive schedule page holds: a plain object made here, field by field, from the sessions the Schedule
 *  already read. A field that is switched off, or that this reader may not see, is never put in; nothing is hidden
 *  later, because the file leaves the app for good. Rows point at each other by place in their list, never by a record's id. */
import type {PrintData,PrintParticipant,PrintSession} from './schedule_print.js';
import {EXTERNAL_MARK,legendMark,plural,toLocal} from './dom.js';
import {filteredLine,filteredWords,type LeftOut} from './export_filtered.js';
import {fullNameOf} from './person_label.js';
import type {Row} from './types.js';
import {PRINT_PAGE_PARTS} from './generated.js';
import {ROLE_GAP_WORDS} from './planner_logic.js';
import {teamOrder} from './planner_teams.js';
import {timeParts,workedHours,workedSpans} from './export_layout.js';

/** Each part that can be switched off: the page's own, and those it has in common with paper (Include). */
export const PAGE_PARTS=['title','period','status','printed_by','filters',...Object.keys(PRINT_PAGE_PARTS) as (keyof typeof PRINT_PAGE_PARTS)[]] as const;
export type PagePart=(typeof PAGE_PARTS)[number];
/** Parts of people's records that only a reader of the whole team is offered. */
export const TEAM:ReadonlySet<PagePart>=new Set(['rank','programme','tags','away','rotations','targets','places','open']);
export const ofTeam=(k:PagePart):boolean=>TEAM.has(k);
/** Parts that say something of a person: without the people there is no one to say it of. */
const OF_PEOPLE:ReadonlySet<PagePart>=new Set(['rank','programme','tags','lead','overtime','supervisor','away','rotations','targets']);

export interface PageSource{
  schedule:PrintData;title:string;department:string;period:string;draft:boolean;status:string;/** With a draft: its name, and its check where that is missing or old. */plan?:string;check?:string;by:string;
  /** What the view leaves out and its filters written out (export_filtered.ts). */left?:LeftOut|null;filters?:string[];
  /** When it was made, in the department's words, and the revision it was made from. */
  made:string;revision:number|null;
  /** People's names as chosen for the sheet, told apart where two would read the same. */
  name:(personId:string)=>string;
  /** Read with their own permission; absent where this reader has none. Away says that alone, never why. */
  away?:ReadonlyMap<string,ReadonlySet<string>>;rotations?:readonly {person_id:string;first:string;last:string;name:string;hue:string}[];
  targets?:readonly {person_id:string;have:number;amount:number;period:string;/** The amount before the check lowered it, and by what (load_bar.ts targetNote). */full?:number;note?:string;/** It counts some of a person's duties only. */some?:boolean}[];
  /** Every rank in the department's own order; only those of people on the page go in. */ranks?:readonly string[];
  /** Said on the page: what was asked for and could not be read whole. */
  note?:string;
}
export interface PagePerson{n:string;r?:string;g?:string;t?:[string,string][]}
export interface PageKind{n?:string;c?:string;h:string;night?:1}
/** From `a` to `b`; `f`, `e`: how many dates after the session's own day it begins and ends; `z`: it runs a day or more. */
export interface PageSpan{a:string;b:string;f?:number;e?:number;z?:1}
/** One person on a session: their place in `people`, their marks, their supervisor's place, and what is said of it (Needs supervisor).
 *  Who is not there for all of it has their own times (`v`), hours (`h`) and whether they work the night (`i`): what is said of a
 *  person is read from here, never from the session. */
export interface PageSeat{p:number;v?:PageSpan[];h?:number;i?:0|1;m?:string;s?:number;n?:string}
export interface PageSession extends Partial<PageSpan>{d:number;k?:number;s?:number;l?:number;h?:number;w?:PageSeat[];more?:number;kept?:1;o?:number;/** Everyone needed is there, but not a team lead or a skill; `gs`: its people's own words say so. */g?:string;gs?:1;/** On published paper: how many fill no place, for no name says it. */u?:number;q?:[number,number];x?:'closed'|'published'|'none'}
/** `zone`: whose clock says which day is today. `store`: a one-way mark of the department, so a view saved in one department's page never shows in another's. */
/** `marks`: each mark drawn, by its letter in a seat: its short sign, its words and its colour, as the department has them. */
export interface PageData{v:1;marks?:Record<string,[string,string,string?]>;store?:string;draft:boolean;made:string;rev?:number;title?:string;dept?:string;period?:string;status?:string;by?:string;/** What is left out, in the line every file says it in. */left?:string;note?:string;
  /** The draft's own name, and what the check of a draft or of published cover is worth where that is not current. */plan?:string;check?:string;
  /** The ranks on the page in the department's own order; where its afternoon begins, when that is not 12:00. */ranks?:string[];noon?:string;
  zone:string;days:string[];weekend:number[];week:number;kinds:PageKind[];services:{n:string;h:string}[];places:string[];people:PagePerson[];sessions:PageSession[];
  away?:[number,number,number][];rot?:[number,number,number,string,string][];goal?:[number,number,number,string,{full?:number;note?:string;some?:1}?][]}

/** The parts that go in: those chosen, less what this reader is never offered. */
export function pageParts(chosen:Iterable<PagePart>,team:boolean):Set<PagePart>{
  const on=new Set([...chosen].filter(k=>PAGE_PARTS.includes(k)&&(team||!TEAM.has(k))));
  if(!on.has('people'))for(const k of OF_PEOPLE)on.delete(k);
  return on;
}
/** A list whose rows are numbered as they are first met, so what no session names is not in the file. */
function numbered<T>(){const at=new Map<string,number>(),rows:T[]=[];
  return {rows,at,of:(key:string,make:()=>T)=>{let n=at.get(key);if(n===undefined){n=rows.length;at.set(key,n);rows.push(make());}return n;}};}
/** Works on into the next morning, by the department's clock. */
const isNight=(s:PrintSession,ends:string,zone:string)=>{const end=toLocal(ends,zone);return end.slice(0,10)>s.day&&end.slice(11)>='03:00';};
/** In words of the day the session is on: a person may begin it after midnight. */
function spanOf(s:PrintSession,x:{start:string;end:string},zone:string):PageSpan{
  const t=timeParts(x.start,x.end,zone),f=Math.round((Date.parse(toLocal(x.start,zone).slice(0,10))-Date.parse(s.day))/864e5),e=f+t.days;
  return {a:t.from,b:t.to,...(f?{f}:{}),...(e?{e}:{}),...(t.long?{z:1 as const}:{})};}
const rounded=(h:number)=>Math.round(h*100)/100;
/** The letters a seat's marks travel as, and the app's one registry of what they look like and mean. */
const MARKS={L:'lead',O:'ot',S:'sup',T:'tr'} as const;

export function pageData(src:PageSource,chosen:Iterable<PagePart>,team:boolean):PageData{
  const on=pageParts(chosen,team),has=(k:PagePart)=>on.has(k),data=src.schedule,zone=data.timezone;
  const dayAt=new Map(data.days.map((d,i)=>[d,i])),kinds=numbered<PageKind>(),services=numbered<{n:string;h:string}>(),places=numbered<string>(),people=numbered<PagePerson>();
  const timed=has('time'),named=has('duty')||has('code'),counted=!!data.checked&&!!data.tallies&&(has('open')||has('places'));
  const person=(p:PrintParticipant)=>people.of(p.person_id,()=>{const tags=has('tags')?data.people[p.person_id]?.tags||[]:[];
    return {n:src.name(p.person_id),...(has('rank')&&p.dims?.rank?.length?{r:p.dims.rank.join(' + ')}:{}),...(has('programme')&&p.dims?.programme?.length?{g:p.dims.programme.join(' + ')}:{}),
      ...(tags.length?{t:tags.map((t):[string,string]=>[t.name,t.colour])}:{})};});
  // A mark the department has switched off is not drawn in the app, so it is not in the file.
  const drawnMark=(k:keyof typeof MARKS)=>legendMark(MARKS[k]).on;
  const marks=(p:PrintParticipant,context:boolean)=>[!context&&has('lead')&&p.team_lead&&drawnMark('L')?'L':'',!context&&has('overtime')&&p.overtime&&drawnMark('O')?'O':'',p.external?'E':'',
    !context&&has('supervisor')&&p.participation==='supervisor'&&drawnMark('S')?'S':'',!context&&has('supervisor')&&p.participation==='trainee'&&drawnMark('T')?'T':'',p.absent?'A':''].join('');
  const sessions:PageSession[]=[];
  // By day and time, so every list made from them is in that order.
  for(const s of [...data.sessions].sort((a,b)=>a.day.localeCompare(b.day)||Date.parse(a.start)-Date.parse(b.start)||Date.parse(a.end)-Date.parse(b.end))){
    const d=dayAt.get(s.day);if(d===undefined)continue;
    // Without its status a closed session would read as one that is on; the line below counts it.
    if(s.closed&&!has('status'))continue;
    const context=!!s.context,out:PageSession={d};
    if(named){const hue=has('duty')||!has('service')?s.hues?.type||s.colour:'slate',night=timed&&isNight(s,s.end,zone);
      out.k=kinds.of(JSON.stringify([has('duty')?s.type_id||s.type_name:'',has('code')?s.type_code:'',night]),()=>({...(has('duty')?{n:s.type_name}:{}),...(has('code')&&s.type_code?{c:s.type_code}:{}),h:hue,...(night?{night:1 as const}:{})}));}
    if(has('service')&&s.service_name)out.s=services.of(s.service_ids.join('+')||s.service_name,()=>({n:s.service_name,h:s.hues?.service||'slate'}));
    if(has('location')&&s.location_name)out.l=places.of(s.location_id||s.location_name,()=>s.location_name);
    if(timed)Object.assign(out,spanOf(s,s,zone));
    if(has('hours'))out.h=rounded(workedHours(s,null));
    if(has('people')&&!s.closed){
      // The draft as it is: a suggestion no one has accepted does not travel in a file.
      const own=(p:PrintParticipant):Partial<PageSeat>=>{const spans=workedSpans(s,p),x=spans[0];if(spans.length===1&&Date.parse(x.start)===Date.parse(s.start)&&Date.parse(x.end)===Date.parse(s.end))return {};
        const night=spans.some(y=>isNight(s,y.end,zone));
        return {...(timed?{v:spans.map(y=>spanOf(s,y,zone)),...(named&&night!==isNight(s,s.end,zone)?{i:night?1 as const:0 as const}:{})}:{}),...(has('hours')?{h:rounded(workedHours(s,p))}:{})};};
      // Each supervisor with their own trainees after them, in the app's one team order.
      const list=has('supervisor')&&!context?teamOrder(s.participants).map(e=>e.p):s.participants,seats:PageSeat[]=list.map(p=>{const m=marks(p,context);return {p:person(p),...own(p),...(m?{m}:{})};});
      if(has('supervisor')&&!context)list.forEach((p,i)=>{const n=p.supervisor_person_id&&list.some(x=>x.person_id===p.supervisor_person_id)?people.at.get(p.supervisor_person_id):undefined;if(n!==undefined)seats[i].s=n;if(p.team_problem)seats[i].n=p.team_problem.words;});
      // Beside a count of places, who fills none says so: the reason stays in the app.
      if(counted&&!context){list.forEach((p,i)=>{if(p.uncounted)seats[i].m=(seats[i].m||'')+'N';});if(s.uncounted_people)out.u=s.uncounted_people;}
      if(seats.length)out.w=seats;
      if(s.hidden_count)out.more=s.hidden_count;
      else if(!seats.length){if(data.people_partial)out.kept=1;else out.x='none';}}
    if(!s.closed&&!context){
      const open=s.open_settled??s.open_known??s.open_places??0;if(has('open')&&open>0)out.o=open;
      // Beside places filled too: a figure alone would read as a session with nothing missing.
      if(!open&&s.role_known&&(has('open')||has('places'))){out.g=ROLE_GAP_WORDS[s.role_known];if(s.role_said&&out.w?.some(w=>w.n))out.gs=1;}
      if(has('places')&&data.checked&&data.tallies&&s.cover)out.q=[s.cover.available,s.cover.required];}
    if(has('status')&&(s.closed||context))out.x=s.closed?'closed':'published';
    sessions.push(out);
  }
  // Only of people who are on the page, and only the days it has.
  const runs=(own:ReadonlySet<string>)=>{const r:[number,number][]=[];data.days.forEach((d,i)=>{if(!own.has(d))return;const last=r.at(-1);if(last&&last[1]===i-1)last[1]=i;else r.push([i,i]);});return r;};
  const away:NonNullable<PageData['away']>=[],rot:NonNullable<PageData['rot']>=[],goal:NonNullable<PageData['goal']>=[];
  if(has('away'))for(const [id,n] of people.at)for(const [a,b] of runs(src.away?.get(id)||new Set()))away.push([n,a,b]);
  if(has('rotations'))for(const r of src.rotations||[]){const n=people.at.get(r.person_id),days=data.days.flatMap((d,i)=>d>=r.first&&d<=r.last?[i]:[]);if(n!==undefined&&days.length)rot.push([n,days[0],days.at(-1)!,r.name,r.hue]);}
  if(has('targets'))for(const t of src.targets||[]){const n=people.at.get(t.person_id);if(n!==undefined){const more={...(t.note?{note:t.note}:{}),...(t.note&&t.full?{full:t.full}:{}),...(t.some?{some:1 as const}:{})};goal.push(Object.keys(more).length?[n,t.have,t.amount,t.period,more]:[n,t.have,t.amount,t.period]);}}
  // The page draws every session kept and who is on it, whatever rows the view on screen has; its days are its headings.
  const left=filteredWords([{filters:src.filters||[],left:src.left,schedule:data,layout:{kind:'grid',rows:'person',columns:'day',closed:true,coverage:has('places')}}],[...on]);
  const used=new Set(sessions.flatMap(s=>(s.w||[]).flatMap(w=>[...(w.m||'')]))),drawn=[...Object.entries(MARKS).map(([k,key])=>[k,legendMark(key)] as const),['E',EXTERNAL_MARK] as const].filter(([k])=>used.has(k)).map(([k,m]):[string,[string,string,string]]=>[k,[m.short,m.label,m.colour]]);
  const held=new Set(people.rows.flatMap(p=>p.r?.split(' + ')||[])),ranks=(src.ranks||[]).filter(r=>held.has(r));
  const noon=timed?[...new Set(data.sessions.map(s=>s.part?.start||''))].filter(x=>x>='11:00'&&x<='14:00').sort()[0]:undefined;
  return {v:1,...(drawn.length?{marks:Object.fromEntries(drawn)}:{}),draft:src.draft,...(src.check?{check:src.check}:{}),...(src.draft&&src.plan&&has('status')?{plan:src.plan}:{}),made:src.made,...(src.revision===null?{}:{rev:src.revision}),
    ...(has('title')?{title:src.title,dept:src.department}:{}),...(has('period')?{period:src.period}:{}),...(has('status')?{status:src.status}:{}),...(has('printed_by')?{by:src.by}:{}),...(left?{left:filteredLine(left)}:{}),...(src.note?{note:src.note}:{}),
    ...(ranks.length>1?{ranks}:{}),...(noon&&noon!=='12:00'?{noon}:{}),zone,days:[...data.days],weekend:[...data.weekend_days],week:data.week_start,kinds:kinds.rows,services:services.rows,places:places.rows,people:people.rows,sessions,
    ...(away.length?{away}:{}),...(rot.length?{rot}:{}),...(goal.length?{goal}:{})};
}
/** A person's full name, told apart where two would read the same; without a record, the screen's words for one, never an
 *  id. The view's own label is not used: it may hold a contact. */
export function pageNames(data:PrintData):(id:string)=>string{
  const by=new Map<string,string[]>();for(const s of data.sessions)for(const p of s.participants){const n=fullNameOf(data.people[p.person_id] as Row|undefined),ids=by.get(n)||[];if(!ids.includes(p.person_id))by.set(n,[...ids,p.person_id]);}
  const out=new Map<string,string>();for(const [n,ids] of by)ids.sort().forEach((id,i)=>out.set(id,ids.length>1?`${n} (${i+1})`:n));
  return id=>out.get(id)||fullNameOf(undefined);}
/** What the file holds, for the window before it is saved: how much, and which kinds of things about whom. `says`: what no
 *  box beside it would lead one to expect, in plain words. The mark of someone absent on a duty stays with *Leave days* off:
 *  without it the file would say that they work. What is left out is said by its filters' names, also where that part is off. */
export function pageHolds(p:PageData):{counts:string[];holds:string[];says:string[]}{
  const seats=p.sessions.flatMap(s=>s.w||[]),marked=(...m:string[])=>seats.some(w=>m.some(k=>w.m?.includes(k))),any=(f:(s:PageSession)=>unknown)=>p.sessions.some(f);
  const words:[unknown,string][]=[[p.people.length,'names'],[any(s=>s.a),'times'],[any(s=>s.h),'hours'],[p.kinds.some(k=>k.n),'duties'],[p.kinds.some(k=>k.c),'short codes'],[p.services.length,'services'],[p.places.length,'locations'],
    [p.people.some(x=>x.r),'ranks'],[p.people.some(x=>x.g),'programmes'],[p.people.some(x=>x.t),'tags'],[marked('L'),'team leads'],[marked('O'),'overtime'],[marked('S','T'),'supervision'],[marked('E'),'who is external'],
    [any(s=>s.o),'open places'],[any(s=>s.q),'places filled'],[any(s=>s.g),'missing team leads and skills'],[any(s=>s.x==='closed'),'closed sessions'],[any(s=>s.x==='published'),'what is published'],[p.away,'leave days'],[p.rot,'rotations'],[p.goal,'hours targets'],
    [p.title,'title'],[p.dept,'department'],[p.period,'dates'],[p.status,'status'],[p.plan,'name of the draft'],[p.by,'your name'],[true,'when it was made'],[p.rev!==undefined,'revision']];
  return {counts:[...(p.people.length?[plural(p.people.length,'person','people')]:[]),plural(p.sessions.length,'session'),plural(p.days.length,'day')],holds:words.filter(x=>x[0]).map(x=>x[1]),
    says:[marked('A')?'Marks who is absent on a duty, never why':'',marked('N')?'Marks who fills no place, never why':'',any(s=>s.u)?'Counts who fills no place, never who':'',any(s=>s.more)?'Counts the others on a session, never who':'',any(s=>s.kept)?'Says where people are not shown to you':'',p.left||''].filter(Boolean)};}
/** The object as text inside a script element of the file: no character of it can end that element or a line of script. */
export const embedded=(page:PageData):string=>JSON.stringify(page).replace(/[<>&\u2028\u2029]/g,c=>'\\u'+c.charCodeAt(0).toString(16).padStart(4,'0'));
