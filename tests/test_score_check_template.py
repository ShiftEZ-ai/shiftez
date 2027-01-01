"""Demand survives download, Check, Save and the comparison draft."""
from dataclasses import replace
from datetime import date
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api import models as m, snapshots
from apps.api.db import transaction
from apps.api.services import score_check_benchmark as benchmark
from apps.api.services import score_check_parser as parser
from packages.contracts import schemas as s
from packages.domain.schedule_export import XLSX_MEDIA
from .governance_support import identity
from .test_score_check import foreign_catalogues
from .test_score_check_benchmark import actor
from .test_score_check_frontend_api import change, check, current, decide, dto
from .test_score_check_matches import matches
from .test_score_check_parser import extract, workbook
from .unit_seed import fast_publish, fast_shift, fast_workspace

PATH = '/api/score-imports/template.xlsx?starts_on=2026-10-04&ends_on=2026-10-11'
HEADER = 'session_id,date,start,end,duty_type,location,services,state,person,overtime,team_lead'
ROW = 'S001,2026-10-04,08:00,12:00,Consultation,Room,Clinic,scheduled,Alex,no,yes'


def download(h, query=''):
    response = h.client('coordinator').get(PATH + query)
    assert response.status_code == 200, response.text
    assert response.headers['content-type'] == XLSX_MEDIA
    return parser.prepare_score_check_file(response.content, 'schedule.xlsx')


def upload(h, *files):
    response = h.client('coordinator').post('/api/score-imports', headers={'idempotency-key': str(uuid4())},
        files=[('files', file) for file in files])
    assert response.status_code == 200, response.text
    return dto(response.json())


def test_template_scope_and_period(h):
    assert h.get('coordinator', PATH, status=404)['error']['code'] == 'SCORE_CHECK_DISABLED'
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).score_check_enabled = True
    with TestClient(h.app, base_url=h.settings.public_origin) as client:
        assert client.get(PATH).status_code == 401
    h.get('staff', PATH, status=403)
    for end in ('2026-10-04', '2027-01-06'):
        assert h.get('coordinator', PATH.replace('2026-10-11', end), status=422)['error']['code'] == 'TEMPLATE_PERIOD'
    department = foreign_catalogues(h)['department']
    identity(h, 'other-coordinator', ['coordinator'], department=department)
    w = fast_shift(h, fast_workspace(h))['workspace']
    h.get('other-coordinator', PATH + '&workspace_id=' + w['id'], status=404)
    pub = fast_publish(h, w)['publication_id']
    h.get('other-coordinator', PATH + '&publication_id=' + pub, status=404)
    assert 'Foreign department staff' not in download(h).text


@pytest.mark.usefixtures('score_check_enabled')
def test_seed_precedence_and_local_clocks(h):
    w = fast_shift(h, fast_workspace(h))['workspace']
    pub = fast_publish(h, w)['publication_id']
    w = fast_workspace(h, 'Alternative')
    fast_shift(h, w, start='2026-10-05T00:30:00+02:00', end='2026-10-05T04:30:00+02:00')
    for query in ('', '&publication_id=' + pub):
        prepared = download(h, query)
        assert prepared.sheets['Reference'][4, 2] == 'publication'
        assert prepared.sheets['Schedule'][2, 3] == '08:00'
        assert (2, 9) not in prepared.sheets['Schedule']
    prepared = download(h, '&workspace_id=' + w['id'] + '&publication_id=' + pub)
    assert prepared.sheets['Reference'][4, 2] == 'workspace'
    assert [prepared.sheets['Schedule'][2, c] for c in range(1, 5)] == ['S001', '2026-10-05', '00:30', '04:30']
    assert download(h, '&workspace_id=' + w['id']).sheets == prepared.sheets
    with transaction(h.app.state.engine, write=True) as db:
        shift = db.scalar(select(m.Shift).where(m.Shift.workspace_id == w['id']))
        shift.cancelled, shift.cancellation_reason = True, 'Synthetic closure'
    cancelled = download(h, '&workspace_id=' + w['id'])
    assert cancelled.sheets['Schedule'][2, 8] == 'cancelled'
    assert cancelled.sheets['Reference'][5, 2] != prepared.sheets['Reference'][5, 2]


