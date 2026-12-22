/** What the server says about a rule's lines beyond the check's own lists, read in one place: lines no session can meet
 *  together or ever match (a warning: it blocks nothing and switches nothing off), and which line and field a refusal is
 *  about. Every field is optional: a server that does not send it leaves the page as it was. */
import type {Row} from './types.js';

export type Impossible={kind:string;lines:number[];line_ids:string[];message:string;rule_id?:string;catalogue_id?:string;need?:number;limit?:number;first_day?:string};
/** Its words, short for a mark and whole for a title. */
export const IMPOSSIBLE:Record<string,{mark:string;title:string}>={cannot_be_met:{mark:'Cannot both be met',title:'These lines cannot both be met'},never_matches:{mark:'Never matches',title:'This line can never apply'}};
export const impossibleWords=(kind:string)=>IMPOSSIBLE[kind]||{mark:'Check this',title:'Check these lines'};
const rows=(x:unknown):Row[]=>Array.isArray(x)?x as Row[]:[];
export const impossibleOf=(answer:unknown):Impossible[]=>rows((answer as Row|null|undefined)?.impossible).filter(x=>Array.isArray(x.line_ids)&&x.line_ids.length>0&&typeof x.message==='string') as unknown as Impossible[];
/** Whether an answer speaks of them at all: silence is not "none". */
export const saysImpossible=(answer:unknown):boolean=>Array.isArray((answer as Row|null|undefined)?.impossible);
/** Those that name a line, whichever side of the pair it is. */
export const impossibleFor=(xs:readonly Impossible[],lineId:string)=>xs.filter(x=>x.line_ids.includes(lineId));
/** The catalogue's list, else (a server that only explains) the explained view's lines that never match. */
export function impossibleRules(catalogue:unknown,explained:unknown,catalogueOf:(ruleId:string)=>string|undefined):Impossible[]{
  const told=(catalogue as Row|null|undefined)?.impossible;
  const all:Impossible[]=Array.isArray(told)?impossibleOf(catalogue):rows((explained as Row|null|undefined)?.never_matches).map(x=>({kind:'never_matches',lines:[Number(x.line_ref)-1],line_ids:[String(x.line_id)],rule_id:String(x.rule_id),message:String(x.sentence)}));
  return all.flatMap(x=>{const id=x.catalogue_id||catalogueOf(String(x.rule_id));return id?[{...x,catalogue_id:id}]:[];});
}
/** The explained view's conflicts the page does not already tell as a warning on the same two lines. */
export const otherConflicts=<T extends {line_ids:string[]}>(conflicts:readonly T[],told:readonly Impossible[]):T[]=>{
  const key=(ids:readonly string[])=>[...ids].sort().join('|'),said=new Set(told.map(x=>key(x.line_ids)));return conflicts.filter(c=>!said.has(key(c.line_ids)));};

/** Where a refusal points: the line, and the part of it (`numbers.max`, `who`, `settings.max_duties.window`…; '' the line). */
export type RefusedAt={line:number;lineId:string;part:string;message:string};
const PATH=/(?:^|\.)lines\.(\d+)(?:\.(.+))?$/;
export function refusedAt(details:unknown,lines:readonly {id:string}[]):RefusedAt|null{
  for(const x of rows(details)){
    const m=PATH.exec(String(x.field||'')),ids=rows(x.line_ids) as unknown as string[];
    const line=m?Number(m[1]):ids.length?lines.findIndex(l=>l.id===ids[0]):-1;
    if(line<0||!lines[line])continue;
    // A path can count another list than this one (a line was removed since): the id says which line it is.
    const at=ids.length?lines.findIndex(l=>l.id===ids[0]):line;
    if(at<0)continue;
    return {line:at,lineId:lines[at].id,part:m?.[2]||'',message:String(x.message||'')};
  }
  return null;
}
/** A refusal kept for the page that opens its line, once (a proposal sent from the list opens the rule's page). */
let held:{rule:string;at:RefusedAt}|null=null;
export const holdRefusal=(rule:string,at:RefusedAt)=>{held={rule,at};};
export const takeRefusal=(rule:string,lineId:string):RefusedAt|null=>{if(held?.rule!==rule||held.at.lineId!==lineId)return null;const {at}=held;held=null;return at;};
/** A check's issues on one line, by the part of it they are about. */
export const issuesByPart=(issues:readonly Row[],line:number)=>issues.flatMap(x=>{const m=PATH.exec(String(x.field||''));return m&&Number(m[1])===line?[{part:m[2]||'',message:String(x.message||'')}]:[];});

/** The days a reach answer counted, in words when they are not simply today ('' when they are, or are not said). */
export function countedDays(answer:unknown,today:string,day:(iso:string)=>string,last:(end:string)=>string):string{
  const {starts_on:from,ends_on:to}=(answer||{}) as {starts_on?:string;ends_on?:string};
  if(!from||!to)return '';
  const end=last(to);
  return end<=from?from===today?'':`on ${day(from)}`:`${day(from)} – ${day(end)}`;
}
