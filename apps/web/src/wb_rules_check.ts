/** Which rule applies?, beside the rules: one person on one day, the number they get from each rule, and the ones it
 *  replaces. The server decides (/api/policies/applies); this only draws its answer. */
import {el,select,field,badge,button,formatDate,departmentToday,readFailed,emptyLine,plural} from './dom.js';
import {get,sessionChanged} from './api.js';
import {dateValue,lastIncludedDate,shortRange} from './date_picker.js';
import {peopleChoices} from './form_facts.js';
import {locationChoices} from './location_paths.js';
import {pills,treeText,settingsOf,linesOf,type Entry} from './rule_catalogue.js';
import {personName} from './person_label.js';
import {copyNumbers,openRulesWords,partExceptionWords} from './rule_view.js';
import {working} from './loading.js';
import {whenShort,ruleIcon,storedNumber,sayKey,linkButton,type RulesDesk} from './wb_rules_model.js';
import {blueprintDriftBadge} from './blueprint_drift.js';
import type {Context} from './forms.js';
import type {Row} from './types.js';
import type {RuleLine} from './generated.js';

type Applies={policy_id:string;name:string;kind:string;severity:string;applies:boolean;rule:Row;own_line:{id:string;line:number;slot:string}|null;overridden_by:unknown;why:string;
  /** An approved exception for them on this day. `whole`: it holds the whole period the rule counts, so the check lifts the rule. */exception?:{id:string;starts_on:string;ends_on:string;whole:boolean};source_surface?:string};
type Trace={status:string;policy_id:string;line_id?:string|null;rule_name:string;tier?:string|number;scope?:unknown;matched_predicates?:string[];rejected_reason?:string|null;source_surface?:string};
/** Whom and which day were asked about last, while this page is used. */
const last={person:'',day:'',name:'',lines:new Map<string,'wins'|'replaced'>()};
const layerBadges=(source:string|undefined,policy:Row|undefined):HTMLElement[]=>{
  const badges:HTMLElement[]=[];
  if(source==='org_floor')badges.push(badge('Org floor','ok','org-floor-layer',{icon:'lock',tip:'Mandatory across every department in this organisation.'}));
  else if(source==='exception'||source==='rota_adjustment')badges.push(badge('Rota exception','warn','rota-exception-layer',{tip:'This rota-specific exception is evaluated after department rules.'}));
  else badges.push(badge('Department','neutral','department-layer'));
  const blueprint=policy?blueprintDriftBadge(policy):null;
  if(blueprint)badges.push(blueprint);
  return badges;
};
export const askedNow=()=>last.person&&last.lines.size?{name:last.name,lines:last.lines}:null;
/** The newest question asked: an older one's answer that comes late, from a panel drawn before too, changes nothing. */
let request=0;
export const forgetAsked=()=>{request++;last.person='';last.day='';last.name='';last.lines=new Map();};

