import {TERMS} from './terms.js';

/** What one kind of configuration record is, in one place (C-35): its section name, one item in words, its address,
 *  its Configuration group, what it is for (behind the page's "?", on the Setup guide and in the command
 *  menu), the create button's words and its colour (`type`: duty-type colours, `own`: a colour the record stores,
 *  `auto`: a stable colour from its id) and the kinds a record cannot be saved without (`needs`). Settings pages and the
 *  Setup guide have no records, so no purpose. */
export interface ConfigKind {label:string;singular?:string;address?:string;group?:string;purpose?:string;
  /** What it is, in about eight words, on its empty page: only for a name that does not say it (DESIGN.md, Quiet screens). */line?:string;
  /** What the kind changes in scheduling: a behaviour fact, always shown with the list (never behind ⓘ). */effect?:string;create?:string;
  /** Other words people look for it under (settings search and the command menu), never shown. */finds?:string;colour?:'type'|'own'|'auto';settings?:boolean;needs?:string[]}

export const CONFIG_KINDS:Record<string,ConfigKind>={
  setup:{label:'Setup guide',group:'Start'},
  // Duties & hours
  assignment_types:{label:'Duty types',finds:'hours staffing colour roster '+'shift',singular:'duty type',group:'Duties & hours',colour:'type',purpose:'Each session you schedule, with its hours, staffing and colour.'},
  recurring_series:{label:'Recurring sessions',singular:'recurring session',group:'Duties & hours',needs:['assignment_types','locations','services'],purpose:'Weekly clinics that repeat, so new rotas start filled in.'},
  times_of_day:{label:'Times of day',finds:'morning afternoon evening night part of day code colour start',address:'times-of-day',group:'Duties & hours',settings:true},
  operating_calendars:{label:'Opening hours',singular:'opening hours',address:'opening-hours',group:'Duties & hours',create:'Set opening hours',purpose:'When clinics and services open, so sessions fit real hours.'},
  date_sets:{label:'Holidays & dates off',finds:'public holiday closed bank',singular:'date set',address:'holidays',group:'Duties & hours',purpose:'Public holidays and other named days off; rules and opening hours can follow them.'},
  // Places & services
  locations:{label:'Locations',finds:'clinic room ward site',singular:'location',group:'Places & services',needs:['location_types'],purpose:'Where sessions happen: clinics, rooms, wards or remote.'},
  location_types:{label:'Location types',singular:'location type',group:'Places & services',colour:'auto',purpose:'Kinds of place (clinic room, ward) so duty types and rules can name them.'},
  closures:{label:'Closures',finds:'close shut location clinic ward holiday refurbishment',singular:'closure',create:'Close a location',group:'Places & services',settings:true,purpose:'When a location is shut, such as for building work. A rota check flags sessions there at those times.'},
  services:{label:'Services',finds:'clinic specialty',singular:'service',group:'Places & services',colour:'own',purpose:'The care you provide; staffed duties need a service, and eligibility says who may work each one.'},
  resource_pools:{label:'Resource pools',finds:'equipment room capacity',singular:'resource pool',group:'Places & services',line:'Rooms or equipment that sessions share.',purpose:'Shared rooms or equipment that sessions draw on; without one nothing is capped.'},
  // People
  categories:{label:'Ranks',finds:'grade level seniority',singular:'rank',group:'People',colour:'own',purpose:'Clinical grades or levels (such as senior or trainee); every person needs a current rank before they can be scheduled.'},
  capabilities:{label:'Skills & capabilities',finds:'competency credential qualification',singular:'skill',group:'People',purpose:'Verified skills such as supervision or procedures that some duties require.'},
  // Its own page (scheduling_groups.ts) reads its versioned rows, so no record count here (settings).
  scheduling_groups:{label:'Scheduling groups',singular:'scheduling group',address:'scheduling-groups',group:'People',settings:true,
    line:'Each group schedules its own people.',purpose:'Each group schedules its own people in the shared rota; people in no group are scheduled by the Rota Coordinators.'},
  leave_types:{label:'Leave types',finds:'annual sick study absence vacation',singular:'leave type',group:'People',colour:'own',purpose:'The kinds of leave people choose when they ask for or record leave.'},
  contact_types:{label:'Contact types',finds:'phone pager email number',singular:'contact type',group:'People',line:'Phone, pager or email on a person card.',purpose:'The numbers and addresses a person card shows: who sees each, who edits it and whether it dials in one tap.'},
  names:{label:'Names & codes',finds:'short codes initials display people',group:'People',settings:true},
  tags:{label:'Tags',finds:'label group',singular:'tag',group:'People',line:'Labels that rules and filters use.',purpose:'Labels such as On_Call for people, clinics, places and rules; rules, filters and saved views use them.'},
  // Planning
  auto_schedule:{label:'Auto-schedule & scoring',finds:'scoring weights priorities tolerance wishes search generate solver fairness animation',group:'Planning',settings:true},
  swaps:{label:'Swaps',finds:'trade exchange give away duties',group:'Planning',settings:true},
  changes:{label:'Approvals & bulk changes',finds:'governance safety limits',address:'approvals-and-bulk-changes',group:'Planning',settings:true},
  // Messages & alerts
  department_content:{get label(){return TERMS.announcements;},singular:'announcement',address:'announcements',group:'Messages & alerts',purpose:'Shown under Notices on Home.'},
  events:{label:'Events',finds:'teaching meeting conference rsvp attendance',singular:'event',group:'Messages & alerts',settings:true,purpose:'Teaching, meetings and other department events: when and where they are, who they are for, who read them and who is going.'},
  event_types:{label:'Event types',singular:'event type',address:'event-types',group:'Messages & alerts',colour:'own',purpose:'Kinds of department event, such as teaching or meetings: their usual time, who they are for and whether they take people off duties.'},
  notifications:{label:'Notifications',finds:'push alerts phone email lock screen',group:'Messages & alerts',settings:true},
  email:{label:'Email',finds:'mail smtp microsoft outlook mailbox sender',group:'Messages & alerts',settings:true},
  reminders:{label:'Reminders & alerts',finds:'announcements events cover alert',address:'reminders',group:'Messages & alerts',settings:true},
  // Organisation: what all departments share, then this one
  organisation:{label:'Organisation details',finds:'company tenant workspace members invitations departments timezone week start name general',address:'organisation',group:'Organisation',settings:true},
  department:{label:'Department details',finds:'weekend name general',group:'Organisation',settings:true},
  branding:{label:'Name and logo',finds:'logo brand emblem icon colour',address:'name-and-logo',group:'Organisation',settings:true},
  display:{label:'Page display',finds:'whereabouts rules page layout view',address:'page-display',group:'Organisation',settings:true},
  billing:{label:'Plan & billing',finds:'subscription price payment trial limit upgrade invoice',address:'plan-and-billing',group:'Organisation',settings:true},
  billing_plans:{label:'Plans',finds:'subscription price trial limit offer',address:'plans',group:'Organisation',settings:true},
  // Access & connections
  sign_in:{label:'Sign-in',finds:'login password institutional oidc sso provider',address:'sign-in',group:'Access & connections',settings:true},
  // Not "sessions": that is the bulk collection of rota sessions.
  sign_in_sessions:{label:'Sign-in sessions',finds:'timeout log out inactivity stay signed in',address:'sign-in-sessions',group:'Access & connections',settings:true},
  integrations:{label:'Integrations',finds:'github connect',group:'Access & connections',settings:true},
  ai:{label:'AI & agents',finds:'artificial intelligence assistant agent score check',address:'ai-and-agents',group:'Access & connections',settings:true},
  connected_agents:{label:'Connected agents',finds:'ai assistant disconnect revoke',singular:'connected agent',address:'connected-agents',group:'Access & connections',settings:true},
  ai_provider:{label:'AI provider',finds:'artificial intelligence model api key',address:'ai-provider',group:'Access & connections',settings:true},
  // Programmes (their own page) and people share the same words.
  programmes:{label:'Programmes',singular:'programme',purpose:'Training programmes (for example a postgraduate clinical programme). Members, cohorts and rotations hang off a programme.'},
  programme_memberships:{label:'Programme memberships',singular:'programme membership',purpose:'Who is in which programme and when. Programme rules and the academic calendar use these dates.'},
  mentorships:{label:'Attachments',singular:'attachment',line:'A trainee with a named supervisor for a period.',purpose:'A trainee attached to a named supervisor for a period: when both are on a session (of the chosen duty types and clinics) that supervisor supervises them.',effect:'Required: auto-schedule always pairs them and the rota check flags another pairing; preferred: auto-schedule prefers it. It grants no supervision authority.'},
  cohorts:{label:'Cohorts',singular:'cohort',purpose:'Groups of trainees who rotate together, such as a year group.'},
  rotation_types:{label:'Rotation types',singular:'rotation type',purpose:'Kinds of rotation, such as inpatient, outpatient or research. Rules can apply to people while they are on a rotation of a type; whether a rotation keeps someone away (external) is set on each rotation.'},
  rotation_type_service_grants:{label:'Rotation service grants',singular:'rotation service grant',purpose:'Which services a rotation type authorises, with optional programme, duty type and duty mode scope.'},
  rotations:{label:'Rotations',singular:'rotation',purpose:'When a person is away on rotation.',effect:'External rotations block overlapping duties.'},
  programme_calendar_entries:{label:'Academic calendar',singular:'academic calendar entry',purpose:'Teaching days, exams and holidays for a programme.',effect:'They inform planning but never create leave.'},
  rotation_templates:{label:'Rotation templates',singular:'rotation template',purpose:'Prebuilt rotation plans: blocks in order, each with its rotation type or service and length. Plan rotations on the board starts from one.'},
  board:{label:'Rotation board'},
  people:{label:'People',singular:'person'},
};

