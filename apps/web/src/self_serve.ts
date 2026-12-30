import {ApiError,clearSessionState,get,request} from './api.js';
import {brand,documentTitle} from './brand.js';
import {button,el,note,popover,signedOutCard} from './dom.js';

/** Public self-serve endpoints are backed by the platform-owned signup contract.
 * The server remains authoritative for uniqueness, abuse limits, tenant ownership, and verification state. */
export const SELF_SERVE_ENDPOINTS=Object.freeze({
  signup:'/api/signup',
  verify:'/api/signup/verify',
  onboarding:'/auth/onboarding/complete',
  contexts:'/api/context',
  switchContext:'/api/context/switch',
});

type SignupPayload={
  email:string;
  display_name:string;
  organisation_name:string;
  department_name:string;
  timezone:string;
  week_start:6;
  terms_version:string;
  privacy_version:string;
};
type SignupAccepted={signup_id:string;status:'pending'|'already_pending';expires_at:string};
type SignupVerification={organisation_id:string;department_id:string;status:'promoted'};
type PublicResult={next?:unknown};
type ContextDepartment={id:string;name:string};
type ContextOrganisation={id:string;name:string;departments:ContextDepartment[]};
export type AccessibleContexts={organisations:ContextOrganisation[];current?:{organisation_id?:unknown;department_id?:unknown}};

const objectOf=(value:unknown):Record<string,unknown>|null=>value&&typeof value==='object'&&!Array.isArray(value)?value as Record<string,unknown>:null;
const textOf=(value:unknown)=>typeof value==='string'&&value.trim()?value.trim():'';
const uuid=/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const invalidResponse=(name:string)=>new ApiError('SCHEMA_INVALID',`The service returned an invalid ${name} response.`,502);
const parseSignupAccepted=(value:unknown):SignupAccepted=>{
  const body=objectOf(value),id=textOf(body?.signup_id),status=body?.status,expires=textOf(body?.expires_at);
  if(!uuid.test(id)||!['pending','already_pending'].includes(String(status))||!expires||Number.isNaN(Date.parse(expires)))throw invalidResponse('signup');
  return {signup_id:id,status:status as SignupAccepted['status'],expires_at:expires};
};
const parseSignupVerification=(value:unknown):SignupVerification=>{
  const body=objectOf(value),organisationId=textOf(body?.organisation_id),departmentId=textOf(body?.department_id);
  if(!uuid.test(organisationId)||!uuid.test(departmentId)||body?.status!=='promoted')throw invalidResponse('verification');
  return {organisation_id:organisationId,department_id:departmentId,status:'promoted'};
};
const sameOriginPath=(value:unknown)=>{const path=textOf(value);return path.startsWith('/')&&!path.startsWith('//')&&/^\/(?:onboarding|signup)(?:[/?]|$)/.test(path)?path:'';};

/** Only server-provided accessible rows are shown. Malformed or absent rows fail closed. */
export function normaliseContexts(value:unknown):AccessibleContexts|null{
  const body=objectOf(value),rows=body?.organisations;
  if(!Array.isArray(rows))return null;
  const organisations:ContextOrganisation[]=[];
  for(const raw of rows){
    const row=objectOf(raw),id=textOf(row?.id),name=textOf(row?.name),departments=row?.departments;
    if(!id||!name||!Array.isArray(departments))continue;
    const safeDepartments:ContextDepartment[]=[];
    for(const rawDepartment of departments){
      const department=objectOf(rawDepartment),departmentId=textOf(department?.id),departmentName=textOf(department?.name);
      if(departmentId&&departmentName)safeDepartments.push({id:departmentId,name:departmentName});
    }
    organisations.push({id,name,departments:safeDepartments});
  }
  if(!organisations.length)return null;
  const current=objectOf(body?.current);
  return {organisations,current:current?{organisation_id:current.organisation_id,department_id:current.department_id}:undefined};
}

const endpointGap=(path:string,error:unknown)=>error instanceof ApiError&&[404,405,501].includes(error.status)
  ?note(`This feature is not enabled on this deployment yet (${path}). Contact an administrator.`, 'warning')
  :null;
