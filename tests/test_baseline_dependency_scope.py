"""Baseline dependency rows follow the caller's department, and every number counts the rows the caller can list."""
from collections import Counter
from datetime import date

import pytest
from sqlalchemy import select

from apps.api import baseline_manifest, models as m
from apps.api.baseline_manifest import MANIFEST_REFERENCE
from apps.api.db import transaction
from apps.api.workspace_baselines import SOURCE_KEYS
from .api_reviewed_roles import TEAM
from .governance_support import identity
from .test_organisation_isolation import tenants  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401

SIBLING = "scope_sibling_coordinator"


@pytest.fixture
def world(tenants):  # noqa: F811
    """A person in each department of the organisation and one in both, a rank and a membership of each, then two drafts."""
    h, owner, other, sibling = tenants
    here, there = h.seed["department_id"], sibling["id"]
    people, records = {}, {here: set(), there: set()}
    with transaction(owner, write=True) as db:
        for name, departments in (("local", (here,)), ("sibling", (there,)), ("both", (here, there))):
            person = m.Person(organisation_id=h.seed["organisation_id"], display_name=f"Synthetic scope {name}")
            db.add(person)
            db.flush()
            people[name] = person.id
            for department in departments:
                rank = m.Category(department_id=department, name=f"Synthetic {name} rank", starts_on=date(2020, 1, 1))
                db.add(rank)
                db.flush()
                link = m.Membership(department_id=department, person_id=person.id, category_id=rank.id,
                                    starts_on=date(2020, 1, 1))
                db.add(link)
                db.flush()
                records[department] |= {rank.id, link.id}
    identity(h, SIBLING, ["coordinator"], department=there)
    identity(h, "programme_lead", ["programme_lead"], person=h.seed["people"][0])
    draft = h.workspace("Synthetic scope draft")
    theirs = h.command(SIBLING, "workspace.create", {"name": "Synthetic sibling draft", "starts_on": draft["starts_on"],
                                                     "ends_on": draft["ends_on"]})["workspace"]
    return h, owner, people, records, {here: draft, there: theirs}


def share(owner, h, value):
    with transaction(owner, write=True) as db:
        db.get(m.Organisation, h.seed["organisation_id"]).share_people_between_departments = value


def listed(h, role, draft, **params):
    """Every page of three rows, and what each page says about the whole."""
    items, pages = [], []
    while not pages or pages[-1]["has_more"]:
        reply = h.client(role).get(f"/api/workspaces/{draft['id']}/baseline/dependencies",
                                   params={"limit": 3, "offset": len(items), **params})
        assert reply.status_code == 200, reply.text
        pages.append(reply.json())
        items += pages[-1]["items"]
        assert len(pages[-1]["items"]) == 3 or not pages[-1]["has_more"]
    assert {page["total"] for page in pages} == {len(items)}, "the total counts the listed rows"
    return items, pages[0]["manifest"]


def ids(items):
    return {item["row_id"] for item in items}


@pytest.mark.parametrize("sharing", [False, True])
def test_each_department_lists_its_own_rows_and_the_people_it_may_see(world, sharing):
    h, owner, people, records, drafts = world
    here, there = drafts
    share(owner, h, sharing)
    for role, mine, other, known, unknown in (("coordinator", here, there, "local", "sibling"),
                                              (SIBLING, there, here, "sibling", "local")):
        items, manifest = listed(h, role, drafts[mine])
        found = ids(items)
        assert records[mine] | {people[known], people["both"], mine, h.seed["organisation_id"]} <= found
        assert not found & (records[other] | {other})
        assert (people[unknown] in found) == sharing
        # The numbers of the manifest are those of the rows above, and so are they in the refresh preview.
        modes = Counter(item["mode"] for item in items)
        assert manifest["dependency_count"] == len(items)
        assert [manifest[f"{name}_count"] for name in ("live", "safety_overlay", "derived")] == [
            modes[name] for name in ("live", "safety_overlay", "derived")]
        assert manifest["captured_count"] == modes["captured"] + modes["captured_safety"]
        assert h.get(role, f"/api/workspaces/{drafts[mine]['id']}/baseline/refresh-preview")["manifest"]["dependency_count"] == len(items)


