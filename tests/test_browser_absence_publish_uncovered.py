"""End-to-end browser tests for Issue #4952: Setting 2 (`absence_can_publish_uncovered`), defaults beside
settings, Undo & settings history, coordinator immediate open-point display (supervision FIRST), approver
one-by-one confirmation, rejection returning to coordinator, stale re-confirmation, and Reported absent /
uncovered published duty display."""
from datetime import timedelta
import re

import pytest
from playwright.sync_api import expect

from .governance_support import identity
from .test_browser import browser, live_server, sign_in  # noqa: F401
from .test_browser_published_changes import DESKTOP, local_today
from .test_browser_schedule import show
from .test_governed_leadership import line as team_lead_line
from .test_published_replace_hands_over import colleague

pytestmark = pytest.mark.browser


def multi_point_published_duty(h):
    """Published duty in 2 days with supervisor (team lead + skill), two staying supervisors, and trainee (paired to supervisor), minimum=4."""
    supervisor, stays, trainee = h.seed['people']
    stays2 = colleague(h, 'Fictional Second Supervisor')
    skill = h.configure('capabilities', {'name': 'Ultrasound', 'starts_on': '2020-01-01'})['record']['id']
    h.command('credentialer', 'grant.create', {'person_id': supervisor, 'capability_id': skill,
                                               'starts_on': '2020-01-01', 'evidence': 'Synthetic grant'})
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'],
                                                   'starts_on': '2020-01-01'})
    typ = h.configure('assignment_types', {'name': 'Supervised Clinic', 'starts_on': '2020-01-01', 'definition': {
        'purpose': 'staffed',
        'requirements': [{'minimum': 4, 'capabilities': [{'capability_id': skill, 'minimum': 1}]}],
        'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
                        'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 1,
                        'require_pairing': True},
    }})['record']['id']
    lead_rule = h.command('coordinator', 'rule.propose', {
        'catalogue_id': 'team_leads', 'catalogue_version': 1, 'reason': 'Require team lead',
        'lines': [team_lead_line(typ, (supervisor,), continuity='continuous')],
    })['record']
    h.command('approver', 'policy.activate', {'reason': 'Activate team lead rule'}, lead_rule['id'], lead_rule['revision'])
    today = local_today()
    day = today + timedelta(days=2)
    start, end = (f'{day.isoformat()}T{hour}:00:00+02:00' for hour in (13, 16))
    w = h.workspace('Supervised published rota', today.isoformat(), (today + timedelta(days=14)).isoformat())
    w = h.shift(w, start=start, end=end, typ=typ, people=[
        {'person_id': supervisor, 'start': start, 'end': end, 'participation': 'supervisor', 'team_lead': True},
        {'person_id': stays, 'start': start, 'end': end, 'participation': 'supervisor'},
        {'person_id': stays2, 'start': start, 'end': end, 'participation': 'supervisor'},
        {'person_id': trainee, 'start': start, 'end': end, 'participation': 'trainee', 'supervisor_person_id': supervisor},
    ])['workspace']
    pub_id = h.publish(w)['publication_id']
    return supervisor, trainee, day, pub_id