@pytest.mark.usefixtures('score_check_enabled')
def test_recurring_and_blank(h):
    blank = download(h)
    assert blank.sheets['Reference'][4, 2] == 'blank'
    assert len(blank.sheets['Schedule']) == 12
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RecurringSeries(department_id=h.seed['department_id'], name='Synthetic series',
            starts_on=date(2026, 10, 5), ends_on=date(2026, 10, 6), assignment_type_id=h.seed['type'],
            location_id=h.seed['locations'][0], definition={'anchor': '2026-01-05', 'timezone': 'Etc/GMT-2',
                'days': [{'weekday': d, 'start_time': '08:00', 'end_time': '12:00'} for d in (0, 1)],
                'service_ids': h.seed['services'][:1], 'default_person_ids': h.seed['people'][:1]}))
    parsed = parser.parse_score_check_file(download(h))
    assert parsed['files'][0]['seed_basis'] == 'recurring_series'
    session, = parsed['sessions']
    assert (session['date'], session['start'], session['end']) == ('2026-10-05', '08:00', '12:00')
    assert not parsed['assignments']


@pytest.mark.usefixtures('score_check_enabled')
def test_template_round_trip_preserves_demand(h):
    typ = h.configure('assignment_types', {'name': 'Synthetic shared duty', 'starts_on': '2020-01-01',
        'definition': {'allow_shared_services': True, 'shared_duty_reason': 'Synthetic common duty',
                       'requirements': [{'minimum': 1, 'maximum': 3}],
                       'default_timing': {'start_time': '08:00', 'end_time': '12:00'}}})['record']
    w = fast_shift(h, fast_workspace(h), typ=typ['id'])['workspace']
    prepared = download(h, '&workspace_id=' + w['id'])
    assert list(prepared.sheets) == ['Schedule', 'Reference']
    data, ref = prepared.sheets.values()
    assert [data[1, c] for c in range(1, 13)] == [*HEADER.split(','), 'end_date']
    assert [ref[i, 2] for i in range(1, 5)] == ['1', '2026-10-04', '2026-10-11', 'workspace']
    assert len(ref[5, 2]) == 64
    assert {'People', 'Duty Types', 'Locations', 'Services / Clinics', typ['name'], data[2, 6], data[2, 7],
            '08:00', '12:00', 'Staff 01(test)', 'Staff 02(test)'} <= set(ref.values())
    with transaction(h.app.state.engine) as db:
        other = db.get(m.Service, h.seed['services'][1]).name
    data[2, 9] = 'Staff 01(test)'
    for i, (sid, day, person) in enumerate([('S002', 5, 'Staff 01(test)'), ('S002', 5, 'Staff 02(test)'),
            ('S003', 6, ''), ('S004', 7, ''), ('', 8, 'Staff 01(test)')], 3):
        for c in range(3, 9):
            data[i, c] = data[2, c]
        data[i, 1], data[i, 2], data[i, 9] = sid, f'2026-10-{day:02}', person
    data[3, 7] = data[4, 7] = data[2, 7] + '; ' + other
    data[3, 10], data[4, 11], data[6, 8] = 'yes', 'yes', 'cancelled'
    contents = workbook({sheet: {f'{parser._column(c)}{r}': v for (r, c), v in cells.items()}
                         for sheet, cells in prepared.sheets.items()})
    value = upload(h, ('rota.xlsx', contents, XLSX_MEDIA))
    source, = value['sources']
    assert source['coverage_basis'] == value['coverage_basis'] == 'complete_sessions'
    assert source['period_start'] == '2026-10-04' and source['period_end'] == '2026-10-11'
    with transaction(h.app.state.engine) as db:
        reading = db.get(m.ImportSource, source['id']).extraction
        assert not reading['warnings'] and not reading['unparsed']
        assert reading['files'][0]['seed_fingerprint'] == ref[5, 2]
        assert len(reading['sessions']) == 5 and len(reading['assignments']) == 4
    approved = matches(h, value)['items']
    assert {x['kind'] for x in approved} == {'duty_code', 'clinic', 'person', 'location'}
    assert all(x['confidence'] == 1 for x in approved)
    alarms = check(h, value)['items']
    assert all(item['section'] == 'missing' for item in alarms)
    assert any(item['kind'] == 'session' and '2026-10-06' in item['as_written'] for item in alarms)
    for item in alarms:
        decide(h, value, item, {'kind': 'acknowledge'})
        value = current(h, value)
    saved = change(h, value, 'save')['workspace_id']
    with transaction(h.app.state.engine, write=True) as db:
        manual = snapshots.workspace_shifts(db, saved)
        assert [len(r['participants']) for r in manual] == [1, 2, 0, 0, 1]
        assert [r['cancelled'] for r in manual] == [False, False, False, True, False]
        assert set(manual[1]['service_ids']) == set(h.seed['services'][:2])
        assert {(p['overtime'], p['team_lead'], p['source']) for p in manual[1]['participants']} == {
            (True, False, 'import'), (False, True, 'import')}
        rota = db.get(m.Workspace, saved)
        assert any(f['code'] == 'COVERAGE_GAP' and f['shift_id'] == manual[2]['id'] for f in rota.validation['findings'])
        request = s.Command(kind='score_check.auto', payload={'workspace_id': saved}, expected_revision=rota.revision)
        auto = benchmark.create_auto_draft(db, actor(h), request, replace(h.settings, generation_engine='cp_sat'))
        copied = snapshots.workspace_shifts(db, auto['workspace']['id'])
        assert list(map(benchmark.session_key, manual)) == list(map(benchmark.session_key, copied))
        assert all(not r['participants'] for r in copied)


