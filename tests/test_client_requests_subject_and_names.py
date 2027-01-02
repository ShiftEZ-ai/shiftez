"""Compiled client tests in Node for issue 173 (D-167):
1. Capability-driven Person column and search placeholder across auditor, programme_lead,
   coordinator, approver, admin+staff, plain staff, and fixed person profile views — including
   when the initial page is empty and rows arrive later via refreshRequests().
2. Phone fact cards (and desktop rows / side panel) clearly naming either the subject person
   (formatted through display-name settings) or the calendar entry (under a Calendar label).
3. Proposer, requester, and history identities rendered via display names rather than raw logins.
"""
from tests.test_client_empty_state_actions import run


def test_requests_person_filter_reads_each_selection_once_and_uses_current_names(client_modules):
    got = run(client_modules, r"""
const tv=await mod('table_view.js'), req=await mod('requests.js');
let visits=0, reads=0;
const names=['Same','Other','Same','Last',...Array.from({length:20},(_,i)=>'Staff '+i)];
const people=names.map((_,i)=>({id:'p'+i,get display_name(){visits++;return names[i];}}));
const selected=['Last','Same','Missing'];
const person=new Proxy(selected,{get(a,k){if(typeof k==='string' && /^\d+$/.test(k))reads++;return a[k];}});
const c={...ctx,me:{...ctx.me,roles:['coordinator'],identity_id:'me'},catalogues:{people}};
const queries=[];
globalThis.fetch=async url=>{
  if(!String(url).includes('/api/requests/all'))return json({views:[],defaults:{}});
  // Count work only up to dispatch. Drawing the picker also reads the catalogue.
  queries.push([String(url).split('?')[1],visits,reads]);
  return json({items:[],total:0,limit:100,offset:0,has_more:false,counts:{to_decide:0,stages:{}}});
};
const hooks={query:new URLSearchParams(),setQuery(){},showDay(){}};
tv.openFiltered('requests',{person},'A & B');
await req.requestsPage(c,document.body,hooks);
names[0]='Renamed';names[2]='Renamed';selected[0]='Gone';
visits=reads=0;
await req.refreshRequests();
tv.openFiltered('requests',{});
visits=reads=0;
await req.refreshRequests();
tv.openFiltered('person-requests',{person});
visits=reads=0;
await req.requestsPage(c,document.body,hooks,people[1]);
console.log(JSON.stringify(queries));
""")
    assert got == [
        ['q=A+%26+B&person_ids=p0%2Cp2%2Cp3&limit=100&offset=0', 24, 3],
        ['q=A+%26+B&person_ids=00000000-0000-0000-0000-000000000000&limit=100&offset=0', 24, 3],
        ['limit=100&offset=0', 0, 0],
        ['person_id=p1&limit=100&offset=0', 0, 0],
    ]


