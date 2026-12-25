/** One person, one day: which numbers hold, large; what they replaced and what never has an effect, small and struck out.
 *  The server says which is which (packages/domain/person_day.py); this only groups and draws its answer. */
import {badge,button,el,emptyLine,icon,plural,popover,rankColour} from './dom.js';
import {TERMS} from './terms.js';
import type {Row} from './types.js';
import {daysWords,openRulesWords,limitPill,ruleLimits,ruleSentence,whoShort} from './rule_view.js';

export type DayLine={policy_id:string;name:string;line_id:string|null;line:number|null;rule:Row;scope:Row;severity:string;strength?:string|null;
  state:'holds'|'replaced'|'no_effect';behind:string[];group:string;until?:string};
export type NeedLine={policy_id:string;line_id:string|null;side:'min'|'max';value:number;who:Row[]};
export type DayNeed={assignment_type_id:string;service_ids:string[];location_id:string;min:number|null;max:number|null;
  groups:{who:Row[];min:number|null;max:number|null}[];lines:NeedLine[];impossible:boolean};
export type DayView={lines:DayLine[];sessions:DayNeed[];/** Rules with a line the server could not settle: what stands here of them surely holds, but may not be all. */incomplete?:{policy_id:string;name:string}[]};
type Name=(kind:string,id:string)=>string;
/** Equal numbers of the same people as one: where they hold, and the lines behind them. */
export type Shown={text:string;where:string;/** Of a covered number: the limit that is always reached first, "at most 2". */by?:string;/** The clinics behind "each of 7 clinics". */names?:string[];who:string;/** 'own', 'all', 'group' or the rank's own tint. */tone:string;lines:DayLine[]};
export type Topic={title:string;/** What a period's numbers count: "duties", "hours". */unit:string;mandatory:boolean;holds:Shown[];/** Of `holds`, what limits the person most: drawn large. */most:Shown[];replaced:Shown[];idle:Shown[];words:string[]};

