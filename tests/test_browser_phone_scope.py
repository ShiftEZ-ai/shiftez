"""Phone scope : on a phone Rota is for employees. Home, the Schedule
(own published duties), Requests (incl. deciding them) and the Inbox open there for every role (QA-113); every other page says "Best on a desktop"
with Back to Home and Continue anyway. Desktops and tablets keep everything. Every other browser test bypasses the notice
(test_browser.Clocked), so the operator screens' phone layouts stay tested; these tests turn it on (phone_notice=True)."""
import json
import os
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect

from packages.contracts.schemas import ROLE_NAMES

from .browser_seed import authenticated, seeded
from .conftest import TEST_PASSWORD
from .governance_support import identity
from .test_browser import PRIOR_APP, browser, live_server, prior_app_server, new_context, open_app, sign_in, navigate, expect_loaded, save_dialog, fill_sign_in  # noqa: F401
from .test_browser_fairness_dashboard import against_guide
from .test_browser_requests import published, day, new_request

pytestmark = pytest.mark.browser
PHONE = {'width': 390, 'height': 844}
DESKTOP = {'width': 1440, 'height': 1000}
SHOTS = os.getenv('PHONE_SCOPE_SHOTS')
# The phone choices under the neutral name, and under a previous bundle's (synthetic) name when the deployment names it.
LEGACY_PHONE_CONTINUE = f'{PRIOR_APP}.phone-continue'
PHONE_CONTINUE = 'rota.phone-continue'


def choices(page):
    """The phone choices under both names: the neutral copy's value, then the previous name's (storage_names.ts)."""
    return page.evaluate('''keys => keys.map((key, i) => {
        const raw = sessionStorage.getItem(key);
        return raw === null ? null : JSON.parse(i ? raw : JSON.parse(raw).value);
    })''', [PHONE_CONTINUE, LEGACY_PHONE_CONTINUE])
# Desktop-only addresses and the page name the notice gives them. People opens on a phone as Where is everyone for
# whoever reads the timeline .
DESKTOP_ONLY = [('schedule/issues?view=checks', 'Fix list'), ('schedule/week?edit=00000000-0000-0000-0000-000000000000', 'Schedule planning'),
                ('programmes', 'Programmes & rotations'), ('insights', 'Insights'), ('rules', 'Rules'),
                ('configuration', 'Configuration'), ('access/people', 'Access & approvals'), ('system', 'System')]


def phone(browser, origin, role, theme='light', viewport=PHONE, *, route=None):
    context = new_context(browser, viewport, phone_notice=True)
    try:
        cookies = getattr(getattr(browser, 'harness', None), 'browser_auth', {}).get(role, {})
        if not authenticated(context, origin, cookies):
            reply = context.request.post(origin + '/auth/login', data={'username': role, 'password': TEST_PASSWORD}, headers={'origin': origin})
            assert reply.ok, f'Sign-in failed (HTTP {reply.status})'
        context.add_init_script(f"try{{if(!localStorage.getItem('rota.prefs'))localStorage.setItem('rota.prefs',JSON.stringify({{forms:'all',theme:{json.dumps(theme)}}}))}}catch(e){{}}")
        page = open_app(context, origin, route=route)
        expect(page.get_by_role('button', name=re.compile(r'^Account menu, '))).to_be_visible(timeout=20000)
        if route is not None:
            expect_loaded(page, route)
            expect(page.locator('#main [role=alert]')).to_have_count(0)
        else:
            expect(page.locator('#main[data-loaded-view]')).to_have_count(1, timeout=30000)
        return context, page
    except BaseException:
        context.close()
        raise


@seeded
def _role_ready(h, role):
    if role not in h.seed['identities']:
        identity(h, role, [role])
    h.client(role)


@seeded
def _review_route(h):
    h.command('admin', 'review_route.create', {'name': 'Phone decided route', 'purpose': 'rota', 'starts_on': '2027-03-01',
        'ends_on': '2027-04-01', 'definition': {'schema_version': 1, 'steps': [{'key': 'clinical_review',
        'label': 'Independent clinical review', 'role': 'approver', 'escalation_role': 'programme_lead'}],
        'urgent_steps': None}, 'reason': 'Phone approval browser check'})
    h.client('approver')


@seeded
def _published_staff(h, days=1):
    published(h, days=days)
    h.client('staff')


@seeded
def _published_leave_users(h):
    published(h)
    h.client('staff')
    h.client('approver')


@seeded
def _schedule_planning_draft(h):
    published(h)
    return h.workspace('Phone planning draft', day(10), day(17))


@seeded
def _all_desktop_user(h):
    identity(h, 'admin_coordinator_staff', ['admin', 'coordinator', 'staff'], h.seed['people'][0])
    h.client('admin_coordinator_staff')


@seeded
def _multi_role_phone(h, roles):
    published(h)
    draft = h.workspace('Phone draft', day(10), day(17))  # planner work on Home's Needs you at a desk, never on a phone
    # A draft without a current check is a row a phone shows too, with its Fix list (coordinator ruling 7 Nov 2026,
    # home.ts 'unchecked'; test_browser_fix_list_qa3). Checked with nothing to fix, it is no row: check it first, so
    # the assertion below never depends on whether the automatic check finished before Home was read.
    h.lifecycle(draft, 'validate')
    username = '_'.join(roles)
    identity(h, username, list(roles), h.seed['people'][0])
    assert not [i for i in h.get('coordinator', '/api/home')['attention'] if i.get('rota_id') == draft['id']]
    h.client(username)
    return draft, username


