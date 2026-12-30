/** Personal and organisation security controls. Reads and writes use the Goal 6 security API only.
 * Secrets and recovery codes are held in the DOM for this visit and are never persisted by the client. */
import {badge,button,check,el,field,note,notify,sectionHead,unavailableNote,type Permission} from './dom.js';
import {ApiError,readOutcome,request,type ReadOutcome} from './api.js';

type SecuritySession={id:string;device_label?:string|null;network_label?:string|null;created_at?:string|null;last_active_at?:string|null;current?:boolean;revoked?:boolean};
type Passkey={id:string;name?:string|null;created_at?:string|null;last_used_at?:string|null};
type SecurityState={
  mfa?:{totp_enabled?:boolean;recovery_codes_remaining?:number;passkeys_enabled?:boolean};
  passkeys?:Passkey[];
  sessions?:SecuritySession[];
  organisation?:{sso_enabled?:boolean;issuer?:string|null;client_id?:string|null;session_idle_minutes?:number|null;session_max_hours?:number|null};
  session_policy?:{idle_minutes?:number|null;max_hours?:number|null;idle_unlimited?:boolean;max_unlimited?:boolean};
};
type Setup={qr_code?:string|null;qr_uri?:string|null;secret?:string|null;recovery_codes?:string[]};
type Options= {phone:boolean;may:(permission:Permission)=>boolean};

const json=(body:unknown)=>({method:'POST',body:JSON.stringify(body)});
const patch=(body:unknown)=>({method:'PATCH',body:JSON.stringify(body)});
const safeText=(value:unknown)=>String(value??'').trim();
const date=(value:unknown)=>{const d=new Date(String(value||''));return Number.isNaN(d.valueOf())?'':d.toLocaleString(undefined,{dateStyle:'medium',timeStyle:'short'});};
const isEndpointGap=(error:unknown):error is ApiError=>error instanceof ApiError&&(error.status===404||error.status===405);
const endpoint=async <T>(paths:string[],options?:RequestInit):Promise<T>=>{
  let last:unknown;
  for(const path of paths){try{return await request<T>(path,options);}catch(error){last=error;if(!isEndpointGap(error))throw error;}}
  throw last;
};
const endpointGapWords={
  sentence:'This Security Center action is unavailable on this deployment.',
  after:'Ask an administrator to enable the security endpoints for this deployment, then retry.',
};
async function mutate(body:HTMLElement,action:()=>Promise<void>):Promise<void>{
  try{await action();}
  catch(error){
    if(!isEndpointGap(error))throw error;
    body.querySelector('.security-mutation-unavailable')?.remove();
    const warning=unavailableNote('Security Center',error,{...endpointGapWords,compact:true});
    warning.classList.add('security-mutation-unavailable');
    body.append(warning);
  }
}

function codeBlock(label:string,value:string){return el('div',{class:'security-secret','data-private':''},el('span',{class:'sr-only'},label),el('code',{},value));}
function setupDetails(setup:Setup,done:()=>void){
  const codes=Array.isArray(setup.recovery_codes)?setup.recovery_codes:[];
  const qr=setup.qr_code||setup.qr_uri;
  return el('div',{class:'security-setup',role:'status'},
    qr?(qr.startsWith('data:image/')?el('img',{class:'security-qr',src:qr,alt:'Scan this QR code with an authenticator app'}):el('div',{class:'security-uri'},el('span',{class:'muted'},'Authenticator URI'),codeBlock('Authenticator URI',qr))):null,
    setup.secret?el('div',{},el('span',{class:'muted'},'Setup key'),codeBlock('Setup key',setup.secret)):null,
    codes.length?el('div',{},el('span',{class:'muted'},'Recovery codes · save these once'),el('div',{class:'security-codes'},...codes.map(code=>el('code',{'data-private':''},code)))):null,
    button('Done',done,'secondary small'));
}

