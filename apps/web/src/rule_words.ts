// What a rule and its lines say, in words: read by every page that names a rule, without rule_catalogue.ts, which edits
// them and which a page loads only for that.
import {departmentWeekend} from './dom.js';  // the weekend a new rule starts from
import {WEEKEND_START_DEFAULT,WEEKEND_DAYS_DEFAULT} from './generated.js';
import {el,button,field,formatDate,labelOf,plural,weekOrder,WEEKDAYS,CAPABILITY,roleLabel,moreWords} from './dom.js';
import {lastIncludedDate} from './date_picker.js';
import {get} from './api.js';
import {RULE_FIELDS,conditionsText,entriesWords,isDateCondition,placeWord,literalValues,negativeOp} from './conditions.js';
import {safetyRule,catalogueEntryOf,MODE_LABELS} from './form_facts.js';
import {CALENDAR_DAY,runWords,rangeParts,isZeroMax,partsText,levelWords,VARIES,UNRESOLVED,variesLevel} from './rule_numbers.js';
import {NEVER_OVERRIDDEN,STAFFING_COMBINATION_KIND} from './generated.js';
import {goalMeasure} from './balance_goal.js';
import {staffingCombinationChanges} from './staffing_combinations.js';
import type {Context} from './forms.js';
import type {NumberPart} from './rule_view.js';
import type {Conditions,RuleCatalogueEntry,RuleLine} from './generated.js';
import type {Row} from './types.js';
import type {Applied,Settings,Entry,AppliedLine,Inherited,Namer,Change} from './rule_catalogue.js';

export const linesOf=(e:Entry):RuleLine[]=>(e.rule?.definition?.rule?.lines||[]) as RuleLine[];
// ---- Words for a line (one place: the Rules database, Needs attention and the rule page) ----
export type Num={value?:number|null;level?:string|null};
export type LineNumbers=Pick<RuleLine,'numbers'>&{mandatory_reasons?:Record<string,string>};
export const displayedStrength=(line:LineNumbers|undefined,key:string,level:string|null|undefined)=>{
  const reason=line?.mandatory_reasons?.[key];return {level:reason?'mandatory':level??null,reason};
};
/** One number: "3" (its strength is shown beside it in words, `levelWords`). One set to none reads as noNumberText. */
export const numberText=(n:Num)=>n.value==null?'—':String(n.value);
export const shown=numberText;
/** A line's numbers in parts: "2 – 5 → 4" (min – max → target), "≥ 2", "≤ 3", "→ 4", "applies", "priority 3"
 *  (`rangeParts`, the one style), each with its strength (`level`). A blank number taken from a broader line is marked
 *  "↰" (`inherited`); an explicit None is no number. */
export function numberParts(line:LineNumbers|undefined,inh?:Inherited,applies='applies',applied?:AppliedLine):NumberPart[]{
  const own=(line?.numbers||{}) as Record<string,Num>;
  const get=(k:string):NumberPart|null=>{const o=own[k],i=inh?.[k];if(o)return o.value==null&&k!=='apply'?null:{text:shown(o),...displayedStrength(line,k,o.level??appliedLevel(applied?.[k])??i?.level)};
    return i&&i.value!=null?{text:shown(i)+'↰',from:i.from,...displayedStrength(line,k,i.level)}:null;};
  const out=rangeParts(get('min'),get('max'),get('target'));
  for(const [k,x] of Object.entries(own)){if(['min','max','target'].includes(k)||x.value==null&&k!=='apply')continue;
    const sep=k==='apply'&&applies.toLowerCase()===MODE_LABELS.allowed_ranks.toLowerCase()?'; ':' · ';
    out.push(...(out.length?[{text:sep}]:[]),{text:k==='apply'?applies:`${k.replace('_',' ')} ${shown(x)}`,...displayedStrength(line,k,x.level??appliedLevel(applied?.[k]))});}
  return out;
}
/** A number's blank strength as the live read applies it (`applied`, the server's applied_strengths for it): one level,
 *  VARIES with the levels for several (variesLevel), UNRESOLVED for null; undefined when the server does not list it (then read as before). */