@seeded
def _schedule_tools_user(h, roles, linked):
    published(h)
    username = 'tools_' + '_'.join(roles)
    identity(h, username, list(roles), h.seed['people'][0] if linked else None)
    h.client(username)
    return username


def nav(page):
    return page.eval_on_selector_all('#department-nav [data-route]', 'bs => bs.map(b => b.dataset.route)')


def notice(page, name):
    box = page.locator('#main .desktop-only')
    expect(box.get_by_role('heading', name='Best on a desktop', exact=True)).to_be_visible(timeout=20000)
    expect(box.locator('p')).to_have_text(f'{name} is built for a larger screen.')  # one line naming the page (L16)
    return box


def shot(page, name):
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(SHOTS) / f'{name}.png'))


@pytest.mark.parametrize('role,theme,pages', [
    ('staff', 'light', ['home', 'schedule', 'requests', 'people']), ('staff', 'dark', ['home', 'schedule', 'requests', 'people']),
    ('approver', 'dark', ['home', 'schedule', 'requests', 'people', 'access']), ('coordinator', 'light', ['home', 'schedule', 'requests', 'people', 'access']),
    ('admin', 'dark', ['home', 'schedule', 'requests', 'people', 'access']), ('auditor', 'light', ['home', 'schedule', 'requests', 'people', 'access'])])
def test_phone_navigation_lists_only_phone_views(browser, live_server, h, role, theme, pages):
    """QA-113: every account that may open them gets the published Schedule and Requests, with or without a person link;
    everyone gets Home, its phone version (H-04); whoever reads the team's timeline gets People as Where is everyone
    , staff their contact directory; approvers and route readers Access & approvals › Review routes
    ."""
    _role_ready(h, role)
    context, page = phone(browser, live_server, role, theme)
    try:
        expect(page.locator('html')).to_have_attribute('data-theme', theme)
        assert nav(page) == pages
        expect_loaded(page, 'home')
        expect(page.locator('#main .desktop-only')).to_have_count(0)
        # The employee Home: no planner panels, whatever else the account does; a coordinator keeps Today (a short list,
        # no table) and Away today (B6, D10).
        expect(page.locator('#main .home-rota, #main .ov-recent, #main .setup-card')).to_have_count(0)
        expect(page.locator('#main .home-today, #main .home-away')).to_have_count(2 if role in ('coordinator', 'admin') else 0)  # an admin acts as coordinator
        expect(page.locator('#main .home-today table')).to_have_count(0)
        expect(page.get_by_role('button', name='New rota', exact=True)).to_have_count(0)
        # Search lists the same pages only.
        page.keyboard.press('Control+k')
        palette = page.get_by_role('dialog').filter(has=page.get_by_role('combobox'))
        expect(palette.first).to_be_visible()
        expect(page.get_by_role('option', name=re.compile(r'^Rules'))).to_have_count(0)
        # Commands follow the same rule: no planning or setup actions, no People results.
        expect(page.get_by_role('option').first).to_be_visible()
        expect(page.get_by_role('option', name=re.compile(r'New rota|New announcement|Auto-schedule', re.I))).to_have_count(0)
        expect(page.get_by_role('option', name=re.compile(r'Staff 01\(test\)'))).to_have_count(0)
        page.keyboard.press('Escape')
        if role == 'staff':
            shot(page, f'home-staff-{theme}')
    finally:
        context.close()


@pytest.mark.parametrize('role', ROLE_NAMES)
def test_every_role_lands_on_a_usable_home_on_a_phone(browser, live_server, h, role):
    """H-04 / N-04: no account lands on "Best on a desktop" (whose Back to Home looped onto itself): Home is always the
    phone Home, the menu lists it, and nothing offers Home while on Home. The Billing manager's one page is their Home."""
    start = 'configuration' if role == 'billing' else 'home'
    _role_ready(h, role)
    context, page = phone(browser, live_server, role, 'dark')
    try:
        expect_loaded(page, start)
        expect(page.locator('#main .desktop-only')).to_have_count(0)
        expect(page.get_by_role('button', name='Back to Home', exact=True)).to_have_count(0)
        expect(page.locator('#main .config-pane[data-kind=billing]' if role == 'billing' else '#main .home-needs')).to_be_visible()
        assert start in nav(page)
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
    finally:
        context.close()


