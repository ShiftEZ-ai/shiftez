"""End-to-end browser verification for issue #3832 across all four control areas.

1. Recurring group clinic: covered usual-clinician absence vs mandatory headcount/qualification gaps
   and advisory companion gaps across Week grid, List, Session details, and CSV exports.
2. Pending review links for personal workload quota (#requests?open=...) and combined department rule
   (#rules?source=...) in both classic and modern Rules layouts.
3. Large searchable multiselect picker (200+ people, 25+ clinics) under delayed check/reach renders.
4. Verified empty eligible window (zero result, no breach) vs missing schedule data (actionable
   per-rule/date-range diagnostic in Fix list and worker refusal to drop the mandatory obligation).
"""
import csv
import io
import re
import uuid
from functools import partial

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from apps.worker.main import process_one
from packages.domain.cp_sat import generate as cp_generate
from .governance_support import add_department_people
from .test_browser import (
    reads_settled,
    wait_held,
    add_filter,
    browser,
    live_server,
    navigate,
    open_rota,
    pick_view,
    restart_app,
    sign_in,
)  # noqa: F401
from .test_browser_qa_planner import settled
from .test_browser_schedule_export import open_export
from .test_contextual_feasibility import use_checked_activation
from .test_group_clinic_coverage_and_empty_windows import assign, clinic, use_cp_sat
from .test_rule_catalogue_api import approve as approve_policy, line as api_line, person as api_person, propose as propose_policy
from .test_schedule_export import csv_rows as api_csv_rows, download as api_download, draft_source
from .test_scheduling_facts_api import decide as decide_fact, replace as replace_fact, workload as workload_input
from .test_series_reconciliation import materialise
from .test_source_parity_series import leave

pytestmark = pytest.mark.browser


def _clinic_series(h, name, usual, *, minimum, day, capability=None, close=True):
    """Create a recurring fixed-team group clinic series before leave is recorded."""
    requirement = {
        'minimum': minimum,
        'capabilities': [{'capability_id': capability, 'minimum': 1}] if capability else [],
    }
    duty = h.configure('assignment_types', {
        'name': name,
        'starts_on': '2020-01-01',
        'definition': {'requirements': [requirement]},
    })['record']
    series = h.configure('recurring_series', {
        'name': name,
        'assignment_type_id': duty['id'],
        'location_id': h.seed['locations'][0],
        'starts_on': '2026-10-04',
        'ends_on': '2026-10-11',
        'definition': {
            'timezone': 'Etc/GMT-2',
            'anchor': '2026-10-04',
            'days': [{'weekday': day, 'start_time': '08:00', 'end_time': '12:00'}],
            'service_ids': [h.seed['services'][0]],
            'default_person_ids': list(usual),
            'usual_assignees_fixed': True,
            'close_when_all_usual_unavailable': close,
        },
    })['record']
    return duty, series


def _expand(h, workspace, series):
    current = h.detail(workspace)['workspace']
    expanded = h.command('coordinator', 'series.expand', {
        'workspace_id': current['id'],
        'series_id': series['id'],
    }, revision=current['revision'])
    return expanded['workspace'], expanded['shifts'][0]