def test_person_column_and_search_wording_follow_capability_across_roles(client_modules):
    got = run(client_modules, r"""
const dom = await import(DOM_URL);
const tv = await mod('table_view.js');
const req = await mod('requests.js');

const factRow = {
  id: 'f1', revision: 1, source: 'scheduling_fact', type: 'other', kind: 'workload',
  title: 'Personal workload', catalogue_id: 'workload_limit', stage: 'waiting', status: 'proposed',
  person_id: 'p1', person_name: 'Staff 01(test)',
  calendar_entry_id: null, calendar_entry_name: null,
  proposed_by: 'id-coord', proposer_name: 'Staff 02(test)', proposer_person_id: 'p2',
  proposed_at: '2026-10-01T09:00:00Z', starts_on: '2026-10-04', ends_on: '2026-10-11',
  weekdays: [], numbers: { max: { value: 3, level: 'mandatory' } }, measure: 'duties',
  period: { kind: 'calendar_week' }, can_decide: false,
};
const leaveRow = {
  id: 'r1', revision: 1, source: 'request', type: 'leave', kind: 'leave', stage: 'waiting',
  leave_type_name: 'Annual', person_id: 'p1', person_name: 'Staff 01(test)',
  start: '2026-10-05T00:00:00+02:00', end: '2026-10-06T00:00:00+02:00', proposed_at: '2026-10-01T10:00:00Z',
};

let currentItems = [];
globalThis.fetch = async url => {
  const u = String(url);
  const body = u.includes('/api/requests/all')
    ? { items: currentItems, total: currentItems.length, limit: 100, offset: 0, has_more: false,
        counts: { to_decide: 0, stages: currentItems.length ? { waiting: currentItems.length } : {} }, wishes: null }
    : u.includes('/api/table-views') ? { views: [], defaults: {} }
    : u.includes('overtime') ? { eligible: false }
    : u.includes('swaps/options') ? { assignments: [], colleagues: [] }
    : { balances: [] };
  return {
    ok: true, status: 200,
    headers: new Headers({ 'content-type': 'application/json' }),
    json: async () => body,
    text: async () => JSON.stringify(body),
  };
};

const makeCtx = (roles, person_id) => ({
  ...ctx,
  me: { roles, person_id, identity_id: 'id-me', staff_swap_access: false, organisation: { timezone: 'Etc/GMT-2', week_start: 0 } },
  permits: (...ks) => ks.some(k => dom.hasAccess(roles, k)),
  catalogues: {
    people: [
      { id: 'p1', display_name: 'Staff 01(test)' },
      { id: 'p2', display_name: 'Staff 02(test)' },
    ],
    leave_types: [], duty_types: [], assignment_types: [], locations: [], categories: [], tags: [],
  },
  refresh: async () => {},
  navigate: () => {},
});

const inspect = async (roles, person_id, initialItems, afterRefreshItems, fixedPerson) => {
  tv.clearTableViews();
  setPhoneMode(false);
  tv.openTableState(fixedPerson ? 'person-requests' : 'requests', { filters: {}, group: '', layout: 'table' });
  currentItems = initialItems;
  document.body.replaceChildren();
  const main = dom.el('main', { id: 'main' });
  document.body.append(main);
  const c = makeCtx(roles, person_id);
  await req.requestsPage(c, main, { query: new URLSearchParams(''), setQuery: () => {}, showDay: () => {} }, fixedPerson);
  if (afterRefreshItems) {
    currentItems = afterRefreshItems;
    await req.refreshRequests();
  }
  const search = main.querySelector('input[type="search"]');
  const headers = main.querySelectorAll('thead th').map(th => th.attrs['data-col'] || '').filter(Boolean);
  const personCells = main.querySelectorAll('tbody tr td')
    .filter(td => td.attrs['data-col'] === 'person')
    .map(td => td.textContent.trim());
  return {
    canReadOthers: req.canReadOthersRequests(c),
    placeholder: search ? search.placeholder : null,
    headers,
    personCells,
  };
};

const results = {
  auditorWithFact: await inspect(['auditor'], null, [factRow]),
  auditorEmptyThenLoaded: await inspect(['auditor'], null, [], [factRow]),
  auditorLinkedToSamePerson: await inspect(['auditor'], 'p1', [factRow]),
  programmeLead: await inspect(['programme_lead'], 'p2', [factRow]),
  coordinator: await inspect(['coordinator'], null, [factRow]),
  approver: await inspect(['approver'], null, [factRow]),
  adminAndStaff: await inspect(['staff', 'admin'], 'p1', [factRow]),
  staff: await inspect(['staff'], 'p1', [leaveRow]),
  fixedPersonProfile: await inspect(['coordinator'], null, [factRow], null, { id: 'p1', display_name: 'Staff 01(test)' }),
  credentialerCap: req.canReadOthersRequests(makeCtx(['credentialer'], null)),
  operatorCap: req.canReadOthersRequests(makeCtx(['operator'], null)),
};
console.log(JSON.stringify(results));
""")

    for key in ('auditorWithFact', 'auditorEmptyThenLoaded', 'auditorLinkedToSamePerson',
                'programmeLead', 'coordinator', 'approver', 'adminAndStaff'):
        row = got[key]
        assert row['canReadOthers'] is True, (key, row)
        assert row['placeholder'] == 'Person or type', (key, row)
        assert 'person' in row['headers'], (key, row)
        assert row['personCells'] == ['Staff 01(test)'], (key, row)

    assert got['staff']['canReadOthers'] is False
    assert got['staff']['placeholder'] == 'Request type'
    assert 'person' not in got['staff']['headers']

    assert got['fixedPersonProfile']['canReadOthers'] is True
    assert got['fixedPersonProfile']['placeholder'] == 'Request type'
    assert 'person' not in got['fixedPersonProfile']['headers']

    assert got['credentialerCap'] is False
    assert got['operatorCap'] is False


