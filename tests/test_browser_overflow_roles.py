"""Layout guard for the other roles (tests/test_browser_overflow.py has the checks and the planners)."""
import json

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, new_context, sign_in  # noqa: F401
from .test_browser_overflow import GUARD, GUARD_SETTLED, Guard, parts, sweep, wait_for_checks
from .test_browser_rule_catalogue import flag, weekly
from .test_home import big_department

pytestmark = pytest.mark.browser


def test_week_grid_overflow_reports_geometry_and_route_state(browser):
    context = new_context(browser)
    try:
        page = context.new_page()
        page.set_content("""
          <style>
            .wk { animation: enter 1s paused }
            @keyframes enter { from { transform: translateY(4px) } }
            .wk-scroller { width: 120px; overflow: auto }
            .wk-grid { display: grid; width: 200px; grid-template-columns: 200px }
            .wk-grid::after { content: ''; width: 205px; height: 20px }
          </style>
          <main id="main" data-loaded-view="schedule" aria-busy="true">
            <div class="wk"><div class="wk-scroller"><div class="wk-grid"></div></div></div>
          </main>""")
        page.evaluate("() => { location.hash = 'schedule/week?draft=synthetic'; }")
        failure, = page.evaluate(GUARD, {'allow': [], 'focus': False})
        assert failure['kind'] == 'overflow'
        assert failure['where'].endswith('div.wk-grid')
        detail, separator, state = failure['detail'].partition(' | Week grid state ')
        assert detail.startswith('205 > 200') and separator
        assert json.loads(state) == {
            'grid': {'clientWidth': 200, 'scrollWidth': 205, 'columns': '200px'},
            'scroller': {'clientWidth': 120, 'scrollWidth': 205, 'scrollLeft': 0},
            'route': 'schedule', 'loadedView': 'schedule', 'busy': True,
            'animations': [{'name': 'enter', 'state': 'paused'}],
        }
    finally:
        context.close()


def test_a_heading_that_breaks_inside_a_word_is_reported(browser):
    """Whole words on several lines, a break after a hyphen, a vertical heading and a data cell are fine."""
    context = new_context(browser)
    try:
        page = context.new_page()
        page.set_content("""
          <style>table { font: 16px monospace; border-collapse: collapse } th { max-width: 30px; width: 30px; padding: 0 }
            .cut { overflow-wrap: anywhere } td { overflow-wrap: anywhere; max-width: 30px }
            .up { writing-mode: vertical-rl }</style>
          <table><thead><tr><th class="cut">Where</th><th>No duties</th><th>Mon-Tue</th><th class="up">Reach</th></tr></thead>
          <tbody><tr><td>Continuity</td></tr></tbody></table>""")
        found = page.evaluate(GUARD, {'allow': [], 'focus': False})
        assert [f['detail'] for f in found if f['kind'] == 'broken-word'] == ['"Where" on 2 lines "Where"'], found
    finally:
        context.close()


@pytest.mark.parametrize('open_width, cut', [(248, []), (186, ['focus-ring'])], ids=['room for the ring', 'too narrow for it'])
def test_a_focus_ring_is_measured_once_the_menu_is_open(browser, open_width, cut):
    """Focus opens the rail over a second here; it is part-way already, as after a change from a phone's width, just wide
    enough for the link but not for its ring. The open menu decides: one too narrow for the ring is still reported."""
    context = new_context(browser)
    try:
        page = context.new_page()
        page.set_content(f"""
          <style>
            .sidebar {{ position: fixed; inset: 0 auto 0 0; width: 64px; overflow: hidden; transition: width 1s linear }}
            .sidebar.phone {{ width: 300px }} .sidebar.peek {{ width: {open_width}px }}
            .brand-home {{ display: block; width: 170px; height: 30px; margin: 14px }}
            .brand-home:focus-visible {{ outline: 2px solid; outline-offset: 2px }}
          </style>
          <aside class="sidebar phone"><a class="brand-home" href="#home">Home</a></aside>""")
        page.keyboard.press('Shift')
        width = page.evaluate("""() => {
            const menu = document.querySelector('.sidebar');
            menu.addEventListener('focusin', () => menu.classList.add('peek'));
            menu.addEventListener('transitionend', () => { window.ends = (window.ends || 0) + 1; });
            menu.getBoundingClientRect(); menu.classList.remove('phone');
            const closing = menu.getAnimations()[0]; closing.pause(); closing.currentTime = 1000 * (300 - 186) / (300 - 64);
            return menu.getBoundingClientRect().width;
        }""")
        assert width == pytest.approx(186, abs=.5)
        page.evaluate("() => document.body.animate({opacity: [1, .9]}, {duration: 1000, iterations: Infinity}).id = 'spinner'")
        found = [f['kind'] for f in page.evaluate(GUARD, {'allow': [], 'focus': True})]
        assert [kind for kind in found if kind == 'focus-ring'] == cut
        # Closed, then opened: the page heard both ends before the ring was measured. What never ends still runs.
        assert page.evaluate('() => window.ends') == 2
        assert page.evaluate("() => document.getAnimations().find(a => a.id === 'spinner').playState") == 'running'
    finally:
        context.close()


