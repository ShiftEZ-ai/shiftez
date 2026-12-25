/** Dated exceptions beside the rules: who a rule is waived for, when and why. Asking for one, agreeing to it and ending
 *  it stay in the Exceptions panel (app.ts), which each card opens at its own row. */
import {el,button,badge,keepFocus,labelOf,segmented,statusTone,formatDate,emptyLine,plural} from './dom.js';
import {lastIncludedDate} from './date_picker.js';
import {personName} from './person_label.js';
import {ruleIcon,type RulesDesk} from './wb_rules_model.js';
import type {Entry} from './rule_catalogue.js';
import type {Context} from './forms.js';
import type {Row} from './types.js';

const SAID:Record<string,string>={proposed:'Waiting',active:'Agreed',approved:'Agreed',retired:'Ended',ended:'Ended',withdrawn:'Withdrawn'};
const SHOWN=20,RANK:Record<string,number>={proposed:0,active:1,approved:1};
let everyRule=false;
export function ruleExceptions(ctx:Context,desk:RulesDesk,entry:Entry|null,open:(id?:string)=>void,earlier?:()=>Promise<(id:string)=>Row|undefined>):HTMLElement{
  const root=el('div',{class:'wr-exceptions'}),policies=new Map((ctx.catalogues.policies||[]).map(p=>[String(p.id),p]));
  const byRule=new Map(desk.list().all.flatMap(e=>e.rule?[[String(e.rule.id),e] as const]:[]));
  /** The rule an exception was given for, also when it named an earlier version of it. */
  const source=(r:Row)=>policies.get(String(r.policy_id)),ruleOf=(r:Row)=>byRule.get(String(r.policy_id))||desk.list().all.find(e=>e.id===source(r)?.definition?.rule?.id);
  function draw(){
    const all=(ctx.catalogues.exceptions||[]).slice().sort((a,b)=>(RANK[a.status]??2)-(RANK[b.status]??2)||String(b.starts_on).localeCompare(String(a.starts_on))),every=everyRule||!entry,rows=every?all:all.filter(r=>ruleOf(r)?.id===entry!.id);
    root.replaceChildren(entry?segmented<'rule'|'all'>('Exceptions to',[['rule','This rule'],['all','All rules']],every?'all':'rule',v=>{everyRule=v==='all';draw();}):'',
      ...(rows.length?rows.slice(0,SHOWN).map(card):[emptyLine(every?'No exceptions yet':'No exceptions to this rule')]),
      button(rows.length>SHOWN?`All ${plural(all.length,'exception')}`:'Ask for or manage exceptions',()=>open(),'secondary small'));
  }
  function card(r:Row):HTMLElement{
    const e=ruleOf(r),name=e?.name||(source(r)?labelOf(source(r)!):'Older rule'),who=personName(String(r.person_id));
    const act=r.can_approve===true?'Decide':r.can_end===true?'Change':'Open';
    return el('article',{class:'wr-exception','aria-label':`${who}, ${name}`},el('div',{class:'wr-settle-head'},el('strong',{},who),el('span',{class:'wr-grow'}),badge(SAID[r.status]||String(r.status),statusTone(r.status))),
      el('div',{class:'wr-exception-rule'},ruleIcon(e?.id||'',14),name),el('p',{class:'wr-hint'},`${formatDate(String(r.starts_on))} – ${formatDate(lastIncludedDate(String(r.ends_on)))}`,r.reason?` · ${r.reason}`:''),
      button(act,()=>open(String(r.id)),act==='Decide'?'small':'secondary small',{'aria-label':`${act}: exception for ${who}, ${name}`}));
  }
  draw();
  // The page holds the rules in force; one given for an earlier version needs that version to say its rule.
  const unnamed=(ctx.catalogues.exceptions||[]).filter(r=>!source(r));
  if(unnamed.length&&earlier)void earlier().then(find=>{for(const r of unnamed){const p=find(String(r.policy_id));if(p)policies.set(String(r.policy_id),p);}keepFocus(root,draw);}).catch(()=>undefined);
  return root;
}
