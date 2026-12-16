"""Full draft capture (schema 2) beside the schema 1 reader, live scoped leave and the registry guard."""
from copy import deepcopy
import uuid

import pytest
from sqlalchemy import func, select

from .unit_seed import PgTemplatePool, SqliteScenarioPool, fast_shift, fast_workspace
from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.snapshots import SNAPSHOT_INPUT_BASELINE, domain_snapshot, snapshot_inputs
from apps.api.workspace_baselines import (
    BASELINE_READ_SCHEMA_VERSIONS, BASELINE_WRITE_SCHEMA_VERSION, CONFIGURED_KEYS, FULL_CAPTURE_SCHEMA_VERSION,
    LIVE_VALIDITY_FIELDS, SOURCE_NAMES, capture_draft_baseline, latest, verify, verify_generation_snapshot,
)


BOTH = pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
# The approved live input contract (issue 195, Q7) and the live safety overlay. Each live family says why.
LIVE_BY_NATURE = {
    "people": "person facts", "memberships": "rank memberships", "eligibilities": "clinic eligibility",
    "grants": "skill grants", "programme_memberships": "programme memberships", "mentorships": "mentorships",
    "rotations": "rotations", "closures": "operational closures", "scheduling_facts": "scheduling facts",
    "type_lead_ownership": "lead ownership", "programme_calendar_entries": "protected-time facts source",
    "workspaces": "other rotas", "planning_group_versions": "other rotas' planning groups",
    "organisation": "organisation identity", "department_ids": "organisation identity",
    "publications": "publications", "staff_wishes": "wishes", "wish_overrides": "wishes",
    "rotation_attachments": "rotations", "fairness_ledger": "fairness ledger", "wish_ledger": "wish ledger",
    "availability": "leave", "requests": "leave and other requests", "availability_patterns": "weekly unavailability",
    "publication_changes": "publications", "role_bindings": "access", "identities": "access",
    "events": "events", "event_occurrences": "events", "announcement_receipts": "announcements",
}
LEAVE_FAMILIES = ("availability", "requests", "availability_patterns")


def _preauth_roles(harness):
    for role in ("admin", "approver", "coordinator", "credentialer", "staff"):
        harness.client(role)


@pytest.fixture(scope="module")
def _capture_sqlite_pool(tmp_path_factory, database_template):
    template_path, seed = database_template
    pool = SqliteScenarioPool(tmp_path_factory.mktemp("draft-full-capture"), template_path, seed,
                              base_setup=_preauth_roles)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture(scope="module")
def _capture_pg_pool(postgres_worker_url, postgres_template):
    template_url, seed = postgres_template
    pool = PgTemplatePool(postgres_worker_url, template_url, seed, base_setup=_preauth_roles)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def h(request):
    if getattr(request, "param", "sqlite") == "postgresql":
        with request.getfixturevalue("_capture_pg_pool").test_harness() as harness:
            yield harness
        return
    yield request.getfixturevalue("_capture_sqlite_pool").prepare_test()


def _rows(h, workspace_id):
    with transaction(h.app.state.engine) as db:
        return list(db.execute(select(m.WorkspaceBaseline.id, m.WorkspaceBaseline.schema_version,
                                      m.WorkspaceBaseline.payload_hash)
                               .where(m.WorkspaceBaseline.workspace_id == workspace_id)
                               .order_by(m.WorkspaceBaseline.workspace_revision, m.WorkspaceBaseline.created_at)))


def _capture_v2(h, draft, scope=None):
    """The test path for schema 2: the production writer stays on schema 1 (issue 204 ruling)."""
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, draft["id"])
        workspace.revision += 1
        row = capture_draft_baseline(db, workspace, workspace.created_by, scope,
                                     reason="Synthetic full capture", schema_version=FULL_CAPTURE_SCHEMA_VERSION)
        return row.id


def _validation_codes(h, draft):
    workspace = h.detail(draft)["workspace"]
    return sorted(row["code"] for row in h.lifecycle(workspace, "validate")["validation"]["findings"])


