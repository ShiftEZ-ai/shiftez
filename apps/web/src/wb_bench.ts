/** The people panel under the new Schedule's grid, on the same days: who can take the chosen place, who a rule stops and
 *  why, and everyone's duties. Its answers are the server's (fill-options); it changes nothing by itself but the place
 *  chosen, and saves through the same checked edit as the session panel. */
import {button,el,formatDay,labelOf,reportError,type Legend} from './dom.js';
import type {Context} from './forms.js';
import {observeSize} from './loading.js';
import {fullNameOf} from './person_label.js';
import {leaveLayer} from './planner_people.js';
import {isClosed} from './planner_logic.js';
import {attendance,benchFill,coverOf,dutyColour,openPlaces,resolveQueue,type Duty,type WeekHooks} from './planner_week.js';
import {sayFinding as findingWords} from './findings.js';
import {rankOn} from './team_view.js';
import {hourIcon,iconTile} from './wb_grid.js';
import {wbIcon} from './wb_icons.js';
import type {Row as Saved,WorkspaceData} from './types.js';

type Row=Saved&Record<string,any>;

/** The grid it stands under, as drawn now. */
export type BenchHost={ctx:Context;data:WorkspaceData;days:string[];hooks:WeekHooks;key:Legend;grid:HTMLElement;
  dayOf:(s:Row)=>string;hour:(s:Row)=>number;time:(s:Row)=>string;
  /** The session panel, for what this panel does not do: a rule's exception, a supervisor to choose, the session itself. */
  session:(shift:Row)=>void;person:(shift:Row,assignment:string)=>void;fill:(shift:Row,replace?:string,q?:string)=>void};
type Place={workspace:string;shift:string;replace:string};
type Load={duties:number;hours:number};

// Kept while the page is open: the place chosen, whether the panel is folded, and its height (share of the space).
let place:Place|null=null,folded=false,share=.4;
/** How many people a chosen place lists before "Show all". */
const LISTED=40;
let all=false;
/** The last answer for a place: it stays readable while the rota's next revision is asked about. */
let held:{key:string;result:Row}|null=null;
let redraw:(()=>void)|null=null;
/** Chooses the place to fill. False where no people panel is drawn: the session panel opens instead. */
export function choosePlace(workspace:string,shift:string,replace=''):boolean{
  if(!redraw)return false;
  place={workspace,shift,replace};folded=false;all=false;redraw();return true;
}
/** Everyone's duties again. */
function clearPlace(){place=null;all=false;redraw?.();}

const shorten=(n:number)=>String(Math.round(n*10)/10);
/** What the server says of a candidate in one line: the first reason a rule stops them, or what they would work. */
export function candidateLine(c:Row):string{
  if(c.status!=='ok')return c.findings?.length?findingWords(c.findings[0]):'Would break a rule';
  const rest=c.rest_before_hours;
  return [rest==null?'No earlier duty':rest>=48?`Off ${Math.round(rest/24)} days before`:`Rested ${Math.round(rest)} h`,c.can_lead?'Can lead':''].filter(Boolean).join(' · ');
}
/** Who fits every rule, then who would add a warning, then who a rule stops; the server's own order within each. */
export function benchOrder(list:readonly Row[]):{fits:Row[];warned:Row[];stopped:Row[]}{
  const of=(s:string)=>list.filter(c=>c.status===s);
  return {fits:of('ok'),warned:of('warn'),stopped:of('blocked')};
}

