"""The full capture that scripts/route_screens.py runs. Its name keeps it out of the ordinary shards, which run
tests/test_browser_route_screens.py instead.

ROUTE_SCREENS_OUT: the folder for the pictures and records. ROUTE_SCREENS_ONLY: names, or parts of names, to capture.
ROUTE_SCREENS_SHARD: "2/4" takes every fourth screen, starting with the second.
"""
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import replace
import os

import pytest

from apps.api.main import create_app

from . import conftest
from .route_screens import STATES, VIEWPORTS, Studio, screens, sign_in_all, write_records
from .route_seed import add_accounts, populate, repeatable, stop_clock
from .test_browser import browser, live_server  # noqa: F401 -- fixtures

pytestmark = pytest.mark.browser


@pytest.fixture(scope="session")
def database_template(tmp_path_factory):
    with repeatable("template"):
        yield conftest.database_template.__wrapped__(tmp_path_factory)


@pytest.fixture
def schedule_look():
    """The Schedule as a person gets it who chose no look. The browser fixture asks for this one. Said here, not as a word to
    new_context: these files also capture an earlier commit, whose own browser wrapper refuses a word it does not know."""
    return "default"


def wanted(found, only):
    parts = [part for part in only.split(",") if part]
    return [screen for screen in found if not parts or any(part in screen.name for part in parts)]


def taken(found, shard):
    index, count = (int(part) for part in shard.split("/"))
    assert 1 <= index <= count, "ROUTE_SCREENS_SHARD is INDEX/COUNT, counted from 1"
    return found[index - 1::count]


@contextmanager
def department(h, kind, folder):
    """The harness holding a populated or an empty department, with its clock stopped. Yields the seeded records' IDs."""
    users = folder / "users.yml"
    users.write_text('{"users": {}}', encoding="utf-8")
    h.server_env, h.live_worker = {"ROTA_IDENTITY_USERS_FILE": str(users), "ROTA_AGENT_ACCESS_ENABLED": "true"}, True
    h.app.state.engine.dispose()
    h.settings = replace(h.settings, identity_users_file=str(users))
    h.app = create_app(h.settings)
    with repeatable(kind):
        add_accounts(h)
        records = populate(h) if kind == "populated" else None
        stop_clock()
        yield records


@pytest.mark.parametrize("kind", ["populated", "empty"])
def test_capture(kind, h, browser, request, tmp_path):  # noqa: F811
    out = os.environ["ROUTE_SCREENS_OUT"]
    shard = os.environ.get("ROUTE_SCREENS_SHARD") or "1/1"
    states = [state for state in STATES if (state == "empty") == (kind == "empty")]
    with department(h, kind, tmp_path) as records:
        origin = request.getfixturevalue("live_server")
        studio = Studio(browser, origin, out, sign_in_all(browser, origin))
        found = wanted(listed(studio, records), os.environ.get("ROUTE_SCREENS_ONLY", ""))
        captured = [record for screen in taken(found, shard)
                    for viewport in VIEWPORTS for record in studio.capture(screen, viewport, states)]
        studio.close()
    write_records(out, f"{kind}-{shard.replace('/', '-of-')}", {
        "shard": shard, "department": kind, "wanted": [screen.name for screen in found], "captures": captured})
    lost = [f"{row['screen']} {row['viewport']} {row['state']}: {finding['detail']}"
            for row in captured for finding in row["findings"] if finding["kind"] == "not-captured"]
    assert not lost, "\n".join(lost)


def listed(studio, records):
    """The screens, read from the running app. An empty department has no record to open."""
    context = studio.context("coordinator", "desktop")
    try:
        page = context.new_page()
        page.goto(studio.origin, wait_until="domcontentloaded")
        return screens(page, records or defaultdict(str))
    finally:
        context.close()
