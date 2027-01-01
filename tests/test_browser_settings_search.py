"""Configuration › Search settings and the areas, in a browser: every setting the search offers is really there, plain words
bring a setting into view with focus, unsaved edits survive a search, the menu works by keyboard, and the section menu
is on screen and usable before the section has been read. Desktop only (DESIGN.md, Scope for the current phase)."""
import pytest
from playwright.sync_api import expect

from .conftest import grant_branding_editor
from .test_browser import browser, config_section, fonts_ready, live_server, navigate, sign_in, wait_held  # noqa: F401

pytestmark = pytest.mark.browser
DESKTOP = {'width': 1440, 'height': 900}
# In the page: what the search offers for a section, and whether opening it lands on a control of the shown page.
OFFERED = """async kind => { const [s, d, k] = await Promise.all(['settings_search.js', 'settings_defs.js', 'config_kinds.js'].map(n => window.importBundle(n)));
  return s.settingsIndex([kind]).filter(f => f.key); }"""
LANDS = """async f => { const n = await window.importBundle('settings_nav.js'), pane = document.querySelector('.config-pane');
  const ok = n.revealSetting(pane, f), a = document.activeElement; return ok && pane.contains(a) && a !== pane; }"""


def finder(page):
    return page.get_by_role('combobox', name='Search settings', exact=True)


@pytest.mark.parametrize('kinds', [('department', 'swaps', 'changes', 'reminders', 'display', 'sign_in_sessions', 'ai'), ('notifications', 'names', 'branding'), ('organisation',)])
def test_every_setting_the_search_offers_is_on_its_page(browser, live_server, h, kinds):
    if 'organisation' in kinds:  # its own settings show only to whoever may change them
        grant_branding_editor(h)
    context, page = sign_in(browser, live_server, 'admin', DESKTOP)
    try:
        # Not on this page while another switch is off (Names & codes' own label design) or without email.
        absent = {'honorifics', 'name_particles'}
        for kind in kinds:
            navigate(page, f'configuration/{page.evaluate("async k => (await window.importBundle(`config_kinds.js`)).addressOf(k)", kind)}')
            expect(page.locator(f'.config-pane[data-kind={kind}]')).to_be_visible()
            offered = [f for f in page.evaluate(OFFERED, kind) if f['key'] not in absent]
            assert offered, kind
            shown = {f['key'] for f in offered}
            missing = [f['label'] for f in offered if not page.evaluate(LANDS, f)]
            if kind == 'notifications':  # events a policy does not list, and the wordmark of a brand without one
                missing = [m for m in missing if page.get_by_label(f'Alert for {m}', exact=True).count()]
            if kind == 'branding':
                missing = [m for m in missing if m != 'Wordmark']
            assert not missing, (kind, missing)
            # And nothing on a rows page is outside the search.
            rows = page.locator('.config-pane .set-row').evaluate_all('rows => rows.map(r => r.dataset.setting)')
            assert set(rows) <= shown, (kind, set(rows) - shown)
    finally:
        context.close()


