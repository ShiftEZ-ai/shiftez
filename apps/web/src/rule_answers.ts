/** "Why can't I put this person here?", answered in the rules' own sentences: personRules lists what holds for one person on
 *  a day (GET /api/policies/applies), sessionCheck asks about every session of that day (POST /api/planner/why).
 *  The server decides what applies and what stops someone; this file only words, sorts and lists its answers. */
import {el,svg,emptyLine,panelSearch,button,badge,note,icon,plural,formatDay,formatTime,toLocal,empty,CAPABILITY,type Child} from './dom.js';
import {readFailed} from './dom.js';
import {get,request,sessionChanged} from './api.js';
import {askMatcher} from './ask_words.js';
import {elapsed} from './loading.js';
import {stoppedBy} from './planner_why.js';
import {levelBadge,ruleSentence,openRulesWords} from './rule_view.js';
import {TERMS} from './terms.js';
import {lineStatement,statementNodes,factsNode,linesOf,settingsOf,lockedLine,namer,OF_SESSION,type Entry} from './rule_catalogue.js';
import type {Context} from './forms.js';
import type {RuleLine} from './generated.js';
import type {Row} from './types.js';

// ---- One person on a day ----
type Applied=Row&{own_line?:{id?:string;line:number;slot?:string}|null};
type Told={policy:string;name:string;safety:boolean;mandatory:boolean;line:number|null;lineId:string;entry?:Entry;says:Child[];facts:Child;why:string};
const ORDERING=new Set(['allocation_preference','balance_goal']);
export type PersonPart='must'|'session'|'prefer'|'order'|'replaced';
/** Which part of the answer a rule belongs to: what holds for the person themselves first, then what the sessions they
 *  work need, then what is only preferred, then how work is ordered and shared. Mandatory or not is the server's word. */
export const personPart=(r:Row,ofSession=OF_SESSION.has(String(r.kind))):PersonPart=>!r.applies?'replaced':ORDERING.has(String(r.kind))?'order':r.severity!=='mandatory'?'prefer':ofSession?'session':'must';
const PARTS:[PersonPart,(n:number,name:string)=>string,string][]=[['must',(n,name)=>`Must hold for ${name}`,''],
  ['session',()=>'What their sessions need','Staffing rules of the sessions they can work: a full session has no place for one more.'],
  ['prefer',()=>'Preferred','The schedule may miss these when it has to; they stop no one.'],
  ['order',()=>'Order and fair share','How auto-schedule chooses between people. These stop no one.'],
  ['replaced',()=>'Replaced for them','Another rule holds instead.']];
/** The rules that apply to a person on a day, as sentences by rule. A line held by several numbers reads once, with only
 *  the numbers that hold for this person. `entries`: the catalogue rules already read (never read for this). `unsettled`:
 *  the rules the server could not work out for that day; they are named first, and nothing then says that none applies. */