export const appliedLevel=(cell:AppliedLine[string]|undefined):string|undefined=>cell===undefined?undefined:cell?.length===1?cell[0]:cell?.length?variesLevel(cell):UNRESOLVED;
/** One future date on which an inherited blank strength changes (the server's strength_changes). */
export type StrengthChange={from:string;levels:AppliedLine[string]};
export type StrengthChangesLine=Record<string,StrengthChange[]>;
export type StrengthChanges=Record<string,StrengthChangesLine>;
/** "advisory · medium from 11 Oct 2026" (or several joined by ", "); '' when no future change. */
export function strengthChangeWords(changes?:readonly StrengthChange[]):string{
  if(!changes?.length)return '';
  return changes.map(c=>`${levelWords(appliedLevel(c.levels)).toLowerCase()} from ${formatDate(c.from)}`).join(', ');
}
export const numbersText=(line:LineNumbers|undefined,inh?:Inherited,applies?:string,unit='',applied?:AppliedLine)=>{const p=numberParts(line,inh,applies,applied);return p.length?partsText(p,unit):'';};
/** Supervision's number-free slot restricts which trainee ranks a supervisor may take (mode: allowed_ranks). */
export const allowedRanksApply=(e:Pick<RuleCatalogueEntry,'numbers'>)=>!!e.numbers?.apply?.some(s=>s.kind==='supervision_limit'&&s.fixed?.mode==='allowed_ranks');
export const combinationSlot=(e:RuleCatalogueEntry,k='apply')=>e.numbers?.[k]?.some(slot=>slot.kind===STAFFING_COMBINATION_KIND);
export const appliesWord=(e:RuleCatalogueEntry)=>e.id==='absence_closure'?'closure policy':e.modes?.includes('no_duties')?'no duties':allowedRanksApply(e)?MODE_LABELS.allowed_ranks.toLowerCase():combinationSlot(e)?'staffing combinations':undefined;
const kindOf=(field:string)=>RULE_FIELDS.find(f=>f.key===field)?.kind||'';
/** Names for record ids (catalogue rows by id, built once per draw: 1,000 lines stay fast) and tags. */
export function namer(ctx:Context){
  const cache=new Map<string,Map<string,Row>>(),tags=new Map((ctx.catalogues.tags||[]).map(t=>[t.id,t]));
  const of=(kind:string)=>{let m=cache.get(kind);if(!m){m=new Map((ctx.catalogues[kind]||[]).map(r=>[r.id,r]));cache.set(kind,m);}return m;};
  const label=(field:string,value:string)=>{const tag=tags.get(value);if(tag)return '#'+tag.name;if(field==='roles')return roleLabel(value);const kind=kindOf(field);return kind?labelOf(of(kind).get(value)):value;};
  return {label,tag:(value:string)=>tags.get(value)};
}
/** A who or where value in words: a clinic in a who is the people who can work there, never the clinic itself. */
export const valueText=(names:Namer,field:string,v:string)=>(field==='eligible_service_ids'?'Can work at ':'')+names.label(field,v);
/** A who or where in plain words ("Everyone", "Interns · #exceptional_trainee"), for search, filters and tooltips. */
/** `max`: a list longer than this names its first ones and "+N more" (a diff line naming 30 clinics). */
export function treeText(tree:Conditions|null|undefined,names:Namer,none:string,max=Infinity):string{
  if(!tree?.conditions?.length)return none;
  // A date set after another where reads "Clinic A · on Public holidays (Eid al-Fitr)"; first, the caller says "on".
  // A compared value (Duty date is within 7 days before the duty, Is empty) reads as the shared sentence.
  return tree.conditions.map((c,i)=>'conditions' in c?'('+treeText(c,names,none,max)+')':c.value!=null||c.op==='empty'||c.op==='not_empty'?conditionsText({match:'all',conditions:[c]},(f,v)=>valueText(names,f,v))
    :(negativeOp(c.op)?'except ':i&&isDateCondition(c)?'on ':'')+c.values.slice(0,max).map(v=>valueText(names,c.field,v)).join(c.op==='all'?' + ':', ')+(c.values.length>max?' '+moreWords(c.values.length-max):'')+entriesWords(c)).join(tree.match==='any'?' or ':' · ');
}
/** The values a who or where names (flat; nested groups as one). */
export const valuesOf=(tree:Conditions|null|undefined):{field:string;value:string;op:string}[]=>(tree?.conditions||[]).flatMap(c=>'conditions' in c?valuesOf(c):literalValues(c).map(value=>({field:c.field,value,op:c.op||'any'})));
export const KIND_NOUN:Record<string,[string,string]>={person_ids:['person','people'],category_ids:['rank','ranks'],programme_ids:['programme','programmes'],capability_ids:['skill','skills'],
  rotation_type_ids:['rotation','rotations'],cohort_ids:['cohort','cohorts'],tags:['tag','tags'],eligible_service_ids:['clinic they can work at','clinics they can work at'],
  service_ids:['clinic','clinics'],location_ids:['place','places'],assignment_type_ids:['duty type','duty types'],usual_assignee_ids:['usual assignee','usual assignees']};
/** "6 ranks", "Dr H. Faris", "R1, R2", "Everyone": a who or where counted in words (names up to two values). */
export function countWords(tree:Conditions|null|undefined,names:Namer,none:string):string{
  const values=valuesOf(tree);
  if(!tree?.conditions?.length)return none;
  // Filters in groups (a or b, and not c) are counted as filters: their words are the panel's, not a title's.
  if(tree.conditions.some(c=>'conditions' in c))return plural(tree.conditions.flatMap(c=>'conditions' in c?c.conditions:[c]).length,'filter');
  // One or two values read as their names ("Physical Urgent Care · Evening shift"): a count would hide which.
  if(values.length<=2)return treeText(tree,names,none);
  const summarize=(list:typeof values)=>{const kinds=[...new Set(list.map(v=>names.tag(v.value)?'tags':v.field))];
    return kinds.length===1?plural(list.length,...(KIND_NOUN[kinds[0]]||['value','values'])):plural(list.length,'value');};
  const pos=values.filter(v=>!negativeOp(v.op)),neg=values.filter(v=>negativeOp(v.op));
  if(!pos.length)return `except ${summarize(neg)}`;
  if(neg.length)return `${summarize(pos)} · except ${summarize(neg)}`;
  return summarize(pos);
}
/** A rule's strength, said once on its row: its one level when every number shares it, else Mandatory and Advisory. A
 *  blank strength reads as the live read applies it (`applied`: each level it applies at, Strength couldn’t be read for null);
 *  one the server does not list (a captured source, a changed draft) as the rule's fallback level. `defining`: a number
 *  that varies also adds Strength varies (the pack's Definitions, for the words its lines use). `hideBlank`: lines whose
 *  blank strength is hidden in the list (reaches no active person today) are skipped so the rule summary matches its lines. */
export function ruleLevels(e:RuleCatalogueEntry,lines:readonly RuleLine[],applied?:Applied,defining=false,hideBlank?:(line:RuleLine)=>boolean):string[]{
  const all=[...new Set(lines.flatMap((l:RuleLine&LineNumbers)=>Object.entries(l.numbers||{}).flatMap(([k,n]):string[]=>{const cell=applied?.[l.id]?.[k],own=n?.level;
    if(l.mandatory_reasons?.[k])return ['mandatory'];
    if(own!=null)return [own];
    if(applied&&hideBlank?.(l))return [];
    return cell===undefined?[fallbackLevel(e,k)]:!cell?.length?[UNRESOLVED]:[...cell,...(defining&&cell.length>1?[VARIES]:[])];})))].filter(v=>v!=='off');
  return all.length<=1?all:[...new Set(all.map(v=>v==='mandatory'||v===VARIES||v===UNRESOLVED?v:'advisory'))];
}
/** The days a line holds on: none set (or an empty list) is every day, as the server reads it. */
export const daysOf=(l:Pick<RuleLine,'weekdays'>)=>l.weekdays?.length?l.weekdays:[0,1,2,3,4,5,6];
export function daysText(l:Pick<RuleLine,'weekdays'|'start_time'|'end_time'>):string{
  const days=daysOf(l),order=weekOrder(),short=(d:number)=>WEEKDAYS[d].slice(0,3);
  const run=days.length>2&&order.filter(d=>days.includes(d)).every((d,i,a)=>!i||order.indexOf(d)===order.indexOf(a[i-1])+1);
  const sorted=order.filter(d=>days.includes(d));
  const text=run?`${short(sorted[0])}–${short(sorted[sorted.length-1])}`:sorted.map(short).join(', ');
  return text+(l.start_time&&l.start_time!=='00:00'||l.end_time&&l.end_time!=='24:00'?` ${l.start_time||'00:00'}–${l.end_time||'24:00'}`:'');
}
/** When a line holds: "Always", "1 Sep → 30 Nov" (the end shown is the last day included), "From 1 Sep", "Until 30 Nov". */
export function validParts(l:Pick<RuleLine,'starts_on'|'ends_on'>&Partial<RuleLine>):string[]{
  const given=givenDates(l);
  if(given)return [formatDate(given[0]),`→ ${formatDate(lastIncludedDate(given[1]))}`,'(end set by the app)'];
  const a=l.starts_on&&formatDate(l.starts_on),b=l.ends_on&&formatDate(lastIncludedDate(l.ends_on));
  return a&&b?[a,`→ ${b}`]:a?[`From ${a}`]:b?[`Until ${b}`]:['Always'];
}
export const validText=(l:Pick<RuleLine,'starts_on'|'ends_on'>&Partial<RuleLine>):string=>validParts(l).join(' ');
/** The dates the app gives a line nobody ended, by the server's last check of exactly this line (its `dated`): a limit
 *  counted over one block holds for a year. One that repeats has no end, and no word here. */