def test_group_clinic_covered_absence_vs_gaps_across_week_list_details_and_csv(browser, live_server, h):
    absent, staying, replacement = h.seed['people'][:3]
    unheld_skill = h.configure('capabilities', {
        'name': 'Synthetic specialist clinic skill',
        'starts_on': '2020-01-01',
    })['record']['id']

    # Create all recurring series first, then record leave so series.expand reflects the recorded absences cleanly.
    _, ser_partial = _clinic_series(h, 'Clinic partial covered', [absent, staying, replacement], minimum=2, day=6)
    _, ser_replaced = _clinic_series(h, 'Clinic replacement covered', [absent], minimum=1, day=0,
                                     capability=h.seed['capability'])
    _, ser_both = _clinic_series(h, 'Clinic headcount and skill gap', [absent, staying], minimum=2, day=1,
                                 capability=unheld_skill)
    _, ser_qual = _clinic_series(h, 'Clinic skill only gap', [absent, staying], minimum=2, day=2,
                                 capability=unheld_skill)
    advisory_duty, ser_adv = _clinic_series(h, 'Clinic advisory wish', [staying, replacement], minimum=2, day=3,
                                            close=False)
    _, ser_empty = _clinic_series(h, 'Clinic nobody is on', [absent], minimum=1, day=4, close=False, capability=unheld_skill)
    h.cover_target(3, {'assignment_type_id': advisory_duty['id']})
    leave(h, person=absent, start='2026-10-04T00:00:00+02:00', end='2026-10-11T00:00:00+02:00')

    ws = h.workspace('Synthetic group clinic matrix', start='2026-10-04', end='2026-10-11')
    # 1. Partial usual-team absence covered by remaining team (Sun = weekday 6).
    ws, s_partial = _expand(h, ws, ser_partial)
    # 2. Complete usual-team absence covered by qualified replacement (Mon = weekday 0).
    ws, s_replaced = _expand(h, ws, ser_replaced)
    ws = assign(h, ws, s_replaced, [staying])
    # 3a. Real unmet headcount + qualification shortfall (Tue = weekday 1).
    ws, s_both = _expand(h, ws, ser_both)
    # 3b. Headcount met, required qualification still missing (Wed = weekday 2).
    ws, s_qual = _expand(h, ws, ser_qual)
    ws = assign(h, ws, s_qual, [staying, replacement])
    # 4. Advisory companion gap with mandatory places satisfied (Thu = weekday 3).
    ws, s_adv = _expand(h, ws, ser_adv)
    # 5. Nobody on it, and its skill missing (Fri = weekday 4).
    ws, s_empty = _expand(h, ws, ser_empty)

    ws = h.lifecycle(h.detail(ws)['workspace'], 'validate')['workspace']

    # Server grouped CSV export distinguishes all four states cleanly.
    exported = {r['Session ID']: r['Coverage'] for r in api_csv_rows(api_download(h, 'coordinator', draft_source(ws)))}
    assert exported[s_partial['id']] == 'Covered usual absence'
    assert exported[s_replaced['id']] == 'Covered usual absence'
    assert exported[s_both['id']] == 'Mandatory headcount gap | Mandatory qualification gap'
    assert exported[s_qual['id']] == 'Mandatory qualification gap'
    assert exported[s_adv['id']] == 'Advisory target gap'

    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    try:
        open_rota(page, ws['id'])
        settled(page)

        # Week grid: covered usual absences show neutral absence + Covered, never open places; gaps show exact kinds.
        partial_cell = page.locator(f'[data-session="{s_partial["id"]}"]')
        expect(partial_cell).to_contain_text('1 usual team member away')
        expect(partial_cell).to_contain_text('Covered')
        expect(partial_cell.locator('.wk-open-row')).to_have_count(0)

        replaced_cell = page.locator(f'[data-session="{s_replaced["id"]}"]')
        expect(replaced_cell).to_contain_text('1 usual team member away')
        expect(replaced_cell).to_contain_text('Covered')
        expect(replaced_cell).not_to_contain_text('Closed')

        both_cell = page.locator(f'[data-session="{s_both["id"]}"]')
        expect(both_cell).to_contain_text('Mandatory headcount gap | Mandatory qualification gap')
        # Its open place says the headcount gap already: only the other gap is seen in words, with the full state in its tip.
        seen = both_cell.locator('.wk-coverage-state')
        expect(seen.locator('[aria-hidden]')).to_have_text('Role gap · 1 usual away')
        expect(seen).to_have_attribute('data-tip', 'Mandatory headcount gap | Mandatory qualification gap · 1 usual team member away')
        # Nobody is on this one: its one marker stands beside its open place.
        empty_cell = page.locator(f'[data-session="{s_empty["id"]}"]')
        expect(empty_cell.locator('.wk-coverage-state [aria-hidden]')).to_have_text('Role gap · 1 usual away')
        expect(empty_cell.locator('.iss-mark')).to_have_count(1)
        expect(empty_cell.locator('.wk-open-row > .iss-mark')).to_have_count(1)

        qual_cell = page.locator(f'[data-session="{s_qual["id"]}"]')
        expect(qual_cell).to_contain_text('Mandatory qualification gap')

        adv_cell = page.locator(f'[data-session="{s_adv["id"]}"]')
        expect(adv_cell).to_contain_text('Advisory gap')

        # Session details panel for covered replacement shows absence fact + Covered cleanly.
        replaced_cell.locator('.wk-coverage-state').click()  # beside the person's pill, which opens the session at that person
        sel_panel = page.locator('.rk-panel')
        sel_panel.get_by_role('button', name='Open session', exact=True).click()
        panel = page.locator('.side-panel:not([hidden]), .dock-panel').last
        expect(panel).to_contain_text('1 usual team member away')
        expect(panel).to_contain_text('Covered')

        # List view + browser-downloaded List CSV export keep every status and usual-team absence distinct.
        pick_view(page, 'List')
        settled(page)
        for sid, expected_status, expect_away in (
            (s_partial['id'], 'Covered', True),
            (s_replaced['id'], 'Covered', True),
            (s_both['id'], 'Mandatory headcount gap | Mandatory qualification gap', True),
            (s_qual['id'], 'Mandatory qualification gap', True),
            (s_adv['id'], 'Advisory gap', False),
        ):
            row = page.locator(f'tr[data-session="{sid}"]')
            expect(row).to_contain_text(expected_status)
            if expect_away:
                expect(row).to_contain_text('1 usual team member away')

        # On the page a gap is said in the words Week and Coverage use; the full state is read out and is its tip.
        gap_badge = page.locator(f'tr[data-session="{s_both["id"]}"] td[data-col="status"] .badge')
        expect(gap_badge.locator('[aria-hidden]')).to_have_text(re.compile(r'^\d+ open · Role gap$'))
        expect(gap_badge).to_have_attribute('data-tip', 'Mandatory headcount gap | Mandatory qualification gap')

        dialog, _ = open_export(page)
        dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Data (CSV)', exact=True).click()
        with page.expect_download() as dl:
            dialog.get_by_role('button', name='Save CSV', exact=True).click()
        list_csv = list(csv.DictReader(io.StringIO(open(dl.value.path(), encoding='utf-8-sig').read())))
        by_duty = {r['Duty']: r for r in list_csv}
        assert by_duty['Clinic partial covered']['Status'] == 'Covered'
        assert '1 usual team member away' in by_duty['Clinic partial covered']['People']
        assert by_duty['Clinic replacement covered']['Status'] == 'Covered'
        assert '1 usual team member away' in by_duty['Clinic replacement covered']['People']
        assert by_duty['Clinic headcount and skill gap']['Status'] == 'Mandatory headcount gap | Mandatory qualification gap'
        assert by_duty['Clinic skill only gap']['Status'] == 'Mandatory qualification gap'
        assert by_duty['Clinic advisory wish']['Status'] == 'Advisory gap'
    finally:
        context.close()
    assert not errors, errors


