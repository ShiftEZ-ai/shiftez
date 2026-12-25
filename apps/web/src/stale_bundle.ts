/** maintenance: a tab left open across a deploy keeps running its old bundle, and its pages can fail against the new server.
 *  This bundle's identity is its asset directory, the same name the server's pulse sends as `build`. */
import {ApiError,unexpectedError,openSaveNow,failedSaves,failureStands,OWN_BUILD} from './api.js';
import {SLOW_AFTER} from './loading.js';
import {stored,store} from './storage_names.js';

export {OWN_BUILD};
// Under each storage name in use (storage_names.ts): during a prefix transition the guard holds across a rollback too.
const KEY='stale-reload';
const marker=()=>stored(sessionStorage,KEY);
const mark=(build:string)=>store(sessionStorage,KEY,build);

/** What a page that failed to draw does. If the server has a newer bundle than this one, reload once onto it, or, with
 *  something unsaved on screen, offer "Reload to update". Otherwise (no newer bundle seen, or this tab already
 *  reloaded for that bundle) it fails as usual. */
export function staleChoice(o:{own:string;seen:string;failed:boolean;dirty:boolean;reloadedFor:string}):'reload'|'ask'|'none'{
  if(!o.failed||!o.own||!o.seen||o.seen===o.own||o.reloadedFor===o.seen)return 'none';
  return o.dirty?'ask':'reload';
}
/** The bundle this tab last reloaded for (sessionStorage: this tab only), the loop guard. */
export function reloadedFor(){try{return (marker()??'').split(' ')[0];}catch{return '';}}
/** Reloads onto `build`, recording it first. It reloads only when the guard reads back as recorded (a write refused
 *  after one name took it still guards), so it reloads once for a bundle; without storage it never reloads (false). */
export function reloadFor(build:string){
  try{try{mark(build);}catch{/* partly written, perhaps: the readback decides */}if(marker()!==build)return false;}catch{return false;}
  location.reload();return true;
}
/** Once, after the reload landed on the bundle it was for: "Updated to the latest version" (said when recorded). */
export function justUpdated(){
  try{
    if(!OWN_BUILD||marker()!==OWN_BUILD)return false;
    try{mark(OWN_BUILD+' said');}catch{/* partly written, perhaps: the readback decides */}
    return marker()===OWN_BUILD+' said';
  }catch{return false;}
}

/** The bundle the server serves now, as the latest pulse said (app.ts noticeNewVersion). */
export let serverBuild='';
export const noticeServerBuild=(build:string)=>{serverBuild=build;};
/** app.ts: whether anything unsaved is open (the dirty-close guard), how to offer the update (the update bar) and how to
 *  say that a reload waits for a save (true), or no longer does. */
let hooks={unsaved:()=>false,ask:()=>{},waiting:(_:boolean)=>{}};
export const staleHooks=(h:typeof hooks)=>{hooks=h;};
/** A save that a reload waited for did not end well: this page says why, so it no longer reloads by itself, unless that
 *  save turns out to be saved after all. */
let failedSince=Infinity;
const saveFailed=()=>failureStands(failedSince);
/** Before a reload: resolves once no own save is open (openSaveNow), since a reload would drop it. Past SLOW_AFTER the page
 *  says what it waits for. It never gives up: every save ends by itself, at the latest as not confirmed. True when every
 *  one was saved; false when one was not: the page stays then, since a reload would take the reason away. */
export function afterSaves():Promise<boolean>{
  if(!openSaveNow())return Promise.resolve(true);
  return new Promise(done=>{let said=false;const failed=failedSaves();
    const timer=setTimeout(()=>{said=true;hooks.waiting(true);},SLOW_AFTER),ends=['rota-saved','rota-save-settled','rota-save-failed','rota-save-outlived','rota-receipt-answered'];
    const look=()=>{if(openSaveNow())return;clearTimeout(timer);for(const t of ends)window.removeEventListener(t,look);if(said)hooks.waiting(false);
      const well=!failureStands(failed);if(!well)failedSince=Math.min(failedSince,failed);done(well);};
    for(const t of ends)window.addEventListener(t,look);});
}
/** A file of this page is gone from the server with its release (lazy_part.ts): the update bar asks for the reload at once. */
export const offerUpdate=(build:string)=>{noticeServerBuild(build);hooks.ask();};
let reloadWaits=false;
/** The one step after any failure: a page that didn't load, an error message or notice, an uncaught error. A newer
 *  bundle is known: reload onto it once, or with something unsaved open, show the update bar instead ('ask'). With an own
 *  save still open too, until that has ended; then this is decided again (one that was not saved keeps the bar).
 *  'none' also when the reload could not be guarded (no storage). */
export function updateAfter(failed:boolean):'reload'|'ask'|'none'{
  const c=staleChoice({own:OWN_BUILD,seen:serverBuild,failed,dirty:saveFailed()||hooks.unsaved(),reloadedFor:reloadedFor()});
  if(c==='reload'&&(reloadWaits||openSaveNow())){hooks.ask();
    if(!reloadWaits){reloadWaits=true;void afterSaves().then(()=>{reloadWaits=false;updateAfter(true);});}
    return 'ask';}
  if(c==='ask')hooks.ask();
  return c==='reload'&&!reloadFor(serverBuild)?'none':c;
}
/** An error message or notice, or an uncaught error: only a bug or a server fault (unexpectedError) is the old
 *  bundle's, never a lost connection or a refusal the person can act on. */
export const staleFault=(e:unknown)=>updateAfter(unexpectedError(e)&&!(e instanceof ApiError&&e.status===0));
if(typeof window!=='undefined'){
  window.addEventListener('error',e=>void staleFault(e.error));
  window.addEventListener('unhandledrejection',e=>void staleFault(e.reason));
}
