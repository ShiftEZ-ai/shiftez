import {CAPABILITY,el,icon,button,closeDialog,grants,type Capability,type IconName,type Permission,emptyLine,unavailableNote,departmentToday,footerStatus,plural,namesWords,notify,weekOrder,weekdayNames,WEEKDAYS,WEEKEND_DAYS,helpButton} from './dom.js';import {openOnce} from './table_view.js';
import {askFirst,closeDock,dockPanel} from './side_panel.js';
import {closePicker,selectEmptyState} from './picker.js';
import {TERMS,serviceTerms} from './terms.js';
import {CONFIG_KINDS,purposeOf} from './config_kinds.js';
import type {OperatingCalendarDefinition} from './generated.js';
import type {Context} from './forms.js';
import type {WorkLimitReach} from './generated.js';
import {repeatedNote,repeatedWords,sayRepeated,type RepeatedTime} from './repeated_times.js';
import {seriesGroups} from './series_groups.js';
import {background,outcomeData,type ReadOutcome} from './api.js';

/** `go` is missing when this person lacks permission to perform the step (packages/contracts PERMISSIONS). `kind`: the catalogue it fills. */
export interface SetupStep {id:string;title:string;why:string;icon:IconName;count:number;unit:string;optional?:boolean;go?:()=>void;goLabel:string;kind?:string;
  /** What the step still lacks although some records exist ("2 services without opening hours"): not done while set. */
  missing?:string;
  /** What is missing is worth doing but stops nothing: the step is said under Worth adding and counts as done. */
  calm?:boolean;
  /** A choice the step rests on, asked while it has no records yet (Opening hours: which days are the weekend). */
  ask?:()=>HTMLElement;
  /** Shown in the Setup guide when this person cannot perform an unfinished step (default: "An admin sets this up."). */
  ownerNote?:string;
  /** Shown on a completed step instead of Review when this person cannot review it (default: "An admin manages this"). */
  doneOwnerNote?:string}
/** Done: its records exist and nothing they should cover is left without them. */
export const stepDone=(s:SetupStep)=>s.count>0&&!s.missing;
/** Done as the counts have it: what a step lacks but stops nothing (`calm`) is said on its own (Worth adding). */
const settled=(s:SetupStep)=>stepDone(s)||s.count>0&&!!s.calm;
/** Where each setup step is done, and whether this person may do it (app.ts setupOpeners). */
export interface SetupOpeners {catalogue:(kind:string)=>void;page:(view:string)=>void;can?:(kind:string)=>boolean;
  /** Opens the department's weekend days; missing for someone who may not change them. */
  weekend?:()=>void}

/** Who has no mandatory rest, hours or days-in-a-row limit, in the server's count (work_limits.py), said where a rota or
 *  the Rules step could read as safe; '' only when everyone has one, for every day and duty. */
export const workLimitWords=(r:WorkLimitReach|null|undefined)=>{
  if(!r)return '';
  if(!r.mandatory)return r.advised?'Rest and hours limits are advice only':'No rest or hours limit yet';
  const of=(n:number)=>`${n} of ${plural(r.people,'person','people')}`,some='on some days or duties';
  return r.without?`${of(r.without)} ${r.without===1?'has':'have'} no rest or hours limit`+(r.partly?`, ${r.partly} may miss one ${some}`:'')
    :r.partly?`${of(r.partly)} may miss a rest or hours limit ${some}`:'';};
/** The week with its weekend shaded and named, as a question: a new department starts with a weekend nobody chose. */
const weekendAsk=(change:()=>void)=>el('div',{class:'setup-weekend'},el('span',{class:'setup-week','aria-hidden':'true'},...weekOrder().map(d=>el('span',{class:WEEKEND_DAYS.includes(d)?'weekend':''},WEEKDAYS[d].slice(0,2)))),
  el('span',{},WEEKEND_DAYS.length?`Weekend: ${weekdayNames(WEEKEND_DAYS)}?`:'No weekend?'),button('Change',change,'link-button',{'aria-label':'Change the weekend days'}));

const SETUP_REQUIRED_PERMISSIONS:readonly Permission[]=['catalogue.create','catalogue.department','rule.propose','planning.draft'];

