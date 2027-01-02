import io
import zipfile
from datetime import date
from unittest.mock import Mock
from uuid import uuid4
from xml.etree import ElementTree as ET

import pytest

from apps.api.services import score_check_parser as parser


def extract(text, **kwargs):
    return parser.parse_score_check_file(text.encode('utf-8'), 'rota.csv', **kwargs)


def workbook(sheets, *, shared=(), date1904=False, target=None):
    """Small OOXML fixtures include rich strings, cached formulas and styled numbers."""
    ns = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    relns = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    book = ET.Element('workbook', xmlns=ns, attrib={'xmlns:r': relns})
    ET.SubElement(book, 'workbookPr', date1904='1' if date1904 else '0')
    sheet_list = ET.SubElement(book, 'sheets')
    relationships = ET.Element('Relationships', xmlns='http://schemas.openxmlformats.org/package/2006/relationships')
    parts = {}
    for index, (name, cells) in enumerate(sheets.items(), 1):
        ET.SubElement(sheet_list, 'sheet', name=name, sheetId=str(index), attrib={'r:id': f'rId{index}'})
        ET.SubElement(relationships, 'Relationship', Id=f'rId{index}', Type=relns + '/worksheet',
                      Target=target or f'worksheets/sheet{index}.xml')
        sheet = ET.Element('worksheet', xmlns=ns)
        data = ET.SubElement(sheet, 'sheetData')
        rows = {}
        for ref, value in cells.items():
            row_number, _ = parser._coordinates(ref)
            if row_number not in rows:
                rows[row_number] = ET.SubElement(data, 'row', r=str(row_number))
            row = rows[row_number]
            cell = ET.SubElement(row, 'c', r=ref)
            if isinstance(value, dict):
                cell.attrib.update({key: str(val) for key, val in value.items() if key not in ('formula', 'value')})
                if 'formula' in value:
                    ET.SubElement(cell, 'f').text = value['formula']
                ET.SubElement(cell, 'v').text = str(value.get('value', ''))
            else:
                cell.set('t', 'inlineStr')
                ET.SubElement(ET.SubElement(cell, 'is'), 't').text = str(value)
        parts[f'xl/worksheets/sheet{index}.xml'] = ET.tostring(sheet)
    parts['xl/workbook.xml'] = ET.tostring(book)
    parts['xl/_rels/workbook.xml.rels'] = ET.tostring(relationships)
    parts['xl/styles.xml'] = (f'<styleSheet xmlns="{ns}"><fills><fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FFFFFF00"/></patternFill></fill></fills><cellXfs>'
        '<xf numFmtId="0"/><xf numFmtId="14"/><xf numFmtId="20"/><xf numFmtId="0" fillId="1"/><xf numFmtId="22"/>'
        '</cellXfs></styleSheet>').encode()
    if shared:
        root = ET.Element('sst', xmlns=ns)
        for value in shared:
            ET.SubElement(ET.SubElement(root, 'si'), 't').text = value
        parts['xl/sharedStrings.xml'] = ET.tostring(root)
    return zip_parts(parts)


def zip_parts(parts):
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in parts.items():
            archive.writestr(name, content)
    return output.getvalue()


