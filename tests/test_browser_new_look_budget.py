"""The new Rules page and the new Schedule's Day view within DESIGN.md's page budgets on a large department: the largest
part of the page is painted within 2.5 s of loading its address, and the first press is answered within 200 ms. Both are
the browser's own figures (largest-contentful-paint, event timing), taken five times; the middle one counts. There is no
allowance for a slow machine: the nightly report gives the machine's own speed beside a failure.

The six-month staffing journey reports individual click times against nightly history, without a fixed budget."""
from datetime import date, timedelta
from itertools import cycle, pairwise
from statistics import median
from time import perf_counter

import pytest
from playwright.sync_api import expect
from sqlalchemy import func, insert, select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.schemas import SeriesDefinition
from packages.domain.conditions import active_rules
from packages.domain.time import local_midnight

from .conftest import TEST_ZONE
from .synthetic_departments import seed_synthetic
from .test_browser import PAGE_LOAD_MS, browser, drawn_duty, live_server, reads_settled, sign_in  # noqa: F401
from .test_browser_frontend_budget import department  # noqa: F401 -- a fixture
from .test_browser_rule_catalogue import flag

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


def staffing_inputs(h, people, start, end):
    """Keep all series defaults available. Four other candidates are restricted each morning and 16 are on leave."""
    from .test_backend_reads_scale import insert_read_policies
    from .test_rule_map import rule

    # Defaults 0–79 work in history, 0–31 and 80 in the draft. The weekly limits allow their 28-hour weeks.
    data = {'workspace': h.seed}
    policies = [rule(data, 'Rest between duties', {'kind': 'min_rest', 'hours': 11}),
                rule(data, 'Weekly hours', {'kind': 'max_hours', 'hours': 40, 'window': 'week'})]
    policies += [rule(data, f'Weekly hours {i}', {'kind': 'max_hours', 'hours': 30 + i % 10, 'window': 'week'},
                      {'person_id': person}) for i, person in enumerate(people[32:49])]
    policies += [rule(data, f'Morning restriction {i}', {'kind': 'restriction'},
                      {'person_id': person, 'weekdays': [i % 7], 'end_time': '12:00'})
                 for i, person in enumerate(people[81:109])]
    insert_read_policies(h, policies)

    # Rotate through a separate pool so leave and restrictions always block distinct candidates.
    pool = cycle(people[109:])
    leave = []
    for day in range((end - start).days):
        on = local_midnight(start + timedelta(days=day), TEST_ZONE)
        leave.extend({'person_id': next(pool), 'department_id': h.seed['department_id'],
                      'kind': 'recorded_leave', 'private_reason': 'Synthetic leave', 'recorded_by': h.seed['identities']['coordinator'],
                      'start': on, 'end': on + timedelta(days=1)} for _ in range(16))
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(insert(m.Availability), leave)
        db.get(m.Organisation, h.seed['organisation_id']).availability_revision += 1


