"""Recurring clinic schedule exports keep staffing evidence scoped and separate from duties."""
import csv
from io import StringIO
from uuid import UUID

import pytest

from packages.domain import reports, schedule_export
from packages.domain.input_manifest import FORMAT
from packages.domain.reports import assignments_csv
from packages.domain.schedule_export import presence_rows, schedule_csv, schedule_xlsx
from packages.domain.validation import ENGINE_VERSION, check_contracts
from .test_schedule_export import as_in_workbook, workbook_rows

USUAL, MINE, PEER = (str(UUID(int=i)) for i in range(1, 4))
PEOPLE = {USUAL: 'Absent clinician', MINE: 'Assigned clinician', PEER: 'Other clinician'}
START, END = '2026-10-05T08:00:00Z', '2026-10-05T12:00:00Z'
PRIVATE = 'Synthetic private cancellation'


def clinic_rows():
    """Synthetic recurring clinic staffing cases without requiring a database."""
    shifts, coverage, findings = [], [], []
    for case, people, needed, missing in (
        ('remaining', [MINE, PEER], 2, 0),
        ('replacement', [MINE], 1, 0),
        ('unassigned', [], 1, 1),
        ('qualification', [MINE, PEER], 2, 1),
        ('headcount', [MINE], 2, 1),
        ('advisory', [MINE, PEER], 2, 0),
        ('combined', [MINE], 2, 1),
        ('scoped', [MINE], 2, 1),
        ('extra', [MINE], 2, 1),
        ('stale', [MINE], 1, 0),
        ('empty', [MINE], 1, 0),
        ('partial', [MINE], 1, 0),
        ('closure', [], 0, 0),
        ('inactive', [], 0, 0),
    ):
        times = {'start': START, 'end': END}
        requirement = {'minimum': needed or 1}
        if case in ('qualification', 'combined'):
            requirement['capabilities'] = [{'capability_id': 'skill', 'minimum': 1}]
        shift = dict(times, id=case, assignment_type_id=case, location_id='room', service_ids=[],
                     type_snapshot={'name': case, 'definition': {'fields': [], 'requirements': [requirement]}},
                     participants=[dict(times, id=case + pid, person_id=pid, overtime=False) for pid in people],
                     usual_assignee_unavailability=[{'person_id': USUAL, 'codes': ['UNAVAILABLE'],
                                                      'fully_unavailable': True}])
        status = 'gap' if missing else 'covered'
        if case == 'extra':
            status = 'covered'  # Only errors set validation's segment_failed.
            shift['type_snapshot']['definition']['extra_cover'] = True
        if case == 'closure':
            shift.update(cancelled=True, cancellation_reason=PRIVATE)
            status = 'cancelled'
        if case == 'inactive':
            shift['closed'] = True
            status = 'closed'
        shifts.append(shift)
        if case == 'empty':
            continue
        if case == 'partial':
            times['end'] = '2026-10-05T10:00:00Z'
        coverage.append(dict(times, shift_id=case, status=status, required=needed, scheduled=len(people),
                             available_eligible=len(people), places_needed=needed, places_open=missing,
                             places_filled=needed - missing))
        if missing or case == 'advisory':
            code = {'qualification': 'CAPABILITY_GAP', 'advisory': 'SCOPED_COVERAGE_GAP'}.get(case, 'COVERAGE_GAP')
            detail = {'required': needed + int(case == 'advisory'), 'available': len(people)}
            skill = {'required': 1, 'available': 0, 'capability_id': 'skill'}
            if case == 'qualification':
                detail = skill
            if case == 'extra':
                code = 'OPEN_EXTRA_COVER'
            if case == 'scoped':
                code = 'SCOPED_COVERAGE_GAP'
            if case == 'combined':
                detail['derived_findings'] = [{'code': 'CAPABILITY_GAP', 'severity': 'error', 'detail': skill}]
                findings.append(dict(times, shift_id=case, severity='warning', code='SCOPED_COVERAGE_GAP',
                                     detail={'required': 3, 'available': 1}, message='Synthetic companion target'))
            findings.append(dict(times, shift_id=case, severity='error' if missing and case != 'extra' else 'warning',
                                 code=code, detail=detail, message='Synthetic staffing check'))
    validation = {
        'fingerprint': 'f',
        'input_manifest': {
            'format': FORMAT, 'token': 'f',
            'components': {key: 'x' for key in ('content', 'mandatory_inputs', 'objective_inputs', 'toolchain')},
        },
        'engine_version': ENGINE_VERSION,
        'contracts': check_contracts(),
        'evaluated_at': '2026-10-05T00:00:00Z',
        'coverage': coverage,
        'findings': findings,
        'stale_shift_ids': ['stale'],
    }
    return {'workspace': {'status': 'draft', 'validation': validation}, 'shifts': shifts}


def csv_rows(body):
    return list(csv.DictReader(StringIO(body.decode('utf-8-sig'), newline='')))


