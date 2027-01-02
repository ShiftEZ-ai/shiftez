/** The Schedule page's own parts: views over one continuous timeline (period by anchor day), the published layer merged
 *  with the editable draft, Year/Month day dots, the Day timeline and the overlap choice. Week, People, Coverage and List
 *  reuse the planner renderers unchanged. */
import {type Legend,alive,untilLeft,announce,el,icon,legend,LEGEND_ORDER,legendMark,markOrder,markTag,button,badge,empty,unlinkedEmpty,withIcon,formatDate,formatTime,formatDay,timeZoneLabel,toLocal,labelOf,plural,hoverCard,typeColour,statusLabel} from './dom.js';
import {displayName,distinctNames,fullNameOf,paperLabels} from './person_label.js';
import {get,onSessionChange,pageReadSignal,serverNow,sessionKey} from './api.js';
import {addDays,touchesDay,isWeekend,rangeWords,awayOn,findingsNow,outOfDate,checkOver,checkWords,waitingWords,waitsForCheck} from './planner_logic.js';
import {dateMarks,dateMarkWords} from './date_sets.js';
import type {DateSetMarker} from './types.js';
import {type PublishedScheduleSource,type ScheduleWindow} from './generated.js';
import {periodNav,ownDutyNotice,showPairs,teamLayout,groupWay,drawnPeople,colourRule,coverOf,markWeekend,uncountedNote,type WeekHooks,lockMark,waitMark} from './planner_week.js';
import {weekView} from './week_state.js';
import {dutyCode,propertiesOf,itemParts,itemNodes,itemWords,ITEM_DRAWS,type PropKey} from './schedule_item.js';
import {personPill} from './person_pill.js';
import {issueGlyph} from './issue_marker.js';
import {byValue} from './schedule_dimensions.js';
import {UNLINKED_STAFF} from './terms.js';
import {LEVEL_WORDS} from './issue_marker.js';
import {mustWords,couldWords} from './fix_facts.js';
import {teamGroups,teamText} from './planner_teams.js';
import {teamView,teamProblem,rankOn,BOX_CODES} from './team_view.js';
import type {Context} from './forms.js';
import type {Row,WorkspaceData,Evaluation,DutyRevisions} from './types.js';
import {sidePanel,panelResizeButton} from './side_panel.js';
import {clashesOf} from './double_booking.js';
import {periodLabel,stepAnchor,monthStart,weekOf,UNIT,withStale} from './schedule_data.js';
export {withStale} from './schedule_data.js';
export {overlapChoice,actsOn,scheduleLeave,sessionPieces,periodLabel,stepAnchor,linkMoved,weekOf,joinWindows,chunkStarts,clipDays,periodFor,sessionUnitsBadge,formatScheduleSessionUnits,visibleSessionUnits,footerIsPublished,LIVE,phoneScheduleScope,scheduleDefaultLanding,defaultRota,RANGE_NAMES,VIEW_RANGE,SCHED_VIEWS} from './schedule_data.js';

export type SchedView='year'|'month'|'week'|'day'|'timeline'|'people'|'coverage'|'list';
/** Drafts layer: edit one draft, show a second side by side (compare), or overlay the draft on the published days. */
export type LayerMode='edit'|'side'|'overlay';
export type ScheduleLandingMode='explicit-draft'|'published'|'auto-draft';
export interface ScheduleLandingInput {
  /** Bare `#schedule` (no view/date path and no explicit query): one published-first default across desktop and phone. */
  bareSchedule:boolean;
  /** Route explicitly named a calendar day (`#schedule/<view>/<YYYY-MM-DD>`). */
  datedRoute:boolean;
  /** Explicit `?edit=<id>` or `?approve=<id>` (or `'none'` for `?edit=none`), empty when absent. */
  explicitEdit:string;
  hasSource:boolean;
  hasPerson:boolean;
  /** Account holds a planning/review role (coordinator, approver, programme lead, auditor). */
  plannerRole:boolean;
  /** Screen permits automatic draft opening (desktop or continued phone, never phone-lite employee Schedule). */
  canAutoOpenDraft:boolean;
  view:SchedView;
  planDay:string;
  today:string;
  weekStart:number;
  rotas:readonly Row[];
  roles:readonly string[];
  reviewIds?:ReadonlySet<string>;
}
export interface ScheduleLanding {
  mode:ScheduleLandingMode;
  workspaceId:string;
  draftNone:boolean;
  jumpToDraft:boolean;
  draftWhy:string;
  needsReviewCheck:boolean;
}




export interface PhoneScheduleScopeInput {
  /** Phone employee Schedule is active (`phoneLite()` — phone scope on, <=720 px, not continued). */
  phoneLite:boolean;
  /** An explicit phone-supported draft review is open (`?approve=<rota>` or `?rota=<rota>`). */
  phoneDraftOpen:boolean;
  /** Reader holds `schedule.read_team` (coordinator, approver, admin, auditor, programme_lead). */
  team:boolean;
  /** Reader holds `ui.staff`. */
  staff:boolean;
  /** Reader holds a planning/review role (`coordinator`, `approver`, `programme_lead`, `auditor`). */
  plannerRole:boolean;
  /** Reader's linked `person_id`, or null/empty when unlinked. */
  personId:string|null|undefined;
  /** Reader explicitly chose Everyone (`?duties=all` or Layers › Everyone). */
  allDuties:boolean;
  /** Explicit desktop/saved-view `My duties` toggle. */
  mineOnly:boolean;
  /** Explicit target link (`?person=<other>`, `?shift=`, `?shifts=`, `?service=`, `?location=`, `?type=`, `?replace=`, `?source=`). */
  explicitTarget:boolean;
  /** Explicit historical/source publication (`?source=<id>`). */
  hasSource:boolean;
}

export interface PhoneScheduleScope {
  /** Normal phone published Schedule (`phoneLite && !phoneDraftOpen`). */
  phonePublished:boolean;
  /** Displayed sessions are filtered to the reader's own published duties (`personId`). */
  ownOnly:boolean;
  /** View settings › Layers offers the `[My duties | Everyone]` published-duties switch. */
  canTogglePublishedScope:boolean;
  /** Whether `Everyone` is currently chosen in the published-duties switch. */
  showingEveryone:boolean;
  /** Desktop planning badges (sidebar draft/review count, topbar `.pc-chip`, agenda rule issue markers, Year attention pill) are hidden. */
  hidePlanningBadges:boolean;
  /** Footer total unit: `'duty'` (`N duties in view`) vs `'session'` (`N sessions in view`). */
  footerUnit:'duty'|'session';
}


