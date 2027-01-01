"""Parity, SQL budgets, cache invalidation, and strict multi-tenant isolation for readiness,
person_card / person_workload, fix-list/export, input_manifest, and rule_lines optimizations."""
from copy import deepcopy
from datetime import UTC, date, datetime
import json

from sqlalchemy import event, func, select

from apps.api import models as m
from apps.api.auth import PASSWORDS, authenticate
from apps.api.db import bump_snapshot_input_revisions, transaction
from apps.api.services import person_card, person_workload, planning_context, rota_summary, schedule_export
from packages.contracts import schemas as s
from packages.contracts.rule_catalogue import RULE_CATALOGUE, RULE_CATALOGUE_V2, entry_kinds
from packages.domain import conditions, input_manifest, rule_lines, validation
from packages.domain.serialization import json_default
from .conftest import TEST_PASSWORD
from .test_organisation_isolation import OTHER, second_organisation


def _count_selects(engine, fn):
    selects = 0

    def before(_c, _cur, stmt, *_a):
        nonlocal selects
        if stmt.lstrip().upper().startswith("SELECT"):
            selects += 1

    event.listen(engine, "before_cursor_execute", before)
    try:
        return fn(), selects
    finally:
        event.remove(engine, "before_cursor_execute", before)


def _readiness_post(h, ws, payload=None, *, role="coordinator", status=200):
    fp = h.detail(ws)["current_fingerprint"]
    resp = h.client(role).post(
        f"/api/workspaces/{ws['id']}/readiness",
        json={"expected_fingerprint": fp, **(payload or {})},
    )
    assert resp.status_code == status, resp.text
    return resp.json(), fp


def test_readiness_cache_sql_budget_parity_invalidation_and_isolation(h):
    with transaction(h.app.state.engine, write=True) as db:
        h.seed["identities"].update(second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))["identities"])

    p0, p1 = h.seed["people"][:2]
    ws = h.workspace("Readiness perf rota")
    ws = h.shift(ws, start="2026-10-05T08:00:00+02:00", end="2026-10-05T12:00:00+02:00", people=[p0])["workspace"]
    coord = h.client("coordinator")

    # Cold readiness populates cache.
    cold, fp = _readiness_post(h, ws)
    assert cold["sessions"] == 1

    # Warm readiness hits cache in <= 6 SELECTs with 100% exact parity.
    warm_resp, warm_selects = _count_selects(
        h.app.state.engine,
        lambda: coord.post(f"/api/workspaces/{ws['id']}/readiness", json={"expected_fingerprint": fp}),
    )
    assert warm_resp.status_code == 200, warm_resp.text
    assert warm_resp.json() == cold
    assert warm_selects <= 6, f"warm readiness used {warm_selects} SELECTs"

    # Mutating a returned copy must not poison the cache.
    mutated = warm_resp.json()
    mutated["groups"].append({"tampered": True})
    warm_again = coord.post(f"/api/workspaces/{ws['id']}/readiness", json={"expected_fingerprint": fp}).json()
    assert warm_again == cold

    # Stale expected_fingerprint still fails closed with 409 STALE_INPUTS on warm cache hit.
    stale_resp = coord.post(
        f"/api/workspaces/{ws['id']}/readiness",
        json={"expected_fingerprint": "0" * 64},
    )
    assert stale_resp.status_code == 409
    assert stale_resp.json()["error"]["code"] == "STALE_INPUTS"

    # Different generation_scope does not collide with unscoped cached entry.
    scoped_payload = {
        "generation_scope": {
            "conditions": {"match": "all", "conditions": [{"field": "person_ids", "op": "any", "values": [p0]}]},
        },
    }
    scoped_res, _ = _readiness_post(h, ws, scoped_payload)
    assert scoped_res["context_fingerprint"] != cold["context_fingerprint"]

    # Availability change invalidates readiness immediately (new UNAVAILABLE group and checked -> False).
    h.command("coordinator", "availability.record", {
        "person_id": p0, "kind": "recorded_leave",
        "start": "2026-10-05T08:00:00+02:00", "end": "2026-10-05T12:00:00+02:00",
        "private_reason": "Synthetic leave for readiness invalidation",
    })
    after_leave, fp_leave = _readiness_post(h, ws)
    assert fp_leave != fp
    assert after_leave["checked"] is False
    assert any(g["code"] == "UNAVAILABLE" for g in after_leave["groups"])

    # Validation check completion invalidates cached checked/checked_at immediately.
    ws_checked = h.lifecycle(ws, "validate")["workspace"]
    after_check, fp_checked = _readiness_post(h, ws_checked)
    assert after_check["checked"] is True and after_check["checked_at"] is not None

    # Shift edit invalidates readiness immediately.
    ws_edited = h.shift(ws_checked, start="2026-10-06T08:00:00+02:00", end="2026-10-06T12:00:00+02:00",
                        people=[p1])["workspace"]
    after_shift, fp_shift = _readiness_post(h, ws_edited)
    assert fp_shift != fp_checked
    assert after_shift["sessions"] == after_check["sessions"] + 1

    # Policy activation invalidates readiness immediately.
    h.policy({"kind": "block_quota", "starts_on": "2026-10-04", "ends_on": "2026-10-11",
              "metric": "duties", "comparison": "minimum", "amount": 5}, {"person_id": p1})
    after_policy, fp_policy = _readiness_post(h, ws_edited)
    assert fp_policy != fp_shift
    assert any(sf["code"] == "PERSON_MINIMUM_SHORTFALL" for sf in after_policy["shortfalls"])

    # Strict multi-tenant isolation: second organisation never accesses Org 1's cached readiness.
    other_resp = h.client(OTHER + "coordinator").post(
        f"/api/workspaces/{ws_edited['id']}/readiness",
        json={"expected_fingerprint": fp_policy},
    )
    assert other_resp.status_code == 404

    # Parity against completely cleared cache.
    with planning_context._READINESS_CACHE_LOCK:
        planning_context._READINESS_CACHE.clear()
    fresh_after_clear, _ = _readiness_post(h, ws_edited)
    assert fresh_after_clear == after_policy


