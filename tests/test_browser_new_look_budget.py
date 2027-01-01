"""The new Rules page and the new Schedule's Day view within DESIGN.md's page budgets on a large department: the largest
part of the page is painted within 2.5 s of loading its address, and the first press is answered within 200 ms. Both are
the browser's own figures (largest-contentful-paint, event timing), taken five times; the middle one counts. There is no
allowance for a slow machine: the nightly report gives the machine's own speed beside a failure.

Golden clinics also report single-sample navigation and assignment times to visible DOM at three sizes.
These observations have no pass/fail time budget."""
import json
from statistics import median

import pytest
from playwright.sync_api import expect

from scripts.golden_department import day

from .browser_seed import storage_state
from .synthetic_departments import seed_synthetic
from .test_browser import PAGE_LOAD_MS, browser, live_server, loaded_page, new_context, open_app, reads_settled, sign_in  # noqa: F401
from .test_browser_frontend_budget import department  # noqa: F401 -- a fixture
from .test_browser_rule_catalogue import flag
from .test_browser_schedule import checked

pytestmark = [pytest.mark.browser, pytest.mark.wall_benchmark]
LCP_MS = 2500
INP_MS = 200
TIMES = 5

# From the first script of the page on. A press counts from the pointer to the next paint; one under 16 ms has no entry of
# its own, but the first of a page always has.
WATCH = """() => { window.__paints = []; window.__presses = [];
  const keep = (type, list, more = {}) => new PerformanceObserver(l => list.push(...l.getEntries().map(e => e.duration || e.startTime))).observe({type, buffered: true, ...more});
  keep('largest-contentful-paint', window.__paints); keep('event', window.__presses, {durationThreshold: 16}); keep('first-input', window.__presses); }"""
PAINTED = '() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(done))))'


def opened(page, address, content):
    """Loads the address anew, with nothing kept from the page before, and says when its largest part was painted."""
    page.goto('about:blank')
    page.goto(address, wait_until='domcontentloaded')
    expect(content).to_be_visible(timeout=PAGE_LOAD_MS)
    reads_settled(page)
    page.evaluate(PAINTED)
    paints = page.evaluate('window.__paints')
    assert paints, 'the browser reported no paint'
    return paints[-1]


def pressed(page, control, shown):
    """Presses the control, waits for what it shows, and says how long the slowest part of the press waited for a paint."""
    control.click()
    expect(shown).to_be_visible(timeout=PAGE_LOAD_MS)
    page.evaluate(PAINTED)
    presses = page.evaluate('window.__presses')
    assert presses, 'the browser reported no press'
    return max(presses)


def within_budget(record_property, page, address, content, control, shown):
    page.add_init_script(f'({WATCH})()')
    paints, presses = zip(*((opened(page, address, content), pressed(page, control, shown)) for _ in range(TIMES)))
    for name, taken in (('lcp', paints), ('inp', presses)):
        record_property(f'{name}_ms', round(median(taken)))
        record_property(f'{name}_ms_each', ' '.join(f'{ms:.0f}' for ms in taken))
    assert median(paints) < LCP_MS and median(presses) < INP_MS, (
        f'largest paint {[round(ms) for ms in paints]} (middle under {LCP_MS}), first press {[round(ms) for ms in presses]} (middle under {INP_MS})')


@pytest.mark.parametrize('size', ['l', 'xl'])
def test_the_new_rules_page_opens_and_shows_a_rule_within_its_budget(browser, live_server, h, record_property, size):  # noqa: F811
    synthetic = seed_synthetic(h, size)
    flag(h, legacy=False)
    lines = {rule['id']: len(rule['lines']) for rule in (p['definition']['rule'] for p in synthetic.snapshot()['policies'])
             if rule['kind'] == 'catalogue'}
    longest = max(lines, key=lines.get)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        item = f'.wr-item[data-rule="{longest}"]'
        record_property('lines', lines[longest])
        within_budget(record_property, page, f'{live_server}/#rules?look=new', page.locator(f'{item}:not([aria-current])'),
                      page.locator(item), page.locator(f'.wr:has({item}[aria-current=true]) .wr-rule .wr-card').first)
    finally:
        context.close()


def test_the_new_day_view_opens_and_shows_a_session_within_its_budget(browser, live_server, h, department, record_property):  # noqa: F811
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        sessions = page.locator('#schedule-view:not([data-reading]) .wl-session[data-session]')
        within_budget(record_property, page, f"{live_server}/#schedule/day/2026-10-14?edit={department['id']}&look=new", sessions.first,
                      sessions.first.locator('button').first, page.locator('.wk-panel').first)
        record_property('sessions', sessions.count())
    finally:
        context.close()


