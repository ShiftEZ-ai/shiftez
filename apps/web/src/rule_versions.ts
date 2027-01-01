// What a rule's proposal changes, and what retiring it or restoring a version does, said before either is confirmed.
import {el,field,formatDate,labelOf,plural,weekdayNames} from './dom.js';
import {lastIncludedDate} from './date_picker.js';
import {SAFETY_RETIREMENT_NOTICE} from './terms.js';
import {get,command} from './api.js';
import {conditionsText} from './conditions.js';
import {RULE_CATALOGUE_V2} from './generated_tables.js';
import {METRIC_WORDS} from './balance_goal.js';
import {returnedWords,backWords,versionsNamed,versionNamed,applies,ruleSettingsOf,words,settingWords,safetyRetirement,changeList,lineChanges} from './rule_words.js';
import type {Child} from './dom.js';
import type {Context} from './forms.js';
import type {QuotaFtePeriod,Conditions,RuleCatalogueEntry,RuleLine} from './generated.js';
import type {Row} from './types.js';
import type {RestoreReply,RestoreConfirmation,RetireReply,RetireConfirmation,Namer,Settings} from './rule_catalogue.js';

export const balanceWords=(on:boolean)=>on?'On — everyone under this rule is compared together':'Off — each line is balanced on its own';
/** A setting's choices in plain words (the stored values are engine names: "assignment", "service_group"). */
const CHOICE_WORDS:Record<string,Record<string,string>>={continuity:{whole_duty:'The same lead for the whole duty',continuous:'A lead at every moment (may hand over)'},aggregation:{assignment:'Each session on its own',service:'Across the clinic',service_group:'Across the clinic group'},
  group_by:{all:'To all duties together',supervisor:'Separately with each supervisor',weekday:'Separately for each weekday'},
  overtime:{include:'Counted',exclude:'Not counted',only:'Only overtime is counted'},rounding:{down:'Down',nearest:'To the nearest',up:'Up'},
  workload_mode:{exact:'Exact regular workload'},
  proration_bounds:{none:'Neither bound (keep whole)',minimum:'Minimum only',maximum:'Maximum only',both:'Both minimum and maximum'},
  proration_basis:{department_days:'Department days',rotation_weekdays:'Rotation weekdays',countable_session_days:'Countable session days',eligible_duty_days:'Eligible duty days'},
  window:{day:'A day',week:'A calendar week',rolling:'Any run of days'},window_alignment:{rolling:'On any day (rolling)',fixed:'Every few days from the first date',calendar_week:'Each calendar week',calendar_month:'Each calendar month'},
  metric:METRIC_WORDS,
  shape:{complete:'The whole weekend or none of it',identical_types:'The same duty type each day'},mode:{together:'Together',apart:'Apart'},
  supervisor_relationship:{any:'Any qualified supervisor',mentor:'Their assigned mentor'},
  balance_by:{none:'Nothing',duties:'Duties',supervisor:'Time with each supervisor',supervisor_group:'Time with the chosen supervisors',service_mode:'In-person and virtual mix'},
  balance_window:{week:'A calendar week',rolling:'Any run of days',rota:'The rota'},balance_target_mode:{physical:'In person',virtual:'Virtual'},
  pairing:{present:'They share a session',supervised:'One supervises the other'},
  turn_period:{week:'Each week',month:'Each calendar month',rota:'Each rota'},history_unit:{days:'Days',weeks:'Weeks',months:'Months'},
  period:{rota:'This rota',rolling:'The last few days or months',since:'Since a date',all_history:'All history',month:'Calendar month',quarter:'Calendar quarter',year:'Calendar year',block:'Each person’s rotation block',custom:'Chosen dates'},
  aim:{equal_share:'An equal share',target:'Each person’s target',min_per_pair:'At least once per pair',max_min:'Raise the lowest',workload_spread:'An even workload spread',tiered_turns:'Ranked fair turns'},share_by:{available_days:'Days each person is available',equal:'Equally',offered:'Overtime each person offered',supervisable_sessions:'Sessions each person can supervise'},
  distribution:{people:'Evenly between people',share:'A share of each person’s duties',period_spread:'Evenly across weeks',pair_limit:'A limit per pair'},
  distribution_period:{week:'Each week',rota:'The whole rota'},selection_period:{duty:'Each duty',week:'Each week'},
  order_scope:{location:'Each location separately',department:'Across all locations (department)'},
  alternation_unit:{day:'Whole day (AM + PM together)',session:'Each session'}};
