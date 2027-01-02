"""The one server CSV writer: kind-checked cells, numbers kept numeric, formula text neutralised, UTF-8 byte-order mark."""
import csv
import io
from datetime import date
from decimal import Decimal

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from apps.api.services.staff_import import parse
from packages.domain import reports
from packages.domain.reports import CsvWriter, csv_text, safe_cell, unguarded_cell
from tests.csv_guard_cases import CASES
from tests.rota_strategies import profile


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
    rows = [["header", "header"], [value]]
    with pytest.raises((TypeError, ValueError)) as error:
        csv_text(rows)
    with pytest.raises(type(error.value)) as cached:
        csv_text(rows, reuse_text=True)
    assert cached.value.args == error.value.args


def test_repeated_text_keeps_guard_and_typed_cells_byte_identical():
    class UnhashableText(str):
        __hash__ = None

    row = [text for text, _ in CASES] + [
        UnhashableText("=1"), 'عطلة "طبيب",\r\n', "-5", -5, -5.0, Decimal("-5.00"),
        True, 1, False, 0, None, ["＝x"], {"a": 1}, ("@x",),
    ]
    assert csv_text([row, row], reuse_text=True).encode() == csv_text([row, row]).encode()


def test_writer_only_reuses_short_text_within_its_capacity(monkeypatch):
    checked = []

    def count(value):
        checked.append(value)
        return safe_cell(value)

    monkeypatch.setattr(reports, "safe_cell", count)
    short = "=" * 128
    long = short + "x"
    row = [short, short, long, long, 1, 1]
    csv_text([row])
    assert checked == row
    checked.clear()
    other = [str(i) for i in range(511)]
    # Refresh the first entry at capacity. The next miss should evict the second.
    csv_text([row, other, [short, "new", other[0]]], reuse_text=True)
    assert checked == [short, long, long, 1, 1, *other, "new", other[0]]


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


@pytest.mark.parametrize("text,written", CASES, ids=[ascii(text) for text, _ in CASES])
def test_text_cells_follow_the_cases_shared_with_the_web_writer_and_read_back(text, written):
    assert safe_cell(text) == written
    assert unguarded_cell(written) == text


# Mostly the characters the guard looks at, in runs, with some of everything else a CSV text cell may hold.
CELLS = st.lists(st.sampled_from(["'", "=", "+", "-", "@", "\uff1d", "\uff0b", "\uff0d", "\uff20", "\ufe66", "\uff07",
                                  "\t", "\r", "\n", " ", "\u3000", "\xa0", "\x1c", "\x85", "\ufeff", "\u200f", '"', ",", ";", "5", "A1", "é", "ليلى"])
                 | st.text(st.characters(exclude_categories=["Cs"], exclude_characters="\0"), max_size=3), max_size=6).map("".join)


@given(CELLS)
@example("'=SUM(A1:A2)")
@profile(400)
def test_every_text_cell_reads_back_exactly(text):
    [[cell]] = csv.reader(io.StringIO(csv_text([[text]]).removeprefix("\ufeff"), newline=""))
    assert unguarded_cell(cell) == text
    assert cell in (text, "'" + text)


@given(CELLS)
@example("'=SUM(A1:A2)")
@example(" '=1")
@profile(200)
def test_the_staff_import_reads_back_everything_but_outer_white_space(text):
    """parse() also trims each cell: white space at either end of a value is the one thing not preserved."""
    [(_, row)] = parse(csv_text([("display_name", "title"), ("Synthetic person", text)]))
    assert row == {"display_name": "Synthetic person", "title": text.strip()}