const one=(scope:Row,many:string,single:string):string[]=>scope[many]?.length?scope[many]:scope[single]?[scope[single]]:[];
/** What a number is about, in the person's words, and what it counts. A rule that is not a limit keeps its own name. */
function titleOf(l:DayLine):[title:string,unit:string]{
  const r=l.rule,hours=r.kind==='max_hours'||['scheduled_hours','reserved_hours'].includes(String(r.metric)),of=(when:string):[string,string]=>[when,hours?'hours':'duties'];
  if(r.kind==='min_rest')return ['Rest',''];
  if(r.kind==='max_consecutive_days')return ['Days in a row',''];
  if(r.kind==='max_duties'||r.kind==='max_hours')return of(r.window==='day'?'This day':r.window==='rolling'?`In any ${r.window_days} days`:'This week');
  if(r.kind==='block_quota'&&(hours||r.metric==='duties')&&['calendar_week','calendar_month'].includes(String(r.window_alignment)))return of(r.window_alignment==='calendar_week'?'This week':'This month');
  return [l.name,''];
}
const UNIT_IN_TITLE=new Set(['max_duties','max_consecutive_days']);
/** `only`: just that side of a limit with both. */
function numberOf(l:DayLine,only?:'min'|'max'):string{
  const all=ruleLimits(l.rule),limits=all&&only?{...all,min:null,max:null,target:null,[only]:all[only]}:all;
  return limits?limitPill([UNIT_IN_TITLE.has(l.rule.kind)||l.rule.metric==='duties'?{...limits,unit:''}:limits]):'';
}
/** Where and when a number holds, shortest first: "Mon–Fri", "Main site", "08:00–12:00"; '' for everywhere, always. */
function whereOf(l:DayLine,name:Name):{when:string;clinics:string[];rest:string}{
  const scope=l.scope,days=scope.weekdays as number[]|undefined,from=scope.start_time||'00:00',to=scope.end_time||'24:00';
  const kinds:Record<string,string>={location_ids:'locations',assignment_type_ids:'assignment_types',service_ids:'services'},found:Record<string,string[]>={location_ids:one(scope,'','location_id'),
    assignment_type_ids:one(scope,'','assignment_type_id'),service_ids:one(scope,'service_ids','service_id')},more:string[]=[];
  for(const c of (scope.conditions?.conditions||[]) as Row[]){
    if(kinds[c.field]&&(c.op||'any')==='any'&&c.values?.length&&!found[c.field].length)found[c.field]=c.values;
    else if(kinds[c.field]&&c.values?.length)more.push('not '+c.values.map((v:string)=>name(kinds[c.field],v)).join(', '));
    else if(c.field==='date'||c.field==='date_set_ids')more.push('on set dates');
  }
  // A quota can count some duty types only, whatever its line's place.
  if(!found.assignment_type_ids.length)found.assignment_type_ids=l.rule.assignment_type_ids||[];
  const names=(field:string)=>few(found[field].map(id=>name(kinds[field],id)));
  return {when:[days&&days.length<7?daysWords(days,true):'',from!=='00:00'||to!=='24:00'?`${from}–${to}`:''].filter(Boolean).join(', '),
    clinics:found.service_ids.map(id=>name('services',id)),rest:[names('location_ids'),names('assignment_type_ids'),...more].filter(Boolean).join(', ')};
}
const few=(names:string[])=>names.length>2?`${names[0]} +${names.length-1}`:names.join(', ');
const night=(until?:string)=>until?`until ${new Intl.DateTimeFormat('en-GB',{weekday:'short',hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).format(new Date(until.slice(0,19))).replace(',','')}`:'';
function whoOf(scope:Row,person:string,name:Name):{who:string;tone:string}{
  if(one(scope,'person_ids','person_id').join()===person)return {who:'Own line',tone:'own'};
  const who=whoShort(scope,name).replace(/^\(([^()]*)\)$/,'$1'),ranks=one(scope,'category_ids','category_id');
  return {who,tone:who==='Everyone'?'all':ranks.length===1&&who===name('categories',ranks[0])?'duty-'+rankColour(ranks[0]):'group'};
}
/** Lines that say the same of the same people as one. `places`: also when they differ in one clinic, "each of 7 clinics". */
function shown(lines:DayLine[],person:string,name:Name,places:boolean,by?:(l:DayLine)=>string):Shown[]{
  const all=new Map<string,Shown&{clinics:string[];rest:string}>();
  for(const l of lines){
    const w=whereOf(l,name),{who,tone}=whoOf(l.scope,person,name),text=numberOf(l),single=w.clinics.length===1;
    const rest=[w.when,night(l.until),w.rest,single?'':few(w.clinics)].filter(Boolean).join(' · ');
    const cover=by?.(l),key=JSON.stringify(places?[text,who,rest,single,cover]:[text,who]),had=all.get(key);
    if(had){had.lines.push(l);if(single)had.clinics.push(w.clinics[0]);}
    else all.set(key,{text,who,tone,lines:[l],where:'',...(cover?{by:cover}:{}),clinics:single?[w.clinics[0]]:[],rest});
  }
  return [...all.values()].map(({clinics,rest,...s})=>{
    const names=[...new Set(clinics)].sort((a,b)=>a.localeCompare(b,undefined,{numeric:true})),many=places&&names.length>1;
    return {...s,where:places?[many?`each of ${names.length} clinics`:names[0]||'',rest].filter(Boolean).join(' · '):'',...(many?{names}:{})};
  });
}
const size=(s:Shown)=>{const l=ruleLimits(s.lines[0].rule);return l?.max??l?.min??l?.target??0;};
/** What limits a person most in one row: the strictest number on each side, and the strictest of those that count everything.
 *  Numbers of different places cannot replace one another, so the others still hold; they only stand behind "+N also hold". */
