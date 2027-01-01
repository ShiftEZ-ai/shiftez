/** Configuration's settings sections: each draws its rows (settings_rows.ts) from the one list of settings
 *  (settings_defs.ts) and saves through one command, from one save bar that names what changed. The app keeps the
 *  session, the leave guard and the redraw (SettingsHost). */
import {membersCode,organisationGovernance} from './page_code.js';
import {CAPABILITY,announce,button,confirmAction,couldntLoad,el,footerStatus,markSettingsSaved,note,notify,onlyHolders,paintSettingsFooter,plural,roleLabel,saveBar,sectionHead,settingsSavedAt,timeZoneChoices,weekdayOptions,type Choice} from './dom.js';
import {background,command,get,onSessionReset,sessionChanged,undoInPlace,type Undone} from './api.js';
import {answered,sideBySide,twoEditorsStyle} from './two_editors.js';
import {BULK_SETTING_FIELDS,EVENT_HORIZON_MAX_DAYS,INSTALLATION_ADMIN_ROLE,MAX_APPROVALS_REQUIRED,OFFLINE_DUTIES_TTL_HOURS_LIMITS,ORGANISATION_SETTING_LIMITS,PRINT_MIN_SCALE_LIMITS,SWAP_KINDS,SWAP_LIMITS,WHEREABOUTS_DEFAULTS,WHEREABOUTS_LIMITS} from './generated.js';
import {watchChangedWhileEditing} from './changed_while_editing.js';
import {kindLabel} from './config_kinds.js';
import {LEAVE_DISPLAY_CHOICES} from './findings.js';
import {SWAP_KIND_WORDS} from './settings_defs.js';
import {drawnBase} from './settings_base.js';
import {settingDiff,sayChanges,type Change} from './settings_changes.js';
import {defOf,same,savedSettings,settingsPayload,type Values} from './settings_defs.js';
import {historyButton} from './settings_history.js';
import {leadTimesControl,numberControl,selectControl,setControl,settingRows,switchControl,textControl,type SettingEntry,type Typed} from './settings_rows.js';
import {flow,hoursShort,timeline} from './settings_visuals.js';
import {TERMS} from './terms.js';
import type {Me,Row} from './types.js';

export interface SettingsHost{me:()=>Me;may:(permission:string)=>boolean;
  /** The command's reply patches the session and draws the page again. */saved:(result:Row)=>Promise<void>;
  /** Takes a reply into the session without drawing the page. */patched:(result:Row)=>void;
  /** Draws the page again from the saved values. */discard:()=>unknown;/** Reads the latest settings, then draws. */reload:()=>unknown;
  setLeave:(dirty:()=>boolean)=>void;navigate:(address:string)=>unknown;
  /** The department's opening hours, for the working days of a prorated target. */calendars:(current:string)=>Choice[];
  /** The sections these settings turn on, when this person may open them. */opens:(kind:string)=>boolean}

export interface Page{kind:string;/** Named in the dialog, the notice and the confirm button. */what:string;title:string;/** What saving does; a function when it depends on what changed. */says:string|(()=>string);confirm:string;/** The save bar's button, when it is not Save settings. */button?:string;/** Said at once when it is saved, with Undo. */done:string;
  saved:Values;entries:SettingEntry[];/** Above the rows: what could not be read. */notices?:Node[];
  /** Beside the page's title. */actions?:(rows:DrawnRows,touched:()=>void)=>Node[];/** What a group's settings lead to, under its heading; painted by `check`. */leads?:Record<string,Node>;
  /** Fields the page builds itself, saved with its rows. */extra?:{changes:()=>Change[];valid:()=>boolean};
  /** Where the rows go when the page has tabs, and how to open one. */layout?:(rows:DrawnRows)=>{node:HTMLElement;open:(tab:string)=>void};
  /** A rule across fields; it says its message on the field. */check?:(now:Values)=>void;
  /** The server keeps no reason for it, or a note is enough: the save dialog does not ask for one. */routine?:boolean;
  /** Whether what was read has changed since, when it is not the department or organisation. */moved?:()=>Promise<boolean>;
  /** The server keeps no history of these settings to show (email: services/settings_history.py). */noHistory?:boolean;
  /** Below the rows: records the page also shows, and what the footer counts of them. */below?:Node[];/** An Undo that only those records show: they are drawn again, the settings above stay as they are. */undone?:(done:Undone)=>Promise<boolean>;count?:Node;
  /** The command that saves it. */command:string;/** The department and organisation its values were read from. */base:Base;send:(now:Values,reason:string)=>Promise<Row>;at:(string|null|undefined)[]}