/** Whether this person holds permission to perform at least one required setup step. */
export function canActOnSetup(ctx:Context):boolean{
  if(Array.isArray(ctx.me?.roles))return SETUP_REQUIRED_PERMISSIONS.some(p=>grants(ctx.me.roles,p));
  return typeof ctx.permits==='function'&&SETUP_REQUIRED_PERMISSIONS.some(p=>ctx.permits(p));
}

/** Fail-closed capability check: honours an explicit catalogue opener deny and enforces the server-contract capability. */
function canCap(ctx:Context,open:SetupOpeners,capability:Capability,kind?:string):boolean{
  if(kind&&open.can&&!open.can(kind))return false;
  if(Array.isArray(ctx.me?.roles))return grants(ctx.me.roles,capability);
  if(open.can)return kind?open.can(kind):true;
  return typeof ctx.permits==='function'?ctx.permits(capability):false;
}

/** Whether these hours ever open: on a weekday, on a day of its own, or on a date set. */
export const everOpen=(d:Partial<OperatingCalendarDefinition>)=>[...d.week||[],...d.overrides||[],...d.date_set_rules||[]].some(x=>x.windows?.length);
/** Ordered department setup: what a form chooses from comes before that form (C-04). Opening hours, location types,
 *  places and services, ranks, duty types, people, rules, the first rota; optional steps last. Status comes only from records that already exist. */
export function setupSteps(ctx:Context,open:SetupOpeners,workspaces:number|null,counts:Record<string,number>={},limits?:WorkLimitReach|null):SetupStep[]{
  const n=(kind:string)=>counts[kind]??(ctx.catalogues[kind]||[]).filter(r=>r.active!==false).length;
  const cat=(kind:string,permission:Permission='catalogue.create')=>({kind,why:purposeOf(kind),go:canCap(ctx,open,permission,kind)?()=>open.catalogue(kind):undefined});
  const page=(view:string,permission:Permission,kind?:string)=>canCap(ctx,open,permission,kind)?()=>open.page(view):undefined;
  // Opening hours are done when every service in use has them, not when one calendar exists (the Data health count).
  const words=serviceTerms(ctx.me);
  const noHours=(ctx.catalogues.services||[]).filter(r=>r.active!==false&&!r.calendar_id).length;
  // With calendars in place, what is left is giving those services one: Services, filtered to them.
  const hoursNeedService=!!(noHours&&n('operating_calendars'));
  const hoursGo=hoursNeedService
    ?(canCap(ctx,open,'catalogue.update','services')?()=>{openOnce('catalogue-services',{c1:['Not set']});open.catalogue('services');}:undefined)
    :cat('operating_calendars').go;
  const unlimited=limits===null?'Rest and hours limits could not be counted':workLimitWords(limits);
  const deptOwner={ownerNote:'An admin or coordinator sets this up.',doneOwnerNote:'An admin or coordinator manages this'};
  return [
    {id:'hours',title:'Opening hours',icon:'clock',count:n('operating_calendars'),unit:'calendars',kind:'operating_calendars',why:purposeOf('operating_calendars'),go:hoursGo,goLabel:'Set opening hours',
      ...(open.weekend&&!n('operating_calendars')?{ask:()=>weekendAsk(open.weekend!)}:{}),
      ...(noHours?{missing:`${noHours} ${noHours===1?words.service:words.services} without opening hours`}:{})},
    {id:'location_types',title:'Location types',icon:'grid',count:n('location_types'),unit:'location types',...cat('location_types'),goLabel:'Add location types'},
    {id:'locations',title:'Locations',icon:'grid',count:n('locations'),unit:'locations',...cat('locations'),goLabel:'Add locations'},
    {id:'services',title:words.catalogue,icon:'layers',count:n('services'),unit:words.services,...cat('services'),goLabel:`Add ${words.services}`},
    {id:'roles',title:'Ranks & skills',icon:'shield',count:n('categories'),unit:'ranks',...cat('categories'),goLabel:'Add ranks'},
    {id:'types',title:'Duty types',icon:'calendar',count:n('assignment_types'),unit:'duty types',...cat('assignment_types'),goLabel:'Add a duty type'},
    {id:'people',kind:'people',title:'People & eligibility',why:`Add each person, give them a current rank (department membership), and authorise their ${words.many} before scheduling them.`,icon:'people',count:n('people'),unit:'people',go:page('people','catalogue.department','people'),goLabel:'Manage people',...deptOwner},
    {id:'rules',kind:'policies',title:'Rules',why:'Rest periods, maximum hours and fair share that every rota must respect.',icon:'rules',count:n('policies'),unit:'rules',go:page('rules','rule.propose','policies'),goLabel:'Add rules',...(unlimited?{missing:unlimited.replace(/^./,c=>c.toLowerCase()),calm:true}:{}),...deptOwner},
    {id:'rota',title:'Create your first rota',why:'Plan a period, then let auto-schedule fill it using your rules.',icon:'sparkle',count:workspaces??0,unit:'rotas',optional:workspaces===null,go:page('planner','planning.draft'),goLabel:'Open the schedule',ownerNote:'A coordinator sets this up.',doneOwnerNote:'A coordinator manages this'},
    // SW3-D-10: counted as Configuration's nav and list count them (series grouped), never a second number.
    {id:'series',title:'Recurring sessions',icon:'history',count:seriesGroups(ctx,departmentToday()).length,unit:'recurring sessions',optional:true,...cat('recurring_series'),goLabel:'Add recurring sessions'},
    {id:'content',title:TERMS.announcements,icon:'inbox',count:n('department_content'),unit:'published',optional:true,...cat('department_content','catalogue.department'),goLabel:TERMS.addAnnouncement,...deptOwner},
  ];
}

