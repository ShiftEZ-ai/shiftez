"""Queued and running pages are revalidated separately when a planner looks for a live check."""
from datetime import timedelta

import pytest
from sqlalchemy import event, insert

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import job_reads
from tests.clock_support import freeze_clock


def add_jobs(h, draft, count=1, *, kind='validation', **values):
    jobs = [dict(id=m.uid(), department_id=h.seed['department_id'], workspace_id=draft['id'],
                 requested_by=h.seed['identities']['coordinator'], input_fingerprint='sample',
                 input_snapshot={}, kind=kind, **values) for _ in range(count)]
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(insert(m.Job), jobs)
    return [job['id'] for job in jobs]


def revalidate(client, path, old, status):
    response = client.get(path, headers={'If-None-Match': old.headers['etag']})
    assert response.status_code == status
    fresh = client.get(path)
    assert fresh.status_code == 200 and fresh.headers['etag'] == response.headers['etag']
    if status == 304:
        assert not response.content and fresh.json() == old.json()
    else:
        assert response.headers['etag'] != old.headers['etag'] and fresh.json() == response.json()
    return fresh


@pytest.mark.parametrize('status', ['queued', 'running'])
def test_discovery_work_excludes_other_workspace_history(h, status, monkeypatch):
    freeze_clock(monkeypatch)
    draft, other = h.workspace(), h.workspace('Other')
    client = h.client('coordinator')
    path = f"/api/jobs?workspace_id={draft['id']}&status={status}"
    add_jobs(h, draft, status=status)
    first = client.get(path)
    assert len(first.json()['jobs']) == 1
    add_jobs(h, other, 2000, status='succeeded')
    engine = h.app.state.engine
    with transaction(engine) as db:
        assert job_reads.job_stamp(db, department_id=m.uid(), workspace_id=draft['id'])[0] == 0
    with engine.begin() as conn:
        conn.exec_driver_sql('ANALYZE jobs')

    # Count SQLite VM instructions for the aggregate, including the joined page on a conditional read.
    work, stamp = [], job_reads.job_stamp

    def measured(db, **kwargs):
        assert kwargs['department_id'] == h.seed['department_id']
        raw = db.connection().connection.driver_connection
        steps = []
        raw.set_progress_handler(lambda: steps.append(1), 10)
        try:
            return stamp(db, **kwargs)
        finally:
            raw.set_progress_handler(None, 0)
            work.append(len(steps) * 10)

    monkeypatch.setattr(job_reads, 'job_stamp', measured)
    conditional = client.get(path, headers={'If-None-Match': first.headers['etag']})
    fresh = client.get(path)
    # Under 350 instructions per read with the workspace index, over 48,000 with department totals.
    assert len(work) == 2 and all(0 < count < 2000 for count in work), work
    assert conditional.status_code == 304 and conditional.headers['etag'] == first.headers['etag']
    assert fresh.headers['etag'] == first.headers['etag'] and fresh.json() == first.json()


def test_expiry_beyond_a_tied_page_changes_has_more_even_when_the_page_is_identical(h, monkeypatch):
    draft = h.workspace()
    client = h.client('coordinator')
    path = f"/api/jobs?workspace_id={draft['id']}&status=queued&limit=100"
    empty = client.get(path)
    assert empty.json()['jobs'] == []
    now = m.now()
    freeze_clock(monkeypatch, lambda: now)
    oldest, = add_jobs(h, draft, created_at=now - timedelta(seconds=h.settings.worker_heartbeat_max_age_seconds - 1))
    tied = add_jobs(h, draft, 100, created_at=now)
    first = revalidate(client, path, empty, 200)
    assert [job['id'] for job in first.json()['jobs']] == tied[::-1]
    assert first.json()['has_more']
    tail = path + '&offset=100'
    last = client.get(tail)
    assert [job['id'] for job in last.json()['jobs']] == [oldest]
    # A slow conditional read crossing the expiry boundary must use one instant for stamp and page.
    stamp = job_reads.job_stamp

    def delayed(*args, **kwargs):
        nonlocal now
        now += timedelta(seconds=1)
        return stamp(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(job_reads, 'job_stamp', delayed)
        assert client.get(path, headers={'If-None-Match': first.headers['etag']}).status_code == 304
    changed = revalidate(client, path, first, 200)
    assert changed.json()['jobs'] == first.json()['jobs'] and not changed.json()['has_more']
    empty_tail = revalidate(client, tail, last, 200)
    assert empty_tail.json()['jobs'] == []
    revalidate(client, tail, empty_tail, 304)


def test_claim_moves_a_generation_between_live_pages(h):
    draft = h.workspace()
    job_id, = add_jobs(h, draft, kind='generation', status='queued')
    client = h.client('coordinator')
    path = f"/api/jobs?workspace_id={draft['id']}&status="
    queued, running = (client.get(path + status) for status in ('queued', 'running'))
    assert [job['id'] for job in queued.json()['jobs']] == [job_id] and running.json()['jobs'] == []
    with transaction(h.app.state.engine, write=True) as db:
        job = db.get(m.Job, job_id)
        job.status, job.attempts, job.revision = 'running', 1, job.revision + 1
    assert revalidate(client, path + 'queued', queued, 200).json()['jobs'] == []
    current = revalidate(client, path + 'running', running, 200)
    run, = current.json()['jobs']
    assert (run['id'], run['status'], run['currency']) == (job_id, 'running', 'unknown')
    revalidate(client, path + 'running', current, 304)


def test_linked_draft_and_undo_are_still_checked_before_reuse(h):
    earlier = h.workspace()
    draft = h.command('coordinator', 'workspace.create', {'name': 'Linked', 'starts_on': earlier['ends_on'],
        'ends_on': '2026-10-18', 'context_draft_id': earlier['id']})['workspace']
    path = f"/api/jobs?workspace_id={draft['id']}&status=running&undo_revision={draft['revision']}"
    client = h.client('coordinator')
    first = client.get(path)
    assert first.json()['workspace']['id'] == draft['id']
    add_jobs(h, earlier, status='running')
    revalidate(client, path, first, 304)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, earlier['id']).content_revision += 1
    revalidate(client, path, first, 200)
    assert h.client('approver').get(path, headers={'If-None-Match': first.headers['etag']}).status_code == 403


def test_private_workspace_access_precedes_revalidation(h):
    draft = h.command('coordinator', 'workspace.create', {'name': 'Private', 'starts_on': '2026-10-04',
        'ends_on': '2026-10-11', 'visibility': 'private', 'purpose': 'sandbox'})['workspace']
    path = f"/api/jobs?workspace_id={draft['id']}&status=queued"
    owner = h.client('coordinator').get(path)
    assert owner.status_code == 200
    assert h.client('approver').get(path, headers={'If-None-Match': owner.headers['etag']}).status_code == 404


def test_dropped_connection_cannot_confirm_a_cached_page(h):
    path = f"/api/jobs?workspace_id={h.workspace()['id']}&status=running"
    client = h.client('coordinator')
    first = client.get(path)
    engine = h.app.state.engine

    def drop(conn, cursor, sql, *_):
        if 'sum(jobs.revision)' in sql:
            conn.connection.driver_connection.close()

    event.listen(engine, 'before_cursor_execute', drop)
    try:
        failed = client.get(path, headers={'If-None-Match': first.headers['etag']})
        assert failed.status_code == 500 and failed.json()['error']['code'] == 'INTERNAL_ERROR'
        assert 'etag' not in failed.headers
    finally:
        event.remove(engine, 'before_cursor_execute', drop)
    revalidate(client, path, first, 304)