def test_configuration_shows_both_defaults_toggles_undoes_and_records_history(browser, live_server, h):  # noqa: F811
    context, page = sign_in(browser, live_server, 'admin', DESKTOP, route='configuration/approvals-and-bulk-changes')
    try:
        older_row = page.locator('[data-setting="older_problems_stop"]')
        absence_row = page.locator('[data-setting="absence_can_publish_uncovered"]')
        expect(older_row).to_be_visible()
        expect(absence_row).to_be_visible()
        expect(older_row).to_contain_text('Default: No.')
        expect(absence_row).to_contain_text('Default: Yes.')
        older_toggle = older_row.locator('input[type="checkbox"]')
        absence_toggle = absence_row.locator('input[type="checkbox"]')
        expect(older_toggle).not_to_be_checked()
        expect(absence_toggle).to_be_checked()

        # Toggle Setting 2 to No and save with a reason.
        absence_toggle.uncheck()
        expect(absence_row).to_contain_text('Default: Yes')
        page.locator('.save-bar').get_by_role('button', name=re.compile('^Save')).click()
        dialog = page.locator('dialog[open]')
        expect(dialog).to_contain_text('An absence can be published before cover: Yes → No')
        dialog.locator('textarea').fill('Require cover before publishing absences')
        dialog.get_by_role('button', name=re.compile('^Save')).click()
        expect(page.locator('.toast').filter(has_text='Saved')).to_be_visible()
        expect(absence_toggle).not_to_be_checked()
        assert h.get('admin', '/api/me')['department']['absence_can_publish_uncovered'] is False

        # Undo restores Setting 2 to Yes.
        page.locator('.toast').get_by_role('button', name='Undo').click()
        expect(absence_toggle).to_be_checked()
        assert h.get('admin', '/api/me')['department']['absence_can_publish_uncovered'] is True

        # History records the setting change.
        entries = h.get('admin', '/api/settings/history?section=changes')['entries']
        assert any(
            c['field'] == 'absence_can_publish_uncovered'
            for entry in entries for c in entry['changes']
        )
    finally:
        context.close()


