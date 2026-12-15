"""Grouped Requests collection behaviour and request type display from the compiled client in Node.

Verifies:
1. Grouping Requests by Status hides the repeated Status column/pills in both Table and Cards layouts,
   while ungrouped views and views grouped by other fields keep Status pills visible.
2. When a grouped table contains a mix of plain rows and richer status cells (swaps, self-approved
   decisions, finding-cover absence reports), the Status column remains for the richer rows while
   plain rows still omit the repeated group pill.
3. Grouping by Person suppresses repeated single-person cells while preserving multi-party swap cells;
   grouping by Type keeps the primary first column visible; inline-editable columns stay visible.
4. Named request types in the "Other request" bucket (Meeting, Clinic change, Administrative,
   Available for overtime, Rotation change, Can’t make it, and recorded other commitments) show their
   type once without repeating "Other request" underneath, while generic untyped "other" requests
   display "Other request" once and meaningful sub-labels (Person fact, Calendar fact, Unavailable,
   Wish, Swap, Does not block duties) remain intact.
"""
from tests.test_client_empty_state_actions import run


def test_grouped_requests_hides_redundant_status_pills_in_table_and_cards(client_modules):
    got = run(client_modules, r"""
const dom = await import(DOM_URL);
const tv = await mod('table_view.js');
const req = await mod('requests.js');

const items = [
  {
    id: 'r1', revision: 1, source: 'request', type: 'other', kind: 'meeting', stage: 'waiting', can_decide: true,
    person_id: 'p1', person_name: 'Staff 01(test)',
    start: '2026-10-04T09:00:00+02:00', end: '2026-10-04T10:00:00+02:00', proposed_at: '2026-10-01T09:00:00Z',
  },
  {
    id: 'r2', revision: 1, source: 'request', type: 'leave', kind: 'leave', stage: 'waiting', can_decide: true,
    leave_type_name: 'Annual', person_id: 'p2', person_name: 'Staff 02(test)',
    start: '2026-10-05T00:00:00+02:00', end: '2026-10-06T00:00:00+02:00', proposed_at: '2026-10-01T10:00:00Z',
  },
  {
    id: 'r3', revision: 1, source: 'request', type: 'leave', kind: 'leave', stage: 'approved',
    leave_type_name: 'Annual', person_id: 'p1', person_name: 'Staff 01(test)',
    start: '2026-10-10T00:00:00+02:00', end: '2026-10-11T00:00:00+02:00', proposed_at: '2026-10-01T11:00:00Z',
  },
];
const pagePayload = {
  items, total: items.length, limit: 100, offset: 0, has_more: false,
  counts: { to_decide: 2, stages: { waiting: 2, approved: 1 } }, wishes: null,
};
globalThis.fetch = async url => {
  const u = String(url);
  const body = u.includes('/api/requests/all') ? pagePayload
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
  me: { roles, person_id, identity_id: 'id-1', staff_swap_access: false, organisation: { timezone: 'Etc/GMT-2', week_start: 0 } },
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

const mount = async (roles, person_id, phone, groupOverride) => {
  tv.clearTableViews();
  setPhoneMode(phone);
  if (groupOverride !== undefined) {
    tv.openTableState('requests', { filters: {}, group: groupOverride, layout: phone ? 'cards' : 'table' });
  }
  document.body.replaceChildren();
  const main = dom.el('main', { id: 'main' });
  document.body.append(main);
  await req.requestsPage(makeCtx(roles, person_id), main, {
    query: new URLSearchParams(''),
    setQuery: () => {},
    showDay: () => {},
  });
  const headers = main.querySelectorAll('thead th').map(th => th.attrs['data-col'] || '').filter(Boolean);
  const groups = main.querySelectorAll('.dt-group-toggle').map(g => g.attrs['data-group']);
  const statusCells = main.querySelectorAll('tbody tr td').filter(td => td.attrs['data-col'] === 'status');
  const personCells = main.querySelectorAll('tbody tr td').filter(td => td.attrs['data-col'] === 'person');
  const rowBadges = main.querySelectorAll('tbody tr .badge').map(b => b.textContent.trim());
  const cardPropLabels = main.querySelectorAll('.dt-card-props dt').map(dt => dt.textContent.trim());
  const cardBadges = main.querySelectorAll('.dt-card .badge').map(b => b.textContent.trim());
  const meetingRow = main.querySelectorAll('tbody tr').find(tr => tr.attrs['data-row'] === 'r1');
  const meetingSmall = meetingRow ? meetingRow.querySelectorAll('.request-title small').map(s => s.textContent.trim()) : [];
  const meetingTypeText = meetingRow ? (meetingRow.querySelector('.request-title')?.textContent.trim() || '') : '';
  return { headers, groups, statusCellCount: statusCells.length, personCellCount: personCells.length, rowBadges, cardPropLabels, cardBadges, meetingSmall, meetingTypeText };
};

const groupedStatusDesktop = await mount(['coordinator'], 'p-coord', false, 'status');
const groupedStatusCards = await mount(['coordinator'], 'p-coord', true, 'status');
const ungroupedDesktop = await mount(['coordinator'], 'p-coord', false, '');
const ungroupedCards = await mount(['coordinator'], 'p-coord', true, '');
const groupedTypeDesktop = await mount(['coordinator'], 'p-coord', false, 'type');
const groupedPersonDesktop = await mount(['coordinator'], 'p-coord', false, 'person');

console.log(JSON.stringify({
  groupedStatusDesktop,
  groupedStatusCards,
  ungroupedDesktop,
  ungroupedCards,
  groupedTypeDesktop,
  groupedPersonDesktop,
}));
""")

    # Grouped by Status (desktop table): Status column and repeated pills are completely omitted.
    g_table = got['groupedStatusDesktop']
    assert g_table['groups'] == ['Waiting for approval', 'Approved']
    assert 'status' not in g_table['headers']
    assert g_table['statusCellCount'] == 0
    assert g_table['rowBadges'] == []
    # Meeting row shows "Meeting" once without repeating "Other request" underneath.
    assert g_table['meetingSmall'] == []
    assert g_table['meetingTypeText'] == 'Meeting'

    # Grouped by Status (cards / phone): cards omit the redundant Status property and pill.
    g_cards = got['groupedStatusCards']
    assert g_cards['groups'] == ['Waiting for approval', 'Approved']
    assert 'Status' not in g_cards['cardPropLabels']
    assert g_cards['cardBadges'] == []

    # Ungrouped (desktop and cards): Status column and pills render normally.
    u_table = got['ungroupedDesktop']
    assert 'status' in u_table['headers']
    assert u_table['statusCellCount'] == 3
    assert u_table['rowBadges'] == ['Waiting for approval', 'Waiting for approval', 'Approved']

    u_cards = got['ungroupedCards']
    assert u_cards['cardPropLabels'].count('Status') == 3
    assert u_cards['cardBadges'] == ['Waiting for approval', 'Waiting for approval', 'Approved']

    # Grouped by Type: primary first column ("type") and Status column both stay visible (Leave group before Other request).
    g_type = got['groupedTypeDesktop']
    assert g_type['groups'] == ['Leave', 'Other request']
    assert g_type['headers'][0] == 'type'
    assert 'status' in g_type['headers']
    assert g_type['rowBadges'] == ['Waiting for approval', 'Approved', 'Waiting for approval']

    # Grouped by Person: redundant single-person column is hidden while Status pills remain.
    g_person = got['groupedPersonDesktop']
    assert 'person' not in g_person['headers']
    assert g_person['personCellCount'] == 0
    assert 'status' in g_person['headers']
    assert g_person['rowBadges'] == ['Waiting for approval', 'Approved', 'Waiting for approval']