# Clocked installs Playwright's virtual performance.now(). Native marks and resource entries
# share Chromium's navigation time origin. Stop at visible DOM, before Playwright's next poll.
WATCH_DOM = """(selector, click = true) => {
  const now = () => new PerformanceMark('sample').startTime;
  window.sample = null;
  function watch(start) {
    const observer = new MutationObserver(() => {
      const node = document.querySelector(selector);
      if (!node?.getClientRects().length || !node.checkVisibility({visibilityProperty: true})) return;
      observer.disconnect();
      window.sample = {start, end: now()};
    });
    observer.observe(document, {subtree: true, childList: true,
      attributeFilter: ['data-loaded-view', 'data-reading', 'aria-busy', 'hidden']});
  }
  if (click) window.addEventListener('click', () => watch(now()), {once: true, capture: true});
  else {
    const entries = [];
    const resources = new PerformanceObserver(list => entries.push(...list.getEntries()));
    resources.observe({type: 'resource', buffered: true});
    window.timings = () => [...entries, ...resources.takeRecords()];
    watch(0);
  }
}"""


def visible_ms(page, selector):
    expect(page.locator(selector).first).to_be_visible(timeout=PAGE_LOAD_MS)
    sample = page.wait_for_function('() => window.sample', timeout=PAGE_LOAD_MS).json_value()
    assert sample['end'] > sample['start']
    return round(sample['end'] - sample['start'], 1)


def cold_resources(page, name, record_property):
    """One snapshot for scripts and Rules reads: timings() drains pending observer records."""
    metrics = page.evaluate("""rules => {
      const end = window.sample.end;
      const entries = window.timings().filter(r => r.responseEnd <= end).map(r => [r, new URL(r.name)]);
      const metrics = {scripts: entries.filter(([, url]) => url.pathname.endsWith('.js')).length};
      if (!rules) return metrics;

      // Keep URLs here. Count every completed attempt, reporting phases for the last to finish.
      const reads = entries.filter(([, url]) => url.origin === location.origin && url.pathname.startsWith('/api/'));
      const ms = n => Math.round(n * 10) / 10;
      function read(key, path, matches = () => true, detail = false) {
        const hits = reads.filter(([, url]) => url.pathname === path && matches(url.searchParams));
        metrics[key + '_count'] = hits.length;
        if (!hits.length) return 0;
        const [last] = hits.reduce((a, b) => a[0].responseEnd > b[0].responseEnd ? a : b);
        metrics[key + '_response_end_ms'] = ms(last.responseEnd);
        if (detail) {
          metrics[key + '_start_ms'] = ms(last.startTime);
          metrics[key + '_request_start_ms'] = ms(last.requestStart);
          metrics[key + '_response_start_ms'] = ms(last.responseStart);
          metrics[key + '_encoded_bytes'] = last.encodedBodySize;
        }
        return last.responseEnd;
      }
      // Boot, store.ready and the live list are awaited. This gap includes any other work before visibility.
      const live = q => !q.has('workspace_id') && !q.has('baseline_id');
      const lastData = Math.max(
        read('me', '/api/me'), read('pulse', '/api/pulse'), read('leave_types', '/api/leave-types'),
        read('catalogues_full', '/api/catalogues', q =>
          !['active_only', 'boot', 'counts_only', 'include', 'known'].some(k => q.has(k)), true),
        read('tree_views', '/api/table-views', q => q.get('table') === 'rule-tree', true),
        read('catalogue', '/api/rules/catalogue', live, true),
        read('questions', '/api/rules-explained', q =>
          live(q) && q.get('group_by') === 'question' && !q.has('rule_ids'), true));
      metrics.data_to_visible_ms = ms(end - lastData);
      read('catalogues_active', '/api/catalogues', q => q.get('active_only') === 'true', true);
      read('directory', '/api/directory');
      read('capabilities', '/api/policies/capabilities');
      read('floors', '/api/organisation/compliance-floors');
      read('conversions', '/api/rules/catalogue/conversions');
      return metrics;
    }""", name == 'rules')
    for key, value in metrics.items():
        record_property(f'cold_{name}_{key}', value)
    assert metrics['scripts'] > 0
    if name == 'rules':
        for key in ('catalogue', 'questions'):
            assert metrics[f'{key}_count'] > 0, key
            assert 0 < metrics[f'{key}_start_ms'] <= metrics[f'{key}_response_end_ms'], key
        assert metrics['data_to_visible_ms'] >= 0


