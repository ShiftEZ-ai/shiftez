/** Contact types' words and who sees one, in one place (D68). Labels are keyed by the contract's values, so a new kind
 *  or visibility mode fails the build here; the rows themselves (names, order, visibility) are configuration. */
import {roleLabel,grants,CAPABILITY,departmentToday} from './dom.js';
import {DEFAULT_CONTACT_TYPES,type ContactTypeInput,type ContactVisibility,type VisibleContact} from './generated.js';

export const CONTACT_KINDS:Record<ContactTypeInput['kind'],string>={phone:'Phone',pager:'Pager',extension:'Extension',email:'Email'};
/** Default labels for legacy contact fields, read from the contract's DEFAULT_CONTACT_TYPES (single source). */
export const DEFAULT_LEGACY_CONTACT_LABELS:Readonly<Record<string,string>>=Object.fromEntries(
  DEFAULT_CONTACT_TYPES.filter(t=>t.legacy_field).map(t=>[t.legacy_field,t.name]));
export type ContactTypeLabelSource={legacy_field?:string|null;name?:string;active?:boolean;starts_on?:string|null;ends_on?:string|null};
const contactTypeActive=(t:ContactTypeLabelSource,day:string)=>
  t.active!==false&&(!t.starts_on||t.starts_on<=day)&&(!t.ends_on||t.ends_on>day);
export type ContactAutocomplete='off'|'email'|'tel'|'tel-extension';
/** WCAG 2.2 SC 1.3.5 (H98): HTML autofill tokens for a person's own contact values, keyed by the contract's kinds. */
export const CONTACT_AUTOCOMPLETE:Record<ContactTypeInput['kind'],ContactAutocomplete>={phone:'tel',pager:'off',extension:'tel-extension',email:'email'};
/** Only a person's own contact field takes an autofill token; another person's always stays 'off'. */
export const contactAutocomplete=(kind:ContactTypeInput['kind'],own:boolean):ContactAutocomplete=>own?CONTACT_AUTOCOMPLETE[kind]||'off':'off';
export const CONTACT_VISIBILITY:Record<NonNullable<ContactVisibility['mode']>,string>={everyone:'Everyone',roles:'Chosen roles',self_and_admins:'Only the person and admins'};
/** "Everyone", "Coordinator, Admin" or "Only the person and admins": who sees a contact type. */
export const contactAudience=(v:ContactVisibility|undefined)=>v?.mode==='roles'?(v.roles||[]).map(roleLabel).join(', ')||'Nobody':CONTACT_VISIBILITY[v?.mode||'self_and_admins'];
/** One contact-type label everywhere (People list and person card): prefers the disclosed contact's configured name. */
/** A contact as links, one for each number: the target is the server's (services/contacts.py dial_target), never made here. A
 *  number without one, or one that is not the number shown, is words. */
export function contactLinks(contacts:Iterable<Pick<VisibleContact,'legacy_field'|'value'|'dial_target'|'dial_parts'>>|null|undefined,legacyField:string,shown:unknown):{value:string;target:string|null}[]{
  const value=String(shown||'').trim();
  if(!value)return [];
  const c=[...(contacts||[])].find(x=>x.legacy_field===legacyField&&x.value.trim()===value);
  return (c?.dial_parts?.length?c.dial_parts:[{value,dial_target:c?.dial_target}]).map(p=>({value:p.value,target:p.dial_target||null}));
}
export const contactTypeLabel=(c:Pick<VisibleContact,'name'>|null|undefined,fallback='')=>c?.name?.trim()||fallback;
/** Resolve the configured label for a legacy contact field (work_phone, work_extension, …) from disclosed contacts or
 *  active contact-type rows, falling back to the contract's default contact-type name so People, the person form, bulk
 *  diffs and the person card always label the same number identically. */
export function legacyContactLabel(legacyField:string,contacts:Iterable<Pick<VisibleContact,'legacy_field'|'name'>>=[],
    types:readonly ContactTypeLabelSource[]=[],fallback=DEFAULT_LEGACY_CONTACT_LABELS[legacyField]||'',day=departmentToday()){
  for(const c of contacts)if(c.legacy_field===legacyField&&c.name?.trim())return c.name.trim();
  const configured=types.find(t=>t.legacy_field===legacyField&&contactTypeActive(t,day)&&t.name?.trim());
  return configured?.name?.trim()||fallback;
}
/** Whether a reader sees a type, as the server's disclosure filter reads its visibility (services/contacts.py
 *  `permits`; tests/test_client_contacts.py keeps them equal). Only offers an empty contact for editing: the server
 *  checks every read and save itself. */
export function contactVisibleTo(v:ContactVisibility|undefined,reader:{roles:readonly string[];person_id?:string|null},personId:string){
  // A linked person always sees their own value (6ab444a2e); the mode only narrows what others see.
  if(reader.person_id&&reader.person_id===personId)return true;
  const mode=v?.mode||'self_and_admins';
  return mode==='everyone'||mode==='roles'&&reader.roles.some(r=>(v?.roles||[]).includes(r as never))
    ||mode==='self_and_admins'&&grants(reader.roles,CAPABILITY.ADMIN);
}
