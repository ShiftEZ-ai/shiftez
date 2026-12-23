/** Whether a worker still reports on the running auto-schedule run this page follows.
 *  Two signs come with each status answer: the job's heartbeat (every second) and the last sign of the worker that holds
 *  the job (every ten seconds, a write of its own). The worker writes both by its own clock, so they are never compared
 *  with a time: the page watches whether either changes and counts, by its own clock, how long neither did. */
import type {Row} from './types.js';

/** Silence of both signs before the page says that the run stopped. A living worker was silent for up to 47 s (measured on a
 *  large department on a busy machine), and storing a finished run's evidence ahead may hold both back for 60 + 10 s (worker
 *  EVIDENCE_SECONDS, EVIDENCE_PORTION_SECONDS): the limits belong together. The lease ends after 600 s. */
export const RUN_SILENT_MS=90_000;
/** Only time in which the server answered counts. A run on screen is read every 1 to 3 s; after a longer gap (a sleeping
 *  laptop, a background tab, a lost connection) the silence starts again. */
export const ANSWER_GAP_MS=10_000;

type Watch={run:string;beat:unknown;seen:unknown;answeredAt:number;silentMs:number};
let watch:Watch|null=null;
const runOf=(job:Row)=>`${job.id} ${job.attempts}`;

/** One status answer. The job list carries no worker sign (`worker_seen_at`), so it says nothing here. */
export function noteRunAnswer(job:Row,now=performance.now()):void{
  if(job.kind!=='generation'||!('worker_seen_at' in job))return;
  const run=runOf(job),beat=job.heartbeat_at,seen=job.worker_seen_at,last=watch;
  const same=last?.run===run&&last.beat===beat&&last.seen===seen,gap=last?now-last.answeredAt:0;
  watch={run,beat,seen,answeredAt:now,silentMs:same&&gap<=ANSWER_GAP_MS?last!.silentMs+gap:0};
}
/** No worker has reported on this run for so long that it is taken to have stopped. */
export const runStopped=(job:Row):boolean=>job.status==='running'&&watch?.run===runOf(job)&&watch.silentMs>=RUN_SILENT_MS;

const STOPPED:Record<string,string>={resumes:'The run stopped. It is taken up again by itself, unless the scheduler or something else it depends on has changed. In that case, run auto-schedule again.',
  last_attempt:'The run stopped. This was its last attempt, so it will not be taken up again.',
  time_used:'The run stopped. Its search time is used up, so it will not be taken up again.'};
/** What becomes of a stopped run, as the server knows it (`if_worker_lost`). The next worker refuses a run of another
 *  scheduler version, of someone without access, or of a rota that is no longer a draft: a new attempt is never promised. */
export const runStoppedWords=(job:Row):string=>job.status==='queued'?STOPPED.resumes!:STOPPED[String(job.if_worker_lost)]||'The run stopped.';
