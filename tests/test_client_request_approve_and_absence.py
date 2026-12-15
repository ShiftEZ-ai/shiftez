"""Requests row primary Approve styling and unified absence-report labels from the compiled client in Node.

Verifies that:
1. Decidable Request rows (ordinary requests, absence reports, weekly availability patterns, and
   scheduling facts) style Approve as the single primary action (`button primary small`) in both
   the list row and detail panel, while Decline and all other row actions stay non-primary.
2. Every absence-report display and fallback path in `terms.ts` and `requests.ts` uses the
   contract's `ABSENCE_REPORT_LABEL` ("Can’t make it") and never falls back to "Other request",
   while keeping "Other request" for ordinary `other`-bucket requests such as meetings.
"""
import json
import subprocess

from packages.contracts.schemas import ABSENCE_REPORT_LABEL

from .test_client_request_row_labels import DOM_SHIM


def run_node(client_modules, body):
    script = (
        DOM_SHIM
        + f"const req = await import({json.dumps((client_modules / 'requests.js').as_uri())});\n"
        + f"const terms = await import({json.dumps((client_modules / 'terms.js').as_uri())});\n"
        + f"const gen = await import({json.dumps((client_modules / 'generated.js').as_uri())});\n"
        + body
    )
    out = subprocess.run(
        ['node', '--input-type=module', '-e', script],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return json.loads(out.stdout)


def test_request_row_approve_is_primary_while_decline_and_other_actions_stay_non_primary(client_modules):
    got = run_node(
        client_modules,
        """
        const ctx = {
          me: {
            identity_id: 'id-approver',
            person_id: 'p-approver',
            roles: ['staff', 'coordinator', 'approver'],
            staff_swap_access: true,
            organisation: { timezone: 'Etc/GMT-2' },
          },
          catalogues: { people: [], services: [], assignment_types: [], programme_calendar_entries: [] },
          permits: () => true,
          navigate() {},
          setWorkspace() {},
          refresh: async () => {},
        };
        const hooks = { query: new URLSearchParams(), setQuery() {}, showDay() {} };
        const rows = {
          leave: {
            id: 'r-leave', revision: 1, source: 'request', type: 'leave', kind: 'leave',
            stage: 'waiting', can_decide: true, person_id: 'p1', person_name: 'Staff 01(test)',
            start: '2026-10-20T00:00:00+02:00', end: '2026-10-21T00:00:00+02:00',
          },
          absenceReport: {
            id: 'r-abs', revision: 1, source: 'request', type: 'other', kind: 'absence_report',
            stage: 'waiting', can_decide: true, person_id: 'p1', person_name: 'Staff 01(test)',
            start: '2026-10-07T08:00:00+02:00', end: '2026-10-07T16:00:00+02:00',
          },
          weeklyPattern: {
            id: 'r-pat', revision: 1, source: 'pattern', type: 'weekly',
            stage: 'waiting', can_decide: true, person_id: 'p1', person_name: 'Staff 01(test)',
            starts_on: '2026-10-04', ends_on: '2026-10-11', weekdays: [1], start_time: '13:00', end_time: '17:00',
          },
          schedulingFact: {
            id: 'r-fact', revision: 1, source: 'scheduling_fact', type: 'other', kind: 'workload',
            stage: 'waiting', can_decide: true, title: 'Personal workload',
            person_id: 'p1', person_name: 'Staff 01(test)', numbers: {},
          },
          ownMeeting: {
            id: 'r-own-meeting', revision: 1, source: 'request', type: 'other', kind: 'meeting',
            stage: 'waiting', can_decide: false, created_by: 'id-approver',
            person_id: 'p-approver', person_name: 'Approver 01(test)',
            start: '2026-10-04T09:00:00+02:00', end: '2026-10-04T10:00:00+02:00',
          },
          ownAbsenceReport: {
            id: 'r-own-abs', revision: 1, source: 'request', type: 'other', kind: 'absence_report',
            stage: 'waiting', can_decide: false, created_by: 'id-approver',
            person_id: 'p-approver', person_name: 'Approver 01(test)',
            start: '2026-10-08T08:00:00+02:00', end: '2026-10-08T16:00:00+02:00',
          },
          activeProtection: {
            id: 'r-prot', revision: 1, source: 'scheduling_fact', type: 'other', kind: 'protected_time',
            stage: 'approved', status: 'active', can_decide: false, title: 'Calendar protection',
            person_id: null, calendar_entry_id: 'ce1', calendar_entry_name: 'Fictional academic block',
            starts_on: '2026-10-04', ends_on: '2026-10-11',
          },
          swapOffer: {
            id: 'r-swap', revision: 1, source: 'swap', type: 'swap', kind: 'give', stage: 'reply',
            effective_status: 'offered', proposer_id: 'id-staff-1', proposer_person_id: 'p1',
            proposer_name: 'Staff 01(test)', recipient_person_id: 'p-approver',
            recipient_name: 'Approver 01(test)',
            offered_assignment: { start: '2026-10-05T08:00:00+02:00', end: '2026-10-05T16:00:00+02:00' },
          },
        };
        const inspect = buttons => buttons.map(b => ({
          text: b.textContent,
          classes: String(b.className || b.attrs.class || '').split(/\\s+/).filter(Boolean),
        }));
        const out = {};
        for (const [key, row] of Object.entries(rows)) {
          const snapshot = JSON.stringify(row);
          out[key] = {
            row: inspect(req.requestRowActions(ctx, row, hooks, true).buttons),
            panel: inspect(req.requestRowActions(ctx, row, hooks, false).buttons),
            unchanged: JSON.stringify(row) === snapshot,
          };
        }
        console.log(JSON.stringify(out));
        """,
    )

    for key in ('leave', 'absenceReport', 'weeklyPattern', 'schedulingFact'):
        assert got[key]['unchanged'] is True, key
        for surface in ('row', 'panel'):
            buttons = got[key][surface]
            assert [b['text'] for b in buttons] == ['Approve', 'Decline'], (key, surface, buttons)
            approve, decline = buttons
            assert 'primary' in approve['classes'] and 'small' in approve['classes'], (key, surface, approve)
            assert 'secondary' not in approve['classes'], (key, surface, approve)
            assert 'primary' not in decline['classes'] and 'ghost' in decline['classes'], (key, surface, decline)
            # Only Approve carries primary emphasis on the row/panel.
            assert sum(1 for b in buttons if 'primary' in b['classes']) == 1

    for key in ('ownMeeting', 'ownAbsenceReport', 'activeProtection', 'swapOffer'):
        assert got[key]['unchanged'] is True, key
        for surface in ('row', 'panel'):
            buttons = got[key][surface]
            assert buttons, (key, surface)
            assert all('primary' not in b['classes'] for b in buttons), (key, surface, buttons)


def test_absence_report_labels_and_fallbacks_never_read_other_request(client_modules):
    got = run_node(
        client_modules,
        """
        const collect = (node, pred, out = []) => {
          if (!node || typeof node !== 'object') return out;
          if (pred(node)) out.push(node);
          for (const child of node.children || []) collect(child, pred, out);
          return out;
        };
        const readCell = row => {
          const snapshot = JSON.stringify(row);
          const cell = req.requestTypeCell(row);
          const strong = collect(cell, n => n.tagName === 'STRONG').map(n => n.textContent);
          const muted = collect(cell, n => n.tagName === 'SMALL').map(n => n.textContent);
          return {
            isAbsence: terms.isAbsenceReport(row),
            reqIsAbsence: req.isAbsenceReport(row),
            title: req.requestTitle(row),
            kindWord: terms.requestKindWord(row),
            reqKindWord: req.requestKindWord(row),
            typeText: req.requestTypeText(row),
            panelSubReviewer: req.requestPanelSub(row, false),
            panelSubOwn: req.requestPanelSub(row, true),
            cellText: cell.textContent,
            strong,
            muted,
            unchanged: JSON.stringify(row) === snapshot,
          };
        };
        const rows = {
          apiAbsence: {
            id: 'r1', source: 'request', type: 'other', kind: 'absence_report',
            stage: 'waiting', person_id: 'p1', person_name: 'Staff 01(test)',
            start: '2026-10-07T08:00:00+02:00', end: '2026-10-07T16:00:00+02:00',
          },
          partialKindOnly: {
            id: 'r2', kind: 'absence_report', type: 'other', person_name: 'Staff 02(test)',
          },
          partialTypeOnly: {
            id: 'r3', source: 'request', type: 'absence_report', person_name: 'Staff 01(test)',
          },
          meetingOther: {
            id: 'r4', source: 'request', type: 'other', kind: 'meeting',
            stage: 'waiting', person_id: 'p1', person_name: 'Staff 01(test)',
          },
          personFact: {
            id: 'r5', source: 'scheduling_fact', type: 'other', kind: 'workload',
            title: 'Personal workload', person_id: 'p1', person_name: 'Staff 01(test)',
          },
          calendarFact: {
            id: 'r6', source: 'scheduling_fact', type: 'other', kind: 'protected_time',
            title: 'Calendar protection', person_id: null, calendar_entry_name: 'Fictional academic block',
          },
          annualLeave: {
            id: 'r7', source: 'request', type: 'leave', kind: 'leave',
            leave_type_id: 'lt-annual', leave_type_name: 'Annual', person_id: 'p1', person_name: 'Staff 01(test)',
          },
          nonRequestRow: {
            id: 'r8', source: 'availability', type: 'weekly', kind: 'actual_absence',
            person_id: 'p1', person_name: 'Staff 01(test)',
          },
        };
        const out = {
          contractLabel: gen.ABSENCE_REPORT_LABEL,
          kindWordsAbsence: terms.REQUEST_KIND_WORDS.absence_report,
          absenceReason: req.absenceReason(rows.apiAbsence),
          typeWordAbsence: terms.requestTypeWord('absence_report'),
          reqTypeWordAbsence: req.requestTypeWord('absence_report'),
          typeWordOther: terms.requestTypeWord('other'),
          rows: Object.fromEntries(Object.entries(rows).map(([k, r]) => [k, readCell(r)])),
        };
        console.log(JSON.stringify(out));
        """,
    )

    assert got['contractLabel'] == ABSENCE_REPORT_LABEL
    assert got['kindWordsAbsence'] == ABSENCE_REPORT_LABEL
    assert got['absenceReason'] == ABSENCE_REPORT_LABEL
    assert got['typeWordAbsence'] == ABSENCE_REPORT_LABEL
    assert got['reqTypeWordAbsence'] == ABSENCE_REPORT_LABEL
    assert got['typeWordOther'] == 'Other request'

    for key in ('apiAbsence', 'partialKindOnly', 'partialTypeOnly'):
        row = got['rows'][key]
        assert row['unchanged'] is True, key
        assert row['isAbsence'] is True and row['reqIsAbsence'] is True, key
        assert row['title'] == ABSENCE_REPORT_LABEL, (key, row)
        assert row['kindWord'] == ABSENCE_REPORT_LABEL, (key, row)
        assert row['reqKindWord'] == ABSENCE_REPORT_LABEL, (key, row)
        assert row['typeText'] == ABSENCE_REPORT_LABEL, (key, row)
        assert row['strong'] == [ABSENCE_REPORT_LABEL], (key, row)
        assert row['muted'] == [], (key, row)
        assert 'Other request' not in row['cellText'], (key, row)
        assert 'Other request' not in row['panelSubReviewer'], (key, row)
        assert row['panelSubOwn'] == '', (key, row)
    assert got['rows']['apiAbsence']['panelSubReviewer'] == 'Staff 01(test)'
    assert got['rows']['partialKindOnly']['panelSubReviewer'] == 'Staff 02(test)'

    # Ordinary "Other request" rows keep their sub-label, and scheduling facts keep Person/Calendar fact.
    meeting = got['rows']['meetingOther']
    assert meeting['isAbsence'] is False
    assert meeting['title'] == 'Meeting'
    assert meeting['kindWord'] == 'Other request'
    assert meeting['muted'] == ['Other request']
    assert meeting['panelSubReviewer'] == 'Other request · Staff 01(test)'

    pf = got['rows']['personFact']
    assert pf['isAbsence'] is False and pf['kindWord'] == 'Person fact' and pf['muted'] == ['Person fact']

    cf = got['rows']['calendarFact']
    assert cf['isAbsence'] is False and cf['kindWord'] == 'Calendar fact'
    assert cf['muted'] == ['Calendar fact · Fictional academic block']

    leave = got['rows']['annualLeave']
    assert leave['isAbsence'] is False and leave['title'] == 'Annual' and leave['kindWord'] == 'Leave'
    assert leave['muted'] == [] and leave['panelSubReviewer'] == 'Leave · Staff 01(test)'

    non_req = got['rows']['nonRequestRow']
    assert non_req['isAbsence'] is False and non_req['title'] == 'Actual absence'