type DrawnRows=ReturnType<typeof settingRows>;
export type Revision=ReturnType<typeof drawnBase>;
export interface Base{dept:Revision;/** Only where its save is checked against it. */org?:Revision}
/** Commands that change the department without touching another section's settings. */
const DEPARTMENT_COMMANDS=['email.settings','department.settings','department.sessions','department.display','department.display.restore','organisation.settings'];

/** What was typed on a page that had to be read again (Reload), for the drawing that follows. */
let kept:{kind:string;typed:Typed}|null=null;
onSessionReset(()=>{kept=null;});
/** Draws one section: rows, the save bar, the conflict notice and the footer's saved time. */
export function draw(target:HTMLElement,host:SettingsHost,p:Page){
  const conflict=el('div',{}),rows=settingRows(p.kind,p.saved,p.entries,p.leads),foot=el('span',{class:'muted'}),laid=p.layout?.(rows);
  const changes=()=>[...rows.changes(),...(p.extra?.changes()||[])];
  const stale=watchChangedWhileEditing({slot:conflict,what:p.what,scopes:['settings'],keeps:p.extra?undefined:'Reload to see them; your changes here are not saved yet, and stay.',
    reload:async()=>{kept={kind:p.kind,typed:rows.typed()};
      try{const done=await host.reload();
        // Not drawn again: the section is gone or could not be read, with everything typed on it.
        if(done!==false&&kept)notify(`${kindLabel(p.kind)} could not be shown again; your entries were not saved: ${Object.values(kept.typed.said).map(([label,entry])=>`${label} “${entry}”`).join(', ')}.`,'warning');
        return done;}
      finally{kept=null;}},
    check:p.moved||(async()=>{const latest=await background<Me>('/api/me');return latest.department.revision!==p.base.dept.revision||!!p.base.org&&latest.organisation.revision!==p.base.org.revision;})});
  const savedKey=`department:${p.base.dept.id}`;
  const {asks:both,lost}=kept?.kind===p.kind?rows.putBack(kept.typed):{asks:[],lost:[]};if(kept?.kind===p.kind)kept=null;
  const asked=el('div',{class:'two-editors',role:'group','aria-label':'Changed by someone else',hidden:!both.length&&!lost.length},...lost.map(x=>note(x,'warning')),...(both.length?[note('You both changed this. Choose one.','warning'),sideBySide(both)]:[]));
  if(!asked.hidden)twoEditorsStyle();
  /** What was typed for a setting that both changed, while it waits for its answer: unsaved, though the rows hold the
   *  newer value. It keeps Save on, so all that asks "is anything unsaved" by it (both Undos, leaving, the bar) knows. */
  const waiting=():Change[]=>[...(asked.querySelector('tbody')?.querySelectorAll('tr')||[])].flatMap((r,i)=>[...r.querySelectorAll<HTMLInputElement>('input')].some(x=>x.checked)?[]:both[i].lines.map(l=>({label:l.label,was:l.theirs,now:l.mine})));
  const save=button(p.button||'Save settings',()=>{
    answered(asked);
    if(!rows.valid(laid?.open)||p.extra&&!p.extra.valid())return;
    confirmAction(p.title,typeof p.says==='string'?p.says:p.says(),async reason=>{
      try{const result=await p.send(rows.values(),reason);notify(p.done);markSettingsSaved(savedKey,result.department?.updated_at||result.organisation?.updated_at);await host.saved(result);}
      catch(e){if(!stale.refused(e))throw e;}},p.confirm,settingDiff(changes()),p.routine);
  },'primary',{disabled:true,why:TERMS.nothingChanged});
  const touched=()=>{p.check?.(rows.values());rows.sync();sayChanges(save,[...changes(),...waiting()]);paintSettingsFooter(foot,!save.disabled,[...p.at,settingsSavedAt(savedKey)]);};
  // A page with tabs holds tools of its own (a review, a preview): Enter in one of those never saves the settings.
  const form=el(laid?'div':'form',{class:'settings-rows',...(laid?{}:{novalidate:true})},...(p.notices||[]),laid?.node||rows.panel());
  form.addEventListener('input',touched);form.addEventListener('change',touched);
  form.addEventListener('submit',e=>{e.preventDefault();if(!save.disabled)save.click();});
  host.setLeave(()=>!save.disabled);asked.addEventListener('change',touched);touched();
  // Undo of a save made on another section, while this one is being edited: the edits stay, on the new revision.
  undoInPlace(async done=>{
    if(form.isConnected&&await p.undone?.(done))return true;
    if(!form.isConnected||save.disabled||done.some(d=>d.kind===p.command||!DEPARTMENT_COMMANDS.includes(d.kind)))return false;
    for(const {result} of done){if(result.department)p.base.dept=drawnBase(result.department);if(result.organisation&&p.base.org)p.base.org=drawnBase(result.organisation);host.patched(result);}
    return true;});
  if(lost.length)announce(lost.join(' '));
  target.append(sectionHead(kindLabel(p.kind),'',...(p.actions?.(rows,touched)||[]),p.noHistory?null:historyButton(p.kind,{done:host.saved,dirty:()=>!save.disabled})),conflict,asked,form,...(p.below||[]),saveBar(save,host.discard),footerStatus(p.count||null,foot));
}