/** An empty list that means "all of them" (a filter), not "none". */
export const ALL_WHEN_EMPTY:Record<string,string>={assignment_type_ids:'All duty types',service_ids:'All clinics',proration_weekdays:'Every working day',adjust_weekdays:'Any day'};
/** A list setting in words: the names it picks, or what an empty list means (Settings and the line panel say it alike). */
export const idWords=(ctx:Context,f:string,ids:unknown)=>{const rows=ctx.catalogues[listFor(f)]||[];
  return ((ids||[]) as string[]).map(id=>{const r=rows.find(x=>x.id===id);return r?labelOf(r):id;}).join(', ')||ALL_WHEN_EMPTY[f]||'None';};
/** The catalogue's own option words first (setting_option_labels: Groups, Count leaders), then the editor's. */
const OPTION_WORDS:Record<string,Record<string,string>>=Object.assign({},...RULE_CATALOGUE_V2.map(e=>e.setting_option_labels||{}));
export const choiceWords=(f:string,v:string)=>OPTION_WORDS[f]?.[v]||CHOICE_WORDS[f]?.[v]||words(v);
/** A Fair share line's share in words: "150% of a fair share", "2 more than a fair share". */
export const isSingleWeekdaySetting=(f:string)=>f==='weekend_start'||f==='weekday'||f.endsWith('_weekday');
export const singleWeekdayName=(x:unknown):string|null=>{
  if(x===null||x===undefined||x===''||typeof x==='boolean')return null;
  const n=Number(x);
  return Number.isInteger(n)&&n>=0&&n<7?weekdayNames([n]):null;
};
export const contractPeriodWords=(periods:QuotaFtePeriod[])=>periods.map(p=>
  `${formatDate(p.starts_on)} – ${formatDate(lastIncludedDate(p.ends_on))} · ${p.fte_ratio} FTE`).join(', ');
/** A setting's value in words (a condition tree as its sentence, dates, ids as names, choices as their words). */
export function settingValue(ctx:Context,names:Namer,f:string,x:unknown):string{
  if(f==='fte_periods'&&Array.isArray(x))return x.length?contractPeriodWords(x):'Full time';
  const tree=(t:unknown)=>conditionsText(t as Conditions,names.label)||'—';
  const day=isSingleWeekdaySetting(f)?singleWeekdayName(x):null;
  return Array.isArray(x)&&x.some(v=>v&&typeof v==='object')?x.map((t,i)=>`${i+1}. ${tree(t)}`).join(' '):
    typeof x==='string'&&x&&f.endsWith('_id')&&listFor(f)?idWords(ctx,f,[x]):
    f==='share_adjustment'&&x&&typeof x==='object'?shareWords(x as {mode?:string;value?:number}):
    f==='proration_weekdays'||f==='adjust_weekdays'?(Array.isArray(x)&&x.length?weekdayNames(x.map(Number)):ALL_WHEN_EMPTY[f]||'Every working day'):
    day!==null?day:
    typeof x==='string'&&/^\d{4}-\d{2}-\d{2}$/.test(x)?formatDate(f==='ends_on'?lastIncludedDate(x):x):x&&typeof x==='object'&&!Array.isArray(x)?tree(x):Array.isArray(x)?idWords(ctx,f,x):x===null||x===undefined?'None':x===''?'—':typeof x==='boolean'?(x?'Yes':'No'):choiceWords(f,String(x));
}
/** A rule's settings change, one row per setting: what it was and what it becomes (RU-22: never just "Settings changed"). */
export function settingsChange(ctx:Context,names:Namer,before:Settings,after:Settings,e?:Pick<RuleCatalogueEntry,'setting_labels'>):HTMLElement|null{
  const rows=[...new Set([...Object.keys(before),...Object.keys(after)])].flatMap(kind=>[...new Set([...Object.keys(before[kind]||{}),...Object.keys(after[kind]||{})])]
    .filter(f=>JSON.stringify(before[kind]?.[f]??null)!==JSON.stringify(after[kind]?.[f]??null)).map(f=>({kind,f})));
  if(!rows.length)return null;
  return el('table',{class:'rc-settings-diff'},el('thead',{},el('tr',{},el('th',{},'Setting'),el('th',{},'Was'),el('th',{},'Now'))),
    el('tbody',{},...rows.map(({kind,f})=>el('tr',{},el('td',{},settingWords(kind,f,e)),el('td',{class:'muted'},settingValue(ctx,names,f,before[kind]?.[f])),el('td',{},settingValue(ctx,names,f,after[kind]?.[f]))))));
}
export const shareWords=(d:{mode?:string;value?:number})=>(d.mode||'percent')==='percent'?`${d.value??100}% of a fair share`
  :`${Math.abs(d.value??0)} ${(d.value??0)<0?'less':'more'} than a fair share`;