const none=(ctx:Context,kind:string)=>!(ctx.catalogues[kind]||[]).some(r=>r.active!==false);
const noOpeners:SetupOpeners={catalogue:()=>{},page:()=>{}};

const REQUIRED_SETUP_KINDS:readonly string[]=['operating_calendars','location_types','locations','services','categories','assignment_types','people','policies'];
let counting:{key:string;read:Promise<Record<string,number>|null>}|null=null;
/** The setup counts without the deferred lists (S7): a required step's catalogue held since boot counts itself (services,
 *  so Opening hours still sees every service without a calendar); the rest come from one counts_only read, shared while
 *  it is in flight by the Configuration badge and Home. null when that read failed. */
export function setupCounts(ctx:Context):Promise<Record<string,number>|null>{
  const held=(ctx.catalogues._versions||{}) as object;
  const kinds=REQUIRED_SETUP_KINDS.filter(k=>!(k in held));
  if(!kinds.length)return Promise.resolve({});
  const key='/api/catalogues?counts_only=true&'+kinds.map(k=>'include='+encodeURIComponent(k)).join('&');
  if(counting?.key===key)return counting.read;
  const read:Promise<Record<string,number>|null>=background<{counts:Record<string,number>}>(key).then(r=>r.counts,()=>null)
    .finally(()=>{if(counting?.read===read)counting=null;});
  counting={key,read};
  return read;
}

/** Who has a rest or hours limit: only the server can count it and only the guide says it, so no other page asks. null
 *  where it could not be counted, undefined for someone who may not read the rules. */
export const readWorkLimits=()=>background<{work_limits?:WorkLimitReach|null}>('/api/catalogues?counts_only=true&include=policies&limits=true')
  .then(r=>r.work_limits,()=>null);

/** What a rota still needs before it can be planned (H-20), in setupSteps' words: "No duty types yet", or '' when
 *  duty types, location types, locations and services exist. */
export function missingSetupWords(ctx:Context):string{
  const kind=['assignment_types','location_types','locations','services'].find(k=>none(ctx,k)),step=kind&&setupSteps(ctx,noOpeners,null).find(s=>s.kind===kind);
  return step?`No ${step.unit} yet`:'';
}

