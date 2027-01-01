"""FE-PERF budgets at department scale (163 people, 768 sessions in four weeks: test_backend_scale.scale_department).

- A page opened again shows what this tab last read for it at once (api.ts keptReads): it is drawn while every one of
  its reads to the server is still held unanswered, within RE_OPEN_MS.
- The Planner's first open draws a usable December-sized week within PLANNER_FIRST_MS (a fresh tab, nothing kept).

Budgets are the owner's targets, without an allowance for a slow machine: the nightly report gives the machine's own
speed beside a failure. A time near its limit is taken five times and the middle one counts. No fixed waits.
"""
from contextlib import nullcontext
from statistics import median

import pytest
from playwright.sync_api import expect

from packages.contracts.schemas import WEB_KEPT_READS

from .test_backend_scale import scale_department
from .test_browser import PAGE_LOAD_MS, browser, holding, live_server, navigate, sign_in  # noqa: F401
from .test_browser import whole_list

pytestmark = pytest.mark.browser

# Owner targets (FE-PERF): re-open under 300 ms to useful content; the December Planner under 2 s to a usable grid.
RE_OPEN_MS = 300
PLANNER_FIRST_MS = 2000


def within_limit(measure, limit, record_property):
    """`measure` gives {name: ms}. Once is enough when every time is at most 80 % of the limit; otherwise it is measured
    four more times, and the middle one of the five counts."""
    taken = [measure()]
    if max(taken[0].values()) > 0.8 * limit:
        taken += [measure() for _ in range(4)]
    each = {name: [run[name] for run in taken] for name in taken[0]}
    for name, times in each.items():
        record_property(name, round(median(times)))
        if len(times) > 1:
            record_property(f'{name}_each', ' '.join(f'{ms:.0f}' for ms in times))
    late = {name: [round(ms) for ms in times] for name, times in each.items() if median(times) > limit}
    assert not late, f'the middle one is over {limit} ms: {late}'

# Opens an address in-app (as the sidebar does) and answers when its page is loaded and painted (two frames).
# page.evaluate has no timeout of its own: a page that is never drawn must fail here, within `limit` ms, not hang the shard.
# A page change replaces #main (app.ts shell), so it is looked up afresh each time and the watch is on the body.
OPEN = r"""([hash, view, selector, limit]) => {
  const main = () => document.querySelector('#main'); main().removeAttribute('data-loaded-view');
  const t0 = performance.now(), ready = () => main()?.getAttribute('data-loaded-view') === view && (!selector || main().querySelector(selector));
  location.hash = hash;
  const drawn = (async () => {
    await new Promise(done => { if (ready()) return done(); const o = new MutationObserver(() => { if (ready()) { o.disconnect(); done(); } });
      o.observe(document.body, {subtree: true, childList: true, attributeFilter: ['data-loaded-view']}); });
    await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
    return performance.now() - t0;
  })();
  return Promise.race([drawn, new Promise((_, fail) => setTimeout(() => fail(new Error(
    `${hash} not drawn within ${limit} ms: data-loaded-view=${main()?.getAttribute('data-loaded-view')}, ` +
    `${selector || 'no selector'} ${selector && main()?.querySelector(selector) ? 'found' : 'missing'}`)), limit))]);
}"""


def timed_open(page, hash, view, selector=None):
    """Milliseconds until the page is drawn; raises (never hangs) when it is not drawn within PAGE_LOAD_MS."""
    return page.evaluate(OPEN, [hash, view, selector, PAGE_LOAD_MS])


@pytest.fixture
def department(h):
    w, *_ = scale_department(h)
    return h.lifecycle(w, 'validate')['workspace']


def age_kept_reads(page):
    # Cross the freshness threshold without changing performance.now() or the frame clock.
    page.evaluate('fresh => {const now = Date.now; Date.now = () => now() + fresh;}', WEB_KEPT_READS['fresh_ms'])