def test_session_list_infers_metadata_refs_and_candidate_suggestions():
    person_id, duty_id, clinic_id = (str(uuid4()) for _ in range(3))
    result = extract('Group,Fellows\nName,Date,Duty code,Clinic,Start,End,Overtime,Team lead\n'
        'Mújapoju Example,2026-11-02,AM,North,08:00,12:00,yes,no\n',
        people=[{'id': person_id, 'display_name': 'Maple Example'}],
        duty_types=[{'id': duty_id, 'name': 'Morning', 'code': 'AM', 'kind': 'duty'}],
        clinics=[{'id': clinic_id, 'name': 'North'}])
    assert result['files'] == [{'file_ref': 'rota.csv', 'group': 'Fellows', 'layout': 'sessions_list',
        'rows_read': 1, 'confidence': 1.0, 'starts_on': '2026-11-02', 'ends_on': '2026-11-03'}]
    assert result['people'][0]['suggested_person_id'] == person_id
    assert result['people'][0]['cell_refs'] == ['CSV!A3']
    assert result['duty_codes'][0]['suggested_type_id'] == duty_id
    assert result['duty_codes'][0]['kind'] == 'duty'
    assert result['clinics'][0]['suggested_service_id'] == clinic_id
    assert result['assignments'][0] == {'file_ref': 'rota.csv', 'cell_ref': 'CSV!C3', 'person': 'Mújapoju Example',
        'date': '2026-11-02', 'duty_code': 'AM', 'clinic': 'North', 'start': '08:00', 'end': '12:00',
        'overtime': True, 'team_lead': False}
    assert not result['unparsed']


@pytest.mark.parametrize('header', ['Name', ''])
def test_people_by_days_accepts_month_title_and_embedded_clinic(header):
    result = extract(f'November 2026\n{header},1,2\nAlex,AM @ North,PM\nBea,,OFF\n')
    assert result['files'][0]['layout'] == 'people_by_days'
    assert [(a['person'], a['date'], a['duty_code'], a['clinic'], a['cell_ref']) for a in result['assignments']] == [
        ('Alex', '2026-11-01', 'AM', 'North', 'CSV!B3'), ('Alex', '2026-11-02', 'PM', '', 'CSV!C3'),
        ('Bea', '2026-11-02', 'OFF', '', 'CSV!C4')]
    assert all(c['kind'] == 'other' for c in result['duty_codes'])  # No clinical meaning guessed from codes.


@pytest.mark.parametrize('header', ['Date', ''])
def test_days_by_people_grid_uses_header_person_refs(header):
    result = extract(f'{header},Alex,Bea\n2026-11-01,AM,PM\n2026-11-02,,AM\n')
    assert result['files'][0]['layout'] == 'days_by_people'
    assert len(result['assignments']) == 3
    assert result['people'][0]['cell_refs'] == ['CSV!B1']


@pytest.mark.parametrize('day', ['01/02/2026', '02-03-2026', '2026-02-30', 'soon'])
def test_unreadable_or_ambiguous_dates_never_make_assignments(day):
    result = extract(f'Person,Date,Code\nAlex,{day},AM\n')
    assert result['assignments'] == []
    assert 'ambiguous' in result['unparsed'][0]['reason']


@pytest.mark.parametrize('day,expected', [('13/11/2026', '2026-11-13'), ('11/13/2026', '2026-11-13'),
    ('1-Nov-2026', '2026-11-01'), ('Nov 1 2026', '2026-11-01'), ('12/12/2026', '2026-12-12')])
def test_documented_date_formats(day, expected):
    assert extract(f'Person,Date,Code\nAlex,{day},AM\n')['assignments'][0]['date'] == expected


def test_single_month_context_and_selected_period_bounds():
    result = extract('Name,1,2,30\nAlex,AM,PM,AM\n', period_start='2026-11-02', period_end='2026-11-30')
    assert [a['date'] for a in result['assignments']] == ['2026-11-02']
    assert len(result['unparsed']) == 2
    assert all('outside' in item['reason'] for item in result['unparsed'])
    assert not extract('Name,1,2\nAlex,AM,PM\n')['assignments']


def test_invalid_grid_column_is_reported_without_dropping_its_duties():
    result = extract('Name,2026-11-01,02/03/2026\nAlex,AM,PM\n')
    assert len(result['assignments']) == 1
    assert result['unparsed'][0]['cell_ref'] == 'CSV!C2'


@pytest.mark.parametrize('extra', ['"AM; PM"', '"AM|PM"', '"AM\nPM"'])
def test_multi_duty_cells_require_review(extra):
    result = extract(f'Name,2026-11-01\nAlex,{extra}\n')
    assert result['assignments'] == []
    assert 'Multiple duty codes' in result['unparsed'][0]['reason']