type SetupDestination={unit:string;go?:()=>void;goLabel:string;adminText:string};
const PROGRAMME_KINDS=new Set(['programmes','cohorts','rotation_types']);
function setupDestination(ctx:Context,kind:string,always=false):SetupDestination|null{
  const open=ctx.setup;if(!open||(!always&&!none(ctx,kind)))return null;
  const step=setupSteps(ctx,open,null).find(s=>s.kind===kind);
  if(step)return {unit:step.unit,go:step.go,goLabel:step.goLabel,adminText:step.ownerNote||'An admin sets these up in Configuration.'};
  const spec=CONFIG_KINDS[kind];if(!spec)return null;
  const unit=kind==='capabilities'?'skills':spec.label.toLowerCase();
  if(spec.group){
    const can=!open.can||open.can(kind);
    return {unit,go:can?()=>open.catalogue(kind):undefined,goLabel:`Open ${spec.label}`,adminText:'An admin sets these up in Configuration.'};
  }
  if(PROGRAMME_KINDS.has(kind)){
    const can=ctx.permits(CAPABILITY.ADMIN,CAPABILITY.COORDINATOR,CAPABILITY.PROGRAMME_LEAD);
    return {unit,go:can?()=>open.page('programmes'):undefined,goLabel:'Open Programmes',adminText:'A programme lead or admin sets these up in Programmes.'};
  }
  return null;
}
function closeAndGo(node:HTMLElement,go:()=>void){
  const d=node.closest<HTMLDialogElement>('dialog'),inDock=!!node.closest('.dock-panel');
  askFirst(()=>{closePicker();if(d)closeDialog(d);if(inDock)closeDock();go();});
}

/** A form choice with nothing to choose from yet (no location types, duty types, locations, services…): said under the
 *  field, with the setup step that adds them for someone who may, or who does it. Words and destination come from
 *  setupSteps / CONFIG_KINDS (one place). `prefix` explains why the prerequisite is required when shown away from its own field. */
export function missingSetup(ctx:Context,kind:string,prefix=''):HTMLElement|null{
  const dest=setupDestination(ctx,kind);if(!dest)return null;
  const node=el('p',{class:'hint missing-setup',role:'status'},`${prefix?prefix+' ':''}No ${dest.unit} yet. `);
  // The form cannot be saved without this choice, so going to set it up closes the form instead of leaving it behind.
  node.append(dest.go?button(dest.goLabel,()=>closeAndGo(node,dest.go!),'link-button'):dest.adminText);
  return node;
}

/** What the server left out of a rota: a recurring session whose own set-up doesn't fit its duty type (planning.py
 *  series_left_out), or a session that can't be copied to the new day (copy_left_out). */
export type LeftOut={series_id?:string;shift_id?:string;name:string;code:string;message:string};
/** Each one by name with the reason, and the way to repair it: its record for who may change it, else who can. */
export function leftOutList(ctx:Context,rows:readonly LeftOut[]):HTMLElement{
  const series=rows.filter(r=>r.series_id).length,mayOpen=!!ctx.setup?.can?.('recurring_series');
  const node:HTMLElement=el('div',{class:'left-out'},el('strong',{},series?`${plural(series,'recurring session')} can’t be added`:`${plural(rows.length,'session')} can’t be copied`),
    el('ul',{},...rows.map(r=>el('li',{},`${r.name} · ${r.message}. `,
      mayOpen&&r.series_id?button('Open',()=>closeAndGo(node,()=>ctx.navigate('configuration/recurring_series?open='+encodeURIComponent(r.series_id!))),'link-button',{'aria-label':`Open ${r.name}`}):null))),
    mayOpen||!series?null:el('p',{class:'hint'},'An admin can correct this in Configuration › Recurring sessions.'));
  return node;
}
/** Says what a save added. Anything left out keeps the message on screen, with the reasons one press away; its Undo stays. */
export function notifyAdded(ctx:Context,message:string,left:readonly LeftOut[]=[],repeated:readonly RepeatedTime[]=[]):void{
  if(!left.length){sayRepeated(message,repeated);return;}
  const copied=!left.some(r=>r.series_id);
  notify(`${message} Not ${copied?'copied':'added'}: ${namesWords(left.map(r=>r.name))}.${repeated.length?' '+repeatedWords(repeated):''}`,'warning',undefined,undefined,
    {label:'See why',run:()=>dockPanel({key:'left-out',title:copied?'Not copied':'Not added to the rota',build:({body})=>{body.append(leftOutList(ctx,left),...repeatedNote(repeated));}})},{undoOnWarning:true,stay:true});
}

/** Next step shown inside an open picker when empty (replacing "Nothing to choose yet"), permission-gated and closing
 *  any enclosing picker, dialog or docked panel cleanly on navigation. */
