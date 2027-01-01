import {probeValidity,el,field,select,check,button,sparkline,duration,durationField,helpButton,attachHelp,badge,statusTone,unavailableNote,type DurationField,type Tone} from './dom.js';
import {serverNow} from './api.js';
import {lazy} from './lazy.js';
import {RETRY_AFTER,settle,skeleton} from './loading.js';
import {runHandedOver,runHandedOverWords,runSilent,runSilentWords,runWaits,runWaitsWords} from './run_watch.js';
import {GENERATION_TIME_FIELDS,AUTOSCHEDULE_ANIMATION_DEFAULTS,AUTOSCHEDULE_ANIMATION_LIMITS,AUTOSCHEDULE_ANIMATION_CHOICES,type AutoscheduleAnimationSettings,type AutoscheduleBigMoveSettings,type AutoscheduleLiveEvent,type AutoscheduleLivePair,type AutoscheduleProgress,GENERATION_PROGRESS_STAGES,GENERATION_SEARCH_FINISHED_STAGES,GENERATION_WEIGHT_PRESETS,SCORE_WEIGHT_LABELS,GENERATION_STOP_FIELDS,GENERATION_CONFLICT_CHOICES,type GenerationOptions,type RotaSummary} from './generated.js';
import type {Row} from './types.js';

/** A run as it is watched, and its preview in the settings: loaded when one is shown. */
export const liveCode=lazy(()=>import('./autoschedule_live.js'));
// What the department's defaults (Configuration › Auto-schedule & scoring, autoschedule_settings.ts) and one run (the
// Schedule's Auto-schedule panel) share: the presets, the choices' names, the time and stop fields and their words.
const WEIGHTS=Object.entries(SCORE_WEIGHT_LABELS) as [string,string][];
// A field's explanation is its "?" beside the label, not helper text under it (it would push the row out of line).
// The input keeps the label's own words as its name (the "?" inside the label would otherwise join it).
const hint=<T extends {wrap:HTMLElement,input:HTMLElement}>(f:T,text:string)=>{const label=f.wrap.querySelector('label'),name=label?.textContent||'';
  f.input.setAttribute('aria-label',name);
  attachHelp(label,helpButton(`About ${name}`,text,'score-help'));return f;};
// The "?" is a 24 px target (WCAG 2.5.8), the size of every icon button.
const group=(legend:string,help:string,...children:Node[])=>{const leg=el('legend',{},legend),fs=el('fieldset',{class:'score-grid'},leg,...children);
  if(help)attachHelp(leg,helpButton(`About ${legend}`,help,'score-help'));return fs;};

/** Run presets come from the contracts: each sets the score weights one run optimises (null = the department's own).
 *  The first is the department default. Coverage and must rules always come first, whatever the preset. */
export type Weights=Record<string,number>;
export const PRESETS=Object.entries(GENERATION_WEIGHT_PRESETS).map(([key,p])=>({key,label:p.label,weights:p.weights as Weights|null}));
export const DEFAULT_PRESET=PRESETS[0].key;
/** Configuration and draft comparison use the same names for stored choices. */
export const GENERATION_CHOICES={
  mode:[{value:'rebalance',label:'Rebalance unlocked assignments'},{value:'fill_gaps',label:'Keep assignments and fill gaps'}],
  balance_measure:[{value:'reserved_hours',label:'Reserved hours'},{value:'duties',label:'Number of duties'}],
  allocation_order:[{value:'weighted',label:'Ranked places only'},{value:'tiered',label:'Ranked and unranked places'}],
  'scoring.wish_period':[{value:'week',label:'Week'},{value:'month',label:'Month'},{value:'quarter',label:'Quarter'}],
  on_conflict:Object.entries(GENERATION_CONFLICT_CHOICES).map(([value,label])=>({value,label})),
  weight_preset:PRESETS.map(({key,label})=>({value:key,label})),
};
/** A preset this browser remembered that the contracts no longer offer falls back to the department default. */
export const knownPreset=(key:string)=>PRESETS.some(p=>p.key===key)?key:DEFAULT_PRESET;
/** The options a run sends: the department's, plus the preset by name (the server resolves its weights). */
export function presetOptions(defaults:GenerationOptions,key:string):GenerationOptions{
  const o=structuredClone(defaults);
  if(knownPreset(key)!==DEFAULT_PRESET)o.weight_preset=key as NonNullable<GenerationOptions['weight_preset']>;
  return o;
}
/** "Coverage 35% · Rules & targets 25% · …" for a preset (the department's weights for the default one). */
export function weightSummary(defaults:GenerationOptions,key:string){
  const w=PRESETS.find(p=>p.key===knownPreset(key))?.weights||(defaults.scoring?.weights||{}) as Weights;
  const total=WEIGHTS.reduce((n,[k])=>n+(Number(w[k])||0),0)||1;
  return WEIGHTS.filter(([k])=>Number(w[k])).map(([k,label])=>`${label} ${Math.round(Number(w[k])/total*100)}%`).join(' · ');
}

