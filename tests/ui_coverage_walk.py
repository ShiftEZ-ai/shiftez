"""The full inventory walk: every page of every role, with each toolbar form, row action and popup opened.

The default run never collects this file (its name has no test_ prefix), because it takes about half an hour of browser
time; there, test_inventory_role_pages opens the same pages without their popups. Name it to run it:

    python -m pytest tests/ui_coverage_walk.py -n auto
    python -m pytest tests/ui_coverage_walk.py -k "[coordinator-"    # one role, after a change to toolbars or row menus

UI_COVERAGE_DIR (ui_coverage.UICoverage) keeps what each case found: names of pages and controls, never values."""
from collections import Counter
from contextlib import contextmanager
import json
import os
import re
import time
from zlib import crc32

import pytest
from playwright.sync_api import expect

from .test_browser import PAGE_LOAD_MS, browser, config_section, expect_loaded, navigate, reads_settled  # noqa: F401
from .test_browser_operator_role_coverage import PAGES, ROLE_PAGES
from .test_browser_ui_coverage import (  # noqa: F401
    PHONE_WIDTH, ROLE_NAMES, ROW_ITEMS, TOOLBAR, WIDTHS, inventory_server, open_inventory_screen, opener_keys, press_control,
    snapshot, unfold_insights, walk_page, walk_tabs,
)
from .ui_coverage_read import FLOORS, KINDS, below, case

pytestmark = pytest.mark.browser
ROLE_SCREENS = [(role, key) for role in ROLE_NAMES for key in PAGES if key in ROLE_PAGES[role]]
CONFIGURATION_PARTS = 5
# The page opens on the first of each: this week as a Week, and the rotation board.
VIEWS = [f'schedule/{view}/2026-10-04?edit=none' for view in ('year', 'month', 'day', 'timeline', 'people', 'coverage', 'list')]
LISTS = [f'programmes/{kind}' for kind in (
    'programmes', 'programme_memberships', 'cohorts', 'rotation_types', 'rotation_templates', 'rotations', 'mentorships',
    'programme_calendar_entries')]
# A rota at a step on its way to publication, by its name in the seed.
DRAFT, SUBMITTED, APPROVED = [f'schedule/week/{day}?edit={{{step}}}' for step, day in (
    ('draft', '2026-10-04'), ('submitted', '2026-10-11'), ('approved', '2026-10-18'))]
# The coordinator uses all of them; the others only where their rights show something else.
ROLE_PLACES = {'coordinator': [DRAFT, SUBMITTED, APPROVED, *VIEWS, *LISTS], 'approver': [SUBMITTED, APPROVED],
               'staff': VIEWS, 'programme_lead': LISTS}
# Red controls stay out: they delete, archive or withdraw. So do the links to a page's other sections, each a case of its own.
CONTROLS = ':is(.topbar,#main,.page-status) button:not(.danger,[role=tab],.config-nav *)'
LOCAL_TABS = '#main [role=tab]:not([id^=page-tab-])'
# In a side panel also not its main action: a panel is opened, read and closed, never sent.
PANEL_CONTROLS = 'button:not(.danger,.primary,[type=submit],[role=tab])'


@pytest.fixture(scope='session', autouse=True)
def time_of_this_worker():
    """Each worker's share in the summary of the hosted job, so that the walk is seen to grow before it meets its limit."""
    started = time.monotonic()
    yield
    if summary := os.getenv('GITHUB_STEP_SUMMARY'):
        with open(summary, 'a', encoding='utf-8') as file:
            file.write(f"- Screen walk, {os.getenv('PYTEST_XDIST_WORKER', 'one process')}: "
                       f"{(time.monotonic() - started) / 60:.1f} minutes, meant to stay under 15\n")