@pytest.mark.parametrize('row', ['Alex,2026-11-01,AM,08:00,', 'Alex,2026-11-01,AM,25:00,12:00'])
def test_invalid_or_incomplete_times_are_unparsed(row):
    result = extract('Person,Date,Code,Start,End\n' + row)
    assert not result['assignments']
    assert 'both start and end' in result['unparsed'][0]['reason']


def test_times_only_list_and_location_candidate():
    result = extract('Person,Date,Start,End,Location\nAlex,2026-11-01,08:00,12:00,North\n',
        clinics=[{'id': str(uuid4()), 'name': 'North', 'kind': 'location'}])
    assert result['assignments'][0]['duty_code'] == '08:00–12:00'
    assert result['clinics'][0]['suggested_location_id']
    assert result['clinics'][0]['suggested_service_id'] is None


def test_invalid_flag_and_duplicate_headers_are_explicit():
    result = extract('Person,Date,Code,Overtime\nAlex,2026-11-01,AM,perhaps\n')
    assert not result['assignments']
    assert 'must be yes/no' in result['unparsed'][0]['reason']
    duplicate = extract('Person,Date,Code,Code\nAlex,2026-11-01,AM,PM\n')
    assert not duplicate['assignments']
    assert any('duplicate header' in w['message'] for w in duplicate['warnings'])


def test_csv_delimiters_bom_quoted_newlines_and_prepared_inventory():
    prepared = parser.prepare_score_check_file(b'\xef\xbb\xbfPerson;Date;Code;Note\r\nAlex;2026-11-01;AM;"two\nlines"', 'rota.csv', file_ref='f1')
    assert prepared.file_ref == 'f1'
    assert prepared.cell_values['CSV!D2'] == 'two\nlines'
    assert 'CSV!C2' in prepared.cell_refs
    assert len(prepared.sha256) == 64
    assert 'CSV!C2' in prepared.text
    assert parser.parse_score_check_file(prepared)['assignments'][0]['duty_code'] == 'AM'
    assert parser.parse_score_check_file(b'Person\tDate\tCode\nAlex\t2026-11-01\tAM', 'rota.tsv')['assignments']


def test_xlsx_shared_strings_dates_times_and_formula_cached_value():
    data = workbook({'Residents': {'A1': 'Person', 'B1': 'Date', 'C1': 'Code', 'D1': 'Start', 'E1': 'End',
        'A2': {'t': 's', 'value': 0}, 'B2': {'s': 1, 'value': 46327}, 'C2': 'AM',
        'D2': {'s': 2, 'value': .5}, 'E2': {'s': 2, 'value': .75},
        'A3': 'Bea', 'B3': '2026-11-02', 'C3': {'formula': 'D3', 'value': 'PM'},
        'D3': '08:00', 'E3': '12:00'}}, shared=['Alex'])
    prepared = parser.prepare_score_check_file(data, 'rota.xlsx')
    assert prepared.cell_values['Residents!B2'] == '2026-11-01'
    assert prepared.cell_values['Residents!D2'] == '12:00'
    assert prepared.cell_values['Residents!C3'] == '=D3'
    result = parser.parse_score_check_file(prepared)
    assert len(result['assignments']) == 1
    assert result['assignments'][0]['start'] == '12:00'
    assert result['unparsed'][0]['cell_ref'] == 'Residents!C3'


