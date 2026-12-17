"""The one server CSV writer: kind-checked cells, numbers kept numeric, formula text neutralised, UTF-8 byte-order mark."""
import csv
import io
from datetime import date
from decimal import Decimal

import pytest

from packages.domain.reports import CsvWriter, csv_text, safe_cell


@pytest.mark.parametrize("value", ["＝SUM(A1:A2)", "＋cmd", "－2+3", "＠import", "　＝1", "﹦1", " ＋1", " =1"],
                         ids=["equals", "plus", "minus", "at", "ideographic-space", "small-equals", "space-plus", "no-break-space"])
def test_full_width_and_compatibility_formula_text_is_neutralised(value):
    assert safe_cell(value) == "'" + value


@pytest.mark.parametrize(
    "value",
    [-1, -0.5, Decimal("-2.25"), 0, 3.75, 10**400, -(10**400), Decimal("1e400"), Decimal("-1e400")],
    ids=["int", "float", "decimal", "zero", "positive", "huge-int", "huge-neg-int", "huge-decimal", "huge-neg-decimal"],
)
def test_numbers_including_negatives_stay_numbers(value):
    cell = safe_cell(value)
    assert cell == value and type(cell) is type(value)


def test_huge_integers_and_finite_large_decimals_write_unquoted_behind_one_bom():
    huge, huge_dec = 10**400, Decimal("1e400")
    rendered = csv_text([["big_int", "big_dec"], [huge, huge_dec], [-huge, -huge_dec]])
    assert rendered.startswith("\ufeff") and not rendered.startswith("\ufeff\ufeff")
    lines = rendered.removeprefix("\ufeff").split("\r\n")
    assert lines == ['"big_int","big_dec"', f"{huge},{huge_dec}", f"{-huge},{-huge_dec}", ""]


def test_tuples_such_as_count_buckets_become_json_text_and_keep_formula_protection():
    assert safe_cell(("Clinic A", "Ward 2")) == '["Clinic A", "Ward 2"]'
    assert safe_cell(()) == "[]"
    # JSON text starts with a bracket, so a formula inside a bucket cannot start the cell.
    assert csv_text([[("＝x", 1)]]) == '\ufeff"[""＝x"", 1]"\r\n'
    with pytest.raises(TypeError):
        safe_cell((object(),))


def test_text_booleans_empty_and_structured_cells_keep_their_spelling():
    assert [safe_cell(v) for v in ("-1", "plain", True, None, ["a"], {"k": "＝x"})] == \
        ["'-1", "plain", "True", "", '["a"]', '{"k": "＝x"}']


@pytest.mark.parametrize(
    "value",
    [object(), date(2026, 10, 4), {1, 2}, b"bytes", float("nan"), float("inf"), float("-inf"),
     Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"), Decimal("-Infinity")],
    ids=["object", "date", "set", "bytes", "nan", "inf", "neg-inf",
         "decimal-nan", "decimal-snan", "decimal-inf", "decimal-neg-inf"],
)
def test_writer_refuses_unchecked_kinds(value):
    with pytest.raises((TypeError, ValueError)):
        csv_text([["header"], [value]])


def test_writer_adds_byte_order_mark_once_and_leaves_numbers_unquoted():
    writer = CsvWriter()
    writer.row(["difference", "note"])
    first = writer.take()
    writer.row([-1.5, "＝HYPERLINK(\"x\")"])
    second = writer.take()
    assert first == '\ufeff"difference","note"\r\n'
    assert not first.startswith("\ufeff\ufeff") and not second.startswith("\ufeff")
    assert second == '-1.5,"\'＝HYPERLINK(""x"")"\r\n'
    text = (first + second).encode("utf-8").decode("utf-8-sig")
    assert list(csv.reader(io.StringIO(text, newline=""), quoting=csv.QUOTE_NONNUMERIC)) == [
        ["difference", "note"], [-1.5, "'＝HYPERLINK(\"x\")"]]
