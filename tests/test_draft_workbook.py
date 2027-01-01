"""Synthetic draft grids, checked through the native writer and bounded reader."""
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest

from apps.api.services import draft_workbook as book, score_check_parser as parser
from packages.contracts.schemas import ScheduleExportDraft
from packages.domain.time import aware
from .test_score_check_parser import workbook, zip_parts

pytestmark = pytest.mark.unit

DRAFT = ScheduleExportDraft(kind='draft', id='00000000-0000-4000-8000-000000000001', revision=7)
OTHER = DRAFT.model_copy(update={'id': '00000000-0000-4000-8000-000000000002'})
STAFF = {'one': ('Alex', 'AL1'), 'two': ('Álex', 'AL2'), 'three': ('Sam', None)}
FIRST, END = date(2026, 7, 1), date(2026, 8, 1)


def shift(sid='night', day=1, people=('one',), **changes):
    # Local start is on the prior date, including the last night of July.
    start = datetime(2026, 7, day, 21, tzinfo=UTC) + timedelta(hours=4)
    times = {'start': start.isoformat(), 'end': (start + timedelta(hours=9)).isoformat()}
    return {'id': sid, 'workspace_id': DRAFT.id, 'assignment_type_id': 'night', 'type_snapshot': {'name': 'Night'},
            'location_id': 'site', 'service_ids': ['team'], 'locked': False, **times,
            'participants': [{'id': f'{sid}-{pid}', 'person_id': pid, 'shift_id': sid, **times,
                              'override_reason': 'Private reason'} for pid in people], **changes}


def source(*shifts, draft=DRAFT, candidates=STAFF, first=FIRST, end=END):
    return book.draft_source(draft, shifts, candidates, {'site': 'North'}, {'team': 'Clinic'},
                             'America/New_York', starts_on=first, ends_on=end)


def sheets(data):
    result = {}
    for key, value in parser.prepare_score_check_file(data, 'draft.xlsx').cell_values.items():
        title, cell = key.split('!')
        result.setdefault(title, {})[cell] = value
    return result


def review(expected, **updates):
    values = sheets(book.build_workbook(expected))
    values[book.GRID].update(updates)
    return book.read_workbook(workbook(values), expected)


def test_native_grid_last_night_and_same_day_duplicates_round_trip_after_real_cell_edit():
    sessions = [shift('a'), shift('b'), shift('c', 31), shift('d', 2, ())]
    saved = deepcopy(sessions)
    expected = source(*sessions)
    data = book.build_workbook(expected)
    cells = sheets(data)
    grid = cells[book.GRID]
    assert (grid['I1'], grid['AM1']) == ('2026-07-01', '2026-07-31')
    assert [grid[f'{c}2'] for c in 'ABCDEF'] == ['Night', 'North', 'Clinic', '21:00–06:00 (+1)', '1', '1']
    assert grid['I2'] == grid['AM2'] == grid['I4'] == 'AL1 · Alex'
    assert grid['E4'] == '2' and grid['H4'] != grid['H2']
    assert grid['J3'] == grid['I3'] == book.OPEN
    assert (cells[book.INFO]['B2'], cells[book.INFO]['B3']) == (DRAFT.id, '7')
    assert cells[book.STAFF]['A2'] == 'AL1 · Alex'
    assert book.read_workbook(data, source(*reversed(sessions))) == book.WorkbookReview((), ())
    path = 'xl/worksheets/sheet1.xml'
    with ZipFile(BytesIO(data)) as archive:
        sheet = parser._xml(archive, path)
        files = {path: archive.read(path) for path in archive.namelist()}
    assert b'Private reason' not in b''.join(files.values())
    assert sheet.find('./{*}autoFilter').get('ref') == 'A1:AM5'
    assert sheet.find('.//{*}c[@r="J2"]') is None  # No session, no unlocked blank.
    for ref, value in [('AM2', 'al2'), ('I4', book.REMOVE), ('J3', 'Sam')]:
        cell = sheet.find(f'.//{{*}}c[@r="{ref}"]')
        assert cell.get('s') is not None
        cell.find('./{*}is/{*}t').text = value
    files[path] = ET.tostring(sheet)
    prepared = book.prepare_workbook(zip_parts(files))
    assert (prepared.source, prepared.starts_on, prepared.ends_on) == (DRAFT, FIRST, END)
    result = book.read_workbook(prepared, expected)
    assert not result.problems
    assert [(e.cell_ref, e.action, e.shift_id, e.assignment_id, e.person_id, e.covering_id) for e in result.edits] == [
        ('Assignments!AM2', 'replace', 'c', 'c-one', 'one', 'two'),
        ('Assignments!J3', 'add', 'd', None, None, 'three'),
        ('Assignments!I4', 'remove', 'b', 'b-one', 'one', None)]
    last = result.edits[0]
    assert last.reference == f"{grid['H2']}/2026-07-31"
    assert (last.start, last.end) == (aware(sessions[2]['start']), aware(sessions[2]['end']))
    assert sessions == saved


