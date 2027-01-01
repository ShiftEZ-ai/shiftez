"""Flat files stop at review, including unsupported layouts and lossy Excel cells."""
import io
import zipfile

import pytest

from apps.api.errors import Problem
from apps.api.services.sheet_import import read_table
from .governance_support import identity
from .test_score_check_parser import workbook, zip_parts


def test_choose_visible_sheet_before_reading_and_keep_typed_cells_and_problems():
    data = workbook({'Notes': {'A1': 'Ignore', 'A2': 'irrelevant'}, 'Rows': {
        'A2': 'Badge', 'B2': 'From', 'C2': 'Available', 'D2': 'Note',
        'A4': '001', 'B4': {'s': 1, 'value': 1}, 'C4': {'t': 'b', 'value': 0}, 'D4': {'formula': 'A4', 'value': '001'},
        'A6': {'value': 1}, 'B6': {'s': 1, 'value': 1.5}, 'C6': {'t': 'e', 'value': '#REF!'},
    }})
    assert read_table(data, 'Rows.xlsx') == {'sheets': ['Notes', 'Rows'], 'sheet': '', 'header': [], 'rows': [], 'date_columns': []}
    with pytest.raises(Problem, match='Choose a worksheet'):
        read_table(data, 'Rows.xlsx', 'Missing')
    result = read_table(data, 'Rows.xlsx', 'Rows')
    assert result['header'] == ['Badge', 'From', 'Available', 'Note']
    assert result['rows'] == [
        {'number': 4, 'cells': {0: '001', 1: '1900-01-01', 2: '0'}, 'types': {1: 'date', 2: 'toggle'},
         'problems': {3: 'Formula cells are not evaluated; replace with a value'}},
        {'number': 6, 'cells': {0: '1'}, 'types': {0: 'number'},
         'problems': {1: 'Unsupported spreadsheet date or time value', 2: 'Workbook cell contains an error'}},
    ]


@pytest.mark.parametrize('filename,data,code', [
    ('data.xls', b'bad', 'SHEET_FILE_FORMAT'),
    ('data.xlsx', b'bad', 'SHEET_FILE_INVALID'),
    ('data.csv', b'Name,name\nA,B', 'SHEET_HEADER'),
    ('data.csv', b'Name,,Note\nA,B,C', 'SHEET_HEADER'),
    ('data.csv', b'Name,Note\nA,B,C', 'SHEET_FILE_INVALID'),
    ('data.tsv', b'Name\tNote\nA', 'SHEET_FILE_INVALID'),
    ('data.xlsx', workbook({'Rows': {'A1': 'Name', 'B1': {'formula': '1'}, 'B2': 'Sam'}}), 'SHEET_HEADER'),
    ('data.xlsx', workbook({'Rows': {'A1': 'Name', 'A2': 'Sam', 'C2': {'formula': '1'}}}), 'SHEET_WIDTH'),
])
def test_never_drop_extra_cells_or_guess_malformed_headings(filename, data, code):
    with pytest.raises(Problem) as error:
        read_table(data, filename)
    assert error.value.code == code


def test_merged_sheet_does_not_fill_down_or_block_another_worksheet():
    data = workbook({'Grid': {'A1': 'Name', 'A2': 'Sam'}, 'Flat': {'A1': 'Name', 'A2': 'Pat'}})
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    path = 'xl/worksheets/sheet1.xml'
    parts[path] = parts[path].replace(b'</worksheet>', b'<mergeCells><mergeCell ref="A2:A3"/></mergeCells></worksheet>')
    data = zip_parts(parts)
    with pytest.raises(Problem, match='merged cells'):
        read_table(data, 'Book.xlsx', 'Grid')
    assert read_table(data, 'Book.xlsx', 'Flat')['rows'] == [{'number': 2, 'cells': {0: 'Pat'}, 'problems': {}}]


@pytest.mark.parametrize('name,separator', [('Rows.csv', ','), ('Rows.tsv', '\t')])
def test_text_files_preserve_quoted_values_blanks_and_row_numbers(name, separator):
    data = f'Name{separator}Note\r\n\r\n001{separator}"A, B"\n002{separator}\n'
    assert read_table(data.encode('utf-8-sig'), name)['rows'] == [
        {'number': 3, 'cells': {0: '001', 1: 'A, B'}, 'problems': {}},
        {'number': 4, 'cells': {0: '002'}, 'problems': {}}]


def test_sheet_upload_requires_read_and_action_roles_and_never_routes_leave(h):
    url = '/api/bulk/sheet-file'
    files = {'file': ('Rows.csv', b'Badge,Note\n001,North')}
    identity(h, 'programme_lead', ['programme_lead'])
    lead = h.client('programme_lead')
    change = {'collection': 'rotations', 'mode': 'change'}
    for mode in ('add', 'change'):
        params = {**change, 'mode': mode}
        assert h.client('staff').post(url, params=params, files=files).status_code == 403
        reply = lead.post(url, params=params, files=files)
        assert reply.status_code == 200, reply.text
        assert reply.headers['cache-control'] == 'no-store'
        assert reply.json()['rows'] == [{'number': 2, 'cells': {'0': '001', '1': 'North'}, 'problems': {}}]
    assert lead.post(url, params={**change, 'collection': 'services'}, files=files).status_code == 403
    assert lead.post('/api/bulk/leave-file', files=files).status_code == 403
    assert lead.post(url, params=change, files=files, data={'person_column': '0'}).status_code == 422
    for collection in ('availability', 'people', 'unknown'):
        assert h.client('admin').post(url, params={'collection': collection, 'mode': 'add'}, files=files).status_code == 422