def test_grouped_requests_mixed_rows_keep_rich_status_cells_and_omit_redundant_ones(client_modules):
    got = run(client_modules, r"""
const dom = await import(DOM_URL);
const tv = await mod('table_view.js');
const req = await mod('requests.js');

const items = [
  {
    id: 'plain-wait', revision: 1, source: 'request', type: 'other', kind: 'meeting', stage: 'waiting', can_decide: true,
    person_id: 'p1', person_name: 'Staff 01(test)',
    start: '2026-10-04T09:00:00+02:00', end: '2026-10-04T10:00:00+02:00',
  },
  {
    id: 'swap-reply', revision: 1, source: 'swap', type: 'swap', kind: 'exchange', stage: 'reply',
    effective_status: 'offered', proposer_person_id: 'p1', proposer_name: 'Staff 01(test)',
    recipient_person_id: 'p2', recipient_name: 'Staff 02(test)',
    offered_assignment: { type: 'Day', start: '2026-10-05T08:00:00+02:00', end: '2026-10-05T16:00:00+02:00' },
  },
  {
    id: 'self-approved', revision: 1, source: 'request', type: 'leave', kind: 'leave', stage: 'approved',
    self_approved: true, person_id: 'p1', person_name: 'Staff 01(test)',
    start: '2026-10-06T00:00:00+02:00', end: '2026-10-07T00:00:00+02:00',
  },
  {
    id: 'finding-cover', revision: 1, source: 'request', type: 'other', kind: 'absence_report', stage: 'approved',
    absence_progress: 'finding_cover', person_id: 'p2', person_name: 'Staff 02(test)',
    start: '2026-10-08T08:00:00+02:00', end: '2026-10-08T16:00:00+02:00',
  },
];
const pagePayload = {
  items, total: items.length, limit: 100, offset: 0, has_more: false,
  counts: { to_decide: 1, stages: { waiting: 1, reply: 1, approved: 2 } }, wishes: null,
};
globalThis.fetch = async url => {
  const u = String(url);
  const body = u.includes('/api/requests/all') ? pagePayload
    : u.includes('/api/table-views') ? { views: [], defaults: {} }
    : u.includes('overtime') ? { eligible: false }
    : { balances: [] };
  return {
    ok: true, status: 200,
    headers: new Headers({ 'content-type': 'application/json' }),
    json: async () => body,
    text: async () => JSON.stringify(body),
  };
};

const reviewerCtx = {
  ...ctx,
  me: { roles: ['coordinator', 'approver'], person_id: 'p-coord', identity_id: 'id-coord', staff_swap_access: false, organisation: { timezone: 'Etc/GMT-2', week_start: 0 } },
  permits: (...ks) => ks.some(k => dom.hasAccess(['coordinator', 'approver'], k)),
  catalogues: {
    people: [
      { id: 'p1', display_name: 'Staff 01(test)' },
      { id: 'p2', display_name: 'Staff 02(test)' },
    ],
    leave_types: [], duty_types: [], assignment_types: [], locations: [], categories: [], tags: [],
  },
  refresh: async () => {},
  navigate: () => {},
};

const readByRow = (main, col) => Object.fromEntries(
  main.querySelectorAll('tbody tr').filter(tr => tr.attrs['data-row']).map(tr => {
    const cell = tr.querySelectorAll('td').find(td => td.attrs['data-col'] === col);
    return [tr.attrs['data-row'], {
      text: cell ? cell.textContent.trim() : null,
      badges: cell ? cell.querySelectorAll('.badge').map(b => b.textContent.trim()) : [],
    }];
  })
);

tv.clearTableViews();
setPhoneMode(false);
tv.openTableState('requests', { filters: {}, group: 'status', layout: 'table' });
document.body.replaceChildren();
const mainStatus = dom.el('main', { id: 'main' });
document.body.append(mainStatus);
await req.requestsPage(reviewerCtx, mainStatus, { query: new URLSearchParams(''), setQuery: () => {}, showDay: () => {} });
const mixedByStatus = readByRow(mainStatus, 'status');

// Grouping mixed rows by Person keeps the Person column for the two-party swap while omitting redundant single names.
tv.clearTableViews();
tv.openTableState('requests', { filters: {}, group: 'person', layout: 'table' });
document.body.replaceChildren();
const mainPerson = dom.el('main', { id: 'main' });
document.body.append(mainPerson);
await req.requestsPage(reviewerCtx, mainPerson, { query: new URLSearchParams(''), setQuery: () => {}, showDay: () => {} });
const mixedByPerson = readByRow(mainPerson, 'person');

// Inline-editable columns are never suppressed when grouped, so inline toggles stay accessible.
tv.clearTableViews();
const editableRows = [
  { id: 'e1', name: 'Item 1', active: true },
  { id: 'e2', name: 'Item 2', active: false },
];
const editableTable = tv.dataTable({
  id: 'test-editable-grouped',
  noun: ['item', 'items'],
  rows: editableRows,
  rowId: r => r.id,
  defaults: { group: 'status' },
  columns: [
    { key: 'name', label: 'Name', text: r => r.name, cell: r => r.name },
    {
      key: 'status', label: 'Status',
      facet: r => r.active ? 'Active' : 'Inactive',
      cell: r => dom.statusBadge(r.active ? 'active' : 'inactive', r.active ? 'Active' : 'Inactive'),
      edit: { kind: 'toggle', value: r => r.active, save: async () => {} },
    },
  ],
});
const editableHeaders = editableTable.root.querySelectorAll('thead th').map(th => th.attrs['data-col'] || '').filter(Boolean);
const editableBadges = editableTable.root.querySelectorAll('tbody tr .badge').map(b => b.textContent.trim());

console.log(JSON.stringify({ mixedByStatus, mixedByPerson, editableHeaders, editableBadges }));
""")

    by_status = got['mixedByStatus']
    # Plain row under "Waiting for approval" suppresses its redundant status pill completely.
    assert by_status['plain-wait'] == {'text': '', 'badges': []}
    # Richer status rows retain their extra detail/badges.
    assert by_status['swap-reply']['badges'] == ['Waiting for Staff 02(test)']
    assert 'Offer a duty in return' in by_status['swap-reply']['text']
    assert by_status['self-approved']['badges'] == ['Approved', 'Self-approved']
    assert by_status['finding-cover']['badges'] == ['Finding cover']

    by_person = got['mixedByPerson']
    assert by_person['plain-wait']['text'] == ''
    assert by_person['self-approved']['text'] == ''
    assert by_person['finding-cover']['text'] == ''
    assert 'Staff 01(test)' in by_person['swap-reply']['text']
    assert 'Staff 02(test)' in by_person['swap-reply']['text']

    # Inline-editable grouped column remains visible.
    assert 'status' in got['editableHeaders']
    assert got['editableBadges'] == ['Active', 'Inactive']