@pytest.mark.parametrize('person', [None, MINE, USUAL])
def test_duties_only_contains_participants_and_schedule_respects_scope(person):
    data = clinic_rows()
    data.update(timezone='UTC', locations={'room': {'name': 'Room'}}, services={},
                people={pid: {'display_name': name} for pid, name in PEOPLE.items()})
    data['workspace']['status'] = 'published'
    expected = [(s['id'], PEOPLE[p['person_id']]) for s in data['shifts'] for p in s['participants']
                if person is None or p['person_id'] == person]
    duties = assignments_csv(data, 'publication', 1, person)
    assert [(r['shift_id'], r['person']) for r in csv.DictReader(StringIO(duties))] == expected
    rows = list(presence_rows(data['shifts'], PEOPLE, {}, {}, 'UTC', person))
    body = schedule_csv(rows, 'day')
    schedule = csv_rows(body)
    if person:
        assert 'Coverage' not in next(csv.reader(StringIO(body.decode('utf-8-sig'))))
    assert sorted((r['Session ID'], r['Person']) for r in schedule if r['Person']) == sorted(expected)
    assert {r['Session ID']: r['Status'] for r in schedule if not r['Person']} == (
        {'closure': 'Cancelled', 'inactive': 'Closed', 'unassigned': 'Unassigned'} if person is None else {})
    assert all(r['Status'] == 'Scheduled' for r in schedule if r['Person'])
    for private in [PRIVATE, PEOPLE[USUAL], *([PEOPLE[PEER]] if person else [])]:
        assert private not in duties and private not in str(schedule)


def test_validated_clinic_coverage_labels_preserve_absence_and_gap_kinds():
    data = clinic_rows()
    rows = list(presence_rows(
        data['shifts'], PEOPLE, {'room': 'Room'}, {}, 'UTC',
        validation=data['workspace']['validation'], include_coverage=True,
    ))
    by_case = {r['Session ID']: r['Coverage'] for r in csv_rows(schedule_csv(rows, 'day'))}
    assert by_case['remaining'] == 'Covered usual absence'
    assert by_case['replacement'] == 'Covered usual absence'
    assert by_case['unassigned'] == 'Mandatory headcount gap'
    assert by_case['headcount'] == 'Mandatory headcount gap'
    assert by_case['scoped'] == 'Mandatory headcount gap'
    assert by_case['qualification'] == 'Mandatory qualification gap'
    assert by_case['combined'] == 'Mandatory headcount gap | Mandatory qualification gap | Advisory gap'
    assert by_case['advisory'] == 'Advisory gap'
    assert by_case['extra'] == 'Advisory gap'
    assert by_case['empty'] == 'Unknown'
    assert by_case['partial'] == 'Unknown'
    assert by_case['closure'] == ''
    assert by_case['inactive'] == ''


def test_schedule_csv_checks_each_repeated_text_once_per_download(monkeypatch):
    data = clinic_rows()
    people = {**PEOPLE, MINE: '　＝Synthetic'}
    rows = list(presence_rows(data['shifts'], people, {}, {}, 'UTC'))
    findings = [dict(person_id=MINE, shift_id='replacement', code='COVERAGE_GAP',
                     severity='error', message=people[MINE], finding_key='synthetic')]
    cells = [*schedule_export.grouped_rows(rows, 'day'), ('',), ('Validation findings',),
             schedule_export.FINDING_COLUMNS, *schedule_export.finding_summary_rows(findings, people)]
    expected = reports.csv_text(cells).encode()
    texts = [value for row in cells for value in row if type(value) is str]
    assert len(texts) > 2 * len(set(texts))
    checked = []
    safe_cell = reports.safe_cell

    def count(value):
        if type(value) is str:
            checked.append(value)
        return safe_cell(value)

    monkeypatch.setattr(reports, 'safe_cell', count)
    for _ in range(2):
        checked.clear()
        assert schedule_csv(rows, 'day', findings=findings) == expected
        assert len(checked) == len(set(texts))
        assert set(checked) == set(texts)


def test_team_schedule_keeps_unknown_coverage_separate_from_assignment_status():
    # Without a validated receipt, no evidence proves cover.
    rows = presence_rows(clinic_rows()['shifts'], PEOPLE, {}, {}, 'UTC')
    reader = csv.DictReader(StringIO(schedule_csv(rows, 'day').decode('utf-8-sig')))
    assert reader.fieldnames == [
        'Date', 'Duty', 'Location', 'Services', 'Status', 'Session start', 'Session end',
        'Person', 'Role', 'Reserved start', 'Reserved end', 'Presence start', 'Presence end', 'Presence interval',
        'Supervisor', 'Supervisor count', 'Trainee count', 'Pairing credit', 'Session units', 'Coverage', 'Session ID',
    ]
    for row in reader:
        if row['Status'] == 'Scheduled':
            assert row['Coverage'] == 'Unknown', row


def test_reversed_presence_intervals_sort_numerically_in_every_grouping():
    shift = next(s for s in clinic_rows()['shifts'] if s['id'] == 'replacement')
    shift['participants'][0]['segments'] = [
        {'start': START, 'end': '2026-10-05T09:00:00Z'}, {'start': '2026-10-05T11:00:00Z', 'end': END}]
    rows = list(presence_rows([shift], PEOPLE, {}, {}, 'UTC'))
    assert [row.cells[14] for row in rows] == [1, 2]
    rows.reverse()  # Stable sorting on a trailing coverage label would otherwise look correct.
    workbook = workbook_rows(schedule_xlsx(rows))
    for grouping in ('day', 'person', 'service'):
        exported = csv_rows(schedule_csv(rows, grouping))
        assert [r['Presence interval'] for r in exported] == ['1', '2']
    assert workbook['Schedule'] == as_in_workbook(csv_rows(schedule_csv(rows, 'day')))