export function pickerEmpty(ctx:Context,kind:string,o:{lead?:string;always?:boolean;actionLabel?:string}={}):HTMLElement|null{
  const dest=setupDestination(ctx,kind,o.always);if(!dest)return null;
  const node=el('p',{class:'picker-empty'},`${o.lead??`No ${dest.unit} yet.`} `);
  node.append(dest.go?button(o.actionLabel||dest.goLabel,()=>closeAndGo(node,dest.go!),'link-button'):dest.adminText);
  return node;
}

/** Wire a select picker's empty-list next step (and optionally append the matching setup line under the field). */
export function attachEmptySetup(ctx:Context,field:{wrap:HTMLElement;input:HTMLSelectElement},kind:string,prefix='',below=true):HTMLElement|null{
  selectEmptyState(field.input,()=>pickerEmpty(ctx,kind));
  if(!below)return null;
  const node=missingSetup(ctx,kind,prefix);
  if(node)field.wrap.append(node);
  return node;
}

export interface HealthItem {title:string;detail?:string;count:number;fix?:()=>void;fixLabel:string;
  /** Shown when this person can see the health item but another role owns the fix (default: "An admin fixes this"). */
  ownerNote?:string}
/** What is missing or inconsistent in the setup, each with where to fix it. From records already loaded. */
/** SW3-D-11: ranks sharing a short code, as the server finds them (GET /api/catalogues/categories/duplicate-codes). */
export type RankCodeClash={short_code:string;ranks:{id:string;name:string}[]};
export type HealthUnavailable={what:string;error:unknown;retry?:()=>void;hasLast?:boolean};
export function dataHealth(ctx:Context,open:SetupOpeners,clashes:RankCodeClash[]|ReadOutcome<RankCodeClash[]>|null=[]):HealthItem[]{
  const clashList=Array.isArray(clashes)?clashes:outcomeData(clashes)||[];
  const all=(kind:string)=>(ctx.catalogues[kind]||[]) as {[k:string]:any}[];
  const day=ctx.planningWindow?.starts_on||departmentToday(),windowEnd=ctx.planningWindow?.ends_on||day,
    current=(r:{[k:string]:any})=>(!r.starts_on||r.starts_on<=day)
      &&(!r.ends_on||(windowEnd>day?r.ends_on>=windowEnd:r.ends_on>day))&&!r.revoked&&!r.withdrawn&&r.active!==false,
    state=(r:{[k:string]:any}):'current'|'future'|'historical'|'inactive'|'missing'=>{
      if(r.active===false||r.revoked||r.withdrawn)return 'inactive';
      if(!r.starts_on&&!r.ends_on)return 'current';
      if(current(r))return 'current';
      if(r.starts_on&&r.starts_on>day&&r.starts_on<windowEnd)return 'future';
      if(r.ends_on&&r.ends_on<=day)return 'historical';
      return r.starts_on&&r.starts_on>day?'future':'historical';
    },
    byPerson=(kind:string,predicate:(r:{[k:string]:any})=>boolean)=>{
      const out=new Map<string,ReturnType<typeof state>>(),priority:ReturnType<typeof state>[]=['current','future','historical','inactive','missing'];
      for(const row of all(kind).filter(predicate)){const id=String(row.person_id||'');if(!id)continue;
        const next=state(row),previous=out.get(id);if(!previous||priority.indexOf(next)<priority.indexOf(previous))out.set(id,next);
      }
      return out;
    };
  const people=all('people').filter(p=>p.active!==false);
  const rankState=byPerson('memberships',r=>!!r.person_id);
  const eligibilityState=byPerson('eligibilities',r=>!!r.person_id);
  const rankStateOf=(p:{[k:string]:any})=>rankState.get(p.id)||((p.current_category_ids||[]).length?'current':'missing');
  const eligibilityStateOf=(p:{[k:string]:any})=>eligibilityState.get(p.id)||'missing';
  const peopleWith=(which:'rank'|'eligibility',wanted:string)=>people.filter(p=>(which==='rank'?rankStateOf(p):eligibilityStateOf(p))===wanted).length;
  const waiting=all('policies').filter(r=>r.status==='proposed');
  // An item whose setup step is not done yet is that step's to say, not a data problem (no ranks: nobody has one).
  // Clinics without opening hours always leave the Opening hours step undone (stepDone), so the step says it, once.
  const has=(kind:string)=>all(kind).some(r=>r.active!==false);
  const canPeople=canCap(ctx,open,CAPABILITY.CATALOGUE_READ);
  const canRanks=canCap(ctx,open,'catalogue.update','categories');
  const canRules=canCap(ctx,open,CAPABILITY.RULES_PAGE);
  const showNoRank=canPeople?()=>{openOnce('people',{rank:['No current rank'],status:['Active']});open.page('people');}:undefined;
  const showNoClinic=canPeople?()=>{openOnce('people',{services:['No current eligibility'],status:['Active']});open.page('people');}:undefined;
  const reviewPeople=canPeople?()=>{openOnce('people',{status:['Active']});open.page('people');}:undefined;
  const health:HealthItem[]=[
    {title:'People missing rank records',count:has('categories')?peopleWith('rank','missing'):0,fix:showNoRank,fixLabel:'Show them',ownerNote:'An admin or coordinator fixes this'},
    {title:'People missing clinic eligibility records',count:has('services')?peopleWith('eligibility','missing'):0,fix:showNoClinic,fixLabel:'Show them',ownerNote:'A credentialer fixes this'},
    {title:'People with future rank records',count:has('categories')?peopleWith('rank','future'):0,fix:reviewPeople,fixLabel:'Review ranks',ownerNote:'An admin or coordinator fixes this'},
    {title:'People with historical rank records',count:has('categories')?peopleWith('rank','historical'):0,fix:reviewPeople,fixLabel:'Review ranks',ownerNote:'An admin or coordinator fixes this'},
    {title:'People with inactive rank records',count:has('categories')?peopleWith('rank','inactive'):0,fix:reviewPeople,fixLabel:'Review ranks',ownerNote:'An admin or coordinator fixes this'},
    {title:'People with future clinic eligibility',count:has('services')?peopleWith('eligibility','future'):0,fix:reviewPeople,fixLabel:'Review eligibility',ownerNote:'A credentialer fixes this'},
    {title:'People with historical clinic eligibility',count:has('services')?peopleWith('eligibility','historical'):0,fix:reviewPeople,fixLabel:'Review eligibility',ownerNote:'A credentialer fixes this'},
    {title:'People with inactive clinic eligibility',count:has('services')?peopleWith('eligibility','inactive'):0,fix:reviewPeople,fixLabel:'Review eligibility',ownerNote:'A credentialer fixes this'},
    {title:'Ranks sharing a short code',detail:clashList.map(c=>`${c.short_code}: ${c.ranks.map(r=>r.name).join(', ')}`).join(' · '),
      count:clashList.length,fix:canRanks?()=>open.catalogue('categories'):undefined,
      fixLabel:'Open ranks',ownerNote:'An admin fixes this'},
    {title:'Rules waiting for approval',count:waiting.length,
      fix:canRules?()=>open.page('rules'):undefined,
      fixLabel:'Review rules',ownerNote:'An approver reviews these'},
  ];
  return health.filter(i=>i.count>0);
}

