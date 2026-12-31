"""Exact lean-row + set-difference fix_list_delta parity & 10 KB budget (#4305 PR 2)."""

from datetime import datetime, timedelta
import json
import shutil
import subprocess
from uuid import uuid4

import pytest

from packages.domain.rota_summary import apply_fix_list_delta, lean_row_hash
from tests.synthetic_departments import seed_synthetic
from tests.test_be18_command_latency import edit

NODE = shutil.which("node") or "node"


def _lean(h, workspace, group_version_id=None):
    q = (
        f"view=lean&group_version_id={group_version_id}"
        if group_version_id
        else "view=lean"
    )
    return h.get("coordinator", f"/api/workspaces/{workspace['id']}/fix-list?{q}")


def _detail(h, workspace, cause_id, *, revision, fingerprint):
    return h.get(
        "coordinator",
        f"/api/workspaces/{workspace['id']}/fix-list?view=detail&cause_id={cause_id}"
        f"&revision={revision}&fingerprint={fingerprint}",
    )


def _apply_ts_sequence(client_modules, initial_lean, replies):
    """Run compiled TypeScript applyFixDelta across a sequence of real edit replies."""
    mod_uri = json.dumps((client_modules / "fix_list.js").as_uri())
    script = (
        "import fs from 'node:fs';"
        f"const m=await import({mod_uri});"
        "const a=JSON.parse(fs.readFileSync(0,'utf8'));"
        "let cur=a.initialLean;"
        "const out=[];"
        "for(const r of a.replies){"
        "  const d=m.fixDeltaOf(r);"
        "  if(!d||!d.complete){out.push(null);cur=null;break;}"
        "  const fp=r.validation?.fingerprint??r.delta?.current_fingerprint"
        "    ??d.fingerprint??null;"
        "  const reread=r.workspace_reread_required===true||d.reread_required===true;"
        "  cur=m.applyFixDelta(cur,d,{"
        "    workspaceId:r.workspace.id,"
        "    revision:r.workspace.revision,"
        "    fingerprint:fp,"
        "    basePublicationId:r.workspace.base_publication_id??null,"
        "    scope:r.validation?.scope??null,"
        "    rereadRequired:reread,"
        "  });"
        "  if(!cur){out.push(null);break;}"
        "  out.push({revision:cur.revision,fingerprint:cur.fingerprint,"
        "    summary:cur.summary,"
        "    ids:cur.causes.map(c=>c.id),news:cur.causes.map(c=>c.new),"
        "    shiftIds:cur.causes.map(c=>c.shift_ids),"
        "    hashes:cur.causes.map(c=>c.row_hash)});"
        "}"
        "console.log(JSON.stringify(out));"
    )
    proc = subprocess.run(  # noqa: S603
        [NODE, "--input-type=module", "-e", script],
        input=json.dumps({"initialLean": initial_lean, "replies": replies}),
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return json.loads(proc.stdout)


def _shift_time_payload(workspace, shift, *, minutes=15, move_days=0):
    start = datetime.fromisoformat(shift["start"]) + timedelta(days=move_days)
    end = datetime.fromisoformat(shift["end"]) + timedelta(
        days=move_days, minutes=minutes
    )
    return {
        "workspace_id": workspace["id"],
        "shift_id": shift["id"],
        "assignment_type_id": shift["assignment_type_id"],
        "service_ids": shift["service_ids"],
        "location_id": shift["location_id"],
        "start": start.isoformat(),
        "end": end.isoformat(),
        "attributes": shift.get("attributes") or {},
        "participants": [
            {
                "person_id": p["person_id"],
                "start": start.isoformat(),
                "end": end.isoformat(),
            }
            for p in shift["participants"]
        ],
    }


def _assert_reply_matches_reload(
    h, client_modules, held_lean, reply, *, check_evidence=True
):
    workspace = reply["workspace"]
    delta = reply["fix_list_delta"]
    assert "fix_list" not in reply
    reloaded = _lean(h, workspace)

    # Python exact applier matches fresh view=lean byte-for-byte / field-for-field.
    applied_py = apply_fix_list_delta(
        held_lean,
        delta,
        workspace_id=workspace["id"],
        revision=workspace["revision"],
        fingerprint=reply["validation"].get("fingerprint"),
        base_publication_id=workspace.get("base_publication_id"),
        scope=reply["validation"].get("scope"),
    )
    held_key = (
        held_lean.get("revision"),
        held_lean.get("fingerprint"),
        (held_lean.get("summary") or {}).get("checked_at"),
    )
    groups_n = len((held_lean.get("planning_context") or {}).get("groups") or [])
    expected_rows = [[c["id"], c["row_hash"]] for c in reloaded["causes"]]
    assert applied_py == reloaded, (
        f"applied_py={applied_py is not None}, held={held_key}, "
        f"base={delta.get('base')}, reread={delta.get('reread_required')}, "
        f"groups={groups_n}, rows_match={(delta.get('lean_patch') or {}).get('rows') == expected_rows}"
    )

    # TypeScript applier matches view=lean order, new flags, hashes, shifts, summary.
    [applied_ts] = _apply_ts_sequence(client_modules, held_lean, [reply])
    assert applied_ts is not None
    assert applied_ts["revision"] == reloaded["revision"]
    assert applied_ts["fingerprint"] == reloaded["fingerprint"]
    assert applied_ts["ids"] == [c["id"] for c in reloaded["causes"]]
    assert applied_ts["news"] == [c["new"] for c in reloaded["causes"]]
    assert applied_ts["hashes"] == [c["row_hash"] for c in reloaded["causes"]]
    assert applied_ts["shiftIds"] == [c["shift_ids"] for c in reloaded["causes"]]
    assert applied_ts["summary"] == reloaded["summary"]

    # Every row_hash on view=lean matches lean_row_hash.
    assert all(c["row_hash"] == lean_row_hash(c) for c in reloaded["causes"])

    # Rule 4: Show evidence works for changed & new causes at new (revision, fp).
    if check_evidence:
        for cid in (*delta["changed"][:2], *delta["new"][:2]):
            detail = _detail(
                h,
                workspace,
                cid,
                revision=reloaded["revision"],
                fingerprint=reloaded["fingerprint"],
            )
            assert detail["cause"]["id"] == cid and isinstance(
                detail["cause"]["evidence"], list
            )
    return reloaded


def test_real_edit_chain_matches_view_lean_reload_exactly(h, client_modules):
    """Covers shift.update (time/add/remove/move), create, delete, Undo, and Redo."""
    w = h.workspace()
    for day in range(5):
        w = h.shift(
            w,
            start=f"2026-10-{5 + day:02}T08:00:00+02:00",
            end=f"2026-10-{5 + day:02}T12:00:00+02:00",
            people=[],
        )["workspace"]
    held = _lean(h, w)
    initial_lean = held
    replies = []

    # 1. Time change (+15 min)
    shift0 = h.detail(w)["shifts"][0]
    r_time = h.command(
        "coordinator",
        "shift.update",
        _shift_time_payload(w, shift0, minutes=15),
        revision=w["revision"],
        key=str(uuid4()),
        hydrate_validation=False,
    )
    held = _assert_reply_matches_reload(h, client_modules, held, r_time)
    replies.append(r_time)
    w = r_time["workspace"]

    # 2. Add one person
    shift0 = h.detail(w)["shifts"][0]
    person = h.seed["people"][0]
    r_add = edit(
        h,
        w,
        shift0,
        [{"person_id": person, "start": shift0["start"], "end": shift0["end"]}],
        key=str(uuid4()),
        hydrate_validation=False,
    )
    held = _assert_reply_matches_reload(h, client_modules, held, r_add)
    replies.append(r_add)
    w = r_add["workspace"]

    # 3. Move a shift to another day
    shift1 = h.detail(w)["shifts"][1]
    r_move = h.command(
        "coordinator",
        "shift.update",
        _shift_time_payload(w, shift1, minutes=0, move_days=1),
        revision=w["revision"],
        key=str(uuid4()),
        hydrate_validation=False,
    )
    held = _assert_reply_matches_reload(h, client_modules, held, r_move)
    replies.append(r_move)
    w = r_move["workspace"]

    # 4. Remove the person
    shift0 = h.detail(w)["shifts"][0]
    r_remove = edit(h, w, shift0, [], key=str(uuid4()), hydrate_validation=False)
    held = _assert_reply_matches_reload(h, client_modules, held, r_remove)
    replies.append(r_remove)
    w = r_remove["workspace"]

    # 5. Create a new shift inside the rota's Oct 4–10 date window
    r_create = h.command(
        "coordinator",
        "shift.create",
        {
            "workspace_id": w["id"],
            "assignment_type_id": shift0["assignment_type_id"],
            "service_ids": shift0["service_ids"],
            "location_id": shift0["location_id"],
            "start": "2026-10-04T08:00:00+02:00",
            "end": "2026-10-04T12:00:00+02:00",
            "participants": [],
        },
        revision=w["revision"],
        key=str(uuid4()),
        hydrate_validation=False,
    )
    held = _assert_reply_matches_reload(h, client_modules, held, r_create)
    replies.append(r_create)
    w = r_create["workspace"]
    created_id = r_create["shifts"][0]["id"]

    # 6. Delete the created shift (shift.action remove)
    r_delete = h.command(
        "coordinator",
        "shift.action",
        {
            "workspace_id": w["id"],
            "shift_ids": [created_id],
            "action": "remove",
            "reason": "Synthetic delete",
        },
        revision=w["revision"],
        key=str(uuid4()),
        hydrate_validation=False,
    )
    held = _assert_reply_matches_reload(h, client_modules, held, r_delete)
    replies.append(r_delete)
    w = r_delete["workspace"]

    # 7. Undo the delete
    r_undo = h.command(
        "coordinator",
        "workspace.undo",
        {"reason": "Undo delete"},
        target=w["id"],
        revision=w["revision"],
        key=str(uuid4()),
        hydrate_validation=False,
    )
    held = _assert_reply_matches_reload(h, client_modules, held, r_undo)
    replies.append(r_undo)
    w = r_undo["workspace"]

    # 8. Redo the delete
    r_redo = h.command(
        "coordinator",
        "workspace.redo",
        {"reason": "Redo delete"},
        target=w["id"],
        revision=w["revision"],
        key=str(uuid4()),
        hydrate_validation=False,
    )
    held = _assert_reply_matches_reload(h, client_modules, held, r_redo)
    replies.append(r_redo)

    # Full chain in TypeScript without ANY reload across all 8 edits matches view=lean.
    ts_chain = _apply_ts_sequence(client_modules, initial_lean, replies)
    assert all(step is not None for step in ts_chain)
    assert ts_chain[-1]["ids"] == [c["id"] for c in held["causes"]]
    assert ts_chain[-1]["hashes"] == [c["row_hash"] for c in held["causes"]]
    assert ts_chain[-1]["news"] == [c["new"] for c in held["causes"]]


def test_exact_guards_reject_wrong_base_missed_edit_amendment_and_group_view(
    h, client_modules
):
    w = h.workspace()
    for day in range(3):
        w = h.shift(
            w,
            start=f"2026-10-{5 + day:02}T08:00:00+02:00",
            end=f"2026-10-{5 + day:02}T12:00:00+02:00",
            people=[],
        )["workspace"]
    held0 = _lean(h, w)
    shifts = h.detail(w)["shifts"]

    r1 = h.command(
        "coordinator",
        "shift.update",
        _shift_time_payload(w, shifts[0], minutes=15),
        revision=w["revision"],
        key=str(uuid4()),
        hydrate_validation=False,
    )
    r2 = h.command(
        "coordinator",
        "shift.update",
        _shift_time_payload(r1["workspace"], shifts[1], minutes=15),
        revision=r1["workspace"]["revision"],
        key=str(uuid4()),
        hydrate_validation=False,
    )

    # Missed edit: applying r2 onto held0 (skipping r1) fails closed in Python & TS.
    assert (
        apply_fix_list_delta(
            held0,
            r2["fix_list_delta"],
            workspace_id=w["id"],
            revision=r2["workspace"]["revision"],
        )
        is None
    )
    assert _apply_ts_sequence(client_modules, held0, [r2]) == [None]

    # Wrong base checked_at / fingerprint fails closed.
    bad_fp = {
        **r1["fix_list_delta"],
        "base": {**r1["fix_list_delta"]["base"], "fingerprint": "wrong"},
    }
    bad_at = {
        **r1["fix_list_delta"],
        "base": {**r1["fix_list_delta"]["base"], "checked_at": "2020-01-01T00:00:00Z"},
    }
    assert (
        apply_fix_list_delta(
            held0, bad_fp, workspace_id=w["id"], revision=r1["workspace"]["revision"]
        )
        is None
    )
    assert (
        apply_fix_list_delta(
            held0, bad_at, workspace_id=w["id"], revision=r1["workspace"]["revision"]
        )
        is None
    )

    # workspace_reread_required fails closed.
    assert (
        apply_fix_list_delta(
            held0,
            r1["fix_list_delta"],
            workspace_id=w["id"],
            revision=r1["workspace"]["revision"],
            reread_required=True,
        )
        is None
    )

    # Scheduling group view fails closed.
    assert (
        apply_fix_list_delta(
            held0,
            r1["fix_list_delta"],
            workspace_id=w["id"],
            revision=r1["workspace"]["revision"],
            group_version_id="group-v1",
        )
        is None
    )

    # Amendment fails closed on both server reply (`reread_required`) and client.
    assert (
        apply_fix_list_delta(
            held0,
            r1["fix_list_delta"],
            workspace_id=w["id"],
            revision=r1["workspace"]["revision"],
            base_publication_id="pub-1",
        )
        is None
    )

    # Cross-department privacy redaction strips hidden IDs and sets reread_required.
    from apps.api.services.finding_privacy import _project_fix_list_delta

    hidden = {"secret-policy": ("other-dept", "Secret Dept Policy", {})}
    secret_delta = {
        **r1["fix_list_delta"],
        "lean_patch": {"patches": {
            "c1": {
                "$d": {
                    "sentence": "Violates Secret Dept Policy",
                    "rule_id": "secret-policy",
                    "finding_keys": {"$s": {"a": ["MIN_REST|secret-policy|s1|p1|"]}},
                }
            }
        }},
    }
    redacted = _project_fix_list_delta(secret_delta, hidden)
    assert redacted["base"] is None and redacted["reread_required"] is True
    assert "lean_patch" not in redacted
    assert "secret-policy" not in json.dumps(redacted)
    assert "Secret Dept Policy" not in json.dumps(redacted)


def test_amendment_edit_marks_fix_list_delta_reread_required(h):
    """Rule 5: edits to a published amendment never apply a delta."""
    w = h.shift(
        h.workspace(),
        start="2026-10-05T08:00:00+02:00",
        end="2026-10-05T12:00:00+02:00",
        people=[h.seed["people"][0]],
    )["workspace"]
    pub_id = h.publish(w)["publication_id"]
    amend = h.workspace(name="Synthetic amendment", base=pub_id)
    held = _lean(h, amend)
    shift = h.detail(amend)["shifts"][0]
    reply = h.command(
        "coordinator",
        "shift.update",
        _shift_time_payload(amend, shift, minutes=15),
        revision=amend["revision"],
        key=str(uuid4()),
        hydrate_validation=False,
    )
    delta = reply["fix_list_delta"]
    assert delta["base"] is None and delta.get("reread_required") is True
    assert (
        apply_fix_list_delta(
            held,
            delta,
            workspace_id=amend["id"],
            revision=reply["workspace"]["revision"],
            base_publication_id=reply["workspace"].get("base_publication_id"),
        )
        is None
    )


@pytest.mark.parametrize("size", ["s", "m"])
def test_synthetic_department_sparse_and_filled_parity_and_10kb_budget(
    h, client_modules, size
):
    """Property & budget check on synthetic clinic departments: < 10 KB raw delta."""
    dept = seed_synthetic(h, size=size, shape="clinic", seed=0)
    w = dept.receipt["workspace"]
    # seed_department publishes historical rotas AFTER expanding the draft, so the
    # stored check predates those inputs. Validate to establish a current base check.
    w = h.lifecycle(w, "validate")["workspace"]
    held = _lean(h, w)
    shifts = h.detail(w)["shifts"]
    mid = shifts[len(shifts) // 2]

    # Sparse: 15-minute time edit
    r_time = h.command(
        "coordinator",
        "shift.update",
        _shift_time_payload(w, mid, minutes=15),
        revision=w["revision"],
        key=str(uuid4()),
        hydrate_validation=False,
    )
    raw_time_bytes = len(
        json.dumps(
            r_time["fix_list_delta"], ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    )
    assert raw_time_bytes < 10_240, (
        f"{size} sparse time delta too large: {raw_time_bytes} bytes"
    )
    held = _assert_reply_matches_reload(h, client_modules, held, r_time)
    w = r_time["workspace"]

    # Sparse: add one eligible person (no worker)
    mid = next(s for s in h.detail(w)["shifts"] if s["id"] == mid["id"])
    person_id = dept.ids["p000"]
    r_add = edit(
        h,
        w,
        mid,
        [{"person_id": person_id, "start": mid["start"], "end": mid["end"]}],
        key=str(uuid4()),
        hydrate_validation=False,
    )
    raw_add_bytes = len(
        json.dumps(
            r_add["fix_list_delta"], ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    )
    assert raw_add_bytes < 10_240, (
        f"{size} sparse add delta too large: {raw_add_bytes} bytes"
    )
    held = _assert_reply_matches_reload(h, client_modules, held, r_add)
    w = r_add["workspace"]

    # Undo restores exact prior state under 10 KB too.
    r_undo = h.command(
        "coordinator",
        "workspace.undo",
        {"reason": "Undo synthetic add"},
        target=w["id"],
        revision=w["revision"],
        key=str(uuid4()),
        hydrate_validation=False,
    )
    raw_undo_bytes = len(
        json.dumps(
            r_undo["fix_list_delta"], ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    )
    assert raw_undo_bytes < 10_240, (
        f"{size} sparse undo delta too large: {raw_undo_bytes} bytes"
    )
    _assert_reply_matches_reload(h, client_modules, held, r_undo)

    if size == "s":
        # Filled synthetic S: run auto-schedule, apply, then verify parity + < 10 KB.
        from apps.worker.main import process_one

        w_cur = h.detail(w)["workspace"]
        job = h.command(
            "coordinator",
            "job.create",
            {"workspace_id": w_cur["id"], "kind": "generation"},
            revision=w_cur["revision"],
        )["job"]
        assert process_one(h.app.state.engine)
        proposal = h.get("coordinator", f"/api/jobs/{job['id']}")
        assert proposal["job"]["status"] == "succeeded"
        applied = h.command(
            "coordinator",
            "generation.apply",
            {
                "workspace_id": w_cur["id"],
                "job_id": job["id"],
                "reason": "Apply synthetic fill",
            },
            revision=w_cur["revision"],
            key=str(uuid4()),
            hydrate_validation=False,
        )
        w_filled = applied["workspace"]
        # Finish any validation job queued by generation.apply so the check is idle.
        while process_one(h.app.state.engine):
            pass
        w_filled = h.lifecycle(w_filled, "validate")["workspace"]
        held_filled = _lean(h, w_filled)
        filled_shifts = h.detail(w_filled)["shifts"]
        target = next(
            (s for s in filled_shifts[len(filled_shifts) // 2 :] if s["participants"]),
            filled_shifts[0],
        )

        r_ftime = h.command(
            "coordinator",
            "shift.update",
            _shift_time_payload(w_filled, target, minutes=15),
            revision=w_filled["revision"],
            key=str(uuid4()),
            hydrate_validation=False,
        )
        raw_ft = len(
            json.dumps(
                r_ftime["fix_list_delta"], ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
        )
        assert raw_ft < 10_240, f"s filled time delta too large: {raw_ft} bytes"
        held_filled = _assert_reply_matches_reload(
            h, client_modules, held_filled, r_ftime
        )
        w_filled = r_ftime["workspace"]

        target = next(
            s for s in h.detail(w_filled)["shifts"] if s["id"] == target["id"]
        )
        r_frem = edit(
            h,
            w_filled,
            target,
            target["participants"][1:],
            key=str(uuid4()),
            hydrate_validation=False,
        )
        raw_fr = len(
            json.dumps(
                r_frem["fix_list_delta"], ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
        )
        assert raw_fr < 10_240, f"s filled remove delta too large: {raw_fr} bytes"
        if r_frem["fix_list_delta"].get("pending"):
            # process_one recorded a live worker heartbeat, so assignment-only edits
            # take the deferred path and keep held causes with checking=True (Rule 6).
            pending_py = apply_fix_list_delta(
                held_filled,
                r_frem["fix_list_delta"],
                workspace_id=w_filled["id"],
                revision=r_frem["workspace"]["revision"],
            )
            assert pending_py is not None and pending_py["summary"]["checking"] is True
            assert [c["id"] for c in pending_py["causes"]] == [
                c["id"] for c in held_filled["causes"]
            ]
            [pending_ts] = _apply_ts_sequence(client_modules, held_filled, [r_frem])
            assert pending_ts is not None and pending_ts["summary"]["checking"] is True
            assert pending_ts["ids"] == [c["id"] for c in held_filled["causes"]]
            while process_one(h.app.state.engine):
                pass
            w_filled = r_frem["workspace"]
            held_filled = _lean(h, w_filled)
        else:
            held_filled = _assert_reply_matches_reload(
                h, client_modules, held_filled, r_frem
            )
            w_filled = r_frem["workspace"]

        # Synchronous time edit on filled rota matches view=lean byte-for-byte.
        target = next(
            s for s in h.detail(w_filled)["shifts"] if s["id"] == target["id"]
        )
        r_ftime2 = h.command(
            "coordinator",
            "shift.update",
            _shift_time_payload(w_filled, target, minutes=-15),
            revision=w_filled["revision"],
            key=str(uuid4()),
            hydrate_validation=False,
        )
        raw_ft2 = len(
            json.dumps(
                r_ftime2["fix_list_delta"], ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
        )
        assert raw_ft2 < 10_240, f"s filled time2 delta too large: {raw_ft2} bytes"
        held_filled = _assert_reply_matches_reload(
            h, client_modules, held_filled, r_ftime2
        )
        w_filled = r_ftime2["workspace"]

        r_fundo = h.command(
            "coordinator",
            "workspace.undo",
            {"reason": "Undo synthetic filled time edit"},
            target=w_filled["id"],
            revision=w_filled["revision"],
            key=str(uuid4()),
            hydrate_validation=False,
        )
        raw_fu = len(
            json.dumps(
                r_fundo["fix_list_delta"], ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
        )
        assert raw_fu < 10_240, f"s filled undo delta too large: {raw_fu} bytes"
        _assert_reply_matches_reload(h, client_modules, held_filled, r_fundo)
