"""Exact TypeScript fix_list_delta applier & row-hash parity with Python (#4305 PR 2).

Runs the real compiled modules in Node (logic only, no DOM):
- leanRowHash matches packages.domain.rota_summary.lean_row_hash across Unicode,
  floats, optional flags, and attribution.
- applyFixDelta applies lean rows + set/dict/list patches, derives `new`, enforces
  exact order + every row hash, and wires the evidence loader for (revision, fp).
- Fails closed (returns null so the page drops the held list and reads view=lean) on
  wrong base, tampered row hash, group view / attribution, amendment, reread_required,
  stale inputs, workspace_reread_required, or an older replayed receipt.
"""

import json
import shutil
import subprocess

from packages.domain.rota_summary import (
    UNASSIGNED_LEAN_ATTRIBUTION,
    fix_list_delta,
    hashed_lean_fix_list,
    lean_row_hash,
)

NODE = shutil.which("node") or "node"


def _node(client_modules, script, payload):
    out = subprocess.run(  # noqa: S603
        [NODE, "--input-type=module", "-e", script, json.dumps(payload)],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return json.loads(out.stdout)


def _full_cause(
    cid,
    *,
    level="must",
    shifts=("s1", "s2"),
    people=(),
    sentence=None,
    new=False,
    safety=False,
    detail_line="1 shift · needs cover",
    session_findings=None,
    finding_keys=None,
    action_kind="assign",
    shift_id=None,
    attribution=None,
    already_published=False,
):
    sids = sorted(shifts)
    pids = sorted(people)
    sf = dict(
        session_findings
        if session_findings is not None
        else {sid: f"GAP|{cid}|{sid}" for sid in sids}
    )
    fkeys = list(finding_keys if finding_keys is not None else sf.values())
    scope = {
        "person_ids": pids,
        "shift_ids": sids,
        "starts_on": "2026-10-05",
        "ends_on": "2026-10-11",
        "classification": None,
        "prefills": [],
        **({"shift_id": shift_id} if shift_id else {}),
    }
    action = {
        "kind": action_kind,
        "available": True,
        "unavailable_reason": None,
        "scope": scope,
    }
    row = {
        "id": cid,
        "level": level,
        "sentence": sentence or f"Cause {cid} — needs cover · “Rule”",
        "shift_ids": sids,
        "person_ids": pids,
        "group": None
        if level == "must"
        else {"key": "fill", "label": "Fill open places", "order": 1},
        "action": action,
        "fixes": [action],
        "safety": safety,
        "acknowledgeable": not safety,
        "new": new,
        "detail_line": detail_line,
        "supervisor_shortfalls": [],
        "where": {"label": "Clinic A"},
        "session_findings": sf,
        "finding_keys": fkeys,
        "rule_lines": [
            {
                "rule_id": "r1",
                "line_id": "l1",
                "line": 0,
                "slot": "min",
                "source_kind": "policy",
                "policy_revision": 2,
                "comparison": "min",
                "catalogue_id": None,
                "adjustable": True,
                "exception_allowed": False,
            }
        ],
        "rule_version": 2,
        "remediation_type": "schedule",
        "evidence": [],
        "acknowledgement": None,
        "attribution": attribution,
    }
    if already_published:
        row["already_published"] = True
    return row


def _full_list(
    causes,
    *,
    workspace_id="w1",
    revision=3,
    fingerprint="fp-1",
    checked_at="2026-10-04T08:00:00.123456Z",
    planning_context=None,
):
    must = sum(1 for c in causes if c["level"] == "must")
    could = len(causes) - must
    return {
        "workspace_id": workspace_id,
        "revision": revision,
        "fingerprint": fingerprint,
        "summary": {
            "must": must,
            "could": could,
            "checking": False,
            "check_status": "succeeded",
            "check_queued_at": "2026-10-04T07:59:00Z",
            "check_started_at": "2026-10-04T07:59:01Z",
            "check_completed_at": "2026-10-04T07:59:05Z",
            "population_note": None,
            "since": {"at": checked_at, "cleared": 0, "new": 0},
            "checked_at": checked_at,
            "places_filled": 1,
            "places_total": 4,
            "places_open": 3,
            "checks_must": must,
            "checks_could": could,
            "fairness_checks": 0,
            "acknowledged": 0,
            "submit_blocked": must > 0,
            "submission_issue": None,
            "score": None if must else 95.0,
            "uncapped_score": 95.0,
        },
        "causes": causes,
        "review_items": [],
        "planning_context": planning_context,
        "rule_notices": [],
    }


def _apply_via_node(client_modules, held_lean, delta, opts=None):
    mod_uri = json.dumps((client_modules / "fix_list.js").as_uri())
    script = (
        f"const m=await import({mod_uri});"
        "const a=JSON.parse(process.argv[1]);"
        "const d=m.fixDeltaOf({fix_list_delta:a.delta});"
        "const res=d?.complete?m.applyFixDelta(a.held,d,a.opts||{}):null;"
        "console.log(JSON.stringify(res));"
    )
    return _node(
        client_modules, script, {"held": held_lean, "delta": delta, "opts": opts or {}}
    )


def test_closed_panel_same_counts_invalidate_released_footer():
    from apps.api.services.planning import legacy_fix_reply

    before = _full_list([_full_cause("gap", shifts=("filled", "open"))])
    after = _full_list([_full_cause("gap", shifts=("open",))], revision=4)
    delta = fix_list_delta(before, after)
    assert delta["changed"] == ["gap"] and "causes" not in delta
    reply = {"workspace": {"id": "w1", "revision": 4}, "fix_list_delta": delta}

    def footer(saved):
        # v0.1.10 applyFixReply ignores incomplete deltas. With unchanged inputs,
        # fixHealth uses the closed panel's list if both level counts still agree.
        held = None if saved.get("workspace_reread_required") else before
        if held and all(held["summary"][k] == after["summary"][k] for k in ("must", "could")):
            return held["causes"][0]["shift_ids"]
        return after["causes"][0]["shift_ids"]

    assert footer(reply) == ["filled", "open"]
    assert footer(legacy_fix_reply(reply)) == ["open"]
    # A reader-specific projection may already have removed the patch.
    stripped = {k: v for k, v in delta.items() if k != "lean_patch"}
    assert footer(legacy_fix_reply({**reply, "fix_list_delta": stripped})) == ["open"]
    rows = [{"results": [reply]}]
    batch = legacy_fix_reply({"items": rows, "rows": rows, "delta": None})
    assert batch["workspace"] == reply["workspace"] and footer(batch) == ["open"]
    for field in ("items", "rows"):
        assert footer(batch[field][0]["results"][0]) == ["open"]
    assert "lean_patch" in reply["fix_list_delta"] and "workspace_reread_required" not in reply


def test_same_count_edit_beyond_first_page_matches_reload(client_modules):
    module = json.dumps((client_modules / "fix_list.js").as_uri())
    size = _node(client_modules, f"console.log((await import({module})).FIX_LIST_PAGE_SIZE)", {})
    first = [_full_cause(str(i), shifts=(f"s{i}",)) for i in range(size)]
    before = _full_list([*first, _full_cause("last", shifts=("filled", "open"))])
    after = _full_list([*first, _full_cause("last", shifts=("open",))], revision=4)
    delta = fix_list_delta(before, after)
    delta["base"]["revision"] = 3
    assert delta["changed"] == ["last"]
    result = _apply_via_node(client_modules, hashed_lean_fix_list(before), delta, {"revision": 4})
    assert result["summary"]["must"] == size + 1
    assert result["causes"][size]["shift_ids"] == ["open"]
    assert [(c["id"], c["row_hash"]) for c in result["causes"]] == [
        (c["id"], c["row_hash"]) for c in hashed_lean_fix_list(after)["causes"]
    ]


def test_high_churn_rereads_before_projecting_and_limits_utf8_bytes(monkeypatch):
    from apps.api.services.planning import legacy_fix_reply
    from packages.domain import rota_summary as rs

    before = _full_list([])
    row = _full_cause("one", new=True, sentence="界" * (rs.MAX_FIX_PATCH_BYTES // 2))
    delta = fix_list_delta(before, _full_list([row]))
    assert delta["new"] == ["one"] and delta["reread_required"] is True
    assert "lean_patch" not in delta and "causes" not in delta

    def unexpected(*args, **kwargs):
        raise AssertionError("large imports must not project individual rows")

    monkeypatch.setattr(rs, "lean_cause_row", unexpected)
    causes = [_full_cause(str(i), new=True) for i in range(rs.MAX_FIX_PATCH_ROWS + 1)]
    delta = fix_list_delta(before, _full_list(causes))
    assert delta["new"] == sorted(cause["id"] for cause in causes)
    assert delta["reread_required"] is True and "lean_patch" not in delta
    reply = legacy_fix_reply({"workspace": {"id": "w1", "revision": 4}, "fix_list_delta": delta})
    assert reply["workspace_reread_required"] is True and "fix_list_delta" not in reply


def test_existing_cause_unexpectedly_marked_new_requires_reload(client_modules):
    before = _full_list([_full_cause("same")])
    after = _full_list([_full_cause("same", new=True)], revision=4)
    delta = fix_list_delta(before, after)
    delta["base"]["revision"] = before["revision"]
    assert delta["new"] == []
    assert _apply_via_node(client_modules, hashed_lean_fix_list(before), delta, {"revision": 4}) is None


def test_typescript_lean_row_hash_matches_python_exactly(client_modules):
    rows = [
        hashed_lean_fix_list(
            _full_list(
                [
                    _full_cause(
                        "c1",
                        shifts=("s1", "s2", "s3"),
                        new=True,
                        safety=True,
                        shift_id="s1",
                    ),
                    _full_cause(
                        "c2",
                        level="could",
                        shifts=("s4",),
                        people=("p1",),
                        new=False,
                        attribution=UNASSIGNED_LEAN_ATTRIBUTION,
                        already_published=True,
                    ),
                    _full_cause(
                        "c3",
                        shifts=("s5",),
                        sentence="Unicode · — “quote” 100%",
                        detail_line="2.0 shifts",
                    ),
                ]
            )
        )["causes"],
    ][0]
    # Also test whole-number float normalization (1.0 -> 1) and unassigned attribution.
    rows.append(
        {
            **rows[0],
            "supervisor_shortfalls": [{"display_name": "Dr A", "shortfall": 2.0}],
        }
    )
    py_hashes = [lean_row_hash(row) for row in rows]
    mod_uri = json.dumps((client_modules / "fix_list.js").as_uri())
    script = (
        f"const m=await import({mod_uri});"
        "const rows=JSON.parse(process.argv[1]);"
        "console.log(JSON.stringify(rows.map(r=>m.leanRowHash(r))));"
    )
    ts_hashes = _node(client_modules, script, rows)
    assert ts_hashes == py_hashes
    assert all(len(h) == 16 for h in ts_hashes)


def test_typescript_lean_row_hash_numeric_and_json_parity(client_modules):
    vectors = [
        {"id": "x", "scope": {"a": 1e-7}},
        {"id": "e6", "v": 1e-6},
        {"id": "e5", "v": 1e-5},
        {"id": "e4", "v": 1e-4},
        {"id": "neg_e7", "v": -1e-7},
        {"id": "zero_int", "v": 0},
        {"id": "zero_flt", "v": 0.0},
        {"id": "neg_zero", "v": -0.0},
        {"id": "one_int", "v": 1},
        {"id": "one_flt", "v": 1.0},
        {"id": "neg_one_flt", "v": -1.0},
        {"id": "one_half", "v": 1.5},
        {"id": "neg_two_quarter", "v": -2.25},
        {"id": "e16", "v": 1e16},
        {"id": "large_exact_integer", "v": 2**53},
        {"id": "e20", "v": 1e20},
        {"id": "e21", "v": 1e21},
        {"id": "e_neg300", "v": 1e-300},
        {"id": "e308", "v": 1e308},
        {"id": "pi", "v": 3.141592653589793},
        {"id": "point1_plus_point2", "v": 0.1 + 0.2},
        {"id": "bool_true", "v": True},
        {"id": "bool_false", "v": False},
        {"id": "null_val", "v": None},
        {
            "id": "nested_unicode",
            "text": "Café — “é” · 日本語",
            "nested": {
                "list": [1e-7, -0.0, 1.0, True, False, None, {"k": 1e21}],
                "neg": -2.25,
            },
        },
    ]
    py_hashes = [lean_row_hash(row) for row in vectors]
    mod_uri = json.dumps((client_modules / "fix_list.js").as_uri())
    script = (
        f"const m=await import({mod_uri});"
        "const rows=JSON.parse(process.argv[1]);"
        "console.log(JSON.stringify(rows.map(r=>m.leanRowHash(r))));"
    )
    ts_hashes = _node(client_modules, script, vectors)
    assert ts_hashes == py_hashes

    # Canonical equivalences & bool/int separation.
    assert lean_row_hash({"id": "z", "v": 0}) == lean_row_hash({"id": "z", "v": 0.0})
    assert lean_row_hash({"id": "z", "v": 0}) == lean_row_hash({"id": "z", "v": -0.0})
    assert lean_row_hash({"id": "o", "v": 1}) == lean_row_hash({"id": "o", "v": 1.0})
    assert lean_row_hash({"id": "b", "v": True}) != lean_row_hash({"id": "b", "v": 1})
    assert lean_row_hash({"id": "b", "v": False}) != lean_row_hash({"id": "b", "v": 0})
    # Non-finite floats fail safely to canonical null on both sides.
    assert lean_row_hash({"id": "nf", "v": float("nan")}) == lean_row_hash(
        {"id": "nf", "v": None}
    )
    assert lean_row_hash({"id": "nf", "v": float("inf")}) == lean_row_hash(
        {"id": "nf", "v": None}
    )


def test_typescript_lean_row_hash_surrogates_unicode_and_escapes(client_modules):
    vectors = [
        {"id": "del", "v": {"\x7f": "a\x7fb"}},
        {"id": "lone_high", "v": "\ud800"},
        {"id": "lone_low", "v": "\udc00"},
        {
            "id": "nested",
            "scope": {"\ud800k": ["\udc00", {"s": "a\ud800b"}]},
        },
        {"id": "emoji_simple", "v": "\U0001f600"},
        {"id": "emoji_zwj", "v": "\U0001f468\u200d\U0001f469\u200d\U0001f467"},
        {"id": "arabic_bmp", "v": "مناوبة · café"},
        {"id": "literal_escape", "v": "\\ud800"},
        {"id": "controls", "v": '\x00\x1f\n\t"\\'},
        {
            "id": "mixed_key_order",
            "scope": {
                "\ue000": "bmp_private_use",
                "\U0001f600": "astral_emoji",
                "\ud800": "lone_high_key",
                "a": "ascii",
            },
        },
    ]
    py_hashes = [lean_row_hash(row) for row in vectors]
    mod_uri = json.dumps((client_modules / "fix_list.js").as_uri())
    script = (
        f"const m=await import({mod_uri});"
        "const rows=JSON.parse(process.argv[1]);"
        "console.log(JSON.stringify(rows.map(r=>m.leanRowHash(r))));"
    )
    ts_hashes = _node(client_modules, script, vectors)
    assert ts_hashes == py_hashes
    assert all(len(h) == 16 for h in ts_hashes)
    assert py_hashes[1] != lean_row_hash({"id": "lone_high", "v": "\\ud800"})


def test_exact_delta_with_scientific_float_applies_without_reread(client_modules):
    before_cause = _full_cause("x", shifts=("s1", "s2"), new=False)
    after_cause = _full_cause("x", shifts=("s2",), new=False)
    after_cause["action"]["scope"]["prefills"] = [{"scope": {"a": 1e-7}, "b": 1e-5}]
    after_cause["fixes"][0]["scope"]["prefills"] = [{"scope": {"a": 1e-7}, "b": 1e-5}]
    before_full = _full_list([before_cause], revision=3, fingerprint="fp-1")
    after_full = _full_list([after_cause], revision=4, fingerprint="fp-2")

    held_lean = hashed_lean_fix_list(before_full)
    delta = fix_list_delta(before_full, after_full)
    delta["base"] = {**delta["base"], "revision": 3}
    delta["fingerprint"] = "fp-2"
    opts = {"workspaceId": "w1", "revision": 4, "fingerprint": "fp-2"}

    applied = _apply_via_node(client_modules, held_lean, delta, opts)
    assert applied is not None
    assert applied["causes"][0]["action"]["scope"]["prefills"] == [
        {"scope": {"a": 1e-7}, "b": 1e-5}
    ]

    # Also prove direct delta patch introducing {'scope': {'a': 1e-7}} on a lean row.
    base_row = {**held_lean["causes"][0], "scope": {"a": 1.0}}
    base_row["row_hash"] = lean_row_hash(base_row)
    next_row = {**base_row, "scope": {"a": 1e-7}}
    next_hash = lean_row_hash(next_row)
    direct_held = {**held_lean, "causes": [base_row]}
    direct_delta = {
        **delta,
        "cleared": [],
        "new": [],
        "changed": ["x"],
        "lean_patch": {
            "rows": [["x", next_hash]],
            "causes": [],
            "patches": {"x": {"$d": {"scope": {"$d": {"a": 1e-7}}}}},
        },
    }
    direct_applied = _apply_via_node(client_modules, direct_held, direct_delta, opts)
    assert direct_applied is not None
    assert direct_applied["causes"][0]["scope"] == {"a": 1e-7}
    assert direct_applied["causes"][0]["row_hash"] == next_hash


def test_exact_delta_reconstructs_order_patches_derived_new_and_evidence_loader(
    client_modules,
):
    before_full = _full_list(
        [
            _full_cause(
                "a",
                shifts=("s1", "s2", "s3"),
                new=True,
                shift_id="s1",
                detail_line="3 shifts",
            ),
            _full_cause("b", shifts=("s4",), new=True),
            _full_cause("c", level="could", shifts=("s5",), new=True),
        ],
        revision=3,
        fingerprint="fp-1",
        checked_at="2026-10-04T08:00:00.123456Z",
    )
    after_full = _full_list(
        [
            # Server ranks new cause 'd' ahead of 'a', clears 'b', patches 'a'
            # via set/dict diffs, and clears stale 'new' on 'a' and 'c' (Rule 3).
            {**_full_cause("d", shifts=("s9",), new=True, shift_id="s9"), "absence_open": "supervision"},
            _full_cause(
                "a",
                shifts=("s2", "s3"),
                new=False,
                shift_id="s2",
                detail_line="2 shifts",
            ),
            _full_cause("c", level="could", shifts=("s5",), new=False),
        ],
        revision=4,
        fingerprint="fp-2",
        checked_at="2026-10-04T08:01:00.654321Z",
    )

    before_lean = hashed_lean_fix_list(before_full)
    after_lean = hashed_lean_fix_list(after_full)
    delta = fix_list_delta(before_full, after_full)
    delta["base"] = {**delta["base"], "revision": 3}
    delta["fingerprint"] = "fp-2"

    # Patches use set/dict diffs rather than duplicating full causes.
    assert (
        delta["changed"] == ["a"]
        and delta["new"] == ["d"]
        and delta["cleared"] == ["b"]
    )
    assert "causes" not in delta  # Older pages require this field before applying a delta.
    patch = delta["lean_patch"]
    assert [c["id"] for c in patch["causes"]] == ["d"]
    assert patch["causes"][0]["absence_open"] == after_lean["causes"][0]["absence_open"] == "supervision"
    assert "new" not in patch["causes"][0] and "row_hash" not in patch["causes"][0]
    assert "a" in patch["patches"]

    # Exercise readFixList -> applyFixDelta -> loadDetail (Rule 4) with mocked fetch.
    mod_uri = json.dumps((client_modules / "fix_list.js").as_uri())
    script = (
        f"const m=await import({mod_uri});"
        "const a=JSON.parse(process.argv[1]);"
        "const calls=[];"
        "globalThis.fetch=async(url)=>{"
        "  calls.push(String(url));"
        "  const u=String(url);"
        "  const cid=new URLSearchParams(u.split('?')[1]||'').get('cause_id');"
        "  const det={workspace_id:'w1',revision:4,fingerprint:'fp-2',"
        "    cause:{...a.detailById[cid],"
        "      evidence:[{explanation:'fresh evidence '+cid}]}};"
        "  const body=u.includes('view=detail')?det:a.beforeLean;"
        "  return new Response(JSON.stringify(body),"
        "    {status:200,headers:{'content-type':'application/json'}});"
        "};"
        "const held=await m.readFixList('w1');"
        "const opts={workspaceId:'w1',revision:4,fingerprint:'fp-2'};"
        "const next=m.applyFixDelta(held,m.fixDeltaOf({fix_list_delta:a.delta}),opts);"
        "if(!next)throw new Error('delta rejected unexpectedly');"
        "await m.loadDetail(next.causes[1]);"  # changed cause 'a' at index 1
        "await m.loadDetail(next.causes[0]);"  # new cause 'd' at index 0
        "console.log(JSON.stringify({"
        "  ids:next.causes.map(c=>c.id),"
        "  news:next.causes.map(c=>c.new),"
        "  shiftIds:next.causes.map(c=>c.shift_ids),"
        "  summary:next.summary,calls,"
        "  evA:next.causes[1].evidence,evD:next.causes[0].evidence}));"
    )
    res = _node(
        client_modules,
        script,
        {
            "beforeLean": before_lean,
            "delta": delta,
            "detailById": {c["id"]: c for c in after_full["causes"]},
        },
    )
    assert res["ids"] == ["d", "a", "c"]
    assert res["news"] == [
        True,
        False,
        False,
    ]  # Rule 3: stale New cleared on 'a' and 'c'
    assert res["shiftIds"] == [["s9"], ["s2", "s3"], ["s5"]]
    assert res["summary"]["must"] == after_lean["summary"]["must"]
    assert (
        res["summary"]["check_status"] == "succeeded"
    )  # preserved across synchronous edit
    # Rule 4: detail loads keyed by NEW revision=4 and fingerprint=fp-2.
    assert any(
        "view=detail&cause_id=a&revision=4&fingerprint=fp-2" in u for u in res["calls"]
    ), res["calls"]
    assert any(
        "view=detail&cause_id=d&revision=4&fingerprint=fp-2" in u for u in res["calls"]
    ), res["calls"]
    assert res["evA"] == [{"explanation": "fresh evidence a"}]
    assert res["evD"] == [{"explanation": "fresh evidence d"}]


def test_late_lean_reads_cannot_replace_a_patch_or_a_newer_check(client_modules):
    before = _full_list([_full_cause("gap", shifts=("filled", "open"))])
    after = _full_list([_full_cause("gap", shifts=("open",))], revision=4,
                       fingerprint="next", checked_at="2026-10-04T08:01:00.000001Z")
    delta = fix_list_delta(before, after)
    delta["base"]["revision"] = before["revision"]
    delta["fingerprint"] = after["fingerprint"]
    module = json.dumps((client_modules / "fix_list.js").as_uri())
    api = json.dumps((client_modules / "api.js").as_uri())
    script = f"const m=await import({module}),api=await import({api});" + """
const {before,after,delta}=JSON.parse(process.argv[1]);
const reply=l=>Response.json(l);
globalThis.fetch=async()=>reply(before);
const base=await m.readFixList('w1');
let send;
const delay=()=>{globalThis.fetch=()=>new Promise(resolve=>{send=resolve;});return m.readFixList('w1');};
const first=delay();
const next=m.applyFixDelta(base,m.fixDeltaOf({fix_list_delta:delta}),{workspaceId:'w1',revision:4});
send(reply(before));
const stayed=await first===next&&m.lastFixList('w1')===next;
const second=delay();
api.readAfresh();
const w={id:'w1',revision:4,validation_current:true,validation:{fingerprint:'next'}};
globalThis.fetch=async()=>reply({...after,fingerprint:'fresh',
  summary:{...after.summary,checked_at:'2026-10-04T08:01:00.000002Z'}});
const fresh=await m.readFixList('w1',null,w);
send(reply(after));
console.log(JSON.stringify({stayed,shifts:next.causes[0].shift_ids,latest:await second===fresh,
  replay:m.applyFixDelta(base,m.fixDeltaOf({fix_list_delta:delta}),{workspaceId:'w1',revision:4})===null,
  fresh:fresh.fingerprint,held:m.heldFixList('w1',fresh.summary,w,fresh)===fresh,
  stale:m.heldFixList('w1',next.summary,w)===null}));
"""
    got = _node(client_modules, script, {"before": hashed_lean_fix_list(before), "after": hashed_lean_fix_list(after), "delta": delta})
    assert got == {"stayed": True, "shifts": ["open"], "latest": True, "replay": True,
                   "fresh": "fresh", "held": True, "stale": True}


def test_exact_delta_fails_closed_on_every_violation(client_modules):
    before_full = _full_list(
        [
            _full_cause("a", shifts=("s1", "s2"), new=False),
        ],
        revision=3,
        fingerprint="fp-1",
        checked_at="2026-10-04T08:00:00Z",
    )
    after_full = _full_list(
        [
            _full_cause("a", shifts=("s2",), new=False),
        ],
        revision=4,
        fingerprint="fp-2",
        checked_at="2026-10-04T08:01:00Z",
    )
    held_lean = hashed_lean_fix_list(before_full)
    delta = fix_list_delta(before_full, after_full)
    delta["base"] = {**delta["base"], "revision": 3}
    delta["fingerprint"] = "fp-2"
    opts = {"workspaceId": "w1", "revision": 4, "fingerprint": "fp-2"}

    # Sanity: valid delta applies cleanly.
    assert _apply_via_node(client_modules, held_lean, delta, opts) is not None

    # A stored pre-upgrade reply and a stripped patch both require a read.
    stripped = {key: value for key, value in delta.items() if key != "lean_patch"}
    assert _apply_via_node(client_modules, held_lean, stripped, opts) is None
    assert _apply_via_node(client_modules, held_lean, {**stripped, "causes": []}, opts) is None

    # Rule 1: wrong base revision / fingerprint / checked_at / missing base -> null.
    assert (
        _apply_via_node(
            client_modules,
            held_lean,
            {**delta, "base": {**delta["base"], "revision": 2}},
            opts,
        )
        is None
    )
    assert (
        _apply_via_node(
            client_modules,
            held_lean,
            {**delta, "base": {**delta["base"], "fingerprint": "fp-other"}},
            opts,
        )
        is None
    )
    assert (
        _apply_via_node(
            client_modules,
            held_lean,
            {**delta, "base": {**delta["base"], "checked_at": "2026-10-04T07:59:00Z"}},
            opts,
        )
        is None
    )
    assert (
        _apply_via_node(client_modules, held_lean, {**delta, "base": None}, opts)
        is None
    )

    # Rule 2: tampered row hash / wrong row count -> null.
    assert (
        _apply_via_node(
            client_modules,
            held_lean,
            {**delta, "lean_patch": {**delta["lean_patch"], "rows": [["a", "0000000000000000"]]}},
            opts,
        )
        is None
    )
    assert (
        _apply_via_node(client_modules, held_lean, {**delta, "lean_patch": {**delta["lean_patch"], "rows": []}}, opts) is None
    )

    # Rule 5: group view, active planning groups, attribution, amendment,
    # reread_required, and stale inputs must all fail closed (return null).
    assert (
        _apply_via_node(
            client_modules, held_lean, delta, {**opts, "groupVersionId": "gv-1"}
        )
        is None
    )
    grouped = {
        **held_lean,
        "planning_context": {"groups": [{"group_id": "g1", "name": "G1"}]},
    }
    assert _apply_via_node(client_modules, grouped, delta, opts) is None
    attributed_row = {
        **held_lean["causes"][0],
        "attribution": {
            "kind": "mine",
            "classification": "mine",
            "group_ids": ["g1"],
            "responsible_group_ids": ["g1"],
            "required_group_ids": [],
            "complete": True,
        },
    }
    attributed_row["row_hash"] = lean_row_hash(attributed_row)
    assert (
        _apply_via_node(
            client_modules, {**held_lean, "causes": [attributed_row]}, delta, opts
        )
        is None
    )
    assert (
        _apply_via_node(
            client_modules, held_lean, delta, {**opts, "basePublicationId": "pub-1"}
        )
        is None
    )
    assert (
        _apply_via_node(
            client_modules, held_lean, delta, {**opts, "scope": "published_changes"}
        )
        is None
    )
    assert (
        _apply_via_node(
            client_modules, held_lean, {**delta, "reread_required": True}, opts
        )
        is None
    )
    assert (
        _apply_via_node(
            client_modules, held_lean, delta, {**opts, "rereadRequired": True}
        )
        is None
    )
    assert (
        _apply_via_node(client_modules, held_lean, delta, {**opts, "inputsStale": True})
        is None
    )

    # Rule 6: replayed receipt older than (or equal to) held revision -> null.
    assert (
        _apply_via_node(client_modules, held_lean, delta, {**opts, "revision": 3})
        is None
    )
    assert (
        _apply_via_node(client_modules, held_lean, delta, {**opts, "revision": 2})
        is None
    )


def replaceable(client_modules, item, shifts, preferred=None):
    mod_uri = json.dumps((client_modules / "fix_list.js").as_uri())
    script = (
        f"const m=await import({mod_uri});"
        "const a=JSON.parse(process.argv[1]);"
        "console.log(JSON.stringify(m.replaceableSession(a.item,a.shifts,a.preferred)));"
    )
    return _node(
        client_modules,
        script,
        {"item": item, "shifts": shifts, "preferred": preferred},
    )


def test_replaceable_session_targets_mandatory_open_line_breach(client_modules):
    shifts = [
        {
            "id": "s1",
            "start": "2026-10-04T20:00:00Z",
            "locked": False,
            "participants": [{"id": "a1", "person_id": "p1"}],
        },
        {
            "id": "s2",
            "start": "2026-10-05T08:00:00Z",
            "locked": False,
            "participants": [{"id": "a2", "person_id": "p1"}],
        },
        {
            "id": "s3",
            "start": "2026-10-06T08:00:00Z",
            "locked": True,
            "participants": [{"id": "a3", "person_id": "p1"}],
        },
    ]
    breach = {
        "id": "c1",
        "level": "must",
        "safety": True,
        "shift_ids": ["s1", "s2"],
        "person_ids": ["p1"],
        "session_findings": {"s2": "f-rest"},
        "action": {
            "kind": "open_line",
            "scope": {"shift_ids": ["s1", "s2"], "person_ids": ["p1"]},
        },
    }
    # Prefers the session carrying the finding key, or the coordinator's focused chip when specified.
    hit = replaceable(client_modules, breach, shifts)
    assert hit["shift"]["id"] == "s2" and hit["assignment"]["id"] == "a2"
    focused = replaceable(client_modules, breach, shifts, "s1")
    assert focused["shift"]["id"] == "s1" and focused["assignment"]["id"] == "a1"
    # Skips locked sessions, advisory causes, and non-open_line actions.
    locked_only = {
        **breach,
        "shift_ids": ["s3"],
        "session_findings": {"s3": "f-locked"},
        "action": {
            "kind": "open_line",
            "scope": {"shift_ids": ["s3"], "person_ids": ["p1"]},
        },
    }
    assert replaceable(client_modules, locked_only, shifts) is None
    assert replaceable(client_modules, {**breach, "level": "could"}, shifts) is None
    assert (
        replaceable(
            client_modules,
            {**breach, "action": {"kind": "autoschedule_scoped", "scope": {}}},
            shifts,
        )
        is None
    )
