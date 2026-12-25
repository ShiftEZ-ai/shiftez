/** My notifications (Account › Notifications, mockup P4) and Configuration › Notifications (P5, admins).
 *  The inbox keeps everything; alerts only tell people about it, and never acknowledge, accept or approve. The events
 *  and the department's defaults come from GET /api/me/push (build/contracts/PWA-BE.md); two events cannot be turned
 *  off (D28); email shows only where the department has email set up (D35); the lock-screen detail is the department's
 *  maximum and a person may choose less (D27). Shapes: build/contracts/PWA-BE.md and generated.ts. */
import {formButton,alive,el,select,phoneQuery,button,iconButton,icon,badge,note,notify,armed,sectionHead,saveBar,confirmAction,historyDialog,table,formatDate,withIcon,brandEmblem,footerStatus,type Child,CAPABILITY,roleForCapability} from './dom.js';
import {SETTINGS} from './settings_defs.js';
import {sayChanges,settingDiff} from './settings_changes.js';
import {TERMS} from './terms.js';
import {get,background,command,newest,sessionChanged} from './api.js';
import {watchChangedWhileEditing} from './changed_while_editing.js';
import {dockPanel} from './side_panel.js';
import {brand} from './brand.js';
import {kindLabel} from './config_kinds.js';
import {pushStatus,pushInstallationPage,forgetPushStatus,deviceState,deviceNotes,onInstallChange,turnOn,turnOff,turnedOn,sendTest,removeDevice,isThisInstallation,thisDevice,install,installWay,
  tabAlertsWanted,toggleTabAlerts,ios,android,standalone,type PushStatus,type Installation,type DeviceState,type Detail,type Switch,
  type Channels,type Prefs,type PrefEvent} from './pwa.js';
import {DUTY_REMINDER_EVENT_ID,DUTY_REMINDER_LIMITS,type DutyReminderRange} from './generated.js';
import {field,inlineCheck,segmented} from './dom.js';  // the one segmented choice (UX › controls S6)

export const DETAILS:{value:Detail;label:string}[]=[{value:'generic',label:'Generic'},{value:'event',label:'Event'},{value:'event_date',label:'Event and date'}];
/** How a person hears of one event: alert and/or email. Email choices exist only where the department has email
 *  set up (D35, `email_configured`); without it an event is Alert or Inbox only. */
const CHOICES:{value:string;label:string;push:Switch;email:Switch}[]=[
  {value:'alert_email',label:'Alert and email',push:'on',email:'on'},{value:'alert',label:'Alert',push:'on',email:'off'},
  {value:'email',label:'Email',push:'off',email:'on'},{value:'inbox',label:'Inbox only',push:'off',email:'off'}];
/** Department alert levels: On, Urgent (high urgency; it never breaks through Focus) or Off. */
const ALERTS:{value:string;label:string}[]=[{value:'on',label:'On'},{value:'urgent',label:'Urgent'},{value:'off',label:'Off'}];
const lock=(text:string)=>el('span',{class:'np-lock'},icon('lock'),text);
const help=(text:string)=>iconButton(text,'help',()=>{},{class:'bare help-tip'});
const on=(v:Switch|undefined)=>v!=='off';
const level=(v:Detail|undefined|null)=>Math.max(0,DETAILS.findIndex(d=>d.value===v));
const choiceOf=(c:Channels,email:boolean)=>CHOICES.find(x=>x.push===(on(c.push)?'on':'off')&&(!email||x.email===(c.email==='on'?'on':'off'))&&(email||x.email==='off'))!;

/** The inbox's unread count in words, the one source for the bell (its number, name and tooltip) and the inbox's own
 *  counts: the server's unread total (the pulse's `unread`, the list's `unread_total`), never the rows one page holds
 *  (maintenance: the bell said 525 while the first page of 100 said 100). */
export const unreadCount=(n:number)=>({text:n>99?'99+':String(n),label:n?`${n.toLocaleString('en-GB')} unread`:'All caught up'});

export type InboxAlertItem={id?:unknown;title?:unknown;message?:unknown;read_at?:unknown;acknowledged_at?:unknown;[k:string]:unknown};
export type InboxAlertState={seen:number|null;toasted:number|null;readSeq:number;settledSeq:number;announced:Set<string>};
const MAX_ANNOUNCED_IDS=500;

export function freshInboxAlerts():InboxAlertState{
  return {seen:null,toasted:null,readSeq:0,settledSeq:0,announced:new Set()};
}

/** Record an authoritative unread baseline (boot's pulse, the bell menu, or a mark-read reply), superseding earlier reads. */
export function setInboxBaseline(state:InboxAlertState,unread:number|null){
  state.seen=unread;
  state.toasted=unread;
  state.settledSeq=++state.readSeq;
}

/** Update the seen unread count for a live pulse; return rise metadata only when unread rose above the prior baseline. */
export function beginInboxRise(state:InboxAlertState,unread:number):{before:number;seq:number}|null{
  const before=state.seen;
  // A first pulse or a drop in unread supersedes any pre-drop in-flight read so a late reply cannot raise `toasted` above `seen`.
  if(before===null||unread<before){setInboxBaseline(state,unread);return null;}
  state.seen=unread;
  if(unread===before){if(state.toasted===null||unread<state.toasted)state.toasted=unread;return null;}
  if(state.toasted===null)state.toasted=before;
  return {before,seq:++state.readSeq};
}

/** Roll back `seen` when a rise's notification read fails so a later pulse retries it, unless a newer pulse or read moved on. */
export function failInboxRise(state:InboxAlertState,seq:number,unread:number,before:number){
  if(seq<=state.settledSeq)return;
  if(state.seen===unread)state.seen=state.toasted??before;
}

