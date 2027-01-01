// Whose decision a review or a swap waits for, without the pages that take it (governance.ts).
import {notify,roleLabel,CAPABILITY,roleForCapability} from './dom.js';
import type {ApprovalWarning} from './generated.js';
import type {Row,WorkspaceData} from './types.js';
import type {SwapHistoryEvent} from './governance.js';

export const reviewWarningText=(warning:ApprovalWarning)=>[warning.message,warning.suggestion].filter(Boolean).join(' ');

/** A blocked review is still saved. Preserve Undo and keep the next action visible until dismissed. */
export function notifyReview(warning:ApprovalWarning|undefined,saved:string,action?:Parameters<typeof notify>[2]){
  if(!warning)return notify(saved,'success',action);
  const message=(saved.endsWith('.')?saved:saved+'.')+' '+reviewWarningText(warning);
  return notify(message,'warning',action,undefined,undefined,{stay:true,undoOnWarning:true});
}

export const APPROVER_ROLE=roleForCapability(CAPABILITY.APPROVER),PROGRAMME_LEAD_ROLE=roleForCapability(CAPABILITY.PROGRAMME_LEAD);
/** `summary`: the rota as Submit showed it (app.ts rotaReviewSummary, SR-32), drawn into the form, for a whole rota and
 *  a published change alike. It may answer what Approve adds (acknowledged gaps, D3): `gaps` decided, sent as its `payload`; with gaps the
 *  reason is required and Approve says how many and is pressed twice. */
/** SX-01 (maintenance): the server's decision facts for the reader (`review_progress.can_decide`, the step's
 *  `can_decide_as_self` and the live delegations it may act under), the same ones approve_step enforces. */
export const decidesStep=(data?:Pick<WorkspaceData,'review_progress'>|null)=>data?.review_progress?.can_decide===true;
/** Who reviews the pending step, said to someone who does not decide it (never an empty dialog, never silence). */
export function notDecider(data:WorkspaceData){const pending=data.review_progress?.pending_step;
  notify(`This step is reviewed by ${roleLabel(String(pending?.role||APPROVER_ROLE))}${pending?.escalation_role?' (or '+roleLabel(String(pending.escalation_role))+' once escalated)':''}.`,'warning');}
/** Who declined a swap when the invited colleague closed it instead of the proposer withdrawing it.
 *  Checks server-projected fields when present, else the swap's own history from GET /api/requests/all?id=
 *  where the closing swap.withdraw actor differs from the swap.offered actor. Null on self-withdrawal. */
export function swapDeclinedBy(r:Row,history?:readonly SwapHistoryEvent[]):string|null{
  if((r.effective_status||r.status)!=='withdrawn')return null;
  if(r.declined_by_name)return String(r.declined_by_name);
  if(r.declined_by&&(r.declined_by===r.recipient_person_id||r.declined_by===r.recipient_id))return String(r.recipient_name||'Colleague');
  if(r.withdrawn_by&&r.proposer_id&&r.withdrawn_by!==r.proposer_id&&r.withdrawn_by!==r.proposer_person_id)
    return String(r.withdrawn_by_name||r.recipient_name||'Colleague');
  if(!history?.length)return null;
  const closed=[...history].reverse().find(e=>e.action==='swap.withdraw'||e.action==='swap.withdrawn');
  if(!closed?.actor)return null;
  const offered=history.find(e=>e.action==='swap.offered');
  const proposer=offered?.actor||r.proposer_name;
  if(!proposer||closed.actor===proposer)return null;
  return String(r.recipient_name||closed.actor);
}
