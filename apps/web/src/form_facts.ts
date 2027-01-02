// What rules, duty types and records say, read by the pages that list them: without forms.ts, which edits them and which a
// page loads only when somebody opens a form.
import {activeOn} from './dated_facts.js';
import {check,helpButton,CAPABILITY,departmentToday,el,field,select,labelOf,COLOUR_NAMES,byLabel} from './dom.js';
import {PARTICIPATION} from './terms.js';
import {PARTICIPATION_KINDS,RULE_KINDS as GEN_RULE_KINDS,RULE_NUMBER_FIELD as GEN_RULE_NUMBER_FIELD,RULE_TOPICS as GEN_RULE_TOPICS,LINE_NUMBER_FIELDS,NEVER_OVERRIDDEN} from './generated.js';
import {RULE_CATALOGUE,RULE_CATALOGUE_V2} from './generated_tables.js';
import {tagChoices} from './tags.js';
import {RULE_FIELDS,SESSION_FIELDS} from './conditions.js';
import {STRENGTHS} from './balance_goal.js';
import {entryChoices} from './date_sets.js';
import {CONFIG_KINDS} from './config_kinds.js';
import type {IconName} from './dom.js';
import type {Row,PersonRow,WorkspaceData} from './types.js';
import type {WorkspaceCompactDetail,PersonAmount,RuleCatalogueEntry,RuleLine} from './generated.js';
import type {ConditionField} from './conditions.js';
import type {Context} from './forms.js';
import {locationChoices} from './location_paths.js';

export type ChoiceRow = Pick<Row, 'id'> & Partial<Row>;
export const options=(rows:ChoiceRow[])=>rows.map(r=>({value:r.id,label:labelOf(r)+(r.active===false?' · inactive':'')}));
export const occurrencePeriod={value:'date_set_occurrence',label:'Per date-set occurrence'};
export function occurrenceSet(sets:Row[],saved?:string|null,separate=false){
  const choices=options(sets.filter(r=>r.active!==false||r.id===saved));
  if(saved&&!choices.some(c=>c.value===saved))choices.push({value:saved,label:'Unavailable date set'});
  const field=select('Date set',choices,saved||'',true,undefined,false);
  const independent=check('Require separate duties for this minimum',separate,'Only mandatory minimums with this setting compete for duties.');
  const sync=(kind:string,minimum:boolean)=>{
    field.wrap.hidden=kind!==occurrencePeriod.value;field.input.required=!field.wrap.hidden;
    independent.wrap.hidden=field.wrap.hidden||!minimum;};
  const read=()=>field.wrap.hidden?{}:{date_set_id:field.input.value,
    ...(!independent.wrap.hidden&&independent.input.checked?{independent_minimum:true}:{})};
  return {...field,independent,sync,read};
}
export function participationPicker(selected='',assigning=false){
  return select('Participation role',PARTICIPATION_KINDS.map(value=>({value,
    label:PARTICIPATION[value]+(assigning&&value==='supervisor'?' · verified capability required':'')})),selected,true,undefined,false);
}
export const locationOptions=(rows:ChoiceRow[])=>locationChoices(rows);
export function all(ctx:Context,kind:'people'):PersonRow[];
export function all(ctx:Context,kind:string):Row[];
export function all(ctx:Context,kind:string):Row[]{return ctx.catalogues[kind]||[];}
/** Leave type sort_order is stored 0-based (0..100000); display and edit 1-based (1..100001) so Order starts at 1 (S-24). */
export const displayOrder=(stored:unknown)=>Number(stored||0)+1;
export const storedOrder=(shown:unknown)=>Number(shown)-1;
export {activeOn};
/** People as picker choices, the one place their order is set: A to Z by name, each with its rank on the requested day as its group and
 *  that rank's place in the department's rank order (the `categories` catalogue as served, Configuration › Ranks: the
 *  order the People collection groups by), No rank last. The one picker draws a single choice flat with the rank on
 *  the row and a multiple choice in rank sections in that order, so a whole rank can be picked at once (picker.ts).
 *  A person with two current ranks takes the first in that order. */
