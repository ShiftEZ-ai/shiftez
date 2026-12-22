/** Add rule: "What do you want to control?" — every kind of rule in plain words, found by typing, each with the sentence
 *  it starts from, in the docked panel where the rule's new line then opens (rule_catalogue.ts startLine). Nothing is saved
 *  here. */
import {el,badge,emptyLine,panelSearch,plural} from './dom.js';
import {dockPanel} from './side_panel.js';

export type RuleChoice={id:string;name:string;about:string;group:string;common:boolean;safety:boolean;/** Lines in use now (0: not in use). */inUse:number;
  /** Its usual first sentence; '' when only the department can say it. */example:string;/** Why it cannot change now. */blocked:string};
export function chooseRule(o:{choices:RuleChoice[];pick:(id:string)=>void}){
  dockPanel({key:'rule-choose',title:'What do you want to control?',width:560,build:({body,close})=>{
    const search=panelSearch('Search kinds of rule','For example rest, weekends, supervision',undefined,'rs-choose-search'),list=el('div',{class:'rs-choices'});
    const card=(c:RuleChoice)=>{const b=el('button',{type:'button',class:'rs-choice','data-kind':c.id},el('span',{class:'rs-choice-head'},el('strong',{},c.name),c.safety?badge('Safety','ok','',{icon:'lock'}):'',
        c.blocked?badge(c.blocked,'info','',{icon:'clock'}):c.inUse?badge(`In use · ${plural(c.inUse,'line')}`,'neutral'):''),
        el('span',{},c.about),c.example?el('small',{class:'muted'},`Starts as “${c.example}”`):'');
      b.addEventListener('click',()=>{close();o.pick(c.id);});return el('li',{},b);};
    const draw=()=>{const words=search.value.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean),hit=(c:RuleChoice)=>words.every(w=>`${c.name} ${c.about} ${c.group} ${c.example}`.toLocaleLowerCase().includes(w));
      const found=o.choices.filter(hit),common=words.length?[]:found.filter(c=>c.common),rest=found.filter(c=>!common.includes(c));
      const groups:[string,RuleChoice[]][]=[...(common.length?[['Most used',common] as [string,RuleChoice[]]]:[]),...[...new Set(rest.map(c=>c.group))].map((g):[string,RuleChoice[]]=>[g,rest.filter(c=>c.group===g)])];
      list.replaceChildren(...(groups.length?groups.map(([g,items])=>el('section',{},el('h3',{},g),el('ul',{},...items.map(card)))):[emptyLine('No kind of rule matches. Try another word.')]));};
    search.addEventListener('input',draw);
    // Enter takes the only match.
    search.addEventListener('keydown',e=>{const all=list.querySelectorAll<HTMLButtonElement>('.rs-choice');if(e.key==='Enter'&&all.length===1){e.preventDefault();all[0].click();}});
    draw();body.append(search,list);queueMicrotask(()=>search.focus());
  }});
}
