// What a request is, says and waits for, in words: Home and a person's page name requests without the Requests page
// (requests.ts).
import {CAPABILITY,statusLabel,button,notify,formatDate,formatTime,toLocal,dayRange,startsDay} from './dom.js';
import {get,command} from './api.js';
import {lastIncludedDate} from './date_picker.js';
import {catalogueEntryOf} from './form_facts.js';
import {daysText,overtimeCapWords,numbersText,numberLabel,noNumberText,amountWords} from './rule_words.js';
import {wishKindLabel,wishWhenParts} from './wish_words.js';
import {swapDeclinedBy} from './review_facts.js';
import {fullName} from './person_label.js';
import {REQUEST_STAGES,REQUEST_KIND_WORDS,isAbsenceReport,requestTypeWord} from './terms.js';
import {levelWords} from './rule_numbers.js';
import {leaveTypeName} from './findings.js';
import type {Context} from './forms.js';
import type {SwapHistoryEvent} from './governance.js';
import type {RuleLine,BalanceGoalPeriod} from './generated.js';
import type {Row} from './types.js';

export const STAGES:Record<string,string>=REQUEST_STAGES;
export const stageWord=(s:string)=>STAGES[s]||s;
// Session-scoped cache of colleague decliners discovered when opening a swap's detail history (cleared at sign-out).
export const swapDecliners=new Map<string,string|null>();
export function declinedSwapBy(r:Row,history?:readonly SwapHistoryEvent[]):string|null{
  if(r.source!=='swap')return null;
  const direct=swapDeclinedBy(r,history);
  if(direct)return direct;
  if((r.effective_status||r.status)==='withdrawn'){const known=swapDecliners.get(String(r.id));if(known)return known;}
  return null;
}
/** An open offer nobody has taken: only an open offer names no recipient. The name decides, not open_offer: Home's
 *  summary carries a taken offer's recipient name but not their id, and a colleague's view carries neither. */
const untakenOffer=(r:Row)=>r.source==='swap'&&!r.recipient_person_id&&!r.recipient_name;
/** A swap's status word: whose turn it is, "Waiting for your reply" for the reader (the line under it names the step). */
export function requestStageWord(r:Row,ctx?:Context,history?:readonly SwapHistoryEvent[]){
  // SX-08 (maintenance absence_progress): waiting for approval until it is approved, then finding cover; the same word for everyone.
  if(isAbsenceReport(r)&&r.absence_progress)return ABSENCE_PROGRESS[String(r.absence_progress)]||stageWord(r.stage);
  if(r.source==='swap'&&declinedSwapBy(r,history))return 'Declined';
  if(r.stage!=='reply')return stageWord(r.stage);
  if(r.effective_status==='offered'&&untakenOffer(r)){
    if(r.audience_failed)return 'Could not find colleagues';
    // SW-03: nobody could be told, so it never "waits for a colleague".
    if(r.no_eligible_recipients)return 'Nobody can take it';
    return r.audience_pending?'Finding colleagues…':'Waiting for a colleague';
  }
  const offered=r.effective_status==='offered';
  const ids=offered?[r.recipient_person_id]:[r.proposer_person_id,r.person_id,r.proposer_id];
  // Home's my_requests summary (home.py) omits recipient_person_id while keeping person_id (proposer) and recipient_name:
  // on a personal summary row where the signed-in viewer is not the proposer, the named recipient is the viewer.
  const waitingOnViewer=!!ctx&&(ids.some(id=>id&&(id===ctx.me.person_id||id===ctx.me.identity_id))
    ||(offered&&!('recipient_person_id' in r)&&!!r.recipient_name&&!!r.person_id&&!!ctx.me.person_id&&r.person_id!==ctx.me.person_id));
  return waitingOnViewer?'Waiting for your reply':`Waiting for ${offered?fullName(r.recipient_person_id,r.recipient_name)||r.recipient_name:fullName(r.proposer_person_id,r.proposer_name)||r.proposer_name}`;
}
export const typeWord=requestTypeWord;
const RECORD_KINDS:Record<string,string>={recorded_leave:'Leave',approved_leave:'Approved leave',off_duty:'Day off',actual_absence:'Actual absence',external_commitment:'External commitment',protected_time:'Protected time'};
export const absenceReason=(_r:Row)=>REQUEST_KIND_WORDS.absence_report;
const ABSENCE_PROGRESS:Record<string,string>={waiting_for_approval:statusLabel('submitted'),finding_cover:'Finding cover'};
// An overtime offer is consent to extra duties, decided by a coordinator; it never blocks duties.
export const isOvertime=(r:Row)=>r.source==='request'&&r.kind==='overtime_availability';
/** A person fact's numbers in the Rules' line sentence (amountWords, read aloud as words, never "≤"/"→"): "At most 3 duties
 *  per calendar week · Mandatory"; a number it clears as the Rules' "No limit". */
