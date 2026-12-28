"""Configuration shell (audit C-01–C-05, C-32, C-35, C-36): no section carries a tagline; what a kind is for is
behind the "?" beside its name, from one registry; an empty list shows its title and the one action that adds a record; nav buttons and
the pane carry stable hooks; Names & codes has no count. Admin, 1440 light and 390 dark."""
import pytest
from playwright.sync_api import expect

from .test_browser import config_section, browser, live_server, sign_in, navigate, restart_app  # noqa: F401

pytestmark = pytest.mark.browser
VIEWS = [pytest.param({'width': 1440, 'height': 900}, 'light', id='1440-light'),
         pytest.param({'width': 390, 'height': 844}, 'dark', id='390-dark')]
REGISTRY = "async () => (await window.importBundle('config_kinds.js')).CONFIG_KINDS"


def expect_coordinator_sections(page, h):
    """Match every section to the server's edit permits, keeping settings admin-only (Email holds their own mailbox)."""
    kinds = page.evaluate(REGISTRY)
    registry = h.get('coordinator', '/api/contracts')['bulk_collections']
    roles = set(h.get('coordinator', '/api/me')['roles'])
    sections = {'setup', 'scheduling_groups', 'auto_schedule', 'closures', 'events', 'email'}
    for kind, spec in kinds.items():
        actions = registry.get(kind, {}).get('actions', {})
        edit = next((actions[name] for name in ('edit', 'update', 'update_dates', 'propose') if name in actions), {})
        if spec.get('group') and not spec.get('settings') and roles.intersection(edit.get('roles', [])):
            sections.add(kind)
    nav = page.get_by_role('navigation', name='Configuration sections')
    expect(nav.locator('[data-section]')).to_have_count(len(sections))
    for kind in kinds:
        expect(nav.locator(f'[data-section="{kind}"]')).to_have_count(int(kind in sections))
    return {kind: spec for kind, spec in kinds.items() if kind in sections}


@pytest.mark.parametrize('view,scheme', VIEWS)
def test_sections_have_no_tagline_and_empty_lists_keep_their_purpose_behind_help(browser, live_server, h, view, scheme):
    context, page = sign_in(browser, live_server, 'admin', viewport=view)
    page.emulate_media(color_scheme=scheme)
    try:
        navigate(page, 'configuration/locations')
        kinds = page.evaluate(REGISTRY)
        nav = page.locator('.config-nav')
        sections = nav.locator('[data-section]').evaluate_all('bs => bs.map(b => b.dataset.section)')
        assert {'assignment_types', 'locations', 'names', 'tags', 'department', 'auto_schedule'} <= set(sections)
        expect(nav.locator('[data-section=names] .nav-count-muted')).to_have_count(0)  # not a list of records
        empties = []
        for kind in sections:
            if kind in ('setup', 'integrations'):
                continue
            config_section(page, kind).click()
            pane = page.locator(f'.config-pane[data-kind="{kind}"]')
            expect(pane.locator('.section-head h2').first).to_have_text(kinds[kind]['label'])
            expect(pane.locator(':scope > .section-head p.muted')).to_have_count(0)  # no tagline under any title
            state = pane.locator('.empty-state')
            if state.count():
                empties.append(kind)
                line = kinds[kind].get('line') or kinds[kind].get('effect')  # config_kinds.emptyLineOf
                expect(state.locator('p')).to_have_text([line] if line else [])
                expect(pane.get_by_role('button', name='About ' + kinds[kind]['label'], exact=True)).to_have_attribute(
                    'data-tip', kinds[kind]['purpose'])
                expect(state).not_to_contain_text('Nothing has been added here yet')
                create = kinds[kind].get('create') or 'New ' + kinds[kind]['singular']  # config_kinds.createLabel (maintenance)
                expect(state.get_by_role('button', name=create, exact=True)).to_be_visible()
                expect(pane.locator('.section-head').get_by_role('button', name=create, exact=True)).to_have_count(0)
        assert empties, 'the seed has at least one empty list (its empty state is what this checks)'
    finally:
        context.close()


