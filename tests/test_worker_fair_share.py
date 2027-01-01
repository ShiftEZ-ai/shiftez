"""Deterministic tenant admission and weighted worker fairness tests."""
from datetime import UTC, date, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.api import models as m
from apps.api.db import bind_organisation, transaction
from apps.api.services.job_slots import DEFAULT_WORKER_FAIR_SHARE, fair_share_pick, heavy_job_counts, heavy_queue_allowed
from apps.api.services.job_slots import heavy_queue_admission
from apps.worker import main as worker
from packages.contracts.schemas import WorkerFairSharePolicy
from .clock_support import freeze_clock
from .test_organisation_isolation import runtime, tenants  # noqa: F401 (two organisations)


NOW = datetime(2026, 12, 29, 12, tzinfo=UTC)


def candidates(organisation_id, count, *, age=0):
    return [{'job_id': f'{organisation_id}-{index}', 'organisation_id': organisation_id,
             'created_at': NOW - timedelta(seconds=age) + timedelta(microseconds=index)} for index in range(count)]


def take(rows, policies=None, running=None, *, count):
    policies = policies or {}
    running = running or {}
    state = {}
    picked = []
    for _ in range(count):
        row = fair_share_pick(rows, policies, running, state, NOW)
        if row is None:
            break
        picked.append(row['job_id'])
        rows.remove(row)
    return picked


def test_unequal_workloads_alternate_organisations_before_draining_the_busy_queue():
    rows = candidates('busy', 8, age=60) + candidates('quiet', 2, age=1)

    assert take(rows, count=4) == ['busy-0', 'quiet-0', 'busy-1', 'quiet-1']


def test_weighted_policy_gives_a_tenant_two_turns_for_each_quiet_turn():
    rows = candidates('busy', 8) + candidates('quiet', 3)
    policies = {'busy': WorkerFairSharePolicy(weight=2), 'quiet': WorkerFairSharePolicy(weight=1)}

    assert take(rows, policies, count=6) == ['busy-0', 'quiet-0', 'busy-1', 'busy-2', 'quiet-1', 'busy-3']


def test_running_cap_refuses_a_noisy_tenant_but_keeps_other_work_admissible():
    rows = candidates('busy', 2) + candidates('quiet', 1)
    policies = {'busy': WorkerFairSharePolicy(heavy_running_cap=1), 'quiet': WorkerFairSharePolicy(heavy_running_cap=1)}

    assert fair_share_pick(rows, policies, {'busy': 1}, {}, NOW)['organisation_id'] == 'quiet'


def test_claim_falls_through_a_capped_priority_head_to_another_tenant():
    rows = [
        {'job_id': 'busy-0', 'organisation_id': 'busy', 'kind': 'generation',
         'recovery_priority': 1, 'queue_priority': 0, 'created_at': NOW},
        {'job_id': 'quiet-0', 'organisation_id': 'quiet', 'kind': 'generation',
         'recovery_priority': 1, 'queue_priority': 1, 'created_at': NOW + timedelta(seconds=1)},
    ]
    policies = {'busy': WorkerFairSharePolicy(heavy_running_cap=1), 'quiet': WorkerFairSharePolicy()}

    selected = worker._pick_claim_candidate(rows, policies, {'busy': 1}, {}, NOW)

    assert selected['job_id'] == 'quiet-0'


def test_claim_short_lane_is_visible_behind_a_capped_heavy_head():
    rows = [
        {'job_id': 'busy-heavy', 'organisation_id': 'busy', 'kind': 'generation',
         'recovery_priority': 1, 'queue_priority': 0, 'created_at': NOW},
        {'job_id': 'busy-short', 'organisation_id': 'busy', 'kind': 'validation',
         'recovery_priority': 1, 'queue_priority': 1, 'created_at': NOW + timedelta(seconds=1)},
    ]
    policies = {'busy': WorkerFairSharePolicy(heavy_running_cap=1)}

    selected = worker._pick_claim_candidate(rows, policies, {'busy': 1}, {}, NOW)

    assert selected['job_id'] == 'busy-short'


def test_policy_has_bounded_safe_defaults_and_rejects_invalid_caps():
    assert DEFAULT_WORKER_FAIR_SHARE.model_dump() == {'heavy_running_cap': 1, 'heavy_queued_cap': 20, 'weight': 1}
    with pytest.raises(ValueError):
        WorkerFairSharePolicy(heavy_running_cap=0)
    with pytest.raises(ValueError):
        WorkerFairSharePolicy(heavy_queued_cap=10_001)


def test_queue_cap_refuses_the_next_heavy_job_with_a_safe_default():
    assert heavy_queue_allowed({'queued': 19}, DEFAULT_WORKER_FAIR_SHARE)
    assert not heavy_queue_allowed({'queued': 20}, DEFAULT_WORKER_FAIR_SHARE)