/** Select newly arrived unread notifications (oldest first) from a rise's server reply without mutating the caller's list,
 *  re-toasting pre-baseline unread rows, or duplicating items already announced by an overlapping read. */
export function takeInboxArrivals<T extends InboxAlertItem>(
  state:InboxAlertState,seq:number,pulseUnread:number,reply:{notifications:readonly T[];unread_total?:number},
):T[]{
  if(seq<=state.settledSeq)return [];
  const replyUnread=typeof reply.unread_total==='number'?reply.unread_total:pulseUnread;
  const baseline=state.toasted??pulseUnread;
  const count=Math.max(0,replyUnread-baseline);
  state.settledSeq=seq;
  state.toasted=Math.max(baseline,replyUnread);
  if(state.seen!==null&&state.toasted>state.seen)state.seen=state.toasted;
  if(!count)return [];
  const fresh:T[]=[];
  for(const item of reply.notifications){
    if(item.read_at||item.acknowledged_at)continue;
    const id=item.id!=null?String(item.id):'';
    if(id&&state.announced.has(id))continue;
    fresh.push(item);
    if(fresh.length>=count)break;
  }
  for(const item of fresh){
    if(item.id==null)continue;
    state.announced.add(String(item.id));
    if(state.announced.size>MAX_ANNOUNCED_IDS){
      const oldest=state.announced.values().next().value;
      if(oldest!==undefined)state.announced.delete(oldest);
    }
  }
  return fresh.reverse();
}

/** Read receipts sent and not yet settled, by item id (a notification or a Home notice): the latest send's number. */
export type ReceiptSends={latest:Map<string,number>;seq:number};
export const freshReceiptSends=():ReceiptSends=>({latest:new Map(),seq:0});
export type ReceiptOutcome<T>={confirmed:string[];failed:string[];reply?:T;error?:unknown};
/** The one acknowledgement step for opening a notification and for Home marking its notices read: the items stay unread
 *  and pending until the server's reply names each one as recorded (`recorded`, by id). A refusal, no answer, or a reply
 *  that leaves an item out returns it in `failed`, still unread, for the caller to say so and offer Retry; it never
 *  throws. Only an item's latest send decides it: an earlier send's late reply neither confirms nor fails an item sent
 *  again since, so it is in neither list. */
export async function sendReceipts<T>(state:ReceiptSends,ids:readonly string[],send:()=>Promise<T>,
  recorded:(reply:T)=>Iterable<string>):Promise<ReceiptOutcome<T>>{
  const seq=++state.seq;
  for(const id of ids)state.latest.set(id,seq);
  const out:ReceiptOutcome<T>={confirmed:[],failed:[]};
  try{out.reply=await send();}catch(e){out.error=e;}
  const done=new Set(out.reply===undefined?[]:recorded(out.reply));
  for(const id of ids){
    if(state.latest.get(id)!==seq)continue;
    state.latest.delete(id);
    (done.has(id)?out.confirmed:out.failed).push(id);
  }
  return out;
}

// ---------------------------------------------------------------- P4 · My notifications
/** The server lists only the events this person's roles receive (build/contracts/PWA-BE.md). */
export function notificationsPanel(departmentId:string){
  let stop:()=>void,closed=false;
  dockPanel({key:'notifications',title:'Notifications',width:460,className:'np-panel',onClose:()=>{closed=true;stop?.();},build:d=>{
    const open=()=>!closed&&alive(d.body);
    const device=el('section',{'aria-labelledby':'np-device'}),others=el('section',{'aria-labelledby':'np-others'}),prefs=el('div',{class:'np'});
    d.body.append(el('div',{class:'np'},device,others,prefs));
    const list=el('ul',{class:'np-list'}),failure=el('div',{});
    const more=button('Show more',async()=>{
      const current=view;
      if(!current)return;
      const focused=document.activeElement===more,start=list.childElementCount;
      wanted=Math.max(wanted,current.seen.size+current.first.installations.length);
      await fill(current);
      if(focused&&current===view&&(document.activeElement===more||document.activeElement===document.body))
        list.children[start]?.querySelector('button')?.focus();
    },'secondary small');
    others.hidden=true;
    others.append(el('h3',{id:'np-others'},'Other devices'),list,failure,more);
    const firstPage=(first:PushStatus)=>({first,offset:0,hasMore:true,seen:new Set<string>()});
    let view:ReturnType<typeof firstPage>|null=null,wanted=0;
    async function fill(current:NonNullable<typeof view>){
      failure.replaceChildren();
      try{
        do{
          const page=current.offset?await pushInstallationPage(current.offset):current.first;
          if(current!==view||!open())return;
          const items=page.installations.filter(i=>i.state!=='revoked'&&!isThisInstallation(i)&&!current.seen.has(i.id));
          for(const i of items)current.seen.add(i.id);
          list.append(...items.map(i=>otherRow(i,()=>void draw(true))));
          current.offset+=page.installations.length;
          current.hasMore=!!page.has_more;
        }while(current.hasMore&&current.seen.size<wanted);
      }catch(e){
        if(current!==view||!open()||sessionChanged(e))return;
        failure.append(note((e as Error).message,'error',e));
      }
      more.hidden=!current.hasMore;
      others.hidden=!list.childElementCount&&more.hidden;
    }
    const read=newest(async(fresh:boolean)=>{const s=await pushStatus(fresh);return {s,state:await deviceState(s)};});
    const draw=async(fresh=false)=>{
      if(!open()){stop();return;}
      view=null;
      more.hidden=true;
      let result;
      try{result=await read(fresh);}catch(e){
        if(open()&&!sessionChanged(e))device.replaceChildren(note((e as Error).message,'error',e));
        return;
      }
      if(!result||!open())return;
      const {s,state}=result;
      device.replaceChildren(el('h3',{id:'np-device'},'This device'),
        ...deviceNotes().map(issue=>note(issue,'error')),thisDeviceRow(s,state,()=>void draw(true)));
      if(s?.preferences)drawPrefs(prefs,s.preferences,departmentId,()=>void draw(true),s.enabled);else prefs.replaceChildren();
      list.replaceChildren();
      if(s){
        view=firstPage(s);
        wanted=Math.max(wanted,s.installations.length);
        await fill(view);
      }else others.hidden=true;
    };
    stop=onInstallChange(()=>void draw());
    void draw();
  }});
}