@pytest.mark.parametrize('modern', [False, True], ids=['classic', 'modern'])
def test_pending_review_links_in_classic_and_modern_layouts(browser, live_server, h, modern):
    department = h.get('admin', '/api/me')['department']
    h.command('admin', 'department.display', {
        'rule_catalogue': modern,
        'reason': 'Synthetic layout toggle for review link verification',
    }, department['id'], department['revision'])
    use_checked_activation(h)

    who, services = h.seed['people'][0], h.seed['services'][:2]
    draft = h.shift(h.workspace('Review link overlap draft'))['workspace']

    # 1. Personal workload quota: active max 5 -> pending replacement max 4; plus a declined replacement max 2.
    first_fact = decide_fact(h, h.command('coordinator', 'person.workload.propose', workload_input(h, 5))['fact'])['fact']
    pending_fact = replace_fact(h, first_fact, 4)
    declined_fact = decide_fact(h, h.command('coordinator', 'person.workload.propose',
                                             workload_input(h, 2, person_id=h.seed['people'][1]))['fact'], 'decline')['fact']

    # 2. Combined department rule: active (everyone <= 5, who at services <= 4) -> pending (who <= 3); plus a declined proposal.
    everyone = api_line(numbers={'max': {'value': 5, 'level': 'mandatory'}})
    mine = api_line(who=api_person(who), where={'conditions': [{'field': 'service_ids', 'values': services}]},
                    numbers={'max': {'value': 4, 'level': 'mandatory'}})
    active_rule = approve_policy(h, propose_policy(h, 'duties_per_week', [everyone, mine])['record'])
    changed = {**mine, 'numbers': {'max': {'value': 3, 'level': 'mandatory'}}}
    declined_rule = propose_policy(h, 'duties_per_week', [everyone, changed],
                                   policy_id=active_rule['id'], revision=active_rule['revision'])['record']
    declined_rule = h.command('approver', 'policy.decline', {'reason': 'Superseded for link check'},
                              declined_rule['id'], declined_rule['revision'])['record']
    pending_rule = propose_policy(h, 'duties_per_week', [everyone, changed],
                                  policy_id=active_rule['id'], revision=active_rule['revision'])['record']

    # Separation of duties & access isolation in the browser:
    staff_ctx, staff_page = sign_in(browser, live_server, 'staff', viewport={'width': 1440, 'height': 900})
    coord_ctx, coord_page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    approver_ctx, page = sign_in(browser, live_server, 'approver', viewport={'width': 1440, 'height': 900})
    errors = []
    for p in (staff_page, coord_page, page):
        p.on('pageerror', lambda e: errors.append(str(e)))
    try:
        # Staff cannot open someone else's personal workload link or the combined department rule link.
        navigate(staff_page, f"requests?open={pending_fact['id']}")
        expect(staff_page.locator('.request-panel')).to_contain_text(re.compile(r'not found|could not|couldn’t|unavailable', re.I))
        staff_page.goto(f"{live_server}/#rules?source={pending_rule['id']}")
        expect(staff_page.locator('#main')).to_have_attribute('data-loaded-view', 'restricted', timeout=15000)
        expect(staff_page.locator('#main')).to_contain_text('Restricted page')

        # Proposer (coordinator) sees both links read-only with separation of duties enforced.
        navigate(coord_page, f"requests?open={pending_fact['id']}")
        coord_fact = coord_page.locator('.request-panel')
        expect(coord_fact).to_contain_text('You proposed it; another approver decides')
        expect(coord_fact.get_by_role('button', name='Approve', exact=True)).to_have_count(0)

        navigate(coord_page, f"rules?source={pending_rule['id']}")
        if modern:
            expect(coord_page).to_have_url(re.compile(r'#rules/duties_per_week'))
            expect(coord_page.locator('.rc-waiting')).to_contain_text('waiting for approval')
            expect(coord_page.locator('.rc-waiting').get_by_role('button', name='Approve and activate')).to_have_count(0)
        else:
            coord_sheet = coord_page.locator('.dock-panel.rule-sheet')
            expect(coord_sheet).to_contain_text('You proposed this change; another approver decides.')
            expect(coord_sheet.get_by_role('button', name='Review…', exact=True)).to_have_count(0)

        # Authorized approver: personal workload quota review link (#requests?open=...).
        navigate(page, f"requests?open={pending_fact['id']}")
        fact_panel = page.locator('.request-panel')
        expect(fact_panel).to_contain_text('Staff 01(test)')
        expect(fact_panel).to_contain_text('At most 4 duties per calendar week · Mandatory')
        expect(fact_panel).to_contain_text('Replaces')
        expect(fact_panel).to_contain_text('At most 5 duties per calendar week · Mandatory')
        fact_panel.get_by_role('button', name='Approve', exact=True).click()
        review_dialog = page.get_by_role('dialog', name='Review Personal workload', exact=True)
        expect(review_dialog).to_contain_text(draft['name'])
        review_dialog.get_by_role('button', name='Check rota', exact=True).click()
        # Wait until the job is queued in the database, then process it with the real worker.
        expect(review_dialog).to_contain_text('Waiting to check', timeout=15000)
        assert process_one(h.app.state.engine)
        review_dialog.get_by_role('button', name='Refresh checks', exact=True).click()
        expect(review_dialog).to_contain_text('Works with this rule', timeout=15000)
        review_dialog.get_by_label('Use completed checks for approval', exact=True).check()
        review_dialog.get_by_label('Reason', exact=True).fill('Approved replacement quota via review link')
        review_dialog.get_by_role('button', name='Approve', exact=True).click()
        expect(review_dialog).not_to_be_visible(timeout=15000)

        # Reload confirms personal quota approval stands; declined and bogus links fail explicitly.
        restart_app(page)
        own = h.get('approver', f'/api/people/{who}/scheduling-facts')
        assert [row['id'] for row in own['active']] == [pending_fact['id']]
        navigate(page, f"requests?open={declined_fact['id']}")
        declined_panel = page.locator('.request-panel')
        expect(declined_panel).to_contain_text('Declined')
        expect(declined_panel.get_by_role('button', name='Approve', exact=True)).to_have_count(0)
        navigate(page, f"requests?open={uuid.uuid4()}")
        expect(page.locator('.request-panel')).to_contain_text(re.compile(r'not found|could not|couldn’t|unavailable', re.I))

        # Authorized approver: combined department rule review link (#rules?source=...).
        navigate(page, f"rules?source={pending_rule['id']}")
        if modern:
            expect(page).to_have_url(re.compile(r'#rules/duties_per_week'))
            banner = page.locator('.rc-waiting')
            expect(banner).to_contain_text('Staff 01(test)')
            expect(banner).to_contain_text('4')
            expect(banner).to_contain_text('3')
            banner.get_by_role('button', name=re.compile(r'Review')).click()
            prop = page.locator('.rc-line-panel')
            expect(prop).to_contain_text('Staff 01(test)')
            expect(prop).to_contain_text(draft['name'], timeout=15000)
            with page.expect_response(lambda r: '/api/commands' in r.url and r.status == 200):
                prop.get_by_role('button', name='Check', exact=True).click()
            assert process_one(h.app.state.engine)
            expect(prop).to_contain_text(re.compile(r'No change|No new|Works with|Ready'), timeout=15000)
            prop.get_by_label('Use completed checks for approval', exact=True).check()
            prop.get_by_role('button', name='Approve and activate', exact=True).click()
            expect(prop).not_to_be_visible(timeout=15000)
        else:
            sheet = page.locator('.dock-panel.rule-sheet')
            expect(sheet).to_contain_text('Proposed changes')
            expect(sheet).to_contain_text('Staff 01(test)')
            expect(sheet).to_contain_text('4')
            expect(sheet).to_contain_text('3')
            expect(sheet).to_contain_text('Effective')
            sheet.get_by_role('button', name='Review…', exact=True).click()
            dlg = page.get_by_role('dialog', name=re.compile(r'^Review '))
            expect(dlg).to_contain_text(draft['name'])
            dlg.get_by_role('button', name='Check rota', exact=True).click()
            expect(dlg).to_contain_text('Waiting to check', timeout=15000)
            assert process_one(h.app.state.engine)
            dlg.get_by_role('button', name='Refresh checks', exact=True).click()
            expect(dlg).to_contain_text('Works with this rule', timeout=15000)
            dlg.get_by_label('Use completed checks for approval', exact=True).check()
            dlg.get_by_label('Reason', exact=True).fill('Approved combined rule in classic layout')
            dlg.get_by_role('button', name='Activate', exact=True).click()
            expect(dlg).not_to_be_visible(timeout=15000)

        # Reload confirms combined rule approval stands; declined and nonexistent links fail explicitly.
        restart_app(page)
        live = {p['id']: p for p in h.get('approver', '/api/catalogues')['policies']}
        assert live[pending_rule['id']]['status'] == 'active'
        refreshed = h.refresh_draft_baseline(h.detail(draft)['workspace'])
        snap = h.snapshot(refreshed)
        active_facts = {row['id']: row['data']['line']['numbers']['max']['value']
                        for row in snap['scheduling_facts'] if row['person_id'] == who and row.get('status', 'active') == 'active'}
        assert active_facts == {pending_fact['id']: 4}
        assert pending_rule['id'] in {row.get('_source_policy_id', row['id']) for row in snap['policies']}

        navigate(page, f"rules?source={declined_rule['id']}")
        declined_sheet = page.locator('.dock-panel.rule-sheet')
        expect(declined_sheet).to_contain_text('Declined')
        expect(declined_sheet.get_by_role('button', name='Review…', exact=True)).to_have_count(0)

        navigate(page, f"rules?source={uuid.uuid4()}")
        expect(page.locator('#toast-tray')).to_contain_text('This rule is no longer available')
    finally:
        approver_ctx.close()
        coord_ctx.close()
        staff_ctx.close()
    assert not errors, errors


