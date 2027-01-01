"""Golden Schedule measurements on a fixed native timeline, without a browser or server."""
import json
import subprocess

from .test_browser_new_look_budget import MONTH_TIMINGS, WATCH_DOM, WEEK_TIMINGS


def run(script):
    result = subprocess.run(['node', '-e', script], capture_output=True, text=True, check=True, timeout=10)
    return json.loads(result.stdout)


def test_script_count_does_not_consume_pending_week_entries():
    assert run("""
      const window = {}, pending = [{responseEnd: 9}];
      class PerformanceObserver {
        observe() {}
        takeRecords() { return pending.splice(0); }
      }
    """ + f"({WATCH_DOM})(null, false);" + """
      console.log(JSON.stringify([window.timings().length, window.timings().length]));
    """) == [1, 1]


def test_week_tracks_the_same_busy_skeleton_through_release_before_visibility():
    assert run("""
      let notify, tick = 12, busy = true, visible = false;
      const window = {}, skeleton = {hasAttribute: () => busy};
      const grid = {getClientRects: () => [1], checkVisibility: () => visible};
      const document = {querySelector: s => s === 'grid' ? grid : skeleton};
      class PerformanceMark { startTime = tick; }
      class PerformanceObserver { observe() {} }
      class MutationObserver {
        constructor(callback) { notify = callback; }
        observe() {}
        disconnect() {}
      }
    """ + f"({WATCH_DOM})('grid', false, true);" + """
      notify([]);
      tick = 20;
      notify([{target: grid, attributeName: 'aria-busy'}]);
      tick = 35;
      busy = false;
      notify([{target: skeleton, attributeName: 'aria-busy'}]);
      tick = 40;
      visible = true;
      notify([]);
      console.log(JSON.stringify(window.sample));
    """) == {'start': 0, 'attached': 12, 'released': 35, 'end': 40}


def test_week_counts_only_its_window_and_reports_observed_boundaries():
    full, partial, missing = run(f"const measure = {WEEK_TIMINGS};" + """
      const location = {origin: 'https://example.test'};
      const week = {draft: 'demo', first: '2027-02-28', until: '2027-03-07'};
      const range = 'start=' + week.first + '&end=' + week.until;
      const parts = '/api/workspaces/demo/parts?' + range;
      const resource = (path, responseEnd, startTime = 20) => ({
        name: location.origin + path, initiatorType: 'fetch', startTime, responseEnd
      });
      const reads = [
        resource('/api/workspaces?limit=50&offset=0', 30),
        resource('/api/workspaces/demo?view=compact', 33),
        resource('/api/schedule/sessions?' + range, 35),
        resource(parts + '&part=shifts&offset=0', 55),
        resource(parts + '&part=validation&offset=1000', 86.34),
        resource(parts + '&part=validation&offset=500', 80),
        resource(parts + '&part=validation&offset=0', 47),
      ];
      const stale = [
        resource('/api/workspaces/demo?view=schedule&wire=compact', 99),
        resource('/api/workspaces/demo?view=compact', 100.01),
        resource('/api/workspaces?offset=0', 92, 9),
        resource('/api/schedule/sessions?' + range, 19, 21),
        resource(parts.replace('demo', 'other') + '&part=shifts&offset=0', 95),
        resource(parts.replace(week.first, '2027-02-27') + '&part=validation&offset=0', 97),
        resource(parts + '&part=unknown&offset=0', 98),
        {...reads[1], name: 'https://elsewhere.test/api/workspaces/demo?view=compact'},
      ];
      const window = {sample: {start: 10, end: 100, attached: 15, released: 96},
                      timings: () => [...reads, ...stale]};
      const full = measure(week);
      reads.pop(); // Later validation pages alone cannot establish the full set of reads.
      const partial = measure(week);
      window.sample = {start: 10, end: 100};
      reads.length = 0;
      console.log(JSON.stringify([full, partial, measure(week)]));
    """)
    assert full == {
        'list_count': 1, 'list_response_end_ms': 20,
        'compact_count': 1, 'compact_response_end_ms': 23,
        'published_count': 1, 'published_response_end_ms': 25,
        'shifts_count': 1, 'shifts_response_end_ms': 45,
        'validation_count': 3, 'validation_response_end_ms': 76.3,
        'last_observed_read_to_grid_ms': 13.7,
        'skeleton_attached_ms': 5, 'skeleton_released_ms': 86,
        'assembly_ms': None, 'grid_build_ms': None, 'skeleton_added_delay_ms': None,
    }
    assert partial == {**full, 'validation_count': 2, 'last_observed_read_to_grid_ms': None}
    assert missing == {key: 0 if key.endswith('_count') else None for key in full}


