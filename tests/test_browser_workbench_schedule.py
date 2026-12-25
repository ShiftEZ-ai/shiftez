"""The new Schedule (`?look=new`): today's Week grid in its new headings. It stays off until asked for, keeps every
control of the grid, and names a closed group's sessions that have a problem."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in  # noqa: F401

pytestmark = pytest.mark.browser


def test_new_look_is_asked_for_kept_and_left(browser, live_server, h):
    from .test_browser_schedule import october, show
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        route = f"schedule/week/2026-10-14?edit={d['id']}"
        dressed = page.locator('#schedule-view.wb-schedule .wk-grid')
        show(page, route)
        expect(page.locator('#schedule-view .wk-grid')).to_be_visible()
        expect(dressed).to_have_count(0)
        expect(page.locator('.wg-tile')).to_have_count(0)
        show(page, route + '&look=new')
        expect(dressed).to_be_visible()
        # It is kept in this browser, and every control of today's grid is on it.
        page.reload()
        expect(dressed).to_be_visible()
        expect(dressed.locator('.wk-rowhead .wg-tile').first).to_be_visible()
        expect(dressed.locator('button.pchip[data-assignment]').first).to_be_visible()
        expect(dressed.locator('input.wk-check').first).to_be_attached()
        show(page, route + '&look=today')
        expect(page.locator('#schedule-view .wk-grid')).to_be_visible()
        expect(dressed).to_have_count(0)
    finally:
        context.close()


def test_closed_group_names_the_session_to_fix_and_opens_it(browser, live_server, h):
    from .test_browser_schedule import october, show
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        grid = page.locator('#schedule-view.wb-schedule .wk-grid')
        gap = grid.locator('.pchip.gap').first
        expect(gap).to_be_visible()
        shift = gap.get_attribute('data-shift')
        for toggle in grid.locator('.wk-toggle[aria-expanded=true]').all():
            toggle.click()
        expect(gap).to_have_count(0)
        named = grid.locator(f'.wg-bad[data-shift="{shift}"]')
        expect(named).to_be_visible()
        expect(named).to_have_accessible_name(re.compile('to fix'))
        named.click()
        expect(page.locator('.wk-panel')).to_be_visible()
    finally:
        context.close()


def test_people_panel_fills_an_open_place(browser, live_server, h):
    """An open place is filled from the panel under the grid, from the server's own answers."""
    from .test_browser_schedule import october, show
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        route = f"schedule/week/2026-10-14?edit={d['id']}"
        show(page, route)
        expect(page.locator('#schedule-view .wk-grid')).to_be_visible()
        expect(page.locator('.wg-bench')).to_have_count(0)
        show(page, route + '&look=new')
        grid, bench = page.locator('#schedule-view.wb-schedule .wk-grid'), page.locator('.wg-bench')
        # Everyone's duties first, on the grid's own days.
        expect(bench.get_by_role('gridcell').first).to_be_visible()
        expect(bench.locator('.wg-duty').first).to_be_attached()
        gap = grid.locator('.pchip.gap[data-shift]').first
        shift = gap.get_attribute('data-shift')
        gap.click()
        put = bench.get_by_role('button', name=re.compile(r'^Put .* here$'))
        expect(put.first).to_be_visible(timeout=30000)
        expect(bench.locator('.wg-pbody')).not_to_have_attribute('aria-busy', 'true')
        expect(page.locator('.wk-panel')).to_have_count(0)
        before = grid.locator(f'button.pchip[data-assignment][data-shift="{shift}"]').count()
        put.first.click()
        expect(grid.locator(f'button.pchip[data-assignment][data-shift="{shift}"]')).to_have_count(before + 1, timeout=30000)
        # The place is filled, so the panel shows everyone again.
        expect(page.locator('.wg-bench').get_by_role('button', name='Everyone')).to_have_count(0)
        saved = next(s for s in h.get('coordinator', f"/api/workspaces/{d['id']}")['shifts'] if s['id'] == shift)
        assert len(saved['participants']) == before + 1
    finally:
        context.close()


def test_people_panel_folds_and_sizes_from_the_keyboard(browser, live_server, h):
    from .test_browser_schedule import october, show
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        bench = page.locator('.wg-bench')
        grip = bench.get_by_role('separator', name='Height of the people panel')
        height = bench.bounding_box()['height']
        grip.focus()
        page.keyboard.press('ArrowUp')
        assert bench.bounding_box()['height'] > height
        # Its days stand under the grid's.
        day = page.locator('#schedule-view .wk-grid .wk-cell').first.bounding_box()
        below = bench.get_by_role('gridcell').first.bounding_box()
        assert abs(day['x'] - below['x']) <= 1 and abs(day['width'] - below['width']) <= 1
        bench.get_by_role('button', name='Hide people').click()
        expect(bench.get_by_role('gridcell')).to_have_count(0)
        show_people = page.locator('.wg-bench').get_by_role('button', name='Show people')
        expect(show_people).to_be_focused()
        show_people.click()
        expect(page.locator('.wg-bench').get_by_role('gridcell').first).to_be_visible()
    finally:
        context.close()


def test_cover_all_shows_who_takes_each_duty_then_saves_them_together(browser, live_server, h):
    """Someone away keeps two duties: the panel says who would take each, saves nothing until asked, then both at once."""
    from .test_browser_schedule import show
    from .test_resolve_issues import issues, leave_rota
    w = leave_rota(h)
    away = {f['shift_id']: f['person_id'] for f in issues(h, w, 'UNAVAILABLE')}
    assert len(away) == 2
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/week/2026-10-04?edit={w['id']}&look=new")
        bench = page.locator('.wg-bench')
        expect(bench.get_by_role('rowheader', name=re.compile('Away but on duty 1'))).to_be_visible()
        before = h.snapshot(w)
        bench.get_by_role('button', name=re.compile('^Cover all 2: ')).click()
        cover = bench.get_by_role('button', name='Cover 2 of 2', exact=True)
        expect(cover).to_be_visible(timeout=30000)
        expect(bench.locator('.wg-put')).to_have_count(2)
        assert h.snapshot(w) == before
        cover.click()
        expect(page.locator('.toast').filter(has_text='2 duties covered')).to_be_visible(timeout=30000)
        expect(page.locator('.wg-bench').get_by_text('Away but on duty')).to_have_count(0)
        saved = {s['id']: [p['person_id'] for p in s['participants']] for s in h.detail(w)['shifts']}
        assert all(person not in saved[shift] and saved[shift] for shift, person in away.items())
        page.locator('.toast').get_by_role('button', name='Undo').click()
        expect(page.locator('.wg-bench').get_by_text('Away but on duty')).to_be_visible(timeout=30000)
    finally:
        context.close()