def test_readiness_roles_scope_invalidates_on_identity_disable(h):
    p0 = h.seed["people"][0]
    ws = h.workspace("Readiness roles invalidation rota")
    ws = h.shift(ws, start="2026-10-05T08:00:00+02:00", end="2026-10-05T12:00:00+02:00", people=[p0])["workspace"]
    role_scope = {
        "generation_scope": {
            "conditions": {"match": "all", "conditions": [{"field": "roles", "op": "any", "values": ["staff"]}]},
        },
    }
    coord = h.client("coordinator")

    cold, fp = _readiness_post(h, ws, role_scope)
    assert cold["sessions"] == 1
    warm_resp, warm_selects = _count_selects(
        h.app.state.engine,
        lambda: coord.post(
            f"/api/workspaces/{ws['id']}/readiness",
            json={"expected_fingerprint": fp, **role_scope},
        ),
    )
    assert warm_resp.status_code == 200, warm_resp.text
    assert warm_resp.json() == cold
    assert warm_selects <= 6, f"warm role-scoped readiness used {warm_selects} SELECTs"

    # Disabling the only staff-linked identity must invalidate the cached role-scoped readiness immediately.
    staff_id = h.seed["identities"]["staff"]
    disabled = h.command("admin", "identity.disable", {"reason": "Synthetic sign-in disable"}, staff_id, 1)
    after_disable = coord.post(
        f"/api/workspaces/{ws['id']}/readiness",
        json={"expected_fingerprint": fp, **role_scope},
    )
    assert after_disable.status_code == 422, after_disable.text
    assert after_disable.json()["error"]["code"] == "INVALID_SCOPE"

    # Re-enabling the identity restores the role population and returns 200 again.
    h.command("admin", "identity.enable", {"reason": "Synthetic sign-in restore"},
              staff_id, disabled["record"]["revision"])
    after_enable, _ = _readiness_post(h, ws, role_scope)
    assert after_enable["sessions"] == 1


