/** What a person works, as a bar, as a number and as the card both open: one source for the app's Schedule (person_load.ts) and
 *  for the exported page (schedule_page.ts), which carries this module in its one script. So it imports no value, and draws
 *  with the element maker of whoever calls it. Its look is load_bar.css, which both load. */

/** A part of a person's work: its words, its colour (a class that sets --duty), how much of the whole, and that as written. */
export interface LoadPart{words:string;note?:string;hue:string;n:number;says?:string;/** How many duties. */times?:number}
/** What the work is set against, as the rota's check says it. `full`, `note`: the amount before it was reduced, and by what. */
export interface LoadTarget{amount:number;over:boolean;period?:string;full?:number;note?:string}
/** `name`: what is counted. `unit`: after its numbers ("h"). */
export interface PersonLoad{name:string;unit:string;have:number;parts:LoadPart[];target?:LoadTarget;
  /** Beside it, a count that is not of the same work: the two are never added up or drawn as one. */also?:PersonLoad;/** Nothing says how many. */unknown?:true}

/** How it is drawn, and what its number says. */
export type LoadForm='both'|'bar'|'number';
export type LoadNumber='of'|'total'|'left';
export const LOAD_FORMS:[LoadForm,string][]=[['both','Bar and number'],['bar','Bar'],['number','Number']];
export const LOAD_NUMBERS:[LoadNumber,string][]=[['of','Of target'],['total','Total'],['left','Left']];

export const loadNumber=(n:number)=>String(Math.round(n*10)/10);
const withUnit=(words:string,x:PersonLoad)=>words+(x.unit?' '+x.unit:'');
/** "8 h left", "4 h over"; '' where nothing is left and nothing is over. */
export const loadGap=(x:PersonLoad):string=>{const t=x.target,gap=t?t.amount-x.have:0;
  return !t||Math.abs(gap)<.05?'':gap>0?withUnit(loadNumber(gap),x)+' left':t.over?withUnit(loadNumber(-gap),x)+' over':'';};
/** The number as chosen, without its unit: what it stands under says that. Without a target there is only the total. */
export const loadText=(load:PersonLoad,as:LoadNumber):string=>{const x={...load,unit:''},t=x.target,have=x.unknown?'—':loadNumber(x.have);
  return !t||as==='total'?have:as==='of'?`${have} / ${loadNumber(t.amount)}`:loadGap(x)||'0 left';};
/** All of it in one line, for whoever hears it. */
export const loadWords=(x:PersonLoad):string=>x.unknown?`${x.name}: not known${x.also?', '+loadWords(x.also):''}`:[`${x.name}: ${withUnit(loadNumber(x.have),x)}${x.target?' of '+loadNumber(x.target.amount):''}`,loadGap(x),x.target?.period,x.target?.note].filter(Boolean).join(' · ')+(x.also?', '+loadWords(x.also):'');

/** The rota check's own reading of an amount it lowered (quotas.py), never worked out here: the amount before, and the days it
 *  is for. Says how many days, never why: leave, a rotation and part time read the same. Nothing where the amount was also
 *  changed by something else, for then the two do not explain each other. */
export function targetNote(row:{amount:number;metric?:string;proration?:{configured_amount:number;amount:number;working_days:number;full_working_days:number;counted_days?:number|null;planned_days?:number|null;earlier_days?:number|null}|null;
  target_calculation?:{default_amount:number;reference_days:number;department_days:number;calculated_amount:number;override_amount?:number}|null}):Pick<LoadTarget,'full'|'note'>{
  const p=row.proration,t=row.target_calculation;
  if(p&&p.amount===row.amount&&p.configured_amount>p.amount){
    const plain=p.counted_days==null&&p.planned_days==null&&!p.earlier_days&&p.working_days<p.full_working_days;
    return {full:p.configured_amount,note:`Reduced from ${loadNumber(p.configured_amount)}${plain?` · ${p.working_days} of ${p.full_working_days} days`:''}`};}
  if(t&&t.override_amount==null&&t.calculated_amount===row.amount&&t.department_days!==t.reference_days)return {note:`${loadNumber(t.default_amount)} per ${t.reference_days} days · ${t.department_days} days`};
  return {};}

type Make=(tag:'div'|'span'|'i'|'u'|'s'|'b'|'small'|'p'|'em',attrs?:Record<string,unknown>,...kids:(Node|string|null)[])=>HTMLElement;
const styled=(n:HTMLElement,vars:Record<string,number>)=>{for(const [k,v] of Object.entries(vars))n.style.setProperty(k,v*100+'%');return n;};
/** The bar: a piece for each colour, a line at the target, and what is over it or was taken off it hatched. Against a target it is
 *  as long as that; without one, against `most`, the largest beside it. `apart`: a piece for each part, and what was taken off. */
export function loadBar(make:Make,x:PersonLoad,most=0,apart=false):HTMLElement{
  const t=x.target,full=apart?t?.full||0:0,top=Math.max(1e-9,x.have,t?Math.max(t.amount,full):most)*(t&&x.have>t.amount?1.04:1),sum=x.parts.reduce((a,p)=>a+p.n,0)||1,by=new Map<string,[string,number]>();
  x.parts.forEach((p,i)=>{const k=apart?String(i):p.hue;by.set(k,[p.hue,(by.get(k)?.[1]||0)+p.n]);});
  return make('div',{class:'mix'+(t?' to':''),'aria-hidden':'true'},...[...by.values()].filter(p=>p[1]>0).map(([hue,n])=>styled(make('i',{class:hue}),{'--w':n/sum*x.have/top})),
    t&&full>t.amount?styled(make('s'),{'--at':t.amount/top,'--w':(full-t.amount)/top}):null,
    t?.over?styled(make('s',{class:'past'}),{'--at':t.amount/top,'--w':Math.max(0,x.have-t.amount)/top}):null,
    t&&(full>t.amount||x.have>t.amount)?styled(make('u'),{'--at':t.amount/top}):null);}

const LISTED=8;
/** What the bar stands for: how much of what, what is left or over, each part by its colour, and what the target was reduced by. */
export function loadCard(make:Make,x:PersonLoad):HTMLElement{
  if(x.unknown&&x.also)return loadCard(make,x.also);
  const t=x.target,gap=loadGap(x),parts=[...x.parts].sort((a,b)=>b.n-a.n),named=parts.filter(p=>p.words),more=named.length-LISTED,times=x.unit?parts.reduce((a,p)=>a+(p.times||0),0):0;
  return make('div',{class:'ld'},make('small',{class:'ld-of'},[x.name,t?.period,times?`${times} ${times===1?'duty':'duties'}`:''].filter(Boolean).join(' · ')),
    make('div',{class:'ld-top'},make('b',{},loadNumber(x.have)),make('span',{},t?withUnit('of '+loadNumber(t.amount),x):x.unit),gap?make('em',{class:t!.over?'past':''},gap):null),
    t||parts.length?loadBar(make,{...x,parts},0,true):null,
    named.length?make('div',{class:'ld-key'},...named.slice(0,LISTED).flatMap(p=>[make('i',{class:p.hue}),make('span',{},p.words,p.note?make('small',{},' '+p.note):null),make('small',{},p.times===undefined?'':p.times+' ×'),make('b',{},p.says||'')]),
      more>0?make('small',{class:'ld-more'},'+'+more+' more'):null):null,
    t?.note?make('p',{},t.full?styled(make('s'),{'--w':1}):null,t.note):null,x.also?loadCard(make,x.also):null);}
/** One piece for all of it, where the parts are not known to be of the same work. */
export const undivided=():LoadPart[]=>[{words:'',hue:'ld-all',n:1}];