function factNumbers(r:Row):string{
  const e=catalogueEntryOf({kind:'catalogue',id:r.catalogue_id,catalogue_version:2})||catalogueEntryOf({kind:'catalogue',id:r.catalogue_id});
  const l={numbers:r.numbers||{},measure:r.measure??null,period:r.period??null} as RuleLine;
  if(r.kind==='target'&&e?.default_settings?.balance_goal){
    // A retired goal may be unresolved. Never substitute the catalogue's default metric or the fact's validity dates.
    const p:BalanceGoalPeriod|null=r.goal_period;
    l.settings={balance_goal:{metric:r.goal_measure??null,period:p?.kind??null,period_days:p?.days,period_months:p?.months,
      starts_on:p?.starts_on,ends_on:p?.ends_on}};
  }
  const cleared=Object.entries(l.numbers).filter(([k,n])=>n.value==null&&k!=='apply').map(([k])=>noNumberText(k,e?numberLabel(e,k,true):k));
  const a=e&&(Object.values(l.numbers).some(n=>n.value!=null)||l.numbers.apply)?amountWords(e,l):null;
  const said=a?a.text.replace(/^./,c=>c.toUpperCase())+(a.level===undefined?'':' · '+levelWords(a.level)):e?'':numbersText(l);
  return [said,...cleared].filter(Boolean).join(' · ');
}
/** A person fact's details from its structured fields: an offer's or protection's days and times (the department's week
 *  order), a quota's or target's numbers; its dates are the Dates column's, its calendar entry the Person column's. */
export const factWords=(r:Row)=>(['overtime_offer','protected_time'].includes(r.kind)
  ?[daysText({weekdays:r.weekdays,start_time:r.start_time,end_time:r.end_time}),
    r.kind==='overtime_offer'?overtimeCapWords(r.overtime_duty_cap)||'No offer cap':'']
  :[factNumbers(r)]).filter(Boolean);
/** A person fact's requested days: ends_on is exclusive, so the last day shown is the day before it. */
function factWhenParts(r:Row):string[]{
  const last=r.ends_on?lastIncludedDate(r.ends_on):'';
  if(r.starts_on&&last)return [dayRange(r.starts_on,last)];
  return r.starts_on?['From '+formatDate(r.starts_on)]:last?['Until '+formatDate(last)]:[];
}
/** The kinds this person may ask for (or, as a coordinator, record). */
export const canCreateRequest=(ctx:Context)=>ctx.permits(CAPABILITY.COORDINATOR)||!!(ctx.me.person_id&&ctx.permits(CAPABILITY.STAFF));
export function title(r:Row){
  if(r.source==='scheduling_fact')return String(r.title);
  // Leave reads as its type ("Annual") as far as the department's leave setting allows the reader.
  if(isAbsenceReport(r))return absenceReason(r);
  if(r.source==='request')return (r.kind==='leave'&&leaveTypeName(r))||REQUEST_KIND_WORDS[r.kind as keyof typeof REQUEST_KIND_WORDS]||typeWord(r.type)||'Request';
  if(r.source==='availability')return leaveTypeName(r)||RECORD_KINDS[r.kind]||'Unavailable';
  if(r.source==='pattern')return 'Every week';
  if(r.source==='wish')return r.duty_type?`${wishKindLabel(r.kind,true)==='Not'?'Not':'On'} ${r.duty_type}`:wishKindLabel(r.kind)+(r.limit!=null?` (${r.limit})`:'');
  if(untakenOffer(r))return r.kind==='give'?'Open give-away':'Open swap';
  return `${fullName(r.proposer_person_id,r.proposer_name)||r.proposer_name} and ${fullName(r.recipient_person_id,r.recipient_name)||r.recipient_name}`;
}
/** The reader's own request on Home: a swap says what it is and with whom, for they know that they are in it. Home's row
 *  carries the proposer's id as person_id and never the recipient's. */
