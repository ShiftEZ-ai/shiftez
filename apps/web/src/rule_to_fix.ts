/** Rules › To fix: what asks for a decision, as pictures. Issues that say the same about the same rule are one group (the
 *  same two limits at eleven clinics is one question, not eleven), drawn with the number blocks of the Rules list. The
 *  words, the fixes and who may use them stay with the page (rules_tree.ts); nothing here decides what a rule means. */
import {el,button,plural,type Child} from './dom.js';
import type {Fix,Issue} from './rule_catalogue.js';
import type {Ask} from './rule_glance.js';

export type FixSection='must'|'look'|'know';
export const FIX_SECTIONS:readonly {key:FixSection;label:string}[]=[
  {key:'must',label:'Must fix'},{key:'look',label:'Worth a look'},{key:'know',label:'Nothing to do, only to know'}];
/** Two limits that both hold, and a line for a group with nobody in it today, are how rules are meant to work. */
const KNOW=new Set(['both','nobody']);
export const fixSection=(kind:string,level:'must'|'could'):FixSection=>level==='must'?'must':KNOW.has(kind)?'know':'look';

/** One line of an issue as a block says it. `where` is apart: it is what the issues of a group may differ in. */
export type FixLine={asks:Ask[];who:string;where:string;when:string;lock:boolean};
export type FixGroup={key:string;kind:string;rule:string;section:FixSection;issues:Issue[];/** The first issue's lines. */lines:FixLine[];/** The places the group is about, each once. */places:string[]};
/** Kinds drawn as one row for every rule: names with a count, or bars. */
const ACROSS=new Set(['nobody','blocks','ended','ending','counting_ends']);

/** The groups, by section, each kind in the order given (`order`), the largest first. Every issue is in exactly one. */
export function fixGroups(issues:readonly Issue[],o:{kind:(x:Issue)=>string;level:(kind:string)=>'must'|'could';order:readonly string[];lines:(x:Issue)=>FixLine[]}):FixGroup[]{
  const groups=new Map<string,FixGroup>();
  for(const x of issues){
    const kind=o.kind(x),lines=o.lines(x),across=ACROSS.has(kind);
    const key=JSON.stringify(across?[kind]:kind==='impossible'?[kind,x.id]:[kind,x.catalogue_id,x.lines.length===lines.length,lines.map(l=>[l.asks.map(a=>[a.text,a.unit,a.pref]),l.who,l.when,l.lock])]);
    let g=groups.get(key);
    if(!g)groups.set(key,g={key,kind,rule:across?'':x.catalogue_id,section:fixSection(kind,o.level(kind)),issues:[],lines,places:[]});
    g.issues.push(x);
    const place=[...new Set(lines.map(l=>l.where).filter(Boolean))].join(', ');if(place&&!g.places.includes(place))g.places.push(place);
  }
  const at=(k:string)=>{const i=o.order.indexOf(k);return i<0?o.order.length:i;},rank=(s:FixSection)=>FIX_SECTIONS.findIndex(x=>x.key===s);
  return [...groups.values()].sort((a,b)=>rank(a.section)-rank(b.section)||at(a.kind)-at(b.kind)||b.issues.length-a.issues.length);
}

/** People the issues reach: "16 people", "1–16 people"; '' when the server did not say. */
export function peopleWords(issues:readonly Issue[]):string{
  const n=issues.map(x=>x.people).filter((x):x is number=>x!=null);if(!n.length||n.length<issues.length)return '';
  const lo=Math.min(...n),hi=Math.max(...n);return lo===hi?plural(hi,'person','people'):`${lo}–${plural(hi,'person','people')}`;
}
/** A bar as wide as its share of the track (app.css reads `--of`). */
const share=(cls:string,of:number,...inside:Child[]):HTMLElement=>{const b=el('span',{class:`tf-bar ${cls}`},...inside);b.style.setProperty('--of',String(Math.min(1,Math.max(0,of))));return b;};
const DOTS=24;
/** One square per place, so eleven looks like eleven; the words beside it carry the count. */
const dots=(n:number)=>el('span',{class:'tf-dots','aria-hidden':'true'},...Array.from({length:Math.min(n,DOTS)},()=>el('i',{})));

