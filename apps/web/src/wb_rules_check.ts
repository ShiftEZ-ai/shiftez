/** Which rule applies?, beside the rules: one person on one day, the number they get from each rule, and the ones it
 *  replaces. The server decides (/api/policies/applies); this only draws its answer. */
import {el,select,field,badge,formatDate,departmentToday,readFailed,emptyLine,plural} from './dom.js';
import {get,sessionChanged} from './api.js';
import {dateValue} from './date_picker.js';
import {peopleChoices} from './forms.js';
import {pills,treeText,settingsOf,linesOf,type Entry} from './rule_catalogue.js';
import {personName} from './person_label.js';
import {copyNumbers} from './rule_view.js';
import {working} from './loading.js';
import {whenShort,ruleIcon,storedNumber,sayKey,linkButton,type RulesDesk} from './wb_rules_model.js';
import type {Context} from './forms.js';
import type {Row} from './types.js';
import type {RuleLine} from './generated.js';

type Applies={policy_id:string;name:string;kind:string;severity:string;applies:boolean;rule:Row;own_line:{id:string;line:number;slot:string}|null;overridden_by:unknown;why:string};
/** Whom and which day were asked about last, while this page is used. */
const last={person:'',day:'',name:'',lines:new Map<string,'wins'|'replaced'>()};
export const askedNow=()=>last.person&&last.lines.size?{name:last.name,lines:last.lines}:null;
export const forgetAsked=()=>{last.person='';last.day='';last.name='';last.lines=new Map();};