def test_a_date_and_time_cell_keeps_its_time_and_still_is_its_day():
    """An exported schedule read back: each start and end has its clock time; a date column written with times is still dates."""
    from packages.domain.schedule_export import presence_rows, schedule_xlsx
    shift = {'id': 's', 'start': '2026-12-21T17:00:00Z', 'end': '2026-12-22T05:00:00Z', 'type_snapshot': {'name': 'Night', 'definition': {}},
             'location_id': 'l', 'service_ids': [], 'participants': [{'id': 'a', 'person_id': 'p', 'start': '2026-12-21T17:00:00Z', 'end': '2026-12-22T05:00:00Z'}]}
    prepared = parser.prepare_score_check_file(schedule_xlsx(list(presence_rows([shift], {'p': 'Alex'}, {'l': 'Room'}, {}, 'Asia/Riyadh'))), 'rota.xlsx')
    assert [prepared.cell_values[f'Schedule!{ref}2'] for ref in 'AFG'] == ['2026-12-21', '2026-12-21 20:00', '2026-12-22 08:00']
    assert '2026-12-21 20:00' in prepared.text
    stamped = lambda value: {'s': 4, 'value': value}
    data = workbook({'Rota': {'A1': 'Person', 'B1': 'Date', 'C1': 'Code', 'A2': 'Alex', 'B2': stamped(46327.3333333), 'C2': 'AM', 'A3': 'Bea', 'B3': stamped(46328), 'C3': 'AM',
                              'A4': 'Cy', 'B4': stamped(46329.99999), 'C4': 'AM'}})
    prepared = parser.prepare_score_check_file(data, 'rota.xlsx')
    assert [prepared.cell_values[f'Rota!B{n}'] for n in (2, 3, 4)] == ['2026-11-01 08:00', '2026-11-02 00:00', '2026-11-04 00:00']
    assert [a['date'] for a in parser.parse_score_check_file(prepared)['assignments']] == ['2026-11-01', '2026-11-02', '2026-11-04']


def test_xlsx_1904_epoch_and_multi_sheet_file_summary():
    data = workbook({'One': {'A1': 'Name', 'B1': {'s': 1, 'value': 44865}, 'A2': 'Alex', 'B2': 'AM'},
                     'Two': {'A1': 'Name', 'B1': '2026-11-02', 'A2': 'Bea', 'B2': 'PM'}}, date1904=True)
    result = parser.parse_score_check_file(data, 'rota.xlsx')
    assert len(result['files']) == 1
    assert result['files'][0]['starts_on'] == '2026-11-01'
    assert len(result['assignments']) == 2


def test_fuzzy_matching_normalizes_aliases_but_never_confidently_accepts_typoes():
    ident = str(uuid4())
    label, alias = 'Sample Record', 'S Rec'
    candidates = [{'id': ident, 'display_name': label, 'rota_aliases': [alias]}]
    upper = label.upper().replace(' ', '  ')
    accented = f'{upper[0]}\u0301{upper[1:]}'
    assert parser.match_score_check_label(f' {accented} ', candidates)['confidence'] == 1
    assert parser.match_score_check_label(alias, candidates)['suggested_id'] == ident
    fuzzy = parser.match_score_check_label(label[:-1], candidates)
    assert fuzzy['suggested_id'] == ident and 0 < fuzzy['confidence'] < .9
    assert 'confirm' in fuzzy['reason']
    assert parser.match_score_check_label('Unrelated', candidates)['suggested_id'] is None


def test_duplicate_near_tied_and_inactive_matches_never_choose_an_arbitrary_record():
    candidates = [{'id': str(uuid4()), 'name': name} for name in ('Alex Example', 'Alex Example')]
    assert parser.match_score_check_label('Alex Example', candidates)['suggested_id'] is None
    candidates[1]['name'] = 'Alec Example'
    assert parser.match_score_check_label('Ale Example', candidates)['suggested_id'] is None
    candidates[0]['active'] = False
    assert parser.match_score_check_label('Alex Example', candidates)['confidence'] < .9


@pytest.mark.parametrize('length,other,ambiguous', [
    (19, 'a' * 18 + 'b', False), (20, 'a' * 19 + 'b', True),
    (9, 'a' * 10, False), (10, 'a' * 11, True),
    (10, 'a' * 9, False), (11, 'a' * 10, True),
])
def test_exact_match_keeps_competitors_at_the_ambiguity_boundary(length, other, ambiguous):
    label = 'a' * length
    candidates = [{'id': 'other', 'aliases': [other]}, {'id': 'exact', 'name': label}]
    match = parser.match_score_check_label(label, candidates)
    if ambiguous:
        assert match == {'suggested_id': None, 'confidence': .89,
                         'reason': 'Several existing records match; choose one explicitly'}
    else:
        assert match == {'suggested_id': 'exact', 'confidence': 1.0,
                         'reason': 'Unique normalized name, code or alias match'}


