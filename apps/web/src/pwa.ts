/** The installable app and its alerts.
 *  Installing and allowing alerts are always the person's own taps: nothing here installs, subscribes or asks the
 *  system question on page load. What this device can do is measured here (capability detection, never the user agent
 *  sent to the server); whether the department sends alerts comes from the server. Every push call lives in this file.
 *  Request and command shapes come from the generated contracts (generated.ts). */
import {el,button,iconButton,icon,notify,showDialog,brandEmblem,type Child} from './dom.js';
import {get,command,ApiError,onSessionReset,sessionChanged,sessionKey,SESSION_CHANGED_MESSAGE} from './api.js';
import {brand} from './brand.js';
import {setBadge} from './badge.js';
import {PWA_DETAIL_LEVELS,type PwaEventChannels,type PwaInstallationSummary,type PwaStatus,type DutyReminderRange} from './generated.js';

// ---- Device-local memory: offers dismissed with Not now (D31: never repeated) and this device's installation hint.
const DISMISSED='rota.offer.dismissed',HINT='rota.push.hint',BOUND='rota.push.bound',KEY='rota.push.key';
const CHANGE='rota.push.change';
const stored=(key:string)=>{try{return localStorage.getItem(key)||'';}catch{return '';}};
const store=(key:string,value:string|null)=>{try{if(value===null)localStorage.removeItem(key);else localStorage.setItem(key,value);}catch{/* not kept: asked again */}};
const dismissed=(offer:'install'|'alerts')=>stored(DISMISSED).split(' ').includes(offer);
const dismiss=(offer:'install'|'alerts')=>store(DISMISSED,[...new Set([...stored(DISMISSED).split(' ').filter(Boolean),offer])].join(' '));
/** A random name for this browser profile or Home Screen copy (BACKEND-DESIGN §5: not a device fingerprint). */
const hint=()=>{let h=stored(HINT);if(!h){h=crypto.randomUUID();store(HINT,h);}return h;};

// ---- Platform: what this browser is and can do.
const hasNavigator=typeof navigator!=='undefined';
const ua=hasNavigator?navigator.userAgent:'';
export const ios=/iPhone|iPad|iPod/.test(ua)||(hasNavigator&&navigator.platform==='MacIntel'&&navigator.maxTouchPoints>1);
export const android=/Android/.test(ua);
export const standalone=()=>typeof window!=='undefined'&&window.matchMedia('(display-mode: standalone)').matches||
  hasNavigator&&(navigator as {standalone?:boolean}).standalone===true;
/** iOS browsers all carry Safari's token; other apps' web views (Outlook, Teams, WhatsApp) do not. */
const inAppBrowser=()=>ios&&!/Safari\//.test(ua);
const iosChromeOrEdge=()=>/CriOS|EdgiOS/.test(ua);
const browserName=()=>/EdgA?\//.test(ua)||/EdgiOS/.test(ua)?'Edge':/SamsungBrowser/.test(ua)?'Samsung Internet':/Firefox|FxiOS/.test(ua)?'Firefox':/Chrome|CriOS/.test(ua)?'Chrome':/Safari/.test(ua)?'Safari':'';
const deviceName=()=>/iPad/.test(ua)||ios&&!/iPhone|iPod/.test(ua)?'iPad':ios?'iPhone':android?'Android phone':/Mac/.test(ua)?'Mac':/Windows/.test(ua)?'Windows computer':'computer';
/** "This iPhone" · "Home Screen app" / "This computer · Chrome". */
export const thisDevice=()=>({title:`This ${ios||android?deviceName():'computer'}`+(standalone()?'':browserName()?` · ${browserName()}`:''),
  label:`${deviceName()} · ${standalone()?(ios?'Home Screen app':'Installed app'):browserName()||'Browser'}`,mobile:ios||android});
/** Web Push can work here. A normal iPhone browser tab never counts, whatever its version (BACKEND-DESIGN §2). */
export const pushCapable=()=>hasNavigator&&typeof window!=='undefined'&&'serviceWorker' in navigator&&'PushManager' in window&&
  'Notification' in window&&!(ios&&!standalone())&&!workerFailed;

