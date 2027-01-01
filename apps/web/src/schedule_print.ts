/** Dedicated data-driven Week and Month paper renderer: constructs print-native tables directly from
 *  structured `PrintData` without cloning interactive screen DOM. Renders softly tinted service blocks with
 *  high-contrast pill headers, vertical start-time stacking separated by dashed rules, hierarchical `├`/`└`
 *  supervision trees, collision-aware `paperLabels`, and enforces `sessionsRendered === sessionsInView`. */
import {colourOf,el,labelOf,legend,legendMark,markOf,plural,rankColour,toLocal,WEEKEND_DAYS,type Legend} from './dom.js';
import {icon} from './icons.js';
import {EXTERNAL_MARK,LEGEND_ORDER,markOrder,NC,OVER_KEY,UNCOUNTED,UNCOUNTED_KEY,type LegendItem,type MarkKey,type MarkMode} from './marks.js';
import {breakable} from './export_render.js';
import type {Context} from './forms.js';
import type {PersonLabel,ViewProperty} from './generated.js';
import {fullNameOf,paperLabels} from './person_label.js';
import {personPill} from './person_pill.js';
import {NO_PLACE_CODES,absentFrom,addDays,isClosed,placesNumber,staffingTally,findingsNow,outOfDate,waitsForCheck,paperCounts,type RoleGap} from './planner_logic.js';
import {teamGroups} from './planner_teams.js';
import {dutyRole} from './terms.js';
import {coverOf,drawnPeople,openBeside,roleGap,showPairs as pairsShown,teamLayout,type WeekHooks} from './planner_week.js';
import {byValue,dimensionReader,dutyTime,personTags,priorityTag,type Dim} from './schedule_dimensions.js';
import {dutyColour,weekView} from './week_state.js';
import {propertiesOf,sessionCode} from './schedule_item.js';
import {sessionPlace} from './session_place.js';
import type {SortKey} from './table_view.js';
import {BOX_CODES,PROBLEM_KEY,problemSaid,statesShortfall,teamProblem,type TeamLayout} from './team_view.js';
import {timeOfDayAt,timesOfDay} from './times_of_day.js';
import type {Row,WorkspaceData} from './types.js';

export interface PrintPerson{
  id:string;
  display_name:string;
  short_code?:string;
  pager?:string;
  staff_number?:string;
  rank?:string;
  rank_id?:string;
  tags?:{id:string;name:string;colour:string}[];
}

export interface PrintColourKey{
  key:string;
  label:string;
  colour:string;
  swatch?:string;
}

export interface PrintParticipant{
  id:string;
  person_id:string;
  start:string;
  end:string;
  participation?:string;
  supervisor_person_id?:string|null;
  /** Their supervisor is absent on this session, so nothing says they work with them. */
  supervisor_absent?:boolean;
  /** What the screen's marker says of the team this person heads, a trainee without a supervisor above all (team_view.ts
   *  teamProblem). `open`: a place nobody fills, which the session's own open places leave to these words. */
  team_problem?:{words:string;open:boolean};
  /** The rota check does not let them fill a place here (not eligible, a mandatory restriction): the count beside their
   *  name leaves them out, so their name says that too, never why. Someone absent says that instead. A draft's alone. */
  uncounted?:boolean;
  team_lead?:boolean;
  overtime?:boolean;
  external?:boolean;
  absent?:boolean;
  proposed_remove?:boolean;
  /** Their ranks, programmes and tags on the day (export_layout.ts rows, columns and groups). */
  dims?:Record<'rank'|'programme'|'tag',string[]>;
  rank?:string;
  hue?:string;
  colour_key?:PrintColourKey;
  segments?:{start:string;end:string}[];
  [key:string]:unknown;
}

export interface PrintSession{
  id:string;
  day:string;
  start:string;
  end:string;
  time:string;
  hours:string;
  session_units?:number;
  session_unit_basis?:'fixed'|'proportional';
  type_id:string;
  type_name:string;
  type_code:string;
  service_ids:string[];
  service_name:string;
  location_id:string;
  location_name:string;
  colour:string;
  colour_key?:PrintColourKey;
  participants:PrintParticipant[];
  hidden_count?:number;
  closed?:boolean;
  closed_reason?:string;
  context?:boolean;
  open_places?:number;
  open_form?:'chip'|'count'|'text';
  role_gap?:RoleGap|null;
  /** The same as the check says, whether or not the view on screen shows it; `role_said`: its people's own words say it (team_problem). */
  role_known?:RoleGap|null;role_said?:boolean;
  proposed_additions?:{person_id:string}[];
  required?:number;
  /** Changed since the check, which has not answered yet. */
  waiting?:boolean;
  /** Everyone who counts towards `required`, also past it, as the check says and the screen counts. */
  available?:number;
  /** The checked coverage of this session as recorded; null or absent: not known, never read as none needed. */
  cover?:{required:number;available:number;open:number}|null;
  /** Open places as the check says, whether or not the view on screen shows them. */
  open_known?:number;
  /** Open places of the draft as it is, whatever an auto-schedule proposal on screen would fill. */
  open_settled?:number;
  /** Those of `open_known` that are a missing supervisor's, for a card that says so in words (team_problem). */
  open_said?:number;
  /** On published paper: how many here fill no place, so that nobody's name says it. 0 where that number would point at
   *  them all the same, because nobody else on it is named here; every sum adds these alone, so none can be worked out. */
  uncounted_people?:number;
  /** Its colour and short code by each thing an export may colour by, and the time of day it starts in. */
  hues?:Record<PrintColourBy,string>;
  codes?:Record<PrintColourBy,string>;
  part?:{key:string;name:string;start:string};
}
export type PrintColourBy='type'|'service'|'location'|'time_of_day';

export interface PrintData{
  mode:'week'|'month';
  days:string[];
  week_start:number;
  weekend_days:number[];
  timezone:string;
  sessions:PrintSession[];
  people:Record<string,PrintPerson>;
  label:PersonLabel;
  group_by:Dim|'none';
  then_by:Dim|'none';
  group_sort?:SortKey[];
  sort_by:'time'|'type'|'place'|'hours'|'code';
  colour_by:'type'|'service'|'role'|'person'|'tag'|'time_of_day';
  properties:ViewProperty[];
  compact?:boolean;
  staffing?:boolean;
  checked?:boolean;
  /** The draft or what it is checked against changed since its check. */
  check_old?:boolean;
  checks?:boolean;
  team_layout?:TeamLayout;
  show_pairs?:boolean;
  marks?:MarkMode;
  draft_bounds?:[string,string]|null;
  published_ranges?:[string,string][];
  date_markers?:Record<string,{name:string;colour?:string}[]>;
  service_hues?:Record<string,string>;
  own_person_id?:string|null;
  empty_title?:string;
  empty_line?:string;
  self_keyed_duties?:boolean;
  /** Whether this reader's Schedule shows places filled and needed. */
  tallies?:boolean;
  /** The server kept some participants from this reader: a session without names is never said to have no one. */
  people_partial?:boolean;
  /** Everyone named in any part of the same export, so names told apart by a number are the same in each part. */
  everyone?:readonly string[];
  /** Sessions of the day before the first that run on into it: they belong to that day, so an export counts them. */
  earlier?:number;
}

const namedOn=(s:PrintSession)=>[...s.participants,...(s.proposed_additions||[])].map(p=>p.person_id);
/** One export drawn in parts (a page a week): people who would read the same are told apart once, over all of it. A part
 *  may hold only its own people, so a record one part has serves the others: no one is gone in one week and named in the next. */
