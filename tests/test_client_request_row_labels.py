"""Request row and card accessible names (WCAG 2.5.3 Label in Name) from the compiled client in Node.

Verifies that the single-source request summary and action-label helpers produce distinct,
contextual accessible names naming each person's display name (never raw login handles) and
formatted date or date range across single-day, multi-day, timed, pattern, swap, and
scheduling-fact requests, while keeping visible button text concise.
"""
import json
import subprocess

from .test_client_staff_states import SHIM

DOM_SHIM = SHIM + """
class FakeNode {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.attrs = {};
    this.children = [];
    this.dataset = {};
    this.classList = { add() {}, remove() {}, toggle() {}, contains: () => false };
    this.style = {};
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  hasAttribute(k) { return k in this.attrs; }
  removeAttribute(k) { delete this.attrs[k]; }
  addEventListener() {}
  append(...kids) { this.children.push(...kids); }
  replaceChildren(...kids) { this.children = [...kids]; }
  get textContent() {
    return this.children.map(c => (c && typeof c === 'object' ? c.textContent : c == null ? '' : String(c))).join('');
  }
  set textContent(v) { this.children = [String(v)]; }
}
globalThis.Node = FakeNode;
globalThis.HTMLElement = FakeNode;
globalThis.document.createElement = tag => new FakeNode(tag);
globalThis.document.createElementNS = (_ns, tag) => new FakeNode(tag);
globalThis.document.createTextNode = text => ({ textContent: String(text) });
"""