export function personRules(ctx:Context,o:{name:string;rules:Row[];unsettled?:readonly string[];entries?:readonly Entry[];open?:(catalogueId:string,lineId:string)=>void}):HTMLElement{
  const names=namer(ctx),left=openRulesWords([...o.unsettled||[]]),byPolicy=new Map((o.entries||[]).filter(e=>e.rule).map(e=>[String(e.rule!.id),e]));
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
      // What the line sets and its sentence does not say (extra places, who counts only beside others), as Rules lists it.
      facts:said?factsNode(said.facts):'',
      // The line's own sentence says who and where; without it, the server's reason does.
      why:said?'':String(r.why||'')});
  }
  const list=(told:Told[],part:PersonPart)=>{
    const rules=new Map<string,Told[]>();for(const t of told)rules.set(t.policy,[...(rules.get(t.policy)||[]),t]);
    return el('ul',{class:'ra-rules'},...[...rules.values()].map(ts=>el('li',{class:'ra-rule'},
      el('div',{class:'ra-rule-name'},el('strong',{},ts[0].name),ts.every(t=>t.safety)?el('span',{class:'rk-lockmark','data-tip':TERMS.safetyRuleProtection},icon('lock'),'Safety'):''),
      el('ul',{class:'ra-lines'},...ts.map(t=>{const place=t.line===null?'':`Line ${t.line}`;
        return el('li',{class:'ra-line'},el('span',{class:'ra-says'},t.safety&&!ts.every(x=>x.safety)?el('span',{class:'rk-lockmark',role:'img','aria-label':TERMS.safetyLineProtection,'data-tip':TERMS.safetyLineProtection},icon('lock')):'',...t.says,t.facts,t.why?el('small',{class:'muted ra-why'},t.why):''),
          part==='order'||part==='replaced'?'':part==='prefer'?levelBadge('advisory'):'',
          place&&t.entry&&t.lineId&&o.open?button(place,()=>o.open!(t.entry!.id,t.lineId),'',{class:'link-button ra-open','aria-label':`Open ${t.name}, line ${t.line}`}):place?el('span',{class:'muted ra-open'},place):'');})))));};
  const applying=new Set(o.rules.filter(r=>r.applies).map(r=>r.policy_id)).size,sections:HTMLElement[]=[];
  for(const [part,title,about] of PARTS){
    const told=[...parts.get(part)!.values()];
    if(part==='must'&&!told.length){sections.push(el('section',{class:'ra-part'},el('h3',{},title(0,o.name)),emptyLine((left?'None of the rules worked out sets':'No department rule sets')+' a limit on this person. Leave, eligibility and overlapping duties still count.')));continue;}
    if(!told.length)continue;
    // Safety first, then as the server lists them.
    if(part==='must'){sections.push(el('section',{class:'ra-part'},el('h3',{},title(told.length,o.name)),list([...told].sort((a,b)=>Number(b.safety)-Number(a.safety)),part)));continue;}
    sections.push(el('details',{class:'ra-part'},el('summary',{},el('span',{class:'ra-part-name'},title(told.length,o.name)),' ',el('span',{class:'muted'},plural(told.length,'line'))),el('p',{class:'muted'},about),list(told,part)));
  }
  return el('div',{class:'which-rule-rows'},left?el('p',{class:'notice warning',role:'note'},left):'',...(o.rules.length?[el('p',{class:'muted ra-count'},`${plural(applying,'rule applies','rules apply')}.`),...sections]
    :left?[]:[empty('No rules apply','No active department rule matches this person on this day.',null,'rules')]));
}

// ---- One person on the day's sessions ----
/** The server's answers for a session (WhyResult groups), in the order the question needs them: what stops them first. */
const ANSWERS:[string,(n:number)=>string,'stop'|'ok'|'info'][]=[['rule',()=>'A mandatory rule stops them','stop'],['unavailable',()=>'Not available','stop'],
  ['free',()=>'Can work: no mandatory rule stops them','ok'],['assigned',()=>'Already on it','info'],['not_eligible',()=>'Not eligible','stop']];
/** How the day adds up: every open session under its answer, the ones the check gave none for last. The counts are always
 *  the whole day, so no session is left out of the answer unsaid. */