def test_registry_classifies_every_family_and_keeps_leave_live():
    for key, spec in SNAPSHOT_INPUT_BASELINE.items():
        if spec.classification == "live":
            assert key in LIVE_BY_NATURE, f"{key} is live but not on the approved live-by-nature list"
        else:
            assert spec.groups or spec.fields, f"configured family {key} has no capture group"
            assert key not in LIVE_BY_NATURE
    for key in LEAVE_FAMILIES:
        spec = SNAPSHOT_INPUT_BASELINE[key]
        assert spec.classification == "live" and not spec.groups
        assert key not in CONFIGURED_KEYS
    folded = {key: spec.payload_key for key, spec in SNAPSHOT_INPUT_BASELINE.items() if spec.payload_key}
    assert folded == {"catalogue_conversions": "source_bindings", "tag_members": "tags"}


def test_writer_stays_on_schema_one_and_reader_accepts_both():
    assert BASELINE_WRITE_SCHEMA_VERSION == 1
    assert BASELINE_READ_SCHEMA_VERSIONS == {1, FULL_CAPTURE_SCHEMA_VERSION} == {1, 2}


@pytest.mark.parametrize("version,sources,omitted,valid", [
    (1, ["display", "receipts"], ["people"], True),
    (2, list(SOURCE_NAMES), [], True),
    (2, ["display", "receipts"], ["people"], False),
    (3, list(SOURCE_NAMES), [], False),
])
def test_reader_checks_the_schema_and_full_capture_scope(version, sources, omitted, valid):
    from apps.api.snapshots import snapshot_hash

    payload = {"organisation": {}, "departments": {}, "department_ids": []}
    row = m.WorkspaceBaseline(schema_version=version, canonical_payload=payload, payload_hash=snapshot_hash(payload),
                              included_sources=sources, omitted_sources=omitted)
    if valid:
        assert verify(row) == payload
    else:
        with pytest.raises(Problem) as error:
            verify(row)
        assert error.value.code == "BASELINE_INVALID"


@BOTH
def test_full_capture_holds_every_configured_family_and_no_leave(h):
    draft = fast_shift(h, fast_workspace(h, "Full capture"))["workspace"]
    h.command("coordinator", "availability.record", {
        "person_id": h.seed["people"][0], "kind": "recorded_leave", "start": "2026-10-04T00:00:00+02:00",
        "end": "2026-10-05T00:00:00+02:00", "private_reason": "Synthetic leave"}, hydrate_validation=False)
    # A requested custom scope still takes every source: department values are only defaults.
    _capture_v2(h, draft, {"mode": "custom", "sources": ["display"]})
    with transaction(h.app.state.engine) as db:
        row = latest(db, draft["id"])
        payload = verify(row)
        assert (row.schema_version, row.scope_mode, row.included_sources, row.omitted_sources) == (
            2, "department", list(SOURCE_NAMES), [])
        assert CONFIGURED_KEYS <= payload.keys()
        # A family the registry folds into another key must not also arrive as its own payload key.
        assert not {key for key, spec in SNAPSHOT_INPUT_BASELINE.items() if spec.payload_key} & payload.keys()
        assert not payload.keys() & {*LEAVE_FAMILIES, "rotation_leave_availability"}
        assert "omitted_default_hashes" not in row.provenance
        # Tenancy: the capture holds only this organisation.
        assert payload["organisation"]["id"] == h.seed["organisation_id"]
        assert {row["organisation_id"] for row in payload["departments"].values()} == {h.seed["organisation_id"]}


@pytest.mark.parametrize("change,detail", [("missing", "missing"), ("leave", "unknown")])
def test_full_capture_fails_closed_without_a_family_or_with_a_leave_copy(h, change, detail):
    draft = fast_workspace(h, "Guarded capture")
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, draft["id"])
        current = snapshot_inputs(db, db.get(m.Organisation, h.seed["organisation_id"]))
        if change == "missing":
            del current["tags"]
        else:
            current["availability"] = [{"id": str(uuid.uuid4()), "person_id": h.seed["people"][0]}]
        workspace.revision += 1
        with pytest.raises(Problem) as error:
            capture_draft_baseline(db, workspace, workspace.created_by, payload=current,
                                   schema_version=FULL_CAPTURE_SCHEMA_VERSION)
        assert error.value.code == "BASELINE_CAPTURE_FAILED"
        assert error.value.details[detail] == (["tags"] if change == "missing" else ["availability"])


