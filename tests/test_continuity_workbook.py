"""Synthetic published duties returned from an edited workbook, including a real server projection."""
from dataclasses import replace
from datetime import date
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest

from apps.api.services import continuity_workbook as book, score_check_parser as parser
from packages.contracts.schemas import ScheduleExportPublished
from packages.domain.schedule_export import SHEET, _table_filter, tabular_xlsx
from packages.domain.time import aware
from .test_score_check_parser import workbook, zip_parts

PUB = ScheduleExportPublished(kind='published', id='10000000-0000-4000-8000-000000000001',
                              sequence=7, current=True, in_force_until=date(2026, 11, 8))
OTHER = PUB.model_copy(update={'id': '10000000-0000-4000-8000-000000000002'})
PID = '20000000-0000-4000-8000-000000000001'
PEOPLE = {PID: 'ليلى', 'spare': 'Never on this rota'}
CANDIDATES = {PID: ('ليلى', 'L1'), 's': ('سارة', 'S1'), 't': ('سارة', 'S2'), 'c': ('Sam', 'SAM')}
START = '2026-11-01T04:30:15.123456Z'
END = '2026-11-01T06:30:15.123456Z'


def shift(sid='duty', *, publication=PUB, assigned=True, start=START, end=END):
    participants = [{'id': f'a-{sid}', 'person_id': PID, 'start': start, 'end': end, 'participation': 'staff',
                     'override_reason': 'Private reason'}] if assigned else []
    return {'id': sid, 'publication_id': publication.id, 'start': start, 'end': end, 'participants': participants,
            'location_id': 'loc', 'service_ids': ['svc'], 'type_snapshot': {'name': 'Night'},
            'cancellation_reason': 'Private cancellation'}


def source(*shifts, publication=PUB, people=PEOPLE, **options):
    return book.rota_source(publication, shifts, people, {'loc': 'Ward A'}, {'svc': 'Clinic'}, 'America/Chicago', **options)


def cells(data):
    return {key.split('!')[1]: value for key, value in parser.prepare_score_check_file(data, 'd.xlsx').cell_values.items()}


def parts(data):
    with ZipFile(BytesIO(data)) as archive:
        return {path: archive.read(path) for path in archive.namelist()}


def xml_part(data, path):
    with ZipFile(BytesIO(data)) as archive:
        return parser._xml(archive, path)


def review(data, expected, **updates):
    if updates:
        data = workbook({SHEET: {**cells(data), **updates}})
    return book.read_workbook(data, expected, candidates=CANDIDATES)


def test_download_is_one_filtered_protected_table_with_only_the_input_cells_unlocked():
    expected = source(shift())
    data = book.build_workbook(expected)
    files = parts(data)
    sheet = xml_part(data, 'xl/worksheets/sheet1.xml')
    assert sheet.find('./{*}autoFilter').get('ref') == 'A1:J2'
    assert sheet.find('./{*}sheetProtection').get('autoFilter') == '0'
    assert sheet.find('.//{*}pane').get('state') == 'frozen'
    assert sheet.find('.//{*}dataValidation').get('sqref') == 'I2:I2'
    assert sheet.findtext('.//{*}formula1') == '"Replace,Absent,Extra"'
    assert not sheet.findall('.//{*}f')
    styles = xml_part(data, 'xl/styles.xml').find('./{*}cellXfs')
    unlocked = {str(i) for i, style in enumerate(styles) if style.find('./{*}protection[@locked="0"]') is not None}
    assert {c.get('r') for c in sheet.findall('.//{*}c') if c.get('s') in unlocked} == {'H2', 'I2'}
    assert all(styles[int(i)].get('fillId') == '2' for i in unlocked)
    raw = b''.join(files.values())
    for private in (PID, 'Private reason', 'Private cancellation', 'Never on this rota', 'a-duty'):
        assert private.encode() not in raw
    assert len(xml_part(data, 'xl/workbook.xml').findall('.//{*}sheet')) == 1
    values = cells(data)
    assert [values[f'{col}2'] for col in 'ABCDEFG'] == [
        '2026-10-31 23:30-05:00', '2026-11-01 01:30-05:00', 'Night', 'Ward A', 'Clinic', 'Scheduled', 'ليلى']
    assert values['J2'] == expected.rows[0].reference
    prepared = book.prepare_workbook(data)
    assert (prepared.publication_id, prepared.sequence) == (PUB.id, PUB.sequence)
    assert review(data, expected) == review(prepared, expected) == book.WorkbookReview((), ())