// ---- Install (P1, P2). The browser's own install dialog is kept for the person's tap.
interface InstallPrompt extends Event {prompt():Promise<void>;userChoice:Promise<{outcome:'accepted'|'dismissed'}>}
let deferred:InstallPrompt|null=null;
let workerRegistration:Promise<ServiceWorkerRegistration|null>|null=null,workerFailed=false;
const listeners=new Set<()=>void|boolean>();
const changed=()=>listeners.forEach(f=>{if(f()===false)listeners.delete(f);});
/** Redraw when install becomes possible or done (the browser says so at any time). */
export const onInstallChange=(run:()=>void|boolean)=>{listeners.add(run);return ()=>listeners.delete(run);};
if(typeof window!=='undefined'){
  window.addEventListener('beforeinstallprompt',e=>{e.preventDefault();deferred=e as InstallPrompt;changed();});
  window.addEventListener('appinstalled',()=>{deferred=null;changed();});
}
/** How this browser installs: its own dialog, the iPhone guide, or "open in Safari" from another app's browser. */
export const installWay=():'prompt'|'ios'|'in-app'|null=>workerFailed||standalone()?null:deferred?'prompt':inAppBrowser()?'in-app':ios?'ios':null;
export async function install(){
  const way=installWay();
  if(way==='prompt'&&deferred){const prompt=deferred;await prompt.prompt();const {outcome}=await prompt.userChoice;deferred=null;if(outcome==='accepted')dismiss('install');changed();return;}
  if(way==='ios'||way==='in-app')installGuide(way);
}
/** P2: points at the browser's own controls (Apple offers websites no install button). The Share sheet's words were
 *  checked for iOS 26 (pwa/RESEARCH.md); recheck on a real iPhone before release. */
function installGuide(way:'ios'|'in-app'){
  const name=brand().short_name;
  const chip=(text:string,glyph?:Child)=>el('span',{class:'glyph'},glyph||null,text);
  const steps=(chrome:boolean)=>el('ol',{class:'install-steps'},...(chrome
    ?[['Tap ',chip('Share',icon('upload')),' in the address bar'],['Tap ',chip('Add to Home Screen',icon('plus'))],['Tap ',chip('Add')]]
    :[['Tap ',chip('•••'),' below'],['Tap ',chip('Share',icon('upload'))],['Tap View More, then ',chip('Add to Home Screen',icon('plus'))],['Tap ',chip('Add')]])
    .map((parts,i)=>el('li',{},el('span',{class:'n','aria-hidden':'true'},String(i+1)),el('span',{class:'g-t'},...parts))));
  showDialog(way==='in-app'?'Open in Safari to add the app':`Add ${name} to your Home Screen`,'',(body,close)=>{
    body.closest('dialog')!.classList.add('install-guide');
    body.closest('dialog')!.querySelector('.dialog-head')!.prepend(brandEmblem());
    if(way==='in-app'){
      body.append(el('p',{},'This browser can’t add apps to the Home Screen.'),el('div',{class:'actions'},
        button('Copy link',async()=>{try{await navigator.clipboard.writeText(location.origin+'/');notify('Link copied. Paste it in Safari.');}catch{notify('Copying is blocked here. Open '+location.origin+' in Safari.','info');}},'primary small')));
      return;}
    let chrome=iosChromeOrEdge();
    const list=el('div',{},steps(chrome));
    const other=button(chrome?'Using Safari?':'Using Chrome or Edge?',()=>{chrome=!chrome;list.replaceChildren(steps(chrome));other.textContent=chrome?'Using Safari?':'Using Chrome or Edge?';},'',{class:'link-button'});
    body.append(list,el('div',{class:'install-foot'},other,button('Done',close,'secondary small')));
  });
}

