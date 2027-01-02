from datetime import date
from io import BytesIO
from zipfile import ZipFile

import pytest

from apps.api.services.score_check_parser import MAX_COLUMNS, ScoreCheckParseError, prepare_score_check_file
from packages.domain.schedule_export import _xlsx_workbook, tabular_xlsx
from packages.domain.xlsx import MAX_XLSX_COLUMNS, xlsx_column


@pytest.mark.parametrize("tables", [False, True])
def test_month_grid_round_trips_past_z(tables):
    days = [date(2027, 1, day).isoformat() for day in range(1, 32)]
    duties = [f"D{day}" for day in range(1, 32)]
    header = ["Person", *days]
    row = ["P1", *duties]
    sheets = [("Month", [header, row])]
    data = tabular_xlsx(sheets) if tables else _xlsx_workbook(sheets)
    parsed = prepare_score_check_file(data, "month.xlsx")
    assert parsed.sheets["Month"] == {
        (r, c): value for r, values in enumerate([header, row], 1) for c, value in enumerate(values, 1)
    }
    assert parsed.cell_values["Month!AA1"] == "2027-01-26"
    assert parsed.cell_values["Month!AF2"] == "D31"
    with ZipFile(BytesIO(data)) as workbook:
        xml = workbook.read("xl/worksheets/sheet1.xml")
    if tables:
        assert b'<autoFilter ref="A1:AF2"/>' in xml
    else:
        assert b"<autoFilter" not in xml


@pytest.mark.parametrize(("number", "label"), [(1, "A"), (26, "Z"), (27, "AA"), (702, "ZZ"), (703, "AAA"), (16384, "XFD")])
def test_column_labels(number, label):
    assert xlsx_column(number) == label


@pytest.mark.parametrize("number", [-1, 0, 16385])
def test_reject_invalid_column(number):
    with pytest.raises(ValueError, match="XLSX column"):
        xlsx_column(number)


@pytest.mark.parametrize("tables", [False, True])
def test_writer_rejects_columns_beyond_xfd(tables):
    with pytest.raises(ValueError, match="XLSX column"):
        _xlsx_workbook([("Wide", [["x"] * (MAX_XLSX_COLUMNS + 1)])], tables=tables)


def test_raw_rows_grow_to_xfd_without_changing_import_limits():
    rows = [["Short"], (str(i) for i in range(1, MAX_XLSX_COLUMNS + 1))]
    data = _xlsx_workbook([("Wide", rows)])
    with ZipFile(BytesIO(data)) as workbook:
        xml = workbook.read("xl/worksheets/sheet1.xml")
    assert b'<c r="XFD2" t="inlineStr"><is><t xml:space="preserve">16384</t></is></c>' in xml
    too_wide = _xlsx_workbook([("Wide", [["d"] * (MAX_COLUMNS + 1)])])
    with pytest.raises(ScoreCheckParseError, match="too many rows or columns"):
        prepare_score_check_file(too_wide, "wide.xlsx")


def test_table_rejects_cells_outside_header():
    with pytest.raises(ValueError, match="header width"):
        tabular_xlsx([("Month", [["Person"], ["P1", "D1"]])])