export function peopleChoices(ctx:Context,people:ChoiceRow[]=all(ctx,'people'),day=departmentToday()){
  const ranks=all(ctx,'categories'),place=new Map(ranks.map((r,i)=>[r.id,i])),rank=new Map<string,number>();
  for(const m of all(ctx,'memberships')){const at=place.get(m.category_id);if(!m.withdrawn&&activeOn(m,day)&&at!==undefined&&at<(rank.get(m.person_id)??ranks.length))rank.set(m.person_id,at);}
  // Searchable by code, staff number, rota names and tags too.
  const person=new Map(people.map(p=>[p.id,p]));
  return options(people).map(o=>{const p=person.get(o.value),at=rank.get(o.value)??ranks.length;return {...o,group:at<ranks.length?labelOf(ranks[at]):'No rank',groupOrder:at,hint:String(p?.short_code||''),
    keywords:[p?.staff_number,...((p?.aliases||[]) as string[]),...((p?.tags||[]) as string[])].filter(Boolean).join(' ')};}).sort(byLabel);
}
export function programmePeople(memberships:Row[],known:Row[]){
  const byId=new Map(known.map(p=>[p.id,p])),people=new Map<string,ChoiceRow>();
  for(const m of memberships){
    const person=byId.get(m.person_id);
    if(person||m.person_name)people.set(m.person_id,person||{id:m.person_id,display_name:m.person_name});
  }
  return [...people.values()];
}
/** How many people a session of this duty type needs, in words ("2 people · with skills"); the Duty types list says the same. */
export function staffNeeded(type:Row|undefined){const q=(type?.definition?.requirements||[]) as Row[];if(!q.length)return 'No minimum';
  const min=placesOf(type),skills=q.some(x=>x.capabilities?.length);return `${min} ${min===1?'person':'people'}${skills?' · with skills':''}${type!.definition.supervision?' · supervised trainees':''}`;}
/** The fewest people a session of this duty type needs at its busiest (0: no minimum). */
export const placesOf=(type:Row|undefined)=>Math.max(0,...((type?.definition?.requirements||[]) as Row[]).map(x=>x.minimum||0));
// SW3-D-12: a section's explanation sits behind ⓘ beside its heading, not as a paragraph under every heading.
export const part=(title:string,description:string,...children:Node[])=>el('section',{class:'form-section'},el('div',{class:'form-section-head'},el('h3',{},title),description?helpButton('About '+title,description,'field-help'):''),el('div',{class:'form-grid'},...children));
/** Full and compact reads expose planning_groups.unrestricted for both session definitions and the earlier-draft link. */
type EditAuthority=Partial<Pick<WorkspaceCompactDetail,'workspace'|'can_change_fixed'>>;
export const unrestrictedEdits=(data:EditAuthority|null|undefined)=>data?.can_change_fixed;
export const sessionsHeld=(data:WorkspaceData|null|undefined)=>unrestrictedEdits(data)===false;
/** Recorded kinds that are leave (they carry a leave type); the rest (day off, commitments…) do not. */
export const LEAVE_RECORD_KINDS=['recorded_leave','actual_absence'];
/** The fields of a request (`requestOnly`; `prefill.kinds` limits its kinds) or of recorded availability, built into
 *  `form`; returns the save. Shared by availabilityForm and the Requests page's New request dialog. */
