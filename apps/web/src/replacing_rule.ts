// What a rule that replaces another limit changes, in words: every limit counts all the work of a period or of a run of days.
import {SESSION_FIELDS} from './conditions.js';
import type {Conditions} from './generated.js';

type Row=Record<string,any>;
const RUNS=['max_consecutive_days','max_consecutive_weekends'];
const isLimit=(rule:Row)=>RUNS.includes(rule.kind)||rule.kind==='max_hours'||rule.kind==='max_duties'||rule.kind==='block_quota'&&['maximum','range'].includes(rule.comparison);
const FLAT=['service_id','service_ids','location_id','location_ids','assignment_type_id','assignment_type_ids'];
const namesSessions=(tree:Conditions|null|undefined):boolean=>(tree?.conditions||[]).some(c=>'conditions' in c?namesSessions(c):SESSION_FIELDS.includes(c.field));

/** Whether a scope names a part of somebody's work (a clinic, place, duty type, days or hours), not only people. */
export const namesWork=(scope:Row|null|undefined)=>!!scope&&(FLAT.some(k=>Array.isArray(scope[k])?scope[k].length:scope[k])||namesSessions(scope.conditions)
  ||!!scope.weekdays&&scope.weekdays.length<7||(scope.start_time||'00:00')!=='00:00'||(scope.end_time||'24:00')!=='24:00');

const period=(rule:Row)=>rule.window==='week'||rule.window_alignment==='calendar_week'?'week':rule.window==='day'?'day':rule.window_alignment==='calendar_month'?'month':'period';

/** Beside a rule that replaces others: who and what keeps them. */
export function replacesWords(names:string,count:number,definition:Row,ends:unknown=null):string{
  const that=count===1?'that rule':'those rules',dates=ends?', on its dates':'';
  if(!namesWork(definition.scope))return `Replaces only ${names} for the people this rule matches${dates}; everyone else keeps ${that}.`;
  const counted=!isLimit(definition.rule)?'':RUNS.includes(definition.rule.kind)?' Days of other work still count.':` With both in one ${period(definition.rule)}, all of it counts and the lower number holds.`;
  return `Replaces only ${names} for the work this rule names${dates}; everyone else, and all other work, keeps ${that}.${counted}`;
}

const PLACE:Record<string,[string,string]>={service:['at this clinic','elsewhere'],session:['at this clinic','elsewhere'],location:['at this place','elsewhere'],
  type:['of this duty type','of other types'],row:['of this duty type','of other types'],day:['on this day','on other days']};

/** Under a new number for one person or one part of the work and the dates chosen beside it, before it is sent. */
export function ownNumberWords(name:string,rule:Row,target:string):string{
  if(target==='person'||target==='assignment')return `On these dates, this number holds for all of this person’s work, instead of “${name}”.`;
  const [here,other]=PLACE[target]||PLACE.service;
  if(!isLimit(rule))return `A narrower rule that replaces “${name}” on these dates for work ${here}.`;
  if(RUNS.includes(rule.kind))return `On these dates, this number holds for work ${here}. Days with work ${other} still count.`;
  const p=period(rule);
  return `On these dates, this number holds for a ${p} with work only ${here}. With work ${other} in the same ${p}, all of it counts and the lower number holds.`;
}