/** What this device's row offers (SKvgw), decided before any browser state: alerts off for the department or for the
 *  server are said plainly, with no button, no browser steps and no Add to Home Screen, whatever the device. Readiness
 *  alone decides it (an older reply without `system_enabled` is never read as off). With no status there is nothing to
 *  offer; while both switches are on but push is not configured yet, a computer keeps its own tab-alert choice and a phone
 *  has nothing to turn on. */
export type DeviceRowKind='department-off'|'server-off'|'install'|'unavailable'|'unsupported'|'blocked'|'tab'|'on'|'repair'|'off';
export function deviceRowKind(s:{readiness:string}|null,state:DeviceState,mobile:boolean):DeviceRowKind{
  if(s?.readiness==='disabled_by_department')return 'department-off';
  if(s?.readiness==='disabled_by_system')return 'server-off';
  if(!s)return 'unavailable';
  const ready=s.readiness==='ready';
  if(state==='needs-install')return ready?'install':'unavailable';
  if(!ready&&mobile)return 'unavailable';
  if(state==='unsupported')return 'unsupported';
  if(state==='blocked')return 'blocked';
  if(!ready)return 'tab';
  return state==='on'?'on':state==='repair'?'repair':'off';
}

export function thisDeviceRow(s:PushStatus|null,state:DeviceState,redraw:()=>void):HTMLElement{
  const me=thisDevice(),lead=icon(me.mobile?'phone':'monitor');
  const row=(sub:Child,...actions:Child[])=>el('ul',{class:'np-list'},el('li',{},lead,el('span',{class:'np-t'},el('span',{},me.title),sub?el('small',{},sub):null),...actions));
  const stopAlerts=()=>button('Turn off',async()=>{
    if(await turnOff(s))notify('Alerts are off on this device.');
  },'ghost small');
  if(state==='stopping')return row('Turning off alerts on this device…');
  if(state==='stop-pending')return row('Alerts may still arrive on this device',stopAlerts());
  if(state==='unavailable'||state==='unavailable-on')return row(null,state==='unavailable-on'?stopAlerts():null);
  const kind=deviceRowKind(s,state,me.mobile);
  if(kind==='department-off')return row('Your department hasn’t turned alerts on · updates appear in your Inbox');
  if(kind==='server-off')return row('Alerts are off for this server · updates appear in your Inbox');
  // SX-09: Add to Home Screen is the way to alerts only where the server can send them.
  if(kind==='install')return row('Add to Home Screen to get alerts',installWay()?button('How to add',()=>install(),'secondary small'):null);
  if(kind==='unavailable')return row('Alerts aren’t ready on this server yet');
  if(kind==='unsupported')return row('This browser can’t show alerts');
  if(kind==='blocked'){
    const b=(t:string)=>el('b',{},t);
    const steps:Child[][]=ios?[['Open ',b('Settings'),' › ',b('Notifications')],['Choose ',b(brand().short_name)],['Turn on ',b('Allow Notifications')]]
      :android&&standalone()?[['Open ',b('Settings'),' › ',b('Apps')],['Choose ',b(brand().short_name),' › ',b('Notifications')],['Turn on ',b('All notifications')]]
      :[['Select the icon beside the address'],['Open ',b('Site settings'),' › ',b('Notifications')],['Choose ',b('Allow'),', then reload']];
    const list=row(`Turned off in ${ios?'iPhone Settings':'the browser'}`,badge('Off','warn'));
    list.append(el('li',{},el('ol',{class:'np-steps'},...steps.map(parts=>el('li',{},...parts)))));
    return list;}
  // Department and installation push are both on, so a computer can opt into tab alerts even before VAPID push keys exist.
  if(kind==='tab'){
    const wanted=tabAlertsWanted();
    return row(wanted?'Alerts while open in a tab':'Alerts off',button(wanted?'Turn off':'Turn on',async()=>{await toggleTabAlerts();redraw();},wanted?'ghost small':'primary small'));}
  if(kind==='on')return row(standalone()?`${me.label.split(' · ')[1]} · alerts on`:'Alerts on',button('Send a test',()=>sendTest(s!),'secondary small'),
    stopAlerts());
  return row(kind==='repair'?'Alerts stopped on this device':'Alerts off',
    button(kind==='repair'?'Turn on again':'Turn on',async()=>{if(await turnOn(s!))turnedOn();redraw();},'primary small'));
}

function otherRow(i:Installation,redraw:()=>void){
  const phone=/iPhone|iPad|Android|phone/i.test(i.label+' '+i.platform);
  return el('li',{},icon(phone?'phone':'monitor'),
    el('span',{class:'np-t'},el('span',{},i.label||'Device'),el('small',{},i.state==='repair_required'?'Alerts stopped':i.last_accepted_at?`Last alert ${formatDate(i.last_accepted_at)}`:'No alerts yet')),
    armed(button('Remove',async()=>{await removeDevice(i);notify(`${i.label||'Device'} removed. It gets no more alerts.`);redraw();},'ghost small'),'Remove?'));
}

