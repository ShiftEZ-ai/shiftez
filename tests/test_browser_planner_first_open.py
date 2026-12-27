"""At department scale the usable week reads only compact detail and window parts. The first session action reads
the whole rota once, then opens its panel. Bytes and time to each are printed (FIRST_OPEN)."""
import json
import re
import time
from collections import Counter
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from .test_backend_scale import scale_department
from .test_browser import (PAGE_LOAD_MS, browser, live_server, sign_in, navigate, reads_settled, wait_held, wait_until,
                           pick_view, planner_filter, condition, close_popover)  # noqa: F401

pytestmark = pytest.mark.browser

# What the first week of a draft is drawn from. Every other answer is held back until the week is there, so its bytes count
# only if the week waits for it, and then the test fails and names it: a new read is added here, and to the budget.
WEEK_READS = ('/api/catalogues', '/api/schedule/sessions', '/api/table-views', '/api/workspaces/{id}', '/api/workspaces/{id}/parts')


def test_the_planner_draws_a_department_week_before_the_whole_rota_and_then_whole(browser, live_server, h):
    w, *_ = scale_department(h)
    w = h.lifecycle(w, 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        reads = []
        def finished(request):
            url = urlsplit(request.url)
            if request.method == 'GET' and url.path.startswith('/api/') and url.path != '/api/events':
                response = request.response()
                size = len(response.body()) if response and response.status == 200 else 0
                route = (url.path + ('?' + url.query if url.query else '')).replace(w['id'], '{id}')
                reads.append((time.monotonic(), route.split('&start=')[0], size))
        page.on('requestfinished', finished)
        held = []
        whole_read = lambda url: urlsplit(url).path == f"/api/workspaces/{w['id']}" and urlsplit(url).query == 'view=schedule'
        navigate(page, 'home')
        reads_settled(page)
        others = []
        def week_only(route):
            url = route.request.url
            if whole_read(url) or urlsplit(url).path.replace(w['id'], '{id}') in WEEK_READS:
                route.fallback()
            else:
                others.append(route)
        page.route(whole_read, lambda route: held.append(route))
        page.route('**/api/**', week_only)
        reads.clear()
        started = time.monotonic()
        page.evaluate('key => { location.hash = key; }', f"schedule/week/2026-10-11?edit={w['id']}")
        week = page.locator('#schedule-view:not([data-reading]) [data-shift]').first
        wait_until(page, week.is_visible, lambda: 'the first week is not drawn without '
                   f'{sorted({urlsplit(r.request.url).path for r in others})}', PAGE_LOAD_MS / 1000)
        first = time.monotonic()
        reads_settled(page, others + held)
        before = list(reads)
        for route in others:
            route.continue_()
        page.unroute('**/api/**', week_only)
        assert not held, 'opening a draft must not ask for the whole rota'
        expect(page.get_by_role('button', name='Auto-schedule', exact=True)).to_be_enabled()
        page.locator('#schedule-view button.pchip[data-assignment]').first.click()
        wait_held(page, held)
        assert len(held) == 1
        expect(page.locator('.wk-panel')).to_have_count(0)
        held.pop().continue_()
        page.unroute(whole_read)  # after continuing: unrouting first would continue the held route itself
        # The whole rota is now usable, and the original press opens its session panel.
        expect(page.locator('.wk-panel')).to_be_visible(timeout=PAGE_LOAD_MS)
        expect(page.locator('#schedule-view:not([data-reading]) [data-shift]').first).to_be_visible(timeout=PAGE_LOAD_MS)
        whole = time.monotonic()
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule')
        expect(page.get_by_text('Loading the whole rota…')).to_have_count(0)
        page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
        detail = [r for r in reads if r[1] == '/api/workspaces/{id}?view=schedule']
        by_route = Counter()
        for _, route, size in reads:
            by_route[route] += size
        print('FIRST_OPEN', json.dumps({'seconds_to_window': round(first - started, 2), 'seconds_to_whole': round(whole - started, 2),
            'bytes_to_window': sum(r[2] for r in before), 'bytes_to_whole': sum(r[2] for r in reads if r[0] <= whole),
            'reads': len(reads), 'by_route': dict(by_route.most_common(6))}))
        assert not any(r[1] == '/api/workspaces/{id}?view=schedule' for r in before), [r[1] for r in before]
        assert any(r[1] == '/api/workspaces/{id}?view=compact' for r in before), [r[1] for r in before]
        assert all(any(r[1].endswith(f'/parts?part={part}') for r in before) for part in ('shifts', 'validation'))
        assert len(detail) == 1, [r[1] for r in reads]  # the whole rota is read once
    finally:
        context.close()
    return locals()


# In the earlier look only until the new one's first week waits for no second list of rotas (#5333).
@pytest.mark.browser
@pytest.mark.both_looks
@pytest.mark.wall_benchmark
def test_the_planner_first_open_bytes_wall_budget(browser, live_server, h, record_property):
    state = test_the_planner_draws_a_department_week_before_the_whole_rota_and_then_whole(browser, live_server, h)
    before = sum(r[2] for r in state['before'])
    record_property('first_open_bytes', before)
    assert before < 1_000_000


@pytest.mark.parametrize('schedule_look', ['default'], ids=['new_look'])
def test_the_new_schedule_home_to_draft_week_does_not_drop_kept_list_reads(browser, live_server, h):
    """The new look's initial view settlement must not replace the Home draw with an unkept list read."""
    w, *_ = scale_department(h)
    w = h.lifecycle(w, 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', todays_look=False)
    held = []
    asked = []
    parts = []
    list_url = lambda url: urlsplit(url).path == '/api/workspaces' and urlsplit(url).query == 'limit=50&offset=0'
    try:
        # Home is read at the moment the page's date stands still at. A list kept for over WEB_KEPT_READS.fresh_ms is
        # asked for again beside the week, as it should be, and a slow machine takes longer than that to get here.
        page.clock.set_fixed_time(page.evaluate("new Date().toISOString()"))
        page.reload()
        reads_settled(page)
        page.on('request', lambda request: asked.append(request.url) if list_url(request.url)
                else parts.append(request.url) if urlsplit(request.url).path.endswith('/parts') else None)
        page.route(list_url, lambda route: held.append(route))
        page.evaluate('key => { location.hash = key; }', f'schedule/week/2026-10-11?edit={w["id"]}')
        week = page.locator('#schedule-view:not([data-reading]) [data-shift]').first
        expect(week).to_be_visible(timeout=PAGE_LOAD_MS)
        assert not asked, 'opening a draft week must reuse Home\'s kept rota list'
        assert not held, 'the draft week must not wait behind a second rota list request'
        assert parts, 'the draft week must request its rota parts without waiting for a second list'
        pick_view(page, 'List')
        expect(page.locator('#schedule-view')).to_have_attribute('aria-label', 'List view')
        rows = page.locator('#schedule-view tr.dt-open')
        expect(rows.first).to_be_visible(timeout=PAGE_LOAD_MS)
        pop = planner_filter(page)
        condition(pop, 'Duty type', ['Scale clinic'], op='none')
        expect(rows).to_have_count(0, timeout=PAGE_LOAD_MS)
        # Each tick filters at once, and the redraw makes the settings anew: the list being ticked stays open over it.
        pop.locator('.cond-line').last.locator('.pick-button').click()
        picker = pop.locator('.picker')
        page.evaluate("() => { window.panelBefore = document.querySelector('.wb-panel'); }")
        picker.get_by_role('option', checked=False).first.click()
        page.wait_for_function('''() => document.querySelector('.wb-panel') !== window.panelBefore
            && document.querySelector('#main').dataset.loadedView === 'schedule' ''')
        expect(picker).to_be_visible()
        expect(picker.get_by_role('option', checked=True)).to_have_count(2)
        expect(picker.locator('.picker-search')).to_be_focused()
        close_popover(page)
        assert not held, 'post-open view and filter redraws must not wait behind a duplicate rota list'
    finally:
        page.unroute(list_url)
        for route in held:
            try:
                route.continue_()
            except Exception:  # noqa: BLE001 - the page may already have left the route
                pass
        context.close()


@pytest.mark.parametrize('saved_views', ['slow-empty', 'failed'], ids=['slow_empty_saved_views', 'failed_saved_views'])
def test_the_new_schedule_draws_a_non_empty_week_when_saved_views_are_slow_or_fail(browser, live_server, h, saved_views):
    """The first Schedule draw remains usable when its saved-view list is empty, delayed, or unavailable."""
    w = h.shift(h.workspace('Saved views first draw'))['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', todays_look=False)
    views_url = re.compile(r'/api/table-views\?table=planner(?:&|$)')
    held = []
    try:
        reads_settled(page)
        if saved_views == 'slow-empty':
            page.route(views_url, lambda route: held.append(route))
        else:
            page.route(views_url, lambda route: route.fulfill(status=500, json={'detail': 'saved views unavailable'}))
        started = time.monotonic()
        page.evaluate('key => { location.hash = key; }', f'schedule/week/2026-10-04?edit={w["id"]}')  # the session's own week
        if saved_views == 'slow-empty':
            wait_held(page, held)
            for route in held:
                route.fulfill(status=200, json={'views': []})
        week = page.locator('#schedule-view:not([data-reading]) [data-shift]').first
        expect(week).to_be_visible(timeout=PAGE_LOAD_MS)
        elapsed = round(time.monotonic() - started, 2)
        print('FIRST_DRAW_SAVED_VIEWS', json.dumps({'mode': saved_views, 'seconds': elapsed}))
        expect(page.locator('#main[data-loaded-view=schedule]')).to_have_count(1)
        expect(page.locator('#schedule-view [data-shift]')).not_to_have_count(0)
    finally:
        page.unroute(views_url)
        for route in held:
            try:
                route.continue_()
            except Exception:  # noqa: BLE001 - the page may already have left the route
                pass
        context.close()


# Each day's header (filled/needed, short of staff) and each session's open places, as drawn.
DRAWN = """() => ({
  days: [...document.querySelectorAll('#schedule-view .wk-head .wk-day[role=columnheader]')].map(d =>
    [d.getAttribute('aria-label'), d.classList.contains('short'), d.querySelector('.wk-cov')?.textContent || '']),
  open: Object.fromEntries([...document.querySelectorAll('#schedule-view [data-session]')].map(c =>
    [c.dataset.session, c.querySelectorAll('.pchip.gap').length]))})"""


@pytest.mark.both_looks
def test_the_window_draws_the_same_open_places_and_short_days_as_the_whole_rota(browser, live_server, h):
    """The window's coverage equals the whole rota's after an explicit whole-rota action."""
    from .test_browser_planner import needing_type
    typ = needing_type(h, 'Window cover fixture')
    w = h.shift(h.workspace('Window cover rota'))['workspace']  # staffed
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[], typ=typ)['workspace']
    w = h.shift(w, start='2026-10-07T13:00:00+02:00', end='2026-10-07T17:00:00+02:00', people=[], typ=typ)['workspace']
    w = h.lifecycle(w, 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    held = []
    whole_read = lambda url: urlsplit(url).path == f"/api/workspaces/{w['id']}" and urlsplit(url).query == 'view=schedule'
    try:
        navigate(page, 'home')
        page.route(whole_read, lambda route: held.append(route))
        navigate(page, f"schedule/week/2026-10-04?edit={w['id']}")
        expect(page.locator('#schedule-view:not([data-reading]) [data-session]').first).to_be_visible(timeout=PAGE_LOAD_MS)
        expect(page.locator('#schedule-view:not([data-reading]) .pchip.gap').first).to_be_visible()
        assert not held, 'coverage must not ask for the whole rota'
        window = page.evaluate(DRAWN)
        assert sum(window['open'].values()) >= 2 and sum(1 for d in window['days'] if d[1]) == 2, window
        page.get_by_role('button', name='Add session', exact=True).click()
        wait_held(page, held)
        assert len(held) == 1
        held.pop().continue_()
        page.unroute(whole_read)  # after continuing: unrouting first would continue the held route itself
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule')
        expect(page.get_by_role('region', name='Add session', exact=True)).to_be_visible()
        expect(page.locator('#schedule-view:not([data-reading]) .pchip.gap').first).to_be_visible()
        assert page.evaluate(DRAWN) == window
    finally:
        context.close()


@pytest.fixture
def short_window_server(h, request):
    h.server_env = {**getattr(h, 'server_env', {}), 'ROTA_WORKSPACE_READ_MAX_DAYS': '3'}  # shorter than Week and Month
    return request.getfixturevalue('live_server')


def rota_reads(page, w):
    """Each answered read of rota `w` (path with {id}, query, status, error code) and each whole-rota request sent."""
    answered, whole = [], []
    def answer(r):
        url = urlsplit(r.url)
        if url.path.startswith(f"/api/workspaces/{w['id']}"):
            code = r.json().get('error', {}).get('code') if r.status >= 400 else None
            answered.append((url.path.replace(w['id'], '{id}'), url.query, r.status, code))
    def sent(r):
        url = urlsplit(r.url)
        if url.path == f"/api/workspaces/{w['id']}" and url.query == 'view=schedule':
            whole.append(r.url)
    page.on('response', answer)
    page.on('request', sent)
    return answered, whole


@pytest.mark.parametrize('period', ['week', 'month'])
def test_a_window_longer_than_the_server_read_limit_draws_the_draft_from_the_whole_rota(browser, short_window_server, h, period):
    """Issue 2399: the read limit is server configuration the client never sees; a refused window is read whole."""
    w = h.shift(h.workspace('Short window rota'), start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00')['workspace']
    context, page = sign_in(browser, short_window_server, 'coordinator')
    try:
        reads, whole = rota_reads(page, w)
        navigate(page, f"schedule/{period}/2026-10-04?edit={w['id']}")
        expect(page.locator('#schedule-view:not([data-reading]) [data-session]').first).to_be_visible(timeout=PAGE_LOAD_MS)
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule')
        expect(page.get_by_text('Couldn’t load', exact=False)).to_have_count(0)
        refused = [r for r in reads if r[0] == '/api/workspaces/{id}/parts']
        assert {parse_qs(r[1])['part'][0] for r in refused} == {'shifts', 'validation'}, reads
        assert all(r[2:] == (422, 'WORKSPACE_READ_WINDOW') for r in refused), reads
        assert [r for r in reads if r[0] == '/api/workspaces/{id}' and r[1] == 'view=schedule'] == [
            ('/api/workspaces/{id}', 'view=schedule', 200, None)], reads  # read whole once
        assert len(whole) == 1, whole
    finally:
        context.close()


@pytest.mark.parametrize('held_part', ['shifts', 'validation'])
def test_leaving_while_the_other_window_part_is_read_starts_no_whole_read(browser, short_window_server, h, held_part):
    """Issue 2399 review: one part refused for its length waits for the other. Left meanwhile, that part ends PAGE_LEFT and
    the left page reads nothing whole (before the fix the first refusal started the whole read at once)."""
    w = h.shift(h.workspace('Left window rota'), start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00')['workspace']
    context, page = sign_in(browser, short_window_server, 'coordinator')
    try:
        reads, whole = rota_reads(page, w)
        held = []
        is_held = lambda url: urlsplit(url).path == f"/api/workspaces/{w['id']}/parts" and parse_qs(urlsplit(url).query)['part'] == [held_part]
        page.route(is_held, lambda route: held.append(route))
        page.evaluate('key => { location.hash = key; }', f"schedule/week/2026-10-04?edit={w['id']}")
        wait_held(page, held)
        refused = lambda: [r for r in reads if r[0] == '/api/workspaces/{id}/parts' and r[2] == 422]
        wait_until(page, lambda: refused(), lambda: f'the other part was never refused: {reads}')
        assert refused()[0][3] == 'WORKSPACE_READ_WINDOW' and parse_qs(refused()[0][1])['part'] != [held_part], reads
        page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
        assert whole == [], 'a refused part must wait for the other before any whole read'
        navigate(page, 'home')
        page.unroute(is_held)
        for route in held:
            try:
                route.continue_()
            except Exception:  # noqa: BLE001 - the left page already cancelled it
                pass
        page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
        expect(page.get_by_text('Couldn’t load', exact=False)).to_have_count(0)
        assert whole == [], whole
    finally:
        context.close()