def six_month_rota(h, record_property):
    """March–May published, June–August in one draft. The API expands and checks every session."""
    from .test_pending_edit_delta_bounds import extra_people, single_clinic
    from .unit_seed import fast_publish

    people = extra_people(h, 260 - len(h.seed['people']), h.seed['people'][0])
    duty, hall = single_clinic(h, staff=2)
    # Forty staffed daily sessions for history. The draft uses sixteen plus a four-week series short one person.
    start, end = date(2027, 3, 1), date(2027, 9, 1)
    staffing_inputs(h, people, start, end)
    series = []
    with transaction(h.app.state.engine, write=True) as db:
        for i in range(41):
            gap = i == 40
            definition = SeriesDefinition(timezone=TEST_ZONE, anchor=start, service_ids=h.seed['services'][:1],
                days=[{'weekday': d, 'start_time': '08:00', 'end_time': '12:00'} for d in range(7)],
                default_person_ids=people[2 * i:2 * i + (1 if gap else 2)], usual_assignees_fixed=False)
            series.append(m.uid())
            db.add(m.RecurringSeries(id=series[-1], department_id=h.seed['department_id'], name=f'Synthetic {i}',
                assignment_type_id=duty, location_id=hall, starts_on=start, ends_on=date(2027, 6, 29) if gap else None,
                definition=definition.model_dump(mode='json')))

    def create(first, last, ids):
        return h.command('coordinator', 'workspace.create', {'name': f'Synthetic {first}', 'starts_on': first,
            'ends_on': last, 'series_ids': ids}, hydrate_validation=False)['workspace']

    months = ['2027-03-01', '2027-04-01', '2027-05-01', '2027-06-01']
    for first, last in pairwise(months):
        fast_publish(h, create(first, last, series[:40]))
    w = create(months[-1], end.isoformat(), [*series[:16], series[-1]])
    with transaction(h.app.state.engine) as db:
        published = [len(snapshot['shifts']) for snapshot in db.scalars(select(m.Publication.snapshot).where(
            m.Publication.department_id == h.seed['department_id'], m.Publication.current).order_by(m.Publication.starts_on))]
        leave = db.scalar(select(func.count()).select_from(m.Availability).where(
            m.Availability.department_id == h.seed['department_id'], m.Availability.kind == 'recorded_leave'))
    assert published == [1240, 1200, 1240]
    data = h.snapshot(w)
    rules = active_rules(data)
    counts = {'people': len(data['people']), 'published_sessions': sum(published), 'draft_sessions': len(data['focus_ids']),
              'recorded_leave': leave, 'active_rules': len(rules),
              'person_rules': sum(bool(p['definition']['scope'].get('person_id')) for p in rules)}
    assert counts == {'people': 260, 'published_sessions': 3680, 'draft_sessions': 1500,
                      'recorded_leave': 2944, 'active_rules': 47, 'person_rules': 45}
    # The picker loads the draft plus neighbouring dates, not all six months of leave.
    counts['snapshot_leave'] = sum(row['kind'] == 'recorded_leave' for row in data['availability'])
    assert counts['snapshot_leave'] >= 1472  # 16 per day across the 92-day draft.
    for name, value in counts.items():
        record_property(name, value)
    gaps = {s['id']: s['participants'][0]['person_id'] for s in data['shifts']
            if s.get('series_id') == series[-1] and len(s['participants']) == 1}
    assert len(gaps) == 28
    return w, gaps, counts['people'] - 1  # The colleague already on each of these sessions is excluded.


# Capture the actual click, excluding Playwright's scroll and actionability checks. A held answer is inert while busy.
# Only the final result has Show all, even when a provisional page already offers people who can take the place.
WATCH_CLICK = """assigning => {
  window.__clickTimes = {};
  addEventListener('click', () => {
    const start = performance.now(), times = window.__clickTimes;
    const frame = () => {
      const grid = document.querySelector('.wg-pbody:not([aria-busy=true])');
      if (assigning) {
        if (document.querySelector('.wg-done')?.checkVisibility()) times.confirmed = performance.now() - start;
      } else if (grid?.querySelector('button.wg-put:not(.warn):enabled')?.checkVisibility()) {
        times.usable ??= performance.now() - start;
        if (grid.querySelector('.wg-wait button')) times.final = performance.now() - start;
      }
      if (times.final == null && times.confirmed == null) requestAnimationFrame(frame);
    };
    requestAnimationFrame(frame);
  }, {capture:true, once:true});
}"""


def check_staffing_exclusions(h, w, selected):
    """Inspect completed worker answers outside the timed clicks. Keep only aggregate counts."""
    checked = set()
    with transaction(h.app.state.engine) as db:
        results = db.scalars(select(m.Job.result).where(m.Job.workspace_id == w['id'], m.Job.kind == 'fill_options',
                                                       m.Job.status == 'succeeded'))
        for result in results:
            if result['shift_id'] not in selected:
                continue
            blocked = [{f['code'] for f in c['findings'] if f['severity'] == 'error'}
                       for c in result['candidates'] if c['status'] == 'blocked']
            assert sum('UNAVAILABLE' in codes for codes in blocked) == 16
            assert sum('RESTRICTION' in codes for codes in blocked) == 4
            checked.add(result['shift_id'])
    assert checked == selected


