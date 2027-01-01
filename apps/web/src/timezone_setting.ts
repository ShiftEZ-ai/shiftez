/** Read access comes from the session. Edit access and the revision come from the requested row. */
import type {DisplayTimezoneInput,EffectiveDisplayTimezone as Setting} from './generated.js';
import type {Me} from './types.js';

export type Scope=DisplayTimezoneInput['scope_type'];
export const scopeNames={user:'My account',organisation:'Organisation',department:'Department',location:'Location'} satisfies Record<Scope,string>;

export function readableScopes(me:Me):Scope[]|undefined {
  const scopes=me.display_timezone_read_scopes;
  if(!Array.isArray(scopes))return undefined;
  return (Object.keys(scopeNames) as Scope[]).filter(scope=>scopes.includes(scope));
}

export function checkSetting(row:Setting,scope:Scope,id:string){
  if(row?.setting_key!=='timezone'||row.requested_scope_type!==scope||row.requested_scope_id!==id||
    typeof row.value!=='string'||!row.value.trim()||!row.scope_id||!(row.scope_type==='system'||Object.hasOwn(scopeNames,row.scope_type))||row.source!==row.scope_type+':'+row.scope_id||
    row.requested_state===undefined||row.floor===undefined||typeof row.legacy_fallback!=='boolean'||!Array.isArray(row.allowed_actions)||
    !Number.isSafeInteger(row.revision)||row.revision<1)
    throw new Error('The server did not confirm this timezone. Reload and try again.');
  return row;
}

export function timezoneActions(row:Setting){
  return row.state==='locked'||row.locked_by||row.floor?.active?[]:row.allowed_actions;
}

export function timezoneInput(row:Setting,state:DisplayTimezoneInput['state'],reason:string,value?:string):DisplayTimezoneInput {
  if(!timezoneActions(row).includes(state)||state==='override'&&!value)
    throw new Error('This change is unavailable. Check the current timezone.');
  return {scope_type:row.requested_scope_type,scope_id:row.requested_scope_id,state,reason,
    ...(state==='override'?{value}:{})};
}