// ---- Push status from the server and this device's subscription.
export type Detail=typeof PWA_DETAIL_LEVELS[number];
export type Switch=NonNullable<PwaEventChannels['push']>;
export type Channels=PwaEventChannels;
export type Installation=PwaInstallationSummary;
export interface PrefEvent {id:string;label:string;audience:string;roles:string[];required:boolean;channels:Channels}
export interface Prefs {paused_duty_reminder_minutes?:number|null;duty_reminder_minutes?:number|null;duty_reminder_range?:DutyReminderRange;revision:number;events:PrefEvent[];event_channels:Record<string,Channels>;detail:Detail|null;
  detail_cap:Detail;email_configured:boolean}
export interface PolicyEvent {id:string;label:string;audience:string;mandatory:boolean;push:Switch;email:Switch}
export interface Policy {duty_reminder_range?:DutyReminderRange;push_enabled:boolean;lock_screen_detail:Detail;event_defaults:Record<string,Channels>;
  retry?:Record<string,number>;delivery?:Record<string,number>;revision:number;events:Record<string,PolicyEvent>}
/** GET /api/me/push (PwaStatus): readiness, the public subscribing key, own installations, the department policy and
 *  this person's effective preferences (the two maps the generated type leaves open, typed here as the contract says). */
export type PushStatus=Omit<PwaStatus,'policy'|'preferences'|'installations'|'system_enabled'>&{policy:Policy;preferences:Prefs;installations:Installation[];
  /** The server-wide push switch. An older server's reply has none: unknown, never read as off. */
  system_enabled?:boolean};
let status:Promise<PushStatus|null>|null=null;
/** null: this server has no push yet (an older backend): the browser-tab alerts stay as they were. */
export const pushStatus=(fresh=false)=>{if(fresh||!status)status=get<PushStatus>('/api/me/push').catch(e=>{status=null;if(e instanceof ApiError&&e.status===404)return null;throw e;});return status;};
export const forgetPushStatus=()=>{status=null;};
export const pushInstallationPage=(offset:number)=>get<Pick<PushStatus,'installations'|'has_more'>>(`/api/me/push?offset=${offset}`);
const unavailable='Couldn’t set up alerts or Add to Home Screen in this browser. Reload to try again.';
const registration=async()=>{
  if(!await workerRegistration)throw new Error(unavailable);
  return navigator.serviceWorker.ready;
};
/** This device's own installation: the one the server gave this device when alerts were turned on here. */
export const isThisInstallation=(i:Installation)=>i.id===stored(BOUND);
async function mine(s:PushStatus){
  const bound=stored(BOUND);
  if(!bound)return;
  let page:Pick<PushStatus,'installations'|'has_more'>=s,offset=0;
  for(;;){
    const own=page.installations.find(i=>i.id===bound);
    if(own||!page.has_more)return own;
    offset+=page.installations.length;
    page=await pushInstallationPage(offset);
  }
}
const keyBytes=(base64url:string)=>Uint8Array.from(atob(base64url.replace(/-/g,'+').replace(/_/g,'/')),c=>c.charCodeAt(0));
/** Alerts are on for this device: the browser allows them and the server holds this device's subscription. */
export const pushOnHere=()=>!!stored(BOUND)&&'Notification' in window&&Notification.permission==='granted';

/** What "This device" shows (P3, P4). */
export type DeviceState='unsupported'|'unavailable'|'unavailable-on'|'needs-install'|'blocked'|'off'|'on'|'repair'|'stopping'|'stop-pending';
const turnOnFailed='Couldn’t turn on alerts on this device.';
const turnOffFailed='Couldn’t turn off alerts on this device.';
const repairFailed='Couldn’t turn on alerts again on this device.';
const saveChangeFailed=new Error('Couldn’t save the alert change in this browser. Try again.');
// Once the server has revoked its record, only the browser step remains.
type StopPhase='off'|'off-cleanup';
let stopInMemory:StopPhase|null|undefined,turningOff=false;
function pendingStop(){
  if(stopInMemory!==undefined)return stopInMemory;
  const change=stored(CHANGE);
  return change==='off'||change==='off-cleanup'?change:null;
}
function storeStop(phase:StopPhase|null){
  store(CHANGE,phase);
  // Storage failure must never prevent the server from revoking delivery.
  stopInMemory=stored(CHANGE)===(phase||'')?undefined:phase;
}
let deviceFailure='',transition:Promise<boolean>|null=null;
export function deviceNotes(){
  const issue=turningOff?'':deviceFailure||(pendingStop()?turnOffFailed:!transition&&stored(CHANGE)==='repair'?repairFailed:'');
  return [workerFailed?unavailable:'',issue].filter(Boolean);
}
onSessionReset(()=>{deviceFailure='';stopInMemory=undefined;forgetPushStatus();});