@pytest.mark.usefixtures('score_check_enabled', 'cp_sat_engine')
def test_publication_template_audits_whole_rota_without_changing_amendment_check(h):
    publication = fast_publish(h, fast_shift(h, fast_workspace(h))['workspace'])['publication_id']
    prepared = download(h)
    assert prepared.sheets['Reference'][4, 2] == 'publication'
    prepared.sheets['Schedule'][2, 9] = 'Staff 01(test)'
    contents = workbook({sheet: {f'{parser._column(c)}{r}': v for (r, c), v in cells.items()}
                         for sheet, cells in prepared.sheets.items()})
    value = upload(h, ('published.xlsx', contents, XLSX_MEDIA))
    for item in check(h, value)['items']:
        decide(h, value, item, {'kind': 'acknowledge'})
        value = current(h, value)
    draft = change(h, value, 'save')['workspace_id']
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft)
        revision, original = workspace.revision, workspace.validation
        assert original['scope'] == 'published_changes' and 'score' not in original
    live = h.get('coordinator', '/api/benchmark?workspace=' + draft)
    assert live['coverage_basis'] == 'complete_sessions'
    assert live['provenance']['baseline_publication_id'] == publication
    assert live['sides'][0]['score'] is not None
    auto = h.command('coordinator', 'score_check.auto', {'workspace_id': draft}, revision=revision)['workspace']
    saved = h.command('coordinator', 'score_check.benchmark', {'workspace_ids': [draft, auto['id']]})['benchmark']
    manual, empty = saved['frontend']['sides']
    assert manual['score'] == live['sides'][0]['score'] and manual['not_covered'] == 0
    assert empty['score'] < manual['score'] and empty['not_covered'] == 1
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Workspace, draft).validation == original
        assert db.get(m.Workspace, auto['id']).validation['scope'] == 'published_changes'


@pytest.mark.parametrize('old,new', [('08:00', '09:00'), ('Room', 'Elsewhere'), ('Clinic', 'Other'),
    ('scheduled', 'cancelled'), ('Consultation', 'Duty'), ('10-04', '10-05'), ('12:00', '13:00')])
