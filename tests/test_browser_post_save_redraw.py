"""Browser CDP regression test for issue #4496:
Repeated single-session saves on Week and Month schedules must:
1. Keep `#schedule-view` and untouched sibling DOM nodes in place (exact `===` identity).
2. Mutate O(1) DOM nodes per save rather than tearing down and rebuilding the whole grid.
3. Update the edited session cell/card to the newly saved participant and advance `#schedule-view.__drawRev`.
4. Keep post-GC DOM node and event-listener counts bounded across repeated saves with zero leaked `.wg-bench` /
   `.wk-panel` / `PointerEvent` detached retainers (deterministic counts, not wall-clock budgets).
"""
import pytest
from playwright.sync_api import expect

from scripts.golden_department import day

from .heap_paths import detached_paths, snapshot
from .synthetic_departments import seed_synthetic
from .test_browser import PAGE_LOAD_MS, browser, live_server, reads_settled, sign_in  # noqa: F401
from .test_browser_check_status_next_editor import FIRST, choose, drawn, month, open_editor, save
from .test_browser_schedule import at, checked

pytestmark = pytest.mark.browser


@pytest.mark.parametrize('layout', ['week', 'month'])
def test_repeated_saves_patch_in_place_without_dom_or_listener_growth(browser, live_server, h, layout):
    """Four consecutive single-session saves patch only the affected slot/day and leave zero leaked listeners or benches."""
    w, targets, names = month(h, 60)
    context, page = sign_in(
        browser, live_server, 'coordinator',
        viewport={'width': 1440, 'height': 1000},
        route=f"schedule/{layout}/{FIRST}?edit={w['id']}",
        todays_look=False,
    )
    cdp = context.new_cdp_session(page)
    cdp.send('Performance.enable')
    try:
        shift, trainee, sup2 = targets[0]
        # Find an untouched sibling target on a DIFFERENT day so its day card / grid cell stays untouched.
        detail = h.detail(w)
        by_id = {s['id']: s for s in detail['shifts']}
        edited_day = by_id[shift]['start'][:10]
        untouched = next(t[0] for t in targets[1:] if by_id[t[0]]['start'][:10] != edited_day)
        orig = next(
            p['supervisor_person_id']
            for p in by_id[shift]['participants']
            if p['person_id'] == trainee
        )

        # Not wait_for: Playwright then keeps a handle to the element, and so the whole grid it was drawn in.
        expect(page.locator(drawn(shift)).first).to_be_visible(timeout=30000)

        # Open the first editor so the one-time window-draft -> whole-draft load settles before we capture DOM refs.
        first_box = open_editor(page, targets[0])

        # Capture exact DOM references to #schedule-view and an untouched sibling node before any saves.
        page.evaluate(
            """([layout, untouchedId]) => {
              window.__viewRef = document.querySelector('#schedule-view');
              window.__siblingRef = layout === 'month'
                ? [...document.querySelectorAll('#schedule-view .wl-day')].find(c => c.querySelector(`[data-session~="${untouchedId}"]`))
                : document.querySelector(`#schedule-view .wk-cell[data-session~="${untouchedId}"]`);
              window.__mut = {added: 0, removed: 0};
              const main = document.querySelector('#main');
              const countTree = n => n.nodeType === 1 ? 1 + n.querySelectorAll('*').length : 0;
              new MutationObserver(records => {
                for (const r of records) {
                  for (const n of r.addedNodes) window.__mut.added += countTree(n);
                  for (const n of r.removedNodes) window.__mut.removed += countTree(n);
                }
              }).observe(main, {childList: true, subtree: true});
            }""",
            [layout, untouched],
        )
        assert page.evaluate('() => Boolean(window.__viewRef && window.__siblingRef)')

        def gc_metrics(advance_ms: int = 0):
            if advance_ms:
                page.clock.run_for(advance_ms)
            for _ in range(3):
                cdp.send('HeapProfiler.collectGarbage')
            m = {x['name']: x['value'] for x in cdp.send('Performance.getMetrics')['metrics']}
            return {'nodes': int(m.get('Nodes', 0)), 'listeners': int(m.get('JSEventListeners', 0))}

        base = gc_metrics(16000)
        revs = [page.evaluate('() => document.querySelector("#schedule-view")?.__drawRev || 0')]
        muts = []

        for i in range(4):
            box = first_box if i == 0 else open_editor(page, targets[0])
            expected_sup = names[sup2 if i % 2 == 0 else orig]
            choose(page, box, expected_sup)
            page.evaluate('() => { window.__mut.added = 0; window.__mut.removed = 0; }')
            save(page)
            expect(page.locator('#toast-tray .toast').filter(has_text='Session saved').first).to_be_visible(timeout=30000)
            muts.append(page.evaluate('() => ({...window.__mut})'))
            revs.append(page.evaluate('() => document.querySelector("#schedule-view")?.__drawRev || 0'))

            # Exact DOM identity preserved on #schedule-view and untouched sibling cell/card.
            same_view = page.evaluate('() => document.querySelector("#schedule-view") === window.__viewRef && window.__viewRef.isConnected')
            same_sibling = page.evaluate('() => window.__siblingRef.isConnected')
            assert same_view, f'save {i+1}: #schedule-view was replaced instead of patched in place'
            assert same_sibling, f'save {i+1}: untouched sibling DOM node was detached'

            # Dismiss toast so the next save starts cleanly.
            for b in page.locator('#toast-tray .toast .toast-close').all():
                b.click()

        # Every save advanced drawRev.
        assert len(set(revs)) == 5, f'Expected 5 distinct drawRevs across 4 saves, got {revs}'
        # After the initial full render, each single-session save mutates O(1) nodes (well below full grid rebuild).
        for idx, m in enumerate(muts, start=1):
            assert m['added'] < 450 and m['removed'] < 450, f'save {idx} mutated too many DOM nodes: {m}'

        # Clear test handles so heap snapshot reflects only app-held retainers.
        page.evaluate('() => { window.__viewRef = null; window.__siblingRef = null; }')
        after = gc_metrics(20000)
        paths = detached_paths(snapshot(cdp), top=None)  # every path: a leak can be far from the biggest
        leaked_retainers = [
            p for p, _ in paths['holders']
            if 'wg-pbody' in p or 'wg-bench' in p or 'wk-panel' in p or 'PointerEvent' in p
        ]
        assert leaked_retainers == [], f'Detached bench/panel/PointerEvent retainers leaked ({len(leaked_retainers)} paths): {leaked_retainers[:4]}'
        # Listener count stays bounded (on main, repeated saves + detached grids grew listeners by >550 across 4 saves).
        assert after['listeners'] - base['listeners'] < 350, (
            f'Excessive post-GC listener growth across 4 saves: base={base} after={after}'
        )
    finally:
        cdp.detach()
        context.close()


