// What a rule that replaces another limit changes, in words: a stricter number for a part of the work stands beside the limit,
// a looser one holds where all the work is its own.
import {hasEach,SESSION_FIELDS} from './conditions.js';
import type {Conditions} from './generated.js';

type Row=Record<string,any>;
const RUNS=['max_consecutive_days','max_consecutive_weekends'];
const isLimit=(rule:Row)=>RUNS.includes(rule.kind)||rule.kind==='max_hours'||rule.kind==='max_duties'||rule.kind==='block_quota'&&['maximum','range'].includes(rule.comparison);
const FLAT=['service_id','service_ids','location_id','location_ids','assignment_type_id','assignment_type_ids'];
const namesSessions=(tree:Conditions|null|undefined):boolean=>(tree?.conditions||[]).some(c=>'conditions' in c?namesSessions(c):SESSION_FIELDS.includes(c.field));

/** Whether a scope names a part of somebody's work (a clinic, place, duty type, days or hours), not only people. */
export const namesWork=(scope:Row|null|undefined)=>!!scope&&(FLAT.some(k=>Array.isArray(scope[k])?scope[k].length:scope[k])||namesSessions(scope.conditions)
  ||!!scope.weekdays&&scope.weekdays.length<7||(scope.start_time||'00:00')!=='00:00'||(scope.end_time||'24:00')!=='24:00');

const NUMBER:Record<string,string>={max_hours:'hours',block_quota:'amount'};
const numberOf=(rule:Row)=>rule[NUMBER[rule.kind]||'maximum'];
const NO_MEASURE=['kind','hours','maximum','amount','target_amount','target_strength','starts_on','ends_on','repeat'];
const measure=(rule:Row)=>JSON.stringify(Object.entries(rule).filter(([k,v])=>v!=null&&!NO_MEASURE.includes(k)).sort(([a],[b])=>a<b?-1:1));

export type Beside='people'|'stricter'|'looser'|'other';
/** How a rule stands to a limit it replaces, as the check reads it (packages/domain/conditions.py `_beside`): one for people
 *  has all their work; one for a part of the work is stricter (or the same), looser, or of another measure, as a count for each
 *  clinic, place or duty type of its own always is. */
export function standing(own:Row,limit:Row):Beside{
  if(!namesWork(own.scope))return 'people';
  if(own.rule.kind!==limit.rule.kind||measure(own.rule)!==measure(limit.rule)||hasEach(own.scope?.conditions)||hasEach(limit.scope?.conditions))return 'other';
  return Number(numberOf(own.rule))>Number(numberOf(limit.rule))?'looser':'stricter';
}

export type Limit={name:string;definition:Row;sentence:string};
const inner=(sentence:string)=>sentence.replace(/\.$/,'');
const lower=(text:string)=>text.charAt(0).toLowerCase()+text.slice(1);
const PLACES=['service_id','service_ids','location_id','location_ids'];
/** Whether the scope names clinics and places only: "there", else "this work". */
const onlyPlaces=(scope:Row)=>{
  const fields=(tree:Conditions|null|undefined):string[]=>(tree?.conditions||[]).flatMap(c=>'conditions' in c?fields(c):[c.field]);
  const timed=scope.weekdays&&scope.weekdays.length<7||(scope.start_time||'00:00')!=='00:00'||(scope.end_time||'24:00')!=='24:00';
  const named=[...FLAT.filter(k=>Array.isArray(scope[k])?scope[k].length:scope[k]),...fields(scope.conditions).filter(f=>SESSION_FIELDS.includes(f))];
  return !timed&&named.every(k=>PLACES.includes(k));};

