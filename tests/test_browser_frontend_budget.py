"""FE-PERF budgets at department scale (163 people, 768 sessions in four weeks: test_backend_scale.scale_department).

- A page opened again shows what this tab last read for it at once (api.ts keptReads): it is drawn while every one of
  its reads to the server is still held unanswered, within RE_OPEN_MS.
- The Planner's first open draws a usable December-sized week within PLANNER_FIRST_MS (a fresh tab, nothing kept).
- Golden clinics report a single return to each view in the same tab, without a time budget.

Budgets are the owner's targets, without an allowance for a slow machine: the nightly report gives the machine's own
speed beside a failure. A time near its limit is taken five times and the middle one counts. No fixed waits.
"""
import subprocess
from contextlib import nullcontext
from statistics import median

import pytest
from playwright.sync_api import expect

from packages.contracts.schemas import WEB_KEPT_READS
from scripts.golden_department import day

from .synthetic_departments import seed_synthetic
from .test_backend_scale import scale_department
from .test_browser import PAGE_LOAD_MS, browser, holding, live_server, navigate, sign_in  # noqa: F401
from .test_browser import loaded_page, reads_settled, whole_list
from .test_browser_rule_catalogue import flag
from .test_browser_schedule import checked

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
# For visible DOM, native Chromium marks bypass Clocked's virtual performance.now() and frame clock.
OPEN = r"""([hash, view, selector, limit, visibleDOM]) => {
  const main = () => document.querySelector('#main');
  if (!visibleDOM) main().removeAttribute('data-loaded-view');
  const now = visibleDOM ? () => new PerformanceMark('open').startTime : () => performance.now();
  const ready = () => {
    if (main()?.getAttribute('data-loaded-view') !== view) return false;
    if (!selector) return true;
    const node = main().querySelector(selector);
    return visibleDOM ? node?.checkVisibility({visibilityProperty: true}) && node.getClientRects().length : node;
  };
  const attributeFilter = ['data-loaded-view'];
  if (visibleDOM) attributeFilter.push('data-reading', 'aria-busy', 'hidden');
  const t0 = now();
  location.hash = hash;
  const drawn = (async () => {
    await new Promise(done => { if (ready()) return done(); const o = new MutationObserver(() => { if (ready()) { o.disconnect(); done(); } });
      o.observe(document.body, {subtree: true, childList: true, attributeFilter}); });
    if (!visibleDOM) await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
    const end = now();
    if (visibleDOM && view === 'schedule') window.sample = {start: t0, end};
    return end - t0;
  })();
  return Promise.race([drawn, new Promise((_, fail) => setTimeout(() => fail(new Error(
    `${hash} not drawn within ${limit} ms: data-loaded-view=${main()?.getAttribute('data-loaded-view')}, ` +
    `${selector || 'no selector'} ${selector && main()?.querySelector(selector) ? 'found' : 'missing'}`)), limit))]);
}"""


def timed_open(page, hash, view, selector=None, *, visible_dom=False):
    """Milliseconds to two frames after load, or to visible content. Both waits are bounded by PAGE_LOAD_MS."""
    return page.evaluate(OPEN, [hash, view, selector, PAGE_LOAD_MS, visible_dom])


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


# Long tasks use the same native timeline as PerformanceMark, including in a Clocked tab.
WATCH_LONG_TASKS = """(() => {
  if (!window.PerformanceObserver?.supportedEntryTypes?.includes('longtask')) {
    window.longTasks = () => ({supported: false});
    return;
  }
  const entries = [];
  const observer = new PerformanceObserver(list => entries.push(...list.getEntries()));
  observer.observe({type: 'longtask', buffered: true});
  window.longTasks = async ({start, end}) => {
    // The task that made the DOM visible is only recorded once it finishes.
    await new Promise(done => {
      const {port1, port2} = new MessageChannel();
      port1.onmessage = () => { port1.close(); port2.close(); done(); };
      port2.postMessage(null);
    });
    entries.push(...observer.takeRecords());
    const durations = entries.filter(e =>
      e.duration > 50 && e.startTime < end && e.startTime + e.duration > start
    ).map(e => e.duration);
    return {supported: true, count: durations.length, max_ms: Math.max(0, ...durations),
            sum_ms: durations.reduce((sum, ms) => sum + ms, 0)};
  };
})()"""


def record_long_tasks(page, prefix, record_property):
    for key, value in page.evaluate('() => window.longTasks(window.sample)').items():
        record_property(f'{prefix}_long_task_{key}', value)