export const appDates=new Map<string,{line:string;dates:[string,string]}>();
export const dateKey=(l:Partial<RuleLine>)=>JSON.stringify([l.numbers,l.measure,l.period,l.settings,l.starts_on||null]);
const givenDates=(l:Partial<RuleLine>):[string,string]|null=>{if(!l.id||l.ends_on)return null;const g=appDates.get(l.id);return g&&g.line===dateKey(l)?g.dates:null;};
// ---- Proposing (every change is a proposal another person approves) ----
export const newLine=(e:RuleCatalogueEntry):RuleLine=>({id:crypto.randomUUID(),...JSON.parse(JSON.stringify(e.default_line||{})),numbers:{...(e.default_line?.numbers||{})},
  // A Workload line counts something over a period: the entry's first measure, per calendar week (its default settings).
  ...(e.measures?.length?{measure:e.measures[0] as RuleLine['measure'],period:{kind:'calendar_week'}}:{})});
// ---- The page ----
/** Catalogue v2 (one rule per idea) once the department holds no rule in the old representation; the server
 *  resolves it (the same rule as its DEPARTMENT_CONVERSION_REQUIRED admission). */
export const catalogueVersion=(ctx:Context)=>ctx.me.catalogue_version;
/** Said to someone who reads a rule and may not change it: who can. */
export const WHO_EDITS_RULES='Only to read here: a coordinator proposes changes, an approver decides.';
/** The rule in force of the same catalogue entry as `rule` (itself while in force), for a version a draft still holds. Of
 *  several, the one that still has the line asked for. */
export const ruleInForce=(policies:readonly Row[],rule:Row,lineId?:string|null):Row|undefined=>{const own=rule.definition?.rule;
  if(own?.kind!=='catalogue'||rule.definition.workspace_id||rule.status==='proposed')return undefined;
  const live=policies.filter(p=>p.status==='active'&&!p.definition?.workspace_id
    &&p.definition?.rule?.kind==='catalogue'&&p.definition.rule.id===own.id&&(p.definition.rule.catalogue_version||1)===(own.catalogue_version||1));
  return live.find(p=>p.id===rule.id)||live.find(p=>!!lineId&&(p.definition.rule.lines||[]).some((l:Row)=>l.id===lineId))||live[0];};
/** That rule's page, at the same line while it still has it. */
export const inForcePath=(rule:Row,lineId?:string|null)=>`rules/${encodeURIComponent(rule.definition.rule.id)}`
  +(lineId&&(rule.definition.rule.lines||[]).some((l:Row)=>l.id===lineId)?`/${encodeURIComponent(lineId)}`:'');
/** Who may read a rule's combined detail (GET /api/rules/catalogue/{id}/detail), so who has the rule's page: the server's own
 *  permission for it, never a list of roles kept here. */
export const readsRules=(ctx:Context)=>ctx.permits(CAPABILITY.RULES_READ);
/** Who may ask what a rule changes in the rotas being planned (GET /api/policies/{id}/impact). */
export const maySeeImpact=(ctx:Context)=>ctx.permits(CAPABILITY.ADMIN,CAPABILITY.COORDINATOR,CAPABILITY.APPROVER);
/** Whose line counts, in words (contextual help, never a key entry: it is a rule of reading, not a mark). */
export const whoWins=(e:Pick<RuleCatalogueEntry,'safety'|'mixed_safety'>)=>e.safety&&!e.mixed_safety?'Every matching line applies; the strictest binds.'
  :'Among lines with the same where, the most specific who wins: a person, then a rank, programme, tag or skill, then everyone.';
/** One of a rule's units ("1 duty", "1 person"). */
export const ONE:Record<string,string>={people:'person',duties:'duty',hours:'hour',days:'day',weekends:'weekend',minutes:'minute',trainees:'trainee',units:'unit'};
/** "at most 6 duties per week", "between 2 and 5 people per session, aiming for 4", "keep off applies": a line's numbers
 *  in words, with the number the breakdown repeats. */