def test_dated_aliases_use_the_latest_valid_day_per_label_in_file_order():
    people = [
        {'id': 'former', 'active': False, 'inactive_from': date(2026, 11, 2),
         'rota_aliases': ['René', 'Jess', 'Alex']},
        {'id': 'former', 'name': 'Other'},
        {'id': 'current', 'name': 'Jess', 'staff_number': 'ABC'},
        {'id': 'current', 'short_code': 'abc', 'aliases': ['Jess', 'Alexa']},
        {'id': 'inactive', 'active': False, 'name': 'ABC'},
    ]
    result = extract('Person,Date,Code\nAlex,2026-11-01,AM\nRENE,2026-11-01,AM\n'
                     'Jess,2026-11-01,AM\nABC,2026-11-02,AM\nAlex,2026-11-02,PM\n'
                     'Jess,2026-11-03,AM;PM\nRENE,invalid,AM\n,2026-11-03,AM\n', people=people)
    assert len(result['unparsed']) == 3
    assert [(p['as_written'], p['suggested_person_id'], p['confidence']) for p in result['people']] == [
        ('Alex', 'current', .889), ('RENE', 'former', 1.0), ('Jess', None, .89), ('ABC', 'current', 1.0)]
    assert result['people'][0]['cell_refs'] == ['CSV!A2', 'CSV!A6']


def test_exact_short_names_do_not_scan_the_roster_for_each_person_or_day(monkeypatch):
    people = [{'id': str(i), 'display_name': f'Member {i:02}', 'short_code': f'P{i:02}'} for i in range(24)]
    rows = [f"{p['display_name']},2026-11-{i:02},AM" for i, p in enumerate(people, 1)]
    text = '\n'.join(['Person,Date,Code', *rows])
    expected = extract(text)
    for item, person in zip(expected['people'], people, strict=True):
        item.update(suggested_person_id=person['id'], confidence=1.0, reason='Unique normalized name, code or alias match')

    comparisons = Mock(wraps=parser.SequenceMatcher)
    eligibility = Mock(wraps=parser.person_active_on)
    monkeypatch.setattr(parser, 'SequenceMatcher', comparisons)
    monkeypatch.setattr(parser, 'person_active_on', eligibility)
    assert extract(text, people=people) == expected
    comparisons.assert_not_called()
    assert eligibility.call_count == len(people)


def test_session_catalogs_are_indexed_once_across_sheets_and_seats(monkeypatch):
    headers = {'A1': 'session_id', 'B1': 'date', 'C1': 'person', 'D1': 'code',
               'E1': 'location', 'F1': 'services'}
    first = {**headers, 'A2': 'S1', 'B2': '2026-11-01', 'C2': 'Alex', 'D2': 'AM',
             'E2': 'North', 'F2': 'North; East'}
    second = {**headers, 'A2': 'S2', 'B2': '2026-11-02', 'C2': 'Bea', 'D2': 'PM',
              'E2': 'South', 'F2': 'South'}
    # An unmarked Reference sheet is still a schedule sheet.
    data = workbook({'One': first, 'Reference': {**first, 'C2': 'Bea'}, 'Two': second})
    duties = [{'id': 'am', 'code': 'Old', 'kind': 'leave', 'active': False},
              {'id': 'am', 'code': 'AM', 'kind': 'duty'}, {'id': 'pm', 'code': 'PM', 'active': False}]
    clinics = [{'id': 'n', 'name': 'North', 'kind': 'location'},
               {'id': 's', 'name': 'South', 'kind': 'location'},
               {'id': 'service', 'aliases': ['North', 'East']}, {'id': 'tie', 'name': 'East'}]
    builds = Mock(wraps=parser._alias_index)
    monkeypatch.setattr(parser, '_alias_index', builds)
    result = parser.parse_score_check_file(data, 'rota.xlsx', duty_types=duties, clinics=clinics)
    assert result['coverage_basis'] == 'complete_sessions'
    assert not result['unparsed']
    assert [a['session_id'] for a in result['assignments']] == ['S1', 'S1', 'S2']
    assert [s['session_id'] for s in result['sessions']] == ['S1', 'S2']
    # Active rows supply aliases, but the first row for the ID still supplies metadata.
    assert [(d['suggested_type_id'], d['kind']) for d in result['duty_codes']] == [('am', 'leave'), (None, 'other')]
    assert [loc['suggested_location_id'] for loc in result['locations']] == ['n', 's']
    assert [(c['as_written'], c['suggested_service_id'], c['confidence']) for c in result['clinics']] == [
        ('North', 'service', 1.0), ('East', None, .89), ('South', 'service', .6)]
    assert result['clinics'][0]['cell_refs'] == ['One!F2', 'Reference!F2']
    assert builds.call_count == 4  # Duties, locations, services and people.