@pytest.mark.parametrize('role,theme', [('staff', 'light'), ('programme_lead', 'dark'), ('auditor', 'light')])
def test_employee_views_and_approvals_open_on_a_phone_for_every_role(browser, live_server, h, role, theme):
    """QA-113 : Requests and the published Schedule never show "Best on a desktop", whatever the role and
    with or without a person link; the route table's `phone` flag is the one place that decides."""
    assert role in ROLE_NAMES
    _role_ready(h, role)
    context, page = phone(browser, live_server, role, theme, route='requests')
    try:
        for view in ('requests', 'schedule'):
            if view != 'requests':
                navigate(page, view)
            expect_loaded(page, view)
            expect(page.locator('#main .desktop-only')).to_have_count(0)
            expect(page.get_by_role('heading', name='Best on a desktop', exact=True)).to_have_count(0)
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
            shot(page, f'{view}-{role}-{theme}')
    finally:
        context.close()


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_approver_decides_review_routes_on_a_phone(browser, live_server, h, theme):
    """QA-113 : Access & approvals opens on a phone as its approvals part, with no gate and no
    "Not optimised for phones": each route a card with stacked steps and a 44px Activate route that keeps its reason
    and confirm. Access administration (self-approval, delegation, People & roles) stays on the desktop."""
    _review_route(h)
    context, page = phone(browser, live_server, 'approver', theme, route='access')
    try:
        assert 'access' in nav(page)
        expect_loaded(page, 'access')
        expect(page.locator('#main .desktop-only, #main .phone-banner')).to_have_count(0)
        expect(page.get_by_role('tab')).to_have_count(0)  # only Review routes: no tab into the desktop notice
        card = page.locator('section.route-card').filter(has_text='Phone decided route')
        expect(card.locator('.route-steps li')).to_have_count(1)
        expect(card.locator('.route-steps')).to_contain_text('Independent clinical review')
        expect(card.locator('table')).to_have_count(0)
        expect(page.get_by_role('button', name='Propose review route', exact=True)).to_have_count(0)
        expect(page.locator('#main')).to_contain_text('Self-approval permissions and review delegation need a desktop.')
        activate = card.get_by_role('button', name='Activate route', exact=True)
        assert activate.bounding_box()['height'] >= 44
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
        shot(page, f'access-approver-{theme}')
        activate.click()
        form = page.get_by_role('dialog')
        form.get_by_label('Reason', exact=True).fill('Independently activate on a phone')
        save_dialog(form, 'Confirm')
        expect(page.locator('.toast', has_text='Phone decided route is active.')).to_be_visible()
        expect(card.locator('.badge').first).to_have_text(re.compile('Active'))
    finally:
        context.close()


def test_staff_open_the_contact_directory_on_a_phone(browser, live_server, h):
    """finding a colleague is an employee view; staff's People opens on a phone, no gate."""
    _role_ready(h, 'staff')
    context, page = phone(browser, live_server, 'staff', route='people')
    try:
        expect_loaded(page, 'people')
        expect(page.locator('#main .desktop-only')).to_have_count(0)
        expect(page.get_by_label('Search people', exact=True)).to_be_visible()
        expect(page.locator('#main .dt-card').first).to_be_visible()
        expect(page.get_by_role('heading', name='No people yet', exact=True)).to_have_count(0)
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
    finally:
        context.close()


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_staff_open_my_hours_directly_on_a_phone(browser, live_server, h, theme):
    """Employee self-service (My hours) opens directly on a 390 px phone without the desktop gate, phone banner, or team
    tabs; desktop-only Insights tabs stay gated."""
    _published_staff(h, days=2)
    context, page = phone(browser, live_server, 'staff', theme)
    try:
        expect_loaded(page, 'home')
        page.get_by_role('button', name='My hours & fairness', exact=True).click()
        expect_loaded(page, 'insights')
        expect(page.locator('#main')).to_have_attribute('data-loaded-tab', 'fairness')
        expect(page.locator('.fx-page')).to_have_attribute('data-ready', 'true', timeout=20000)
        expect(page.locator('#main .desktop-only, #main .phone-banner')).to_have_count(0)
        expect(page.get_by_role('heading', name='Best on a desktop', exact=True)).to_have_count(0)
        expect(page.locator('#main')).not_to_contain_text('Not optimised for phones.')
        expect(page.locator('.topbar h1')).to_have_text('My hours')
        expect(page.get_by_role('tab')).to_have_count(0)
        expect(page.locator('[data-section=score]')).to_have_count(0)
        dist = against_guide(page)
        expect(dist.locator('h2')).to_have_text('Your duties')
        expect(dist.locator('.fx-drow')).to_have_count(1)
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        # A direct reload on #insights/fairness also stays ungated and banner-free.
        page.reload()
        expect_loaded(page, 'insights')
        expect(page.locator('#main')).to_have_attribute('data-loaded-tab', 'fairness')
        expect(page.locator('.fx-page')).to_have_attribute('data-ready', 'true', timeout=20000)
        expect(page.locator('#main .desktop-only, #main .phone-banner')).to_have_count(0)
        expect(page.locator('.topbar h1')).to_have_text('My hours')
        expect(page.get_by_role('tab')).to_have_count(0)
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        # Desktop-only Insights tabs keep the desktop gate on a phone.
        page.evaluate("location.hash = 'insights/exports'")
        notice(page, 'Insights')
    finally:
        context.close()


def test_coordinator_planner_editing_keeps_the_desktop_notice_on_a_phone(browser, live_server, h):
    _role_ready(h, 'coordinator')
    context, page = phone(browser, live_server, 'coordinator')
    try:
        page.evaluate('a => location.hash = a', DESKTOP_ONLY[1][0])
        expect(notice(page, 'Schedule planning').get_by_role('button', name='Continue anyway', exact=True)).to_be_visible()
    finally:
        context.close()