/** A run's time as the one duration input (dom.ts durationField): its words, help, default, bounds and unit are the
 *  contract's (GENERATION_TIME_FIELDS), the same words as on Configuration (LEAD-UIUX L10). */
export type TimeKey=keyof typeof GENERATION_TIME_FIELDS;
export function timeField(key:TimeKey,value:number|null|undefined,o:{label?:string;max?:number}={}):DurationField{
  const d=GENERATION_TIME_FIELDS[key];
  return hint(durationField(o.label||d.title,d.unit,value??d.default,{min:d.min,max:o.max??d.max}),d.help);
}
export const fairnessPlateauField=(value:number|undefined)=>timeField('fairness_plateau_seconds',value);
/** Stop when: one run's stop conditions beside its search time (Setup › Change), starting from the department's. Words, defaults and bounds are the contract's (GENERATION_STOP_FIELDS); an empty optional
 *  number is off. `now`: the department's clock ("HH:MM") for the per-run Stop by (a time already past is refused); without
 *  it Stop by is not offered (a department default would be a time on no particular day). */
type StopOptions=Pick<GenerationOptions,'stop_without_improvement_seconds'|'target_gap_percent'|'target_score'|'stop_by'|'on_conflict'>;
const STOP_KEYS=['stop_without_improvement_seconds','target_gap_percent','target_score','stop_by','on_conflict'] as const;
export function stopFields(initial:Partial<StopOptions>,now?:()=>string){
  const F=GENERATION_STOP_FIELDS,num=(k:'target_gap_percent'|'target_score')=>{const f=F[k];
    return hint(field(f.title,'number',initial[k]??'',{required:false,min:f.min,max:f.max,step:f.integer?1:'any'}),f.help);};
  const stall=timeField('stop_without_improvement_seconds',initial.stop_without_improvement_seconds),gap=num('target_gap_percent'),score=num('target_score');
  const clock=now?hint(field(F.stop_by.title,'time',initial.stop_by??''),F.stop_by.help):null;
  const conflict=hint(select(F.on_conflict.title,GENERATION_CHOICES.on_conflict,initial.on_conflict||F.on_conflict.default),F.on_conflict.help);
  conflict.wrap.classList.add('auto-wide');
  const opt=(f:{input:HTMLInputElement})=>f.input.value===''?null:Number(f.input.value);
  const read=():StopOptions=>({stop_without_improvement_seconds:stall.value(),target_gap_percent:opt(gap),target_score:opt(score),
    stop_by:clock?.input.value||null,on_conflict:conflict.input.value as StopOptions['on_conflict']});
  // The shared time input checks the format (and clears its message) first on each input and change; a whole time
  // already past today is refused here, after it.
  const sync=()=>{const v=clock?.input.value||'';if(clock&&now&&/^\d\d:\d\d$/.test(v)&&v<=now())clock.input.setCustomValidity('Choose a time later today.');};
  const set=(d:Partial<StopOptions>)=>{stall.set(d.stop_without_improvement_seconds??F.stop_without_improvement_seconds.default??0);for(const [f,v] of [[gap,d.target_gap_percent],[score,d.target_score],[clock,d.stop_by],[conflict,d.on_conflict||F.on_conflict.default]] as const)
    if(f)f.input.value=v==null?'':String(v);clock?.input.setCustomValidity('');sync();};
  const inputs=[stall,gap,score,...(clock?[clock]:[]),conflict];
  clock?.input.addEventListener('input',sync);clock?.input.addEventListener('change',sync);sync();
  return {stall,gap,score,clock,conflict,inputs,read,set,valid:()=>inputs.every(f=>probeValidity(f.input))};
}
/** What continuing past a rules conflict costs, in the contract's words (Configuration, the run card and its result). */
export const CONFLICT_COST=GENERATION_STOP_FIELDS.on_conflict.help.replace(/^[^.]*\.\s*/,'');
/** Whether a run's stop conditions all equal the department's (unset optional ones are equal). */
export const stopsDefault=(o:Partial<StopOptions>,d:Partial<StopOptions>)=>{const v=(x:Partial<StopOptions>,k:typeof STOP_KEYS[number])=>x[k]??GENERATION_STOP_FIELDS[k].default??null;
  return STOP_KEYS.every(k=>v(o,k)===v(d,k));};
/** "After 5 min, or 10 s without improvement": the run's stop conditions as one line (Stop when, closed). */
export function stopWords(minutes:number,o:Partial<StopOptions>){
  const or=[o.stop_without_improvement_seconds?`${duration(o.stop_without_improvement_seconds)} without improvement`:'',o.target_gap_percent!=null?`within ${o.target_gap_percent}% of the best possible`:'',
    o.target_score!=null?`at score ${o.target_score}`:'',o.stop_by?`at ${o.stop_by}`:''].filter(Boolean);
  return [`After ${duration(minutes*60)}`,...or].join(', or ')+(o.on_conflict==='continue_flagged'?` · rules conflict: ${GENERATION_CONFLICT_CHOICES.continue_flagged.toLowerCase()}`:'');
}
/** The stop conditions a run was accepted with (its stored options; the time Add time gave it included), never the
 *  department's defaults or the form as it is now: "after 8 min, or 10 s without improvement". '' for the basic scheduler. */
