"""Readiness query budget, snapshot reuse and isolation across requests."""
from datetime import UTC, date, datetime, timedelta
from unittest.mock import Mock

import pytest

from apps.api import models as m
from apps.api.auth import Actor, PASSWORDS
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import planning, planning_context
from packages.contracts import schemas as s
from packages.domain.input_manifest import manifest
from .clock_support import freeze_clock
from .conftest import TEST_PASSWORD
from .test_organisation_isolation import OTHER, second_organisation
from .test_perf_audit_fairness_catalogue_leave_sql import capture_selects
from .test_schedule_score import data, shift


def test_readiness_reuses_one_snapshot_and_detaches_responses(monkeypatch):
    """Exercise the real readiness evaluator with an in-memory snapshot and fixed query results."""
    now = datetime(2026, 10, 5, 21, 59, tzinfo=UTC)
    freeze_clock(monkeypatch, now)
    actor = Actor('planner', 'd', 'org', 'Planner', frozenset({'coordinator'}), None, 'session')
    ws = m.Workspace(id='w', department_id='d', revision=1, content_revision=1, status='draft',
                     starts_on=date(2026, 10, 1), ends_on=date(2026, 11, 1), validation=None)
    db = Mock(info={}, new=set(), dirty=set(), deleted=set())
    db.get.return_value = ws
    db.scalar.return_value = 1
    db.bind = db.get_bind.return_value
    db.bind.info = {}
    db.bind.engine._proxied = None
    db.bind.dialect.name = 'sqlite'
    db.in_nested_transaction.return_value = False
    db.scalars.return_value = [{'timezone': 'Europe/Berlin', 'anchor': '2026-10-05',
                                'days': [{'weekday': 1, 'start_time': '00:01', 'end_time': '00:02'}]}]
    row = dict(shift_count=1, people_count=4, validation_stamp=None, validation_is_null=True,
               baseline_id=None, baseline_hash=None, has_blockers=True, timezone='Europe/Berlin')
    db.execute.return_value.mappings.return_value.one.return_value = row
    value = s.PlanningContextInput(expected_fingerprint='a' * 64)

    def snapshot(*args, include_manifest_sources):
        assert include_manifest_sources is False
        duty = dict(shift('s1', 5, ['a']), locked=False)
        return dict(data([duty]), department={}, policies=[], fingerprint=value.expected_fingerprint,
                    availability=[dict(id='leave', person_id='a', start=duty['start'], end=duty['end'])])

    load = Mock(side_effect=snapshot)
    monkeypatch.setattr(planning_context, 'domain_snapshot', load)

    def read():
        return planning_context.readiness(db, actor, ws.id, value)

    cold = read()
    assert cold['groups'][0]['code'] == 'UNAVAILABLE'
    warm = read()
    assert warm == cold
    cold['groups'].clear()
    warm['groups'][0]['sample_person_ids'].clear()
    assert read()['groups'][0]['sample_person_ids'] == ['a']
    assert load.call_count == 1

    freeze_clock(monkeypatch, now + timedelta(minutes=1))
    assert read()['groups'] and load.call_count == 2
    # The recurring blocker expires at 00:02 local, without a revision or another date change.
    freeze_clock(monkeypatch, now + timedelta(minutes=3))
    assert read()['groups'] and load.call_count == 3
    db.bind.info['rota_write'] = True
    assert read()['groups'] and load.call_count == 4
    db.bind.info.clear()
    db.info['_snapshot_input_revisions'] = {'general': {'org'}}
    assert read()['groups'] and load.call_count == 5


def test_scoped_readiness_and_evidence_match_full_manifest(monkeypatch):
    from .test_validation_score_wave2_equivalence import _rich_department

    freeze_clock(monkeypatch, datetime(2026, 10, 1, tzinfo=UTC))
    draft = _rich_department(n_people=4, n_days=3, shifts_per_day=1)
    full = draft['input_manifest']
    assert full['sources']
    ws = m.Workspace(**draft['workspace'])
    ws.starts_on = date.fromisoformat(ws.starts_on)
    ws.ends_on = date.fromisoformat(ws.ends_on)
    actor = Actor('planner', ws.department_id, draft['organisation']['id'], 'Planner',
                  frozenset({'coordinator'}), None, 'session')
    # Force both passes through the evaluator, even with an unchanged fingerprint.
    db = Mock(info={}, dirty={ws}, deleted=set())
    db.get.return_value = ws
    db.scalar.return_value = len(draft['people'])
    staff = next(iter(draft['people']))
    db.execute.return_value = [(staff, 'staff', ws.starts_on, None)]
    ws.validation = planning.revalidate(
        db, ws, acquired_data=draft, store=False, include_internal=True)
    check = planning_context.normalized_check(ws.validation)
    observations = planning_context.requirement_references(check['findings'], set())[1]
    observation = next(o for o in observations if o['code'] == 'UNAVAILABLE')
    role = {'field': 'roles', 'op': 'any', 'values': ['staff']}
    value = s.RequirementEvidenceInput(
        expected_fingerprint=full['token'], session_ids=[observation['shift_id']],
        limit=2, generation_scope={'conditions': {'conditions': [role]}})

    def snapshot(*args, include_manifest_sources):
        assert include_manifest_sources is False
        lean = manifest(draft, include_sources=include_manifest_sources)
        assert lean == {**full, 'sources': {}}
        return {**draft, 'input_manifest': lean, 'fingerprint': lean['token']}

    def evidence(**changes):
        return planning_context.evidence(
            db, actor, ws.id, observation['id'], value.model_copy(update=changes))

    def read():
        ready = planning_context.readiness(db, actor, ws.id, value)
        return ready, [evidence(offset=0), evidence(offset=value.limit)]

    monkeypatch.setattr(planning_context, 'domain_snapshot',
                        lambda *args, **kwargs: dict(draft))
    expected = read()
    monkeypatch.setattr(planning_context, 'domain_snapshot', snapshot)
    ready, pages = read()
    assert (ready, pages) == expected
    assert ready['checked'] and ready['shortfalls']
    assert ready['session_ids'] == value.session_ids and ready['sessions'] == 1
    assert ready['generation_scope'] == value.generation_scope.model_dump(mode='json')
    assert ready['groups'][0]['code'] == 'UNAVAILABLE'
    assert [page['has_more'] for page in pages] == [True, False]
    for page in pages:
        assert page['observation'] == observation
        assert page['fingerprint'] == ready['fingerprint'] == full['token']
        assert page['context_fingerprint'] == ready['context_fingerprint']
    candidates = [row for page in pages for row in page['candidates']]
    assert [row['person_id'] for row in candidates] == sorted(draft['people'])
    assert {'UNAVAILABLE', 'OUTSIDE_GENERATION_POPULATION'} <= {
        reason['code'] for row in candidates for reason in row['exclusions']}

    with pytest.raises(Problem) as stale:
        evidence(expected_fingerprint='0' * 64)
    assert (stale.value.status, stale.value.code) == (409, 'STALE_INPUTS')
    others = [sid for sid in draft['focus_ids'] if sid not in value.session_ids]
    with pytest.raises(Problem) as outside:
        evidence(session_ids=others)
    assert (outside.value.status, outside.value.code) == (422, 'INVALID_SCOPE')


