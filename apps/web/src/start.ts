/** The page's first module: what a visitor who is signed out needs, the sign-in form, and little more. The app itself
 *  (app.ts) is a download of its own: asked for at once for anyone else, and behind the form for them. */
import {el,enhanceTooltips,readFailed,signedOutCard} from './dom.js';
import {ApiError,endEarlyReads,hasSessionCookie,request} from './api.js';
import {applyBranding,brand,bundledLogos,documentTitle,parseBranding} from './brand.js';
import {applyTheme} from './theme.js';
import {enhanceSelects} from './picker.js';
import {READ_TIMEOUT,SLOW_AFTER,skeleton,timedOutWords} from './loading.js';
import {PREAUTH_QUERY,parseConsentHash} from './agent_link.js';
import {clearOfflineDuties} from './offline_duties.js';
import {setBadge} from './badge.js';
import {SIGNED_OUT,runProviderRecoveryTab,showLogin,signInFor} from './sign_in.js';
import {lazy,warm} from './lazy.js';

const app=lazy(()=>import('./app.js'));
function signup(){
  endEarlyReads();
  let token='';
  if(location.pathname==='/verify-email'){
    document.dispatchEvent(new CustomEvent('signup-verification',{detail:(value:string)=>{token=value;}}));
  }
  void lazy(()=>import('./self_serve.js')).load().then(m=>m.publicSelfServePage(token)).catch(appFailed);
}
/** The deployment's branding, read once per page load and never waited for: sign-in and start-up draw at once with what
 *  is shown (the generated names and the logo's empty place until it answers; unread or unreadable, the bundled ones). */
const readBranding=()=>{
  // This public read still applies when boot clears the signed-out session.
  const stop=new AbortController(),timer=setTimeout(()=>stop.abort(),READ_TIMEOUT);
  const early=(globalThis as {rotaBranding?:Promise<unknown>}).rotaBranding;  // startup.ts asked first: one read, not two
  void Promise.resolve(early).then(v=>v||fetch('/api/branding',{credentials:'omit',cache:'no-store',signal:stop.signal}).then(r=>r.ok?r.json():null))
    .then(v=>{if(v)void applyBranding(parseBranding(v));else bundledLogos();},()=>bundledLogos())
    .finally(()=>clearTimeout(timer));
  setTimeout(bundledLogos,Math.max(0,SLOW_AFTER-performance.now()));  // startup.ts LOGO_WAIT
};
/** The app's code did not come: the start-up screen's own words and Reload (startup.ts, which hears this script fail). */
const noApp=()=>{document.querySelector('script[type=module]')?.dispatchEvent(new Event('error'));};
/** The start-up screen's line becomes the shared wait, said as what it waits for. */
const connecting=()=>{const wait=skeleton('boot',`Connecting to ${brand().app_name}…`);wait.classList.remove('sk-wait');
  document.querySelector('#main.boot>.sk-boot:not([data-born])')?.replaceWith(wait);};
/** The start-up screen (index.html) keeps its emblem, its name and its line, whose clock ends in "Didn’t load in 1:00."
 *  with Retry (startup.ts), until the app is here. */
const open=(failed?:unknown,come=app.load)=>come().then(m=>{connecting();return m.start(failed);},noApp);
/** The app where the start-up screen's own clock no longer runs (after a read, or behind the sign-in form): no answer
 *  ends as any read's does. */
const appInTime=()=>{
  let timer=0;const late=new Promise<never>((_,end)=>{timer=window.setTimeout(()=>end(new ApiError('READ_TIMEOUT',timedOutWords(),0)),READ_TIMEOUT);});
  return Promise.race([app.load(),late]).finally(()=>clearTimeout(timer));
};
const appFailed=(e:unknown)=>{
  const failed=readFailed('the app',e,()=>location.reload());documentTitle('');
  document.querySelector('#app')?.replaceChildren(el('main',{id:'main',class:'login-layout'},el('section',{class:'login-form-wrap'},signedOutCard(null,el('h1',{},brand().app_name),failed))));
  failed.querySelector('button')?.focus();
};
/** Signed out, the sign-in form is all there is to draw. Anything else (signed in after all, no connection) is the app's. */
async function signIn(){
  connecting();
  try{await request('/api/me');}
  catch(e){if(e instanceof ApiError&&[401,403].includes(e.status)){
    clearOfflineDuties();setBadge(0);
    signInFor({boot:card=>appInTime().then(m=>m.boot(card),appFailed),
      bootFailure:(e,retry)=>void appInTime().then(m=>m.bootFailure(e,retry),noApp),
      forgetSession:()=>{},resumeAs:async()=>{},stopResuming:()=>{},
      signOut:()=>void appInTime().then(m=>m.signOut(),appFailed),deployment:()=>null});  // nobody was signed in on this page
    await showLogin(SIGNED_OUT[e.code]||'');warm([app]);return;}
    await open(e,appInTime);return;}
  await open(undefined,appInTime);
}

// If the classic script did not run, discard the secret and fail closed.
if(location.pathname==='/verify-email'&&(location.hash||location.search))history.replaceState(null,'',location.pathname);
applyTheme();
// Every dropdown in the app opens the one searchable picker (picker.ts).
enhanceSelects();
enhanceTooltips();
readBranding();
// Start-up waits like any page (N-26): the moving line alone, then "Still loading · 0:15" after 15 s; a read that never
// answers ends (READ_TIMEOUT) in the start-up failure screen with Retry.
// Links that open their own page (an invitation, a password reset, an agent's request) are the app's, signed in or not.
const ownPage=/^\/(?:invite|reset)\//.test(location.pathname)||!!parseConsentHash(location.hash)||new URLSearchParams(location.search).has(PREAUTH_QUERY);
if(location.pathname==='/signup'||location.pathname==='/verify-email')signup();
else if(ownPage)void open();
else if(runProviderRecoveryTab())endEarlyReads();
else void (hasSessionCookie()?open():signIn());