def test_absence_open_points_supervision_first_approver_confirm_reject_and_publish(browser, live_server, h):  # noqa: F811
    supervisor, trainee, day, pub_id = multi_point_published_duty(h)

    # 1. Coordinator marks supervisor absent (leaving nobody named for trainee): supervision stands FIRST!
    context, page = sign_in(browser, live_server, 'coordinator', DESKTOP)
    try:
        show(page, f'schedule/week/{day.isoformat()}')
        page.locator(f'#schedule-view [data-person~="{supervisor}"]:visible').first.click()
        panel = page.locator('.dock-panel')
        panel.get_by_role('button', name='Change Staff 01(test) on this session').click()
        page.get_by_role('menuitem', name='Mark absent · Sick').click()
        expect(panel).to_contain_text('the approver must confirm it')
        panel.get_by_role('button', name='Mark absent', exact=True).click()

        # Session panel footer: "Choose who supervises ..." stands FIRST (before "Replace ...")!
        foot_buttons = panel.locator('.pc-foot button')
        expect(foot_buttons.first).to_contain_text('Choose who supervises')
        expect(panel).to_contain_text('Supervision:')

        # Change list shows all 4 open points in canonical order (supervision first) and Send is enabled!
        page.locator('.pc-chip').click()
        changes = page.locator('.dock-panel.pc-panel')
        point_kinds = changes.locator('[data-open-point-kind]').evaluate_all(
            'els => els.map(e => e.getAttribute("data-open-point-kind"))'
        )
        assert point_kinds == ['supervision', 'team_lead', 'skill', 'place']
        send_btn = changes.get_by_role('button', name='Send 1 change for approval')
        expect(send_btn).to_be_enabled()
        send_btn.click()
        expect(page.locator('.pc-chip')).to_contain_text('waiting')
    finally:
        context.close()

    [change] = h.get('coordinator', f'/api/publications/{pub_id}/pending-changes')['changes']
    candidate_id = change['workspace_id']

    # 2. Approver opens the Approve dialog: sees all 4 points in exact order with NO "Accept all" shortcut!
    #    Rejecting one point returns the change to the coordinator.
    context, page = sign_in(browser, live_server, 'approver', DESKTOP, route=f'schedule/week/{day.isoformat()}?edit={candidate_id}')
    try:
        page.get_by_role('button', name=re.compile('^Approve')).first.click()
        dialog = page.locator('dialog[open]')
        expect(dialog).to_be_visible()
        open_section = dialog.locator('section[aria-label="Open points from absence"]')
        expect(open_section).to_be_visible()
        expect(open_section.get_by_role('button', name='Accept all')).to_have_count(0)
        kinds = open_section.locator('[data-open-point-kind]').evaluate_all(
            'els => els.map(e => e.getAttribute("data-open-point-kind"))'
        )
        assert kinds == ['supervision', 'team_lead', 'skill', 'place']

        submit_btn = dialog.locator('button[type="submit"]')
        expect(submit_btn).to_be_disabled()

        # Reject supervision with a reason and confirm the other 3 -> returns to coordinator!
        rows = open_section.locator('li[data-open-point-kind]')
        rows.nth(0).get_by_role('button', name='Reject').click()
        rows.nth(0).locator('textarea').fill('Arrange another supervisor first')
        for idx in (1, 2, 3):
            rows.nth(idx).get_by_role('button', name='Confirm').click()
        expect(submit_btn).to_be_enabled()
        submit_btn.click()
        dialog.get_by_role('button', name='Confirm decision?').click()
        expect(page.locator('.toast').filter(has_text='Returned to the coordinator')).to_be_visible()
    finally:
        context.close()

    # 3. Coordinator takes back and resubmits; Approver confirms all 4 one by one and publishes!
    pending = h.get('coordinator', f'/api/publications/{pub_id}/pending-changes')
    assert pending['changes'][0]['returned'] is not None
    withdrawn = h.command('coordinator', 'publication.changes.withdraw', {'reason': 'Resend urgent'},
                          target=pub_id, revision=pending['workspace']['revision'])
    resent = h.command('coordinator', 'publication.changes.submit', {'reason': 'No other supervisor available'},
                       target=pub_id, revision=withdrawn['workspace']['revision'])
    candidate2_id = resent['workspace']['id']

    context, page = sign_in(browser, live_server, 'approver', DESKTOP, route=f'schedule/week/{day.isoformat()}?edit={candidate2_id}')
    try:
        page.get_by_role('button', name=re.compile('^Approve')).first.click()
        dialog = page.locator('dialog[open]')
        open_section = dialog.locator('section[aria-label="Open points from absence"]')
        rows = open_section.locator('li[data-open-point-kind]')
        submit_btn = dialog.locator('button[type="submit"]')
        for idx in range(4):
            expect(submit_btn).to_be_disabled()
            rows.nth(idx).get_by_role('button', name='Confirm').click()
        expect(submit_btn).to_be_enabled()
        submit_btn.click()
        dialog.get_by_role('button', name='Confirm decision?').click()
        expect(page.locator('.toast').filter(has_text='Approved')).to_be_visible()
    finally:
        context.close()

    approved_ws = h.detail(candidate2_id)['workspace']
    assert approved_ws['status'] == 'approved'
    published_id = h.lifecycle(approved_ws, 'publish')['publication_id']

    # 4. Published schedule STILL shows the open place (never looks covered) and staff "Reported absent" shows at once!
    [new_duty] = h.get('coordinator', '/api/publications/' + published_id)['snapshot']['shifts']
    trainee_asg = next(p['id'] for p in new_duty['participants'] if p['person_id'] == trainee)
    identity(h, 'trainee_staff', ['staff'], trainee)
    h.command('trainee_staff', 'request.create', {
        'kind': 'absence_report', 'publication_id': published_id, 'assignment_id': trainee_asg,
        'category': 'sick', 'reason': 'Unwell today',
    })
    context, page = sign_in(browser, live_server, 'coordinator', DESKTOP)
    try:
        show(page, f'schedule/week/{day.isoformat()}')
        # Duty shows open place (never looks covered).
        expect(page.locator('#schedule-view .pchip.gap').first).to_contain_text('open place')
        page.locator(f'#schedule-view [data-person~="{trainee}"]:visible').first.click()
        panel = page.locator('.dock-panel')
        expect(panel).to_contain_text('reported absent')
    finally:
        context.close()
