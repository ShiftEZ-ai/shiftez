"""Pooled harness fixtures for the command and route sweeps in this directory."""
from contextlib import contextmanager
import copy
import os

import pytest

from .api_command_world import CommandWorld, build_world, postgres_worlds
from .api_refusal_sweep import headers
from .command_freshness import forget_process_caches, standing_template
from .unit_seed import SqliteScenarioPool


def _sqlite_pool(tmp_path_factory, database_template, label):
    template_path, seed = database_template
    cookies = {}

    def setup(harness):
        cookies.update(build_world(harness))

    pool = SqliteScenarioPool(tmp_path_factory.mktemp(label), template_path, seed, base_setup=setup)
    # build_world signs actors in through short-lived clients and returns their cookies. Attach those
    # cookies to the pooled harness so every case starts with the same pre-authenticated actors.
    pool.command_cookies = copy.deepcopy(cookies)
    return pool


@contextmanager
def _pooled_world(pool):
    harness = pool.prepare_test()
    world = CommandWorld(harness, harness, getattr(pool, "command_cookies", {}))
    try:
        yield world
    finally:
        world.close()


@pytest.fixture(scope="module", params=["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)])
def command_worlds(request, tmp_path_factory):
    """A fresh isolated command world with pooled SQLite setup and the existing PG role path."""
    if request.param == "sqlite":
        pool = _sqlite_pool(tmp_path_factory, request.getfixturevalue("database_template"), "command-sweep")
        try:
            yield lambda: _pooled_world(pool)
        finally:
            pool.close()
        return
    if os.getenv("ROTA_ALLOW_TEST_ROLES") != "yes":
        pytest.fail("The production-shaped database role needs ROTA_ALLOW_TEST_ROLES=yes")
    made = postgres_worlds(request.getfixturevalue("postgres_worker_url"), request.getfixturevalue("postgres_template"))
    with made as worlds:
        yield worlds


@pytest.fixture
def command_prepared(command_worlds, monkeypatch, tmp_path):
    """Prepare one command case while retaining the pooled world lifecycle."""
    from apps.api.services import branding
    from packages import web_assets

    (tmp_path / "index.html").write_text(
        '<script type="module" src="/assets/' + "a" * 64 + '/app.js"></script>', encoding="utf-8"
    )
    monkeypatch.setattr(branding, "asset_url", lambda name: web_assets.asset_url(name, web=tmp_path))
    with command_worlds() as world:
        def prepare(build, *args):
            change = build(world.setup, *args)
            for patch in change.patches:
                monkeypatch.setattr(*patch)
            for key, value in change.environ.items():
                monkeypatch.setenv(key, value)
            if world.api is not world.setup:
                for name in vars(world.setup.settings):
                    if name != "database_url":
                        object.__setattr__(world.api.settings, name, getattr(world.setup.settings, name))
            return world, change

        yield prepare


@pytest.fixture(scope="module", params=["sqlite"])
def route_worlds(request, tmp_path_factory):
    """A pooled SQLite world for route freshness cases."""
    source = request.getfixturevalue("database_template")
    with standing_template("sqlite", tmp_path_factory.mktemp("route-standing"), source, None) as standing:
        pool = _sqlite_pool(tmp_path_factory, standing, "route-freshness")
        try:
            @contextmanager
            def world():
                with _pooled_world(pool) as current:
                    forget_process_caches(current.setup._app)
                    yield current
            yield world
        finally:
            pool.close()


@pytest.fixture
def route_prepared(route_worlds, monkeypatch, tmp_path):
    """Prepare one route freshness case on a pooled isolated world."""
    from apps.api.services import branding
    from packages import web_assets

    (tmp_path / "index.html").write_text(
        '<script type="module" src="/assets/' + "a" * 64 + '/app.js"></script>', encoding="utf-8"
    )
    monkeypatch.setattr(branding, "asset_url", lambda name: web_assets.asset_url(name, web=tmp_path))
    with route_worlds() as world:
        def prepare(build, method, template):
            case = build(world.setup, method, template)
            for patch in case.patches:
                monkeypatch.setattr(*patch)
            for key, value in case.environ.items():
                monkeypatch.setenv(key, value)
            return world, case

        yield prepare


__all__ = ["command_prepared", "command_worlds", "headers", "route_prepared", "route_worlds"]