function foremost(holds:Shown[]):Shown[]{
  const strictest=(of:Shown[])=>{
    const sides=of.map(s=>ruleLimits(s.lines[0].rule)),max=Math.min(...sides.map(l=>l?.max??Infinity)),min=Math.max(...sides.map(l=>l?.min??-Infinity));
    return of.filter((_,i)=>sides[i]?.max===max||sides[i]?.min===min||sides[i]?.target!=null);
  };
  const most=new Set([...strictest(holds),...strictest(holds.filter(s=>!s.where))]);
  return holds.filter(s=>most.has(s));
}
/** What the numbers behind the press allow less than one drawn large: "from ≤ 4", "up to ≥ 2"; '' when they do not. */
export function stricterBehind(large:Shown[],others:Shown[]):string{
  const said=(side:'min'|'max',word:string)=>{
    const less=(a:number,b:number)=>side==='max'?a<b:a>b,of=(s:Shown)=>ruleLimits(s.lines[0].rule)?.[side]??null;
    const strictest=others.filter(s=>of(s)!=null).sort((a,b)=>less(of(a)!,of(b)!)?-1:1)[0];
    return strictest&&large.some(s=>of(s)!=null&&less(of(strictest)!,of(s)!))?`${word} ${numberOf(strictest.lines[0],side)}`:'';
  };
  return [said('max','from'),said('min','up to')].filter(Boolean).join(', ');
}
/** A rule without a number: the first sentence of what it asks, and where, when that sentence does not say it. */
function wordsOf(l:DayLine,name:Name):string{
  const w=whereOf(l,name),place=l.rule.kind==='allocation_preference'?[few(w.clinics),w.rest,w.when]:[];
  return [ruleSentence(l.rule,{scope:l.scope} as unknown as Row,name).split('. ')[0].replace(/\.$/,''),...place,night(l.until)].filter(Boolean).join(' · ');
}
/** "≤ 2" and "≥ 20 h" in words. */
const inWords=(number:string)=>number.replace(/^≤ /,'at most ').replace(/^≥ /,'at least ');
/** One topic for each thing the server says the numbers count, the ones with a number first. */
export function dayTopics(lines:DayLine[],person:string,name:Name):Topic[]{
  const byId=new Map(lines.map(l=>[l.line_id,l])),coverOf=(l:DayLine)=>[...new Set(l.behind.map(id=>byId.get(id)).filter((x):x is DayLine=>!!x).map(x=>inWords(numberOf(x))))].join(' and ');
  const groups=new Map<string,DayLine[]>();
  for(const l of lines){const key=numberOf(l)?l.group||l.policy_id:l.policy_id;(groups.get(key)||groups.set(key,[]).get(key)!).push(l);}
  const topics=[...groups.values()].map((all):Topic=>{
    const of=(state:DayLine['state'])=>all.filter(l=>l.state===state),holds=of('holds'),numbered=!!numberOf(all[0]);
    const order=(a:Shown,b:Shown)=>size(a)-size(b)||Number(!a.where)-Number(!b.where);
    const drawn=numbered?shown(holds,person,name,true).sort(order):[],most=foremost(drawn);
    if(drawn.some(s=>s.where))for(const s of drawn)s.where||='In all';
    const [title,unit]=titleOf(all[0]);
    return {title,unit,mandatory:(holds[0]||all[0]).severity==='mandatory',holds:drawn,most,
      replaced:numbered?shown(of('replaced'),person,name,false).sort(order):[],idle:numbered?shown(of('no_effect'),person,name,true,coverOf).sort(order):[],
      words:numbered?[]:[...new Set(holds.map(l=>wordsOf(l,name)))]};
  }).filter(t=>t.holds.length||t.words.length||t.replaced.length);
  // How much work first, then what lies between duties, then what is only preferred.
  const place=(t:Topic)=>!t.holds.length?4:t.unit?0:t.title==='Rest'?1:t.title==='Days in a row'?2:3;
  return topics.sort((a,b)=>Number(b.mandatory)-Number(a.mandatory)||place(a)-place(b));
}

export type NeedRow={clinics:string[];cells:(DayNeed|null)[]};
/** The sessions as clinics by duty type; clinics that need the same share a row. A duty type of one clinic only stands apart. */
export function dayNeeds(sessions:DayNeed[],name:Name):{types:string[];rows:NeedRow[];others:DayNeed[]}{
  const clinic=(n:DayNeed)=>n.service_ids.map(id=>name('services',id)).join(' + ')||name('locations',n.location_id);
  const at=new Map<string,Set<string>>();for(const n of sessions)(at.get(n.assignment_type_id)||at.set(n.assignment_type_id,new Set()).get(n.assignment_type_id)!).add(clinic(n));
  const types=[...at].filter(([,c])=>c.size>1).map(([t])=>t),rows=new Map<string,NeedRow>();
  const inTable=sessions.filter(n=>types.includes(n.assignment_type_id));
  for(const c of [...new Set(inTable.map(clinic))].sort((a,b)=>a.localeCompare(b,undefined,{numeric:true}))){
    const cells=types.map(t=>inTable.find(n=>n.assignment_type_id===t&&clinic(n)===c)||null),key=JSON.stringify(cells.map(n=>n&&[n.min,n.max,n.groups,n.impossible]));
    const had=rows.get(key);if(had)had.clinics.push(c);else rows.set(key,{clinics:[c],cells});
  }
  return {types,rows:[...rows.values()],others:sessions.filter(n=>!types.includes(n.assignment_type_id))};
}
const rankWords=(who:Row[],name:Name)=>whoShort({conditions:{match:'all',conditions:who}} as unknown as Row,name);
/** "1–2", "≥ 2", "2 Resident + 2 Consultant, at most 3"; a need of a rank always stands in the cell. */
export function needText(n:DayNeed,name:Name):string{
  const groups=n.groups.filter(g=>g.min!=null),ranks=groups.map(g=>`${g.min} ${rankWords(g.who,name)}`).join(' + ');
  // The ranks together are what the session needs as soon as they are more than everyone's own number.
  if(n.impossible||groups.reduce((sum,g)=>sum+g.min!,0)>(n.min??0))return [ranks||String(n.min),n.max!=null?`at most ${n.max}`:''].filter(Boolean).join(', ');
  const total=n.min!=null&&n.max!=null?(n.min===n.max?String(n.min):`${n.min}–${n.max}`):n.min!=null?`≥ ${n.min}`:n.max!=null?`≤ ${n.max}`:'';
  return [total,ranks].filter(Boolean).join(' · ');
}