export function runStops(job:Row):string{
  const o=job.effective_options as Partial<GenerationOptions>|null|undefined,minutes=Number(job.search_control?.minutes)||Number(o?.search_minutes);
  return o&&minutes?stopWords(minutes,o).replace(/^./,c=>c.toLowerCase()):'';
}
/* ---- Auto-schedule live animation: the one adapter between the contract and the client ----
 * Settings: department `autoschedule_animation` (Configuration › Auto-schedule › Animation); defaults, bounds and
 * choices come from the contract (generated.ts). Events: the solver's better schedules in `job.progress.events`.
 * Nothing else in the client reads either shape. */
export type AnimationSettings=Required<Omit<AutoscheduleAnimationSettings,'big_move'>>&{big_move:Required<AutoscheduleBigMoveSettings>};
export type AnimationMode=AnimationSettings['mode'];
const ANIMATION_DEFAULTS=AUTOSCHEDULE_ANIMATION_DEFAULTS as AnimationSettings;
/** The department's animation settings (the server sends them complete; the contract's defaults fill an older reply). */
export function animationSettings(department:Row|undefined):AnimationSettings{
  const saved=(department?.autoschedule_animation||{}) as Partial<AnimationSettings>;
  return {...ANIMATION_DEFAULTS,...saved,big_move:{...ANIMATION_DEFAULTS.big_move,...saved.big_move}};
}
/** Job-worker liveness from GET /api/workspaces/{id}/summary (RotaSummary). */
export type GenerationWorker=Pick<RotaSummary,'worker_liveness'|'worker_heartbeat_max_age_seconds'>;
export type GenerationLivenessState='active'|'queued'|'requeued'|'stalled'|'offline';
export interface GenerationLiveness{
  state:GenerationLivenessState;
  nonresponding:boolean;
  restarted:boolean;
  attempt:number;
  queueAgeMs:number|null;
  maxAgeMs:number|null;
  workerLiveness:GenerationWorker['worker_liveness']|null;
  label:string;
  /** What a live region says instead of the label: the whole message, once. */
  said?:string;
  /** Beside the label of a running run; none is counted for one that waits for its next try. */
  detail?:string;
  tone:Tone;
}
const ageMs=(iso:unknown,now:number):number|null=>{
  const ts=typeof iso==='string'&&iso?Date.parse(iso):NaN;
  return Number.isFinite(ts)?Math.max(0,now-ts):null;
};
/** Single source of truth for generation worker liveness and restarted-attempt visibility (panel, footer, Recent runs).
 *  A running run is silent when neither sign of its worker changes any more (run_watch.ts). A queued one is judged by the
 *  server's worker_liveness and worker_heartbeat_max_age_seconds, and by how long it waits. */
