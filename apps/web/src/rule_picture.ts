/** A rule's lines as a picture, on its own page: a week grid where lines set numbers for one duty at one clinic, and lanes
 *  of number blocks for everything else. Places that say the same are drawn once. Every line is in one part of the
 *  picture, by what it says itself: which of several lines counts is never worked out here (whoWins says it, the check marks the rest). */
import {el,button,icon,plural,shownName,WEEKDAYS,weekOrder,type Child} from './dom.js';
import type {Ask} from './rule_glance.js';

/** `who`, `where`: in words, '' for everyone and everywhere. `at`: the one clinic and one duty it names, when it is just
 *  that. `days`: null for every day. `more`: it also says something no block can (a setting, a note of its own). */
export type PicLine={id:string;asks:Ask[];says:string;who:string;person:boolean;where:string;at:{place:string;duty:string}|null;days:number[]|null;hours:string;reach:number|null;
  lock:boolean;more:boolean;/** Changes nothing today, by the server's word: what covers it ("Covered by at most 4"), or ''. */idle:string;/** Cannot be met, by the server's word: what it says ("3 needed, at most 2"). */miss:string};
export type Grid={places:string[];days:number[];rows:{duty:string;cells:PicLine[][]}[];/** The same cells at each further place, by place. */twins:Map<string,PicLine[][][]>;also:Lane[];alsoTwins:PicLine[]};
export type Lane={who:string;person:boolean;reach:number|null;lines:PicLine[]};
export type Section={places:string[];lanes:Lane[];/** The same lines at the other places. */twins:Map<string,PicLine[]>};
export type RulePicture={grids:Grid[];sections:Section[];own:Lane[]};
/** Fewer than this many single sessions are quicker read as blocks than found in a grid. */
const GRID_FROM=6;

const askKey=(l:PicLine)=>l.asks.map(a=>[a.text,a.unit,a.pref]);
/** What a line says apart from its place: two places are the same when all their lines say the same. */
const sayKey=(l:PicLine)=>[askKey(l),l.who,l.days,l.hours,l.lock,l.more,l.idle,l.miss];
const group=<T,>(xs:readonly T[],key:(x:T)=>string):Map<string,T[]>=>{const m=new Map<string,T[]>();for(const x of xs){const k=key(x);m.set(k,[...(m.get(k)||[]),x]);}return m;};
const lanesOf=(lines:readonly PicLine[]):Lane[]=>[...group(lines,l=>JSON.stringify([l.who,l.person])).values()].map(ls=>{const known=ls.map(l=>l.reach).filter((n):n is number=>n!=null);
  return {who:ls[0].who,person:ls[0].person,reach:known.length?Math.max(...known):null,lines:ls};});

/** The parts of the picture. Every line is in exactly one of them, itself or as the twin of one drawn. */
export function pictureOf(lines:readonly PicLine[],order:readonly number[]):RulePicture{
  const single=(l:PicLine)=>!!l.at&&!l.who&&!l.hours&&l.asks.some(a=>a.lo!==null||a.hi!==null);
  const cells=lines.filter(single),gridded=cells.length>=GRID_FROM&&cells.some(l=>l.days)?cells:[],inGrid=new Set(gridded),places=new Set(gridded.map(l=>l.at!.place));
  // What a clinic of the grid also says, for a group or for all its duties, stands under its own grid.
  const under=lines.filter(l=>!inGrid.has(l)&&!l.person&&(l.at?places.has(l.at.place):places.has(l.where))),isUnder=new Set(under);
  const days=order.filter(d=>gridded.some(l=>(l.days||order).includes(d)));
  const one=[...group(gridded,l=>l.at!.place)].map(([place,ls])=>{
    const rows=[...group(ls,l=>l.at!.duty)].map(([duty,xs])=>({duty,cells:days.map(d=>xs.filter(l=>(l.days||order).includes(d)))})),also=under.filter(l=>(l.at?.place??l.where)===place);
    return {place,rows,also,key:JSON.stringify([rows.map(r=>[r.duty,r.cells.map(c=>c.map(askKey).concat(c.map(l=>[l.lock,l.more,l.idle,l.miss]as never)))]),also.map(l=>[sayKey(l),l.at?.duty])])};});
  const grids=[...group(one,g=>g.key).values()].map(gs=>({places:gs.map(g=>g.place),days,rows:gs[0].rows,twins:new Map(gs.slice(1).map(g=>[g.place,g.rows.map(r=>r.cells)])),
    // Under a grid its place is said above; the duty a line names is not.
    also:lanesOf(gs[0].also.map(l=>({...l,where:l.at?.duty||''}))),alsoTwins:gs.slice(1).flatMap(g=>g.also)}));
  const rest=lines.filter(l=>!inGrid.has(l)&&!isUnder.has(l)),shared=rest.filter(l=>!l.person);
  const byPlace=[...group(shared,l=>l.where)].map(([place,ls])=>({place,ls,key:place?JSON.stringify(ls.map(sayKey)):''}));
  // Everywhere first, by itself; then the places, those that say the same together.
  const sections=[...group(byPlace,p=>p.key).values()].map(ps=>({places:ps.map(p=>p.place),lanes:lanesOf(ps[0].ls),twins:new Map(ps.slice(1).map(p=>[p.place,p.ls]))}))
    .sort((a,b)=>Number(!!a.places[0])-Number(!!b.places[0]));
  return {grids,sections,own:lanesOf(rest.filter(l=>l.person))};
}