def test_person_card_cache_sql_budget_parity_invalidation_and_isolation(h):
    with transaction(h.app.state.engine, write=True) as db:
        h.seed["identities"].update(second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))["identities"])

    p0 = h.seed["people"][0]
    ws = h.workspace("Card perf draft")
    ws = h.shift(ws, start="2026-10-05T08:00:00+02:00", end="2026-10-05T12:00:00+02:00", people=[p0])["workspace"]
    coord = h.client("coordinator")

    cold = coord.get(f"/api/people/{p0}/card")
    assert cold.status_code == 200, cold.text
    cold_body = cold.json()

    # Warm card hits cache with small SQL count and exact JSON parity.
    warm, warm_selects = _count_selects(h.app.state.engine, lambda: coord.get(f"/api/people/{p0}/card"))
    assert warm.status_code == 200, warm.text
    assert warm.json() == cold_body
    assert warm_selects <= 8, f"warm person_card HTTP used {warm_selects} SELECTs"

    # Direct service read also hits cache and matches uncached read verbatim.
    token = coord.cookies["rota_session"]
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, token, settings=h.settings)
        direct_warm, direct_selects = _count_selects(
            h.app.state.engine, lambda: person_card.read(db, actor, p0))
        assert direct_selects <= 3, f"warm direct person_card.read used {direct_selects} SELECTs"
        direct_warm_copy = deepcopy(direct_warm)
        direct_warm["coming_up"].append({"tampered": True})  # Mutating reply must not poison cache.
        direct_warm_again = person_card.read(db, actor, p0)
        assert direct_warm_again == direct_warm_copy
        with person_card._PERSON_CARD_CACHE_LOCK:
            person_card._PERSON_CARD_CACHE.clear()
        direct_cold = person_card.read(db, actor, p0)
    assert direct_cold == direct_warm_copy
    assert s.PersonCard.model_validate(direct_cold).model_dump(mode="json", exclude_none=True) == cold_body

    # Direct DB insert of a leave request invalidates cached card immediately.
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RequestRecord(
            department_id=h.seed["department_id"], person_id=p0, kind="leave",
            start=datetime(2026, 10, 7, 8, tzinfo=UTC),
            end=datetime(2026, 10, 7, 16, tzinfo=UTC),
            status="submitted", private_reason="Synthetic direct-SQL leave request",
            created_by=h.seed["identities"]["staff"],
        ))
    after_req = coord.get(f"/api/people/{p0}/card").json()
    assert after_req != cold_body
    assert len(after_req["availability"]["requests"]) == len(cold_body["availability"]["requests"]) + 1

    # Different role/actor never shares cached card with coordinator.
    auditor_card = h.client("auditor").get(f"/api/people/{p0}/card").json()
    assert "availability" not in auditor_card
    assert "availability" in after_req

    # Strict multi-tenant isolation: second organisation never accesses Org 1's cached person card.
    assert h.client(OTHER + "coordinator").get(f"/api/people/{p0}/card").status_code == 404


def test_person_workload_avoids_redundant_active_rules_with_absence_closure(h, monkeypatch):
    p0 = h.seed["people"][0]
    h.policy({"kind": "absence_closure", "exclude_from_workload_targets": True})
    ws = h.workspace("Workload rules rota")
    ws = h.shift(ws, start="2026-10-05T08:00:00+02:00", end="2026-10-05T12:00:00+02:00", people=[p0])["workspace"]
    h.publish(ws)

    calls = 0
    real_active_rules = conditions.active_rules

    def counted_active_rules(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_active_rules(*args, **kwargs)

    monkeypatch.setattr(conditions, "active_rules", counted_active_rules)
    monkeypatch.setattr(person_workload, "active_rules", counted_active_rules)

    token = h.client("coordinator").cookies["rota_session"]
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, token, settings=h.settings)
        res = person_workload.read(db, actor, p0, on=date(2026, 10, 5))
    assert len(res["periods"]) == 4
    # Before optimization this ran 15+ active_rules calls across closure/totals/weekends/offers.
    assert calls <= 3, f"person_workload.read called active_rules {calls} times (expected <= 3)"