def _readiness_post(h, ws, payload=None):
    fp = h.detail(ws)["current_fingerprint"]
    resp = h.client("coordinator").post(
        f"/api/workspaces/{ws['id']}/readiness",
        json={"expected_fingerprint": fp, **(payload or {})},
    )
    assert resp.status_code == 200, resp.text
    return resp.json(), fp


def test_readiness_cache_sql_budget_parity_invalidation_and_isolation(h):
    with transaction(h.app.state.engine, write=True) as db:
        h.seed["identities"].update(second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))["identities"])

    p0, p1 = h.seed["people"][:2]
    ws = h.workspace("Readiness perf rota")
    ws = h.shift(ws, start="2026-10-05T08:00:00+02:00", end="2026-10-05T12:00:00+02:00", people=[p0])["workspace"]
    coord = h.client("coordinator")

    path = f"/api/workspaces/{ws['id']}/readiness"
    fp = h.detail(ws)["current_fingerprint"]
    with capture_selects(h.app.state.engine) as cold_sql:
        cold_resp = coord.post(path, json={"expected_fingerprint": fp})
    assert cold_resp.status_code == 200, cold_resp.text
    cold = cold_resp.json()
    assert cold["sessions"] == 1
    with capture_selects(h.app.state.engine) as warm_sql:
        warm_resp = coord.post(path, json={"expected_fingerprint": fp})
    assert warm_resp.status_code == 200, warm_resp.text
    assert warm_resp.json() == cold
    assert len(warm_sql) <= 6 < len(cold_sql), (len(warm_sql), len(cold_sql))

    stale_resp = coord.post(path, json={"expected_fingerprint": "0" * 64})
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
    changed = coord.post(path, json={"expected_fingerprint": fp})
    assert changed.status_code == 409 and changed.json()["error"]["code"] == "STALE_INPUTS"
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
    one, _ = _readiness_post(h, ws_edited, {"session_ids": after_shift["session_ids"][:1]})
    assert one["sessions"] == 1 and one["session_ids"] == after_shift["session_ids"][:1]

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
    path = f"/api/workspaces/{ws['id']}/readiness"
    with capture_selects(h.app.state.engine) as warm_sql:
        warm_resp = coord.post(path, json={"expected_fingerprint": fp, **role_scope})
    assert warm_resp.status_code == 200, warm_resp.text
    assert warm_resp.json() == cold
    assert len(warm_sql) <= 6

    # Disabling the only staff-linked identity must invalidate the cached role-scoped readiness immediately.
    staff_id = h.seed["identities"]["staff"]
    disabled = h.command("admin", "identity.disable", {"reason": "Synthetic sign-in disable"}, staff_id, 1)
    after_disable = coord.post(path, json={"expected_fingerprint": fp, **role_scope})
    assert after_disable.status_code == 422, after_disable.text
    assert after_disable.json()["error"]["code"] == "INVALID_SCOPE"

    # Re-enabling the identity restores the role population and returns 200 again.
    h.command("admin", "identity.enable", {"reason": "Synthetic sign-in restore"},
              staff_id, disabled["record"]["revision"])
    after_enable, _ = _readiness_post(h, ws, role_scope)
    assert after_enable["sessions"] == 1

    # A dated grant can change the requested population without a change to the rota.
    grant = h.command("admin", "role.grant", {"identity_id": staff_id, "role": "credentialer",
                      "starts_on": "2026-10-01", "reason": "Synthetic credential grant"})["record"]
    role_scope["generation_scope"]["conditions"]["conditions"][0]["values"] = [grant["role"]]
    granted, fp_granted = _readiness_post(h, ws, role_scope)
    assert granted["sessions"] == 1
    h.command("admin", "role.revoke", {"reason": "Synthetic revocation"}, grant["id"], grant["revision"])
    revoked = coord.post(path, json={"expected_fingerprint": fp_granted, **role_scope})
    assert revoked.status_code == 422 and revoked.json()["error"]["code"] == "INVALID_SCOPE"
