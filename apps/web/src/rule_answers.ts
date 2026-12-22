/** The questions a coordinator brings to Rules, answered in the rules' own sentences: "what are our rules about nights?"
 *  (askWords, askMatcher, markMatches: the Rules search) and "why can't I put this person here?" (personRules: what holds
 *  for one person on a day, from GET /api/policies/applies; sessionCheck: one session, from POST /api/planner/why).
 *  The server decides what applies and what stops someone; this file only words, sorts and lists its answers. */
import {el,button,badge,note,icon,plural,formatDay,formatTime,toLocal,empty,CAPABILITY,type Child} from './dom.js';
import {readFailed} from './dom.js';
import {get,request,sessionChanged} from './api.js';
import {elapsed} from './loading.js';
import {stoppedBy} from './planner_why.js';
import {levelBadge,ruleSentence} from './rule_view.js';
import {TERMS} from './terms.js';
import {lineStatement,statementNodes,linesOf,settingsOf,lockedLine,namer,OF_SESSION,type Entry} from './rule_catalogue.js';
import type {Context} from './forms.js';
import type {RuleLine} from './generated.js';
import type {Row} from './types.js';

// ---- Words asked for ----
/** Words of a question that name nothing ("what are our rules about …"): dropped while another word is left. */
const FILLER=new Set(['what','whats','which','are','is','our','the','any','rule','rules','about','for','do','does','we','have','show','me','please']);
/** What a search asks for: its words, a question's filler left out, end marks and case ignored. */
export function askWords(q:string):string[]{
  const all=q.trim().toLocaleLowerCase().split(/\s+/).map(w=>w.replace(/[?!.,;:]+$/,'').replace(/^["“”']+|["“”']+$/g,'')).filter(Boolean);
  const said=all.filter(w=>!FILLER.has(w));
  return said.length?said:all;
}
/** One word as it may be written: singular and plural are one word (night, nights; duty, duties), at the start of a word
 *  (ENT is not in "patient"); one or two letters, and numbers, are whole words. */
function wordPattern(w:string):string{
  const esc=(x:string)=>x.replace(/[.*+?^${}()|[\]\\]/g,'\\$&'),letters=/^\p{L}+$/u.test(w);
  const base=letters&&w.length>4&&w.endsWith('ies')?esc(w.slice(0,-3))+'(?:y|ies)'
    :letters&&w.length>3&&/[^aeiou]y$/.test(w)?esc(w.slice(0,-1))+'(?:y|ies)'
    :letters&&w.length>3&&/[^su]s$/.test(w)?esc(w.slice(0,-1)):esc(w);
  return (/^[\p{L}\p{N}]/u.test(w)?'(?<![\\p{L}\\p{N}])':'')+base+(/^\d+$/.test(w)?'(?!\\d)':/^\p{L}{1,2}$/u.test(w)?'(?![\\p{L}\\p{N}])':'');
}
export type Asked={/** The words, as asked. */words:string[];/** Every word is in the text (or its parts together). */all:(...texts:(string|undefined)[])=>boolean;
  /** Some word is in it. */some:(text:string|undefined)=>boolean;/** Where each word is. */marks:(text:string)=>[number,number][]};
/** `loose`: the text as typed, anywhere in a word: what a search falls back to when no whole word matches. */
export function askMatcher(q:string,loose=false):Asked|null{
  const words=loose?[q.trim().toLocaleLowerCase()].filter(Boolean):askWords(q);
  if(!words.length)return null;
  const each=words.map(w=>loose?w.replace(/[.*+?^${}()|[\]\\]/g,'\\$&'):wordPattern(w)),tests=each.map(p=>new RegExp(p,'iu'));
  return {words,all:(...texts)=>tests.every(t=>texts.some(x=>!!x&&t.test(x))),some:text=>!!text&&tests.some(t=>t.test(text)),
    marks:text=>{const out:[number,number][]=[];
      for(const p of each)for(const m of text.matchAll(new RegExp(p,'giu')))if(m[0])out.push([m.index!,m.index!+m[0].length]);
      return out.sort((a,b)=>a[0]-b[0]).filter(([a],i,l)=>!i||a>=Math.max(...l.slice(0,i).map(x=>x[1])));}};
}
/** Marks the words asked for in what is drawn; false when none of them is there to see. */
export function markMatches(root:HTMLElement,asked:Asked):boolean{
  const walk=document.createTreeWalker(root,NodeFilter.SHOW_TEXT),texts:Text[]=[];
  while(walk.nextNode())texts.push(walk.currentNode as Text);
  let any=false;
  for(const t of texts){const text=t.data,at=asked.marks(text);if(!at.length)continue;any=true;
    const parts:Child[]=[];let from=0;
    for(const [a,b] of at){parts.push(text.slice(from,a),el('mark',{class:'rs-hit'},text.slice(a,b)));from=b;}
    t.replaceWith(...[...parts,text.slice(from)].filter(x=>x!=='') as (Node|string)[]);}
  return any;
}

/** The words two sentences differ by, as [start, end) in each: what stands between the same beginning and the same end. */
export function changedWords(before:string,after:string):[[number,number],[number,number]]|null{
  if(before===after)return null;
  const a=before.split(/(?<=\s)/),b=after.split(/(?<=\s)/),same=(x:string,y:string)=>x.trim()===y.trim();
  let i=0;while(i<a.length&&i<b.length&&same(a[i],b[i]))i++;
  let j=0;while(j<a.length-i&&j<b.length-i&&same(a[a.length-1-j],b[b.length-1-j]))j++;
  const range=(x:string[]):[number,number]=>{const at=x.slice(0,i).join('').length;return [at,at+x.slice(i,x.length-j).join('').trimEnd().length];};
  return [range(a),range(b)];
}
/** Sets one stretch of what is drawn apart (its text from `start` to `end`), across the nodes it runs through. */
export function markRange(root:HTMLElement,[start,end]:[number,number],cls:string):void{
  const walk=document.createTreeWalker(root,NodeFilter.SHOW_TEXT),texts:Text[]=[];
  while(walk.nextNode())texts.push(walk.currentNode as Text);
  let at=0;
  for(const t of texts){const from=Math.max(0,start-at),to=Math.min(t.data.length,end-at),text=t.data;at+=text.length;
    if(to<=from||!text.slice(from,to).trim())continue;
    t.replaceWith(...[text.slice(0,from),el('mark',{class:cls},text.slice(from,to)),text.slice(to)].filter(x=>x!==''));}
}

// ---- One person on a day ----
type Applied=Row&{own_line?:{id?:string;line:number;slot?:string}|null};
type Told={policy:string;name:string;safety:boolean;mandatory:boolean;line:number|null;lineId:string;entry?:Entry;says:Child[];why:string};
const ORDERING=new Set(['allocation_preference','balance_goal']);
export type PersonPart='must'|'session'|'prefer'|'order'|'replaced';
/** Which part of the answer a rule belongs to: what holds for the person themselves first, then what the sessions they
 *  work need, then what is only preferred, then how work is ordered and shared. Mandatory or not is the server's word. */
export const personPart=(r:Row,ofSession=OF_SESSION.has(String(r.kind))):PersonPart=>!r.applies?'replaced':ORDERING.has(String(r.kind))?'order':r.severity!=='mandatory'?'prefer':ofSession?'session':'must';
const PARTS:[PersonPart,(n:number,name:string)=>string,string][]=[['must',(n,name)=>`Must hold for ${name}`,'Any one of these can keep them off a session.'],
  ['session',()=>'What their sessions need','Staffing rules of the sessions they can work: a full session has no place for one more.'],
  ['prefer',()=>'Preferred','The schedule may miss these when it has to; they stop no one.'],
  ['order',()=>'Order and fair share','How auto-schedule chooses between people. These stop no one.'],
  ['replaced',()=>'Replaced for them','Another rule holds instead.']];
/** The rules that apply to a person on a day, as sentences by rule. A line held by several numbers reads once, with only
 *  the numbers that hold for this person. `entries`: the catalogue rules already read (never read for this). */
export function personRules(ctx:Context,o:{name:string;rules:Row[];entries?:readonly Entry[];open?:(catalogueId:string,lineId:string)=>void}):HTMLElement{
  const names=namer(ctx),byPolicy=new Map((o.entries||[]).filter(e=>e.rule).map(e=>[String(e.rule!.id),e]));
  const parts=new Map<PersonPart,Map<string,Told>>(PARTS.map(([k])=>[k,new Map()]));
  const seen=new Map<string,Applied[]>();
  for(const r of o.rules as Applied[]){const k=JSON.stringify([r.policy_id,r.own_line?.id||'',r.own_line?.id?'':[r.rule,r.why],r.applies,r.severity]);const g=seen.get(k);if(g)g.push(r);else seen.set(k,[r]);}
  for(const [key,rows] of seen){
    const r=rows[0],e=byPolicy.get(String(r.policy_id)),own=e&&r.own_line?.id?linesOf(e).find(l=>l.id===r.own_line!.id):undefined;
    // Only the numbers this person takes from the line: the rest of it holds for others.
    const slots=new Set(rows.flatMap(x=>String(x.own_line?.slot||'').split('+'))),line=own?{...own,numbers:Object.fromEntries(Object.entries(own.numbers||{}).filter(([k])=>slots.has(k)))} as RuleLine:undefined;
    const said=line&&e&&Object.keys(line.numbers).length?lineStatement(ctx,e,line,names,settingsOf(e)):null;
    const part=personPart(r,said?said.side==='where':undefined);
    parts.get(part)!.set(key,{policy:String(r.policy_id),name:String(r.name),safety:!!(e&&line&&lockedLine(e,line)),mandatory:r.severity==='mandatory',line:r.own_line?r.own_line.line+1:null,lineId:own?.id||'',entry:e,
      says:said?statementNodes(said,line!,names):rows.map((x,i)=>(i?' ':'')+ruleSentence(x.rule,undefined,names.record)),
      // The line's own sentence says who and where; without it, the server's reason does.
      why:said?'':String(r.why||'')});
  }
  const list=(told:Told[],part:PersonPart)=>{
    const rules=new Map<string,Told[]>();for(const t of told)rules.set(t.policy,[...(rules.get(t.policy)||[]),t]);
    return el('ul',{class:'ra-rules'},...[...rules.values()].map(ts=>el('li',{class:'ra-rule'},
      el('div',{class:'ra-rule-name'},el('strong',{},ts[0].name),ts.every(t=>t.safety)?badge('Safety','ok','rk-lockmark',{icon:'lock',tip:TERMS.safetyRuleProtection}):''),
      el('ul',{class:'ra-lines'},...ts.map(t=>{const place=t.line===null?'':`Line ${t.line}`;
        return el('li',{class:'ra-line'},el('span',{class:'ra-says'},t.safety&&!ts.every(x=>x.safety)?el('span',{class:'rk-lockmark',role:'img','aria-label':TERMS.safetyLineProtection,'data-tip':TERMS.safetyLineProtection},icon('lock')):'',...t.says,t.why?el('small',{class:'muted ra-why'},t.why):''),
          part==='order'||part==='replaced'?'':part==='prefer'?levelBadge('advisory'):'',
          place&&t.entry&&t.lineId&&o.open?button(place,()=>o.open!(t.entry!.id,t.lineId),'',{class:'link-button ra-open','aria-label':`Open ${t.name}, line ${t.line}`}):place?el('span',{class:'muted ra-open'},place):'');})))));};
  const applying=new Set(o.rules.filter(r=>r.applies).map(r=>r.policy_id)).size,sections:HTMLElement[]=[];
  for(const [part,title,about] of PARTS){
    const told=[...parts.get(part)!.values()];
    if(part==='must'&&!told.length){sections.push(el('section',{class:'ra-part'},el('h3',{},title(0,o.name)),el('p',{class:'muted'},'No department rule sets a limit on this person. Leave, eligibility and overlapping duties still count.')));continue;}
    if(!told.length)continue;
    // Safety first, then as the server lists them.
    if(part==='must'){sections.push(el('section',{class:'ra-part'},el('h3',{},title(told.length,o.name)),el('p',{class:'muted'},about),list([...told].sort((a,b)=>Number(b.safety)-Number(a.safety)),part)));continue;}
    sections.push(el('details',{class:'ra-part'},el('summary',{},el('span',{class:'ra-part-name'},title(told.length,o.name)),' ',el('span',{class:'muted'},plural(told.length,'line'))),el('p',{class:'muted'},about),list(told,part)));
  }
  return el('div',{class:'which-rule-rows'},...(o.rules.length?[el('p',{class:'muted ra-count'},`${plural(applying,'rule applies','rules apply')}.`),...sections]
    :[empty('No rules apply','No active department rule matches this person on this day.',null,'rules')]));
}

// ---- One person on the day's sessions ----
/** The server's answers for a session (WhyResult groups), in the order the question needs them: what stops them first. */
const ANSWERS:[string,(n:number)=>string,'stop'|'ok'|'info'][]=[['rule',()=>'A mandatory rule stops them','stop'],['unavailable',()=>'They are not available','stop'],
  ['free',()=>'They can work here: no mandatory rule stops them','ok'],['assigned',()=>'They are on it','info'],['not_eligible',()=>'They are not eligible','stop']];
const SESSIONS_AT_ONCE=200;  // WhyInput.shift_ids
/** "Can they work that day?": every session of the day in the rota that covers it, each with the server's own answer (the
 *  Schedule's Why, without its scores). Nothing is read until it is asked; what could not be checked says so. */
export function sessionCheck(ctx:Context,o:{person:string;name:string;day:string;entries?:readonly Entry[];open?:(catalogueId:string,lineId?:string)=>void}):HTMLElement|''{
  if(!ctx.permits(CAPABILITY.COORDINATOR,CAPABILITY.APPROVER,CAPABILITY.PROGRAMME_LEAD,CAPABILITY.AUDITOR))return '';
  const zone=ctx.me.organisation.timezone,box=el('div',{class:'ra-check'}),on=formatDay(o.day,'UTC');
  const byPolicy=new Map((o.entries||[]).filter(e=>e.rule).map(e=>[String(e.rule!.id),e]));
  const next=new Date(Date.parse(o.day+'T12:00:00Z')+86400000).toISOString().slice(0,10);
  let asked=0,stop:AbortController|null=null;
  const ask=()=>box.replaceChildren(el('div',{class:'ra-ask'},el('span',{},`Which sessions can ${o.name} work on ${on}?`),button('Check the day',()=>void start(),'secondary small')));
  const place=(x:Row)=>[...(x.service_ids||[]),x.location_id].map((id:string)=>[...(ctx.catalogues.services||[]),...(ctx.catalogues.locations||[])].find(s=>s.id===id)?.name).find(Boolean)||'';
  const called=(x:Row)=>[x.type_snapshot?.name,place(x)].filter(Boolean).join(' · ');
  const withoutName=(text:string,name?:string)=>name&&text.startsWith(name+': ')?text.slice(name.length+2):text;  // the rule's name leads the row already
  function show(rota:Row,day:Row[],result:Row,left:number){
    const shift=new Map(day.map(x=>[String(x.id),x])),told=(result.sessions as Row[]).map(x=>({shift:shift.get(String(x.shift_id))!,closed:!!(x.cancelled||x.closed),row:(x.rows as Row[]).find(r=>r.person_id===o.person)})).filter(x=>x.shift);
    const live=told.filter(x=>!x.closed),free=live.filter(x=>x.row?.group==='free').length,unanswered=live.filter(x=>!x.row||!ANSWERS.some(([g])=>g===x.row!.group));
    const list=el('div',{class:'ra-sessions'}),find=el('input',{type:'search',class:'ra-find','aria-label':'Find a session',placeholder:'Find a session','data-lookup':''}) as HTMLInputElement;
    const row=(x:typeof live[number])=>{// What the check says of this person; what it says of others on the session is counted, not listed as theirs.
      const r=x.row!,said=(r.findings as Row[]||[]).filter(f=>r.group==='free'||r.group==='assigned'||f.severity==='error'),findings=said.filter(f=>!f.person_id||f.person_id===o.person),others=said.length-findings.length;
      return el('li',{class:'ra-session','data-group':r.group},el('span',{class:'ra-time'},`${formatTime(x.shift.start,zone)}–${formatTime(x.shift.end,zone)}`),el('div',{},el('strong',{},called(x.shift)),
        ...findings.map(f=>{const e=f.rule_id?byPolicy.get(String(f.rule_id)):undefined;
          return el('div',{class:'ra-stop'},e&&o.open?button(e.name,()=>o.open!(e.id),'',{class:'link-button'}):e?el('span',{},e.name):'',e?': ':'',withoutName(stoppedBy(f,e?.name),e?.name));}),
        others?el('small',{class:'muted'},`${plural(others,'more note')} about other people. See the Schedule.`):''));};
    const draw=()=>{const asked=askMatcher(find.value),loose=askMatcher(find.value,true),text=(x:typeof live[number])=>`${called(x.shift)} ${formatTime(x.shift.start,zone)}`,m=asked&&live.some(x=>asked.all(text(x)))?asked:loose;
      const kept=live.filter(x=>!m||m.all(text(x)));
      list.replaceChildren(...ANSWERS.flatMap(([g,words,tone])=>{const mine=kept.filter(x=>x.row?.group===g);if(!mine.length)return [];
        // Not eligible is usually most of the department's sessions: counted, and one press away.
        const head=[icon(tone==='ok'?'check':tone==='stop'?'alert':'people'),el('strong',{},words(mine.length)),el('span',{class:'muted'},plural(mine.length,'session'))],items=el('ul',{},...mine.map(row));
        return [g==='not_eligible'&&!m?el('details',{class:'ra-group','data-answer':tone},el('summary',{},...head),items):el('section',{class:'ra-group','data-answer':tone},el('h4',{},...head),items)];}),
        ...(kept.length?[]:[el('p',{class:'muted'},'No session that day matches.')]));};
    find.addEventListener('input',draw);draw();
    box.replaceChildren(el('p',{class:'ra-verdict'},el('strong',{},free?`${o.name} can work ${free} of ${plural(live.length,'session')} on ${on}.`:`${o.name} can’t be put on any other session on ${on}.`)),
      ...(unanswered.length?[note(`The check gave no answer for ${plural(unanswered.length,'session')}. Open ${unanswered.length===1?'it':'them'} on the Schedule to see why.`,'warning')]:[]),
      ...(left?[note(`The first ${SESSIONS_AT_ONCE} sessions of the day are checked; ${plural(left,'more session')} ${left===1?'is':'are'} not. Open the Schedule for the rest.`,'warning')]:[]),
      ...(live.length>8?[find]:[]),list,el('p',{class:'muted ra-basis'},`Checked against ${rota.name}${rota.status==='draft'?' (draft)':''}.`));
  }
  async function start(){
    stop?.abort();const mine=++asked,abort=stop=new AbortController();
    const cancel=()=>{++asked;abort.abort();ask();};
    box.replaceChildren(elapsed(`Checking ${o.name} against the whole rota`,Date.now(),cancel),el('p',{class:'muted ra-basis'},'The first check of a large rota can take a minute or more. What must hold for them is listed below meanwhile.'));
    try{
      const {workspaces}=await get<{workspaces:Row[]}>(`/api/workspaces?limit=20&current_only=true&start=${o.day}&end=${next}`);
      if(mine!==asked)return;
      const rota=workspaces.find(w=>w.status==='draft')||workspaces[0];
      if(!rota){box.replaceChildren(note('No rota covers this day yet, so there is no session to check.','info'));return;}
      const shifts:Row[]=[];
      for(let offset=0;;){const p=await get<Row>(`/api/workspaces/${encodeURIComponent(rota.id)}/parts?part=shifts&start=${o.day}&end=${next}&offset=${offset}`);
        if(mine!==asked)return;shifts.push(...p.items);if(!p.has_more||!p.limit)break;offset+=p.limit;}
      // Sessions that start on the day (the part also holds the night before's).
      const day=shifts.filter(x=>toLocal(x.start,zone).slice(0,10)===o.day).sort((a,b)=>String(a.start).localeCompare(String(b.start)));
      if(!day.length){box.replaceChildren(note(`${rota.name} has no session on ${on}.`,'info'));return;}
      const result=await request<Row>('/api/planner/why',{method:'POST',question:true,signal:abort.signal,body:JSON.stringify({workspace_id:rota.id,expected_revision:rota.revision,
        shift_ids:day.slice(0,SESSIONS_AT_ONCE).map(x=>x.id),person_id:o.person,scores:false})});
      if(mine===asked)show(rota,day,result,Math.max(0,day.length-SESSIONS_AT_ONCE));
    }catch(err){if(mine===asked&&!sessionChanged(err))box.replaceChildren(readFailed('the check of this day',err,()=>void start()),
      el('p',{class:'muted ra-basis'},`Nothing is known yet about ${o.name} on ${on}. What must hold for them is listed below.`));}
  }
  ask();
  return box;
}
