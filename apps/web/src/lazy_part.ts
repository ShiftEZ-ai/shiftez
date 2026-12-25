/**
 * The parts of the app that are read when first needed (#4914): pages, dialogs, exports and the look of a page that is not
 * the one on screen. Every module of the start-up set is downloaded on every screen, so what one page or one press needs is
 * listed in `PARTS` below and reached only through it: no other module writes `import(…)`.
 *
 * A part that does not arrive always says so:
 *  - no connection: it needs one. The installed app keeps every file (sw.js), parts included, so this is only said before
 *    that copy is complete, or where the browser keeps none;
 *  - the server has a newer release, whose files replaced this page's: the update bar asks for a reload;
 *  - anything else: it is asked for once more, then the page or the message says that it is missing.
 * Nothing is remembered of a failure, so the next press or Retry asks again.
 */
import {ApiError,OWN_BUILD,sessionKey} from './api.js';
import {addStepHold,button,el,readFailed,removeStepHold,reportError,whenPageMounts} from './dom.js';
import {observeSize,skeleton,track} from './loading.js';
import {addressVisit} from './routes.js';
import {slotTurn} from './side_panel.js';
import {offerUpdate} from './stale_bundle.js';

export const PART_WORDS={
  offline:'This part of the app needs a connection the first time it opens. Connect and try again.',
  outdated:'This page is from an earlier version of the app. Reload to open this part.',
  missing:'This part of the app is missing. Reload the page and try again.'} as const;

/** A file of a part that did not load, where the browser gives no reason of its own (a stylesheet). */
export class PartFileError extends Error{}
/** Chromium, Firefox and Safari, in their words for a module that could not be fetched. An error the part itself throws
 *  while it starts is a fault in the app and is never one of these. */
const NOT_FETCHED=/dynamically imported module|importing a module script|^failed to fetch|^load failed/i;
const notFetched=(e:unknown)=>e instanceof PartFileError||e instanceof TypeError&&NOT_FETCHED.test(e.message);

const PROBE_MS=10_000;
/** The release the server has now, from the service worker's own file (public, and never one the worker answers itself);
 *  '' when the server gave no usable answer. */
async function servedBuild():Promise<string>{
  if(navigator.onLine===false)return '';
  const stop=new AbortController(),timer=setTimeout(()=>stop.abort(),PROBE_MS);
  try{
    const reply=await fetch('/sw.js',{credentials:'omit',cache:'no-store',signal:stop.signal});
    return reply.ok?/rota-shell-([0-9a-f]{64})/.exec(await reply.text())?.[1]||'':'';
  }catch{return '';}finally{clearTimeout(timer);}
}
async function readPart<M>(read:()=>Promise<M>):Promise<M>{
  try{return await read();}
  catch(e){
    if(!notFetched(e))throw e;
    const served=await servedBuild();
    if(!served)throw new ApiError(navigator.onLine===false?'NETWORK_OFFLINE':'READ_UNAVAILABLE',PART_WORDS.offline,0);
    if(served!==OWN_BUILD){offerUpdate(served);throw new ApiError('PART_OUTDATED',PART_WORDS.outdated,409);}
    try{return await read();}
    catch(again){if(!notFetched(again))throw again;throw new ApiError('PART_MISSING',PART_WORDS.missing,502);}
  }
}

export interface Part<M>{():Promise<M>;/** The part once it is here: for what matters only then, and to use it without a wait. */now():M|undefined}
export function lazyPart<M>(read:()=>Promise<M>):Part<M>{
  let held:M|undefined,going:Promise<M>|null=null;
  return Object.assign(()=>going??=readPart(read).then(m=>held=m,e=>{going=null;throw e;}),{now:()=>held});
}

/** The field someone is typing or choosing in, and what it holds. */
const fieldNow=()=>{const n=document.activeElement as HTMLInputElement|null;
  return n&&(n.isContentEditable||/^(INPUT|TEXTAREA|SELECT)$/.test(n.tagName))?{n,held:n.value??n.textContent}:null;};
const windowNow=()=>[...document.querySelectorAll('dialog[open]')].at(-1);
let asks=0;
/** One thing opens at a time: call it at the press, and what it returns when the answer is in. False once something newer
 *  was asked for or opened, the address (all of it: another person is another `?open=`; the app settling its own address is
 *  no move, routes.ts addressVisit), the account, the window or the panel on screen is no longer the one of the press (closed and opened again is another), or the person has gone on to type in a field. */