export type DayOptions={person:string;name:Name;open:(ruleId:string,lineId:string|null)=>void;/** What a finding is about: its line (by id or position), or only its rule and which side of a limit was broken. */marked?:Marked};
export type Marked={ruleId:string;lineId?:string|null;line?:number|null;side?:'min'|'max'};
/** The lines a finding is about: the one it names, else those of its rule that hold on the side it broke. */
export const markedLines=(lines:DayLine[],m?:Marked):DayLine[]=>!m?[]:lines.filter(l=>l.policy_id===m.ruleId&&(m.lineId?l.line_id===m.lineId:m.line!=null?l.line===m.line:l.state==='holds'&&(!m.side||ruleLimits(l.rule)?.[m.side]!=null)));
/** One line opens at once; a number that stands for several asks which. */
function press(node:HTMLElement,lines:{policy_id:string;line_id:string|null;label:()=>string}[],o:DayOptions):void{
  node.addEventListener('click',()=>{
    if(lines.length===1)return o.open(lines[0].policy_id,lines[0].line_id);
    popover(node,(panel,close)=>panel.append(...lines.map(l=>button(l.label(),()=>{close();o.open(l.policy_id,l.line_id);},'ghost small'))),{label:'Which line'});
  });
}
function numberEl(s:Shown,o:DayOptions,struck:boolean,hit:DayLine|null,sayBy=false):HTMLElement{
  const marked=!!hit&&s.lines.includes(hit),from=[s.where,s.who,s.by&&`${TERMS.covered.toLowerCase()} by ${s.by}`].filter(Boolean).join(', ');
  const node=el('button',{type:'button',class:`pd-${struck?'old':'num'}${marked?' pd-marked':''}`,'aria-label':`${s.text}, ${from}${marked?', this finding':''}`,...(s.names?{'data-tip':s.names.join(', ')}:{})},
    struck?el('s',{},s.text):el('b',{},s.text),
    el('span',{class:'pd-from'},s.where?el('span',{},s.where):'',el('span',{class:`pd-who ${s.tone}`},s.who),sayBy&&s.by?el('span',{},`by ${s.by}`):''),
    marked?badge('This finding','warn'):'');
  press(node,s.lines.map(l=>({...l,label:()=>{const w=whereOf(l,o.name);return [s.text,...w.clinics,w.rest,w.when].filter(Boolean).join(' · ');}})),o);
  return node;
}
/** A press that opens what belongs to its row; it stays where it is, and its state is read out. */
function opens(label:string,nodes:HTMLElement[],open=false,kind=''):HTMLElement{
  const show=(on:boolean)=>{for(const n of nodes)n.hidden=!on;node.setAttribute('aria-expanded',String(on));};
  const node=el('button',{type:'button',class:`link-button pd-opens ${kind}`.trim()},label,icon('chevronRight'));
  node.addEventListener('click',()=>show(node.getAttribute('aria-expanded')!=='true'));show(open);
  return node;
}
function topicEl(t:Topic,lines:DayLine[],o:DayOptions,hits:DayLine[]):HTMLElement{
  // One line is outlined itself; of several that may be meant, only the row says so.
  const mine=hits.filter(l=>lines.includes(l)||[...t.holds,...t.replaced,...t.idle].some(s=>s.lines.includes(l))),hit=mine.length===1?mine[0]:null;
  // One limit that covers them all is said once, beside the word.
  const small=(label:string,items:Shown[]):HTMLElement[]=>{
    if(!items.length)return [];
    const same=items[0].by&&items.every(s=>s.by===items[0].by)?` by ${items[0].by}`:'';
    return [el('div',{class:'pd-small'},el('em',{},label+same),...items.map(s=>numberEl(s,o,true,hit,!same)))];};
  const idle=[...t.replaced,...t.idle],unused=[...small('Replaced',t.replaced),...small(TERMS.covered,t.idle)],about=(s:Shown)=>mine.some(l=>s.lines.includes(l));
  const words=t.words.map(text=>{const own=lines.filter(l=>wordsOf(l,o.name)===text),marked=!!hit&&own.includes(hit);
    const node=el('button',{type:'button',class:'pd-words'+(marked?' pd-marked':'')},text);press(node,own.slice(0,1).map(l=>({...l,label:()=>text})),o);return node;});
  // What a finding is about is never behind a press.
  const large=t.holds.filter(s=>t.most.includes(s)||about(s)),others=t.holds.filter(s=>!large.includes(s)),numbers=t.holds.map(s=>numberEl(s,o,false,hit));
  const more=others.length?opens([`+${others.length} also hold`,stricterBehind(large,others)].filter(Boolean).join(', '),numbers.filter((_,i)=>others.includes(t.holds[i]))):'';
  return el('section',{class:'pd-topic'+(t.words.length?' pd-plain':'')},el('h3',{},t.title,t.unit?el('small',{},t.unit):'',mine.length>1?el('span',{class:'pd-this'},badge('This finding','warn')):''),
    el('div',{},el('div',{class:'pd-nums'},...numbers,more,...words.slice(0,2),words.length>2?el('span',{class:'muted'},`+${words.length-2}`):'',
      !t.holds.length&&!words.length?el('span',{class:'muted'},'No limit'):'',idle.length?opens(`${idle.length} not used`,unused,idle.some(about),'pd-unused'):''),...unused),
    badge(t.mandatory?'Mandatory':'Advisory','','rc-level',{'data-level':t.mandatory?'mandatory':'advisory'}));
}
function needEl(n:DayNeed|null,o:DayOptions):HTMLElement|string{
  if(!n)return '';
  const text=needText(n,o.name);if(!text)return el('span',{class:'muted'},'No rule');
  const node=el('button',{type:'button',class:'pd-need'+(n.impossible?' pd-impossible':''),'aria-label':n.impossible?`${text}. Cannot be met`:text},el('span',{},text));
  press(node,n.lines.map(l=>({...l,label:()=>`${l.side==='min'?'≥':'≤'} ${l.value}${l.who.length?' '+rankWords(l.who,o.name):''}`})),o);
  return node;
}
function sessionsEl(sessions:DayNeed[],o:DayOptions):HTMLElement|null{
  if(!sessions.some(n=>n.lines.length))return null;
  const {types,rows,others}=dayNeeds(sessions,o.name),wrong=sessions.filter(n=>n.impossible).length,lines=new Set(sessions.flatMap(n=>n.lines.map(l=>l.line_id||l.policy_id))).size;
  const clinics=(names:string[])=>names.length>3?`${names.length} clinics`:names.join(', ');
  return el('details',{class:'pd-sessions'},el('summary',{},el('span',{},'People in each session'),wrong?badge(`${wrong} cannot be met`,'err'):'',el('small',{class:'muted'},plural(lines,'line'))),
    rows.length?el('table',{},el('thead',{},el('tr',{},el('th',{},el('span',{class:'sr-only'},'Clinic')),...types.map(t=>el('th',{scope:'col'},o.name('assignment_types',t))))),
      el('tbody',{},...rows.map(r=>el('tr',{},el('th',{scope:'row',...(r.clinics.length>3?{'data-tip':r.clinics.join(', ')}:{})},clinics(r.clinics)),...r.cells.map(c=>el('td',{},needEl(c,o))))))):'',
    others.some(n=>n.lines.length)?el('p',{class:'pd-others'},...others.filter(n=>n.lines.length).map(n=>el('span',{},o.name('assignment_types',n.assignment_type_id)+' ',needEl(n,o)))):'');
}
/** The answer for one person and one day. With one rule, or none, it is as short as that. */
export function personDayView(view:DayView,o:DayOptions):HTMLElement{
  const topics=dayTopics(view.lines,o.person,o.name),sessions=sessionsEl(view.sessions,o);
  const linesOf=(t:Topic)=>t.words.length?view.lines.filter(l=>l.state==='holds'&&l.name===t.title&&!ruleLimits(l.rule)):[];
  const hits=markedLines(view.lines,o.marked);
  // A rota is checked against the rules it began with, so its finding can be about one that has changed since.
  const gone=o.marked&&!hits.length?el('p',{class:'pd-gone'},badge('This finding','warn'),' Its rule does not apply here as it stands now. ',button('Open rule',()=>o.open(o.marked!.ruleId,o.marked!.lineId??null),'link-button')):'';
  const open=openRulesWords((view.incomplete||[]).map(r=>r.name));
  return el('div',{class:'person-day'},open?el('p',{class:'notice warning',role:'note'},open):'',gone,...topics.map(t=>topicEl(t,linesOf(t),o,hits)),topics.length||open?'':emptyLine('No rule limits this person on this day.'),sessions);
}