const kindOf=(kind:string):ConfigKind|undefined=>CONFIG_KINDS[kind];
/** A kind's section name ("Duty types"). */
export const kindLabel=(kind:string)=>kindOf(kind)?.label||kind;
/** One item of a kind, in words ("duty type"); "record" for a kind with none. */
export const singularOf=(kind:string)=>kindOf(kind)?.singular||'record';
/** What a kind is for and what it changes, in full (the Setup guide, the command menu; '' for settings pages). */
export const purposeOf=(kind:string)=>[kindOf(kind)?.purpose,kindOf(kind)?.effect].filter(Boolean).join(' ');
/** The behaviour fact only, shown visibly under a list's name. */
export const effectOf=(kind:string)=>kindOf(kind)?.effect||'';
/** An empty page's one line: what a name does not say, or else what the kind changes; '' for most kinds. */
export const emptyLineOf=(kind:string)=>kindOf(kind)?.line||effectOf(kind);
/** The "?" beside a section's name: all that the page does not say itself (an empty page with its own line keeps the effect here). */
export const helpOf=(kind:string,isEmpty:boolean)=>isEmpty&&kindOf(kind)?.line?purposeOf(kind):kindOf(kind)?.purpose||'';
/** The create button's words ("New duty type", "Set opening hours"): "New <thing>" starts a record everywhere (maintenance). */
export const createLabel=(kind:string)=>kindOf(kind)?.create||'New '+singularOf(kind);
/** A section's address word (#configuration/opening-hours); the list's own name still opens it. */
export const addressOf=(kind:string)=>kindOf(kind)?.address||kind;
export const kindAt=(part:string)=>Object.keys(CONFIG_KINDS).find(k=>CONFIG_KINDS[k].address===part)||part;
/** Settings pages: no record list, so no count. */
export const isSettings=(kind:string)=>!!kindOf(kind)?.settings;
const TABLE_SETTINGS_KINDS=new Set(['scheduling_groups','closures','events','billing_plans','ai_provider','connected_agents']);
/** The loading skeleton shape matching each Configuration or Programmes section's real layout. */
export function configSectionShape(kind:string):'table'|'form'|'cards'|'timeline'{
  const resolved=kindAt(kind);
  if(resolved==='setup')return 'cards';
  if(resolved==='board')return 'timeline';
  if(isSettings(resolved)&&!TABLE_SETTINGS_KINDS.has(resolved))return 'form';
  return 'table';
}
/** Configuration's areas (what someone is trying to do), in order, with their sections in order. */
export const CONFIG_GROUPS:[string,string[]][]=[...new Set(Object.values(CONFIG_KINDS).map(k=>k.group).filter(Boolean) as string[])]
  .map(group=>[group,Object.keys(CONFIG_KINDS).filter(k=>CONFIG_KINDS[k].group===group)]);
/** Each area's icon in the section menu. */
export const AREA_ICONS={'Duties & hours':'calendar','Places & services':'route','People':'people','Planning':'sparkle','Messages & alerts':'bell','Organisation':'sliders','Access & connections':'lock'} as const;
export const areaOf=(kind:string)=>kindOf(kind)?.group||'';