export function opening(stillWanted:()=>boolean=()=>true):()=>boolean{
  const ask=++asks,key=sessionKey(),visit=addressVisit(),panel=slotTurn(),over=windowNow(),field=fieldNow();
  // This ask's own mark: the event comes a moment after the close, when a newer ask may already be waiting.
  let closed=false;over?.addEventListener('close',()=>{closed=true;},{once:true});
  return ()=>{if(closed||ask!==asks||key!==sessionKey()||visit!==addressVisit()||panel!==slotTurn()||over!==windowNow())return false;
    const now=fieldNow();return (!now||now.n===field?.n&&now.held===field.held)&&stillWanted();};
}
// Away and back again is the same address, but no longer the same visit: every move counts, as its event may come only
// once the address is back.
if(typeof window!=='undefined'&&typeof window.addEventListener==='function')window.addEventListener('hashchange',()=>{asks++;});

const whenHere=<M,R>(part:Part<M>,run:(m:M)=>R,wanted:()=>boolean)=>
  track(part()).then(m=>wanted()?run(m):undefined,e=>{reportError(e);return undefined;}) as Promise<Awaited<R>|undefined>;
/** Opens a window or a panel with a part: at once when it is here, else when it arrives and is still wanted (opening). A
 *  part that does not arrive is said as a message; what `run` itself throws is the caller's. */
export function openPart<M,R>(part:Part<M>,run:(m:M)=>R,stillWanted?:()=>boolean):R|Promise<Awaited<R>|undefined>{
  const wanted=opening(stillWanted),here=part.now();
  return here?run(here):whenHere(part,run,wanted);
}
/** Adds to something already on screen, taking neither the focus nor another part's turn: `wanted` says whether it is
 *  still there. */
export function fillPart<M>(part:Part<M>,run:(m:M)=>void,wanted:()=>boolean){
  const here=part.now(),key=sessionKey();if(here)run(here);else void whenHere(part,run,()=>key===sessionKey()&&wanted());
}
/** A part's function under its own name: its callers need not know that it is read first. */
export const later=<M,A extends unknown[],R>(part:Part<M>,pick:(m:M)=>(...a:A)=>R)=>(...a:A)=>openPart(part,m=>pick(m)(...a));
/** Runs once `box` is on the page: now, as the page being built is shown, or when what holds it is put there later (it
 *  then gets a size). A box that never is runs nothing, and nothing keeps it. */
function onPage(box:HTMLElement,run:()=>void){
  whenPageMounts(box,run,()=>{const stop=observeSize(box,()=>{stop();run();});});
}
/** What a part draws, in place: a waiting line until the part is here, or why it is not, with Retry. The waiting line is
 *  the read's own mark: once a newer read, or anything else, took its place, a late answer draws nothing. A box that is
 *  not on the page is never drawn: one still to come (a page or a form being built) is drawn when it is put there, and one
 *  that was dropped, however early, is not.
 *  `decides`: the buttons beside it that decide something (Save, Apply). Nobody decides on what they could not see: they are
 *  held until the part is drawn, and a part that does not arrive says so beside the first of them, with Retry. */
export function partNode<M>(part:Part<M>,what:string,build:(m:M)=>HTMLElement,decides?:()=>HTMLElement[]):HTMLElement{
  const here=part.now();if(here)return build(here);
  const box=el('div',{}),key=sessionKey();let held:HTMLElement[]=[],drawn=false,failed=false;
  const hold=()=>held.forEach((b,i)=>{const why=failed?`Couldn’t load ${what}.`:`Loading ${what}…`,first=failed&&!i;
    if(drawn)removeStepHold(b,'part');
    else addStepHold(b,'part',{why,shown:first,more:first?[' ',button('Retry',read,'secondary small')]:[],...(failed?{action:{label:'Retry',run:read}}:{})});});
  // A form's own button is made after its fields, in the same turn.
  if(decides)queueMicrotask(()=>{held=drawn?[]:decides();hold();});
  const read=()=>{failed=false;hold();const waiting=skeleton('lines',`Loading ${what}…`);box.replaceChildren(waiting);
    const wanted=()=>waiting.parentElement===box&&key===sessionKey()&&box.isConnected;
    // What it draws may focus something of its own; a field in use elsewhere keeps the focus.
    const draw=(put:()=>void)=>{if(!wanted())return;const field=fieldNow();put();
      if(field?.n.isConnected&&document.activeElement!==field.n)field.n.focus({preventScroll:true});};
    void part().then(m=>onPage(box,()=>draw(()=>{box.replaceWith(build(m));drawn=true;hold();})),
      e=>onPage(box,()=>draw(()=>{box.replaceChildren(readFailed(what,e,read));failed=true;hold();})));};
  read();return box;
}