def test_classic_rule_sheet_diff_settings_only_and_changed_unit(browser, live_server, h):
    department = h.get('admin', '/api/me')['department']
    h.command('admin', 'department.display', {
        'rule_catalogue': False,
        'reason': 'Use classic Rules layout to verify ruleSheet settings-only and changed-unit diffs',
    }, department['id'], department['revision'])

    base_line = api_line(numbers={'target': {'value': 2, 'level': 'medium'}})
    active_rule = approve_policy(h, propose_policy(
        h, 'fair_share', [base_line],
        settings={'balance_goal': {'metric': 'duties', 'period': 'month'}},
    )['record'])

    # 1. Settings-only change: lines unchanged, only period changes month -> quarter.
    settings_only = propose_policy(
        h, 'fair_share', [base_line],
        settings={'balance_goal': {'metric': 'duties', 'period': 'quarter'}},
        policy_id=active_rule['id'], revision=active_rule['revision'],
    )['record']

    ctx, page = sign_in(browser, live_server, 'approver', viewport={'width': 1440, 'height': 900})
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    try:
        navigate(page, f"rules?source={settings_only['id']}")
        sheet = page.locator('.dock-panel.rule-sheet')
        proposed_sec = sheet.locator('section.rl-sec', has_text='Proposed changes')
        expect(proposed_sec).to_be_visible()
        expect(proposed_sec.locator('table.rc-settings-diff')).to_be_visible()
        expect(proposed_sec).to_contain_text(re.compile(r'month', re.I))
        expect(proposed_sec).to_contain_text(re.compile(r'quarter', re.I))
        expect(proposed_sec).not_to_contain_text('No line changed')

        # Decline settings-only proposal so we can propose a changed-unit change on the same active rule.
        h.command('approver', 'policy.decline', {'reason': 'Move on to changed-unit check'},
                  settings_only['id'], settings_only['revision'])

        # 2. Changed-unit case: metric duties -> hours and line target 2 -> 8.
        changed_line = {**base_line, 'numbers': {'target': {'value': 8, 'level': 'medium'}}}
        changed_unit = propose_policy(
            h, 'fair_share', [changed_line],
            settings={'balance_goal': {'metric': 'hours', 'period': 'month'}},
            policy_id=active_rule['id'], revision=active_rule['revision'],
        )['record']
        restart_app(page)
        navigate(page, f"rules?source={changed_unit['id']}")
        sheet = page.locator('.dock-panel.rule-sheet')
        proposed_sec = sheet.locator('section.rl-sec', has_text='Proposed changes')
        expect(proposed_sec.locator('table.rc-settings-diff')).to_be_visible()
        expect(proposed_sec).to_contain_text('Duties')
        expect(proposed_sec).to_contain_text('Hours')
        expect(proposed_sec).to_contain_text('→ 2 duties')
        expect(proposed_sec).to_contain_text('→ 8 hours')
        expect(proposed_sec).not_to_contain_text('2 hours')
    finally:
        ctx.close()
    assert not errors, errors