function totpSection(state:SecurityState,refresh:()=>Promise<void>){
  const body=el('div',{class:'security-card-body'}),status=state.mfa?.totp_enabled;
  const draw=()=>{body.replaceChildren(status?badge('Enabled','ok'):badge('Not set up','neutral'),status?button('Regenerate recovery codes',()=>mutate(body,async()=>{
    const result=await endpoint<Setup>(['/api/security/mfa/totp/recovery-codes','/api/security/mfa/recovery-codes'],json({}));
    body.append(setupDetails(result,()=>{body.querySelector('.security-setup')?.remove();}));
  }),'secondary'):button('Set up authenticator',()=>mutate(body,async()=>{
    const result=await endpoint<Setup>(['/api/security/mfa/totp/setup','/api/security/mfa/setup'],json({}));
    const verify=field('Authenticator code','text','',{required:true,inputMode:'numeric',autocomplete:'one-time-code',pattern:'[0-9]{6}',maxLength:6});
    const form=el('form',{class:'security-verify',novalidate:true},verify.wrap,button('Confirm authenticator',()=>mutate(body,async()=>{
      if(!form.reportValidity())return;
      await endpoint(['/api/security/mfa/totp/verify','/api/security/mfa/confirm'],json({code:verify.input.value}));
      notify('Authenticator enabled.');await refresh();
    }),'primary'));
    body.append(setupDetails(result,()=>{body.querySelector('.security-setup')?.remove();}),form);verify.input.focus();
  }),'primary'))};
  draw();return el('section',{class:'panel security-card'},sectionHead('Authenticator app','Time-based one-time codes protect sign-in.'),body);
}