export type Period={days:string[];page:number;has_previous:boolean;has_next:boolean;unit:string;label:string;/** Monday 0 … Sunday 6 */weekStart?:number};
/** How many days a view shows (its Range); each view has its own default, a saved view may choose another. */
export type SchedRange='year'|'month'|'2weeks'|'week'|'3days'|'day'|'custom';


/** ‹ Today › period: the one date navigator, moved into the toolbar by the page. */
/** The one "nothing here" of every Schedule view (frontend audit S-01), the same card and next step everywhere: hidden
 *  by the filters → Show all; only your own duties shown → "You have no duties" (Show everyone where the reader may see
 *  them); a draft open → Add session; no draft → New rota (for someone who makes rotas), else simply nothing published. */
type EmptyOptions={filtered:boolean;hooks?:Pick<WeekHooks,'create'|'onCreate'|'onAddRecurring'|'onShowAll'|'unlinked'|'mine'|'onShowEveryone'|'nextDuty'>;create?:boolean;published?:boolean};
/** Which "nothing here" a Schedule view shows and its words: the one source for scheduleEmpty and the List table's card. */
export function scheduleEmptyWords(unit:string,o:EmptyOptions):{kind:'filtered'|'mine'|'create'|'unlinked'|'none';title:string;line:string}{
  const where=rangeWords(unit).where,h=o.hooks;
  if(o.filtered)return {kind:'filtered',title:'Hidden by filters',line:`Sessions ${where} do not match the filters or search.`};
  // maintenance: a view of your own duties says that, never "Nothing published" (the rota may be published without you on it).
  if(h?.mine)return {kind:'mine',title:`You have no duties ${where}`,line:''};
  if(h?.create&&(o.create??true))return {kind:'create',title:`No sessions ${where}`,line:h.onAddRecurring?'Add sessions one at a time or from recurring sessions.':''};
  if(h?.unlinked)return {kind:'unlinked',title:UNLINKED_STAFF.title,line:UNLINKED_STAFF.text};
  // A draft read by someone who does not edit it (an auditor) simply has no sessions here.
  return {kind:'none',title:o.published?`Nothing published ${where}`:`No sessions ${where}`,line:''};
}
/** On paper it says what is missing and offers nothing to press. */
export function scheduleEmpty(unit:string,o:EmptyOptions):HTMLElement{
  if(weekView.forPrint)o={...o,hooks:{mine:o.hooks?.mine,unlinked:o.hooks?.unlinked}};
  const h=o.hooks,w=scheduleEmptyWords(unit,o);
  switch(w.kind){
    case 'filtered':return empty(w.title,w.line,h?.onShowAll?button('Show all',h.onShowAll,'secondary'):null,'filter');
    case 'mine':{const node=empty(w.title,w.line,h?.onShowEveryone?button('Show everyone',h.onShowEveryone,'secondary'):null,'calendar');
      // A refusal can arrive before the link, or after it was drawn. Guard a retained click too.
      if(h?.nextDuty){
        const page=pageReadSignal(),session=sessionKey();
        let link:HTMLButtonElement|undefined,withdrawn=false;
        const withdraw=()=>{withdrawn=true;link?.remove();};
        const current=()=>!withdrawn&&!page.aborted&&session===sessionKey()&&alive(node);
        void h.nextDuty(withdraw).then(n=>{
          if(!n||!current())return;
          link=button(n.label,()=>{if(current())n.go();},'secondary');
          node.append(link);
          const off=onSessionChange(withdraw);
          page.addEventListener('abort',withdraw,{once:true});
          untilLeft(node,()=>{off();page.removeEventListener('abort',withdraw);});
        },()=>undefined);
      }
      return node;}
    case 'create':{const node=empty(w.title,w.line,h?.onCreate?withIcon(button(h.create!,h.onCreate,'primary'),'plus'):null,'plus');
      if(h?.onAddRecurring)node.append(withIcon(button('Add recurring sessions',h.onAddRecurring,'secondary'),'calendar'));
      return node;}
    case 'unlinked':return unlinkedEmpty();
    default:return empty(w.title,w.line,null,'calendar');
  }
}
/** A step of the period navigator not yet said: the view it draws says its new range (WCAG 4.1.3, QA-127d). */
let stepped=false;
export function scheduleNav(view:SchedRange,p:Period,today:string,move:(anchor:string)=>void,anchor:string|(()=>string),days=7,zone=''){
  const unit=UNIT[view],go=(a:string)=>{stepped=true;move(a);};
  const label=periodLabel(view,p);
  if(stepped){stepped=false;announce(view==='week'?`Week of ${formatDate(p.days[0],'UTC')}`:label,true);}
  // Each step moves from the latest day asked for, not the one this navigator was drawn for: two quick presses while
  // the next week loads move two weeks (S-26).
  const nav=periodNav(label,unit,p,page=>go(stepAnchor(view,typeof anchor==='function'?anchor():anchor,page,days)));
  // The department's time zone, shown as visible text and in the navigator's accessible name only when it differs from
  // the viewer's own (never tooltip-only; S-33: not repeated in the footer).
  const tz=timeZoneLabel(zone);
  nav.setAttribute('role','group');
  nav.setAttribute('aria-label',tz?`${label} · ${tz}`:label);
  if(tz)nav.append(el('span',{class:'wk-tz'},tz));
  const back=button('Today',()=>go(today),'secondary small',{'aria-label':'Go to today'});
  back.disabled=p.days.includes(today);
  nav.children[0]?.after(back);
  return nav;
}

/** The render layer also accepts a stored publication, whose rows use the snapshot format. */
export type ScheduleLayer=DutyRevisions & Pick<ScheduleWindow,'summary'|'starts_on'|'ends_on'|'colleague_people'> & Pick<WorkspaceData,'date_set_markers'|'tight_turnaround_hours'|'shifts'> &
  {sources:Array<Row|ScheduleWindow['sources'][number]>;coverage:ScheduleWindow['coverage']|Row[];
    findings:ScheduleWindow['findings']|Row[];people:ScheduleWindow['people']|Record<string,Row>;
    locations:ScheduleWindow['locations']|Record<string,Row>;services:ScheduleWindow['services']|Record<string,Row>};
/** One data set for every renderer. With a draft: its sessions, plus published ones as read-only context (`context`) on
 *  the days around it (and under it in Overlay). Without one: the published sessions with their stored checks. */