def test_request_panel_replaced_value_failure_retry_and_refusal(browser, live_server, h):
    first_fact = decide_fact(h, h.command('coordinator', 'person.workload.propose', workload_input(h, 5))['fact'])['fact']
    pending_fact = replace_fact(h, first_fact, 4)

    ctx, page = sign_in(browser, live_server, 'approver', viewport={'width': 1440, 'height': 900})
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    mode = {'state': 'fail_once', 'hits': 0}

    def intercept_prior(route):
        if f"id={first_fact['id']}" not in route.request.url:
            route.continue_()
            return
        mode['hits'] += 1
        if mode['state'] == 'fail_once' and mode['hits'] == 1:
            route.fulfill(status=500, content_type='application/json',
                          body='{"error":{"code":"SERVER_ERROR","message":"Temporary problem loading predecessor."}}')
            return
        if mode['state'] == 'forbid':
            route.fulfill(status=403, content_type='application/json',
                          body='{"error":{"code":"FORBIDDEN","message":"Hidden predecessor detail"}}')
            return
        route.continue_()

    try:
        page.route('**/api/requests/all*', intercept_prior)
        navigate(page, f"requests?open={pending_fact['id']}")
        panel = page.locator('.request-panel')
        expect(panel).to_contain_text('Replaces')
        expect(panel).to_contain_text('Couldn’t load the previous value.')
        retry_btn = panel.get_by_role('button', name='Retry loading the previous value', exact=True)
        expect(retry_btn).to_be_visible()
        expect(panel.get_by_role('button', name='Approve', exact=True)).to_be_visible()
        expect(panel.get_by_role('button', name='Decline', exact=True)).to_be_visible()

        retry_btn.click()
        expect(panel).to_contain_text('At most 5 duties per calendar week · Mandatory', timeout=15000)

        mode['state'] = 'forbid'
        restart_app(page)
        navigate(page, f"requests?open={pending_fact['id']}")
        panel = page.locator('.request-panel')
        expect(panel).to_contain_text('Replaces')
        expect(panel).to_contain_text('Not available for your role.')
        expect(panel).not_to_contain_text('Hidden predecessor detail')
        expect(panel.get_by_role('button', name='Retry loading the previous value', exact=True)).to_have_count(0)
        expect(panel.get_by_role('button', name='Approve', exact=True)).to_be_visible()
        expect(panel.get_by_role('button', name='Decline', exact=True)).to_be_visible()
    finally:
        ctx.close()
    assert not errors, errors