def test_phone_fact_cards_name_person_or_calendar_subject_and_respect_display_labels(client_modules):
    got = run(client_modules, r"""
const dom = await import(DOM_URL);
const tv = await mod('table_view.js');
const pl = await mod('person_label.js');
const req = await mod('requests.js');

const people = [
  { id: 'p1', revision: 1, display_name: 'Dr Leila Haddad' },
  { id: 'p2', revision: 1, display_name: 'Dr Keiko Cooper' },
];
pl.useNames({
  rows: kind => kind === 'people' ? people : [],
  person: id => people.find(p => p.id === id),
  label: () => ({ parts: ['short'] }),
});

const factItems = [
  {
    id: 'f-person', revision: 1, source: 'scheduling_fact', type: 'other', kind: 'workload',
    title: 'Personal workload', catalogue_id: 'workload_limit', stage: 'waiting', status: 'proposed',
    person_id: 'p1', person_name: 'Dr Leila Haddad',
    calendar_entry_id: null, calendar_entry_name: null,
    proposed_by: 'id-p2', proposer_name: 'Dr Keiko Cooper', proposer_person_id: 'p2',
    proposed_at: '2026-10-01T09:00:00Z', starts_on: '2026-10-04', ends_on: '2026-10-11',
    weekdays: [], numbers: { max: { value: 3, level: 'mandatory' } }, measure: 'duties',
    period: { kind: 'calendar_week' }, can_decide: false,
  },
  {
    id: 'f-calendar', revision: 1, source: 'scheduling_fact', type: 'other', kind: 'protected_time',
    title: 'Calendar protection', catalogue_id: 'protected_time', stage: 'waiting', status: 'proposed',
    person_id: null, person_name: null,
    calendar_entry_id: 'ce1', calendar_entry_name: 'Fictional academic block',
    proposed_by: 'id-p2', proposer_name: 'Dr Keiko Cooper', proposer_person_id: 'p2',
    proposed_at: '2026-10-01T09:05:00Z', starts_on: '2026-10-04', ends_on: '2026-10-11',
    weekdays: [1], start_time: '09:00', end_time: '11:00',
    numbers: { apply: { value: None, level: 'mandatory' } }, can_decide: false,
  },
];
const mixedItems = [
  ...factItems,
  {
    id: 'r-leave', revision: 1, source: 'request', type: 'leave', kind: 'leave', stage: 'waiting',
    leave_type_name: 'Annual', person_id: 'p1', person_name: 'Dr Leila Haddad',
    start: '2026-10-05T00:00:00+02:00', end: '2026-10-06T00:00:00+02:00', proposed_at: '2026-10-01T10:00:00Z',
  },
  {
    id: 'r-pattern', revision: 1, source: 'pattern', type: 'weekly', stage: 'waiting',
    person_id: 'p1', person_name: 'Dr Leila Haddad',
    weekdays: [2], start_time: '13:00', end_time: '17:00', starts_on: '2026-10-01', ends_on: null,
  },
  {
    id: 'r-absence', revision: 1, source: 'request', type: 'other', kind: 'absence_report', stage: 'waiting',
    absence_progress: 'waiting_for_approval', person_id: 'p2', person_name: 'Dr Keiko Cooper',
    start: '2026-10-07T08:00:00+02:00', end: '2026-10-07T16:00:00+02:00', proposed_at: '2026-10-01T10:15:00Z',
  },
  {
    id: 'r-swap', revision: 1, source: 'swap', type: 'swap', kind: 'exchange', stage: 'reply',
    effective_status: 'offered', proposer_person_id: 'p1', proposer_name: 'Dr Leila Haddad',
    recipient_person_id: 'p2', recipient_name: 'Dr Keiko Cooper',
    offered_assignment: { type: 'Day', start: '2026-10-08T08:00:00+02:00', end: '2026-10-08T16:00:00+02:00' },
  },
];

let currentItems = [];
globalThis.fetch = async url => {
  const u = String(url);
  const body = u.includes('/api/requests/all')
    ? { items: currentItems, total: currentItems.length, limit: 100, offset: 0, has_more: false,
        counts: { to_decide: 0, stages: { waiting: currentItems.length } }, wishes: null }
    : u.includes('/api/table-views') ? { views: [], defaults: {} }
    : u.includes('overtime') ? { eligible: false }
    : u.includes('swaps/options') ? { assignments: [], colleagues: [] }
    : { balances: [] };
  return {
    ok: true, status: 200,
    headers: new Headers({ 'content-type': 'application/json' }),
    json: async () => body,
    text: async () => JSON.stringify(body),
  };
};

const readCards = main => Object.fromEntries(
  main.querySelectorAll('.dt-card').map(card => {
    const props = {};
    const dl = card.querySelector('.dt-card-props');
    if (dl) {
      for (let i = 0; i < dl.children.length; i += 2) {
        props[dl.children[i].textContent.trim()] = dl.children[i + 1].textContent.trim();
      }
    }
    return [card.dataset.row || card.attrs['data-row'], {
      title: card.querySelector('.dt-card-title')?.textContent.trim() || '',
      props,
      personLinks: card.querySelectorAll('.person-link').map(b => b.textContent.trim()),
    }];
  })
);

const mountPhone = async (roles, initialItems, refreshedItems) => {
  tv.clearTableViews();
  setPhoneMode(true);
  tv.openTableState('requests', { filters: {}, group: '', layout: 'cards' });
  currentItems = initialItems;
  document.body.replaceChildren();
  const main = dom.el('main', { id: 'main' });
  document.body.append(main);
  const c = {
    ...ctx,
    me: { roles, person_id: null, identity_id: 'id-viewer', staff_swap_access: false, organisation: { timezone: 'Etc/GMT-2', week_start: 0 } },
    permits: (...ks) => ks.some(k => dom.hasAccess(roles, k)),
    catalogues: { people, leave_types: [], duty_types: [], assignment_types: [], locations: [], categories: [], tags: [] },
    refresh: async () => {},
    navigate: () => {},
  };
  await req.requestsPage(c, main, { query: new URLSearchParams(''), setQuery: () => {}, showDay: () => {} });
  if (refreshedItems) {
    currentItems = refreshedItems;
    await req.refreshRequests();
  }
  return readCards(main);
};

const auditorEmptyThenRefresh = await mountPhone(['auditor'], [], factItems);
const leadPhone = await mountPhone(['programme_lead'], factItems, null);
const coordinatorPhone = await mountPhone(['coordinator'], mixedItems, null);
const approverPhone = await mountPhone(['approver'], mixedItems, null);
console.log(JSON.stringify({ auditorEmptyThenRefresh, leadPhone, coordinatorPhone, approverPhone }));
""".replace('value: None', 'value: null'))

    for role_key in ('auditorEmptyThenRefresh', 'leadPhone', 'coordinatorPhone', 'approverPhone'):
        cards = got[role_key]
        person_fact = cards['f-person']
        assert person_fact['props']['Person'] == 'Dr L. Haddad', (role_key, person_fact)
        assert 'Dr L. Haddad' in person_fact['personLinks'], (role_key, person_fact)
        assert 'proposed by Dr K. Cooper' in person_fact['props']['Details'], (role_key, person_fact)
        assert 'Dr K. Cooper' in person_fact['personLinks'], (role_key, person_fact)

        cal_fact = cards['f-calendar']
        assert cal_fact['props']['Calendar'] == 'Fictional academic block', (role_key, cal_fact)
        assert 'Person' not in cal_fact['props'], (role_key, cal_fact)
        assert 'proposed by Dr K. Cooper' in cal_fact['props']['Details'], (role_key, cal_fact)

    for role_key in ('coordinatorPhone', 'approverPhone'):
        cards = got[role_key]
        assert cards['r-leave']['props']['Person'] == 'Dr L. Haddad'
        assert cards['r-pattern']['props']['Person'] == 'Dr L. Haddad'
        assert cards['r-absence']['props']['Person'] == 'Dr K. Cooper'
        assert cards['r-swap']['props']['People'] == 'Dr L. Haddad · Dr K. Cooper'


