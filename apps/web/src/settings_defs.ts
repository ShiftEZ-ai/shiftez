/** Every setting's words, once: the name shown on its row, the one line where the effect is not obvious, its unit, its
 *  group on the page and the default it can go back to. The settings pages draw from these and the settings search reads
 *  them, so a setting cannot be on a page without being found, or found under other words. No DOM here (Node tests). */
import {SWAP_KINDS,WISH_KINDS,PATTERN_WISH_KINDS,BULK_SETTING_FIELDS,COVER_ALERT_LEAD_TIMES,DEPARTMENT_SETTING_DEFAULTS as START,EMAIL_SETTINGS_DEFAULTS as EMAIL,GENERATION_FILL_FIELDS as FILL,GENERATION_STOP_FIELDS as STOP,GENERATION_TIME_FIELDS as TIME,OFFLINE_DUTIES_TTL_HOURS_DEFAULT,PUBLISHED_CHANGE_DEFAULTS,ORGANISATION_SETTING_DEFAULTS as ORG,PRINT_MIN_SCALE_DEFAULT,WHEREABOUTS_DEFAULTS,WISH_PRIORITY_FIELDS as WISH} from './generated.js';
import {SAFETY_RETIREMENT_NOTICE,TERMS} from './terms.js';
import type {Row} from './types.js';

export interface SettingDef{label:string;
  /** Always shown: about eight words, only where a wrong choice would surprise someone. */line?:string;
  /** The whole meaning: behind the "?", in the control's description, and on screen while the setting is changed. */more?:string;
  /** Shown inside this other setting's row: one subject, one row. */joins?:string;
  /** Other words people use for it: searched, never shown. */words?:string;
  /** Said beside the control ("days"). */unit?:string;
  /** Its heading on the page; settings that follow one another with the same group share it. */group?:string;
  /** The tab that holds it, on a page with tabs. */tab?:string;
  /** The contract's default, in the form the control reads. Absent where there is none (a name, a route). */fallback?:unknown}

const bulk=(key:keyof typeof BULK_SETTING_FIELDS,unit:string,words=''):SettingDef=>{const f=BULK_SETTING_FIELDS[key];
  return {label:f.label,...(f.minimum===0?{line:key==='bulk_direct_max'?'0 always opens the review.':key==='bulk_async_threshold'?'0 runs all bulk changes immediately.':'0 means no limit.'}:{}),more:f.description,unit,words:'bulk changes '+words,group:'Bulk changes',fallback:f.default};};

/** A setting whose name and explanation are the contract's own, the same on the run card. */
const run=(f:{title:string;help:string},group:string,tab:string,words:string,more:Partial<SettingDef>={}):SettingDef=>({label:f.title,more:f.help,group,tab,words,...more});
/** Auto-schedule's three decisions; everything else is a number behind them. */
export const AUTO_GROUPS={most:'What matters most',change:'What it may change',time:'How long it may take',stop:'When a run stops',places:'Places and overtime',score:'How the score is measured',search:'Search effort',wishes:'Wish points',catchup:'Declined wishes'} as const;
const G=AUTO_GROUPS;