def test_claim_fairness_persists_across_fresh_option_engines_for_two_organisations(tenants, monkeypatch):
    """A single slot freed every 10 s starts the newcomer within 40 s despite 20 older jobs."""
    h, owner, other, _sibling = tenants
    engine = getattr(h, 'worker_engine', owner)
    local_workspace = h.workspace('Fairness local workspace')
    start = m.now()
    clock = [start]
    freeze_clock(monkeypatch, lambda: clock[0])
    other_admin = other['identities']['b_admin']
    with transaction(owner, write=True) as db:
        other_workspace = m.Workspace(
            department_id=other['department_id'], name='Fairness other workspace',
            starts_on=date(2026, 12, 1), ends_on=date(2027, 1, 1),
            created_by=other_admin, last_edited_by=other_admin,
        )
        db.add(other_workspace)
        db.flush()
        jobs = [
            m.Job(department_id=h.seed['department_id'], workspace_id=local_workspace['id'],
                  requested_by=h.seed['identities']['coordinator'], kind='merge_preview',
                  input_fingerprint=f'{index:064d}', input_snapshot={}, created_at=start - timedelta(minutes=1))
            for index in range(20)
        ]
        jobs.append(m.Job(department_id=other['department_id'], workspace_id=other_workspace.id,
                          requested_by=other_admin, kind='merge_preview', input_fingerprint='2' * 64,
                          input_snapshot={}, created_at=start))
        db.add_all(jobs)
        db.flush()
        job_ids = [job.id for job in jobs]

    usage = h.get('auditor', '/api/operations')['metrics']['worker_fair_share']
    assert usage['queued'] == 20 and usage['running'] == 0
    assert usage['oldest_queued_age_seconds'] == 60
    with worker._CLAIM_FAIRNESS_LOCK:
        worker._HEAVY_FAIRNESS.pop(engine, None)
    try:
        if engine.dialect.name == 'postgresql':
            # One cold tenant per poll. A fresh option engine must reuse the first tenant's policy.
            settings = replace(h.settings, worker_batch_size=1)
            expected = {}
            for org in (h.seed['organisation_id'], other['organisation_id']):
                expected[org] = DEFAULT_WORKER_FAIR_SHARE
                limited = engine.execution_options(rota_write_settings=settings)
                assert worker._prepare_worker_policies(limited, {'merge_preview'}, ()) == expected
        claimed_organisations = []
        for _ in range(5):
            claim_engine = engine.execution_options(rota_defer_busy_writer=False)
            claim = worker.claim_pending(claim_engine, kinds={'merge_preview'})
            assert claim is not None
            claimed_organisations.append(claim['organisation_id'])
            with transaction(owner, write=True) as db:
                db.get(m.Job, claim['id']).status = 'succeeded'
            if claim['organisation_id'] == other['organisation_id']:
                break
            clock[0] += timedelta(seconds=10)

        assert clock[0] - start <= timedelta(seconds=40)
        assert set(claimed_organisations) == {h.seed['organisation_id'], other['organisation_id']}
    finally:
        with transaction(owner, write=True) as db:
            for job_id in job_ids:
                row = db.get(m.Job, job_id)
                if row is not None:
                    db.delete(row)
        with worker._CLAIM_FAIRNESS_LOCK:
            worker._HEAVY_FAIRNESS.pop(engine, None)


@pytest.mark.parametrize('quota', [1, 2])
def test_claim_distinguishes_terminal_quota_denial_from_live_cap_deferral(h, quota, monkeypatch):
    from .test_billing_plans import choose, save_plan

    first, second = h.workspace(), h.workspace()
    choose(h, save_plan(h, limits={'solver_jobs': quota}), trial=True)
    freeze_clock(monkeypatch, NOW)
    engine = h.app.state.engine.execution_options(rota_write_settings=replace(h.settings, worker_long_solve_slots=2))
    org = h.seed['organisation_id']
    # Ranking saw two slots, but the live organisation policy only permits one.
    policies = {org: WorkerFairSharePolicy(heavy_running_cap=2)}
    with transaction(engine, write=True) as db:
        common = dict(department_id=h.seed['department_id'], requested_by=h.seed['identities']['coordinator'],
                      kind='generation', input_snapshot={})
        queued = m.Job(**common, workspace_id=second['id'], input_fingerprint='b' * 64)
        db.add_all([m.Job(**common, workspace_id=first['id'], input_fingerprint='a' * 64,
                          status='running', started_at=m.now(), worker_id='synthetic-worker'), queued])
        db.flush()
        revision = queued.revision
        assert worker.claim_job(db, kinds={'generation'}, policies=policies) is None
        assert db.info['rota_organisation_id'] == org
        assert queued.started_at is None and queued.attempts == 0
        if quota == 1:
            assert (queued.status, queued.error_code) == ('failed', 'ENTITLEMENT_QUOTA_EXCEEDED')
            assert queued.completed_at is not None and queued.revision == revision + 1
            topic = worker.live.job_topic(queued.department_id, queued.id)
            assert db.info['_live_changes'] == [(topic, {'scope': 'jobs', 'id': queued.id})]
        else:
            # The queued job must not count against its own quota.
            assert (queued.status, queued.error_code, queued.completed_at) == ('queued', None, None)
            assert queued.revision == revision and not db.info.get('_live_changes')