function deviceFailed(e:unknown,session:number,reason:string){
  if(session!==sessionKey()||sessionChanged(e))return false;
  deviceFailure=e===saveChangeFailed?saveChangeFailed.message:reason;
  notify(deviceFailure,'error',undefined,e);
  return false;
}
function changeDevice(run:(current:()=>void)=>Promise<boolean>,reason:string){
  const session=sessionKey();
  const current=()=>{if(session!==sessionKey())throw new ApiError('SESSION_CHANGED',SESSION_CHANGED_MESSAGE,0);};
  const next=(transition||Promise.resolve(false)).then(async()=>{
    try{
      current();
      const result=await run(current);
      current();
      if(result)deviceFailure='';
      return result;
    }catch(e){return deviceFailed(e,session,reason);}
  });
  transition=next;
  void next.then(()=>{if(transition===next)transition=null;});
  return next;
}
function usesKey(sub:PushSubscription|null,key:Uint8Array){
  const actual=sub?.options.applicationServerKey;
  return !!actual&&actual.byteLength===key.length&&new Uint8Array(actual).every((byte,index)=>byte===key[index]);
}
function synced(own:Installation|undefined,s:PushStatus,sub:PushSubscription|null){
  return own?.state==='enabled'&&!!own.subscription_id&&own.key_id===s.key_id&&!!s.public_key&&usesKey(sub,keyBytes(s.public_key));
}
export async function deviceState(s:PushStatus|null):Promise<DeviceState>{
  if(turningOff)return 'stopping';
  if(pendingStop())return 'stop-pending';
  await workerRegistration;
  if(workerFailed)return s&&(await mine(s))?.state==='enabled'?'unavailable-on':'unavailable';
  if(ios&&!standalone())return 'needs-install';
  if(!('Notification' in window))return 'unsupported';
  if(Notification.permission==='denied')return 'blocked';
  if(!s||!pushCapable())return 'off';
  const own=await mine(s);
  if(!own||own.state==='revoked')return 'off';
  const sub=await (await registration()).pushManager.getSubscription();
  const active=Notification.permission==='granted'&&synced(own,s,sub);
  return active&&!stored(CHANGE)?'on':'repair';
}
/** Turn on (P3): called straight from the tap, so the system question is asked inside it (Apple requires that). The
 *  status, with its public key, is already loaded when the button is drawn. */