export function generationLiveness(job:Row,worker?:GenerationWorker|null,now=serverNow()):GenerationLiveness{
  const status=String(job.status||'');
  const attempts=Math.max(0,Number(job.attempts)||0);
  const maxAgeMs=worker&&Number(worker.worker_heartbeat_max_age_seconds)>0?Number(worker.worker_heartbeat_max_age_seconds)*1000:null;
  const workerLiveness=worker?.worker_liveness??null;
  const requeuedAtMs=ageMs(job.search_control?.requeued_at,now);
  const queueAgeMs=requeuedAtMs??ageMs(job.created_at,now);
  // A manual continuation reuses the job row with search_control.attempts_before_requeue (worker/main.py);
  // count attempts within the current phase so repeated manual continuations are not flagged as crash restarts.
  const priorRaw=job.search_control?.attempts_before_requeue;
  const priorAttempts=priorRaw!=null&&priorRaw!==''&&Number.isFinite(Number(priorRaw))?Math.max(0,Number(priorRaw)):null;
  const leaseRecovery=job.error_code==='WORKER_LEASE_EXPIRED'||job.error_code==='WORKER_ATTEMPTS_USED';
  let requeued:boolean;
  let restarted:boolean;
  if(priorAttempts!=null){
    const phaseAttempts=Math.max(0,attempts-priorAttempts);
    requeued=status==='queued'&&(leaseRecovery||phaseAttempts>=1);
    restarted=requeued||(status!=='queued'&&(leaseRecovery||phaseAttempts>1));
  }else{
    requeued=status==='queued'&&attempts>=1&&(leaseRecovery||!job.continuation);
    restarted=requeued||(status!=='queued'&&attempts>1&&(leaseRecovery||!job.continuation));
  }
  const attempt=requeued?attempts+1:attempts;
  const words=runHandedOver(job)?runHandedOverWords(job):'';
  if(status==='running'){
    if(runWaits(job)){
      return {state:'stalled',nonresponding:true,restarted,attempt,queueAgeMs,maxAgeMs,workerLiveness,
        label:'Waits for its next try',said:runWaitsWords(job,now),detail:'',tone:statusTone('attention')};
    }
    if(runSilent(job)){
      return {state:'stalled',nonresponding:true,restarted,attempt,queueAgeMs,maxAgeMs,workerLiveness,
        label:'No sign of life',said:runSilentWords(job),tone:statusTone('attention')};
    }
    if(words){
      return {state:'active',nonresponding:false,restarted:true,attempt,queueAgeMs,maxAgeMs,workerLiveness,
        label:job.handed_over===job.attempts?'Restarting':'Restarted',said:words,detail:words,tone:statusTone('running')};
    }
    return {state:'active',nonresponding:false,restarted,attempt,queueAgeMs,maxAgeMs,workerLiveness,
      label:restarted?`Restarted · attempt ${attempt}`:'',tone:statusTone(restarted?'attention':'running')};
  }
  if(status==='queued'){
    if(!job.id){
      return {state:'queued',nonresponding:false,restarted:false,attempt:0,queueAgeMs:null,maxAgeMs,workerLiveness,
        label:'',tone:statusTone('queued')};
    }
    if(workerLiveness==='not_responding'||workerLiveness==='never_seen'){
      const label=workerLiveness==='never_seen'?'No worker running':'Worker not responding';
      return {state:'offline',nonresponding:true,restarted,attempt,queueAgeMs,maxAgeMs,workerLiveness,
        label,tone:statusTone('attention')};
    }
    // Only judge queue wait against created_at for first attempts unless search_control.requeued_at marks the new wait.
    const hasQueueStart=requeuedAtMs!=null||attempts===0;
    const queueStale=!requeued&&hasQueueStart&&maxAgeMs!=null&&queueAgeMs!=null&&queueAgeMs>=maxAgeMs;
    if(queueStale){
      return {state:'stalled',nonresponding:true,restarted,attempt,queueAgeMs,maxAgeMs,workerLiveness,
        label:'Worker not responding',tone:statusTone('attention')};
    }
    if(requeued&&words){
      return {state:'requeued',nonresponding:false,restarted:true,attempt,queueAgeMs,maxAgeMs,workerLiveness,
        label:'Restarted',said:words,detail:words,tone:statusTone('queued')};
    }
    if(requeued){
      return {state:'requeued',nonresponding:false,restarted:true,attempt,queueAgeMs,maxAgeMs,workerLiveness,
        label:`Restarted · attempt ${attempt}`,said:`${runSilentWords(job)} Restarted · attempt ${attempt}`,tone:statusTone('queued')};
    }
    return {state:'queued',nonresponding:false,restarted:false,attempt,queueAgeMs,maxAgeMs,workerLiveness,
      label:'',tone:statusTone('queued')};
  }
  return {state:'active',nonresponding:false,restarted,attempt,queueAgeMs,maxAgeMs,workerLiveness,
    label:restarted?`Restarted · attempt ${attempt}`:'',tone:statusTone(status)};
}
export type LivePair={shift:string;person:string};
export type LiveEvent={seq:number;adds:LivePair[];removes:LivePair[];truncated:boolean;open_places:number|null;warnings:number|null};
/** A running job as the live view reads it: the step (1–5), the search clock, worker liveness and the solver's events. */
export type LiveProgress={step:number;limit:number;searched:number;searching:boolean;improvements:number|null;events:LiveEvent[];liveness:GenerationLiveness};
const pairs=(list:AutoscheduleLivePair[]|undefined):LivePair[]=>(list||[]).map(x=>({shift:x.shift_id,person:x.person_id}));
/** Search budget and time used: `job.search_control` (Add 5 min) wins over the run's options and the worker's limit. */
export function searchClock(job:Row){
  const p:Row=job.progress||{};
  const limit=Number(job.search_control?.minutes||job.effective_options?.search_minutes)*60||Number(p.time_limit_seconds)||0;
  const searched=Math.max(0,Number(p.search_waited_seconds??p.search_elapsed_seconds??(p.search_started_seconds==null?0:Number(p.elapsed_seconds||0)-Number(p.search_started_seconds))));
  return {limit,searched};
}
/** The latest complete solution a job's progress carries (`progress.solution`), for catching up after missed events. */
export function liveSolution(job:Row,expected?:number):{seq:number;pairs:LivePair[]}|null{
  const s=(job.progress as AutoscheduleProgress|undefined)?.solution;
  if(!s||!Number.isSafeInteger(s.seq)||s.seq<1||expected!==undefined&&s.seq!==expected||'truncated' in s||!Array.isArray(s.pairs)
    ||!s.pairs.every(p=>typeof p?.shift_id==='string'&&p.shift_id.trim()&&typeof p.person_id==='string'&&p.person_id.trim()))return null;
  return {seq:s.seq,pairs:pairs(s.pairs)};
}
/** A step awaited for a view that may have gone meanwhile (another rota, a redraw). */
export class StaleViewError extends Error {
  constructor(){super('View is no longer current');this.name='StaleViewError';}
}
export const isStaleViewError=(error:unknown): error is StaleViewError=>error instanceof StaleViewError;
export const whileFresh=(fresh:()=>boolean)=><T>(step:Promise<T>):Promise<T>=>step.then(v=>{
  if(fresh())return v;
  throw new StaleViewError();
});
/** A run's stage (job.progress.stage) in the contract's words (GENERATION_PROGRESS_STAGES, the one source of labels). */
const stageLabel=(stage:string)=>(GENERATION_PROGRESS_STAGES as Record<string,string>)[stage]||stage;
/** The run's steps in order, each with the stages it covers; the footer reads "n/5 <label>" (Done is the fifth). */
const RUN_STEPS:[string,string[]][]=[['checking',['queued','checking']],['preparing',['preparing']],['searching',['finding','improving','searching','explaining']],
  ['validating',['scoring','validating','summarizing','ready']]];