def test_repeated_session_conflicts(old, new):
    result = extract('\n'.join([HEADER, ROW, ROW.replace(old, new).replace('Alex', 'Sam')]))
    assert len(result['sessions']) == len(result['assignments']) == 1
    assert 'disagrees' in result['unparsed'][0]['reason']


def test_canonical_rejections_and_adhoc_identity():
    adhoc = ROW.replace('S001', '')
    result = extract('\n'.join([HEADER, adhoc, adhoc, adhoc.replace('scheduled', 'bad'), adhoc.replace('Alex', 'Bea')]))
    assert [r['cell_ref'] for r in result['unparsed']] == ['CSV!I3', 'CSV!H4']
    session, = result['sessions']
    assert all(a['session_id'] == session['session_id'] for a in result['assignments'])
    assert len(result['assignments']) == 2 and session['cell_ref'] == 'CSV!E2'
    with pytest.raises(parser.ScoreCheckParseError, match='Reference'):
        parser.parse_score_check_file(workbook({'Reference': {'A1': 'shiftez_template_version', 'B1': '0'}}), 'a.xlsx')


@pytest.mark.usefixtures('score_check_enabled')
def test_independent_location_and_service_decisions_and_mixed_sources(h):
    other = foreign_catalogues(h)
    row = ROW.replace('Consultation', 'Clinical review session').replace('Alex', 'Staff 01(test)')
    legacy = b'Person,Date,Code,Clinic,Start,End\nStaff 02(test),2026-10-05,Clinical review session,Continuity clinic,08:00,12:00'
    value = upload(h, ('schedule.csv', (HEADER + '\n' + row).encode(), 'text/csv'), ('old.csv', legacy, 'text/csv'))
    parsed = s.ScoreImport.model_validate(value)
    assert parsed.coverage_basis == 'assignments_only'
    assert {src.coverage_basis for src in parsed.sources} == {'complete_sessions', 'assignments_only'}
    items = check(h, value)['items']
    location = next(i for i in items if i['kind'] == 'location')
    assert decide(h, value, location, {'kind': 'match', 'target_id': other['location_id']},
                  status=404)['error']['code'] == 'NOT_FOUND'
    for item in items:
        if item['kind'] == 'location':
            decision = {'kind': 'match', 'target_id': h.seed['locations'][0]}
        elif item['kind'] == 'clinic' and item['as_written'] == 'Clinic':
            assert item['location_required'] is False
            decision = {'kind': 'match', 'target_id': h.seed['services'][0]}
        elif item['kind'] == 'clinic':
            decision = {'kind': 'confirm', 'location_id': h.seed['locations'][0]}
        else:
            continue
        decide(h, value, item, decision)
        value = current(h, value)
    for item in check(h, value)['items']:
        if item['section'] == 'missing':
            decide(h, value, item, {'kind': 'acknowledge'})
            value = current(h, value)
    saved = change(h, value, 'save')['workspace_id']
    with transaction(h.app.state.engine) as db:
        rows = snapshots.workspace_shifts(db, saved)
        assert len(rows) == 2 and all(r['location_id'] == h.seed['locations'][0] for r in rows)
        assert all(r['service_ids'] == h.seed['services'][:1] for r in rows)


def test_legacy_location_and_explicit_service_namespaces_do_not_overlap():
    legacy = extract('Person,Date,Code,Location\nAlex,2026-10-04,AM,Ward')
    assert legacy['coverage_basis'] == 'assignments_only' and legacy['assignments'][0]['clinic'] == 'Ward'
    result = extract('date,duty_type,location,services,state\n2026-10-04,AM,Clinic,Room,',
                     locations=[{'id': 'r', 'name': 'Room'}], clinics=[{'id': 'c', 'name': 'Clinic'}])
    assert result['coverage_basis'] == 'complete_sessions' and not result['assignments']
    assert result['sessions'][0]['state'] == 'scheduled'
    assert not result['locations'][0]['suggested_location_id'] and not result['clinics'][0]['suggested_service_id']
    assert result['locations'][0]['confidence'] == result['clinics'][0]['confidence'] == 0