/** 1 tight to 6 loose among numbers of one unit that all say "at most" or all "at least"; 0 where nothing compares. */
export function shade(lines:readonly PicLine[]):Map<PicLine,number>{
  const out=new Map<PicLine,number>();
  for(const same of group(lines.filter(l=>l.asks.length===1&&!l.asks[0].pref&&!l.idle&&(l.asks[0].lo===null)!==(l.asks[0].hi===null)),l=>JSON.stringify([l.asks[0].unit,l.asks[0].lo===null])).values()){
    const tightness=(l:PicLine)=>l.asks[0].hi??-l.asks[0].lo!,steps=[...new Set(same.map(tightness))].sort((a,b)=>a-b);
    if(steps.length>1)for(const l of same)out.set(l,1+Math.round(steps.indexOf(tightness(l))*5/(steps.length-1)));
  }
  return out;
}
/** The run of columns a line's days take in the week as shown; null when they are not side by side. */
export function dayRun(days:readonly number[]|null,order:readonly number[]):{at:number;len:number}|null{
  if(!days)return {at:0,len:7};
  const at=days.map(d=>order.indexOf(d)).sort((a,b)=>a-b);
  return at.length&&at.every((x,i)=>x===at[0]+i)?{at:at[0],len:at.length}:null;
}

export type PictureOptions={/** The safety lock, where the rule's own badge does not say it for every line: once at the name of a card whose lines are
 *  all safety, in the block where a card holds others too. */lock?:()=>HTMLElement;open:(ids:{id:string;place:string}[],at:HTMLElement)=>void;pointed:string|null;/** A new line for one duty and day; `places`: the clinics the grid is about. Absent where nothing may be added. */add?:(places:readonly string[],duty:string,day:number,at:HTMLElement)=>void;/** Rows shown of a long list. */all:boolean;showAll:()=>void};
const LANES_SHOWN=12;
const lower=(x:string)=>x.charAt(0).toLowerCase()+x.slice(1);
const dayName=(d:number)=>WEEKDAYS[d].slice(0,3);
const askWords=(l:PicLine)=>l.asks.map(a=>a.text).join(' ');
/** Places whose names differ in one number are said once: "Clinic 1–8", "Clinic 1, 2, 5". */
export function placesWords(places:readonly string[]):string{
  const parts=places.map(p=>/^(\D*)(\d+)(.*)$/.exec(p));
  if(places.length<2||parts.some(m=>!m||m[1]!==parts[0]![1]||m[3]!==parts[0]![3]))return places.join(', ');
  const ns=parts.map(m=>m![2]).sort((a,b)=>Number(a)-Number(b)),runs:string[][]=[];
  for(const n of ns){const run=runs.at(-1);if(run&&Number(n)===Number(run.at(-1))+1)run.push(n);else runs.push([n]);}
  return parts[0]![1]+runs.map(r=>r.length>2?`${r[0]}–${r.at(-1)}`:r.join(', ')).join(', ')+parts[0]![3];
}