export function dutyReminderControls(range:DutyReminderRange,current:number|null,save:(minutes:number|null)=>Promise<void>){
  const {minimum,maximum}=range;
  const minutes=field('Minutes before my duty','number',current??'',{min:minimum,max:maximum,step:1,inputmode:'numeric',
    placeholder:'Off','aria-describedby':'np-lead-help'});
  const paused=current!==null&&(current<minimum||current>maximum);
  const hint=minimum===maximum?`Enter ${minimum}.`:`Choose ${minimum} to ${maximum} minutes.`;
  const valid=()=>Number.isInteger(Number(minutes.input.value))&&Number(minutes.input.value)>=minimum&&Number(minutes.input.value)<=maximum;
  let submitted=false;
  const check=inlineCheck(minutes,()=>(submitted||minutes.input.value)&&!valid()?hint:'');
  const set=button(current===null?'Set reminder':'Save reminder',()=>{
    if(!valid()){submitted=true;check();minutes.input.focus();return;}
    return save(Number(minutes.input.value));
  },'secondary small');
  return el('li',{},el('div',{class:'np-t'},minutes.wrap,
    el('small',{id:'np-lead-help'},paused?'Reminder paused until your time is within the department range.':`One reminder per published duty. ${hint}`),
    el('div',{class:'actions'},set,current===null?null:button('Turn off reminder',()=>save(null),'ghost small'))));
}

function drawPrefs(host:HTMLElement,p:Prefs,departmentId:string,reread:()=>void,enabled:boolean){
  const email=p.email_configured,cap=level(p.detail_cap),shown=p.detail&&level(p.detail)<=cap?p.detail:DETAILS[cap].value;
  // Each change is a new version of this person's choices; Undo restores the version before it.
  const save=async(change:{duty_reminder_minutes?:number|null;event_channels?:Record<string,Channels>;detail?:Detail|null},said:string)=>{
    let reply:{revision:number;previous_version_id:string|null};
    const before={event_channels:p.event_channels,detail:p.detail,duty_reminder_minutes:p.duty_reminder_minutes??p.paused_duty_reminder_minutes};
    // A reminder time alone sends only itself: the server keeps every other choice, even one email can no longer send.
    const timingOnly=change.duty_reminder_minutes!==undefined&&!change.event_channels&&change.detail===undefined;
    try{reply=await command('notification.preferences.update',timingOnly
      ?{department_id:departmentId,duty_reminder_minutes:change.duty_reminder_minutes,reason:'Changed in My notifications'}
      :{department_id:departmentId,event_overrides:change.event_channels||p.event_channels,
        detail:change.detail===undefined?p.detail:change.detail,reason:'Changed in My notifications'},undefined,p.revision);
      // The reread redraws this panel a moment later: a second change made before it lands saves on this new version.
      p.revision=reply.revision;if(change.event_channels)p.event_channels=change.event_channels;if(change.detail!==undefined)p.detail=change.detail;
      if(change.duty_reminder_minutes!==undefined){p.duty_reminder_minutes=change.duty_reminder_minutes;p.paused_duty_reminder_minutes=null;}}
    finally{forgetPushStatus();reread();}
    // Version Undo restores channels and detail but never the reminder; a reminder time goes back by its own command.
    // Turning reminders off offers no Undo: only an intentional choice opts in again.
    const undo=timingOnly
      ?(change.duty_reminder_minutes===null?null:()=>command('notification.preferences.update',{department_id:departmentId,
        duty_reminder_minutes:before.duty_reminder_minutes??null,reason:'Undo in My notifications'},undefined,reply.revision))
      :()=>reply.previous_version_id?command('notification.preferences.undo',{department_id:departmentId,version_id:reply.previous_version_id,reason:'Undo in My notifications'},undefined,reply.revision)
        :command('notification.preferences.update',{department_id:departmentId,event_overrides:before.event_channels,detail:before.detail,reason:'Undo in My notifications'},undefined,reply.revision);
    notify(said,'success',undo?{label:'Undo',run:async()=>{await undo();forgetPushStatus();reread();notify('Undone.');}}:undefined);
  };
  const fail=(e:unknown)=>notify((e as Error).message,'error',undefined,e);
  const row=(ev:PrefEvent)=>{
    const text=el('span',{class:'np-t'},el('span',{},ev.label));
    const now=choiceOf(ev.channels,email);
    // D28: a required alert stays on; where email exists, email can still be added to it.
    const offered=CHOICES.filter(c=>(email||c.email==='off')&&(!ev.required||c.push==='on'));
    if(offered.length<2)return el('li',{},text,el('span',{'data-tip':'Your department requires this alert'},lock(now.label)));
    const pick=select(ev.label,offered,(offered.includes(now)?now:offered[0]).value).input;pick.setAttribute('aria-label',ev.label);
    pick.addEventListener('change',()=>{const c=CHOICES.find(x=>x.value===pick.value)!;
      void save({event_channels:{...p.event_channels,[ev.id]:{...p.event_channels[ev.id],push:c.push,...(email?{email:c.email}:{})}}},`${ev.label}: ${c.label}.`).catch(fail);});
    return el('li',{},text,pick);};
  const reminder=p.events.find(ev=>ev.id===DUTY_REMINDER_EVENT_ID);
  const events=p.events.filter(ev=>ev!==reminder);
  const timing=reminder&&p.duty_reminder_range?el('section',{'aria-labelledby':'np-reminder'},
    el('h3',{id:'np-reminder'},'Duty reminder'),
    el('ul',{class:'np-list'},dutyReminderControls(p.duty_reminder_range,p.duty_reminder_minutes??p.paused_duty_reminder_minutes??null,
      minutes=>save({duty_reminder_minutes:minutes},minutes===null?'Duty reminders off.':`Reminder set for ${minutes} min before each duty.`)),
      // Email reaches people without alerts on this device, so its choice shows whenever either channel can send.
      (enabled||email)&&p.duty_reminder_minutes?row(reminder):null)):null;
  if(!enabled){host.replaceChildren(...(timing?[timing]:[]));return;}
  // My duties: events that reach staff; Needs my decision: the rest (they ask someone to act).
  const groups:[string,PrefEvent[]][]=[['My duties',events.filter(e=>e.roles.includes(roleForCapability(CAPABILITY.STAFF)))],['Needs my decision',events.filter(e=>!e.roles.includes(roleForCapability(CAPABILITY.STAFF)))]];
  // Each choice saves at once, so arrows only move (manual): Space or a click chooses.
  const levels=segmented('On the lock screen',DETAILS.map((d,i)=>[d.value,d.label,i>cap?{disabled:true,tip:'More than your department allows'}:{}]),shown,
    v=>{void save({detail:v},`On the lock screen: ${DETAILS.find(d=>d.value===v)!.label}.`).catch(fail);},{labelledBy:'np-lock',activation:'manual'});
  host.replaceChildren(...(timing?[timing]:[]),...groups.filter(([,list])=>list.length).map(([label,list],n)=>el('section',{'aria-labelledby':`np-g${n}`},
      el('div',{class:'np-head'},el('h3',{id:`np-g${n}`},label),n===0?help(email?'Alert: on this device’s lock screen and in its notification list. Email: to your work address. The inbox keeps everything.'
        :'Alert: on this device’s lock screen and in its notification list. The inbox keeps everything.'):null),
      el('ul',{class:'np-list'},...list.map(row)))),
    el('section',{'aria-labelledby':'np-lock'},el('div',{class:'np-head'},el('h3',{id:'np-lock'},'On the lock screen'),
      help(`What an alert shows before the device is unlocked. Your department allows up to ${DETAILS[cap].label}; never names, clinics or reasons.`)),levels));
}