export async function turnOn(s:PushStatus){
  const session=sessionKey();
  try{
    if(!s.public_key||s.readiness!=='ready')throw new Error('Alerts aren’t ready on this server yet.');
    const permission=Notification.permission==='granted'?'granted':await Notification.requestPermission();
    if(session!==sessionKey())return false;
    if(permission!=='granted'){notify('Alerts are blocked on this device. My notifications shows how to allow them.','warning');return false;}
    return changeDevice(current=>enableOnDevice(s,current),turnOnFailed);
  }catch(e){return deviceFailed(e,session,turnOnFailed);}
}
async function unsubscribeBrowser(manager:PushManager,sub:PushSubscription|null){
  if(!sub)return;
  await sub.unsubscribe();
  if(await manager.getSubscription())throw new Error(turnOffFailed);
}
async function enableOnDevice(s:PushStatus,current:()=>void,existing?:Installation){
  const key=keyBytes(s.public_key!);
  const manager=(await registration()).pushManager;
  let sub=await manager.getSubscription();
  current();
  if(pendingStop())return false;
  if(stored(BOUND)){
    store(CHANGE,'repair');
    if(stored(CHANGE)!=='repair')throw saveChangeFailed;
  }
  // A subscription made for another sender key cannot be relabelled (RFC 8292).
  if(sub&&!usesKey(sub,key)){
    await unsubscribeBrowser(manager,sub);
    sub=null;
  }
  current();
  if(!sub){
    const created=await manager.subscribe({userVisibleOnly:true,applicationServerKey:key});
    sub=await manager.getSubscription();
    if(!sub||sub.endpoint!==created.endpoint||!usesKey(sub,key))throw new Error(turnOnFailed);
  }
  current();
  const {endpoint,keys,expirationTime}=sub.toJSON();
  const payload={endpoint,keys,
    expiration_time:expirationTime?new Date(expirationTime).toISOString():null,installation_hint:hint(),
    label:thisDevice().label,platform:deviceName(),explicit_consent:true,key_id:s.key_id};
  // An automatic repair must not undo a removal made from another device since the status read.
  type Result={installation_id:string;revision:number};
  const result=await (existing?command<Result>('push.rotate',{...payload,installation_id:existing.id,expected_revision:existing.revision})
    :command<Result>('push.subscribe',payload));
  current();
  store(BOUND,result.installation_id);forgetPushStatus();
  if(stored(BOUND)!==result.installation_id){
    try{
      await command('push.unsubscribe',{installation_id:result.installation_id,expected_revision:result.revision,
        reason:'The browser could not keep the device binding'});
      current();
      storeStop('off-cleanup');
    }finally{
      await unsubscribeBrowser(manager,sub);
    }
    current();
    storeStop(null);
    throw saveChangeFailed;
  }
  store(KEY,s.key_id||'');store(CHANGE,null);
  if(stored(CHANGE))throw saveChangeFailed;
  return true;
}
/** Revoke delivery before asking the browser to drop its subscription. */
export async function turnOff(s?:PushStatus|null){
  const session=sessionKey();
  const done=await changeDevice(async current=>{
    turningOff=true;
    changed();
    try{
      const phase=pendingStop();
      if(phase!=='off-cleanup'){
        storeStop('off');
        if(stored(BOUND)){
          const status=phase||!s?await pushStatus(true):s;
          if(!status)throw new Error(turnOffFailed);
          const own=await mine(status);
          current();
          if(own&&own.state!=='revoked')
            await command('push.unsubscribe',{installation_id:own.id,expected_revision:own.revision,reason:'Turned off on this device'});
        }
        current();
        storeStop('off-cleanup');
        forgetPushStatus();
      }
      if(!('serviceWorker' in navigator))throw new Error(unavailable);
      const manager=(await navigator.serviceWorker.getRegistration())?.pushManager;
      const sub=manager?await manager.getSubscription():null;
      current();
      if(manager)await unsubscribeBrowser(manager,sub);
      current();
      store(BOUND,null);storeStop(null);
      return true;
    }finally{turningOff=false;}
  },turnOffFailed);
  if(session===sessionKey())changed();
  return done;
}
/** Another of my devices (P4 Other devices › Remove). */
export async function removeDevice(i:Installation){
  await command('push.unsubscribe',{installation_id:i.id,expected_revision:i.revision,reason:'Removed from another device'});forgetPushStatus();}
/** Send a test (P4): says what the server knows (queued, or accepted by the push service), never "delivered". */
export async function sendTest(s:PushStatus){
  const own=await mine(s);if(!own)return;
  const r=await command<{status?:string}>('push.test',{installation_id:own.id,reason:'Test from My notifications'});
  notify(r?.status==='accepted'?'The push service accepted the test. Check this device.':'Test sent. It should show on this device shortly.');
}
/** After signing in: a subscription this person turned on before is registered again if the server lost it (a
 *  replaced browser subscription, a new sender key). Nothing is asked and nothing new is turned on. */
