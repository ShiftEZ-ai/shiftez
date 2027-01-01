import {grants,CAPABILITY,plural} from './dom.js';
import {ORGANISATION_SETTING_DEFAULTS as ORG,NEUTRAL_TERMINOLOGY,type OrganisationTerminology,ABSENCE_REPORT_LABEL,REQUEST_STAGE_LABELS,type REQUEST_KINDS} from './generated.js';
import type {Me,Row} from './types.js';
/** A long wait's words (DL-045): kept in loading.ts, which imports nothing (api.ts loads it before any page module). */
export {WAIT_WORDS,timedOutWords} from './loading.js';

export const ABSENCE_CODES=['UNAVAILABLE','EXTERNAL_ROTATION'];
export const assignedOn=(s:Row)=>s.participants||s.colleagues?new Set([...((s.participants||[]) as Row[]),...((s.colleagues||[]) as Row[])].map(p=>String(p.person_id))):null;

/** One name per concept. Navigation, page titles, the command menu and forms use these words, and so do the
 *  user guides. API and field names are unchanged (a rota is still a `workspace` there). */
/** Read from the current session, never a shared mutable label table. Older servers have the legacy wording. */
export const organisationTerms=(me?:Me|null):Required<OrganisationTerminology>=>me?.terminology?{...ORG,...me.terminology}:ORG;

export function rankTerms(me?:Me|null){
  const label=organisationTerms(me).term_rank,one=label.toLowerCase();
  return {label,one,add:`Add ${one}`,added:`${label} added.`};
}

/** Legacy forms use "clinic" for a choice and "service" for its catalogue. Only that original pair
 *  gets the combined heading. A custom label is never pluralised by guessing its ending. */
export function serviceTerms(me?:Me|null){
  const {term_service:service,term_services:label}=organisationTerms(me);
  const legacy=service===ORG.term_service&&label===ORG.term_services;
  const singular=legacy?'Clinic':service,catalogue=legacy?NEUTRAL_TERMINOLOGY.term_services:label;
  const one=singular.toLowerCase(),many=label.toLowerCase(),services=catalogue.toLowerCase();
  return {label,singular,catalogue,one,many,service:service.toLowerCase(),services,
    series:legacy?`${label} and ${services}`:label,all:`All ${many}`,required:`Choose at least one ${one}`};
}

/** How a person takes part in a session (participation), in words. */
export const PARTICIPATION: Record<string, string> = {staff: 'Staff member', trainee: ORG.term_trainee, supervisor: ORG.term_supervisor};

/** The role a duty is shown with: the server's label (by rank and skill, unless a planner chose one). It is sent only where it
 *  is not the role stored with the duty; who does not plan the rota gets it only where it says "trainee". */
export const dutyRole=(p:Readonly<Record<string,unknown>>|null|undefined):string=>String(p?.role_on_duty||p?.participation||'staff');

/** SW3-A-10: what a coordinator who is not the period rota's Rota Coordinator cannot do to its sessions, one phrase per
 *  control the server refuses (planning_groups.guard_changes), each with its own preposition. A session's type includes
 *  the type's own fields. Shown where forms.ts sessionsHeld says so. */
const ROTA_COORDINATOR_ACTIONS = {
  add: "add sessions to the period's rota",
  remove: "remove sessions from the period's rota",
  close: "close or reopen sessions on the period's rota",
  lock: "lock or unlock sessions on the period's rota",
  define: "change a session's type, time, place or clinics on the period's rota",
} as const;
export type RotaCoordinatorAction = keyof typeof ROTA_COORDINATOR_ACTIONS;
/** Who may (DL-040's names drop in here).
 *  shortcut: no names: a coordinator who is not an admin cannot read who the Rota Coordinators are
 *  (planning_groups.read_settings gives ids only). Name them once the reply carries their names. */
const ROTA_COORDINATOR = 'the Rota Coordinator';
/** The one sentence: "Only the Rota Coordinator can <action>." */
export const onlyRotaCoordinator = (action: RotaCoordinatorAction) => `Only ${ROTA_COORDINATOR} can ${ROTA_COORDINATOR_ACTIONS[action]}.`;

const safetyProtection = 'A rota may only make it stricter; weakening it needs an independent approval.';

/** What a maximum of 0 says in place of a number. */
export const ZERO_MAX_LABEL = 'Not allowed';
/** A covered line's mark names what covers it, by its numbers: "Covered by ≤ 4". */
export const coveredBy = (numbers: string) => numbers ? `Covered by ${numbers.replace(ZERO_MAX_LABEL, `“${ZERO_MAX_LABEL}”`)}` : TERMS.covered;

