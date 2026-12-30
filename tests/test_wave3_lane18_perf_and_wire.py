"""Regression, parity, cache-invalidation, and tenancy tests for Wave 3 / Lane 18."""
from copy import deepcopy
import json
import subprocess

from sqlalchemy import delete, event, update

from apps.api import models as m, serialization
from apps.api.db import transaction
from tests.unit_seed import fast_shift, fast_workspace


def _count_sql(engine, fn):
    sqls = []

    def before(_c, _cur, stmt, _p, _ctx, _m):
        sqls.append((stmt.lstrip().split(None, 1)[0].upper() if stmt.strip() else "", stmt))

    event.listen(engine, "before_cursor_execute", before)
    try:
        return fn(), sqls
    finally:
        event.remove(engine, "before_cursor_execute", before)


def _hydrate_in_node(client_modules, payload_bytes: bytes) -> dict:
    api_uri = json.dumps((client_modules / "api.js").as_uri())
    script = (
        f"import fs from 'node:fs'; import {{ hydrateShiftWire }} from {api_uri};"
        "process.stdout.write(JSON.stringify(hydrateShiftWire(JSON.parse(fs.readFileSync(0, 'utf8')))));"
    )
    proc = subprocess.run(["node", "--input-type=module", "-e", script],
                          input=payload_bytes, capture_output=True, check=True)
    return json.loads(proc.stdout)


def test_rule_map_sql_budgets_warm_cache_and_invalidation(h):
    engine = h.app.state.engine
    h.policy({"kind": "minimum_cover", "minimum": 2})
    h.policy({"kind": "max_hours", "hours": 12, "window": "day"})
    ws = fast_shift(h, fast_workspace(h, "Rule map perf"))["workspace"]
    h.command("coordinator", "workspace.validate", {"reason": "Validate rule map"}, ws["id"], ws["revision"],
              hydrate_validation=False)
    client, path = h.client("coordinator"), f"/api/workspaces/{ws['id']}/rule-map"

    with transaction(engine, write=True) as db:
        db.execute(delete(m.WorkspaceReadProjection).where(
            m.WorkspaceReadProjection.workspace_id == ws["id"], m.WorkspaceReadProjection.kind == "rule_map"))
    serialization.clear_workspace_json_cache()

    cold, cold_sql = _count_sql(engine, lambda: client.get(path))
    assert cold.status_code == 200 and sum(1 for head, _ in cold_sql if head == "SELECT") <= 12
    cold_body, cold_etag = cold.json(), cold.headers["etag"]
    warm, warm_sql = _count_sql(engine, lambda: client.get(path))
    assert warm.status_code == 200 and len(warm_sql) <= 4 and warm.headers["etag"] == cold_etag and warm.json() == cold_body
    not_mod, sql_304 = _count_sql(engine, lambda: client.get(path, headers={"If-None-Match": cold_etag}))
    assert not_mod.status_code == 304 and not_mod.headers["etag"] == cold_etag and len(sql_304) <= 4

    try:
        with transaction(engine, write=True) as db:
            db.get(m.Workspace, ws["id"]).name = "Rolled back name"
            db.flush()
            raise RuntimeError("force rollback")
    except RuntimeError:
        pass
    after_rb = client.get(path)
    assert after_rb.status_code == 200 and after_rb.headers["etag"] == cold_etag and after_rb.json() == cold_body

    prop = h.command("coordinator", "policy.create", {
        "name": "Proposed replacement", "owner": "Test policy owner", "source": "Constructed fixture",
        "starts_on": "2020-01-01",
        "definition": {"severity": "mandatory", "scope": {}, "rule": {"kind": "max_hours", "hours": 10, "window": "day"}},
    })["record"]
    assert prop["status"] == "proposed"
    after_prop = client.get(path)
    assert after_prop.status_code == 200 and after_prop.headers["etag"] != cold_etag

    with engine.begin() as conn:
        conn.execute(update(m.Identity).where(m.Identity.id == h.seed["identities"]["coordinator"]).values(
            display_name="Renamed Coordinator", revision=m.Identity.revision + 1))
    after_rename = client.get(path)
    assert after_rename.status_code == 200 and after_rename.headers["etag"] != after_prop.headers["etag"]


