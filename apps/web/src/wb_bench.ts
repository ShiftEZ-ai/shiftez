/** The people panel under the new Schedule's grid, on the same days: who can take the chosen place, who a rule stops and
 *  why, and everyone's duties. Its answers are the server's (fill-options); it changes nothing by itself but the place
 *  chosen, and saves through the same checked edit as the session panel. */
import {indexQuotas,quotaPair,totalText,alsoPast} from './planner_totals.js';
import {alive,bidi,button,el,formatDay,helpButton,isolate,keepFocus,labelOf,notify,panelSearch,plural,reportError,type Legend} from './dom.js';
import type {Context} from './forms.js';
import {elapsed,observeSize} from './loading.js';
import {onSessionReset,serverChecking} from './api.js';
import {leavesGap,supervisedBy} from './planner_teams.js';
import {describePerson,fullNameOf} from './person_label.js';
import {leaveLayer} from './planner_people.js';
import {absentFrom,isClosed,findingsNow} from './planner_logic.js';
import {attendance,benchFill,prepareBenchFill,coverOf,hourFacts,NOT_ALONE,restFact,rotaWords,shortRest,SHORT_REST,dutyColour,lacking,openPlaces,resolveQueue,roving,type Duty,type WeekHooks} from './planner_week.js';
import {leftToChoose,moreReasons,reasonLines,reasonsCut,sayFinding as findingWords} from './findings.js';
import {rankOn} from './team_view.js';
import {hourIcon,iconTile} from './wb_grid.js';
import {wbIcon} from './icons.js';
import {applyCover,checkFirst,needsCheck,planCover,type CoverPlan,type CoverRow} from './wb_cover.js';
import type {ScheduleView} from './wb_view.js';
import type {Row as Saved,WorkspaceData} from './types.js';

type Row=Saved&Record<string,any>;

/** The grid it stands under, as drawn now. */
export type BenchHost={ctx:Context;data:WorkspaceData;days:string[];hooks:WeekHooks;key:Legend;grid:HTMLElement;
  dayOf:(s:Row)=>string;hour:(s:Row)=>number;time:(s:Row)=>string;
  /** The session panel, for what this panel does not do: a rule's exception, a supervisor to choose, the session itself. */
  session:(shift:Row)=>void;person:(shift:Row,assignment:string)=>void;fill:(shift:Row,replace?:string,q?:string)=>void};
type Place={workspace:string;shift:string;replace:string;/** Every place is filled, and one more is asked for. */more?:boolean};
type Load={duties:number;hours:number};

// Kept while the page is open: the place chosen, whether the panel is folded, and its height (share of the space).
/** The last save made here: said, with the rota's new totals, until something else is chosen. */
let done:{workspace:string;shift:string;person:string;who:string;replaced?:string;duty?:string;issues:number|null;revision:number}|null=null;
let place:Place|null=null,cover:{workspace:string;person:string}|null=null;
const media=(q:string)=>typeof matchMedia==='function'&&matchMedia(q).matches,touch=()=>media('(pointer:coarse)');
/** Too narrow for the session panel beside the grid (a tablet): it stands under the grid and lists the people itself. */
const narrow=()=>media('(max-width:1180px)');  // where app.css puts .wk-panel under the grid
/** Out of the way at first where the height is short of it: on a tablet. */
let folded=touch()||narrow();
/** How the open view shows the panel, and where a new height is kept. */
let options:ScheduleView['bench']={on:'always',pos:'bottom',height:40,width:360,sort:'few',group:'rank',show:'all',follow:true},keepHeight:((height:number)=>void)|null=null,layers={leave:true,wishes:true};
/** Whoever was last pressed on the grid: their row stays marked, and in view, while the view follows. */
let followed='';
export function benchView(view:ScheduleView['bench'],shown:Pick<ScheduleView['layers'],'leave'|'wishes'>,keep:(height:number)=>void){options=view;layers=shown;keepHeight=keep;}
/** How many who fit, and how many a rule stops, a chosen place lists before "Show all": both are on screen together. */
const LISTED=8;
let all=false;
/** Who is looked for in the list; a place chosen, or left, starts without. */
let find='';
/** The session a person is being put on: it is not offered again while that save is on its way. */
let busy='';
/** The last answer for a place: it stays readable while the rota's next revision is asked about. */
let held:{key:string;result:Row}|null=null;
onSessionReset(()=>{done=place=cover=held=null;followed=find=busy='';all=false;});
/** How each panel draws itself again. The one on the page is asked: a grid may be drawn and never shown. */
const redraws=new WeakMap<Element,()=>void>();
const benchPatchers=new WeakMap<HTMLElement,(nextHost:BenchHost,affectedPeople?:Set<string>)=>HTMLElement|null>();
export function patchPeopleBench(root:HTMLElement,nextHost:BenchHost,affectedPeople?:Set<string>):HTMLElement|null{
  const fn=benchPatchers.get(root);
  return fn?fn(nextHost,affectedPeople):null;
}
const shownPanel=()=>{const n=document.querySelector('.wg-bench');return n?redraws.get(n):undefined;};
const redraw=()=>shownPanel()?.();
/** A window still showing Everyone. The editable gap marker excludes locked, saving, closed and context sessions. */
export function prepareGap(data:WorkspaceData,hit:HTMLElement,e:MouseEvent){
  if(busy||place||cover||narrow()||!shownPanel()||e.button!==0||e.altKey||
      !hit.matches('.wk-grid button.pchip.gap[data-open="fill"][data-shift][data-move-target]'))return;
  return prepareBenchFill(data,hit.dataset.shift!,e);
}
/** Chooses the place to fill. False where no people panel is drawn: the session panel opens instead. */
export function choosePlace(workspace:string,shift:string,replace=''):boolean{
  const draw=shownPanel();if(!draw||narrow())return false;
  place={workspace,shift,replace};cover=null;done=null;folded=false;all=false;find='';draw();
  // The answers are here: a keyboard goes straight to them, as it does to the session panel.
  if(!document.activeElement?.closest('.wg-bench'))toList();
  return true;
}
/** Everyone's duties again. */
function clearPlace(){place=null;cover=null;done=null;all=false;find='';redraw();kept();}
/** The focus on Find a person, above the list; by touch on the heading, so no keyboard slides over the list. */
function toList(){(!touch()&&document.querySelector<HTMLElement>('.wg-bench .wg-find')||document.querySelector<HTMLElement>('.wg-bench .wg-name'))?.focus({preventScroll:true});}
/** What was pressed is gone with the last list. */
function kept(){if(document.activeElement===document.body)toList();}

