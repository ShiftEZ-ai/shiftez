/** What whoever can publish a rota is told about rules (the server's `rule_changes`): which changed since its review, and
 *  which are in force and not part of its check, or that this cannot be compared. At most two lines; neither stops publishing. */
import {RULES_NOT_KNOWN,type ReviewedRuleChanges} from './generated.js';

const SHOWN=3;
/** Up to three names, then how many more; without the right to read rules, only how many there are. */
function named(rules:readonly {name:string|null}[]):string{
  const names=[...new Set(rules.map(r=>r.name).filter((n):n is string=>!!n))];
  if(!names.length)return rules.length===1?'1 rule':`${rules.length} rules`;
  const more=names.length-SHOWN;
  return names.slice(0,SHOWN).join(', ')+(more>0?` and ${more} more`:'');
}
/** `warns`: rules that now give a warning the review did not have; they are named first. `reopens`: may reopen the rota. */
export function ruleChangeLines(found:ReviewedRuleChanges|null|undefined,status:string,{warns,reopens}:{warns?:ReadonlySet<string>;reopens:boolean}):string[]{
  if(!found)return [];
  const first=(r:{id:string|null})=>r.id&&warns?.has(r.id)?0:1,changed=[...found.changed].sort((a,b)=>first(a)-first(b)),lines:string[]=[];
  if(changed.length)lines.push(`Rules changed since this rota was ${status==='approved'?'approved':'submitted'}: ${named(changed)}. A change may not affect this rota.`);
  if(found.state==='unknown')lines.push(`${RULES_NOT_KNOWN} They can’t be compared with today’s rules.`);
  else if(found.not_checked.length){const one=found.not_checked.length===1;
    lines.push(`Not in this rota’s check: ${named(found.not_checked)}. To include ${one?'it':'them'}, ${reopens?'reopen the rota':'ask a coordinator to reopen the rota'} and take in the department changes.`);}
  return lines;
}
