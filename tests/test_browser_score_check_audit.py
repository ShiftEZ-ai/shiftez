"""Score Check downloads and saved evidence through Chromium, including a file opened offline."""

import re
from datetime import date
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import score_check_parser as parser
from packages.domain.schedule_export import XLSX_MEDIA
from .test_browser import browser, live_server, navigate  # noqa: F401
from .test_browser_operator_governance_actions import command_response
from .test_browser_score_check import open_page, score_check_on, score_check_ready  # noqa: F401
from .test_client_score_check_report import assessment
from .test_score_check_benchmark import imported

pytestmark = pytest.mark.browser


def _download_and_fill_template(page, path, names):
    page.get_by_role('button', name='Template month').click()
    page.get_by_role('option', name='October 2026', exact=True).click()
    with page.expect_response('**/api/score-imports/template.xlsx?*') as response, page.expect_download() as download:
        page.get_by_role('button', name='Download template').click()
    assert response.value.ok and response.value.headers['content-type'] == XLSX_MEDIA
    query = parse_qs(urlsplit(response.value.url).query)
    assert query['starts_on'] == ['2026-10-01'] and query['ends_on'] == ['2026-11-01']
    assert download.value.suggested_filename.endswith('.xlsx')
    original = download.value.path()
    prepared = parser.prepare_score_check_file(original.read_bytes(), path.name)
    assert list(prepared.sheets) == ['Schedule', 'Reference']
    data, ref = prepared.sheets.values()
    assert [ref[i, 2] for i in range(2, 5)] == ['2026-10-01', '2026-11-01', 'recurring_series']
    assert {*names, data[2, 5], data[2, 6], data[2, 7]} <= set(ref.values())
    assert [data[i, 2] for i in range(2, 5)] == ['2026-10-04', '2026-10-05', '2026-10-06']
    assert data[1, 9] == 'person'
    # Edit only the two person cells. Leave the middle duty open and the Reference sheet intact.
    with ZipFile(original) as source, ZipFile(path, 'w') as edited:
        for part in source.infolist():
            if part.filename == 'xl/worksheets/sheet1.xml':
                sheet = parser._xml(source, part.filename)
                for cell, name in zip(('I2', 'I4'), names, strict=True):
                    sheet.find(f".//{{*}}c[@r='{cell}']/{{*}}is/{{*}}t").text = name
                content = ElementTree.tostring(sheet, encoding='utf-8')
            else:
                content = source.read(part)
            edited.writestr(part, content)


def _save_assessment(page, h, label, report):
    with page.expect_response(command_response('score_check.benchmark')) as response:
        page.get_by_role('button', name=label).click()
    assert response.value.ok
    saved = response.value.json()['benchmark']
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.BenchmarkResult, saved['id'])
        assert stored.workspace_ids == [side['workspace_id'] for side in report['sides']]
        assert stored.report['frontend'] == saved['frontend']
        assert stored.report['frontend']['sides'] == report['sides']
    expect(page.get_by_text('Assessment saved.', exact=True).last).to_be_visible()
    return saved['id']


def _check_rule(view, report, message):
    rule, = report['rules']
    assert rule['counts'][0] == 1 and rule['lost_points'][0] > 0
    row = view.locator('.bma-grid tr.warn')
    expect(row.locator('td > .bma-status.warn svg')).to_be_visible()
    expect(row.locator('td:nth-child(n+3)')).to_have_text([
        '—' if value is None else format(value, 'g')
        for pair in zip(rule['counts'], rule['lost_points'], strict=True) for value in pair])
    row.locator('summary').click()
    expect(row.get_by_text(message, exact=True).first).to_be_visible()


def _check_sessions(view, name, message):
    expect(view.locator('.bma-session:visible')).to_have_count(3)
    view.get_by_role('radio', name='Issues only').check()
    expect(view.locator('.bma-session:visible')).to_have_count(2)
    view.get_by_role('radio', name='Open gaps').check()
    expect(view.locator('.bma-session:visible')).to_have_count(1)
    expect(view.locator('.bma-session.open:visible summary .bma-status.gap svg')).to_be_visible()
    view.get_by_role('radio', name='All sessions').check()
    flagged = view.locator('.bma-session.issue:visible').filter(has_text=name)
    expect(flagged.locator('summary .bma-status.warn svg')).to_be_visible()
    flagged.locator('summary').click()
    expect(flagged.get_by_text(message, exact=True)).to_be_visible()
    flagged.locator('summary').click()