def test_assignment_catalogs_match_one_off_suggestions_and_skip_unused_indexes(monkeypatch):
    clinics = [{'id': 'r', 'name': 'Old', 'kind': 'location', 'active': False},
               {'id': 'r', 'name': 'Room'}, {'id': 's', 'name': 'Clinic'},
               {'id': 'w', 'name': 'Ward', 'kind': 'location'},
               {'id': 'off', 'name': 'Closed', 'active': False}]
    labels = ['Room', 'Clini', 'Closed', 'Ward']
    expected = [parser.match_score_check_label(label, clinics) for label in labels]
    builds = Mock(wraps=parser._alias_index)
    monkeypatch.setattr(parser, '_alias_index', builds)
    result = extract('Person,Date,Code,Clinic\n' + '\n'.join(
        f'Alex,2026-11-01,AM,{label}' for label in labels), clinics=clinics)
    assert result['coverage_basis'] == 'assignments_only'
    assert [(c['suggested_location_id'], c['suggested_service_id']) for c in result['clinics']] == [
        ('r', None), (None, 's'), (None, None), ('w', None)]
    assert [(c['confidence'], c['reason']) for c in result['clinics']] == [
        (m['confidence'], m['reason']) for m in expected]
    assert builds.call_count == 3  # No separate location lookup.
    builds.reset_mock()
    invalid = extract('Person,Date,Code,Clinic\nAlex,2026-11-01,AM;PM,Room', clinics=clinics)
    assert invalid['unparsed'][0]['cell_ref'] == 'CSV!C2'
    builds.assert_not_called()


@pytest.mark.parametrize('data,name', [(b'', 'a.csv'), (b'\xff', 'a.csv'), (b'Name\x00', 'a.csv'),
    (b'garbage', 'a.xlsx'), (b'abc', 'a.xls'), (b'Person,Date,Code\n"unterminated', 'a.csv')])
def test_invalid_uploads_raise_actionable_parse_error(data, name):
    with pytest.raises(parser.ScoreCheckParseError):
        parser.prepare_score_check_file(data, name)


def test_upload_expansion_xml_and_coordinate_limits(monkeypatch):
    monkeypatch.setattr(parser, 'MAX_FILE_BYTES', 8)
    with pytest.raises(parser.ScoreCheckParseError, match='10 MiB'):
        parser.prepare_score_check_file(b'x' * 9, 'a.csv')
    monkeypatch.setattr(parser, 'MAX_FILE_BYTES', 10 * 1024 * 1024)
    with pytest.raises(parser.ScoreCheckParseError, match='archive limits'):
        parser.prepare_score_check_file(zip_parts({'bomb': b'x' * 100000}), 'a.xlsx')
    with pytest.raises(parser.ScoreCheckParseError, match='unsafe'):
        parser.prepare_score_check_file(zip_parts({'xl/workbook.xml': b'<!DOCTYPE x [<!ENTITY a "x">]><x/>'}), 'a.xlsx')
    data = workbook({'One': {'A1': 'Name', 'B1': '2026-11-01', 'A2': 'Alex', 'B2': 'AM'}})
    monkeypatch.setattr(parser, 'MAX_ROWS', 1)
    with pytest.raises(parser.ScoreCheckParseError, match='rows or columns'):
        parser.prepare_score_check_file(data, 'a.xlsx')


