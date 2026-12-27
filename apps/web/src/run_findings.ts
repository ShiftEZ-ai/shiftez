import {el,plural,badge,button,needRow,needCount,needText,spanLabel,formatDay,formatTime,departmentTimeZone,legend,type Child} from './dom.js';
import {causeRows,fixLevel,fixRow,type FixCause,type FixEvidence,type FixHooks} from './fix_list.js';
import {mustWords,couldWords} from './fix_facts.js';
import {onSessionReset} from './api.js';
import {isCoverCode} from './planner_logic.js';
import type {RunFacts} from './autoschedule_result.js';
import type {Row} from './types.js';

/** What an auto-schedule run found, read ONLY from that run's stored result (its two Fix lists, breaks, conflict and
 *  changes, all made from the inputs it read: job.input_fingerprint). Nothing here reads or opens the saved draft, so
 *  every number, cause, session and person agrees with the others before Apply, after it and after any later edit. The
 *  way into the saved draft is app.ts savedDraft, apart and named so. */

/** A number of the result whose causes in the draft, as it was when the run read it, open from "from N". */
export type Measure='must'|'could'|'places';
export interface RunFindings{
  /** What the result still has: the one next step first, the rest behind their count. */still:HTMLElement|string;
  /** Said at their head when the run stored a person without a name. */note:HTMLElement|string;
  /** The draft before the run: closed until a number asks for it. */before:HTMLElement|string;
  /** "from 3" as the button that opens those causes; plain words when the run stored none. */from:(k:Measure,words:string)=>Child;
}
/** The number whose causes are open, per run and place: a redraw of the panel keeps it; the results window opens closed. */
const asked=new Map<string,Measure>();
onSessionReset(()=>asked.clear());
const rowsOf=(c:FixCause):FixEvidence[]=>c.evidence||[];
/** The findings behind the draft the run read (each names its session, person and words). */
export const draftFindingsThen=(f:RunFacts):Row[]=>f.beforeCauses.flatMap(c=>rowsOf(c) as Row[]);
const placed=(rule:unknown,shift:unknown,person:unknown)=>[rule||'',shift||'',person||''].join('|');
/** One part of a cause: its own findings and how many of the cause's they are. */
const part=(c:FixCause,rows:FixEvidence[],side:string):FixCause=>({...c,id:`${c.id}:${side}`,evidence:rows,detail_line:`${rows.length} of ${rowsOf(c).length} findings`});
/** The must-fix findings the run accepted to get further (result.breaks), and those its last check found besides: every
 *  one in exactly one of the two. A cause with both is divided by its findings. `listed`: no break is left unnamed. */