def test_large_searchable_multiselect_picker_under_delayed_renders(browser, live_server, h):
    department = h.get('admin', '/api/me')['department']
    h.command('admin', 'department.display', {
        'rule_catalogue': True,
        'reason': 'Enable modern Rules catalogue for large picker probe',
    }, department['id'], department['revision'])

    # Seed 220 synthetic people (beyond the 200-row overflow threshold) and 25 synthetic clinics.
    with transaction(h.app.state.engine, write=True) as db:
        cat_id = h.seed['category']
        people = [m.Person(organisation_id=h.seed['organisation_id'], display_name=f'Clinician {i:03d} (test)')
                  for i in range(1, 221)]
        add_department_people(h, db, people)
        db.add_all([m.Membership(
            department_id=h.seed['department_id'], person_id=p.id, category_id=cat_id,
            starts_on=__import__('datetime').date(2020, 1, 1),
        ) for p in people])
        services = [m.Service(department_id=h.seed['department_id'], name=f'Synthetic Clinic {i:02d}',
                              starts_on=__import__('datetime').date(2020, 1, 1)) for i in range(1, 26)]
        db.add_all(services)
        db.flush()
        person_by_name = {p.display_name: p.id for p in people}
        service_by_name = {s.name: s.id for s in services}

    base = api_line(numbers={'max': {'value': 5, 'level': 'mandatory'}})
    approve_policy(h, propose_policy(h, 'duties_per_week', [base])['record'])

    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    late, answering = [], []

    def answer_late(route):
        route.continue_() if answering else late.append(route)

    try:
        for read in ('**/api/rules/catalogue/duties_per_week/check', '**/api/rules/catalogue/duties_per_week/effect',
                     '**/api/policies/reach*'):
            page.route(read, answer_late)

        navigate(page, 'rules/duties_per_week')
        main = page.locator('#main')
        main.get_by_role('button', name='New line: a person, rank, clinic or #tag').click()
        page.locator('.picker').get_by_role('option', name='Everyone', exact=True).click()
        panel = page.locator('.rc-line-panel')
        expect(panel).to_be_visible()

        # Add Who -> Person filter and pick while the line's check and reach are still unanswered; then they land.
        who_section = panel.locator('.rc-lp-section').nth(0)
        add_filter(who_section)
        who_row = who_section.locator('.cond-line').first
        who_row.get_by_label('Filter on', exact=True).select_option(label='Person')
        page.evaluate('() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))')
        picker = page.locator('.picker')
        if not picker.is_visible():
            who_row.locator('.pick-button').click()
        expect(picker).to_be_visible()
        expect(picker.locator('.picker-more')).to_contain_text('Showing 200 of')

        search = picker.locator('.picker-search')
        for label in ('Clinician 005 (test)', 'Clinician 215 (test)', 'Clinician 120 (test)'):
            search.fill(label)
            picker.locator('.picker-row', has_text=label).first.click()
            wait_held(page, late)
        answering.append(True)
        for route in late:
            route.continue_()
        reads_settled(page)

        # Escape clears the search first, then closes the picker only — never closing the line editor.
        search.press('Escape')
        expect(search).to_have_value('')
        expect(picker).to_be_visible()
        expect(panel).to_be_visible()
        search.press('Escape')
        expect(picker).to_have_count(0)
        expect(panel).to_be_visible()

        # Reopen confirms all 3 prior choices survived delayed renders; add a 4th and click Done.
        who_row.locator('.pick-button').click()
        chosen_texts = page.locator('.picker .picker-row.chosen .picker-label').all_text_contents()
        assert {'Clinician 005 (test)', 'Clinician 120 (test)', 'Clinician 215 (test)'} <= set(chosen_texts), chosen_texts
        page.locator('.picker .picker-search').fill('Clinician 010 (test)')
        page.locator('.picker .picker-row', has_text='Clinician 010 (test)').first.click()
        page.locator('.picker .picker-search').press('Escape')
        page.locator('.picker .picker-search').press('Escape')
        expect(page.locator('.picker')).to_have_count(0)
        expect(panel).to_be_visible()

        # Add Where -> Clinic filter and select 2 clinics rapidly.
        where_section = panel.locator('.rc-lp-section').nth(1)
        add_filter(where_section)
        where_row = where_section.locator('.cond-line').first
        where_row.get_by_label('Filter on', exact=True).select_option(label='Clinic')
        page.evaluate('() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))')
        if not page.locator('.picker').is_visible():
            where_row.locator('.pick-button').click()
        expect(page.locator('.picker')).to_be_visible()
        for cname in ('Synthetic Clinic 03', 'Synthetic Clinic 24'):
            page.locator('.picker .picker-search').fill(cname)
            page.locator('.picker .picker-row', has_text=cname).first.click()
        page.locator('.picker .picker-search').press('Escape')
        page.locator('.picker .picker-search').press('Escape')
        expect(page.locator('.picker')).to_have_count(0)

        # Fill number, confirm summary + reach, save, propose, approve, and verify persisted version.
        panel.get_by_label('Maximum', exact=True).fill('4')
        expect(who_section.locator('.rc-lp-count')).to_contain_text('4 people', timeout=15000)
        expect(where_section.locator('.rc-lp-count')).to_contain_text('2 clinics', timeout=15000)
        expect(panel).to_contain_text('Clinician 005 (test)')
        expect(panel).to_contain_text('Synthetic Clinic 03')
        panel.get_by_role('button', name='Keep change', exact=True).click()
        panel.get_by_role('button', name='Close panel', exact=True).click()

        page.locator('.topbar').get_by_role('button', name=re.compile(r'^Propose \d+ changes?$')).click()
        dlg = page.get_by_role('dialog')
        dlg.get_by_label('Reason', exact=True).fill('Multi-person and multi-clinic picker verification')
        dlg.get_by_role('button', name='Propose', exact=True).click()
        expect(main.locator('.rc-waiting')).to_contain_text('waiting for approval', timeout=15000)
    finally:
        context.close()
    assert not errors, errors

    entry = next(e for e in h.get('approver', '/api/rules/catalogue')['entries'] if e['id'] == 'duties_per_week')
    proposed = entry['proposed']
    activated = approve_policy(h, proposed)
    saved_lines = activated['definition']['rule']['lines']
    picked = next(ln for ln in saved_lines if (ln.get('who') or {}).get('conditions'))
    assert set(picked['who']['conditions'][0]['values']) == {
        person_by_name['Clinician 005 (test)'],
        person_by_name['Clinician 010 (test)'],
        person_by_name['Clinician 120 (test)'],
        person_by_name['Clinician 215 (test)'],
    }
    assert set(picked['where']['conditions'][0]['values']) == {
        service_by_name['Synthetic Clinic 03'],
        service_by_name['Synthetic Clinic 24'],
    }
    reach = h.get('approver', f"/api/policies/reach?day=2026-10-04&policy_id={activated['id']}")
    assert reach['reach'][activated['id']] >= 4