# ---- Parameterised change guard -------------------------------------------------------------

def _payload_keys():
    keys = {spec.payload_key or key for key, spec in SNAPSHOT_INPUT_BASELINE.items() if spec.groups}
    return sorted(keys | {"organisation", "departments", "department_ids"})


def _synthetic(row, department_id):
    ident = str(uuid.uuid4())
    if row is None:
        # An unmatched seed line names a rule that does not exist; any other row carries the common fields.
        return {"id": ident, "department_id": department_id, "name": "Synthetic later row", "revision": 1,
                "active": True, "policy_id": str(uuid.uuid4()), "policy_revision": 1, "line": {"id": ident}}
    return {**deepcopy(row), "id": ident}


def _changed(key, value, department_id):
    """Replace every row of a family: the captured rows go and a later row arrives."""
    if key == "organisation":
        return {**value, "name": "Synthetic renamed organisation"}
    if key == "department_ids":
        return [*value, str(uuid.uuid4())]
    if key == "departments":
        row = value[department_id]
        return {**value, department_id: {**row, "name": "Synthetic renamed department", "weekend_days": [2, 3],
                                         "wish_settings": {"types": {}}, "operating_calendar_id": None,
                                         "generation_defaults": {}}}
    if isinstance(value, dict):
        first = next(iter(value.values()), None)
        if first is None and key not in CONFIGURED_KEYS:
            return value
        row = _synthetic(first, department_id)
        return {row["id"]: row}
    first = value[0] if value else None
    if first is None and key not in CONFIGURED_KEYS:
        return value
    return [_synthetic(first, department_id)]


def _without_validity(rows):
    return {ident: {field: item for field, item in row.items() if field not in LIVE_VALIDITY_FIELDS}
            for ident, row in (rows or {}).items()}


# What a later department change may move in a draft snapshot, beyond the family itself for live families.
# Live validity, live duty qualification definitions, the safety scope inputs and staleness evidence are the
# approved live safety overlay; operator settings and organisation identity are not draft configuration.
_STALENESS = {"_live_safety_staleness", "_live_safety_departments"}
_LIVE_PERSON_FACTS = {"_person_rows", "_safety_person_tags"}
APPROVED_SIDE_EFFECTS = {
    "categories": {"_duty_categories", "_current_safety_scope_inputs"},
    "capabilities": {"_duty_capabilities", "_current_safety_scope_inputs"},
    "locations": {"_current_locations", "_live_validity_changes", "_current_safety_scope_inputs"},
    "location_types": {"_live_validity_changes"},
    "services": {"_live_validity_changes", "_current_safety_scope_inputs"},
    "types": {"_live_validity_changes", "_current_safety_scope_inputs"},
    "resource_pools": {"_live_validity_changes"},
    "programmes": {"_current_safety_scope_inputs"},
    "cohorts": {"_current_safety_scope_inputs"},
    "rotation_types": {"_current_safety_scope_inputs"},
    "date_sets": {"_current_safety_scope_inputs"},
    "tags": {"_current_safety_scope_inputs", "_safety_person_tags"},
    # Current mandatory and safety rules join the draft's captured rules; exceptions to other rules are live.
    "policies": {"policies", *_STALENESS},
    "exceptions": {"exceptions", *_STALENESS},
    "source_bindings": _STALENESS,
    "policy_seed_lines": _STALENESS,
    "departments": {"departments", *_STALENESS},
}
# Validity fields of a removed row read inactive; the captured definition is kept.
_VALIDITY_FAMILIES = {"locations", "location_types", "services", "types", "resource_pools"}


def _safety_or_mandatory(policy):
    from packages.contracts.schemas import safety_rule

    definition = policy["definition"]
    return definition.get("severity") == "mandatory" or safety_rule(definition)