def walk_popups(browser, page, role, place, reached):
    """Press each control of the page, and each inside the menu, window or side panel it opens. One that says it opens
    something (aria-haspopup) must do so, and a toolbar control or row action that opens a window must say it. What every
    press changed is kept: ui_coverage_read.py lists the ones that changed nothing at all, and the other controls that
    open a window without saying it. Writes are refused."""
    address = page.url
    surface = page.evaluate('window.__uiCoverage.surface()')
    current = page.locator('#main').get_attribute('data-loaded-view')
    kept = page.evaluate("() => { try { return JSON.stringify(localStorage); } catch { return '{}'; } }")
    beside = page.evaluate('window.__uiCoverage.panels().length')
    inner = page.locator(LOCAL_TABS).evaluate_all('nodes => nodes.flatMap((n, at) => n.ariaSelected === "true" ? [at] : [])')
    # Programmes has its list in the address.
    section = page.locator('#main[data-loaded-view=configuration] .config-pane').evaluate_all('nodes => nodes.map(n => n.dataset.kind)')
    edits = reached['states']
    closed, unsaid = [], []

    def capture(opened):
        drawn(page)
        snapshot(browser, page, role, place)
        walk_tabs(page.locator('.side-panel' if opened == 'panel' else 'dialog[open],.popover'), lambda: snapshot(browser, page, role, place))

    def fresh():
        """The page as it was first opened, with what the walk changed on it forgotten."""
        page.evaluate("""kept => { localStorage.clear();
            for (const [key, value] of Object.entries(JSON.parse(kept))) localStorage.setItem(key, value); }""", kept)
        if page.url != address:
            page.goto(address, wait_until='domcontentloaded')
        page.reload(wait_until='domcontentloaded')
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', current)
        reads_settled(page)
        for kind in section:
            config_section(page, kind).click()
            reads_settled(page)  # Its last draw folds the menu's other areas again.
        for tab in inner:
            page.locator(LOCAL_TABS).nth(tab).click()

    def restore(result):
        """Close what a press opened. What it changed in place stays, until the next control is no longer there."""
        for _ in range(page.evaluate('window.__uiCoverage.popups().length')):
            page.keyboard.press('Escape')
        page.evaluate('''beside => {
            const ui = window.__uiCoverage, close = () => ui.panels().length > beside && ui.panels().at(-1);
            (close() || null)?.querySelector('button[aria-label^=Close]')?.click();
            // Something was chosen in it: it asks first.
            if (close()) [...close().querySelectorAll('button')].find(node => node.textContent === 'Discard changes')?.click();
        }''', beside)
        if page.url != address:
            page.goto(address, wait_until='domcontentloaded')
        if page.evaluate('beside => window.__uiCoverage.popups().length || window.__uiCoverage.panels().length !== beside', beside):
            fresh()
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', current)
        reads_settled(page)

    def pressed(key, result, said, parent=None):
        reached[f'{result}s'] += 1  # windows and panels have a floor
        if browser.coverage is not None:
            control = json.loads(key)
            browser.coverage.add('pressed', {**surface, 'role': role, 'place': place, 'inside': name(parent) if parent else '',
                                             'control': control['name'], 'control_role': control['control_role'],
                                             'result': result or 'gone', 'said': said})

    toolbar = opener_keys(page, TOOLBAR)
    seen = set()
    for key in opener_keys(page, CONTROLS):
        # The frame is the same on every page, so its controls are pressed on Home alone.
        if kind(key) in seen or (place != 'home' and json.loads(key)['frame']):
            continue
        seen.add(kind(key))
        if key not in opener_keys(page, CONTROLS):
            fresh()
        said = says_it_opens(page, key, CONTROLS)
        result = press(page, key, CONTROLS)
        pressed(key, result, said)
        if result not in ('window', 'panel'):
            if said and not expanded(page, key):
                closed.append(name(key))
            restore(result)
            continue
        if result == 'window' and not said and key in toolbar:
            unsaid.append(name(key))
        capture(result)
        inside = PANEL_CONTROLS if result == 'panel' else (
            ROW_ITEMS if page.get_by_role('menu', name='Row actions', exact=True).count() else '')
        children = opener_keys(page, inside, within=result)
        restore(result)
        for child in children:
            if (kind(key), kind(child)) in seen:
                continue
            seen.add((kind(key), kind(child)))
            if press(page, key, CONTROLS) != result or child not in opener_keys(page, inside, within=result):
                fresh()
                press(page, key, CONTROLS)
            reads_settled(page)
            said = says_it_opens(page, child, inside, within=result)
            last = press(page, child, inside, within=result)
            pressed(child, last, said, key)
            if last in ('window', 'panel'):
                if last == 'window' and not said and result == 'window':
                    unsaid.append(f'{name(key)} > {name(child)}')
                capture(last)
            elif said and not expanded(page, child):
                closed.append(f'{name(key)} > {name(child)}')
            restore(last)
    if section and reached['states'] > edits:
        fresh()  # Configuration asks before it leaves a section that was edited.
    where = f"{role}, {page.viewport_size['width']} px, {place}"
    assert not closed, f'{where}: these did not open: {closed}'
    assert not unsaid, f'{where}: these open something without aria-haspopup (formButton, or form: true): {unsaid}'


def says_it_opens(page, key, extra='', within=''):
    """Whether the control says so when it is reached: a choice field takes its mark with the focus (picker.ts)."""
    return page.evaluate('''([key, extra, within]) => {
        const ui = window.__uiCoverage, root = ui.root(within);
        const node = root && ui.openers(root, extra).find(node => ui.key(node) === key);
        node?.focus({preventScroll: true});
        return !!node && ui.openers(root).includes(node);
    }''', [key, extra, within])


def press(page, key, extra='', within=''):
    """Press the control: the largest thing it changed (ui_coverage.js changed), at once or when the data it asked for had
    arrived; '' when it is no longer there."""
    result = press_control(page, key, extra, within)
    if result in ('', 'window'):
        return result
    reads_settled(page)
    return page.evaluate('window.__uiCoverage.changed()')