export function nameOnce<T extends {data?:PrintData;schedule?:PrintData}>(parts:readonly T[]):T[]{
  const once=(all:(PrintData|undefined)[]):(PrintData|undefined)[]=>{
    const everyone=[...new Set(all.flatMap(d=>d?d.sessions.filter(s=>d.days.includes(s.day)).flatMap(namedOn):[]))].sort();
    const known=Object.fromEntries(everyone.flatMap(id=>{const p=all.find(d=>d?.people[id])?.people[id];return p?[[id,p]]:[];}));
    return all.map(d=>d&&{...d,everyone,people:{...known,...d.people}});
  };
  const data=once(parts.map(x=>x.data)),schedule=once(parts.map(x=>x.schedule));
  return parts.map((x,i)=>({...x,data:data[i],schedule:schedule[i]}));
}

export interface PrintRenderResult{
  root:HTMLElement;
  legend:HTMLElement;
  sessionsInView:number;
  sessionsRendered:number;
  dropDutyTypes:boolean;
}

const WEEKDAY_FMT=new Intl.DateTimeFormat('en-GB',{weekday:'short',timeZone:'UTC'});
const MONTH_FMT=new Intl.DateTimeFormat('en-GB',{month:'short',timeZone:'UTC'});
const dayName=(day:string)=>WEEKDAY_FMT.format(new Date(day+'T12:00:00Z'));
const monthShort=(day:string)=>MONTH_FMT.format(new Date(day+'T12:00:00Z'));
const dayDow=(day:string)=>new Date(day+'T12:00:00Z').getUTCDay();
const ROW_FACTS=['time','location','service','hours'] as const;
const WORD_JOINER='\u2060';

export function formatSessionUnits(value:number):string{
  const rounded=Math.round(value*10000)/10000;
  return String(Object.is(rounded,-0)?0:rounded);
}

function asRow(p:PrintPerson):Row{
  return {id:p.id,revision:0,display_name:p.display_name,short_code:p.short_code||'',pager:p.pager||'',staff_number:p.staff_number||''};
}

function propOf(props:readonly ViewProperty[],key:ViewProperty['key']):ViewProperty{
  return props.find(p=>p.key===key)||{key,on:false};
}

function placeShort(place:string,group:string):string{
  if(!group)return place;
  if(place.endsWith(' · '+group))return place.slice(0,-(group.length+3));
  const rest=place.length>group.length+1&&place.toLowerCase().startsWith(group.toLowerCase()+' ')?place.slice(group.length+1).replace(/^[·\-–—:\s]+/,''):'';
  return rest||place;
}

function groupWay(sort:readonly SortKey[]|undefined,dim:string):1|-1{
  return sort?.some(([k,d])=>k===dim&&d==='desc')?-1:1;
}

function dimValue(by:Dim|'none',s:PrintSession):string{
  if(by==='type')return s.type_name;
  if(by==='location')return s.location_name;
  if(by==='time')return s.time;
  if(by==='none')return 'All sessions';
  return s.service_name||'No service';
}

function markBadge(item:LegendItem,mode:Exclude<MarkMode,'off'>):HTMLElement{
  return markOf(item,mode);
}

/** Build the compact paper representation of a Week or Month schedule directly from `PrintData`. */
/** Lets a run of letters longer than any day column wants break (export_render.ts breakable), so one name neither prints
 *  over the next day nor shrinks the whole sheet to make room. Nothing is added to the text. */
