/** One person, one day: which numbers hold, large; what they replaced and what never has an effect, small and struck out.
 *  The server says which is which (packages/domain/person_day.py); this only groups and draws its answer. */
import {badge,button,el,emptyLine,icon,plural,popover,rankColour} from './dom.js';
import {coveredBy} from './terms.js';
import {conditionsText,RULE_FIELDS,scopeAsConditions,SESSION_FIELDS} from './conditions.js';
import type {Condition,Conditions} from './generated.js';
import type {Row} from './types.js';
import {daysWords,openRulesWords,limitPill,partExceptionWords,ruleLimits,ruleSentence,whoShort} from './rule_view.js';
import {lastIncludedDate,shortRange} from './date_picker.js';

export type DayLine={policy_id:string;name:string;line_id:string|null;line:number|null;rule:Row;scope:Row;severity:string;strength?:string|null;
  state:'holds'|'replaced'|'no_effect';behind:string[];group:string;until?:string;exception?:{id:string;starts_on:string;ends_on:string;whole:boolean}};
export type NeedLine={policy_id:string;line_id:string|null;side:'min'|'max';value:number;who:Row[]};
export type DayNeed={assignment_type_id:string;service_ids:string[];location_id:string;min:number|null;max:number|null;
  groups:{who:Row[];min:number|null;max:number|null}[];lines:NeedLine[];impossible:boolean};
export type DayView={lines:DayLine[];sessions:DayNeed[];/** Rules with a line the server could not settle: what stands here of them surely holds, but may not be all. */incomplete?:{policy_id:string;name:string}[]};
type Name=(kind:string,id:string)=>string;
type Node=Condition|Conditions;
/** Equal numbers of the same people as one: where they hold, and the lines behind them. */
export type Shown={text:string;where:string;/** Of a covered number: the limit that is always reached first, "at most 2". */by?:string;/** The clinics behind "each of 7 clinics". */names?:string[];/** The whole of a place that is only said "in part". */whole?:string;who:string;/** 'own', 'all', 'group' or the rank's own tint. */tone:string;lines:DayLine[]};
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
/** A tree as the conditions that all have to hold: what "and" groups reads the same ungrouped; an "or" stays one. */
const allOf=(tree:Conditions|null):Node[]=>!tree?[]:tree.match==='any'&&tree.conditions.length>1?[tree]:tree.conditions.flatMap(c=>'conditions' in c&&c.count!=='each'?allOf(c):[c]);
const leaves=(c:Node):Condition[]=>'conditions' in c?c.conditions.flatMap(leaves):[c];
const ofPlace=(c:Node)=>leaves(c).some(x=>SESSION_FIELDS.includes(x.field)),ofPerson=(c:Node)=>leaves(c).some(x=>!SESSION_FIELDS.includes(x.field));
/** A tag's name stands for the clinics it holds, so it is not one of them. */
const isTag=(label:string)=>label.startsWith('#');
const KINDS:Record<string,string>={location_ids:'locations',assignment_type_ids:'assignment_types',service_ids:'services'};
/** Where and when a number holds, shortest first: "Mon–Fri", "Main site", "08:00–12:00"; nothing for everywhere, always.
 *  A place these few words cannot say is "in part", with the whole of it in `whole`: never taken for everywhere. */