export function whichRule(ctx:Context,desk:RulesDesk,schedule:(person:string,day:string)=>void,answered:()=>void):{root:HTMLElement;start:()=>void;turned:()=>void}{
  const who=select('Person',peopleChoices(ctx),last.person),day=field('Day','date',last.day||departmentToday(),{required:true}),out=el('div',{class:'wr-applies','aria-live':'polite'});
  who.wrap.dataset.lookup='';day.wrap.dataset.lookup='';
  let request=0,answer:{rules:Applies[];on:string;person:string;first:string}|null=null;
  const show=()=>{const {rules,on,person}=answer!;answer!.first=desk.current();out.replaceChildren(...draw(rules,on),linkButton('See on the Schedule',()=>schedule(person,on)));};
  async function run(){
    const current=++request,person=who.input.value,on=dateValue(day.input);last.person=person;last.day=on||'';answer=null;
    if(!person||!on){last.lines=new Map();out.replaceChildren(emptyLine('Choose a person to see the number each rule gives them.'));answered();return;}
    out.replaceChildren(working('Finding the rules…'));
    try{
      const {rules}=await get<{rules:Applies[]}>(`/api/policies/applies?person_id=${encodeURIComponent(person)}&day=${on}`);if(current!==request)return;
      const name=personName(person);
      last.name=name;last.lines=new Map();
      for(const r of rules)if(r.own_line&&last.lines.get(r.own_line.id)!=='wins')last.lines.set(r.own_line.id,r.applies?'wins':'replaced');
      // The session decides the rest (its clinic, duty type and hours): the Schedule shows that day's.
      answer={rules,on,person,first:''};show();answered();
    }catch(error){if(current===request&&!sessionChanged(error))out.replaceChildren(readFailed('the rules',error,()=>void run()));}
  }
  function draw(rules:Applies[],on:string):Node[]{
    const list=desk.list(),byPolicy=new Map(list.all.flatMap(e=>e.rule?[[String(e.rule.id),e] as const]:[])),groups=new Map<string,{e:Entry|undefined;name:string;rows:Applies[]}>();
    for(const r of rules){const e=byPolicy.get(r.policy_id),k=e?.id||r.name,g=groups.get(k)||{e,name:e?.name||r.name,rows:[]};g.rows.push(r);groups.set(k,g);}
    if(!groups.size)return [emptyLine(`No rule reaches this person on ${formatDate(on)}.`)];
    // A rule about sessions (staffing, supervision) holds at a place, not for the person: it says how many, and opens.
    const lineIn=(e:Entry|undefined,r:Applies)=>e&&r.own_line?linesOf(e).find(l=>l.id===r.own_line!.id):undefined,named=(e:Entry|undefined,r:Applies)=>!!lineIn(e,r)?.who?.conditions?.length;
    const own=(g:{e:Entry|undefined;rows:Applies[]})=>g.rows.some(r=>r.applies&&named(g.e,r));
    // What is said for this person or their groups comes first; what everyone gets follows.
    return [...groups.values()].sort((a,b)=>Number(b.e?.id===desk.current())-Number(a.e?.id===desk.current())||Number(own(b))-Number(own(a))).map(({e,name,rows})=>{
      const lineOf=(r:Applies)=>lineIn(e,r),personal=rows.some(r=>named(e,r))||!e;
      const head=e?wbHead(e):el('h3',{},name);
      if(!personal&&rows.length>4)return el('section',{},head,el('p',{class:'wr-hint'},`${plural(rows.length,'line')} by place, the same for everyone`));
      const wins=new Map<string,{l:RuleLine;n:number;r:Applies}>(),plain:Applies[]=[],lost:RuleLine[]=[];
      for(const r of rows){const l=lineOf(r);if(!l){plain.push(r);continue;}if(!r.applies){if(!lost.includes(l))lost.push(l);continue;}
        const k=oneClinic(l)?sayKey(l)+JSON.stringify(besides(l)):l.id,was=wins.get(k);if(was){if(was.l!==l)was.n++;}else wins.set(k,{l,n:1,r});}
      const still=lost.filter(l=>![...wins.values()].some(w=>w.l===l));
      const won=[...wins.values()],mine=won.filter(w=>w.l.who?.conditions?.length),others=won.length>6&&mine.length?won.filter(w=>!mine.includes(w)):[],first=others.length?mine:won;
      return el('section',{},head,el('ul',{},...first.slice(0,10).map(({l,n,r})=>row(e!,l,n,r.why)),...plain.slice(0,10).map(r=>el('li',{},el('span',{},r.name===name?'':r.name),copyNumbers(r.rule,r.severity),r.applies?'':badge('Replaced','neutral')))),
        first.length>10?el('p',{class:'wr-hint'},`${first.length-10} more`):'',
        others.length?el('p',{class:'wr-hint'},`${plural(others.length,'line')} by place, the same for everyone`):'',
        still.length?el('details',{},el('summary',{},`Replaced for this person (${still.length})`),el('ul',{},...still.map(l=>row(e!,l,1,'',true)))):'');
    });
  }
  const wbHead=(e:Entry)=>{const b=el('button',{type:'button',class:'wr-applies-rule'},ruleIcon(e.id,14),el('span',{},e.name));b.addEventListener('click',()=>desk.open(e.id));return el('h3',{},b);};
  /** The one clinic a line names (with or without a duty type), and what it names besides. */
  const oneClinic=(l:RuleLine)=>l.where?.match!=='any'&&!!l.where?.conditions?.some(c=>'field' in c&&c.field==='service_ids'&&(c.op||'any')==='any'&&(c.values as string[]|undefined)?.length===1);
  const besides=(l:RuleLine)=>({match:'all' as const,conditions:(l.where?.conditions||[]).filter(c=>!('field' in c&&c.field==='service_ids'))});
  function row(e:Entry,l:RuleLine,n:number,why:string,lost=false):HTMLElement{
    const names=desk.list().names,big=storedNumber(desk.list(),e,l),where=n>1?[`Each of ${n} clinics`,treeText(besides(l) as RuleLine['where'],names,'',2)].filter(Boolean).join(' · '):l.where?.conditions?.length?treeText(l.where,names,'',2):'',when=whenShort(e,l,settingsOf(e));
    const b=el('button',{type:'button',class:'wr-num','aria-label':`${big.number.textContent} ${big.unit}: open this line`},lost?el('s',{},big.number):big.number,big.unit?el('small',{},big.unit):'');b.addEventListener('click',()=>desk.open(e.id,l.id));
    return el('li',{},b,el('span',{class:'wr-applies-level'},...big.levels),el('span',{class:'wr-applies-who'},pills(ctx,l.who,names,'Everyone',undefined,'Who',1),el('span',{class:'wr-applies-where'},[where,when].filter(Boolean).join(' · '))),why?el('small',{class:'wr-applies-why'},why):'');
  }
  who.input.addEventListener('change',()=>void run());day.input.addEventListener('change',()=>void run());
  return {root:el('div',{class:'wr-check'},el('div',{class:'wr-check-ask'},who.wrap,day.wrap),out),/** Once the rules are there: asks again for whoever was asked about last. */start:()=>void run(),/** Another rule is open: it comes first. */turned:()=>{if(answer&&answer.first!==desk.current())show();}};
}