@pytest.mark.parametrize(('name', 'encoded'), [
    ('Ada', 'Ada'), ('=Ada', '=Ada'), ('A_x0041_', 'A_x005F_x0041_'),
    ('_x005F_x0041_', '_x005F_x005F_x005F_x0041_'), ('ليلى & 苏', 'ليلى & 苏'),
])
def test_exact_assigned_and_covering_names_in_inline_and_shared_text(name, encoded):
    expected = source(shift(), people={PID: name})
    data = book.build_workbook(expected)
    assert cells(data)['G2'] == name
    assert review(data, expected) == book.WorkbookReview((), ())
    shared = {'t': 's', 'value': 0}
    edited = workbook({SHEET: {**cells(data), 'G2': shared, 'I2': 'Absent'}}, shared=[encoded])
    assert review(edited, expected).edits[0].person_id == PID
    ordinary = source(shift())
    values = cells(book.build_workbook(ordinary))
    edited = workbook({SHEET: {**values, 'H2': shared, 'I2': 'Replace'}}, shared=[encoded])
    result = book.read_workbook(edited, ordinary, candidates={'cover': (name, None), 'other': ('AA', None)})
    assert result.edits[0].covering_id == 'cover'


def test_unsupported_characters_explain_how_to_correct_the_export():
    with pytest.raises(ValueError, match='Remove unsupported characters.*G2.*export'):
        book.build_workbook(source(shift(), people={PID: 'Ada\x01'}))


def namesakes():
    duty = shift()
    duty['participants'] = [{**duty['participants'][0], 'person_id': pid, 'id': 'a-' + pid} for pid in ('s', 't')]
    return duty


def test_namesakes_on_one_duty_can_be_edited_by_visible_code_without_guessing_row_order():
    people = {pid: name for pid, (name, _) in CANDIDATES.items()}
    codes = {pid: code for pid, (_, code) in CANDIDATES.items()}
    expected = source(namesakes(), shift('other'), people=people, short_codes=codes)
    data = book.build_workbook(expected)
    values = cells(data)
    assert {values['G2'], values['G3']} == {'S1 · سارة', 'S2 · سارة'}
    assert values['G4'] == 'ليلى'
    for number in (2, 3):
        pid = 's' if values[f'G{number}'] == 'S1 · سارة' else 't'
        result = review(data, expected, **{f'I{number}': 'Absent'})
        assert not result.problems
        edit, = result.edits
        assert (edit.person_id, edit.assignment_id) == (pid, 'a-' + pid)
    assert review(data, expected, G2=values['G3'], I2='Absent').problems[0].code == 'changed_source'


def assigned_namesakes():
    return source(shift('before'), namesakes(), people={pid: name for pid, (name, _) in CANDIDATES.items()},
                  short_codes={pid: code for pid, (_, code) in CANDIDATES.items()})


def test_pasted_assigned_label_survives_shared_strings_and_a_narrower_candidate_list():
    expected = assigned_namesakes()
    values = cells(book.build_workbook(expected))
    assert values['G2'] == 'ليلى'
    for n in (3, 4):
        label = values[f'G{n}']
        pid = 's' if label == 'S1 · سارة' else 't'
        edited = workbook({SHEET: {**values, 'H2': {'t': 's', 'value': 0}, 'I2': 'Replace'}}, shared=[label])
        for candidates in (CANDIDATES, {pid: CANDIDATES[pid]}):
            result = book.read_workbook(edited, expected, candidates=candidates)
            assert not result.problems
            edit, = result.edits
            assert (edit.action, edit.assignment_id, edit.covering_id) == ('replace', 'a-before', pid)


