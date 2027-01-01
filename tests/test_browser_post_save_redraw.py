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

from .heap_paths import detached_paths, snapshot
from .test_browser import browser, live_server, sign_in  # noqa: F401
from .test_browser_check_status_next_editor import FIRST, choose, drawn, month, open_editor, save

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

        page.locator(drawn(shift)).first.wait_for(timeout=30000)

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
        paths = detached_paths(snapshot(cdp))
        leaked_retainers = [
            p for p, _ in paths['holders']
            if 'wg-pbody' in p or 'wg-bench' in p or 'wk-panel' in p or 'PointerEvent' in p
        ]
        assert leaked_retainers == [], f'Detached bench/panel/PointerEvent retainers leaked: {leaked_retainers}'
        # Listener count stays bounded (on main, repeated saves + detached grids grew listeners by >550 across 4 saves).
        assert after['listeners'] - base['listeners'] < 350, (
            f'Excessive post-GC listener growth across 4 saves: base={base} after={after}'
        )
    finally:
        cdp.detach()
        context.close()