/** Which list an id field picks from (people, duty types, places, ranks, clinics), by its name. */
export const listFor=(field:string)=>/person/.test(field)?'people':/type_ids?$|type_order/.test(field)?'assignment_types':/location/.test(field)?'locations':/category/.test(field)?'categories':/service/.test(field)?'services':'';
/** Changes between two versions of a catalogue rule: switch, balance, rule settings (Was → Now), and changed lines
 *  with old lines rendered under the old settings and new lines rendered under the new settings. */
export function catalogueDiffNodes(ctx:Context,e:RuleCatalogueEntry,prior:Row,proposed:Row,names:Namer):HTMLElement[]{
  const priorRule=prior.definition?.rule||{},rule=proposed.definition?.rule||{};
  const beforeLines=(priorRule.lines||[]) as RuleLine[],afterLines=(rule.lines||[]) as RuleLine[];
  const beforeSettings=ruleSettingsOf(e,prior),afterSettings=ruleSettingsOf(e,proposed);
  const turned=(priorRule.on!==false)!==(rule.on!==false);
  const balanceChanged=(prior.definition?.balance_between_people??true)!==(proposed.definition?.balance_between_people??true);
  const settingsNode=settingsChange(ctx,names,beforeSettings,afterSettings,e);
  const changes=lineChanges(beforeLines,afterLines);
  const nodes:HTMLElement[]=[];
  if(turned)nodes.push(el('p',{},el('b',{},'~ '),rule.on===false?'Turns the rule off':'Turns the rule on'));
  if(balanceChanged)nodes.push(el('p',{},el('b',{},'~ '),'Balance between people: '+balanceWords(proposed.definition?.balance_between_people??true)));
  if(settingsNode)nodes.push(settingsNode);
  if(changes.length||!nodes.length)nodes.push(changeList(e,beforeLines,afterLines,names,afterSettings,undefined,beforeSettings));
  return nodes;
}
/** The versions a confirmation showed, as the retire or restore checks them (id and revision). */
const shownVersions=(rows:Row[])=>rows.map(r=>({id:String(r.id),revision:Number(r.revision)}));
/** A retire's confirmation words for what it brings back (`back`: the server's answer, GET /api/policies/{id}/retirement):
 *  each returning version named as its history names it and whether it applies again, or that none comes back.
 *  `returning` names them again. */