export const LIVE_STEPS=[...RUN_STEPS.map(([key])=>stageLabel(key)),'Done'];
/** 1–4 for a stage (an unknown or absent stage is the first step, as before stages were reported). */
const stepOf=(stage:string)=>1+Math.max(0,RUN_STEPS.findIndex(([,stages])=>stages.includes(stage)));
/** Where a run still going is, one name everywhere (panel, footer, Recent runs): after the search every stage is the
 *  fourth step, and never "Ready" or 100 % before the run is done. */
export const runStage=(stage:string)=>stepOf(stage)===4?LIVE_STEPS[3]:stageLabel(stage);
export function liveProgress(job:Row,worker?:GenerationWorker|null,now=serverNow()):LiveProgress{
  const p:Row=job.progress||{},stage=String(p.stage||'checking'),done=!['queued','running'].includes(job.status);
  const step=done?5:stepOf(stage);
  const events=((p.events||[]) as AutoscheduleLiveEvent[]).filter(e=>(e.kind??'improvement')==='improvement').map(e=>({seq:e.seq,adds:pairs(e.adds),removes:pairs(e.removes),
    truncated:e.truncated,open_places:e.open_places,warnings:e.warnings}));
  return {...searchClock(job),step,searching:step===3,improvements:p.improvements_found==null?null:Number(p.improvements_found),events,liveness:generationLiveness(job,worker,now)};
}

/** Configuration › Auto-schedule › Animation: how a run shows its changes, with a preview that plays the values typed
 *  (before Save). Labels only (owner rule); limits from the contract; the preview loads the live view module. */
export function animationFields(initial:AnimationSettings,onChange:(value:AnimationSettings)=>void){
  // The contract's choices, each named by its value ("hybrid" → "Hybrid").
  const L=AUTOSCHEDULE_ANIMATION_LIMITS,choices=(list:readonly string[])=>list.map(value=>({value,label:value[0].toUpperCase()+value.slice(1)})),C=AUTOSCHEDULE_ANIMATION_CHOICES;
  const num=(label:string,value:number,[min,max]:readonly [number,number],step:number|string=1)=>field(label,'number',value,{required:true,min,max,step});
  const mode=select('Style',choices(C.mode),initial.mode);
  const big=select('Big move style',choices(C.big_style),initial.big_style);
  const small=select('Small change style',choices(C.small_style),initial.small_style);
  const rows=num('Rows for a big move',initial.big_move.min_row_distance,L.min_row_distance);
  const swaps=check('Swaps',initial.big_move.swaps),fills=check('Fills from Open places',initial.big_move.fills_from_open),cross=check('Moves between sessions',initial.big_move.cross_session);
  const flights=num('Flights at once',initial.max_concurrent_flights,L.max_concurrent_flights),rate=num('Updates per second',initial.max_updates_per_second,L.max_updates_per_second);
  const speed=num('Duration (×)',initial.speed,L.speed,0.1);
  const step=select('Footer step change',choices(C.step_change),initial.step_change);
  const value=():AnimationSettings=>({mode:mode.input.value as AnimationMode,big_move:{min_row_distance:Number(rows.input.value),swaps:swaps.input.checked,fills_from_open:fills.input.checked,cross_session:cross.input.checked},
    big_style:big.input.value as AnimationSettings['big_style'],small_style:small.input.value as AnimationSettings['small_style'],max_concurrent_flights:Number(flights.input.value),
    max_updates_per_second:Number(rate.input.value),step_change:step.input.value as AnimationSettings['step_change'],speed:Number(speed.input.value)});
  const hybrid=group('Big moves','',rows.wrap,swaps.wrap,fills.wrap,cross.wrap,big.wrap,small.wrap);
  const numbers=[rows,flights,rate,speed];
  // The preview plays what is typed while it is valid; the saved settings otherwise.
  const shown=()=>numbers.every(f=>probeValidity(f.input))?value():initial;
  const stage=el('div',{class:'asl-preview-stage'});let replay:(()=>void)|null=null,asked=false,wait=0;
  // The stage keeps the preview's room from the start (app.css); its code is asked for once the stage is seen, or Play preview.
  const play=()=>{if(replay){replay();return;}if(asked)return;asked=true;
    const coming=skeleton('line','Loading the preview…');stage.replaceChildren(coming);
    void liveCode.load().then(async m=>{await settle(coming);replay=m.preview(stage,shown);},
      error=>{asked=false;stage.replaceChildren(unavailableNote('the preview',error,{retry:play,what:'the preview',compact:true}));});};
  const sync=()=>{hybrid.disabled=mode.input.value!=='hybrid';};
  const changed=()=>{sync();onChange(value());window.clearTimeout(wait);wait=window.setTimeout(play,300);};
  for(const f of [mode,big,small,step])f.input.addEventListener('change',changed);
  for(const f of [swaps,fills,cross])f.input.addEventListener('change',changed);
  for(const f of numbers)f.input.addEventListener('input',changed);
  sync();
  const root=el('div',{class:'auto-options'},group('Motion','',mode.wrap,step.wrap),hybrid,group('Pace','',flights.wrap,rate.wrap,speed.wrap),
    el('section',{class:'asl-preview','aria-label':'Preview'},el('div',{class:'asl-preview-head'},el('strong',{},'Preview'),button('Play preview',play,'secondary small')),stage));
  // It plays once when first shown (its tab is drawn when opened), then after each change and on Play preview.
  const seen=new IntersectionObserver(e=>{if(e.some(x=>x.isIntersecting)){seen.disconnect();play();}});seen.observe(stage);
  const valid=()=>{const bad=numbers.find(f=>!probeValidity(f.input));return !bad||bad.input.reportValidity();};
  return {root,value,valid,play};
}