const COUNTED:[string,string][]=[['free','can work'],['assigned','already on'],['rule','stopped by a rule'],['unavailable','not available'],['not_eligible','not eligible'],['','no answer']];
export function dayCounts(groups:(string|undefined)[]):{group:string;count:number;words:string}[]{
  const known=(g?:string)=>g&&ANSWERS.some(([k])=>k===g)?g:'';
  return COUNTED.map(([group,words])=>({group,count:groups.filter(g=>known(g)===group).length,words})).filter(x=>x.count);
}
/** The day's answer in one sentence. `left`: sessions beyond those one check takes: then it speaks only of the ones checked. */
export function dayVerdict(name:string,on:string,free:number,checked:number,left:number):string{
  const of=left?`of the ${checked} checked on ${on}; ${left} more ${left===1?'is':'are'} not checked.`:'';
  return free?`${name} can work ${free} ${of||`of ${plural(checked,'session')} on ${on}.`}`:`${name} can’t be put on any other ${of||`session on ${on}.`}`;
}
const DAY=1440;
/** A session on its day: a bar from its start to its end (to midnight when it runs past it), with a line every six hours. */
function dayBar(start:string,end:string,over:boolean){
  const minutes=(t:string)=>Number(t.slice(0,2))*60+Number(t.slice(3,5)),from=minutes(start),to=over?DAY:Math.max(minutes(end),from+20);
  return svg('svg',{class:'ra-day',viewBox:`0 0 ${DAY} 10`,preserveAspectRatio:'none','aria-hidden':'true',focusable:'false'},svg('rect',{class:'ra-day-track',x:0,y:0,width:DAY,height:10}),
    ...[360,720,1080].map(x=>svg('rect',{class:'ra-day-tick',x,y:0,width:4,height:10})),svg('rect',{class:'ra-day-bar',x:from,y:0,width:to-from,height:10}));
}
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
    const list=el('div',{class:'ra-sessions'}),find=panelSearch('Find a session','Find a session',undefined,'ra-find');
    // What the check says of this person; what it says of others on the session is counted once, not listed as theirs.
    const saidOf=(x:typeof live[number])=>{const r=x.row!,said=(r.findings as Row[]||[]).filter(f=>r.group==='free'||r.group==='assigned'||f.severity==='error');return {mine:said.filter(f=>!f.person_id||f.person_id===o.person),others:said.filter(f=>f.person_id&&f.person_id!==o.person).length};};
    const ruleOf=(f:Row)=>f.rule_id?byPolicy.get(String(f.rule_id)):undefined,wordsOf=(f:Row)=>withoutName(stoppedBy(f,ruleOf(f)?.name),ruleOf(f)?.name);
    const row=(x:typeof live[number],own:string)=>{const start=formatTime(x.shift.start,zone),end=formatTime(x.shift.end,zone);
      return el('li',{class:'ra-session','data-group':x.row!.group},el('span',{class:'ra-time'},`${start}–${end}`),dayBar(start,end,toLocal(x.shift.end,zone).slice(0,10)>o.day),el('span',{class:'ra-where'},called(x.shift),own?el('small',{class:'muted'},' ',own):''));};
    /** Sessions with the same reasons under one telling of them. A preference's numbers differ by session, so those that
     *  only share its rule stand together and each keeps its own words. */
    const buckets=(xs:typeof live,stops:boolean)=>{const by=new Map<string,typeof live>();
      for(const x of xs){const k=JSON.stringify(saidOf(x).mine.map(f=>stops||!ruleOf(f)?[f.rule_id,wordsOf(f)]:[f.rule_id]));by.set(k,[...(by.get(k)||[]),x]);}
      return [...by.values()].map(same=>{const fs=saidOf(same[0]).mine,alike=(i:number)=>same.every(x=>wordsOf(saidOf(x).mine[i])===wordsOf(fs[i]));
        return el('div',{class:'ra-bucket'},...fs.map((f,i)=>{const e=ruleOf(f);
          return el('div',{class:'ra-stop'},e&&o.open?button(e.name,()=>o.open!(e.id),'',{class:'link-button'}):e?el('span',{},e.name):'',alike(i)?`${e?': ':''}${wordsOf(f)}`:'');}),
          el('ul',{},...same.map(x=>row(x,saidOf(x).mine.flatMap((f,i)=>alike(i)?[]:[wordsOf(f).replace(new RegExp(`^${o.name.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')} (has )?`),'')]).join(' · ')))));});};
    const draw=()=>{const asked=askMatcher(find.value),loose=askMatcher(find.value,true),text=(x:typeof live[number])=>`${called(x.shift)} ${formatTime(x.shift.start,zone)}`,m=asked&&live.some(x=>asked.all(text(x)))?asked:loose;
      const kept=live.filter(x=>!m||m.all(text(x)));
      list.replaceChildren(...ANSWERS.flatMap(([g,words,tone])=>{const mine=kept.filter(x=>x.row?.group===g);if(!mine.length)return [];
        // Not eligible is usually most of the department's sessions: counted, and one press away.
        const head=[icon(tone==='ok'?'check':tone==='stop'?'alert':'people'),el('strong',{},words(mine.length)),el('span',{class:'muted'},plural(mine.length,'session'))],items=buckets(mine,tone==='stop');
        return [g==='not_eligible'&&!m?el('details',{class:'ra-group','data-answer':tone,'data-group':g},el('summary',{},...head),...items):el('section',{class:'ra-group','data-answer':tone,'data-group':g},el('h4',{tabindex:-1},...head),...items)];}),
        ...(kept.length?[]:[emptyLine(left?'No session checked matches.':'No session that day matches.')]));};
    find.addEventListener('input',draw);draw();
    // Each count is a way to its sessions: the list scrolls, and the longest group starts closed.
    const showGroup=(g:string)=>{if(find.value){find.value='';draw();}
      const group=list.querySelector<HTMLElement>(`.ra-group[data-group="${g}"]`);if(!group)return;
      if(group instanceof HTMLDetailsElement)group.open=true;
      list.scrollTop+=group.getBoundingClientRect().top-list.getBoundingClientRect().top;group.querySelector<HTMLElement>('summary,h4')?.focus({preventScroll:true});};
    const counts=dayCounts(live.map(x=>x.row?.group)),shut=told.length-live.length,elsewhere=live.reduce((n,x)=>n+(x.row?saidOf(x).others:0),0);
    // The day as one bar, each part its share of the sessions, and its count the way to them.
    let at=0;const share=svg('svg',{class:'ra-share',viewBox:`0 0 ${live.length||1} 1`,preserveAspectRatio:'none','aria-hidden':'true',focusable:'false'},...counts.map(x=>{const r=svg('rect',{'data-group':x.group||'none',x:at,y:0,width:x.count,height:1});at+=x.count;return r;}));
    const tally=el('ul',{class:'ra-tally','aria-label':left?'Every session checked':'Every session that day'},...counts.map(x=>el('li',{'data-group':x.group||'none'},el('i',{'aria-hidden':'true'}),x.group?button(`${x.count} ${x.words}`,()=>showGroup(x.group),'',{class:'link-button'}):`${x.count} ${x.words}`)));
    box.replaceChildren(el('p',{class:'ra-verdict'},el('strong',{},dayVerdict(o.name,on,free,live.length,left))),
      ...(live.length?[share,tally]:[]),
      ...(shut?[el('p',{class:'muted ra-basis'},`${plural(shut,'more session')} that day ${shut===1?'is':'are'} cancelled or closed, so ${shut===1?'it was':'they were'} not checked.`)]:[]),
      ...(unanswered.length?[note(`The check gave no answer for ${plural(unanswered.length,'session')}. Open ${unanswered.length===1?'it':'them'} on the Schedule to see why.`,'warning')]:[]),
      ...(left?[note(`One check takes the first ${SESSIONS_AT_ONCE} sessions of the day. Open the Schedule for the rest.`,'warning')]:[]),
      ...(live.length>8?[find]:[]),list,el('p',{class:'muted ra-basis'},[`Checked against ${rota.name}${rota.status==='draft'?' (draft)':''}`,elsewhere?`${plural(elsewhere,'note')} about other people: see the Schedule`:''].filter(Boolean).join(' · ')));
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
      el('p',{class:'muted ra-basis'},`${o.name}’s sessions on ${on} are not checked. What must hold for them is listed below.`));}
  }
  ask();
  return box;
}