@pytest.mark.parametrize('candidates', [
    {'s': ('سارة', 'S3')}, {'s': ('New name', 'S1')}, {'other': ('سارة', 'S1')},
    {'other': ('S1 · سارة', None)}, {**CANDIDATES, 'other': ('s1 · سَارة', None)},
    {**CANDIDATES, 'other': ('Other', 'S1')},
])
def test_stale_out_of_scope_and_colliding_assigned_labels_never_redirect_cover(candidates):
    expected = assigned_namesakes()
    values = cells(book.build_workbook(expected))
    assert 'S1 · سارة' in (values['G3'], values['G4'])
    edited = workbook({SHEET: {**values, 'H2': 'S1 · سارة', 'I2': 'Replace'}})
    result = book.read_workbook(edited, expected, candidates=candidates)
    assert not result.edits
    problem, = result.problems
    assert problem.row == 2 and problem.code in ('unknown_person', 'ambiguous_person')


def test_copying_a_locked_namesake_cannot_pick_the_only_eligible_person_of_that_name():
    expected = source(shift('before'), namesakes(), people={PID: 'ليلى', 's': 'سارة', 't': 'سارة'},
                      short_codes={'s': 'S1'})
    values = cells(book.build_workbook(expected))
    assert {values['G3'], values['G4']} == {'سارة', 'S1 · سارة'}
    for label in ('سارة', 'S1 · سارة', 'S1'):
        edited = workbook({SHEET: {**values, 'H2': label, 'I2': 'Replace'}})
        result = book.read_workbook(edited, expected, candidates={'s': CANDIDATES['s']})
        if label == 'سارة':
            assert not result.edits and result.problems[0].code in ('unknown_person', 'ambiguous_person')
        else:
            assert not result.problems and result.edits[0].covering_id == 's'


@pytest.mark.parametrize('options', [{}, {'short_codes': {'s': 'S1', 't': 's1'}}])
def test_unresolved_namesakes_are_locked_on_download_and_on_return(options):
    expected = source(namesakes(), people={'s': 'سارة', 't': 'سارة'}, **options)
    data = book.build_workbook(expected)
    values = cells(data)
    assert values['F2'] == values['F3'] == 'Ambiguous name · Read only'
    sheet = xml_part(data, 'xl/worksheets/sheet1.xml')
    assert all(not sheet.find(f'.//{{*}}c[@r="{col}{n}"]').get('s') for col in 'HI' for n in (2, 3))
    result = review(data, expected, I2='Absent', I3='Replace', H3='L1')
    assert not result.edits
    assert [(p.row, p.code) for p in result.problems] == [(2, 'read_only'), (3, 'read_only')]


def test_normalized_names_and_codes_are_checked_across_the_authorised_roster():
    first, second = shift(), shift('other')
    second['participants'][0]['person_id'] = 'other'
    people = {PID: 'ليلى', 'other': ' لَيْلَى ', 'off': 'L1'}
    expected = source(first, second, people=people, short_codes={PID: 'L1', 'other': 'L2'})
    values = cells(book.build_workbook(expected))
    assert (values['F2'], values['G2']) == ('Ambiguous name · Read only', 'ليلى')
    assert (values['F3'], values['G3']) == ('Scheduled', 'L2 · لَيْلَى')


def test_generated_labels_cannot_impersonate_another_display_name():
    people = {'s': 'سارة', 't': 'سارة', 'other': 'S1 · سارة'}
    expected = source(namesakes(), people=people, short_codes={'s': 'S1', 't': None})
    assert all(row.locked for row in expected.rows)
    assert {row.fixed[-1] for row in expected.rows} == {'سارة'}