def test_six_month_availability_and_assignment(browser, h, request, tmp_path, record_property):
    from .test_browser_autoschedule_liveness import DESKTOP, RealWorker
    from .test_draft_edit_scale import same_check, stored, whole_check

    w, open_places, candidate_count = six_month_rota(h, record_property)
    h.live_worker = True
    origin = request.getfixturevalue('live_server')
    context, page = sign_in(browser, origin, 'coordinator', DESKTOP, todays_look=False)
    worker = RealWorker(tmp_path, held=False)
    try:
        worker.until(page, 'worker ready', lambda: page.request.get(origin + '/health/service').ok)
        # Start with a fresh document so a worker probe from before startup cannot select the synchronous path.
        page.goto('about:blank')
        page.goto(f"{origin}/#schedule/week/{w['starts_on']}?edit={w['id']}&look=new")
        grid = page.locator('#schedule-view:not([data-reading]) .wk-grid')
        gaps = grid.locator('button.pchip.gap[data-shift]')
        expect(gaps.nth(1)).to_be_visible(timeout=PAGE_LOAD_MS)
        first, other = (gaps.nth(i).get_attribute('data-shift') for i in range(2))
        assert first != other and {first, other} <= open_places.keys()
        bench = page.locator('.wg-bench')
        asked = []
        page.on('response', lambda r: asked.append((r.request.post_data_json['shift_id'], r.status))
                if '/api/planner/fill-options' in r.url and r.request.method == 'POST' else None)
        for label, shift in [('first', first), ('repeat', first), ('different', other)]:
            page.evaluate(WATCH_CLICK, False)
            grid.locator(f'button.pchip.gap[data-shift="{shift}"]').click()
            all_people = bench.get_by_role('button', name=f'Show all {candidate_count}', exact=True)
            expect(all_people).to_be_visible(timeout=PAGE_LOAD_MS)
            times = page.wait_for_function('() => window.__clickTimes.final != null && window.__clickTimes',
                                           timeout=PAGE_LOAD_MS).json_value()
            for stage in ('usable', 'final'):
                record_property(f'{label}_{stage}_ms', times[stage])
            if shift == first:
                bench.get_by_role('button', name='Everyone', exact=True).click()
                expect(bench.locator('.wg-put')).to_have_count(0)
        assert (first, 202) in asked and (other, 202) in asked, asked

        check_staffing_exclusions(h, w, {first, other})

        put = bench.locator('button.wg-put:not(.warn)').first
        person = put.evaluate("b => b.closest('[data-bench-person]').dataset.benchPerson")
        page.evaluate(WATCH_CLICK, True)
        put.click()
        done = bench.locator('.wg-done')
        expect(done).to_contain_text('added to', timeout=PAGE_LOAD_MS)
        times = page.wait_for_function('() => window.__clickTimes.confirmed != null && window.__clickTimes',
                                       timeout=PAGE_LOAD_MS).json_value()
        record_property('assignment_confirmed_ms', times['confirmed'])
        expect(done).to_contain_text('Every place is filled', timeout=PAGE_LOAD_MS)
        assigned = drawn_duty(grid, other, person)
        expect(assigned).to_be_visible()
        reload_started = perf_counter()
        page.reload()
        expect(assigned).to_be_visible(timeout=PAGE_LOAD_MS)
        record_property('reload_ms', round((perf_counter() - reload_started) * 1000))
        expect(grid.locator(f'.pchip.gap[data-shift="{other}"]')).to_have_count(0)
        expect(grid.locator(f'.pchip.gap[data-shift="{first}"]')).to_be_visible()
        saved = next(s for s in h.detail(w)['shifts'] if s['id'] == other)
        assert sorted(p['person_id'] for p in saved['participants']) == sorted([open_places[other], person])
        assert same_check(stored(h, w), whole_check(h, w))
    finally:
        worker.kill()
        context.close()