export const TERMS = {
  // A line a tighter must always comes before (packages/domain/rule_no_effect.py, whose sentence is shown as it is). Never
  // "Covered" alone: on the Schedule that is a session that has all its people.
  covered: 'Covered by another line',
  leaveIncomplete: 'Leave may be incomplete for these days',
  safetyRuleProtection: 'Safety rule. '+safetyProtection,
  safetyLineProtection: 'Safety line. '+safetyProtection,
  reducesSafetyProtection: 'This proposal reduces mandatory safety protection and needs independent approval.',
  rota: 'Rota', rotas: 'Rotas',
  checkRota: 'Check rota', rotaCheck: 'Rota check', checked: 'Checked', needsCheck: 'Needs a check', notChecked: 'Not checked',
  backgroundCheck: 'Full rota check', runBackgroundCheck: 'Check the whole rota',
  ruleCheck: 'Rule check', checkRuleAgainstRotas: 'Check rule against rotas',
  // A disabled Propose says why (Rules review maintenance).
  nothingToPropose: 'Nothing to propose yet: change a line first.', nothingChanged: 'Nothing changed yet.',
  keepBestStopped: 'Stopping: the best result so far is kept.',
  cannotChangeRota: 'You can’t change this rota.', runGoing: 'Auto-schedule is running.', needsDraft: 'Needs an open draft rota.',
  // A rule replaced or proposed while someone had an unsent change to it (Design Lead rules the words).
  changedWhileEditing: (what:string)=>`${what} changed while you were editing`,
  unsentChangeKept: 'Your unsent change is kept to compare; it is not in the rule.',
  ruleNow: 'Rule now', yourChange: 'your change', discardUnsentChange: 'Discard my unsent change',
  autoSchedule: 'Auto-schedule', runAutoSchedule: 'Run auto-schedule',
  announcements: 'Announcements', newAnnouncement: 'New announcement', addAnnouncement: 'Add an announcement',
  rank: ORG.term_rank, ranks: 'Ranks', accessRole: 'Access role',
  inbox: 'Inbox', auditLog: 'Audit log',
  offerInReturn: 'Offer a duty in return',
  acceptDuty: 'Accept duty',
  closeSession: 'Close session', reopenSession: 'Reopen session',
  returnToCoordinator: 'Return to coordinator',
  disableSignIn: 'Disable sign-in', enableSignIn: 'Enable sign-in',
  newRequest: 'New request',
  // A session is a time and place in a rota that needs people; a duty is one person's place in a session. "Assignment"
  // is the API's word only (I-04): counts of people's work read "duties", counts of rota slots "sessions".
  session: 'Session', sessions: 'Sessions', duty: 'Duty', duties: 'Duties',
  // A person link this reader cannot open: not shown to them, or since removed (the page cannot tell, so neither is claimed).
  personUnavailable: "That person can't be shown.",
  // DL-037 (fail-visible): the explainer could not word a rule; its check is unchanged. The row line, and the panel's count.
  ruleUnexplained: 'Can’t explain this rule right now. Its check still applies.',
  rulesUnexplained: (n:number)=>`${plural(n,'rule')} can’t be explained right now`,
  // The short form beside a rule's name where no sentence is drawn (the Rules list grouped by family).
  ruleUnexplainedShort: 'Can’t explain right now',
  // DL-009 (D38): a stored series may still hold the retired "close when every usual assignee is away"; it changes nothing.
  retiredCloseSetting: 'No longer closes sessions: they stay open when every usual assignee is away.',
} as const;

/** A staff sign-in not linked to a staff profile (SCA-02): Home, Schedule and Requests say why personal work is missing
 *  and who fixes it. Nothing is inferred from names; only an administrator's explicit link binds the account. */
export const UNLINKED_STAFF = {
  title: 'Your sign-in isn’t linked to a staff profile',
  text: 'Your duties and requests appear here once an administrator links your account to your staff profile in Access & approvals.',
} as const;
/** Only an account whose own work is personal (duties, requests) needs a profile: an admin holds every role but the explicit
 *  ones (EXPLICIT_ROLES; apps/api/auth.py), staff included, without being a staff member, so it never sees this (maintenance). */
export const unlinkedStaff = (me: {roles: readonly string[]; person_id?: string | null}) => grants(me.roles,CAPABILITY.STAFF) && !grants(me.roles,CAPABILITY.ADMIN) && !me.person_id;
/** Whether an unlinked staff sign-in has no team schedule or requests access and therefore cannot use Schedule or
 *  Requests collections until linked (D-010/D-049): team readers keep full department collections even without a
 *  linked staff profile. */
export const unlinkedCollectionBlocked = (me: {roles: readonly string[]; person_id?: string | null}) => unlinkedStaff(me) && !grants(me.roles,'schedule.read_team');