def test_running_generation_sequence_consumes_the_heavy_running_cap(h):
    workspace = h.workspace('Running sequence cap')
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Job(department_id=h.seed['department_id'], workspace_id=workspace['id'],
                     requested_by=h.seed['identities']['coordinator'], kind='generation_sequence',
                     input_fingerprint='s' * 64, input_snapshot={}, status='running',
                     started_at=m.now(), worker_id='synthetic-worker'))
        db.flush()
        counts = heavy_job_counts(db, h.seed['organisation_id'])

    assert counts['running'] == 1


def test_database_queue_cap_reports_a_safe_actionable_refusal(h):
    workspace = h.workspace('Fair-share queue cap')
    with transaction(h.app.state.engine, write=True) as db:
        settings = db.scalar(select(m.OrganisationSettings).where(
            m.OrganisationSettings.organisation_id == h.seed['organisation_id']))
        values = dict(settings.values) if settings else {}
        values['worker_fair_share'] = {'heavy_queued_cap': 1, 'heavy_running_cap': 1, 'weight': 1}
        if settings is None:
            db.add(m.OrganisationSettings(organisation_id=h.seed['organisation_id'], values=values))
        else:
            settings.values = values
        db.add(m.Job(department_id=h.seed['department_id'], workspace_id=workspace['id'],
                     requested_by=h.seed['identities']['coordinator'], kind='generation',
                     input_fingerprint='a' * 64, input_snapshot={}, status='queued'))
        db.flush()
        admission = heavy_queue_admission(db, h.seed['department_id'])

    assert not admission['allowed']
    assert admission['queued'] == 1 and admission['queued_cap'] == 1


@pytest.mark.postgres
def test_concurrent_heavy_enqueue_allows_only_one_row_at_a_full_cap(pg):
    engine = pg.app.state.engine
    workspace = pg.workspace()
    with transaction(engine, write=True) as db:
        settings = db.scalar(select(m.OrganisationSettings).where(
            m.OrganisationSettings.organisation_id == pg.seed['organisation_id']))
        values = dict(settings.values) if settings else {}
        values['worker_fair_share'] = {'heavy_queued_cap': 1, 'heavy_running_cap': 1, 'weight': 1}
        if settings is None:
            db.add(m.OrganisationSettings(organisation_id=pg.seed['organisation_id'], values=values))
        else:
            settings.values = values

    def enqueue(index):
        with Session(engine) as db, db.begin():
            bind_organisation(db, pg.seed['organisation_id'])
            admission = heavy_queue_admission(db, pg.seed['department_id'])
            if not admission['allowed']:
                return False
            db.add(m.Job(department_id=pg.seed['department_id'], workspace_id=workspace['id'],
                         requested_by=pg.seed['identities']['coordinator'], kind='generation',
                         input_fingerprint=f'{index:064d}', input_snapshot={}, status='queued'))
            db.flush()
            return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(enqueue, range(2)))
    assert sorted(results) == [False, True]


@pytest.mark.postgres
def test_concurrent_claims_recheck_the_running_cap_after_locking_distinct_jobs(pg, monkeypatch, request):
    settings = replace(pg.settings, worker_long_solve_slots=2, db_pool_size=2, db_max_overflow=0)
    engine = worker.make_engine(pg.settings.database_url, settings=settings)
    request.addfinalizer(engine.dispose)
    workspace = pg.workspace()
    with transaction(engine, write=True) as db:
        for index in range(2):
            db.add(m.Job(department_id=pg.seed['department_id'], workspace_id=workspace['id'],
                         requested_by=pg.seed['identities']['coordinator'], kind='merge_preview',
                         input_fingerprint=f'{index:064d}', input_snapshot={}))

    # Both transactions have locked a different job and seen an empty running lane before either checks the cap.
    ready = Barrier(2)

    def bind_after_both_selected(db, organisation_id):
        ready.wait(timeout=10)
        bind_organisation(db, organisation_id)

    monkeypatch.setattr(worker, 'bind_organisation', bind_after_both_selected)

    # Leave just one connection available for discovery and the tenant-bound policy read.
    with engine.connect():
        policies = worker._prepare_worker_policies(engine, {'merge_preview'}, ())
    assert policies == {pg.seed['organisation_id']: DEFAULT_WORKER_FAIR_SHARE}
    both_connected = Barrier(2)

    def claim():
        with Session(engine) as db, db.begin():
            db.connection()
            both_connected.wait(timeout=10)
            return worker.claim_job(db, kinds={'merge_preview'}, policies=policies)

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(claim) for _ in range(2)]
        assert sum(attempt.result() is not None for attempt in attempts) == 1
    usage = pg.get('auditor', '/api/operations')['metrics']['worker_fair_share']
    assert usage.pop('oldest_queued_age_seconds') >= 0
    assert usage == {'running': 1, 'queued': 1, 'running_cap': 1, 'queued_cap': 20, 'weight': 1}
