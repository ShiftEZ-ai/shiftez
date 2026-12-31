"""Unit tests for Issue #4849: single-pass session local date bounds and indexed coverage lookups in Schedule views."""
import json
import subprocess

import pytest

from .test_print_paper_layout_defects import PRINT_DOM


def run_node(script, payload=None):
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        input=None if payload is None else json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr[-3000:]
    return json.loads(result.stdout)


@pytest.mark.parametrize("case", [
    # Same-day session
    {
        "name": "same_day",
        "zone": "Etc/GMT-2",
        "shift": {"start": "2026-10-04T08:00:00+02:00", "end": "2026-10-04T16:00:00+02:00"},
        "expected_bounds": ["2026-10-04", "2026-10-04"],
        "days_sets": [
            (["2026-10-03", "2026-10-05"], False),
            (["2026-10-03", "2026-10-04", "2026-10-05"], True),
            ([], False),
        ],
    },
    # Midnight-exclusive end must not spill into the following local calendar day
    {
        "name": "midnight_exclusive_end",
        "zone": "Etc/GMT-2",
        "shift": {"start": "2026-10-04T20:00:00+02:00", "end": "2026-10-05T00:00:00+02:00"},
        "expected_bounds": ["2026-10-04", "2026-10-04"],
        "days_sets": [
            (["2026-10-05"], False),
            (["2026-10-04"], True),
            (["2026-10-05", "2026-10-06"], False),
        ],
    },
    # Single-instant midday (start === end): matches touchesDay semantics
    {
        "name": "single_instant_midday",
        "zone": "UTC",
        "shift": {"start": "2026-10-04T12:00:00Z", "end": "2026-10-04T12:00:00Z"},
        "expected_bounds": ["2026-10-04", "2026-10-04"],
        "days_sets": [
            (["2026-10-03"], False),
            (["2026-10-04"], True),
            (["2026-10-05"], False),
        ],
    },
    # Single-instant at local midnight (start === end): end-1ms is prior day -> touches no day
    {
        "name": "single_instant_midnight",
        "zone": "Etc/GMT-2",
        "shift": {"start": "2026-10-03T22:00:00Z", "end": "2026-10-03T22:00:00Z"},
        "expected_bounds": ["2026-10-04", "2026-10-03"],
        "days_sets": [
            (["2026-10-03", "2026-10-04", "2026-10-05"], False),
        ],
    },
    # Multi-day session with hidden weekdays (non-contiguous period.days)
    {
        "name": "hidden_weekdays_gap",
        "zone": "UTC",
        "shift": {"start": "2026-10-09T08:00:00Z", "end": "2026-10-10T18:00:00Z"},
        "expected_bounds": ["2026-10-09", "2026-10-10"],
        "days_sets": [
            # Fri & Sat hidden; Mon-Thu + Sun span around the session without containing it
            (["2026-10-05", "2026-10-06", "2026-10-07", "2026-10-08", "2026-10-11"], False),
            # Including Saturday matches
            (["2026-10-08", "2026-10-10", "2026-10-11"], True),
        ],
    },
    # Multi-day spanning 3 calendar days
    {
        "name": "multi_day_three_days",
        "zone": "UTC",
        "shift": {"start": "2026-10-08T18:00:00Z", "end": "2026-10-10T06:00:00Z"},
        "expected_bounds": ["2026-10-08", "2026-10-10"],
        "days_sets": [
            (["2026-10-07", "2026-10-11"], False),
            (["2026-10-09"], True),
            (["2026-10-07", "2026-10-10", "2026-10-11"], True),
        ],
    },
    # DST spring-forward in Europe/Berlin (2026-03-29 02:00 -> 03:00), midnight-exclusive end
    {
        "name": "dst_spring_forward_berlin_midnight_end",
        "zone": "Europe/Berlin",
        "shift": {"start": "2026-03-29T00:30:00+01:00", "end": "2026-03-29T22:00:00Z"},
        "expected_bounds": ["2026-03-29", "2026-03-29"],
        "days_sets": [
            (["2026-03-28", "2026-03-30"], False),
            (["2026-03-29"], True),
        ],
    },
    # DST spring-forward overnight in America/New_York (2026-03-08 02:00 -> 03:00)
    {
        "name": "dst_spring_forward_ny_overnight",
        "zone": "America/New_York",
        "shift": {"start": "2026-03-07T22:00:00-05:00", "end": "2026-03-08T06:00:00-04:00"},
        "expected_bounds": ["2026-03-07", "2026-03-08"],
        "days_sets": [
            (["2026-03-06", "2026-03-09"], False),
            (["2026-03-07"], True),
            (["2026-03-08"], True),
        ],
    },
    # DST fall-back in Europe/Berlin (2026-10-25 03:00 -> 02:00), midnight-exclusive end
    {
        "name": "dst_fall_back_berlin_midnight_end",
        "zone": "Europe/Berlin",
        "shift": {"start": "2026-10-25T00:30:00+02:00", "end": "2026-10-25T23:00:00Z"},
        "expected_bounds": ["2026-10-25", "2026-10-25"],
        "days_sets": [
            (["2026-10-24", "2026-10-26"], False),
            (["2026-10-25"], True),
        ],
    },
    # DST fall-back overnight in America/New_York (2026-11-01 02:00 -> 01:00)
    {
        "name": "dst_fall_back_ny_overnight",
        "zone": "America/New_York",
        "shift": {"start": "2026-10-31T22:00:00-04:00", "end": "2026-11-01T06:00:00-05:00"},
        "expected_bounds": ["2026-10-31", "2026-11-01"],
        "days_sets": [
            (["2026-10-30", "2026-11-02"], False),
            (["2026-10-31"], True),
            (["2026-11-01"], True),
        ],
    },
], ids=lambda c: c["name"])
def test_session_day_bounds_and_touches_any_day_match_touches_day(client_modules, case):
    mod = json.dumps((client_modules / "planner_logic.js").as_uri())
    script = f"""
const m = await import({mod});
const c = JSON.parse((await import('node:fs')).readFileSync(0, 'utf8'));
const bounds = m.sessionDayBounds(c.shift, c.zone);
const results = c.days_sets.map(([days, expected]) => ({{
  expected,
  anyDay: m.touchesAnyDay(c.shift, days, c.zone),
  viaTouchesDay: days.some(d => m.touchesDay(c.shift, d, c.zone)),
}}));
const rangeCheck = c.days_sets
  .filter(([days]) => days.length >= 2)
  .map(([days]) => ({{
    spanTouches: m.touchesDay(c.shift, days[0], c.zone, days.at(-1)),
    expectedSpan: bounds[0] <= days.at(-1) && days[0] <= bounds[1],
  }}));
console.log(JSON.stringify({{bounds, results, rangeCheck}}));
"""
    out = run_node(script, case)
    assert out["bounds"] == case["expected_bounds"]
    for item in out["results"]:
        assert item["anyDay"] is item["expected"]
        assert item["anyDay"] is item["viaTouchesDay"]
    for item in out["rangeCheck"]:
        assert item["spanTouches"] is item["expectedSpan"]