const failure=(action:string,error:unknown)=>{
  const gap=endpointGap(action,error);if(gap)return gap;
  return note(error instanceof ApiError&&error.status===429?'Too many attempts. Try again later.':`Couldn’t ${action}. Check the form and try again.`,'error');
};
const input=(label:string,type:'text'|'email'|'password',autocomplete:string,required=true)=>{
  const id=`self-serve-${label.toLowerCase().replace(/[^a-z0-9]+/g,'-')}`;
  const field=el('div',{class:'field'},el('label',{for:id},label));
  const control=el('input',{id,type,autocomplete,required}) as HTMLInputElement;field.append(control);
  return {field,control};
};
const card=(heading:string,...children:Node[])=>signedOutCard(undefined,el('h1',{},heading),...children);
const publicFrame=(heading:string,content:HTMLElement)=>{
  documentTitle(heading);
  const root=document.getElementById('app');if(!root)return null;
  const main=el('main',{id:'main',class:'login-layout','data-route-scope':'phone'},el('section',{class:'login-form-wrap'},content));root.replaceChildren(main);return main;
};
const submitState=(submit:HTMLButtonElement,on:boolean,words='Working…')=>{submit.disabled=on;submit.setAttribute('aria-busy',String(on));if(on)submit.dataset.before=submit.textContent||'';submit.textContent=on?words:(submit.dataset.before||submit.textContent||'');};
const safeRedirect=(value:unknown)=>{const path=sameOriginPath(value);if(path)location.assign(path);};

function signupPage(){
  const organisation=input('Organisation name','text','organization',true),department=input('First department name','text','organization',true),admin=input('Your name','text','name',true),email=input('Email','email','email',true);
  const status=el('div',{'aria-live':'polite'}),submit=el('button',{type:'submit',class:'button primary'},'Create organisation') as HTMLButtonElement;
  const form=el('form',{},organisation.field,department.field,admin.field,email.field,status,submit);
  form.addEventListener('submit',async event=>{event.preventDefault();status.replaceChildren();submitState(submit,true,'Creating…');
    try{
      const timezone=Intl.DateTimeFormat().resolvedOptions().timeZone||'UTC';
      const payload:SignupPayload={organisation_name:organisation.control.value.trim(),department_name:department.control.value.trim(),display_name:admin.control.value.trim(),email:email.control.value.trim(),timezone,week_start:6,terms_version:'terms-v1',privacy_version:'privacy-v1'};
      const result=parseSignupAccepted(await request<unknown>(SELF_SERVE_ENDPOINTS.signup,{method:'POST',body:JSON.stringify(payload)}));
      status.replaceChildren(note(`Signup request accepted. Check your email to verify the address. (${result.status})`,'success'));
    }catch(error){status.replaceChildren(failure(SELF_SERVE_ENDPOINTS.signup,error));}finally{submitState(submit,false);}
  });
  return card('Create your organisation',el('p',{},'Set up a secure workspace and become its first administrator.'),form);
}

function tokenPage(token:string){
  const status=el('div',{'aria-live':'polite'}),submit=el('button',{type:'submit',class:'button primary'},'Verify email') as HTMLButtonElement;
  const form=el('form',{},status,submit);
  form.addEventListener('submit',async event=>{event.preventDefault();status.replaceChildren();submitState(submit,true,'Verifying…');
    try{parseSignupVerification(await request<unknown>(SELF_SERVE_ENDPOINTS.verify,{method:'POST',body:JSON.stringify({token})}));status.replaceChildren(note('Email verified. Continue with first-admin onboarding.','success'));safeRedirect(`/onboarding?token=${encodeURIComponent(token)}`);}
    catch(error){status.replaceChildren(failure(SELF_SERVE_ENDPOINTS.verify,error));}finally{submitState(submit,false);}
  });
  return card('Verify your email',el('p',{},'Verify the address for this organisation before creating its first-admin workspace.'),form);
}