export const REQUEST_FORM_KINDS=[{value:'leave',label:'Leave'},{value:'clinic_change',label:'Clinic change'},{value:'meeting',label:'Meeting'},{value:'administrative',label:'Administrative'}];
/** Duty colour as swatches. The colour follows the duty everywhere in the schedule and calendars. */
export function colourSwatches(value:string,automatic=false,hint='Shown on every session of this duty in the schedule and calendars.',exclude:readonly string[]=[]){
  const input=el('input',{type:'hidden',value}) as HTMLInputElement;
  const names:Record<string,string>={...(automatic?{'':'Automatic'}:{}),...COLOUR_NAMES};
  const wrap=el('fieldset',{class:'multi-field swatches',role:'radiogroup','aria-label':'Colour'},el('legend',{},'Colour'),
    el('div',{class:'swatch-row'},...Object.entries(names).filter(([v])=>!exclude.includes(v)).map(([v,label])=>{
      const radio=el('input',{type:'radio',name:'duty-colour',value:v,'aria-label':label}) as HTMLInputElement;radio.checked=v===value;
      radio.addEventListener('change',()=>{if(radio.checked){input.value=v;input.dispatchEvent(new Event('change',{bubbles:true}));}});
      return el('label',{class:`swatch ${v?'duty-'+v:'auto'}`,'data-tip':label},radio,el('span',{'aria-hidden':'true'}));
    })),hint?el('small',{class:'hint'},hint):'',input);
  return {wrap,input};
}
/** Rule kinds (plain name, explanation, example), what each does, and the number each is about: the contracts' lists. */
export const RULE_KINDS:readonly (readonly [string,string,string,string])[]=GEN_RULE_KINDS;
export const RULE_NUMBER_FIELD:Readonly<Record<string,readonly [string,string]>>=GEN_RULE_NUMBER_FIELD;
/** The number field a rule's lines set ('' for rules without a number: restrictions, overtime, transitions):
 *  the rule's own choice (`line_number`, e.g. an allocation order's session priority), else the usual one (generated SSOT). */
export const lineField=(kind:string,definition?:Record<string,any>|null)=>definition?.line_number||LINE_NUMBER_FIELDS[kind]?.[0]||'';
/** What a line's number is called on screen. */
export const lineLabel=(kind:string,fieldName:string)=>fieldName==='session_priority'?'Order':RULE_NUMBER_FIELD[kind]?.[1]||'Number';
/** An allocation order: its lines are sessions in the order auto-schedule fills them (the line's number ranks them). */
export const isOrder=(definition?:Record<string,any>|null)=>definition?.line_number==='session_priority';
/** Who a line names, by kind: on a staffing level the person or ranks are who counts; on a supervision limit, the supervisor. */
export const lineWho=(kind:string)=>['minimum_cover','maximum_participants'].includes(kind)?'Who counts':kind==='supervision_limit'?'Supervisor':'Person';
/** Rule topics, in the order the Rules page shows them (also the groups of rule types in the rule form). One place:
 *  a quota that caps (comparison maximum) reads as a limit, everything else by its kind. */
export const RULE_TOPICS:readonly {name:string;kinds:readonly string[];icon:IconName;hint:string;hue:string}[]=GEN_RULE_TOPICS;
export function ruleTopic(rule:{kind:string;comparison?:string;id?:string;catalogue_version?:number}):typeof RULE_TOPICS[number]{
  if(rule.kind==='block_quota'&&rule.comparison==='maximum')return RULE_TOPICS[1];
  // A catalogue rule belongs with the kind its entry's numbers resolve to (the rule catalogue says which).
  const part=rule.kind==='catalogue'?Object.values(catalogueEntryOf(rule)?.numbers||{}).flat()[0]:undefined;
  if(part)return ruleTopic({...part.fixed,kind:part.kind});
  return RULE_TOPICS.find(t=>t.kinds.includes(rule.kind))||{name:'Other rules',kinds:[],icon:'rules' as IconName,hint:'',hue:'slate'};
}
/** Rules that keep people safe: never replaced by another rule (the server checks too). */
/** A catalogue rule's entry in the representation it was stored in (v1 ids stay readable in history). */
export const catalogueEntryOf=(rule:{kind:string;id?:string;catalogue_version?:number}|undefined)=>rule?.kind==='catalogue'?(rule.catalogue_version===2?RULE_CATALOGUE_V2:RULE_CATALOGUE).find(e=>e.id===rule.id):undefined;
export const safetyRule=(rule:{kind:string;id?:string;catalogue_version?:number}|undefined)=>!!rule&&(NEVER_OVERRIDDEN.includes(rule.kind)||!!catalogueEntryOf(rule)?.safety);
/** A line that sets a safety number (D7, C1): one of its numbers fills a slot of a safety kind (the contract's
 *  NEVER_OVERRIDDEN: restriction / no duties, min_rest, forbidden_transition…), as schemas.safety_rule judges it. */