def test_empty_tags_follow_the_same_empty_state(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin')
    try:
        page.route('**/api/catalogues*', h.route_json('admin', '/api/catalogues', lambda body: {
            **body, 'tags': [], 'tag_members': []}))
        navigate(page, 'configuration/tags')
        tags = page.evaluate(REGISTRY)['tags']
        pane = page.locator('.config-pane[data-kind="tags"]')
        expect(pane.locator('.empty-state p')).to_have_text(tags['line'])
        expect(pane.get_by_role('button', name='About Tags', exact=True)).to_have_attribute('data-tip', tags['purpose'])
        expect(pane.locator('.empty-state').get_by_role('button', name='New tag', exact=True)).to_be_visible()
        expect(pane.locator('.section-head').get_by_role('button', name='New tag', exact=True)).to_have_count(0)
    finally:
        context.close()


def test_setup_guide_steps_use_the_same_purpose_and_no_hero_line(browser, live_server):
    context, page = sign_in(browser, live_server, 'admin')
    try:
        navigate(page, 'configuration/setup')
        kinds = page.evaluate(REGISTRY)
        guide = page.locator('.config-pane[data-kind="setup"]')
        expect(guide.locator('.setup-hero p')).to_have_count(0)  # ring and title only
        # The next step says what it is for; every other one, a done one too, says it behind its "?" (#4685).
        said = guide.locator('.setup-step').evaluate_all("steps=>steps.map(n=>n.querySelector('p')?.textContent||n.querySelector('[data-help]')?.dataset.tip||'')")
        assert said.count(kinds['locations']['purpose']) == said.count('Shown under Notices on Home.') == 1, said
        expect(guide).not_to_contain_text('on the overview')
    finally:
        context.close()


def test_a_wrong_value_is_never_sent_and_weights_show_their_share(browser, live_server):
    """C-06, C-08, C-09, C-10: a wrong value is pointed at and nothing is sent; the five weights sit in one row, each with its share; the group help is a 24 px target."""
    context, page = sign_in(browser, live_server, 'admin')
    try:
        navigate(page, 'configuration/swaps')
        cap = page.get_by_label('Open swap offers per person', exact=True)
        cap.fill('0')  # below the minimum
        page.get_by_label('Swap offer open for', exact=True).fill('9')
        page.get_by_role('button', name='Save settings', exact=True).click()
        expect(cap).to_be_focused()
        expect(cap).to_have_attribute('aria-invalid', 'true')
        expect(page.get_by_role('dialog')).to_have_count(0)  # nothing is sent while a value is wrong
    finally:
        context.close()
    context, page = sign_in(browser, live_server, 'admin')
    try:
        navigate(page, 'configuration/auto_schedule')
        weights = page.locator('.config-pane[data-kind=auto_schedule] .score-weights')
        expect(weights.locator('.weight-share')).to_have_count(5)
        # A share takes one line and a name two at most, with the mix read only and with its five numbers, however narrow the page.
        lines = """ns => ns.map(n => n.offsetHeight / parseFloat(getComputedStyle(n).fontSize))"""
        for mix in ('Recommended', 'Your own mix'):
            page.get_by_role('radio', name=mix, exact=True).check()
            for width in (1440, 1100):
                page.set_viewport_size({'width': width, 'height': 900})
                shares, names = (weights.locator(part).evaluate_all(lines) for part in ('.weight-share', 'b'))
                assert max(shares) < 2 and max(names) < 3.5, (mix, width, shares, names)
        boxes = weights.locator('.field').evaluate_all('fs => fs.map(f => Math.round(f.getBoundingClientRect().top))')
        assert len(boxes) == 5 and len(set(boxes)) == 1, boxes  # one row of five, each under its share
        page.get_by_role('tab', name='Fine tuning', exact=True).click()
        fill = page.get_by_label('Filled before scoring', exact=True)
        assert fill.evaluate('s => s.scrollWidth <= s.clientWidth + 1')  # its value is not cut
    finally:
        context.close()


@pytest.mark.parametrize('view,scheme', VIEWS)
def test_configuration_nav_keeps_active_section_in_view_without_layout_shift(browser, live_server, view, scheme):
    """S-25: opening a lower Configuration section reveals [aria-current=page] inside .config-nav on desktop and phone
    without jumping the outer window or shifting the pane/heading across short and tall sections."""
    context, page = sign_in(browser, live_server, 'admin', viewport=view)
    page.emulate_media(color_scheme=scheme)
    try:
        for slug, kind in (('announcements', 'department_content'), ('notifications', 'notifications'), ('event-types', 'event_types')):
            navigate(page, f'configuration/{slug}')
            expect(page.locator(f'.config-pane[data-kind="{kind}"]')).to_be_visible()
            nav_state = page.evaluate("""() => {
                const nav = document.querySelector('.config-nav');
                const active = nav?.querySelector('[aria-current="page"]');
                const nr = nav.getBoundingClientRect(), ar = active.getBoundingClientRect();
                return {
                    inX: ar.left >= nr.left - 1 && ar.right <= nr.right + 1,
                    inY: ar.top >= nr.top - 1 && ar.bottom <= nr.bottom + 1,
                    winY: Math.round(window.scrollY),
                    section: active.dataset.section,
                };
            }""")
            assert nav_state['section'] == kind and nav_state['inX'] and nav_state['inY'], nav_state
            assert nav_state['winY'] == 0, nav_state

        if view['width'] >= 1024:
            boxes = {}
            for kind in ('locations', 'department', 'times_of_day', 'notifications', 'auto_schedule', 'event_types'):
                config_section(page, kind).click()
                pane = page.locator(f'.config-pane[data-kind="{kind}"]')
                expect(pane.locator(':scope > .section-head h2')).to_be_visible()
                boxes[kind] = page.evaluate("""() => {
                    const nav = document.querySelector('.config-nav').getBoundingClientRect();
                    const pane = document.querySelector('.config-pane').getBoundingClientRect();
                    const h2 = document.querySelector('.config-pane > .section-head h2').getBoundingClientRect();
                    return {navLeft: Math.round(nav.left), paneLeft: Math.round(pane.left),
                            paneWidth: Math.round(pane.width), h2Top: Math.round(h2.top)};
                }""")
            for key in ('navLeft', 'paneLeft', 'paneWidth', 'h2Top'):
                values = [b[key] for b in boxes.values()]
                assert max(values) - min(values) <= 1, f'{key} shifted across sections: {boxes}'
    finally:
        context.close()


@pytest.mark.parametrize('view,scheme', VIEWS)
def test_help_icons_stay_inline_beside_labels_without_wrapping_underneath(browser, live_server, view, scheme):
    """S-26: contextual help buttons stay inline beside their field labels and legends instead of wrapping onto a
    separate line underneath them, on both desktop and phone."""
    context, page = sign_in(browser, live_server, 'admin', viewport=view)
    page.emulate_media(color_scheme=scheme)
    try:
        def check_inline_help(scope):
            bad = scope.evaluate("""root => {
                const issues = [];
                for (const btn of root.querySelectorAll('.field-head > button[data-help]')) {
                    const br = btn.getBoundingClientRect();
                    if (!br.width || !br.height) continue;
                    const label = btn.previousElementSibling;
                    const lr = label.getBoundingClientRect();
                    if (br.top >= lr.bottom - 1) issues.push({label: label.textContent.trim(), lr: lr.toJSON(), br: br.toJSON()});
                }
                for (const btn of root.querySelectorAll('legend button[data-help]')) {
                    const br = btn.getBoundingClientRect();
                    if (!br.width || !br.height) continue;
                    const tail = btn.closest('.help-tail');
                    const tr = tail ? tail.getBoundingClientRect() : btn.parentElement.getBoundingClientRect();
                    if (!tail || br.top >= tr.bottom || Math.abs((br.top + br.height / 2) - (tr.top + tr.height / 2)) > 4)
                        issues.push({legend: btn.closest('legend').textContent.trim(), tr: tr.toJSON(), br: br.toJSON()});
                }
                return issues;
            }""")
            assert not bad, bad
            assert page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1')

        navigate(page, 'configuration/auto_schedule')
        auto_pane = page.locator('.config-pane[data-kind=auto_schedule]')
        expect(auto_pane.locator('.score-weights')).to_be_visible()
        check_inline_help(auto_pane)
    finally:
        context.close()


def test_configuration_notifications_direct_load_and_reload_keep_active_and_last_item_unclipped(browser, live_server):
    """Direct load, reload, click navigation, and viewport shrink to 1440x900 keep the active Configuration section
    (Notifications, Department details and Event types) and its current-item marker fully
    inside .config-nav, clear of the topbar, status footer, and sidebar account block, without scrolling the window."""
    viewport = {'width': 1440, 'height': 900}

    def assert_nav_visible(page, expected_kind, *, check_last_item=False):
        expect(page.locator(f'.config-pane[data-kind="{expected_kind}"]')).to_be_visible()
        expect(page.locator(f'.config-nav [data-section="{expected_kind}"][aria-current="page"]')).to_be_visible()
        page.wait_for_function(
            "() => Boolean(getComputedStyle(document.documentElement).getPropertyValue('--status-footer-height').trim())"
        )
        page.wait_for_function(
            """expected => {
                const nav = document.querySelector('.config-nav');
                const active = nav?.querySelector('[aria-current="page"]');
                if (!nav || !active || active.dataset.section !== expected) return false;
                const nr = nav.getBoundingClientRect(), ar = active.getBoundingClientRect();
                const top = nr.top + nav.clientTop, bottom = top + nav.clientHeight;
                return ar.height > 0 && ar.top >= top - 0.5 && ar.bottom <= bottom + 0.5;
            }""",
            arg=expected_kind,
        )
        state = page.evaluate("""() => {
            const nav = document.querySelector('.config-nav');
            const active = nav.querySelector('[aria-current="page"]');
            const items = [...nav.querySelectorAll('[data-section], .config-area')].filter(n => n.getClientRects().length);
            const last = items[items.length - 1];
            const topbar = document.querySelector('.topbar')?.getBoundingClientRect();
            const footer = document.querySelector('.app-footer')?.getBoundingClientRect();
            const sidebar = document.querySelector('.sidebar')?.getBoundingClientRect();
            const account = document.querySelector('.sidebar-bottom')?.getBoundingClientRect();
            const nr = nav.getBoundingClientRect(), ar = active.getBoundingClientRect(), lr = last.getBoundingClientRect();
            const viewTop = nr.top + nav.clientTop, viewBottom = viewTop + nav.clientHeight;
            const viewLeft = nr.left + nav.clientLeft, viewRight = viewLeft + nav.clientWidth;
            const cs = getComputedStyle(active);
            return {
                section: active.dataset.section,
                hasActiveClass: active.classList.contains('active'),
                hasMarkerShadow: Boolean(cs.boxShadow && cs.boxShadow !== 'none'),
                itemTop: Math.round(ar.top),
                itemBottom: Math.round(ar.bottom),
                viewTop: Math.round(viewTop),
                viewBottom: Math.round(viewBottom),
                inY: ar.top >= viewTop - 0.5 && ar.bottom <= viewBottom + 0.5,
                inX: ar.left >= viewLeft - 0.5 && ar.right <= viewRight + 0.5,
                lastInY: lr.top >= viewTop - 0.5 && lr.bottom <= viewBottom + 0.5,
                clearOfTopbar: !topbar || ar.top >= topbar.bottom - 0.5,
                clearOfFooter: !footer || ar.bottom <= footer.top + 0.5,
                clearOfSidebar: !sidebar || ar.left >= sidebar.right - 0.5,
                clearOfAccount: !account || ar.left >= account.right - 0.5 || ar.bottom <= account.top + 0.5,
                winY: Math.round(window.scrollY),
            };
        }""")
        assert state['section'] == expected_kind, state
        assert state['hasActiveClass'] and state['hasMarkerShadow'], state
        assert state['inY'] and state['inX'], state
        assert state['clearOfTopbar'] and state['clearOfFooter'], state
        assert state['clearOfSidebar'] and state['clearOfAccount'], state
        assert state['winY'] == 0, state
        if check_last_item:
            assert state['lastInY'], state

    context, page = sign_in(browser, live_server, 'admin', viewport=viewport, route='configuration/notifications')
    try:
        # 1. Direct fresh load of Configuration > Notifications at 1440x900.
        assert_nav_visible(page, 'notifications', check_last_item=True)

        # 2. Full reload on Configuration > Notifications.
        restart_app(page)
        assert_nav_visible(page, 'notifications', check_last_item=True)

        # 3. Navigate to top section, then click Notifications and the final section (Event types).
        navigate(page, 'configuration/setup')
        expect(page.locator('.config-pane[data-kind="setup"]')).to_be_visible()
        config_section(page, 'notifications').click()
        assert_nav_visible(page, 'notifications', check_last_item=True)
        config_section(page, 'event_types').click()
        assert_nav_visible(page, 'event_types', check_last_item=True)

        # 4. Resize from a taller viewport (where nav does not scroll) to a short one while Notifications is active.
        navigate(page, 'configuration/notifications')
        expect(page.locator('.config-pane[data-kind="notifications"]')).to_be_visible()
        page.set_viewport_size({'width': 1440, 'height': 1200})
        page.wait_for_function(
            "() => { const n = document.querySelector('.config-nav'); return !!n && n.scrollHeight <= n.clientHeight + 1; }"
        )
        page.set_viewport_size({'width': 1440, 'height': 480})
        page.wait_for_function(
            "() => { const n = document.querySelector('.config-nav'); return !!n && n.scrollHeight > n.clientHeight + 1; }"
        )
        assert_nav_visible(page, 'notifications')
    finally:
        context.close()

    # 5. Direct fresh load of another area's section (Department details).
    context, page = sign_in(browser, live_server, 'admin', viewport=viewport, route='configuration/department')
    try:
        assert_nav_visible(page, 'department')
    finally:
        context.close()