def test_edit_in_actual_download_preserves_original_instants_across_repeated_hour_and_amendment():
    row = shift(start='2026-11-01T06:30:13.435Z', end='2026-11-01T07:30:13.435Z')
    original = source(row)
    data = book.build_workbook(original)
    values = cells(data)
    assert (values['A2'], values['B2']) == ('2026-11-01 01:30-05:00', '2026-11-01 01:30-06:00')
    files = parts(data)
    path = 'xl/worksheets/sheet1.xml'
    sheet = xml_part(data, path)
    for column, text in [('H', 's2'), ('I', 'Replace')]:
        sheet.find(f'.//{{*}}c[@r="{column}2"]/{{*}}is/{{*}}t').text = text
    files[path] = ET.tostring(sheet)
    superseded = PUB.model_copy(update={'current': False, 'in_force_until': date(2026, 11, 1)})
    result = review(zip_parts(files), source(row, publication=superseded))
    assert result == book.WorkbookReview((book.Edit(
        2, values['J2'], 'replace', 'duty', 'a-duty', PID, 't', aware(row['start']), aware(row['end'])),), ())


def test_reordering_omitting_blanking_and_inserting_empty_rows_are_never_deletions():
    expected = source(shift(), shift('later', start='2026-11-01T05:30:00Z'), shift('omitted'))
    values = cells(book.build_workbook(expected))
    moved = {ref[0] + {'1': '1', '2': '9', '4': '2'}[ref[1]]: value
             for ref, value in values.items() if ref[1] != '3'}
    assert review(workbook({SHEET: moved}), expected) == book.WorkbookReview((), ())
    result = review(workbook({SHEET: moved}), expected, I9='Absent', H2='Sam', I2='Extra')
    assert not result.problems
    extra, absence = result.edits
    assert (absence.row, absence.shift_id, absence.person_id, absence.covering_id) == (9, 'duty', PID, None)
    assert (extra.row, extra.shift_id, extra.assignment_id, extra.person_id, extra.covering_id) == (2, 'later', None, None, 'c')


@pytest.mark.parametrize(('updates', 'code'), [
    ({'J2': ''}, 'unknown_reference'), ({'J2': 'R-wrong'}, 'unknown_reference'),
    ({'H2': 'Sam'}, 'unsupported_action'), ({'I2': 'Delete'}, 'unsupported_action'),
    ({'I2': 'Replace'}, 'missing_cover'), ({'I2': 'Replace', 'H2': 'سارة'}, 'ambiguous_person'),
    ({'I2': 'Replace', 'H2': 'ليلى'}, 'same_person'), ({'I2': 'Extra', 'H2': 'Sammy'}, 'unknown_person'),
    ({'H2': 'Sam', 'I2': 'Absent'}, 'unexpected_cover'), ({'K2': 'Reason'}, 'unsupported_column'),
    ({'A2': '2026-10-31 23:31-05:00', 'I2': 'Absent'}, 'changed_source'),
    ({'G2': 'Sam', 'I2': 'Absent'}, 'changed_source'), ({'C2': ''}, 'changed_source'),
    ({'H2': {'formula': '1+1', 'value': 'Sam'}, 'I2': 'Replace'}, 'invalid_cell'),
    ({'G2': {'formula': '1+1', 'value': 'ليلى'}}, 'invalid_cell'), ({'I2': '=Absent'}, 'invalid_cell'),
])
def test_unsupported_or_ambiguous_edits_are_visible(updates, code):
    expected = source(shift())
    result = review(book.build_workbook(expected), expected, **updates)
    assert not result.edits
    assert [(p.row, p.code) for p in result.problems] == [(2, code)]