export function amountWords(e:RuleCatalogueEntry,l:RuleLine,inh?:Inherited,rule:Settings={},applied?:AppliedLine):{main:number|null;text:string;level:string|null|undefined}{
  // A number the line leaves blank is the broader line's (blank inherits); None is no number.
  const own=(k:string)=>l.numbers?.[k],n=(k:string)=>own(k)?own(k)!.value??null:inh?.[k]?.value??null;
  const min=n('min'),max=n('max'),target=n('target'),main=max??min??target,key=max!=null?'max':min!=null?'min':'target';
  const level=strengthOf(e,key,l,inh,applied);
  // "No limit" is a decision; a number not given yet is not.
  const none=noLimitWords(l),noNumber=none?onThisLine(none):'no number yet';
  if(allowedRanksApply(e)){
    const only=!!l.numbers?.apply,ranks=MODE_LABELS.allowed_ranks;
    if(isZeroMax(min,max,target))return {main:0,level,text:only?`No trainees; ${ranks.toLowerCase()}`:'No trainees'};
    if(max!=null)return {main:max,level,text:only?`Up to ${max}; ${ranks.toLowerCase()}`:`Up to ${max}`};
    if(only)return {main:null,level:strengthOf(e,'apply',l,inh,applied),text:ranks};
    return {main:null,level:undefined,text:`${e.name.toLowerCase()} — ${noNumber}`};
  }
  if(main==null)return {main:null,level:l.numbers?.apply?strengthOf(e,'apply',l,inh,applied):undefined,text:l.numbers?.apply?(e.modes?.includes('no_duties')?'no duties':`${e.name.toLowerCase()} applies ${goalUnit(e,l,rule)}`.trim()):`${e.name.toLowerCase()} ${numbersText(l)||`— ${noNumber}`}`.trim()};
  if(key==='target'&&e.default_settings?.balance_goal){
    const goal=goalOf(l,rule);
    return {main,level,text:goal.metric?`about ${main} ${goalMeasure(goal,main)}`:`${numberLabel(e,key,true)} ${main}`};
  }
  // A maximum counted over a run says the run ("60 hours in any 14 days"), not the rule's name ("per period").
  const lower=e.name.toLowerCase(),unit=e.unit||'',window=key==='max'?windowText(e,l,rule):'',rest=window||(unit&&lower.startsWith(unit)?lower.slice(unit.length).trim():lower);
  // A Workload line counts its measure over its period; elapsed rest is hours between duties.
  // Team leads count leads, not people: "1 team lead", and one number when the fewest and most agree.
  const leads=Object.values(e.numbers).flat().some(x=>x.kind==='team_lead_requirement');
  if(isZeroMax(min,max,target)){
    const zeroPhrase=leads?'no team leads'
      :e.measures&&l.measure?`no ${measureWords(l.measure,0)} ${periodText(l)}`.trim()
      :e.id==='spread_evenly'?'no gap between holders'
      :e.id==='days_in_a_row'?'no working days'
      :e.id==='weekends_in_a_row'?'no weekends worked'
      :e.id==='consecutive_duty_days'?'no duties'
      :e.modes?.includes('no_duties')?'no duties'
      :unit?['no',unit,rest].filter(Boolean).join(' ')
      :'not allowed';
    return {main:0,level,text:[zeroPhrase,togetherWords(l,rule)].filter(Boolean).join(' ')};
  }
  const what=(v:number)=>leads?`${v} team lead${v===1?'':'s'}`:e.measures&&l.measure?`${v} ${measureWords(l.measure,v)} ${periodText(l)}`.trim():e.modes&&key==='min'?`${v} hour${v===1?'':'s'} between duties`
    :[v,v===1?ONE[unit]||unit:unit,rest].filter(x=>x!=='').join(' ');
  const range=min!=null&&max!=null&&min===max?what(max):min!=null&&max!=null?`between ${min} and ${what(max)}`:max!=null?`at most ${what(max)}`:min!=null?`at least ${what(min)}`:`about ${what(target!)}`;
  return {main,level,text:[range+(target!=null&&(min!=null||max!=null)?`, aiming for ${target}`:''),togetherWords(l,rule)].filter(Boolean).join(' ')};
}
/** Each number keeps its own strength. A target whose slots are advisory can never become mandatory. */
export const mandatoryNumber=(e:RuleCatalogueEntry,k:string)=>e.levels.includes('mandatory')&&!(e.numbers[k]||[]).every(s=>s.advisory);
/** A blank strength with no broader line to take it from: what the server applies (rule_lines._levels' fallback). */
export const fallbackLevel=(e:RuleCatalogueEntry,k:string)=>e.id==='allocation_order'?
  e.default_line.numbers?.[k]?.level??'medium':mandatoryNumber(e,k)?'mandatory':'medium';
/** A number's strength as it applies: its own, else (a number of its own) as the live read applies it, else the broader
 *  line's, else the fallback (null: the broader line's is blank too). */
export function strengthOf(e:RuleCatalogueEntry,k:string,line:RuleLine,inh?:Inherited,applied?:AppliedLine):string|null{
  const own=line.numbers?.[k];
  return displayedStrength(line,k,own?.level??(own?appliedLevel(applied?.[k]):undefined)??(inh?.[k]?inh[k].level:fallbackLevel(e,k))).level;
}
/** K1f Numbers: one row of fields (Minimum | Maximum | Target, or the rule's own numbers), each with its strength as a
 *  "!" chip beside it, the table's own notation: solid "!" mandatory, outline "!" advisory, "↰" taken from the broader
 *  line. The chip opens the shared menu of the strengths that number may have (Mandatory, Advisory · low … critical,
 *  Inherit), the current one ticked; a level never touched is kept as it is. "None" (don't inherit) shows only where a
 *  number is or could be inherited. */
export const LONG_LABELS:Record<string,string>={min:'Minimum',max:'Maximum',target:'Target'};
/** A number a line sets to none, in the one wording: "No limit" for a maximum, "No minimum", "No target". */
export const noNumberText=(k:string,label=LONG_LABELS[k]||NUMBER_LABELS[k]||k)=>k==='max'?'No limit':'No '+label.toLowerCase();
/** A line that sets only that: "No limit", or '' when it has a number or none was given yet. */
export const noLimitWords=(l:Pick<RuleLine,'numbers'>)=>{const own=Object.entries(l.numbers||{});
  return own.some(([k,n])=>k==='apply'||n.value!=null)?'':own.map(([k])=>noNumberText(k)).join(', ');};
/** Other lines can still set a number for the same people, so this speaks of the one line only: "no minimum on this line". */
export const onThisLine=(words:string)=>words.toLowerCase()+' on this line';
/** The rule's settings by old kind: the given version, else the entry's defaults (fair share keeps an empty object). */
export const ruleSettingsOf=(e:Pick<RuleCatalogueEntry,'default_settings'>,policy:Row|null|undefined):Settings=>
  (policy?.definition?.rule?.settings??(policy&&e.default_settings?.balance_goal?{}:e.default_settings??{})) as Settings;