OPEN_PUBLISHED = 'Open the published schedule'


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_schedule_planning_notice_opens_the_published_schedule_on_a_phone(browser, live_server, h, theme):
    """A planner on a draft's address on a phone gets a quiet third action, Open the published schedule, between Back to
    Home and Continue anyway, when the Schedule's `phone` test lets them read it there: it opens the phone menu's Schedule
    with no draft, and Back returns to the notice. Other desktop-only pages keep two actions."""
    draft = _schedule_planning_draft(h)
    address = f"schedule/week?edit={draft['id']}"
    context, page = phone(browser, live_server, 'coordinator', theme)
    try:
        page.evaluate('a => location.hash = a', address)
        box = notice(page, 'Schedule planning')
        expect(box.get_by_role('button')).to_have_text(['Back to Home', OPEN_PUBLISHED, 'Continue anyway'])
        # The three actions fit 390 wide: each inside the screen, no sideways scroll.
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
        for b in box.get_by_role('button').all():
            r = b.bounding_box()
            assert r['x'] >= 0 and r['x'] + r['width'] <= PHONE['width'], r
        shot(page, f'notice-published-schedule-{theme}')
        box.get_by_role('button', name=OPEN_PUBLISHED, exact=True).click()
        expect_loaded(page, 'schedule')
        expect(page.locator('#main .desktop-only, #main .phone-banner')).to_have_count(0)
        expect(page.locator('#main .planner-toolbar')).to_be_visible()
        assert draft['id'] not in page.evaluate('location.hash')  # the published schedule: no draft named
        page.go_back()
        expect(notice(page, 'Schedule planning').get_by_role('button', name=OPEN_PUBLISHED, exact=True)).to_be_visible()
        assert draft['id'] in page.evaluate('location.hash')
        # The Fix list's All checks keeps its two actions.
        page.evaluate('a => location.hash = a', DESKTOP_ONLY[0][0])
        expect(notice(page, 'Fix list').get_by_role('button')).to_have_text(['Back to Home', 'Continue anyway'])
    finally:
        context.close()


def test_the_planning_notice_takes_the_place_of_the_published_schedule(browser, live_server, h):
    """A draft's link opened while the published schedule is on screen: the notice stands alone, never under the grid."""
    draft = _schedule_planning_draft(h)
    context, page = phone(browser, live_server, 'coordinator', route='schedule')
    try:
        expect(page.locator('#main .planner-main')).to_be_visible()
        page.locator('.planner-toolbar button:visible').first.focus()
        page.evaluate('a => location.hash = a', f"schedule/week?edit={draft['id']}")
        box = notice(page, 'Schedule planning')
        expect(page.locator('#main')).to_be_focused()
        expect(page.locator('#main .planner-main, .planner-bar')).to_have_count(0)
        assert page.locator('#main > *').count() == 1
        box.get_by_role('button', name=OPEN_PUBLISHED, exact=True).click()
        expect(page.locator('#main .planner-main')).to_be_visible()
        expect(page.locator('#main .desktop-only')).to_have_count(0)
        page.go_back()
        notice(page, 'Schedule planning').get_by_role('button', name='Continue anyway', exact=True).click()
        expect(page.locator('#main .planner-main')).to_be_visible()
        expect(page.locator('#main .desktop-only')).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('view', ['home', 'requests'])
def test_phone_home_primary_is_an_icon_in_the_title_row_before_the_bell(browser, live_server, h, view):
    """H-24: on a phone, a page's icon-only action (New request; also Inbox's Mark all as read, by the same rule) sits in the top bar row (not
    a row of its own), beside the bell in both the visual and the keyboard order — the same on every page."""
    _role_ready(h, 'staff')
    context, page = phone(browser, live_server, 'staff', route=view)
    try:
        expect_loaded(page, view)
        top = page.locator('.topbar')
        new = top.get_by_role('button', name='New request', exact=True)
        bell = top.get_by_role('button', name=re.compile(r'^Inbox'))
        expect(new).to_be_visible()
        title, plus, inbox = (x.bounding_box() for x in (top.locator('h1'), new, bell))
        assert title['x'] < plus['x'] < inbox['x']
        assert abs((plus['y'] + plus['height'] / 2) - (inbox['y'] + inbox['height'] / 2)) < 4
        assert top.bounding_box()['height'] <= 64
        assert inbox['x'] - (plus['x'] + plus['width']) < 24  # next to the bell, not floating mid-bar
        new.focus()
        page.keyboard.press('Tab')
        expect(bell).to_be_focused()
        new.click()
        expect_loaded(page, 'requests')
        expect(page.get_by_role('dialog')).to_be_visible()
    finally:
        context.close()


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_every_desktop_only_route_shows_the_notice_and_leads_home(browser, live_server, h, theme):
    # Include admin so the account is permitted to open every desktop-only route (including access/people);
    # S-32 refuses role-restricted tabs with Restricted page before the phone desktop notice.
    _all_desktop_user(h)
    context, page = phone(browser, live_server, 'admin_coordinator_staff', theme)
    try:
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        for address, name in DESKTOP_ONLY:
            page.evaluate('a => location.hash = a', address)
            box = notice(page, name)
            expect(box.get_by_role('button', name='Back to Home', exact=True)).to_be_visible()
            expect(box.get_by_role('button', name='Continue anyway', exact=True)).to_be_visible()
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
        shot(page, f'desktop-only-{theme}')
        # A deep link (e-mail, notification) never breaks: Back to Home leads to the employee Home.
        page.get_by_role('button', name='Back to Home', exact=True).click()
        expect_loaded(page, 'home')
        expect(page.locator('#main .desktop-only')).to_have_count(0)
        assert not errors, errors
    finally:
        context.close()