def test_rule_map_enforces_private_and_cross_department_visibility(h):
    private_ws = h.command("coordinator", "workspace.create", {
        "name": "Private draft", "starts_on": "2026-10-05", "ends_on": "2026-10-12",
        "visibility": "private", "purpose": "sandbox",
    })["workspace"]
    assert h.client("coordinator").get(f"/api/workspaces/{private_ws['id']}/rule-map").status_code == 200
    assert h.client("approver").get(f"/api/workspaces/{private_ws['id']}/rule-map").status_code == 404
    assert h.client("coordinator").get("/api/workspaces/00000000-0000-0000-0000-000000000000/rule-map").status_code == 404


def test_workspace_list_sql_budgets_cache_parity_and_invalidation(h):
    engine = h.app.state.engine
    ws = fast_shift(h, fast_workspace(h, "List perf draft"))["workspace"]
    client = h.client("coordinator")

    for path in ("/api/workspaces?limit=1&offset=0", "/api/workspaces?limit=50&offset=0"):
        serialization.clear_workspace_json_cache()
        cold = client.get(path)
        assert cold.status_code == 200 and cold.json()["total"] >= 1
        cold_etag, cold_body = cold.headers["etag"], cold.json()

        warm, warm_sql = _count_sql(engine, lambda p=path: client.get(p))
        assert warm.status_code == 200 and len(warm_sql) <= 4
        assert warm.headers["etag"] == cold_etag and warm.json() == cold_body

        not_mod, sql_304 = _count_sql(engine, lambda p=path, etag=cold_etag: client.get(p, headers={"If-None-Match": etag}))
        assert not_mod.status_code == 304 and not_mod.headers["etag"] == cold_etag and len(sql_304) <= 4

    serialization.invalidate_workspace_json_cache(engine, workspace_id=ws["id"])
    assert not any(key[4] is None and key[5] == "workspace_list" for key in serialization._WORKSPACE_JSON_CACHE)

    before = client.get("/api/workspaces?limit=50&offset=0")
    created = fast_workspace(h, "Second draft", start="2026-10-19", end="2026-10-26")
    after = client.get("/api/workspaces?limit=50&offset=0")
    assert after.status_code == 200 and after.headers["etag"] != before.headers["etag"]
    assert any(row["id"] == created["id"] for row in after.json()["workspaces"])

    archived = h.command("coordinator", "workspace.archive", {"reason": "Archive test"},
                         created["id"], created["revision"])["workspace"]
    arch_before = client.get("/api/workspaces?archived_only=true&limit=50&offset=0")
    row_before = next(r for r in arch_before.json()["workspaces"] if r["id"] == archived["id"])
    with engine.begin() as conn:
        conn.execute(update(m.Identity).where(m.Identity.id == h.seed["identities"]["coordinator"]).values(
            display_name="Archiver Renamed", revision=m.Identity.revision + 1))
    arch_after = client.get("/api/workspaces?archived_only=true&limit=50&offset=0")
    assert arch_after.status_code == 200 and arch_after.headers["etag"] != arch_before.headers["etag"]
    row_after = next(r for r in arch_after.json()["workspaces"] if r["id"] == archived["id"])
    assert row_after["archived_by_name"] == "Archiver Renamed" and row_after["archived_by_name"] != row_before["archived_by_name"]