def test_long_tasks_include_pending_whole_tasks_overlapping_visible_dom():
    script = """
      import assert from 'node:assert/strict';
      const window = {}, pending = [];
      let deliver;
      class PerformanceObserver {
        static supportedEntryTypes = ['longtask'];
        constructor(callback) { deliver = entries => callback({getEntries: () => entries}); }
        observe(options) { assert.deepEqual(options, {type: 'longtask', buffered: true}); }
        takeRecords() { return pending.splice(0); }
      }
      const install = () => """ + WATCH_LONG_TASKS + """;
      const sample = {start: 100, end: 300};
      install();
      assert.deepEqual(window.longTasks(sample), {supported: false});
      window.PerformanceObserver = PerformanceObserver;
      install();
      const task = (startTime, duration) => ({startTime, duration});
      deliver([task(40, 60), task(100, 50), task(300, 90)]);
      assert.deepEqual(await window.longTasks(sample), {supported: true, count: 0, max_ms: 0, sum_ms: 0});
      deliver([task(80, 70), task(155, 65)]);
      const result = window.longTasks(sample);
      queueMicrotask(() => pending.push(task(280, 110), task(400, 80)));
      assert.deepEqual(await result, {supported: true, count: 3, max_ms: 110, sum_ms: 245});
      assert.deepEqual(await window.longTasks({start: 400, end: 500}),
                       {supported: true, count: 1, max_ms: 80, sum_ms: 80});
    """
    subprocess.run(['node', '--input-type=module', '-e', script], check=True, timeout=10)


def visible_open_ms(page, route, selector):
    view = loaded_page(route)
    assert page.locator('#main').get_attribute('data-loaded-view') != view, route
    ms = timed_open(page, '#' + route, view, selector, visible_dom=True)
    assert ms > 0, (route, ms)
    # Finish pending reads outside the sample so they don't spill into the next navigation.
    reads_settled(page)
    expect(page.locator('#main ' + selector).first).to_be_visible()
    expect(page.locator('#main [role=alert]')).to_have_count(0)
    return round(ms, 1)


@pytest.mark.wall_benchmark
@pytest.mark.parametrize('size', ['s', 'm', 'l'])
def test_golden_clinic_warm_navigation(browser, live_server, h, record_property, size):
    """One clinic and one tab per role. Leave Schedule between layouts so each return rebuilds the page."""
    flag(h, legacy=False)
    clinic = seed_synthetic(h, size, 'clinic', seed=0)
    draft = checked(h, clinic.receipt['workspace'])
    edit = f"{day(2)}?edit={draft['id']}&look=new"
    grid = '#schedule-view:not([data-reading])'
    routes = [
        ('week', f'schedule/week/{edit}', f'{grid} .wk-grid .wk-cell[data-session]'),
        ('rules', 'rules?look=new', '.wr-item[data-rule]'),
        ('month', f'schedule/month/{edit}', f'{grid} .wl-month .wl-line[data-session]'),
        ('people', 'people', 'tbody tr[data-row]'),
        ('people_days', f'schedule/people/{edit}', f'{grid} .people-grid [data-row-person] .pg-name'),
        ('requests', 'requests', '.requests .dt-body[aria-busy=false] :is([data-row], .empty-state)'),
    ]
    context, page = sign_in(browser, live_server, 'coordinator', route='home', todays_look=False)
    try:
        for _, route, selector in routes:
            navigate(page, route)
            expect(page.locator('#main ' + selector).first).to_be_visible(timeout=PAGE_LOAD_MS)
            reads_settled(page)
        page.evaluate(WATCH_LONG_TASKS)
        for name, route, selector in routes:
            record_property(f'warm_{name}_ms', visible_open_ms(page, route, selector))
            if loaded_page(route) == 'schedule':
                record_long_tasks(page, f'warm_{name}', record_property)
    finally:
        context.close()

    # A coordinator can see the setup guide. Only an admin gets the Department settings form.
    context, page = sign_in(browser, live_server, 'admin', route='home')
    try:
        settings = ('configuration/department', '.config-pane[data-kind=department] [data-setting=department_name] input')
        reads_settled(page)
        record_property('first_admin_configuration_ms', visible_open_ms(page, *settings))
        navigate(page, 'home')
        reads_settled(page)
        record_property('warm_admin_configuration_ms', visible_open_ms(page, *settings))
    finally:
        context.close()
