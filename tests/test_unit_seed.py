"""The module-scoped scenario pools give each test the state it would have with an app and a database of its own."""
import pytest

from tests.unit_seed import SqliteScenarioPool, case_seed, restore_scenario  # noqa: F401


@pytest.fixture
def pool(tmp_path, database_template):
    template_path, seed = database_template
    pool = SqliteScenarioPool(tmp_path, template_path, seed, base_setup=lambda h: h.client('admin'))
    try:
        yield pool
    finally:
        pool.close()


def add_calendar(h, name):
    """One configuration write, so every caller reaches the same catalogue revision."""
    h.configure('operating_calendars', {'name': name, 'starts_on': '2020-01-01',
                                        'definition': {'timezone': 'Etc/GMT-2', 'week': []}})


def calendars(h):
    """The names `add_calendar` gave, not the demo seed's own calendars."""
    names = (row['name'] for row in h.get('admin', '/api/catalogues')['operating_calendars'])
    return [name for name in names if name.startswith('Pool test')]


def test_xdist_workers_publish_one_complete_template_and_take_private_copies(tmp_path, monkeypatch):
    import errno
    import os
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from tests import conftest

    if os.name != "posix":
        # Non-POSIX workers use the serial path without an advisory file lock.
        return
    monkeypatch.setenv("ROTA_ALLOW_DISPOSABLE_TEST_DB", "yes")
    monkeypatch.delenv("ROTA_SQLITE_SYNCHRONOUS", raising=False)
    builds = []

    def build(path):
        builds.append(path)
        assert os.environ["ROTA_SQLITE_SYNCHRONOUS"] == "OFF"
        path.write_bytes(b"partial")
        if len(builds) == 1:
            raise OSError(errno.ENOSPC, "disk full")
        path.write_bytes(b"complete")
        return {"people": ["first"]}

    monkeypatch.setattr(conftest, "_build_template", build)

    def load(worker):
        folder = tmp_path / worker
        folder.mkdir()
        return conftest._worker_template(tmp_path, folder / "base.db")

    with pytest.raises(OSError, match="disk full"):
        load("interrupted")
    assert not (tmp_path / "migrated-seed").exists()
    assert "ROTA_SQLITE_SYNCHRONOUS" not in os.environ

    ready = Barrier(2)

    def race(worker):
        ready.wait()
        return load(worker)

    with ThreadPoolExecutor(2) as pool:
        (first, seed), (second, other) = pool.map(race, ["gw0", "gw1"])
    assert len(builds) == 2
    first.write_bytes(b"changed")
    seed["people"].clear()
    assert second.read_bytes() == b"complete"
    assert other == {"people": ["first"]}
    third, fresh = load("replacement")
    assert third.read_bytes() == b"complete" and fresh == other
    assert len(builds) == 2 and "ROTA_SQLITE_SYNCHRONOUS" not in os.environ


def test_a_rewound_database_is_never_answered_from_what_the_previous_test_read(pool):
    # The catalogue cache holds each list's last read. Here the next test's first read is at that same revision.
    for name in ('Pool test first', 'Pool test second'):
        h = pool.prepare_test()
        add_calendar(h, name)
        assert calendars(h) == [name]


def test_a_restored_scenario_is_never_answered_from_what_the_previous_test_read(pool):
    for name in ('Pool test first', 'Pool test second'):  # the scenario is built, then restored
        h = pool.prepare_test()
        add_calendar(h, name)
        assert calendars(h) == [name]
        h = pool.prepare_test()
        restore_scenario(h, 'scenario', lambda built: add_calendar(built, 'Pool test scenario'))
        assert calendars(h) == ['Pool test scenario']


def test_each_test_has_its_own_engine(pool):
    # Process-local caches elsewhere are keyed by engine, so a new one leaves them behind too.
    first = pool.prepare_test().app.state.engine
    assert pool.prepare_test().app.state.engine is not first


def test_replacing_app_drops_stale_cached_clients(pool):
    from dataclasses import replace
    from apps.api.main import create_app

    h = pool.prepare_test()
    before = h.client('admin')
    h.app.state.engine.dispose()
    h.settings = replace(h.settings, generation_engine='cp_sat')
    h.app = create_app(h.settings)
    after = h.client('admin')
    assert after is not before and after.app is h.app


def test_frozen_future_clock_refreshes_expired_pooled_sessions(pool, monkeypatch):
    from contextlib import contextmanager
    from datetime import datetime, timezone
    from apps.api import models as m
    from tests.clock_support import freeze_clock

    future = datetime(2026, 10, 15, tzinfo=timezone.utc)
    h = pool.prepare_test()
    freeze_clock(monkeypatch, future)
    me = h.get('admin', '/api/me')
    assert me['identity_id'] == h.seed['identities']['admin'] and 'admin' in me['roles']

    @contextmanager
    def _pin():
        previous = m.clock_now
        m.clock_now = lambda: future
        try:
            yield
        finally:
            m.clock_now = previous

    h2 = pool.prepare_test()
    assert restore_scenario(h2, 'future-clock', lambda target: target.get('admin', '/api/me')['identity_id'],
                            clock_context=_pin) == h2.seed['identities']['admin']
    freeze_clock(monkeypatch, future)
    restored = h2.get('admin', '/api/me')
    assert restored['identity_id'] == h2.seed['identities']['admin'] and 'admin' in restored['roles']


def test_case_seed_isolates_database_clients_seed_and_result(tmp_path_factory, database_template, case_seed):  # noqa: F811
    from contextlib import contextmanager
    from tests.conftest import sqlite_harness

    builds = []

    def setup(h):
        builds.append(True)
        add_calendar(h, 'Pool test initial')
        h.seed['custom'] = ['original']
        return {'items': ['first']}

    for i in range(2):
        with contextmanager(sqlite_harness)(tmp_path_factory.mktemp('copy'), database_template) as h:
            value = case_seed(h, setup, setup)
            assert value == {'items': ['first']}
            assert h.seed['custom'] == ['original']
            assert h.clients['admin'].app is h.app
            assert calendars(h) == ['Pool test initial']
            value['items'].clear()
            h.seed['custom'].clear()
            add_calendar(h, f'Pool test extra {i}')
            assert len(calendars(h)) == 2
    assert builds == [True]