export function layered(draft:WorkspaceData|null,win:ScheduleLayer|null,mode:LayerMode,period:Period,zone:string,live?:Evaluation|null):WorkspaceData{
  const published=(win?.shifts||[]).map(s=>({...s,context:!!draft}));
  if(!draft){
    const validation=live||(win?.coverage.length&&{valid:!win.findings.some(f=>f.severity==='error'),error_count:win.findings.filter(f=>f.severity==='error').length,
      warning_count:win.findings.filter(f=>f.severity!=='error').length,findings:win.findings,coverage:win.coverage} as unknown as Evaluation)||null;
    return {workspace:{id:'published',revision:0,status:'published',starts_on:period.days[0],ends_on:addDays(period.days.at(-1)!,1),validation},shifts:published,date_set_markers:win?.date_set_markers,tight_turnaround_hours:win?.tight_turnaround_hours,
      current_fingerprint:'',current_input_revision:win?.current_input_revision??0,current_availability_revision:win?.current_availability_revision??0,approvals:[],review_progress:{route:null,steps:[],pending_step:null,complete:true}};
  }
  const w=draft.workspace,inDraft=(s:Row)=>{const d=toLocal(s.start,zone).slice(0,10);return d>=w.starts_on&&d<w.ends_on;};
  const spans=(win?.sources||[]).filter(s=>s.kind!=='draft').map(s=>[s.starts_on,s.in_force_until||s.ends_on] as [string,string]);
  return {...draft,current_input_revision:Math.max(draft.current_input_revision,win?.current_input_revision??0),
    current_availability_revision:Math.max(draft.current_availability_revision,win?.current_availability_revision??0),
    context:true,published:spans,date_set_markers:win?.date_set_markers,tight_turnaround_hours:win?.tight_turnaround_hours,shifts:[...draft.shifts,...published.filter(s=>mode==='overlay'||!inDraft(s))]};
}

// ---- Year and Month: one dot per day from the day summaries (GET /api/schedule/days) ----
type DraftScheduleSource={id:string;kind:'draft';workspace_id:string;name:string;status:string;starts_on:string;ends_on:string;in_force_until:null;sequence:null;checked:boolean;stale?:boolean};
const staleDraft=(s?:{kind:string;stale?:boolean})=>s?.kind==='draft'&&!!s.stale;
type Source=PublishedScheduleSource|DraftScheduleSource;
export type DayEntry={
  source:string;sessions:number;open?:number;places_needed?:number;places_filled?:number;
  places_open?:number;places_open_mandatory?:number;places_open_advisory?:number;
  errors:number;warnings:number;/** Sessions with something that must be fixed. */sessions_to_fix?:number;/** Sessions changed since their check. */sessions_waiting?:number;/** People on, past the places needed when more are. */people_on?:number;issue:string|null;duties?:Row[];
  /** Published, for a reader of the team's duties: who on them cannot be there now, the sessions to fix only for that, and
   *  the day's places filled and people on without them. The other numbers are those of the published check. */
  away?:{people:number;sessions:number;to_fix:number;places_filled:number;people_on:number};
};
export type DayTone=''|'warn'|'err'|'unchecked'|'issued';
type Places=Pick<DayEntry,'places_open'|'places_open_mandatory'|'places_open_advisory'|'places_filled'|'away'>;
/** Single backend open-place value for a day entry (with mandatory/advisory split), the places of those away with it. */
export const openPlacesOf=(e:Places)=>
  (e.places_open??((e.places_open_mandatory??0)+(e.places_open_advisory??0)))+(e.away?(e.places_filled??0)-e.away.places_filled:0);
export const awayWords=(n:number)=>n?`${n} away`:'';
const placesOf=(e:Places)=>{
  const n=openPlacesOf(e);return n?plural(n,'open place'):'';
};
/** Day health tone priority: error (mandatory issues or mandatory open places), warning (warnings or open places),
 *  unchecked draft, then healthy. A published day's numbers are those of the check it was published with: `issued`, no
 *  verdict, unless they or somebody away since say what is wrong. */