def test_consecutive_bench_assigns_across_everyone_and_name_collision_patch_in_place(browser, live_server, h):
    """Three consecutive click-assign edits through .wg-bench—including clicking 'Everyone' between edits and
    assigning a person whose surname disambiguates an untouched shift—must stay on the in-place DOM patch path."""
    import re

    a, b, _ = h.seed['people']
    # Create a pair with matching first initial + surname so assigning the second triggers short-name disambiguation
    # on an untouched shift in the same week.
    def add_person(display_name: str) -> str:
        pid = h.configure('people', {'display_name': display_name})['record']['id']
        h.command('coordinator', 'membership.create', {'person_id': pid, 'starts_on': '2020-01-01', 'category_id': h.seed['category']})
        h.command('credentialer', 'eligibility.create', {'person_id': pid, 'service_id': h.seed['services'][0], 'starts_on': '2020-01-01'})
        return pid

    sam = add_person('Sam Khan')
    add_person('Sara Khan')
    # Multi-place duty type so after edit 0 an open place remains and 'Everyone' is visible in .wg-bench.
    two_place = h.configure(
        'assignment_types',
        {'name': 'Dual Clinic', 'starts_on': '2020-01-01', 'definition': {'requirements': [{'minimum': 2}]}},
    )['record']['id']

    d = h.workspace('Bench Patch Draft', '2026-10-12', '2026-10-19')
    d = h.shift(d, *at(12), people=[sam])['workspace']
    d = h.shift(d, *at(13), people=[a])['workspace']
    d = h.shift(d, *at(14), people=[b])['workspace']
    d = h.shift(d, *at(15), people=[], typ=two_place)['workspace']
    d = h.shift(d, *at(16), people=[])['workspace']
    d = h.shift(d, *at(17), people=[])['workspace']
    d = checked(h, d)
    by_day = {s['start'][:10]: s['id'] for s in h.detail(d)['shifts']}
    dual_id, gap1_id, gap2_id = by_day['2026-10-15'], by_day['2026-10-16'], by_day['2026-10-17']

    context, page = sign_in(
        browser, live_server, 'coordinator',
        viewport={'width': 1440, 'height': 960},
        route=f"schedule/week/2026-10-12?edit={d['id']}&look=new",
        todays_look=False,
    )
    try:
        page.locator('#schedule-view [data-session]').first.wait_for(timeout=30000)
        page.locator('.wg-bench').wait_for(timeout=30000)
        expect(page.locator(f'#schedule-view .wk-grid .pchip.gap[data-shift="{dual_id}"]').first).to_be_visible(timeout=30000)

        bench = page.locator('.wg-bench')
        # Edit 0: click 2-place gap, assign anyone, then explicitly click 'Everyone' in .wg-bench.
        # Edit 1: click next gap, search & assign 'Sara Khan' (triggers short-name disambiguation on Sam Khan!).
        # Edit 2: click final gap, assign anyone.
        targets = [(dual_id, None), (gap1_id, 'Sara Khan'), (gap2_id, None)]
        for idx, (shift_id, pick_name) in enumerate(targets):
            gap = page.locator(f'#schedule-view .wk-grid .pchip.gap[data-shift="{shift_id}"]').first
            gap.click()
            put = bench.locator('button.wg-put')
            expect(put.first).to_be_visible(timeout=30000)
            if pick_name:
                search = bench.locator('.wg-find')
                search.fill(pick_name)
                row_put = bench.locator('[data-bench-person]').filter(has_text=pick_name).locator('button.wg-put').first
                expect(row_put).to_be_visible(timeout=30000)
                target_btn = row_put
            else:
                target_btn = put.first

            page.evaluate(
                """() => {
                  const view = document.querySelector('#schedule-view');
                  const nodes = [...document.querySelectorAll('#schedule-view [data-session]')];
                  window.__benchPatch = {view, nodes, rev: view?.__drawRev || 0};
                }"""
            )
            target_btn.click()
            page.wait_for_function(
                "() => (document.querySelector('#schedule-view')?.__drawRev || 0) > window.__benchPatch.rev",
                timeout=30000,
            )
            res = page.evaluate(
                """() => {
                  const view = document.querySelector('#schedule-view');
                  return {
                    sameView: view === window.__benchPatch.view && view.isConnected,
                    kept: window.__benchPatch.nodes.filter(n => n.isConnected).length,
                    total: window.__benchPatch.nodes.length,
                    revBefore: window.__benchPatch.rev,
                    revAfter: view?.__drawRev || 0,
                    gridText: view?.textContent || '',
                  };
                }"""
            )
            assert res['sameView'], f'edit {idx}: #schedule-view was replaced instead of patched in place: {res}'
            assert res['kept'] >= res['total'] - 2 and res['kept'] > 0, (
                f'edit {idx}: expected untouched [data-session] nodes preserved, got {res["kept"]}/{res["total"]}'
            )
            if pick_name == 'Sara Khan':
                assert 'Sam Khan' in res['gridText'] and 'Sara Khan' in res['gridText'], (
                    'Disambiguated short names must update in place on both Sam Khan and Sara Khan'
                )

            everyone = bench.get_by_role('button', name='Everyone')
            if idx == 0:
                expect(everyone).to_be_visible(timeout=15000)
                everyone.click()
                expect(bench.get_by_text(re.compile(r'^People$'))).to_be_visible(timeout=15000)
            elif everyone.count() > 0 and everyone.first.is_visible():
                everyone.first.click()
    finally:
        context.close()