def test_long_duty_and_location_stay_visible_beside_the_last_date_without_showing_references():
    duty, location = 'Night ' * 14 + 'clinic', 'North ' * 14 + 'site'
    session = shift(day=31, type_snapshot={'name': duty})
    expected = book.draft_source(DRAFT, [session], STAFF, {'site': location}, {'team': 'Clinic'},
                                 'America/New_York', starts_on=FIRST, ends_on=END)
    data = book.build_workbook(expected)
    grid = sheets(data)[book.GRID]
    assert (grid['A2'], grid['B2'], grid['AM2']) == (duty, location, 'AL1 · Alex')
    assert grid['H2'] in expected.rows
    with ZipFile(BytesIO(data)) as archive:
        sheet = parser._xml(archive, 'xl/worksheets/sheet1.xml')
    pane = sheet.find('.//{*}pane')
    assert (pane.get('state'), pane.get('topLeftCell'), pane.get('xSplit'), pane.get('ySplit')) == (
        'frozen', 'C2', '2', '1')
    columns = sheet.findall('.//{*}col')
    assert [col.get('min') for col in columns if col.get('hidden') == '1'] == ['8']
    assert [float(col.get('width')) for col in columns[:2]] == [26, 26]


def test_prepared_one_day_lookup_reuses_the_parse_and_checks_the_authoritative_snapshot(monkeypatch):
    expected = source(shift(), end=FIRST + timedelta(days=1))
    cells = sheets(book.build_workbook(expected))
    cells[book.GRID]['I2'] = 'Sam'
    data = workbook(cells)
    direct = book.read_workbook(data, expected)
    prepared = book.prepare_workbook(data)
    assert (prepared.source, prepared.starts_on, prepared.ends_on) == (DRAFT, FIRST, FIRST + timedelta(days=1))
    monkeypatch.setattr(book, 'prepare_score_check_file', lambda *a, **kw: pytest.fail('parsed twice'))
    assert book.read_workbook(prepared, expected) == direct
    assert direct.edits[0].covering_id == 'three'
    for current in (DRAFT.model_copy(update={'revision': 8}), OTHER):
        actual = source(shift(workspace_id=current.id), draft=current, end=prepared.ends_on)
        result = book.read_workbook(prepared, actual)
        assert not result.edits and result.problems[0].code == 'wrong_draft'
    result = book.read_workbook(prepared, source(shift()))
    assert not result.edits and result.problems[0].code == 'wrong_draft'


@pytest.mark.parametrize('change', [
    {'B1': 'Version 2'}, {'A2': 'Publication ID'}, {'B2': 'unknown'}, {'B2': ''}, {'B3': '0'},
    {'B3': '-1'}, {'B3': '07'}, {'B3': '+7'}, {'B3': '7.0'}, {'B3': '٧'}, {'B3': '2147483648'},
    {'B3': {'formula': '7', 'value': '7'}}, {'B4': 'Bad/Zone'}, {'B5': '20260701'}, {'B5': '2026-06-30'},
    {'B3': {'s': 1, 'value': '60'}}, {'B6': '2026-07-30'},
    {'B5': '2026-07-02'}, {'B6': '2026-06-30'}, {'B6': '2026-02-30'}, {'B6': '9999-12-31'},
    {'B7': 'bad'}, {'A11': 'Draft ID', 'B11': OTHER.id},
])
def test_prepare_rejects_invalid_or_inconsistent_lookup_hints(change):
    cells = sheets(book.build_workbook(source(shift())))
    cells[book.INFO].update(change)
    with pytest.raises(ValueError, match='original'):
        book.prepare_workbook(workbook(cells))