def expanded(page, key):
    """Whether the control opened its part in place, as a date's calendar does inside a panel."""
    return page.evaluate('''key => [...document.querySelectorAll('[aria-expanded=true]')]
        .some(node => window.__uiCoverage.key(node) === key)''', key)


def name(key):
    return json.loads(key)['name']


def kind(key):
    """The control without its numbers and dates: seven days' menus, or a list's hundred rows, are one control. A lone 0
    stays, because a row that counts nothing opens an empty panel, which says little about the others."""
    return re.sub(r'\b(?!(?<!\d\.)0\b(?!\.\d))(?:[0-9a-f]{8}|(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*|\d+)\b', '#', key)


def drawn(page):
    """Every answer has come and is drawn: a card shows its placeholder for a moment longer, and it has controls too."""
    reads_settled(page)
    expect(page.locator(':visible > .loading')).to_have_count(0)  # Itself it is hidden at first.
    reads_settled(page)


def walk_local_tabs(browser, page, role, place, reached):
    def capture():
        drawn(page)
        snapshot(browser, page, role, place)
        reached['pages'] += 1
        walk_popups(browser, page, role, place, reached)

    capture()
    walk_tabs(page.locator('#main'), capture)


@contextmanager
def at_least_as_before(browser, role, place, view):
    """Counts what the case reaches, and fails when that is less than its floor (ui_coverage_read.py)."""
    reached, name = Counter(), case(role, place, view)
    yield reached
    if browser.coverage is not None:
        browser.coverage.reached[name] = {kind: reached[kind] for kind in KINDS}
    short = below(reached, json.loads(FLOORS.read_text(encoding='utf-8')), name)
    assert not short, f"{name} reached less than before: {'; '.join(short)}"


@pytest.mark.parametrize('width', WIDTHS)
@pytest.mark.parametrize('role,key', [screen for screen in ROLE_SCREENS if screen != ('admin', 'configuration')])
def test_inventory_role_screen_and_controls(browser, inventory_server, role, width, key):
    context, page = open_inventory_screen(browser, inventory_server, role, width, key)
    try:
        with at_least_as_before(browser, role, key, width) as reached:
            walk_page(page, role, key, lambda: walk_local_tabs(browser, page, role, key, reached))
    finally:
        context.close()


@pytest.mark.parametrize('width', WIDTHS)
@pytest.mark.parametrize('part', range(CONFIGURATION_PARTS))
def test_inventory_admin_configuration(browser, inventory_server, width, part):
    """An admin has all of Configuration's sections, too many for one case. A section keeps its case when others come or
    go, because its name decides."""
    context, page = open_inventory_screen(browser, inventory_server, 'admin', width, 'configuration')
    place = f'configuration {part + 1}/{CONFIGURATION_PARTS}'
    try:
        with at_least_as_before(browser, 'admin', place, width) as reached:
            walk_page(page, 'admin', 'configuration', lambda: walk_local_tabs(browser, page, 'admin', place, reached),
                      share=lambda section: crc32(section.encode()) % CONFIGURATION_PARTS == part)
    finally:
        context.close()


@pytest.mark.parametrize('width', WIDTHS)
@pytest.mark.parametrize('role,place', [(role, place) for role, places in ROLE_PLACES.items() for place in places])
def test_inventory_views_lists_and_rotas(browser, inventory_server, role, width, place):
    """The Schedule's other views, a rota at each step on its way to publication, and each list of Programmes."""
    context, page = open_inventory_screen(browser, inventory_server, role, width, 'home')
    try:
        expect_loaded(page, 'home')
        rotas = page.evaluate("async () => (await (await fetch('/api/workspaces')).json()).workspaces || []")
        names = {word: rota['id'] for rota in rotas for word in [rota['name'].split()[1]]}
        navigate(page, place.format_map(names))
        if place.startswith('schedule/week'):
            expect(page.locator('#main [data-session]')).not_to_have_count(0)
        place = re.sub('[{}]', '', place)
        with at_least_as_before(browser, role, place, width) as reached:
            walk_local_tabs(browser, page, role, place, reached)
    finally:
        context.close()


@pytest.mark.parametrize('role,key', ROLE_SCREENS)
def test_inventory_employee_phone_view(browser, inventory_server, role, key):
    context, page = open_inventory_screen(browser, inventory_server, role, PHONE_WIDTH, key, phone_notice=True)
    try:
        main = page.locator('#main')
        expect(main).to_have_attribute('data-loaded-view', re.compile(f'^(?:{key}|desktop-only)$'), timeout=PAGE_LOAD_MS)
        if main.get_attribute('data-loaded-view') == 'desktop-only':
            expect(page.get_by_role('button', name='Continue anyway', exact=True)).to_be_visible()
            snapshot(browser, page, role, key)
        else:
            unfold_insights(page)
            with at_least_as_before(browser, role, key, 'phone') as reached:
                walk_local_tabs(browser, page, role, key, reached)
    finally:
        context.close()