@pytest.mark.parametrize("key", _payload_keys())
def test_every_payload_family_change_after_capture_keeps_the_draft_on_its_capture(h, key):
    draft = fast_shift(h, fast_workspace(h, f"Change guard {key}"))["workspace"]
    _capture_v2(h, draft)
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft["id"])
        organisation = db.get(m.Organisation, h.seed["organisation_id"])
        current = snapshot_inputs(db, organisation)
        captured = verify(latest(db, workspace.id))
        changed = {**current, key: _changed(key, current[key], workspace.department_id)}
        before = domain_snapshot(db, workspace, shared_inputs=deepcopy(current))
        again = domain_snapshot(db, workspace, shared_inputs=deepcopy(current))
        after = domain_snapshot(db, workspace, shared_inputs=changed)
        assert verify(latest(db, workspace.id)) == captured
    assert key not in CONFIGURED_KEYS or current[key] != changed[key]
    volatile = {name for name in before.keys() | again.keys() if before.get(name) != again.get(name)}
    moved = {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)} - volatile
    sources = [{name: row["hash"] for name, row in snapshot["input_manifest"]["sources"].items()}
               for snapshot in (before, after)]
    manifest_moved = sorted({name.split(":")[0] for name in sources[0].keys() | sources[1].keys()
                             if sources[0].get(name) != sources[1].get(name)})
    components = sorted(name for name, value in before["input_manifest"]["components"].items()
                        if after["input_manifest"]["components"].get(name) != value)
    diagnosis = f"{key}: snapshot {sorted(moved)}, manifest sources {manifest_moved}, components {components}"
    # The rota content, objective (score) inputs and toolchain never move; only mandatory inputs can.
    assert set(components) <= {"mandatory_inputs"}, diagnosis
    moved -= {"fingerprint", "input_manifest"}
    live = key not in CONFIGURED_KEYS
    allowed = APPROVED_SIDE_EFFECTS.get(key, set()) | ({key, *_LIVE_PERSON_FACTS, *_STALENESS} if live else set())
    if key in _VALIDITY_FAMILIES:
        assert _without_validity(after[key]) == _without_validity(before[key]), diagnosis
        allowed.add(key)
    assert moved <= allowed, f"{diagnosis}; not approved {sorted(moved - allowed)}"
    if key == "policies":
        # Every captured rule stays as captured; additions are only current mandatory or safety rules.
        kept = {(row["id"], json_key(row["definition"])) for row in after["policies"]}
        assert {(row["id"], json_key(row["definition"])) for row in before["policies"]} <= kept, diagnosis
        assert all(_safety_or_mandatory(row) for row in after["policies"]
                   if (row["id"], json_key(row["definition"])) not in
                   {(old["id"], json_key(old["definition"])) for old in before["policies"]}), diagnosis
    if key == "exceptions":
        # Exceptions to safety rules stay captured, so an approved exception never waives a safety rule.
        from packages.contracts.schemas import safety_rule

        safety_ids = {row["id"] for row in before["policies"] if safety_rule(row["definition"])}
        frozen = [row for row in before["exceptions"] if row["policy_id"] in safety_ids]
        assert all(row in after["exceptions"] for row in frozen), diagnosis


def json_key(value):
    import json

    return json.dumps(value, sort_keys=True, default=str)


# ---- Live leave scoped to the rota window ---------------------------------------------------