def test_archive_relationship_traversal_and_shared_string_index_are_rejected():
    for data in (workbook({'One': {'A1': 'Name'}}, target='../../outside.xml'),
                 workbook({'One': {'A1': {'t': 's', 'value': -1}}}, shared=['Name'])):
        with pytest.raises(parser.ScoreCheckParseError):
            parser.prepare_score_check_file(data, 'a.xlsx')


def test_only_explicit_xlsx_text_can_begin_with_equals_and_formulas_override_cached_strings():
    data = workbook({'One': {
        'A1': '=_x005F_x0041_', 'A2': {'t': 's', 'value': 0},
        'A3': {'t': 's', 'formula': '1', 'value': 0}, 'A4': {'t': 'inlineStr', 'formula': '2'},
        'A5': {'t': 'str', 'value': '=Ada'}, 'A6': {'value': '=Ada'},
    }}, shared=['=_x005f_x0041_'])
    prepared = parser.prepare_score_check_file(data, 'names.xlsx', flat_table=True)
    assert prepared.cell_values['One!A1'] == prepared.cell_values['One!A2'] == '=_x0041_'
    assert [(p['cell_ref'], p['value']) for p in prepared.unparsed] == [
        ('One!A3', '=1'), ('One!A4', '=2'), ('One!A5', '=Ada'), ('One!A6', '=Ada')]
    csv = parser.prepare_score_check_file(b'Name\n=_x005F_x0041_\n', 'names.csv')
    assert [p['value'] for p in csv.unparsed] == ['=_x005F_x0041_']


def test_csv_formula_and_long_cell_stay_unparsed():
    result = extract('Person,Date,Code\nAlex,2026-11-01,=SUM(1)\nBea,2026-11-02,' + 'X' * 1001)
    assert not result['assignments']
    assert len(result['unparsed']) == 2


def test_unknown_layout_preserves_source_cells_for_manual_review():
    result = extract('Who,Someday\nAlex,Tuesday\n')
    assert result['files'][0]['layout'] == 'other'
    assert len(result['unparsed']) == 4
    assert result['warnings']


def test_deterministic_output_uses_shared_extraction_contract():
    from packages.contracts.schemas import RotaExtraction
    result = extract('Person,Date,Code\nAlex,2026-11-01,AM\n')
    parsed = RotaExtraction.model_validate(result)
    assert parsed.assignments[0].person == 'Alex'


def test_exact_real_duty_type_candidate_without_kind_is_a_duty():
    result = extract('Person,Date,Code\nAlex,2026-11-01,Morning\n',
        duty_types=[{'id': str(uuid4()), 'name': 'Morning', 'definition': {'purpose': 'staffed'}}])
    assert result['duty_codes'][0]['kind'] == 'duty'


def test_full_month_end_is_exclusive_and_inferred_end_follows_last_assignment():
    result = extract('Person,Date,Code\nAlex,2026-11-30,AM\nAlex,2026-12-01,PM\n',
        period_start='2026-11-01', period_end='2026-12-01')
    assert len(result['assignments']) == 1
    assert result['files'][0]['ends_on'] == '2026-12-01'
    assert result['unparsed'][0]['cell_ref'] == 'CSV!B3'
    grid = extract('Name,1,30\nAlex,AM,PM\n', period_start='2026-11-01', period_end='2026-12-01')
    assert [row['date'] for row in grid['assignments']] == ['2026-11-01', '2026-11-30']
    maximum = extract('Person,Date,Code\nAlex,9999-12-31,AM\n')
    assert not maximum['assignments'] and maximum['unparsed']