def test_person_workload_pre_period_catalogue_ids_include_v1_quotas(h):
    expected_v1 = {
        "duties_per_month", "duties_per_period", "duties_per_week",
        "hours_per_period", "hours_per_week", "other_counts_per_period", "session_units_per_week",
    }
    expected_all = {
        entry["id"] for entry in (*RULE_CATALOGUE, *RULE_CATALOGUE_V2)
        if set(entry_kinds(entry)) & {"block_quota", "absence_closure"}
    }
    assert expected_v1 <= set(person_workload._PRE_PERIOD_CATALOGUE_IDS)
    assert set(person_workload._PRE_PERIOD_CATALOGUE_IDS) == expected_all

    # End-to-end check: a v1 `duties_per_period` quota spanning Oct 2026..Apr 2027 must pull the Oct 2026
    # publication (outside the default rolling-12-weeks + 32-day margin window around Mar 3, 2027) into workload quotas.
    p0 = h.seed["people"][0]
    oct_ws = h.workspace("Oct published rota", start="2026-10-05", end="2026-10-12")
    oct_ws = h.shift(oct_ws, start="2026-10-05T08:00:00+02:00", end="2026-10-05T12:00:00+02:00",
                     people=[p0])["workspace"]
    h.publish(oct_ws)
    mar_ws = h.workspace("Mar published rota", start="2027-03-01", end="2027-03-08")
    mar_ws = h.shift(mar_ws, start="2027-03-03T08:00:00+01:00", end="2027-03-03T12:00:00+01:00",
                     people=[p0])["workspace"]
    h.publish(mar_ws)

    proposed = h.command("coordinator", "rule.propose", {
        "catalogue_id": "duties_per_period",
        "expected_policy_id": None,
        "expected_revision": None,
        "lines": [{
            "id": "00000000-0000-4000-8000-000000000001",
            "who": {"conditions": [{"field": "person_ids", "values": [p0]}]},
            "numbers": {"min": {"value": 2, "level": "mandatory"}},
            "settings": {"block_quota": {
                "starts_on": "2026-10-04",
                "ends_on": "2027-04-01",
                "prorate_department_days": False,
            }},
        }],
        "acknowledged_overlaps": [],
        "reason": "Synthetic v1 duties_per_period quota",
    })["record"]
    h.command("approver", "policy.activate", {"reason": "Independent review"},
              proposed["id"], proposed["revision"])

    token = h.client("coordinator").cookies["rota_session"]
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, token, settings=h.settings)
        res = person_workload.read(db, actor, p0, on=date(2027, 3, 3))
    this_week = next(period for period in res["periods"] if period["key"] == "this_week")
    assert this_week["quotas"], "expected v1 duties_per_period quota row in person_workload.read"
    assert this_week["complete"] is True
    assert any(row["actual"] == 2 for row in this_week["quotas"]), this_week["quotas"]


