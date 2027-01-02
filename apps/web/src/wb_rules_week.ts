/** The rules on a week: at one clinic, the people each duty asks for on each day at its usual hours; for one person, the
 *  same week with what is theirs marked. Beside it, every rule that reaches that clinic or person. */
import {alive,el,formatDate,segmented,WEEKDAYS,weekOrder,weekdayNames,typeColour,labelOf,plural,emptyLine,select,readFailed,type Child} from './dom.js';
import {get,sessionChanged,sessionKey} from './api.js';
import {personName} from './person_label.js';
import {openRulesWords} from './rule_view.js';
import {shiftDay} from './date_picker.js';
import {peopleChoices} from './form_facts.js';
import {treeMatches} from './conditions.js';
import {canOpenDetails,openDetails} from './details.js';
import {treeText,valuesOf,effectiveOf,tier,linesOf,type Entry} from './rule_catalogue.js';
import {ruleIcon,storedNumber,daysOf,wholeDay,placeName,type RulesDesk} from './wb_rules_model.js';
import type {ShownRule} from './rules_tree.js';
import type {Context} from './forms.js';
import type {Row} from './types.js';
import type {Conditions,RuleLine} from './generated.js';

const week={lens:'clinic' as 'clinic'|'person',clinic:'',person:''};
export const forgetWeek=()=>{week.lens='clinic';week.clinic='';week.person='';};
type Block={duty:string;days:number;from:number;to:number;timed:boolean;asks:{e:Entry;l:RuleLine;text:string}[]};
type WeekRow={e:Entry;lines:RuleLine[]};
type Untimed={e:Entry;l:RuleLine;duty:string};
const minutes=(t:string)=>{const [h,m]=t.split(':').map(Number);return h*60+(m||0);},clock=(m:number)=>`${String(Math.floor(m/60)%24).padStart(2,'0')}:${String(m%60).padStart(2,'0')}`;
/** Whether a where can hold at a clinic and duty type. A condition on something else (a date, a place) does not rule it out. */
export function holdsAt(t:Conditions|null|undefined,at:{service_ids:string;assignment_type_ids?:string;location_ids?:string}):boolean{
  return !t?.conditions?.length||treeMatches(t,c=>{const v=(at as Record<string,string|undefined>)[c.field];if(v===undefined)return true;
    const has=c.values.includes(v);return c.op==='none'?!has:!c.values.length||has;});}
/** Blocks side by side where their hours meet. */
function lanes(blocks:Block[]):{b:Block;lane:number;of:number}[]{
  const out:{b:Block;lane:number;of:number}[]=[];let run:{b:Block;lane:number;of:number}[]=[],end=-1;
  const close=()=>{const of=Math.max(0,...run.map(x=>x.lane))+1;for(const x of run)x.of=of;out.push(...run);run=[];};
  for(const b of [...blocks].sort((a,z)=>a.from-z.from||z.to-a.to)){if(b.from>=end&&run.length)close();const busy=new Set(run.filter(x=>x.b.to>b.from).map(x=>x.lane));let lane=0;while(busy.has(lane))lane++;run.push({b,lane,of:1});end=Math.max(run.length===1?0:end,b.to);}
  close();return out;}