def _check_offline(page, path, report, name, message):
    errors = []
    page.on('console', lambda msg: errors.append(msg.text) if msg.type == 'error' else None)
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.goto(path.as_uri())
    expect(page.locator('script, [src], [href], [style]')).to_have_count(0)
    expect(page.locator('meta[http-equiv="Content-Security-Policy"]')).to_have_attribute(
        'content', "default-src 'none'; style-src 'unsafe-inline'")
    expect(page.locator('header')).to_contain_text('Complete sessions')
    sides = report['sides']
    solver = sides[1]['solver_evidence']
    expect(page.locator('article b')).to_have_text([format(side['score'], 'g') for side in sides])
    expect(page.locator('.bma-solver .bma-status')).to_have_text(solver['status'])
    losses = [abs(part['value']) for pair in zip(*(s['parts'] for s in sides), strict=True)
              for part in pair if part['value'] is not None]
    assert any(losses) and page.locator('progress').evaluate_all('bars => bars.map(b => b.value)') == losses
    expect(page.get_by_role('heading', name='Provenance')).to_be_visible()
    facts = page.locator('section.bma .bma-facts')
    expect(facts).to_contain_text(report['provenance']['common_inputs_fingerprint'])
    expect(facts).to_contain_text(solver['job_id'])

    page.get_by_role('radio', name='Your rota', exact=True).check()
    expect(page.locator('.bma-sides>section:visible h3')).to_have_text('Your rota')
    _check_sessions(page, name, message)
    page.get_by_role('radio', name='Auto-schedule', exact=True).check()
    expect(page.locator('.bma-sides>section:visible h3')).to_have_text('Rota')
    expect(page.locator('.bma-session:visible')).to_have_count(3)
    rules = page.locator('.bma-filter.rules')
    rules.get_by_role('radio', name='Mandatory').check()
    expect(page.locator('.bma-grid tr.warn')).to_be_hidden()
    rules.get_by_role('radio', name='Advisory').check()
    _check_rule(page, report, message)
    findings = page.locator('.bma-filter.findings')
    for label, shown, hidden in [('Mandatory', 'must', 'warn'), ('Advisory', 'warn', 'must')]:
        findings.get_by_role('radio', name=label).check()
        expect(page.locator(f'.bma-filter.findings ~ section .bma-finding.{shown}').first).to_be_visible()
        expect(page.locator(f'.bma-filter.findings ~ section .bma-finding.{hidden}:visible')).to_have_count(0)
    page.get_by_role('radio', name='Open gaps').check()
    rules.get_by_role('radio', name='Mandatory').check()
    page.emulate_media(media='print')
    expect(page.locator('.bma-filter:visible')).to_have_count(0)
    expect(page.locator('.bma-session:visible')).to_have_count(6)
    expect(page.locator('.bma-grid tr.warn')).to_be_visible()
    expect(page.locator('.bma-session').first.get_by_text(message, exact=True)).to_be_visible()
    assert errors == []