def test_compact_shift_wire_backward_compat_etag_separation_and_client_hydration(h, client_modules):
    ws = fast_workspace(h, "Compact wire rota", start="2026-10-05", end="2026-10-12")
    people = h.seed["people"]
    for day in range(5, 11):
        ws = fast_shift(h, ws, f"2026-10-{day:02d}T08:00:00+02:00", f"2026-10-{day:02d}T16:00:00+02:00",
                        people=[people[0], people[1]] if day % 2 == 0 else [])["workspace"]
    client = h.client("coordinator")
    shift_ids = [s["id"] for s in client.get(f"/api/workspaces/{ws['id']}").json()["shifts"]]

    for path in (
        f"/api/workspaces/{ws['id']}",
        f"/api/workspaces/{ws['id']}?view=schedule",
        f"/api/workspaces/{ws['id']}/parts?part=shifts&start=2026-10-05&end=2026-10-12",
        f"/api/workspaces/{ws['id']}/parts?part=edit&start=2026-10-05&end=2026-10-12&shift_id={shift_ids[0]}&shift_id={shift_ids[1]}",
    ):
        sep = "&" if "?" in path else "?"
        r_std, r_q = client.get(path), client.get(f"{path}{sep}wire=compact")
        r_h = client.get(path, headers={"X-Shift-Wire": "compact"})
        r_full = client.get(f"{path}{sep}wire=full", headers={"X-Shift-Wire": "compact"})
        assert all(r.status_code == 200 for r in (r_std, r_q, r_h, r_full))
        std_json = r_std.json()
        assert "_shift_wire" not in std_json and r_full.content == r_std.content and r_full.headers["etag"] == r_std.headers["etag"]
        assert r_q.content == r_h.content and "_shift_wire" in r_q.json() and len(r_q.content) < len(r_std.content)
        compact_json = r_q.json()
        wire_field = compact_json["_shift_wire"]["field"]
        for raw_shift, std_shift in zip(compact_json[wire_field], std_json[wire_field], strict=True):
            for key in ("id", "assignment_type_id", "location_id", "service_ids", "start", "end", "cancelled"):
                if key in std_shift:
                    assert raw_shift[key] == std_shift[key]
            assert isinstance(raw_shift["participants"], list)
            for raw_p, std_p in zip(raw_shift["participants"], std_shift["participants"], strict=True):
                for key in ("id", "person_id", "start", "end"):
                    if key in std_p:
                        assert raw_p[key] == std_p[key]
        assert r_q.headers["etag"] != r_std.headers["etag"] and "x-shift-wire" in r_q.headers.get("vary", "").lower()
        assert client.get(path, headers={"If-None-Match": r_std.headers["etag"]}).status_code == 304
        assert client.get(f"{path}{sep}wire=compact", headers={"If-None-Match": r_q.headers["etag"]}).status_code == 304
        assert client.get(f"{path}{sep}wire=compact", headers={"If-None-Match": r_std.headers["etag"]}).status_code == 200
        assert client.get(path, headers={"If-None-Match": r_q.headers["etag"]}).status_code == 200
        hydrated = _hydrate_in_node(client_modules, r_q.content)
        assert "_shift_wire" not in hydrated and hydrated == std_json


def test_compact_shifts_payload_edge_cases_and_immutability(client_modules):
    empty = {"shifts": []}
    assert serialization.compact_shifts_payload(empty) is empty
    canonical = {"shifts": [
        {"id": "s1", "assignment_type_id": "t1", "location_id": "l1", "service_ids": ["sv1", "sv2"],
         "type_snapshot": {"name": "Day", "meta": {"a": 1}}, "series_snapshot": {"name": "Series A"},
         "locked": False, "revision": 0, "cancellation_reason": None, "attributes": {},
         "participants": [{"id": "p1", "person_id": "u1", "rank": "Reg", "fixed": False, "segments": []}]},
        {"id": "s2", "assignment_type_id": "t1", "location_id": None, "service_ids": ["sv1"],
         "type_snapshot": {"name": "Day", "meta": {"a": 1}}, "series_snapshot": {"name": "Series A"},
         "locked": False, "revision": 1, "cancellation_reason": None, "attributes": {},
         "participants": [{"id": "p2", "person_id": "u2", "rank": "Reg", "fixed": True, "segments": []}]},
    ]}
    before = deepcopy(canonical)
    compact = serialization.compact_shifts_payload(canonical, field="shifts")
    assert canonical == before and "_shift_wire" in compact
    assert len(compact["_shift_wire"]["types"]) == 1 and len(compact["_shift_wire"]["series"]) == 1
    api_uri = json.dumps((client_modules / "api.js").as_uri())
    script = (
        f"import fs from 'node:fs'; import {{ hydrateShiftWire }} from {api_uri};"
        "const h = hydrateShiftWire(JSON.parse(fs.readFileSync(0, 'utf8')));"
        "const aliased = h.shifts[0].attributes === h.shifts[1].attributes || h.shifts[0].type_snapshot === h.shifts[1].type_snapshot"
        " || h.shifts[0].type_snapshot.meta === h.shifts[1].type_snapshot.meta"
        " || h.shifts[0].participants[0].segments === h.shifts[1].participants[0].segments;"
        "process.stdout.write(JSON.stringify({ hydrated: h, aliased }));"
    )
    out = json.loads(subprocess.run(["node", "--input-type=module", "-e", script],
                                    input=json.dumps(compact).encode("utf-8"), capture_output=True, check=True).stdout)
    assert out["aliased"] is False and out["hydrated"] == before
    assert type(out["hydrated"]["shifts"][0]["locked"]) is bool and type(out["hydrated"]["shifts"][0]["revision"]) is int
    assert out["hydrated"]["shifts"][0]["revision"] == 0