export function ownRequestTitle(r:Row,ctx:Context){
  if(r.source!=='swap'||untakenOffer(r))return title(r);
  const proposed=r.person_id===ctx.me.person_id,other=proposed?fullName(r.recipient_person_id,r.recipient_name)||r.recipient_name:fullName(r.proposer_person_id,r.proposer_name)||r.proposer_name;
  return r.kind==='give'?`Give-away ${proposed?'to':'from'} ${other}`:`Swap with ${other}`;
}
/** Whole days read as dates ("20 – 21 Oct 2026 · all day"); anything else keeps its times. */
export function spanParts(start:string,end:string,zone:string):string[]{
  const a=toLocal(start,zone),b=toLocal(end,zone);
  if(startsDay(start,zone)&&startsDay(end,zone)){const last=lastIncludedDate(b);return [formatDate(a.slice(0,10),zone),...(last===a.slice(0,10)?[]:['– '+formatDate(last,zone)]),'· all day'];}
  return a.slice(0,10)===b.slice(0,10)?[formatDate(start,zone),`· ${formatTime(start,zone)}–${formatTime(end,zone)}`]:[formatDate(start,zone),formatTime(start,zone),'– '+formatDate(end,zone),formatTime(end,zone)];
}
export function whenParts(r:Row,zone:string):string[]{
  // Offered dates read as the dates themselves, not the period around them.
  if(isOvertime(r)&&r.overtime){const o=r.overtime,d=o.dates?.length?[...o.dates as string[]].sort():[o.starts_on,lastIncludedDate(o.ends_on)];
    return [formatDate(d[0]),...(d[d.length-1]!==d[0]?['– '+formatDate(d[d.length-1])]:[])];}
  if(r.source==='request'||r.source==='availability')return spanParts(r.start,r.end,zone);
  if(r.source==='pattern')return ['From '+formatDate(r.starts_on),...(r.ends_on?['to '+formatDate(lastIncludedDate(r.ends_on))]:[])];
  if(r.source==='wish')return wishWhenParts(r);
  if(r.source==='scheduling_fact')return factWhenParts(r);
  return r.offered_assignment?spanParts(r.offered_assignment.start,r.offered_assignment.end,zone):[];
}
export const when=(r:Row,zone:string)=>whenParts(r,zone).join(' ');
// ---- Actions ----
/** A person's own request taken back (request.decide withdraw; maintenance: the same for a "Can't make it" report). */
export const withdrawRequest=(r:{id:string;revision:number},reason='Withdrawn')=>command('request.decide',{decision:'withdraw',reason},r.id,r.revision);
/** Withdraw on a "Can't make it" report waiting for cover (Home's My requests and this list): one press, the coordinator
 *  is told. */
export function withdrawReport(r:Row,after:()=>void,zone?:string){
  const parts=[absenceReason(r),...(zone?[fullName(r.person_id,r.person_name),when(r,zone)]:[])].filter(Boolean);
  // Home's summary row has no revision: the request's own row is read first.
  return button('Withdraw',async()=>{const revision=r.revision??(await get<{items:Row[]}>('/api/requests/all?id='+encodeURIComponent(r.id))).items[0]?.revision;
    await withdrawRequest({id:r.id,revision});notify('Report withdrawn.');after();},'ghost small',{'aria-label':`Withdraw: ${parts.join(', ')}`});
}