const shorten=(n:number)=>String(Math.round(n*10)/10);
/** What the server says of a candidate in one line: the first reason a rule stops them or would warn, or their rest and
 *  what they bring. `alone`: it is worth saying that they do not close the gap (others here do). */
export function candidateLine(c:Row,alone=false):string{
  const supervisor=c.status==='blocked'?'':supervisedBy(c),paired=supervisor?'With '+supervisor:'';
  if(c.status!=='ok')return [c.findings?.length?reasonLines(c)[0].text:'Would break a rule',paired].filter(Boolean).join(' · ');
  return [restFact(c)+(shortRest(c)?' (short)':''),paired,c.can_lead?'Can lead':'',alone&&leavesGap(c)?NOT_ALONE:''].filter(Boolean).join(' · ');
}
/** Everything that tells the choice apart, for the button that makes it: read on hover and on keyboard focus. */
export function candidateTip(c:Row,gap=false):string{
  const supervisor=supervisedBy(c);
  return [...(c.status==='warn'&&c.findings?.length?[reasonLines(c)[0].text]:[]),supervisor?'With '+supervisor:'',restFact(c),...hourFacts(c),c.can_lead?'Can lead':'',gap&&leavesGap(c)?NOT_ALONE:'',shortRest(c)?SHORT_REST:''].filter(Boolean).join(' · ');
}
/** Who fits every rule, then who would add a warning, then who a rule stops; the server's own order within each, after
 *  those who can lead where a team lead is needed (`lead`). */
export function benchOrder(list:readonly Row[],lead=false):{fits:Row[];warned:Row[];stopped:Row[]}{
  const of=(s:string)=>list.filter(c=>c.status===s).sort((a,b)=>lead?Number(!!b.can_lead)-Number(!!a.can_lead):0);
  return {fits:of('ok'),warned:of('warn'),stopped:of('blocked')};
}

const waiting=(words:string)=>el('div',{class:'wg-wait',role:'status'},el('span',{class:'spinner','aria-hidden':'true'}),words);

/** Rows drawn at a time: more than the tallest panel shows. The others follow as it is scrolled. */
const PART=24,ROW=45;

