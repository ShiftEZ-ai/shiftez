"""Large request/job graphs have explicit lifetimes; response reclamation is optional."""
import asyncio
from dataclasses import replace
import json
from threading import Event
from types import SimpleNamespace

from anyio.to_thread import current_default_thread_limiter
import pytest

from apps.api import memory, snapshots
from apps.api.db import transaction
from apps.api.settings import Settings
from apps import process_memory


def test_transaction_releases_snapshot_and_projection_buffers(h):
    with transaction(h.app.state.engine) as db:
        db.info.update(write_domain_snapshots={'pickle': b'large snapshot'},
                       read_projection_inputs={'projection': object()})
    assert db.info == {}
    with pytest.raises(RuntimeError):
        with transaction(h.app.state.engine) as failed:
            failed.info['write_domain_snapshots'] = {'pickle': b'large snapshot'}
            raise RuntimeError('Synthetic failure')
    assert failed.info == {}


def test_snapshot_cache_discards_superseded_write_epochs(monkeypatch):
    writer = {'snapshot_epoch': 1}
    db = SimpleNamespace(info={}, flush=lambda: None,
                         connection=lambda: SimpleNamespace(info={'rota_write': writer}))
    monkeypatch.setattr(snapshots, 'record', lambda *_args, **_kw: {'id': 'workspace'})
    monkeypatch.setattr(snapshots, '_domain_snapshot', lambda *_args, **_kw: {'epoch': writer['snapshot_epoch']})
    for epoch in range(1, 5):
        writer['snapshot_epoch'] = epoch
        assert snapshots.domain_snapshot(db, object()) == {'epoch': epoch}
        assert len(db.info['write_domain_snapshots']) == 1
        assert snapshots.domain_snapshot(db, object()) == {'epoch': epoch}


@pytest.mark.parametrize('threshold,rss,reclaims', [(0, 2048, False), (512, 256, False), (512, 1024, True)])
def test_reclaims_only_after_complete_response_above_configured_threshold(monkeypatch, threshold, rss, reclaims):
    steps = []
    async def app(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'complete'})
        steps.append('dependency_cleanup')
    async def send(message):
        steps.append(message['type'])
    observed_rss = 1024
    monkeypatch.setattr(memory, 'resident_bytes', lambda: observed_rss * 1024 * 1024)
    def reclaim():
        steps.append('reclaim')
        return True
    monkeypatch.setattr(memory, 'release_memory', reclaim)
    middleware = memory.MemoryReclamationMiddleware(app, threshold)
    scope = {'type': 'http', 'path': '/api/workspaces'}
    response_steps = ['http.response.start', 'http.response.body', 'dependency_cleanup']
    asyncio.run(middleware(scope, None, send))
    assert steps == response_steps

    observed_rss += rss
    asyncio.run(middleware(scope, None, send))
    assert steps == response_steps * 2 + (['reclaim'] if reclaims else [])


def test_a_large_steady_process_reclaims_on_growth_not_after_every_response(monkeypatch):
    """A full collection holds the GIL; at a ~1 GiB working set it ran after every response (SW3 worker kills)."""
    rss, reclaims = [1024], []
    async def app(scope, receive, send):
        pass
    def reclaim():
        reclaims.append(rss[0])
        if rss[0] == 1700:
            rss[0] = 0  # The reading just after the second reclaim is unavailable.
        return True
    monkeypatch.setattr(memory, 'resident_bytes', lambda: rss[0] * 1024 * 1024)
    monkeypatch.setattr(memory, 'release_memory', reclaim)
    middleware = memory.MemoryReclamationMiddleware(app, 512)
    for value in (0, 1024, 1024, 1100, 0, 1500, 1536, 1100, 1500, 1700, 1750, 1800):
        rss[0] = value
        asyncio.run(middleware({'type': 'http', 'path': '/api/home'}, None, None))
    # Growth first reaches the threshold at 1536, then the floor falls to 1100. The unavailable
    # read after reclaiming at 1700 lets the next valid reading establish a new floor.
    assert reclaims == [1536, 1700]