def test_duplicate_references_invalidate_both_rows_even_when_only_one_is_edited():
    expected = source(shift(), shift('other'))
    data = book.build_workbook(expected)
    result = review(data, expected, J3=cells(data)['J2'], I2='Absent')
    assert not result.edits
    assert [(p.row, p.code) for p in result.problems] == [(2, 'duplicate_reference'), (3, 'duplicate_reference')]


def test_publication_scope_and_every_reference_are_checked_against_expected_source():
    expected = source(shift())
    data = book.build_workbook(expected)
    other = source(shift(publication=OTHER), publication=OTHER)
    revised = source(shift(), publication=PUB.model_copy(update={'sequence': 8}))
    for changed in (other, revised):
        result = review(data, changed, I2='Absent')
        assert not result.edits and result.problems[0].code == 'wrong_publication'
        forged = review(data, changed, I2='Absent', J1=cells(book.build_workbook(changed))['J1'])
        assert not forged.edits and forged.problems[0].code == 'unknown_reference'
    changed = shift()
    changed['participants'][0]['id'] = 'another-assignment'
    for replacement in (changed, shift('new'), shift(start='2026-11-01T04:30:16Z')):
        result = review(data, source(replacement), I2='Absent')
        assert not result.edits and result.problems[0].code == 'unknown_reference'
    with pytest.raises(ValueError, match='one publication'):
        source(shift(publication=OTHER))


def test_malformed_scope_formula_headers_and_unsupported_sheets_do_not_propose_edits():
    expected = source(shift())
    data = book.build_workbook(expected)
    values = {**cells(data), 'I2': 'Absent'}
    for bad in ('', 'Reference v1 / 0 / ' + PUB.id, 'Reference v1 / 7 / xyz', 'Reference v2 / 7 / ' + PUB.id,
                {'formula': '1+1', 'value': values['J1']}):
        assert review(data, expected, J1=bad).problems[0].code == 'invalid_workbook'
    files = parts(data)
    xml = 'xl/worksheets/sheet1.xml'
    merged = files[xml].replace(b'</worksheet>', b'<mergeCells><mergeCell ref="H2:I2"/></mergeCells></worksheet>')
    hidden = files['xl/workbook.xml'].replace(b'<sheet name=', b'<sheet state="hidden" name=')
    for invalid in (b'broken', workbook({SHEET: values, 'Another': {}}), workbook({'Other': values}),
                    zip_parts({**files, 'xl/vbaProject.bin': b'unsupported'}),
                    zip_parts({**files, xml: merged}), zip_parts({**files, 'xl/workbook.xml': hidden})):
        result = review(invalid, expected)
        assert not result.edits and result.problems[0].code == 'invalid_workbook'


def test_unassigned_session_accepts_extra_only_and_names_cannot_shadow_other_codes():
    expected = source(shift(assigned=False))
    data = book.build_workbook(expected)
    assert 'G2' not in cells(data)
    assert review(data, expected, I2='Absent').problems[0].code == 'unassigned'
    extra, = review(data, expected, H2='Sam', I2='Extra').edits
    assert (extra.covering_id, extra.person_id, extra.assignment_id) == ('c', None, None)
    edited = workbook({SHEET: {**cells(data), 'H2': 'Sam', 'I2': 'Extra'}})
    result = book.read_workbook(edited, expected, candidates={**CANDIDATES, 'another': ('Other', 'SAM')})
    assert not result.edits and result.problems[0].code == 'ambiguous_person'


def test_binary_parts_are_refused_without_misidentifying_printer_settings_as_macros():
    expected = source(shift())
    files = parts(book.build_workbook(expected))
    files['xl/printerSettings/printerSettings1.bin'] = b'unsupported'
    result = review(zip_parts(files), expected)
    assert not result.edits
    problem, = result.problems
    assert problem.code == 'invalid_workbook' and 'printer settings' in problem.message