def test_every_reading_role_keeps_to_the_department_and_filters_only_narrow(world):
    h, owner, people, records, drafts = world
    here, there = drafts
    share(owner, h, True)
    for role in sorted(TEAM):
        items, _ = listed(h, role, drafts[here])
        found = ids(items)
        assert {people["local"], people["both"], here} <= found and not found & (records[there] | {there})
        # Only those who may pick people of the organisation see one of another department.
        assert (people["sibling"] in found) == (role in {"admin", "coordinator"}), role
        by_source = {source: listed(h, role, drafts[here], source_family=source)[0] for source in (*SOURCE_KEYS, "derived")}
        assert {source: rows for source, rows in by_source.items() if rows} == {
            source: rows for source in by_source if (rows := [item for item in items if item["source"] == source])}
        for mode in ("captured", "live", "safety_overlay", "derived"):
            narrowed, manifest = listed(h, role, drafts[here], mode=mode)
            assert ids(narrowed) <= found and manifest["dependency_count"] == len(items)
        beyond = h.client(role).get(f"/api/workspaces/{drafts[here]['id']}/baseline/dependencies",
                                    params={"offset": len(items)}).json()
        assert (beyond["items"], beyond["has_more"], beyond["total"]) == ([], False, len(items))


def test_the_stored_manifest_stays_whole(world):
    h, owner, _people, records, drafts = world
    here, there = drafts
    listed(h, "coordinator", drafts[here])
    with transaction(owner) as db:
        manifest = db.scalar(select(m.WorkspaceBaselineManifest).where(
            m.WorkspaceBaselineManifest.workspace_id == drafts[here]["id"]))
        stored = {row["entity_id"] for row in baseline_manifest._evidence(db, manifest)}
        assert records[here] | records[there] <= stored
        assert baseline_manifest.manifest_is_intact(db, manifest)


def test_generation_job_responses_scope_manifest_totals(world):
    h, owner, _people, records, drafts = world
    here, there = drafts
    share(owner, h, False)
    queued = h.command("coordinator", "job.create", {
        "workspace_id": drafts[here]["id"], "kind": "generation"}, revision=drafts[here]["revision"])["job"]

    with transaction(owner) as db:
        stored = db.get(m.Job, queued["id"])
        whole = stored.input_snapshot["generation_manifest"]["generation"]["baseline_dependency_count"]
        assert whole >= len(records[here] | records[there])
        assert stored.input_snapshot["baseline"][MANIFEST_REFERENCE]["dependency_count"] == whole

    expected = listed(h, "coordinator", drafts[here])[1]

    def check_views(*, finished=False):
        page = h.get("coordinator", f"/api/jobs?workspace_id={drafts[here]['id']}")
        listed_job = next(row for row in page["jobs"] if row["id"] == queued["id"])
        result = listed_job["result"]["generation_manifest"]
        assert {key: result["baseline"]["manifest"].get(key) for key in result["baseline"]["manifest"]} == {
            key: expected[key] for key in result["baseline"]["manifest"]}
        assert result["generation"]["baseline_dependency_count"] == expected["dependency_count"]
        assert result["generation"]["baseline_dependency_counts"] == {
            "captured": expected["captured_count"], "live": expected["live_count"],
            "safety_overlay": expected["safety_overlay_count"], "derived": expected["derived_count"]}
        for path in (f"/api/jobs/{queued['id']}", f"/api/jobs/{queued['id']}?full=true"):
            public = h.get("coordinator", path)["job"]["result"]
            if finished:
                assert public and "generation_manifest" in public, path
            if public and "generation_manifest" in public:
                assert public["generation_manifest"] == result
                manifest = public["generation_manifest"]["baseline"]["manifest"]
                assert {key: manifest.get(key) for key in manifest} == {key: expected[key] for key in manifest}
                assert public["generation_manifest"]["generation"]["baseline_dependency_count"] == expected["dependency_count"]
        polled = (h.get("coordinator", f"/api/jobs/{queued['id']}/status")["job"]["result"] or {}).get("generation_manifest")
        assert not polled or ("manifest" not in polled["baseline"]
                              and "baseline_dependency_count" not in polled["generation"])

    check_views()
    assert h.process_jobs()
    with transaction(owner) as db:
        finished = db.get(m.Job, queued["id"])
        assert finished.status == "succeeded", finished.error_code
        assert finished.error_code is None
        assert finished.input_snapshot["baseline"][MANIFEST_REFERENCE]["dependency_count"] == whole
    check_views(finished=True)


