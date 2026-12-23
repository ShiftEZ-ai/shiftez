"""Layout guard for the other roles (tests/test_browser_overflow.py has the checks and the planners)."""
import json

import pytest

from .test_browser import browser, live_server, new_context  # noqa: F401
from .test_browser_overflow import GUARD, GUARD_SETTLED, sweep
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


@pytest.mark.parametrize('role', ['credentialer', 'programme', 'auditor', 'staff', 'operator'])
def test_no_page_overflows_overlaps_or_clips(browser, live_server, h, role):
    sweep(browser, live_server, h, role)


def test_department_scale(browser, live_server, h):
    """160 people, a year of publications (~540 sessions a month), requests and audit history, plus the long names."""
    big_department(h)
    sweep(browser, live_server, h, 'coordinator')
