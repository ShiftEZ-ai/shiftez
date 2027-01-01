/** Board: a column for each value of the view's group (what needs fixing, a clinic, a day …), every session a card. */
import {bidi,el,emptyLine,formatDate,formatTime,hoverCard,plural,overflowMore,LEGEND_ORDER} from './dom.js';
import {ownDutyNotice} from './planner_week.js';
import {shiftPlace} from './schedule_item.js';
import {dressSessions,issuesMark,markMore,sessionCard,sessionEntries,withMenu} from './schedule_dress.js';
import {clashMark} from './double_booking.js';
import {sessionPeople} from './schedule_people.js';
import {factsOf,headed,troublesOn,lockOf,lockWords,waitOf,waitWords,fixCount,weekdayName,dayNumber,type LayoutBoard,type Shown} from './schedule_layout.js';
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
export function boardLayout(host:HTMLElement,b:LayoutBoard,o:{/** The view's own columns; unset, how each session stands. */columns?:{shown:Shown;sessions:Row[]}[];compare?:(a:Row,c:Row)=>number;/** What the view's own properties write under a card's heading. */written?:(session:Row)=>string;/** For paper: every card, in rows that go from page to page. */still?:boolean;limit?:number}={}):void{
  const facts=factsOf(b),limit=o.still?Infinity:o.limit??BOARD_CARDS,root=el('div',{class:'wl-board '+b.density,role:'list','aria-label':'Board'});
  const card=(s:Row,siblings:string[],column:string)=>{
    const f=facts.of(s),type=b.duty(s),place=shiftPlace(b.ctx,s),day=f.day,notice=ownDutyNotice(s,b.ctx.me.person_id,!!s.context||b.data.workspace.status==='published'),time=`${formatTime(s.start,b.zone)}–${formatTime(s.end,b.zone)}`;
    const open=el('button',{type:'button',class:'wl-card-open','data-ctip':type.name,'data-details':'session:'+s.id,'aria-label':[type.name,place,formatDate(day,b.zone),time,f.trouble?troublesOn(b,f):f.state==='closed'?'closed':'',lockWords(b,[s]),waitWords(b,[s])].filter(Boolean).join(', ')},
      type.icon()?el('span',{class:'wl-ico duty-'+type.hue,'aria-hidden':'true'},type.icon()):null,el('b',{class:'truncate'},bidi(type.name)),el('span',{class:'wl-card-when'},`${weekdayName(day)} ${dayNumber(day)} · ${time}`));
    open.addEventListener('click',()=>b.open('session',String(s.id),siblings));
    // Sessions of one duty at one time differ by where they are; a column of that place has said it.
    const words=o.written?.(s)||'',issues=issuesMark(b,[s],type.name),clash=b.hooks&&clashMark(s,()=>b.hooks!.refresh(),()=>b.hooks!.live?.().shifts.find(x=>x.id===s.id)||s);
    const n=el(o.still?'div':'li',{class:`wl-card duty-${b.tint(s)}${f.state==='fix'?' bad':f.state==='closed'?' closed':''}`,'data-session':String(s.id)},el('div',{class:'wl-card-top'},open,lockOf(b,[s]),waitOf(b,[s]),issues),words?el('p',{class:'wl-card-place'},bidi(words)):place&&place!==column&&place!==type.name?el('p',{class:'wl-card-place truncate'},bidi(place)):null,
      (t=>t.length?el('p',{class:'err'},troublesOn(b,{...f,troubles:t})):null)(f.troubles.filter(t=>!['open','lead','supervisor'].includes(t.kind)&&!(notice&&t.kind==='away'&&t.person===b.ctx.me.person_id))),clash||null,notice?el('strong',{},notice):null,
      f.state==='closed'?el('p',{class:'muted'},'Closed'):el('div',{class:'wl-card-people'},...sessionPeople(b,s,o.still?{still:true}:{limit:6})));
    dressSessions(b,n,[s],{menu:false});if(b.hooks)hoverCard(open,()=>sessionCard(b,s));withMenu(b,open,'Actions for '+type.name,()=>sessionEntries(b,[s]));
    if(b.hooks)n.addEventListener('contextmenu',e=>{if(e.defaultPrevented)return;e.preventDefault();open.dispatchEvent(new MouseEvent('contextmenu',{cancelable:true}));});
    return b.legend.mark(n,'c:'+type.key,el('span',{class:'wl-ico duty-'+type.hue,'aria-hidden':'true'},type.icon()||''),type.name,LEGEND_ORDER.colour);
  };
  const all=(o.columns||boardColumns(b)).map(c=>({shown:c.shown,list:[...c.sessions].sort(o.compare||((x,y)=>Date.parse(x.start)-Date.parse(y.start)))}));
  if(o.still){host.replaceChildren(boardTable(all,facts,list=>waitWords(b,list),(s,column)=>card(s,[],column)));return;}
  for(const {shown,list} of all){
    const ids=list.map(s=>String(s.id)),cards=el('ul',{class:'wl-cards'});
    const draw=(from:number)=>{cards.append(...list.slice(from,from+limit).map(s=>card(s,ids,shown.name)));const left=list.length-from-limit;
      if(left<=0)return;
      const more=overflowMore(left,['session','sessions'],{of:`in ${shown.name}`,action:'show them',cls:'wl-line wl-rest',as:'button'}),li=el('li',{},markMore(b,more,list.slice(from+limit),shown.name));
      more.addEventListener('click',()=>{const next=cards.children.length-1;li.remove();draw(from+limit);cards.children[next]?.querySelector('button')?.focus();});cards.append(li);};
    draw(0);
    root.append(el('section',{class:'wl-col',role:'listitem','aria-label':`${shown.name}, ${plural(list.length,'session')}`},
      el('h3',{class:'wl-col-head'},shown.icon()?el('span',{class:'wl-ico duty-'+shown.hue,'aria-hidden':'true'},shown.icon()):null,headed(b,shown,el('span',{class:'truncate'},bidi(shown.name))),el('small',{},String(list.length)),el('span',{class:'grow'}),b.groupLabel||o.columns?waitOf(b,list):null,b.groupLabel||o.columns?fixCount(b.legend,facts.toFix(list)):null),
      list.length?cards:emptyLine('No sessions')));
  }
  host.replaceChildren(root);
}
/** Columns side by side on paper before the next ones start under them. */
const PAPER_COLUMNS=5;
/** The Board on paper: a row of cards at a time, so a long column goes on to the next page under its heading. */
function boardTable(all:readonly {shown:Shown;list:Row[]}[],facts:ReturnType<typeof factsOf>,said:(list:readonly Row[])=>string,card:(s:Row,column:string)=>HTMLElement):HTMLElement{
  const body=el('tbody',{}),drawn=all.filter(c=>c.list.length),cols=Math.min(PAPER_COLUMNS,Math.max(1,drawn.length));
  for(let at=0;at<drawn.length;at+=PAPER_COLUMNS){
    const band=drawn.slice(at,at+PAPER_COLUMNS),blanks=Array.from({length:cols-band.length},()=>0);
    body.append(el('tr',{class:'wl-cover-head'},...band.map(({shown,list})=>el('th',{scope:'col'},bidi(shown.name),' ',el('small',{},[String(list.length),facts.toFix(list)?`${facts.toFix(list)} to fix`:'',said(list)].filter(Boolean).join(' · ')))),...blanks.map(()=>el('td',{}))));
    for(let r=0;r<Math.max(...band.map(c=>c.list.length));r++)body.append(el('tr',{},...band.map(c=>el('td',{},c.list[r]?card(c.list[r],c.shown.name):null)),...blanks.map(()=>el('td',{}))));}
  return el('table',{class:'wl-board-paper','aria-label':'Board'},body);
}