export function relaxedApart(f:RunFacts,breaks:readonly Row[]):{relaxed:FixCause[];found:FixCause[];listed:boolean}{
  const broke=new Set(breaks.map(b=>placed(b.rule_id,b.session_id,b.person_id))),seen=new Set<string>();
  const relaxed:FixCause[]=[],found:FixCause[]=[];
  for(const c of f.afterCauses){if(c.level!=='must')continue;
    const hit:FixEvidence[]=[],rest:FixEvidence[]=[];
    for(const e of rowsOf(c)){const at=placed(e.rule_id,e.shift_id,e.person_id);if(broke.has(at)){seen.add(at);hit.push(e);}else rest.push(e);}
    if(hit.length&&rest.length){relaxed.push(part(c,hit,'relaxed'));found.push(part(c,rest,'found'));}
    else (hit.length?relaxed:found).push(c);}
  return {relaxed,found,listed:broke.size>0&&seen.size===broke.size};
}
/** Said once at the head of findings whose result was stored without names or times of its own. */
export const borrowedNote=()=>el('p',{class:'hint auto-borrowed',role:'note'},'Names and times as in the draft of now');
/** Sessions as the run knew them: their name and times from its own evidence and changes. */
function sessionNames(result:Row,f:RunFacts):(id:string)=>string{
  const zone=departmentTimeZone(),names=new Map<string,string>(),times=new Map<string,[string,string]>();
  const time=(id:unknown,start:unknown,end:unknown)=>{if(id&&start&&end&&!times.has(String(id)))times.set(String(id),[String(start),String(end)]);};
  for(const a of (result.additions||[]) as Row[])time(a.shift_id,a.participant?.start,a.participant?.end);
  for(const x of (result.removals||[]) as Row[])time(x.shift_id,x.start,x.end);
  for(const e of [...f.beforeCauses,...f.afterCauses].flatMap(rowsOf)){
    time(e.shift_id,e.start,e.end);
    for(const s of e.sessions||[])if(!names.has(s.shift_id))names.set(s.shift_id,s.assignment_type_name||'Session');}
  return id=>{const at=times.get(id);
    return [names.get(id)||'Session',at?`${formatDay(at[0],zone)} ${formatTime(at[0],zone)}–${formatTime(at[1],zone)}`:''].filter(Boolean).join(' · ');};
}
/** The days rows span, as one period. */
function period(rows:readonly {start?:string|null;end?:string|null}[]):string{
  const at=rows.filter(r=>r.start&&r.end);if(!at.length)return '';
  const start=at.map(r=>r.start!).sort((a,b)=>Date.parse(a)-Date.parse(b))[0],end=at.map(r=>r.end!).sort((a,b)=>Date.parse(b)-Date.parse(a))[0];
  const zone=departmentTimeZone(),a=formatDay(start,zone),b=formatDay(new Date(Date.parse(end)-1).toISOString(),zone);
  return a===b?a:`${a} – ${b}`;
}
const few=(names:(string|null|undefined)[],many:string)=>{const all=[...new Set(names.filter((n):n is string=>!!n))];return all.length>2?[`${all.length} ${many}`]:all;};
/** The line under a cause's sentence: its rule by name, who or which session, the days, then the server's own line;
 *  nothing the sentence says already. */