export function weekMap(ctx:Context,desk:RulesDesk,shown:readonly ShownRule[]):HTMLElement{
  const root=el('div',{class:'wr-week'});
  const clinics=(ctx.catalogues.services||[]).filter(s=>s.active!==false).sort((a,b)=>labelOf(a).localeCompare(labelOf(b),undefined,{numeric:true})),people=(ctx.catalogues.people||[]).filter(p=>p.active!==false);
  const draw=()=>root.replaceChildren(...build());
  function build():Node[]{
    if(week.lens==='person')ask();
    const list=desk.list();
    const active=shown.filter(x=>list.on(x.e)).map(x=>{
      // A search can reorder lines or show drafts. Keep the stored lines in their original order.
      const ids=new Set(x.lines.map(y=>y.line.id));
      return {e:x.e,lines:linesOf(x.e).filter(l=>ids.has(l.id)&&effectiveOf(l,list.data.day)==='active')};
    });
    const reached=reaching(active),view=main();
    // holdsAt treats unknown fields as true. In an All/Any tree, adding duty and place can only narrow clinic matches.
    view.append(week.lens==='clinic'?grid(reached,untimedAt(active)):grid(active,[]));
    return [view,beside(reached)];
  }
  /** Any time uses the clinic named in the line, independently of whether the full predicate holds there. */
  function untimedAt(active:WeekRow[]):Untimed[]{
    const out:Untimed[]=[];
    for(const {e,lines} of active)if(e.id==='people_per_session')for(const l of lines){
      const v=valuesOf(l.where),duties=v.filter(x=>x.field==='assignment_type_ids'&&x.op==='any');
      if(duties.length===1&&v.some(x=>x.field==='service_ids'&&x.value===week.clinic))out.push({e,l,duty:duties[0].value});
    }
    return out;
  }
  /** The usual sessions of a week (recurring sessions): their duty, days, hours and clinic. */
  const sessions=(ctx.catalogues.recurring_series||[]).filter(s=>s.active!==false).flatMap((s:Row)=>((s.definition?.days||[]) as {weekday:number;start_time:string;end_time:string}[]).map(d=>({series:s,duty:String(s.assignment_type_id),place:String(s.location_id||''),clinics:(s.definition?.service_ids||[]) as string[],usual:(s.definition?.default_person_ids||[]) as string[],day:d.weekday,from:minutes(d.start_time),to:minutes(d.end_time)<=minutes(d.start_time)?minutes(d.end_time)+1440:minutes(d.end_time)})));
  // Opens on the first clinic whose usual sessions there are to show.
  if(!clinics.some(c=>c.id===week.clinic))week.clinic=(clinics.find(c=>sessions.some(s=>s.clinics.includes(c.id)))||clinics[0])?.id||'';
  if(!people.some(p=>p.id===week.person))week.person=(people.find(p=>sessions.some(s=>s.usual.includes(p.id)))||people[0])?.id||'';
  /** The weekdays on which each line holds for the person in the week shown, by the server's own answer for each day. */
  let holding:ReadonlyMap<string,ReadonlySet<number>>|null=null,olderHolding:ReadonlyMap<string,ReadonlySet<number>>|null=null,asked='',unsettled='';
  const today=desk.list().data.day,weekday=(day:string)=>(new Date(day+'T00:00:00Z').getUTCDay()+6)%7,first=shiftDay(today,-((weekday(today)-weekOrder()[0]+7)%7));
  let request=0;
  function ask(retrySide?:HTMLElement){const person=week.person;if(asked===person)return;asked=person;holding=null;olderHolding=null;unsettled='';
    // Retry watches its sidebar for the answer so it can restore focus without moving the person's other controls.
    const show=()=>{
      if(retrySide?.parentElement!==root)return draw();
      const [,side]=build();
      retrySide.replaceChildren(...side.childNodes);
    };
    if(retrySide)show();
    // A return to the same person can have a newer read, even on this same map.
    const id=++request,session=sessionKey();
    const current=()=>request===id&&session===sessionKey()&&alive(root)&&week.lens==='person'&&week.person===person;
    void get<{days:{day:string;lines:{line_id:string|null;policy_id?:string;state:string;lifted?:boolean}[];incomplete:{name:string}[]}[]}>(`/api/policies/applies?person_id=${encodeURIComponent(person)}&day=${first}&days=7`).then(r=>{if(!current())return;
      // A line that an approved exception lifts does not hold for them on that day.
      const held=new Map<string,Set<number>>(),older=new Map<string,Set<number>>();for(const d of r.days)for(const l of d.lines)if(l.state!=='replaced'&&!l.lifted){const id=l.line_id||l.policy_id;if(id){const map=l.line_id?held:older;let days=map.get(id);if(!days)map.set(id,days=new Set());days.add(weekday(d.day));}}
      holding=held;olderHolding=older;unsettled=openRulesWords([...new Set(r.days.flatMap(d=>d.incomplete.map(x=>x.name)))]);show();
    }).catch(err=>{
      if(!current())return;
      asked='';
      const side=root.querySelector<HTMLElement>('.wr-week-side');
      if(side&&!sessionChanged(err))side.replaceChildren(readFailed('the rules',err,()=>{if(current())ask(side);}));
    });}
  /** The lines that reach the clinic, or that hold for the person on a day of the week: one that begins or ends in it too. */
  const reaching=(active:WeekRow[]):WeekRow[]=>week.lens==='clinic'?active.map(x=>({e:x.e,lines:x.lines.filter(l=>holdsAt(l.where,{service_ids:week.clinic}))})).filter(x=>x.lines.length)
    :desk.list().all.map(e=>{const matched=desk.matched(e),lines=linesOf(e).filter(l=>holding?.has(l.id)&&(!matched||matched.has(l.id)));return {e,lines};}).filter(x=>x.lines.length);
  /** The days on which any of these lines holds for the person, when it is not every day. */
  const onDays=(lines:RuleLine[])=>{const days=new Set(lines.flatMap(l=>[...(holding?.get(l.id)||[])]));return week.lens==='person'&&days.size<7?weekdayNames([...days],true):'';};
  const olderDays=(id:string)=>olderHolding?.get(id)||new Set<number>();
  const daysLabel=(days:ReadonlySet<number>)=>week.lens==='person'&&days.size<7?weekdayNames([...days],true):'';

  function main():HTMLElement{
    const lens=segmented<'clinic'|'person'>('Read the week of',[['clinic','A clinic'],['person','A person']],week.lens,v=>{
      if(v==='clinic'&&!holding)asked='';
      week.lens=v;draw();});
    let choose:Child;
    if(week.lens==='clinic')choose=el('div',{class:'wr-places',role:'group','aria-label':'Clinic'},...clinics.map(c=>{const b=el('button',{type:'button',class:'wr-place','aria-pressed':String(c.id===week.clinic),'data-key':'clinic:'+c.id},labelOf(c));b.addEventListener('click',()=>{week.clinic=c.id;draw();});return b;}));
    else{const s=select('Person',peopleChoices(ctx),week.person);s.wrap.dataset.lookup='';s.input.addEventListener('change',()=>{week.person=s.input.value;draw();});choose=s.wrap;}
    return el('div',{class:'wr-week-main'},el('div',{class:'wr-week-ask'},lens,choose));
  }
  /** "1–2 Resident" for people, "Team leads 1" for another rule. */
  const asks=(e:Entry,l:RuleLine,n:ReturnType<typeof storedNumber>)=>{const number=(n.number.textContent||'').replace(/ – /g,'–');return e.id==='people_per_session'?`${number} ${l.who?.conditions?.length?treeText(l.who,desk.list().names,'',2):n.unit}`:`${e.name} ${number}`;};
  function blocksOn(day:number,staffing:WeekRow[],untimed:Untimed[]):Block[]{
    const seen=new Map<string,Block>();
    for(const s of sessions){if(s.day!==day)continue;if(week.lens==='clinic'?!s.clinics.includes(week.clinic):!s.usual.includes(week.person))continue;const k=`${s.duty}|${s.from}|${s.to}`;if(!seen.has(k))seen.set(k,{duty:s.duty,days:day,from:s.from,to:s.to,timed:true,asks:[]});
      const clinic=week.lens==='clinic'?week.clinic:s.clinics[0];
      for(const {e,lines} of staffing)for(const l of lines){if(!l.where?.conditions?.length&&e.id!=='people_per_session')continue;if(!daysOf(l).includes(day)||!holdsAt(l.where,{service_ids:clinic,assignment_type_ids:s.duty,location_ids:s.place}))continue;
        if(!wholeDay(l)){const a=minutes(l.start_time||'00:00'),z=minutes(l.end_time||'24:00');if((z<=a?z+1440:z)<=s.from||a>=s.to)continue;}
        const b=seen.get(k)!;if(b.asks.some(a=>a.l===l))continue;const n=storedNumber(desk.list(),e,l);b.asks.push({e,l,text:asks(e,l,n)});}}
    // A duty with a number here but no usual session still shows, with no hours.
    for(const {e,l,duty} of untimed){
      if(!daysOf(l).includes(day)||[...seen.values()].some(b=>b.duty===duty))continue;
      const n=storedNumber(desk.list(),e,l);seen.set('any'+duty,{duty,days:day,from:0,to:0,timed:false,asks:[{e,l,text:asks(e,l,n)}]});}
    return [...seen.values()];
  }
  function grid(rows:WeekRow[],untimed:Untimed[]):HTMLElement{
    const staffing=rows.filter(x=>['people_per_session','team_leads','supervision','companion_cover','spread_evenly'].includes(x.e.id));
    const order=weekOrder(),byDay=new Map(order.map(d=>[d,blocksOn(d,staffing,untimed)])),timed=[...byDay.values()].flat().filter(b=>b.timed);
    if(![...byDay.values()].some(b=>b.length))return el('div',{class:'wr-empty'},el('p',{},week.lens==='clinic'?'No rule sets people for this clinic’s duties, and it has no usual sessions.':'This person has no usual sessions. The rules that reach them are on the right.'));
    const from=Math.max(0,Math.floor(Math.min(480,...timed.map(b=>b.from))/60)-1),to=Math.min(24,Math.ceil(Math.max(960,...timed.map(b=>b.to))/60)+1),hours=to-from,any=[...byDay.values()].some(b=>b.some(x=>!x.timed));
    const forAll=(b:Block)=>b.asks.filter(a=>a.e.id==='people_per_session'&&tier(a.l)===1);
    const block=(b:Block,lane=0,of=1)=>{const everyone=forAll(b).sort((x,y)=>(y.l.where?.conditions?.length||0)-(x.l.where?.conditions?.length||0)),people=everyone.length===1?everyone:[],
        // Of several lines for the same duty each is said with its place, none larger: which of them binds is the check's to say.
        rest=[...everyone,...b.asks.filter(a=>!everyone.includes(a))].filter(a=>a!==people[0]).map(a=>everyone.includes(a)?{...a,text:`${a.text}, ${placeName(a.l,desk.list().names)}`}:a),fit=of>1?1:3,name=labelOf((ctx.catalogues.assignment_types||[]).find(t=>t.id===b.duty)),span=b.timed?`${clock(b.from)}–${clock(b.to)}`:'';
      const main=people.length?storedNumber(desk.list(),people[0].e,people[0].l).number.textContent!.replace(/ – /g,'–'):'';
      const x=el('button',{type:'button',class:`wr-block duty-${typeColour(b.duty)}`,'aria-label':[WEEKDAYS[b.days],name,span,main?`people: ${main}`:everyone.length?'more than one number':'no number of its own',...rest.map(a=>a.text)].join(', '),'data-tip':[`${name} ${span}`.trim(),main&&people[0].text,...rest.map(a=>a.text)].filter(Boolean).join(' · ')},el('span',{class:'wr-block-name'},name),main?el('b',{},main):'',...rest.slice(0,rest.length>fit?fit-1:fit).map(a=>el('small',{},a.text)),rest.length>fit?el('small',{},`+${rest.length-fit+1}`):'');
      if(b.timed){x.style.setProperty('--from',String((b.from/60-from)/hours));x.style.setProperty('--len',String((Math.min(b.to,1440)-b.from)/60/hours));x.style.setProperty('--lane',String(lane/of));x.style.setProperty('--of',String(1/of));}
      const first=people[0]||b.asks[0];x.addEventListener('click',()=>{const siblings=[...new Set([...people,...b.asks].map(a=>`${a.e.id}/${a.l.id}`))];
        const line={kind:'line' as const,id:siblings[0]};
        // The details stand beside the week; opening the rule itself would leave it.
        if(!first)desk.open('people_per_session');else if(canOpenDetails(line))openDetails(line,{siblings});else desk.open(first.e.id,first.l.id);});return x;};
    const box=el('div',{class:'wr-week-grid',role:'group','aria-label':'Week'},el('div',{class:'wr-week-head'},el('span',{}),...order.map(d=>el('span',{},WEEKDAYS[d].slice(0,3)))),
      any?el('div',{class:'wr-week-any'},el('span',{},'Any time'),...order.map(d=>el('div',{},...byDay.get(d)!.filter(b=>!b.timed).map(b=>block(b))))):'',
      el('div',{class:'wr-week-body'},el('div',{class:'wr-week-hours','aria-hidden':'true'},...Array.from({length:Math.floor(hours/2)},(_,i)=>{const h=el('span',{},clock((from+1+i*2)*60));h.style.setProperty('--from',String((1+i*2)/hours));return h;})),
        ...order.map(d=>el('div',{class:'wr-week-day','aria-label':WEEKDAYS[d],role:'group'},...lanes(byDay.get(d)!.filter(b=>b.timed)).map(x=>block(x.b,x.lane,x.of))))));
    box.style.setProperty('--hours',String(hours));if([...byDay.values()].some(b=>b.some(x=>forAll(x).length>1)))box.append(el('p',{class:'wr-hint'},'Where a duty shows more than one number, the rota check decides which one holds.'));return box;
  }
  function beside(reached:WeekRow[]):HTMLElement{
    const list=desk.list(),live=new Map(reached.map(x=>[x.e.id,x.lines])),name=week.lens==='clinic'?labelOf(clinics.find(c=>c.id===week.clinic)):personName(week.person);
    const groups=list.groups(reached.map(x=>({e:x.e,lines:x.lines.map((line,n)=>({line,n})),hit:false})));
    const older=week.lens==='person'?(list.kept?.()||[]).filter(p=>olderDays(p.id).size):[];
    const oldSection=older.length?el('section',{},el('h3',{},'Older rules'),...older.map(p=>{const days=olderDays(p.id),on=daysLabel(days),title=String(p.name||p.definition?.name||'Older rule'),b=el('button',{type:'button',class:'wr-item','aria-label':[title,on,plural(days.size,'day')].filter(Boolean).join(', ')},ruleIcon(String(p.id)),el('span',{class:'wr-item-name'},el('bdi',{},title),on?el('small',{class:'wr-week-on'},on):''),el('span',{class:'wr-item-count'},String(days.size)));b.addEventListener('click',()=>list.openKept(p));return b;})):'';
    return el('section',{class:'wr-week-side','aria-label':`Rules that reach ${name}`},el('h2',{},'Rules that reach ',el('bdi',{},name)),list.totalChanges()?el('p',{class:'wr-hint'},'As in force, without changes not proposed yet.'):'',week.lens==='person'?el('p',{class:'wr-hint'},`Week of ${formatDate(first)}`):'',week.lens==='person'&&unsettled?el('p',{class:'notice warning',role:'note'},unsettled):'',...(groups.length?groups.map(g=>el('section',{},g.name?el('h3',{},g.name):'',...g.rows.map(x=>{const n=live.get(x.e.id)!.length,on=onDays(live.get(x.e.id)!),b=el('button',{type:'button',class:'wr-item','aria-label':[x.e.name,on,plural(n,'line')].filter(Boolean).join(', ')},ruleIcon(x.e.id),el('span',{class:'wr-item-name'},el('bdi',{},x.e.name),on?el('small',{class:'wr-week-on'},on):''),el('span',{class:'wr-item-count'},String(n)));b.addEventListener('click',()=>{const rule={kind:'rule' as const,id:x.e.id};if(canOpenDetails(rule))openDetails(rule,{siblings:groups.flatMap(g=>g.rows.map(r=>r.e.id))});else desk.open(x.e.id);});return b;}))):older.length?[]:[emptyLine(week.lens==='person'&&!holding?'Finding the rules…':'No rule shown reaches here')]),oldSection);
  }
  draw();return root;
}