/** The rule's settings by old kind: the version in force, else the entry's defaults. */
export const settingsOf=(e:Entry):Settings=>e.rule?ruleSettingsOf(e,e.rule):{...ruleSettingsOf(e,null),...(e.proposed?{}:newWeekend(e))};
/** A rule not made yet starts from the department's weekend; the contract's default is left out, as before. While its
 *  first version waits for approval nothing is edited, and the approver compares with what was saved: no weekend yet. */
const WEEKEND_KINDS:Record<string,number>={max_consecutive_weekends:1,weekend_shape:2};
const newWeekend=(e:Pick<Entry,'line_settings'|'default_settings'>):Settings=>Object.fromEntries(Object.entries(WEEKEND_KINDS)
  .filter(([kind])=>e.line_settings?.[kind]?.includes('weekend_start')).map(([kind,minimum])=>[kind,ownWeekend(minimum)] as const)
  .filter(([,w])=>w).map(([kind,w])=>[kind,{...e.default_settings?.[kind],...w}]));
/** The department's weekend where a rule has to name it, else null: the contract's default is what a rule without one means. */
const ownWeekend=(minimum=1)=>{const w=departmentWeekend(minimum);
  return w.weekend_start!==WEEKEND_START_DEFAULT||w.weekend_days!==WEEKEND_DAYS_DEFAULT?w:null;};
const namesWeekend=(...settings:(Settings[string]|undefined)[])=>settings.some(s=>s?.weekend_start!=null||s?.weekend_days!=null);
/** The weekend a rule or line takes when it starts counting weekends: the department's. One that counts them already, or
 *  names its weekend (its own or its rule's), keeps what it has. */
export const startingWeekend=(metric:unknown,...settings:(Settings[string]|undefined)[])=>
  metric==='weekends'||namesWeekend(...settings)?null:ownWeekend();
/** A setting's label in plain words, and (SETTING_HELP) one line on what it does where the label alone is not enough. */
const SETTING_WORDS:Record<string,string>={date_set_id:'Date set',independent_minimum:'Separate minimum',include_overtime:'Counts overtime',overtime:'Overtime',window:'Counted over',window_days:'Days in the run',window_alignment:'Periods start',
  metric:'Counts',weekend_start:'Weekend starts on',weekend_days:'Days in a weekend',overtime_only:'Only overtime counts',group_by:'The limit applies',type_order:'Duty order',from_type_ids:'After these duty types',
  to_type_ids:'Not these duty types',within_days:'Within days',series_length:'After a run of',rest_days:'Days off after',from_location_id:'From place',to_location_id:'To place',person_ids:'People',
  when_person_ids:'Only when these people are on duty',mode:'Together or apart',level:'On the same',aggregation:'Counted',assignment_type_ids:'Duty types',service_ids:'Clinics',trainee_category_ids:'Trainee ranks',
  volunteer_required:'Only when they volunteer',overflow_maximum:'Extra places',overflow_category_ids:'Ranks that may use extra places',holder:'Across',maximum_gap:'Maximum gap',required_policy_ids:'Under the limits of',shape:'Shape',participation:'Who counts',rounding:'Round a share',
  workload_mode:'Workload mode',relief_date_set_id:'Regular workload exemption dates',proration_bounds:'Adjust bounds for partial periods',exclude_fixed_schedule:'Exclude fixed-schedule staff',
  proration_basis:'Proration basis',proration_weekdays:'Proration weekdays',prorate_department_days:'Adjust for time in the department',reference_days:'Days for the full number',leave_buffer_days:'Days around leave',period:'Period',period_days:'Days back',turn_period:'Turn period',history_length:'History to include',history_unit:'History unit',aim:'Aim',share_by:'Share by',pairing:'A pair counts when',partners:'Partners',
  priority:'Priority',session_priority:'Session order',order_scope:'Mandatory order scope',overtime_priority:'Overtime order',supervisor_relationship:'Supervisor',balance_by:'Balance',balance_weight:'Balance importance',
  supervisor_conditions:'Preferred supervisors',
  balance_window:'Balance over',balance_window_days:'Days in the run',balance_target_mode:'Mode to aim for',balance_target_share:'Share to aim for (0–1)',
  share_adjustment:'Share of a fair amount',tolerance_percent:'Leeway around the aim (%)',tolerance_units:'Leeway of at least',
  alternation_unit:'Alternation unit',sequence_starts_on:'Sequence starts on',lead_only:'Team lead opportunities only',priority_groups:'Priority groups in order',
  credit_conditions:'Counts only alongside others',credit_minimum_others:'Others needed on the duty',selection_order:'Most preferred first',selection_period:'Choose the group for',
  overtime_extension_days:'Extra days with overtime',distribution:'Share out',comparison:'Groups',period_months:'Months back',weight:'Weight',optimize_greedy:'Also used by the basic scheduler',within:'Duties in the share',
  target_share:'Share to aim for (0–1)',distribution_period:'Spread over',continuity:'Leads through the duty',
  allow_closure:'Allow closure when all usual assignees are unavailable',
  auto_close:'Automatically close eligible draft sessions',
  exclude_from_workload_targets:'Exclude closed sessions from workload targets',
  block_when_mandatory_cover_affected:'Block auto-closure when mandatory cover is affected',
  mandatory_cover_block_scope:'Mandatory cover scope for auto-closure'};
/** A field that means something different in two kinds of one rule reads differently in each (QA, 13 Oct 2026: a
 *  quota's counting block and a limit's run were both "Days in the run", side by side with different values). */
const KIND_SETTING_WORDS:Record<string,string>={'block_quota.window_days':'Days in each counting block','block_quota.window_alignment':'Counting blocks start',
  'block_quota.starts_on':'Counting starts','block_quota.ends_on':'Counting ends (last day)','block_quota.window_anchor_on':'Blocks start on','block_quota.repeat':'Repeats while the line is valid',
  'max_consecutive_days.include_overtime':'Overtime days count toward the run','balance_goal.starts_on':'From','balance_goal.ends_on':'Until (included)'};