/** A line as a block. `tint`: 1 tight, 5 loose, 0 where the two cannot be compared; `idle`: it changes nothing today;
 *  `holds`: of two that both apply, the one whose number decides. */
function block(l:FixLine,tint:number,idle:boolean,holds:boolean):HTMLElement{
  const pref=l.asks.length>0&&l.asks.every(a=>a.pref===true),unit=l.asks.length===1?l.asks[0].unit.trim():'';
  return el('span',{class:'rg-step tf-block'+(pref?' is-pref':'')+(idle?' is-idle':'')+(l.lock?' is-lock':''),...(tint&&!idle&&!pref?{'data-tint':String(tint)}:{})},
    pref?el('small',{},'prefer'):'',el('b',{},l.asks.map(a=>a.text).join(' ')),unit?el('small',{},unit):'',el('span',{class:'rg-name'},[l.who||'everyone',l.when].filter(Boolean).join(' · ')),holds?el('small',{class:'tf-holds'},'holds'):'');
}
/** The tighter of two one-sided limits of one unit is dark. Anything else is flat: no order is claimed. */
export function tints(lines:readonly FixLine[]):number[]{
  const one=lines.map(l=>l.asks.length===1?l.asks[0]:null),units=new Set(one.map(a=>a?.unit));
  if(lines.length<2||units.size>1||one.some(a=>!a))return lines.map(()=>0);
  const most=one.every(a=>a!.lo===null&&a!.hi!==null),least=one.every(a=>a!.hi===null&&a!.lo!==null);if(!most&&!least)return lines.map(()=>0);
  const v=one.map(a=>most?a!.hi!:-a!.lo!),tight=Math.min(...v);return v.map(n=>n===tight?1:5);
}
/** The lines of the group that change nothing today, by the server's word only (never worked out here). */
const idleLines=(g:FixGroup):boolean[]=>{const x=g.issues[0],id=g.kind==='shadowed'||g.kind==='no_effect'?x.line_ids[0]:'';return g.lines.map((_,i)=>!!id&&x.line_ids[i]===id);};

/** At most n, needed m, and by how much they miss each other. Bars share one scale: a person is as wide in both. */
function missBars(x:Issue,o:Picture):HTMLElement{
  const need=Number(x.facts.need),limits=(x.facts.limits||[]) as {line_id:string;limit:number}[],limit=Math.min(...limits.map(l=>Number(l.limit)));
  if(!Number.isFinite(need)||!Number.isFinite(limit)||need<=limit)return el('p',{class:'tf-say'},o.says(x));
  const bar=(cls:string,n:number,words:string)=>share(cls,limit/need,el('b',{},String(n)),el('small',{},words));
  return el('div',{class:'tf-miss'},el('strong',{},o.place(x)),el('div',{class:'tf-track'},bar('is-limit',limit,'at most')),
    el('div',{class:'tf-track'},bar('is-need',need,x.facts.number==='target'?'wanted':'needed'),share('is-over',1-limit/need,el('small',{},`${need-limit} too many`))));
}
export type Picture={ruleName:(id:string)=>string;says:(x:Issue)=>string;place:(x:Issue)=>string;/** Who a line is about, for a chip. */who:(x:Issue)=>string};
/** What a group looks like. Its sentences are in the opened group, and in its accessible name. */
export function fixPicture(g:FixGroup,o:Picture):HTMLElement{
  if(g.kind==='impossible')return missBars(g.issues[0],o);
  if(g.kind==='blocks'){
    const by=new Map<string,number>();for(const x of g.issues)by.set(x.catalogue_id,(by.get(x.catalogue_id)||0)+Number(x.facts.count||0));
    const rows=[...by].sort((a,b)=>b[1]-a[1]),most=Math.max(1,...rows.map(r=>r[1]));
    return el('ul',{class:'tf-bars'},...rows.map(([id,n])=>el('li',{},el('span',{},o.ruleName(id)),el('span',{class:'tf-track','aria-hidden':'true'},share('is-bad',n/most)),el('b',{},String(n)))));
  }
  if(ACROSS.has(g.kind)){
    const by=new Map<string,number>();for(const x of g.issues){const w=o.who(x);by.set(w,(by.get(w)||0)+1);}
    const all=[...by].sort((a,b)=>b[1]-a[1]),shown=all.slice(0,8),rest=all.slice(8).reduce((n,x)=>n+x[1],0);
    return el('ul',{class:'tf-names'},...shown.map(([w,n])=>el('li',{},w,n>1?el('b',{},String(n)):'')),rest?el('li',{class:'muted'},`+${rest}`):'');
  }
  if(!g.lines.length)return el('p',{class:'tf-say'},o.says(g.issues[0]));
  const tint=tints(g.lines),idle=idleLines(g),n=g.issues.length,facts=[n>1?plural(g.places.length>1?g.places.length:n,g.places.length>1?'place':'time'):g.places[0]||'',peopleWords(g.issues)].filter(Boolean).join(' · ');
  return el('div',{class:'tf-pair'},...g.lines.map((l,i)=>block(l,tint[i],idle[i],g.kind==='both'&&tint[i]===1&&tint.includes(5))),facts?el('span',{class:'tf-where'},n>1?dots(g.places.length>1?g.places.length:n):'',el('span',{class:'muted'},facts)):'');
}
/** A choice the server offers for a number that cannot be met, as an ordinary fix of those lines. Null when a line is not
 *  there any more or does not hold the number the choice starts from: then the line is opened instead. */