export function peopleBench(h:BenchHost):HTMLElement{
  const root=el('section',{class:'wg-bench','aria-label':'People'}),w=h.data.workspace,{ctx,days,hooks}=h;
  const people=new Map(ctx.catalogues.people.map(p=>[p.id,p])),services=new Map((ctx.catalogues.services||[]).map(s=>[s.id,s]));
  const rota=(hooks.rota||hooks.unfiltered||h.data.shifts) as Row[];
  // Each person's duties, read once for the rota: 160 rows by a month of days never scan the sessions again.
  const byPerson=new Map<string,Row[]>();
  for(const s of rota)if(!s.context&&!isClosed(s))for(const p of s.participants as Row[]){const l=byPerson.get(p.person_id);if(l){if(l.at(-1)!==s)l.push(s);}else byPerson.set(p.person_id,[s]);}
  const duties=new Map<string,Duty[]>(),mine=(pid:string)=>{let d=duties.get(pid);if(!d)duties.set(pid,d=attendance(byPerson.get(pid)||[],pid));return d;};
  const shown=new Set(days);
  const load=(pid:string):Load=>mine(pid).reduce((sum,d)=>shown.has(h.dayOf(d.s))?{duties:sum.duties+1,hours:sum.hours+d.parts.reduce((n,[a,b])=>n+(b-a)/36e5,0)}:sum,{duties:0,hours:0});
  const live=()=>hooks.live?.()||h.data,sessionNow=(id:string)=>live().shifts.find(s=>s.id===id&&!s.context);
  const sessionName=(s:Row)=>labelOf(services.get(s.service_ids?.[0]))||String(s.type_snapshot.name);
  const leave=leaveLayer(ctx,h.data,h.key,ctx.me.organisation.timezone,days,true,{});

  /** One person's row on the grid's days. `put`: what stands in the chosen session's day. */
  function row(pid:string,name:string,o:{sub:string;stopped?:boolean;at?:Row;put?:HTMLElement|null}):HTMLElement{
    const work=load(pid),person=people.get(pid),head=el('div',{class:'wg-ph'+(o.stopped?' stopped':''),role:'rowheader'},
      el('span',{class:'wg-pn'},el('strong',{class:'truncate'},name),el('small',{class:'truncate'},o.sub)),
      el('span',{class:'wg-load','data-tip':`${work.duties} ${work.duties===1?'duty':'duties'} · ${shorten(work.hours)} h on these days`},work.duties?`${work.duties} · ${shorten(work.hours)} h`:'0'));
    const line=el('div',{class:'wg-pr',role:'row','data-bench-person':pid},head),by=new Map<string,Row[]>();
    for(const d of mine(pid)){const day=h.dayOf(d.s);if(shown.has(day))by.set(day,[...(by.get(day)||[]),d.s]);}
    for(const day of days){
      const here=!!o.at&&h.dayOf(o.at)===day,cell=el('div',{class:'wg-pc'+(here?' here':''),role:'gridcell'},...(by.get(day)||[]).map(s=>{
        const clash=here&&!!o.at&&s.id!==o.at.id&&Date.parse(s.start)<Date.parse(o.at.end)&&Date.parse(s.end)>Date.parse(o.at.start);
        const words=`${s.type_snapshot.name}, ${sessionName(s)}, ${formatDay(day,'UTC')} ${h.time(s)}`;
        return el('button',{type:'button',class:`wg-duty duty-${dutyColour(s)}${clash?' clash':''}`,'data-bench-shift':s.id,'data-person':pid,'aria-label':`${name}: ${words}${clash?', at the same time':''}`,'data-tip':words+(clash?' · at the same time':'')},
          wbIcon(hourIcon(h.hour(s)),12),el('span',{class:'truncate'},sessionName(s)));}),here&&o.put?o.put:null);
      if(person){leave.leave(cell,pid,day);leave.wish(cell,pid,day);}
      line.append(cell);
    }
    return line;
  }
  const heading=(text:string,n:number)=>el('div',{class:'wg-pg',role:'row'},el('strong',{role:'rowheader'},text,' ',el('small',{},String(n))));
  const body=el('div',{class:'wg-pbody',role:'grid','aria-label':'People on the same days'}),scroller=el('div',{class:'wg-pscroll'},leave.status,body);

  function everyone(){
    const at=days[0],loads=new Map<string,Load>(),of=(id:string)=>{let l=loads.get(id);if(!l)loads.set(id,l=load(id));return l;};
    const ranks=new Map<string,Row[]>();
    for(const p of ctx.catalogues.people)if(p.active!==false&&!p.archived_at){const r=rankOn(ctx.catalogues,p.id,at);ranks.set(r,[...(ranks.get(r)||[]),p]);}
    const order=(ctx.catalogues.categories||[]).map(c=>String(c.short_code||labelOf(c))),place=(r:string)=>{const i=order.indexOf(r);return i<0?order.length:i;};
    const full=new Map((ctx.catalogues.categories||[]).map(c=>[String(c.short_code||labelOf(c)),labelOf(c)]));
    body.replaceChildren(...[...ranks].sort((a,b)=>place(a[0])-place(b[0])).flatMap(([rank,list])=>[heading(full.get(rank)||'No rank',list.length),
      ...list.sort((a,b)=>of(a.id).duties-of(b.id).duties||fullNameOf(a).localeCompare(fullNameOf(b))).map(p=>row(p.id,fullNameOf(p),{sub:hooks.code(p)}))]));
  }
  const problems=()=>resolveQueue(live(),null).filter(i=>i.kind==='fill'&&!i.shift.locked);
  const next=button('Next open place',()=>{const list=problems(),i=list.findIndex(x=>x.shift.id===place?.shift),to=list[(i+1)%list.length];
    if(!to)return;if(!days.includes(h.dayOf(to.shift)))hooks.onResolveMove?.(to.shift);choosePlace(w.id,to.shift.id);},'secondary small');
  const fold=el('button',{type:'button',class:'icon-button bare','aria-expanded':String(!folded),'aria-label':folded?'Show people':'Hide people','data-tip':folded?'Show people':'Hide people'},wbIcon(folded?'chevron-up':'chevron-down'));
  fold.addEventListener('click',()=>{folded=!folded;redraw?.();root.isConnected||document.querySelector<HTMLElement>('.wg-bench .wg-mid>.icon-button')?.focus();});
  const title=el('div',{class:'wg-title'}),bar=el('div',{class:'wg-mid'},title,el('span',{class:'wg-gap'}));

  const chosen=place&&place.workspace===w.id?sessionNow(place.shift):undefined;
  const leaving=chosen&&place!.replace?(chosen.participants as unknown as Row[]).find(p=>p.id===place!.replace):undefined;
  if(place&&(!chosen||isClosed(chosen)||chosen.locked||place.replace&&!leaving))place=null;
  if(chosen&&place){
    const open=openPlaces(coverOf(live()).get(chosen.id)),who=leaving?people.get(leaving.person_id):undefined,what=`${sessionName(chosen)}, ${formatDay(h.dayOf(chosen),'UTC')} ${h.time(chosen)}`;
    const name=el('button',{type:'button',class:'wg-name','aria-label':`${what}. Open the session`},iconTile(hourIcon(h.hour(chosen))),el('strong',{class:'truncate'},what));
    name.addEventListener('click',()=>h.session(chosen));title.append(name,el('span',{class:'wg-say'},who?`Instead of ${fullNameOf(who)}`:open?`${open} open ${open===1?'place':'places'}`:'Every place is filled'));
    bar.append(button('Everyone',clearPlace,'secondary small'));
    if(!folded)choose(chosen);
  }else{
    title.append(el('span',{class:'wg-name'},wbIcon('users'),el('strong',{},'People')));
    if(!folded)everyone();
  }
  if(problems().length)bar.append(next);bar.append(fold);

  function choose(shift:Row){
    const ask=benchFill(hooks,live().workspace as Row,shift,place!.replace);
    let final=false,saving=false;const key=`${w.id}:${shift.id}:${place!.replace}`;
    const put=(c:Row,result:Row,tone:'ok'|'warn')=>{
      const name=String(c.display_name||''),plan=c.supervision,pick=plan&&!plan.proposal&&plan.choices?.length>0;
      const b=el('button',{type:'button',class:'wg-put'+(tone==='warn'?' warn':''),'aria-label':pick?`Choose who supervises ${name}`:`Put ${name} here${tone==='warn'?', with a warning':''}`},
        wbIcon('plus',12),pick?'Choose supervisor':leaving?'Replace':'Put here');
      b.addEventListener('click',()=>{if(saving||body.getAttribute('aria-busy')==='true')return;
        if(pick){h.fill(shift,place?.replace||undefined,name);return;}
        saving=true;body.setAttribute('aria-busy','true');b.replaceChildren(el('span',{class:'spinner','aria-hidden':'true'}),'Saving…');
        void ask.assign(c,result).then(done=>{saving=false;body.removeAttribute('aria-busy');
          // The next open place of the same session, or everyone again: never a place that is filled now.
          if(done&&place?.shift===shift.id&&(place.replace||c.fills===true&&openPlaces(coverOf(h.data).get(shift.id))<=1))place=null;
          if(!done)redraw?.();}).catch(reportError);});
      return b;};
    const stop=(c:Row)=>{const name=String(c.display_name||''),why=candidateLine(c),b=el('button',{type:'button',class:'wg-stop','aria-label':`${name}: ${why}. See why`,'data-tip':(c.findings||[]).map(findingWords).join(' · ')||why},el('span',{class:'truncate'},'Why'));
      b.addEventListener('click',()=>h.fill(shift,place?.replace||undefined,name));return b;};
    const draw=(result:Row)=>{
      if(result.replace_refusal){body.replaceChildren(el('div',{class:'wg-wait'},`${result.replace_refusal}.`));return;}
      const {fits,warned,stopped}=benchOrder(result.candidates||[]),limit=all?Infinity:LISTED,rank=(c:Row)=>rankOn(ctx.catalogues,c.person_id,h.dayOf(shift));
      const line=(c:Row,o:{put:HTMLElement;stopped?:boolean})=>row(c.person_id,String(c.display_name||''),{sub:[o.stopped?'':rank(c),candidateLine(c)].filter(Boolean).join(' · '),stopped:o.stopped,at:shift,put:o.put});
      const rows=[...fits.map(c=>()=>line(c,{put:put(c,result,'ok')})),...(warned.length?[()=>heading('Would add a warning',warned.length)]:[]),...warned.map(c=>()=>line(c,{put:put(c,result,'warn')})),
        ...(stopped.length?[()=>heading(fits.length+warned.length?'A rule stops them':'Nobody fits every rule',stopped.length)]:[]),...stopped.map(c=>()=>line(c,{put:stop(c),stopped:true}))];
      body.replaceChildren(...rows.slice(0,limit).map(make=>make()));
      if(rows.length>limit)body.append(el('div',{class:'wg-wait'},button(`Show all ${fits.length+warned.length+stopped.length}`,()=>{all=true;draw(result);},'ghost small')));
      if(!final)body.append(el('div',{class:'wg-wait',role:'status'},'Still checking others…'));
    };
    if(held?.key===key){draw(held.result);body.setAttribute('aria-busy','true');}
    else body.replaceChildren(el('div',{class:'wg-wait',role:'status'},el('span',{class:'spinner','aria-hidden':'true'}),'Finding who can work it…'));
    const page=(rows:Row)=>{if(!final&&held?.key!==key)draw(rows);};
    ask.held.on.add(page);if(ask.held.page)page(ask.held.page);
    ask.held.final.then(r=>{final=true;ask.held.on.delete(page);held={key,result:r};body.removeAttribute('aria-busy');draw(r);}).catch(e=>{ask.held.on.delete(page);body.removeAttribute('aria-busy');if((e as {code?:string}).code==='STOPPED'||!body.isConnected)return;
      body.replaceChildren(el('div',{class:'wg-wait',role:'alert'},(e as Error).message,button('Try again',()=>{ask.forget();redraw?.();},'secondary small')));});
  }

  // A duty opens as it does on the grid.
  body.addEventListener('click',e=>{const b=(e.target as Element).closest<HTMLElement>('[data-bench-shift]');if(!b)return;
    const s=sessionNow(b.dataset.benchShift!),p=(s?.participants as Row[]|undefined)?.find(x=>x.person_id===b.dataset.person);if(s&&p)h.person(s,p.id);});
  root.append(grip(root),bar);if(!folded)root.append(scroller);
  root.classList.toggle('folded',folded);root.style.setProperty('--wg-share',String(share));
  // The same columns as the grid above, and they scroll sideways together.
  const main=h.grid,follow=()=>{const at=main.parentElement;if(!at||!scroller.isConnected)return;
    const cols=getComputedStyle(main).gridTemplateColumns;if(cols&&cols!=='none')body.style.setProperty('--wg-cols',cols);
    body.style.setProperty('--wg-width',main.offsetWidth+'px');};
  observeSize(main,follow);
  queueMicrotask(()=>{const at=main.parentElement;if(!at)return;let from:HTMLElement|null=null;
    const join=(a:HTMLElement,b:HTMLElement)=>a.addEventListener('scroll',()=>{if(from===a){from=null;return;}if(b.scrollLeft!==a.scrollLeft){from=b;b.scrollLeft=a.scrollLeft;}},{passive:true});
    join(at,scroller);join(scroller,at);follow();scroller.scrollLeft=at.scrollLeft;});
  redraw=()=>{if(!root.isConnected){redraw=null;return;}const top=scroller.scrollTop,fresh=peopleBench(h);root.replaceWith(fresh);if(!place)fresh.querySelector('.wg-pscroll')?.scrollTo({top});};
  return root;
}
/** The edge between the grid and the people panel: drag it, or ↑ ↓ while it has the focus; double-click puts it back. */
function grip(root:HTMLElement):HTMLElement{
  const n=el('div',{class:'wg-grip',role:'separator','aria-orientation':'horizontal',tabindex:0,'aria-label':'Height of the people panel','aria-valuemin':15,'aria-valuemax':75,'aria-valuenow':Math.round(share*100)});
  const set=(v:number)=>{share=Math.min(.75,Math.max(.15,v));root.style.setProperty('--wg-share',String(share));n.setAttribute('aria-valuenow',String(Math.round(share*100)));};
  n.addEventListener('dblclick',()=>set(.4));
  n.addEventListener('keydown',e=>{const by=e.key==='ArrowUp'?.05:e.key==='ArrowDown'?-.05:0;if(!by)return;e.preventDefault();set(share+by);});
  n.addEventListener('pointerdown',e=>{const box=root.parentElement?.getBoundingClientRect();if(!box||!box.height)return;e.preventDefault();n.setPointerCapture(e.pointerId);
    const move=(m:PointerEvent)=>set((box.bottom-m.clientY)/box.height);
    n.addEventListener('pointermove',move);n.addEventListener('pointerup',()=>n.removeEventListener('pointermove',move),{once:true});});
  return n;
}
