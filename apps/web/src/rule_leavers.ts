/** Who leaves, or joins, a mandatory line with a proposed version of a rule, as the server counts it (services/rule_leavers.py).
 *  A report, never a refusal; "could not be worked out" is never shown as nobody. */
import {el,plural,note,icon,button,formatDate} from './dom.js';
import {lastIncludedDate} from './date_picker.js';
import {personName} from './person_label.js';
import type {RuleLeaver,RuleLeavers,RuleLeftOut} from './generated.js';

/** How the lines read, in force and as proposed (rule_catalogue.ts leaving). */
export interface LineWords{/** Whether the line is there at all. */has:(id:string)=>boolean;/** One number in full: "at most 4 duties per calendar week". */number:(id:string,key:string)=>string;
  /** Who and where, '' for everyone everywhere. */scope:(id:string)=>string;/** Who, where, days and hours. */whole:(id:string)=>string;/** "Advisory · high". */strength:(level:string)=>string;
  /** Opens a line of the draft, where that is one press away. */open?:(id:string)=>void}

const dayWords=(r:RuleLeaver)=>r.days.map(d=>[d.starts_on?`from ${formatDate(d.starts_on)}`:'',d.ends_on?`until ${formatDate(lastIncludedDate(d.ends_on))}`:''].filter(Boolean).join(' ')).join(' and ');
export const LEAVERS_UNKNOWN='Who leaves a mandatory line could not be worked out. Do not read this as nobody: look at who, dates and strength of each changed line.';

/** Shown above everything else a change says; null when nobody leaves or joins. `undefined`: the server did not say. */
export function leaversNode(found:RuleLeavers|undefined,was:LineWords,will:LineWords):HTMLElement|null{
  if(!found?.complete)return el('div',{class:'rc-leavers'},note(LEAVERS_UNKNOWN,'warning'));
  if(!found.leave.length&&!found.join.length)return null;
  const names=(ids:readonly string[])=>el('details',{},el('summary',{},'Names'),el('p',{},ids.map(id=>personName(id)).sort((a,b)=>a.localeCompare(b)).join(', ')));
  const scope=(w:LineWords,id:string)=>w.scope(id)?el('span',{class:'muted'},` (${w.scope(id)})`):'';
  const then=(r:RuleLeaver)=>r.after==='nothing'?'then nothing':r.now.map((n,at)=>{const number=will.number(n.line_id,n.number);
    return (at?'':r.after==='wish'?'then only a wish: ':r.after==='partly'?'then only ':'then ')+(r.after==='wish'?`${number}, ${will.strength(n.level)}`:r.after==='partly'?`${number} (${will.whole(n.line_id)})`:number);}).join(' and ');
  // The line that would hold them, were it not for its "is not": where the planner takes them back in.
  const leftOut=(r:RuleLeaver,x:RuleLeftOut)=>el('p',{class:'rc-left-out'},`${x.people===r.people?'Left':`${x.people} of them left`} out of: ${will.number(x.line_id,r.number)}`,scope(will,x.line_id),
    ...(will.open&&will.has(x.line_id)?[' ',button('Open this line',()=>will.open!(x.line_id),'',{class:'link-button','aria-label':`Open this line: ${will.number(x.line_id,r.number)}`})]:[]));
  const leaves=(r:RuleLeaver)=>{const days=dayWords(r),whole=!will.has(r.line_id)&&!days&&r.people>1&&found.leave.filter(x=>x.line_id===r.line_id&&x.number===r.number).length===1;
    return el('li',{'data-after':r.after},el('p',{},el('b',{},`${whole?'All ':''}${plural(r.people,'person','people')} ${r.people===1?'leaves':'leave'} a mandatory line: ${was.number(r.line_id,r.number)}`),scope(was,r.line_id),
      ', ',days?days+' ':'',el('b',{},then(r))),...r.left_out_of.map(x=>leftOut(r,x)),names(r.person_ids));};
  const joins=(r:RuleLeaver)=>{const days=dayWords(r);
    return el('li',{'data-after':'joins'},el('p',{},`${plural(r.people,'person','people')} ${r.people===1?'comes':'come'} under a mandatory line: ${will.number(r.line_id,r.number)}`,scope(will,r.line_id),days?`, ${days}`:''),names(r.person_ids));};
  const none=found.leave.filter(r=>r.after==='nothing'),rest=found.leave.filter(r=>r.after!=='nothing');
  const box=(kind:string,rows:RuleLeaver[])=>rows.length?el('div',{class:`notice ${kind}`,role:'note'},icon('alert'),el('ul',{},...rows.map(leaves))):'';
  return el('section',{class:'rc-leavers','aria-label':'Who leaves or joins a mandatory line'},box('error',none),box('warning',rest),found.join.length?el('ul',{class:'rc-joins'},...found.join.map(joins)):'');
}
