/** Board: a column for each value of the view's group (what needs fixing, a clinic, a day …), every session a card. */
import {el,emptyLine,formatDate,formatTime,plural,overflowMore,LEGEND_ORDER} from './dom.js';
import {ownDutyNotice} from './planner_week.js';
import {shiftPlace} from './schedule_item.js';
import {sessionPeople} from './schedule_people.js';
import {factsOf,troubleOn,fixCount,weekdayName,dayNumber,type LayoutBoard,type Shown} from './schedule_layout.js';
import {wbIcon,type WbIcon} from './wb_icons.js';
import type {SessionState} from './schedule_facts.js';
import type {Row} from './types.js';

/** The board without a group: how each session stands, most urgent first. */
const STATES:[SessionState,string,string,WbIcon][]=[['fix','To fix','coral','triangle-alert'],['open','Open place','amber','circle-alert'],['improve','Could improve','sky','circle-alert'],['unchecked','Not checked','slate','clock'],['ok','Nothing to fix','teal','circle-check'],['closed','Closed','slate','calendar-off']];
export function boardColumns(b:LayoutBoard):{shown:Shown;sessions:Row[]}[]{
  if(b.groupLabel)return b.groups(b.sessions);
  const facts=factsOf(b),by=new Map<SessionState,Row[]>();
  for(const s of b.sessions){const k=facts.of(s).state,l=by.get(k);if(l)l.push(s);else by.set(k,[s]);}
  // The first two stay when empty: "nothing to fix" is worth seeing.
  return STATES.filter(([k])=>by.has(k)||k==='fix'||k==='open').map(([k,name,hue,icon])=>({shown:{key:k,name,hue,icon:()=>wbIcon(icon,12)},sessions:by.get(k)||[]}));
}
/** Cards drawn in a column before "+N more", which draws the next ones. */
export const BOARD_CARDS=60;
export function boardLayout(host:HTMLElement,b:LayoutBoard,o:{/** The view's own columns; unset, how each session stands. */columns?:{shown:Shown;sessions:Row[]}[];compare?:(a:Row,c:Row)=>number;limit?:number}={}):void{
  const facts=factsOf(b),limit=o.limit??BOARD_CARDS,root=el('div',{class:'wl-board '+b.density,role:'list','aria-label':'Board'});
  const card=(s:Row,siblings:string[],column:string)=>{
    const f=facts.of(s),type=b.duty(s),place=shiftPlace(b.ctx,s),day=f.day,notice=ownDutyNotice(s,b.ctx.me.person_id,!!s.context||b.data.workspace.status==='published'),time=`${formatTime(s.start,b.zone)}–${formatTime(s.end,b.zone)}`;
    const open=el('button',{type:'button',class:'wl-card-open','data-details':'session:'+s.id,'aria-label':[type.name,place,formatDate(day,b.zone),time,f.trouble?troubleOn(b,f):f.state==='closed'?'closed':''].filter(Boolean).join(', ')},
      type.icon()?el('span',{class:'wl-ico duty-'+type.hue,'aria-hidden':'true'},type.icon()):null,el('b',{class:'truncate'},type.name),el('span',{class:'wl-card-when'},`${weekdayName(day)} ${dayNumber(day)} · ${time}`));
    open.addEventListener('click',()=>b.open('session',String(s.id),siblings));
    // Sessions of one duty at one time differ by where they are; a column of that place has said it.
    const n=el('li',{class:`wl-card duty-${b.tint(s)}${f.state==='fix'?' bad':f.state==='closed'?' closed':''}`,'data-session':String(s.id)},open,place&&place!==column&&place!==type.name?el('p',{class:'wl-card-place truncate'},place):null,
      f.trouble&&!['open','lead','supervisor'].includes(f.trouble.kind)?el('p',{class:f.state==='fix'?'err':'warn'},troubleOn(b,f)):null,notice?el('strong',{},notice):null,
      f.state==='closed'?el('p',{class:'muted'},'Closed'):el('div',{class:'wl-card-people'},...sessionPeople(b,s,{limit:6})));
    return b.legend.mark(n,'c:'+type.key,el('span',{class:'wl-ico duty-'+type.hue,'aria-hidden':'true'},type.icon()||''),type.name,LEGEND_ORDER.colour);
  };
  for(const {shown,sessions} of o.columns||boardColumns(b)){
    const list=o.compare?[...sessions].sort(o.compare):[...sessions].sort((x,y)=>Date.parse(x.start)-Date.parse(y.start)),ids=list.map(s=>String(s.id)),cards=el('ul',{class:'wl-cards'});
    const draw=(from:number)=>{cards.append(...list.slice(from,from+limit).map(s=>card(s,ids,shown.name)));const left=list.length-from-limit;
      if(left<=0)return;
      const more=overflowMore(left,['session','sessions'],{of:`in ${shown.name}`,action:'show them',cls:'wl-line wl-rest',as:'button'}),li=el('li',{},more);
      more.addEventListener('click',()=>{const next=cards.children.length-1;li.remove();draw(from+limit);cards.children[next]?.querySelector('button')?.focus();});cards.append(li);};
    draw(0);
    root.append(el('section',{class:'wl-col',role:'listitem','aria-label':`${shown.name}, ${plural(list.length,'session')}`},
      el('h3',{class:'wl-col-head'},shown.icon()?el('span',{class:'wl-ico duty-'+shown.hue,'aria-hidden':'true'},shown.icon()):null,el('span',{class:'truncate'},shown.name),el('small',{},String(list.length)),el('span',{class:'grow'}),b.groupLabel||o.columns?fixCount(b.legend,facts.toFix(list)):null),
      list.length?cards:emptyLine('No sessions')));
  }
  host.replaceChildren(root);
}
