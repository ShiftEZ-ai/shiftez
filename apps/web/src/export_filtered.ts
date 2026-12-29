/** What a view keeps out of its files, and the one short line every file says it in: "Filtered: Clinic A · 12 of 31 people".
 *  A sheet that only looks complete is read as complete, so the line stands whatever Include says; *Active filters* only
 *  decides whether the filters are written out. */
import {plural,WEEKDAYS} from './dom.js';

/** A filter as the line names it, and written out ("Service: Clinic A"). One that says something of a person (a tag,
 *  a leave, a name, a word searched for) is named by its kind alone, "by tag": files are passed on, a draft's too. */
export interface FilterName{text:string;full:string}
/** What is there before the view's filters, quick filters, search and hidden groups. The ids are only counted: they stand in no file. */
export interface LeftOut{names:string[];/** Whether anything filters; else the sheet's own rows are not counted. */on:boolean;
  /** The sessions of the days shown, and who is on them (null: this reader is not shown everybody, so nobody is counted). */sessions:string[];people:string[]|null;
  /** A view with a row for each person, as it is drawn: who has a row, and who would have one. */rows?:{drawn:string[];all:string[]}|null;
  /** Sessions the view keeps, but wholly outside the hours it draws ("07:00–19:00"). */hours?:{of:string;sessions:string[]}|null;
  /** Sessions it keeps on weekdays it hides; `told`: its own headings show which days it has. */days?:{told:boolean;sessions:{id:string;day:string}[]}|null}
interface Sheet{filters:string[];left?:LeftOut|null;layout?:{kind:string;rows:string;columns:string;closed:boolean;coverage?:boolean;properties?:readonly {key:string;on?:boolean|null}[]|null}|null;schedule?:{days:readonly string[];checked?:boolean;tallies?:boolean;sessions:readonly {id:string;day:string;closed?:boolean;context?:boolean;hidden_count?:number;cover?:unknown;participants:readonly {person_id:string}[]}[]}}

/** "Sat, Sun": the weekdays of these dates, each once, from Monday. */
const dayNames=(days:readonly string[])=>[...new Set(days.map(d=>(new Date(d+'T12:00:00Z').getUTCDay()+6)%7))].sort().map(n=>WEEKDAYS[n].slice(0,3)).join(', ');
const NAMED=2,LONGEST=40;
const cut=(t:string)=>t.length>LONGEST?t.slice(0,LONGEST-1).trimEnd()+'…':t;
/** "12 of 31 people", else "18 of 40 sessions"; '' where nothing is missing. Several parts (a week or month each) count together. */
function counted(srcs:readonly Sheet[]):string{
  const all={people:new Set<string>(),sessions:new Set<string>()},kept={people:new Set<string>(),sessions:new Set<string>()};let known=true;
  for(const z of srcs){const l=z.left;if(!l?.on||!z.schedule)continue;
    // A chosen layout draws the sessions kept and who is on them, whatever rows the view on screen has.
    const rows=z.layout?null:l.rows,late=new Set(rows&&l.hours?.sessions);
    for(const s of z.schedule.sessions){kept.sessions.add(s.id);if(!rows||late.has(s.id))for(const p of s.participants)kept.people.add(p.person_id);}
    for(const id of l.sessions)all.sessions.add(id);
    if(!l.people)known=false;
    for(const id of rows?.all||l.people||[])all.people.add(id);
    for(const id of rows?.drawn||[])kept.people.add(id);}
  const said=(of:Set<string>,on:Set<string>,one:string,many:string)=>{const n=[...of].filter(id=>on.has(id)).length;return n<of.size?`${n} of ${plural(of.size,one,many)}`:'';};
  // With nobody left (only open places), the sessions say more than "0 of 31 people".
  return known&&kept.people.size&&said(all.people,kept.people,'person','people')||said(all.sessions,kept.sessions,'session','sessions');
}
/** "2 sessions outside 07:00–19:00", "3 sessions on Sat, Sun", "2 closed sessions left out": what a view keeps and draws
 *  nowhere, where nothing on the sheet shows it. `data`: rows for each duty, without the days of a sheet's headings.
 *  `status`: off, a chosen layout leaves closed sessions out (they would read as ones that are on), as with its own switch off. */
function unseen(srcs:readonly Sheet[],data:boolean,status:boolean):string[]{
  const late=new Set<string>(),shut=new Set<string>(),off=new Map<string,string>();let hours='';
  for(const {left:l,layout:x,schedule:z} of srcs){
    if(x&&z&&!(x.closed&&status))for(const s of z.sessions)if(s.closed&&z.days.includes(s.day))shut.add(s.id);
    if(!x&&l?.hours){hours=l.hours.of;for(const id of l.hours.sessions)late.add(id);}  // a chosen layout has no hours of the view's
    if(l?.days&&!(x?x.kind==='bars'?!data:x.kind==='grid'&&[x.rows,x.columns].some(k=>k==='day'||k==='weekday'):l.days.told))for(const s of l.days.sessions)off.set(s.id,s.day);}
  const at=dayNames([...off.values()]);
  return [...(late.size?[`${plural(late.size,'session')} outside ${hours}`]:[]),...(off.size?[`${plural(off.size,'session')} on ${at}`]:[]),...(shut.size?[`${plural(shut.size,'closed session')} left out`]:[])];
}
/** Places filled are the session's, whoever of it the view shows: said where a sheet has both. */
const whole=(srcs:readonly Sheet[])=>srcs.some(({layout:x,schedule:z})=>x&&z?.checked&&z.tallies&&(x.coverage||x.properties?.some(p=>p.key==='places'&&p.on))&&z.sessions.some(s=>s.hidden_count&&s.cover&&!s.closed&&!s.context));
/** At most two filters by name, then how many more. */
const brief=(names:readonly string[]):string[]=>[...names.slice(0,NAMED).map(cut),...(names.length>NAMED?[`+${names.length-NAMED}`]:[])];
/** The same for a file the server writes: it holds the sessions chosen with everybody on them, so only sessions are counted;
 *  or, with `one`, only that person's lines. `hidden`: the days of the file whose weekday the view hides; the page never read them, so
 *  they are named, not counted. */
export const filteredSessions=(names:readonly string[],kept:number,all:number,one=false,hidden:readonly string[]=[]):string=>[...(kept<all||one?[...brief(names),kept<all?`${kept} of ${plural(all,'session')}`:'1 person']:[]),
  ...(hidden.length?[`Without ${dayNames(hidden)}`]:[])].join(' · ');
/** The line itself: "Filtered: Clinic A · 12 of 31 people", "Filtered by person · 12 of 31 people". */
export const filteredLine=(words:string)=>`Filtered${words.startsWith('by ')?'':':'} ${words}`;
/** The line without its word. `include`: what the file says; with *Active filters* the filters written out, else at most two by name, and how much
 *  of the schedule is left; '' where nothing is left out and nothing is to be written out. */
export function filteredWords(srcs:readonly Sheet[],include:readonly string[],data=false):string{
  // A group hidden in one week may have nobody in the next: the part that names most stands for all.
  const most=(of:(z:Sheet)=>string[])=>srcs.map(of).reduce((a,b)=>b.length>a.length||b.length===a.length&&b.join('').length>a.join('').length?b:a,[]);
  const count=counted(srcs),rest=unseen(srcs,data,include.includes('status')),names=most(z=>z.left?.names||[]);
  return [...(include.includes('filters')?most(z=>z.filters):count?brief(names):[]),count,...rest,whole(srcs)?'places count everybody':''].filter(Boolean).join(' · ');
}
