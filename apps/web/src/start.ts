/** The smallest first module. It decides whether the visitor is signed in, then loads either the sign-in code or app.
 *
 * Keep this file free of app helpers. A static import from here is on every signed-out critical path and esbuild places
 * anything shared with app.ts in the page's preload graph. The classic startup.js already paints the boot shell, starts
 * the public branding read and asks /api/me, so this module only observes that response before handing it to the app.
 */
import {lazy} from './boot_lazy.js';
const READ_TIMEOUT=60_000;
type EarlyReply={reply:Promise<Response>};
type Early={replies:Map<string,EarlyReply>};

const earlyMe=():Promise<Response>|null=>{
  const early=(globalThis as {rotaEarly?:Early}).rotaEarly;
  return early?.replies.get('/api/me')?.reply||null;
};
const probeMe=async():Promise<Response>=>{
  const early=earlyMe();
  if(early)return (await early).clone();
  const stop=new AbortController(),timer=setTimeout(()=>stop.abort(),READ_TIMEOUT);
  try{return await fetch('/api/me',{credentials:'same-origin',cache:'no-store',signal:stop.signal});}
  finally{clearTimeout(timer);}
};

const app=lazy(()=>import('./app.js'));
const branding=lazy(()=>import('./brand.js'));
const signInCode=lazy(()=>import('./sign_in.js'));
const connecting=()=>{
  const wait=document.querySelector<HTMLElement>('#main.boot>.sk-boot:not([data-born])');
  wait?.querySelector('.sr-only')?.replaceChildren('Connecting to the shared rota service…');
};
/** The module script failed before app.ts could install its own failure screen. startup.js hears this event. */
const noApp=()=>document.querySelector('script[type=module]')?.dispatchEvent(new Event('error'));
const openApp=(failed?:unknown)=>{
  connecting();
  void app.load().then(m=>m.start(failed),noApp);
};
const appInTime=async()=>{
  let timer=0;
  const late=new Promise<never>((_,reject)=>{timer=window.setTimeout(()=>reject(new Error('The app did not load in time.')),READ_TIMEOUT);});
  try{return await Promise.race([app.load(),late]);}finally{clearTimeout(timer);}
};

const readBranding=()=>{
  const early=(globalThis as {rotaBranding?:Promise<unknown>}).rotaBranding;
  const answer=Promise.resolve(early||fetch('/api/branding',{credentials:'omit',cache:'no-store'}).then(r=>r.ok?r.json():null));
  void answer.then(async value=>{
    const {applyBranding,bundledLogos,parseBranding}=await branding.load();
    if(value)void applyBranding(parseBranding(value));else bundledLogos();
  },async()=>{(await branding.load()).bundledLogos();});
};

async function showSignIn(code=''){
  const {SIGNED_OUT,showLogin,signInFor,runProviderRecoveryTab}=await signInCode.load();
  // The signed-out screen must not fetch app.js. It is loaded only by these callbacks after authentication succeeds,
  // while the callback signatures keep the app's existing sign-in recovery behavior.
  signInFor({
    boot:async card=>(await appInTime()).boot(card),
    bootFailure:(e,retry)=>void appInTime().then(m=>m.bootFailure(e,retry)),
    forgetSession:()=>{},resumeAs:async()=>{},stopResuming:()=>{},
    signOut:()=>void appInTime().then(m=>m.signOut()),deployment:()=>null,
  });
  try{localStorage.removeItem('rota.offline.duties.v1');}catch{/* storage is optional */}
  const n=navigator as Navigator&{clearAppBadge?:()=>Promise<void>};void n.clearAppBadge?.().catch(()=>{});
  await showLogin(SIGNED_OUT[code]||'');
  return runProviderRecoveryTab;
}

const ownPage=/^\/(?:invite|reset)\//.test(location.pathname)
  ||location.hash==='#agent-consent'||location.hash.startsWith('#agent-consent/')
  ||location.hash.startsWith('#agent-consent?')
  ||new URLSearchParams(location.search).has('agent_authorize');

readBranding();
const startProbe=()=>void probeMe().then(response=>{
  if(response.ok)return openApp();
  if(response.status===401||response.status===403){void showSignIn(response.status===403?'FORBIDDEN':'');return;}
  return openApp(new Error(`Could not start the rota (${response.status}).`));
},error=>openApp(error));
if(ownPage)void openApp();
else if(location.pathname==='/'&&(new URLSearchParams(location.search).has('signin_recovery')
  ||new URLSearchParams(location.search).has('signin_error')||location.hash.startsWith('#signin-recovery/')))
  void signInCode.load().then(m=>{if(!m.runProviderRecoveryTab())startProbe();},()=>startProbe());
else startProbe();