function whereOf(l:DayLine,name:Name):{when:string;clinics:string[];/** Counted for each of the clinics, not for all of them together. */each:boolean;rest:string;whole:string}{
  const scope=l.scope,days=scope.weekdays as number[]|undefined,from=scope.start_time||'00:00',to=scope.end_time||'24:00';
  const found:Record<string,string[]>={},more:string[]=[],full:Node[]=[],inFull=(c:Node,word:string)=>{full.push(c);if(!more.includes(word))more.push(word);};
  let each=false;
  for(const c of allOf(scopeAsConditions(scope)).filter(ofPlace)){
    if('conditions' in c){inFull(c,'in part');continue;}
    const kind=KINDS[c.field],one=typeof c.value==='string'?[c.value]:null,op=one&&c.op==='is'?'any':one&&c.op==='is_not'?'none':c.value!=null?'':c.op||'any';
    const values=one||c.values||[],names=kind?values.map(v=>name(kind,v)):[],separate=c.count==='each'&&values.length>1;
    if(c.field==='date'||c.field==='date_set_ids'&&op==='any')inFull(c,'on set dates');
    else if(names.length&&op==='any'&&!found[c.field]&&(!separate||c.field==='service_ids'&&!names.some(isTag))){found[c.field]=values;each||=separate;}
    else if(names.length&&op==='none'&&!separate)more.push('not '+few(names));
    else inFull(c,'in part');
  }
  // A quota can count some duty types only, whatever its line's place.
  if(!found.assignment_type_ids&&l.rule.assignment_type_ids?.length)found.assignment_type_ids=l.rule.assignment_type_ids;
  const names=(field:string)=>(found[field]||[]).map(id=>name(KINDS[field],id));
  return {when:[days&&days.length<7?daysWords(days,true):'',from!=='00:00'||to!=='24:00'?`${from}–${to}`:''].filter(Boolean).join(', '),
    clinics:names('service_ids'),each,rest:[few(names('location_ids')),few(names('assignment_type_ids')),...more].filter(Boolean).join(', '),
    whole:full.length?conditionsText({match:'all',conditions:full},(field,v)=>{const kind=RULE_FIELDS.find(f=>f.key===field)?.kind;return kind?name(kind,v):v;}):''};
}
const few=(names:string[])=>names.length>2?`${names[0]} +${names.length-1}`:names.join(', ');
const night=(until?:string)=>until?`until ${new Intl.DateTimeFormat('en-GB',{weekday:'short',hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).format(new Date(until.slice(0,19))).replace(',','')}`:'';
function whoOf(scope:Row,person:string,name:Name):{who:string;tone:string}{
  if(one(scope,'person_ids','person_id').join()===person)return {who:'Own line',tone:'own'};
  const people=allOf(scopeAsConditions(scope)).filter(ofPerson),who=whoShort({conditions:{match:'all',conditions:people}} as unknown as Row,name).replace(/^\(([^()]*)\)$/,'$1'),ranks=one(scope,'category_ids','category_id');
  return {who,tone:who==='Everyone'?'all':ranks.length===1&&who===name('categories',ranks[0])?'duty-'+rankColour(ranks[0]):'group'};
}
/** Lines that say the same of the same people as one. `places`: also when they differ in one clinic, "each of 7 clinics". */
function shown(lines:DayLine[],person:string,name:Name,places:boolean,by?:(l:DayLine)=>string):Shown[]{
  const all=new Map<string,Shown&{clinics:string[];rest:string}>();
  for(const l of lines){
    const w=whereOf(l,name),{who,tone}=whoOf(l.scope,person,name),text=numberOf(l),single=w.each||w.clinics.length===1&&!isTag(w.clinics[0]);
    const rest=[w.when,night(l.until),w.rest,single?'':few(w.clinics)].filter(Boolean).join(' · ');
    const cover=by?.(l),exception=l.exception?.id||'',key=JSON.stringify(places?[text,who,rest,w.whole,single,cover,exception]:[text,who,exception]),had=all.get(key);
    if(had){had.lines.push(l);if(single)had.clinics.push(...w.clinics);}
    else all.set(key,{text,who,tone,lines:[l],where:'',...(cover?{by:cover}:{}),...(places&&w.whole?{whole:w.whole}:{}),clinics:single?[...w.clinics]:[],rest});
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
  const active=holds.filter(s=>!s.lines.every(l=>l.exception?.whole));
  if(!active.length)return holds;
  const strictest=(of:Shown[])=>{
    const sides=of.map(s=>ruleLimits(s.lines[0].rule)),max=Math.min(...sides.map(l=>l?.max??Infinity)),min=Math.max(...sides.map(l=>l?.min??-Infinity));
    return of.filter((_,i)=>sides[i]?.max===max||sides[i]?.min===min||sides[i]?.target!=null);
  };
  const most=new Set([...strictest(active),...strictest(active.filter(s=>!s.where))]);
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
  if(l.rule.kind==='balance_goal'){
    const metric=String(l.rule.metric||'duties').replace(/_/g,' ');
    return `${l.name} · ${metric}, by days available`;
  }
  const w=whereOf(l,name),said=ruleSentence(l.rule,{scope:l.scope} as unknown as Row,name).split('. ')[0].replace(/\.$/,'');
  const place=[w.clinics.length&&!said.includes(w.clinics[0])?few(w.clinics):'',...w.rest.split(', ').filter(x=>!said.includes(x.split(' +')[0])),said.includes(w.when)?'':w.when];
  return [said,...place,night(l.until)].filter(Boolean).join(' · ');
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
    return {title,unit,mandatory:holds.some(l=>l.severity==='mandatory'),holds:drawn,most,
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
/** Ranks that together need more than the session holds: it can be met only by people who hold more than one of them. */
export function needBoth(n:DayNeed):string{
  const needs=n.groups.filter(g=>g.min).map(g=>g.min!),over=n.max==null||n.impossible?0:needs.reduce((sum,min)=>sum+min,0)-n.max;
  return over<=0||needs.length<2?'':needs.length>2?'only if some count for several':`only if ${over} ${over===1?'counts':'count'} for both`;
}

export type DayOptions={person:string;name:Name;open:(ruleId:string,lineId:string|null)=>void;/** What a finding is about: its line (by id or position), or only its rule and which side of a limit was broken. */marked?:Marked;/** The rule open beside it: what it limits comes first. */first?:string;/** Leaves out the people each session needs, where another part of the page tells that. */noSessions?:boolean};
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
  const marked=!!hit&&s.lines.includes(hit),exception=s.lines.find(l=>l.exception)?.exception,days=exception&&shortRange(exception.starts_on,lastIncludedDate(exception.ends_on)),lifted=!!exception?.whole;
  const tip=s.whole||s.names?.join(', '),from=[s.where,s.whole,s.who,s.by&&coveredBy(s.by).replace(/^C/,'c')].filter(Boolean).join(', ');
  const exceptionWords=exception?(lifted?`Approved exception ${days}`:partExceptionWords(days!)):'';
  const node=el('button',{type:'button',class:`pd-${struck||lifted?'old':'num'}${marked?' pd-marked':''}`,'aria-label':`${s.text}, ${from}${exceptionWords?`, ${exceptionWords}`:''}${marked?', this finding':''}`,...(tip?{'data-tip':tip}:{})},
    struck||lifted?el('s',{},s.text):el('b',{},s.text),
    el('span',{class:'pd-from'},s.where?el('span',{},s.where):'',el('span',{class:`pd-who ${s.tone}`},s.who),sayBy&&s.by?el('span',{},coveredBy(s.by).replace(/^Covered /,'')):''),
    exceptionWords?badge(exceptionWords,'info'):marked?badge('This finding','warn'):'');
  press(node,s.lines.map(l=>({...l,label:()=>{const w=whereOf(l,o.name);return [s.text,...w.clinics,w.rest,w.whole,w.when].filter(Boolean).join(' · ');}})),o);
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
  const small=(label:(by:string)=>string,items:Shown[]):HTMLElement[]=>{
    if(!items.length)return [];
    const same=items[0].by&&items.every(s=>s.by===items[0].by)?items[0].by:'';
    return [el('div',{class:'pd-small'},el('em',{},label(same)),...items.map(s=>numberEl(s,o,true,hit,!same)))];};
  const idle=[...t.replaced,...t.idle],unused=[...small(()=>'Replaced',t.replaced),...small(coveredBy,t.idle)],about=(s:Shown)=>mine.some(l=>s.lines.includes(l));
  const words=t.words.map(text=>{const own=lines.filter(l=>wordsOf(l,o.name)===text),marked=!!hit&&own.includes(hit);
    const node=el('button',{type:'button',class:'pd-words'+(marked?' pd-marked':'')},text);press(node,own.slice(0,1).map(l=>({...l,label:()=>text})),o);return node;});
  // What a finding is about is never behind a press.
  const large=t.holds.filter(s=>t.most.includes(s)||about(s)),others=t.holds.filter(s=>!large.includes(s)),numbers=t.holds.map(s=>numberEl(s,o,false,hit));
  const more=others.length?opens([`+${others.length} also hold`,stricterBehind(large,others)].filter(Boolean).join(', '),numbers.filter((_,i)=>others.includes(t.holds[i]))):'';
  const fairShare=t.title==='Fair share'&&t.words.length===1,heading=fairShare?t.words[0]:(t.unit?`${t.title} · ${t.unit}`:t.title);
  return el('section',{class:'pd-topic'+(t.words.length?' pd-plain':'')},el('h3',{},heading,mine.length>1?el('span',{class:'pd-this'},badge('This finding','warn')):''),
    el('div',{},el('div',{class:'pd-nums'},...numbers,more,...(fairShare?[]:words.slice(0,2)),fairShare?'':words.length>2?el('span',{class:'muted'},`+${words.length-2}`):'',
      !t.holds.length&&!words.length?el('span',{class:'muted'},'No limit'):'',idle.length?opens(`${idle.length} not used`,unused,idle.some(about),'pd-unused'):''),...unused),
    '');
}
function needEl(n:DayNeed|null,o:DayOptions):HTMLElement|string{
  if(!n)return '';
  const text=needText(n,o.name),both=needBoth(n);if(!text)return el('span',{class:'muted'},'No rule');
  const node=el('button',{type:'button',class:'pd-need'+(n.impossible?' pd-impossible':''),'aria-label':n.impossible?`${text}. Cannot be met`:[text,both].filter(Boolean).join(', ')},el('span',{},text,both?el('small',{class:'pd-both'},both):''));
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
  const about=(t:Topic)=>[...t.holds,...t.replaced,...t.idle].some(s=>s.lines.some(l=>l.policy_id===o.first))||t.words.length>0&&view.lines.some(l=>l.policy_id===o.first&&l.name===t.title);
  const topics=dayTopics(view.lines,o.person,o.name).sort((a,b)=>o.first?Number(about(b))-Number(about(a)):0),sessions=o.noSessions?null:sessionsEl(view.sessions,o);
  const linesOf=(t:Topic)=>t.words.length?view.lines.filter(l=>l.state==='holds'&&l.name===t.title&&!ruleLimits(l.rule)):[];
  const hits=markedLines(view.lines,o.marked);
  // A rota is checked against the rules it began with, so its finding can be about one that has changed since.
  const gone=o.marked&&!hits.length?el('p',{class:'pd-gone'},badge('This finding','warn'),' Its rule does not apply here as it stands now. ',button('Open rule',()=>o.open(o.marked!.ruleId,o.marked!.lineId??null),'link-button')):'';
  const open=openRulesWords((view.incomplete||[]).map(r=>r.name));
  const groups=[true,false].map(mandatory=>({mandatory,topics:topics.filter(t=>t.mandatory===mandatory)})).filter(g=>g.topics.length);
  const sections=groups.map(g=>el('section',{class:'pd-severity'},el('h2',{},g.mandatory?'Mandatory':'Advisory'),...g.topics.map(t=>topicEl(t,linesOf(t),o,hits))));
  return el('div',{class:'person-day'},open?el('p',{class:'notice warning',role:'note'},open):'',gone,...sections,topics.length||open?'':emptyLine('No rule limits this person on this day.'),sessions);
}
