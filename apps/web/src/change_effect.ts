import {bidi,el,formatDate,formatDay,formatTime,icon,labelOf,plural,type Child} from './dom.js';
import {canonicalJson} from './duty_now.js';
import {dutyRole} from './terms.js';
import {fullNameOf} from './person_label.js';
import {findingNumbers,issueKey} from './findings.js';
import {issueGlyph,LEVEL_WORDS} from './issue_marker.js';
import type {Context} from './forms.js';
import type {Row} from './types.js';

/** What a change not saved yet does, in short: who and what moves, then which issues it adds and solves, and the rest of the
 *  rota's folded away. Only shown: what is refused, and which new finding waits for a press, is decided in draft_impact.ts. */

/** The findings the rota has at a revision (null: no complete, current check of it is held) and the footer's must fix count. */
export type HeldIssues={findings:Row[]|null;must?:number};
export type Effect={compared:boolean;added:Row[];solved:Row[];near:Row[];rest:Row[];must?:number};

// Only a complete check works these out (weekly_rounds.py, ranked_turns.py). A preview never holds them, so that one is
// missing from it says nothing.
const COMPLETE_ONLY=new Set(['WEEKLY_TRAINEE_ROUNDS','RANKED_FAIR_TURNS']);
const reading=(f:Row)=>canonicalJson([f.severity,f.technical??f.message,findingNumbers(f)]);

/** The people who join, leave or are changed on a session. */
export function involved(changes:Row[]):Set<string>{
  const out=new Set<string>();
  for(const c of changes){
    const of=(row:Row|null)=>new Map(((row?.participants||[]) as Row[]).map(p=>[String(p.person_id),canonicalJson(p)]));
    const was=of(c.before),now=of(c.after);
    for(const id of new Set([...was.keys(),...now.keys()]))if(was.get(id)!==now.get(id))out.add(id);
  }
  return out;
}
/** Tells apart what the change adds and solves, by the server's own identity of an issue (issue_key). What stays but reads
 *  otherwise (more hours over a limit) is shown with what stays on the changed sessions, never folded away. */
export function changeEffect(held:HeldIssues|null|undefined,after:Row[],changes:Row[]):Effect{
  const sessions=new Set(changes.flatMap(c=>[c.before_id,c.after_id]).filter(Boolean).map(String)),people=involved(changes);
  const own=(f:Row)=>sessions.has(String(f.shift_id))||people.has(String(f.person_id));
  if(!held?.findings)return {compared:false,added:[],solved:[],near:after.filter(own),rest:after.filter(f=>!own(f)),must:held?.must};
  const was=new Map<string,{must:boolean;readings:Set<string>}>();
  for(const f of held.findings){const k=issueKey(f),x=was.get(k)||{must:false,readings:new Set<string>()};x.must||=f.severity==='error';x.readings.add(reading(f));was.set(k,x);}
  const now=new Set(after.map(issueKey)),added:Row[]=[],near:Row[]=[],rest:Row[]=[];
  for(const f of after){const x=was.get(issueKey(f));
    (!x||f.severity==='error'&&!x.must?added:sessions.has(String(f.shift_id))||!x.readings.has(reading(f))?near:rest).push(f);}
  const solved=held.findings.filter(f=>!now.has(issueKey(f))&&!COMPLETE_ONLY.has(String(f.code))
    &&(f.code!=='SUPERVISION_PAIRING'||sessions.has(String(f.shift_id))));
  return {compared:true,added,solved,near,rest,must:held.must};
}
/** The same after the rota moved on: `isNew` is what the person has not seen in the check before it. */
export function sinceSeen(after:Row[],changes:Row[],isNew:(f:Row)=>boolean):Effect{
  const plain=changeEffect(null,after.filter(f=>!isNew(f)),changes);
  return {...plain,added:after.filter(isNew)};
}

const must=(list:Row[])=>list.filter(f=>f.severity==='error').length;
const levels=(list:Row[])=>{const m=must(list),c=list.length-m;return {m,c};};
/** "1 new must fix · 2 solved", or that this can't be told. */
export function effectWords(e:Effect):string{
  if(!e.compared)return 'The rota needs a check before new and solved issues can be told apart.';
  const {m,c}=levels(e.added);
  return [m?`${m} new must fix`:'',c?`${c} new could improve`:'',m||c?'':'No new issues',e.solved.length?`${e.solved.length} solved`:''].filter(Boolean).join(' · ')+'.';
}