/** Left-side footer status for Setup guide: required steps completed out of total (matching the ring and nav). */
export function setupFooterText(steps:SetupStep[]):string{
  const required=steps.filter(s=>!s.optional),counted=required.length?required:steps;
  return `${counted.filter(settled).length} of ${plural(counted.length,'step')} done`;
}

/** The steps by what to do next, beside Data health; `importStaff` adds Import spreadsheet to the People step until it is done. */
export function setupGuidePage(target:HTMLElement,steps:SetupStep[],health:HealthItem[]=[],importStaff?:()=>void,unavailable?:HealthUnavailable|null){
  const required=steps.filter(s=>!s.optional),done=required.filter(settled).length,ready=done===required.length;
  const current=ready?null:steps.find(s=>!s.optional&&!settled(s))||null;
  // SW3-D-10: the ring counts the required steps and says so (the list also holds optional ones).
  const ring=el('div',{class:'setup-ring',role:'img','aria-label':`${done} of ${required.length} required steps complete`},el('span',{},`${done}/${required.length}`,el('small',{},'required')));
  ring.style.setProperty('--progress',String(Math.round(done/required.length*100)));
  // What to do comes first: the next step, then the rest still to do, then the optional ones; what is done is a short list below.
  const lists:Record<'next'|'todo'|'worth'|'optional'|'done',HTMLElement[]>={next:[],todo:[],worth:[],optional:[],done:[]};
  steps.forEach((s,i)=>{
    const isDone=stepDone(s),isCurrent=s===current,worth=!isDone&&settled(s);
    lists[isDone?'done':isCurrent?'next':s.optional?'optional':worth?'worth':'todo'].push(el('li',{class:'setup-step'+(isDone?' done':'')+(isCurrent?' current':'')},
      // An optional step is not numbered: the numbers are the required order the ring counts.
      el('span',{class:'setup-mark','aria-hidden':'true'},isDone?icon('check'):s.optional||worth?'':String(i+1)),
      el('div',{class:'setup-body'},
        el('div',{class:'setup-title'},el('strong',{},s.title),s.count?el('span',{class:'muted'},`${s.count} ${s.count===1?(s.unit==='people'?'person':s.unit.replace(/ies$/,'y').replace(/s$/,'')):s.unit}`+(s.missing?` · ${s.missing}`:'')):null,
          // The next step says what it is for; every other one says it behind "?".
          isCurrent?null:helpButton(`About ${s.title}`,s.why)),
        isCurrent?el('p',{},s.why):null,isDone?null:s.ask?.()||null,
        !s.go?(isDone
          ?el('div',{class:'actions'},el('small',{class:'muted setup-admin-only'},s.doneOwnerNote||s.ownerNote||'An admin manages this'))
          :el('p',{class:'muted setup-admin-only'},s.ownerNote||'An admin sets this up.')):isCurrent||!isDone?el('div',{class:'actions'},button(s.goLabel,s.go,isCurrent?'primary':'secondary'),
          // Bulk onboarding sits on the step it speeds up; once people exist, People has the same import button.
          s.id==='people'&&importStaff?button('Import spreadsheet',importStaff,'ghost'):null):el('div',{class:'actions'},button('Review',s.go,'ghost',{'aria-label':'Review '+s.title})))));
  });
  const part=(name:string,items:HTMLElement[],cls='')=>items.length?[el('h3',{class:'setup-part'},name),el('ol',{class:'setup-list'+cls,'aria-label':name},...items)]:[];
  const list=el('div',{class:'setup-steps'},...part('Next',lists.next),...part('After that',lists.todo),...part('Worth adding',lists.worth),...part('Optional',lists.optional),...part('Done',lists.done,' setup-done'));
  const fixes=health.length;
  // Without ranks, services or people nobody was looked at (dataHealth leaves it to their steps), so nothing is claimed about them.
  const checked=['roles','services','people'].every(id=>steps.some(s=>s.id===id&&s.count>0));
  const healthNote=unavailable?unavailableNote(unavailable.what,unavailable.error,{retry:unavailable.retry,what:unavailable.what,compact:true,stale:!!unavailable.hasLast}):null;
  const heroTitle=ready?(fixes?`Ready to plan · ${fixes} ${fixes===1?'thing':'things'} to fix${unavailable?' · check incomplete':''}`:unavailable?'Ready to plan · Data health incomplete':'Ready to plan'):'Set up your department';
  target.append(el('div',{class:'setup-layout'},
    el('div',{},el('div',{class:'setup-hero'},ring,el('h2',{},heroTitle)),list),
    el('aside',{class:'setup-aside'},el('section',{class:'panel setup-health'},el('h3',{},'Data health'),
      ...(healthNote?[healthNote]:[]),
      fixes?el('ul',{class:'health-list'},...health.map(i=>el('li',{},el('div',{},el('strong',{},`${i.count} · ${i.title}`),i.detail?el('small',{class:'muted'},i.detail):null),i.fix?button(i.fixLabel,i.fix,'secondary small'):el('small',{class:'muted'},i.ownerNote||'An admin fixes this'))))
        :healthNote?'':emptyLine(checked?'Nothing missing today: everyone has a rank and a clinic and no rule is waiting.'
          :'No rule is waiting. People without a rank or clinic show here once there are ranks, services and people.'))))
    ,footerStatus(el('span',{class:'muted'},setupFooterText(steps))));
}
