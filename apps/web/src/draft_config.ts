/** This rota's configuration (issues 195, 199, 2340): how one draft item's facts read in the panel. Pure, for Node tests.
 *  "Differs from the department" (this rota's value is not the department's current value) and "Department changed"
 *  (the department's value moved since capture or the item's last Use default, and is not kept) are separate server
 *  facts. Each word, filter and count here reads exactly one of them, so a kept item still says it differs, and says
 *  "Department changed" again after the department's next change, when the server stops counting it as kept. */
import type {BadgeTone} from './dom.js';

// ponytail: the item read (workspace.input.preview, issue 195) has no generated row type yet, so these are only the
// facts this module reads. Limit: nothing checks them against the server's row. Upgrade: when issue 195 adds the row
// schema to packages/contracts/schemas.py, take this type from generated.ts and delete it here.
export type ItemFacts={differs_from_default:boolean;default_changed:boolean;kept:boolean;own_edit:boolean};
export type Fact=keyof ItemFacts;

/** Every fact a row says, in the order it says them, each in words (never colour alone). Safety keeps the Fix list's
 *  own Safety pill. */
export const FACTS:readonly {fact:Fact;label:string;tone:BadgeTone}[]=[
  {fact:'default_changed',label:'Department changed',tone:'warn'},
  {fact:'own_edit',label:'Changed in this rota',tone:'draft'},
  {fact:'differs_from_default',label:'Differs from the department',tone:'info'},
  {fact:'kept',label:'Kept',tone:'neutral'},
];
/** The row's facts as the server gave them, in FACTS order. */
export const rowFacts=(i:ItemFacts)=>{
  const out:(typeof FACTS[number])[]=[];
  for(const fact of FACTS)if(i[fact.fact])out.push(fact);
  return out;
};
/** The approved default filter (issue 199): changed in this rota or an unanswered department change. A kept item is
 *  answered, so it leaves this view until the department changes it again. */
export const DEFAULT_FILTER:readonly Fact[]=['own_edit','default_changed'];
/** An empty filter is All. */
export const matches=(i:ItemFacts,filter:readonly Fact[])=>!filter.length||filter.some(f=>i[f]);
/** The department-changes count (the app footer's pill): unanswered changes only. */
export const unanswered=(items:readonly ItemFacts[])=>items.filter(i=>i.default_changed).length;
/** What a row offers: Keep answers an unanswered department change; Use default replaces a value that differs. */
export const rowActions=(i:ItemFacts)=>({keep:i.default_changed,useDefault:i.differs_from_default});
/** Rules appear as a group outside the item filter. A quiet list alone cannot tell us all values match. */
export function emptyMessage(items:readonly ItemFacts[],shown:number,ruleChanges:number,defaultView:boolean,captured=false){
  if(shown||ruleChanges)return '';
  // The read lists only rows that differ somewhere: none listed after a capture means everything matches.
  if(!items.length)return captured?'Everything matches the department.':'No configuration items were captured.';
  if(!defaultView)return 'No items match this search or filter.';
  return items.some(i=>i.differs_from_default)?'Nothing left to answer.':'Everything matches the department.';
}
/** Refusals saying that what the person reviewed is out of date: the draft moved (STALE_REVISION), or the department's
 *  values or the baseline moved (STALE_BASELINE). The panel reads the items again, shows them with the server's words
 *  and waits for a new choice; it never resends the command, so new department values are never adopted unseen. */
const REVIEW_AGAIN=new Set(['STALE_REVISION','STALE_BASELINE']);
export const mustReviewAgain=(code:unknown)=>typeof code==='string'&&REVIEW_AGAIN.has(code);
/** A stale choice never targets a row in the new preview. A safety refusal about an unlisted rule belongs
 *  above the table too, so it remains visible even when no item row can carry it. */
export function reviewNotice(error:{code:string;message:string;details?:unknown},listed:readonly string[],attempted:readonly string[]){
  if(mustReviewAgain(error.code))return {text:error.message,rows:[]};
  if(error.code!=='SAFETY_RULE')return null;
  const fields=Array.isArray(error.details)?error.details.map(d=>d?.field).filter(f=>typeof f==='string'):[];
  const rows=listed.filter(id=>(fields.length?fields:attempted).includes(id));
  return {text:error.message,rows};
}