export const setsSafety=(e:Pick<RuleCatalogueEntry,'numbers'>,l:Pick<RuleLine,'numbers'>)=>Object.keys(l.numbers||{}).some(k=>(e.numbers[k]||[]).some(slot=>NEVER_OVERRIDDEN.includes(slot.kind)));
/** Whether a rule can have no exception, as the server judges it (schemas.safety_rule): one that can mix safety numbers
 *  and others (Workload limit) by the lines it has, any other by its kind. */
export function neverExcepted(rule:Row|undefined):boolean{
  const r=rule as {kind:string;id?:string;catalogue_version?:number}|undefined,e=catalogueEntryOf(r);
  return e?.mixed_safety&&r!.catalogue_version===2?((rule!.lines||[]) as RuleLine[]).some(l=>setsSafety(e,l)):safetyRule(r);
}
export const allowsException=(policy:Row|undefined)=>!!policy?.definition?.exception_allowed&&!neverExcepted(policy?.definition?.rule);
/** What a line's own settings are called (which a kind's lines may set: LINE_SETTINGS, generated). Empty: the rule's. */
export const SETTING_LABELS:Record<string,string>={required_policy_ids:'Required limits',when_person_ids:'When on duty',supervisor_ids:'Led by',mode:'Supervises',
  supervisor_conditions:'Preferred supervisors',
  trainee_category_ids:'Trainee ranks',overflow_maximum:'Extra places',overflow_category_ids:'Extra places for',maximum_amount:'Maximum',target_amount:'Target'};
/** A quota line's number is its minimum (a range, or a minimum), its maximum or its amount. */
export const quotaNumberLabel=(rule:Record<string,any>)=>['minimum','range'].includes(rule.comparison)?'Minimum':rule.comparison==='maximum'?'Maximum':'Target';
export const spread=RULE_CATALOGUE_V2.find(entry=>entry.id==='spread_evenly')!;
export const settingLabel=(kind:string,key:string)=>(kind===spread.id&&spread.setting_labels?.[key])||SETTING_LABELS[key]||key;
export const settingOptions=(kind:string,key:string)=>kind===spread.id?spread.setting_option_labels?.[key]:undefined;
export const MODE_LABELS:Record<string,string>={allowed_ranks:'Only these ranks',capacity:'Up to N of these ranks'};
/** A line's setting, else the rule's (the one reading of a line's settings). */
export const lineSetting=(rule:Record<string,any>|undefined,line:PersonAmount|Record<string,any>,key:string)=>{const v=(line.settings as Record<string,unknown>|null|undefined)?.[key];return v==null?rule?.[key]:v;};
/** An allowed-ranks supervision line has no number. */
export const lineHasNumber=(rule:Record<string,any>|undefined,line?:PersonAmount|Record<string,any>)=>!(rule?.kind==='supervision_limit'&&line&&lineSetting(rule,line,'mode')==='allowed_ranks');
/** A quota's limits in one control (rule form and “Change…”): minimum, maximum and an advisory target, any of them.
 *  What is filled decides the meaning: both limits a range, one a minimum or a maximum, only a target a target rule. */