/** Requests: every kind (leave, unavailability, weekly patterns, wishes, swaps, other requests) shares one status flow.
 *  The server maps each record's own state to a stage (apps/api/services/availability.py REQUEST_STAGE and its
 *  siblings); these are the stage's words, generated from the contract, and its badge tone is statusTone(stage). "waiting"
 *  reads the same as statusLabel('submitted') (dom.ts), the one term for every record waiting on a decision. */
export const REQUEST_STAGES = REQUEST_STAGE_LABELS;
export type RequestStage = keyof typeof REQUEST_STAGES;
export const REQUEST_TYPES = {leave: 'Leave', weekly: 'Unavailable', wish: 'Wish', swap: 'Swap', other: 'Other request'} as const;
export type RequestType = keyof typeof REQUEST_TYPES;
/** Keyed by the contract's REQUEST_KINDS, so a new kind fails the build here. A rotation change is asked for from the
 *  rotation (rotation.request_change), not through the request form, so the contract's list does not carry it. */
export const REQUEST_KIND_WORDS: Record<typeof REQUEST_KINDS[number] | 'rotation_change', string> = {
  leave: 'Leave',
  clinic_change: 'Clinic change',
  meeting: 'Meeting',
  administrative: 'Administrative',
  overtime_availability: 'Available for overtime',
  rotation_change: 'Rotation change',
  absence_report: ABSENCE_REPORT_LABEL,
};
export type RequestKindWord = keyof typeof REQUEST_KIND_WORDS;
export type RequestRowLike = {source?: string; kind?: string; type?: string; person_id?: string | null; [key: string]: unknown};
/** Staff "Can't make it" on a published duty (D13). Matches full request rows (grouped under type='other' on the server)
 *  and partial rows carrying kind/type='absence_report' without source, while excluding non-request sources. */
export const isAbsenceReport = (r: RequestRowLike): boolean =>
  (!r.source || r.source === 'request') && (r.kind === 'absence_report' || r.type === 'absence_report');
/** Shared label lookup for a request bucket or specific request kind; absence_report always resolves to ABSENCE_REPORT_LABEL. */
export const requestTypeWord = (t: string): string =>
  REQUEST_TYPES[t as RequestType] || REQUEST_KIND_WORDS[t as RequestKindWord] || t;
/** Display kind label for a request row: absence reports use the staff-facing action name (never 'Other request'), and
 *  scheduling facts read as person or calendar facts while staying under the server's 'other' filter bucket. */
export function requestKindWord(r: RequestRowLike): string {
  if (isAbsenceReport(r)) return ABSENCE_REPORT_LABEL;
  if (r.source === 'scheduling_fact') return r.person_id ? 'Person fact' : 'Calendar fact';
  return requestTypeWord(String(r.type || r.kind || ''));
}

/** Two different "ending" windows on Rules, on purpose (RUL-03): a rule's list flag warns 30 days ahead (time to renew
 *  it before rotas are planned past it); a line's Valid filter groups lines ending within 60 days (two planning months). */
export const RULE_ENDING_DAYS = 30, LINE_ENDING_DAYS = 60;
/** Why a safety rule can never be retired by one person: said wherever retirement is set or done. */
export const SAFETY_RETIREMENT_NOTICE='Retiring a safety rule needs approval from at least two different people because it can reduce protection.';

/** What Remove personal details says before it runs. `clearsAbsenceNotes`: the organisation's setting clear_leaver_absence_notes. */
export const removeDetailsText=(clearsAbsenceNotes:boolean)=>{const texts='notes and document references on their absence reports';
  return `For people who have left. Their name, contact and staff details, private leave reasons and notes, ${clearsAbsenceNotes?`the ${texts}, `:''}calendar links, sign-in and rows in applied imports are removed for good; they appear as “Former staff member”. ${clearsAbsenceNotes?'':`The ${texts} are kept, as your organisation’s settings say. `}The dates and kinds of their leave and absences stay. Rotas, publications and the audit log keep what they recorded. Announcements, events and messages stay as written. In records about the person, such as the reason for a duty, the name is replaced. E-mails and push messages already delivered cannot be called back.`;};

export const APPLY_NOT_CONFIRMED=['Suggestions were not applied','The rota changed while this proposal was being reviewed. Review the updated proposal before trying again.'] as const;
export const DRAFT_CONFIG_TITLE='This rota’s configuration';
export const EXPORTS_UNLINKED_LINE='Link your account to a person record to subscribe to your own duties in a calendar app.';
/** The one words for a department without Rota Coordinators (the group form here, a private draft's Merge in app.ts). */
export const NO_ROTA_COORDINATORS='No Rota Coordinators yet';
/** A saved maximum that could count two ways (rule_lines.ambiguous_counts), in Needs attention and on a person's page. */
export const AMBIGUOUS_COUNT = 'the settings beside a maximum say more than one way to count it';
export const ambiguousCountText = (what: string) => `${what}: ${AMBIGUOUS_COUNT}. It counts as before until someone corrects it`;
