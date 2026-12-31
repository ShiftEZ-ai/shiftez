"""Score Check downloads and saved evidence through Chromium, including a file opened offline."""

import re
from datetime import date
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from .test_browser import browser, live_server, navigate  # noqa: F401
from .test_browser_operator_governance_actions import command_response
from .test_browser_score_check import open_page, score_check_on, score_check_ready  # noqa: F401
from .test_client_score_check_report import assessment
from .test_score_check_benchmark import imported

pytestmark = pytest.mark.browser


def test_template_month_single_audit_and_save_snapshot(browser, live_server, h):
    score_check_ready(h)
    source = imported(h)
    live = h.get('coordinator', '/api/benchmark?workspace=' + source['id'])
    context, page = open_page(browser, live_server, 'coordinator', route='schedule/benchmark/upload')
    try:
        # Exercise the client's attachment handling independently of the workbook generator.
        page.route('**/api/score-imports/template.xlsx?*', lambda route: route.fulfill(
            headers={'Content-Disposition': 'attachment; filename="template.xlsx"'}, body=b'test workbook'))
        page.get_by_role('button', name=re.compile('^Template month')).click()
        month = page.get_by_role('option').first
        selected = month.inner_text()
        month.click()
        with page.expect_request('**/api/score-imports/template.xlsx?*') as request, page.expect_download() as download:
            page.get_by_role('button', name='Download template').click()
        dates = parse_qs(urlsplit(request.value.url).query)
        start, end = (date.fromisoformat(dates[k][0]) for k in ('starts_on', 'ends_on'))
        assert start.strftime('%B %Y') in selected and start.day == end.day == 1 and 28 <= (end - start).days <= 31
        assert download.value.suggested_filename == 'template.xlsx'
        navigate(page, 'schedule/benchmark/compare?draft=' + source['id'])
        expect(page.locator('.bm-score')).to_have_text(format(live['sides'][0]['score'], 'g'))
        for action in ('Auto-schedule now', 'Audit rules', 'Save snapshot'):
            expect(page.get_by_role('button', name=action)).to_be_visible()
        expect(page.locator('.bm-col [style]')).to_have_count(0)
        with page.expect_download() as exported:
            page.get_by_role('button', name='Export HTML report').click()
        assert exported.value.suggested_filename == 'score-check-' + live['period_start'] + '.html'
        assert 'Rota audit' in exported.value.path().read_text()
        with page.expect_response(command_response('score_check.benchmark')) as saved:
            page.get_by_role('button', name='Save snapshot').click()
        assert saved.value.ok and saved.value.request.post_data_json['payload'] == {'workspace_ids': [source['id']]}
        expect(page.get_by_text('Assessment saved.', exact=True)).to_be_visible()
        page.get_by_role('button', name='Past assessments').click()
        page.locator('.bm-history-row').get_by_role('button', name='Open').click()
        expect(page).to_have_url(re.compile(r'compare\?result='))
        expect(page.locator('.bm-col')).to_contain_text('Saved assessment')
        expect(page.get_by_role('button', name='Save snapshot')).to_have_count(0)
    finally:
        context.close()


def test_reviewer_can_inspect_and_filter_saved_evidence_in_app_and_offline(browser, live_server, h, tmp_path):
    score_check_ready(h)
    source = imported(h)
    saved = h.command('coordinator', 'score_check.benchmark', {'workspace_ids': [source['id']]})['benchmark']
    # Pin a saved projection with known evidence, independent of current validation and solver choices.
    report = assessment()
    report['sides'].append({**report['sides'][0], 'origin': 'auto', 'workspace_id': 'second',
                            'solver_evidence': dict(source='auto', status='FEASIBLE', stop_reason='Time limit')})
    for rule in report['rules']:
        rule.update(counts=[1, 1], lost_points=[1.25, 2.5])
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.BenchmarkResult, saved['id']).report = {**saved, 'frontend': report}
    context, page = open_page(browser, live_server, 'approver', route='schedule/benchmark/compare')
    try:
        page.get_by_role('button', name='Past assessments').click()
        row = page.locator('.bm-history-row')
        with page.expect_download() as download:
            row.get_by_role('button', name='Export HTML').click()
        path = tmp_path / 'audit.html'
        download.value.save_as(path)
        row.get_by_role('button', name='Open').click()
        expect(page.locator('.bm-duel')).to_contain_text('FEASIBLE')
        expect(page.get_by_role('button', name='Save assessment')).to_have_count(0)
        offline = context.new_page()
        offline.goto(path.as_uri())
        expect(offline.locator('script, [src], [href], [style]')).to_have_count(0)
        expect(offline.locator('progress').first).to_have_attribute('value', '7.25')
        for view in (page, offline):
            if view == page:
                page.get_by_role('tab', name='Schedule', exact=True).click()
            view.get_by_role('radio', name='Issues only').check()
            view.get_by_role('radio', name='Your rota', exact=True).check()
            expect(view.locator('.bma-session:visible')).to_have_count(1)
            session = view.locator('.bma-session:visible')
            expect(session.locator('summary svg').first).to_be_visible()
            session.locator('summary').click()
            expect(session.get_by_text('Needs <12 hours')).to_be_visible()
            if view == page:
                page.get_by_role('tab', name=re.compile('^Rules')).click()
            view.locator('.bma-filter.rules').get_by_role('radio', name='Mandatory').check()
            expect(view.locator('.bma-grid tr.warn')).to_be_hidden()
            rule = view.locator('.bma-grid tr.must')
            expect(rule).to_contain_text('1.25')
            rule.locator('summary').click()
            expect(rule.get_by_text('Needs <12 hours').first).to_be_visible()
            if view == page:
                page.get_by_role('tab', name='Findings').click()
            view.locator('.bma-filter.findings').get_by_role('radio', name='Advisory').check()
            expect(view.locator('.bma-filter.findings ~ section .bma-finding:visible')).to_have_count(2)
            expect(view.locator('.bma-filter.findings ~ section .bma-finding:visible').first).to_contain_text('Another duty')
        offline.emulate_media(media='print')
        expect(offline.locator('.bma-session:visible')).to_have_count(4)
        expect(offline.locator('.bma-filter:visible')).to_have_count(0)
    finally:
        context.close()