function breakLong(n:Element){
  if(breakable(n.textContent||'').length<2)return;  // nearly every name: left as it is
  n.replaceChildren(...[...n.childNodes].flatMap((c):(Node|string)[]=>c.nodeType!==3?[c]:breakable(c.textContent!) as (Node|string)[]));
}
export function renderSchedulePrint(data:PrintData):PrintRenderResult{
  const key=legend('Key');
  const daySet=new Set(data.days);
  const inView=data.sessions.filter(s=>daySet.has(s.day));
  const sessionsInView=inView.length;
  let sessionsRendered=0;
  const markMode:MarkMode=data.marks??'icons';
  const showPairs=data.show_pairs!==false;
  const prop=(k:ViewProperty['key'])=>propOf(data.properties,k);
  // Places are counted on this paper: who fills none is said beside the count, and what the count's two numbers are.
  const counts=data.checked&&data.checks!==false&&(prop('open').on||data.staffing);
  const ratio=<T extends Element>(n:T,t:{have:number;need:number;over:boolean}):T=>{if(!data.checked||data.checks===false||!t.need)return n;
    key.mark(n,'cover',el('b',{class:'lg-mark','aria-hidden':'true'},'2/3'),'Places filled / needed',LEGEND_ORDER.state);
    return t.over?key.mark(n,'cover-over',el('b',{class:'lg-mark','aria-hidden':'true'},'5/2'),OVER_KEY,LEGEND_ORDER.state):n;};
  const weekendSet=new Set(data.weekend_days);
  const isWknd=(d:string)=>weekendSet.has((dayDow(d)+6)%7);
  const outside=(d:string)=>!!data.draft_bounds&&(d<data.draft_bounds[0]||d>=data.draft_bounds[1]);
  const inForce=(d:string)=>outside(d)&&(data.published_ranges||[]).some(([a,b])=>d>=a&&d<b);

  // Scope paperLabels strictly to people actually printed, here or in another part of this export (never unprinted catalogue rows).
  const personRows=new Map<string,Row>();
  const printedRows=new Map<string,Row>();
  const rowFor=(id:string)=>{
    let row=personRows.get(id);
    if(!row){
      const p=data.people[id];
      row=p?asRow(p):{id,revision:0,display_name:fullNameOf(undefined)};
      personRows.set(id,row);
    }
    return row;
  };
  for(const id of [...(data.everyone||[]),...inView.flatMap(namedOn)])printedRows.set(id,rowFor(id));
  const labelFor=paperLabels(printedRows.values(),data.label);
  // Someone on a draft whose record is gone has the screen's words for one, two of them told apart, and never an id.
  const gone=[...printedRows.keys()].filter(id=>!data.people[id]).sort(),noRecord=(id:string)=>fullNameOf(undefined)+(gone.length>1&&gone.includes(id)?` (${gone.indexOf(id)+1})`:'');
  const shownName=(id:string)=>data.people[id]?labelFor(rowFor(id)):noRecord(id);
  const fullName=(id:string)=>data.people[id]?.display_name||noRecord(id);

  // Legend stamping helpers (every mark drawn registers itself for per-page filtering).
  const stampWeekend=<T extends Element>(n:T)=>key.mark(n,'weekend','lg-weekend','Weekend',LEGEND_ORDER.day);
  const stampOutside=<T extends Element>(n:T)=>key.mark(n,'outside','lg-outside','Outside this rota',LEGEND_ORDER.day);
  const stampCtx=<T extends Element>(n:T)=>key.mark(n,'ctx',el('span',{class:'pchip sd-greychip lg-mark','aria-hidden':'true'},'Name'),'Published, read-only',LEGEND_ORDER.layer);
  const stampOpen=<T extends Element>(n:T)=>key.mark(n,'open',el('span',{class:'pchip gap lg-mark','aria-hidden':'true'},prop('open').form==='count'?'+1':'+ 1 open place'),'Open place',LEGEND_ORDER.state);
  const stampTree=<T extends Element>(n:T)=>key.mark(n,'team',el('span',{class:'sp-branch lg-mark','aria-hidden':'true'},'└'),'Supervision team',LEGEND_ORDER.code);
  const stampColour=<T extends Element>(n:T,ck?:PrintColourKey):T=>{
    if(!ck)return n;
    return key.mark(n,ck.key,ck.swatch||'duty-'+ck.colour,ck.label,LEGEND_ORDER.colour);
  };
  const stampMark=(k:MarkKey|'ext',override?:LegendItem):HTMLElement|null=>{
    if(markMode==='off')return null;
    const item:LegendItem|undefined=k==='ext'?EXTERNAL_MARK:(override||legendMark(k));
    if(!item||item.on===false)return null;
    const node=markBadge(item,markMode),sw=markBadge(item,markMode);
    return key.mark(node,'mark:'+item.key,sw,item.label,markOrder({order:item.order??4}));
  };

  // Week view row headers already name every duty type with its colour pill when Colour by is Duty type.
  const dropDutyTypes=data.mode==='week'&&data.colour_by==='type'&&data.self_keyed_duties!==false;
  const isDutyKey=(k:string)=>k.startsWith('t:')||k.startsWith('c:t:');

  /** Build one person pill with whole-word wrapping and non-breaking attachment of last word + marks + first tag chip. */
  function personChip(s:PrintSession,p:PrintParticipant,isSup:boolean,inTree:boolean):HTMLElement{
    const full=fullName(p.person_id),own=!!data.own_person_id&&p.person_id===data.own_person_id&&s.participants.length===1;
    const label=own?ownSummary(s):shownName(p.person_id);
    const hue=p.hue||s.colour;
    const marks:HTMLElement[]=[];
    if(!s.context&&markMode!=='off'){
      if(p.team_lead&&prop('lead').on){const m=stampMark('lead');if(m)marks.push(m);}
      if(p.overtime&&prop('overtime').on){const m=stampMark('ot');if(m)marks.push(m);}
      if(p.external){const m=stampMark('ext');if(m)marks.push(m);}
      if(!inTree&&p.participation==='supervisor'){const m=stampMark('sup');if(m)marks.push(m);}
      if(!inTree&&p.participation==='trainee'){const m=stampMark('tr');if(m)marks.push(m);}
    }
    // Optional inline properties (code on Week/Month; time/location/service/duty/hours on Month when enabled).
    const extras:HTMLElement[]=[];
    if(!s.context){
      if(prop('code').on&&s.type_code){
        const c=el('span',{class:'pchip-meta','data-part':'code'},s.type_code);
        key.mark(c,'code',el('span',{class:'pchip-meta lg-mark','aria-hidden':'true'},'M'),'Duty code',2);
        extras.push(c);
      }
      if(data.mode==='month'){
        if(prop('location').on&&s.location_name&&data.group_by!=='location')extras.push(el('span',{class:'pchip-meta','data-part':'location'},s.location_name));
        if(prop('duty').on&&s.type_name&&data.group_by!=='type')extras.push(el('span',{class:'pchip-meta','data-part':'duty'},s.type_name));
        if(prop('hours').on&&s.hours)extras.push(el('span',{class:'pchip-meta','data-part':'hours'},s.hours));
      }
    }
    const personTags=!s.context&&prop('tags').on?(data.people[p.person_id]?.tags||[]):[];
    const tagForm=prop('tags').form;

    const chip=el('span',{
      class:`pchip sp-pchip${s.context?' sd-greychip':' duty-'+hue}${isSup?' sup':''}${p.absent?' absent':''}${p.proposed_remove?' proposed-remove':''}`,
      'data-person':p.person_id,
      'data-shift':s.id,
      'aria-label':`${full}, ${s.type_name}, ${s.time}`,
    });
    if(s.context)stampCtx(chip);
    else if(p.colour_key&&!(dropDutyTypes&&isDutyKey(p.colour_key.key)))stampColour(chip,p.colour_key);
    else if(s.colour_key&&!(dropDutyTypes&&isDutyKey(s.colour_key.key)))stampColour(chip,s.colour_key);
    if(p.absent)key.mark(chip,'absent',el('span',{class:'pchip absent lg-mark','aria-hidden':'true'},'Name'),'Absent: leave or rotation',3);
    if(p.uncounted&&counts)marks.push(key.mark(markOf(NC,markMode==='icons'?'icons':'letters'),'nc',markOf(NC,markMode==='icons'?'icons':'letters'),NC.label,3));
    if(p.proposed_remove)key.mark(chip,'remove',el('span',{class:'pchip proposed-remove lg-mark','aria-hidden':'true'},'Name'),'Proposed removal',3);

    // Person pill via SSOT personPill (no screen narrow/tight alt forms on paper); marks + first tag attach via
    // U+2060 + `.nw` so marks and first tag never orphan onto a new line alone.
    const tail:Node[]=[];
    if(marks.length||extras.length){
      tail.push(document.createTextNode(WORD_JOINER),el('span',{class:'nw sp-marks'},...marks,...extras));
    }
    if(personTags.length){
      if(tagForm==='text'){
        tail.push(document.createTextNode(' '),el('span',{class:'pchip-meta pchip-tags','data-part':'tags'},personTags.map(t=>'#'+t.name).join(' ')));
      }else{
        const chips=personTags.map(t=>el('span',{class:`tag-chip duty-${t.colour}`,'data-lg-self':''},'#'+t.name));
        const first=el('span',{class:'nw sp-tag-first'},chips[0]);
        const rest=chips.slice(1).flatMap(c=>[' ',c]);
        tail.push(document.createTextNode(WORD_JOINER),el('span',{class:'pchip-tags','data-part':'tags'},first,...rest));
      }
    }
    personPill({base:chip,label,full,sup:isSup,extra:tail});
    return chip;
  }

  function ownSummary(s:PrintSession):string{
    const named=new Set<string>([data.group_by,data.then_by]);
    const svc=s.service_ids.length?s.service_name:'';
    const place=sessionPlace(named.has('service')?[]:[svc],named.has('location')?'':s.location_name);
    return [named.has('time')?'':s.time,place].filter(Boolean).join(' · ')||'On duty';
  }

  /** Build all content nodes (teams, standalone pills, open places, closed pill) for one session. */
  function sessionNodes(s:PrintSession):HTMLElement[]{
    sessionsRendered++;
    const out:HTMLElement[]=[];
    if(s.closed){
      const c=el('span',{class:'pchip closed','data-shift':s.id},'Closed');
      if(s.context)stampCtx(c);
      out.push(c);
      return out;
    }
    const groups=showPairs?teamGroups(s.participants):s.participants.map(p=>[{p,depth:0,missing:false,trainees:0}]);
    for(const team of groups){
      const problem=showPairs&&!s.context?team[0]?.p.team_problem:undefined;
      if(showPairs&&(team.length>1||problem)){
        // With no supervisor here, what is missing stands in their place, over the trainee.
        const sup=team.length>1?team[0]:null,kids=sup?team.slice(1):team;
        const shape=problem?.open?'pchip gap sp-need':'sp-need',note=problem?key.mark(el('span',{class:shape},el('span',{class:'pchip-text'},problem.words)),'need',
          el('span',{class:shape+' lg-mark','aria-hidden':'true'},problem.words),PROBLEM_KEY,LEGEND_ORDER.state):null;
        const rows=kids.map((k,idx)=>el('div',{class:'tm-row tm-tr sp-tree-row'},
          el('span',{class:'sp-branch','aria-hidden':'true'},idx===kids.length-1?'└':'├'),
          personChip(s,k.p,false,true)));
        const box=el('div',{
          class:`team-box ${data.team_layout||'tree'} sp-team${s.context?'':' duty-'+s.colour}`,
          role:'group',
          'data-shift':s.id,
          'aria-label':(problem?problem.words+': ':'')+(sup?fullName(sup.p.person_id)+' supervising ':'')+kids.map(k=>fullName(k.p.person_id)).join(', '),
        },el('div',{class:'tm-row tm-sup'},sup?personChip(s,sup.p,true,true):null,note),el('div',{class:'tm-kids sp-tree-kids'},...rows));
        stampTree(box);
        out.push(box);
      }else{
        for(const entry of team)out.push(personChip(s,entry.p,false,false));
      }
    }
    if(s.hidden_count&&s.hidden_count>0){
      const o=el('span',{class:'pchip others','data-shift':s.id},el('span',{class:'pchip-text'},`+${s.hidden_count}`));
      key.mark(o,'others',el('span',{class:'pchip others lg-mark','aria-hidden':'true'},'+2'),'Others on the session, not shown by the search',3);
      out.push(o);
    }
    for(const a of s.proposed_additions||[]){
      const add=personPill({base:el('span',{class:`sp-pchip proposed-add duty-${s.colour}`,'data-person':a.person_id,'data-shift':s.id,'aria-label':`Proposed: ${fullName(a.person_id)}`}),
        label:'+ '+shownName(a.person_id),full:fullName(a.person_id)});
      key.mark(add,'add',el('span',{class:'pchip proposed-add lg-mark','aria-hidden':'true'},'+ Name'),'Proposed addition',3);
      out.push(add);
    }
    if(!s.context&&s.open_places&&s.open_places>0&&prop('open').on){
      const text=s.open_form==='count'||prop('open').form==='count'?`+${s.open_places}`:`+ ${s.open_places} open place${s.open_places>1?'s':''}`;
      out.push(stampOpen(el('span',{class:'pchip gap','data-shift':s.id},el('span',{class:'pchip-text'},text))));
    }else if(!s.context&&s.role_gap&&prop('open').on){
      const words=s.role_gap==='lead'?(prop('open').form==='count'?(legendMark('lead').short+'?'):'Choose team lead'):'Needs a skill or supervisor';
      const g=el('span',{class:'pchip gap role-gap','data-shift':s.id},el('span',{class:'pchip-text'},words));
      key.mark(g,'role-gap',el('span',{class:'pchip gap role-gap lg-mark','aria-hidden':'true'},'!'),words,3);
      out.push(g);
    }else if(!s.participants.length&&!(s.proposed_additions?.length)){
      const emptyLabel=s.context?'No one':'No one yet';
      const n=el('span',{class:'pchip '+(s.context?'sd-greychip':'empty'),'data-shift':s.id},el('span',{class:'pchip-text'},emptyLabel));
      if(s.context)stampCtx(n);
      out.push(n);
    }
    // Paper has no hover: a session changed since its check says so in words.
    if(s.waiting&&data.checks!==false)out.push(waitNote());
    if(s.uncounted_people&&counts)out.push(key.mark(el('span',{class:'pchip-meta sp-uncounted','data-shift':s.id},`${s.uncounted_people} ${UNCOUNTED}`),'uncounted',
      el('i',{class:'lg-mark','aria-hidden':'true'},`3 ${UNCOUNTED}`),UNCOUNTED_KEY,LEGEND_ORDER.state));
    return out;
  }

  const waitNote=(n=1)=>key.mark(el('span',{class:'wk-pending'},icon('clock'),el('small',{},n>1?`${n} not checked`:'Not checked')),'waiting',el('span',{class:'wk-pending lg-mark','aria-hidden':'true'},icon('clock')),'Changed since the last check',3);
  const waits=(n:number)=>n&&data.checks!==false?waitNote(n):'';
  function tally(list:readonly PrintSession[]){
    const live=list.filter(s=>!s.closed);
    // The screen's own count (planner_week.ts tally), so paper never says another number: 4/3 is over, not 3/3 filled.
    return {...staffingTally(live.map(s=>s.required===undefined?undefined:{required:s.required,available:s.available||0,open:s.open_places||0,old:s.waiting}),live.length),sessions:live.length};
  }

  const byDay=new Map<string,PrintSession[]>();
  for(const s of inView){const l=byDay.get(s.day)||[];l.push(s);byDay.set(s.day,l);}
  const onDay=(d:string)=>byDay.get(d)||[];

  const grid=data.mode==='month'?buildMonth():buildWeek();

  if(sessionsRendered!==sessionsInView){
    throw new Error(`Print completeness mismatch: rendered ${sessionsRendered} of ${sessionsInView} sessions in view.`);
  }
  grid.dataset.spMode=data.mode;
  grid.dataset.spSessionsInView=String(sessionsInView);
  grid.dataset.spSessionsRendered=String(sessionsRendered);

  grid.querySelectorAll('.pchip-name,.pchip-meta').forEach(breakLong);

  // Synchronously flush key items into DOM so pagesOf can clone/filter immediately.
  key.follow([grid]);
  const root=el('div',{class:'sp-root'},grid);
  return {root,legend:key.root,sessionsInView,sessionsRendered,dropDutyTypes};

  // ---- Week paper grid ----
  function buildWeek():HTMLElement{
    const days=data.days;
    const g=el('div',{class:'wk-grid sp-grid sp-week'+(data.compact?' compact':'')+(days.length>7?' long':''),role:'table','aria-label':'Week schedule'});
    g.style.setProperty('--days',String(days.length));
    const cornerLabel=({service:'Service',type:'Duty type',location:'Location',time:'Duty time',none:'Session'} as Record<string,string>)[data.group_by]||'Service';
    const head=el('div',{class:'wk-row wk-head',role:'row'},el('div',{class:'wk-corner',role:'columnheader'},cornerLabel));
    for(const d of days){
      const wknd=isWknd(d),out=outside(d),t=tally(onDay(d));
      const cov=data.staffing&&!out?ratio(el('span',{class:'wk-cov'},!t.sessions?'—':data.checked&&data.checks!==false?placesNumber(t):String(t.sessions),waits(t.old)),t):null;
      const markers=(data.date_markers?.[d]||[]).map(m=>el('span',{class:`sp-date-mark${m.colour?' duty-'+m.colour:''}`},m.name));
      const cell=el('div',{class:`wk-day${wknd?' weekend':''}${t.short?' short':t.over?' over':''}${out?' sd-ctx':''}${data.draft_bounds&&d===data.draft_bounds[0]?' sd-edge':''}`,role:'columnheader'},
        el('div',{class:'wk-day-top'},el('strong',{},dayName(d)),el('span',{},String(Number(d.slice(8)))),cov),
        markers.length?el('div',{class:'sp-date-marks'},...markers):'');
      if(wknd)stampWeekend(cell);
      if(out){stampOutside(cell);if(inForce(d))stampCtx(cell);}
      head.append(cell);
    }
    g.append(head);

    if(!inView.length){
      g.append(el('div',{class:'wk-empty'},el('p',{class:'muted'},data.empty_title||'No sessions')));
      return g;
    }

    const thenBy=data.group_by!=='none'&&data.then_by!=='none'&&data.then_by!==data.group_by?data.then_by:null;
    const groups=new Map<string,{name:string;rows:Map<string,{sub:string;type:string;place:string;time:string;service:string;hours:string;colour:string;shifts:PrintSession[]}>}>();
    for(const s of inView){
      const gn=dimValue(data.group_by,s),sub=thenBy?dimValue(thenBy,s):'';
      if(!groups.has(gn))groups.set(gn,{name:gn,rows:new Map()});
      const rk=`${sub}|${s.type_id}|${s.location_id}|${s.time}${prop('service').on||thenBy==='service'?'|'+s.service_name:''}`;
      const rows=groups.get(gn)!.rows;
      if(!rows.has(rk))rows.set(rk,{sub,type:s.type_name,place:placeShort(s.location_name,gn),time:s.time,service:s.service_name,hours:s.hours,colour:s.colour,shifts:[]});
      rows.get(rk)!.shifts.push(s);
    }
    const ordered=[...groups.values()].sort((a,b)=>byValue(a.name,b.name,groupWay(data.group_sort,data.group_by)));
    const coloursGroups=data.group_by==='service'&&data.colour_by==='service'||data.group_by==='type'&&data.colour_by==='type';

    const groupHue=(list:PrintSession[])=>{
      const s0=list[0];if(!s0||!coloursGroups)return 'slate';
      return data.group_by==='service'?(data.service_hues?.[s0.service_ids[0]]||s0.colour):s0.colour;
    };

    const rowFacts=(r:{time:string;place:string;service:string;hours:string})=>{
      const text={time:r.time,location:r.place,service:r.service,hours:r.hours};
      const headed=new Set<string>([data.group_by,thenBy||'']);
      return ROW_FACTS.map(k=>({k,p:prop(k)})).filter(x=>x.p.on&&!headed.has(x.k))
        .sort((a,b)=>data.properties.indexOf(a.p)-data.properties.indexOf(b.p))
        .map(({k,p})=>el('span',{class:(p.form==='chip'?'wk-fact chip':'wk-fact')+' wk-fact-'+k},text[k]));
    };

    const groupRow=(name:string,all:PrintSession[],sub:boolean)=>{
      const hue=sub?'slate':groupHue(all);
      const gh=el('div',{class:`wk-group-head sp-group-head duty-${hue}`,role:'rowheader'},
        el('span',{class:'sp-group-title'},el('span',{class:`wk-swatch duty-${hue}`,'aria-hidden':'true'}),el('strong',{class:'clamp-2'},name),el('span',{class:'wk-count'},String(all.length))));
      if(!sub&&all[0]&&coloursGroups&&all[0].colour_key&&!(dropDutyTypes&&isDutyKey(all[0].colour_key.key)))stampColour(gh,all[0].colour_key);
      const row=el('div',{class:'wk-row wk-group'+(sub?' wk-subgroup':''),role:'row'},gh);
      for(const d of days){
        const wknd=isWknd(d),out=outside(d);
        const t=tally(all.filter(s=>s.day===d));
        const showSum=data.staffing&&!out&&(ordered.length>1||sub);
        const cell=el('div',{class:`wk-cell${showSum?' wk-sum':''}${wknd?' weekend':''}${out?' sd-ctx':''}`,role:'cell'},
          !showSum?'':!t.sessions?el('span',{class:'wk-none'},'—'):data.checked&&t.need?ratio(el('span',{class:t.short?'short':t.over?'over':t.old?'wk-none':'ok'},el('b',{},`${t.have}/${t.need}`),t.short?' short':t.over?' over':t.old?'':' filled'),t):el('span',{class:'wk-none'},plural(t.sessions,'session')),showSum&&t.sessions?waits(t.old):'');
        if(wknd)stampWeekend(cell);
        row.append(cell);
      }
      return row;
    };

    const appendRows=(list:{type:string;place:string;time:string;service:string;hours:string;colour:string;shifts:PrintSession[]}[])=>{
      const sorted=[...list].sort((a,b)=>data.sort_by==='type'?a.type.localeCompare(b.type)||a.time.localeCompare(b.time)
        :data.sort_by==='place'?a.place.localeCompare(b.place)||a.time.localeCompare(b.time)
        :a.time.localeCompare(b.time)||a.type.localeCompare(b.type)||a.place.localeCompare(b.place));
      for(const r of sorted){
        const rh=el('div',{class:`wk-rowhead sp-rowhead duty-${r.colour}`,role:'rowheader'},
          el('div',{class:'wk-rowhead-in'},el('span',{class:`sp-duty-pill duty-${r.colour} clamp-2`},r.type),el('small',{},...rowFacts(r))));
        if(!dropDutyTypes&&r.shifts[0]?.colour_key)stampColour(rh,r.shifts[0].colour_key);
        const row=el('div',{class:'wk-row sp-row',role:'row'},rh);
        for(const d of days){
          const wknd=isWknd(d),out=outside(d);
          const here=r.shifts.filter(s=>s.day===d).sort((a,b)=>a.start.localeCompare(b.start));
          const cell=el('div',{class:`wk-cell sp-cell${wknd?' weekend':''}${out?' sd-ctx':''}${here.length===1?' sp-block duty-'+here[0].colour:''}`,role:'cell'});
          if(wknd)stampWeekend(cell);
          if(here.length===1){
            const s=here[0];
            cell.dataset.spSession=s.id;cell.dataset.shift=s.id;
            cell.append(...sessionNodes(s));
          }else if(here.length>1){
            cell.classList.add('sp-multi');
            for(const s of here){
              const headMeta=s.time&&here.some(x=>x.time!==s.time)?el('div',{class:'sp-session-head'},el('span',{class:`sp-pill duty-${s.colour}`},s.time)):'';
              const block=el('div',{class:`sp-session sp-block duty-${s.colour}`,'data-sp-session':s.id,'data-shift':s.id},headMeta,el('div',{class:'sp-session-body'},...sessionNodes(s)));
              cell.append(block);
            }
          }
          row.append(cell);
        }
        g.append(row);
      }
    };

    for(const group of ordered){
      const rows=[...group.rows.values()],all=rows.flatMap(r=>r.shifts);
      g.append(groupRow(group.name,all,false));
      if(!thenBy){appendRows(rows);continue;}
      const subs=new Map<string,typeof rows>();
      for(const r of rows)subs.set(r.sub,[...(subs.get(r.sub)||[]),r]);
      for(const [sub,list] of [...subs].sort((a,b)=>byValue(a[0],b[0],groupWay(data.group_sort,thenBy)))){
        g.append(groupRow(sub,list.flatMap(r=>r.shifts),true));
        appendRows(list);
      }
    }
    return g;
  }

  // ---- Month paper grid (compact calendar flow, single weekday header row, tinted service blocks) ----
  function buildMonth():HTMLElement{
    const days=data.days,js=(data.week_start+1)%7;
    const cols=[...new Set(days.map(dayDow))].sort((a,b)=>(a-js+7)%7-(b-js+7)%7);
    const g=el('div',{class:'wk-grid sp-grid sp-month mo'+(data.compact?' compact':''),role:'table','aria-label':'Month schedule'});
    g.style.setProperty('--days',String(cols.length));

    // Single weekday header row (never repeated between calendar weeks on printed Month sheets).
    const head=el('div',{class:'wk-row wk-head sp-mo-head',role:'row'});
    for(const c of cols){
      const wknd=weekendSet.has((c+6)%7);
      const cell=el('div',{class:`wk-day${wknd?' weekend':''}`,role:'columnheader'},el('div',{class:'wk-day-top'},el('strong',{},dayName(addDays('2026-01-04',c)))));
      if(wknd)stampWeekend(cell);
      head.append(cell);
    }
    g.append(head);

    const starts=[...new Set(days.map(d=>addDays(d,-((dayDow(d)-js+7)%7))))];
    for(const start of starts){
      const week=cols.map(c=>addDays(start,(c-js+7)%7));
      const row=el('div',{class:'wk-row sp-mo-week',role:'row','data-sp-week':start});
      for(const d of week){
        const inMonth=daySet.has(d),wknd=isWknd(d),out=inMonth&&outside(d);
        const daySessions=inMonth?[...onDay(d)].sort((a,b)=>a.start.localeCompare(b.start)):[];
        const num=Number(d.slice(8)),dayTag=num===1||d===days[0]?`${num} ${monthShort(d)}`:String(num);
        const t=tally(daySessions);
        const cov=inMonth&&data.staffing&&!out&&t.sessions?ratio(el('span',{class:'wk-cov'},data.checked&&data.checks!==false?placesNumber(t):String(t.sessions),waits(t.old)),t):null;
        const markers=inMonth?(data.date_markers?.[d]||[]).map(m=>el('span',{class:`sp-date-mark${m.colour?' duty-'+m.colour:''}`},m.name)):[];
        const cell=el('div',{class:`wk-cell sp-cell sp-mo-cell${inMonth?'':' mo-out'}${wknd&&inMonth?' weekend':''}${out?' sd-ctx':''}`,role:'cell','data-day':d},
          el('div',{class:'sp-mo-dayhead'},el('span',{class:'sp-day-num'},dayTag),cov,markers.length?el('span',{class:'sp-date-marks'},...markers):''));
        if(wknd&&inMonth)stampWeekend(cell);
        if(out){stampOutside(cell);if(inForce(d))stampCtx(cell);}

        if(daySessions.length){
          // Group sessions inside the day cell into softly tinted service/group blocks with high-contrast pill headers.
          const blocks=new Map<string,{name:string;hue:string;colourKey?:PrintColourKey;sessions:PrintSession[]}>();
          for(const s of daySessions){
            const gn=dimValue(data.group_by,s);
            if(!blocks.has(gn)){
              const bh=data.group_by==='service'?(data.service_hues?.[s.service_ids[0]]||s.colour):s.colour;
              const ck=data.colour_by==='service'&&s.service_ids[0]?{key:'c:s:'+s.service_ids[0],label:gn,colour:bh}:s.colour_key;
              blocks.set(gn,{name:gn,hue:bh,colourKey:ck,sessions:[]});
            }
            blocks.get(gn)!.sessions.push(s);
          }
          const ordered=[...blocks.values()].sort((a,b)=>byValue(a.name,b.name,groupWay(data.group_sort,data.group_by)));
          for(const b of ordered){
            const pill=el('span',{class:`sp-pill duty-${b.hue}`},b.name);
            if(b.colourKey)stampColour(pill,b.colourKey);
            const blockEl=el('div',{class:`sp-block duty-${b.hue}`,'data-sp-group':b.name},el('div',{class:'sp-block-head'},pill));
            const sorted=[...b.sessions].sort((a,b2)=>a.start.localeCompare(b2.start));
            for(const s of sorted){
              const showTime=prop('time').on&&data.group_by!=='time'&&(sorted.length>1||s.time);
              const meta=showTime?el('div',{class:'sp-session-meta'},el('span',{class:'sp-time'},s.time)):'';
              blockEl.append(el('div',{class:'sp-session','data-sp-session':s.id,'data-shift':s.id},meta,el('div',{class:'sp-session-body'},...sessionNodes(s))));
            }
            cell.append(blockEl);
          }
        }
        row.append(cell);
      }
      g.append(row);
    }
    if(!inView.length){
      g.append(el('div',{class:'wk-empty'},el('p',{class:'muted'},data.empty_title||'No sessions')));
    }
    return g;
  }
}