/** Settings by Configuration section, in page order, keyed by the name the command sends. */
export const SETTINGS={
  organisation:{
    organisation_name:{label:'Organisation name',group:'Organisation',words:'rename company trust title'},
    timezone:{label:'Scheduling timezone',group:'Time and week',words:'time zone clock city local time'},
    week_start:{label:'First day of week',group:'Time and week',words:'week starts monday sunday saturday calendar',fallback:String(START.week_start)},
    share_people_between_departments:{label:'Allow searches across departments',group:'People and sign-in',words:'share people other departments privacy find staff',fallback:START.share_people_between_departments,
      line:'Finds people in other departments by name.',more:'Enter at least two characters of a name to find people from other departments in session and invitation pickers. Linking a shared profile to a sign-in gives the inviting department access to that person’s record.'},
    invitation_days:{label:'Invitation links last',unit:'days',group:'People and sign-in',words:'invite expire member join link',fallback:ORG.invitation_days,
      more:'For new and resent invitations. Links already sent keep their own end.'},
    password_reset_hours:{label:'Password reset links last',unit:'hours',group:'People and sign-in',words:'expire forgotten link',fallback:ORG.password_reset_hours,
      more:'For new reset links. Links already sent keep their own end.'},
    invitation_email_domains:{label:'Invite only these email domains',group:'People and sign-in',words:'allowed restrict invitation member company address',fallback:ORG.invitation_email_domains.join(', '),
      line:'Empty allows any address.',more:'Several are separated by a comma or a space. Each is matched exactly, so list subdomains too. People who already joined keep their access; an open invitation elsewhere cannot be sent again.'},
    clear_leaver_absence_notes:{label:'Clear absence notes with personal details',group:'When people leave',words:'leaver former staff remove privacy document reference certificate absence report keep retention',fallback:ORG.clear_leaver_absence_notes,
      line:'Off keeps leavers’ notes and document references.',more:'When an admin removes the personal details of someone who left, the notes and document references on their absence reports are cleared too. Off, both are kept. The dates and kinds of absence stay either way. A change applies to later removals.'},
  },
  department:{
    department_name:{label:'Department name',group:'Names',words:'rename unit title'},
    weekend_days:{label:'Weekend days',group:'Time and week',line:'Shaded on calendars, and set in new weekend rules.',more:'Saved rules keep their own weekend.',words:'friday saturday sunday shaded',fallback:START.weekend_days.map(String)},
    operating_calendar_id:{label:'Working days for prorated targets',group:'Time and week',words:'prorate part period rotation minimum target opening hours',
      line:'For rotas that cover part of a period.',more:'When only part of a rule’s period is in a rota, its minimum or target is prorated by the working days of these opening hours, holidays included. Days a person is away are not working days for them.'},
    leave_reason_display:{label:'Leave on planning issues',group:'Who sees what',words:'privacy absence reason sick hide leave type note',fallback:START.leave_reason_display,
      line:'Staff never see others’ leave reasons.',more:'For coordinators, approvers and auditors. Programme leads see only that someone is away. Staff never see others’ leave reasons.'},
    print_min_scale:{label:'Minimum print scale',unit:'%',group:'Print and phones',words:'printing paper pdf fit one page small text size',fallback:Math.round(PRINT_MIN_SCALE_DEFAULT*100),
      more:'The smallest a schedule shrinks to fit one page. A larger one splits across pages.'},
    offline_duties_ttl_hours:{label:'Offline duties copy',unit:'hours',group:'Print and phones',words:'phone no internet signal connection mobile',fallback:OFFLINE_DUTIES_TTL_HOURS_DEFAULT,
      line:'0 turns it off.',more:'How long a phone keeps a read-only copy of a person’s own upcoming duties without a connection. 0 turns it off.'},
  },
  swaps:{
    swap_kinds_allowed:{label:'Swap kinds allowed',group:'What staff may offer',words:'exchange give away stop turn off swaps trade duties',fallback:[...START.swap_kinds_allowed],
      line:'None stops new offers.',more:'Choose none to stop new swap offers. Offers already made can still complete.'},
    swap_open_offers:{label:'Open swap offers',group:'What staff may offer',words:'anyone everyone colleagues trade',fallback:START.swap_open_offers,
      line:'To everyone eligible. First to answer takes it.',more:'Staff may offer a duty to every eligible colleague without naming one. The first to answer takes it, and the proposer still confirms.'},
    swap_offer_window_days:{label:'Swap offer open for',unit:'days',group:'What staff may offer',words:'expire deadline how long reply trade',fallback:START.swap_offer_window_days,
      more:'The longest a new swap offer can wait for a reply. It always ends before the duty starts.'},
    swap_open_offer_cap:{label:'Open swap offers per person',unit:'offers',group:'What staff may offer',words:'limit maximum how many trade',fallback:START.swap_open_offer_cap,
      more:'Offers waiting for a reply, agreed or in review count until they close.'},
    swap_review_route_id:{label:'Who approves swaps',group:'Approval',words:'approver review route sign off trade'},
    swap_auto_prepare:{label:'Prepare automatically when both agree',group:'Approval',words:'swap automatic submit',fallback:START.swap_auto_prepare,
      more:'Submits the rota change for approval as soon as both people agree. If it cannot be prepared, a coordinator is asked to.'},
    swap_auto_publish:{label:'Publish automatically after final approval',group:'Approval',words:'swap automatic release',fallback:START.swap_auto_publish,
      more:'Only for swap amendments. Off, a coordinator publishes the approved change.'},
  },
  changes:{
    policy_retire_approvals_required:{label:'Approvals to retire or restore a rule',unit:'approvals',group:'Rules',words:'governance safety delete remove rule sign off second person',fallback:START.policy_retire_approvals_required,line:'Safety rules always need two people.',more:SAFETY_RETIREMENT_NOTICE},
    older_problems_stop:{label:'Older problems stop a change',group:'Published rotas',words:'amendment publish safety mandatory strict existing before',fallback:PUBLISHED_CHANGE_DEFAULTS.older_problems_stop,
      line:'Default: No. Only new or worse stop it.',more:'Default: No — only what the change causes or makes worse stops it. Set to Yes, older problems of the affected people and sessions stop it too. Older problems are named either way, and never stop an absence alone. A change keeps the setting it was sent with.'},
    absence_can_publish_uncovered:{label:'An absence can be published before cover',group:'Published rotas',words:'absence uncovered publish open place skill team lead supervision confirm approver',fallback:PUBLISHED_CHANGE_DEFAULTS.absence_can_publish_uncovered,
      line:'Default: Yes. Approver confirms each open point.',more:'Default: Yes — an absence alone can be sent before somebody covers it, and the approver confirms each open point one by one (supervision first, then team lead, skill and open place). Set to No, it must be covered first. A change keeps the setting it was sent with.'},
    bulk_max_items:bulk('bulk_max_items','items','limit many records at once'),
    bulk_direct_max:bulk('bulk_direct_max','items','review panel without asking'),
    bulk_staged_days:bulk('bulk_staged_days','days','expire saved for later'),
    rate_bulk_preview_per_minute:bulk('rate_bulk_preview_per_minute','previews','rate limit'),
    bulk_resolve_max:bulk('bulk_resolve_max','records','selection and browsing limit'),
    bulk_page_size:bulk('bulk_page_size','rows','default page size'),
    bulk_chunk_size:bulk('bulk_chunk_size','identifiers','database query batches'),
    bulk_async_threshold:bulk('bulk_async_threshold','items','background processing threshold'),
  },
  reminders:{
    announcement_send_time:{label:`${TERMS.announcements} reach inboxes at`,group:TERMS.announcements,words:'notice send time morning hour deliver',fallback:START.announcement_send_time,
      more:'For announcements that start on a later day, in the scheduling timezone.'},
    announcement_auto_reminder_days:{label:'Remind people who have not read after',unit:'days',group:TERMS.announcements,words:'announcement notice unread chase nudge automatic reminder acknowledge',
      more:'Leave empty for no automatic reminders.'},
    announcement_reminder_interval_hours:{label:'Wait between reminders',unit:'hours',group:TERMS.announcements,words:'announcement how often again hours between reminders',fallback:START.announcement_reminder_interval_hours,
      more:'Also spaces reminders sent by hand.'},
    event_horizon_days:{label:'Show repeat events ahead',unit:'days',group:'Events',words:'event horizon teaching meeting how far future',fallback:START.event_horizon_days,
      more:'Repeat events appear this many days ahead. The window advances daily.'},
    event_receipt_window_days:{label:'Prepare event receipts ahead',unit:'days',group:'Events',words:'event receipt window attendance response read',fallback:START.event_receipt_window_days,
      more:'Daily checks prepare receipts this many days ahead. Delivery, reading and responses record receipts when needed.'},
    cover_alert_lead_hours:{label:'Cover alert lead times',group:'Published cover',words:'short staffed understaffed gap warning coordinator uncovered duty before hours',fallback:[...COVER_ALERT_LEAD_TIMES.default],
      more:'Coordinators are alerted this long before a published duty that is below mandatory cover.'},
  },
  email:{
    announcement_default:{label:'Email announcements too',group:'What is emailed',words:'send mail notice',fallback:EMAIL.announcement_default,line:'Each announcement can say otherwise.'},
    event_invites:{label:'Calendar invitations with event emails',group:'What is emailed',words:'invite ics attachment outlook meeting',fallback:EMAIL.event_invites,
      more:'People who follow their calendar link already see events there; an invitation as well would show the event twice.'},
    recipient_header:{label:'Recipients are written as',group:'What is emailed',words:'bcc to hidden addresses privacy',fallback:EMAIL.recipient_header,line:'In drafts to download.',more:'Hidden, nobody sees who else was sent it. Visible, everyone sees all addresses.'},
    default_sender:{label:'Emails are sent from',group:'What is emailed',words:'sender smtp microsoft outlook mailbox usual',fallback:EMAIL.default_sender},
    smtp_enabled:{label:'Send from the department address',group:'Department address',words:'smtp relay mail server turn on',fallback:EMAIL.smtp_enabled},
    sender_name:{label:'Sender name',group:'Department address',words:'from smtp'},
    sender_address:{label:'Sender address',group:'Department address',words:'from smtp no-reply'},
    reply_to:{label:'Replies go to',group:'Department address',words:'reply-to answer address',line:'Empty: the person who sent it.'},
    smtp_host:{label:'Mail server',group:'Department address',words:'smtp relay host',line:'Without a username only.',more:'A relay that needs no password. With a username, the mail server and password whoever runs this server has set are used instead.'},
    smtp_port:{label:'Mail server port',group:'Department address',words:'smtp 587 25',fallback:EMAIL.smtp_port},
    smtp_starttls:{label:'Encrypt the connection',group:'Department address',words:'smtp starttls tls security',fallback:EMAIL.smtp_starttls},
    smtp_username:{label:'Mail server username',group:'Department address',words:'smtp login account'},
    m365_enabled:{label:'Send from people’s own Microsoft mailbox',group:'Microsoft 365',words:'outlook office exchange graph turn on',fallback:EMAIL.m365_enabled,more:'Each coordinator connects their own mailbox below. Nobody can send from another person’s.'},
    m365_tenant_id:{label:'Tenant',group:'Microsoft 365',words:'microsoft directory id domain entra azure',line:'The directory ID or a verified domain.'},
    m365_client_id:{label:'Application (client) ID',group:'Microsoft 365',words:'microsoft app registration entra azure'},
    m365_cloud:{label:'Microsoft cloud',group:'Microsoft 365',words:'global government china national',fallback:EMAIL.m365_cloud},
    oauth_flow_minutes:{label:'Time to finish the Microsoft sign-in',unit:'minutes',group:'Microsoft 365',words:'connect mailbox expire',fallback:EMAIL.oauth_flow_minutes},
    batch_size:{label:'Emails sent in one go',unit:'emails',group:'Sending pace',words:'batch size limit throttle',fallback:EMAIL.batch_size},
    send_interval_seconds:{label:'Pause between emails',unit:'seconds',group:'Sending pace',words:'throttle rate limit slow',fallback:EMAIL.send_interval_seconds},
    timeout_seconds:{label:'Wait for the mail server',unit:'seconds',group:'Sending pace',words:'timeout',fallback:EMAIL.timeout_seconds},
    max_attempts:{label:'Tries before an email counts as failed',unit:'tries',group:'Sending pace',words:'attempts retry again',fallback:EMAIL.max_attempts},
    retry_base_seconds:{label:'Wait before the second try',unit:'seconds',group:'Sending pace',words:'retry backoff',fallback:EMAIL.retry_base_seconds,more:'The wait doubles after each failed try, up to the longest wait.'},
    retry_max_seconds:{label:'Longest wait between tries',unit:'seconds',group:'Sending pace',words:'retry backoff maximum',fallback:EMAIL.retry_max_seconds},
  },
  display:{
    area_share:{label:'Share of a column’s duties that names an area',unit:'%',group:'Where is everyone',words:'whereabouts worked in clinic timeline people percent',fallback:WHEREABOUTS_DEFAULTS.area_share,
      more:'A month or week names an area only when at least this much of its duties are there.'},
    max_areas:{label:'Areas named at most',unit:'areas',group:'Where is everyone',words:'whereabouts worked in clinic timeline people',fallback:WHEREABOUTS_DEFAULTS.max_areas},
    rule_catalogue:{label:'Show the Rules page as the rule catalogue',group:'Rules page',words:'rules layout view',
      more:'One rule per idea, with lines for who, where and when. Rules not in the catalogue keep applying as they are.'},
  },
  sign_in_sessions:{
    idle_minutes:{label:'Sign out after inactivity',unit:'minutes',group:'People',words:'timeout idle log out logout automatic security stay signed in'},
    idle_unlimited:{label:'No inactivity limit',group:'People',joins:'idle_minutes',words:'timeout idle never log out stay signed in unlimited'},
    max_hours:{label:'Longest session',unit:'hours',group:'People',words:'timeout maximum log out stay signed in again',line:'Counted from sign-in.'},
    max_unlimited:{label:'No maximum session length',group:'People',joins:'max_hours',words:'never log out stay signed in unlimited'},
    agent_idle_days:{label:'Agent connection ends after unused',unit:'days',group:'Connected agents',words:'ai agent idle disconnect timeout'},
    agent_max_days:{label:'Longest agent connection',unit:'days',group:'Connected agents',words:'ai agent maximum reconnect',line:'Counted from connection.'},
  },
  ai:{
    agent_access_enabled:{label:'Agent access',words:'ai assistant connect chatbot mcp turn on',fallback:START.agent_access_enabled,line:'Agents read only what their person can.',more:'People may connect AI agents, which can only read what that person can see.'},
    score_check_enabled:{label:'Score checking',words:'compare rota file import ai reading turn on',fallback:START.score_check_enabled,
      line:'Checks and compares rota files.',more:'Allows rota-file checking and comparison. AI reading needs separate provider settings and consent.'},
  },
  // Keyed by where the value sits in generation_defaults; extension_minutes is a department run control beside them.
  auto_schedule:{
    'scoring.weights':{label:'Priorities',group:G.most,tab:'decides',more:'How the schedule score weighs its five parts. Anything that must be fixed caps the score, whatever the mix. A run can use another mix.',words:'score weights coverage rules targets fairness preferences stability important balance fair order auto schedule'},
    balance_measure:{label:'Balance workload by',group:G.most,tab:'decides',words:'fair fairness equal hours count duties share even',more:'How work is counted where a Fair share rule applies.'},
    mode:{label:'Existing assignments',group:G.change,tab:'decides',words:'keep move rebalance fill gaps replace overwrite people already assigned default for each run'},
    on_conflict:{label:STOP.on_conflict.title,group:G.change,tab:'decides',words:'clash impossible infeasible broken rule stop continue'},
    search_minutes:run(TIME.search_minutes,G.time,'decides','minutes duration how long run timing'),
    stop_without_improvement_seconds:run(TIME.stop_without_improvement_seconds,G.time,'decides','early finish plateau timing',{line:'0 uses the whole time.'}),
    max_search_minutes:run(TIME.max_search_minutes,G.time,'decides','limit ceiling longest minutes timing'),
    fairness_plateau_seconds:run(TIME.fairness_plateau_seconds,G.stop,'advanced','fair share plateau timing'),
    target_gap_percent:run(STOP.target_gap_percent,G.stop,'advanced','gap optimal best possible early timing'),
    target_score:run(STOP.target_score,G.stop,'advanced','good enough early timing'),
    extension_minutes:run(TIME.extension_minutes,G.stop,'advanced','more extend timing'),
    allocation_order:{label:'Filled before scoring',group:G.places,tab:'advanced',words:'fill priorities allocation order ranked places first tier',
      more:'Places ranked by the Allocation order rule are always filled in that order first. This can fill the unranked places before scoring too.'},
    overtime_penalty:{label:'Avoid overtime weight',group:G.places,tab:'advanced',words:'extra hours over contract',more:'Higher makes permitted overtime less attractive.'},
    'scoring.strengths':{label:'Advisory rule strength',group:G.score,tab:'advanced',words:'low medium high critical soft rule weight tier',line:'Mandatory rules always apply.',more:'How much an advisory rule of each strength weighs. Mandatory rules always apply.'},
    'scoring.fairness_worst_off_emphasis':{label:'Worst-off person in fairness',unit:'0 to 1',group:G.score,tab:'advanced',words:'emphasis unfair least',more:'How much the person furthest from a fair share counts, beside the average. 0 looks only at the average.'},
    'scoring.desired_cover_factor':{label:'Missing desired place',unit:'0 to 1',group:G.score,tab:'advanced',words:'desired cover factor coverage optional',more:'How much a missing desired place lowers coverage, compared with a required one.'},
    'scoring.preferences_blend':{label:'Whose preferences count',group:G.score,tab:'advanced',words:'mean average worst least satisfied',more:'Blends everyone’s average result with the least satisfied person’s.'},
    shortlist_width:{label:'People tried first for each place',unit:'people',group:G.search,tab:'advanced',words:'shortlist candidates speed',line:'0 tries everyone.',more:'Faster for large departments. 0 tries everyone from the start.'},
    fill_tier_time_share:run(FILL.fill_tier_time_share,G.search,'advanced','allocation order time'),
    first_round_fill_time_share:run(FILL.first_round_fill_time_share,G.search,'advanced','allocation order trainee time'),
    pair_limit_max_opportunities:{label:'Most pairs a pair limit may weigh',unit:'pairs',group:G.search,tab:'advanced',words:'pair limit budget large',more:'A larger department may need more. A run stops and says so when a pair limit needs more.'},
    diagnostic_seconds:run(TIME.diagnostic_seconds,G.search,'advanced','why open unfilled reason'),
    'scoring.wish_budget_points':{label:'Wish points per person',unit:'points',group:G.wishes,tab:'preferences',words:'turn off wishes budget request preferences',line:'0 turns wishes off.',more:'Everyone gets the same points to spend. 0 turns wishes off.'},
    'scoring.wish_period':{label:'Wish points renew each',group:G.wishes,tab:'preferences',words:'week month quarter reset budget'},
    'scoring.wish_debt_cap':{label:'Catch-up for declined wishes',unit:'times at most',group:G.catchup,tab:'preferences',words:'refused rejected priority later',more:'Declined wishes weigh more next time, up to this many times.'},
    'scoring.wish_priority_decay':run(WISH.wish_priority_decay,G.catchup,'preferences','declined forget earlier',{unit:'0 to 1'}),
    'scoring.wish_granted_credit':run(WISH.wish_granted_credit,G.catchup,'preferences','granted declined',{unit:'0 to 1'}),
    'scoring.wish_history_periods':run(WISH.wish_history_periods,G.catchup,'preferences','declined history',{unit:'periods'}),
  },
  names:{
    names_default:{label:'Default display for the department',words:'show names as code initials full short staff number'},
    person_labels_enabled:{label:'Design the department’s person label',words:'name format'},
    honorifics:{label:'Titles',words:'dr mr ms prof honorific'},
    name_particles:{label:'Family-name particles',words:'al bin van de surname prefix'},
    ignore_al_prefix:{label:'Ignore “Al” at the start of family names',words:'short code initials arabic surname prefix'},
    avoid_duplicate_codes:{label:'Avoid duplicate codes automatically',words:'short code initials clash same unique'},
  },
  notifications:{
    push_enabled:{label:'Alerts on phones and computers',words:'push notifications turn on off mobile desktop'},
    reminder_minimum:{label:'Minimum minutes before duty',words:'duty reminder shortest'},
    reminder_maximum:{label:'Maximum minutes before duty',words:'duty reminder longest'},
    lock_screen_detail:{label:'On the lock screen',words:'privacy hide details preview phone'},
  },
  sign_in:{
    institutional_enabled:{label:'Institutional sign-in',group:'How people sign in',line:'When off, only passwords work.',words:'sso single sign on oidc entra azure okta login'},
    mode:{label:'Sign-in method',group:'How people sign in',words:'login password sso'},
    remember_me_days:{label:'Remember me for',unit:'days',group:'How people sign in',words:'stay signed in keep login'},
    issuer:{label:'Issuer',group:'Institutional provider',words:'oidc provider url'},
    discovery_url:{label:'Discovery URL',group:'Institutional provider',words:'oidc well-known'},
    client_id:{label:'Client ID',group:'Institutional provider',words:'oidc application'},
    client_secret:{label:'Client secret',group:'Institutional provider',line:'Left empty, the saved one stays.',words:'oidc key password'},
    scopes:{label:'Scopes',group:'Institutional provider',words:'oidc permissions'},
    username_claim:{label:'Username claim',group:'What the provider sends',words:'oidc'},
    email_claim:{label:'Email claim',group:'What the provider sends',words:'oidc'},
    groups_claim:{label:'Groups claim',group:'What the provider sends',words:'oidc roles'},
    allowed_domains:{label:'Allowed email domains',group:'Who the provider may send',more:'Several are separated by a comma or a space.',words:'oidc restrict'},
    allowed_hosts:{label:'Allowed provider hosts',group:'Who the provider may send',more:'Several are separated by a comma or a space.',words:'oidc restrict'},
    institutional_bindings:{label:'Linked accounts',words:'link person subject oidc'},
  },
  integrations:{github:{label:'GitHub issues',words:'connect token repository feedback report'}},
  ai_provider:{ai_enabled:{label:'Read rota files with AI',words:'provider model api key consent openai',fallback:false,line:'Sends files, names included, to the provider.',more:'Rota files that need it are sent to the default provider below, names included.'}},
  branding:{
    app_name:{label:'App name',group:'Name',words:'rename product title brand'},
    short_name:{label:'Short name',group:'Name',words:'phone home screen icon title brand',line:'Shown under the phone icon.',more:'Under the icon on a phone’s home screen.'},
    institution_name:{label:'Institution',group:'Name',words:'organisation brand sign-in page'},
    emblem:{label:'Emblem',group:'Logos',words:'logo picture image icon brand'},
    emblem_alt:{label:'Emblem description',group:'Logos',words:'alternative text screen reader logo',more:'Read aloud in place of the image. Empty: decorative.'},
    wordmark:{label:'Wordmark',group:'Logos',words:'logo picture image brand'},
    wordmark_alt:{label:'Wordmark description',group:'Logos',words:'alternative text screen reader logo',more:'Read aloud in place of the image. Empty: decorative.'},
    icon_background:{label:'Icon background',group:'On phones and computers',words:'colour app icon home screen',more:'Installed apps pick it up when they next update. Some phones need the app added again.'},
  },
} satisfies Record<string,Record<string,SettingDef>>;
/** The kinds of swap, and the kinds of wish: name, short name, and the wish in a sentence. */
export const SWAP_KIND_WORDS:Record<typeof SWAP_KINDS[number],string>={exchange:'Exchange',give:'Give away'};
export const WISH_KIND_WORDS:Record<typeof WISH_KINDS[number],[string,string,string]>={prefer_off:['Day off','Off','day off'],prefer_on:['Day on duty','On','on duty'],
  prefer_shift_type:['A particular duty','Duty','wants'],avoid_shift_type:['Not a particular duty','Not','not'],
  max_days_in_row:['Most days in a row','Run','at most {limit} days in a row'],min_days_off_together:['Fewest days off together','Off run','at least {limit} days off together'],
  max_weekends_in_row:['Most weekends in a row','Weekends','at most {limit} weekends in a row'],whole_weekends:['Whole weekends','Weekends','whole weekends']};
