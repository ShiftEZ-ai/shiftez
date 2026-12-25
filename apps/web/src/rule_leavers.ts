/** Who leaves, or joins, a mandatory line with a proposed version of a rule, as the server counts it (services/rule_leavers.py).
 *  A report, never a refusal; "could not be worked out" is never shown as nobody. */
import {el,plural,note,icon,formatDate} from './dom.js';
import {lastIncludedDate} from './date_picker.js';
import {appliesWord,linesOf,lineScopeWords,daysText,settingsOf,unitText,unitWords,type Entry,type Namer} from './rule_catalogue.js';
import {levelWords} from './rule_view.js';
import {personName} from './person_label.js';
import type {RuleLeaver,RuleLeavers,RuleLine} from './generated.js';

type Settings=ReturnType<typeof settingsOf>;
const NUMBER_WORDS:Record<string,string>={min:'at least',max:'at most',target:'aim for'};
/** One number of a line in full words: "at most 4 duties per calendar week". */
function numberIn(e:Entry,l:RuleLine|undefined,key:string,settings:Settings):string{
  if(!l)return 'a number of a line that is not shown here';
  const n=(l.numbers as Record<string,{value?:number|null}>)[key];if(key==='apply')return appliesWord(e)||'applies';
  const alone={...l,numbers:{[key]:n}} as RuleLine;
  return `${NUMBER_WORDS[key]||key.replace('_',' ')} ${n?.value??'—'} ${unitText(e,alone,settings)||unitWords(e,alone)}`.trim();
}
const dayWords=(r:RuleLeaver)=>r.days.map(d=>[d.starts_on?`from ${formatDate(d.starts_on)}`:'',d.ends_on?`until ${formatDate(lastIncludedDate(d.ends_on))}`:''].filter(Boolean).join(' ')).join(' and ');

export interface LeaversSides{/** The lines and settings the proposal brings; the rule in force is read from the entry. */lines:readonly RuleLine[];settings:Settings;names:Namer}
/** What to show above everything else a change says; null when nobody leaves or joins. `undefined`: the server did not say. */
export function leaversNode(e:Entry,found:RuleLeavers|undefined,side:LeaversSides):HTMLElement|null{
  if(!found?.complete){const box=note('Who leaves a mandatory line could not be worked out. Do not read this as nobody: look at Who, dates and strength of each changed line.','warning');box.classList.add('rc-leavers');return box;}
  if(!found.leave.length&&!found.join.length)return null;
  const now=linesOf(e),was=settingsOf(e),before=(id:string)=>now.find(l=>l.id===id),after=(id:string)=>side.lines.find(l=>l.id===id);
  const people=(ids:readonly string[])=>el('details',{},el('summary',{},'Names'),el('p',{},ids.map(id=>personName(id)).sort((a,b)=>a.localeCompare(b)).join(', ')));
  const scope=(l:RuleLine|undefined)=>l&&(l.who?.conditions?.length||l.where?.conditions?.length)?el('span',{class:'muted'},` (${lineScopeWords(l,side.names,4)})`):'';
  const then=(r:RuleLeaver,find:(id:string)=>RuleLine|undefined,settings:Settings)=>r.now.map(n=>{const l=find(n.line_id);
    return [numberIn(e,l,n.number,settings),n.level==='mandatory'||r.after==='wish'&&r.now.length===1?'':levelWords(n.level),r.after==='partly'&&l?[lineScopeWords(l,side.names,4),daysText(l)].join(', '):''].filter(Boolean).join(' · ');}).join(' and ');
  const leaves=(r:RuleLeaver)=>{const l=before(r.line_id),gone=!after(r.line_id)&&found.leave.filter(x=>x.line_id===r.line_id).length===1&&!r.days.length,days=dayWords(r);
    return el('li',{'data-after':r.after},el('p',{},el('b',{},`${gone&&r.people>1?'All ':''}${plural(r.people,'person','people')} ${r.people===1?'leaves':'leave'} a mandatory line: ${numberIn(e,l,r.number,was)}`),scope(l),
      `, ${days?days+' ':''}`,el('b',{},r.after==='nothing'?'then nothing':r.after==='wish'?`then only a wish: ${then(r,after,side.settings)}`:r.after==='partly'?`then only ${then(r,after,side.settings)}`:`then ${then(r,after,side.settings)}`)),people(r.person_ids));};
  const joins=(r:RuleLeaver)=>{const l=after(r.line_id),days=dayWords(r);
    return el('li',{'data-after':'joins'},el('p',{},`${plural(r.people,'person','people')} ${r.people===1?'comes':'come'} under a mandatory line: ${numberIn(e,l,r.number,side.settings)}`,scope(l),days?`, ${days}`:''),people(r.person_ids));};
  const none=found.leave.filter(r=>r.after==='nothing'),rest=found.leave.filter(r=>r.after!=='nothing');
  return el('section',{class:'rc-leavers','aria-label':'Who leaves or joins a mandatory line'},
    none.length?el('div',{class:'notice error',role:'note'},icon('alert'),el('ul',{},...none.map(leaves))):'',
    rest.length?el('div',{class:'notice warning',role:'note'},icon('alert'),el('ul',{},...rest.map(leaves))):'',
    found.join.length?el('ul',{class:'rc-joins'},...found.join.map(joins)):'');
}