function causeLine(c:FixCause):string{
  const rows=rowsOf(c),who=few(rows.map(e=>e.person_name),'people');
  const rules=few([...(c.rule_lines||[]).map(l=>l.name),...rows.map(e=>e.rule_id?e.rule_name:'')],'rules');
  const where=who.length?[]:few(rows.flatMap(e=>(e.sessions||[]).map(s=>s.assignment_type_name)),'session types');
  // How many sessions are affected: each one is listed under Show evidence.
  const said=(c.sentence||'').toLowerCase(),line=/^\d+ sessions? affected$/.test(c.detail_line||'')?'':c.detail_line;
  return [...[...rules,...who,...where].filter(x=>!said.includes(x.toLowerCase())),period(rows),line].filter(Boolean).join(' · ');
}
/** `why`: false where the clash card already says what could not hold. */
export function runFindings(job:Row,f:RunFacts,o:{person:(id:string)=>string;why?:boolean;/** Where it is drawn: both can be on the page. */at:'panel'|'dialog'}):RunFindings{
  const none:RunFindings={still:'',note:'',before:'',from:(_,words)=>words};
  if(!f.after)return none;
  const result:Row=job.result||{},id=`${o.at}-${job.id||''}`,key=legend('Key'),session=sessionNames(result,f),zone=departmentTimeZone();
  // Read only: no action, no way out of the run.
  const hooks=(side:string,own:typeof key|null=key):FixHooks=>({key:own||undefined,rows:{key:`run|${id}|${side}`,all:[]},label:(kind,x)=>kind==='shifts'?session(x):o.person(x),
    period:e=>e.start&&e.end?spanLabel(e.start,e.end,zone):''});
  const drawn=(c:FixCause):FixCause=>({...c,where:null,detail_line:causeLine(c)});
  const list=(side:string,causes:FixCause[],first:number,own:typeof key|null=key)=>{const h=hooks(side,own);return causeRows(side,[{causes:causes.map(drawn)}],h,c=>fixRow(c,h),{first});};

  const {relaxed,found}=relaxedApart(f,(result.breaks||[]) as Row[]),could=f.afterCauses.filter(c=>c.level==='could').map(drawn);
  const reason=o.why===false?'':String(f.conflict?.causes?.[0]?.message||f.conflict?.message||'');
  const group=(label:string,causes:FixCause[],line='')=>causes.length?el('section',{class:'auto-found','aria-label':label},
    el('h4',{class:'fix-group'},label,' ',badge(plural(causes.reduce((n,c)=>n+(rowsOf(c).length||1),0),'finding'),'err')),line?el('p',{class:'hint'},line):'',...list(label,causes,1)):'';
  const must=relaxed.length||found.length?el('section',{class:'auto-still','aria-label':'Still to fix'},el('h3',{},'Still to fix'),
    ...(relaxed.length?[group('Relaxed by this run',relaxed,reason),group('Found by its last check',found)]:list('must',found,1))):'';
  // Relaxed, and nothing is left of it: the change it made still needs its reason.
  const eased=!relaxed.length&&reason&&(job.diagnostic_proposal||result.diagnostic_proposal)?el('p',{class:'hint auto-eased',role:'note'},'Rules were relaxed: ',reason):'';
  const better=could.length?fixLevel('could',could,hooks('could'),{tag:'h3',panel:false,collapsed:true}):'';
  const still=must||eased||better?el('div',{class:'auto-findings'},must,eased,better,key.root):'';

  const cover=f.beforeCauses.filter(c=>rowsOf(c).some(e=>isCoverCode(e.code)));
  const then:Record<Measure,FixCause[]>={must:f.beforeCauses.filter(c=>c.level==='must'),could:f.beforeCauses.filter(c=>c.level==='could'),places:cover};
  const count=(k:Measure)=>k==='must'?mustWords(f.before?.must||0):k==='could'?couldWords(f.before?.could||0):`${f.before?.places_open||0} open`;
  if(o.at==='dialog')asked.delete(id);
  const before=el('section',{class:'auto-then','aria-label':'Before the run',id:`run-then-${id}`}),buttons=new Map<Measure,HTMLElement>();
  const draw=()=>{const k=asked.get(id),causes=k?then[k]:[];before.hidden=!causes.length;
    for(const [m,b] of buttons)b.setAttribute('aria-expanded',String(m===k&&causes.length>0));
    // No key: the heading says the level its rows' marks draw.
    before.replaceChildren(...(k&&causes.length?[el('h3',{},'Before the run ',badge(count(k),k==='could'?'neutral':'err')),
      ...list('then-'+k,causes.map(c=>({...c,id:'then:'+c.id})),5,null)]:[]));};
  const from=(k:Measure,words:string):Child=>{if(!then[k].length)return words;
    const b=button(words,()=>{if(asked.get(id)===k)asked.delete(id);else asked.set(id,k);draw();},'link-button',
      {'aria-label':`${words}: ${count(k)}, before the run`,'aria-controls':before.id,'aria-expanded':'false'});
    buttons.set(k,b);draw();return b;};
  draw();
  const note=[...f.beforeCauses,...f.afterCauses].some(c=>rowsOf(c).some(e=>e.person_id&&!e.person_name))?borrowedNote():'';
  return {still,note,before,from};
}
/** What the run does, in its own changes (never the problem each one works on): how many, what, and on which days. The
 *  results window lists every one. */
export function runDid(groups:readonly {did:string[];rows:readonly {start:string;end:string}[]}[]):HTMLElement|string{
  if(!groups.length)return '';
  return el('section',{class:'auto-still','aria-label':'Changes'},el('h3',{},'Changes'),el('ul',{class:'fix-list'},...groups.map(g=>
    el('li',{},needRow(needCount(g.rows.length),needText(g.did[g.rows.length===1?0:1],period(g.rows)))))));
}