def test_partial_split_and_closed_sessions_are_visibly_read_only_and_rechecked():
    short = shift()
    short['participants'][0]['start'] = '2026-11-01T05:00:00Z'
    split = shift()
    split['participants'][0]['segments'] = [{'start': START, 'end': '2026-11-01T05:00:00Z'},
                                           {'start': '2026-11-01T06:00:00Z', 'end': END}]
    for row in (short, split, {**shift(), 'cancelled': True}, {**shift(), 'locked': True}):
        expected = source(row)
        data = book.build_workbook(expected)
        assert len(expected.rows) == 1 and 'Read only' in cells(data)['F2']
        assert review(data, expected) == book.WorkbookReview((), ())
        assert review(data, expected, I2='Absent').problems[0].code == 'read_only'


def test_real_reader_limits_include_all_input_cells_text_and_expanded_xml(monkeypatch):
    expected = source(shift())
    monkeypatch.setattr(parser, 'MAX_CELLS', 20)
    assert review(book.build_workbook(expected), expected, H2='S1', I2='Replace').edits[0].covering_id == 's'
    for key, limit in [('MAX_CELLS', 19), ('MAX_ROWS', 1), ('MAX_PART_BYTES', 1000),
                       ('MAX_CELL_CHARS', 16), ('MAX_TEXT_CHARS', 80), ('MAX_FILE_BYTES', 100)]:
        with monkeypatch.context() as patch:
            patch.setattr(parser, key, limit)
            with pytest.raises(ValueError, match='smaller rota'):
                book.build_workbook(expected)
    with pytest.raises(ValueError, match='smaller rota'):
        book.build_workbook(replace(expected, rows=expected.rows * parser.MAX_ROWS))
    with pytest.raises(ValueError, match='no sessions'):
        book.build_workbook(source())


def test_size_check_reserves_room_even_when_the_unedited_file_fits(monkeypatch):
    expected = source(shift())
    data = book.build_workbook(expected)
    monkeypatch.setattr(parser, 'MAX_PART_BYTES', max(map(len, parts(data).values())))
    assert not review(data, expected).problems
    with pytest.raises(ValueError, match='smaller rota'):
        book.build_workbook(expected)


def test_size_check_reserves_the_longest_visible_assigned_label_for_every_edit(monkeypatch):
    name = '&' * 160
    expected = source(namesakes(), people={'s': name, 't': name}, short_codes={'s': 'ABC123', 't': 'XYZ456'})
    values = cells(book.build_workbook(expected))
    required = sum(map(len, values.values())) + 2 * (len(values['G2']) + len('Replace'))
    monkeypatch.setattr(parser, 'MAX_TEXT_CHARS', required - 1)
    with pytest.raises(ValueError, match='smaller rota'):
        book.build_workbook(expected)
    monkeypatch.setattr(parser, 'MAX_TEXT_CHARS', required)
    assert book.build_workbook(expected)


def test_freezing_and_hiding_columns_affects_only_the_first_table():
    rows = [('Duty', 'Location', 'Reference', 'Day'), ('Night' * 12, 'A', 'R-123', 'Sam')]
    data = tabular_xlsx([('Grid', rows), ('Staff', rows)], freeze_columns=2, hidden_columns=('Reference',))
    grid, staff = [xml_part(data, f'xl/worksheets/sheet{n}.xml') for n in (1, 2)]
    assert grid.find('.//{*}pane').attrib == {
        'xSplit': '2', 'ySplit': '1', 'topLeftCell': 'C2', 'activePane': 'bottomRight', 'state': 'frozen'}
    assert [col.get('min') for col in grid.findall('.//{*}col[@hidden="1"]')] == ['3']
    assert grid.find('.//{*}col').get('width') == '26' and staff.find('.//{*}col').get('width') == '44'
    assert grid.findtext('.//{*}c[@r="A2"]/{*}is/{*}t') == rows[1][0]
    assert grid.findtext('.//{*}c[@r="C2"]/{*}is/{*}t') == 'R-123'
    assert staff.find('.//{*}pane').get('topLeftCell') == 'A2'
    assert not staff.findall('.//{*}col[@hidden="1"]')


