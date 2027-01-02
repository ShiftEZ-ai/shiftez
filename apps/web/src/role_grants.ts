import {EXPLICIT_ROLES,ROLE_GRANT_PERMISSIONS,PERMISSIONS,ROLE_LABELS} from './generated.js';
import {CAPABILITY,grants,onlyHolders,type RoleName} from './dom.js';

/** Why these roles may not give (or take back) a role, in words, or '' when they may: the server's rule
 *  (apps/api/services/access.py require_role_change) reads from the contract. A role that cannot be given is
 *  shown with this reason, never left out. */
export function grantRefusal(role:RoleName,roles:readonly string[]):string{
  const permission=ROLE_GRANT_PERMISSIONS[role];
  const holders:readonly string[]=PERMISSIONS[permission];
  if(holders.some(r=>roles.includes(r)))return '';
  const who=holders.map(r=>ROLE_LABELS[r as keyof typeof ROLE_LABELS]??r).join(' or ');
  return `Only ${/^[AEIOU]/.test(who)?'an':'a'} ${who} can grant this`;
}

/** accounts.issue_link checks the new grants too. Granting a protected role before acceptance revokes the link. */
export function inviteRefusal(role:RoleName,roles:readonly string[]):string{
  const refusal=grantRefusal(role,roles);
  if(refusal||!EXPLICIT_ROLES.some(r=>r===role)||grants(roles,CAPABILITY.ACCESS_SYSTEM_ROLES))return refusal;
  return onlyHolders(CAPABILITY.ACCESS_SYSTEM_ROLES,'can invite with this role')+
    ' Invite without roles, then use “Give a role” after they accept.';
}