# Observe the mounted Week's own two-phase patch. Clocked virtualizes performance.now(), but
# PerformanceMark reads Chromium's clock. Neither interval spans the async gap between calls.
MEASURE_WEEK_PATCH = """async ([shift, sibling]) => {
  const {getSchedulePatcher, registerSchedulePatcher} = await window.importBundle('schedule_patch.js');
  const view = document.querySelector('#schedule-view'), root = view.querySelector(':scope > .wk');
  const patch = getSchedulePatcher(root);
  if (!patch) throw new Error('No live Week patcher');
  const cell = id => root.querySelector(`.wk-cell[data-session~="${id}"]`);
  const gap = id => cell(id)?.querySelector(`.pchip.gap[data-shift="${id}"]`);
  const edited = cell(shift), untouched = cell(sibling), otherGap = gap(sibling);
  if (!gap(shift) || !otherGap || edited === untouched) throw new Error('Expected two separate open sessions');
  const assignment = () => cell(shift)?.querySelector(`.pchip[data-shift="${shift}"][data-assignment]`);
  const now = () => new PerformanceMark('week-patch').startTime;
  let sample = null;
  registerSchedulePatcher(root, input => {
    if (!input.dryRun || !input.planOut || sample) return patch(input);
    const start = now();
    const prepared = patch(input);
    const prepareMs = now() - start;
    const commit = input.planOut.commit;
    if (prepared && commit) input.planOut.commit = () => {
      // Ignore unrelated patches and the optimistic pill, which has no assignment ID.
      const pending = !assignment();
      const begin = now();
      const applied = commit();
      const commitMs = now() - begin;
      const chip = assignment();
      if (applied && pending && chip) sample = {
        prepareMs, commitMs, assignment: chip.dataset.assignment, person: chip.dataset.person,
      };
      return applied;
    };
    return prepared;
  });
  return () => ({
    sample,
    sameView: view === document.querySelector('#schedule-view') && root === view.querySelector(':scope > .wk'),
    sameSibling: untouched.isConnected && cell(sibling) === untouched && gap(sibling) === otherGap,
  });
}"""