@pytest.mark.parametrize('interrupt', [None, 'cancel_first', 'cancel_waiter', 'failure'])
def test_responses_share_only_one_queued_reclaim(monkeypatch, interrupt):
    statuses, submissions, reclaims, probes = [], [], [], []
    sent = asyncio.Event()
    pool = memory.run_in_threadpool

    async def app(scope, receive, send):
        await send({'type': 'http.response.start', 'status': scope['status']})
        await send({'type': 'http.response.body', 'body': b''})

    async def send(message):
        if message['type'] == 'http.response.start':
            statuses.append(message['status'])
        elif len(statuses) == 12:
            sent.set()

    async def submit(*args):
        submissions.append(len(statuses))
        return await pool(*args)

    def reclaim():
        reclaims.append(len(statuses))
        if interrupt == 'failure' and len(reclaims) == 1:
            raise RuntimeError('Synthetic failure')
        return True

    monkeypatch.setattr(memory, 'memory_probe', probes.append)
    monkeypatch.setattr(memory, 'resident_bytes', lambda: 3 << 20)
    monkeypatch.setattr(memory, 'run_in_threadpool', submit)
    monkeypatch.setattr(memory, 'release_memory', reclaim)
    middleware = memory.MemoryReclamationMiddleware(app, 2)
    middleware.floor = 1 << 20

    async def burst():
        limiter = current_default_thread_limiter()
        limiter.total_tokens = 1
        async with limiter:
            tasks = [asyncio.create_task(middleware(
                {'type': 'http', 'path': '/api/home', 'status': status}, None, send,
            )) for status in [200] + [304] * 11]
            await asyncio.wait_for(sent.wait(), 5)
            assert all(not task.done() for task in tasks)
            if interrupt in ('cancel_first', 'cancel_waiter'):
                cancelled = tasks.pop(0 if interrupt == 'cancel_first' else 1)
                cancelled.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await cancelled
        if interrupt == 'failure':
            with pytest.raises(RuntimeError, match='Synthetic failure'):
                await tasks.pop(0)
        await asyncio.wait_for(asyncio.gather(*tasks), 5)

    asyncio.run(burst())
    assert statuses == [200] + [304] * 11
    assert submissions == ([1, 12] if interrupt in ('cancel_first', 'failure') else [1])
    assert reclaims == ([12, 12] if interrupt == 'failure' else [12])
    assert probes == ['after_response'] * 12 + ['after_reclaim']
    assert middleware.floor == 3 << 20


@pytest.mark.parametrize('unlock_after_first_miss', [True, False])
def test_late_responses_can_still_reclaim_when_a_collection_is_trimming(monkeypatch, unlock_after_first_miss):
    graphs, attempts, probes = [], [], []
    trimming, finish, released = asyncio.Event(), Event(), Event()

    async def app(scope, receive, send):
        if scope['late']:
            graphs.append(object())

    async def scenario():
        loop = asyncio.get_running_loop()
        current_default_thread_limiter().total_tokens = 2

        def collect():
            graphs.clear()
            if len(attempts) == 1:
                # The first pass has collected but still owns the real process lock.
                loop.call_soon_threadsafe(trimming.set)
                assert finish.wait(5)

        def reclaim():
            attempts.append(len(graphs))
            attempt = len(attempts)
            result = process_memory.release_memory()
            if attempt == 1:
                released.set()
            elif attempt == 2 and unlock_after_first_miss:
                finish.set()
                assert released.wait(5)
            return result

        monkeypatch.setattr(process_memory, 'gc', SimpleNamespace(collect=collect))
        monkeypatch.setattr(memory, 'memory_probe', probes.append)
        monkeypatch.setattr(memory, 'resident_bytes', lambda: (2 + len(graphs)) << 20)
        monkeypatch.setattr(memory, 'release_memory', reclaim)
        middleware = memory.MemoryReclamationMiddleware(app, 1)
        middleware.floor = 1 << 20

        def request(late=False):
            return middleware({'type': 'http', 'path': '/api/home', 'late': late}, None, None)

        first = asyncio.create_task(request())
        try:
            await asyncio.wait_for(trimming.wait(), 5)
            await asyncio.wait_for(asyncio.gather(request(True), request(True)), 5)
        finally:
            finish.set()
            await first

        assert attempts == [0, 2, 2]
        if unlock_after_first_miss:
            assert not graphs
            assert middleware.floor == 2 << 20
        else:
            # Even the older pass returning last must not hide the missed growth.
            assert len(graphs) == 2
            assert middleware.floor == 1 << 20
            await request()
            assert attempts == [0, 2, 2, 2]
            assert not graphs
            assert middleware.floor == 2 << 20
        assert probes.count('after_reclaim') == 2

    asyncio.run(scenario())