def test_touches_any_day_and_schedule_view_convert_session_bounds_once_per_session(client_modules):
    """Proof of O(1) date conversions per session instead of O(days), with zero wall-clock assertions."""
    logic_uri = json.dumps((client_modules / "planner_logic.js").as_uri())
    tools_uri = json.dumps((client_modules / "planner_tools.js").as_uri())
    week_uri = json.dumps((client_modules / "planner_week.js").as_uri())
    script = f"""{PRINT_DOM}
const logic = await import({logic_uri});
const {{scheduleView}} = await import({tools_uri});
const {{weekView}} = await import({week_uri});

const days31 = Array.from({{length: 31}}, (_, i) => `2026-10-${{String(i + 1).padStart(2, '0')}}`);
let parses = 0;
const origParse = Date.parse;
Date.parse = v => {{ parses++; return origParse(v); }};

// Direct helper check: 31 non-matching days still convert start and end exactly once.
let startReads = 0, endReads = 0;
const outside = {{
  get start() {{ startReads++; return '2026-11-15T08:00:00Z'; }},
  get end() {{ endReads++; return '2026-11-15T16:00:00Z'; }},
}};
const directMatch = logic.touchesAnyDay(outside, days31, 'Europe/Berlin');
const directCounts = {{startReads, endReads, parses}};

// Empty days does zero conversions.
startReads = 0; endReads = 0; parses = 0;
const emptyMatch = logic.touchesAnyDay(outside, [], 'Europe/Berlin');
const emptyCounts = {{startReads, endReads, parses}};

// End-to-end scheduleView Month redraw with 25 sessions outside the 31-day window:
// filter step must convert each session once (25), not 25 * 31 = 775 times.
let viewStartReads = 0, viewEndReads = 0;
parses = 0;
const shifts = Array.from({{length: 25}}, (_, i) => ({{
  id: 'out-' + i,
  assignment_type_id: 't1',
  location_id: 'l1',
  service_ids: [],
  participants: [],
  type_snapshot: {{name: 'Clinic', definition: {{}}}},
  get start() {{ viewStartReads++; return `2026-11-${{String((i % 20) + 1).padStart(2, '0')}}T08:00:00Z`; }},
  get end() {{ viewEndReads++; return `2026-11-${{String((i % 20) + 1).padStart(2, '0')}}T16:00:00Z`; }},
}}));
const ctx = {{
  me: {{organisation: {{timezone: 'Europe/Berlin', week_start: 0}}, department: {{}}}},
  permits: () => false,
  navigate() {{}},
  catalogues: {{
    people: [], assignment_types: [], services: [], locations: [{{id: 'l1', name: 'Room 1'}}],
    categories: [], memberships: [], rotation_types: [], programmes: [], programme_memberships: [],
  }},
}};
const data = {{
  workspace: {{id: 'w1', name: 'Rota', revision: 1, status: 'draft', starts_on: '2026-10-01', ends_on: '2026-11-01', validation: {{findings: [], coverage: []}}}},
  shifts, wishes: [], leave: [],
}};
const hooks = {{name: () => '', code: () => '', details() {{}}, view() {{}}, menu: () => [], refresh() {{}}, selected: new Set(), editable: false, dnd: n => n, fresh: true, checks: true}};
const enough = new Error('stop');
weekView.look = {{list: () => {{ throw enough; }}}};
try {{
  scheduleView(ctx, globalThis.document.createElement('div'), data, {{}}, 'list', 'month', 0, () => {{}}, hooks, {{
    unit: 'month', days: days31, page: 0, has_previous: false, has_next: false, label: '2026-10',
  }});
}} catch (e) {{ if (e !== enough) throw e; }}

console.log(JSON.stringify({{
  directMatch, directCounts, emptyMatch, emptyCounts,
  kept: weekView.kept,
  viewCounts: {{viewStartReads, viewEndReads, parses}},
}}));
"""
    out = run_node(script)
    assert out["directMatch"] is False
    assert out["directCounts"] == {"startReads": 1, "endReads": 1, "parses": 1}
    assert out["emptyMatch"] is False
    assert out["emptyCounts"] == {"startReads": 0, "endReads": 0, "parses": 0}
    assert out["kept"] == []
    assert out["viewCounts"] == {"viewStartReads": 25, "viewEndReads": 25, "parses": 25}