@pytest.mark.wall_benchmark
@pytest.mark.parametrize('size', ['s', 'm', 'l'])
def test_golden_clinic_week_patch(browser, live_server, h, record_property, size):
    """One real assignment per size. Report synchronous grid work only, excluding response handling and paint."""
    clinic = seed_synthetic(h, size, 'clinic', seed=0)
    draft = checked(h, clinic.receipt['workspace'])
    sessions = clinic.sessions()
    assert len(sessions) == clinic.spec['session_count']
    shift, sibling = (sessions['clinic-0-mid', day(offset)]['id'] for offset in (3, 2))
    context, page = sign_in(browser, live_server, 'coordinator', todays_look=False,
                            route=f"schedule/week/{day(3)}?edit={draft['id']}&look=new")
    try:
        grid = page.locator('#schedule-view .wk-grid')
        grid.locator(f'.pchip.gap[data-shift="{shift}"]').first.click(timeout=PAGE_LOAD_MS)
        put = page.locator('.wg-bench .wg-pbody:not([aria-busy=true]) button.wg-put[aria-label^="Put "]').first
        expect(put).to_be_visible(timeout=PAGE_LOAD_MS)
        # Opening the tray can replace the initial window with the whole draft.
        reads_settled(page)
        person = put.evaluate("b => b.closest('[data-bench-person]').dataset.benchPerson")
        read = page.evaluate_handle(MEASURE_WEEK_PATCH, [shift, sibling])
        put.click()
        chip = grid.locator(f'.pchip[data-shift="{shift}"][data-person="{person}"][data-assignment]')
        expect(chip).to_be_visible(timeout=PAGE_LOAD_MS)
        reads_settled(page)
        result = read.evaluate('read => read()')
        assert result['sameView'] and result['sameSibling'], result
        sample = result['sample']
        assert sample and sample['person'] == person, result
        saved = next(s for s in h.detail(draft)['shifts'] if s['id'] == shift)
        assert [(p['person_id'], p['id']) for p in saved['participants']] == [(person, sample['assignment'])]
        expect(chip).to_have_attribute('data-assignment', sample['assignment'])
        assert sample['prepareMs'] >= 0 and sample['commitMs'] >= 0, sample
        record_property('sessions', len(sessions))
        record_property('week_patch_prepare_ms', sample['prepareMs'])
        record_property('week_patch_commit_ms', sample['commitMs'])
    finally:
        context.close()