// Auto-schedule progress: the worker reports its stage every few seconds (job.progress). One changing line ("3/5 Searching ·
// 40% · 2 min 14 s used") over one determinate bar reviewed. Only the step is a live region, so
// screen readers hear a stage change, not a ticking clock.
const AIMS:Record<string,string>={targets:'staffing targets',coverage:'staffing cover',rules:'advisory rules and targets',preferences:'preferences',soft:'preferences and a fair spread',changes:'fewer changes',balance:'a fair spread of work',feasibility:'a valid schedule'};
function storedPhases(timings:Row):string[]{
  const phases:Record<string,string>={preparation_seconds:'Preparing assignments',search_seconds:'Searching',diagnostic_seconds:'Explaining conflicts',validation_seconds:'Final checks',minimum_repair_seconds:'Filling required minimums',summary_seconds:'Preparing the result'};
  return Object.entries(phases).filter(([key])=>timings[key]!=null).map(([key,label])=>`${label} ${duration(Number(timings[key]))}`);
}
/** A finished run's length in three times that add up to it (jobTiming says the whole): preparing, searching, and the
 *  final checks, which are all that follows the search; explaining a conflict stands apart where the run did. The search is
 *  the time people waited for it, without what an earlier run it continues had used. A run whose stored times do not fit
 *  its length (an interrupted attempt) lists them as they were stored and claims no sum. */
export function runTimes(job:Row):string[]{
  const r:Row=job.result||{},t:Row=r.phase_timings||{},n=(x:unknown)=>Math.max(0,Number(x)||0);
  const stored=()=>storedPhases(r.search_waited_seconds==null?t:{...t,search_seconds:r.search_waited_seconds});
  if(!job.started_at||!job.completed_at||Number(job.attempts)>1)return stored();
  const total=(Date.parse(job.completed_at)-Date.parse(job.started_at))/1000;
  const parts:[string,number][]=[['Preparing',n(t.request_preparation_seconds)+n(t.preparation_seconds)],
    ['Searching',Math.max(0,n(r.search_waited_seconds??t.search_seconds)-n(job.continuation?.previous_search_seconds))],
    ...(n(t.diagnostic_seconds)?[['Explaining conflicts',n(t.diagnostic_seconds)] as [string,number]]:[])];
  parts.push(['Final checks',total-parts.reduce((sum,[,x])=>sum+x,0)]);
  if(!(parts[parts.length-1][1]>=0))return stored();
  // Whole seconds that add up as they are read: the last part takes what rounding leaves; under a second says "< 1 s".
  let left=total<1?0:Math.round(total);
  return parts.map(([label,x],i)=>{const s=i<parts.length-1?Math.min(left,Math.round(x)):left;left-=s;return `${label} ${duration(s||Math.min(x,.5))}`;});
}

/** What this page has seen of a run's search (job.progress is a snapshot, not a history): the best score at each read
 *  where it changed, and the search clock when the count of better schedules last rose. One run at a time.
 *  shortcut: only observations made by this page are shown; add server-side history to show a complete run. */
let trail={id:'',scores:[] as number[],count:0,at:null as number|null};
const TRAIL_POINTS=120;
function searchTrail(job:Row,searched:number){
  const p:Row=job.progress||{},id=String(job.id||''),count=Number(p.improvements_found||0),best=Number(p.best_score?.total);
  if(trail.id!==id)trail={id,scores:[],count:0,at:null};
  if(count>trail.count){trail.count=count;trail.at=searched;}
  const before=trail.scores[trail.scores.length-1];
  if(Number.isFinite(best)&&p.best_score?.total!=null&&before!==best){trail.scores.push(best);
    if(trail.scores.length>TRAIL_POINTS)trail.scores=trail.scores.filter((_,i)=>i%2===0||i===trail.scores.length-1);}  // bounded: halve, keep the latest
  return {...trail,best:Number.isFinite(best)&&p.best_score?.total!=null?best:null,rose:before!=null&&best>before};
}
/** The search as it goes (stage 3, D76 run card): the best score so far, big, with its line; when the last better
 *  schedule came, or that it is levelling off once nothing better came within the run's own stop window; then three
 *  numbers: open places in the latest schedule, better schedules found, and the stop window. Only facts the job reports
 *  and the options it was accepted with; nothing moves on its own, so reduced motion needs nothing more. Both times are
 *  on the clock shown above them, the search's. */
