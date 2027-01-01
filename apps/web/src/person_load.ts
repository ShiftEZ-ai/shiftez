/** The end of a person's row in the new Schedule: each total of the view as a bar, a number or both (load_bar.ts, as on the
 *  exported page), its card on hover, and the same card kept open by a press. Counts and targets come from planner_totals.ts. */
import {el,hoverCard,icon,labelOf,popover} from './dom.js';
import {dutyColour,weekView} from './week_state.js';
import {alsoPast,quotaOver,totalCount,totalName,type QuotaMatch,type TotalSource} from './planner_totals.js';
import {loadBar,loadCard,loadNumber,loadText,loadWords,targetNote,type LoadPart,type LoadTarget,type PersonLoad} from './load_bar.js';
import {wbButton} from './wb_controls.js';
import type {QuotaRow} from './quotas.js';
import type {Row} from './types.js';

type Duty={shift:Row;p:Row};
/** A total's parts by duty type and service, in the colours the duties have in the view. */
function partsOf(key:string,duties:readonly Duty[],zone:string,src:TotalSource,services:readonly Row[]):LoadPart[]{
  const by=new Map<string,{words:string;note:string;hue:string;of:Duty[]}>(),named=new Map(services.map(s=>[String(s.id),labelOf(s)]));
  for(const x of duties){const words=String(x.shift.type_snapshot?.name||''),note=named.get(String(x.shift.service_ids?.[0]))||'',k=words+'|'+note,at=by.get(k);
    if(at)at.of.push(x);else by.set(k,{words,note,hue:'duty-'+(weekView.look?.tint?.(x.shift,x.p)||dutyColour(x.shift)),of:[x]});}
  return [...by.values()].map(({of,...p})=>{const n=totalCount(key,of,zone,src.times);return {...p,n,times:of.length,says:key==='hours'?loadNumber(n)+' h':''};}).filter(p=>p.n>0);}
const targetOf=(row:QuotaRow,over:boolean,m:QuotaMatch):LoadTarget=>{const {note,full}=targetNote(row),also=alsoPast(row.actual,m.also).replace(/^, /,'');
  return {amount:row.amount,over,...(m.period?{period:m.period}:{}),...(full?{full}:{}),...(note||also?{note:[note,also].filter(Boolean).join(' · ')}:{})};};

/** `n`: the count over the days shown. A quota for those days is the bar's target; one for the whole rota stands under it in the
 *  card, with the rota's own count, for the two are not of the same days. */
export function personLoad(key:string,n:number,duties:readonly Duty[],o:{zone:string;src:TotalSource;services:readonly Row[];match?:QuotaMatch}):{load:PersonLoad;over:boolean}{
  const m=o.match,row=m?.row,name=totalName(key,o.src),unit=key==='hours'?'h':'',over=!!m?.over||quotaOver(row,m?.period?undefined:n),parts=partsOf(key,duties,o.zone,o.src,o.services);
  return {over,load:{name,unit,have:n,parts,...(row&&!m!.period?{target:targetOf(row,over,m!)}:{}),
    ...(row&&m!.period?{whole:{name:'Rota',unit,have:row.actual,parts:[{words:'',hue:'ld-all',n:1}],target:targetOf(row,over,m!)}}:{})}};}

/** One total of a person. `most`: the largest beside it, which a bar without a target is drawn against. */
export function loadButton({load,over}:{load:PersonLoad;over:boolean},most:number,who:string,open:()=>void):HTMLElement{
  const look=weekView.look?.load,form=look?.form||'both',bare=!load.have&&!load.target,card=()=>loadCard(el,load);
  const b=el('button',{type:'button',class:'wg-tot'+(load.unit?' wide':'')+(over?' over':''),'aria-haspopup':'dialog','aria-expanded':'false','aria-label':`${who}, ${loadWords(load)}${load.whole?', '+loadWords(load.whole):''}${over&&!load.target?.over?' · over target':''}`},
    form==='bar'&&!bare?null:el('span',{},over?icon('alert'):null,loadText(load,look?.number||'of')),form==='number'||bare?null:loadBar(el,load,most));
  hoverCard(b,()=>[card()],280,{cls:'ld-tip'});
  b.addEventListener('click',e=>{e.stopPropagation();popover(b,(panel,close)=>{const go=(words:string,i:'user'|'gauge',act:()=>void)=>wbButton(words,i,()=>{close();act();});
    panel.classList.add('ld-panel');panel.append(el('strong',{},who),card(),el('div',{class:'ld-acts'},go('Person','user',open),look?.open?go('Column','gauge',look.open):null));},{label:`${load.name}, ${who}`,placement:'below-end'});});
  return b;}
/** The head of the totals: their names, and the way to what they count and how they look. */
export function loadHead(totals:readonly {key:string;name:string}[]):HTMLElement{
  const open=weekView.look?.load?.open,words=totals.map(t=>el('span',{class:t.key==='hours'?'wide':''},t.name));if(!open)return el('span',{class:'wg-toth'},...words);
  const b=el('button',{type:'button',class:'wg-toth','data-tip':'Count, look and order'},...words);b.addEventListener('click',open);return b;}