const noPlace=(f:Row)=>NO_PLACE_CODES.has(String(f.code));
/** How many on a published session fill no place: none where the number would point at somebody, so only while more of
 *  those `named` there are counted. `errors`: the session's own. */
const uncountedOn=(s:Row,named:readonly Row[],absent:ReadonlySet<string>,errors:readonly Row[]):number=>{
  const out=new Set(errors.filter(noPlace).map(f=>String(f.person_id))),here=(list:readonly Row[])=>new Set(list.map(p=>String(p.person_id)).filter(id=>!absent.has(id)));
  const none=[...here(s.participants as Row[])].filter(id=>out.has(id)).length;return here(named).size>none?none:0;};
/** A published rota as the Schedule's own views draw it for paper, which may hang on a wall: what the check found stands at
 *  the session, never at a person. Only who is absent and whose supervisor is missing is said beside a name, as on the
 *  sheets. Who fills no place, or leads without counting as a team lead, is not marked at all: the session says how many
 *  (`uncounted_people`) and what it lacks. `counts`: the check holds, and this reader sees it. */
export function publishedPaper(data:WorkspaceData,counts:boolean):WorkspaceData{
  const v=data.workspace.validation,errors=new Map<string,Row[]>(),found=findingsNow(data.workspace);
  for(const f of found)if(f.shift_id&&f.severity==='error'){const l=errors.get(f.shift_id);if(l)l.push(f);else errors.set(f.shift_id,[f]);}
  const unqualified=(f:Row)=>f.code==='LEAD_NOT_QUALIFIED'&&f.severity==='error';
  return {...data,workspace:{...data.workspace,validation:v&&({...v,findings:found.filter(f=>!noPlace(f)).map(f=>f.person_id&&!BOX_CODES.has(String(f.code))?{...f,person_id:null}:f)} as unknown as typeof v)},
    shifts:data.shifts.map(s=>{if(s.context)return s;const own=errors.get(s.id)||[],leads=new Set(own.filter(unqualified).map(f=>String(f.person_id)));
      return {...s,uncounted_people:counts?uncountedOn(s,drawnPeople(s).shown,absentFrom(s,'published'),own):0,participants:leads.size?s.participants.map(p=>leads.has(String(p.person_id))?{...p,team_lead:false}:p):s.participants,
        ...(s.double_booking_conflicts?.length?{double_booking_conflicts:s.double_booking_conflicts.map(c=>String(c.code)==='TIME_OVERLAP'?{...c,person_id:null}:c) as unknown as typeof s.double_booking_conflicts}:{})};})};
}

