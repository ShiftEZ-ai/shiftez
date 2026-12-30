/** Signing in: the form, the department step, coming back from an institution, and signing in again over the page a
 *  session ended on. It needs little code, so it can be on screen before the app's own has come (start.ts). What it asks of
 *  the app is `host`: start.ts's until app.ts gives its own. */
import {signedOutCard,el,field,select,check,button,note,iconButton,type Field,readFailed,avatar} from './dom.js';
import {rememberedAccount,forgetAccount,signingInAs} from './account_memory.js';
import {providerRecoveryLink,providerRecoveryStart,providerRecoveryTab,rememberProviderRecovery,providerRecoveryChannel,finishProviderRecovery,type ProviderRecoveryResult} from './signin_recovery.js';
import {oidcDepartments,oidcChoose,oidcCancel,get,login,ApiError,sessionKey,identify,SIGN_IN_UNCHECKED,type LoginMfa} from './api.js';
import {brand,documentTitle} from './brand.js';
import {busy,stillLoading,working} from './loading.js';
import {coverPage} from './signin_cover.js';
import {writeAddress} from './routes.js';
export interface SignInHost{
  /** Signed in: start the app over the card. */boot:(card?:HTMLElement|null)=>Promise<void>;
  bootFailure:(error:unknown,retry:()=>void)=>void;
  /** Everything the page holds for the account that was signed in. */forgetSession:()=>void;
  /** The account whose page waits under the sign-in signed in again. */resumeAs:(who:string,passive?:boolean)=>Promise<void>;stopResuming:()=>void;
  /** Ends the session this browser still holds. */signOut:()=>void;
  /** Whose department the page shows, for the environment on the card. */deployment:()=>string|null}
let host:SignInHost;
export const signInFor=(h:SignInHost)=>{host=h;};
const root=document.querySelector('#app')!;
const boot=(card?:HTMLElement|null)=>host.boot(card),bootFailure=(e:unknown,retry:()=>void)=>host.bootFailure(e,retry),
  forgetSession=()=>host.forgetSession(),resumeAs=(who:string,passive?:boolean)=>host.resumeAs(who,passive);

/** Why the sign-in form is shown again, by the server's refusal code: said on the form itself, which survives the reset below. */
export const SIGNED_OUT:Record<string,string>={
  SESSION_EXPIRED:'You were signed out after a period of inactivity, or your session was ended. Sign in to continue where you left off.',
  ACCESS_REVOKED:'Your access was revoked. Contact a department admin if this is unexpected.',
  FORBIDDEN:'Your access was revoked. Contact a department admin if this is unexpected.',  // no role is left (/api/me, /api/pulse)
  ORGANISATION_PAUSED:'Access for your organisation is paused. Its data is kept. Contact your organisation’s administrator.',
  SUPPORT_ENDED:'Support access to that organisation has ended. Sign in to go on in your own.',
  CSRF_FAILED:'Your sign-in needs renewing. Sign in again to save; what you entered stays on the page.',
  [SIGN_IN_UNCHECKED]:'Your sign-in could not be checked. If it still holds, the page comes back by itself.',
};
/** Why institutional sign-in did not start or came back without signing in (?signin_error=…): said once, then taken off
 *  the address so a reload does not repeat it. */
const SIGNIN_ERRORS:Record<string,string>={
  provider_denied:'Your organisation’s sign-in was cancelled.',
  expired:'Sign-in took too long. Try again.',
  config:'Institutional sign-in isn’t set up correctly. Contact an administrator.',
  no_access:'You don’t have access yet. Ask your admin to add your sign-in and give you a role.',
  unavailable:'Your organisation’s sign-in isn’t answering. Try again in a few minutes.',
  busy:'Too many attempts. Wait a few minutes, then try again.',
  failed:'Couldn’t sign you in. Try again.',
};
/** Come from an account link whose password was just saved: said once, and taken off the address. */
function takePasswordSet(){
  const url=new URL(location.href);if(!url.searchParams.has('password_set'))return false;
  url.searchParams.delete('password_set');writeAddress(url.pathname+url.search+url.hash);return true;
}
function takeSigninError(){
  const url=new URL(location.href),code=url.searchParams.get('signin_error');if(code===null)return '';
  url.searchParams.delete('signin_error');writeAddress(url.pathname+url.search+url.hash);
  return SIGNIN_ERRORS[Object.hasOwn(SIGNIN_ERRORS,code)?code:'failed'];
}
/** Institutional sign-in that needs a department comes back with ?signin_choice=<continuation>: taken off the address
 *  as the app loads and held only here (never stored or logged) until it is redeemed, cancelled or refused. */