// ---------------------------------------------------------------- P5 · Configuration › Notifications
/** A sample alert at each level, as the lock screen shows it (illustrative: tomorrow 13:00–16:00). */
function sample(value:Detail){
  const day=new Intl.DateTimeFormat('en-GB',{weekday:'short',day:'numeric',month:'short'}).format(new Date(Date.now()+864e5));
  const [title,line]=value==='generic'?[brand().short_name,'You have a rota update']:value==='event'?['Duty changed',`Open ${brand().short_name} to see it`]:['Duty changed',`${day} · 13:00–16:00`];
  return el('div',{class:'mini-note','aria-hidden':'true'},brandEmblem(),el('b',{},title,el('small',{},'now')),el('span',{},line));
}

/** Left-side footer status for Configuration › Notifications: how many notification events are on. */
export function notificationsFooterText(
  pushEnabled:boolean,
  events:Record<string,{alert:string;email:boolean}>,
  emailConfigured:boolean,
):string{
  const list=Object.values(events);
  const enabled=list.filter(e=>e.alert!=='off'||(emailConfigured&&e.email)).length;
  const count=list.length?`${enabled} of ${list.length} on`:'0 on';
  return pushEnabled?count:`Alerts off · ${count}`;
}

export async function notificationPolicyPage(target:HTMLElement,departmentId:string,setLeave:(dirty:(()=>boolean)|null)=>void){
  let s=await pushStatus(true);
  if(!s){target.append(sectionHead(kindLabel('notifications'),''),note('Alerts on phones and computers need a newer server.','info'),footerStatus(el('span',{class:'muted'},'Alerts unavailable')));return;}
  const conflict=el('div',{}),footText=el('span',{class:'muted'}),foot=footerStatus(footText);
  const draw=(st:PushStatus)=>{
    setLeave(null);
    conflict.replaceChildren();
    const pol=st.policy,email=st.email_configured,revision=st.policy_revision,ids=Object.keys(pol.events);
    const stale=watchChangedWhileEditing({slot:conflict,what:'notification settings',scopes:['settings'],
      reload:async()=>{setLeave(null);forgetPushStatus();s=(await pushStatus(true))||s;if(alive(target)&&s)draw(s);},
      check:async()=>(await background<PushStatus>('/api/me/push')).policy_revision!==revision});
    const alertOf=(id:string)=>!on(pol.events[id].push)?'off':pol.event_defaults[id]?.urgency==='high'?'urgent':'on';
    const draft={push_enabled:pol.push_enabled,detail:pol.lock_screen_detail,
      events:Object.fromEntries(ids.map(id=>[id,{alert:alertOf(id),email:pol.events[id].email==='on'}]))};
    const save=button('Save…',()=>review(),'primary',{disabled:true,why:TERMS.nothingChanged});
    const paintFooter=()=>{footText.textContent=notificationsFooterText(draft.push_enabled,draft.events,email);};
    const changed=()=>{sayChanges(save,changes().map(([label,was,now])=>({label,was,now})));paintFooter();};
    const onOff=el('input',{type:'checkbox',class:'switch',role:'switch',checked:draft.push_enabled,'aria-labelledby':'dn-switch'});
    onOff.addEventListener('change',()=>{draft.push_enabled=onOff.checked;if(!missing)ready.lastChild!.textContent=readyWord();changed();});
    // What is missing stays visible: it changes whether anything is sent.
    const missing=!st.public_key?'the server has no sender key yet':st.system_enabled===false||st.readiness==='disabled_by_system'?'alerts are off for this server':st.readiness==='not_configured'?'the server is not set up to send':'';
    // SX-E2: ready beside a switch that is off reads as "ready to turn on", never as on.
    const readyWord=()=>draft.push_enabled?'Ready':'Ready to turn on';
    const ready=missing?badge(`Not ready · ${missing}`,'warn','',{icon:'alert'}):badge(readyWord(),'ok');
    const head=el('section',{class:'panel dn-switch'},el('label',{id:'dn-switch',class:'dn-switch-label'},SETTINGS.notifications.push_enabled.label),onOff,el('span',{class:'grow'}),ready);
    const bounds=pol.duty_reminder_range;
    const rangeField=(label:string,value:number)=>field(label,'number',value,{
      min:DUTY_REMINDER_LIMITS.minimum,max:DUTY_REMINDER_LIMITS.maximum,step:1,required:true});
    const low=bounds&&rangeField(SETTINGS.notifications.reminder_minimum.label,bounds.minimum);
    const high=bounds&&rangeField(SETTINGS.notifications.reminder_maximum.label,bounds.maximum);
    const range=()=>low&&high?{minimum:Number(low.input.value),maximum:Number(high.input.value)}:undefined;
    if(low&&high){
      const check=inlineCheck(high,()=>Number(low.input.value)>Number(high.input.value)?'Enter at least the minimum minutes.':'');
      low.input.addEventListener('input',()=>{check();changed();});
      high.input.addEventListener('input',changed);
    }
    const rows=ids.map(id=>{
      const ev=pol.events[id],d=draft.events[id];
      // D28: a required event's alert cannot be turned off; it may still be urgent.
      const alerts=ALERTS.filter(a=>!ev.mandatory||a.value!=='off'),alert=select(`Alert for ${ev.label}`,alerts,(alerts.find(a=>a.value===d.alert)||alerts[0]).value).input;
      alert.setAttribute('aria-label',`Alert for ${ev.label}`);
      alert.addEventListener('change',()=>{d.alert=alert.value;changed();});
      const mail=el('input',{type:'checkbox',class:'switch',role:'switch',checked:d.email,'aria-label':`Email for ${ev.label}`});
      mail.addEventListener('change',()=>{d.email=mail.checked;changed();});
      return [el('span',{class:'dn-event'},ev.label),el('span',{class:'who'},ev.audience),ev.mandatory?el('span',{class:'dn-alert'},alert,lock('Required')):alert,...(email?[mail]:[])];});
    const cards=el('div',{class:'lvl-cards',role:'radiogroup','aria-labelledby':'dn-lock'},...DETAILS.map(x=>{
      const radio=el('input',{type:'radio',name:'dn-detail',value:x.value,checked:draft.detail===x.value});
      const card=el('label',{class:'lvl-card'+(draft.detail===x.value?' on':'')},el('span',{class:'lvl-head'},radio,x.label),sample(x.value));
      radio.addEventListener('change',()=>{draft.detail=x.value;cards.querySelectorAll('.lvl-card').forEach(c=>c.classList.toggle('on',c===card));changed();});
      return card;}));
    const word=(v:boolean)=>v?'On':'Off',alertWord=(v:string)=>ALERTS.find(a=>a.value===v)!.label;
    function changes():[string,string,string][]{
      const out:[string,string,string][]=[];
      if(draft.push_enabled!==pol.push_enabled)out.push(['Alerts on phones and computers',word(pol.push_enabled),word(draft.push_enabled)]);
      for(const id of ids){const label=pol.events[id].label,d=draft.events[id];
        if(d.alert!==alertOf(id))out.push([`${label} · Alert`,alertWord(alertOf(id)),alertWord(d.alert)]);
        if(d.email!==(pol.events[id].email==='on'))out.push([`${label} · Email`,word(!d.email),word(d.email)]);}
      const next=range();
      if(bounds&&next&&(bounds.minimum!==next.minimum||bounds.maximum!==next.maximum))
        out.push(['Duty reminder (minutes)',`${bounds.minimum}–${bounds.maximum}`,`${next.minimum}–${next.maximum}`]);
      if(draft.detail!==pol.lock_screen_detail)out.push(['On the lock screen',DETAILS[level(pol.lock_screen_detail)].label,DETAILS[level(draft.detail)].label]);
      return out;}
    function review(){
      if(low&&high&&(!low.input.reportValidity()||!high.input.reportValidity()))return;
      const list=settingDiff(changes().map(([label,was,now])=>({label,was,now})));
      const defaults=Object.fromEntries(ids.map(id=>{const d=draft.events[id];
        return [id,{...pol.event_defaults[id],push:d.alert==='off'?'off':'on',email:email?(d.email?'on':'off'):(pol.event_defaults[id]?.email||'inherit'),
          urgency:d.alert==='urgent'?'high':'normal'}];}));
      confirmAction('Save notifications','Applies to the next alert sent.',async reason=>{
        try{await command('notification.policy.update',{department_id:departmentId,push_enabled:draft.push_enabled,lock_screen_detail:draft.detail,
          duty_reminder_range:range(),event_defaults:defaults,...(pol.retry?{retry:pol.retry}:{}),...(pol.delivery?{delivery:pol.delivery}:{}),reason},undefined,revision);}
        catch(e){if(stale.refused(e))return;throw e;}
        notify('Notifications saved.');s=(await pushStatus(true))||st;draw(s);},'Save',list);}  // said first: its message carries the Undo
    // SW3-D-07: the shared history, with Restore (the server's undo to any version, saved as a new one).
    const history=withIcon(formButton('History',()=>policyHistory(revision,(v,close)=>confirmAction(`Restore version ${v.revision}`,'Its settings come back as a new version.',async reason=>{
      try{await command('notification.policy.undo',{department_id:departmentId,version_id:v.id,reason},undefined,revision);}catch(e){if(stale.refused(e)){close();return;}throw e;}
      close();s=(await pushStatus(true))||st;draw(s);notify('Earlier notifications restored.');},'Restore')),'ghost'),'history');
    const undo=revision>1?withIcon(formButton('Undo last change',()=>confirmAction('Undo the last notifications change','The settings before it come back.',async reason=>{
      const {versions}=await get<{versions:{id:string;previous_id:string|null}[]}>('/api/admin/notifications/policy/history?limit=1&offset=0');
      const before=versions[0]?.previous_id;
      if(!before){notify('There is no earlier version to go back to.','info');return;}
      try{await command('notification.policy.undo',{department_id:departmentId,version_id:before,reason},undefined,revision);}catch(e){if(stale.refused(e))return;throw e;}
      s=(await pushStatus(true))||st;draw(s);notify('Last notifications change undone.');},'Undo'),'ghost'),'undo'):null;
    paintFooter();
    const keepFoot=!foot.parentElement||foot.parentElement===target;
    target.replaceChildren(sectionHead(kindLabel('notifications'),'',history,undo),
      revision>1?el('p',{class:'dn-ver'},`Version ${revision}`):'',conflict,head,
      low&&high?el('section',{class:'panel dn-panel'},el('h3',{},'Duty reminder times'),
        el('p',{class:'muted'},'Staff choose one reminder for their own published duties. Times outside this range are paused.'),
        el('div',{class:'form-grid'},low.wrap,high.wrap)):'',
      el('section',{class:'panel dn-panel'},el('div',{class:'np-head'},el('h3',{},'Events'),help('Who hears it follows who an event involves and who may act on it; this page can narrow it, never widen it. Urgent sends at once with a short lifetime; it does not break through Focus or Do Not Disturb.')),
        table(['Event','Who hears it','Alert',...(email?['Email']:[])],rows,'No events.')),
      el('section',{class:'panel dn-panel'},el('div',{class:'np-head'},el('h3',{id:'dn-lock'},SETTINGS.notifications.lock_screen_detail.label),help('The most an alert may show before the device is unlocked. People may choose less. No level shows a colleague’s name, a clinic note, a reason or patient data.')),cards),
      saveBar(save,()=>draw(st)),
      ...(keepFoot?[foot]:[]));
    const eventsTable=target.querySelector('table');
    if(eventsTable){
      eventsTable.classList.add('dn-table');
      const cols:[string,string][]=[['event','Event'],['who','Who hears it'],['alert','Alert'],...(email?[['email','Email'] as [string,string]]:[])];
      eventsTable.querySelectorAll('tbody tr').forEach(tr=>tr.querySelectorAll('td').forEach((td,i)=>{const c=cols[i];if(c){td.dataset.col=c[0];td.dataset.label=c[1];}}));
    }
    setLeave(()=>!save.disabled);
  };
  draw(s);
}