function onboardingPage(token:string){
  const admin=input('Admin display name','text','name',true),department=input('First department name','text','organization',true),status=el('div',{'aria-live':'polite'}),submit=el('button',{type:'submit',class:'button primary'},'Complete onboarding') as HTMLButtonElement;
  const form=el('form',{},admin.field,department.field,status,submit);
  form.addEventListener('submit',async event=>{event.preventDefault();status.replaceChildren();submitState(submit,true,'Saving…');
    try{const result=await request<PublicResult>(SELF_SERVE_ENDPOINTS.onboarding,{method:'POST',body:JSON.stringify({token,admin_name:admin.control.value.trim(),department_name:department.control.value.trim()})});status.replaceChildren(note('Onboarding is complete. You can now sign in.','success'));safeRedirect(result.next||'/');}
    catch(error){status.replaceChildren(failure(SELF_SERVE_ENDPOINTS.onboarding,error));}finally{submitState(submit,false);}
  });
  return card('Finish first-admin onboarding',el('p',{},'Choose the first department and the name colleagues will see.'),form);
}

/** Entry used by start.ts for signed-out public routes. */
export function publicSelfServePage(){
  const path=location.pathname.replace(/\/+$/,'')||'/',parts=path.split('/').filter(Boolean),query=new URLSearchParams(location.search);
  const content=parts[0]==='signup'?signupPage():parts[0]==='verify-email'?tokenPage(parts[1]||query.get('token')||''):parts[0]==='onboarding'?onboardingPage(query.get('token')||''):card('Page unavailable',note('That self-serve link is missing or no longer valid.','warning'));
  publicFrame(parts[0]==='signup'?'Create your organisation':parts[0]==='verify-email'?'Verify your email':parts[0]==='onboarding'?'Finish onboarding':'Page unavailable',content);
}

const contextButton=(organisation:ContextOrganisation,department:ContextDepartment,selected:boolean,close:()=>void,status:HTMLElement)=>{
  const b=el('button',{type:'button',class:'context-choice',role:'option','aria-selected':String(selected)},el('strong',{},organisation.name),el('small',{},department.name)) as HTMLButtonElement;
  b.addEventListener('click',async()=>{b.disabled=true;status.replaceChildren(note('Switching context…','info'));
    try{await request(SELF_SERVE_ENDPOINTS.switchContext,{method:'POST',body:JSON.stringify({organisation_id:organisation.id,department_id:department.id})});
      // A context switch changes every tenant-scoped read, cache, and live binding. Reload only after the server confirms it.
      clearSessionState();close();location.reload();
    }catch(error){b.disabled=false;status.replaceChildren(endpointGap(SELF_SERVE_ENDPOINTS.switchContext,error)||failure(SELF_SERVE_ENDPOINTS.switchContext,error));}
  });
  return b;
};

/** Account-menu opener. It renders only contexts returned by the server and never falls back to the current org/dept names. */
export function contextSwitcher(anchor:HTMLElement){
  popover(anchor,(panel,close)=>{
    const status=el('div',{'aria-live':'polite'},note('Loading accessible contexts…','info'));
    panel.append(el('div',{class:'popover-head'},el('strong',{},'Switch organisation or department')),status);
    void get<unknown>(SELF_SERVE_ENDPOINTS.contexts).then(raw=>{
      const data=normaliseContexts(raw);if(!data){status.replaceChildren(note('No accessible organisation or department contexts were returned.','warning'));return;}
      const list=el('div',{class:'context-choices',role:'listbox','aria-label':'Accessible organisation and department contexts'});
      let count=0;for(const organisation of data.organisations)for(const department of organisation.departments){
        const selected=String(data.current?.organisation_id||'')===organisation.id&&String(data.current?.department_id||'')===department.id;
        list.append(contextButton(organisation,department,selected,close,status));count++;
      }
      if(!count)status.replaceChildren(note('No accessible organisation or department contexts were returned.','warning'));else{status.replaceChildren();panel.append(list);}
    }).catch(error=>status.replaceChildren(endpointGap(SELF_SERVE_ENDPOINTS.contexts,error)||failure(SELF_SERVE_ENDPOINTS.contexts,error)));
  },{label:'Switch organisation or department',placement:'above-start'});
}

