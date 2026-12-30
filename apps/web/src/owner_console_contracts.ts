import {SUPPORT_HOURS,type SupportRequest} from './generated.js';

export const OWNER_CONSOLE_ENDPOINTS={
  overview:'/api/console/overview',
  usage:'/api/platform/organisations/usage',
  residency:'/api/platform/organisations/residency',
  entitlementOverride:'/api/platform/organisations/{organisation_id}/entitlements/override',
  stepUp:'/api/auth/step-up',
} as const;

export type SupportRequestFields={departmentId:string;hours:number;ticket:string;justification:string};

export function isMissingOwnerEndpoint(error:unknown):boolean{
  if(!error||typeof error!=='object')return false;
  const value=error as {status?:unknown;code?:unknown};
  return value.status===404||value.status===405||value.code==='NOT_FOUND';
}

/** Build the exact support contract accepted by the existing platform API.
 * Ticket and justification remain bound to the audited `reason` field until the API exposes separate fields. */
export function supportRequestBody(fields:SupportRequestFields):SupportRequest{
  const departmentId=fields.departmentId.trim(),ticket=fields.ticket.trim(),justification=fields.justification.trim();
  if(!departmentId)throw new Error('Choose a department for support access.');
  if(!ticket)throw new Error('Enter a ticket or case reference.');
  if(!justification)throw new Error('Enter a justification for support access.');
  if(!(SUPPORT_HOURS as readonly number[]).includes(fields.hours))throw new Error('Choose a supported support duration.');
  const reason=`Ticket: ${ticket}\nJustification: ${justification}`;
  if(reason.length>500)throw new Error('Keep the ticket and justification within 500 characters.');
  return {department_id:departmentId,hours:fields.hours,reason};
}
