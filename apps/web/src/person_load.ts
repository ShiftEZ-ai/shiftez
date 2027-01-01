/** The end of a person's row in the new Schedule: each total of the view as a bar, a number or both (load_bar.ts, as on the
 *  exported page), its card on hover, and the same card kept open by a press. Counts and targets come from planner_totals.ts. */
import {el,hoverCard,icon,labelOf,opens,popover} from './dom.js';
import {dutyColour,weekView} from './week_state.js';
import {alsoPast,countsEvery,quotaOver,totalCount,totalName,type QuotaMatch,type TotalSource} from './planner_totals.js';
import {loadBar,loadCard,loadNumber,loadText,loadWords,targetNote,undivided,type LoadPart,type LoadTarget,type PersonLoad} from './load_bar.js';
import {wbButton} from './wb_controls.js';
import type {QuotaRow} from './quotas.js';
import type {Row} from './types.js';

type Duty={shift:Row;p:Row};
type ServiceLabel=(id:unknown)=>string;

/** One draw shares labels across totals and row batches. A catalogue refresh can replace the list between batches. */
export function serviceLabels(services:()=>readonly Row[]|undefined):ServiceLabel{
  let current:readonly Row[]|undefined,named:Map<string,string>|undefined;
  return id=>{
    const rows=services();
    if(!named||rows!==current){named=new Map((rows||[]).map(s=>[String(s.id),labelOf(s)]));current=rows;}
    return named.get(String(id))||'';};}

/** A total's parts by duty type and service, in the colours the duties have in the view. */
function partsOf(key:string,duties:readonly Duty[],zone:string,src:TotalSource,serviceLabel:ServiceLabel):LoadPart[]{
  const by=new Map<string,{words:string;note:string;hue:string;of:Duty[]}>();
  for(const x of duties){const words=String(x.shift.type_snapshot?.name||''),note=serviceLabel(x.shift.service_ids?.[0]),k=words+'|'+note,at=by.get(k);
    if(at)at.of.push(x);else by.set(k,{words,note,hue:'duty-'+(weekView.look?.tint?.(x.shift,x.p)||dutyColour(x.shift)),of:[x]});}
  return [...by.values()].map(({of,...p})=>{const n=totalCount(key,of,zone,src.times);return {...p,n,times:of.length,says:key==='hours'?loadNumber(n)+' h':''};}).filter(p=>p.n>0);}
const targetOf=(row:QuotaRow,over:boolean,m:QuotaMatch):LoadTarget=>{const {note,full}=targetNote(row),also=alsoPast(row.actual,m.also).replace(/^, /,'');
  return {amount:row.amount,over,...(m.period?{period:m.period}:{}),...(full?{full}:{}),...(note||also?{note:[note,also].filter(Boolean).join(' · ')}:{})};};

/** `n`: the count over the days shown. A quota for those days is the bar's target only where it is proven to be of the same work: it
 *  counts every duty, and the check counted what was drawn (`drawn`). Any other keeps the check's own pair and its warning, and the
 *  count shown stands beside it; so does one for the whole rota. `moved`: a run going live moved the count, not the list of duties it
 *  was drawn from, so that list is not said to be its parts until the grid is drawn anew. */
export function personLoad(key:string,n:number,duties:readonly Duty[],o:{zone:string;src:TotalSource;serviceLabel:ServiceLabel;match?:QuotaMatch;drawn?:number;moved?:boolean}):{load:PersonLoad;over:boolean}{
  const m=o.match,row=m?.row,name=totalName(key,o.src),unit=key==='hours'?'h':'',shown:PersonLoad={name,unit,have:n,parts:o.moved?undivided():partsOf(key,duties,o.zone,o.src,o.serviceLabel)};
  if(!row)return {over:!!m?.over,load:shown};
  const same=!m!.period&&countsEvery(row)&&Math.abs(row.actual-(o.drawn??n))<1e-6,over=!!m!.over||quotaOver(row,same?n:undefined),target=targetOf(row,over,m!);
  if(same)return {over,load:{...shown,target}};
  const pair:PersonLoad={name:m!.period?'Rota':name,unit,have:row.actual,parts:undivided(),target};
  return {over,load:m!.period?{...shown,also:pair}:{...pair,also:{...shown,name:'Shown here'}}};}

/** One total of a person. `most`: the largest beside it, which a bar without a target is drawn against. */
export function loadButton({load,over}:{load:PersonLoad;over:boolean},most:number,who:string,open:()=>void):HTMLElement{
  const look=weekView.look?.load,form=look?.form||'both',bare=!load.have&&!load.target,card=()=>loadCard(el,load);
  const b=el('button',{type:'button',class:'wg-tot'+(over?' over':''),'aria-label':`${who}, ${loadWords(load)}${over&&!load.target?.over&&!load.also?.target?.over?' · over target':''}`},
    form==='bar'&&!bare?null:el('span',{},over?icon('alert'):null,loadText(load,look?.number||'of')),form==='number'||bare?null:loadBar(el,load,most));
  opens(b,'dialog'); hoverCard(b,()=>[card()],280,{cls:'ld-tip'});
  b.addEventListener('click',e=>{e.stopPropagation();popover(b,(panel,close)=>{const go=(words:string,i:'user'|'gauge',act:()=>void)=>wbButton(words,i,()=>{close();act();});
    panel.classList.add('ld-panel');panel.append(el('strong',{},who),card(),el('div',{class:'ld-acts'},go('Person','user',open),look?.open?go('Column','gauge',look.open):null));},{label:`${load.name}, ${who}`,placement:'below-end'});});
  return b;}
/** The head of the totals: their names, and the way to what they count and how they look. */
export function loadHead(names:readonly string[]):HTMLElement{
  const open=weekView.look?.load?.open,words=names.map(n=>el('span',{},n));if(!open)return el('span',{class:'wg-toth'},...words);
  const b=el('button',{type:'button',class:'wg-toth','data-tip':'Count, look and order'},...words);b.addEventListener('click',open);return b;}