export function whichRule(ctx:Context,desk:RulesDesk,schedule:(person:string,day:string)=>void,answered:()=>void):{root:HTMLElement;start:()=>void;turned:()=>void}{
  const who=select('Person',peopleChoices(ctx),last.person),day=field('Day','date',last.day||departmentToday(),{required:true}),out=el('div',{class:'wr-applies','aria-live':'polite'});
  const rows=(kind:string)=>(ctx.catalogues[kind]||[]) as Row[];
  const simple=(kind:string)=>rows(kind).map(r=>({value:String(r.id),label:String(r.name||r.title||r.id)}));
  const workspace=select('Rota / workspace',simple('workspaces'),'',false,'Any rota');
  const service=select('Clinic',simple('services'),'',false,'Any clinic');
  const location=select('Location',locationChoices(rows('locations')),'',false,'Any location');
  const assignment=select('Duty type',simple('assignment_types'),'',false,'Any duty type');
  const time=field('Time','text','',{pattern:'([01][0-9]|2[0-3]):[0-5][0-9]',placeholder:'HH:MM'});
  let traceRequested=false;
  const context=el('details',{class:'wr-context'},el('summary',{},'Context'),el('div',{class:'form-grid'},workspace.wrap,service.wrap,location.wrap,assignment.wrap,time.wrap));
  who.wrap.dataset.lookup='';day.wrap.dataset.lookup='';
  let answer:{rules:Applies[];open:string;on:string;person:string;first:string}|null=null;
  const show=()=>{const {rules,open,on,person}=answer!;answer!.first=desk.current();out.replaceChildren(open?el('p',{class:'notice warning',role:'note'},open):'',...rules.length||!open?draw(rules,on):[],linkButton('See on the Schedule',()=>schedule(person,on)));};
  async function run(){
    const current=++request,person=who.input.value,on=dateValue(day.input);last.person=person;last.day=on||'';answer=null;
    if(!person||!on){last.lines=new Map();out.replaceChildren(emptyLine('Choose a person to see the number each rule gives them.'));answered();return;}
    out.replaceChildren(working('Finding the rules…'));
    try{
      const contextValues=[['workspace_id',workspace.input.value],['service_id',service.input.value],['location_id',location.input.value],['assignment_type_id',assignment.input.value],['time',time.input.value]] as const;
      const hasContext=contextValues.some(([,value])=>!!value);
      const params=new URLSearchParams({person_id:person,day:on,partial:'true'});
      if(traceRequested||hasContext)params.set('include_trace','true');
      for(const [key,value] of contextValues)if(value)params.set(key,value);
      const {rules,incomplete,trace}=await get<{rules:Applies[];incomplete:{name:string}[];trace?:Trace[]}>(`/api/policies/applies?${params}`);if(current!==request)return;
      const name=personName(person);
      last.name=name;last.lines=new Map();
      // A line that an approved exception lifts does not hold for them, and none takes its place.
      for(const r of rules)if(r.own_line&&!r.exception?.whole&&last.lines.get(r.own_line.id)!=='wins')last.lines.set(r.own_line.id,r.applies?'wins':'replaced');
      // The session decides the rest (its clinic, duty type and hours): the Schedule shows that day's.
      answer={rules,open:openRulesWords(incomplete.map(r=>r.name)),on,person,first:''};show();
      if(trace?.length)out.append(traceDrawer(trace));
      answered();
    }catch(error){if(current===request&&!sessionChanged(error))out.replaceChildren(readFailed('the rules',error,()=>void run()));}
  }
  const traceDrawer=(trace:Trace[])=>el('details',{class:'wr-trace'},el('summary',{},'Why · candidate trace'),el('ul',{class:'wr-trace-list'},...trace.map(candidate=>{
    const tone=candidate.status==='winning'||candidate.status==='both_apply'?'info':candidate.status==='not_matching_context'?'neutral':'warn';
    const status=badge(candidate.status.replaceAll('_',' '),tone);
    const scope=typeof candidate.scope==='string'?candidate.scope:candidate.scope?JSON.stringify(candidate.scope):'';
    const reason=candidate.rejected_reason|| (candidate.matched_predicates?.length?`Matched ${candidate.matched_predicates.join(', ')}`:'');
    const open=candidate.policy_id&&candidate.source_surface!=='org_floor'?button('Open rule',()=>desk.open(candidate.policy_id,candidate.line_id||undefined),'link-button'):'';
    const policy=desk.list().all.find(entry=>String(entry.rule?.id)===String(candidate.policy_id));
    return el('li',{},el('div',{class:'wr-trace-head'},el('strong',{},candidate.rule_name),el('span',{class:'wr-layer-badges'},...layerBadges(candidate.source_surface,policy?.rule||undefined)),status),el('small',{class:'wr-trace-meta'},[candidate.tier!=null?`Tier ${candidate.tier}`:'',scope].filter(Boolean).join(' · ')),reason?el('small',{class:'wr-trace-reason'},reason):'',open);
  })));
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
      const head=e?wbHead(e):el('h3',{},el('bdi',{},name));
      if(!personal&&rows.length>4&&!rows.some(r=>r.exception))return el('section',{},head,el('p',{class:'wr-hint'},`${plural(rows.length,'line')} by place, the same for everyone`));
      // A line gives a number each for its minimum and its maximum: the ones it won for them, which need not be all it says.
      const wins=new Map<string,{l:RuleLine;n:number;rs:Applies[]}>(),plain:Applies[]=[],lost:RuleLine[]=[],given=new Map<RuleLine,Applies[]>();
      for(const r of rows){const l=lineOf(r);if(!l){plain.push(r);continue;}if(!r.applies){if(!lost.includes(l))lost.push(l);continue;}(given.get(l)||given.set(l,[]).get(l)!).push(r);}
      for(const [l,rs] of given){const k=(oneClinic(l)?sayKey(l)+JSON.stringify(besides(l)):l.id)+rs.map(r=>r.own_line!.slot+(r.exception?.id||'')).sort().join(),was=wins.get(k);if(was)was.n++;else wins.set(k,{l,n:1,rs});}
      const still=lost.filter(l=>![...wins.values()].some(w=>w.l===l));
      const won=[...wins.values()],mine=won.filter(w=>w.l.who?.conditions?.length),others=won.length>6&&mine.length?won.filter(w=>!mine.includes(w)&&!w.rs.some(r=>r.exception)):[],first=others.length?won.filter(w=>!others.includes(w)):won;
      return el('section',{},head,el('ul',{},...first.slice(0,10).map(({l,n,rs})=>row(e!,l,n,rs,rows)),...plain.slice(0,10).map(r=>el('li',{},el('span',{},r.name===name?'':r.name),copyNumbers(r.rule,r.severity,!r.applies||r.exception?.whole),el('span',{class:'wr-layer-badges'},...layerBadges(r.source_surface,e?.rule||undefined)),r.exception?liftedBadge(r.exception):r.applies?'':badge('Replaced','neutral')))),
        first.length>10?el('p',{class:'wr-hint'},`${first.length-10} more`):'',
        others.length?el('p',{class:'wr-hint'},`${plural(others.length,'line')} by place, the same for everyone`):'',
        still.length?el('details',{},el('summary',{},`Replaced for this person (${still.length})`),el('ul',{},...still.map(l=>row(e!,l,1,[])))):'');
    });
  }
  const wbHead=(e:Entry)=>{const b=el('button',{type:'button',class:'wr-applies-rule'},ruleIcon(e.id,14),el('span',{},e.name));b.addEventListener('click',()=>desk.open(e.id));return el('h3',{},b);};
  /** The one clinic a line names (with or without a duty type), and what it names besides. */
  const oneClinic=(l:RuleLine)=>l.where?.match!=='any'&&!!l.where?.conditions?.some(c=>'field' in c&&c.field==='service_ids'&&(c.op||'any')==='any'&&(c.values as string[]|undefined)?.length===1);
  const besides=(l:RuleLine)=>({match:'all' as const,conditions:(l.where?.conditions||[]).filter(c=>!('field' in c&&c.field==='service_ids'))});
  const days=(x:NonNullable<Applies['exception']>)=>shortRange(x.starts_on,lastIncludedDate(x.ends_on));
  const liftedBadge=(x:NonNullable<Applies['exception']>)=>x.whole?badge(`Approved exception ${days(x)}`,'info'):badge('Exception for part','info','',{tip:partExceptionWords(days(x))});
  /** One line with the numbers it gives them (`rs`); none: another line took its place. A number that it
   *  inherits is said here only while this row lifts nothing and the line that sets it gives it to them (`rows`, the whole rule). */
  function row(e:Entry,l:RuleLine,n:number,rs:Applies[],rows:Applies[]=[]):HTMLElement{
    const won=new Set(rs.flatMap(r=>r.own_line!.slot.split('+'))),off=rs.filter(r=>r.exception?.whole),lost=off.length===rs.length,exceptions=[...new Map(rs.flatMap(r=>r.exception?[[r.exception.id,r.exception] as const]:[])).values()];
    // Each number on its own where they differ: another line took one of them, or an exception lifts one and not the rest.
    const taken=Object.entries(e.inherited?.[l.id]||{}),theirs=([k,x]:typeof taken[number])=>rows.some(r=>r.applies&&!r.exception?.whole&&r.own_line?.id===x.from&&r.own_line.slot.split('+').includes(k));
    const part=rs.length>0&&(!lost&&off.length>0||taken.length>0&&(off.length>0||!taken.every(theirs))||(['min','max','target'] as const).some(k=>l.numbers[k]?.value!=null&&!won.has(k))),why=[...new Set(rs.filter(r=>!off.includes(r)).map(r=>r.why))].join(' ');
    const names=desk.list().names,stored=storedNumber(desk.list(),e,l),drawn=part?rs.map(r=>copyNumbers(r.rule,r.severity,off.includes(r))):[],where=n>1?[`Each of ${n} clinics`,treeText(besides(l) as RuleLine['where'],names,'',2)].filter(Boolean).join(' · '):l.where?.conditions?.length?treeText(l.where,names,'',2):'',when=whenShort(e,l,settingsOf(e));
    const said=part?drawn.map((x,i)=>`${x.textContent}${off.includes(rs[i])?' (lifted)':''}`).join(', '):stored.number.textContent+(off.length?' (lifted)':'');
    const b=el('button',{type:'button',class:'wr-num','aria-label':`${said} ${stored.unit}: open this line`},part?el('span',{},...drawn.flatMap(x=>[x,' '])):lost?el('s',{},stored.number):stored.number,...(stored.unit?[' ',el('small',{},stored.unit)]:[]));b.addEventListener('click',()=>desk.open(e.id,l.id));
    return el('li',{},b,el('span',{class:'wr-applies-level'},...(part||lost?[]:stored.levels)),el('span',{class:'wr-applies-who'},pills(ctx,l.who,names,'Everyone',undefined,'Who',1),el('span',{class:'wr-applies-where'},el('bdi',{},[where,when].filter(Boolean).join(' · ')))),el('span',{class:'wr-layer-badges'},...layerBadges(rs[0]?.source_surface,e?.rule||undefined)),exceptions.length?el('span',{class:'wr-applies-who'},...exceptions.map(liftedBadge)):'',why?el('small',{class:'wr-applies-why'},why):'');
  }
  context.addEventListener('toggle',()=>{if(context.open!==traceRequested){traceRequested=context.open;void run();}});
  for(const control of [who.input,day.input,workspace.input,service.input,location.input,assignment.input,time.input])control.addEventListener('change',()=>void run());
  // Keep the day field last among inputs so keyboard and automation lookup continue to identify the primary date.
  return {root:el('div',{class:'wr-check'},el('div',{class:'wr-check-ask'},who.wrap,context,day.wrap),out),/** Once the rules are there: asks again for whoever was asked about last. */start:()=>void run(),/** Another rule is open: it comes first. */turned:()=>{if(answer&&answer.first!==desk.current())show();}};
}