def run_node(client_modules, body):
    script = (
        DOM_SHIM
        + f"const req = await import({json.dumps((client_modules / 'requests.js').as_uri())});\n"
        + f"const pl = await import({json.dumps((client_modules / 'person_label.js').as_uri())});\n"
        + body
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def test_request_summary_and_action_labels_are_distinct_and_use_display_names(client_modules):
    got = run_node(
        client_modules,
        """
        pl.useNames({
          person: id => ({
            p1: { id: 'p1', revision: 1, display_name: 'Staff 01(test)', username: 'raw_login_01', email: 's01@example.test' },
            p2: { id: 'p2', revision: 1, display_name: 'Staff 02(test)', username: 'raw_login_02', email: 's02@example.test' },
          })[id],
        });
        const zone = 'Etc/GMT-2';
        const rows = {
          singleDay: {
            id: 'r1', source: 'request', type: 'leave', kind: 'leave', stage: 'waiting',
            person_id: 'p1', person_name: 'Staff 01(test)', username: 'raw_login_01',
            start: '2026-10-20T00:00:00+02:00', end: '2026-10-21T00:00:00+02:00',
          },
          multiDay: {
            id: 'r2', source: 'request', type: 'leave', kind: 'leave', stage: 'waiting',
            person_id: 'p2', person_name: 'Staff 02(test)', username: 'raw_login_02',
            start: '2026-10-20T00:00:00+02:00', end: '2026-10-23T00:00:00+02:00',
          },
          samePersonOtherKind: {
            id: 'r3', source: 'request', type: 'other', kind: 'meeting', stage: 'waiting',
            person_id: 'p1', person_name: 'Staff 01(test)',
            start: '2026-10-20T00:00:00+02:00', end: '2026-10-21T00:00:00+02:00',
          },
          timedMeeting: {
            id: 'r4', source: 'request', type: 'other', kind: 'meeting', stage: 'waiting',
            person_id: 'p2', person_name: 'Staff 02(test)',
            start: '2026-10-04T09:00:00+02:00', end: '2026-10-04T10:00:00+02:00',
          },
          pattern: {
            id: 'r5', source: 'pattern', type: 'weekly', stage: 'waiting',
            person_id: 'p1', person_name: 'Staff 01(test)',
            starts_on: '2026-10-04', ends_on: '2026-10-11', weekdays: [1], start_time: '13:00', end_time: '17:00',
          },
          undatedFact: {
            id: 'r6', source: 'scheduling_fact', type: 'other', kind: 'workload', stage: 'waiting',
            title: 'Personal workload', person_id: 'p1', person_name: 'Staff 01(test)',
          },
          calendarFact: {
            id: 'r7', source: 'scheduling_fact', type: 'other', kind: 'protected_time', stage: 'waiting',
            title: 'Calendar protection', person_id: null, calendar_entry_name: 'Fictional academic block',
            starts_on: '2026-10-04', ends_on: '2026-10-11',
          },
          claimedSwap: {
            id: 'r8', source: 'swap', type: 'swap', kind: 'exchange', stage: 'reply',
            proposer_person_id: 'p1', proposer_name: 'Staff 01(test)',
            recipient_person_id: 'p2', recipient_name: 'Staff 02(test)',
            offered_assignment: { start: '2026-10-05T08:00:00+02:00', end: '2026-10-05T16:00:00+02:00' },
          },
          openGive: {
            id: 'r9', source: 'swap', type: 'swap', kind: 'give', stage: 'reply',
            proposer_person_id: 'p1', proposer_name: 'Staff 01(test)',
            offered_assignment: { start: '2026-10-06T08:00:00+02:00', end: '2026-10-06T16:00:00+02:00' },
          },
        };
        const out = {};
        for (const [k, row] of Object.entries(rows)) {
          out[k] = {
            summary: req.requestSummary(row, zone),
            select: req.requestActionLabel('Select', row, zone),
            approve: req.requestActionLabel('Approve', row, zone),
            decline: req.requestActionLabel('Decline', row, zone),
            changeRequest: req.requestActionLabel('Change request', row, zone),
            open: req.requestActionLabel('Open', row, zone),
          };
        }
        console.log(JSON.stringify(out));
        """,
    )

    assert got['singleDay']['summary'] == 'Staff 01(test), Leave, 20 Oct 2026 · all day'
    assert got['multiDay']['summary'] == 'Staff 02(test), Leave, 20 Oct 2026 – 22 Oct 2026 · all day'
    assert got['samePersonOtherKind']['summary'] == 'Staff 01(test), Meeting, 20 Oct 2026 · all day'
    assert got['timedMeeting']['summary'] == 'Staff 02(test), Meeting, 4 Oct 2026 · 09:00–10:00'
    assert got['pattern']['summary'] == 'Staff 01(test), Every week, From 4 Oct 2026 to 10 Oct 2026'
    assert got['undatedFact']['summary'] == 'Staff 01(test), Personal workload'
    assert got['calendarFact']['summary'] == 'Fictional academic block, Calendar protection, 4–10 Oct 2026'
    assert got['claimedSwap']['summary'] == 'Staff 01(test) and Staff 02(test), 5 Oct 2026 · 08:00–16:00'
    assert got['openGive']['summary'] == 'Staff 01(test), Open give-away, 6 Oct 2026 · 08:00–16:00'

    # All nine summaries are distinct and never expose raw login handles or emails.
    summaries = [entry['summary'] for entry in got.values()]
    assert len(set(summaries)) == len(summaries)
    for entry in got.values():
        assert entry['approve'].startswith('Approve ')
        assert entry['decline'].startswith('Decline ')
        assert entry['select'].startswith('Select ')
        assert entry['changeRequest'].startswith('Change request: ')
        assert entry['open'].startswith('Open ')
        for value in entry.values():
            assert 'raw_login' not in value and '@example.test' not in value


def test_row_buttons_carry_contextual_aria_labels_while_panel_buttons_stay_concise(client_modules):
    got = run_node(
        client_modules,
        """
        const ctx = {
          me: { identity_id: 'id-approver', person_id: 'p-approver', roles: ['approver'], organisation: { timezone: 'Etc/GMT-2' } },
          catalogues: { people: [], services: [], assignment_types: [] },
          permits: (...ks) => ks.includes('approver'),
          navigate() {},
          setWorkspace() {},
          refresh: async () => {},
        };
        const hooks = { query: new URLSearchParams(), setQuery() {}, showDay() {} };
        const first = {
          id: 'r1', revision: 1, source: 'request', type: 'other', kind: 'meeting', stage: 'waiting', can_decide: true,
          person_id: 'p1', person_name: 'Staff 01(test)',
          start: '2026-10-04T09:00:00+02:00', end: '2026-10-04T10:00:00+02:00',
        };
        const second = {
          id: 'r2', revision: 1, source: 'request', type: 'leave', kind: 'leave', stage: 'waiting', can_decide: true,
          person_id: 'p2', person_name: 'Staff 02(test)',
          start: '2026-10-20T00:00:00+02:00', end: '2026-10-23T00:00:00+02:00',
        };
        const ownReportA = {
          id: 'r3', revision: 1, source: 'request', type: 'other', kind: 'absence_report', stage: 'waiting',
          created_by: 'id-approver', person_id: 'p-approver', person_name: 'Approver 01(test)',
          start: '2026-10-07T08:00:00+02:00', end: '2026-10-07T16:00:00+02:00',
        };
        const ownReportB = {
          id: 'r4', revision: 1, source: 'request', type: 'other', kind: 'absence_report', stage: 'waiting',
          created_by: 'id-approver', person_id: 'p-approver', person_name: 'Approver 01(test)',
          start: '2026-10-08T08:00:00+02:00', end: '2026-10-08T16:00:00+02:00',
        };
        const read = buttons => buttons.map(b => ({ text: b.textContent, ariaLabel: b.getAttribute('aria-label') }));
        console.log(JSON.stringify({
          rowFirst: read(req.requestRowActions(ctx, first, hooks, true).buttons),
          rowSecond: read(req.requestRowActions(ctx, second, hooks, true).buttons),
          panelFirst: read(req.requestRowActions(ctx, first, hooks, false).buttons),
          withdrawA: read([req.withdrawReport(ownReportA, () => {}, 'Etc/GMT-2')])[0],
          withdrawB: read([req.withdrawReport(ownReportB, () => {}, 'Etc/GMT-2')])[0],
        }));
        """,
    )

    # Row buttons keep concise visible labels and distinct contextual accessible names (WCAG 2.5.3 Label in Name).
    assert got['rowFirst'] == [
        {'text': 'Approve', 'ariaLabel': 'Approve Staff 01(test), Meeting, 4 Oct 2026 · 09:00–10:00'},
        {'text': 'Decline', 'ariaLabel': 'Decline Staff 01(test), Meeting, 4 Oct 2026 · 09:00–10:00'},
    ]
    assert got['rowSecond'] == [
        {'text': 'Approve', 'ariaLabel': 'Approve Staff 02(test), Leave, 20 Oct 2026 – 22 Oct 2026 · all day'},
        {'text': 'Decline', 'ariaLabel': 'Decline Staff 02(test), Leave, 20 Oct 2026 – 22 Oct 2026 · all day'},
    ]
    # Single-request detail panel buttons keep concise names inside their scoped region landmark.
    assert got['panelFirst'] == [
        {'text': 'Approve', 'ariaLabel': None},
        {'text': 'Decline', 'ariaLabel': None},
    ]
    # Absence report Withdraw buttons carry distinct accessible names starting with "Withdraw: Can’t make it".
    assert got['withdrawA']['text'] == 'Withdraw'
    assert got['withdrawB']['text'] == 'Withdraw'
    assert got['withdrawA']['ariaLabel'].startswith('Withdraw: Can’t make it, Approver 01(test), 7 Oct 2026')
    assert got['withdrawB']['ariaLabel'].startswith('Withdraw: Can’t make it, Approver 01(test), 8 Oct 2026')
    assert got['withdrawA']['ariaLabel'] != got['withdrawB']['ariaLabel']


def test_swap_change_and_protection_row_buttons_carry_contextual_labels(client_modules):
    got = run_node(
        client_modules,
        """
        const ctx = {
          me: {
            identity_id: 'id-staff-2', person_id: 'p2', roles: ['staff', 'coordinator', 'approver'],
            staff_swap_access: true, organisation: { timezone: 'Etc/GMT-2' },
          },
          catalogues: { people: [], services: [], assignment_types: [], programme_calendar_entries: [] },
          permits: () => true,
          navigate() {},
          setWorkspace() {},
          refresh: async () => {},
        };
        const hooks = { query: new URLSearchParams(), setQuery() {}, showDay() {} };
        const ownMeeting = {
          id: 'r1', revision: 1, source: 'request', type: 'other', kind: 'meeting', stage: 'waiting',
          created_by: 'id-staff-2', person_id: 'p2', person_name: 'Staff 02(test)',
          start: '2026-10-04T09:00:00+02:00', end: '2026-10-04T10:00:00+02:00',
        };
        const giveOffer = {
          id: 's1', revision: 1, source: 'swap', type: 'swap', kind: 'give', stage: 'reply',
          effective_status: 'offered', proposer_id: 'id-staff-1', proposer_person_id: 'p1', proposer_name: 'Staff 01(test)',
          recipient_person_id: 'p2', recipient_name: 'Staff 02(test)',
          offered_assignment: { start: '2026-10-05T08:00:00+02:00', end: '2026-10-05T16:00:00+02:00' },
        };
        const protection = {
          id: 'f1', revision: 1, source: 'scheduling_fact', type: 'other', kind: 'protected_time', stage: 'approved',
          status: 'active', title: 'Calendar protection', person_id: null,
          calendar_entry_id: 'ce1', calendar_entry_name: 'Fictional academic block',
          starts_on: '2026-10-04', ends_on: '2026-10-11',
        };
        const read = buttons => buttons.map(b => ({ text: b.textContent, ariaLabel: b.getAttribute('aria-label') }));
        console.log(JSON.stringify({
          ownMeetingRow: read(req.requestRowActions(ctx, ownMeeting, hooks, true).buttons),
          ownMeetingPanel: read(req.requestRowActions(ctx, ownMeeting, hooks, false).buttons),
          giveOfferRow: read(req.requestRowActions(ctx, giveOffer, hooks, true).buttons),
          protectionRow: read(req.requestRowActions(ctx, protection, hooks, true).buttons),
          protectionPanel: read(req.requestRowActions(ctx, protection, hooks, false).buttons),
        }));
        """,
    )

    assert got['ownMeetingRow'] == [
        {'text': 'Change request', 'ariaLabel': 'Change request: Staff 02(test), Meeting, 4 Oct 2026 · 09:00–10:00'},
    ]
    assert got['ownMeetingPanel'] == [{'text': 'Change request', 'ariaLabel': None}]
    assert got['giveOfferRow'] == [
        {'text': 'Accept duty', 'ariaLabel': 'Accept duty: Staff 01(test) and Staff 02(test), 5 Oct 2026 · 08:00–16:00'},
    ]
    assert got['protectionRow'] == [
        {'text': 'Manage protection', 'ariaLabel': 'Manage protection: Fictional academic block, Calendar protection, 4–10 Oct 2026'},
    ]
    assert got['protectionPanel'] == [{'text': 'Manage protection', 'ariaLabel': None}]