MONTH_SAMPLE = f"const observe = {WATCH_DOM}, week = {WEEK_TIMINGS}, month = {MONTH_TIMINGS};" + """
  const location = {origin: 'https://example.test'}, window = {};
  const spec = {draft: 'demo', first: '2027-03-01', until: '2027-04-01', pageSize: 25};
  const range = 'start=' + spec.first + '&end=' + spec.until;
  const path = '/api/workspaces/demo';
  const read = (url, startTime, responseEnd) => ({
    name: location.origin + url, initiatorType: 'fetch', startTime, requestStart: startTime + 2,
    responseStart: startTime + 4, responseEnd, responseStatus: 200,
    transferSize: 410, encodedBodySize: 110, workerStart: 0
  });
  const page = (part, offset, start, end) =>
    read(path + '/parts?part=' + part + '&' + range + '&offset=' + offset, start, end);
  const compact = read(path + '?view=compact', 20, 60);
  const first = page('shifts', 0, 20, 50), next = page('shifts', 25, 100, 135);
  const other = [page('validation', 25, 160, 172), page('validation', 50, 155, 185),
                 page('validation', 0, 20, 145)];
  let pending;
  class PerformanceObserver {
    observe() {}
    takeRecords() { return pending.splice(0); }
  }
  function sample(rows) {
    pending = rows.slice();
    observe(null, false);
    window.sample = {start: 10, end: 240};
    const count = window.timings().length;
    return [count, week(spec), month(spec)];
  }
"""


def test_month_observes_independent_starts_even_when_response_ends_stay_fixed():
    original, earlier, tied = run(MONTH_SAMPLE + """
      const reads = [read('/api/workspaces?offset=0', 20, 85),
                     read('/api/schedule/sessions?' + range, 20, 195), compact, first, ...other];
      const at = start => sample([...reads, page('shifts', 25, start, 135)]);
      console.log(JSON.stringify([at(100), at(70), sample([compact, first,
        page('shifts', 25, 60, 135), other[2], page('validation', 25, 145, 185)])[2]]));
    """)
    assert original[:2] == earlier[:2]
    assert original[0] == 8 and original[1]['last_observed_read_to_grid_ms'] == 45
    assert original[2] == {
        'shifts_observed_gap_after_first_page_ms': 50,
        'shifts_observed_gap_after_first_page_and_compact_ms': 40,
        'validation_observed_gap_after_first_page_ms': 10,
        'validation_observed_gap_after_first_page_and_compact_ms': 10,
    }
    assert earlier[2] == {**original[2], 'shifts_observed_gap_after_first_page_ms': 20,
                          'shifts_observed_gap_after_first_page_and_compact_ms': 10}
    assert tied == {**dict.fromkeys(original[2], 0), 'shifts_observed_gap_after_first_page_ms': 10}


def test_month_rejects_uncertain_reads_and_ignores_unrelated_fetches():
    valid, unrelated, invalid, shared = run(MONTH_SAMPLE + """
      const measure = rows => sample([...rows, ...other])[2];
      const good = [compact, first, next];
      const rename = (from, to) => ({...next, name: next.name.replace(from, to)});
      const noise = [rename('example.test', 'other.test'), rename('demo', 'other'),
        rename('/parts', '/parts/other'), rename(spec.first, '2027-03-02'), rename(spec.until, '2027-04-02'),
        rename('shifts', 'edit'), {...next, initiatorType: 'script'}, {...next, startTime: 9}, {...next, startTime: 241}];
      const badPages = [
        ...['', '-25', '025', '25.0', '26', '50', '25&offset=25', '25&start=' + spec.first,
            '25&part=shifts'].map(x => rename('offset=25', 'offset=' + x)),
        ...[{transferSize: 0}, {encodedBodySize: 0}, {workerStart: 1}, {deliveryType: 'cache'},
            {responseStatus: 304}, {responseStatus: 422}, {responseStatus: undefined},
            {startTime: 59}, {requestStart: 0}, {responseStart: 99}, {responseEnd: 103},
            {responseEnd: 241}].map(patch => ({...next, ...patch}))
      ];
      const invalid = [[compact, first], [compact, next], [...good, next], [...good, first],
        [compact, {...first, transferSize: 0}, next], [...good, page('shifts', 75, 110, 135)],
        ...badPages.map(r => [compact, first, r])];
      const shared = [[first, next], [...good, compact], [first, next, {...compact, responseStatus: 500}],
        [...good, read(path + '?view=schedule&wire=compact', 180, 210)]];
      console.log(JSON.stringify([measure(good), measure([...good, ...noise]), invalid.map(measure), shared.map(measure)]));
    """)
    assert unrelated == valid
    assert valid['shifts_observed_gap_after_first_page_ms'] == 50
    assert valid['validation_observed_gap_after_first_page_ms'] == 10
    for result in invalid:
        assert result == {**valid, 'shifts_observed_gap_after_first_page_ms': None,
                          'shifts_observed_gap_after_first_page_and_compact_ms': None}
    for result in shared:
        assert result == dict.fromkeys(valid)