export function dayTone(list:readonly DayEntry[],sources:ReadonlyMap<string,Pick<Source,'kind'|'checked'>&{stale?:boolean}>):DayTone{
  if(list.some(e=>e.errors>0||(e.places_open_mandatory??0)>0||e.away))return 'err';
  if(list.some(e=>e.warnings>0||openPlacesOf(e)>0))return 'warn';
  if(list.some(e=>{const s=sources.get(e.source);return !!e.sessions_waiting||staleDraft(s)||!!s&&s.kind==='draft'&&!s.checked;}))return 'unchecked';
  if(list.some(e=>sources.get(e.source)?.kind==='published'))return 'issued';
  return '';
}
/** Assistive-tool description for one source on a day: includes open-place, must-fix and could-improve counts. */
export function describeDayEntry(e:DayEntry,s:Pick<Source,'name'|'kind'|'checked'>&{stale?:boolean}):string{
  const open=openPlacesOf(e);
  return [
    s.name,
    s.kind==='draft'?'draft':'published',
    plural(e.sessions,'session'),
    awayWords(e.away?.people??0),
    open?plural(open,'open place'):'',
    e.errors?mustWords(e.errors):'',
    e.warnings?couldWords(e.warnings):'',
    s.kind==='draft'&&!s.checked&&!open&&!e.errors&&!e.warnings?'not checked yet':'',e.sessions_waiting?waitingWords(e.sessions_waiting,checkOver(e.source)):staleDraft(s)?'from the last check':'',
  ].filter(Boolean).join(', ');
}
type Days={sources:Source[];days:Record<string,DayEntry[]>;date_set_markers?:Record<string,DateSetMarker[]>};
export interface CalendarOptions{
  view:'year'|'month';anchor:string;today:string;selected:string;
  /** The drafts drawn (the editable one and a compared one); published rotas always are. */
  drafts:string[];editId:string;
  pick:(day:string)=>void;open:(day:string,view:SchedView,draft?:string)=>void;
  /** Reads a day-summary address (the page reuses answers it already has). */
  read?:(path:string)=>Promise<unknown>;
  /** The draft drawn whose last check no longer holds (withStale). */
  stale?:string;
  /** false: check facts are withheld from this reader (/api/schedule/days staff view). */
  checks?:boolean;
  /** Reports published sources loaded by `/api/schedule/days` (carrying `sequence` and `in_force_until`). */
  onSources?:(sources:PublishedScheduleSource[])=>void;
}
const MONTHS=Array.from({length:12},(_,i)=>new Intl.DateTimeFormat('en-GB',{month:'long',timeZone:'UTC'}).format(new Date(Date.UTC(2026,i,15))));
/** Draws Year or Month; resolves with the number of days that need attention (for the footer). */
export async function calendarDays(ctx:Context,target:HTMLElement,o:CalendarOptions):Promise<{attention:number}>{
  const zone=ctx.me.organisation.timezone,ws=ctx.me.organisation.week_start;
  const first=o.view==='year'?o.anchor.slice(0,4)+'-01-01':weekOf(monthStart(o.anchor),ws);
  const end=o.view==='year'?`${Number(o.anchor.slice(0,4))+1}-01-01`:addDays(first,42);
  const path=`/api/schedule/days?start=${first}&end=${end}`,data=withStale(await (o.read?o.read(path):get(path)) as Days,o.stale||'',!o.stale);
  o.onSources?.(data.sources.filter((s):s is PublishedScheduleSource=>s.kind==='published'));
  const sources=new Map(data.sources.map(s=>[s.id,s]));
  const shown=(e:DayEntry)=>{const s=sources.get(e.source);return !!s&&(s.kind==='published'||o.drafts.includes(s.id));};
  const entriesOf=(day:string)=>(data.days[day]||[]).filter(shown);
  const key=legend(o.view==='year'?'Published and draft days':'Key');
  const toneOf=(list:DayEntry[])=>dayTone(list,sources);
  const TONE:Record<Exclude<DayTone,'issued'>,string>={'':'No issues',warn:`${LEVEL_WORDS.could} or open places`,err:LEVEL_WORDS.must,unchecked:data.sources.some(staleDraft)||Object.values(data.days).some(l=>l.some(e=>!!e.sessions_waiting))?'Changed since the last check':'Not checked yet'};
  const dot=(list:DayEntry[])=>{
    if(!list.length)return null;
    const state=list.length>1?'both':sources.get(list[0].source)!.kind==='draft'?'draft':'';const tone=toneOf(list);
    return stateDot(el('span',{class:`sd-dot ${tone} ${state}`.trim(),'aria-hidden':'true'}),state,tone);
  };
  // A day's dot is two entries: its fill (published, draft or both) and its health state.
  const stateDot=(n:HTMLElement,state:string,tone:DayTone)=>{
    const marked=key.mark(n,'s:'+state,el('span',{class:'sd-dot key '+state,'aria-hidden':'true'}),state==='both'?'Two rotas on one day':state==='draft'?'Draft':'Published',LEGEND_ORDER.state+(state===''?0:state==='draft'?0.1:0.2));
    return o.checks===false||tone==='issued'?marked:key.mark(marked,'t:'+tone,el('span',{class:'sd-dot '+tone,'aria-hidden':'true'}),TONE[tone],LEGEND_ORDER.state+0.5);
  };
  const marks=(day:string)=>data.date_set_markers?.[day];
  const describe=(day:string,list:DayEntry[])=>`${formatDate(day,zone)}${marks(day)?.length?' · '+dateMarkWords(marks(day)):''}: ${list.length?list.map(e=>describeDayEntry(e,sources.get(e.source)!)).join('; '):'not planned'}${day===o.today?', today':''}`;
  const edit=o.editId?sources.get(o.editId):undefined;
  // Opening a day keeps the draft being edited when it covers that day; another draft only when it does not (SR-08).
  const draftOn=(list:DayEntry[])=>o.editId&&list.some(e=>e.source===o.editId)?o.editId:list.map(e=>e.source).find(id=>sources.get(id)?.kind==='draft');
  const cells=new Map<string,HTMLButtonElement>();
  let selected=o.selected;
  const select=(day:string,focus=false)=>{
    const c=cells.get(day);if(!c)return;
    cells.get(selected)?.setAttribute('aria-pressed','false');cells.get(selected)?.setAttribute('tabindex','-1');
    selected=day;c.setAttribute('aria-pressed','true');c.setAttribute('tabindex','0');if(focus)c.focus();o.pick(day);renderPanel();};
  const dayButton=(day:string,cls:string,...content:(Node|string|null)[])=>{
    const list=entriesOf(day);
    const b=el('button',{type:'button',class:cls+(day===o.today?' today':'')+(isWeekend(day)?' weekend':'')+(marks(day)?.length?' has-date-mark':''),'aria-label':describe(day,list),...(marks(day)?.length&&o.view==='year'?{'data-tip':dateMarkWords(marks(day))}:{}),'aria-pressed':String(day===selected),tabindex:day===selected?0:-1,...(day===o.today?{'aria-current':'date'}:{})},...content) as HTMLButtonElement;
    b.addEventListener('click',()=>select(day));b.addEventListener('dblclick',()=>o.open(day,'week',draftOn(list)));
    // Month shades weekends and fills today's number on the cell (Year shades no weekend).
    if(o.view==='month'&&isWeekend(day))markWeekend(key,b);
    if(o.view==='month'&&day===o.today)key.mark(b,'today',el('span',{class:'lg-swatch lg-today-num','aria-hidden':'true'},String(Number(day.slice(8)))),'Today',LEGEND_ORDER.day);
    // Year rings today and underlines a named date (its words are its tip): both are marks, so both are in the key.
    if(o.view==='year'&&day===o.today)key.mark(b,'today-ring',el('span',{class:'lg-swatch lg-today-ring','aria-hidden':'true'}),'Today',LEGEND_ORDER.day);
    if(o.view==='year'&&marks(day)?.length)key.mark(b,'date-mark',el('span',{class:'lg-date-mark','aria-hidden':'true'},'7'),'Named date (holiday or date off)',LEGEND_ORDER.day);
    cells.set(day,b);return b;
  };
  // One tab stop; arrows move by day and week, Page Up/Down by month, Enter opens the day (APG grid keys on a group of buttons).
  const keys=(e:KeyboardEvent)=>{
    const move:Record<string,number>={ArrowLeft:-1,ArrowRight:1,ArrowUp:-7,ArrowDown:7};
    let next=move[e.key]!==undefined?addDays(selected,move[e.key]):e.key==='PageUp'?monthStart(selected,-1):e.key==='PageDown'?monthStart(selected,1):e.key==='Home'?weekOf(selected,ws):e.key==='End'?addDays(weekOf(selected,ws),6):'';
    if(!next)return;e.preventDefault();if(!cells.has(next))next=[...cells.keys()].find(d=>d>=next)||selected;select(next,true);
  };
  const weekdays=Array.from({length:7},(_,i)=>new Intl.DateTimeFormat('en-GB',{weekday:o.view==='year'?'narrow':'short',timeZone:'UTC'}).format(new Date(addDays(weekOf(o.anchor,ws),i)+'T12:00:00Z')));
  let body:HTMLElement;
  if(o.view==='year'){
    body=el('div',{class:'sd-year'});
    for(let m=0;m<12;m++){
      const start=`${o.anchor.slice(0,4)}-${String(m+1).padStart(2,'0')}-01`,next=monthStart(start,1),lead=(new Date(start+'T12:00:00Z').getUTCDay()-((ws+1)%7)+7)%7;
      const grid=el('div',{class:'sd-yd',role:'group','aria-label':MONTHS[m]},...weekdays.map(w=>el('span',{'aria-hidden':'true'},w)),...Array.from({length:lead},()=>el('span',{'aria-hidden':'true'})));
      for(let d=start;d<next;d=addDays(d,1))grid.append(dayButton(d,'sd-yday',el('span',{class:'sd-num','aria-hidden':'true'},String(Number(d.slice(8)))),dot(entriesOf(d))||el('span',{class:'sd-dot none','aria-hidden':'true','data-lg-self':''})));  // an invisible placeholder that keeps the numbers in line
      const draftStarts=edit&&edit.starts_on.slice(0,7)===start.slice(0,7);
      body.append(el('section',{class:'sd-ym','aria-label':MONTHS[m]},el('div',{class:'sd-ym-head'},el('h2',{},MONTHS[m]),draftStarts?key.mark(el('small',{class:'sd-flag'},'Draft starts '+Number(edit!.starts_on.slice(8))),'start',el('span',{class:'sd-start-key','aria-hidden':'true'}),'Draft starts',LEGEND_ORDER.layer):null),grid));
    }
  }else{
    body=el('div',{class:'sd-month',role:'group','aria-label':periodLabel('month',{days:[monthStart(o.anchor)]} as Period)},...weekdays.map(w=>el('span',{class:'rc-head','aria-hidden':'true'},w)));
    const inMonth=(d:string)=>d.slice(0,7)===o.anchor.slice(0,7);
    for(let d=first;d<end;d=addDays(d,1)){
      const list=entriesOf(d);
      const isErr=(e:DayEntry)=>e.errors>0||(e.places_open_mandatory??0)>0||!!e.away;
      const top=list.find(isErr)||list.find(e=>openPlacesOf(e)>0)||list.find(e=>e.warnings>0);
      const topOpen=top?openPlacesOf(top):0;
      const text=!top?'':isErr(top)?(awayWords(top.away?.people??0)||top.issue||(top.errors?mustWords(top.errors):`${topOpen} open`)):topOpen?`${topOpen} open`:couldWords(top.warnings);
      const duties=list.flatMap(e=>e.duties||[]);
      const cell=dayButton(d,'rc-cell'+(inMonth(d)?'':' empty')+(edit&&d===edit.starts_on?' sd-start':''),
        el('span',{class:'rc-date'},el('span',{class:'rc-num'},String(Number(d.slice(8)))),d.slice(8)==='01'?el('span',{class:'rc-month'},MONTHS[Number(d.slice(5,7))-1].slice(0,3)):null,duties.length?null:dot(list)),
        dateMarks(marks(d)),
        // The key shows each duty as its chip is drawn (colour and code), so a short code is never left unexplained.
        ...duties.slice(0,2).map(u=>key.mark(el('span',{class:'pchip duty-'+typeColour(u.assignment_type_id,u.colour||'')},el('span',{class:'pchip-name'},dutyCode(u))),
          'd:'+u.assignment_type_id,el('span',{class:'pchip lg-mark duty-'+typeColour(u.assignment_type_id,u.colour||''),'aria-hidden':'true'},dutyCode(u)),String(u.name),LEGEND_ORDER.colour)),
        text?el('span',{class:'sd-issue '+(isErr(top!)?'err':''),'aria-hidden':'true'},text):null,
        edit&&d===edit.starts_on?el('span',{class:'sd-flag','aria-hidden':'true'},'Draft starts'):null);
      if(edit&&d===edit.starts_on)key.mark(cell,'start',el('span',{class:'sd-start-key','aria-hidden':'true'}),'Draft starts',LEGEND_ORDER.layer);
      body.append(cell);
    }
  }
  body.addEventListener('keydown',keys);
  // The day's summary is a side panel like every other: the shared edge handle resizes it (kept per browser).
  const inner=el('div',{class:'sd-panel-inner','aria-live':'polite'});
  const panel=sidePanel(el('aside',{class:'rc-panel sd-panel'},inner),{key:'day-summary',width:320,dock:true});
  function renderPanel(){
    const list=entriesOf(selected),long=formatDay(selected,'UTC',true);
    const draftId=draftOn(list);
    const openWeek=el('button',{type:'button',class:'link-button'},'Open in Week',icon('chevronRight'));openWeek.addEventListener('click',()=>o.open(selected,'week',draftId));
    const openDay=el('button',{type:'button',class:'link-button'},'Open day',icon('chevronRight'));openDay.addEventListener('click',()=>o.open(selected,'day',draftId));
    inner.replaceChildren(el('div',{class:'rc-panel-head'},el('div',{class:'rc-panel-head-row'},el('h2',{},long),panelResizeButton()),dateMarks(marks(selected)),list.length?null:el('small',{class:'muted'},'Not planned')),
      list.length?el('div',{class:'rc-panel-body'},el('ul',{class:'rc-issues'},...list.map(e=>{const s=sources.get(e.source)!;
        const tone=dayTone([e],sources),state=s.kind==='draft'?'draft':'',open=openPlacesOf(e);
        return el('li',{class:'rc-issue'},stateDot(el('span',{class:`sd-dot ${tone} ${state}`.trim(),'aria-hidden':'true'}),state,tone),el('span',{class:'issue-text'},
          el('strong',{},`${s.name} · ${s.kind==='draft'?(s.status==='submitted'?statusLabel('submitted'):s.status==='approved'?'Approved':'Draft'):'Published'}`),
          el('small',{},[plural(e.sessions,(e.duties?'duty':'session'),e.duties?'duties':'sessions'),awayWords(e.away?.people??0),open?placesOf(e):'',e.errors?mustWords(e.errors):'',e.warnings?couldWords(e.warnings):'',e.sessions_waiting?waitingWords(e.sessions_waiting,checkOver(e.source)):tone==='unchecked'?(staleDraft(s)?'From the last check':'Not checked yet'):''].filter(Boolean).join(' · ')),
          e.issue?el('small',{},e.issue):null,...(e.duties||[]).map(u=>el('small',{class:'mono'},`${formatTime(u.start,zone)}–${formatTime(u.end,zone)} · ${u.name}`))));}))):'',
      el('div',{class:'sd-panel-foot'},openWeek,openDay));
  }
  renderPanel();
  target.replaceChildren(el('div',{class:'sd-cal '+(o.view==='year'?'is-year':'is-month')},body,panel),key.root);
  return {attention:Object.keys(data.days).filter(d=>{const tone=toneOf(entriesOf(d));return tone==='err'||tone==='warn';}).length};
}
const clock=(t:string)=>Number(t.slice(0,2))*60+Number(t.slice(3,5));