def test_valid_looking_tampered_revision_cannot_retarget_original_slots():
    cells = sheets(book.build_workbook(source(shift())))
    cells[book.INFO]['B3'] = '8'
    cells[book.GRID]['I2'] = 'Sam'
    prepared = book.prepare_workbook(workbook(cells))
    assert prepared.source.revision == 8
    result = book.read_workbook(prepared, source(shift(), draft=prepared.source))
    assert not result.edits and result.problems[0].code == 'wrong_slots'
    del cells[book.INFO]
    with pytest.raises(ValueError, match='original'):
        book.prepare_workbook(workbook(cells))


def test_removing_an_empty_date_and_changing_the_metadata_cannot_retarget_the_original_grid():
    cells = sheets(book.build_workbook(source(shift())))
    cells[book.INFO]['B6'] = '2026-07-30'
    del cells[book.GRID]['AM1']
    cells[book.GRID]['I2'] = 'Sam'
    prepared = book.prepare_workbook(workbook(cells))
    assert prepared.ends_on == date(2026, 7, 31)
    result = book.read_workbook(prepared, source(shift(), end=prepared.ends_on))
    assert not result.edits and result.problems[0].code == 'wrong_slots'


def test_row_sort_keeps_source_refs_and_aliases_for_original_staff_are_noops():
    expected = source(shift())
    cells = sheets(book.build_workbook(expected))
    grid = cells[book.GRID]
    grid.update(I2='al1', I3='')
    assert book.read_workbook(workbook(cells), expected) == book.WorkbookReview((), ())
    grid['I2'] = {'t': 's', 'value': 0}
    cells[book.GRID] = {ref[:-1] + {'1': '1', '2': '3', '3': '2'}[ref[-1]]: value
                        for ref, value in grid.items()}
    result = book.read_workbook(workbook(cells, shared=['AL2 · Álex']), expected)
    assert not result.problems
    edit, = result.edits
    assert (edit.row, edit.assignment_id, edit.covering_id) == (3, 'night-one', 'two')


@pytest.mark.parametrize(('change', 'code'), [
    ({'I2': ''}, 'blank_assignment'), ({'I2': 'alex'}, 'ambiguous_person'), ({'I2': 'Aelx'}, 'unknown_person'),
    ({'I3': book.REMOVE}, 'already_open'), ({'I3': 'AL1'}, 'duplicate_person'),
    ({'I2': 'Sam', 'I3': 'Sam'}, 'duplicate_person'), ({'J2': 'Sam'}, 'no_session'),
    ({'I2': {'formula': '"AL2"', 'value': 'AL2'}}, 'invalid_cell'),
    ({'I1': '2026-07-02'}, 'changed_header'), ({'D2': 'other'}, 'changed_duty'),
    ({'H2': ''}, 'wrong_slots'), ({'I4': 'Sam'}, 'outside_grid'),
])
def test_bad_cells_block_the_batch(change, code):
    result = review(source(shift(), shift('last', 31)), AM2='Sam', **change)
    assert not result.edits
    assert [p.code for p in result.problems] == [code]


def test_mismatched_revision_identity_directory_and_slot_references_are_not_returned():
    expected = source(shift())
    cells = sheets(book.build_workbook(expected))
    grid = cells[book.GRID]
    grid['I2'] = 'Sam'
    data = workbook(cells)
    for draft in (DRAFT.model_copy(update={'revision': 8}), OTHER):
        new = source(shift(workspace_id=draft.id), draft=draft)
        result = book.read_workbook(data, new)
        assert not result.edits and result.problems[0].code == 'wrong_draft'
    for changed in (shift('other'), shift(people=('two',)), shift(locked=True)):
        result = book.read_workbook(data, source(changed))
        assert not result.edits and result.problems[0].code == 'wrong_slots'
    changed = {**STAFF, 'another': STAFF['three']}
    del changed['three']
    result = book.read_workbook(data, source(shift(), candidates=changed))
    assert not result.edits and result.problems[0].code == 'wrong_draft'
    cells[book.STAFF]['A2'] = 'Renamed'
    assert book.read_workbook(workbook(cells), expected).problems[0].code == 'changed_staff'
    del cells[book.STAFF]
    assert book.read_workbook(workbook(cells), expected).problems[0].code == 'wrong_sheets'


