/** Swap row status copy and actions, split from governance.ts so cold Requests does not load Review routes,
 *  Self-approval, or swap offer dialogs until a user actually opens one. */
import {button,CAPABILITY,confirmAction,dutySpanFormatter,formButton,notify} from './dom.js';
import {command,get} from './api.js';
import {lazy} from './lazy.js';
import {turnaroundWords} from './agenda.js';
import {swapDeclinedBy} from './review_facts.js';
import {TERMS} from './terms.js';
import type {Context} from './forms.js';
import type {RowAction} from './table_view.js';
import type {Row} from './types.js';

const governanceCode=lazy(()=>import('./governance.js'));
const permitted=(ctx:Context,...keys:string[])=>ctx.permits(...keys);
const zone=(ctx:Context)=>ctx.me.organisation.timezone;

// Date and time lead so a single-line select on a phone always shows when the duty is, even with a long clinic name.
// Same-day duties show the date once: "1 Dec 2026 08:00–16:00 · QA day shift · Treatment area".
export function assignmentLabel(ctx:Context,a:Row,span=dutySpanFormatter(zone(ctx))){
  const label=`${span(a.start,a.end)} · ${a.type} · ${a.location}`;
  if(!a.segments?.length)return label;
  const presence=a.segments.map((part:Row)=>span(part.start,part.end)).join('; ');
  return `${label} · presence ${presence} (gaps remain reserved)`;
}

/** `allowed_kinds`: the kinds the department allows now (sent by newer servers, maintenance); else the department record says. */
export type SwapOptions={assignments:Row[];recipients:Row[];assignments_partial:boolean;recipients_partial:boolean;allowed_kinds?:string[];no_eligible_recipients_reason?:string|null};
/** Your own future published duties and the colleagues you may offer one to. */
export const swapOptions=()=>get<SwapOptions>('/api/swaps/options');
/** maintenance: for one duty, each colleague with `eligible` and a plain `message`; for a swap, the return duties likewise. */
export const swapChoices=(q:Record<string,string>)=>get<SwapOptions>('/api/swaps/options?'+new URLSearchParams({kind:'exchange',...q}));

export type SwapHistoryEvent={action:string;reason?:string|null;actor?:string|null;actor_person_id?:string|null};
/** What happens next on a swap and who it waits on (the status tip and the side panel). */
export const swapNext=(r:Row,ctx?:Context,history?:readonly SwapHistoryEvent[])=>{
  const declined=swapDeclinedBy(r,history);
  if(declined)return ctx?.me.person_id&&r.recipient_person_id===ctx.me.person_id?'You declined this swap offer':`Declined by ${declined}`;
  // Its end as it was recorded: the real reason, not one read from the clock.
  const end=({withdrawn:'swap.ended',expired:'swap.expired'} as Record<string,string>)[r.effective_status],ended=end&&history?.find(e=>e.action===end||end==='swap.ended'&&e.action==='swap.superseded');
  if(ended&&ended.reason)return ended.reason;
  if(r.effective_status==='offered'&&r.open_offer&&!r.recipient_person_id){
    if(r.audience_failed)return 'Withdraw this offer and offer it again to retry';
    // F12: the server found nobody to tell; never "waiting" for a colleague who cannot exist.
    // SW-03: one sentence (the status word already says nobody can take it); the server's per-colleague refusal is not
    // repeated, as it speaks of "the person taking this duty" when there is none.
    if(r.no_eligible_recipients)return 'Withdraw it and ask your coordinator to find cover';
    return r.audience_pending?'Checking eligibility before notifying colleagues'
      :`Waiting for an eligible colleague to ${r.kind==='give'?'accept this duty':'offer a duty in return'}`;
  }
  // Whose turn it is is the status word ("Waiting for your reply", "Waiting for Staff 02(test)"): this line names only the step.
  return (({
  // Said to whoever's step it is; the one who asked reads what the colleague does.
  offered:ctx?.me.identity_id&&r.proposer_id===ctx.me.identity_id?r.kind==='give'?'They accept or decline it':'They choose a duty to give you'
    :r.kind==='give'?'Accept the duty':'Offer a duty in return',
  counteroffered:r.kind==='give'?'Confirm the hand-over':'Confirm the pair',
  accepted:r.prepare_refusal?`Not prepared automatically. ${r.prepare_refusal.message}`:'Both agreed; a coordinator prepares the rota change',
  reviewing:r.publish_refusal?`Approved, but not published automatically. ${r.publish_refusal.message}`:'The rota change is waiting for independent approval',
  published:'Published in the rota',expired:r.confirmed_at?'Not approved before the first duty began; the published rota counts':'Nobody acted before it expired',stale:'The rota changed since this was offered',
  access_revoked:'One person no longer has access',withdrawn:'Withdrawn before it was published',rejected:'Closed by a coordinator or approver',
} as Record<string,string>)[r.effective_status]||'');};

/** Declining also archives the swap's unpublished rota change (issue 2740), so nothing is left to overlap the next swap. */
export const declineSwap=(ctx:Context,row:Row)=>confirmAction('Decline swap request','Close this request without changing published duties. Both people are told.',async reason=>{
  await command('swap.reject',{reason},row.id,row.revision);notify('Swap declined.');await ctx.refresh();},'Decline swap');