// ---- Day: lanes × hours, published and draft bars, overnight carried over ----
/** `window`: the view's hours (Days & time); without one the axis fits the day's sessions (earliest start to latest end,
 *  an hour either side, at least six hours), so a day of clinics is not squeezed into a 24-hour axis. */
export function dayTimeline(ctx:Context,data:WorkspaceData,visible:Row[],period:Period,onPage:(page:number)=>void,hooks:WeekHooks,readOnly:(s:Row)=>void,nav:HTMLElement,window?:{start:string;end:string}|null){
  const zone=ctx.me.organisation.timezone,day=period.days[0],key=legend('Key');
  // Each bar says what the view's properties say (the one item renderer): its time first (the axis), then its words in
  // the view's order, its people where People sits; Colour by is the grids' rule (colourRule).
  const props=propertiesOf(weekView.props,'bar'),on=(k:PropKey)=>props.some(p=>p.key===k&&p.on),colours=colourRule(ctx,period.days,key);
  const words=new Set([...ITEM_DRAWS.bar].filter(k=>!['label','supervisor','lead','people'].includes(k)));
  const peopleAfter=(parts:ReturnType<typeof itemParts>)=>{const at=props.findIndex(p=>p.key==='people');return parts.filter(x=>props.findIndex(p=>p.key===x.key)<at).length;};
  const people=new Map(ctx.catalogues.people.map(p=>[p.id,p])),locations=new Map((ctx.catalogues.locations||[]).map(l=>[l.id,l])),services=new Map((ctx.catalogues.services||[]).map(s=>[s.id,s]));
  const minute=(iso:string)=>{const l=toLocal(iso,zone);return (l.slice(0,10)<day?-1440:l.slice(0,10)>day?1440:0)+Number(l.slice(11,13))*60+Number(l.slice(14,16));};
  // Open places as every grid counts them (planner_week coverOf), whoever is away included. A gap with every place filled
  // (a missing team lead, skill or supervisor) is -1: short, but with no open place to fill.
  const cover=coverOf(data),gapOf=(s:Row)=>{const c=cover.get(s.id);return c?.basic||(c?.gap?-1:0);};
  const kept=visible.filter(s=>touchesDay(s,day,zone)&&(!weekView.onlyOpen||gapOf(s)||waitsForCheck(data.workspace,s))),drawn=window?kept.filter(s=>minute(s.end)>clock(window.start)&&minute(s.start)<clock(window.end)):kept;
  // A night that began the day before is that day's.
  weekView.kept=drawn.map(s=>String(s.id));weekView.outside=window?kept.filter(s=>!s.context&&minute(s.start)>=0&&!drawn.includes(s)).map(s=>String(s.id)):null;
  const shifts=drawn.sort((a,b)=>String(a.start).localeCompare(String(b.start)));
  const viewName=hooks.name===displayName?(weekView.forPrint?paperLabels:distinctNames)(shifts.flatMap(s=>((s.participants||[]) as Row[]).flatMap(p=>[
    people.get(String(p.person_id)),
    p.supervisor_person_id?people.get(String(p.supervisor_person_id)):undefined,
  ]))):hooks.name;
  // Bars and their team cards only use blocking findings on the sessions drawn here.
  const errorsByShift=new Map<string,Row[]>(shifts.map(s=>[s.id,[]]));
  for(const finding of findingsNow(data.workspace)){
    const errors=errorsByShift.get(finding.shift_id);
    if(errors&&finding.severity==='error')errors.push(finding);
  }
  const first=Math.min(...shifts.map(s=>Math.max(0,minute(s.start)))),last=Math.max(...shifts.map(s=>Math.min(2880,minute(s.end))));
  const fitFrom=shifts.length?Math.max(0,Math.floor(first/60)*60-60):420,fitTo=shifts.length?Math.min(2880,Math.ceil(last/60)*60+60):fitFrom+1440;
  const fitSpan=Math.max(360,fitTo-fitFrom),from=window?clock(window.start):fitFrom,span=window?clock(window.end)-from:Math.ceil(fitSpan/(fitSpan>720?120:60))*(fitSpan>720?120:60);
  const groupOf=(s:Row)=>weekView.groupBy==='type'?s.type_snapshot.name:weekView.groupBy==='service'?(s.service_ids as string[]).map(id=>labelOf(services.get(id))).sort().join(' + ')||'No service':weekView.groupBy==='none'?'All sessions':labelOf(locations.get(s.location_id));
  const groups=new Map<string,Row[]>();for(const s of shifts){const g=groupOf(s);groups.set(g,[...(groups.get(g)||[]),s]);}
  const overlay=!!data.context&&shifts.some(s=>s.context)&&shifts.some(s=>!s.context);
  // What a draft session changes from the published one at the same time and place.
  const same=(a:Row,b:Row)=>a.assignment_type_id===b.assignment_type_id&&a.location_id===b.location_id&&a.start===b.start&&a.end===b.end;
  const diff=(s:Row)=>{if(!overlay||s.context)return '';const p=shifts.find(x=>x.context&&same(x,s));if(!p)return 'New';
    return [...s.participants.map((x:Row)=>x.person_id)].sort().join()===[...p.participants.map((x:Row)=>x.person_id)].sort().join()?'':'Changed';};
  const hh=(m:number)=>String(Math.floor(((m%1440)+1440)%1440/60)).padStart(2,'0')+':00';
  const step=span>720?120:60,axis=el('div',{class:'sd-axis','aria-hidden':'true'},...Array.from({length:Math.ceil(span/step)},(_,i)=>el('span',{},hh(from+i*step))));
  axis.style.setProperty('--ticks',String(Math.ceil(span/step)));
  const grid=el('div',{class:'sd-tl',role:'table','aria-label':`Sessions on ${formatDate(day,zone)} by ${({service:'service',type:'duty type',location:'location',none:'session'} as Record<string,string>)[weekView.groupBy]}`},
    el('div',{class:'sd-row wk-head',role:'row'},el('div',{class:'wk-corner',role:'columnheader'},({service:'Service',type:'Duty',location:'Location',none:''} as Record<string,string>)[weekView.groupBy]),axis));
  let changes=0;
  for(const [name,list] of [...groups.entries()].sort((a,b)=>byValue(a[0],b[0],groupWay(weekView.groupBy)))){
    const track=el('div',{class:'sd-track'+(overlay?' overlay':''),role:'cell'});track.style.setProperty('--ticks',String(Math.ceil(span/step)));  // gridlines under the axis ticks
    // Sessions at the same time stack in lanes (first lane free by then), never on top of each other; with the
    // published layer shown, each layer packs its own lanes (published upper half, draft lower half).
    const lanes:Record<string,number[]>={};let laneCount=1;
    const laneBars:Record<string,{bar:HTMLElement;a:number;b:number;plain:boolean}[]>={};
    for(const s of list){
      const a=Math.max(0,minute(s.start)-from),b=Math.min(span,minute(s.end)-from);if(b<=0||a>=span)continue;
      const ends=lanes[overlay&&s.context?'published':'draft']??=[];let lane=ends.findIndex(e=>e<=a);if(lane<0)lane=ends.length;ends[lane]=b;laneCount=Math.max(laneCount,ends.length);
      // Each supervisor once, their trainees in brackets (planner_teams.ts); the shared TL mark.
      const leadMark=legendMark('lead'),tl=(p:Row)=>on('lead')&&leadMark.on&&p.team_lead?' '+leadMark.short:'',nameOf=(id:string)=>viewName(people.get(id))||'named supervisor';
      const drawn=drawnPeople(s),hidden=drawn.hidden.length;  // a person display's others: counted (Search › Show)
      // Teams as one-line team boxes (team_view.ts) where the bar is tall enough; the half bars of an overlay say them in words.
      const sessionErrs=errorsByShift.get(s.id)!;
      const errs=(pid:string)=>sessionErrs.filter(f=>f.person_id===pid);
      const day0=toLocal(s.start,zone).slice(0,10),rank=(id:string)=>rankOn(ctx.catalogues,id,day0);
      const teams=on('people')&&showPairs('bar')?teamGroups(drawn.shown,s.participants as Row[]).map(t=>({t,problem:teamProblem(t,s.participants as Row[],errs)})).filter(x=>x.t.length>1||x.problem):[];
      // Every rule problem here is one a drawn team says: no "Needs role" badge repeating it.
      const told=!overlay&&teams.some(x=>x.problem)&&sessionErrs.length>0&&sessionErrs.every(f=>BOX_CODES.has(String(f.code)));
      const boxed=overlay?[]:teams,inBox=new Set(boxed.flatMap(x=>x.t.map(e=>e.p))),rest=drawn.shown.filter(p=>!inBox.has(p));
      const who=[(showPairs('bar')?teamText(rest,nameOf,tl,s.participants as Row[]):drawn.shown.map(p=>nameOf(p.person_id)+tl(p)).join(' · ')),hidden?`+${hidden} others`:''].filter(Boolean).join(' · ')||'No one yet';
      // A screen reader hears everyone in full, whatever label the bar shows (the hover card lists them too).
      const fullWho=[teamText(s.participants as Row[],id=>fullNameOf(people.get(id))||'named supervisor',tl),hidden?`${hidden} others`:''].filter(Boolean).join(' · ')||'No one yet';
      const gap=gapOf(s),open=Math.max(0,gap),change=diff(s);if(change)changes++;
      // The same issue marks as the Week grid (S-15): blocking rule findings and double bookings, in icon, count and words.
      const layer=s.context||data.workspace.status==='published'?'published':'draft';
      const notice=ownDutyNotice(s,ctx.me.person_id,layer==='published');
      const away=awayOn(s,layer==='published'?'published':String(data.workspace.status),sessionErrs,id=>fullNameOf(people.get(id)),notice?ctx.me.person_id:null);
      const issues=sessionErrs.length+clashesOf(s).length+(away?.unsaid||0);
      const parts=itemParts(ctx,s,'',zone,props,{only:words}),time=parts.find(x=>x.key==='time'),said=itemWords(parts.filter(x=>x!==time&&x.key!=='duty'));  // the name says both
      const text=itemNodes(parts.filter(x=>x!==time),key,()=>'sd-part');
      const who0=on('people')&&!(boxed.length&&!rest.length&&!hidden)?[el('span',{class:'sd-part','data-part':'people'},who)]:[];
      if(s.uncounted_people)who0.push(uncountedNote(key,s.uncounted_people));text.splice(peopleAfter(parts.filter(x=>x!==time)),0,...who0);
      const shownWords=[text.map(n=>n.textContent||'').filter(Boolean).join(' · '),time?.text].filter(Boolean).join(' ')||s.type_snapshot.name;
      const unshown=[s.type_snapshot.name,...(time?[]:[`${formatTime(s.start,zone)}–${formatTime(s.end,zone)}`]),...said,...(on('people')?[fullWho]:[])].filter(x=>!shownWords.includes(x));
      const locked=layer==='draft'&&!!s.locked&&!weekView.forPrint;
      const bar=el('button',{type:'button',class:`sd-bar${layer==='draft'?' draft':''}${overlay?' half'+(layer==='draft'?' lower':''):''}${s.cancelled?' cancelled':''}${boxed.length?' has-team-box':''}`,
        // The bar's own words as drawn (what · who, when), so saying them names it; then what it does not show.
        'aria-label':`${layer==='draft'?'Draft':'Published'}, ${shownWords}${unshown.map(x=>', '+x).join('')}${open?`, ${plural(open,'open place')}`:gap<0?', every place filled, a team lead, skill or supervisor is missing':''}${issues?`, ${plural(issues,'issue')}`:''}${away?', '+away.words:''}${locked?', locked':''}${layer==='draft'&&outOfDate(data.workspace).has(String(s.id))?', '+checkWords(data.workspace).toLowerCase():''}${change?', '+change.toLowerCase():''}${notice?', '+notice:''}`},
        notice?el('strong',{},notice):null,
        // Two lines: what and who over when, so a short bar still names its duty (its place on the axis says the time).
        time||text.length?el('span',{class:'sd-words'},text.length?el('span',{class:'truncate'},...text.flatMap((n,i)=>i?[' · ',n]:[n])):null,' ',time?el('time',{'data-part':'time'},time.text):null):null,
        ...boxed.map(x=>teamView(x.t,{density:'row',presentational:true,key,nameOf:id=>people.has(id)?viewName(people.get(id)):'Named supervisor',fullName:id=>fullNameOf(people.get(id))||'Named supervisor',rankOf:rank,problem:x.problem,layout:teamLayout()})),
        issues?(()=>{const g=issueGlyph('error',issues);g.classList.add('sd-issue');return key.mark(g,'issue',issueGlyph('error'),'Must fix: breaks a rule or double-booked',LEGEND_ORDER.mark);})():null,
        away?key.mark(badge(away.short,'err'),'absent',badge('1 away','err'),'Absent: leave or rotation',LEGEND_ORDER.mark):null,
        open?key.mark(badge('+'+open,'warn'),'open',badge('+1','warn'),'Open places',LEGEND_ORDER.state):gap<0&&!told?badge('Needs role','warn'):null,locked?lockMark(key):null,layer==='draft'&&!s.cancelled&&outOfDate(data.workspace).has(String(s.id))?waitMark(data.workspace,key):null,change?key.mark(badge(change,'info'),'diff',badge('Changed','info'),'Differs from published',LEGEND_ORDER.state):null);
      if(layer==='draft')bar.dataset.session=s.id;
      // The bar is its layer (fill or dashed), its colour (Colour by, colourRule), and the TL, pairs and closed it says.
      const hue=colours.seen(s,bar);bar.classList.add('duty-'+hue);
      key.mark(bar,'l:'+layer,el('span',{class:`sd-bar key ${layer==='draft'?'draft':''} duty-${hue}`,'aria-hidden':'true'}),layer==='draft'?'Draft':'Published',LEGEND_ORDER.layer);
      if(on('lead')&&leadMark.on&&s.participants.some((p:Row)=>p.team_lead)){const sw=markTag('lead');if(sw)key.mark(bar,'tag:lead',sw,leadMark.label,markOrder(leadMark));}
      if(showPairs('bar')&&overlay&&s.participants.some((p:Row)=>p.supervisor_person_id))key.mark(bar,'pair',el('span',{class:'pchip-with','aria-hidden':'true'},'(supervising …)'),'A supervisor and their named trainees',LEGEND_ORDER.mark);
      if(s.cancelled)key.mark(bar,'closed',el('span',{class:'sd-bar key cancelled lg-mark duty-'+hue,'aria-hidden':'true'},'08:00'),'Session closed',LEGEND_ORDER.state);
      bar.style.setProperty('--lane',String(lane));bar.style.setProperty('left',`calc(${(a/span*100).toFixed(2)}% + 3px)`);bar.style.setProperty('width',`calc(${((b-a)/span*100).toFixed(2)}% - 6px)`);
      bar.addEventListener('click',()=>s.context||hooks.open?(s.context?readOnly(s):hooks.open!(s)):hooks.details(s));
      hoverCard(bar,()=>[el('div',{class:'hc-head'},el('div',{},el('strong',{},s.type_snapshot.name),el('small',{},`${formatTime(s.start,zone)}–${formatTime(s.end,zone)} · ${labelOf(locations.get(s.location_id))}`))),...(notice?[el('p',{},notice)]:[]),el('ul',{class:'hc-people'},...teamGroups(s.participants as Row[]).map(t=>el('li',{},teamView(t,{density:'card',nameOf:id=>fullNameOf(people.get(id))||'Named supervisor',rankOf:rank,
        problem:teamProblem(t,s.participants as Row[],errs),layout:teamLayout(),member:e=>personPill({label:fullNameOf(people.get(e.p.person_id))+tl(e.p)})}))))]);
      (laneBars[`${overlay&&s.context}|${lane}`]??=[]).push({bar,a,b,plain:!boxed.length&&!away&&!issues&&!open&&gap>=0&&!change&&!s.cancelled&&!locked});
      track.append(bar);
    }
    // A short bar's words run on into the free time after it in its lane, so its duty and people stay readable.
    if(!weekView.forPrint)for(const bars of Object.values(laneBars))bars.forEach(({bar,a,b,plain},i)=>{const room=roomAfter(a,b,bars[i+1]?.a??span);
      if(plain&&room>1){bar.classList.add('runs-on');bar.style.setProperty('--room',room.toFixed(2));}});
    track.style.setProperty('--lanes',String(laneCount));
    grid.append(el('div',{class:'sd-row',role:'row'},el('div',{class:'wk-rowhead',role:'rowheader'},el('span',{class:'clamp-2',title:name},name),el('small',{},plural(list.length,'session'))),track));
  }
  void onPage;
  if(!weekView.forPrint)markNow(grid,key,day,zone,from,span);
  const body=shifts.length?el('div',{class:'table-scroll sd-tl-scroll'},grid):scheduleEmpty('day',{filtered:(hooks.unfiltered||data.shifts).some(s=>touchesDay(s,day,zone)),hooks,published:data.workspace.status==='published'});
  return {root:el('div',{class:'sd-day'},nav,dateMarks(data.date_set_markers?.[day]),body,key.root),changes};
}
/** How many times its own width a Day bar's words may take: up to the next bar in its lane (`next`, minutes), less a
 *  little air. 1 when there is no useful room. */