/** Beside a rule that replaces others: what holds for the work it names and what holds in all. `where`: that work in words. */
export function replacesWords(where:string,definition:Row,sentence:string,limits:Limit[],ends:unknown=null):string{
  const dates=ends?', on its dates':'',names=(xs:Limit[])=>xs.map(x=>x.name).join(', '),keeps=(xs:Limit[])=>xs.length===1?'that rule':'those rules';
  if(!namesWork(definition.scope))return `Replaces only ${names(limits)} for the people this rule matches${dates}; everyone else keeps ${keeps(limits)}.`;
  const plain=limits.filter(x=>!isLimit(x.definition.rule)||!isLimit(definition.rule)),maximums=limits.filter(x=>!plain.includes(x));
  const place=onlyPlaces(definition.scope),own=`${where||'The work this rule names'}: ${lower(inner(sentence))}`,run=RUNS.includes(definition.rule.kind);
  const looser=maximums.filter(x=>standing(definition,x.definition)==='looser'),beside=maximums.filter(x=>!looser.includes(x));
  const other=beside.filter(x=>standing(definition,x.definition)==='other');
  const all=(xs:Limit[])=>xs.map(x=>`${inner(x.sentence)} in all`).join('. ');
  return [plain.length?`Replaces only ${names(plain)} for the work this rule names${dates}; everyone else, and all other work, keeps ${keeps(plain)}.`:'',
    looser.length?`${own} ${run?`when the last of them has ${place?'work there':'this work'}`:place?'with work only there':'with only this work'}${dates}. Otherwise ${lower(all(looser))}.`:'',
    beside.length?`${own} ${place?'there':'in this work'}${dates}. ${all(beside)}.`:'',
    other.length?`This rule can’t loosen ${names(other)}: the two count differently.`:'',
    maximums.length&&[definition,...maximums.map(x=>x.definition)].some(d=>d.per_person?.length)?'Someone’s own number counts in place of the rule’s.':'']
    .filter(Boolean).join(' ');
}

/** On a limit that others replace: for whom or for which work, and what still stands beside it. */
export function replacedWords(limit:Row,by:{name:string;definition:Row}[]):string{
  const names=(xs:typeof by)=>xs.map(x=>x.name).join(', ');
  const beside=by.filter(x=>isLimit(limit.rule)&&isLimit(x.definition.rule)&&['stricter','other'].includes(standing(x.definition,limit))),rest=by.filter(x=>!beside.includes(x));
  return [rest.length?`For some people${rest.some(x=>namesWork(x.definition.scope))?' or some of their work':''} this rule is replaced by ${names(rest)}.`:'',
    beside.length?`It also holds in all beside ${names(beside)}.`:''].filter(Boolean).join(' ');
}

const PLACE:Record<string,string>={service:'at this clinic',session:'at this clinic',location:'at this place',type:'of this duty type',row:'of this duty type',day:'on this day'};
const period=(rule:Row)=>rule.window==='week'||rule.window_alignment==='calendar_week'?'week':rule.window==='day'?'day':rule.window_alignment==='calendar_month'?'month':'period';

/** What a maximum that holds on some days only counts, in words. Hours and duties a week: all of the week. A quota: the number of
 *  the last day worked does (packages/domain/conditions.py `_last_counts_all`: should they ever count alike, these take the second
 *  words). '' where its dates say everything: one day, a run of days, a share of the period. */
export function wholeWords(rule:Row):string{
  if(!isLimit(rule)||RUNS.includes(rule.kind)||rule.window==='day'||['both','maximum'].includes(rule.proration_bounds))return '';
  const days=Number(rule.window_days)||0,named=period(rule),all=named==='period'&&days?`all ${days} days`:`the whole ${named}`;
  return rule.kind==='block_quota'?`The last number counts ${all}`:`Counts ${all}`;
}

/** Under a new number for one person or one part of the work and the dates chosen beside it, before it is sent. */
export function ownNumberWords(name:string,rule:Row,target:string,number:number):string{
  if(target==='person'||target==='assignment')return [`On these dates, this number holds for all of this person’s work, instead of “${name}”.`,wholeWords(rule)&&wholeWords(rule)+'.'].filter(Boolean).join(' ');
  const here=PLACE[target]||PLACE.service;
  if(!isLimit(rule))return `A narrower rule that replaces “${name}” on these dates for work ${here}.`;
  if(!(number>Number(numberOf(rule))))return `On these dates, this number holds for work ${here}. “${name}” still holds for all work together.`;
  return RUNS.includes(rule.kind)?`On these dates, this number holds when the last of them has work ${here}. Otherwise “${name}” holds.`
    :`On these dates, this number holds for a ${period(rule)} with work only ${here}. Otherwise “${name}” holds for all work together.`;
}