def test_request_type_cell_shows_named_other_kinds_once_without_other_request_sublabel(client_modules):
    got = run(client_modules, r"""
const req = await mod('requests.js');

const cases = {
  meeting: { source: 'request', type: 'other', kind: 'meeting' },
  clinicChange: { source: 'request', type: 'other', kind: 'clinic_change' },
  administrative: { source: 'request', type: 'other', kind: 'administrative' },
  overtime: { source: 'request', type: 'other', kind: 'overtime_availability' },
  rotationChange: { source: 'request', type: 'other', kind: 'rotation_change' },
  absenceReport: { source: 'request', type: 'other', kind: 'absence_report' },
  untypedOtherEmpty: { source: 'request', type: 'other', kind: '' },
  untypedOtherGeneric: { source: 'request', type: 'other', kind: 'other' },
  recordedCommitment: { source: 'availability', type: 'other', kind: 'external_commitment' },
  recordedNonBlocking: { source: 'availability', type: 'other', kind: 'protected_time', counts_as_unavailable: false },
  leaveNamed: { source: 'request', type: 'leave', kind: 'leave', leave_type_id: 'lt-annual', leave_type_name: 'Annual' },
  leaveNonBlocking: { source: 'request', type: 'leave', kind: 'leave', leave_type_id: 'lt-study', leave_type_name: 'Study', counts_as_unavailable: false },
  leaveGeneric: { source: 'request', type: 'leave', kind: 'leave' },
  personFact: { source: 'scheduling_fact', type: 'other', kind: 'workload', title: 'Personal workload', person_id: 'p1' },
  calendarFact: { source: 'scheduling_fact', type: 'other', kind: 'protected_time', title: 'Calendar protection', person_id: null, calendar_entry_name: 'Fictional academic block' },
  weeklyPattern: { source: 'pattern', type: 'weekly' },
  wish: { source: 'wish', type: 'wish', kind: 'prefer_off' },
  swap: { source: 'swap', type: 'swap', kind: 'exchange', proposer_person_id: 'p1', proposer_name: 'Staff 01(test)', recipient_person_id: 'p2', recipient_name: 'Staff 02(test)' },
};

const out = {};
for (const [key, row] of Object.entries(cases)) {
  const node = req.requestTypeCell(row);
  out[key] = {
    title: node.querySelector('.request-title strong')?.textContent || '',
    srOnly: node.querySelector('.request-title .sr-only')?.textContent || '',
    sub: node.querySelector('.request-title small')?.textContent || '',
    fullText: node.textContent.trim(),
  };
}
console.log(JSON.stringify(out));
""")

    # Named "other"-bucket request kinds show their own label once, never repeating "Other request".
    for key, expected_title in (
        ('meeting', 'Meeting'),
        ('clinicChange', 'Clinic change'),
        ('administrative', 'Administrative'),
        ('overtime', 'Available for overtime'),
        ('rotationChange', 'Rotation change'),
        ('absenceReport', 'Can’t make it'),
        ('recordedCommitment', 'External commitment'),
    ):
        assert got[key]['title'] == expected_title, (key, got[key])
        assert got[key]['sub'] == '', (key, got[key])
        assert 'Other request' not in got[key]['fullText'], (key, got[key])

    # Generic untyped "other" requests fall back to "Other request" once with no duplicate sub-label.
    for key in ('untypedOtherEmpty', 'untypedOtherGeneric'):
        assert got[key]['title'] == 'Other request', (key, got[key])
        assert got[key]['sub'] == '', (key, got[key])
        assert got[key]['fullText'] == 'Other request', (key, got[key])

    # Non-blocking flag still shows without repeating "Other request".
    assert got['recordedNonBlocking']['title'] == 'Protected time'
    assert got['recordedNonBlocking']['sub'] == 'Does not block duties'
    assert 'Other request' not in got['recordedNonBlocking']['fullText']

    # Leave preserves LIVE-05 (sr-only "Leave" for named leave types, no sub-label unless non-blocking).
    assert got['leaveNamed'] == {'title': 'Annual', 'srOnly': ' Leave', 'sub': '', 'fullText': 'Annual Leave'}
    assert got['leaveNonBlocking']['title'] == 'Study'
    assert got['leaveNonBlocking']['sub'] == 'Does not block duties'
    assert got['leaveGeneric'] == {'title': 'Leave', 'srOnly': '', 'sub': '', 'fullText': 'Leave'}

    # Meaningful sub-labels stay intact for facts, patterns, wishes, and swaps.
    assert got['personFact']['title'] == 'Personal workload'
    assert got['personFact']['sub'] == 'Person fact'
    assert got['calendarFact']['title'] == 'Calendar protection'
    assert got['calendarFact']['sub'] == 'Calendar fact · Fictional academic block'
    assert got['weeklyPattern']['title'] == 'Every week'
    assert got['weeklyPattern']['sub'] == 'Unavailable'
    assert got['wish']['title'] == 'Day off'
    assert got['wish']['sub'] == 'Wish'
    assert got['swap']['title'] == 'Staff 01(test) and Staff 02(test)'
    assert got['swap']['sub'] == 'Swap'