@pytest.mark.parametrize('width, kinds', [(40, []), (90, ['overflow']), (None, ['overflow'])],
                         ids=['fitted', 'fitted but still too wide', 'never fitted'])
def test_a_new_rota_bar_is_measured_once_it_is_fitted(browser, width, kinds):
    """A live refresh puts in a new bar with all its words; the page fits it a little later. One that stays too wide, or is
    never fitted, is cut for a reader too, and is reported."""
    context = browser.new_context()
    try:
        page = context.new_page()
        page.set_content("""<style>.planner-bar { display: flex; width: 200px } .planner-bar button { flex: none; width: 150px }</style>
            <div class="planner-bar" data-fitted="1"><button>Submit</button></div>""")
        found = page.evaluate("""([guard, args, width]) => {
            const bar = document.querySelector('.planner-bar'), next = bar.cloneNode(true);
            delete next.dataset.fitted;
            next.append(next.firstElementChild.cloneNode(true));
            next.lastElementChild.textContent = '+';
            requestAnimationFrame(() => {  // while the guard waits for its first frame
                bar.replaceWith(next);
                if (width) setTimeout(() => { next.lastElementChild.style.width = width + 'px'; next.dataset.fitted = '1'; }, 250);
            });
            return eval(guard)(args);
        }""", [GUARD_SETTLED, {'allow': [], 'focus': False}, width])
        assert [f['kind'] for f in found] == kinds, found
    finally:
        context.close()


def test_a_part_without_a_mark_is_measured_after_its_size_report(browser):
    """Animation frames pass before one is drawn, as they can under the tests' clock on a slow machine: a part narrowed just
    before the guard, which fits itself in the frame after its size report, is still measured fitted."""
    context = browser.new_context()
    try:
        page = context.new_page()
        page.set_content("""<style>.part { display: flex; width: 400px } .part i { flex: none; width: 150px } .small i { width: 90px }</style>
            <div class="part"><i>One</i><i>Two</i></div>""")
        found = page.evaluate("""async ([guard, args]) => {
            const part = document.querySelector('.part');
            window.requestAnimationFrame = run => { queueMicrotask(run); return 0; };
            new ResizeObserver(() => requestAnimationFrame(() => part.classList.toggle('small', part.clientWidth < 300))).observe(part);
            await new Promise(r => setTimeout(r, 200));
            part.style.width = '200px';
            return eval(guard)(args);
        }""", [GUARD_SETTLED, {'allow': [], 'focus': False}])
        assert found == []
    finally:
        context.close()


@pytest.mark.parametrize('role, part', [(role, part) for role in ('credentialer', 'programme', 'auditor', 'staff', 'operator') for part in parts(2)], ids=str)
def test_no_page_overflows_overlaps_or_clips(browser, live_server, h, role, part):
    sweep(browser, live_server, h, role, part)


@pytest.mark.parametrize('part', parts(5), ids=str)
def test_department_scale(browser, live_server, h, part):
    """160 people, a year of publications (~540 sessions a month), requests and audit history, plus the long names."""
    big_department(h)
    sweep(browser, live_server, h, 'coordinator', part)


@pytest.mark.todays_rules
def test_a_rules_lines_beside_an_open_line(browser, live_server, h):
    """The rule catalogue's page, which the sweep's department does not have: the table with the most columns, in the
    least room (issue 4407: its headings broke inside words). Sideways, each line still says whose it is."""
    flag(h)
    weekly(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    guard = Guard(page, 'coordinator')
    try:
        navigate(page, 'rules/duties_per_week')
        wait_for_checks(page)
        lines = page.locator('#main [data-table=rule-line-db]')
        expect(lines.locator('tbody tr[data-row]')).to_have_count(2)
        guard.check("a rule's lines")
        lines.locator('tbody tr[data-row] td[data-col=note]').first.click()
        expect(page.locator('.dock-panel')).to_be_visible()
        guard.check("a rule's lines › opened")
        assert not guard.lines(), '\n'.join(guard.lines())
        page.set_viewport_size({'width': 1024, 'height': 900})
        who = lines.locator('.table-scroll').evaluate("""box => {
            box.scrollLeft = 200;
            const at = n => Math.round(n.getBoundingClientRect().left - box.getBoundingClientRect().left);
            return {scrolled: box.scrollLeft, head: at(box.querySelector('th[data-col=who]')), cell: at(box.querySelector('td[data-col=who]'))};
        }""")
        assert who['scrolled'] == 200 and 0 <= who['head'] == who['cell'] < 80, who
    finally:
        context.close()