def test_debug_probe_is_opt_in_and_contains_only_memory_and_job_identity(tmp_path, monkeypatch):
    path = tmp_path / 'memory.jsonl'
    monkeypatch.delenv('ROTA_MEMORY_PROBE_FILE', raising=False)
    process_memory.memory_probe('after_job', {'id': 'job', 'input': {'private': 'not logged'}})
    assert not path.exists()
    monkeypatch.setenv('ROTA_MEMORY_PROBE_FILE', str(path))
    process_memory.memory_probe('after_job', {'id': 'job', 'input': {'private': 'not logged'}})
    assert set(json.loads(path.read_text())) == {'stage', 'pid', 'rss_bytes', 'job_id'}


def test_reclamation_threshold_is_environment_backed_and_can_be_disabled(monkeypatch):
    monkeypatch.setenv('ROTA_MEMORY_RECLAIM_THRESHOLD_MB', '768')
    assert Settings.from_env().memory_reclaim_threshold_mb == 768
    replace(Settings(environment='test'), memory_reclaim_threshold_mb=0).check()
    with pytest.raises(RuntimeError, match='ROTA_MEMORY_RECLAIM_THRESHOLD_MB'):
        replace(Settings(environment='test'), memory_reclaim_threshold_mb=-1).check()


def test_completed_solver_callback_cycles_are_released():
    import weakref
    class SolverGraph:
        pass
    graph = SolverGraph()
    graph.callback = lambda held=graph: held
    reference = weakref.ref(graph)
    del graph
    process_memory.release_memory()
    assert reference() is None


@pytest.mark.parametrize('fails', [False, True])
def test_worker_releases_completed_resume_graph_on_success_or_failure(h, monkeypatch, fails):
    import weakref
    from apps.worker import main as worker
    workspace = h.workspace()
    job = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                    revision=workspace['revision'])['job']
    references, reclaimed = [], []
    original_claim, original_release = worker.claim_job, worker._release_job_memory
    class ResumeGraph:
        pass
    def claim(*args, **kwargs):
        value = original_claim(*args, **kwargs)
        if value:
            graph = ResumeGraph()
            graph.callback = lambda held=graph: held
            value['resume_state'] = {'model': graph}
            references.append(weakref.ref(graph))
        return value
    def release(value):
        original_release(value)
        assert references and references[0]() is None
        reclaimed.append(value)
    def solve(*args, **kwargs):
        if fails:
            raise RuntimeError('Synthetic solver failure')
        return {'status': 'candidate_feasible', 'additions': [], 'removals': []}
    monkeypatch.setattr(worker, 'claim_job', claim)
    monkeypatch.setattr(worker, '_release_job_memory', release)
    assert worker.process_one(h.app.state.engine, scheduler=solve)
    assert reclaimed == [{'id': job['id']}]
