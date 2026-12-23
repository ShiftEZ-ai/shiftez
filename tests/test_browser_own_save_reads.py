"""What the open Schedule reads for its own ordinary saves: each save, its check on a worker, and the checked rota."""
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from apps.worker.main import process_one

from .test_be18_command_latency import worker_up
from .test_browser import browser, live_server, reads_settled, sign_in, wait_until  # noqa: F401
from .test_browser_others_changes import PULSES

# PostgreSQL: the worker's word reaches the page's server through its real LISTEN connection.
pytestmark = [pytest.mark.browser, pytest.mark.postgres]

SAVES = 8


@pytest.mark.parametrize('h', ['postgresql'], indirect=True)
def test_ordinary_saves_and_their_checks_never_read_the_account_again(browser, live_server, h):
    """Each save watches its own check and lets it go again: the live stream stays continuous, so nothing is read twice."""
    rota = h.workspace('Synthetic rota', end='2026-10-18')
    for n in range(SAVES):
        rota = h.shift(rota, f'2026-10-{4 + n // 2:02}T{8 + 6 * (n % 2):02}:00:00+02:00', f'2026-10-{4 + n // 2:02}T{10 + 6 * (n % 2):02}:00:00+02:00',
                       people=[h.seed['people'][n % 2]])['workspace']
    engine = h.app.state.engine
    worker_up(h)
    h.live_worker = True
    while process_one(engine):
        pass
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1700, 'height': 1000})
    context.add_init_script(PULSES)
    reads, streams = [], []

    def sent(request):
        url = urlsplit(request.url)
        if url.path == '/api/events':
            streams.append(parse_qs(url.query).get('job_id', []))
        elif request.method == 'GET' and url.path.startswith('/api/') and url.path != '/api/pulse':
            whole = url.path == f"/api/workspaces/{rota['id']}" and parse_qs(url.query).get('view') == ['schedule']
            reads.append('the whole rota' if whole else url.path.replace(rota['id'], '{rota}'))

    def settle():
        for _ in range(3):  # a pulse that came while another was being applied is applied after it
            page.clock.run_for(500)
            reads_settled(page)

    page.on('request', sent)
    try:
        page.goto(f"{live_server}/#schedule/week/2026-10-04?edit={rota['id']}")
        page.reload()
        page.wait_for_function('() => window.live.seen.length > 0', timeout=30_000)
        chips = page.locator('#schedule-view button.pchip.draggable')
        expect(chips).to_have_count(SAVES)
        settle()
        costs = []
        for n in range(SAVES):
            reads.clear()
            streams.clear()
            pulses = page.evaluate('() => window.live.seen.length')
            chips.first.click(button='right')
            with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.method == 'POST') as reply:
                page.get_by_role('menuitem', name=re.compile('^Remove')).click()
            assert reply.value.ok, reply.value.text()
            job = reply.value.json()['delta']['validation_job_id']
            wait_until(page, lambda: [job] in streams, 'the check was never watched')
            page.wait_for_function('n => window.live.seen.slice(n).some(p => p.changes === null)', arg=pulses, timeout=30_000)
            while process_one(engine):
                pass
            # Its end is here: named, or (a stream opened anew) as a pulse that names nothing.
            page.wait_for_function("""([n, job]) => window.live.seen.slice(n).filter(p => p.changes === null || p.changes.some(
                c => c.job_id === job)).length > 1""", arg=[pulses, job], timeout=30_000)
            expect(page.locator('.app-footer [data-check-line]')).to_have_count(0, timeout=30_000)
            settle()
            costs.append((reads.count('/api/me'), reads.count('the whole rota'), len(reads), len(streams)))
        print('READS (account, whole rota, all, streams)', costs, 'last', sorted(reads))
        assert [cost[0] for cost in costs] == [0] * SAVES
        assert [cost[3] for cost in costs] == [1] * SAVES
    finally:
        context.close()
