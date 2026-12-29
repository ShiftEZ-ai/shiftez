"""A planner's idle page beside somebody else's save (issue 4482)."""
import re

import pytest
from sqlalchemy import func, select

from apps.api import models as m
from apps.api.db import transaction

from .test_be18_command_latency import edit
from .test_browser import browser, live_server, route_fetch, wait_until  # noqa: F401
from .test_browser_own_save_reads import ON_POSTGRES, week  # noqa: F401

pytestmark = [pytest.mark.browser, pytest.mark.postgres]


@ON_POSTGRES
def test_an_idle_page_asks_for_no_check_of_a_rota_already_checked(week, h):
    """It reads the rota while its check runs, and is told of the end before it has drawn that copy."""
    w = week(2)
    page, sent, held = w.page, [], []
    # A windowed idle page reads only the sessions a colleague's edit changed (?part=edit).
    rota = re.compile(rf'/api/workspaces/{w.id}/parts\?part=edit&')
    page.on('request', lambda r: sent.append(r.post_data_json['kind']) if r.url.endswith('/api/commands') else None)
    drawn = []
    # Answered now, handed over once the page knows of the end.
    page.route(rota, lambda route: route.continue_() if drawn else held.append((route, route_fetch(route))))
    before = h.detail({'id': w.id})
    pulses = page.evaluate('() => window.live.seen.length')
    edit(h, before['workspace'], before['shifts'][0], [])
    wait_until(page, lambda: held, 'the page never read the rota')
    assert held[0][1].json()['detail']['workspace']['validation']['scope'] == 'command_changes'
    w.work()
    page.wait_for_function('n => window.live.seen.slice(n).some(p => (p.changes || []).some(c => c.job_id))', arg=pulses, timeout=30_000)
    w.reads.clear()
    drawn.append(True)
    for route, reply in held:
        route.fulfill(response=reply)
    w.settle()
    page.wait_for_function("() => !document.querySelector('.app-footer [data-check-line]')", timeout=30_000)
    w.settle()
    assert sent == []
    assert w.reads.count('/api/workspaces/{rota}') + w.reads.count('the whole rota') == 1, w.reads  # the checked one
    with transaction(w.engine) as db:
        assert db.scalar(select(func.count(m.Job.id)).where(m.Job.workspace_id == w.id)) == 1