/** The custom auto-schedule panels, in control order. Pattern wishes cover a date range and cannot repeat weekly. */
export const isPatternWish=(kind:string)=>(PATTERN_WISH_KINDS as readonly string[]).includes(kind);
export const WISH_TYPE_GROUP='Kinds of wish';
export const wishTypeRows=()=>WISH_KINDS.map(kind=>{
  const label=WISH_KIND_WORDS[kind][0];
  return {kind,labels:{allowed:label,points:`Default points for ${label.toLowerCase()}`,repeat:isPatternWish(kind)?null:`${label} may repeat weekly`}};
});
export const ANIMATION_GROUPS={
  motion:{legend:'Motion',help:'',fields:{mode:'Style',step:'Footer step change'}},
  moves:{legend:'Big moves',help:'',fields:{rows:'Rows for a big move',swaps:'Swaps',fills:'Fills from Open places',cross:'Moves between sessions',big:'Big move style',small:'Small change style'}},
  pace:{legend:'Pace',help:'',fields:{flights:'Flights at once',rate:'Updates per second',speed:'Duration (×)'}},
};
/** How much an alert may show on a locked screen, least first. */
export const LOCK_SCREEN_CHOICES:{value:'generic'|'event'|'event_date';label:string}[]=[{value:'generic',label:'Generic'},{value:'event',label:'Event'},{value:'event_date',label:'Event and date'}];
/** How a name shows on dense views. */
export const NAME_MODES:Record<'code'|'short'|'full'|'number',string>={code:'Short code',short:'Initial + family name',full:'Full name',number:'Staff number'};
export type SettingsKind=keyof typeof SETTINGS;
/** One setting's definition by section and key. */
export const defOf=(kind:string,key:string):SettingDef=>(SETTINGS as Record<string,Record<string,SettingDef>>)[kind][key];
export const settingsOf=(kind:string):[string,SettingDef][]=>Object.entries((SETTINGS as Record<string,Record<string,SettingDef>>)[kind]||{});

