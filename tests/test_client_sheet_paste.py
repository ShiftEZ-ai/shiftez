"""Paste from Excel in the compiled client: a blank leaves the saved value alone, nothing is replaced unseen, and two
lines for one record are said, not guessed."""
import json
import subprocess

import pytest

FIELDS = {
    "pager": {"key": "pager", "label": "Pager", "kind": "text", "editable": True, "maxLength": 40},
    "until": {"key": "until", "label": "Last day", "kind": "date", "editable": True, "lastDay": True},
    "tags": {"key": "tags", "label": "Tags", "kind": "multi", "editable": True,
             "choices": [{"value": "t1", "label": "#north"}, {"value": "t2", "label": "#south"}]},
    "leads": {"key": "leads", "label": "Leads", "kind": "toggle", "editable": True},
    "name": {"key": "name", "label": "Name", "kind": "text", "editable": True, "required": True},
}
SAVED = {"pager": "100", "until": "2026-11-01", "tags": ["t1"], "leads": True, "name": "Synthetic person"}


def node(client_modules, module, expression, payload):
    script = (f"globalThis.document={{cookie:''}};const m=await import({json.dumps((client_modules / module).as_uri())});"
              f"const input=JSON.parse(process.argv[1]);console.log(JSON.stringify({expression}));")
    out = subprocess.run(["node", "--input-type=module", "-e", script, json.dumps(payload)],
                         capture_output=True, text=True, check=True, timeout=30)
    return json.loads(out.stdout)


def paste(client_modules, lines, fields, *, clear=False):
    """`lines`: (record, cells) as they were matched; the answer names each edit by record and field."""
    rows = {rid: {"id": rid, "revision": 1, **SAVED} for rid, _ in lines if rid}
    return node(client_modules, "sheet_paste.js",
                "(()=>{const r=m.lineEdits(input.lines.map(([id,cells])=>({cells,row:input.rows[id]})),"
                "input.fields.map((field,cell)=>({field,cell})),input.clear,"
                "(row,key,v)=>JSON.stringify(row[key]??null)!==JSON.stringify(v??null));"
                "return {edits:r.edits.map(e=>[e.row.id,e.key,e.value]),cleared:r.cleared,blanks:r.blanks,clashes:[...r.clashes]};})()",
                {"lines": lines, "rows": rows, "fields": [FIELDS[key] for key in fields], "clear": clear})


@pytest.mark.parametrize("key, empty", [("pager", None), ("until", None), ("tags", []), ("leads", False)])
def test_a_blank_keeps_the_saved_value_unless_clearing_is_chosen(client_modules, key, empty):
    for blank in ("", "  "):
        kept = paste(client_modules, [("a", [blank])], [key])
        assert (kept["edits"], kept["cleared"], kept["blanks"]) == ([], 0, 1)
    chosen = paste(client_modules, [("a", [""])], [key], clear=True)
    assert (chosen["edits"], chosen["cleared"]) == ([["a", key, empty]], 1)


def test_a_required_value_is_never_cleared(client_modules):
    assert paste(client_modules, [("a", [""])], ["name"], clear=True)["edits"] == []


def test_a_sheet_with_blanks_changes_only_the_filled_cells(client_modules):
    lines = [(f"r{n}", [str(200 + n) if n < 25 else ""]) for n in range(40)]
    kept = paste(client_modules, lines, ["pager"])
    assert (len(kept["edits"]), kept["blanks"], kept["cleared"]) == (25, 15, 0)
    chosen = paste(client_modules, lines, ["pager"], clear=True)
    assert (len(chosen["edits"]), chosen["cleared"]) == (40, 15)


def test_two_lines_that_differ_change_nothing_and_both_are_named(client_modules):
    lines = [("a", ["31/12/2026"]), ("b", ["31/12/2026"]), ("a", ["30/06/2027"])]
    result = paste(client_modules, lines, ["until"])
    assert result["edits"] == [["b", "until", "2027-01-01"]]
    assert result["clashes"] == [[0, "Last day: 31/12/2026 or 30/06/2027"], [2, "Last day: 31/12/2026 or 30/06/2027"]]
    # Also when one of them is what is saved already (31 October): the other is not taken in silence.
    saved = paste(client_modules, [("a", ["31/12/2026"]), ("a", ["31/10/2026"])], ["until"])
    assert saved["edits"] == [] and len(saved["clashes"]) == 2


def test_two_lines_that_agree_or_complete_each_other_are_one_change(client_modules):
    assert paste(client_modules, [("a", ["200"]), ("a", ["200"])], ["pager"]) == {
        "edits": [["a", "pager", "200"]], "cleared": 0, "blanks": 0, "clashes": []}
    both = paste(client_modules, [("a", ["200", ""]), ("a", ["", "31/12/2026"])], ["pager", "until"])
    assert both["edits"] == [["a", "pager", "200"], ["a", "until", "2027-01-01"]] and not both["clashes"]
    # With clearing chosen the blank is a value of its own, so the two lines differ.
    assert len(paste(client_modules, [("a", ["200"]), ("a", [""])], ["pager"], clear=True)["clashes"]) == 2


@pytest.mark.parametrize("saved, pasted, value, shown", [
    ("100", True, "200", True),   # replaces
    ("100", True, None, True),    # clears
    (None, True, "200", False),   # fills an empty value: nothing is lost
    ("100", False, "200", False),  # typed in the cell, not pasted
])
def test_a_paste_that_replaces_or_clears_is_shown_first(client_modules, saved, pasted, value, shown):
    assert node(client_modules, "sheet.js",
                "m.stageReview(new Map([['a',{row:{id:'a',pager:input.saved},cells:new Map([['pager',input.value]]),"
                "pasted:new Set(input.pasted?['pager']:[])}]]))",
                {"saved": saved, "pasted": pasted, "value": value}) is shown
