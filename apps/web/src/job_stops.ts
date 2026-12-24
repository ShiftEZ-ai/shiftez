/** Why an auto-schedule run or a rota check stopped and what to do, by its stored code: the contract's one table (JOB_STOPS).
 *  A code it does not list is a fault to report. */
import {JOB_STOPS,type JobStop} from './generated.js';
import type {Row} from './types.js';

export type StopKind=keyof typeof JOB_STOPS;
export function jobStop(kind:StopKind,code:unknown):JobStop{const stops=JOB_STOPS[kind],key=String(code||'');
  return Object.hasOwn(stops,key)?stops[key]!:stops['']!;}
/** The code whose advice a stopped job takes: the fault its own result names (the table's lower-case entries), else its stored
 *  code (contracts job_stop_code). */
export function stopCode(job:Row):string{const status=String(job.result?.status||'');
  return /^[a-z]/.test(status)&&Object.hasOwn(JOB_STOPS.generation,status)?status:String(job.error_code||'');}
export const jobStopWords=(s:JobStop):string=>`${s.what} ${s.next}`;
/** Whether the advice comes with a report. What the person puts right first needs none, except a run given up after its last
 *  attempt: someone may also have to look at the scheduler. */
export const offersReport=(advice:string,code:unknown):boolean=>advice!=='do_first'||code==='WORKER_ATTEMPTS_USED';
/** Beside Check again, which is the next step of a check to run again: said only when something else comes first. */
export const checkStopWords=(code:unknown):string=>{const s=jobStop('validation',code);return s.advice==='run_again'?s.what:jobStopWords(s);};
