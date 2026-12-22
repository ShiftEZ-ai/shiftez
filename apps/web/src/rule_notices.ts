/** What a stored rule with a date relative to the duty does now (the server's `rule_notices`): the same box on Needs
 *  attention, the rule itself and a rota's Fix list. Each sentence shows once, then one row per line with its dates. It is
 *  information: it never blocks a rota and cannot be acknowledged away. */
import {button,el,formatDate,plural} from './dom.js';
import {lastIncludedDate} from './date_picker.js';
import type {DutyRelativeDateNotice} from './generated.js';

export type RuleNotice=DutyRelativeDateNotice;
export const RULE_PROBLEM=(n:number)=>plural(n,'rule problem');

const dates=(n:RuleNotice)=>{const from=n.starts_on?formatDate(n.starts_on):'',to=n.ends_on?formatDate(lastIncludedDate(n.ends_on)):'';
  return from&&to?`${from} – ${to}`:from?`From ${from}`:to?`Until ${to}`:'All dates';};

/** `open`: opens the rule at that line (null: no button, it is open already). `named` false: on the rule's own page. */
export function ruleNotices(list:readonly RuleNotice[]|undefined,open:((n:RuleNotice)=>unknown)|null,named=true):HTMLElement[]{
  const groups=new Map<string,RuleNotice[]>();
  // A mandatory rule that protects nobody comes first.
  for(const n of [...list||[]].sort((a,b)=>Number(b.mandatory&&b.effect==='never')-Number(a.mandatory&&a.effect==='never')))
    groups.set(n.message,[...(groups.get(n.message)||[]),n]);
  return [...groups].map(([message,items])=>el('div',{class:'notice warning rule-problem',role:'note'},
    el('p',{},el('strong',{},message)),
    el('ul',{},...items.map(n=>{const line=n.line==null?'':`Line ${n.line+1}`,name=named?n.name||'Personal limit':'',label=[name,line].filter(Boolean).join(' · ');
      return el('li',{},el('span',{},label?el('strong',{},label):'',label?' · ':'',dates(n)),
        open?button(named?'Open rule':'Open line',()=>open(n),'secondary small',{'aria-label':`Open ${label||'rule'}`}):'');})),
    el('p',{},items[0].correction)));
}