function searchLine(job:Row,searched:number,searching:boolean):HTMLElement|string{
  const t=searchTrail(job,searched);if(!t.count)return '';
  const stall=Number(job.effective_options?.stop_without_improvement_seconds)||0,quiet=searching&&t.at!=null&&stall>0&&searched-t.at>=stall;
  const round=(n:number)=>Math.round(n*10)/10,lo=Math.floor(Math.min(...t.scores))-1,hi=Math.ceil(Math.max(...t.scores))+1;
  const events=(job.progress?.events||[]) as Row[],open=events.length?events[events.length-1].open_places:null;
  // The engine counts the first schedule from the run's start, preparation included: the search began this much later.
  const p:Row=job.progress||{},began=p.search_started_seconds!=null?Number(p.search_started_seconds):searching&&p.elapsed_seconds!=null?Number(p.elapsed_seconds)-searched:null;
  const first=p.first_solution_seconds!=null&&began!=null?Math.max(.1,Math.min(Number(p.first_solution_seconds)-began,t.at??Infinity)):null;
  const fact=(label:string,value:string)=>el('div',{},el('dt',{},label),el('dd',{},value));
  return el('div',{class:'auto-search'},
    // A better score rises in once (CSS, off with reduced motion); the number is the job's, never animated between.
    el('div',{class:'auto-best-row'},t.best!=null?el('div',{class:'auto-best'},el('b',{class:'auto-best-num'+(t.rose?' num-moved':'')},String(round(t.best))),el('small',{},'best score so far')):'',
      t.scores.length>1?sparkline(t.scores,`Best score so far: from ${round(t.scores[0])} to ${round(t.scores[t.scores.length-1])}`,lo,hi):''),
    t.at!=null||first!=null?el('p',{class:'muted auto-last'},[first!=null?`First schedule after ${duration(first)}`:'',
      t.at==null?'':quiet?`levelling off, none better since ${duration(t.at)}`:`last better at ${duration(t.at)}`].filter(Boolean).join(' · ').replace(/^./,c=>c.toUpperCase())):'',
    el('dl',{class:'auto-facts'},...(open!=null?[fact('Open places',String(open))]:[]),fact('Better schedules',String(t.count)),...(stall?[fact('Stops after no gain',duration(stall))]:[])));
}
function livenessBanner(liveness:GenerationLiveness,queued:boolean):HTMLElement|string{
  if(!liveness.nonresponding&&!liveness.restarted)return '';
  const badges:HTMLElement[]=[];
  if(liveness.nonresponding)badges.push(badge(liveness.label,liveness.tone,'auto-liveness-badge',{icon:'alert'}));
  if(liveness.restarted)badges.push(!liveness.nonresponding&&liveness.detail?badge(liveness.label,liveness.tone,'auto-attempt-badge'):badge(`Restarted · attempt ${liveness.attempt}`,statusTone('attention'),'auto-attempt-badge'));
  const detail=liveness.nonresponding
    ?(!queued?liveness.detail??'For over a minute'
      :liveness.workerLiveness==='never_seen'?'No worker has checked in yet'
      :liveness.workerLiveness==='not_responding'?'Scheduler worker is offline'
      :liveness.queueAgeMs!=null?`Waiting ${duration(Math.round(liveness.queueAgeMs/1000))} without starting`:'Waiting without starting')
    :liveness.detail??(queued?`Queued for attempt ${liveness.attempt}`:`Recovered after previous worker stopped responding`);
  return el('div',{class:'auto-liveness'},...badges,...(detail?[el('span',{class:'auto-liveness-detail'},detail)]:[]));
}
function progressStageLine(job:Row,liveness:GenerationLiveness,diagnostic:boolean){
  const p:Row=job.progress||{},queued=job.status==='queued';
  const stage=queued?'queued':String(p.stage||'checking'),step=stepOf(stage)-1;
  const names:string[]=p.objective_names||[],aim=AIMS[names[Number(p.tier)]]||'';
  const label=queued?(liveness.restarted?'Waiting for the scheduler to restart':'Waiting for the scheduler to start'):stage==='finding'&&diagnostic?'Filling what can be filled':stage==='improving'&&aim?`Improving ${aim}`
    :stage in GENERATION_PROGRESS_STAGES?runStage(stage):LIVE_STEPS[step];
  return {stage,step,label,line:queued?label:`${step+1}/${LIVE_STEPS.length} ${label}`};
}
/** Non-ticking status summary for a persistent polite live region (phone panel, when the footer run strip is hidden). */
export function generationAnnouncement(job:Row,diagnostic=false,worker?:GenerationWorker|null,now=serverNow()):string{
  const liveness=generationLiveness(job,worker,now);
  const {line}=progressStageLine(job,liveness,diagnostic);
  const parts=[line];
  const said=liveness.said??liveness.label;
  if(said)parts.push(said.replace(/\.$/,''));
  if(liveness.nonresponding&&liveness.restarted)parts.push(`Restarted · attempt ${liveness.attempt}`);
  return parts.join('. ');
}
/** High-water mark of displayed progress per run so preparation sub-phases or out-of-order reads never jump backwards.
 *  Resets cleanly when a new job or new worker attempt starts, or when the job returns to queued. */
