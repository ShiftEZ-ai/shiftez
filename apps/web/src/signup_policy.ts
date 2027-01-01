import type {OrganisationSignupAccepted,OrganisationSignupPolicy,OrganisationSignupVerification} from './generated.js';

type Published={ [K in keyof OrganisationSignupPolicy]-?: NonNullable<OrganisationSignupPolicy[K]> };

function publishedDocument(value:unknown){
  if(typeof value!=='string'||value.length>2048||!/^https:\/\/[^/]/.test(value)||/[\s\x00-\x1f\x7f@?#\\]/.test(value))return false;
  try{
    const url=new URL(value);
    return !!url.hostname&&url.port!=='0'&&!url.pathname.split('/').at(-1)?.includes(';');
  }catch{return false;}
}
const version=(value:unknown)=>typeof value==='string'&&/^[^\s\x00-\x1f\x7f]{1,80}$/.test(value);
export function publishedPolicy(p:OrganisationSignupPolicy|null):p is Published{
  return p?.available===true&&version(p.terms_version)&&version(p.privacy_version)
    &&publishedDocument(p.terms_url)&&publishedDocument(p.privacy_url)
    &&typeof p.week_start==='number'&&Number.isInteger(p.week_start)&&p.week_start>=0&&p.week_start<=6
    &&typeof p.verification_hours==='number'&&Number.isInteger(p.verification_hours)&&p.verification_hours>=1&&p.verification_hours<=168;
}

const uuid=(id:unknown)=>typeof id==='string'&&/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(id);

export function accepted(reply:OrganisationSignupAccepted){
  return reply?.status==='accepted'&&Object.keys(reply).length===1;
}

/** Only policy conflicts can restart signup. Never display the server's account or setting details. */
export function signupConflict(status:number,code:string){
  if(status!==409)return null;
  if(code==='SIGNUP_CONSENT_STALE')return 'The terms or privacy policy changed. Review and accept both again to request a new link.';
  if(code==='SETTING_LOCKED'||code==='TRIAL_UNAVAILABLE')return 'Signup settings changed. Review the details and accept both policies again to request a new link.';
  return null;
}

/** Accept only the exact credential path issued by the account invite service. Match the raw
 *  spelling as well, so URL normalisation cannot turn a traversal or credentials into a match. */
export function adminInvitation(result:OrganisationSignupVerification,origin:string,spent:string){
  if(result?.status!=='promoted'||!uuid(result.organisation_id)||!uuid(result.department_id))return null;
  const link=result.admin_invite_link;
  if(typeof link!=='string')return null;
  const path=link.startsWith(origin)?link.slice(origin.length):link;
  const token=/^\/invite\/([A-Za-z0-9_-]{43})$/.exec(path)?.[1];
  return token&&token!==spent?path:null;
}