def test_desktop_side_panel_and_helpers_render_display_names_and_calendar_subject(client_modules):
    got = run(client_modules, r"""
const dom = await import(DOM_URL);
const tv = await mod('table_view.js');
const pl = await mod('person_label.js');
const req = await mod('requests.js');

const people = [
  { id: 'p1', revision: 1, display_name: 'Dr Leila Haddad' },
  { id: 'p2', revision: 1, display_name: 'Dr Keiko Cooper' },
];
pl.useNames({
  rows: kind => kind === 'people' ? people : [],
  person: id => people.find(p => p.id === id),
  label: () => ({ parts: ['short'] }),
});

const calendarFact = {
  id: 'f-cal', revision: 1, source: 'scheduling_fact', type: 'other', kind: 'protected_time',
  title: 'Calendar protection', catalogue_id: 'protected_time', stage: 'waiting', status: 'proposed',
  person_id: null, person_name: null,
  calendar_entry_id: 'ce1', calendar_entry_name: 'Fictional academic block',
  proposed_by: 'id-p2', proposer_name: 'raw_login_handle', proposer_person_id: 'p2',
  proposed_at: '2026-10-01T09:00:00Z', starts_on: '2026-10-04', ends_on: '2026-10-11',
  weekdays: [1], start_time: '09:00', end_time: '11:00',
  numbers: { apply: { value: null, level: 'mandatory' } }, can_decide: false,
};
const personFactNoProposer = {
  id: 'f-no-proposer', revision: 1, source: 'scheduling_fact', type: 'other', kind: 'workload',
  title: 'Personal workload', catalogue_id: 'workload_limit', stage: 'waiting', status: 'proposed',
  person_id: 'p1', person_name: 'Dr Leila Haddad',
  calendar_entry_id: null, calendar_entry_name: null,
  proposed_by: 'id-unknown', proposer_name: '', proposer_person_id: null,
  proposed_at: '2026-10-01T09:00:00Z', starts_on: null, ends_on: null,
  weekdays: [], numbers: { max: { value: 3, level: 'mandatory' } }, measure: 'duties',
  period: { kind: 'calendar_week' }, can_decide: false,
};

const detailPayload = {
  item: calendarFact,
  history: [
    { action: 'created', at: '2026-10-01T09:00:00Z', actor: 'raw_login_handle', actor_person_id: 'p2', reason: '' },
  ],
};

globalThis.fetch = async url => {
  const u = String(url);
  const body = u.includes('/api/requests/all?id=f-cal')
    ? detailPayload
    : u.includes('/api/requests/all')
      ? { items: [calendarFact, personFactNoProposer], total: 2, limit: 100, offset: 0, has_more: false,
          counts: { to_decide: 0, stages: { waiting: 2 } }, wishes: null }
      : u.includes('/api/table-views') ? { views: [], defaults: {} }
      : { balances: [] };
  return {
    ok: true, status: 200,
    headers: new Headers({ 'content-type': 'application/json' }),
    json: async () => body,
    text: async () => JSON.stringify(body),
  };
};

tv.clearTableViews();
setPhoneMode(false);
tv.openTableState('requests', { filters: {}, group: '', layout: 'table' });
document.body.replaceChildren();
const main = dom.el('main', { id: 'main' });
document.body.append(main);
const c = {
  ...ctx,
  me: { roles: ['auditor'], person_id: null, identity_id: 'id-auditor', staff_swap_access: false, organisation: { timezone: 'Etc/GMT-2', week_start: 0 } },
  permits: (...ks) => ks.some(k => dom.hasAccess(['auditor'], k)),
  catalogues: { people, leave_types: [], duty_types: [], assignment_types: [], locations: [], categories: [], tags: [] },
  refresh: async () => {},
  navigate: () => {},
};
await req.requestsPage(c, main, { query: new URLSearchParams('open=f-cal'), setQuery: () => {}, showDay: () => {} });
// Allow the detail fetch in fillPanel to settle.
await new Promise(r => setTimeout(r, 10));

const rowsById = Object.fromEntries(
  main.querySelectorAll('tbody tr').filter(tr => tr.attrs['data-row']).map(tr => {
    const cols = {};
    for (const td of tr.querySelectorAll('td')) {
      if (td.attrs['data-col']) cols[td.attrs['data-col']] = td.textContent.trim();
    }
    return [tr.attrs['data-row'], cols];
  })
);
const panelDl = document.body.querySelector('.request-facts');
const panelFacts = {};
if (panelDl) {
  for (let i = 0; i < panelDl.children.length; i += 2) {
    panelFacts[panelDl.children[i].textContent.trim()] = panelDl.children[i + 1].textContent.trim();
  }
}
const historyText = document.body.querySelector('.request-history')?.textContent.trim() || '';
const swapTitle = req.requestTitle({
  source: 'swap', kind: 'exchange',
  proposer_person_id: 'p1', proposer_name: 'raw_p1_login',
  recipient_person_id: 'p2', recipient_name: 'raw_p2_login',
});
const swapStage = req.requestStageWord({
  source: 'swap', stage: 'reply', effective_status: 'offered',
  proposer_person_id: 'p1', proposer_name: 'raw_p1_login',
  recipient_person_id: 'p2', recipient_name: 'raw_p2_login',
}, c);

console.log(JSON.stringify({
  rowsById,
  panelFacts,
  historyText,
  swapTitle,
  swapStage,
  calSubjectLabel: req.requestSubjectLabel(calendarFact),
  personSubjectLabel: req.requestSubjectLabel(personFactNoProposer),
}));
""")

    assert got['rowsById']['f-cal']['person'] == 'Fictional academic block'
    assert 'Dr K. Cooper' in got['rowsById']['f-cal']['detail']
    assert 'raw_login_handle' not in got['rowsById']['f-cal']['detail']

    assert got['rowsById']['f-no-proposer']['person'] == 'Dr L. Haddad'
    assert 'proposed by' not in got['rowsById']['f-no-proposer']['detail']

    assert got['panelFacts']['Calendar'] == 'Fictional academic block'
    assert 'Person' not in got['panelFacts']
    assert 'Dr Keiko Cooper' in got['panelFacts']['Details']
    assert 'raw_login_handle' not in got['panelFacts']['Details']
    assert 'Dr Keiko Cooper' in got['historyText']
    assert 'raw_login_handle' not in got['historyText']

    assert got['swapTitle'] == 'Dr Leila Haddad and Dr Keiko Cooper'
    assert got['swapStage'] == 'Waiting for Dr Keiko Cooper'
    assert got['calSubjectLabel'] == 'Calendar'
    assert got['personSubjectLabel'] == 'Person'


