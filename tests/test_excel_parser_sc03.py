import io
import zipfile
from xml.etree import ElementTree as ET

from apps.api.services.leave_import import read_file
from apps.api.services.score_check_parser import parse_score_check_file

NAMESPACE = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
RELATIONSHIPS_NAMESPACE = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
PACKAGE_RELATIONSHIPS_NAMESPACE = 'http://schemas.openxmlformats.org/package/2006/relationships'


def xlsx(sheets):
    workbook = ET.Element('workbook', xmlns=NAMESPACE,
                         attrib={'xmlns:r': RELATIONSHIPS_NAMESPACE})
    sheet_list = ET.SubElement(workbook, 'sheets')
    relationships = ET.Element('Relationships', xmlns=PACKAGE_RELATIONSHIPS_NAMESPACE)
    parts = {}
    for index, (name, state, cells, merges) in enumerate(sheets, 1):
        attributes = {'name': name, 'sheetId': str(index), 'r:id': f'rId{index}'}
        if state:
            attributes['state'] = state
        ET.SubElement(sheet_list, 'sheet', attrib=attributes)
        ET.SubElement(relationships, 'Relationship', Id=f'rId{index}',
                      Type=f'{RELATIONSHIPS_NAMESPACE}/worksheet',
                      Target=f'worksheets/sheet{index}.xml')
        worksheet = ET.Element('worksheet', xmlns=NAMESPACE)
        sheet_data = ET.SubElement(worksheet, 'sheetData')
        rows = {}
        for ref, value in cells.items():
            row_number = int(''.join(char for char in ref if char.isdigit()))
            row = rows.setdefault(row_number, ET.SubElement(sheet_data, 'row', r=str(row_number)))
            cell = ET.SubElement(row, 'c', r=ref, t='inlineStr')
            ET.SubElement(ET.SubElement(cell, 'is'), 't').text = value
        if merges:
            merge_cells = ET.SubElement(worksheet, 'mergeCells', count=str(len(merges)))
            for merge in merges:
                ET.SubElement(merge_cells, 'mergeCell', ref=merge)
        parts[f'xl/worksheets/sheet{index}.xml'] = ET.tostring(worksheet)
    parts['xl/workbook.xml'] = ET.tostring(workbook)
    parts['xl/_rels/workbook.xml.rels'] = ET.tostring(relationships)
    parts['xl/styles.xml'] = (f'<styleSheet xmlns="{NAMESPACE}"><cellXfs>'
                              '<xf numFmtId="0"/></cellXfs></styleSheet>').encode()
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in parts.items():
            archive.writestr(name, content)
    return output.getvalue()


def day_grid_sheets():
    visible = ('Visible', None, {
        'A1': 'Name', 'B1': '2026-11-09', 'C1': '2026-11-10', 'D1': '2026-11-11',
        'A2': 'Alex', 'B2': 'AL',
    }, ['B2:D2'])
    hidden = ('Hidden', 'hidden', {
        'A1': 'Name', 'B1': '2026-11-09', 'A2': 'Hidden person', 'B2': 'AL',
    }, [])
    very_hidden = ('Very hidden', 'veryHidden', {
        'A1': 'Name', 'B1': '2026-11-09', 'A2': 'Very hidden person', 'B2': 'AL',
    }, [])
    return [visible, hidden, very_hidden]


def test_merged_day_grid_cells_cover_every_day_in_score_check():
    result = parse_score_check_file(xlsx(day_grid_sheets()), 'rota.xlsx')

    assert [(item['person'], item['date'], item['duty_code']) for item in result['assignments']] == [
        ('Alex', '2026-11-09', 'AL'),
        ('Alex', '2026-11-10', 'AL'),
        ('Alex', '2026-11-11', 'AL'),
    ]


def test_leave_import_expands_merged_days_and_ignores_hidden_sheets():
    result = read_file(xlsx(day_grid_sheets()), 'Leaves.xlsx')

    assert result['sheets'] == ['Visible']
    grid = read_file(xlsx(day_grid_sheets()), 'Leaves.xlsx', 'Visible', 0)
    assert [(row['cells'][1], row['cells'][2], row['cells'][3]) for row in grid['rows']] == [
        ('AL', '2026-11-09', '2026-11-11'),
    ]