def test_missing_or_duplicate_references_never_apply_a_partial_grid():
    expected = source(shift())
    cells = sheets(book.build_workbook(expected))
    grid = cells[book.GRID]
    grid.update(I2='Sam', H3=grid['H2'])
    for omit in (False, True):
        if omit:
            cells[book.GRID] = {k: v for k, v in grid.items() if not k.endswith('3')}
        result = book.read_workbook(workbook(cells), expected)
        assert not result.edits and result.problems[0].code == 'wrong_slots'


@pytest.mark.parametrize('flags', [{'locked': True}, {'cancelled': True}, {'closed': True},
                                   {'series_snapshot': {'definition': {'default_person_ids': ['one'],
                                                                       'usual_assignees_fixed': True}}}])
def test_read_only_session_or_recurring_assignment(flags):
    expected = source(shift(**flags))
    grid = sheets(book.build_workbook(expected))[book.GRID]
    assert 'Read only' in grid['G2']
    assert review(expected, I2=book.REMOVE).problems[0].code == 'read_only'


def test_supervisors_trainees_and_team_leads_cannot_be_replaced_or_inherited():
    session = shift(people=('one', 'two', 'three'))
    a, b, c = session['participants']
    a['team_lead'] = True
    b['supervisor_person_id'] = 'three'
    c['participation'] = 'supervisor'
    expected = source(session)
    grid = sheets(book.build_workbook(expected))[book.GRID]
    assert {grid[f'G{i}'] for i in (2, 3, 4)} == {
        'Read only · Team lead', 'Read only · Supervisor', 'Read only · Supervised by Sam'}
    result = review(expected, I2='Sam', I3=book.REMOVE, I4='AL1')
    assert not result.edits
    assert [p.code for p in result.problems] == ['read_only'] * 3


def test_split_replacement_keeps_the_exact_segments_and_uses_staffing_overtime_policy():
    session = shift()
    person, = session['participants']
    segments = [{'start': person['start'], 'end': '2026-07-02T03:00:00Z'},
                {'start': '2026-07-02T06:00:00Z', 'end': person['end']}]
    person.update(segments=segments, overtime=True)
    expected = source(session)
    grid = sheets(book.build_workbook(expected))[book.GRID]
    assert grid['D2'] == '21:00–23:00, 02:00 (+1)–06:00 (+1)'
    edit, = review(expected, I2='Sam').edits
    assert edit.segments == tuple((aware(s['start']), aware(s['end'])) for s in segments)
    assert not edit.overtime
    session['type_snapshot']['definition'] = {'extra_cover': True}
    assert review(source(session), I2='Sam').edits[0].overtime


def test_ambiguous_scope_fails_closed():
    for sessions in [(shift(), shift()), (shift(workspace_id=OTHER.id),), (shift(people=('one', 'one')),)]:
        with pytest.raises(ValueError, match='unique'):
            source(*sessions)
    with pytest.raises(ValueError, match='31 days'):
        source(shift(), end=END + timedelta(days=1))


@pytest.mark.parametrize('extra', [
    ('Alex', None), ('Alex', 'al1'), ('AL2', 'SC'), ('al1 · Álex', 'SC'), ('Other', 'al1 · Álex'),
    ('Other', 'SAM'), STAFF['one'],
])
def test_unresolved_namesakes_and_labels_shadowed_by_names_or_codes_block_export(extra):
    with pytest.raises(ValueError, match='short codes'):
        source(shift(), candidates={**STAFF, 'same': extra})


@pytest.mark.parametrize('extra', [(book.REMOVE, None), ('Other', '[remove]'), ('[open]', 'SC'), ('Other', book.OPEN)])
def test_names_and_codes_cannot_represent_instructions(extra):
    with pytest.raises(ValueError, match='reserved'):
        source(shift(), candidates={**STAFF, 'same': extra})


def test_identical_names_need_codes_and_unique_names_do_not_display_codes():
    candidates = {'one': ('Alex', 'AL1'), 'two': ('Alex', 'AL2'), 'three': ('Sam', 'S')}
    expected = source(shift(), candidates=candidates)
    cells = sheets(book.build_workbook(expected))
    assert [cells[book.STAFF][f'A{i}'] for i in range(2, 5)] == ['AL1 · Alex', 'AL2 · Alex', 'Sam']
    assert cells[book.GRID]['I2'] == 'AL1 · Alex'
    result = review(expected, I2='Alex', I3='S')
    assert not result.edits
    assert [(p.cell_ref, p.code) for p in result.problems] == [('Assignments!I2', 'ambiguous_person')]
    for value in ('al2', 'AL2 · Alex'):
        edit, = review(expected, I2=value).edits
        assert (edit.person_id, edit.covering_id) == ('one', 'two')