def test_coverage_index_canonical_export_and_edge_cases(client_modules):
    """coverageIndex is shared across planner_logic and planner_week, preserves row order, and skips missing shift_id."""
    logic_uri = json.dumps((client_modules / "planner_logic.js").as_uri())
    week_uri = json.dumps((client_modules / "planner_week.js").as_uri())
    script = f"""{PRINT_DOM}
const logic = await import({logic_uri});
const week = await import({week_uri});

const rows = [
  {{status: 'gap', required: 2, available_eligible: 0, places_open: 2}},
  {{shift_id: null, status: 'gap', required: 2, available_eligible: 0, places_open: 2}},
  {{shift_id: '', status: 'gap', required: 2, available_eligible: 0, places_open: 2}},
  {{shift_id: 's1', tag: 'first', status: 'covered', required: 1, available_eligible: 1, places_open: 0}},
  {{shift_id: 's2', tag: 'only', status: 'gap', required: 2, available_eligible: 1, places_open: 1}},
  {{shift_id: 's1', tag: 'second', status: 'gap', required: 3, available_eligible: 1, places_open: 2}},
  {{shift_id: 's1', tag: 'third', status: 'covered', required: 1, available_eligible: 1, places_open: 0}},
];
const idx = logic.coverageIndex(rows);
const ws = {{id: 'w', validation: {{coverage: rows, findings: []}}}};
const checkIds = ['s0', 's1', 's2', 'undefined', 'null', ''];
const parity = Object.fromEntries(checkIds.map(id => [id, {{
  indexed: (idx.get(id) || []).map(r => r.tag),
  viaRowsOf: logic.coverageRowsOf(ws, id).map(r => r.tag),
  unindexed: rows.filter(r => r.shift_id === id).map(r => r.tag),
}}]));
console.log(JSON.stringify({{
  sameExport: logic.coverageIndex === week.coverageIndex,
  keys: [...idx.keys()],
  nullLookup: logic.coverageRowsOf(ws, null),
  undefLookup: logic.coverageRowsOf(ws, undefined),
  parity,
}}));
"""
    out = run_node(script)
    assert out["sameExport"] is True
    assert out["keys"] == ["s1", "s2"]
    assert out["nullLookup"] == []
    assert out["undefLookup"] == []
    for sid, entry in out["parity"].items():
        if sid == "":
            # Rows without a real shift_id (including '') are skipped by coverageIndex
            assert entry["indexed"] == []
            assert entry["viaRowsOf"] == []
        else:
            assert entry["indexed"] == entry["unindexed"], sid
            assert entry["viaRowsOf"] == entry["unindexed"], sid
    assert out["parity"]["s1"]["indexed"] == ["first", "second", "third"]