def test_system_delivery_never_edits_on_a_phone_for_the_operator(browser, live_server, h):
    """System › Delivery is desktop-only operator editing: no phone navigation entry; a link and a desktop window
    narrowed to a phone show the desktop notice; continued anyway, the switches are read-only with no Save or Undo."""
    _role_ready(h, 'operator')
    context, page = phone(browser, live_server, 'operator')
    try:
        assert 'system' not in nav(page)
        page.evaluate("location.hash = 'system/delivery'")
        box = notice(page, 'System')
        expect(page.get_by_role('switch', name='System push delivery')).to_have_count(0)
        box.get_by_role('button', name='Continue anyway', exact=True).click()
        expect_loaded(page, 'system/delivery')
        for name in ('System push delivery', 'Pause calendar feeds'):
            expect(page.get_by_role('switch', name=name)).to_be_disabled()
        expect(page.get_by_role('button', name='Save…')).to_have_count(0)
        expect(page.get_by_role('button', name='Undo last change')).to_have_count(0)
        expect(page.get_by_text('Change these on a desktop.', exact=True)).to_be_visible()
    finally:
        context.close()
    context, page = phone(browser, live_server, 'operator', viewport=DESKTOP, route='system/delivery')
    try:
        expect(page.get_by_role('switch', name='System push delivery')).to_be_enabled()
        page.set_viewport_size(PHONE)
        notice(page, 'System')
        expect(page.get_by_role('switch', name='System push delivery')).to_have_count(0)
        expect(page.get_by_role('button', name='Save…')).to_have_count(0)
    finally:
        context.close()


def test_continue_anyway_opens_the_page_with_a_banner_and_is_remembered_per_route(browser, live_server, h):
    _role_ready(h, 'coordinator')
    context, page = phone(browser, live_server, 'coordinator')
    try:
        page.evaluate("location.hash = 'rules'")
        notice(page, 'Rules').get_by_role('button', name='Continue anyway', exact=True).click()
        expect_loaded(page, 'rules')
        banner = page.locator('#main .phone-banner')
        expect(banner).to_contain_text('Not optimised for phones.')
        # No previous prefix is served here: the neutral name only.
        assert choices(page) == [['rules'], None]
        # The navigation still lists only the phone views (a coordinator's Schedule changes published sessions, D10).
        assert nav(page) == ['home', 'schedule', 'requests', 'people', 'access']  # Review routes is a phone tab (QA-113)
        banner.get_by_role('button', name='Dismiss', exact=True).click()
        expect(banner).to_have_count(0)
        # Remembered for this route for the session (a reload too); dismissed stays dismissed this visit.
        navigate(page, 'home')
        navigate(page, 'rules')
        expect(page.locator('#main .desktop-only, #main .phone-banner')).to_have_count(0)
        page.reload()
        expect_loaded(page, 'rules')
        expect(page.locator('#main .phone-banner')).to_have_count(1)
        # Other routes still ask.
        page.evaluate("location.hash = 'configuration'")
        notice(page, 'Configuration')
        # Signing out leaves nothing in browser storage, the remembered choice included.
        page.get_by_role('button', name=re.compile(r'^Account menu, ')).click()
        page.get_by_role('menuitem', name='Sign out', exact=True).click()
        expect(page.get_by_label('Username or email', exact=True)).to_be_visible()
        assert choices(page) == [None, None]
    finally:
        context.close()


@pytest.mark.parametrize('source', ['legacy', 'neutral', 'previous bundle since'])
def test_phone_continuation_reads_the_current_choice_under_either_name(browser, prior_app_server, source):
    # A deployment that names the previous bundle's prefix. 'legacy': that bundle's choice, read after the deploy.
    # 'neutral': as this bundle writes it, under both names.
    # 'previous bundle since': a tab reloaded onto the previous bundle changed the choice, so the neutral copy is stale.
    context, page = phone(browser, prior_app_server, 'coordinator')
    try:
        neutral = {'value': '["programmes"]', 'legacy': '["programmes"]'} if source == 'previous bundle since' else \
            {'value': '["rules"]', 'legacy': '["rules"]'}
        page.evaluate('''([keys, neutral, withNeutral]) => {
            sessionStorage.setItem(keys[1], '["rules"]');
            if (withNeutral) sessionStorage.setItem(keys[0], JSON.stringify(neutral));
            location.hash = 'rules';
        }''', [[PHONE_CONTINUE, LEGACY_PHONE_CONTINUE], neutral, source != 'legacy'])
        page.reload()
        expect_loaded(page, 'rules')
        expect(page.locator('#main .phone-banner')).to_have_count(1)
        page.evaluate("location.hash = 'programmes'")
        # Never continued in the current choice, so the notice shows even where the stale copy named the page.
        notice(page, 'Programmes & rotations').get_by_role('button', name='Continue anyway', exact=True).click()
        expect_loaded(page, 'programmes')
        assert choices(page) == [['rules', 'programmes']] * 2

        # A choice the previous bundle wrote since is cleared under both names at sign-out.
        page.evaluate("key => sessionStorage.setItem(key, '[\"rules\"]')", LEGACY_PHONE_CONTINUE)
        page.get_by_role('button', name=re.compile(r'^Account menu, ')).click()
        page.get_by_role('menuitem', name='Sign out', exact=True).click()
        expect(page.get_by_label('Username or email', exact=True)).to_be_visible()
        assert choices(page) == [None, None]
    finally:
        context.close()


def test_a_restored_tab_sent_to_sign_in_forgets_its_phone_choices(browser, prior_app_server):
    # A tab on the previous bundle signed out while this one sat in the page cache. Restored, this tab forgets the
    # choices it held in memory as well as in storage, so whoever signs in next sees the notice again.
    context, page = phone(browser, prior_app_server, 'coordinator')
    try:
        page.evaluate("location.hash = 'rules'")
        notice(page, 'Rules').get_by_role('button', name='Continue anyway', exact=True).click()
        expect_loaded(page, 'rules')
        expect(page.locator('#main .phone-banner')).to_have_count(1)
        page.evaluate('key => localStorage.setItem(key, String(Date.now()))', f'{PRIOR_APP}.signed-out-at')
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
        expect(page.get_by_label('Username or email', exact=True)).to_be_visible()
        assert choices(page) == [None, None]
        fill_sign_in(page, 'coordinator')
        expect(page.get_by_role('button', name=re.compile(r'^Account menu, '))).to_be_visible()
        page.evaluate("location.hash = 'rules'")
        notice(page, 'Rules')
        expect(page.locator('#main .phone-banner')).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('roles,theme', [(['coordinator', 'staff'], 'light'), (['admin', 'staff'], 'dark')])