def reopened_while_held(browser, live_server, department):
    """Each page opened again while every read is held: [(hash, ms)], after the behaviour itself is checked."""
    context, page = sign_in(browser, live_server, 'coordinator')
    planner = f"schedule/week/2026-10-11?edit={department['id']}"
    try:
        navigate(page, 'people')
        navigate(page, planner)
        # Capture the paged list, distinct from the sidebar's count and Home's recent decisions.
        with page.expect_request('**/api/requests/all?**&offset=0') as warmed:
            navigate(page, 'requests')
        list_url = warmed.value.url
        navigate(page, 'home')
        age_kept_reads(page)

        def revalidation(request):
            return request.method == 'GET' and request.url == list_url

        with holding(page) as held:
            held.hold('**/api/**')  # nothing the server answers from here on reaches the page until released
            opens = []
            for hash, view, selector in (('#people', 'people', 'tbody tr'), ('#' + planner, 'schedule', '[data-session]'),
                                         ('#requests', 'requests', None), ('#home', 'home', None)):
                with page.expect_request(revalidation) if view == 'requests' else nullcontext():
                    try:
                        opens.append((hash, timed_open(page, hash, view, selector)))
                    except Exception as error:
                        # Diagnostic (REOPEN-HELD, failure only): the reads held when the page was not drawn, and the view
                        # the page says it has drawn; the failure itself is unchanged.
                        urls = [route.request.url for route in held['**/api/**']]
                        loaded = page.locator('#main').get_attribute('data-loaded-view')
                        raise AssertionError(f'{hash} not drawn while held; data-loaded-view={loaded}; held reads={urls}') from error
            assert any(revalidation(route.request) for route in held["**/api/**"]), f"revalidation not held: {list_url}"
        # Released: the background reads answer (unchanged) and the page stays as drawn, without an error.
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'home')
        expect(page.locator('#main [role=alert]')).to_have_count(0)
        return opens
    finally:
        context.close()


def test_a_page_opened_again_is_drawn_from_what_was_read_while_the_server_is_asked_again(browser, live_server, h, department):
    reopened_while_held(browser, live_server, department)  # drawn at all while held: timed_open raises otherwise


@pytest.mark.wall_benchmark
@pytest.mark.both_looks
def test_a_page_opened_again_is_drawn_within_its_budget(browser, live_server, h, department, record_property):
    def measure():
        return {hash.split('?')[0].strip('#') + '_ms': ms for hash, ms in reopened_while_held(browser, live_server, department)}
    within_limit(measure, RE_OPEN_MS, record_property)


def test_a_change_made_elsewhere_reaches_a_page_opened_again(browser, live_server, h, department):
    """Shown at once from what was read, then redrawn quietly once the background read brings the change. The live
    stream is cut, so only that background read can bring it."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.route('**/api/events', lambda route: route.abort())
        page.reload()
        navigate(page, 'requests')
        whole_list(page)  # the whole list, not the decider's Waiting for you
        # The list as drawn once its read is in (counted at once, it can still be empty): the server's whole list.
        rows = h.get('coordinator', '/api/requests/all?limit=1')['total']
        # Requests groups by Status (de4f35c4f): count request rows, not the group heads between them.
        expect(page.locator('#main tbody tr[data-row]')).to_have_count(rows)
        navigate(page, 'home')
        h.command('staff', 'request.create', {'person_id': h.seed['people'][0], 'kind': 'leave',
            'start': '2026-10-06T00:00:00+02:00', 'end': '2026-10-06T23:59:00+02:00', 'private_reason': 'Made elsewhere (test)'})
        age_kept_reads(page)
        page.evaluate("() => { location.hash = '#requests'; }")
        expect(page.locator('#main tbody tr[data-row]')).to_have_count(rows + 1, timeout=PAGE_LOAD_MS)
        expect(page.locator('#main [role=alert]')).to_have_count(0)
    finally:
        context.close()


@pytest.mark.wall_benchmark
@pytest.mark.both_looks
def test_the_december_sized_planner_is_usable_within_its_budget_on_first_open(browser, live_server, h, department, record_property):
    def measure():
        context, page = sign_in(browser, live_server, 'coordinator')  # a fresh tab each time, nothing kept
        try:
            navigate(page, 'home')
            return {'first_open_ms': timed_open(page, f"#schedule/week/2026-10-11?edit={department['id']}", 'schedule',
                                                '#schedule-view:not([data-reading]) [data-session]')}
        finally:
            context.close()
    within_limit(measure, PLANNER_FIRST_MS, record_property)