export function retireWords(policy:Row,back:Row[],me?:string,/** Why an earlier version stays retired, when the server says so. */stays?:string):{words:string;returning:string}{
  const replaced=(policy.definition?.merged_ids||[]).length,returning=versionsNamed(back,policy,me);
  // A rule that applies to no rota now (inactive or switched off) does not stop applying: it is retired as it is.
  const [one,many]=applies(policy)?['This version stops applying','It stops applying to rotas being planned']
    :['This version is retired (it applies to no rota now: inactive or switched off)','It is retired (it applies to no rota now: inactive or switched off)'];
  const words=[safetyRetirement(policy)?SAFETY_RETIREMENT_NOTICE:'',
    back.length===1&&applies(back[0])?`${one} and the version it replaced applies again, as approved: ${returning}.`
      :back.length?`${back.length===1?one:many}. ${backWords(back,policy,me,()=>'')}`
      :stays?`${many}.`
      :replaced?`${many}. No earlier version comes back: ${replaced===1?'the version it replaced stays':`the ${plural(replaced,'rule')} it replaced stay`} retired.`
      :`${many}.`,stays||'',
    'Published rotas keep the rules they were approved under.'].filter(Boolean).join(' ');
  return {words,returning};
}
/** A restore's confirmation words (`plan`: the server's answer, GET /api/policies/{id}/restoration): whether the rule
 *  applies to rotas again (as approved before its retirement) and each version in force now that it retires again
 *  (one that is inactive now is named so). */
export function restoreWords(policy:Row,plan:{active:boolean;retiring:Row[]},me?:string):{words:string;retiring:string}{
  const retiring=plan.retiring.map(r=>versionNamed(r,policy,me)+(applies(r)?'':' (not applying now)')).join('; ');
  const words=[applies({active:plan.active,definition:policy.definition})?'It applies again as it was approved, to rotas being planned.'
      :plan.active?'It comes back switched off, as it was before it was retired: it does not apply to rotas being planned.'
      :'It comes back inactive, as it was before it was retired: it does not apply to rotas being planned.',
    plan.retiring.length===1?`The version in force now is retired again: ${retiring}.`
      :plan.retiring.length?`The ${plural(plan.retiring.length,'version')} in force now are retired again: ${retiring}.`:'',
    'Published rotas keep the rules they were approved under.'].filter(Boolean).join(' ');
  return {words,retiring};
}
const versionsIntro=(rows:Row[],policy:Row,me:string|undefined,describe:(version:Row)=>Child,one:string,many:string)=>rows.length
  ?el('div',{},el('p',{},rows.length===1?one:many),...rows.map(r=>el('div',{},rows.length>1?el('strong',{},versionNamed(r,policy,me)):'',describe(r)))):undefined;
/** A retire's confirmation, on every rule page: what the retire will bring back, read from the server (the retire's own
 *  rule), never assumed from the versions it replaced. Each returning version is named as its history names it and by
 *  what it asks (`describe`, the page's own history cue). `retire` sends what was shown: the server refuses, changing
 *  nothing, when the retire would do otherwise (its reason or the rules changed). */
export async function retireConfirmation(policy:Row,me:string|undefined,describe:(version:Row)=>Child):Promise<RetireConfirmation>{
  const {brings_back:back,stays_retired:stays}=await get<{brings_back:Row[];stays_retired?:string}>(`/api/policies/${encodeURIComponent(policy.id)}/retirement`,{fresh:true});
  return {words:retireWords(policy,back,me,stays).words,intro:versionsIntro(back,policy,me,describe,'What comes back:','What comes back, rule by rule:'),
    returned:reply=>returnedWords(policy,back,reply.restored||[],me),
    retire:reason=>command<RetireReply>('policy.retire',{reason,brings_back:shownVersions(back)},policy.id,policy.revision)};
}
/** A restore's confirmation: whether the rule applies again and the versions in force now that the restore retires
 *  again, read from the server (the restore's own rule). `restore` sends what was shown: the server refuses, changing
 *  nothing, when the restore would retire anything else. */
export async function restoreConfirmation(policy:Row,me:string|undefined,describe:(version:Row)=>Child):Promise<RestoreConfirmation>{
  const plan=await get<{active:boolean;retiring:Row[]}>(`/api/policies/${encodeURIComponent(policy.id)}/restoration`,{fresh:true});
  return {words:restoreWords(policy,plan,me).words,retiring:plan.retiring,
    intro:versionsIntro(plan.retiring,policy,me,describe,'What is retired again:','What is retired again, rule by rule:'),
    restore:reason=>command<RestoreReply>('policy.restore',{reason,retiring:shownVersions(plan.retiring)},policy.id,policy.revision)};
}
