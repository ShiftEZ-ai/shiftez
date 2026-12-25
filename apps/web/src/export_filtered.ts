/** What a view keeps out of its files, and the one short line every file says it in: "Filtered: Clinic A · 12 of 31 people".
 *  A sheet that only looks complete is read as complete, so the line stands whatever Include says; *Active filters* only
 *  decides whether the filters are written out. */
import {plural} from './dom.js';

/** A filter as the line names it, and written out ("Service: Clinic A"). A published sheet is given none that says
 *  something of a person: a tag, a leave, a broken rule, a name or a word searched for. */
export interface FilterName{text:string;full:string}
/** What is there before the view's filters, quick filters, search and hidden groups. The ids are only counted: they stand in no file. */
export interface LeftOut{names:string[];
  /** The sessions of the days shown, and who is on them (null: this reader is not shown everybody, so nobody is counted). */sessions:string[];people:string[]|null;
  /** A view with a row for each person, as it is drawn: who has a row, and who would have one. */rows?:{drawn:string[];all:string[]}|null}
interface Sheet{filters:string[];left?:LeftOut|null;layout?:unknown;schedule?:{sessions:readonly {id:string;participants:readonly {person_id:string}[]}[]}}

const NAMED=2,LONGEST=40;
const cut=(t:string)=>t.length>LONGEST?t.slice(0,LONGEST-1).trimEnd()+'…':t;
/** "12 of 31 people", else "18 of 40 sessions"; '' where nothing is missing. Several parts (a week or month each) count together. */
function counted(srcs:readonly Sheet[]):string{
  const all={people:new Set<string>(),sessions:new Set<string>()},kept={people:new Set<string>(),sessions:new Set<string>()};let known=true;
  for(const z of srcs){const l=z.left;if(!l||!z.schedule)continue;
    // A chosen layout draws the sessions kept and who is on them, whatever rows the view on screen has.
    const rows=z.layout?null:l.rows;
    for(const s of z.schedule.sessions){kept.sessions.add(s.id);if(!rows)for(const p of s.participants)kept.people.add(p.person_id);}
    for(const id of l.sessions)all.sessions.add(id);
    if(!l.people)known=false;
    for(const id of rows?.all||l.people||[])all.people.add(id);
    for(const id of rows?.drawn||[])kept.people.add(id);}
  const said=(of:Set<string>,on:Set<string>,one:string,many:string)=>{const n=[...of].filter(id=>on.has(id)).length;return n<of.size?`${n} of ${plural(of.size,one,many)}`:'';};
  // With nobody left (only open places), the sessions say more than "0 of 31 people".
  return known&&kept.people.size&&said(all.people,kept.people,'person','people')||said(all.sessions,kept.sessions,'session','sessions');
}
/** The line without its word: the filters written out where *Active filters* is on, else at most two by name, and how much
 *  of the schedule is left; '' where nothing is left out and nothing is to be written out. */
export function filteredWords(srcs:readonly Sheet[],details=false):string{
  // A group hidden in one week may have nobody in the next: the part that names most stands for all.
  const most=(of:(z:Sheet)=>string[])=>srcs.map(of).reduce((a,b)=>b.length>a.length||b.length===a.length&&b.join('').length>a.join('').length?b:a,[]);
  const count=counted(srcs),names=most(z=>z.left?.names||[]);
  if(details)return [...most(z=>z.filters),count].filter(Boolean).join(' · ');
  return count&&[...names.slice(0,NAMED).map(cut),...(names.length>NAMED?[`+${names.length-NAMED}`]:[]),count].join(' · ');
}
/** Rows of data with that line as a last column: a line of its own would be read as the header, or as one more record. */
export const filteredColumn=(rows:string[][],line:string):string[][]=>!line||!rows.length?rows
  :rows.map((r,i)=>[...r,...Array.from({length:Math.max(0,rows[0].length-r.length)},()=>''),i?line:'Filtered']);