def test_live_template_roundtrip_audit_autoschedule_and_offline_html_report(browser, live_server, h, tmp_path):
    """Follow actual workbook demand and evidence through the worker, file export and saved assessment."""
    from apps.worker.main import process_one

    score_check_ready(h)
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        department.generation_defaults = {**(department.generation_defaults or {}), 'search_minutes': 1,
                                          'stop_without_improvement_seconds': 1}
        db.add(m.RecurringSeries(department_id=department.id, name='Live template series',
            starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 7), assignment_type_id=h.seed['type'],
            location_id=h.seed['locations'][0], definition={'anchor': '2026-01-04', 'timezone': 'Etc/GMT-2',
                'days': [{'weekday': d, 'start_time': '08:00', 'end_time': '12:00'} for d in (6, 0, 1)],
                'service_ids': h.seed['services'][:1]}))
        names = [db.get(m.Person, pid).display_name for pid in h.seed['people'][:2]]
    h.policy({'kind': 'max_hours', 'hours': 1, 'window': 'week'}, {'person_id': h.seed['people'][0]}, severity='advisory')
    context, page = open_page(browser, live_server, 'coordinator', route='schedule/benchmark/upload')
    try:
        main = page.locator('#main')
        path = tmp_path / 'rota.xlsx'
        _download_and_fill_template(page, path, names)
        with page.expect_response('**/api/score-imports') as uploaded:
            main.locator('input[type=file]').set_input_files(path)
        value = uploaded.value.json()
        source, = value['sources']
        assert not value['profile_id'] and source['coverage_basis'] == 'complete_sessions'
        with transaction(h.app.state.engine) as db:
            reading = db.get(m.ImportSource, source['id']).extraction
            assert reading['warnings'] == reading['unparsed'] == []
            assert len(reading['sessions']) == 3 and len(reading['assignments']) == 2

        page.get_by_role('button', name='Continue').click()
        alarms = main.get_by_role('region', name='Missing from their files').get_by_role('button', name='Acknowledge')
        expect(alarms.first).to_be_visible()
        for remaining in reversed(range(alarms.count())):
            alarms.first.click()
            expect(alarms).to_have_count(remaining)
        expect(main.locator('#bm-alarms')).to_have_text('All acknowledged')
        with page.expect_response('**/api/benchmark?workspace=*') as audit:
            page.get_by_role('button', name='Save as draft').click()
        report = audit.value.json()
        manual, = report['sides']
        draft = manual['workspace_id']
        expect(page).to_have_url(re.compile(r'#schedule/benchmark/compare\?draft=' + draft))
        assert report['coverage_basis'] == 'complete_sessions'
        assigned, gap, clear = manual['schedule_sessions']
        assert assigned['people'] == names[:1] and assigned['advisory_count'] == 1
        assert gap['people'] == [] and gap['open_places'] == 1
        assert clear['people'] == names[1:]
        message = manual['finding_details'][assigned['finding_indices'][0]]['message']
        expect(main.locator('.bm-score')).to_have_text(format(manual['score'], 'g'))
        expect(main.get_by_text('Complete sessions', exact=True)).to_be_visible()
        panel = main.get_by_role('tabpanel')
        main.get_by_role('tab', name='Schedule', exact=True).click()
        _check_sessions(panel, names[0], message)
        main.get_by_role('tab', name=re.compile('^Rules')).click()
        _check_rule(panel, report, message)
        _save_assessment(page, h, 'Save snapshot', report)

        with page.expect_response(command_response('score_check.auto')) as queued:
            page.get_by_role('button', name='Auto-schedule now').click()
        reply = queued.value.json()
        auto, job_id = reply['workspace'], reply['job']['id']
        page.wait_for_url(re.compile(r'#schedule/.*edit=' + auto['id']))
        assert process_one(h.app.state.engine, solver_workers=1, settings=h.settings)
        h.command('coordinator', 'generation.apply', {'workspace_id': auto['id'], 'job_id': job_id,
                  'reason': 'Live browser audit'}, revision=auto['revision'])
        with transaction(h.app.state.engine) as db:
            status = db.get(m.Job, job_id).result['solver_status']
        assert status in {'OPTIMAL', 'FEASIBLE'}
        with page.expect_response('**/api/benchmark?workspace=*') as compared:
            navigate(page, 'schedule/benchmark/compare?draft=' + draft)
        live = compared.value.json()
        yours, generated = live['sides']
        assert yours['schedule_sessions'] == manual['schedule_sessions']
        assert generated['workspace_id'] == auto['id'] and len(generated['schedule_sessions']) == 3
        assert generated['solver_evidence']['job_id'] == job_id and generated['solver_evidence']['status'] == status
        scores = [format(side['score'], 'g') for side in live['sides']]
        duel = main.get_by_role('region', name='Your rota compared with Rota')
        expect(duel.locator('.bm-score')).to_have_text(scores)
        expect(duel.locator('.bma-solver .bma-status')).to_have_text(status)
        main.get_by_role('tab', name='Schedule', exact=True).click()
        expect(panel.locator('.bma-sides>section h3')).to_have_text(['Your rota', 'Rota'])
        for i in range(2):
            expect(panel.locator('.bma-sides>section').nth(i).locator('.bma-session:visible')).to_have_count(3)
        main.get_by_role('tab', name=re.compile('^Rules')).click()
        _check_rule(panel, live, message)
        result_id = _save_assessment(page, h, 'Save assessment', live)

        with page.expect_download() as exported:
            page.get_by_role('button', name='Export HTML report').click()
        html_path = tmp_path / 'live-report.html'
        exported.value.save_as(html_path)
        with browser.new_context(offline=True) as offline:
            _check_offline(offline.new_page(), html_path, live, names[0], message)

        page.get_by_role('button', name='Past assessments').click()
        history = page.locator('.bm-history-row')
        expect(history).to_have_count(2)
        history.first.get_by_role('button', name='Open').click()
        expect(page).to_have_url(re.compile(r'#schedule/benchmark/compare\?result=' + result_id + '$'))
        expect(main).to_contain_text('Saved assessment')
        expect(duel.locator('.bm-score')).to_have_text(scores)
        expect(duel.locator('.bma-solver .bma-status')).to_have_text(status)
        expect(main.get_by_role('button', name='Save assessment')).to_have_count(0)
    finally:
        context.close()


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
    auto = h.command('coordinator', 'score_check.auto', {'workspace_id': source['id']},
                     revision=source['revision'])['workspace']
    saved = h.command('coordinator', 'score_check.benchmark', {'workspace_ids': [source['id'], auto['id']]})['benchmark']
    # Pin a saved projection with known evidence, independent of current validation and solver choices.
    report = assessment()
    report['sides'][0]['workspace_id'] = source['id']
    report['sides'].append({**report['sides'][0], 'origin': 'auto', 'workspace_id': auto['id'],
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


def test_fix_an_unreadable_open_session_through_check_and_save(browser, live_server, h):
    score_check_ready(h)
    with transaction(h.app.state.engine) as db:
        location = db.get(m.Location, h.seed['locations'][0]).name
        service = db.get(m.Service, h.seed['services'][0]).name
        duty = db.get(m.AssignmentType, h.seed['type']).name
    contents = (f'session_id,date,start,end,duty_type,location,services,person\n'
                f'S1,2026-10-05,08:00,12:00,{duty},{location},{service},Staff 01(test)\n'
                f'S2,unclear,13:00,17:00,{duty},{location},{service},\n')
    context, page = open_page(browser, live_server, 'coordinator', route='schedule/benchmark/upload')
    try:
        main = page.locator('#main')
        with page.expect_response('**/api/score-imports') as uploaded:
            main.locator('input[type=file]').set_input_files(
                {'name': 'sessions.csv', 'mimeType': 'text/csv', 'buffer': contents.encode()})
        assert uploaded.value.ok, uploaded.value.text()
        page.get_by_role('button', name='Continue').click()
        main.get_by_role('button', name='Fix…').click()
        form = page.locator('.bm-cell-form')
        form.get_by_label('Session ID').fill('S2')
        form.get_by_label('Date', exact=True).fill('5 Oct 2026')
        form.get_by_label('Start', exact=True).fill('13:00')
        form.get_by_label('End', exact=True).fill('17:00')
        for label, choice in [('Duty code', duty), ('Location', location), ('Services', service)]:
            form.get_by_role('button', name=re.compile('^' + label + ':')).click()
            page.get_by_role('option', name=choice, exact=True).click()
        page.keyboard.press('Escape')
        with page.expect_response(command_response('score_import.decide')) as confirmed:
            form.get_by_role('button', name='Confirm').click()
        assert confirmed.value.ok, confirmed.value.text()
        reading = confirmed.value.request.post_data_json['payload']['decision']['reading']
        assert reading['session_id'] == 'S2' and not reading['person'] and reading['services'] == [service]
        expect(form).to_be_hidden()
        alarms = main.get_by_role('button', name='Acknowledge', exact=True)
        expect(alarms.first).to_be_visible()
        for remaining in reversed(range(alarms.count())):
            alarms.first.click()
            expect(alarms).to_have_count(remaining)
        with page.expect_response('**/api/benchmark?workspace=*') as audit:
            page.get_by_role('button', name='Save as draft').click()
        original, fixed = audit.value.json()['sides'][0]['schedule_sessions']
        assert original['people'] == ['Staff 01(test)']
        assert fixed['people'] == [] and fixed['open_places'] == 1 and fixed['location'] == location
    finally:
        context.close()