async function checkDevice(browserChanged=false){
  if(pendingStop()){
    if(!turningOff)await turnOff();
    return;
  }
  if(!stored(BOUND))return;
  const session=sessionKey();
  await workerRegistration;
  if(session!==sessionKey()||!pushCapable()||Notification.permission!=='granted')return;
  await changeDevice(async current=>{
    if(pendingStop()||!stored(BOUND))return false;
    const s=await pushStatus(true);if(!s)return false;
    const own=await mine(s);
    current();
    if(pendingStop())return false;
    // A revoked or missing installation stays off until the person turns it on.
    if(!own||own.state==='revoked'){store(BOUND,null);store(CHANGE,null);return true;}
    if(s.readiness!=='ready'||!s.public_key)return false;
    const sub=await (await registration()).pushManager.getSubscription();
    current();
    if(!browserChanged&&!stored(CHANGE)&&synced(own,s,sub))return true;
    return enableOnDevice(s,current,own);
  },repairFailed);
  if(session===sessionKey())changed();
}
export const reconcile=checkDevice;
/** Signing out (BACKEND-DESIGN §5): the server stops this device's alerts with the session; here the icon number and
 *  this app's shown alerts go, and the binding is forgotten (the next account turns alerts on itself). */
export async function signedOut(){
  store(BOUND,null);storeStop(null);forgetPushStatus();setBadge(0);
  const reg=await navigator.serviceWorker?.getRegistration().catch(()=>undefined);
  (await reg?.getNotifications().catch(()=>[]))?.forEach(n=>n.close());
}

// ---- Alerts in a background tab when server push is allowed and this device has no push subscription.
const TAB_ALERTS='rota.alerts';
export const tabAlertsWanted=()=>stored(TAB_ALERTS)==='on';
export const tabAlertsOn=(pushEnabled:boolean)=>pushEnabled&&tabAlertsWanted()&&!pushOnHere()&&'Notification' in window&&Notification.permission==='granted';
export async function toggleTabAlerts(){
  if(tabAlertsWanted()){store(TAB_ALERTS,'off');notify('Desktop alerts are off.');return;}
  if(!('Notification' in window)){notify('This browser cannot show desktop alerts.','warning');return;}
  const permission=Notification.permission==='default'?await Notification.requestPermission():Notification.permission;
  if(permission!=='granted'){notify('Alerts are blocked for this site in the browser settings.','warning');return;}
  store(TAB_ALERTS,'on');
  notify('Desktop alerts are on when push delivery is enabled.');
}

/** An alert's address (/n/{id}) as the notification it opens, after sign-in and access checks on the server; null when
 *  it is not one (or is gone: the caller opens the inbox). */
export async function alertNotification(url:URL):Promise<Record<string,unknown>|null|undefined>{
  const id=/^\/n\/([0-9a-f-]{36})$/i.exec(url.pathname)?.[1];
  if(!id)return undefined;
  return get<{notification:Record<string,unknown>}>(`/api/notifications/${id}/destination`).then(d=>d.notification,()=>null);
}

// ---- Worker: registration, a safe update after a deploy, and an alert's tap handed to this page.
/** `open`: what an alert's tap asked for (app.ts: through the page's own unsaved-changes guard). `newer`: the worker met the
 *  start page of a newer build while it opened the kept one. */
export function startWorker(open:(url:string)=>void,newer:(build:string)=>void){
  if(!('serviceWorker' in navigator))return;
  // The worker script always revalidates (updateViaCache none; /sw.js is no-cache too).
  const register=async()=>{
    try{return await navigator.serviceWorker.register('/sw.js',{updateViaCache:'none'});}
    catch{workerFailed=true;changed();return null;}
  };
  workerRegistration=document.readyState==='complete'?register():new Promise(resolve=>{
    window.addEventListener('load',()=>resolve(register()),{once:true});
  });
  const reconcile=()=>checkDevice(true);
  navigator.serviceWorker.addEventListener('message',e=>{
    if(e.data?.type==='fmuc-open'&&typeof e.data.url==='string')open(e.data.url);
    else if(e.data?.type==='rota-newer'&&typeof e.data.build==='string')newer(e.data.build);
    else if(e.data?.type==='fmuc-resubscribe')void reconcile();});
}
/** A new build is deployed: fetch its worker now, so Reload starts the new shell. */
export async function updateWorker(){
  const reg=await navigator.serviceWorker?.getRegistration();
  await reg?.update();
}