def test_reference_sheet_with_duties_cannot_be_ignored():
    schedule = {'A1': 'session_id', 'B1': 'date', 'C1': 'duty_type',
                'A2': 'S1', 'B2': '2026-10-04', 'C2': 'Day'}
    second = {**schedule, 'A2': 'S2'}
    result = parser.parse_score_check_file(workbook({'Schedule': schedule, 'Reference': second}), 'test.xlsx')
    assert [row['session_id'] for row in result['sessions']] == ['S1', 'S2']
    marked = {'A1': 'shiftez_template_version', 'B1': '1', 'A2': 'period_start', 'B2': '2026-10-04',
              'A3': 'period_end', 'B3': '2026-10-11', 'A4': 'seed_basis', 'B4': 'blank',
              'A5': 'seed_fingerprint', 'B5': 'f' * 64, 'A7': 'S2', 'B7': '2026-10-05', 'C7': 'Night'}
    with pytest.raises(parser.ScoreCheckParseError, match='Reference'):
        parser.parse_score_check_file(workbook({'Schedule': schedule, 'Reference': marked}), 'test.xlsx')


def test_legacy_duty_type_location_still_matches_a_service():
    reading = extract('Person,Date,Duty Type,Location\nAlex,2026-10-04,Day,Clinic',
                      clinics=[{'id': 'service', 'kind': 'service', 'name': 'Clinic'}])
    assert reading['coverage_basis'] == 'assignments_only'
    assert reading['files'][0]['layout'] == 'sessions_list'
    assert reading['assignments'][0]['clinic'] == 'Clinic'
    assert reading['clinics'][0]['suggested_service_id'] == 'service'


@pytest.mark.usefixtures('score_check_enabled')
def test_template_preserves_extended_duty_when_saved(h):
    from packages.domain.time import aware
    from datetime import timedelta

    typ = h.configure('assignment_types', {'name': 'Extended review', 'starts_on': '2020-01-01',
        'definition': {'maximum_duration_minutes': 2160, 'requirements': [{'minimum': 1}]}})['record']
    w = fast_shift(h, fast_workspace(h), typ=typ['id'], start='2026-10-05T08:00:00+02:00',
                   end='2026-10-06T14:00:00+02:00')['workspace']
    response = h.client('coordinator').get(PATH + '&workspace_id=' + w['id'])
    assert response.status_code == 200
    value = upload(h, ('extended.xlsx', response.content, XLSX_MEDIA))
    for item in check(h, value)['items']:
        assert item['section'] == 'missing'
        decide(h, value, item, {'kind': 'acknowledge'})
        value = current(h, value)
    saved = change(h, value, 'save')['workspace_id']
    with transaction(h.app.state.engine) as db:
        shift, = snapshots.workspace_shifts(db, saved)
        assert aware(shift['end']) - aware(shift['start']) == timedelta(hours=30)
        assert db.get(m.ImportSource, value['sources'][0]['id']).extraction['sessions'][0]['end_date'] == '2026-10-06'


@pytest.mark.parametrize('end_date', ['2026-10-03', '2026-10-04', 'invalid'])
def test_explicit_end_date_must_be_after_start(end_date):
    result = extract(HEADER + ',end_date\n' + ROW.replace('12:00', '07:00') + ',' + end_date)
    assert not result['sessions'] and not result['assignments']
    assert result['unparsed'][0]['cell_ref'] == 'CSV!L2'