def assign_twice(page, targets, record_property):
    """Time from the actual clicks. Report redraws too, including a fallback that keeps zero cells."""
    put = '.wg-bench .wg-pbody:not([aria-busy=true]) button.wg-put[aria-label^="Put "]'
    saved = {}
    for index, shift in enumerate(targets, 1):
        gap = page.locator(f'.wk-grid .pchip.gap[data-shift="{shift}"]').first
        expect(page.locator(put)).to_have_count(0)
        page.evaluate(WATCH_DOM, put)
        gap.click()
        record_property(f'tray_{index}_ms', visible_ms(page, put))
        button = page.locator(put).first
        person = button.evaluate("b => b.closest('[data-bench-person]').dataset.benchPerson")
        # The optimistic Saving pill has no assignment id. Wait for this person's committed chip.
        chip = f'.wk-grid .pchip[data-assignment][data-shift="{shift}"][data-person="{person}"]'
        page.evaluate("""() => {
          const view = document.querySelector('#schedule-view');
          window.beforeSave = {view, cells: [...view.querySelectorAll('.wk-cell[data-session]')]};
        }""")
        page.evaluate(WATCH_DOM, chip)
        with page.expect_response(lambda r: r.url.endswith('/api/commands') and
                                  r.request.post_data_json['kind'] == 'shift.update', timeout=60000) as response:
            button.click()
        assert response.value.ok
        record_property(f'save_{index}_ms', visible_ms(page, chip))
        reads_settled(page)
        result = page.evaluate("""() => {
          const {view, cells} = window.beforeSave;
          const reply = window.timings().find(r => r.startTime >= window.sample.start &&
            new URL(r.name).pathname === '/api/commands');
          return {same: view === document.querySelector('#schedule-view'), total: cells.length,
                  response_to_dom_ms: reply && Math.round((window.sample.end - reply.responseEnd) * 10) / 10,
                  kept: cells.filter(c => c.isConnected).length};
        }""")
        assert result['total'] > 1
        assert result.get('response_to_dom_ms', -1) >= 0, result
        for key, value in result.items():
            record_property(f'save_{index}_{key}', value)
        saved[shift] = person
        everyone = page.locator('.wg-bench').get_by_role('button', name='Everyone', exact=True)
        if everyone.is_visible():
            everyone.click()
    return saved


@pytest.mark.parametrize('size', ['s', 'm', 'l'])
def test_golden_clinic_routes_and_consecutive_saves(browser, live_server, h, record_property, size):  # noqa: F811
    """Fresh signed-in contexts (browser cold, server shared), then two edits in the same Week."""
    flag(h, legacy=False)
    clinic = seed_synthetic(h, size, 'clinic', seed=0)
    draft = checked(h, clinic.receipt['workspace'])
    sessions = clinic.sessions()
    assert len(sessions) == clinic.spec['session_count']
    record_property('sessions', len(sessions))
    # Wednesday has two places so the next edit also exercises leaving the filtered People tray.
    targets = [sessions['clinic-0-mid', day(offset)]['id'] for offset in (2, 3)]
    auth = storage_state(live_server, h.client('coordinator').cookies, harness=h, role='coordinator')
    assert auth is not None
    grid = '#schedule-view:not([data-reading])'
    edit = f"{day(2)}?edit={draft['id']}&look=new"
    routes = [
        ('month', f'schedule/month/{edit}', f'{grid} .wl-month .wl-line[data-session]'),
        ('people_days', f'schedule/people/{edit}', f'{grid} .people-grid [data-row-person]'),
        ('settings', 'configuration', '.setup-steps'),
        ('requests', 'requests', '.requests .dt-body[aria-busy=false]'),
        ('rules', 'rules?look=new', '.wr-item[data-rule]'),
        ('people', 'people', 'tbody tr[data-row]'),
        ('home', 'home', '.home-needs :is(.home-needs-list, .home-clear)'),
        ('week', f'schedule/week/{edit}', f'{grid} .wk-grid .pchip.gap[data-shift="{targets[0]}"]'),
    ]
    for name, route, content in routes:
        selector = f'#main[data-loaded-view="{loaded_page(route)}"] {content}'
        context = new_context(browser, storage_state=auth, todays_look=False)
        try:
            context.add_init_script(f'({WATCH_DOM})({json.dumps(selector)}, false)')
            page = open_app(context, live_server, route)
            record_property(f'cold_{name}_ms', visible_ms(page, selector))
            cold_resources(page, name, record_property)
            expect(page.locator('#main [role=alert]')).to_have_count(0)
            if name == 'week':
                reads_settled(page)
                saved = assign_twice(page, targets, record_property)
        finally:
            context.close()
    actual = {s['id']: [p['person_id'] for p in s['participants']] for s in h.detail(draft)['shifts']}
    for shift in targets:
        assert actual[shift] == [saved[shift]]