export const roomAfter=(start:number,end:number,next:number)=>{const free=next-end;return free>=30?(next-start-10)/(end-start):1;};
/** Where a moment falls on the Day axis, in percent of its width; null when the axis does not show it. `local` is the
 *  department's own date and time (yyyy-mm-ddThh:mm); the axis runs `span` minutes from minute `from` of `day` and may
 *  reach into the next morning. */
export function nowOnAxis(local:string,day:string,from:number,span:number):number|null{
  const date=local.slice(0,10),next=date===addDays(day,1);
  if(date!==day&&!next)return null;
  const at=(next?1440:0)+clock(local.slice(11,16))-from;
  return at<0||at>span?null:at/span*100;
}
/** The Now line down every lane of today's Day view: who is on at this moment is whoever's bar it meets. It moves each
 *  minute while the view is open, and is an entry in the view's key. */
function markNow(grid:HTMLElement,key:Legend,day:string,zone:string,from:number,span:number){
  const at=()=>nowOnAxis(toLocal(new Date(serverNow()).toISOString(),zone),day,from,span);
  if(at()===null)return;
  const lines=[...grid.querySelectorAll<HTMLElement>('.sd-track,.sd-axis')].map(host=>{
    const line=key.mark(el('span',{class:'sd-now','aria-hidden':'true'}),'now',el('span',{class:'sd-now-key','aria-hidden':'true'}),'Now',LEGEND_ORDER.day);
    host.prepend(line);return line;});
  const place=()=>{const x=at();for(const line of lines){line.hidden=x===null;if(x!==null)line.style.setProperty('left',x.toFixed(2)+'%');}};
  place();
  const timer=window.setInterval(()=>{if(grid.isConnected)place();else window.clearInterval(timer);},60_000);
}
// ---- Overlap: where a draft fits beside the published rotas (GET /api/schedule/overlaps) ----
/** `archived`: archived published rotas that keep some of the days (rota_lifecycle.ts archivedHolds). `takes`: those that
 *  lose days for good when this rota is published (archivedTaken). */
export type Overlaps={starts_on:string;ends_on:string;publications:Row[];drafts:Row[];archived?:Row[];takes?:Row[];conflict:boolean;options:Row[]};
export type OverlapValue={choice:'start_after'|'replace_from'|'amend';starts_on:string;publication_id?:string};