function passkeySection(state:SecurityState,refresh:()=>Promise<void>){
  const body=el('div',{class:'security-card-body'}),rows=Array.isArray(state.passkeys)?state.passkeys:[];
  const draw=()=>{body.replaceChildren(...rows.map(key=>el('div',{class:'security-row'},el('div',{},el('strong',{},safeText(key.name)||'Passkey'),el('small',{class:'muted'},date(key.last_used_at||key.created_at))),button('Remove',()=>mutate(body,async()=>{
    await endpoint([`/api/security/passkeys/${encodeURIComponent(key.id)}`],{method:'DELETE'});notify('Passkey removed.');await refresh();
  }),'danger small'))),button('Add passkey',()=>mutate(body,async()=>{
      if(!('credentials' in navigator)&&!('PublicKeyCredential' in window)){body.append(note('This browser does not support passkeys.','warning'));return;}
      const options=await endpoint<Record<string,unknown>>(['/api/security/passkeys/options','/api/security/webauthn/options'],json({}));
      const publicKey={...options,challenge:decode(options.challenge),user:options.user&&typeof options.user==='object'?{...(options.user as Record<string,unknown>),id:decode((options.user as Record<string,unknown>).id)}:options.user,allowCredentials:Array.isArray(options.allowCredentials)?(options.allowCredentials as Record<string,unknown>[]).map(x=>({...x,id:decode(x.id)})):undefined} as unknown as PublicKeyCredentialCreationOptions;
      const credential=await navigator.credentials.create({publicKey});
      if(!credential)throw new Error('Passkey enrollment was cancelled.');
      await endpoint(['/api/security/passkeys','/api/security/webauthn/complete'],json(credentialJson(credential as PublicKeyCredential)));
      notify('Passkey added.');await refresh();
    }),'primary'))};
  draw();return el('section',{class:'panel security-card'},sectionHead('Passkeys','Use a device or security key without a password.'),body);
}
function decode(value:unknown):BufferSource{if(typeof value!=='string')return new Uint8Array();const raw=atob(value.replace(/-/g,'+').replace(/_/g,'/'));return Uint8Array.from(raw,c=>c.charCodeAt(0));}
function encode(value:ArrayBuffer){let s='';for(const c of new Uint8Array(value))s+=String.fromCharCode(c);return btoa(s).replace(/\+/g,'-').replace(/\//g,'_').replace(/=+$/,'');}
function credentialJson(credential:PublicKeyCredential){const response=credential.response as AuthenticatorAttestationResponse;return {id:credential.id,rawId:encode(credential.rawId),type:credential.type,response:{clientDataJSON:encode(response.clientDataJSON),attestationObject:encode(response.attestationObject)}};}

function sessionsSection(state:SecurityState,refresh:()=>Promise<void>){
  const body=el('div',{class:'security-card-body'}),draw=()=>{const sessions=(state.sessions||[]).filter(s=>!s.revoked);body.replaceChildren(
    el('div',{class:'security-actions'},sessions.length>1?button('Sign out other sessions',()=>mutate(body,async()=>{await endpoint(['/api/security/sessions/revoke-other','/api/security/sessions/others/revoke'],json({}));notify('Other sessions signed out.');await refresh();}),'danger'):null,sessions.length?button('Sign out all sessions',()=>mutate(body,async()=>{await endpoint(['/api/security/sessions/revoke-all','/api/security/sessions/all/revoke'],json({}));notify('All sessions signed out.');await refresh();}),'danger'):null),
    sessions.length?el('div',{class:'security-list'},...sessions.map(s=>el('div',{class:'security-row'},el('div',{},el('strong',{},safeText(s.device_label)||'Signed-in device'),el('small',{class:'muted'},[s.current?'This device':'',safeText(s.network_label),date(s.last_active_at||s.created_at)].filter(Boolean).join(' · '))),s.current?badge('Current','ok'):button('Sign out',()=>mutate(body,async()=>{await endpoint([`/api/security/sessions/${encodeURIComponent(s.id)}/revoke`],json({}));notify('Session signed out.');await refresh();}),'danger small')))):el('p',{class:'muted'},'No active sessions.'));};draw();return el('section',{class:'panel security-card'},sectionHead('Active sessions','Review where your account is signed in.'),body);
}

function organisationSection(state:SecurityState,refresh:()=>Promise<void>){
  const org=state.organisation||{},policy=state.session_policy||{},body=el('div',{class:'security-card-body'});
  const sso=check('Enable organisation SSO',!!org.sso_enabled),issuer=field('OIDC issuer','url',safeText(org.issuer),{required:false,autocomplete:'url'}),client=field('OIDC client ID','text',safeText(org.client_id),{required:false,autocomplete:'off'});
  const idle=field('Idle timeout (minutes)','number',policy.idle_minutes==null?'':String(policy.idle_minutes),{min:1,max:10080}),hours=field('Maximum session (hours)','number',policy.max_hours==null?'':String(policy.max_hours),{min:1,max:720}),idleUnlimited=check('No idle timeout',!!policy.idle_unlimited),hoursUnlimited=check('No maximum session',!!policy.max_unlimited);
  const form=el('form',{class:'settings-rows',novalidate:true},sso.wrap,issuer.wrap,client.wrap,idle.wrap,idleUnlimited.wrap,hours.wrap,hoursUnlimited.wrap);
  const sync=()=>{issuer.input.required=client.input.required=sso.input.checked;};
  sso.input.addEventListener('change',sync);sync();
  const save=button('Save organisation security',()=>mutate(body,async()=>{if(!form.reportValidity())return;await endpoint(['/api/security/organisation','/api/organisation/security'],patch({sso_enabled:sso.input.checked,issuer:issuer.input.value.trim(),client_id:client.input.value.trim(),session_policy:{idle_minutes:idleUnlimited.input.checked?null:Number(idle.input.value)||null,max_hours:hoursUnlimited.input.checked?null:Number(hours.input.value)||null,idle_unlimited:idleUnlimited.input.checked,max_unlimited:hoursUnlimited.input.checked}}));notify('Organisation security saved.');await refresh();}),'primary');
  form.append(save);body.append(form);
  return el('section',{class:'panel security-card'},sectionHead('Organisation security','SSO and session limits apply to the next sign-in.'),body);
}

export async function securityCenterPage(target:HTMLElement,options:Options){
  let state:SecurityState={};
  let outcome:ReadOutcome<SecurityState>|null=null;
  const refresh=async()=>{outcome=await readOutcome(()=>endpoint<SecurityState>(['/api/security','/api/security-center']),()=>false);if(outcome.status==='loaded'||outcome.status==='empty')state=outcome.data;draw();};
  const draw=()=>{const admin=options.may('access.installation_admin')||options.may('department.bulk_settings');target.classList.toggle('security-phone',options.phone);
    if(outcome?.status==='unavailable'){
      target.replaceChildren(sectionHead('Security Center','Protect your account and review sign-ins.'),unavailableNote('Security Center',outcome.error,{retry:()=>void refresh(),what:'Security Center',sentence:'Security Center is unavailable on this deployment.',after:'Ask an administrator to enable the security endpoints for this deployment, then retry.'}));
      return;
    }
    target.replaceChildren(sectionHead('Security Center','Protect your account and review sign-ins.'),totpSection(state,refresh),passkeySection(state,refresh),sessionsSection(state,refresh),...(admin?[organisationSection(state,refresh)]:[]));
  };
  await refresh();
}