export function choiceFix(f:Fix&{lines?:{line_id:string;number:string;from:number;to:number}[]},lineOf:(id:string)=>{numbers:Record<string,{value?:number|null}>}|undefined):Fix|null{
  if(!f.lines?.length)return null;
  const ops:Fix['ops']=[];
  for(const c of f.lines){const l=lineOf(c.line_id),was=l?.numbers[c.number];if(!l||!was||was.value!==c.from)return null;
    const same=ops.find(x=>x.line_id===c.line_id),numbers=(same?.numbers??JSON.parse(JSON.stringify(l.numbers))) as NonNullable<Fix['ops'][number]['numbers']>;
    numbers[c.number]={...numbers[c.number],value:c.to};if(!same)ops.push({line_id:c.line_id,numbers});}
  return {...f,ops};
}
export const choiceWords=(f:{kind:string;lines?:{from:number;to:number;line_id:string}[]}):string=>{const c=f.lines?.[0];
  return c?`${f.kind==='raise'?'Raise':'Lower'} ${c.from} → ${c.to}${f.lines!.length>1?` in ${f.lines!.length} lines`:''}`:'Change a number…';};

export type FixRow={title:string;tone:FixSection;about:string;picture:HTMLElement;actions:Child[];open:boolean;toggle:()=>void;items:()=>HTMLElement[];count:number;id:string};
/** One group: what is wrong, its picture, what one can do about all of it, and its single issues behind a button. */
export function fixRow(r:FixRow):HTMLElement{
  const region=`tf-${r.id}`,more=button(r.count>1?`${r.open?'Hide':'Show'} ${r.count}`:r.open?'Hide details':'Details',r.toggle,'',{class:'link-button tf-more','aria-expanded':String(r.open),'aria-controls':region,'aria-label':`${r.open?'Hide':'Show'} ${r.count>1?`the ${r.count} issues of`:'the details of'} ${r.title}: ${r.about}`,'data-key':region});
  return el('li',{class:'tf-group','data-kind-section':r.tone},el('div',{class:'tf-row'},el('div',{class:'tf-what'},el('strong',{},r.title),el('span',{class:'muted'},r.about),more),
    el('div',{class:'tf-picture'},r.picture),el('div',{class:'tf-acts'},...r.actions)),
    r.open?el('ul',{class:'tf-items',id:region},...r.items()):'');
}