@BOTH
def test_leave_after_creation_stays_live_in_the_window_and_never_touches_the_capture(h):
    alex = h.seed["people"][0]
    draft = fast_workspace(h, "Live scoped leave")
    for day in ("05", "06"):
        draft = fast_shift(h, draft, f"2026-10-{day}T08:00:00+02:00", f"2026-10-{day}T12:00:00+02:00",
                           people=[alex])["workspace"]
    baseline = _rows(h, draft["id"])
    clear = _validation_codes(h, draft)
    assert "UNAVAILABLE" not in clear

    # Approved after creation, overlapping a duty: the operational check sees it at once.
    request = h.command("staff", "request.create", {"person_id": alex, "kind": "leave",
        "start": "2026-10-05T00:00:00+02:00", "end": "2026-10-05T23:59:00+02:00",
        "private_reason": "Synthetic family matter"})["record"]
    h.command("approver", "request.decide", {"decision": "approve", "reason": "Cover arranged"},
              request["id"], request["revision"])
    assert _validation_codes(h, draft).count("UNAVAILABLE") == 1
    [leave] = [row for row in h.snapshot(draft)["availability"] if row["person_id"] == alex]

    # Cancelled after creation: the stale availability is gone, with no freeze or copy.
    leave = h.get("coordinator", "/api/availability?start=2026-10-01&end=2026-11-01")["availability"]
    [leave] = [row for row in leave if row["person_id"] == alex]
    h.command("coordinator", "availability.retract", {"reason": "Synthetic leave cancelled"},
              leave["id"], leave["revision"])
    assert _validation_codes(h, draft) == clear
    cancelled = leave["id"]
    assert cancelled not in {row["id"] for row in h.snapshot(draft)["rotation_leave_availability"]}

    # Adjacent to the window (ends at its start) and far outside it: no operational effect.
    adjacent, outside = (h.command("coordinator", "availability.record", {
        "person_id": alex, "kind": "recorded_leave", "start": start, "end": end,
        "private_reason": "Synthetic leave outside the rota"}, hydrate_validation=False)["record"]["id"]
        for start, end in (("2026-10-03T00:00:00+02:00", "2026-10-04T00:00:00+02:00"),
                           ("2026-12-20T00:00:00+02:00", "2026-12-21T00:00:00+02:00")))
    assert _validation_codes(h, draft) == clear
    read = {row["id"] for row in h.snapshot(draft)["rotation_leave_availability"]}
    assert outside not in read and adjacent != outside

    # None of these leave changes wrote, upgraded or altered the captured configuration.
    assert _rows(h, draft["id"]) == baseline
    with transaction(h.app.state.engine) as db:
        assert not verify(latest(db, draft["id"])).keys() & set(LEAVE_FAMILIES)

    # Reset and Undo never reinstate the cancelled leave.
    draft = h.refresh_draft_baseline(h.detail(draft)["workspace"])
    assert "UNAVAILABLE" not in _validation_codes(h, draft)
    edited = fast_shift(h, h.detail(draft)["workspace"], "2026-10-07T08:00:00+02:00",
                        "2026-10-07T12:00:00+02:00", people=[alex])["workspace"]
    h.command("coordinator", "workspace.undo", {"reason": "Undo"}, edited["id"], edited["revision"])
    assert "UNAVAILABLE" not in _validation_codes(h, h.detail(draft)["workspace"])
    assert cancelled not in {row["id"] for row in h.snapshot(draft)["rotation_leave_availability"]}


# ---- Populated schema 1 drafts beside the dual reader ---------------------------------------

@BOTH
def test_populated_schema_one_draft_reads_edits_drifts_and_resets_without_backfill(h):
    from .test_resources_calendars import pool, update

    original = pool(h, capacity=2)
    draft = fast_shift(h, fast_workspace(h, "Populated schema one"))["workspace"]
    [(first, version, digest)] = _rows(h, draft["id"])
    assert version == 1
    captured = h.snapshot(draft)
    assert captured["resource_pools"][original["id"]]["capacity"] == 2

    # Read and edit: no new, upgraded or rewritten baseline.
    draft = fast_shift(h, draft, "2026-10-05T08:00:00+02:00", "2026-10-05T12:00:00+02:00")["workspace"]
    h.lifecycle(h.detail(draft)["workspace"], "validate")
    assert _rows(h, draft["id"]) == [(first, 1, digest)]

    # Drift: the department value is a default; the draft keeps its capture until reset.
    update(h, "resource_pools", original, capacity=3)
    assert h.snapshot(draft)["resource_pools"][original["id"]]["capacity"] == 2
    preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    assert [change["source"] for change in preview["changes"]] == ["duties"]
    assert _rows(h, draft["id"]) == [(first, 1, digest)]

    # Reset is the explicit write, and it still writes schema 1.
    reset = h.refresh_draft_baseline(h.detail(draft)["workspace"])
    rows = _rows(h, draft["id"])
    assert [row[1] for row in rows] == [1, 1] and rows[0] == (first, 1, digest)
    assert h.snapshot(reset)["resource_pools"][original["id"]]["capacity"] == 3