/** `e`: the catalogue entry, whose own labels (`setting_labels`) come first. */
export const settingWords=(kind:string,f:string,e?:Pick<RuleCatalogueEntry,'setting_labels'>)=>e?.setting_labels?.[f]||KIND_SETTING_WORDS[`${kind}.${f}`]||SETTING_WORDS[f]||words(f);
export const words=(s:string)=>s.replaceAll('_',' ').replace(/^./,c=>c.toUpperCase());
export const NUMBER_LABELS:Record<string,string>={min:'Min',max:'Max',target:'Target',priority:'Priority',session_priority:'Session priority',lead_priority:'Lead priority',apply:'Applies'};
// JSON object key order is not a line setting; retain every field and array order when comparing versions.
const lineJSON=(l:unknown)=>JSON.stringify(l,(_key,value)=>value&&typeof value==='object'&&!Array.isArray(value)
  ?Object.fromEntries(Object.entries(value).sort(([a],[b])=>a.localeCompare(b))):value);
export function lineChanges(before:RuleLine[],after:RuleLine[]):Change[]{
  const old=new Map(before.map(l=>[l.id,l])),now=new Set(after.map(l=>l.id));
  return [...after.flatMap((l):Change[]=>!old.has(l.id)?[{kind:'added',line:l}]:lineJSON(l)!==lineJSON(old.get(l.id)!)?[{kind:'changed',line:l,was:old.get(l.id)}]:[]),
    ...before.filter(l=>!now.has(l.id)).map((l):Change=>({kind:'removed',line:l}))];
}
export const lineScopeWords=(l:RuleLine,names:Namer,max:number)=>`${treeText(l.who,names,'Everyone',max)} ${placeWord(l.where)} ${treeText(l.where,names,'all clinics',max)}`;
/** "Everyone at #VIP_Clinics · Sun–Sat · 2 – 5! → 4 · 1 Sep → 30 Nov": one line in a sentence (`applied`: its live
 *  applied strengths, for a blank strength; `changes`: any future dates when a blank strength changes). */
export const lineWords=(e:RuleCatalogueEntry,l:RuleLine,names:Namer,max=4,rule:Settings={},applied?:AppliedLine,changes?:StrengthChangesLine)=>{
  const numbers=numbersText(l,undefined,appliesWord(e),e.measures&&l.numbers.apply?'':unitText(e,l,rule),applied)||noLimitWords(l).toLowerCase()||'no number';
  const future=changes?Object.entries(l.numbers||{}).filter(([k,n])=>n?.level===null&&(k==='apply'||n.value!=null))
    .map(([k])=>strengthChangeWords(changes[k])).filter(Boolean):[];
  const scheduled=future.length?`${numbers} (${future.join('; ')})`:numbers;
  return `${lineScopeWords(l,names,max)} · ${daysText(l)} · ${scheduled} · ${validText(l)}`;
};
/** A long list's first items and "Show N more", which shows the rest in place (a move into the catalogue can list
 *  hundreds of lines or rules). */
export function capped(items:HTMLElement[],noun:[string,string],limit=20):HTMLElement[]{
  if(items.length<=limit)return items;
  const rest=items.slice(limit),more:HTMLElement=el('li',{},button(`Show ${rest.length} more ${rest.length===1?noun[0]:noun[1]}`,()=>more.replaceWith(...rest),'',{class:'link-button'}));
  return [...items.slice(0,limit),more];
}
const lineScopeChanged=(c:Change)=>!!c.was&&(lineJSON(c.was.who)!==lineJSON(c.line.who)||lineJSON(c.was.where)!==lineJSON(c.line.where));
export const applyLimitWords=(line:RuleLine)=>line.apply_max_deficit==null?'No Apply deficit limit':`Apply deficit limit ${line.apply_max_deficit}`;
/** A change in words, [was, now]. A changed who or where reads in full on both sides, so a change past the shortened
 *  lists (the fifth person E → F) shows even when a number changed too. */
export function changeWords(e:RuleCatalogueEntry,c:Change,names:Namer,rule:Settings={},beforeRule:Settings=rule,applied?:Applied,beforeApplied?:Applied,changes?:StrengthChanges):[string|undefined,string]{
  const max=lineScopeChanged(c)?Infinity:4;
  const showLimit=c.line.apply_max_deficit!=null||c.was?.apply_max_deficit!=null;
  const words=(line:RuleLine,settings:Settings,lineApplied?:AppliedLine,lineChanges?:StrengthChangesLine)=>lineWords(e,line,names,max,settings,lineApplied,lineChanges)+(showLimit?' · '+applyLimitWords(line):'');
  return [c.was&&words(c.was,beforeRule,beforeApplied?.[c.was.id]),words(c.line,c.kind==='removed'?beforeRule:rule,(c.kind==='removed'?beforeApplied:applied)?.[c.line.id],c.kind==='removed'?undefined:changes?.[c.line.id])];
}
/** A changed line read once, only its changed parts as was → now ("Everyone at … · Sun–Sat · ≤ 7 → ≤ 8 · Mandatory · …");
 *  the whole line on both sides when its parts do not line up. */
export const delta=(was:string,now:string,sides?:[string,string])=>{const a=was.split(' · '),b=now.split(' · ');
  // `sides` names both values where an arrow would read as the rule's own history (a draft set aside, movedNote).
  const pair=(x:string,y:string)=>sides?`${sides[0]} ${x} · ${sides[1]} ${y}`:`${x} → ${y}`;
  return a.length===b.length?b.map((part,i)=>part===a[i]?part:pair(a[i],part)).join(' · '):pair(was,now);};