def test_plain_words_open_the_section_at_the_setting(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin', DESKTOP, route='configuration/locations')
    try:
        finder(page).fill('how long can people stay signed in')
        first = page.get_by_role('listbox', name='Settings found').get_by_role('option').first
        expect(first).to_contain_text('Access & connections › Sign-in sessions')
        finder(page).press('Enter')
        expect(page.locator('.config-pane[data-kind=sign_in_sessions]')).to_be_visible()
        expect(page.get_by_label('Longest session', exact=True)).to_be_focused()
        assert page.evaluate('location.hash') == '#configuration/sign-in-sessions'  # the address says the section again
        # A setting inside a page of tabs opens its tab.
        finder(page).fill('stop after no improvement')
        finder(page).press('Enter')
        field = page.get_by_label('Stop after no improvement', exact=True)
        expect(field).to_be_focused()
        expect(field).to_be_in_viewport()
        expect(page.get_by_role('tab', name='Main choices', exact=True)).to_have_attribute('aria-selected', 'true')
    finally:
        context.close()


def test_searching_keeps_unsaved_edits_and_asks_before_another_section(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin', DESKTOP, route='configuration/swaps')
    try:
        offers = page.get_by_label('Swap offer open for', exact=True)
        offers.fill('12')
        finder(page).fill('who approves')
        finder(page).press('Enter')  # on this page: nothing is redrawn
        expect(page.get_by_label('Who approves swaps', exact=True)).to_be_focused()
        expect(offers).to_have_value('12')
        finder(page).fill('timezone')
        finder(page).press('Enter')
        page.get_by_role('dialog', name='Leave this page?').get_by_role('button', name='Keep editing', exact=True).click()
        expect(offers).to_have_value('12')
        assert page.evaluate('location.hash') == '#configuration/swaps'
        # The bar names what changed; put back, there is nothing to save.
        expect(page.get_by_role('region', name='Unsaved changes')).to_contain_text('Swap offer open for')
        page.get_by_role('button', name='Use default for Swap offer open for', exact=True).click()
        expect(offers).to_have_value('7')
        expect(page.get_by_role('region', name='Unsaved changes')).to_be_hidden()
    finally:
        context.close()


def test_the_search_and_the_areas_work_by_keyboard(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin', DESKTOP, route='configuration/department')
    try:
        box = finder(page)
        box.focus()
        page.keyboard.type('reminder')
        options = page.get_by_role('listbox', name='Settings found').get_by_role('option')
        expect(options.nth(0)).to_have_attribute('aria-selected', 'true')
        page.keyboard.press('ArrowDown')
        expect(options.nth(1)).to_have_attribute('aria-selected', 'true')
        expect(box).to_have_attribute('aria-activedescendant', options.nth(1).get_attribute('id'))
        page.keyboard.press('Escape')
        expect(options).to_have_count(0)
        expect(box).to_have_value('')
        expect(box).to_be_focused()
        page.keyboard.type('zzzz')
        expect(page.get_by_text('No setting matches “zzzz”. Try another word for it.')).to_be_visible()
        page.keyboard.press('Escape')
        # An area opens and folds without leaving the page; its sections are in the tab order only while open.
        area = page.get_by_role('navigation', name='Configuration sections').get_by_role('button', name='Planning', exact=True)
        area.focus()
        page.keyboard.press('Enter')
        expect(area).to_have_attribute('aria-expanded', 'true')
        page.keyboard.press('Tab')
        assert page.evaluate("document.activeElement.dataset.section") == 'auto_schedule'
        area.focus()
        page.keyboard.press('Space')
        expect(area).to_have_attribute('aria-expanded', 'false')
        expect(page.locator('.config-pane[data-kind=department]')).to_be_visible()
        # With every area open the menu scrolls under a soft lower edge; at its end the last section is clear of it.
        page.set_viewport_size({'width': 1440, 'height': 700})
        assert page.evaluate("""() => { const nav = document.querySelector('.config-nav');
            nav.querySelectorAll('.config-area[aria-expanded=false]').forEach(head => head.click());
            const scrolls = nav.scrollHeight > nav.clientHeight + 100, edge = parseFloat(getComputedStyle(nav, '::after').height);
            nav.scrollTop = nav.scrollHeight;
            const last = [...nav.querySelectorAll('[data-section]')].at(-1).getBoundingClientRect();
            return scrolls && edge > 0 && last.bottom <= nav.getBoundingClientRect().bottom - edge + 1; }""")
    finally:
        context.close()


def test_the_command_menu_finds_settings_too(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin', DESKTOP)
    try:
        page.keyboard.press('Control+k')
        page.keyboard.type('offline duties')
        page.get_by_role('option', name='Offline duties copy').first.click()
        expect(page.get_by_label('Offline duties copy', exact=True)).to_be_focused()
    finally:
        context.close()


def test_a_slow_first_load_shows_the_menu_and_a_skeleton_never_a_blank(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin', DESKTOP)
    held = []
    try:
        page.route('**/api/review-routes*', lambda route: held.append(route))
        page.evaluate("location.hash = 'configuration/swaps'")
        wait_held(page, held)
        waiting = page.locator('#main .page-sk')
        expect(waiting).to_be_visible()
        assert waiting.evaluate('n => getComputedStyle(n).opacity') == '1'
        expect(waiting.locator('.sk-form-card').first).to_be_visible()
        expect(config_section(page, 'Swaps')).to_have_attribute('aria-current', 'page')
        finder(page).fill('approves')  # usable meanwhile, and kept when the section arrives
        held[0].continue_()
        expect(page.locator('.config-pane[data-kind=swaps] .set-row').first).to_be_visible()
        expect(finder(page)).to_have_value('approves')
        expect(finder(page)).to_be_focused()
        # What replaces the skeleton is never faded in from nothing (a busy machine showed an empty page).
        expect(page.locator('#main .fade-in:has(.config-layout), #main .config-layout.fade-in')).to_have_count(0)
    finally:
        context.close()


# Every frame of a slow section's first second: what a menu button measures, where it stands, and what else it holds.
MENU_FRAMES = """async () => {
  const buttons = () => [...document.querySelectorAll('.config-area-items:not([hidden]) > .button')];
  const place = () => buttons().map(b => { const r = b.getBoundingClientRect(); return [r.x, r.y, r.width, r.height].join(); }).join(';');
  const before = place(), wrong = new Set(), end = performance.now() + 1000;
  while (performance.now() < end) {
    await new Promise(r => requestAnimationFrame(r));
    for (const b of buttons()) {
      if (b.scrollWidth > b.clientWidth) wrong.add(`${b.textContent}: ${b.scrollWidth} in ${b.clientWidth}`);
      if (b.disabled || b.getAttribute('aria-busy') || b.querySelector('.spinner')) wrong.add(b.textContent + ' is busy');
      if (b.closest('[inert]')) wrong.add(b.textContent + ' cannot be pressed');
    }
    if (place() !== before) wrong.add('the menu moved');
  }
  return [...wrong];
}"""


@pytest.mark.parametrize('first', [False, True], ids=['another section', 'first load'])
def test_a_slow_section_leaves_the_menu_as_it_is_and_marks_the_pressed_one(browser, live_server, h, first):
    """The pane waits, not the menu: at 1024 px a spinner beside the longest name pushed it out of its button."""
    context, page = sign_in(browser, live_server, 'admin', {'width': 1024, 'height': 900})
    waiting = page.locator('#main .loading').first
    try:
        fonts_ready(page)
        if not first:
            navigate(page, 'configuration/auto_schedule')
        # Every read but the event stream waits in the page until `answer` is called.
        page.evaluate("""() => { const real = window.fetch, wait = new Promise(r => { window.answer = r; });
            window.fetch = async (...a) => { if (!String(a[0]?.url || a[0]).includes('/api/events')) await wait; return real(...a); }; }""")
        if first:
            page.evaluate("location.hash = 'configuration/auto_schedule'")
            expect(waiting).to_be_visible()
        long, other = config_section(page, 'changes'), config_section(page, 'scheduling_groups')
        long.click()
        expect(long).to_have_attribute('aria-current', 'page', timeout=1000)
        expect(waiting).to_be_visible()
        # Only what waits is switched off: the section left, or the grey preview of the first one. Never the menu or its search.
        expect(page.locator('#main [inert]')).to_have_count(1)
        expect(page.locator('#main .sk-config > .sk-grid[inert]' if first else '#main .config-pane[inert]')).to_have_count(1)
        assert page.evaluate(MENU_FRAMES) == []
        expect(long).to_be_focused()
        # Meanwhile another section can be chosen; it is the one that opens.
        other.click()
        expect(other).to_have_attribute('aria-current', 'page', timeout=1000)
        expect(long).not_to_have_attribute('aria-current', 'page')
        page.evaluate('answer()')
        expect(page.locator('.config-pane[data-kind=scheduling_groups]')).to_be_visible()
        expect(page.locator('#main .loading')).to_have_count(0)
        expect(other).to_have_attribute('aria-current', 'page')
    finally:
        context.close()


def test_old_department_tab_links_open_the_new_section(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin', DESKTOP)
    try:
        for old, kind, address in (('department?tab=swaps', 'swaps', 'swaps'), ('department/governance', 'changes', 'approvals-and-bulk-changes'),
                                   ('department?tab=advanced', 'reminders', 'reminders'), ('auto_schedule?tab=timing', 'auto_schedule', 'auto_schedule?tab=timing')):
            page.evaluate("a => { location.hash = 'configuration/' + a; }", old)
            expect(page.locator(f'.config-pane[data-kind={kind}]')).to_be_visible()
            assert page.evaluate('location.hash') == '#configuration/' + address
    finally:
        context.close()