def test_coverage_and_list_views_index_coverage_rows_linearly_with_identical_output(client_modules):
    """Coverage and List views scan coverage rows O(sessions + coverage), not O(sessions * coverage), and preserve output."""
    logic_uri = json.dumps((client_modules / "planner_logic.js").as_uri())
    tools_uri = json.dumps((client_modules / "planner_tools.js").as_uri())
    week_uri = json.dumps((client_modules / "planner_week.js").as_uri())
    script = f"""{PRINT_DOM}
const logic = await import({logic_uri});
const {{scheduleView}} = await import({tools_uri});
const {{weekView}} = await import({week_uri});

const day = '2026-10-05';
const numSessions = 40;
const shifts = Array.from({{length: numSessions}}, (_, i) => ({{
  id: 's' + i,
  start: day + 'T08:00:00Z',
  end: day + 'T16:00:00Z',
  assignment_type_id: 't' + (i % 5),
  location_id: 'l1',
  service_ids: [],
  participants: [{{id: 'a' + i, person_id: 'p1', start: day + 'T08:00:00Z', end: day + 'T16:00:00Z', participation: 'staff'}}],
  type_snapshot: {{name: 'Duty ' + (i % 5), definition: {{}}}},
}}));

// Build varied coverage rows: 0 rows (i % 4 === 0), 1 row (i % 4 === 1), 2 rows (i % 4 === 2), 3 rows (i % 4 === 3),
// plus rows with missing/null/empty shift_id.
const rawCoverage = [
  {{status: 'gap', required: 9, available_eligible: 0, places_open: 9}},
  {{shift_id: null, status: 'gap', required: 9, available_eligible: 0, places_open: 9}},
  {{shift_id: '', status: 'gap', required: 9, available_eligible: 0, places_open: 9}},
];
for (let i = 0; i < numSessions; i++) {{
  const sid = 's' + i;
  if (i % 4 === 1) {{
    rawCoverage.push({{shift_id: sid, status: 'covered', required: 1, available_eligible: 1, places_open: 0, places_needed: 1, places_filled: 1}});
  }} else if (i % 4 === 2) {{
    rawCoverage.push({{shift_id: sid, status: 'covered', required: 1, available_eligible: 1, places_open: 0, places_needed: 1, places_filled: 1}});
    rawCoverage.push({{shift_id: sid, status: 'gap', required: 2, available_eligible: 1, places_open: 1, places_needed: 2, places_filled: 1}});
  }} else if (i % 4 === 3) {{
    rawCoverage.push({{shift_id: sid, status: 'gap', required: 2, available_eligible: 2, places_open: 0, places_needed: 2, places_filled: 2}});
    rawCoverage.push({{shift_id: sid, status: 'gap', required: 3, available_eligible: 1, places_open: 2, places_needed: 3, places_filled: 1}});
    rawCoverage.push({{shift_id: sid, status: 'covered', required: 1, available_eligible: 1, places_open: 0, places_needed: 1, places_filled: 1}});
  }}
}}

function instrumentedCoverage(counter) {{
  return rawCoverage.map(row => {{
    const clone = {{...row}};
    if ('shift_id' in row) {{
      const val = row.shift_id;
      Object.defineProperty(clone, 'shift_id', {{
        enumerable: true,
        get() {{ counter.reads++; return val; }},
      }});
    }}
    return clone;
  }});
}}

const ctx = {{
  me: {{organisation: {{timezone: 'UTC', week_start: 0}}, department: {{}}}},
  permits: () => false,
  navigate() {{}},
  catalogues: {{
    people: [{{id: 'p1', display_name: 'Staff 01'}}],
    assignment_types: [], services: [], locations: [{{id: 'l1', name: 'Room 1'}}],
    categories: [], memberships: [], rotation_types: [], programmes: [], programme_memberships: [],
  }},
}};
const hooks = {{name: p => p?.display_name || '', code: () => '', details() {{}}, view() {{}}, menu: () => [], refresh() {{}}, selected: new Set(), editable: false, dnd: n => n, fresh: true, checks: true}};
const period = {{unit: 'day', days: [day], page: 0, has_previous: false, has_next: false, label: day}};

// 1. Coverage view (40 sessions vs 80 sessions over the same coverage rows: reads must not grow with sessions)
function runCoverage(sessionList) {{
  const counter = {{reads: 0}};
  const data = {{
    workspace: {{id: 'w-cov', name: 'Rota', revision: 1, status: 'draft', starts_on: day, ends_on: '2026-10-06',
      validation: {{findings: [], coverage: instrumentedCoverage(counter)}}}},
    shifts: sessionList, wishes: [], leave: [],
  }};
  weekView.look = undefined;
  const host = globalThis.document.createElement('div');
  scheduleView(ctx, host, data, {{}}, 'coverage', 'day', 0, () => {{}}, hooks, period);
  return {{
    reads: counter.reads,
    cells: host.querySelectorAll('button.cov-cell').map(btn => ({{
      sessions: btn.getAttribute('data-session'),
      tip: btn.getAttribute('data-tip'),
    }})),
  }};
}}
const extraShifts = Array.from({{length: numSessions}}, (_, i) => ({{
  id: 'extra-' + i,
  start: day + 'T08:00:00Z',
  end: day + 'T16:00:00Z',
  assignment_type_id: 't' + (i % 5),
  location_id: 'l1',
  service_ids: [],
  participants: [],
  type_snapshot: {{name: 'Duty ' + (i % 5), definition: {{}}}},
}}));
const cov40 = runCoverage(shifts);
const cov80 = runCoverage([...shifts, ...extraShifts]);

// Expected coverage projection labels per duty bucket via unindexed scan
const expectedCovTips = Array.from({{length: 5}}, (_, t) => {{
  const bucket = shifts.filter(s => s.assignment_type_id === 't' + t);
  const labels = [...new Set(bucket.flatMap(s => logic.coverageProjection(rawCoverage.filter(r => r.shift_id === s.id), [], true).labels))];
  return labels.join(' | ');
}});

// 2. List view (40 sessions vs 80 sessions over the same coverage rows: reads must not grow with sessions)
function runList(sessionList) {{
  const counter = {{reads: 0}};
  const data = {{
    workspace: {{id: 'w-list', name: 'Rota', revision: 1, status: 'draft', starts_on: day, ends_on: '2026-10-06',
      validation: {{findings: [], coverage: instrumentedCoverage(counter)}}}},
    shifts: sessionList, wishes: [], leave: [],
  }};
  let columns;
  const enough = new Error('columns');
  weekView.look = {{list: own => {{ columns = own; throw enough; }}}};
  try {{
    scheduleView(ctx, globalThis.document.createElement('div'), data, {{}}, 'list', 'day', 0, () => {{}}, hooks, period);
  }} catch (e) {{ if (e !== enough) throw e; }}
  const statusCol = columns.find(c => c.key === 'status');
  const statuses = sessionList.map(s => [s.id, statusCol.facet(s), statusCol.text(s)]);
  return {{reads: counter.reads, statuses}};
}}
const list40 = runList(shifts);
const list80 = runList([...shifts, ...extraShifts]);
const expectedListStatuses = shifts.map(s => {{
  const text = logic.coverageText(logic.coverageProjection(rawCoverage.filter(r => r.shift_id === s.id), [], true));
  return [s.id, text, text];
}});

console.log(JSON.stringify({{
  coverageRowCount: rawCoverage.length,
  numSessions,
  covReads40: cov40.reads,
  covReads80: cov80.reads,
  listReads40: list40.reads,
  listReads80: list80.reads,
  covCells: cov40.cells,
  expectedCovTips,
  listStatuses: list40.statuses,
  expectedListStatuses,
}}));
"""
    out = run_node(script)
    # Strictly linear O(coverage) reads with zero per-session scan growth when doubling sessions
    assert out["covReads40"] <= 6 * out["coverageRowCount"], out
    assert out["covReads80"] == out["covReads40"], out
    assert out["listReads40"] <= 6 * out["coverageRowCount"], out
    assert out["listReads80"] == out["listReads40"], out
    assert len(out["covCells"]) == 5
    for cell, expected_state in zip(out["covCells"], out["expectedCovTips"]):
        assert expected_state in cell["tip"], (cell, expected_state)
    assert out["listStatuses"] == out["expectedListStatuses"]