def test_empty_eligible_window_vs_missing_schedule_data_in_browser(browser, live_server, h):
    use_cp_sat(h)
    person_empty, person_missing = h.seed['people'][0], h.seed['people'][1]
    other_duty = h.configure('assignment_types', {
        'name': 'Unrelated synthetic window duty',
        'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1}]},
    })['record']['id']

    # Author both policies before creating/validating the two drafts so neither draft becomes stale.
    leave(h, person=person_empty, start='2026-10-04T00:00:00+02:00', end='2026-10-11T00:00:00+02:00')
    h.policy({
        'kind': 'block_quota',
        'starts_on': '2026-10-04',
        'ends_on': '2026-10-11',
        'metric': 'duties',
        'comparison': 'minimum',
        'amount': 2,
        'assignment_type_ids': [h.seed['type']],
    }, {'person_id': person_empty})
    h.policy({
        'kind': 'block_quota',
        'starts_on': '2026-10-18',
        'ends_on': '2026-10-25',
        'metric': 'duties',
        'comparison': 'minimum',
        'amount': 2,
        'proration_basis': 'eligible_duty_days',
        'assignment_type_ids': [h.seed['type']],
    }, {'person_id': person_missing})

    # Part A: Verified empty eligible window — person_empty is on full-week leave while a mandatory minimum of 2 applies.
    ws_empty = h.workspace('Verified empty window rota', start='2026-10-04', end='2026-10-11')
    ws_empty = h.shift(ws_empty, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00',
                       people=[h.seed['people'][2]])['workspace']
    ws_empty = h.lifecycle(h.detail(ws_empty)['workspace'], 'validate')['workspace']
    empty_val = h.detail(ws_empty)['workspace']['validation']
    assert empty_val['valid'] is True, empty_val['findings']
    assert not any(f['code'] in {'QUOTA_BELOW_MINIMUM', 'QUOTA_PRORATION_UNRESOLVED'} for f in empty_val['findings'])

    # Part B: Missing schedule data — person_missing has an eligible_duty_days minimum for 2026-10-18..25 on seed['type'],
    # but the draft only spans 2026-10-18..22 with an unrelated duty type.
    ws_missing = h.workspace('Missing schedule data rota', start='2026-10-18', end='2026-10-22')
    ws_missing = h.shift(ws_missing, start='2026-10-19T08:00:00+02:00', end='2026-10-19T12:00:00+02:00',
                         typ=other_duty, people=[h.seed['people'][2]])['workspace']
    ws_missing = h.lifecycle(h.detail(ws_missing)['workspace'], 'validate')['workspace']

    # Worker best-effort generation never silently drops the unresolved mandatory obligation.
    job = h.command('coordinator', 'job.create', {
        'workspace_id': ws_missing['id'],
        'kind': 'generation',
        'generation_options': {'mode': 'fill_gaps'},
        'diagnostic_proposal': True,
    }, revision=ws_missing['revision'])['job']
    process_one(h.app.state.engine, settings=h.settings, scheduler=partial(cp_generate, time_budget_seconds=5))
    done_job = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert done_job['result']['status'] == 'invalid_inputs', done_job['result']
    assert any(i['code'] == 'QUOTA_PRORATION_UNRESOLVED' for i in done_job['result']['issues'])

    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    try:
        # Verified empty eligible window shows Ready with zero must-fix issues in the browser.
        open_rota(page, ws_empty['id'])
        settled(page)
        footer = page.locator('.footer-status')
        expect(footer).to_contain_text('Ready')
        expect(footer).not_to_contain_text('must fix')

        # Missing schedule data surfaces the unresolved quota diagnostic in the browser Fix list.
        open_rota(page, ws_missing['id'])
        settled(page)
        expect(footer).to_contain_text('must fix')
        navigate(page, f"schedule/issues?edit={ws_missing['id']}")
        main = page.locator('#main')
        expect(main).to_contain_text('1 must fix', timeout=15000)
        main.get_by_role('button', name='Show evidence', exact=True).first.click()
        expect(main).to_contain_text(re.compile(r'2026-10-18|18 Oct|cannot be worked out|prorat|schedule data', re.I), timeout=15000)
    finally:
        context.close()
    assert not errors, errors