let signinChoice=(()=>{const url=new URL(location.href),value=url.searchParams.get('signin_choice');if(value===null)return '';
  url.searchParams.delete('signin_choice');writeAddress(url.pathname+url.search+url.hash);return value;})();

type MfaMethod='totp'|'recovery'|'webauthn';
type MfaFactor={id:string;kind:MfaMethod;label:string};
type MfaDetails={challenge?:string;methods?:MfaMethod[];factors?:MfaFactor[]};
const MFA_METHOD_LABELS:Record<MfaMethod,string>={totp:'Authenticator code',recovery:'Recovery code',webauthn:'Passkey'};
function decodeBase64Url(value:string){
  const padded=value.replace(/-/g,'+').replace(/_/g,'/')+'==='.slice((value.length+3)%4);
  const binary=atob(padded);return Uint8Array.from(binary,c=>c.charCodeAt(0));
}
function encodeBase64Url(value:ArrayBuffer){
  const bytes=new Uint8Array(value);let binary='';for(const byte of bytes)binary+=String.fromCharCode(byte);
  return btoa(binary).replace(/\+/g,'-').replace(/\//g,'_').replace(/=+$/,'');
}
async function passkeyProof(details:MfaDetails,factorId:string):Promise<LoginMfa>{
  if(!details.challenge||!navigator.credentials)throw new Error('Passkeys are not available in this browser.');
  const credential=await navigator.credentials.get({publicKey:{challenge:decodeBase64Url(details.challenge),userVerification:'preferred'}} as unknown as CredentialRequestOptions) as PublicKeyCredential|null;
  if(!credential||credential.type!=='public-key')throw new Error('No passkey was selected.');
  const response=credential.response as AuthenticatorAssertionResponse;
  return {mfa_factor_id:factorId,mfa_challenge:details.challenge,mfa_assertion:{type:credential.type,id:credential.id,rawId:encodeBase64Url(credential.rawId),response:{clientDataJSON:encodeBase64Url(response.clientDataJSON),authenticatorData:encodeBase64Url(response.authenticatorData),signature:encodeBase64Url(response.signature)}}};
}
/** Shared second-factor prompt for password and institutional continuations. It keeps the opaque continuation in the
 * caller and sends only the selected factor proof to the server. */
function mfaPrompt(raw:unknown,parent:HTMLElement,onProof:(proof:LoginMfa)=>Promise<void>){
  const details=(raw&&typeof raw==='object'?raw:{}) as MfaDetails;
  const methods=(details.methods||['totp','recovery','webauthn']).filter((method):method is MfaMethod=>Object.hasOwn(MFA_METHOD_LABELS,method));
  const available=methods.length?methods:['totp'];
  const section=el('section',{class:'mfa-prompt','aria-labelledby':'mfa-title'},el('h2',{id:'mfa-title'},'Additional verification required'));
  const method=select('Verification method',available.map(value=>({value,label:MFA_METHOD_LABELS[value as MfaMethod]})),available[0]);
  let factor=select('Authenticator',[]);
  const code=field('Verification code','text','',{autocomplete:'one-time-code',inputmode:'numeric',spellcheck:false,autocapitalize:'characters'});
  const problem=el('div',{id:'mfa-error','aria-live':'assertive'});
  const verify=button('Verify and continue',async()=>{
    if(verify.getAttribute('aria-busy')||verify.disabled)return;
    problem.replaceChildren();const done=busy(verify,'Verifying…');
    try{const selected=method.input.value as MfaMethod;const proof=selected==='webauthn'
      ?await passkeyProof(details,factor.input.value)
      :{mfa_factor_id:selected==='recovery'?undefined:factor.input.value,mfa_code:code.input.value.trim(),mfa_challenge:details.challenge};
      await onProof(proof);section.remove();
    }catch(err){problem.replaceChildren(note((err as Error).message,'error',err));}
    finally{await done();}
  });
  const refresh=()=>{
    const selected=method.input.value as MfaMethod;
    const factors=(details.factors||[]).filter(item=>item.kind===selected);
    factor.wrap.remove();
    if(selected!=='recovery'){factor=select('Authenticator',factors.map(item=>({value:item.id,label:item.label})),factors.length===1?factors[0].id:'',!!factors.length);factor.wrap.hidden=!factors.length;section.insertBefore(factor.wrap,code.wrap);}
    code.wrap.hidden=selected==='webauthn';code.input.required=selected!=='webauthn';
    verify.disabled=(selected==='webauthn'||selected==='totp')&&!factors.length;
    verify.textContent=selected==='webauthn'?'Use passkey':'Verify and continue';
  };
  method.input.addEventListener('change',refresh);section.append(method.wrap,factor.wrap,code.wrap,problem,verify);parent.append(section);refresh();
  (method.input.hidden?code.input:method.input).focus();return section;
}
/** The department step of institutional sign-in: the server's allowed departments only; Continue redeems the choice (the
 *  server checks the account's current access then sets the session), Cancel ends it. A refusal (expired, changed
 *  settings, re-authentication, no access) is said with "Sign in again", which starts a fresh institutional sign-in. */
async function chooseDepartment(continuation:string,restart:string,recovered?:(result:ProviderRecoveryResult)=>void,deployment?:string|null){
  const error=el('div',{id:'login-error','aria-live':'assertive'}),actions=el('div',{class:'actions'});
  const wrap=signedOutCard(deployment,el('h1',{},'Choose a department'),error,actions);
  root.replaceChildren(el('main',{id:'main',class:'login-layout'},el('section',{class:'login-form-wrap'},wrap)));
  const end=()=>oidcCancel(continuation).then(()=>undefined,()=>undefined);
  const cancel=button('Cancel',async()=>{await end();if(recovered)recovered(SIGNIN_ERRORS.provider_denied);else await showLogin();},'secondary');
  const again=button('Sign in again',async()=>{await end();location.assign(restart);},'primary');
  const refused=(err:unknown)=>{error.replaceChildren(note((err as Error).message,'error',err));actions.replaceChildren(again,cancel);again.focus();};
  actions.append(cancel);
  const choices=await oidcDepartments(continuation).catch((err:unknown)=>{refused(err);return null;});if(!choices)return;
  if(!choices.departments.length){refused(new Error('No department is available for this account.'));return;}
  const department=select('Department',choices.departments.map(d=>({value:d.id,label:d.name})));
  const submit=el('button',{type:'submit',class:'button primary'},'Continue');
  const form=el('form',{},department.wrap,submit);
  const finish=async(proof:LoginMfa={})=>{
    const session=await oidcChoose(continuation,department.input.value,proof);
    if(recovered){recovered(true);return;}
    const to=new URL(session.return_to,location.origin);writeAddress(to.origin===location.origin?to.pathname+to.search+to.hash:'/');
    await boot(root.querySelector<HTMLElement>('.login-layout'));
  };
  form.addEventListener('submit',async e=>{e.preventDefault();if(submit.getAttribute('aria-busy')||submit.disabled)return;
    error.replaceChildren();const done=busy(submit,'Signing in…');
    try{await finish();await done();}
    catch(err){await done();if(err instanceof ApiError&&err.code==='MFA_REQUIRED'){submit.hidden=true;mfaPrompt(err.details,form,async proof=>finish(proof));return;}
      if(err instanceof ApiError&&err.code==='SIGNIN_UNAVAILABLE'){error.replaceChildren(note(err.message,'error',err));submit.focus();return;}form.remove();refused(err);}});
  wrap.insertBefore(form,actions);department.input.focus();
}
/** D15 (B7 signin): a sign-in from another address than the server's own is refused (ORIGIN_REJECTED). With the configured
 *  address in the refusal (`canonical_origin`) the page goes there; until it has, or without one, it says in plain words
 *  where to sign in, and the form that cannot work here goes. */
function wrongOrigin(err:unknown,card:HTMLElement){
  if(!(err instanceof ApiError)||err.code!=='ORIGIN_REJECTED')return false;
  let to:URL|null=null;
  try{const raw=String((err.details as {canonical_origin?:unknown}|undefined)?.canonical_origin||'');to=raw?new URL(raw):null;}catch{to=null;}
  if(to&&(!/^https?:$/.test(to.protocol)||to.origin===location.origin))to=null;
  const href=to?to.origin+location.pathname+location.hash:'';
  let after=false;for(const n of [...card.children]){if(after)n.remove();else if(n.tagName==='H1')after=true;}
  card.append(el('div',{class:'notice warning',role:'status'},el('strong',{},`Sign in at ${brand().short_name}’s usual address.`),` This address (${location.host}) can’t keep you signed in.`));
  if(to){const go=el('a',{class:'button primary login-go',href},`Go to ${to.host}`);card.append(go);go.focus();location.replace(href);}
  return true;
}
/** Signed out mid-work (maintenance): `resume` is the account that was signed in. The page stays as it is, hidden under a
 *  full-screen sign-in; the same account signing in again finds every open form and typed entry where it left them.
 *  Another account reloads the app, so nothing of the first one is shown to it. */
export const resuming=()=>!!document.querySelector('dialog.login-resume');
let providerRecovery:BroadcastChannel|null=null;
let recoveryVisit:AbortController|null=null;
/** The tab and the visit a sign-in over the page waits on, let go. */
export function endRecovery(){
  providerRecovery?.close();providerRecovery=null;
  recoveryVisit?.abort();recoveryVisit=null;
}
const stopSigninRecovery=()=>{endRecovery();host.stopResuming();};
/** Covers the page with the sign-in, or puts `card` in the cover that stands: it is never taken away in between. */
function showResumeDialog(card:HTMLElement,who:string){
  const area=el('section',{class:'login-form-wrap'},card);
  area.querySelector('.notice.warning')?.setAttribute('id','signin-reason');  // why it stands, said with the dialog's name
  let shade=document.querySelector<HTMLDialogElement>('dialog.login-resume');
  if(shade)shade.replaceChildren(area);
  else{shade=el('dialog',{class:'login-resume','aria-label':'Sign in','aria-describedby':'signin-reason'},area);
    document.body.append(shade);coverPage(shade,()=>documentTitle('Sign in'));}
  recoveryVisit?.abort();
  const visit=recoveryVisit=new AbortController(),options={signal:visit.signal};
  let checked=false;
  const returned=()=>{
    if(document.hidden||checked)return;
    checked=true;
    void resumeAs(who,true).catch(()=>{/* keep sign-in covered until the server verifies a session */});
  };
  window.addEventListener('focus',returned,options);
  window.addEventListener('blur',()=>{checked=false;},options);
  document.addEventListener('visibilitychange',()=>{if(document.hidden)checked=false;else returned();},options);
  return shade;
}
function showProviderRecoveryResult(message:string){
  const status=el('p',{role:'status',tabindex:-1},message);
  const card=signedOutCard(undefined,el('h1',{},'Sign in'),status);
  root.replaceChildren(el('main',{id:'main',class:'login-layout'},el('section',{class:'login-form-wrap'},card)));
  status.focus();
}
export function runProviderRecoveryTab(){
  const tab=providerRecoveryTab(new URL(location.href),!!signinChoice);
  if(!tab)return false;
  if(tab.launch){
    try{rememberProviderRecovery(tab.id);}
    catch{showProviderRecoveryResult('Allow this site to use tab storage, then go back to your earlier tab and try again.');return true;}
    location.replace(providerRecoveryStart(tab.id,tab.remember));return true;
  }
  const completed=(result:ProviderRecoveryResult)=>{
    finishProviderRecovery(tab.id,result);
    showProviderRecoveryResult(result===true?'Signed in. Go back to your earlier tab to carry on; you can close this one.':result+' Go back to your earlier tab to try again.');
  };
  if(signinChoice){const continuation=signinChoice;signinChoice='';void chooseDepartment(continuation,providerRecoveryStart(tab.id,false),completed);}
  else completed(takeSigninError()||true);
  return true;
}
/** Somebody is signing in: a name or a department is given, the password is asked for, or an answer is awaited. */
export const signingIn=(shade:HTMLElement)=>!!shade.querySelector('[aria-busy=true]')
  ||[...shade.querySelectorAll<HTMLInputElement>('input[type=text],input[type=password],select')].some(i=>!i.closest('[hidden]')&&(i.type!=='text'||!!i.value));
/** Why the sign-in stands: the session is known to have ended, unless `code` says otherwise. */
export const sayExpired=(shade:HTMLElement,code='SESSION_EXPIRED')=>shade.querySelector('#signin-reason')?.replaceChildren(SIGNED_OUT[code]);
/** `resume` covers the page at once; the form takes its place in the cover when it is there. `again`: read once more.
 *  `typed`: the name already given in the cover, which the sign-in page takes over with it (never a password). */
export async function showLogin(reason='',resume='',again=false,typed=''){
  reason=takeSigninError()||reason;
  if(resume&&!again&&resuming())return;
  const generation=sessionKey();
  if(!resume){typed||=document.querySelector('dialog.login-resume')?.querySelector<HTMLInputElement>('input[autocomplete="username"]')?.value||'';forgetSession();documentTitle('Sign in');}
  const why=()=>reason?el('div',{class:'notice warning'},reason):null;
  const opening=working('Opening sign-in…'),waiting=el('div',{'aria-live':'polite'},opening);opening.removeAttribute('role');  // said once, by the box around it
  const shade=resume?showResumeDialog(signedOutCard(host.deployment(),el('h1',{},'Sign in'),why(),waiting),resume):null;
  if(shade)stillLoading(waiting,()=>waiting.isConnected);
  const stillRecovering=()=>generation===sessionKey()&&!!shade?.isConnected;
  let config:{password_login?:boolean;development_login?:boolean;institutional_login:boolean;environment:string;deployment:string};
  try {config=await get('/auth/config');}
  catch(e){
    if(!resume)bootFailure(e,()=>void showLogin(reason,'',false,typed));
    else if(stillRecovering()){
      const error=readFailed('sign-in',e,()=>{stopSigninRecovery();void showLogin(reason,resume,true);});
      const card=signedOutCard(host.deployment(),el('h1',{},'Sign in'),why(),error);
      showResumeDialog(card,resume);
      error.querySelector('button')?.focus();
    }
    return;
  }
  if(resume&&!stillRecovering())return;  // the session or dialog may have changed while config was loading
  // Sign-in on this page with a password where the server checks them (older servers call it development_login).
  const passwords=config.password_login??!!config.development_login;
  // The account last used on this device: "Continue as <name>", with its password only (or the institutional
  // sign-in), "Use another account", and a remove button for shared computers.
  const known=rememberedAccount(),continuing=known&&(!typed||typed===known.username)&&(passwords?!!known.username:config.institutional_login)?known:null;
  // The brand (the app's own mark) and "Sign in": an internal tool needs no story (N-06); the account card says who.
  // Test or production as the footer shows it: an icon in the card's corner, named in its tooltip.
  const formWrap=signedOutCard(config.deployment,el('h1',{},'Sign in'),reason?el('div',{class:'notice warning',role:'status'},reason):!resume&&takePasswordSet()?note('Password saved. Sign in with it now.','success'):null);
  // Institutional sign-in returns to this page, as the built-in one does; Remember me goes with it.
  const back:Record<string,string>=location.hash.length>1?{next:location.hash}:{};
  const startUrl=(remembered:boolean,returnHere=true)=>'/auth/start?'+new URLSearchParams({...(returnHere?back:{next:'#home'}),...(remembered?{remember_me:'true'}:{})});
  if(signinChoice&&!resume&&config.institutional_login){const continuation=signinChoice;signinChoice='';await chooseDepartment(continuation,startUrl(false),undefined,config.deployment);return;}
  const remember=check('Remember me');
  // Institutional sign-in stays reachable whenever it is on: the whole form without passwords, else one compact link
  // under the identifier form (an identity linked to the provider may have no password account).
  const opensNewTab=!!resume&&typeof BroadcastChannel!=='undefined'&&typeof globalThis.crypto?.randomUUID==='function';
  const signInHere=!!resume&&!opensNewTab;
  const providerLabel=(name?:string)=>(passwords?'Continue with institution':name?'Continue as '+name:'Continue with institutional sign-in')
    +(opensNewTab?' (opens in a new tab)':'');
  const institutional=config.institutional_login?signInHere
    ?button(providerLabel(continuing?.name),offerSameTab,passwords?'secondary':'primary')
    :el('a',{class:passwords?'button':'button primary',href:startUrl(false)},providerLabel(continuing?.name)):null;
  const providerStatus=el('div',{'aria-live':'polite'});
  function offerSameTab(){
    const warning=note('Signing in here clears your unsaved entries.','warning');
    warning.id='signin-here-warning';
    const description={'aria-describedby':warning.id};
    const cancel=button('Cancel',()=>{providerStatus.replaceChildren();institutional?.focus();},'secondary',description);
    const clear=button('Sign in here and clear entries',()=>{
      const url=startUrl(remember.input.checked,false);
      root.replaceChildren();forgetSession();
      location.replace(url);
    },'primary',description);
    providerStatus.replaceChildren(warning,el('div',{class:'actions'},cancel,clear));
    cancel.focus();
  }
  const providerMessage=(message:string)=>providerStatus.replaceChildren(note(message,'info'));
  if(institutional instanceof HTMLAnchorElement){
    if(opensNewTab){
      institutional.target='_blank';institutional.rel='noopener';
      const id=crypto.randomUUID();
      const updateLink=()=>{institutional.setAttribute('href',providerRecoveryLink(id,remember.input.checked));};
      updateLink();remember.input.addEventListener('change',updateLink);
      const channel=providerRecovery=providerRecoveryChannel(id);
      channel.onmessage=({data})=>{
        if(providerRecovery!==channel||!formWrap.isConnected)return;
        if(data===true)void resumeAs(resume).catch(err=>providerMessage((err as Error).message));
        else if(typeof data==='string')providerMessage(data);
      };
    }else institutional.addEventListener('click',()=>{institutional.setAttribute('href',startUrl(remember.input.checked));});
  }
  const chip=continuing?el('div',{class:'login-account'},avatar(continuing.name),
    el('div',{class:'who',id:'login-account-who'},el('strong',{},continuing.name),continuing.username?el('small',{},continuing.username):null),
    iconButton('Remove '+continuing.name+' from this device','close',()=>{forgetAccount();if(resume)useAnother();else void showLogin(reason);})):null;
  if(chip)formWrap.append(chip);
  let password:ReturnType<typeof field>|null=null,forget:(()=>void)|null=null;
  if(passwords){
    // Always identifier first: the server decides from the username or email (the password step, or the institutional
    // provider); an unknown one behaves like any password account.
    const username=field('Username or email','text',continuing?.username||typed,{required:true,autocomplete:'username',spellcheck:false,autocorrect:'off',autocapitalize:'none'});password=field('Password','password','',{id:'current-password',required:true,autocomplete:'current-password'});
    password.wrap.querySelector('label')!.htmlFor=password.input.id;
    if(continuing)password.input.setAttribute('aria-describedby','login-account-who');  // whose password, said with the field
    // The password step keeps the username in the form, hidden (password managers read it); continuing, the account
    // chip says who, else the name typed with "Not you? Change".
    const pw=password,submit=el('button',{type:'submit',class:'button primary'},'Continue');
    // Another account starts with Continue available: its own countdown, if any, comes from the server (the same as forget).
    const who=el('strong',{class:'truncate'}),whoRow=el('div',{class:'login-who'},who,el('button',{type:'button',class:'link-button',onclick:()=>{
      stopWait();pw.input.value='';forgetDepartment();error.replaceChildren();pw.input.removeAttribute('aria-invalid');showPassword(false);username.input.focus();}},'Not you? Change'));
    // onChip: the remembered account's chip says who; "Use another account" turns it off for good.
    let identified=false,onChip=!!continuing;
    const showPassword=(on:boolean)=>{identified=on;pw.wrap.hidden=!on;pw.input.required=on;username.wrap.hidden=on||onChip;
      whoRow.hidden=!on||onChip;who.textContent=username.input.value.trim();submit.textContent=on?'Sign in':'Continue';};
    const form=el('form',{}),error=el('div',{id:'login-error','aria-live':'assertive'}),step=el('p',{class:'sr-only','aria-live':'polite'});form.append(whoRow,username.wrap,password.wrap,error,remember.wrap,submit);
    let department:Field<HTMLSelectElement>|null=null;
    const forgetDepartment=()=>{department?.wrap.remove();department=null;};
    showPassword(false);
    username.input.addEventListener('input',forgetDepartment);pw.input.addEventListener('input',forgetDepartment);
    // Too many attempts: a calm countdown with the button unavailable until it ends; what was typed and Remember me stay.
    let waitTimer=0;
    const stopWait=()=>{window.clearInterval(waitTimer);submit.disabled=false;};
    const wait=(seconds:number)=>{window.clearInterval(waitTimer);let left=Math.max(1,Math.ceil(seconds));
      const count=el('span',{'aria-live':'off'},String(left)),message=note('Too many attempts. Try again in ','info');message.append(count,' s.');
      submit.disabled=true;error.replaceChildren(message);
      waitTimer=window.setInterval(()=>{left--;if(!form.isConnected||left<=0){window.clearInterval(waitTimer);submit.disabled=false;error.replaceChildren();return;}count.textContent=String(left);},1000);};
    const delay=(err:unknown)=>err instanceof ApiError&&err.status===429?Number((err.details as {retry_after?:unknown}|undefined)?.retry_after)||1:0;
    // A wrong password for the remembered account names that account, with the way to another one beside it.
    const refused=(err:unknown)=>{if(wrongOrigin(err,formWrap))return;const s=delay(err);if(s){wait(s);return;}
      const named=identified&&onChip&&continuing&&err instanceof ApiError&&err.code==='INVALID_LOGIN'?continuing:null;
      const message=note(named?`Unable to sign in as ${named.name} with this password.`:(err as Error).message,'error',err);
      if(named)message.append(' ',el('button',{type:'button',class:'link-button',onclick:useAnother},'Use another account'));
      error.replaceChildren(message);};
    // Only the button changes while signing in (spinner, "Signing in…", fields locked). A refusal keeps what was
    // typed and shows its reason; success opens the app frame at once (boot).
    form.addEventListener('submit',async e=>{e.preventDefault();if(submit.getAttribute('aria-busy')||submit.disabled)return;
      const inputs=[username.input,pw.input];inputs.forEach(i=>{i.readOnly=true;});error.replaceChildren();
      pw.input.removeAttribute('aria-invalid');
      if(onChip)pw.input.setAttribute('aria-describedby','login-account-who');else pw.input.removeAttribute('aria-describedby');
      const accountActions=[...formWrap.querySelectorAll<HTMLButtonElement>('.login-account button,.login-switch')];accountActions.forEach(b=>{b.disabled=true;});
      if(department)department.input.disabled=true;
      const done=busy(submit,identified?'Signing in…':'Continuing…');
      const release=async()=>{await done();inputs.forEach(i=>{i.readOnly=false;});accountActions.forEach(b=>{b.disabled=false;});if(department)department.input.disabled=false;};
      if(!identified){
        try{const {method}=await identify(username.input.value.trim());
          if(method==='institutional'){
            if(resume){
              await release();
              institutional?.focus();
              return;
            }
            signingInAs(username.input.value);location.assign(startUrl(remember.input.checked));return;
          }
          await release();showPassword(true);pw.input.focus();}
        catch(err){await release();refused(err);(onChip?submit:username.input).focus();}
        return;}
      const signIn=async(proof:LoginMfa={})=>{await login(username.input.value,pw.input.value,department?.input.value,remember.input.checked,proof);if(resume){await resumeAs(resume);return;}await boot(root.querySelector<HTMLElement>('.login-layout'));};
      try{signingInAs(username.input.value);await signIn();}
      catch(err){await release();
        const departments=err instanceof ApiError&&err.code==='DEPARTMENT_REQUIRED'?(err.details as {departments?:{id:string;name:string}[]}|undefined)?.departments:null;
        if(Array.isArray(departments)&&departments.length&&departments.every(d=>d&&typeof d.id==='string'&&typeof d.name==='string')){
          forgetDepartment();department=select('Department',departments.map(d=>({value:d.id,label:d.name})));
          form.insertBefore(department.wrap,remember.wrap);step.textContent='Choose a department to continue.';department.input.focus();return;
        }
        if(err instanceof ApiError&&err.code==='MFA_REQUIRED'){
          submit.hidden=true;step.textContent='Additional verification is required.';
          mfaPrompt(err.details,form,async proof=>{try{await signIn(proof);}catch(mfaError){throw mfaError;}}).querySelector<HTMLElement>('select, input, button')?.focus();
          return;
        }
        refused(err);
        if(err instanceof ApiError&&err.code==='FORBIDDEN'){department?.input.focus();return;}
        if(err instanceof ApiError&&err.code==='UNPROVISIONED_IDENTITY')return;
        if(err instanceof ApiError&&err.code==='SIGNIN_UNAVAILABLE'){submit.focus();return;}
        pw.input.setAttribute('aria-invalid','true');pw.input.setAttribute('aria-describedby',onChip?'login-account-who login-error':'login-error');pw.input.focus();pw.input.select();return;}
      });formWrap.append(form,step);
    // A local countdown belongs to the name it was for: another account starts with Continue available (the server still decides).
    if(continuing)forget=()=>{stopWait();onChip=false;forgetDepartment();username.input.value='';pw.input.value='';remember.input.checked=false;
      error.replaceChildren();pw.input.removeAttribute('aria-invalid');pw.input.removeAttribute('aria-describedby');showPassword(false);username.input.focus();};
  }
  // "Use another account": back to the generic sign-in (the empty form, or the plain institutional button).
  function useAnother(){chip?.remove();another?.remove();
    if(institutional&&!passwords)institutional.textContent=providerLabel();
    if(forget)forget();else institutional?.focus();}
  const another=continuing?el('button',{type:'button',class:'link-button login-switch',onclick:useAnother},'Use another account'):null;
  if(institutional)formWrap.append(...(passwords?[institutional]:[remember.wrap,institutional]));
  if(institutional&&resume)formWrap.append(providerStatus);
  if(another)formWrap.append(another);
  // The session waits for the organisation to be active again; on a shared computer its holder can end it now.
  if(reason===SIGNED_OUT.ORGANISATION_PAUSED)formWrap.append(button('Sign out',()=>host.signOut(),'secondary'));
  if(!config.institutional_login&&!passwords)formWrap.append(note('Identity integration is not configured. Contact the institutional operator.','error'));

  if(resume)showResumeDialog(formWrap,resume);
  else root.replaceChildren(el('main',{id:'main',class:'login-layout'},el('section',{class:'login-form-wrap'},formWrap)));
  // Continuing: Continue (or the institutional button) has focus; else the username (N-07).
  if(continuing)(formWrap.querySelector<HTMLElement>('form button[type=submit]')||institutional)?.focus();else formWrap.querySelector<HTMLInputElement>('input:not([type=hidden])')?.focus();
}
