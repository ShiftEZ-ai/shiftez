"""Golden Week's browser measurements on a fixed native timeline, without a browser or server."""
import json
import subprocess

from .test_browser_new_look_budget import WATCH_DOM, WEEK_TIMINGS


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