def test_request_panel_preserves_focused_person_link_across_detail_redraw(client_modules):
    got = run(client_modules, r"""
const dom = await import(DOM_URL);
const tv = await mod('table_view.js');
const sp = await mod('side_panel.js');
const pl = await mod('person_label.js');
const req = await mod('requests.js');

// Mirror real browser behaviour: detaching document.activeElement drops focus to document.body,
// and FOCUS_CONTROLS matches buttons/links/form inputs cleanly in the Node shim.
const syncBlur = () => {
  if (document.activeElement && document.activeElement !== document.body && !document.activeElement.isConnected) {
    document.activeElement = document.body;
  }
};
const _rc = N.prototype.replaceChildren;
N.prototype.replaceChildren = function (...items) { _rc.call(this, ...items); syncBlur(); };
const _rw = N.prototype.replaceWith;
N.prototype.replaceWith = function (...items) { _rw.call(this, ...items); syncBlur(); };
const _m = N.prototype.matches;
N.prototype.matches = function (sel) {
  if (sel === dom.FOCUS_CONTROLS) {
    return ['BUTTON', 'SELECT', 'TEXTAREA'].includes(this.tagName)
      || (this.tagName === 'A' && 'href' in this.attrs)
      || (this.tagName === 'INPUT' && this.attrs.type !== 'hidden');
  }
  return _m.call(this, sel);
};

const people = [
  { id: 'p1', revision: 1, display_name: 'Dr Leila Haddad' },
  { id: 'p2', revision: 1, display_name: 'Dr Keiko Cooper' },
];
pl.useNames({
  rows: kind => kind === 'people' ? people : [],
  person: id => people.find(p => p.id === id),
  label: () => ({ parts: ['full'] }),
});

const swapRow = {
  id: 'sw-1', revision: 1, source: 'swap', type: 'swap', kind: 'give',
  stage: 'reply', status: 'offered', effective_status: 'offered',
  proposer_person_id: 'p1', proposer_name: 'Dr Leila Haddad',
  recipient_person_id: 'p2', recipient_name: 'Dr Keiko Cooper',
  offered_assignment: { id: 'a1', type: 'Night', start: '2026-10-08T19:00:00Z', end: '2026-10-09T07:00:00Z' },
  counteroffered_assignment: null, reason: 'Family commitment', can_decide: false,
};

let detailResolvers = [];
globalThis.fetch = url => {
  const u = String(url);
  if (u.includes('/api/requests/all?id=sw-1')) {
    return new Promise(resolve => detailResolvers.push(payload => resolve({
      ok: true, status: 200,
      headers: new Headers({ 'content-type': 'application/json' }),
      json: async () => payload,
      text: async () => JSON.stringify(payload),
    })));
  }
  const body = u.includes('/api/requests/all')
    ? { items: [swapRow], total: 1, limit: 100, offset: 0, has_more: false,
        counts: { to_decide: 0, stages: { reply: 1 } }, wishes: null }
    : u.includes('/api/table-views') ? { views: [], defaults: {} }
    : { balances: [] };
  return Promise.resolve({
    ok: true, status: 200,
    headers: new Headers({ 'content-type': 'application/json' }),
    json: async () => body,
    text: async () => JSON.stringify(body),
  });
};

const runScenario = async (detailItem) => {
  sp.closeDock();
  detailResolvers = [];
  const navigated = [];
  tv.clearTableViews();
  setPhoneMode(false);
  tv.openTableState('requests', { filters: {}, group: '', layout: 'table' });
  document.body.replaceChildren();
  const main = dom.el('main', { id: 'main' });
  document.body.append(main);
  const c = {
    ...ctx,
    me: { roles: ['coordinator'], person_id: null, identity_id: 'id-coord', staff_swap_access: false, organisation: { timezone: 'Etc/GMT-2', week_start: 0 } },
    permits: (...ks) => ks.some(k => dom.hasAccess(['coordinator'], k)),
    catalogues: { people, leave_types: [], duty_types: [], assignment_types: [], locations: [], categories: [], tags: [] },
    refresh: async () => {},
    navigate: path => navigated.push(path),
  };
  await req.requestsPage(c, main, { query: new URLSearchParams('open=sw-1'), setQuery: () => {}, showDay: () => {} });
  await settle();

  const panel = document.body.querySelector('.request-panel');
  const tableDuplicate = main.querySelectorAll('button').filter(b => b.textContent.trim() === 'Dr Keiko Cooper');
  const targetBefore = panel.querySelector('.request-facts').querySelectorAll('button').find(b => b.textContent.trim() === 'Dr Keiko Cooper');
  const keyBefore = targetBefore.getAttribute('data-focus-key');
  targetBefore.focus();

  detailResolvers[0]({
    item: detailItem,
    history: [
      { action: 'swap.offered', at: '2026-10-01T09:00:00Z', actor: 'Dr Leila Haddad', actor_person_id: 'p1', reason: '' },
      { action: 'swap.accept', at: '2026-10-01T10:00:00Z', actor: 'Dr Keiko Cooper', actor_person_id: 'p2', reason: '' },
    ],
  });
  await settle();

  const active = document.activeElement;
  active.click();
  return {
    tableDuplicateCount: tableDuplicate.length,
    historyLoaded: !!panel.querySelector('.request-history') && !panel.querySelector('.request-history-wait'),
    sameNode: active === targetBefore,
    inFacts: !!panel.querySelector('.request-facts')?.contains(active),
    connected: !!active?.isConnected,
    activeName: active?.textContent?.trim() || '',
    keyPreserved: !!keyBefore && active?.getAttribute('data-focus-key') === keyBefore,
    navigated,
  };
};

const unchanged = await runScenario({ ...swapRow });
const updated = await runScenario({ ...swapRow, revision: 2, reason: 'Updated family commitment' });
sp.closeDock();
console.log(JSON.stringify({ unchanged, updated, failures }));
process.exit(0);
""")

    assert got['failures'] == [], got
    for label, res in [('unchanged', got['unchanged']), ('updated', got['updated'])]:
        assert res['tableDuplicateCount'] >= 1, (label, res)
        assert res['historyLoaded'], (label, res)
        assert res['inFacts'] and res['connected'], (label, res)
        assert res['activeName'] == 'Dr Keiko Cooper', (label, res)
        assert res['keyPreserved'], (label, res)
        assert res['navigated'] == ['people?open=p2'], (label, res)
    assert got['unchanged']['sameNode'] is True, got['unchanged']
    assert got['updated']['sameNode'] is False, got['updated']
