import {ApiError,request} from './api.js';
import {documentTitle} from './brand.js';
import {check,el,field,note,select,signedOutCard,timeZoneChoices,WEEKDAYS} from './dom.js';
import type {OrganisationSignupAccepted,OrganisationSignupInput,OrganisationSignupVerification,OrganisationSignupVerificationInput} from './generated.js';
import {busy,READ_TIMEOUT,skeleton} from './loading.js';
import {accepted,adminInvitation,signupConflict} from './signup_policy.js';
import {signupPolicy} from './sign_in.js';

const post=(body:OrganisationSignupInput|OrganisationSignupVerificationInput):RequestInit=>({
  method:'POST',body:JSON.stringify(body),redirect:'error',signal:AbortSignal.timeout(READ_TIMEOUT),
});

const heading=el('h1',{tabindex:-1});
const panel=el('div');

function show(title:string,...content:HTMLElement[]){
  documentTitle(title);
  heading.textContent=title;
  panel.replaceChildren(...content);
  heading.focus();
}

function renew(message:string){
  show('Email verification',note(message,'warning'),el('a',{class:'button primary',href:'/signup'},'Request a new link'));
}

function verification(token:string){
  const failed=(message:string)=>show('Email verification',note(message,'error'));
  if(!token){renew('This link is incomplete. Open the full link in your email.');return;}
  const verify=el('button',{type:'button',class:'button primary'},'Verify email');
  show('Verify your email',verify);
  // A lost response can mean the organisation already exists. Never replay this submission.
  verify.addEventListener('click',async()=>{
    const end=busy(verify,'Verifying…');
    try{
      const result=await request<OrganisationSignupVerification>('/api/signup/verify',post({token}));
      const path=adminInvitation(result,location.origin,token);
      if(path)location.replace(path);
      else failed('The account invitation is missing or invalid. Contact support for a new invitation.');
    }catch(e){
      if(await recoverSignup(e))return;
      if(e instanceof ApiError&&e.code==='SIGNUP_TOKEN_USED')failed('This link has already been used. Sign in or contact support.');
      else if(e instanceof ApiError&&['SIGNUP_TOKEN_EXPIRED','SIGNUP_TOKEN_INVALID'].includes(e.code))renew('This link has expired or is invalid.');
      else failed('We couldn’t confirm verification. Contact support before trying again.');
    }finally{await end();}
  },{once:true});
}

function consent(label:string,url:string){
  const box=check('I accept the '+label);
  box.input.required=true;
  box.input.autocomplete='off';
  const link=el('a',{href:url,target:'_blank',rel:'noopener noreferrer'},'Read '+label);
  return {input:box.input,wrap:el('div',{},link,box.wrap)};
}

function unavailable(){
  show('Signup unavailable',note('Organisation signup is unavailable. Try again later.','warning'));
}

async function recoverSignup(error:unknown,previous?:OrganisationSignupInput){
  if(!(error instanceof ApiError))return false;
  if(error.code==='SIGNUP_DISABLED'){unavailable();return true;}
  const message=signupConflict(error.status,error.code);
  if(!message)return false;
  // Reload only the public policy. Verification never carries its token into recovery.
  await loadSignup('',message,previous);
  return true;
}

export function publicSelfServePage(token:string){
  const card=signedOutCard(undefined,heading,panel,el('a',{class:'button secondary',href:'/'},'Go to sign-in'));
  document.querySelector('#app')!.replaceChildren(el('main',{id:'main',class:'login-layout'},
    el('section',{class:'login-form-wrap'},card)));
  return loadSignup(token);
}

async function loadSignup(token:string,message?:string,previous?:OrganisationSignupInput){
  const verifying=location.pathname==='/verify-email';
  const title=verifying?'Verify your email':'Create your organisation';
  show(title,skeleton('lines','Loading signup…'));
  const policy=await signupPolicy();
  if(!policy){unavailable();return;}
  if(verifying)return message?renew(message):verification(token);

  const organisation=field('Organisation name','text',previous?.organisation_name,{required:true,autocomplete:'organization'});
  const department=field('First department name','text',previous?.department_name,{required:true,autocomplete:'off'});
  const admin=field('Your name','text',previous?.display_name,{required:true,autocomplete:'name'});
  const email=field('Email','email',previous?.email,{required:true,autocomplete:'email'});
  const local=previous?.timezone||Intl.DateTimeFormat().resolvedOptions().timeZone||'UTC';
  const timezone=select('Time zone',timeZoneChoices(local),local);
  const terms=consent('terms of use',policy.terms_url),privacy=consent('privacy policy',policy.privacy_url);
  const error=el('div',{id:'login-error','aria-live':'assertive'});
  const submit=el('button',{type:'submit',class:'button primary'},'Send verification email');
  const form=el('form',{},message?note(message,'warning'):null,organisation.wrap,department.wrap,admin.wrap,email.wrap,
    timezone.wrap,el('span',{class:'hint'},'Week starts on '+WEEKDAYS[policy.week_start]),terms.wrap,privacy.wrap,error,submit);
  show(title,form);
  form.addEventListener('submit',async event=>{
    event.preventDefault();
    if(submit.disabled||!form.reportValidity()||!terms.input.checked||!privacy.input.checked)return;
    const payload:OrganisationSignupInput={
      organisation_name:organisation.input.value.trim(),department_name:department.input.value.trim(),
      display_name:admin.input.value.trim(),email:email.input.value.trim(),timezone:timezone.input.value,
      week_start:policy.week_start,terms_version:policy.terms_version,privacy_version:policy.privacy_version,
      accepted_terms:true,accepted_privacy:true,
    };
    error.replaceChildren();
    const end=busy(submit,'Sending…');
    try{
      const reply=await request<OrganisationSignupAccepted>('/api/signup',post(payload));
      if(!accepted(reply))throw new Error();
      show('Check your email',note('Open the verification link in your email to finish setting up your organisation.','success'));
    }catch(e){
      if(await recoverSignup(e,payload))return;
      error.replaceChildren(note(e instanceof ApiError&&e.code==='SIGNUP_DELIVERY_UNAVAILABLE'?
        'We couldn’t confirm email delivery. Check your inbox before requesting another link.':
        e instanceof ApiError&&e.status===503?'The service is unavailable. Try again later.':
        e instanceof ApiError&&e.status===429?'Too many attempts. Try again later.':
        e instanceof ApiError&&e.status===422?'Check the names, email address and time zone.':'We couldn’t confirm delivery. Check your inbox before trying again.','error'));
    }finally{await end();}
  });
}