def test_multi_role_accounts_get_the_employee_views_on_a_phone(browser, live_server, h, roles, theme):
    draft, username = _multi_role_phone(h, tuple(roles))
    context, page = phone(browser, live_server, username, theme)
    try:
        assert nav(page) == ['home', 'schedule', 'requests', 'people', 'access']  # Review routes is a phone tab (QA-113)
        expect_loaded(page, 'home')
        main = page.locator('#main')
        expect(main.locator('.home-rota, .ov-recent, .setup-card')).to_have_count(0)
        expect(main.locator('.home-today, .home-away')).to_have_count(2 if {'coordinator', 'admin'} & set(roles) else 0)  # an admin acts as coordinator
        expect(page.get_by_role('button', name='New rota', exact=True)).to_have_count(0)
        # No link into the planners' Schedule, which is desktop-only on a phone.
        expect(main.get_by_text('Open in Schedule')).to_have_count(0)
        expect(main.locator('.home-needs')).to_be_visible()
        expect(main.locator('.home-needs')).not_to_contain_text('Phone draft')
        # Their next duty as staff see it (Coming up), not the planner's My next duties.
        expect(main.get_by_role('heading', name='Coming up', exact=True)).to_be_visible()
        # The Schedule is their own published duties: no draft switcher, no planning.
        navigate(page, 'schedule')
        expect(page.locator('.rota-switcher')).to_have_count(0)
        expect(page.get_by_role('button', name='Auto-schedule')).to_have_count(0)
        expect(page.locator('#main .desktop-only')).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('roles,linked', [(['coordinator'], False), (['coordinator', 'staff'], True)])
def test_schedule_tools_on_a_phone_are_the_same_set_whatever_the_role_mix(browser, live_server, h, roles, linked):
    """DESIGN.md § Phone scope, Schedule tools on a phone: each tool's `phone` flag decides, never the role mix. At 390 a
    coordinator alone and a coordinator who also holds staff both get Print or export… and Published versions…, and
    never Change a published rota… (planner editing); at 1440 the full menu is unchanged."""
    username = _schedule_tools_user(h, tuple(roles), linked)
    for viewport, key, change in ((PHONE, f'schedule/week/{day()}', 0), (DESKTOP, f'schedule/week/{day()}?edit=none', 1)):
        context, page = phone(browser, live_server, username, viewport=viewport, route=key)
        try:
            page.get_by_role('button', name='Schedule tools', exact=True).click()
            menu = page.get_by_role('menu', name='Schedule tools', exact=True)
            for name in ('Print or export…', 'Published versions…'):
                expect(menu.get_by_role('menuitem', name=name, exact=True)).to_be_visible()
            expect(menu.get_by_role('menuitem', name='Change a published rota…', exact=True)).to_have_count(change)
        finally:
            context.close()


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_staff_ask_for_leave_and_an_approver_decides_it_on_a_phone(browser, live_server, h, theme):
    _published_leave_users(h)
    context, page = phone(browser, live_server, 'staff', theme)
    try:
        page.get_by_role('button', name='New request', exact=True).click()
        dialog = page.get_by_role('dialog', name='New request')
        dialog.get_by_role('radio', name=re.compile('^Leave')).check()
        dialog.get_by_label('All day').check()
        dialog.get_by_label('First day', exact=True).fill(day())
        dialog.get_by_label('Last day', exact=True).fill(day())
        dialog.get_by_label('Type', exact=True).select_option(label='Annual')
        dialog.get_by_label('Reason', exact=True).fill('Family event')
        dialog.get_by_role('button', name='Send request', exact=True).click()
        expect(page.get_by_text('Request submitted, not yet approved.')).to_be_visible()
        expect(page.locator('#main .dt-card').filter(has_text='Leave')).to_contain_text('Waiting for approval')
    finally:
        context.close()
    context, page = phone(browser, live_server, 'approver', theme)
    try:
        # Home "Needs you" leads to the approvals list: what waits, its schedule impact, Approve / Decline.
        needs = page.locator('#main .home-needs')
        expect(needs).to_contain_text('Leave request')
        expect(needs.locator('li')).to_have_count(1)
        shot(page, f'home-approver-{theme}')
        needs.get_by_role('button', name='Review, Leave request,').click()
        expect_loaded(page, 'requests')
        card = page.locator('#main .dt-card').filter(has_text='Leave').first
        expect(card).to_contain_text('Approving opens 1 place')
        expect(card.get_by_role('button', name=re.compile(r'^Decline '))).to_be_visible()
        shot(page, f'approvals-{theme}')
        # The request opens full width on a phone: no resize grip (#246).
        card.locator('.request-title strong').click()
        expect(page.get_by_role('region', name='Annual')).to_be_visible()  # titled by its type
        expect(page.locator('.panel-grip:visible')).to_have_count(0)
        page.keyboard.press('Escape')
        expect(page.get_by_role('region', name='Leave')).to_have_count(0)
        card.get_by_role('button', name=re.compile(r'^Approve ')).click()
        page.get_by_role('dialog', name='Approve leave').get_by_role('button', name='Approve', exact=True).click()
        expect(page.locator('#toast-tray').get_by_text('Approved · ', exact=False)).to_be_visible()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
    finally:
        context.close()
    assert h.get('approver', '/api/requests/all?type=leave')['items'][0]['stage'] == 'approved'