/** Values as the controls hold them: a choice is its string, a number its text, a switch a boolean, a set a list. */
export type Values=Record<string,unknown>;
export const same=(a:unknown,b:unknown)=>JSON.stringify(a)===JSON.stringify(b);
const numbers=(list:unknown)=>[...(list as number[])].map(Number);

/** The sections that save through one command, department.settings; every other field goes back as it was read, the
 *  organisation's own (saved on its page, organisation.settings) included. */
export const DEPARTMENT_SECTIONS=['department','swaps','changes','reminders','ai'] as const;
/** The department's saved settings as their controls show them. `limits`: the effective bulk limits, null when unread. */
export function savedSettings(dept:Row,org:Row,limits:Record<string,number>|null):Values{
  const scale=typeof dept.print_min_scale==='number'?dept.print_min_scale:dept.display_settings?.print_min_scale;
  return {
    department_name:dept.name,organisation_name:org.name,timezone:org.timezone,week_start:String(org.week_start),
    weekend_days:(dept.weekend_days||START.weekend_days).map(String),operating_calendar_id:dept.operating_calendar_id?String(dept.operating_calendar_id):'',
    leave_reason_display:String(dept.leave_reason_display||START.leave_reason_display),share_people_between_departments:org.share_people_between_departments===true,
    print_min_scale:Math.round((typeof scale==='number'&&Number.isFinite(scale)?scale:PRINT_MIN_SCALE_DEFAULT)*100),
    offline_duties_ttl_hours:dept.offline_duties_ttl_hours??OFFLINE_DUTIES_TTL_HOURS_DEFAULT,
    swap_kinds_allowed:[...(dept.swap_kinds_allowed??START.swap_kinds_allowed)],swap_open_offers:dept.swap_open_offers??START.swap_open_offers,
    swap_offer_window_days:dept.swap_offer_window_days??START.swap_offer_window_days,swap_open_offer_cap:dept.swap_open_offer_cap??START.swap_open_offer_cap,
    swap_review_route_id:dept.swap_review_route_id?String(dept.swap_review_route_id):'',swap_auto_prepare:dept.swap_auto_prepare??START.swap_auto_prepare,swap_auto_publish:dept.swap_auto_publish??START.swap_auto_publish,
    policy_retire_approvals_required:dept.policy_retire_approvals_required??START.policy_retire_approvals_required,
    older_problems_stop:dept.older_problems_stop??PUBLISHED_CHANGE_DEFAULTS.older_problems_stop,
    absence_can_publish_uncovered:dept.absence_can_publish_uncovered??PUBLISHED_CHANGE_DEFAULTS.absence_can_publish_uncovered,
    announcement_send_time:dept.announcement_send_time||START.announcement_send_time,announcement_auto_reminder_days:dept.announcement_auto_reminder_days??'',
    announcement_reminder_interval_hours:dept.announcement_reminder_interval_hours??START.announcement_reminder_interval_hours,
    event_horizon_days:dept.event_horizon_days,event_receipt_window_days:dept.event_receipt_window_days,
    cover_alert_lead_hours:[...(dept.cover_alert_lead_hours??START.cover_alert_lead_hours)],
    score_check_enabled:dept.score_check_enabled??START.score_check_enabled,agent_access_enabled:dept.agent_access_enabled??START.agent_access_enabled,
    ...Object.fromEntries(Object.entries(BULK_SETTING_FIELDS).map(([k,f])=>[k,limits?.[k]??f.default])),
  };
}
/** The department.settings payload for `now` over `was`: the same fields whichever section saves. What only some
 *  departments have (a calendar, a swap route, their own limits) is sent when changed, so saving another setting neither
 *  resets a retired route nor copies the deployment's limits. */