// ---------------------------------------------------------------- System › Delivery (installation operator)
/** Said wherever alerts can look on while the server's push delivery is off: nothing reaches a phone or computer, an
 *  open tab's desktop alerts included (the pulse's `push_enabled` is off), and the inbox still keeps everything. */
export const SYSTEM_PUSH_OFF='Push delivery is off for this server, so no alerts reach phones or computers, desktop alerts in an open tab included. Updates still reach the inbox.';
const INSTALLATION_WIDE='Applies to every department on this server at once.';
type SystemSettings={enabled:boolean;calendar_feeds_enabled:boolean;[k:string]:unknown};
type SystemRead={settings:SystemSettings;revision:number};
type SystemVersion={revision:number;definition:SystemSettings};
// A version saved before the calendar pause existed served calendar feeds.
const feedsOn=(v:SystemSettings)=>v.calendar_feeds_enabled!==false;
const onOff=(v:boolean)=>v?'On':'Off';
/** The two switches only: Save and Undo change nothing else (transport limits keep their current values). */
const switches=(v:SystemSettings)=>({enabled:v.enabled,calendar_feeds_enabled:feedsOn(v)});
const sameSwitches=(a:SystemSettings,b:SystemSettings)=>a.enabled===b.enabled&&feedsOn(a)===feedsOn(b);
/** What a write does, shown before both Save and Undo: each changed switch, who it reaches and what follows from it. */
function impact(from:SystemSettings,to:SystemSettings){
  const rows:[string,boolean,boolean][]=[['System push delivery',from.enabled,to.enabled],['Pause calendar feeds',!feedsOn(from),!feedsOn(to)]];
  const effects=[
    from.enabled!==to.enabled?to.enabled?'Alerts can reach phones and computers again in departments that have turned them on.':SYSTEM_PUSH_OFF:'',
    feedsOn(from)!==feedsOn(to)?feedsOn(to)?'Subscribed calendars get updates again.':'Subscribed calendars stop getting updates until feeds resume; links are kept.':''];
  return el('div',{},el('ul',{class:'dn-diff'},...rows.filter(([,was,now])=>was!==now).map(([what,was,now])=>el('li',{},`${what}: `,el('del',{},onOff(was)),' → ',el('ins',{},onOff(now))))),
    note(INSTALLATION_WIDE,'warning'),...effects.filter(Boolean).map(text=>note(text,'info')));
}
/** The server-wide switches (the installation operator only: the System tab's capability and the server's checks on
 *  GET /api/operator/pwa, its history and `pwa.system.update`): push delivery for every department and the calendar
 *  feed pause. A save sends the stored settings with only the switches changed, at the read revision; the command's
 *  reply is the new state. Undo puts back the switches of the version before the latest, and only when that change
 *  touched them. On a phone (desktop-only operator editing; the page shows the desktop notice first) the switches are
 *  read-only, also when the window narrows while it is open. */