/** `top`: where the panel it replaces was scrolled to. Unset, the grid is drawn first and the people after it. */
export function peopleBench(h:BenchHost,top?:number):HTMLElement{
  const root=el('section',{class:'wg-bench','aria-label':'People'});
  let w=h.data.workspace,{ctx,days,hooks}=h;
  let people=new Map<string,Row>(),services=new Map<string,Row>(),rota:Row[]=[],byPerson=new Map<string,Row[]>(),duties=new Map<string,Duty[]>(),shown=new Set(days),quotaOf=indexQuotas([],days,w);
  const indexData=(nh:BenchHost)=>{
    h=nh;w=h.data.workspace;ctx=h.ctx;days=h.days;hooks=h.hooks;
    people=new Map(ctx.catalogues.people.map(p=>[p.id,p]));services=new Map((ctx.catalogues.services||[]).map(s=>[s.id,s]));
    rota=(hooks.rota||hooks.unfiltered||h.data.shifts) as Row[];
    byPerson=new Map<string,Row[]>();
    for(const s of rota)if(!s.context&&!isClosed(s))for(const p of s.participants as Row[]){const l=byPerson.get(p.person_id);if(l){if(l.at(-1)!==s)l.push(s);}else byPerson.set(p.person_id,[s]);}
    duties=new Map<string,Duty[]>();
    shown=new Set(days);
    quotaOf=indexQuotas(w.validation?.quota_report?.rows||[],days,w);
  };
  indexData(h);
  const mine=(pid:string)=>{let d=duties.get(pid);if(!d)duties.set(pid,d=attendance(byPerson.get(pid)||[],pid));return d;};
  const load=(pid:string):Load=>mine(pid).reduce((sum,d)=>shown.has(h.dayOf(d.s))?{duties:sum.duties+1,hours:sum.hours+d.parts.reduce((n,[a,b])=>n+(b-a)/36e5,0)}:sum,{duties:0,hours:0});
  /** A person's duties and hours on these days, each against its number only where that is of the same work (quotaPair), as in the
   *  Schedule's rows. Any other number stands as the check counted it, and what is shown is said apart. A broken number comes before
   *  one that is kept; where the broken one has none (QuotaMatch), none is shown and the warning says of what it is. */
  const loadNode=(pid:string,work:Load)=>{
    const all=(['duties','hours'] as const).map(k=>{const found=quotaOf(pid,k),m=found?.period?undefined:found,row=m?.row,n=work[k],pair=quotaPair(m,n);
      return {k,row,...pair,n:row&&!pair.same?row.actual:n,also:m?.also};});
    type Count=(typeof all)[number];
    const broken=all.filter(x=>x.over),over=broken.length>0,own=(over?broken:all).find(x=>x.row),apart=all.filter(x=>x.row&&!x.same);
    const warnings=[...(broken.some(x=>x.row)?['over their limit']:[]),...broken.filter(x=>!x.row).map(x=>x.k+' over their limit')];
    const noun=(x:Count,one:boolean)=>x.k==='hours'?'':one?' duty':' duties',against=(x:Count)=>totalText(x.k,x.n,x.row!.amount)+noun(x,false)+alsoPast(x.n,x.also);
    const here=all.map(x=>x.same?against(x):totalText(x.k,work[x.k])+noun(x,work[x.k]===1)).join(' · ');
    const aside=[own&&!own.same?'checked':'',...warnings,own&&!own.same?'shown here: '+totalText(own.k,work[own.k]):''].filter(Boolean).join(', ');
    const node=el('span',{class:'wg-load'+(over?' over':''),'data-tip':[`${here} on these days`,...(apart.length?['checked: '+apart.map(against).join(' · ')]:[]),...warnings].join(' · ')},
      own?totalText(own.k,own.n,own.row!.amount):work.duties?`${work.duties} · ${shorten(work.hours)} h`:'0',aside?el('span',{class:'sr-only'},(own?' ':', ')+aside):null);
    if(own){const bar=el('span',{class:'pg-bar'+(over?' over':''),'aria-hidden':'true'},el('span',{}));(bar.firstChild as HTMLElement).style.setProperty('--fill',String(Math.min(1,own.n/Math.max(1e-9,own.row!.amount))));node.append(bar);}
    return node;};
  const live=()=>hooks.live?.()||h.data,sessionNow=(id:string)=>live().shifts.find(s=>s.id===id&&!s.context);
  const sessionName=(s:Row)=>labelOf(services.get(s.service_ids?.[0]))||String(s.type_snapshot.name);
  const leave=leaveLayer(ctx,h.data,h.key,ctx.me.organisation.timezone,days,true,{});

  // Someone away can also appear under their rank. As in show(), follow only the last drawn occurrence.
  let current:HTMLElement|undefined;
  function markCurrent(line?:HTMLElement){
    current?.removeAttribute('aria-current');
    current=line;
    current?.setAttribute('aria-current','true');
  }
  /** One person's row on the grid's days. `put`: what stands in the chosen session's day. */
  function row(pid:string,name:string,o:{sub:string|HTMLElement;stopped?:boolean;at?:Row;put?:HTMLElement|null;act?:HTMLElement;adds?:(day:string)=>HTMLElement[]}):HTMLElement{
    const work=load(pid),person=people.get(pid),head=el('div',{class:'wg-ph'+(o.stopped?' stopped':''),role:'rowheader'},
      el('span',{class:'wg-pn'},describePerson(el('strong',{class:'truncate',tabindex:-1},bidi(name)),pid,name),typeof o.sub==='string'?el('small',{class:'truncate'},o.sub?bidi(o.sub):''):o.sub),
      o.act||loadNode(pid,work));
    const line=el('div',{class:'wg-pr',role:'row','data-bench-person':pid},head),by=new Map<string,Row[]>();
    if(options.follow&&pid===followed)markCurrent(line);
    for(const d of mine(pid)){const day=h.dayOf(d.s);if(shown.has(day)){const l=by.get(day);if(l)l.push(d.s);else by.set(day,[d.s]);}}
    for(const day of days){
      const here=!!o.at&&h.dayOf(o.at)===day,cell=el('div',{class:'wg-pc'+(here?' here':''),role:'gridcell'},...(by.get(day)||[]).map(s=>{
        const clash=here&&!!o.at&&s.id!==o.at.id&&Date.parse(s.start)<Date.parse(o.at.end)&&Date.parse(s.end)>Date.parse(o.at.start);
        const words=`${s.type_snapshot.name}, ${sessionName(s)}, ${formatDay(day,'UTC')} ${h.time(s)}`;
        return el('button',{type:'button',class:`wg-duty duty-${dutyColour(s)}${clash?' clash':''}`,'data-bench-shift':s.id,'data-person':pid,'aria-label':`${name}: ${words}${clash?', at the same time':''}`,'data-tip':words+(clash?' · at the same time':'')},
          wbIcon(hourIcon(h.hour(s)),12),el('span',{class:'truncate'},bidi(sessionName(s))));}),here&&o.put?o.put:null,...(o.adds?.(day)||[]));
      if(person){if(layers.leave)leave.leave(cell,pid,day);if(layers.wishes)leave.wish(cell,pid,day);}
      line.append(cell);
    }
    return line;
  }
  const heading=(text:string,n:number,help='')=>el('div',{class:'wg-pg',role:'row'},el('strong',{role:'rowheader'},bidi(text),' ',el('small',{},String(n)),help?helpButton('How this list is worked out',help):null));
  const grid=el('div',{class:'wg-pbody',role:'grid','aria-label':'People on the same days'}),scroller=el('div',{class:'wg-pscroll'},leave.status,grid);

  let more:(()=>void)|null=null,/** Draws the next part of a list whatever the scroll; null: all of it is drawn. */whole:(()=>void)|null=null;
  /** Draws a list as far as it is scrolled, so a department of any size opens as fast; the scrollbar is the whole list's. */
  function list(rows:(()=>HTMLElement)[],after?:HTMLElement|null,scrollTop=top||0){
    let at=0;grid.replaceChildren();grid.setAttribute('aria-rowcount',String(rows.length));
    const part=(n:number)=>{const next=rows.slice(at,at+=n).map(make=>make());grid.append(...next);
      const left=Math.max(0,rows.length-at);grid.style.setProperty('--wg-left',left*ROW+'px');
      if(!left){more=whole=null;if(after)grid.append(after);}};
    more=()=>{const need=Math.ceil((scroller.scrollTop+2*scroller.clientHeight)/ROW)-at;if(need>0)part(Math.max(PART,need));};
    whole=()=>part(PART);part(PART+Math.ceil(scrollTop/ROW));
  }
  scroller.addEventListener('scroll',()=>more?.(),{passive:true});
  const wanted=(id:string,name:string)=>{const q=find.trim().toLocaleLowerCase(),p=people.get(id);return !q||`${name} ${p?hooks.code(p):''}`.toLocaleLowerCase().includes(q);};
  // A message replaces the whole list, including rows not yet drawn by scroll or End.
  const clearRows=()=>{more=whole=null;grid.removeAttribute('aria-rowcount');grid.style.removeProperty('--wg-left');};
  const nobody=()=>{clearRows();grid.replaceChildren(el('div',{class:'wg-wait',role:'status'},'No people match this search.'));};
  /** The list again, for what is typed; the box keeps its focus and place. */
  let search=()=>{};
  function everyone(scrollTop=top||0){
    search=everyone;
    const at=days[0],loads=new Map<string,Load>(),of=(id:string)=>{let l=loads.get(id);if(!l)loads.set(id,l=load(id));return l;};
    const ranks=new Map<string,Row[]>(),grouped=options.group==='rank',rankCache=new Map<string,string>();
    const rankOf=(id:string)=>{let r=rankCache.get(id);if(r===undefined){r=rankOn(ctx.catalogues,id,at);rankCache.set(id,r);}return r;};
    for(const p of ctx.catalogues.people)if(p.active!==false&&!p.archived_at&&wanted(p.id,fullNameOf(p))){const r=grouped?rankOf(p.id):'';const l=ranks.get(r);if(l)l.push(p);else ranks.set(r,[p]);}
    const order=(ctx.catalogues.categories||[]).map(c=>String(c.short_code||labelOf(c))),placeIndex=new Map(order.map((r,i)=>[r,i])),place=(r:string)=>placeIndex.get(r)??order.length;
    const full=new Map((ctx.catalogues.categories||[]).map(c=>[String(c.short_code||labelOf(c)),labelOf(c)]));
    const gone=new Map([...away()].filter(([id])=>wanted(id,fullNameOf(people.get(id)!))));
    if(!ranks.size&&!gone.size)return nobody();
    list([...(gone.size?[()=>heading('Away but on duty',gone.size),...[...gone].map(([id,n])=>()=>{const name=fullNameOf(people.get(id)!);
      return row(id,name,{sub:`Away · ${plural(n,'duty','duties')} to cover`,stopped:true,act:coverButton(id,name,n)});})]:[]),...[...ranks].sort((a,b)=>place(a[0])-place(b[0])).flatMap(([rank,members])=>[...(grouped?[()=>heading(full.get(rank)||'No rank',members.length)]:[]),
      ...members.sort((a,b)=>(options.sort==='few'?of(a.id).duties-of(b.id).duties:options.sort==='rank'?place(rankOf(a.id))-place(rankOf(b.id)):0)||fullNameOf(a).localeCompare(fullNameOf(b))).map(p=>()=>row(p.id,fullNameOf(p),{sub:hooks.code(p)}))])],null,scrollTop);
  }
  /** Who is away from a duty they still hold on these days, and how many. */
  function away():Map<string,number>{
    const out=new Map<string,number>(),d=live(),found=new Map<string,Row[]>();
    for(const f of findingsNow(d.workspace))if(f.shift_id){const l=found.get(f.shift_id);if(l)l.push(f);else found.set(f.shift_id,[f]);}
    for(const s of rota)if(!s.context&&!isClosed(s)&&!s.locked&&shown.has(h.dayOf(s)))for(const id of absentFrom(s,String(d.workspace.status),found.get(s.id)||[]))if(people.has(id))out.set(id,(out.get(id)||0)+1);
    return out;
  }
  function coverButton(id:string,name:string,n:number):HTMLElement{
    const b=button(n>1?`Cover all ${n}`:'Cover',()=>{cover={workspace:w.id,person:id};place=null;done=null;find='';redraw();kept();},'secondary small');
    b.setAttribute('aria-label',`${b.textContent}: ${name}`);return b;}
  const fillPlace=(s:Row,replace:string)=>{if(!choosePlace(w.id,s.id,replace))h.fill(s,replace||undefined);};
  const found=(shift:string)=>findingsNow(live().workspace).filter(f=>f.shift_id===shift);
  /** Who the place needs: what the one leaving did for the others, or what the check says is missing. */
  const needs=(shift:Row,leaving?:Row):string=>leaving?.team_lead?'Team lead':leaving&&(shift.participants as Row[]).some(p=>p.supervisor_person_id===leaving.person_id)?'Supervisor':lacking(found(shift.id));
  const problems=()=>resolveQueue(live(),null).filter(i=>!i.shift.locked);
  const next=button('Next to fix',()=>{const list=problems(),i=list.findIndex(x=>x.shift.id===place?.shift&&(x.assignment||'')===place.replace),to=list[(i+1)%list.length];
    if(!to)return;if(!days.includes(h.dayOf(to.shift)))hooks.onResolveMove?.(to.shift);fillPlace(to.shift,to.assignment||'');},'secondary small');
  const fold=el('button',{type:'button',class:'icon-button bare','aria-expanded':String(!folded),'aria-label':folded?'Show people':'Hide people','data-tip':folded?'Show people':'Hide people'},wbIcon(folded?'chevron-up':'chevron-down'));
  fold.addEventListener('click',()=>{folded=!folded;redraw();document.querySelector<HTMLElement>('.wg-bench .wg-mid>.icon-button')?.focus();});
  const title=el('div',{class:'wg-title'}),bar=el('div',{class:'wg-mid'},title,el('span',{class:'wg-gap'}));

  const chosen=place&&place.workspace===w.id?sessionNow(place.shift):undefined;
  const leaving=chosen&&place!.replace?(chosen.participants as unknown as Row[]).find(p=>p.id===place!.replace):undefined;
  if(place&&(!chosen||isClosed(chosen)||chosen.locked||place.replace&&!leaving))place=null;
  let fillBody:(()=>void)|null=null;
  if(cover&&cover.workspace!==w.id)cover=null;
  if(cover){
    const who=people.get(cover.person),name=fullNameOf(who!);
    title.append(iconTile('users'),describePerson(el('strong',{class:'wg-name truncate',tabindex:-1},'Cover for ',bidi(name)),cover.person,name));
    bar.append(button('Everyone',clearPlace,'secondary small'));
    const person=cover.person;if(!folded)fillBody=()=>planned(person,name);
  }else if(chosen&&place){
    const open=openPlaces(coverOf(live()).get(chosen.id)),who=leaving?people.get(leaving.person_id):undefined,what=`${sessionName(chosen)}, ${formatDay(h.dayOf(chosen),'UTC')} ${h.time(chosen)}`;
    const name=el('button',{type:'button',class:'wg-name','aria-label':`${what}. Open the session`},iconTile(hourIcon(h.hour(chosen))),el('strong',{class:'truncate'},bidi(sessionName(chosen)),`, ${formatDay(h.dayOf(chosen),'UTC')} ${h.time(chosen)}`));
    name.addEventListener('click',()=>h.session(chosen));title.append(name,el('span',{class:'wg-say'},[who?absentFrom(chosen,String(live().workspace.status),found(chosen.id)).has(who.id)?`${isolate(fullNameOf(who))} is away`:`Instead of ${isolate(fullNameOf(who))}`:open?`${open} open ${open===1?'place':'places'}`:place.more?'Every place is filled, this is one more':'Every place is filled',needs(chosen,leaving)?`${needs(chosen,leaving)} needed`:''].filter(Boolean).join(' · ')));
    const more=leaving?away().get(leaving.person_id)||0:0;
    if(who&&more>1)bar.append(coverButton(who.id,fullNameOf(who),more));
    bar.append(button('Everyone',clearPlace,'secondary small'));
    if(!folded)fillBody=()=>choose(chosen);
  }else{
    title.append(el('span',{class:'wg-name',tabindex:-1},wbIcon('users'),el('strong',{},'People')));
    if(!folded)fillBody=everyone;
  }
  if(!cover&&!folded){
    const box=panelSearch('Find a person','Find a person',q=>{find=q;scroller.scrollTop=0;search();},'wg-find');
    box.value=find;box.dataset.focusKey='wg:find';
    // After Put, kept() returns the keyboard here. That focus alone must not hold the check's redraw.
    if(done?.workspace===w.id&&done.issues===null&&!find){
      box.dataset.benchIdle='';
      const touched=()=>{delete box.dataset.benchIdle;};
      for(const event of ['pointerdown','compositionstart','beforeinput','input','blur'])box.addEventListener(event,touched,{once:true});
    }
    title.after(box);
  }
  if(problems().length)bar.append(next);bar.append(fold);

  /** Everybody for a session whose places are filled: one more than it needs. */
  function another(shift:string){place={workspace:w.id,shift,replace:'',more:true};cover=null;done=null;all=false;find='';redraw();kept();}
  /** The last save, and what it left: the save's own count, then the whole rota's check once it is in. */
  function doneLine():HTMLElement|null{
    if(done?.workspace!==w.id)return null;
    const s=sessionNow(done.shift);if(!s||!s.participants.some(p=>p.person_id===done!.person)){done=null;return null;}
    const now=live().workspace,v=now.validation,read=Number(now.revision)>=done.revision&&!serverChecking(v),checked=read&&hooks.fresh,c=coverOf(live()).get(s.id);
    const count=checked?v?.error_count:read?undefined:done.issues,full=checked&&!!c&&!c.open&&!place&&!cover;
    return el('div',{class:'wg-done',role:'status'},wbIcon('check'),el('span',{class:'truncate'},bidi(done.who),done.replaced?' replaces ':' added to ',bidi(done.replaced||done.duty||''),'.',full?' Every place is filled.':'',count===undefined?'':count===null?' Checking the rest of the rota…':rotaWords(count)),
      full&&!isClosed(s)&&!s.locked?button('Add another person anyway',()=>another(s.id),'ghost small'):null);}

  /** The plan for everything someone away still holds: each person who would take a duty, on the grid's days. */
  function planned(id:string,name:string){
    grid.replaceChildren(waiting('Finding cover for every duty…'));
    const session=(shift:string)=>rota.find(s=>s.id===shift),when=(s:Row)=>`${sessionName(s)}, ${formatDay(h.dayOf(s),'UTC')} ${h.time(s)}`;
    const draw=(plan:CoverPlan)=>{
      if(!plan.rows.length){grid.replaceChildren(el('div',{class:'wg-wait'},`${isolate(name)} has no duty left to cover.`));return;}
      const choice=(s:Row,r:CoverRow,words:string)=>{const b=el('button',{type:'button',class:'wg-put'+(leftToChoose(r).length||r.status==='warn'?' warn':''),'aria-label':`${words}: ${when(s)}. Choose someone else`,'data-tip':`${when(s)} · choose someone else`},wbIcon(hourIcon(h.hour(s)),12),el('span',{class:'truncate'},bidi(words)));
        b.addEventListener('click',()=>fillPlace(s,r.assignment_id!));return b;};
      const takes=new Map<string,Row[]>(),names=new Map<string,string>(),left:HTMLElement[]=[],hidden=new Map<string,number>();
      for(const r of plan.rows){const s=session(r.shift_id);
        if(!r.replacement_id){left.push(row(id,name,{sub:r.why||'No one free',stopped:true,at:s,put:s&&r.assignment_id?choice(s,r,'Choose'):null}));continue;}
        names.set(r.replacement_id,r.replacement_name||'');const tl=takes.get(r.replacement_id);if(s){if(tl)tl.push(s);else takes.set(r.replacement_id,[s]);}else if(!tl)takes.set(r.replacement_id,[]);
        if(!s||!shown.has(h.dayOf(s)))hidden.set(r.replacement_id,(hidden.get(r.replacement_id)||0)+1);}
      const seat=new Map(plan.rows.map(r=>[r.shift_id,r]));
      const line=([pid,list]:[string,Row[]])=>{const n=plan.rows.filter(r=>r.replacement_id===pid).length,off=hidden.get(pid)||0,left=[...new Set(plan.rows.filter(r=>r.replacement_id===pid).flatMap(leftToChoose))];
        return row(pid,names.get(pid)||'',{sub:[`Takes ${plural(n,'duty','duties')}`,off?`${off} on other days`:'',plan.rows.some(r=>r.replacement_id===pid&&r.team_lead)?'leads the team':'',left.length?`nobody free can be ${left.join(' or ')}`:'',...new Set(plan.rows.filter(r=>r.replacement_id===pid&&r.status==='warn').map(r=>`Warning: ${r.findings?.[0]?findingWords(r.findings[0]):'breaks a preference'}`))].filter(Boolean).join(' · '),
          adds:day=>list.filter(s=>h.dayOf(s)===day&&seat.get(s.id)?.assignment_id).map(s=>choice(s,seat.get(s.id)!,sessionName(s)))});};
      grid.replaceChildren(...[...takes].map(line),...(left.length?[heading('No one free for these',left.length),...left]:[]));
      const apply=button(`Cover ${plan.found} of ${plan.rows.length}`,async()=>{
        grid.setAttribute('aria-busy','true');
        try{
          const saved=await applyCover(plan,name),fix=((saved.issues?.added||[]) as Row[]).filter(f=>f.severity==='error').length;cover=null;
          notify(`${plural(plan.found,'duty','duties')} covered${left.length?` · ${left.length} still to cover`:''}${fix?` · ${plural(fix,'new check')} to fix`:''}.`,fix?'warning':'success',undefined,undefined,undefined,{undoOnWarning:true});
          await hooks.refresh();}
        catch(e){grid.removeAttribute('aria-busy');throw e;}
      },'primary small',{disabled:!plan.found,why:'No one free can take these.'});
      title.append(el('span',{class:'wg-say'},'Nothing is saved until you press Cover'));bar.insertBefore(apply,fold);
    };
    void planCover(w.id,id,Number(live().workspace.revision)).then(plan=>{if(alive(grid))draw(plan);}).catch(e=>{if(alive(grid))
      grid.replaceChildren(needsCheck(e)
        ?el('div',{class:'wg-wait',role:'status'},'The rota changed since its last check. Check it to see who can cover.',button('Check now',async()=>{await checkFirst(w.id);await hooks.refresh();},'secondary small'))
        :el('div',{class:'wg-wait',role:'alert'},(e as Error).message,button('Try again',()=>redraw(),'secondary small')));});
  }
  function choose(shift:Row){
    // Nobody more is needed, only one of them named to lead: that is chosen on the session.
    if(!place!.replace&&!place!.more&&!openPlaces(coverOf(live()).get(shift.id))&&needs(shift)==='Team lead'){
      grid.replaceChildren(el('div',{class:'wg-wait',role:'row'},el('span',{role:'gridcell'},'Every place is filled, and nobody on it leads the team. ',button('Choose team lead',()=>h.fill(shift),'secondary small'),' ',button('Add another person anyway',()=>another(shift.id),'ghost small'))));return;}
    if(busy===`${w.id}:${shift.id}`){grid.replaceChildren(waiting('Saving…'));return;}
    const ask=benchFill(hooks,live(),shift,place!.replace,leaving?fullNameOf(people.get(leaving.person_id)):'');
    let final=false;const gap=!leaving&&!!openPlaces(coverOf(live()).get(shift.id)),need=needs(shift,place!.replace?(shift.participants as Row[]).find(p=>p.id===place!.replace):undefined);const key=`${w.id}:${shift.id}:${place!.replace}`;
    const put=(c:Row,result:Row,tone:'ok'|'warn')=>{
      const name=String(c.display_name||''),plan=c.supervision,pick=plan&&!plan.proposal&&plan.choices?.length>0;
      const b=el('button',{type:'button',class:'wg-put'+(tone==='warn'?' warn':''),'data-tip':candidateTip(c,gap),'aria-label':pick?`Choose who supervises ${name}`:`Put ${name} here${tone==='warn'?', with a warning':''}`},
        wbIcon('plus',12),pick?'Choose supervisor':leaving?'Replace':'Put here');
      b.addEventListener('click',()=>{if(!b.isConnected||busy||grid.getAttribute('aria-busy')==='true')return;
        if(pick){h.fill(shift,place?.replace||undefined,name);return;}
        busy=`${w.id}:${shift.id}`;grid.setAttribute('aria-busy','true');b.replaceChildren(el('span',{class:'spinner','aria-hidden':'true'}),'Saving…');
        void ask.assign(c,result).then(saved=>{
          // The next open place of the same session, or everyone again: never a place that is filled now.
          if(saved)done={workspace:w.id,shift:shift.id,person:c.person_id,who:name,replaced:leaving?fullNameOf(people.get(leaving.person_id)):undefined,duty:leaving?undefined:shift.type_snapshot.name,issues:saved.issues,revision:saved.revision};
          if(saved&&place?.shift===shift.id&&(place.replace||place.more||c.fills===true&&openPlaces(coverOf(live()).get(shift.id))<=1)){place=null;find='';}
          // Drawn again at once, so the same place is never offered twice; a list still on the page asks afresh.
          busy='';grid.removeAttribute('aria-busy');redraw();kept();}).catch(e=>{busy='';reportError(e);});});
      return b;};
    const stop=(c:Row)=>{const name=String(c.display_name||''),why=candidateLine(c),b=el('button',{type:'button',class:'wg-stop','aria-label':`${name}: ${why}. See why`,'data-tip':(c.findings||[]).map(findingWords).join(' · ')||why},el('span',{class:'truncate'},'Why'));
      b.addEventListener('click',()=>h.fill(shift,place?.replace||undefined,name));return b;};
    /** The second line: their rank and the server's facts; a short break is marked, and more warnings open from "+N more", which takes the place of the rank. */
    const said=(c:Row,rank:string,alone:boolean):string|HTMLElement=>{
      const words=[rank,candidateLine(c,alone)].filter(Boolean).join(' · '),more=c.status==='warn'&&c.findings?.length?reasonLines(c).length-1+reasonsCut(c):0;
      if(more)return el('span',{class:'wg-sub'},el('small',{class:'truncate'},candidateLine(c)),moreReasons(c,1,String(c.display_name||''),['warning','warnings']));
      if(c.status!=='ok'||!shortRest(c))return words;
      const rest=restFact(c)+' (short)',[before,after]=words.split(rest);
      return el('small',{class:'truncate'},before,el('span',{class:'wg-short','data-tip':SHORT_REST},rest),after);};
    const draw=(result:Row)=>{
      const basis=String(result.basis||'');
      search=()=>draw(result);
      if(result.replace_refusal){clearRows();grid.replaceChildren(el('div',{class:'wg-wait'},`${result.replace_refusal}.`));return;}
      const {fits,warned,stopped}=benchOrder((result.candidates||[]).filter((c:Row)=>wanted(c.person_id,String(c.display_name||''))),need==='Team lead'),every=!!find||options.show==='all',limit=all||find?Infinity:LISTED,rank=(c:Row)=>rankOn(ctx.catalogues,c.person_id,h.dayOf(shift));
      const cut=<T,>(l:T[])=>l.slice(0,limit),someFill=gap&&[...fits,...warned].some(c=>c.fills),noLead=!find&&need==='Team lead'&&final&&![...fits,...warned].some(c=>c.can_lead);
      const line=(c:Row,o:{put:HTMLElement;stopped?:boolean})=>row(c.person_id,String(c.display_name||''),{sub:said(c,o.stopped?'':rank(c),someFill),stopped:o.stopped,at:shift,put:o.put});
      const rows=[...(noLead?[()=>el('div',{class:'wg-wait',role:'row'},el('span',{role:'gridcell'},'Nobody free can lead. Someone put here still leaves the team lead to choose.'))]:[]),...(fits.length?[()=>heading(leaving?'Can take over':'Can work this session',fits.length,basis)]:[]),...cut(fits).map(c=>()=>line(c,{put:put(c,result,'ok')})),...(warned.length?[()=>heading('Would add a warning',warned.length,fits.length?'':basis)]:[]),...cut(warned).map(c=>()=>line(c,{put:put(c,result,'warn')})),
        ...(stopped.length&&every?[()=>heading(find||fits.length+warned.length?'A rule stops them':'Nobody fits every rule',stopped.length,fits.length+warned.length?'':basis)]:[]),...(every?cut(stopped):[]).map(c=>()=>line(c,{put:stop(c),stopped:true}))];
      if(!rows.length&&final&&find)return nobody();
      if(!rows.length&&final){clearRows();grid.replaceChildren(el('div',{class:'wg-wait'},'Nobody fits every rule.'));return;}
      list(rows,!final?el('div',{class:'wg-wait',role:'status'},'Still checking others…')
        :Math.max(fits.length,warned.length,every?stopped.length:0)>limit?el('div',{class:'wg-wait'},button(`Show all ${fits.length+warned.length+(every?stopped.length:0)}`,()=>{all=true;draw(result);},'ghost small')):null);
    };
    const page=(rows:Row|null)=>{
      if(final||held?.key===key)return;
      if(rows)return draw(rows);
      search=()=>{};clearRows();
      grid.replaceChildren(el('div',{class:'wg-wait'},elapsed('Finding who can work it',ask.held.started)));
    };
    ask.held.on.add(page);
    if(held?.key===key){draw(held.result);grid.setAttribute('aria-busy','true');}
    else page(ask.held.page);
    ask.held.final.then(r=>{final=true;ask.held.on.delete(page);held={key,result:r};grid.removeAttribute('aria-busy');draw(r);}).catch(e=>{ask.held.on.delete(page);search=()=>{};clearRows();grid.removeAttribute('aria-busy');
      if((e as {code?:string}).code==='STOPPED'||!alive(grid))return;
      if(held?.key===key)held=null;
      grid.replaceChildren(el('div',{class:'wg-wait',role:'alert'},(e as Error).message,button('Try again',()=>{ask.forget();redraw();},'secondary small')));});
  }

  // A duty opens as it does on the grid.
  grid.addEventListener('click',e=>{const b=(e.target as Element).closest<HTMLElement>('[data-bench-shift]');if(!b)return;
    const s=sessionNow(b.dataset.benchShift!),p=(s?.participants as Row[]|undefined)?.find(x=>x.person_id===b.dataset.person);if(s&&p)h.person(s,p.id);});
  // End reaches the whole list, drawn yet or not. For a place it goes to the last person and Home to the first: a row there is one answer.
  scroller.addEventListener('keydown',e=>{if(e.key!=='End'&&e.key!=='Home'||!place&&!e.ctrlKey)return;
    if(e.key==='End')while(whole)whole();if(!place)return;
    const rows=[...grid.querySelectorAll<HTMLElement>('[data-bench-person]')],to=e.key==='End'?rows.at(-1):rows[0];if(!to)return;
    e.preventDefault();e.stopPropagation();(to.querySelector<HTMLElement>('.wg-put')||to.querySelector<HTMLElement>('.wg-ph strong'))?.focus();},true);
  /** Whoever is pressed on the grid is brought into the list, drawn as far as they are. */
  const show=(id:string)=>{const row=()=>[...grid.querySelectorAll<HTMLElement>('[data-bench-person]')].filter(r=>r.dataset.benchPerson===id).at(-1);
    let r=row();while(!r&&whole){whole();r=row();}markCurrent(r);if(!r)return;
    const top=r.offsetTop-ROW,end=r.offsetTop+r.offsetHeight-scroller.clientHeight;
    if(scroller.scrollTop>top)scroller.scrollTop=top;else if(scroller.scrollTop<end)scroller.scrollTop=end;};
  const main=h.grid;
  const press=(e:Event)=>{if(!alive(scroller)){main.removeEventListener('click',press);return;}
    done=null;root.querySelector('.wg-done')?.remove();
    const id=options.follow&&(e.target as Element).closest<HTMLElement>('.pchip[data-person]')?.dataset.person;
    if(id&&people.has(id)){followed=id;show(id);}};
  main.addEventListener('click',press);
  root.append(grip(root),bar);if(!folded){const line=doneLine();if(line)root.append(line);root.append(scroller);roving(grid,scroller);}
  root.classList.toggle('folded',folded);root.classList.toggle('right',options.pos==='right');root.style.setProperty('--wg-share',String(options.height/100));root.style.setProperty('--wg-side',options.width+'px');
  // When fixing: out of the way until a place or somebody to cover is chosen.
  root.hidden=options.on==='auto'&&!place&&!cover;
  // The same columns as the grid above, and they scroll sideways together.
  let lastCols='',lastWidth='';
  const follow=(measuredWidth?:number)=>{const at=main.parentElement;if(!at||!alive(scroller))return;
    const cols=getComputedStyle(main).gridTemplateColumns;
    if(cols&&cols!=='none'&&cols!==lastCols){lastCols=cols;grid.style.setProperty('--wg-cols',cols);}
    const w=(measuredWidth??main.offsetWidth)+'px';
    if(w!==lastWidth){lastWidth=w;grid.style.setProperty('--wg-width',w);}};
  // First laid out: the grid is on the page, so the people can follow. A grid drawn and never shown draws none.
  const start=()=>{const run=fillBody;fillBody=null;run?.();};
  let scrollY=top||0;
  const gone=new AbortController(),unsize=observeSize(main,(_el,sz)=>{follow(sz.width);if(fillBody)setTimeout(start);});
  scroller.addEventListener('scroll',()=>{scrollY=scroller.scrollTop;},{passive:true,signal:gone.signal});
  queueMicrotask(()=>{const at=main.parentElement;if(!at||gone.signal.aborted)return;let from:HTMLElement|null=null;
    const join=(a:HTMLElement,b:HTMLElement)=>a.addEventListener('scroll',()=>{if(from===a){from=null;return;}if(b.scrollLeft!==a.scrollLeft){from=b;b.scrollLeft=a.scrollLeft;}},{passive:true,signal:gone.signal});
    join(at,scroller);join(scroller,at);if(at.scrollLeft)scroller.scrollLeft=at.scrollLeft;});
  const dispose=()=>{gone.abort();unsize();main.removeEventListener('click',press);};
  redraws.set(root,()=>{dispose();const was=place||cover?0:scroller.scrollTop,fresh=peopleBench(h,was);keepFocus(root,()=>root.replaceWith(fresh));fresh.querySelector('.wg-pscroll')?.scrollTo({top:was});});
  const replaceBench=(nextHost:BenchHost)=>{
    dispose();
    const was=place||cover?0:scrollY,fresh=peopleBench(nextHost,was);
    keepFocus(root,()=>root.replaceWith(fresh));
    if(was)fresh.querySelector('.wg-pscroll')?.scrollTo({top:was});
    return fresh;
  };
  benchPatchers.set(root,(nextHost,affectedPeople)=>{
    if(!root.isConnected){dispose();return null;}
    if(root.hidden&&options.on==='auto'&&!place&&!cover){indexData(nextHost);return root;}
    // Only an already drawn Everyone list can reuse rows. A replacement indexes the new rota itself.
    if(place||cover||folded||done||search!==everyone||!affectedPeople)return replaceBench(nextHost);
    const prevAway=away();
    // A change to the away list or an affected person already on it both require a redraw.
    if(prevAway.size&&[...affectedPeople].some(pid=>prevAway.has(pid)))return replaceBench(nextHost);
    const prevDutyCounts=options.sort==='few'?new Map([...affectedPeople].map(pid=>[pid,load(pid).duties])):null;
    indexData(nextHost);
    const nextAway=away();
    const sameAway=prevAway.size===nextAway.size&&[...prevAway].every(([k,v])=>nextAway.get(k)===v);
    if(sameAway){
      const changedOrder=prevDutyCounts?[...prevDutyCounts].filter(([pid,n])=>load(pid).duties!==n).map(([pid])=>pid):[];
      const canReorderInPlace=()=>{
        if(!changedOrder.length)return true;
        if(!more)return true;
        // Under virtualization, a person's group can be reordered in place only when every row in their group is rendered
        // (i.e. a following group heading is already in the DOM).
        const rendered=[...grid.querySelectorAll<HTMLElement>('[data-bench-person]')];
        const lastRendered=rendered.at(-1),lastPid=lastRendered?.dataset.benchPerson||'';
        const lastDuties=lastPid?load(lastPid).duties:Infinity;
        return changedOrder.every(pid=>{
          const rows=rendered.filter(r=>r.dataset.benchPerson===pid);
          // A person in the unrendered virtualized tail whose row is not in DOM does not need an eager bench rebuild
          // unless they could now sort ahead of the last rendered row.
          if(!rows.length)return !rendered.length||load(pid).duties>lastDuties;
          return rows.every(r=>{
            let cur=r.nextElementSibling;
            while(cur){if(cur.classList.contains('wg-pg'))return true;cur=cur.nextElementSibling;}
            // In the last (or ungrouped) virtualized section, reordering in place stays exact whenever the person
            // still sorts strictly ahead of the virtualized tail boundary.
            return load(pid).duties<lastDuties;
          });
        });
      };
      if(canReorderInPlace()){
        const loadCache=new Map<string,number>(),dutiesOf=(id:string)=>{let n=loadCache.get(id);if(n===undefined){n=load(id).duties;loadCache.set(id,n);}return n;};
        const changedSet=new Set(changedOrder);
        for(const pid of affectedPeople){
          const p=people.get(pid);
          if(!p)continue;
          const myName=fullNameOf(p);
          for(const oldRow of [...grid.querySelectorAll<HTMLElement>(`[data-bench-person="${CSS.escape(pid)}"]`)]){
            const nextRow=row(pid,myName,{sub:hooks.code(p)});
            keepFocus(oldRow,()=>oldRow.replaceWith(nextRow));
            if(changedSet.has(pid)){
              const myDuties=dutiesOf(pid);
              // Find the boundaries of this row's group (between .wg-pg headings).
              let start:Element|null=nextRow.previousElementSibling;
              while(start&&!start.classList.contains('wg-pg'))start=start.previousElementSibling;
              let cur:Element|null=start?start.nextElementSibling:grid.firstElementChild;
              let before:Element|null=null,endHeading:Element|null=null;
              while(cur&&!cur.classList.contains('wg-pg')){
                if(cur!==nextRow){
                  const sibId=(cur as HTMLElement).dataset.benchPerson||'';
                  const sibP=people.get(sibId);
                  if(sibP&&((dutiesOf(sibId)-myDuties)||fullNameOf(sibP).localeCompare(myName))>0){before=cur;break;}
                }
                cur=cur.nextElementSibling;
              }
              if(!before){endHeading=cur;while(endHeading&&!endHeading.classList.contains('wg-pg'))endHeading=endHeading.nextElementSibling;}
              const target=before||endHeading;
              if(target!==nextRow.nextElementSibling)keepFocus(nextRow,()=>{if(target)grid.insertBefore(nextRow,target);else grid.append(nextRow);});
            }
          }
        }
        return root;
      }
      // Virtualized tail needs re-sorting: redraw the list in place without tearing down the bench shell, ResizeObserver,
      // scroll sync, or resolveQueue. Use passively tracked scrollY to avoid forcing a synchronous grid layout.
      const was=scrollY;
      keepFocus(grid,()=>everyone(was));
      if(was)scroller.scrollTop=was;
      return root;
    }
    return replaceBench(nextHost);
  });
  if(top!==undefined)start();
  return root;
}
/** The least and most of the page's height it takes, per cent (the settings' own limits). */
const LOW=18,HIGH=78;
/** The edge between the grid and the people panel: drag it, or ↑ ↓ Home End while it has the focus; double-click puts it back. */
function grip(root:HTMLElement):HTMLElement{
  const n=el('div',{class:'wg-grip',role:'separator','aria-orientation':'horizontal',tabindex:0,'aria-label':'Height of the people panel','aria-valuemin':LOW,'aria-valuemax':HIGH,'aria-valuenow':options.height});let now=options.height;
  const set=(v:number)=>{now=Math.round(Math.min(HIGH,Math.max(LOW,v)));root.style.setProperty('--wg-share',String(now/100));n.setAttribute('aria-valuenow',String(now));},keep=()=>{options={...options,height:now};keepHeight?.(now);};
  n.addEventListener('dblclick',()=>{set(40);keep();});
  n.addEventListener('keydown',e=>{const by=e.key==='ArrowUp'?5:e.key==='ArrowDown'?-5:e.key==='Home'?-HIGH:e.key==='End'?HIGH:0;if(!by)return;e.preventDefault();set(now+by);keep();});
  n.addEventListener('pointerdown',e=>{const box=root.parentElement?.getBoundingClientRect();if(!box||!box.height)return;e.preventDefault();n.setPointerCapture(e.pointerId);
    const move=(m:PointerEvent)=>set((box.bottom-m.clientY)/box.height*100);
    n.addEventListener('pointermove',move);n.addEventListener('pointerup',()=>{n.removeEventListener('pointermove',move);keep();},{once:true});});
  return n;
}