export function rulePicture(p:RulePicture,o:PictureOptions):HTMLElement{
  const order=weekOrder(),mixed=new Set<PicLine>();
  /** A card's name; its lock where every line in it is safety, else each safety block carries its own. */
  const cardName=(lines:readonly PicLine[],...name:Child[])=>{const all=lines.every(l=>l.lock);
    if(o.lock&&!all)for(const l of lines)mixed.add(l);
    return el('h3',{},...name,...(o.lock&&all?[' ',o.lock()]:[]));};
  const block=(l:PicLine,tint:number,name:string,twins:{id:string;place:string}[],place:string):HTMLElement=>{
    const own=l.lock&&mixed.has(l);
    const pref=l.asks.length>0&&l.asks.every(a=>a.pref===true),unit=l.asks.length===1?l.asks[0].unit.trim():'';
    // Spoken as it is drawn, then the line's own sentence.
    const shown=[pref?'prefer':'',l.miss||askWords(l),l.miss?'':unit,name,lower(l.idle)].filter(Boolean);
    const b=el('button',{type:'button',class:'rg-step pic-block'+(pref?' is-pref':'')+(l.idle?' is-idle':'')+(own?' is-lock':l.lock?' is-safe':'')+(l.miss?' is-miss':'')+(o.pointed===l.id?' is-pointed':''),...(tint?{'data-tint':String(tint)}:{}),'data-line':l.id,'data-row':l.id,
      'aria-label':shownName([shown.join(' ')],[l.says,l.lock?'safety, always mandatory':'',l.miss?`cannot be met: ${l.miss}`:''].filter(Boolean).join('. ')),'data-tip':l.says},
      l.idle?icon('ban'):own?icon('lock'):'',pref?el('small',{},'prefer'):'',' ',el('b',{},l.miss||askWords(l)),' ',unit&&!l.miss?el('small',{},unit):'',' ',name?el('span',{class:'rg-name'},name):'',' ',l.idle?el('small',{},lower(l.idle)):'',l.more?el('small',{'aria-hidden':'true'},'+'):'');
    b.addEventListener('click',()=>o.open([{id:l.id,place},...twins],b));return b;};
  const daysWords=(l:PicLine)=>[l.days?daysText(l.days,order):'',l.hours].filter(Boolean).join(' ');
  /** The lines of `twins` that say what line n of the section says. */
  const twinsOf=(twins:Map<string,PicLine[]>,lines:readonly PicLine[],l:PicLine)=>[...twins].flatMap(([place,ls])=>{const t=ls[lines.indexOf(l)];return t?[{id:t.id,place}]:[];});
  const laneList=(lanes:readonly Lane[],tint:Map<PicLine,number>,twins:(l:PicLine)=>{id:string;place:string}[],place:string,label:string):HTMLElement=>{
    const week=lanes.some(x=>x.lines.some(l=>l.days&&dayRun(l.days,order))),shown=o.all?lanes:lanes.slice(0,LANES_SHOWN),rest=lanes.length-shown.length;
    return el('div',{class:'pic-lanes'+(week?' is-week':'')},week?el('div',{class:'pic-days','aria-hidden':'true'},...order.map(d=>el('span',{},dayName(d)))):'',
      el('ul',{'aria-label':label},...shown.map(x=>el('li',{class:'pic-lane'},el('span',{class:'pic-who'},x.who||'Everyone',x.who&&x.reach?el('small',{class:'muted'},' ',String(x.reach)):''),track(x,week,tint,twins,place)))),
      rest?button(`Show ${plural(rest,'more row')}`,o.showAll,'',{class:'link-button'}):'');};
  function track(x:Lane,week:boolean,tint:Map<PicLine,number>,twins:(l:PicLine)=>{id:string;place:string}[],place:string):HTMLElement{
    const draw=(l:PicLine,days:boolean)=>block(l,tint.get(l)||0,[l.where===place?'':l.where,days?daysWords(l):l.hours].filter(Boolean).join(' · '),twins(l),place);
    if(!week)return el('div',{class:'pic-track'},...x.lines.map(l=>draw(l,true)));
    return el('div',{class:'pic-track'},...x.lines.map(l=>{const run=dayRun(l.days,order),b=draw(l,!run);b.style.setProperty('--at',String((run?.at??0)+1));b.style.setProperty('--len',String(run?.len??7));return b;}));
  }
  // One scale for the whole rule: the same number is the same green at every clinic. A week grid and what stands under it are
  // one flat tint: there only a fault speaks.
  const tint=shade([...p.sections.flatMap(x=>x.lanes),...p.own].flatMap(x=>x.lines)),flat=new Map<PicLine,number>();
  /** A day nothing is said about: an empty cell, and the place to say it. */
  const empty=(g:Grid,duty:string,day:number):Child=>{if(!o.add)return '';
    const b=el('button',{type:'button',class:'pic-add',tabindex:'-1','aria-label':`${placesWords(g.places)}, ${duty}, ${WEEKDAYS[day]}: nothing said. Add a line`},icon('plus'));
    b.addEventListener('click',()=>o.add!(g.places,duty,day,b));return b;};
  const parts:Child[]=[];
  for(const g of p.grids){
    const under=g.also.flatMap(x=>x.lines),bad=g.rows.some(r=>r.cells.some(c=>c.some(l=>l.miss)))||under.some(l=>l.miss);
    const twinCell=(r:number,c:number,i:number)=>[...g.twins].flatMap(([place,rows])=>{const t=rows[r]?.[c]?.[i];return t?[{id:t.id,place}]:[];});
    const head=cardName([...g.rows.flatMap(r=>r.cells.flat()),...under],placesWords(g.places),g.places.length>1?el('small',{class:'muted'},' the same'):'');
    const table=el('table',{class:'pic-grid'},el('caption',{class:'sr-only'},`${g.places.join(', ')}: people for each duty and day`),
      el('thead',{},el('tr',{},el('td',{}),...g.days.map(d=>el('th',{scope:'col'},el('span',{'aria-hidden':'true'},dayName(d)),el('span',{class:'sr-only'},WEEKDAYS[d]))))),
      el('tbody',{},...g.rows.map((r,ri)=>el('tr',{},el('th',{scope:'row'},r.duty),...r.cells.map((c,ci)=>el('td',{},...c.map((l,i)=>{const b=block(l,0,'',twinCell(ri,ci,i),g.places[0]);b.tabIndex=-1;return b;}),c.length?'':empty(g,r.duty,g.days[ci])))))));
    oneTabStop(table);
    parts.push(el('section',{class:'pic-card'+(bad?' is-miss':'')},head,table,
      g.also.length?laneList(g.also,flat,l=>g.alsoTwins.filter(t=>JSON.stringify([sayKey(t),t.at?.duty||''])===JSON.stringify([sayKey(l),l.where])).map(t=>({id:t.id,place:t.at?.place??t.where})),g.places[0],`${placesWords(g.places)}, for every day or a group`):''));
  }
  // A place's lines in the order its lanes hold them, so the same position is the same line at each of the places.
  const inLanes=(ls:readonly PicLine[])=>lanesOf(ls).flatMap(l=>l.lines);
  for(const x of p.sections){const all=x.lanes.flatMap(l=>l.lines),twins=new Map([...x.twins].map(([place,ls])=>[place,inLanes(ls)])),name=x.places[0]?placesWords(x.places):'Everywhere';
    parts.push(el('section',{class:'pic-card'},cardName(all,name,x.places.length>1?el('small',{class:'muted'},' the same'):''),laneList(x.lanes,tint,l=>twinsOf(twins,all,l),x.places[0],name)));}
  if(p.own.length)
    parts.push(el('section',{class:'pic-card'},cardName(p.own.flatMap(x=>x.lines),'Own numbers ',el('small',{class:'muted'},plural(p.own.length,'person','people'))),laneList(p.own,tint,()=>[],'','Lines for one person')));
  return el('div',{class:'pic'},...parts);
}
const daysText=(days:readonly number[],order:readonly number[])=>{const run=dayRun(days,order);
  return run&&run.len>2?`${dayName(order[run.at])}–${dayName(order[run.at+run.len-1])}`:[...days].sort((a,b)=>order.indexOf(a)-order.indexOf(b)).map(dayName).join(', ');};