def test_desktop_keeps_everything_and_a_narrowed_window_takes_the_phone_scope(browser, live_server, h):
    _role_ready(h, 'coordinator')
    context, page = phone(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        assert {'schedule', 'rules', 'configuration', 'people'} <= set(nav(page))
        page.keyboard.press('Control+k')
        expect(page.get_by_role('option', name='New rota')).to_be_visible()
        page.keyboard.press('Escape')
        navigate(page, 'rules')
        expect(page.locator('#main .desktop-only, #main .phone-banner')).to_have_count(0)
        # Narrowed below the phone breakpoint, the same rule applies at once; widened again, everything is back.
        page.set_viewport_size(PHONE)
        notice(page, 'Rules')
        assert nav(page) == ['home', 'schedule', 'requests', 'people', 'access']  # a coordinator changes published sessions on a phone (D10)
        page.set_viewport_size(DESKTOP)
        expect_loaded(page, 'rules')
        expect(page.locator('#main .desktop-only')).to_have_count(0)
        assert 'rules' in nav(page)
    finally:
        context.close()


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_the_phone_menu_is_a_modal_drawer(browser, live_server, h, theme):
    """N-03 / N-08: the phone menu opens over a scrim with the page behind inert; a tap on the scrim (or its close button)
    closes it and focus returns to Menu. Its head is the department and a close button: no pin, no key chip, no empty
    account strip."""
    _role_ready(h, 'staff')
    context, page = phone(browser, live_server, 'staff', theme)
    try:
        menu = page.get_by_role('button', name='Menu', exact=True)
        menu.click()
        drawer = page.locator('.sidebar')
        expect(drawer).to_have_class(re.compile(r'\bnavigation-open\b'))
        expect(menu).to_have_attribute('aria-expanded', 'true')
        assert page.evaluate("document.querySelector('.workspace-shell').inert")
        for hidden in ['.pin-button', '.search-trigger kbd', '.brand-text strong', '.sidebar-bottom']:
            expect(drawer.locator(hidden)).to_be_hidden()
        expect(drawer.locator('.brand-text small')).to_be_visible()  # the department, once
        page.mouse.click(370, 500)  # the scrim, beside the 300px drawer
        expect(drawer).not_to_have_class(re.compile(r'\bnavigation-open\b'))
        expect(menu).to_have_attribute('aria-expanded', 'false')
        expect(menu).to_be_focused()
        assert not page.evaluate("document.querySelector('.workspace-shell').inert")
        menu.click()
        drawer.get_by_role('button', name='Close menu', exact=True).click()
        expect(drawer).not_to_have_class(re.compile(r'\bnavigation-open\b'))
        expect(menu).to_be_focused()
    finally:
        context.close()


def test_widening_past_the_phone_width_closes_the_phone_menu(browser, live_server, h):
    """N-03: the open phone menu makes the page behind it inert. Widened (a rotated tablet, a resized window) with the
    phone scope off, nothing redraws the page: the menu must still close, or the desktop page stays unusable."""
    _role_ready(h, 'coordinator')
    context, page = sign_in(browser, live_server, 'coordinator', PHONE)
    try:
        expect_loaded(page, 'home')
        page.get_by_role('button', name='Menu', exact=True).click()
        expect(page.locator('.sidebar')).to_have_class(re.compile(r'\bnavigation-open\b'))
        assert page.evaluate("document.querySelector('.workspace-shell').inert")
        page.set_viewport_size(DESKTOP)
        expect(page.locator('.sidebar')).not_to_have_class(re.compile(r'\bnavigation-open\b'))
        assert not page.evaluate("document.querySelector('.workspace-shell').inert")
        page.locator('#department-nav [data-route=people]').click()
        expect_loaded(page, 'people')
    finally:
        context.close()


def test_phone_schedule_toolbar_order_and_schedule_tools_escape_tooltip(browser, live_server, h):
    """At 390px on Schedule Month and Week, the toolbar follows the shared DESIGN.md and Tab reading order
    (Saved view -> period -> Search -> View settings) with Calendar layout inside View settings (never in the toolbar),
    and pressing Escape dismisses Schedule tools without leaving a lingering tooltip over Today."""
    _published_staff(h)
    context, page = phone(browser, live_server, 'staff', route=f'schedule/month/{day()}')
    try:
        for route in (f'schedule/month/{day()}', f'schedule/week/{day()}'):
            if route != f'schedule/month/{day()}':
                navigate(page, route)
            bar = page.locator('#main .planner-toolbar')
            saved = bar.locator('> .dt-saved')
            nav = bar.locator('> .wk-nav')
            search = bar.locator('> .dt-search-wrap')
            view_btn = bar.locator('> .dt-tool.dt-glyph')
            expect(saved).to_be_visible()
            expect(nav).to_be_visible()
            expect(search).to_be_visible()
            expect(view_btn).to_be_visible()
            expect(bar.locator('> .pv-range')).to_have_count(0)
            geo = page.evaluate("""() => {
              const bar = document.querySelector('#main .planner-toolbar');
              const saved = bar.querySelector(':scope > .dt-saved');
              const label = saved.querySelector('.dt-tool-label');
              const nav = bar.querySelector(':scope > .wk-nav');
              const search = bar.querySelector(':scope > .dt-search-wrap');
              const tool = bar.querySelector(':scope > .dt-tool.dt-glyph');
              const r = n => { const b = n.getBoundingClientRect(); return {x: b.x, y: b.y, w: b.width, h: b.height, bottom: b.bottom}; };
              return {saved: r(saved), labelText: label.textContent.trim(), labelW: label.getBoundingClientRect().width,
                      labelScroll: label.scrollWidth, labelClient: label.clientWidth,
                      nav: r(nav), search: r(search), tool: r(tool)};
            }""")
            assert geo['labelText'] == 'Default view' and geo['labelW'] >= 60 and geo['labelScroll'] <= geo['labelClient'] + 1, geo
            # Shared slot order matching visual and Tab order: Saved view -> period -> Search -> View settings.
            assert geo['nav']['y'] >= geo['saved']['bottom'] - 2, geo
            assert geo['search']['y'] >= geo['nav']['bottom'] - 2, geo
            assert geo['tool']['y'] >= geo['search']['bottom'] - 2, geo
        # Schedule tools opened and dismissed with Escape leaves no lingering tooltip over Today.
        page.get_by_role('button', name='Schedule tools', exact=True).click()
        expect(page.get_by_role('menu', name='Schedule tools', exact=True)).to_be_visible()
        page.keyboard.press('Escape')
        expect(page.get_by_role('menu', name='Schedule tools', exact=True)).to_have_count(0)
        page.clock.run_for(500)
        expect(page.locator('.help-tooltip')).to_have_count(0)
    finally:
        context.close()


# Every permitted Configuration address, the bare page included, is desktop-only on a phone (owner phone scope, 7 Dec 2026).
CONFIGURATION_ON_PHONE = {
    'admin': ['configuration', 'configuration/setup', 'configuration/department', 'configuration/locations',
              'configuration/auto_schedule'],
    'coordinator': ['configuration', 'configuration/setup', 'configuration/tags', 'configuration/announcements',
                    'configuration/auto_schedule'],
}
CONFIGURATION_LABELS = re.compile(r'^(Configuration|Setup guide|Department settings|Locations|Duty types|Auto-schedule)')


def configuration_options(page):
    return page.locator('.palette-item').filter(has=page.locator('.hint', has_text=re.compile(r'^Configuration$')))


@pytest.mark.parametrize('role', ['admin', 'coordinator'])
def test_configuration_is_desktop_only_on_a_phone(browser, live_server, h, role):
    """Configuration is desktop-only on a phone: no navigation or search entry, and every permitted deep link shows
    "Best on a desktop" with no Configuration form or list behind it; admin-only sections stay Restricted for
    coordinators, and the daily phone views stay open."""
    _role_ready(h, role)
    context, page = phone(browser, live_server, role)
    try:
        assert 'configuration' not in nav(page)
        page.keyboard.press('Control+k')
        search = page.get_by_role('dialog').filter(has=page.get_by_role('combobox')).get_by_role('combobox')
        expect(search).to_be_visible()
        expect(page.get_by_role('option').first).to_be_visible()
        expect(configuration_options(page)).to_have_count(0)
        expect(page.get_by_role('option', name=CONFIGURATION_LABELS)).to_have_count(0)
        for query in ('configuration', 'setup', 'department', 'locations', 'duty types', 'auto-schedule', 'timezone'):
            search.fill(query)
            expect(configuration_options(page)).to_have_count(0)
            expect(page.get_by_role('option', name=CONFIGURATION_LABELS)).to_have_count(0)
        page.keyboard.press('Escape')
        for address in CONFIGURATION_ON_PHONE[role]:
            navigate(page, 'home')
            expect_loaded(page, 'home')
            page.evaluate(f"location.hash = {json.dumps(address)}")
            notice(page, 'Configuration')
            expect(page.locator('#main .config-pane, #main .config-nav, #main form, #main table')).to_have_count(0)
            expect(page.locator('#main .phone-banner')).to_have_count(0)
        if role == 'coordinator':
            navigate(page, 'home')
            expect_loaded(page, 'home')
            page.evaluate("location.hash = 'configuration/department'")
            expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'restricted')
            expect(page.locator('#main .desktop-only')).to_have_count(0)
        for view in ('schedule', 'requests', 'inbox', 'people'):
            navigate(page, view)
            expect_loaded(page, view)
            expect(page.locator('#main .desktop-only')).to_have_count(0)
    finally:
        context.close()