/** The changes as a list: + added, − removed, ~ changed (what it was → what it is). */
export function changeList(e:RuleCatalogueEntry,before:RuleLine[],after:RuleLine[],names:Namer,rule:Settings={},sides?:[string,string],beforeRule:Settings=rule,applied?:Applied,beforeApplied?:Applied,changes?:StrengthChanges):HTMLElement{
  const list=lineChanges(before,after);
  return el('ul',{class:'rc-diff'},...(list.length?capped(list.map(c=>{const [was,now]=changeWords(e,c,names,rule,beforeRule,applied,beforeApplied,changes);
    const equivalentLabels=c.was&&lineScopeChanged(c)&&lineScopeWords(c.was,names,Infinity)===lineScopeWords(c.line,names,Infinity);
    const combinations=combinationChangeList(c,names);
    const detail=was&&was!==now?delta(was,now,sides):now;
    const suffix=equivalentLabels?' (scope changed)':was===now&&!combinations?' (note or settings)':'';
    return el('li',{class:'rc-diff-'+c.kind},el('b',{},c.kind==='added'?'+ ':c.kind==='removed'?'− ':'~ '),detail+suffix,combinations);}),['change','changes']):
    [el('li',{class:'muted'},'No line changed')]));
}
export const combinationChangeList=(c:Change,names:Namer)=>{
  const lines=staffingCombinationChanges(c.was||(c.kind==='removed'?c.line:undefined),c.kind==='removed'?undefined:c.line,
    group=>treeText(group,names,'Everyone'));
  return lines.length?el('ul',{class:'rc-combination-diff'},...lines.map(text=>el('li',{},text))):'';
};
export function safetyRetirement(policy:Row):boolean{
  const definition=policy.definition,rule=definition?.rule;
  if(!safetyRule(rule))return false;
  const entry=catalogueEntryOf(rule);
  if(!entry)return rule.kind!=='spread_evenly'||definition.severity!=='advisory';
  return (rule.lines||[]).some((line:RuleLine)=>Object.entries(line.numbers||{}).some(([key,number])=>
    (entry.numbers[key]||[]).some(slot=>!slot.advisory&&NEVER_OVERRIDDEN.includes(slot.kind)
      &&(slot.kind!=='spread_evenly'||number?.level==='mandatory'))));
}
/** A rule version as its history names it: the day it was made and who approved it (a name when the server sends one,
 *  "you" for your own). The history list and the retire and restore confirmations all say it. */
export const versionDay=(v:Row)=>formatDate(String(v.created_at||v.starts_on));
export const versionApprover=(v:Row,me?:string)=>v.approved_by_name?String(v.approved_by_name):v.approved_by&&v.approved_by===me?'you':'';
const versionCue=(v:Row,me?:string)=>{const by=versionApprover(v,me);return `the version of ${versionDay(v)}${v.approved_by?`, approved${by?' by '+by:''}`:''}`;};
export const versionNamed=(v:Row,policy:Row,me?:string)=>v.name===policy.name?versionCue(v,me):`${labelOf(v)}, ${versionCue(v,me)}`;
export const versionsNamed=(rows:Row[],policy:Row,me?:string)=>rows.map(r=>versionNamed(r,policy,me)).join('; ');
/** Whether a version applies to rotas: enabled (`active`: for one a retire brings back, as approved before its
 *  retirement) and switched on (its rule's `on`; a version switched off applies nothing, packages/domain/rule_lines.py
 *  _expand). One that does not is named so in every confirmation and message. */
export const applies=(r:Record<string,any>)=>r.active!==false&&r.definition?.rule?.on!==false;
/** The versions a retire brings back (or brought back), by whether each applies to rotas again (`active`, as approved
 *  before its retirement): all applying, or which apply and which come back inactive. `one`: the sentence for a single
 *  version that applies again. */
export function backWords(rows:Row[],policy:Row,me:string|undefined,one:(named:string)=>string):string{
  const on=rows.filter(applies),off=rows.filter(r=>!applies(r)),named=versionsNamed(rows,policy,me);
  if(!off.length)return rows.length===1?one(named):`The ${plural(rows.length,'rule')} it replaced apply again, as they were approved: ${named}.`;
  if(rows.length===1)return `The version it replaced comes back as it was approved, inactive or switched off: it does not apply to rotas being planned: ${named}.`;
  return [`The ${plural(rows.length,'rule')} it replaced come back as they were approved.`,
    on.length?`${on.length===1?'Applies':'Apply'} again: ${versionsNamed(on,policy,me)}.`:'',
    `Back inactive or switched off, not applying to rotas being planned: ${versionsNamed(off,policy,me)}.`].filter(Boolean).join(' ');
}
/** After a retire, or the Undo of a restore: what came back, as the reply says (`restored`: each version with the
 *  `active` it came back with), named as the confirmation named it (`shown`). Empty when nothing came back. */
export function returnedWords(policy:Row,shown:Row[],restored:Row[],me?:string):string{
  const named=new Map(shown.map(r=>[String(r.id),r]));
  const rows=restored.map(r=>({...(named.get(String(r.id))||r),active:r.active,definition:r.definition??named.get(String(r.id))?.definition}));
  return rows.length?backWords(rows,policy,me,v=>`The version it replaced applies again: ${v}.`):'';
}
/** After a restore: whether the rule applies to rotas again (the reply's record: enabled as approved before its
 *  retirement, and switched on) and how many versions it retired again. */
export function restoredWords(record:Row,retired:number):string{
  return (applies(record)?'Rule restored. It applies again to rotas being planned'
      :`Rule restored, ${record.active===false?'inactive':'switched off'} as it was before it was retired (it does not apply to rotas being planned)`)
    +(retired?`, and the ${retired===1?'version':plural(retired,'version')} it replaced ${retired===1?'is':'are'} retired again.`:'.');
}
export const overtimeCapWords=(cap:number|null|undefined)=>cap==null?'':cap===0?'No overtime duties in this period':`At most ${plural(cap,'overtime duty')} in this period`;
// ---- One rule per idea (catalogue v2): a Workload line's mode, measure and period; Rest between duties' modes ----
/** "duty"/"duties", "scheduled hour"/"scheduled hours": a measure (the server's ids) in words. */
export const measureWords=(m:string,n=2)=>{const base=m.replaceAll('_',' ');return n===1?base.replace(/ies$/,'y').replace(/s$/,''):base.endsWith('s')?base:base+'s';};
export const measureText=(l:Pick<RuleLine,'measure'|'numbers'>)=>l.measure&&!('apply' in (l.numbers||{}))?words(l.measure):'';
/** Whether a count line is a quota, not a limit (packages/contracts/rule_catalogue.py workload_settings). */
const quotaLine=(l:Pick<RuleLine,'numbers'>&Partial<RuleLine>)=>['min','target'].some(k=>k in (l.numbers||{}))||!!l.settings?.block_quota
  ||!!l.measure&&!['duties','scheduled_hours'].includes(l.measure)||Number(l.period?.days)>31;