def test_shared_code_never_selects_between_unique_names():
    expected = source(shift(), candidates={'one': ('Alex', 'A'), 'two': ('Ash', 'a')})
    result = review(expected, I2='A')
    assert not result.edits and result.problems[0].code == 'ambiguous_person'
    assert review(expected, I2='Ash').edits[0].covering_id == 'two'


def test_download_must_fit_the_same_bounded_reader(monkeypatch):
    expected = source(shift())
    data = book.build_workbook(expected)
    monkeypatch.setattr(parser, 'MAX_PART_BYTES', 100)
    with pytest.raises(ValueError, match='too large after editing'):
        book.build_workbook(expected)
    result = book.read_workbook(data, expected)
    assert not result.edits and result.problems[0].code == 'invalid_workbook'


def test_download_reserves_room_for_the_longest_staff_label_in_every_editable_place(monkeypatch):
    expected = source(shift(), candidates={'one': ('Alex', 'A'), 'two': ('Alex', 'ALEX02')})
    cells = sheets(book.build_workbook(expected))
    required = sum(len(value) for table in cells.values() for value in table.values()) + 2 * len('ALEX02 · Alex')
    monkeypatch.setattr(parser, 'MAX_TEXT_CHARS', required - 1)
    with pytest.raises(ValueError, match='too large after editing'):
        book.build_workbook(expected)
    monkeypatch.setattr(parser, 'MAX_TEXT_CHARS', required)
    assert book.build_workbook(expected)


def test_repeated_hour_uses_local_offsets_and_returns_utc():
    start, end = '2026-11-01T05:30:00Z', '2026-11-01T06:30:00Z'
    session = shift(people=(), start=start, end=end)
    expected = source(session, first=date(2026, 11, 1), end=date(2026, 11, 2))
    cells = sheets(book.build_workbook(expected))[book.GRID]
    assert cells['D2'] == '01:30 -0400–01:30 -0500'
    edit, = review(expected, I2='Sam').edits
    assert (edit.start, edit.end) == (aware(start), aware(end))


def test_original_assignment_reference_must_still_belong_to_the_same_duty():
    session = shift()
    data = book.build_workbook(source(session))
    session['participants'][0]['id'] = 'different'
    assert book.read_workbook(data, source(session)).problems[0].code == 'wrong_slots'
    session['participants'][0]['shift_id'] = 'foreign'
    with pytest.raises(ValueError, match='own session'):
        source(session)


def test_fixed_and_capacity_controlled_places_are_read_only():
    session = shift()
    session['participants'][0]['fixed'] = True
    assert review(source(session), I2='Sam').problems[0].code == 'read_only'
    session = shift(capacity_slots=[{'capacity_slot_key': 'a', 'person_id': 'one'}])
    assert review(source(session), I2='Sam').problems[0].code == 'read_only'


def test_one_edit_among_a_full_month_of_duties_targets_only_its_existing_slot():
    sessions = [shift(f'session-{day}-{i}', day, ('one', 'two')) for day in range(1, 32) for i in range(4)]
    expected = source(*sessions)
    assert len(expected.rows) == 12
    result = review(expected, AM11='Sam')
    assert not result.problems
    edit, = result.edits
    assert (edit.shift_id, edit.assignment_id, edit.covering_id) == ('session-31-3', 'session-31-3-one', 'three')


def test_merged_edits_must_not_propagate_into_the_next_day():
    expected = source(shift(), shift('next', 2))
    cells = sheets(book.build_workbook(expected))
    cells[book.GRID].update(I2='Sam', J2='')
    with ZipFile(BytesIO(workbook(cells))) as archive:
        files = {path: archive.read(path) for path in archive.namelist()}
    path = 'xl/worksheets/sheet1.xml'
    files[path] = files[path].replace(b'</worksheet>', b'<mergeCells><mergeCell ref="I2:J2"/></mergeCells></worksheet>')
    result = book.read_workbook(zip_parts(files), expected)
    assert not result.edits and result.problems[0].code == 'invalid_workbook'
    assert 'Unmerge' in result.problems[0].message