export async function systemDeliveryPage(target:HTMLElement,setLeave:(dirty:(()=>boolean)|null)=>void){
  const conflict=el('div',{}),body=el('section',{class:'panel dn-panel dn-system','aria-labelledby':'dn-system'});
  target.append(sectionHead('Delivery',''),el('div',{class:'settings-form'},conflict,body));
  /** The stored settings, their revision and the version before them (null: none, or the history moved on). */
  let state:SystemRead&{previous:SystemSettings|null};
  const read=async()=>{
    const [now,{versions}]=await Promise.all([get<SystemRead>('/api/operator/pwa',{fresh:true}),
      get<{versions:SystemVersion[]}>('/api/operator/pwa/history?limit=2&offset=0',{fresh:true})]);
    state={...now,previous:versions[0]?.revision===now.revision?versions[1]?.definition??null:null};
  };
  await read();
  let draft={enabled:state!.settings.enabled,paused:!feedsOn(state!.settings)};
  // Narrowing to a phone mid-edit keeps the unsaved switches but offers no editing there.
  const onWidth=()=>{if(!alive(body)){phoneQuery.removeEventListener('change',onWidth);return;}draw(false);};
  phoneQuery.addEventListener('change',onWidth);
  function draw(fresh=true){
    const {settings,revision,previous}=state;
    if(fresh)draft={enabled:settings.enabled,paused:!feedsOn(settings)};
    setLeave(null);conflict.replaceChildren();
    const phone=phoneQuery.matches;
    const stale=watchChangedWhileEditing({slot:conflict,what:'delivery settings',scopes:['settings'],
      reload:async()=>{await read();if(alive(body))draw();},
      check:async()=>(await background<SystemRead>('/api/operator/pwa')).revision!==revision});
    const next=():SystemSettings=>({...settings,enabled:draft.enabled,calendar_feeds_enabled:!draft.paused});
    const dirty=()=>!sameSwitches(settings,next());
    const store=async(to:SystemSettings,reason:string)=>{
      let reply:{settings:SystemSettings;revision:number};
      try{reply=await command('pwa.system.update',{...settings,...switches(to),reason},undefined,revision);}
      catch(e){if(stale.refused(e))return false;throw e;}
      // The command's reply is the saved state: no second read, so a slow or failed read never reports a failed save.
      state={settings:reply.settings,revision:reply.revision,previous:settings};
      forgetPushStatus();  // Account › Notifications reads the new readiness next time it opens.
      if(alive(body))draw();
      return true;};
    const save=formButton('Save…',()=>confirmAction('Save delivery settings','Check what changes before saving.',async reason=>{
      if(await store(next(),reason))notify('Delivery settings saved.');},'Save',impact(settings,next()),false,true),
      'primary small',{disabled:!dirty(),why:TERMS.nothingChanged});
    const toggle=(id:string,label:string,hint:string,key:'enabled'|'paused')=>{
      const input=el('input',{type:'checkbox',class:'switch',role:'switch',checked:draft[key],disabled:phone,'aria-labelledby':id});
      input.addEventListener('change',()=>{draft[key]=input.checked;save.disabled=!dirty();});
      return el('li',{},el('span',{class:'np-t'},el('span',{id},label),el('small',{},hint)),input);};
    // Undo is offered only when the latest change moved a switch: undoing anything else would change nothing here.
    const undoable=previous&&!sameSwitches(previous,settings)?previous:null;
    const undo=withIcon(formButton('Undo last change',()=>confirmAction('Undo the last delivery change','The switches before it come back.',async reason=>{
      if(await store(undoable!,reason))notify('Last delivery change undone.');},'Undo',impact(settings,{...settings,...switches(undoable!)}),false,true),
      'ghost small',{disabled:!undoable,why:previous?'The last change didn’t move these switches.':'There is no earlier change to undo.'}),'undo');
    body.replaceChildren(el('div',{class:'np-head'},el('h3',{id:'dn-system'},'System delivery'),
        help('Each change is saved with its reason in the history.')),
      // Said on the page itself: the page header moves into the top bar.
      el('p',{class:'muted'},INSTALLATION_WIDE),
      el('ul',{class:'np-list'},
        toggle('dn-push','System push delivery','Alerts to phones and computers for every department. Default off.','enabled'),
        toggle('dn-feeds','Pause calendar feeds','Subscribed calendars get no updates while paused; links are kept. Default off.','paused')),
      // What is saved, not the unsaved draft, decides whether anything is sent.
      settings.enabled?'':note(SYSTEM_PUSH_OFF,'info'),
      phone?note('Change these on a desktop.','info'):el('div',{class:'actions'},undo,save));
    setLeave(dirty);
  }
  draw();
}

type PolicyVersion={id:string;revision:number;created_at:string;reason:string;actor_id:string;definition:{push_enabled?:boolean;lock_screen_detail?:string}};
function policyHistory(current:number,restore:(v:PolicyVersion,close:()=>void)=>void){
  historyDialog('Notifications history','Settings',async offset=>{
    const {versions}=await get<{versions:PolicyVersion[]}>(`/api/admin/notifications/policy/history?limit=100&offset=${offset}`);
    return {more:versions.length===100,versions:versions.map(v=>({version:v.revision,saved:formatDate(v.created_at),actor_id:v.actor_id,reason:v.reason,
      value:`${v.definition.push_enabled===false?'Alerts off':'Alerts on'}${v.definition.lock_screen_detail?' · lock screen: '+v.definition.lock_screen_detail.replaceAll('_',' '):''}`,
      restore:v.revision!==current?(close:()=>void)=>restore(v,close):undefined}))};});
}