def test_fix_list_export_cache_sql_budget_parity_audit_invalidation_and_isolation(h):
    with transaction(h.app.state.engine, write=True) as db:
        h.seed["identities"].update(second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))["identities"])

    p0 = h.seed["people"][0]
    ws = h.workspace("Export perf rota")
    ws = h.shift(ws, start="2026-10-05T08:00:00+02:00", end="2026-10-05T12:00:00+02:00", people=[p0])["workspace"]
    h.command("coordinator", "availability.record", {
        "person_id": p0, "kind": "recorded_leave",
        "start": "2026-10-05T08:00:00+02:00", "end": "2026-10-05T12:00:00+02:00",
        "private_reason": "SYNTHETIC-EXPORT-LEAVE-NOTE",
    })
    ws = h.lifecycle(ws, "validate")["workspace"]
    coord = h.client("coordinator")
    url = f"/api/workspaces/{ws['id']}/fix-list/export"

    def audit_count():
        with transaction(h.app.state.engine) as db:
            return db.scalar(select(func.count()).select_from(m.AuditEvent).where(
                m.AuditEvent.action == "schedule.export", m.AuditEvent.target_id == ws["id"]))

    before_audits = audit_count()
    cold_csv = coord.get(f"{url}?format=csv")
    assert cold_csv.status_code == 200, cold_csv.text
    assert audit_count() == before_audits + 1

    # Warm CSV export hits cache in <= 8 SELECTs, matches bytes+headers verbatim, and still audits.
    warm_csv, warm_selects = _count_selects(h.app.state.engine, lambda: coord.get(f"{url}?format=csv"))
    assert warm_csv.status_code == 200, warm_csv.text
    assert warm_csv.content == cold_csv.content
    for hdr in ("x-diagnostics-total-causes", "x-diagnostics-raw-findings", "x-diagnostics-unique-keys",
                "x-diagnostics-merged-findings", "x-diagnostics-deduplicated", "content-disposition", "cache-control"):
        assert warm_csv.headers[hdr] == cold_csv.headers[hdr]
    assert warm_selects <= 8, f"warm fix-list/export used {warm_selects} SELECTs"
    assert audit_count() == before_audits + 2

    # Switching to XLSX reuses the projection cache (<= 8 SELECTs).
    xlsx_resp, xlsx_selects = _count_selects(h.app.state.engine, lambda: coord.get(f"{url}?format=xlsx"))
    assert xlsx_resp.status_code == 200, xlsx_resp.text
    assert xlsx_selects <= 8, f"warm fix-list/export xlsx used {xlsx_selects} SELECTs"

    # Stale revision/fingerprint guards still enforce 409 on warm cache hits.
    assert coord.get(f"{url}?format=csv&revision=99999").status_code == 409
    assert coord.get(f"{url}?format=csv&fingerprint={'0' * 64}").status_code == 409

    # Role isolation: auditor gets redacted export, never coordinator's cached leave note,
    # and neither actor evicts the other's cached export.
    auditor = h.client("auditor")
    auditor_csv = auditor.get(f"{url}?format=csv")
    assert auditor_csv.status_code == 200
    assert b"SYNTHETIC-EXPORT-LEAVE-NOTE" not in auditor_csv.content

    coord_again, coord_again_selects = _count_selects(h.app.state.engine, lambda: coord.get(f"{url}?format=csv"))
    assert coord_again.status_code == 200 and coord_again.content == cold_csv.content
    assert coord_again_selects <= 8, f"coordinator cache was evicted by auditor ({coord_again_selects} SELECTs)"
    auditor_again, auditor_again_selects = _count_selects(h.app.state.engine, lambda: auditor.get(f"{url}?format=csv"))
    assert auditor_again.status_code == 200 and auditor_again.content == auditor_csv.content
    assert auditor_again_selects <= 8, f"auditor cache was evicted by coordinator ({auditor_again_selects} SELECTs)"

    # Flushed in-transaction snapshot mutations disable export cache eligibility even when db.new/dirty/deleted are empty.
    with transaction(h.app.state.engine, write=True) as db:
        assert schedule_export._fix_list_export_cache_eligible(db, rota_summary) is True
        bump_snapshot_input_revisions(db, (h.seed["organisation_id"],))
        db.flush()
        assert not db.new and not db.dirty and not db.deleted
        assert schedule_export._fix_list_export_cache_eligible(db, rota_summary) is False

    # Strict multi-tenant isolation: second organisation never accesses Org 1's cached export.
    assert h.client(OTHER + "coordinator").get(f"{url}?format=csv").status_code == 404

    # Workspace edit invalidates cached export immediately.
    ws2 = h.shift(ws, start="2026-10-06T08:00:00+02:00", end="2026-10-06T12:00:00+02:00", people=[p0])["workspace"]
    after_edit = coord.get(f"{url}?format=csv")
    assert after_edit.status_code == 200
    assert str(ws2["revision"]).encode() in after_edit.content

    # Parity against completely cleared export caches.
    with schedule_export._FIX_LIST_EXPORT_LOCK:
        schedule_export._FIX_LIST_EXPORT_CACHE.clear()
        schedule_export._FIX_LIST_EXPORT_PROJECTION_CACHE.clear()
    uncached = coord.get(f"{url}?format=csv")
    assert uncached.status_code == 200
    assert uncached.content == after_edit.content


