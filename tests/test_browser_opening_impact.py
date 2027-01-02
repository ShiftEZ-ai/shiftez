"""The planner applies only the opening changes they saw, once and within the selected dates."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, planner_tool, sign_in  # noqa: F401
from .test_browser_schedule import show
from .test_opening_dates import command, populated, preview
from .test_series_reconciliation import REASON

pytestmark = pytest.mark.browser


def review(page, workspace):
    show(page, f"schedule/week/{workspace['starts_on']}?edit={workspace['id']}")
    planner_tool(page, 'Review opening hours…')
    dialog = page.get_by_role('dialog', name='Review opening hours', exact=True)
    apply = dialog.get_by_role('button', name='Apply to draft')
    expect(apply).to_be_disabled()
    dialog.get_by_label('Change reason').fill(REASON)
    return dialog, dialog.get_by_role('button', name='Calculate draft impact'), apply


def test_opening_review_single_day_all_series_one_explicit_save(browser, live_server, h):
    workspace, dates, calendar, (first, second, other) = populated(h)
    before = h.detail(workspace)['shifts']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        dialog, calculate, apply = review(page, workspace)
        sent = []

        def record(request):
            if request.url.endswith('/api/commands'):
                body = request.post_data_json
                # A background rota check may finish while the dialog is open or start after the edit.
                if body['kind'] == 'workspace.validate' or (body['kind'] == 'job.create' and body['payload']['kind'] == 'validation'):
                    return
                sent.append(body)

        page.on('request', record)
        calculate.click()
        expect(dialog).to_contain_text('4 to close')
        expect(apply).to_be_enabled()
        dialog.get_by_label('Until (included)').fill('2026-10-04')
        expect(apply).to_be_disabled()
        expect(dialog).not_to_contain_text('4 to close')
        with page.expect_response('**/api/planner/preview') as response:
            calculate.click()
        body = command(workspace, dates, calendar, until_on='2026-10-05')
        assert response.value.request.post_data_json == body
        plan = response.value.json()
        dialog.get_by_text('2 affected sessions', exact=True).click()
        for series in (first, second):
            row = dialog.get_by_role('row').filter(has_text=series['name'])
            expect(row).to_contain_text('recurring')
            expect(row).to_contain_text('4 Oct')
        expect(dialog).not_to_contain_text(other['name'])
        assert not sent and h.detail(workspace)['shifts'] == before
        apply.evaluate('button => {button.click(); button.click()}')
        expect(dialog).to_have_count(0)
        assert sent == [{**body, 'expected_fingerprint': plan['source_fingerprint']}]
        detail = h.detail(workspace)
        assert detail['workspace']['status'] == 'draft'
        assert {s['id'] for s in detail['shifts'] if s['cancelled']} == {r['shift_id'] for r in plan['opening_impact']}
    finally:
        context.close()


def test_review_only_and_stale_proposals_never_auto_apply(browser, live_server, h):
    workspace, dates, calendar, _ = populated(h)
    plan = preview(h, command(workspace, dates, calendar))
    rows = plan['opening_impact']
    for row in rows:
        row.update(action='review', reasons=['ASSIGNMENT_FIXED'])
        row['participants'][0].update(source='manual', fixed=True)
    rows[0].update(series_id=None, occurrence_on=None, reasons=['SERIES_LINEAGE_UNKNOWN'])
    rows[-1]['reasons'] = ['EXCEPTION', 'ASSIGNMENT_LOCKED']
    plan['counts'].update(closed_count=0, review_count=len(rows))
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        dialog, calculate, apply = review(page, workspace)
        page.route('**/api/planner/preview', lambda route: route.fulfill(json=plan), times=1)
        calculate.click()
        dialog.get_by_text('4 affected sessions', exact=True).click()
        expect(dialog).to_contain_text('manual')
        expect(dialog.get_by_text('Fixed', exact=True)).to_have_count(4)
        expect(dialog).to_contain_text('Original recurring session unknown')
        expect(dialog).to_contain_text('Exception')
        expect(dialog).to_contain_text('Locked')
        expect(apply).to_be_disabled()
        sent = []

        def stale(route):
            if route.request.post_data_json['kind'] != 'series.reconcile':
                return route.continue_()
            sent.append(route.request.post_data_json)
            route.fulfill(status=409, json={'error': {'code': 'STALE_PREVIEW', 'message': 'Review the changed calendar.'}})

        page.route('**/api/commands', stale)
        calculate.click()
        expect(apply).to_be_enabled()
        apply.click()
        expect(dialog).to_contain_text('Review the changed calendar.')
        expect(apply).to_be_disabled()
        expect(dialog).not_to_contain_text('4 affected sessions')
        assert len(sent) == 1
        assert h.detail(workspace)['workspace']['revision'] == workspace['revision']
    finally:
        context.close()


def test_empty_draft_after_rule_removal_and_incomplete_second_page(browser, live_server, h):
    from .test_date_set_calendars import date_set, opening
    from .test_resources_calendars import update
    from .test_series_date_effects import pattern

    dates = date_set(h)
    calendar = opening(h, dates)
    series = pattern(h, usual_assignees_fixed=False)
    workspace = h.command('coordinator', 'workspace.create', {'name': 'Omitted session',
        'starts_on': '2026-10-04', 'ends_on': '2026-10-05', 'series_ids': [series['id']]})['workspace']
    update(h, 'operating_calendars', calendar, definition={**calendar['definition'], 'date_set_rules': []})
    workspace = h.refresh_draft_baseline(workspace)
    assert not h.detail(workspace)['shifts']
    body = command(workspace, dates, calendar)
    item = dict(calendar_id=calendar['id'], date_set_id=dates['id'], occurrence_on=workspace['starts_on'],
                series_id=series['id'], shift_id=None, action='reopen', reasons=[],
                start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00', participants=[])
    plan = dict(preview=True, committed=False, source_revision=workspace['revision'], source_fingerprint='proof',
                validation=dict(valid=True, error_count=0, warning_count=0), opening_impact=[item],
                counts=dict(closed_count=0, reopened_count=1, review_count=0))
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        dialog, calculate, apply = review(page, workspace)
        dialog.get_by_label('Opening hours', exact=True).select_option(calendar['id'])
        dialog.get_by_label('Date set', exact=True).select_option(dates['id'])
        page.route('**/api/planner/preview', lambda route: route.fulfill(json=plan))
        with page.expect_response('**/api/planner/preview') as response:
            calculate.click()
        assert response.value.request.post_data_json == body
        expect(apply).to_be_enabled()
        plan['opening_impact'] = [dict(item, series_id=f'other-{i}') for i in range(20)] + [
            dict(item, participants=[dict(person_id=h.seed['people'][0], source='manual', fixed=False)])]
        plan['counts']['reopened_count'] = 21
        calculate.click()
        expect(dialog).to_contain_text('Incomplete opening review')
        expect(apply).to_be_disabled()
        expect(dialog).not_to_contain_text('1 to reopen')
        assert not h.detail(workspace)['shifts']
    finally:
        context.close()