/** A grid is one stop of the Tab key: arrows, Home and End move inside it, Enter opens a cell. */
function oneTabStop(table:HTMLElement):void{
  const rows=()=>[...table.querySelectorAll<HTMLElement>('tbody tr')].map(r=>[...r.querySelectorAll<HTMLElement>('td')].map(c=>c.querySelector<HTMLElement>('button')));
  const first=table.querySelector<HTMLElement>('tbody button:not(.pic-add)');if(first)first.tabIndex=0;
  const to=(b:HTMLElement|null|undefined)=>{if(!b)return;for(const x of table.querySelectorAll<HTMLElement>('tbody button'))x.tabIndex=x===b?0:-1;b.focus();};
  table.addEventListener('focusin',ev=>{const b=(ev.target as HTMLElement).closest<HTMLElement>('tbody button');if(b)for(const x of table.querySelectorAll<HTMLElement>('tbody button'))x.tabIndex=x===b?0:-1;});
  table.addEventListener('keydown',ev=>{
    const b=(ev.target as HTMLElement).closest<HTMLElement>('tbody button'),step={ArrowUp:[-1,0],ArrowDown:[1,0],ArrowLeft:[0,-1],ArrowRight:[0,1],Home:[0,-99],End:[0,99]}[ev.key];if(!b||!step||ev.altKey||ev.metaKey)return;
    const at=rows(),cell=b.closest('td')!,r=[...table.querySelectorAll('tbody tr')].indexOf(cell.parentElement!),own=[...cell.querySelectorAll<HTMLElement>('button')],i=own.indexOf(b);ev.preventDefault();
    // Several lines in one cell: up and down go through them first.
    if(step[0]&&own[i+step[0]]){to(own[i+step[0]]);return;}
    const c=[...cell.parentElement!.querySelectorAll('td')].indexOf(cell);
    if(Math.abs(step[1])===99){const row=at[r].filter(Boolean);to(step[1]<0?row[0]:row[row.length-1]);return;}
    for(let y=r+step[0],x=c+step[1];y>=0&&y<at.length&&x>=0&&x<at[y].length;y+=step[0],x+=step[1])if(at[y][x]){to(at[y][x]);return;}});
}