/** Every route page: the swap route in use must stay choosable even when it is not on the first page; null when unread. */
async function swapRoutes():Promise<Row[]|null>{
  const all:Row[]=[];
  try{for(let offset=0;;offset+=100){const page=await get<{routes:Row[];has_more:boolean}>(`/api/review-routes?limit=100&offset=${offset}`);all.push(...page.routes);if(!page.has_more)return all;}}
  catch(e){if(sessionChanged(e))throw e;return null;}
}
/** The department's effective bulk limits; the words of the failure when they could not be read. */
const bulkLimits=()=>get<{settings:Record<string,number>}>('/api/bulk/settings').then(r=>({limits:r.settings,failed:''}),e=>{if(sessionChanged(e))throw e;return {limits:null,failed:(e as Error).message};});

const dayOf=(cell:Element)=>Number(cell.querySelector('input')!.value);
/** What each department.settings section shows. A section reads only what its own rows need. */
type Rows={entries:SettingEntry[];leads?:Record<string,Node>;notices?:Node[];limits?:Record<string,number>|null;check?:(now:Values)=>void};
const SECTIONS:Record<string,(host:SettingsHost,v:Values)=>Rows|Promise<Rows>>={
  department(host,v){
    const d=(k:string)=>defOf('department',k);
    // The week as a strip that starts on the chosen first day, its weekend shaded.
    const weekend=setControl(d('weekend_days'),v.weekend_days,weekdayOptions(),'No weekend',day=>day.slice(0,3)),grid=weekend.node.querySelector('.check-grid')!;
    weekend.node.classList.add('set-week');
    const days=[...grid.children].sort((a,b)=>dayOf(a)-dayOf(b)),start=(n:number)=>{if(dayOf(grid.children[0])!==n)grid.append(...days.slice(n),...days.slice(0,n));};
    start(Number(v.week_start)||0);
    return {entries:[
      ['department_name',textControl(d('department_name'),v.department_name,{maxLength:160})],
      ['weekend_days',weekend],
      ['operating_calendar_id',selectControl(d('operating_calendar_id'),v.operating_calendar_id,host.calendars(String(v.operating_calendar_id)),{required:false,empty:'Department weekend days'})],
      ['leave_reason_display',selectControl(d('leave_reason_display'),v.leave_reason_display,LEAVE_DISPLAY_CHOICES)],
      ['print_min_scale',numberControl(d('print_min_scale'),v.print_min_scale,{min:Math.round(PRINT_MIN_SCALE_LIMITS.minimum*100),max:Math.round(PRINT_MIN_SCALE_LIMITS.maximum*100)})],
      ['offline_duties_ttl_hours',numberControl(d('offline_duties_ttl_hours'),v.offline_duties_ttl_hours,{min:OFFLINE_DUTIES_TTL_HOURS_LIMITS.minimum,max:OFFLINE_DUTIES_TTL_HOURS_LIMITS.maximum})],
    ]};
  },
  async swaps(host,v){
    const all=await swapRoutes(),routes=(all||[]).filter(r=>r.purpose==='swap'&&r.status==='active'),current=String(v.swap_review_route_id);
    const choices=routes.map(r=>({value:String(r.id),label:String(r.name||'Review route')}));
    // The saved choice is always an option, also when it is no longer active or the routes could not be read.
    if(current&&!choices.some(c=>c.value===current)){const r=all?.find(x=>String(x.id)===current);
      choices.unshift({value:current,label:r?`${r.name||'Review route'} (${r.status==='active'?'current':'no longer active'})`:'Current swap route'});}
    const d=(k:string)=>defOf('swaps',k),limits={min:SWAP_LIMITS.minimum,max:SWAP_LIMITS.maximum};
    // How an agreed swap reaches the rota, with who has to act at each step.
    const route=flow('How an agreed swap is approved'),group=d('swap_review_route_id').group!;
    const paint=(now:Values)=>route.paint([{icon:'people',what:'Both agree',who:'Staff'},
      {icon:'send',what:'Submitted',who:now.swap_auto_prepare===true?'Automatic':'A coordinator',auto:now.swap_auto_prepare===true},
      {icon:'check',what:'Approved',who:choices.find(c=>c.value===String(now.swap_review_route_id))?.label||'Rota review route'},
      {icon:'calendar',what:'Published',who:now.swap_auto_publish===true?'Automatic':'A coordinator',auto:now.swap_auto_publish===true}]);
    return {leads:{[group]:route.node},check:paint,entries:[
      ['swap_kinds_allowed',setControl(d('swap_kinds_allowed'),v.swap_kinds_allowed,SWAP_KINDS.map(k=>({value:k,label:SWAP_KIND_WORDS[k]})),'No new swaps')],
      ['swap_open_offers',switchControl(d('swap_open_offers'),v.swap_open_offers)],
      ['swap_offer_window_days',numberControl(d('swap_offer_window_days'),v.swap_offer_window_days,limits)],
      ['swap_open_offer_cap',numberControl(d('swap_open_offer_cap'),v.swap_open_offer_cap,limits)],
      ['swap_review_route_id',selectControl(d('swap_review_route_id'),current,choices,{required:false,empty:'The rota review route',disabled:!all}),
        all?{line:routes.length?'Reviews swap amendments only.':'No swap route yet.',
          link:routes.length?null:button('Open Review routes',()=>host.navigate('access/routes'),'link-button')}
          :{locked:`${couldntLoad('the review routes')} The current choice is kept. Reload the page to change it.`}],
      ['swap_auto_prepare',switchControl(d('swap_auto_prepare'),v.swap_auto_prepare)],
      ['swap_auto_publish',switchControl(d('swap_auto_publish'),v.swap_auto_publish)],
    ]};
  },
  async changes(_,v){
    const {limits,failed}=await bulkLimits(),direct=numberControl(defOf('changes','bulk_direct_max'),limits?.bulk_direct_max??'',{min:BULK_SETTING_FIELDS.bulk_direct_max.minimum,max:BULK_SETTING_FIELDS.bulk_direct_max.maximum,disabled:!limits,required:!!limits}),maxItems=numberControl(defOf('changes','bulk_max_items'),limits?.bulk_max_items??'',{min:BULK_SETTING_FIELDS.bulk_max_items.minimum,max:BULK_SETTING_FIELDS.bulk_max_items.maximum,disabled:!limits,required:!!limits});
    const keys=Object.keys(BULK_SETTING_FIELDS) as (keyof typeof BULK_SETTING_FIELDS)[];
    return {limits,
      // Unread limits are shown read only and never sent with a save.
      notices:limits?[]:[note(`${couldntLoad('the bulk limits')} ${failed} They keep their saved values; reload to change them.`,'warning')],
      entries:[
        ['policy_retire_approvals_required',numberControl(defOf('changes','policy_retire_approvals_required'),v.policy_retire_approvals_required,{min:1,max:MAX_APPROVALS_REQUIRED})],
        ['older_problems_stop',switchControl(defOf('changes','older_problems_stop'),v.older_problems_stop,{labels:['Yes','No']})],
        ['absence_can_publish_uncovered',switchControl(defOf('changes','absence_can_publish_uncovered'),v.absence_can_publish_uncovered,{labels:['Yes','No']})],
        ...keys.map((k):SettingEntry=>{const f=BULK_SETTING_FIELDS[k];
          return [k,k==='bulk_direct_max'?direct:k==='bulk_max_items'?maxItems:numberControl(defOf('changes',k),limits?.[k]??'',{min:f.minimum,max:f.maximum,disabled:!limits,required:!!limits}),limits?{}:{fallback:undefined}];})],
      // The resolved-row guard belongs to Most items per change, so the browser reports it beside that input.
      check:now=>{
        (direct.named as HTMLInputElement).setCustomValidity(limits&&Number(now.bulk_direct_max)>Number(now.bulk_max_items)?`At most the items per change limit (${now.bulk_max_items}).`:'');
        (maxItems.named as HTMLInputElement).setCustomValidity(limits&&Number(now.bulk_max_items)>Number(now.bulk_resolve_max)?`At most the resolved rows limit (${now.bulk_resolve_max}).`:'');
      }};
  },
  reminders(_,v){
    const d=(k:string)=>defOf('reminders',k);
    // What a scheduled announcement does over time.
    const line=timeline('When an announcement reaches people'),group=d('announcement_send_time').group!;
    // Automatic reminders repeat at the longer of the two (services/announcements.py _reconcile_department).
    const paint=(now:Values)=>{const days=now.announcement_auto_reminder_days,every=Math.max(Number(days)*24,Number(now.announcement_reminder_interval_hours));
      line.paint([{when:String(now.announcement_send_time||'–'),what:'Reaches inboxes'},...(days===''||days==null?[{when:'No reminders',what:'Unless sent by hand',end:true}]
        :[{when:plural(Number(days),'day')+' later',what:'Reminds who has not read'},{when:`Every ${hoursShort(every)}`,what:'Until read',repeat:true}])]);};
    return {leads:{[group]:line.node},check:paint,entries:[
      ['announcement_send_time',textControl(d('announcement_send_time'),v.announcement_send_time,{type:'time'})],
      ['announcement_auto_reminder_days',numberControl(d('announcement_auto_reminder_days'),v.announcement_auto_reminder_days,{min:1,required:false,none:'No reminders'})],
      ['announcement_reminder_interval_hours',numberControl(d('announcement_reminder_interval_hours'),v.announcement_reminder_interval_hours,{min:1})],
      ['event_horizon_days',numberControl(d('event_horizon_days'),v.event_horizon_days,{min:7,max:EVENT_HORIZON_MAX_DAYS})],
      ['event_receipt_window_days',numberControl(d('event_receipt_window_days'),v.event_receipt_window_days,{min:1,max:EVENT_HORIZON_MAX_DAYS})],
      ['cover_alert_lead_hours',leadTimesControl(v.cover_alert_lead_hours)],
    ]};
  },
  ai(host,v){
    // Turning either on is a Developer's decision (the server refuses anyone else); any admin may turn them off.
    const may=host.may('access.system_roles');
    const opener=(kind:string,address:string)=>host.opens(kind)?button(`Open ${kindLabel(kind)}`,()=>host.navigate(address),'link-button'):null;
    const entry=(key:string,action:string,link:Node|null):SettingEntry=>{const locked=!v[key]&&!may;
      return [key,switchControl(defOf('ai',key),v[key],{disabled:locked}),{...(locked?{locked:onlyHolders(CAPABILITY.ACCESS_SYSTEM_ROLES,action)}:{}),link}];};
    return {entries:[entry('agent_access_enabled','turn on agent access',opener('connected_agents','configuration/connected-agents')),
      entry('score_check_enabled','turn on score checking',opener('ai_provider','configuration/ai-provider'))]};
  },
};
/** A section saved by department.settings. The payload carries every department setting: this section's from its rows,
 *  the others as they were read, at the revision they were read at. */