/** The next steps on a swap for this person: a button for what waits on them, the rest in the row menu. Both people must
 *  agree; either can withdraw before publication. */
export function swapActions(ctx:Context,row:Row):{buttons:HTMLElement[];menu:RowAction[]}{
  const staff=permitted(ctx,CAPABILITY.STAFF)&&ctx.me.staff_swap_access;
  const state=row.effective_status,open=['offered','counteroffered','accepted','reviewing'].includes(state),out:HTMLElement[]=[];
  // The invited colleague, or anyone the open offer is shown to (the server lists it only to eligible colleagues).
  const unclaimed=row.open_offer&&!row.recipient_person_id&&row.proposer_id!==ctx.me.identity_id;
  const give=row.kind==='give',recipient=staff&&state==='offered'&&(row.recipient_person_id===ctx.me.person_id||unclaimed);
  // A give-away is taken as it is; an exchange needs one of the recipient's own duties in return.
  if(recipient&&give){const gap=turnaroundWords(row.viewer_turnaround,{includeIsolated:true});out.push(formButton(TERMS.acceptDuty,()=>confirmAction(TERMS.acceptDuty,
    `You would take ${assignmentLabel(ctx,row.offered_assignment)} and give nothing in return.${gap?` Your turnaround: ${gap}.`:''} ${row.proposer_name} confirms next, then a coordinator updates the rota.`,async reason=>{
      await command('swap.accept',{reason},row.id,row.revision);notify('Accepted. They confirm next, then a coordinator updates the rota.');await ctx.refresh();
    },TERMS.acceptDuty,undefined,true,false,'Reason',true),'secondary small'));}  // #1360: an optional note, stored as typed
  if(recipient&&!give)out.push(button(TERMS.offerInReturn,async()=>{
    // The offered duty in full (participation, overtime) and your own duties to choose from.
    const [{counterofferForm},full,options]=await Promise.all([governanceCode.load(),get<{swap:Row}>('/api/swaps/'+row.id),swapChoices({swap_id:row.id}).catch(()=>swapOptions())]);
    counterofferForm(ctx,full.swap,options.assignments);},'secondary small'));
  if(staff&&row.proposer_id===ctx.me.identity_id&&state==='counteroffered')out.push(formButton('Confirm swap',()=>confirmAction('Confirm swap',
    `${give?`${row.recipient_name} takes ${assignmentLabel(ctx,row.offered_assignment)}; you receive no duty in return`:`Your received duty: ${assignmentLabel(ctx,row.counteroffered_assignment)}`}. Other offers for ${give?'this duty':'these duties'} end. The published rota remains unchanged until independent approval and publication.`,async reason=>{
      const done=(await command('swap.confirm',{reason},row.id,row.revision)).swap;
      notify(done?.effective_status==='reviewing'?'Swap confirmed. The rota change was prepared and sent for independent approval.'
        :done?.prepare_refusal?`Swap confirmed, but not prepared automatically. ${done.prepare_refusal.message}`:'Swap confirmed. A coordinator prepares the rota change next.');
      await ctx.refresh();
    },'Confirm swap',undefined,true,false,'Reason',true),'secondary small'));  // #1360: an optional note, stored as typed
  if(permitted(ctx,CAPABILITY.COORDINATOR)&&state==='accepted')out.push(formButton('Prepare amendment',async()=>{const {prepareForm}=await governanceCode.load();prepareForm(ctx,row);},'secondary small'));
  if(permitted(ctx,CAPABILITY.COORDINATOR,CAPABILITY.APPROVER)&&row.workspace_id)out.push(button('Open rota',()=>{ctx.setWorkspace(row.workspace_id);ctx.navigate('schedule');},'secondary small'));
  const menu:RowAction[]=[];
  if(staff&&open&&(row.proposer_id===ctx.me.identity_id||(row.recipient_person_id===ctx.me.person_id&&(!row.recipient_id||row.recipient_id===ctx.me.identity_id)))){
    const declining=state==='offered'&&row.recipient_person_id===ctx.me.person_id&&row.proposer_id!==ctx.me.identity_id;
    menu.push({label:declining?'Decline offer':'Withdraw from swap',icon:'close',danger:true,run:()=>confirmAction(
      declining?'Decline swap offer':'Withdraw from swap',
      row.open_offer&&!row.recipient_person_id?'The offer stops and your duty stays as published.':'The swap stops and both duties stay as published. Your colleague is told.',
      async reason=>{await command('swap.withdraw',{reason},row.id,row.revision);notify(declining?'Offer declined.':'Swap withdrawn.');await ctx.refresh();},
      declining?'Decline offer':'Withdraw',undefined,true)});
  }
  if(permitted(ctx,CAPABILITY.COORDINATOR,CAPABILITY.APPROVER)&&open)menu.push({label:'Decline swap',icon:'close',danger:true,run:()=>declineSwap(ctx,row)});
  return {buttons:out,menu};
}