/** "per calendar week", "in any 7 days", "in any 24 hours", "per 14-day block", "from 1 Sep to 30 Sep" (the end shown is the last day). */
export const periodText=(l:Pick<RuleLine,'period'|'numbers'>&Partial<RuleLine>)=>{const p=l.period;if(!p||'apply' in (l.numbers||{}))return '';
  return p.kind==='date_set_occurrence'?'per date-set occurrence'+(p.independent_minimum?' (separate minimum)':''):p.kind==='rolling'?runWords(Number(p.days),quotaLine(l)):p.kind==='day'?CALENDAR_DAY:p.kind==='fixed'?`per ${p.days}-day block`
    :p.kind==='block'?(p.starts_on&&p.ends_on?`from ${formatDate(p.starts_on)} to ${formatDate(lastIncludedDate(p.ends_on))}`:'per block'):`per ${words(p.kind).toLowerCase()}`;};
/** A line's mode in words, from the entry's modes: Workload counts or keeps people off (its Applies); Rest between duties
 *  is elapsed rest (its minimum), or a next-day combination or a preferred spacing (a duty-order setting). shortcut:
 *  reads the slot from the settings present, as slot_for_number does; send it from the server if modes grow. */
export function modeText(e:RuleCatalogueEntry,l:RuleLine,rule:Settings={}):string{
  const modes=e.modes||[],apply='apply' in (l.numbers||{});
  const source=l.source_bindings?.apply?.primitive_kind;
  const mode=modes.includes('no_duties')?(apply?'no_duties':'count'):!apply?modes[0]:source?(source==='shift_succession'?modes[2]:modes[1]):l.settings?.forbidden_transition?modes[1]:(l.settings?.shift_succession||rule.shift_succession)?modes[2]:modes[1];
  return mode?words(mode):'';
}
/** Over what a line's maximum counts when the rule lets it choose (a limit's run: max_hours, max_duties), its own
 *  setting, else the rule's, else the entry's: "per day", "per week", "in any 14 days" (SW3-B-13: "60 hours per period"
 *  hid a 14-day run). '' when the run is fixed by the rule itself (Duties per week says it in its name) or absent. */
export function windowText(e:RuleCatalogueEntry,l:Pick<RuleLine,'settings'>&Partial<RuleLine>,rule:Settings={}):string{
  const slot=(e.numbers?.max||[]).find(x=>x.kind==='max_hours'||x.kind==='max_duties');if(!slot||slot.fixed?.window)return '';
  // Beside a minimum or a target the maximum is the quota's too, over the quota's period.
  if(['min','target'].some(k=>k in (l.numbers||{}))||l.settings?.block_quota){
    const q={...e.default_settings?.block_quota,...rule.block_quota,...l.settings?.block_quota};
    return (q.window_alignment??'rolling')==='rolling'&&q.window_days?runWords(Number(q.window_days),true):'';}
  const s={...e.default_settings?.[slot.kind],...rule[slot.kind],...l.settings?.[slot.kind]},w=String(s.window??'week');
  return w==='rolling'?runWords(Number(s.window_days??7),false):w==='day'?CALENDAR_DAY:`per ${w}`;
}
/** Whether a commitment counts overtime duties only, by the line's own setting or its rule's. */
export const onlyOvertime=(l:RuleLine,rule:Settings)=>({...rule.block_quota,...l.settings?.block_quota}).overtime==='only';
/** What a line's numbers count, after them in a list: "duties per calendar week", "hours between duties", "no duties",
 *  "hours in any 14 days", "overtime duties per block". */
export const unitText=(e:RuleCatalogueEntry,l:RuleLine,rule:Settings={})=>e.measures?(('apply' in (l.numbers||{}))?'no duties':[onlyOvertime(l,rule)?'overtime':'',measureText(l).toLowerCase(),periodText(l)].filter(Boolean).join(' '))
  :e.modes?('min' in (l.numbers||{})?'hours between duties':modeText(e,l,rule).toLowerCase())
  :l.numbers?.max?.value!=null&&windowText(e,l,rule)?`${e.unit||''} ${windowText(e,l,rule)}`.trim():goalUnit(e,l,rule)||leadUnit(l,rule);
/** Team leads counted across concurrent duties together (count_scope), after the line's numbers: "1 team lead across
 *  these duties together". '' when counted per duty. */
const togetherWords=(l:RuleLine,rule:Settings)=>({...rule.team_lead_requirement,...l.settings?.team_lead_requirement}).count_scope==='concurrent_duties'?'across these duties together':'';
const leadUnit=(l:RuleLine,rule:Settings)=>{const t=togetherWords(l,rule),n=l.numbers?.max?.value??l.numbers?.min?.value;return t?`team lead${n===1?'':'s'} ${t}`:'';};
/** As in fair_share_goal_settings, only the parent and line can supply a saved measure. */
export const goalOf=(l:RuleLine,rule:Settings)=>({...rule.balance_goal,...l.settings?.balance_goal});
const goalUnit=(e:RuleCatalogueEntry,l:RuleLine,rule:Settings)=>{
  if(!e.default_settings?.balance_goal)return '';
  const goal=goalOf(l,rule);if(!goal.metric)return '';
  const to=l.numbers?.apply&&!['min','max','target'].some(k=>l.numbers?.[k]?.value!=null)?'to ':'';
  return to+goalMeasure(goal,l.numbers?.target?.value);};
/** The number names a line shows: Workload's Applies keeps people off duty; Supervision's restricts allowed trainee ranks; People per session's sets staffing combinations. */
export const numberLabel=(e:RuleCatalogueEntry,k:string,long=false)=>combinationSlot(e,k)?'Staffing combinations':k==='apply'&&e.modes?.includes('no_duties')?'No duties':k==='apply'&&allowedRanksApply(e)?MODE_LABELS.allowed_ranks:(long&&LONG_LABELS[k])||NUMBER_LABELS[k]||k;
/** "Counting ends 30 Sep 2026, before the line stops applying (no end)": the server's counting_ends facts in words
 *  (rule_lines.counting_attention), for Needs attention, a line's Counts and a person's targets. Ends are exclusive. */
export const countingEndText=(f:{counting_end:string;validity_end?:string|null})=>
  `Counting ends ${formatDate(lastIncludedDate(f.counting_end))}, before the line stops applying (${f.validity_end?formatDate(lastIncludedDate(f.validity_end)):'no end'})`;
export const hasConvertedLimits=(line:RuleLine)=>Object.keys(line.overtime_pins||{}).length>0;
export const convertedLimitNotice='While a converted group is selected, only people covered by its original limits can use this offer. Removing the group removes that restriction.';