export function quotaLimits(given:Record<string,any>={}){
  const cmp=given.comparison,n=(v:unknown)=>v==null?'':String(v);
  const opts={min:0,max:100000,step:'any',placeholder:'None'};
  const min=field('Minimum','number',['minimum','range'].includes(cmp)?n(given.amount):'',opts);
  const max=field('Maximum','number',cmp==='range'?n(given.maximum_amount):cmp==='maximum'?n(given.amount):'',opts);
  const target=field('Target','number',cmp==='target'?n(given.amount):n(given.target_amount),opts);
  const strength=select('Target strength',STRENGTHS,given.target_strength||'medium');
  const num=(f:{input:HTMLInputElement})=>f.input.value===''?null:Number(f.input.value);
  const onlyTarget=()=>num(min)==null&&num(max)==null&&num(target)!=null;
  const sync=()=>{
    const lo=num(min),hi=num(max),t=num(target);
    min.input.setCustomValidity(lo==null&&hi==null&&t==null?'Set a minimum, a maximum or a target.':'');
    max.input.setCustomValidity(lo!=null&&hi!=null&&hi<lo?'The maximum cannot be below the minimum.':'');
    target.input.setCustomValidity(t!=null&&(lo!=null&&t<lo||hi!=null&&t>hi)?'The target must lie within the minimum and maximum.':'');
    strength.wrap.hidden=t==null||onlyTarget();
  };
  for(const f of [min,max,target])f.input.addEventListener('input',sync);
  sync();
  const wrap=el('fieldset',{class:'span-2 quota-limits'},el('legend',{},'Limits'),el('div',{class:'quota-limit-grid'},min.wrap,max.wrap,target.wrap,strength.wrap),
    el('p',{class:'hint'},'Fill any of them. The minimum and maximum follow the rule’s classification; the target is advice auto-schedule aims for.'));
  const read=()=>{const lo=num(min),hi=num(max),t=num(target);
    const comparison=lo!=null&&hi!=null?'range':lo!=null?'minimum':hi!=null?'maximum':'target';
    return {comparison,amount:lo??hi??t??0,maximum_amount:comparison==='range'?hi:null,
      target_amount:comparison!=='target'?t:null,target_strength:comparison!=='target'&&t!=null?strength.input.value:null};};
  return {wrap,read,onlyTarget,step:(s:string)=>{for(const f of [min,max,target])f.input.step=s;}};
}
function emptyDateSets(ctx:Context){
  if(!ctx.catalogues.date_sets)return {text:'Date sets unavailable. Reload the page.'};
  const label=CONFIG_KINDS.date_sets.label,setup=ctx.setup;
  return setup?.can?.('date_sets')?{text:'No date sets yet',action:{label:'Open '+label,run:()=>setup.catalogue('date_sets')}}
    :{text:`No date sets yet. Ask an admin to add one in Configuration › ${label}.`};
}
export const ruleConditionFields=(ctx:Context,tags=true):ConditionField[]=>RULE_FIELDS.map(f=>({key:f.key,label:f.label,creatable:f.value_kind==='tags',group:SESSION_FIELDS.includes(f.key)?'What · duties':'Who · people',
  // Tags that label the field's kind are offered with its records (a tags line offers tags labelling people).
  choices:[...(f.kind==='people'?peopleChoices(ctx):f.kind==='locations'?locationOptions(all(ctx,'locations')):f.kind?options(all(ctx,f.kind)):[]),...(tags?tagChoices(ctx,f.key):[])],
  // A date set line may narrow to some of its named entries (Eid al-Fitr, National Day).
  ...(f.kind==='date_sets'?{empty:emptyDateSets(ctx),entries:(ids:string[])=>entryChoices(all(ctx,'date_sets').filter(r=>ids.includes(r.id)))}:{}),
  // The Tag field with no tags yet says so, with the way to make some (Configuration › Tags).
  ...(f.key==='tags'?{empty:{text:'No tags yet',action:ctx.permits(CAPABILITY.ADMIN,CAPABILITY.COORDINATOR)?{label:'Create tags',run:()=>ctx.navigate('configuration/tags')}:undefined}}:{})}));