let progressPeak={id:'',attempt:-1,pct:0};
/** `announce`: the stage line is the live region; off where the footer's run strip or a persistent panel region announces changes. */
export function generationProgress(job:Row,elapsed:number,diagnostic=false,announce=true,worker?:GenerationWorker|null,now=serverNow()):HTMLElement{
  const p:Row=job.progress||{},queued=job.status==='queued';
  const liveness=generationLiveness(job,worker,now);
  const {stage,line}=progressStageLine(job,liveness,diagnostic);
  const search=RUN_STEPS[2][1].includes(stage)&&!GENERATION_SEARCH_FINISHED_STAGES.includes(stage);
  const {limit,searched}=searchClock(job);
  const share=limit?Math.min(1,searched/limit):0;
  const value=queued?0:stage==='checking'?2:stage==='preparing'?2+13*(p.total_sessions?Math.min(1,Math.max(0,Number(p.prepared_sessions)/Number(p.total_sessions))):0)
    :search?15+75*share:stage==='scoring'||stage==='explaining'?92:stage==='validating'?95:98;
  // While it searches: the search time used and what is left of the run's allowance, said as a ceiling ("up to"): a
  // plateau may end it sooner (A4: never a forecast). Before the search: the time the run has been going; after it, the
  // search time it used. While stalled, freeze the clock (no wall-clock fallback and no "up to ... left" countdown).
  // The search clock is the one the footer's run strip shows (ME-02: one measure, one number).
  const reportedElapsed=Number(p.elapsed_seconds);
  const going=liveness.nonresponding?(reportedElapsed>0?reportedElapsed:null):(reportedElapsed||elapsed);
  const before=!searched&&['checking','preparing'].includes(stage);
  const rawPct=Math.round(value),jobId=String(job.id||''),attempt=liveness.attempt;
  let pct=rawPct;
  if(jobId){
    if(queued||progressPeak.id!==jobId||progressPeak.attempt!==attempt)progressPeak={id:jobId,attempt,pct:queued?0:rawPct};
    else progressPeak.pct=Math.max(progressPeak.pct,rawPct);
    pct=progressPeak.pct;
  }
  // After the search its clock stands still; the checks that follow run on their own, named time. Once that is a long
  // wait (RETRY_AFTER, as for a page that loads), the line says that it can go on: a large department's take minutes.
  const checks=GENERATION_SEARCH_FINISHED_STAGES.includes(stage)&&going!=null&&p.checks_started_seconds!=null?Math.max(0,going-Number(p.checks_started_seconds)):null;
  const when=queued?'':before?(going!=null?duration(going):''):`${duration(searched)} used${search&&limit&&!liveness.nonresponding?searched>=limit&&p.first_solution_seconds==null?' · still looking for a first schedule':` · up to ${duration(Math.max(0,limit-searched))} left`:checks!=null?` · final checks ${duration(checks)}${checks*1000>=RETRY_AFTER&&!liveness.nonresponding?', can take a few minutes':''}`:''}`;
  const valueText=`${line}, ${pct}%${when?', '+when:''}${liveness.label?', '+liveness.label:''}`;
  return el('div',{class:'auto-progress'+(liveness.nonresponding?' is-stalled':''),'data-liveness':liveness.state},
    el('p',{class:'auto-stage',tabindex:'-1'},el('strong',announce?{role:'status'}:{},line),queued?'':el('span',{class:'muted auto-time'},` · ${pct}%${when?' · '+when:''}`)),
    el('progress',{max:'100',value:String(pct),'aria-label':'Auto-schedule progress','aria-valuetext':valueText}),
    livenessBanner(liveness,queued),
    queued?'':searchLine(job,searched,search&&!liveness.nonresponding));
}
/** One window listener per kind for the scheduling panel: each redrawn panel's listener replaces the previous one's, so
 *  a panel taken off the page is not kept alive by an idle stream, like the visibility listener. */
export function ownedListener(type:string){let held:EventListener|null=null;
  return (f:EventListener)=>{if(held)window.removeEventListener(type,held);held=f;window.addEventListener(type,f);};}
/** Finishes the run shown live once it has ended. Its id stays in `state.live` until the finish succeeds, so a panel
 *  redrawn while the finishing read is pending (Week ↔ People) finishes it instead. */
export function liveFinisher(state:{live:string},finish:(id:string,detail?:Row)=>Promise<unknown>){let busy='';
  return (detail?:Row)=>{const id=state.live;if(!id||busy===id)return;busy=id;
    void finish(id,detail).then(()=>{if(state.live===id)state.live='';},()=>{/* kept: the next read tries again */}).finally(()=>{busy='';});};}