@pytest.mark.usefixtures('score_check_enabled')
def test_fix_complete_session_cell_and_save_open_duty(h):
    value = upload(h, ('open.csv', (HEADER + '\nS1,bad,08:00,12:00,Day,,,,,,').encode(), 'text/csv'))
    cell = next(item for item in check(h, value)['items'] if item['kind'] == 'cell')
    context = cell['reading_context']
    assert context['coverage_basis'] == 'complete_sessions'
    reading = {'file_ref': context['file_ref'], 'cell_ref': context['cell_ref'], 'duty_code': 'Day',
               'person': '', 'date': '2026-10-05', 'start': '08:00', 'end': '12:00', 'location': 'Room', 'services': ['Clinic']}
    decide(h, value, cell, {'kind': 'confirm', 'reading': reading}, status=422)
    decide(h, value, cell, {'kind': 'confirm', 'reading': {**reading, 'session_id': 'S1'}})
    value = current(h, value)
    assert value['sources'][0]['unclear_cells'] == 0
    for kind, target in [('duty_code', h.seed['type']), ('location', h.seed['locations'][0]),
                         ('clinic', h.seed['services'][0])]:
        item = next(i for i in check(h, value)['items'] if i['kind'] == kind)
        decide(h, value, item, {'kind': 'match', 'target_id': target})
        value = current(h, value)
    for item in check(h, value)['items']:
        if not item['decision']:
            assert item['section'] == 'missing'
            decide(h, value, item, {'kind': 'acknowledge'})
            value = current(h, value)
    saved = change(h, value, 'save')['workspace_id']
    with transaction(h.app.state.engine) as db:
        shift, = snapshots.workspace_shifts(db, saved)
        assert shift['participants'] == [] and shift['location_id'] == h.seed['locations'][0]


@pytest.mark.usefixtures('score_check_enabled')
@pytest.mark.parametrize('staff', [('',), ('Staff 01(test)', 'Staff 02(test)')])
def test_fix_refused_session_keeps_id_and_other_seats_through_save(h, staff):
    with transaction(h.app.state.engine) as db:
        room = db.get(m.Location, h.seed['locations'][0]).name
        duty = db.get(m.AssignmentType, h.seed['type']).name
        clinic = db.get(m.Service, h.seed['services'][0]).name
    rows = [f'S1,2026-10-04,07:00,00:00,{duty},{room},{clinic},scheduled,{name},no,no' for name in staff]
    rows.append(f'S2,2026-10-04,15:00,19:00,{duty},{room},{clinic},scheduled,Staff 03(test),no,no')
    value = upload(h, ('hours.csv', '\n'.join([HEADER, *rows]).encode(), 'text/csv'))
    cells = [item for item in check(h, value)['items'] if item['kind'] == 'cell']
    assert len(cells) == 1, [c['detail'] for c in cells]
    cell, = cells
    assert 'lasts 17 hours' in cell['detail'] and 'allows 16' in cell['detail']
    context = cell['reading_context']
    reading = {'file_ref': context['file_ref'], 'cell_ref': context['cell_ref'], 'duty_code': duty,
               'person': staff[0], 'date': '2026-10-04', 'start': '07:00', 'end': '12:00', 'location': room,
               'session_id': 'S1', 'services': [clinic]}
    conflict = decide(h, value, cell, {'kind': 'confirm', 'reading': {**reading, 'session_id': 'S2'}}, status=422)
    assert conflict['error']['code'] == 'EXTRACTION_SESSION'
    decide(h, value, cell, {'kind': 'confirm', 'reading': reading})
    value = current(h, value)
    source, = value['sources']
    assert source['unclear_cells'] == 0 and source['period_end'] == '2026-10-05'
    for item in check(h, value)['items']:
        if not item['decision']:
            assert item['section'] == 'missing'
            decide(h, value, item, {'kind': 'acknowledge'})
            value = current(h, value)
    saved = change(h, value, 'save')['workspace_id']
    with transaction(h.app.state.engine) as db:
        fixed, other = snapshots.workspace_shifts(db, saved)
        assert fixed['end'].startswith('2026-10-04T10:00:00')
        assert {p['person_id'] for p in fixed['participants']} == (set(h.seed['people'][:2]) if staff[0] else set())
        assert [p['person_id'] for p in other['participants']] == [h.seed['people'][2]]
        assert other['end'].startswith('2026-10-04T17:00:00')
        assert db.get(m.ImportSource, source['id']).extraction['sessions'][0]['end'] == '00:00'