export async function departmentSection(target:HTMLElement,kind:string,host:SettingsHost,current:()=>boolean){
  const {department:dept,organisation:org}=host.me(),base:Base&{org:Revision}={dept:drawnBase(dept),org:drawnBase(org)};
  const read=savedSettings(dept,org,null),drawn=await SECTIONS[kind](host,read);
  if(!current())return;
  const saved=drawn.limits?savedSettings(dept,org,drawn.limits):read;
  draw(target,host,{kind,what:'department settings',title:'Save department settings',confirm:'Save settings',done:'Department settings saved.',
    says:'Drafts are checked again. Published rotas keep their dates and timezone; opening hours keep their own timezone.',
    saved,...drawn,command:'department.settings',base,
    send:(now,reason)=>command('department.settings',settingsPayload(saved,now,base.dept.revision,reason),base.dept.id,base.org.revision),at:[dept.updated_at,org.updated_at]});
}
/** Organisation details: what every department shares, and the departments it holds (organisation.settings). Any admin
 *  sees the organisation's own values; only who may change them reads the rest. */
export async function organisationSection(target:HTMLElement,host:SettingsHost,current:()=>boolean){
  const {organisation:org,department:dept,can_edit_organisation_settings:may}=host.me(),base:Base&{org:Revision}={dept:drawnBase(dept),org:drawnBase(org)};
  const panels=may?await membersCode.load():null,reads=panels&&await panels.readOrganisation(),read=reads?.[0];if(!current())return;
  const locked=may?undefined:`Ask an ${roleLabel(INSTALLATION_ADMIN_ROLE)} to change organisation-wide settings.`,disabled=!may,d=(k:string)=>defOf('organisation',k);
  const listed=(v:unknown)=>String(v).split(/[\s,]+/).filter(Boolean),limits=ORGANISATION_SETTING_LIMITS;
  const saved:Values={organisation_name:org.name,timezone:org.timezone,week_start:String(org.week_start),share_people_between_departments:org.share_people_between_departments===true,
    ...(read?{...read.settings,invitation_email_domains:(read.settings.invitation_email_domains||[]).join(', ')}:{})};
  const own:SettingEntry[]=[
    ['organisation_name',textControl(d('organisation_name'),saved.organisation_name,{maxLength:160,disabled}),{locked}],
    ['timezone',selectControl(d('timezone'),saved.timezone,timeZoneChoices(String(saved.timezone)),{disabled}),{locked}],
    ['week_start',selectControl(d('week_start'),saved.week_start,weekdayOptions(),{disabled}),{locked}],
    ['share_people_between_departments',switchControl(d('share_people_between_departments'),saved.share_people_between_departments,{disabled}),{locked}]];
  const lists=panels&&reads&&panels.organisationPanels(host.me(),reads);
  const governanceView=may?await organisationGovernance(host.me().identity_id,()=>void host.reload()):null;
  if(!current())return;
  const details=own.map(([k])=>k),rest:SettingEntry[]=read?[
    ['invitation_days',numberControl(d('invitation_days'),saved.invitation_days,limits.invitation_days)],
    ['password_reset_hours',numberControl(d('password_reset_hours'),saved.password_reset_hours,limits.password_reset_hours)],
    ['invitation_email_domains',textControl(d('invitation_email_domains'),saved.invitation_email_domains,{required:false,placeholder:'Any domain',spellcheck:'false'})],
    ['clear_leaver_absence_notes',switchControl(d('clear_leaver_absence_notes'),saved.clear_leaver_absence_notes)]]:[];
  draw(target,host,{kind:'organisation',what:'organisation settings',title:'Save organisation settings',confirm:'Save settings',done:'Organisation settings saved.',
    says:'Applies to every department. Drafts are checked again after a change to the name, timezone or week. Published rotas keep their dates and timezone.',saved,entries:[...own,...rest],
    below:[...(lists?[lists.root]:[]),...(governanceView?[governanceView]:[])],undone:lists?.undone,
    command:'organisation.settings',base,
    // Only what changed: another setting keeps following its default.
    send:(now,reason)=>{
      const moved=Object.keys(now).filter(k=>!same(now[k],saved[k])),value=(k:string)=>k==='week_start'?Number(now[k]):k==='invitation_email_domains'?listed(now[k]):now[k];
      const part=(keys:string[])=>Object.fromEntries(keys.map(k=>[k,value(k)])),settings=part(moved.filter(k=>!details.includes(k)));
      return command('organisation.settings',{...part(moved.filter(k=>details.includes(k))),...(Object.keys(settings).length?{settings}:{}),reason},base.org.id,base.org.revision);},
    at:[org.updated_at]});
}
/** Page display: which areas Where is everyone names, and how the Rules page is laid out (department.display). */
export function displaySection(target:HTMLElement,host:SettingsHost){
  const dept=host.me().department,base:Base={dept:drawnBase(dept)},shown=dept.display_settings||{},where={...WHEREABOUTS_DEFAULTS,...shown.whereabouts} as {area_share:number;max_areas:number};
  const saved:Values={...where,rule_catalogue:!!shown.rule_catalogue},limits=([min,max]:readonly number[])=>({min,max});
  draw(target,host,{kind:'display',what:'page display settings',title:'Save page display',confirm:'Save settings',done:'Display settings saved.',
    says:'Changes how pages look for everyone in the department. Nothing about the rules in force changes.',saved,entries:[
      ['area_share',numberControl(defOf('display','area_share'),saved.area_share,limits(WHEREABOUTS_LIMITS.area_share))],
      ['max_areas',numberControl(defOf('display','max_areas'),saved.max_areas,limits(WHEREABOUTS_LIMITS.max_areas))],
      ['rule_catalogue',switchControl(defOf('display','rule_catalogue'),saved.rule_catalogue)]],
    command:'department.display',base,
    // Only what changed: the other keeps following its default.
    send:(now,reason)=>command('department.display',{...(now.area_share!==saved.area_share||now.max_areas!==saved.max_areas?{whereabouts:{area_share:now.area_share,max_areas:now.max_areas}}:{}),
      ...(now.rule_catalogue!==saved.rule_catalogue?{rule_catalogue:now.rule_catalogue}:{}),reason},base.dept.id,base.dept.revision),at:[dept.updated_at]});
}