def test_input_manifest_and_rule_lines_exact_parity_and_immutability():
    # 1. _canonical / digest matches stdlib JSONEncoder verbatim, including unicode & dates.
    sample = {
        "b": [1, 2.5, True, None, "café", date(2026, 10, 5)],
        "a": {"z": "x", "m": {"k": []}},
    }
    expected = json.dumps(sample, sort_keys=True, separators=(",", ":"), default=json_default)
    assert input_manifest._canonical(sample) == expected

    # 2. skill_dependencies matches shared containers, direct capability_id, and wildcard empty/not_empty.
    shared = {"field": "capability_ids", "op": "any", "values": ["cap-1"]}
    assert input_manifest.skill_dependencies(
        [{"a": shared, "b": shared, "c": {"capability_id": "cap-2"}}],
        {"cap-1", "cap-2", "cap-3"},
    ) == {"cap-1", "cap-2"}
    assert input_manifest.skill_dependencies(
        [{"conditions": [{"field": "capability_ids", "op": "not_empty"}]}],
        {"cap-1", "cap-3"},
    ) == {"cap-1", "cap-3"}

    # 3. rule_lines.expand does not mutate input policy and preserves deterministic copies.
    policy = {
        "id": "pol-1",
        "department_id": "dept-1",
        "name": "Workload",
        "status": "active",
        "active": True,
        "revision": 1,
        "starts_on": "2026-10-01",
        "ends_on": "2026-11-01",
        "definition": {
            "scope": {},
            "severity": "mandatory",
            "rule": {
                "kind": "catalogue",
                "id": "workload_limit",
                "catalogue_version": 2,
                "lines": [
                    {
                        "id": "line-all",
                        "numbers": {
                            "min": {"value": 1, "level": "mandatory"},
                            "max": {"value": 4, "level": "mandatory"},
                        },
                        "settings": {"block_quota": {"metric": "duties"}},
                        "starts_on": "2026-10-01",
                        "ends_on": "2026-11-01",
                    },
                    {
                        "id": "line-p1",
                        "who": {"conditions": [{"field": "person_ids", "op": "any", "values": ["00000000-0000-4000-8000-000000000001"]}]},
                        "numbers": {
                            "min": {"value": 2, "level": None},
                            "max": {"value": 3, "level": "mandatory"},
                        },
                        "settings": {"block_quota": {"metric": "duties"}},
                        "starts_on": "2026-10-01",
                        "ends_on": "2026-11-01",
                    },
                ],
            },
        },
    }
    before = deepcopy(policy)
    rule_lines._expanded.cache_clear()
    cold_copies = rule_lines.expand(policy)
    warm_copies = rule_lines.expand(policy)
    assert policy == before
    assert cold_copies == warm_copies and len(cold_copies) == 4
    # Mutating returned copies never poisons _expanded cache.
    cold_copies[0]["definition"]["rule"]["amount"] = 999
    assert rule_lines.expand(policy) == warm_copies


