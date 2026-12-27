/** Whether a worker still reports on the running auto-schedule run this page follows.
 *  Two signs come with each status answer: the job's heartbeat (every second) and the last sign of the worker that holds
 *  the job (every ten seconds, a write of its own). The worker writes both by its own clock, so they are never compared
 *  with a time: the page watches whether either changes and counts, by its own clock, how long neither did. */
import type {Row} from './types.js';

/** Silence of both signs before the page says so. A living worker was silent for up to 47 s (measured on a
 *  large department on a busy machine), and storing a finished run's evidence ahead may hold both back for 60 + 10 s (worker
 *  EVIDENCE_SECONDS, EVIDENCE_PORTION_SECONDS): the limits belong together. The lease ends after 600 s. */
export const RUN_SILENT_MS=90_000;
/** Only time in which the server answered counts. A run on screen is read every 1 to 3 s; after a longer gap (a sleeping
 *  laptop, a background tab, a lost connection) the silence starts again. */
export const ANSWER_GAP_MS=10_000;

type Watch={run:string;beat:unknown;seen:unknown;answeredAt:number;silentMs:number};
let watch:Watch|null=null;
const runOf=(job:Row)=>`${job.id} ${job.attempts}`;

/** One status answer. One without the worker's sign and the last attempt (an older server, during an update) means that
 *  neither is known: the silence starts again, and nothing is said until an answer has both. */
export function noteRunAnswer(job:Row,now=performance.now()):void{
  if(job.kind!=='generation')return;
  if(!('worker_seen_at' in job&&'last_attempt' in job)){watch=null;return;}
  const run=runOf(job),beat=job.heartbeat_at,seen=job.worker_seen_at,last=watch;
  const same=last?.run===run&&last.beat===beat&&last.seen===seen,gap=last?now-last.answeredAt:0;
  watch={run,beat,seen,answeredAt:now,silentMs:same&&gap<=ANSWER_GAP_MS?last!.silentMs+gap:0};
}
/** Neither sign has changed for so long that the scheduler may have stopped. It may also only wait for a busy database. */
export const runSilent=(job:Row):boolean=>job.status==='running'&&watch?.run===runOf(job)&&watch.silentMs>=RUN_SILENT_MS;

/** Only what the page knows. The next worker decides what becomes of a run whose worker is lost (claim_job: its saved state,
 *  scheduler version, access and rota), so nothing of that is foretold here. Sure is only that a last attempt is the last. */
export const runSilentWords=(job:Row):string=>job.status==='queued'?'The run was interrupted and waits for the scheduler to take it up again.'
  :`No sign of life from the scheduler for over a minute. If it has stopped, ${job.last_attempt?'this was the run’s last attempt, so it is not started again.':'the run is taken up again, or you see here how it ended.'}`;

/** The worker of this run was stopped in an orderly way, as an update does it, and gave the run back (handed_over names that
 *  attempt). Until another one has taken it, the run still has the attempt that was given back. */
export const runHandedOver=(job:Row):boolean=>['running','queued'].includes(String(job.status))&&job.handed_over!=null;
export const runHandedOverWords=(job:Row):string=>job.status==='running'&&job.handed_over===job.attempts
  ?'The scheduler is being restarted. Your run then goes on.':'The scheduler was restarted, your run goes on.';

/** A lost run that could not be taken up again yet. The server says so itself (recovery_wait), so no silence is counted. */
export const runWaits=(job:Row):boolean=>job.status==='running'&&!!job.recovery_wait;
/** Whether its next try is due: from then on no time is named, only that it comes soon. */
export const nextTryDue=(iso:string,now:number):boolean=>Date.parse(iso)<=now;
/** What is saved, when the next try is and what a person can do. Without `time` (a live region) no time is said. */
export function runWaitsWords(job:Row,now:number,time?:(iso:string)=>string):string{
  const {next_try_at:next,schedule_saved:saved}=job.recovery_wait as {next_try_at:string;schedule_saved:boolean};
  return `${saved?'Your schedule is saved but not finished yet.':'The run was interrupted and could not be taken up again yet.'} ${
    !time?'It is tried again.':nextTryDue(next,now)?'Next try soon.':`Next try about ${time(next)}.`} You can wait, or cancel and run again.`;
}