def test_configuration_forms_and_lists_open_on_a_phone_while_auto_schedule_stays_gated(browser, live_server, h):
    """A desktop keeps every Configuration form and its search entries; narrowed to a phone the same address shows the
    desktop notice at once, and widened again the form is back. Keeps the historical node name for census continuity."""
    context, page = phone(browser, live_server, 'admin', viewport=DESKTOP, route='configuration/department')
    try:
        pane = page.locator('#main .config-pane[data-kind="department"]')
        expect(pane).to_be_visible()
        assert 'configuration' in nav(page)
        page.keyboard.press('Control+k')
        page.get_by_role('dialog').filter(has=page.get_by_role('combobox')).get_by_role('combobox').fill('department settings')
        expect(configuration_options(page).first).to_be_visible()
        page.keyboard.press('Escape')
        page.set_viewport_size(PHONE)
        notice(page, 'Configuration')
        expect(page.locator('#main .config-pane')).to_have_count(0)
        assert 'configuration' not in nav(page)
        page.set_viewport_size(DESKTOP)
        expect_loaded(page, 'configuration')
        expect(pane).to_be_visible()
        expect(page.locator('#main .desktop-only, #main .phone-banner')).to_have_count(0)
        assert 'configuration' in nav(page)
    finally:
        context.close()