def test_rule_map_context_draft_handover_overlap_without_publications(h):
    from sqlalchemy import func, select

    from apps.api.services.rule_masks import rule_masks
    from apps.api.snapshots import domain_snapshot
    from packages.domain.rule_map import rule_map
    from tests.test_handover_overlap import KIND, activate, handover

    engine = h.app.state.engine
    row = handover(h, departure="20:00", arrival="08:00", days_before=1,
                   who={"conditions": [{"field": "category_ids", "values": [h.seed["category"]]}]})
    record = activate(h, row)

    earlier = h.workspace("Earlier context draft", "2026-10-04", "2026-10-11")
    earlier = h.shift(earlier, "2026-10-10T20:00:00+02:00", "2026-10-11T08:30:00+02:00",
                      people=[h.seed["people"][0]])["workspace"]
    later = h.command("coordinator", "workspace.create", {
        "name": "Later linked draft", "starts_on": "2026-10-11", "ends_on": "2026-10-18",
        "context_draft_id": earlier["id"],
    })["workspace"]
    later = h.shift(later, "2026-10-11T08:00:00+02:00", "2026-10-11T16:00:00+02:00",
                    people=[h.seed["people"][1]], typ=row["settings"][KIND]["to_type_id"])["workspace"]

    with transaction(engine) as db:
        assert db.scalar(select(func.count(m.Publication.id))) == 0
        ws_obj = db.get(m.Workspace, later["id"])
        expected_snapshot = domain_snapshot(
            db, ws_obj, include_fairness=False, include_external=True,
            mandatory_rules=False, rule_map_bindings=True,
        )
        expected_map = rule_map(expected_snapshot, {}, masks=rule_masks(db, ws_obj))

    serialization.clear_workspace_json_cache()
    resp = h.client("coordinator").get(f"/api/workspaces/{later['id']}/rule-map")
    assert resp.status_code == 200
    body = resp.json()

    assert len(expected_map["shifts"]) == 1
    assert body["shifts"] == expected_map["shifts"]
    assert body["days"] == expected_map["days"]
    expected_rule = next(r for r in expected_map["rules"] if r["id"] == record["id"])
    actual_rule = next(r for r in body["rules"] if r["id"] == record["id"])
    assert expected_rule["sessions"] == [0]
    assert actual_rule["sessions"] == expected_rule["sessions"]
    assert actual_rule["days"] == expected_rule["days"]
    assert actual_rule["people"] == expected_rule["people"]
    assert actual_rule["lines"] == expected_rule["lines"]
    assert [(r["id"], r["sessions"], r["days"], r["people"], r["lines"]) for r in body["rules"]] == [
        (r["id"], r["sessions"], r["days"], r["people"], r["lines"]) for r in expected_map["rules"]
    ]