const PLACES=4,ROWS=12;
/** One line per issue text, with who and when under it once. */
function issueLines(ctx:Context,list:Row[],solved=false,places=true):HTMLElement{
  const zone=ctx.me.organisation.timezone,people=new Map(ctx.catalogues.people.map(p=>[p.id,p])),groups=new Map<string,Row[]>();
  for(const f of [...list].sort((a,b)=>Number(b.severity==='error')-Number(a.severity==='error'))){
    const words=[f.message,places?findingNumbers(f):''].filter(Boolean).join(' · '),k=f.severity+'|'+words;groups.set(k,[...(groups.get(k)||[]),{...f,words}]);}
  return el('ul',{class:'fx-issues'},...[...groups.values()].map(g=>{const f=g[0];
    const at=!places?[]:[...new Set(g.map(x=>[x.person_id?fullNameOf(people.get(x.person_id)):'',x.start?`${formatDate(x.start,zone)} ${formatTime(x.start,zone)}`:''].filter(Boolean).join(' · ')).filter(Boolean))];
    return el('li',{},solved?el('span',{class:'fx-ok','aria-hidden':'true'},icon('check')):issueGlyph(f.severity==='error'?'error':'warning'),
      el('span',{},el('span',{class:'sr-only'},(solved?'Solved':f.severity==='error'?LEVEL_WORDS.must:LEVEL_WORDS.could)+': '),String(f.words),!places&&g.length>1?` · ${g.length}`:'',
        at.length?el('small',{},at.slice(0,PLACES).join(', ')):'',
        at.length>PLACES?el('details',{class:'fx-more'},el('summary',{},`${at.length-PLACES} more`),el('small',{},at.slice(PLACES).join(', '))):''));}));
}
/** The issues: new ones first and always open, then solved, then what stays on these sessions; the rest is folded. */
export function effectLines(ctx:Context,e:Effect):HTMLElement|string{
  const part=(title:string,list:Row[],solved=false)=>list.length?el('section',{class:'fx-part'},el('h4',{},title),issueLines(ctx,list,solved)):'';
  // The footer's number or none: a count of its own would be a second one beside it.
  const n=e.rest.length,count=e.must===undefined?'':` · ${e.must} must fix`;
  const parts=[part('New',e.added),part('Solved',e.solved,true),part(e.compared?'Still there':'On these sessions and people',e.near),
    n?el('details',{class:'fx-rest'},el('summary',{},(e.compared?'Already in the rota':'Elsewhere in the rota')+count),issueLines(ctx,e.rest,false,false),el('small',{},'The Fix list says who and when.')):''].filter(Boolean);
  return parts.length?el('div',{class:'fx-effect'},...parts):'';
}

const OTHER_FIELDS:Readonly<Record<string,string>>={attributes:'details',type_snapshot:'duty type settings',cancellation_reason:'closure reason',participants:'people'};
const QUIET=new Set(['start','end','location_id','assignment_type_id','type_revision','cancelled','locked','service_ids','series_id','series_revision','series_snapshot','series_modified','occurrence_on']);
/** What moves: a person who leaves one session for another is one line (who, from, to); every other session is one line
 *  with only what differs. `links`: who supervises whom may be named. */