# ---- Explicit schema 2 read, and a rollback to the schema 1 writer ---------------------------

@BOTH
def test_schema_two_read_keeps_live_overlays_and_rolls_back_to_schema_one(h):
    from .test_resources_calendars import pool, update

    alex = h.seed["people"][0]
    original = pool(h, capacity=2)
    draft = fast_shift(h, fast_workspace(h, "Schema two read"), people=[alex])["workspace"]
    _capture_v2(h, draft)
    draft = h.detail(draft)["workspace"]
    assert [row[1] for row in _rows(h, draft["id"])] == [1, 2]
    assert "UNAVAILABLE" not in _validation_codes(h, draft)

    # Captured configuration holds; a tightened capacity binds live (strictest of draft and department).
    update(h, "resource_pools", original, capacity=1)
    assert h.snapshot(draft)["resource_pools"][original["id"]]["capacity"] == 1
    loosened = h.get("admin", "/api/catalogues")["resource_pools"]
    update(h, "resource_pools", next(row for row in loosened if row["id"] == original["id"]), capacity=5)
    assert h.snapshot(draft)["resource_pools"][original["id"]]["capacity"] == 2

    # Live by nature: leave and a closure bind the schema 2 draft at once.
    h.command("coordinator", "availability.record", {"person_id": alex, "kind": "recorded_leave",
        "start": "2026-10-04T00:00:00+02:00", "end": "2026-10-05T00:00:00+02:00",
        "private_reason": "Synthetic leave"}, hydrate_validation=False)
    h.command("coordinator", "closure.create", {"location_id": h.seed["locations"][0],
        "start": "2026-10-04T08:00:00+02:00", "end": "2026-10-04T12:00:00+02:00",
        "reason": "Synthetic maintenance closure"})
    codes = _validation_codes(h, draft)
    assert "UNAVAILABLE" in codes and "LOCATION_CLOSED" in codes
    with transaction(h.app.state.engine) as db:
        row = latest(db, draft["id"])
        assert row.schema_version == 2
        snapshot = domain_snapshot(db, db.get(m.Workspace, draft["id"]))
        assert snapshot["baseline"]["schema_version"] == 2
        assert verify_generation_snapshot(db, db.get(m.Workspace, draft["id"]), snapshot).id == row.id

    # Drift reads the schema 2 capture; a reset under the schema 1 writer stays readable.
    preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    assert "duties" in [change["source"] for change in preview["changes"]]
    reset = h.refresh_draft_baseline(h.detail(draft)["workspace"])
    assert [row[1] for row in _rows(h, draft["id"])] == [1, 2, 1]
    assert h.snapshot(reset)["resource_pools"][original["id"]]["capacity"] == 5
    assert "UNAVAILABLE" in _validation_codes(h, reset)


@BOTH
def test_schema_two_capture_holds_no_other_organisation_rows(h):
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Organisation(name="Synthetic other organisation", timezone="Etc/GMT-2")
        db.add(other)
        db.flush()
        department = m.Department(organisation_id=other.id, name="Synthetic other department")
        db.add(department)
        db.flush()
        other_department = department.id
        other_ids = {other.id, other_department}
    draft = fast_workspace(h, "Isolated full capture")
    _capture_v2(h, draft)
    with transaction(h.app.state.engine) as db:
        payload = verify(latest(db, draft["id"]))
        assert db.scalar(select(func.count()).select_from(m.WorkspaceBaseline)
                         .where(m.WorkspaceBaseline.department_id == other_department)) == 0
    assert not other_ids & set(payload["departments"]) and payload["organisation"]["id"] not in other_ids
    assert not other_ids & set(payload["department_ids"])