// ---- The Home row (P1–P3): install first, then alerts; each offered until Not now, on this device only.
/** P3's toast: alerts are on here, with a test one tap away. */
export const turnedOn=()=>notify(`Alerts are on for ${thisDevice().title.replace(/^This /,'this ')}.`,'success',
  {label:'Send a test',run:async()=>{const s=await pushStatus(true);if(s)await sendTest(s);}});
/** Asked again only in context (mockup P3 after-cant-make-it): once someone has reported they can't make a duty, a
 *  second message offers alerts for when it is covered, if this device could turn them on now. */
export async function offerAlertsAfterReport(){
  if(!pushCapable()||Notification.permission!=='default')return;
  const s=await pushStatus().catch(()=>null);
  if(s?.readiness!=='ready'||await deviceState(s)!=='off')return;
  notify('Alert when it’s covered?','info',{label:'Turn on',run:async()=>{if(await turnOn(s))turnedOn();}});
}
/** Drawn on a phone's Home only (D31: nothing on a computer's Home or on sign-in).
 *  Uses secondary actions so the dismissible offer never competes with Home's single primary action (D-041). */
export function offerRow():HTMLElement{
  const slot=el('div',{class:'offer-slot'});
  const slotRef=new WeakRef(slot);
  let generation=0;
  const row=(slotRef:WeakRef<HTMLElement>,name:string,title:string,line:string,lead:Node,action:HTMLButtonElement,offer:'install'|'alerts')=>el('section',{class:'panel app-offer','aria-label':title,'data-offer':name},
    lead,el('span',{class:'txt'},el('strong',{},title),el('small',{},line)),
    el('span',{class:'actions'},action,iconButton('Not now','close',()=>{dismiss(offer);slotRef.deref()?.replaceChildren();},{class:'bare'})));
  const draw=async(slotRef:WeakRef<HTMLElement>)=>{
    const currentGeneration=++generation;
    const current=()=>slotRef.deref();
    const currentDraw=()=>currentGeneration===generation;
    const way=installWay();
    if(way&&!dismissed('install')){
      const paint=(alerts:boolean)=>{if(!currentDraw())return;current()?.replaceChildren(row(slotRef,'install',`Get the ${brand().short_name} app`,alerts?'Icon and duty alerts':'An icon on your Home Screen',brandEmblem(),
        button(way==='prompt'?'Install':'How to add',()=>install(),'secondary small'),'install'));};
      // SX-09: alerts are promised only where the department has them ready.
      paint(false);void pushStatus().then(s=>{const target=current();if(currentDraw()&&s?.readiness==='ready'&&target?.isConnected&&target.querySelector('[data-offer=install]'))paint(true);},()=>{});return;}
    if(!currentDraw())return;
    current()?.replaceChildren();
    if(dismissed('alerts')||!pushCapable()||Notification.permission!=='default')return;
    const s=await pushStatus().catch(()=>null);
    if(!currentDraw())return;
    if(s?.readiness!=='ready'||await deviceState(s)!=='off'||!currentDraw())return;
    const target=current();
    if(!target?.isConnected)return;
    const actionGeneration=currentGeneration;
    target.replaceChildren(row(slotRef,'alerts','Turn on alerts','Duty changes, swaps and requests',el('span',{class:'offer-icon','aria-hidden':'true'},icon('bell')),
      button('Turn on',async()=>{if(await turnOn(s)){const current=slotRef.deref();if(actionGeneration===generation&&current?.isConnected){current.replaceChildren();turnedOn();}}},'secondary small'),'alerts'));
  };
  const stop=onInstallChange(()=>{const current=slotRef.deref();if(!current||!current.isConnected){stop();return false;}void draw(slotRef);});
  void draw(slotRef);
  return slot;
}
