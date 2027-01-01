// Which inbox messages are new, and which receipts are sent: kept on every page without the notification settings
// (notifications.ts).
import {LOCK_SCREEN_CHOICES} from './settings_defs.js';
import type {Detail} from './pwa.js';
import type {ReceiptOutcome,ReceiptSends,InboxAlertState,InboxAlertItem} from './notifications.js';

export const DETAILS:{value:Detail;label:string}[]=LOCK_SCREEN_CHOICES;
/** The inbox's unread count in words, the one source for the bell (its number, name and tooltip) and the inbox's own
 *  counts: the server's unread total (the pulse's `unread`, the list's `unread_total`), never the rows one page holds
 *  (maintenance: the bell said 525 while the first page of 100 said 100). */
export const unreadCount=(n:number)=>({text:n>99?'99+':String(n),label:n?`${n.toLocaleString()} unread`:'All caught up'});
const MAX_ANNOUNCED_IDS=500;
export function freshInboxAlerts():InboxAlertState{
  return {seen:null,toasted:null,readSeq:0,settledSeq:0,announced:new Set()};
}
/** Record an authoritative unread baseline (boot's pulse, the bell menu, or a mark-read reply), superseding earlier reads. */
export function setInboxBaseline(state:InboxAlertState,unread:number|null){
  state.seen=unread;
  state.toasted=unread;
  state.settledSeq=++state.readSeq;
}
/** Update the seen unread count for a live pulse; return rise metadata only when unread rose above the prior baseline. */
export function beginInboxRise(state:InboxAlertState,unread:number):{before:number;seq:number}|null{
  const before=state.seen;
  // A first pulse or a drop in unread supersedes any pre-drop in-flight read so a late reply cannot raise `toasted` above `seen`.
  if(before===null||unread<before){setInboxBaseline(state,unread);return null;}
  state.seen=unread;
  if(unread===before){if(state.toasted===null||unread<state.toasted)state.toasted=unread;return null;}
  if(state.toasted===null)state.toasted=before;
  return {before,seq:++state.readSeq};
}
/** Roll back `seen` when a rise's notification read fails so a later pulse retries it, unless a newer pulse or read moved on. */
export function failInboxRise(state:InboxAlertState,seq:number,unread:number,before:number){
  if(seq<=state.settledSeq)return;
  if(state.seen===unread)state.seen=state.toasted??before;
}
/** Select newly arrived unread notifications (oldest first) from a rise's server reply without mutating the caller's list,
 *  re-toasting pre-baseline unread rows, or duplicating items already announced by an overlapping read.
 *  A short prefix that cannot cover the rise returns null without settling it, so the full page can decide. */
export function takeInboxArrivals<T extends InboxAlertItem>(
  state:InboxAlertState,seq:number,pulseUnread:number,reply:{notifications:readonly T[];unread_total?:number;has_more?:boolean},
  prefix=false,
):T[]|null{
  if(seq<=state.settledSeq)return [];
  const replyUnread=typeof reply.unread_total==='number'?reply.unread_total:pulseUnread;
  const baseline=state.toasted??pulseUnread;
  const count=Math.max(0,replyUnread-baseline);
  const fresh:T[]=[];
  if(count)for(const item of reply.notifications){
    if(item.read_at||item.acknowledged_at)continue;
    const id=item.id!=null?String(item.id):'';
    if(id&&state.announced.has(id))continue;
    fresh.push(item);
    if(fresh.length>=count)break;
  }
  if(prefix&&fresh.length<count&&reply.has_more!==false)return null;
  state.settledSeq=seq;
  state.toasted=Math.max(baseline,replyUnread);
  if(state.seen!==null&&state.toasted>state.seen)state.seen=state.toasted;
  for(const item of fresh){
    if(item.id==null)continue;
    state.announced.add(String(item.id));
    if(state.announced.size>MAX_ANNOUNCED_IDS){
      const oldest=state.announced.values().next().value;
      if(oldest!==undefined)state.announced.delete(oldest);
    }
  }
  return fresh.reverse();
}
export const freshReceiptSends=():ReceiptSends=>({latest:new Map(),seq:0});
/** The one acknowledgement step for opening a notification and for Home marking its notices read: the items stay unread
 *  and pending until the server's reply names each one as recorded (`recorded`, by id). A refusal, no answer, or a reply
 *  that leaves an item out returns it in `failed`, still unread, for the caller to say so and offer Retry; it never
 *  throws. Only an item's latest send decides it: an earlier send's late reply neither confirms nor fails an item sent
 *  again since, so it is in neither list. */
export async function sendReceipts<T>(state:ReceiptSends,ids:readonly string[],send:()=>Promise<T>,
  recorded:(reply:T)=>Iterable<string>):Promise<ReceiptOutcome<T>>{
  const seq=++state.seq;
  for(const id of ids)state.latest.set(id,seq);
  const out:ReceiptOutcome<T>={confirmed:[],failed:[]};
  try{out.reply=await send();}catch(e){out.error=e;}
  const done=new Set(out.reply===undefined?[]:recorded(out.reply));
  for(const id of ids){
    if(state.latest.get(id)!==seq)continue;
    state.latest.delete(id);
    (done.has(id)?out.confirmed:out.failed).push(id);
  }
  return out;
}