export function changeLines(ctx:Context,changes:Row[],links:boolean):HTMLElement{
  const zone=ctx.me.organisation.timezone,byId=(list:Row[]|undefined)=>new Map((list||[]).map(r=>[r.id,r]));
  const people=byId(ctx.catalogues.people),places=byId(ctx.catalogues.locations),clinics=byId(ctx.catalogues.services),types=byId(ctx.catalogues.assignment_types);
  const name=(id:string)=>fullNameOf(people.get(id)),place=(r:Row)=>labelOf(places.get(r.location_id));
  const duty=(r:Row)=>String(r.type_snapshot?.name||labelOf(types.get(r.assignment_type_id))||'');
  const when=(r:Row)=>{const from=formatDay(r.start,zone),to=formatDay(r.end,zone),hours=(Date.parse(r.end)-Date.parse(r.start))/36e5;
    return from===to||hours<24?`${from} · ${formatTime(r.start,zone)}–${formatTime(r.end,zone)}`:`${from} ${formatTime(r.start,zone)} – ${to} ${formatTime(r.end,zone)}`;};
  const spot=(r:Row,strong=true)=>el('span',{class:'fx-spot'},el(strong?'strong':'span',{},when(r)),el('small',{},[duty(r),place(r)].filter(Boolean).join(' · ')));
  // Presence in parts of a session. A change of it is said whole, old beside new: "whole session" is never left to guess.
  const parts=(p:Row)=>p.segments?.length?p.segments.map((x:Row)=>formatTime(x.start,zone)+'–'+formatTime(x.end,zone)).join(', '):'whole session';
  const presence=(old:Row,p:Row)=>parts(old)===parts(p)?'':(p.segments?.length?'':' · whole session')+` · was ${parts(old)}`;
  const seat=(p:Row):Child[]=>{const role=links&&dutyRole(p)==='trainee'?' · Trainee':links&&dutyRole(p)==='supervisor'?' · Supervisor':'';
    const hours=p.segments?.length?' · '+parts(p):'';
    return [bidi(name(p.person_id)),role,...(links&&p.supervisor_person_id?[' · supervised by ',bidi(name(p.supervisor_person_id))]:[]),hours];};
  const seats=(r:Row|null)=>new Map(((r?.participants||[]) as Row[]).map(p=>[String(p.person_id),p]));
  const mark=(kind:'in'|'out'|'is',...words:Child[])=>el('span',{class:'fx-'+kind},kind==='is'?'':el('span',{'aria-hidden':'true'},kind==='in'?'+ ':'− '),kind==='is'?'':el('span',{class:'sr-only'},kind==='in'?'Added: ':'Removed: '),...words);
  // Who leaves one session and joins one other: said once, as a move.
  const out=new Map<string,Row[]>(),into=new Map<string,Row[]>(),put=(m:Map<string,Row[]>,id:string,c:Row)=>m.set(id,[...(m.get(id)||[]),c]);
  for(const c of changes)if(c.before&&c.after){const was=seats(c.before),now=seats(c.after);
    for(const id of was.keys())if(!now.has(id))put(out,id,c);
    for(const id of now.keys())if(!was.has(id))put(into,id,c);}
  const moved=new Set([...out].filter(([id,from])=>from.length===1&&into.get(id)?.length===1).map(([id])=>id));
  const rows:HTMLElement[]=[...moved].map(id=>{const from=out.get(id)![0],to=into.get(id)![0];
    return el('li',{class:'fx-move'},el('strong',{},...seat(seats(to.after).get(id)!),presence(seats(from.before).get(id)!,seats(to.after).get(id)!)),spot(from.before,false),
      // The arrow stays with where they go, on a phone too.
      el('span',{class:'fx-to'},el('span',{class:'fx-arrow'},el('span',{'aria-hidden':'true'},'→'),el('span',{class:'sr-only'},'to')),spot(to.after)));});
  for(const c of changes){
    const {before,after}=c,row=(after||before) as Row,was=seats(before),now=seats(after),what:HTMLElement[]=[];
    if(!before||!after){what.push(mark('is',el('b',{},before?'Session removed':'New session')));
      for(const p of (before?was:now).values())what.push(mark(before?'out':'in',...seat(p)));}
    else{
      if(before.start!==after.start||before.end!==after.end)what.push(mark('is',`was ${when(before)}`));
      if(before.location_id!==after.location_id)what.push(mark('is',`was ${place(before)||'no place'}`));
      if(before.assignment_type_id!==after.assignment_type_id)what.push(mark('is',`was ${duty(before)}`));
      if(!!before.cancelled!==!!after.cancelled)what.push(mark('is',after.cancelled?'Closed':'Reopened'));
      if(!!before.locked!==!!after.locked)what.push(mark('is',after.locked?'Locked':'Unlocked'));
      const had=new Set<string>(before.service_ids||[]),has=new Set<string>(after.service_ids||[]);
      for(const id of had)if(!has.has(id))what.push(mark('out',labelOf(clinics.get(id))));
      for(const id of has)if(!had.has(id))what.push(mark('in',labelOf(clinics.get(id))));
      for(const [id,p] of was)if(!now.has(id)&&!moved.has(id))what.push(mark('out',...seat(p)));
      for(const [id,p] of now){const old=was.get(id);if(!old){if(!moved.has(id))what.push(mark('in',...seat(p)));}
        // Their times follow the session's; anything else about them is said.
        else if(canonicalJson({...old,start:'',end:''})!==canonicalJson({...p,start:'',end:''}))what.push(mark('is',...seat(p),presence(old,p)||' · changed'));}
      const others=((c.fields||[]) as string[]).filter(f=>!QUIET.has(f)&&f!=='participants'&&!(f==='cancellation_reason'&&!!before.cancelled!==!!after.cancelled)
        &&!(f==='type_snapshot'&&before.assignment_type_id!==after.assignment_type_id)).map(f=>OTHER_FIELDS[f]||'other details');
      if(others.length)what.push(mark('is',`${[...new Set(others)].join(', ')} changed`));
      if(!what.length){if([...was.keys(),...now.keys()].some(id=>moved.has(id)))continue;what.push(mark('is','Changed'));
        // The server names the people as changed and nothing here tells how: who is on it, with their links, is said.
        if(((c.fields||[]) as string[]).includes('participants'))for(const p of now.values())what.push(mark('is',...seat(p)));}
    }
    rows.push(el('li',{class:'fx-session'},spot(row),el('span',{class:'fx-what'},...what)));
  }
  return el('div',{class:'fx-changes'},el('ul',{},...rows.slice(0,ROWS)),rows.length>ROWS?el('details',{class:'fx-more'},el('summary',{},`${rows.length-ROWS} more`),el('ul',{},...rows.slice(ROWS))):'');
}