def test_calc_filter_names_use_absolute_sheet_local_ranges_and_quote_the_sheet_name():
    name = """O'Neil & "Team" A"""
    data = tabular_xlsx([(name, iter([('Duty', 'Staff'), ('Night', 'Sam')])), ('Next', [('Day',)])])
    xml = xml_part(data, 'xl/workbook.xml')
    assert xml.find('.//{*}sheet').get('name') == name
    filters = xml.findall('./{*}definedNames/{*}definedName')
    assert [f.attrib for f in filters] == [
        {'name': '_xlnm._FilterDatabase', 'hidden': '1', 'localSheetId': str(i)} for i in range(2)]
    assert [f.text for f in filters] == ["""'O''Neil & "Team" A'!$A$1:$B$2""", "'Next'!$A$1:$A$1"]
    assert [xml_part(data, f'xl/worksheets/sheet{n}.xml').find('./{*}autoFilter').get('ref')
            for n in (1, 2)] == ['A1:B2', 'A1:A1']


def test_filter_range_keeps_the_complete_month_grid_column_address():
    span, definition = _table_filter(2, "Month", "AF", 32)
    assert span == '<autoFilter ref="A1:AF32"/>'
    assert definition == ('<definedName name="_xlnm._FilterDatabase" hidden="1" localSheetId="1">'
                          "'Month'!$A$1:$AF$32</definedName>")


def test_optional_layout_preserves_locked_blanks_and_existing_unprotected_exports():
    sheets = [('Test', [('Name', 'Input'), ('One', None), ('Two', '')])]
    data = tabular_xlsx(sheets, editable={'Input': ()})
    path = 'xl/worksheets/sheet1.xml'
    sheet = xml_part(data, path)
    assert sheet.find('.//{*}c[@r="B2"]') is None
    assert sheet.find('.//{*}c[@r="B3"]').get('s')
    normal = tabular_xlsx([('Test', [('Name', 'Input'), ('Two', '')])])
    assert b'sheetProtection' not in parts(normal)[path]
    assert b'locked="0"' not in parts(normal)['xl/styles.xml']


def test_published_server_projection_matches_issued_rows_independently_of_live_flags(h):
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.services import schedule_export, schedule_view
    from .test_score_check_benchmark import actor
    from .unit_seed import fast_publish, fast_shift, fast_workspace

    published = fast_publish(h, fast_shift(h, fast_workspace(h))['workspace'])
    with transaction(h.app.state.engine) as db:
        pub = db.get(m.Publication, published['publication_id'])
        zone = db.get(m.Organisation, h.seed['organisation_id']).timezone
        version = ScheduleExportPublished(kind='published', id=pub.id, sequence=pub.sequence,
                                          in_force_until=pub.ends_on, current=pub.current)
        shifts = schedule_view.published_shifts(db, [pub], zone, pub.starts_on, pub.ends_on)
        labels = schedule_export._labels(db, actor(h), shifts, None)
        issued = [{**row, 'publication_id': pub.id} for row in pub.snapshot['shifts']]
        expected = book.rota_source(version, issued, *labels, zone)
        participant = shifts[0]['participants'][0]
        shifts[0]['absence_reports'] = [{'person_id': participant['person_id']}]
        shifts[0]['double_booking_conflicts'] = [{'code': 'TIME_OVERLAP', 'person_id': participant['person_id']}]
        participant['fixed'] = True
        projected = book.rota_source(version, shifts, *labels, zone)
        assert projected == expected
        data = book.build_workbook(projected)
        assert cells(data)['G2'] == labels[0][participant['person_id']]
        edit, = review(data, expected, I2='Absent').edits
        assert (edit.shift_id, edit.assignment_id, edit.person_id) == (
            shifts[0]['id'], participant['id'], participant['person_id'])