type Limits={min:number;max:number};
interface Sessions{idle_minutes:number;max_hours:number;idle_unlimited:boolean;max_unlimited:boolean;agent_idle_days:number;agent_max_days:number;agent_limits:Limits;
  inherited:{idle_minutes:boolean;max_hours:boolean;agent_idle_days:boolean;agent_max_days:boolean};
  defaults:{idle_minutes:number;max_hours:number;agent_idle_days:number;agent_max_days:number};limits:{idle_minutes:Limits;max_hours:Limits}}
const UNLIMITED='Without a limit, an unattended device or a stolen session stays signed in.';
/** Sign-in sessions: how long people and their agents stay signed in (department.sessions). A value left at the
 *  deployment's is sent as null, so it keeps following the deployment. */
export async function sessionsSection(target:HTMLElement,host:SettingsHost,current:()=>boolean){
  const s=(await get<{sessions:Sessions}>('/api/access')).sessions;if(!current())return;
  const dept=host.me().department,base:Base={dept:drawnBase(dept)},{idle_minutes:idleLimit,max_hours:maxLimit}=s.limits,d=(k:string)=>defOf('sign_in_sessions',k);
  // An inherited limit below today's minimum may stay as it is; a new one starts at the minimum.
  const legacy=s.inherited.idle_minutes&&s.idle_minutes<idleLimit.min;
  const idle=numberControl(d('idle_minutes'),s.idle_minutes,{min:legacy?s.idle_minutes:idleLimit.min,max:idleLimit.max}),max=numberControl(d('max_hours'),s.max_hours,{...maxLimit});
  const agentIdle=numberControl(d('agent_idle_days'),s.agent_idle_days,{...s.agent_limits}),agentMax=numberControl(d('agent_max_days'),s.agent_max_days,{...s.agent_limits});
  const input=(c:{named:HTMLElement})=>c.named as HTMLInputElement,warning=note(UNLIMITED,'warning');
  const saved:Values={idle_minutes:s.idle_minutes,idle_unlimited:s.idle_unlimited,max_hours:s.max_hours,max_unlimited:s.max_unlimited,agent_idle_days:s.agent_idle_days,agent_max_days:s.agent_max_days};
  draw(target,host,{kind:'sign_in_sessions',what:'session settings',title:'Save sign-in sessions',confirm:'Save settings',done:'Session settings saved.',
    says:'Applies to everyone in the department from their next action. Shorter limits also shorten sessions that are open now.',saved,notices:[warning],entries:[
      ['idle_minutes',idle,{line:legacy?`Inherited deployment setting: ${plural(s.idle_minutes,'minute')}. Keep it unchanged or choose at least ${idleLimit.min} minutes.`:undefined,fallback:s.defaults.idle_minutes}],
      ['idle_unlimited',switchControl(d('idle_unlimited'),s.idle_unlimited)],
      ['max_hours',max,{fallback:s.defaults.max_hours}],
      ['max_unlimited',switchControl(d('max_unlimited'),s.max_unlimited)],
      ['agent_idle_days',agentIdle,{fallback:s.defaults.agent_idle_days}],
      ['agent_max_days',agentMax,{fallback:s.defaults.agent_max_days}]],
    check:now=>{
      const iu=now.idle_unlimited===true,mu=now.max_unlimited===true,i=Number(now.idle_minutes);
      input(idle).disabled=iu;input(max).disabled=mu;warning.hidden=!iu&&!mu;
      input(idle).setCustomValidity(iu?'':i<idleLimit.min&&!(legacy&&i===s.idle_minutes)?`New inactivity limits must be at least ${idleLimit.min} minutes.`
        :!mu&&i>Number(now.max_hours)*60?'The inactivity limit cannot be longer than the longest session.':'');
      input(agentIdle).setCustomValidity(Number(now.agent_idle_days)>Number(now.agent_max_days)?'The agent unused limit cannot be longer than the longest agent connection.':'');},
    command:'department.sessions',base,
    send:(now,reason)=>{
      // An unlimited one keeps its number; an inherited one left alone stays inherited.
      const kept=(k:keyof Sessions['inherited'],off:unknown)=>{const v=off===true?s[k]:Number(now[k]);return s.inherited[k]&&v===s[k]?null:v;};
      return command('department.sessions',{idle_minutes:kept('idle_minutes',now.idle_unlimited),max_hours:kept('max_hours',now.max_unlimited),idle_unlimited:now.idle_unlimited,max_unlimited:now.max_unlimited,
        agent_idle_days:kept('agent_idle_days',false),agent_max_days:kept('agent_max_days',false),reason},base.dept.id,base.dept.revision);},
    at:[dept.updated_at]});
}