/** Keep only selected sessions. Every addition counts in proposal order, each removed assignment just once. */
function proposedByShift(sessions:readonly Row[],proposal?:WeekHooks['proposal']){
  if(!sessions.length||!proposal||(!proposal.additions?.length&&!proposal.removals?.length))return;
  const byShift=new Map<string,{adds:Row[];removed:Set<string>}>();
  for(const s of sessions)byShift.set(s.id,{adds:[],removed:new Set()});
  for(const a of proposal.additions||[])byShift.get(a.shift_id)?.adds.push(a);
  for(const r of proposal.removals||[])byShift.get(r.shift_id)?.removed.add(r.assignment_id);
  return byShift;
}

/** Build structured `PrintData` from the Schedule's live state (reuses planner_week / schedule_item single sources). */
export function buildPrintData(ctx:Context,data:WorkspaceData,o:{
  mode:'week'|'month';
  days:string[];
  weekStart:number;
  label:PersonLabel;
  proposal?:WeekHooks['proposal'];
  tallies?:boolean;
  checks?:boolean;
  /** False: the check is older than the draft's last change, so its places filled are not printed as if they held. */
  fresh?:boolean;
  /** False: the Schedule draws no rule marks for this reader (WeekHooks hidePlanningBadges), so nothing here may say one. */
  marks?:boolean;
  ownPersonId?:string|null;
  emptyTitle?:string;
  /** Whom the view shows of a session's people (whomShown): the others are only counted, and a session with none of them is left out. */
  whom?:((s:Row,p:Row)=>boolean)|null;
}):PrintData{
  const zone=ctx.me.organisation.timezone,w=data.workspace,checked=paperCounts(w,o.fresh),checks=o.checks!==false;
  const props=propertiesOf(weekView.props,o.mode==='month'?'pill':'card');
  const openProp=props.find(p=>p.key==='open');
  const services=new Map((ctx.catalogues.services||[]).map(s=>[s.id,s]));
  const locations=new Map((ctx.catalogues.locations||[]).map(l=>[l.id,l]));
  const peopleMap=new Map(ctx.catalogues.people.map(p=>[p.id,p]));
  const heldTags=personTags(ctx.catalogues);
  const cover=coverOf(data);
  const findings=findingsNow(w);
  const byShift=new Map<string,Row[]>(),errsByShift=new Map<string,Row[]>(),errsByPerson=new Map<string,Row[]>();
  for(const f of findings){
    if(!f.shift_id)continue;
    const list=byShift.get(f.shift_id)||[];list.push(f);byShift.set(f.shift_id,list);
    if(f.severity==='error'){
      const se=errsByShift.get(f.shift_id)||[];se.push(f);errsByShift.set(f.shift_id,se);
      if(f.person_id){const k=f.shift_id+'|'+f.person_id;const pe=errsByPerson.get(k)||[];pe.push(f);errsByPerson.set(k,pe);}
    }
  }
  // Nobody is marked from a check that is out of date, as nothing is counted from it.
  const fillsNone=(s:Row,p:Row)=>(errsByPerson.get(s.id+'|'+p.person_id)||[]).some(noPlace);
  const marks=checked&&checks&&o.marks!==false,published=w.status==='published';
  const uncountedOf=(s:Row,named:readonly Row[],absent:ReadonlySet<string>):number=>!marks||!published||s.context?0:uncountedOn(s,named,absent,errsByShift.get(s.id)||[]);
  const dayOf=(s:Row)=>toLocal(s.start,zone).slice(0,10);
  const daySet=new Set(o.days);
  const whom=o.whom,named=(s:Row,id:string)=>!whom||whom(s,(s.participants as Row[]).find(p=>p.person_id===id)||{person_id:id} as unknown as Row);
  const inPeriod=(data.shifts as Row[]).filter(s=>daySet.has(dayOf(s))&&(!whom||!s.participants.length||(s.participants as Row[]).some(p=>whom(s,p)))&&(waitsForCheck(w,s)||(!weekView.onlyOpen||!!cover.get(s.id)?.gap)&&(!weekView.onlyIssues||(errsByShift.get(s.id)?.length||0)>0)));

  // Membership & time-of-day lookups for Colour by (matching planner_week.ts colourRule).
  const firstDay=o.days[0]||'',lastDay=o.days.at(-1)||'';
  const current=(r:Row)=>(!r.starts_on||r.starts_on<=lastDay)&&(!r.ends_on||r.ends_on>firstDay);
  const memberOf=new Map<string,Row>(),rankById=new Map((ctx.catalogues.categories||[]).map(c=>[c.id,c]));
  for(const r of ctx.catalogues.memberships||[])if(!memberOf.has(r.person_id)&&current(r))memberOf.set(r.person_id,r);
  const roleOf=(pid:string)=>{const m=memberOf.get(pid);return m?rankById.get(m.category_id):undefined;};
  const times=timesOfDay(ctx.me.department),partOf=(s:Row)=>timeOfDayAt(times,toLocal(s.start,zone).slice(11,16));
  const tagOf=(pid:string)=>priorityTag(heldTags.get(pid),weekView.colourTags);

  const sessionColour=(s:Row):{colour:string;colour_key:PrintColourKey}=>{
    if(weekView.colourBy==='service'){
      const id=String(s.service_ids?.[0]||'');
      const c=colourOf(services.get(id),id);
      return {colour:c,colour_key:{key:'c:s:'+id,label:labelOf(services.get(id))||'No service',colour:c}};
    }
    if(weekView.colourBy==='time_of_day'){
      const t=partOf(s);
      return {colour:t.colour,colour_key:{key:'c:d:'+t.code,label:`${t.name} from ${t.start}`,colour:t.colour}};
    }
    const c=dutyColour(s);
    return {colour:c,colour_key:{key:'c:t:'+s.assignment_type_id,label:String(s.type_snapshot?.name||''),colour:c}};
  };

  const participantColour=(s:Row,pid:string,base:{colour:string;colour_key:PrintColourKey}):{hue:string;colour_key:PrintColourKey}=>{
    if(weekView.colourBy==='person'){
      const c=colourOf(peopleMap.get(pid),pid);
      return {hue:c,colour_key:{key:'c:p',label:'Colour: one per person',colour:c,swatch:'lg-people'}};
    }
    if(weekView.colourBy==='tag'){
      const t=tagOf(pid),c=t?colourOf(t):'slate';
      return {hue:c,colour_key:{key:'c:g:'+(t?.id||''),label:t?'#'+t.name:'No chosen tag',colour:c}};
    }
    if(weekView.colourBy==='role'){
      const r=roleOf(pid),c=rankColour(r?.id||'');
      return {hue:c,colour_key:{key:'c:r:'+(r?.id||''),label:r?labelOf(r):'No rank',colour:c}};
    }
    return {hue:base.colour,colour_key:base.colour_key};
  };

  const showPairs=pairsShown(o.mode==='month'?'pill':'card');
  const people:Record<string,PrintPerson>={};
  for(const p of ctx.catalogues.people){
    people[p.id]={
      id:p.id,
      display_name:fullNameOf(p),
      short_code:String(p.short_code||''),
      pager:String(p.pager||''),
      staff_number:String(p.staff_number||''),
      tags:(heldTags.get(p.id)||[]).map(t=>({id:String(t.id),name:String(t.name),colour:colourOf(t)})),
    };
  }
  const service_hues:Record<string,string>={};
  for(const [id,s] of services)service_hues[id]=colourOf(s,id);

  // A place's or service's short form comes finished from the server (whereabouts.short_label), the one rule for it.
  const placeCode=(r:Row|undefined)=>String(r?.code||'');
  const read=dimensionReader(ctx.catalogues,fullNameOf);
  const changes=proposedByShift(inPeriod,o.proposal),unchanged={adds:[],removed:new Set<string>()};
  const sessions:PrintSession[]=inPeriod.map(s=>{
    const c=cover.get(s.id),base=sessionColour(s),day=dayOf(s),time=partOf(s),first=services.get(String(s.service_ids?.[0]||''));
    const all=drawnPeople(s),shown=whom?all.shown.filter(p=>whom(s,p)):all.shown,drawn={shown,hidden:[...all.hidden,...all.shown.filter(p=>!shown.includes(p)).map(p=>p.person_id)]};
    const {adds,removed}=changes?.get(s.id)||unchanged;
    const absent=absentFrom(s,data.workspace.status,byShift.get(s.id)||[]);
    const problemIn=(t:Parameters<typeof teamProblem>[0])=>teamProblem(t,s.participants as Row[],pid=>errsByPerson.get(s.id+'|'+pid)||[]);
    const teams=showPairs?teamGroups(s.participants as Row[]):[];
    const problems=new Map((s.context?[]:teamGroups(drawn.shown,s.participants as Row[])).flatMap(t=>{const p=problemIn(t);return p?[[t[0].p,{words:problemSaid(p),open:statesShortfall(p)}] as const]:[];}));
    const boxShortfall=teams.some(t=>statesShortfall(problemIn(t)));
    const errs=errsByShift.get(s.id)||[];
    const boxTells=showPairs&&errs.length>0&&errs.every(f=>BOX_CODES.has(String(f.code)))&&teams.some(t=>!!problemIn(t));
    const open=openProp?.on?Math.max(0,openBeside(c,boxShortfall)-adds.length+removed.size):0;
    const lacks=!adds.length&&roleGap(data,s.id,c)||null,rg=openProp?.on&&!open&&!boxTells?lacks:null;
    const h=(Date.parse(s.end)-Date.parse(s.start))/36e5;
    const def=(s.type_snapshot?.definition||{}) as Row;
    const rawUnits=def.session_units??s.session_units;
    const sessionUnits=typeof rawUnits==='number'&&Number.isFinite(rawUnits)?rawUnits:1;
    const sessionUnitBasis=def.session_unit_basis==='proportional'?'proportional':'fixed';
    const sIds=(s.service_ids||[]) as string[];
    const sName=sIds.map(id=>labelOf(services.get(id))).sort().join(' + ')||'No service';
    return {
      id:String(s.id),
      day,
      start:String(s.start),
      end:String(s.end),
      time:dutyTime(s,zone),
      hours:`${Number.isInteger(h)?h:h.toFixed(1)} h`,
      session_units:sessionUnits,
      session_unit_basis:sessionUnitBasis,
      type_id:String(s.assignment_type_id),
      type_name:String(s.type_snapshot?.name||''),
      type_code:sessionCode(ctx,s),
      service_ids:sIds,
      service_name:sName,
      location_id:String(s.location_id||''),
      location_name:labelOf(locations.get(s.location_id)),
      colour:base.colour,
      colour_key:base.colour_key,
      participants:drawn.shown.map((p:Row)=>{
        const pc=participantColour(s,String(p.person_id),base);
        return {
          id:String(p.id),
          person_id:String(p.person_id),
          start:String(p.start||s.start),
          end:String(p.end||s.end),
          participation:dutyRole(p),
          supervisor_person_id:p.supervisor_person_id&&named(s,String(p.supervisor_person_id))?String(p.supervisor_person_id):null,
          supervisor_absent:!!p.supervisor_person_id&&absent.has(String(p.supervisor_person_id)),
          team_problem:problems.get(p),
          uncounted:marks&&!published&&!s.context&&!absent.has(String(p.person_id))&&fillsNone(s,p),
          // Beside "Needs a team lead" on published paper, a mark at the one who does not count as one would point at them.
          team_lead:!!p.team_lead&&!(published&&lacks==='lead'&&(errsByPerson.get(s.id+'|'+p.person_id)||[]).some(f=>f.code==='LEAD_NOT_QUALIFIED')),
          overtime:!!p.overtime,
          external:!!p.external,
          absent:absent.has(String(p.person_id)),
          proposed_remove:removed.has(String(p.id)),
          dims:{rank:read('rank',s,String(p.person_id),day),programme:read('programme',s,String(p.person_id),day),tag:read('tag',s,String(p.person_id),day)},
          rank:typeof p.rank==='string'?p.rank:undefined,
          hue:pc.hue,
          colour_key:pc.colour_key,
          segments:Array.isArray(p.segments)?(p.segments as {start:string;end:string}[]):undefined,
        };
      }),
      hidden_count:drawn.hidden.length,
      closed:isClosed(s),
      context:!!s.context,
      open_places:open,
      open_form:openProp?.form as PrintSession['open_form'],
      role_gap:rg,
      role_known:lacks,
      role_said:!!lacks&&problems.size>0&&errs.length>0&&errs.every(f=>BOX_CODES.has(String(f.code))),
      proposed_additions:adds.filter(a=>named(s,String(a.participant.person_id))).map(a=>({person_id:String(a.participant.person_id)})),
      required:c?.required||0,
      waiting:!s.context&&!isClosed(s)&&data.participantsFiltered!==true&&outOfDate(w).has(String(s.id)),
      available:c&&Number.isFinite(c.available)?c.available:0,
      cover:c?{required:c.required,available:c.available,open:c.open}:null,
      open_known:Math.max(0,openBeside(c,false)-adds.length+removed.size),
      open_settled:Math.max(0,openBeside(c,false)),
      uncounted_people:uncountedOf(s,drawn.shown,absent),
      open_said:[...problems.values()].some(p=>p.open)?openBeside(c,false)-openBeside(c,true):0,
      hues:{type:dutyColour(s),service:first?colourOf(first,first.id):'slate',location:locations.has(s.location_id)?colourOf(locations.get(s.location_id),String(s.location_id)):'slate',time_of_day:time.colour},
      codes:{type:sessionCode(ctx,s),service:sIds.map(id=>placeCode(services.get(id))).join('+'),location:placeCode(locations.get(s.location_id)),time_of_day:time.code},
      part:{key:time.code,name:time.name,start:time.start},
    };
  });

  const date_markers:Record<string,{name:string;colour?:string}[]>={};
  if(data.date_set_markers){
    for(const [d,ms] of Object.entries(data.date_set_markers)){
      date_markers[d]=ms.map(m=>({name:m.name}));
    }
  }

  return {
    mode:o.mode,
    days:[...o.days],
    week_start:o.weekStart,
    weekend_days:[...WEEKEND_DAYS],
    timezone:zone,
    sessions,
    people,
    label:o.label,
    group_by:weekView.groupBy,
    then_by:o.mode==='week'?weekView.thenBy:'none',
    group_sort:[...weekView.groupSort],
    sort_by:weekView.sortBy,
    colour_by:weekView.colourBy,
    properties:props,
    compact:weekView.compact,
    staffing:o.tallies!==false&&weekView.staffing,
    checked,
    check_old:checked&&w.validation_current===false,
    checks,
    team_layout:teamLayout(),
    show_pairs:showPairs,
    marks:'icons',
    draft_bounds:data.context?[String(w.starts_on),String(w.ends_on)]:null,
    published_ranges:(data.published||[]) as [string,string][],
    date_markers,
    service_hues,
    own_person_id:o.ownPersonId||null,
    empty_title:o.emptyTitle,
    tallies:o.tallies!==false,
    people_partial:!!data.participantsFiltered,
    earlier:(data.shifts as Row[]).filter(s=>dayOf(s)<firstDay&&!isClosed(s)&&toLocal(new Date(Date.parse(s.end)-1).toISOString(),zone).slice(0,10)>=firstDay).length,
  };
}