export const PARTS={
  // Pages, by the address that opens them.
  home:lazyPart(()=>import('./home.js')),
  requests:lazyPart(()=>import('./requests.js')),
  fairness:lazyPart(()=>import('./fairness.js')),
  accounts:lazyPart(()=>import('./accounts.js')),
  rotationBoard:lazyPart(()=>import('./rotation_board.js')),
  personTimeline:lazyPart(()=>import('./person_timeline.js')),
  sheet:lazyPart(()=>import('./sheet.js')),
  staffImport:lazyPart(()=>import('./staff_import.js')),
  issues:lazyPart(()=>import('./issues.js')),
  scoreCheck:lazyPart(()=>import('./score_check.js')),
  // Configuration.
  settingsPages:lazyPart(()=>import('./settings_pages.js')),
  organisationMembers:lazyPart(()=>import('./organisation_members.js')),
  platformOrganisations:lazyPart(()=>import('./platform_organisations.js')),
  autoscheduleSettings:lazyPart(()=>import('./autoschedule_settings.js')),
  scoreReview:lazyPart(()=>import('./score_review.js')),
  brandingSettings:lazyPart(()=>import('./branding_settings.js')),
  schedulingGroups:lazyPart(()=>import('./scheduling_groups.js')),
  aiProvider:lazyPart(()=>import('./ai_provider.js')),
  integrations:lazyPart(()=>import('./integrations.js')),
  signInConfig:lazyPart(()=>import('./sign_in_config.js')),
  recordLists:lazyPart(()=>Promise.all([import('./record_list.js'),import('./record_use.js')]).then(([list,use])=>({...list,...use}))),
  // The Rules page: today's look is rule_catalogue.ts, which other pages read too; the new one adds these.
  rulesTree:lazyPart(()=>import('./rules_tree.js')),
  wbRules:lazyPart(()=>import('./wb_rules.js')),
  // The Schedule: today's look, then the new one, whose layouts each come with their own part.
  scheduleGrid:lazyPart(()=>import('./schedule_grid.js')),
  plannerTools:lazyPart(()=>import('./planner_tools.js')),
  wbSchedule:lazyPart(()=>import('./wb_schedule.js')),
  wbDims:lazyPart(()=>import('./wb_dims.js')),
  scheduleTwo:lazyPart(()=>import('./schedule_two.js')),
  scheduleLayouts:lazyPart(()=>import('./schedule_layouts.js')),
  scheduleYear:lazyPart(()=>import('./schedule_year.js')),
  scheduleMonth:lazyPart(()=>import('./schedule_month.js')),
  scheduleHours:lazyPart(()=>import('./schedule_hours.js')),
  scheduleCoverage:lazyPart(()=>import('./schedule_coverage.js')),
  scheduleBoard:lazyPart(()=>import('./schedule_board.js')),
  scheduleMatrix:lazyPart(()=>import('./schedule_matrix.js')),
  // Panels and dialogs.
  autoscheduleLive:lazyPart(()=>import('./autoschedule_live.js')),
  detailsRecords:lazyPart(()=>import('./details_records.js')),
  detailsRules:lazyPart(()=>import('./details_rules.js')),
  person:lazyPart(()=>Promise.all([import('./person_profile.js'),import('./person_card.js')]).then(([profile,card])=>({...profile,...card}))),
  governance:lazyPart(()=>import('./governance.js')),
  ruleReview:lazyPart(()=>import('./rule_review.js')),
  candidateReview:lazyPart(()=>import('./candidate_review.js')),
  ruleSimplify:lazyPart(()=>import('./rule_simplify.js')),
  dutyStaffing:lazyPart(()=>import('./duty_staffing.js')),
  leaveBalances:lazyPart(()=>import('./leave_balances.js')),
  bulkRule:lazyPart(()=>import('./bulk_rule.js')),
  bulkChildren:lazyPart(()=>import('./bulk_children.js')),
  staffing:lazyPart(()=>import('./staffing.js')),
  plannerWhy:lazyPart(()=>import('./planner_why.js')),
  checkIssues:lazyPart(()=>import('./check_issues.js')),
  closureProposal:lazyPart(()=>import('./closure_proposal.js')),
  draftConfigPanel:lazyPart(()=>import('./draft_config_panel.js')),
  reconciliationPanel:lazyPart(()=>import('./reconciliation_panel.js')),
  // The Rules pack, on paper (the Schedule's own export files are still in the start-up set).
  rulesPack:lazyPart(()=>import('./rules_pack.js')),
};