def test_declaration_refs_use_clinic_column_and_group_is_not_silently_truncated():
    result = extract('Group,' + 'X' * 161 + '\nPerson,Date,Code,Clinic\nAlex,2026-11-01,AM,North\n')
    assert result['clinics'][0]['cell_refs'] == ['CSV!D3']
    assert result['files'][0]['group'] == ''
    assert result['warnings'] and result['files'][0]['confidence'] < 1


def test_extraction_cardinality_and_populated_cell_limits(monkeypatch):
    monkeypatch.setitem(parser.SCORE_CHECK_LIMITS, 'assignments', 1)
    with pytest.raises(parser.ScoreCheckParseError, match='assignment limit'):
        extract('Name,2026-11-01,2026-11-02\nAlex,AM,PM\n')
    monkeypatch.setattr(parser, 'MAX_CELLS', 2)
    with pytest.raises(parser.ScoreCheckParseError, match='populated cells'):
        parser.prepare_score_check_file(b'Person,Date,Code', 'a.csv')


def test_department_scale_grid_preserves_every_assignment():
    header = 'Name,' + ','.join(f'2026-11-{day:02}' for day in range(1, 31))
    rows = [f'Person {person},' + ','.join('AM' for _ in range(30)) for person in range(150)]
    result = extract('\n'.join([header, *rows]))
    assert len(result['assignments']) == 4500
    assert len(result['people']) == 150
    assert result['files'][0]['rows_read'] == 150


def replaced(data, changes):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    return zip_parts({name: changes.get(name, lambda part: part)(part) for name, part in parts.items()})


def test_number_formats_are_bounded_and_read_in_linear_time():
    data = workbook({'One': {'A1': {'s': 5, 'value': 46327}, 'B1': 'Name'}})
    def styled(code):
        return replaced(data, {'xl/styles.xml': lambda part: part.replace(b'<fills>',
            f'<numFmts><numFmt numFmtId="170" formatCode="{code}"/></numFmts><fills>'.encode())
            .replace(b'</cellXfs>', b'<xf numFmtId="170"/></cellXfs>')})
    cells = parser.prepare_score_check_file(styled('[$-409]d mmm yyyy'), 'a.xlsx').cell_values
    assert cells['One!A1'] == '2026-11-01'
    with pytest.raises(parser.ScoreCheckParseError, match='number format'):
        parser.prepare_score_check_file(styled('[' * 256), 'a.xlsx')
    assert parser.FORMAT_LITERALS.sub('', '[' * 200000) == '[' * 200000  # quadratic took many seconds here


def test_a_worksheet_is_read_once_and_empty_cells_and_repeated_text_count(monkeypatch):
    shared_part = replaced(workbook({'One': {'A1': 'Name'}, 'Two': {'A1': 'Name'}}), {
        'xl/_rels/workbook.xml.rels': lambda part: part.replace(b'sheet2.xml', b'sheet1.xml')})
    with pytest.raises(parser.ScoreCheckParseError, match='share one worksheet'):
        parser.prepare_score_check_file(shared_part, 'a.xlsx')
    monkeypatch.setattr(parser, 'MAX_WORKBOOK_CELLS', 2)
    empty = workbook({'One': {'A1': 'Name', 'B1': {}}, 'Two': {'A1': {}}})
    with pytest.raises(parser.ScoreCheckParseError, match='too many cells'):
        parser.prepare_score_check_file(empty, 'a.xlsx')
    monkeypatch.setattr(parser, 'MAX_TEXT_CHARS', 9)
    repeated = workbook({'One': {ref: {'t': 's', 'value': 0} for ref in ('A1', 'A2')}}, shared=['X' * 5])
    with pytest.raises(parser.ScoreCheckParseError, match='too much text'):
        parser.prepare_score_check_file(repeated, 'a.xlsx')