export function settingsPayload(was:Values,now:Values,revision:number,reason:string):Record<string,unknown>{
  const changed=(k:string)=>!same(was[k],now[k]),n=(k:string)=>Number(now[k]),bulkKeys=Object.keys(BULK_SETTING_FIELDS).filter(k=>k in was || k in now);
  return {
    department_name:now.department_name,department_revision:revision,organisation_name:now.organisation_name,timezone:now.timezone,week_start:n('week_start'),
    weekend_days:numbers(now.weekend_days),leave_reason_display:now.leave_reason_display,
    ...(changed('operating_calendar_id')?{operating_calendar_id:now.operating_calendar_id||null}:{}),
    ...(changed('swap_review_route_id')?{swap_review_route_id:now.swap_review_route_id||null}:{}),
    swap_auto_prepare:now.swap_auto_prepare,swap_auto_publish:now.swap_auto_publish,swap_kinds_allowed:now.swap_kinds_allowed,swap_open_offers:now.swap_open_offers,
    swap_offer_window_days:n('swap_offer_window_days'),swap_open_offer_cap:n('swap_open_offer_cap'),
    announcement_send_time:now.announcement_send_time,announcement_auto_reminder_days:now.announcement_auto_reminder_days===''?null:n('announcement_auto_reminder_days'),
    announcement_reminder_interval_hours:n('announcement_reminder_interval_hours'),
    ...(changed('share_people_between_departments')?{share_people_between_departments:now.share_people_between_departments}:{}),
    score_check_enabled:now.score_check_enabled,agent_access_enabled:now.agent_access_enabled,event_horizon_days:n('event_horizon_days'),event_receipt_window_days:n('event_receipt_window_days'),
    cover_alert_lead_hours:numbers(now.cover_alert_lead_hours),
    policy_retire_approvals_required:n('policy_retire_approvals_required'),
    ...(changed('older_problems_stop')?{older_problems_stop:now.older_problems_stop}:{}),
    ...(changed('absence_can_publish_uncovered')?{absence_can_publish_uncovered:now.absence_can_publish_uncovered}:{}),
    ...(changed('print_min_scale')?{print_min_scale:n('print_min_scale')/100}:{}),
    ...(changed('offline_duties_ttl_hours')?{offline_duties_ttl_hours:n('offline_duties_ttl_hours')}:{}),
    ...(bulkKeys.some(changed)?{bulk_settings:Object.fromEntries(bulkKeys.map(k=>[k,n(k)]))}:{}),
    reason};
}