def test_a_queued_run_can_be_taken_up_by_a_v0_1_2_worker(world):
    """That worker checks `baseline.manifest` without binding the organisation. Row security hides the manifest from it,
    so a run that carried the key would fail with BASELINE_INVALID during an update."""
    h, owner, _people, _records, drafts = world
    if owner.dialect.name != "postgresql":
        pytest.skip("row security is PostgreSQL's")
    here = next(iter(drafts))
    queued = h.command("coordinator", "job.create", {
        "workspace_id": drafts[here]["id"], "kind": "generation"}, revision=drafts[here]["revision"])["job"]
    with transaction(h.worker_engine) as db:
        baseline = db.get(m.Job, queued["id"]).input_snapshot["baseline"]
        assert "manifest" not in baseline
        assert baseline[MANIFEST_REFERENCE]["manifest_hash"]
        unbound = select(m.WorkspaceBaselineManifest).where(m.WorkspaceBaselineManifest.baseline_id == baseline["id"])
        assert db.scalar(unbound) is None, "an unbound worker sees no manifest"
    with transaction(owner) as db:
        assert db.scalar(unbound) is not None


def test_corrupted_baseline_manifest_fails_generation_job_closed_under_rls(world):
    from uuid import uuid4

    h, owner, _people, _records, drafts = world
    here = next(iter(drafts))
    queued = h.command("coordinator", "job.create", {
        "workspace_id": drafts[here]["id"], "kind": "generation"}, revision=drafts[here]["revision"])["job"]

    with transaction(owner, write=True) as db:
        manifest = db.scalar(select(m.WorkspaceBaselineManifest).where(
            m.WorkspaceBaselineManifest.workspace_id == drafts[here]["id"]))
        assert manifest is not None
        db.add(m.WorkspaceBaselineDependency(
            department_id=manifest.department_id,
            manifest_id=manifest.id,
            source="derived",
            entity_kind="organisation",
            entity_id=str(uuid4()),
            entity_revision=1,
            row_hash="f" * 64,
            mode="derived",
            field_scope=None,
            history_id=None,
        ))
        db.flush()

    assert h.process_jobs()
    with transaction(owner) as db:
        failed = db.get(m.Job, queued["id"])
        assert failed.status == "failed"
        assert failed.error_code == "BASELINE_INVALID"
        assert failed.result is None


def test_a_withdrawn_record_of_the_department_stays_in_its_evidence(world):
    h, owner, people, _records, drafts = world
    draft = next(iter(drafts.values()))
    with transaction(owner, write=True) as db:
        link = db.scalar(select(m.Membership).where(m.Membership.person_id == people["local"]))
        link.withdrawn = True
        ident = link.id
    assert ident in ids(listed(h, "coordinator", draft)[0])


def test_every_kind_a_baseline_indexes_is_classified():
    """A kind without a class is not shown. Decide in baseline_manifest.py who may see a new one."""
    from apps.api.snapshots import SNAPSHOT_INPUT_BASELINE
    indexed = {kind for keys in SOURCE_KEYS.values() for kind in keys} | {"organisation"}
    # A folded family is captured under the key it is folded into.
    folded = {kind for kind in indexed if kind in SNAPSHOT_INPUT_BASELINE and SNAPSHOT_INPUT_BASELINE[kind].payload_key}
    assert baseline_manifest.DEPARTMENT_KINDS.keys() | baseline_manifest.OTHER_KINDS == indexed - folded
    assert all(hasattr(model, "department_id") for model in baseline_manifest.DEPARTMENT_KINDS.values())


def test_a_kind_that_is_not_classified_is_left_out(world, monkeypatch):
    h, _owner, _people, _records, drafts = world
    draft = next(iter(drafts.values()))
    before, _ = listed(h, "coordinator", draft)
    monkeypatch.setattr(baseline_manifest, "DEPARTMENT_KINDS", {
        kind: model for kind, model in baseline_manifest.DEPARTMENT_KINDS.items() if kind != "categories"})
    after, _ = listed(h, "coordinator", draft)
    assert after == [item for item in before if item["metadata"]["entity_kind"] != "categories"] != before