def test_input_manifest_effective_definitions_shared_type_snapshot_variants():
    # 1. Shared type_snapshot with _draft_type_safety (different shift id and different type_revision).
    shared_snap = {
        "definition": {
            "requirements": [{"minimum": 1, "capabilities": [{"capability_id": "cap-base", "minimum": 1}]}],
            "required_programme_ids": ["prog-base"],
        },
    }
    shift_base = {
        "id": "s-base", "workspace_id": "ws-draft", "assignment_type_id": "type-1", "type_revision": 1,
        "start": "2026-10-05T08:00:00+02:00", "end": "2026-10-05T12:00:00+02:00",
        "type_snapshot": shared_snap,
    }
    shift_prepared = {
        "id": "s-prep", "workspace_id": "ws-draft", "assignment_type_id": "type-1", "type_revision": 2,
        "start": "2026-10-05T08:00:00+02:00", "end": "2026-10-05T12:00:00+02:00",
        "type_snapshot": shared_snap,
    }
    prepared_def = {
        "requirements": [{"minimum": 1, "capabilities": [{"capability_id": "cap-draft", "minimum": 1}]}],
        "required_programme_ids": ["prog-draft"],
    }
    draft_data = {
        "organisation": {"timezone": "Europe/Berlin"},
        "department": {},
        "workspace": {"id": "ws-draft", "status": "draft"},
        "types": {"type-1": {"definition": shared_snap["definition"]}},
        "programme_memberships": [
            {"person_id": "p-1", "programme_id": "prog-base"},
            {"person_id": "p-1", "programme_id": "prog-draft"},
        ],
        "_draft_type_safety": {validation.draft_type_safety_key(shift_prepared): (prepared_def, None)},
    }
    draft_shifts = [shift_base, shift_prepared]
    defs = list(input_manifest.duty_definitions(draft_data, draft_shifts))
    oracle_defs = [validation._effective_type_definition_view(draft_data, sh) for sh in draft_shifts]
    assert len(defs) == 2 and all(d in defs for d in oracle_defs)
    assert input_manifest.skill_dependencies(defs, {"cap-base", "cap-draft"}) == {"cap-base", "cap-draft"}
    assert input_manifest.required_programmes(draft_data, draft_shifts) == {"prog-base", "prog-draft"}

    # 2. Shared type_snapshot with operational=True across draft vs published (_published_session) shifts.
    issued_snap = {
        "definition": {
            "requirements": [{"minimum": 1, "capabilities": [{"capability_id": "cap-issued", "minimum": 1}]}],
            "required_programme_ids": ["prog-issued"],
        },
    }
    current_def = {
        "requirements": [{"minimum": 2, "capabilities": [{"capability_id": "cap-current", "minimum": 1}]}],
        "required_programme_ids": ["prog-current"],
    }
    op_draft_shift = {
        "id": "s-op-draft", "workspace_id": "ws-draft", "assignment_type_id": "type-1", "type_revision": 1,
        "start": "2026-10-05T08:00:00+02:00", "end": "2026-10-05T12:00:00+02:00",
        "type_snapshot": issued_snap,
    }
    op_pub_shift = {
        "id": "s-op-pub", "workspace_id": "ws-pub", "assignment_type_id": "type-1", "type_revision": 1,
        "start": "2026-10-05T08:00:00+02:00", "end": "2026-10-05T12:00:00+02:00",
        "type_snapshot": issued_snap,
    }
    op_data = {
        "operational": True,
        "organisation": {"timezone": "Europe/Berlin"},
        "department": {},
        "workspace": {"id": "ws-draft", "status": "draft"},
        "types": {"type-1": {"definition": current_def}},
        "programme_memberships": [
            {"person_id": "p-1", "programme_id": "prog-issued"},
            {"person_id": "p-1", "programme_id": "prog-current"},
        ],
    }
    op_shifts = [op_draft_shift, op_pub_shift]
    op_defs = list(input_manifest.duty_definitions(op_data, op_shifts))
    op_oracle = [validation._effective_type_definition_view(op_data, sh) for sh in op_shifts]
    assert len(op_defs) == 2 and all(d in op_defs for d in op_oracle)
    assert input_manifest.skill_dependencies(op_defs, {"cap-issued", "cap-current"}) == {"cap-issued", "cap-current"}
    assert input_manifest.required_programmes(op_data, op_shifts) == {"prog-issued", "prog-current"}

    # 3. Shared type_snapshot with partial-duty requirements across DST spring-forward vs normal day (on_its_date).
    # Place the DST shift FIRST so its dropped row cannot poison the normal-day shift.
    partial_snap = {
        "definition": {
            "maximum_duration_minutes": 480,
            "requirements": [{
                "minimum": 1, "from_minute": 60, "to_minute": 120,
                "capabilities": [{"capability_id": "cap-partial", "minimum": 1}],
            }],
        },
    }
    dst_shift = {
        "id": "s-dst", "workspace_id": "ws-draft", "assignment_type_id": "type-1", "type_revision": 1,
        "start": "2026-03-29T01:00:00+01:00", "end": "2026-03-29T05:00:00+02:00",
        "type_snapshot": partial_snap,
    }
    normal_shift = {
        "id": "s-normal", "workspace_id": "ws-draft", "assignment_type_id": "type-1", "type_revision": 1,
        "start": "2026-03-28T01:00:00+01:00", "end": "2026-03-28T05:00:00+01:00",
        "type_snapshot": partial_snap,
    }
    dst_data = {
        "organisation": {"timezone": "Europe/Berlin"},
        "department": {},
        "workspace": {"id": "ws-draft", "status": "draft"},
        "types": {"type-1": {"definition": partial_snap["definition"]}},
    }
    dst_shifts = [dst_shift, normal_shift]
    dst_defs = list(input_manifest.duty_definitions(dst_data, dst_shifts))
    dst_oracle = [validation._effective_type_definition_view(dst_data, sh) for sh in dst_shifts]
    assert len(dst_defs) == 2 and all(d in dst_defs for d in dst_oracle)
    assert input_manifest.skill_dependencies(dst_defs, {"cap-partial"}) == {"cap-partial"}

    # 4. Ephemeral type_snapshot dicts from a generator must not collide via recycled Python object ids.
    def ephemeral_shifts():
        for idx in range(20):
            yield {
                "id": f"s-eph-{idx}", "workspace_id": "ws-draft", "assignment_type_id": "type-1", "type_revision": 1,
                "start": "2026-10-05T08:00:00+02:00", "end": "2026-10-05T12:00:00+02:00",
                "type_snapshot": {"definition": {"requirements": [{"minimum": 1, "capability_id": f"cap-{idx}"}]}},
            }

    eph_defs = list(input_manifest.duty_definitions(dst_data, ephemeral_shifts()))
    assert len(eph_defs) == 20
    assert input_manifest.skill_dependencies(eph_defs, {f"cap-{i}" for i in range(20)}) == {f"cap-{i}" for i in range(20)}
