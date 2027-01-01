"""Hosted inventory of the configurations the role coverage contract can open."""
from collections import Counter
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
import uuid

import httpx
import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.schemas import ROLE_NAMES
from .browser_seed import seeded
from .conftest import TEST_PASSWORD, sqlite_harness
from .governance_support import identity
from .route_seed import add_plan
from .test_browser import (config_section,   # noqa: F401
    PAGE_LOAD_MS, ROOT, _live_server_env, _live_server_event, _wait_for_live_server,
    browser, expect_loaded, live_server, navigate, new_context, open_app,
)
from .test_browser_operator_role_coverage import NAV_HIDDEN, PAGES, ROLE_PAGES, ROLE_TABS, unread_item
from .test_browser_requests import leave
from .ui_coverage import DESKTOP_WIDTH, PHONE_WIDTH

pytestmark = pytest.mark.browser
WIDTHS = (DESKTOP_WIDTH, PHONE_WIDTH)
TOOLBAR = '.page-actions button,.dt-toolbar button'
ROW_ITEMS = '[role=menuitem]:not(.danger)'
LOCAL_GROUPS = '[role=tablist]:not(:has(> [id^=page-tab-])):visible'
# These POSTs compute results or previews without applying a change.
READ_POSTS = re.compile(r'/api/(?:'
    r'(?:account-onboarding|catalogue|commands|fairness|series|timeline|tags/[^/]+)/preview|'
    r'planner/(?:preview|continuation-preview|issues/replace-preview|fill-options|staffing-suggestions|why)|'
    r'rotation-board/reference-preview|people/properties|time/resolve|eligibilities/[^/]+/published-impact|'
    r'workspaces/[^/]+/(?:adjustment-effect|lead-context|readiness|observations/[^/]+/evidence)|'
    r'rules/catalogue/[^/]+/(?:check|effect)|policies/(?:check|[^/]+/(?:review|relax|promote-adjustment))|'
    r'bulk/(?:resolve|rows)|conditions/(?:resolve-operands?|parse-date))')


def viewport(width):
    return {'width': width, 'height': 900}


WRITE_BLOCKED_BODY = '{"error":{"code":"READ_ONLY_PROBE","message":"Writes are blocked during read-only inventory probes."}}'


def read_request(method, path):
    return method in {'GET', 'HEAD', 'OPTIONS'} or method == 'POST' and bool(READ_POSTS.fullmatch(path))


def prevent_writes(context):
    def guard(route):
        if read_request(route.request.method, urlsplit(route.request.url).path):
            route.fallback()
        else:
            # A definite 4xx refusal stops api.ts immediately instead of entering its 150 s
            # network-uncertainty confirmation loop (e.g. Mark all as read on Inbox).
            route.fulfill(status=405, content_type='application/json', body=WRITE_BLOCKED_BODY)
    context.route('**/*', guard)


@seeded
def seed_inventory(h):
    """Something on every page the walk opens: duties in the week it opens on and the next, a rota at every step on its
    way to publication, and a record in each list of Programmes."""
    first, second, third = h.seed['people']

    def add(kind, role='admin', /, **value):
        return h.configure(kind, value, role=role)['record']

    def rota(name, start, end, *duties):
        w = h.workspace(f'Fictional {name} inventory rota', start, end)
        for day, person in duties:
            w = h.shift(w, f'{day}T08:00:00+02:00', f'{day}T12:00:00+02:00', people=[person] if person else [])['workspace']
        return w

    year = {'starts_on': '2026-01-01', 'ends_on': '2027-01-01'}
    programme = add('programmes', name='Fictional inventory programme', starts_on='2026-01-01')
    cohort = add('cohorts', name='Fictional inventory cohort', programme_id=programme['id'], **year)
    block = add('rotation_types', name='Fictional inventory block', short_name='FI', starts_on='2026-01-01')
    add('programme_memberships', person_id=second, programme_id=programme['id'], **year)
    add('rotations', 'coordinator', person_id=second, cohort_id=cohort['id'], service_id=h.seed['services'][1],
        department_available=True, starts_on='2026-10-04', ends_on='2026-11-01')
    add('rotation_templates', name='Fictional inventory plan', programme_id=programme['id'],
        blocks=[{'rotation_type_id': block['id'], 'length': 4}])
    add('mentorships', 'coordinator', person_id=second, mentor_id=third, starts_on='2026-10-01', ends_on='2026-11-01',
        strength='preferred', assignment_type_ids=[h.seed['type']])
    add('programme_calendar_entries', name='Fictional inventory teaching', kind='academic_block',
        programme_id=programme['id'], starts_on='2026-10-12', ends_on='2026-10-16')
    leave(h, kind='meeting')
    h.publish(rota('current', '2026-09-27', '2026-10-04', ('2026-10-01', first), ('2026-10-03', third)))
    h.publish(rota('published', '2026-10-04', '2026-10-11', ('2026-10-04', first)))
    rota('draft', '2026-10-04', '2026-10-11', ('2026-10-04', first), ('2026-10-06', None))
    h.lifecycle(rota('submitted', '2026-10-11', '2026-10-18', ('2026-10-12', first)), 'submit')
    ready = h.lifecycle(rota('approved', '2026-10-18', '2026-10-25', ('2026-10-19', first)), 'submit')['workspace']
    h.lifecycle(ready, 'approve', 'approver')


@pytest.fixture(scope='module')
def inventory_server(tmp_path_factory, database_template):
    """One read-only seeded SQLite server and cached role cookies for the module's inventory walks."""
    import logging
    import multiprocessing
    import socket
    import threading
    import uvicorn
    from starlette.responses import JSONResponse
    from apps.api.main import create_app
    from apps.api.settings import Settings

    tmp_dir = tmp_path_factory.mktemp('inventory')
    for harness in sqlite_harness(tmp_dir, database_template):
        seed_inventory(harness)
        for extra_role in ('programme_lead', 'installation_admin', 'billing'):
            identity(harness, extra_role, [extra_role])
        add_plan(harness)
        with transaction(harness.app.state.engine, write=True) as db:
            # The programme lead has one of their own, with its trainee: otherwise their lists hold nothing to change.
            db.scalars(select(m.Programme)).one().owner_identity_id = harness.seed['identities']['programme_lead']
            for role_name in ROLE_NAMES:
                unread_item(db, harness, harness.seed['identities'][role_name], 'Fictional inventory item')
        harness.app.state.engine.dispose()

        log_dir = Path(os.getenv('PW_API_LOG_DIR', str(tmp_dir)))
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f'inventory-server-{uuid.uuid4().hex[:8]}.log'
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        origin = f'http://127.0.0.1:{sock.getsockname()[1]}'
        forked = 'fork' in multiprocessing.get_all_start_methods()
        backend = 'process' if forked else 'thread'

        def server():
            _live_server_event(log_path, 'before_create_app', backend=backend, pid=os.getpid())
            app = create_app(Settings.from_env())

            def without_job_worker(inner):
                async def serve(scope, receive, send):
                    if scope['type'] == 'http' and scope['path'] == '/health/service':
                        await JSONResponse({'status': 'unavailable'}, status_code=503)(scope, receive, send)
                    else:
                        await inner(scope, receive, send)
                return serve

            app.add_middleware(without_job_worker)
            _live_server_event(log_path, 'app_constructed', backend=backend, pid=os.getpid())
            instance = uvicorn.Server(uvicorn.Config(
                app, log_level='warning', access_log=False, timeout_graceful_shutdown=1,
                headers=[('connection', 'close')]))
            _live_server_event(log_path, 'server_start', backend=backend, pid=os.getpid())
            logging.getLogger('rota.test_server').info('api_server_start', extra={'pid': os.getpid()})
            return instance

        process = None
        stop = None
        mp = pytest.MonkeyPatch()
        for env_key, env_value in _live_server_env(harness, origin).items():
            mp.setenv(env_key, env_value)
        try:
            if forked:
                process = multiprocessing.get_context('fork').Process(
                    target=lambda: server().run(sockets=[sock]), daemon=True)
                process.start()
                alive = process.is_alive

                def stop():
                    process.terminate()
                    process.join(15)
                    if process.is_alive():
                        process.kill()
                        process.join()
            else:
                instance = server()
                thread = threading.Thread(
                    target=instance.run, kwargs={'sockets': [sock]}, name='inventory-live-server', daemon=True)
                thread.start()
                alive = thread.is_alive

                def stop():
                    instance.should_exit = True
                    thread.join(15)
                    instance.config.app.state.engine.dispose()
            _wait_for_live_server(origin, alive, log_path, process=process)
        except BaseException:
            mp.undo()
            if stop is not None:
                stop()
            sock.close()
            raise
        mp.undo()

        try:
            cookies = {}
            for role_name in ROLE_NAMES:
                with httpx.Client(base_url=origin, timeout=15) as client:
                    reply = client.post(
                        '/auth/login',
                        json={'username': role_name, 'password': TEST_PASSWORD},
                        headers={'origin': origin},
                    )
                    assert reply.status_code < 400, f'Sign-in failed for {role_name} (HTTP {reply.status_code})'
                    cookies[role_name] = dict(client.cookies)
            yield origin, cookies
        finally:
            stop()
            sock.close()


def open_inventory_screen(browser, inventory_server, role, width, key, *, phone_notice=False):
    origin, cookies = inventory_server
    context = new_context(browser, viewport(width), coverage_inventory=True,
                          phone_notice=phone_notice, reduced_motion='reduce')
    try:
        context.add_init_script("try{localStorage.setItem('rota.prefs', JSON.stringify({forms:'all'}))}catch(e){}")
        context.add_cookies([{'name': name, 'value': value, 'url': origin} for name, value in cookies[role].items()])
        prevent_writes(context)
        page = open_app(context, f'{origin}/#{key}')
        expect(page.get_by_role('button', name=re.compile(r'^Account menu, '))).to_be_visible(timeout=20000)
        return context, page
    except BaseException:
        context.close()
        raise


def snapshot(browser, page, role, place=''):
    state = page.wait_for_function('''() => {
        const ui = window.__uiCoverage;
        const surface = ui.surface();
        return surface ? {surface, tabs: ui.tabs(), ...ui.inventory()} : null;
    }''').json_value()
    assert state['surface'], 'The inventory reached a screen without a loaded address'
    assert not state['missed'], f"Visible controls missing from {state['surface']}: {state['missed']}"
    assert state['controls'], state['surface']
    if browser.coverage is not None:
        browser.coverage.add('inventory', {**state['surface'], 'role': role, 'place': place,
                                           'controls': state['controls'], 'tabs': state['tabs']})
    return state


def opener_keys(page, extra='', within=''):
    """The controls to press: of the page, or `within` the newest 'window' or 'panel'."""
    return page.evaluate("""([extra, within]) => {
        const ui = window.__uiCoverage, root = ui.root(within);
        return root ? [...new Set(ui.openers(root, extra).map(ui.key))] : [];
    }""", [extra, within])


def press_control(page, key, extra='', within=''):
    """Press it, and say what it changed at once (ui_coverage.js changed); '' when it is not there."""
    return page.evaluate("""async ([key, extra, within]) => {
        const ui = window.__uiCoverage, root = ui.root(within);
        const node = root && ui.openers(root, extra).find(node => ui.key(node) === key);
        return node ? await ui.probe(node) : '';
    }""", [key, extra, within])


def walk_tabs(scope, capture):
    for group in scope.locator(LOCAL_GROUPS).all():
        # By place: a capture may open the page anew, which numbers the tabs' ids again.
        tabs = group.locator('[role=tab]')
        selected = tabs.evaluate_all('nodes => nodes.findIndex(node => node.ariaSelected === "true")')
        for place, tab in enumerate(tabs.all()):
            if place == selected or not tab.is_enabled():
                continue
            tab.click()
            expect(tab).to_have_attribute('aria-selected', 'true')
            capture()
        if selected >= 0:
            tabs.nth(selected).click()


def test_inventory_page_contract_lists_every_route():
    source = (ROOT / 'apps/web/src/app.ts').read_text(encoding='utf-8')
    declarations = source.split('const paths:', 1)[1].split('const permits=', 1)[0]
    assert set(PAGES) == set(re.findall(r'''^  ['"]?([\w-]+)['"]?\s*:\s*\{\s*title:''', declarations, re.M))
    assert set(ROLE_PAGES) == set(ROLE_NAMES)


def unfold_insights(page):
    """The parts of Look closer are one row each until they are opened; they stay open for the walk."""
    if page.locator('.fx-page').count():
        expect(page.locator('.fx-page')).to_have_attribute('data-ready', 'true', timeout=60_000)
        for part in page.locator('.fx-fold[aria-expanded=false]').element_handles():
            part.click()


def walk_page(page, role, key, visit, *, whole=True, share=lambda section: True):
    """Visit every page tab, or every section of Configuration (those in its `share`), of the open page `key`. A phone
    version (not `whole`) may show fewer tabs than the role has."""
    expect_loaded(page, key)
    unfold_insights(page)
    expect(page.locator('#main [role=alert]')).to_have_count(0)
    tabs = page.locator('#main [role=tab][id^=page-tab-]')
    names = tabs.evaluate_all('nodes => nodes.map(window.__uiCoverage.describe).map(n => n.name)')
    if whole and key in ROLE_TABS.get(role, {}):
        assert [re.sub(r'[ ,]+\d+$', '', n) for n in names] == ROLE_TABS[role][key]  # a tab may end in its count
    addresses = tabs.evaluate_all('nodes => nodes.map(n => n.id.slice("page-tab-".length))')
    if addresses:
        opened = tabs.and_(page.locator('[aria-selected=true]')).get_attribute('id').removeprefix('page-tab-')
        for tab in sorted(addresses, key=lambda tab: tab != opened):  # the tab the page opened on comes first
            if tab != opened:
                navigate(page, f'{key}/{tab}')
            visit()
    elif key == 'configuration':
        sections = page.locator('.config-nav [data-section]')
        for section in filter(share, sections.evaluate_all('nodes => nodes.map(n => n.dataset.section)')):
            config_section(page, section).click()
            expect(page.locator('.config-pane')).to_have_attribute('data-kind', section)
            expect(page.locator('#main')).to_have_attribute('data-loaded-view', key)
            visit()
    else:
        visit()


def open_page(browser, page, role, width, key):
    """Open a page as an employee does, and say whether it is the whole page. A phone shows its own version of a page or,
    without one, the notice; "Continue anyway" there opens the whole page."""
    if width == DESKTOP_WIDTH:
        navigate(page, key)
        return True
    page.evaluate('key => { location.hash = key; }', key)
    main = page.locator('#main')
    expect(main).to_have_attribute('data-loaded-view', re.compile(f'^(?:{key}|desktop-only)$'), timeout=PAGE_LOAD_MS)
    if main.get_attribute('data-loaded-view') != 'desktop-only':
        return False
    snapshot(browser, page, role)
    page.get_by_role('button', name='Continue anyway', exact=True).click()
    return True


@pytest.mark.parametrize('width', WIDTHS)
@pytest.mark.parametrize('role', ROLE_NAMES)
def test_inventory_role_pages(browser, inventory_server, role, width):
    """Every page, tab and section of a role in one start. ui_coverage_walk.py also opens each popup, once a day."""
    start = 'home' if 'home' in ROLE_PAGES[role] else 'configuration'
    context, page = open_inventory_screen(browser, inventory_server, role, width, start, phone_notice=width == PHONE_WIDTH)
    try:
        def visit():
            snapshot(browser, page, role)
            walk_tabs(page.locator('#main'), lambda: snapshot(browser, page, role))

        expect_loaded(page, start)
        nav = set(page.locator('#department-nav [data-route]').evaluate_all('nodes => nodes.map(n => n.dataset.route)'))
        if width == DESKTOP_WIDTH:
            required = ROLE_PAGES[role] - {'inbox'} - {hidden for held, hidden in NAV_HIDDEN if held == role}
            assert required <= nav
        assert nav <= ROLE_PAGES[role]
        for key in PAGES:
            if key in ROLE_PAGES[role]:
                whole = open_page(browser, page, role, width, key)
                walk_page(page, role, key, visit, whole=whole)
    finally:
        context.close()


@pytest.mark.parametrize('width', WIDTHS)
def test_inventory_sign_in(browser, live_server, width):
    context = new_context(browser, viewport(width), coverage_inventory=True)
    try:
        page = open_app(context, live_server)
        page.get_by_label('Username or email', exact=True).fill('staff')
        snapshot(browser, page, 'signed-out')
        page.get_by_role('button', name='Continue', exact=True).click()
        expect(page.get_by_label('Password', exact=True)).to_be_visible()
        snapshot(browser, page, 'signed-out')
    finally:
        context.close()


def test_inventory_discovers_new_controls_in_a_toolbar_popup(browser):
    context = new_context(browser, coverage_inventory=True)
    try:
        page = context.new_page()
        page.set_content('''<main id="main" data-loaded-view="example"><header class="page-actions">
            <button onclick="document.querySelector('dialog').showModal()">New control</button>
            </header><button hidden>Hidden</button><span tabindex="0" aria-label="Scroll area">Scroll area</span>
            <span data-action="details" aria-label="Row details">Row details</span>
            <span id="callback" aria-label="Callback">Callback</span></main><dialog aria-label="Example form">
            <label for="choice">Choice</label><select id="choice"><option>First</option></select>
            <a href="#example">Details</a></dialog>''')
        page.locator('#callback').evaluate('node => {node.onclick = () => {}; }')
        discovered = page.evaluate('window.__uiCoverage.inventory()')
        assert not discovered['missed']
        assert [(c['control_role'], c['name']) for c in discovered['controls']] == [
            ('button', 'New control'), ('generic', 'Scroll area'), ('generic', 'Row details'), ('generic', 'Callback')]
        key, = opener_keys(page, TOOLBAR)
        assert press_control(page, key, TOOLBAR) == 'window'
        discovered = page.evaluate('window.__uiCoverage.inventory()')
        assert not discovered['missed']
        assert {(c['control_role'], c['name']) for c in discovered['controls'] if c['region'] == 'Example form'} == {
            ('combobox', 'Choice'), ('link', 'Details')}
    finally:
        context.close()


def test_the_daily_walk_presses_a_row_that_counts_nothing_and_one_that_counts_something():
    from .ui_coverage_walk import kind
    assert kind('Staff 01, 4, 2.7: 4 h (Sun 4 Oct)') == kind('Staff 02, 10, 2.0: 10 h (Mon 12 Oct)')
    assert kind('Staff 01, 4, 2.7: 4 h (Sun 4 Oct)') != kind('Staff 03, 0, 2.7: 0 h (Sun 4 Oct)')


def test_the_daily_walk_names_a_control_that_does_not_do_or_say_what_it_opens(browser):
    from .ui_coverage_walk import walk_popups
    context = new_context(browser, viewport(DESKTOP_WIDTH), coverage_inventory=True)
    try:
        page = context.new_page()
        page.set_content('''<main id="main" data-loaded-view="example"><header class="page-actions">
            <button aria-haspopup="menu" onclick="document.querySelector('dialog').showModal()">More</button>
            <button aria-haspopup="dialog">Filter</button><button>Refresh</button></header></main>
            <dialog aria-label="More"><button role="menuitem" aria-haspopup="dialog">Rename</button><button role="menuitem"
            aria-haspopup="dialog" onclick="this.setAttribute('aria-expanded', 'true')">Date, in place</button></dialog>''')
        with pytest.raises(AssertionError, match=re.escape("coordinator, 1440 px, example: these did not open: ['More > Rename', 'Filter']")):
            walk_popups(browser, page, 'coordinator', 'example', Counter())
        page.set_content('''<main id="main" data-loaded-view="example"><header class="page-actions">
            <button onclick="document.querySelector('dialog').showModal()">New rota</button></header></main>
            <dialog aria-label="New rota"><button>Save</button></dialog>''')
        with pytest.raises(AssertionError, match=r"open something without aria-haspopup .*: \['New rota'\]"):
            walk_popups(browser, page, 'coordinator', 'example', Counter())
    finally:
        context.close()


def test_the_daily_walk_tells_what_each_press_changed_and_closes_what_it_opened(browser):
    from .ui_coverage_walk import walk_local_tabs
    context = new_context(browser, viewport(DESKTOP_WIDTH), coverage_inventory=True)
    try:
        page = context.new_page()
        # The footer has a button of the same name, which is not the page's own.
        page.set_content('''<main id="main" data-loaded-view="example"><button>Dead</button>
            <button onclick="this.after('Counted')">Count</button><button onclick="fetch('data:,1')">Send</button>
            <button onclick="say()">Copy one</button><button onclick="say()">Copy two</button>
            <button class="danger" onclick="document.title = 'Deleted'">Delete</button>
            <button onclick="document.body.append(document.querySelector('template').content.cloneNode(true))">Details</button></main>
            <template><aside class="side-panel" role="region" aria-label="Details"><button aria-label="Close panel"
            onclick="this.parentNode.remove()">×</button><button>Dead too</button>
            <button type="submit" onclick="document.title = 'Sent'">Save</button></aside></template>
            <footer class="service-status"><button aria-haspopup="dialog">Details</button></footer>''')
        page.evaluate("""() => { window.say = () => {  // As in the app: a message shown again replaces the same one.
            document.querySelector('.toast')?.remove();
            document.body.insertAdjacentHTML('beforeend', '<div class="toast">Copied.</div>');
        }; }""")
        page.evaluate('''() => {  // A card whose placeholder stays for a moment after the answer, hidden at first.
            const card = document.querySelector('main').appendChild(document.createElement('div'));
            card.innerHTML = '<div class="loading" style="visibility:hidden">Loading</div>';
            let frames = 30;
            const draw = () => { if (frames--) requestAnimationFrame(draw); else card.innerHTML = '<button>Late</button>'; };
            draw();
        }''')
        reached = Counter()
        walk_local_tabs(browser, page, 'coordinator', 'example', reached)
        # Close panel is one of the controls in the panel, so it is pressed as well.
        assert reached == Counter(pages=1, nothings=3, states=4, requests=1, panels=1)
        assert page.title() == '' and page.locator('.side-panel').count() == 0
    finally:
        context.close()


def test_recorder_follows_new_controls_and_page_transitions(monkeypatch, tmp_path, request, live_server):
    monkeypatch.setenv('UI_COVERAGE_DIR', str(tmp_path))
    browser = request.getfixturevalue('browser')
    context = new_context(browser, viewport(420))
    try:
        page = context.new_page()
        page.route('**/api/me', lambda route: route.fulfill(json={'roles': ['staff']}))
        page.route(live_server + '/', lambda route: route.fulfill(content_type='text/html', body='''
            <main id="main" data-loaded-view="first"><button aria-labelledby="word"
            onclick="document.querySelector('main').dataset.loadedView='second'; this.remove()">
            <span id="word">Next screen</span></button>
            <label for="choice">Choice</label><select id="choice"><option value="first">First</option>
            <option value="second">Second</option></select>
            <label for="entry">Entry</label><input id="entry" type="search">
            <button>Keyboard</button><div role="tablist" aria-label="Views">
            <button role="tab" aria-selected="true">Summary</button>
            <button role="tab" aria-selected="false">Details</button></div></main>'''))
        page.goto(live_server)
        assert page.evaluate("Function.prototype.toString.call(window.fetch).includes('[native code]')")
        with page.expect_event('requestfinished', predicate=lambda req: urlsplit(req.url).path == '/api/me'):
            page.evaluate("async () => { await (await fetch('/api/me')).json(); }")
        page.evaluate('window.__uiCoverage.flush()')
        page.get_by_role('button', name='Next screen').click()
        page.get_by_role('combobox', name='Choice').select_option('second')
        entry = page.get_by_role('searchbox', name='Entry')
        assert entry.evaluate('''node => {
            const visibility = Element.prototype.checkVisibility, style = window.getComputedStyle;
            let reads = 0;
            Element.prototype.checkVisibility = (...args) => { reads++; return true; };
            window.getComputedStyle = (...args) => { reads++; return style(...args); };
            try {
                node.dispatchEvent(new Event('input', {bubbles:true}));
                return reads;
            } finally {
                Element.prototype.checkVisibility = visibility;
                window.getComputedStyle = style;
            }
        }''') == 0
        entry.fill('Synthetic value')
        # Leaving the field fires change, so finish the phone edit before resizing.
        entry.blur()
        page.set_viewport_size(viewport(1024))
        page.get_by_role('button', name='Keyboard').press('Tab')
        page.evaluate('window.__uiCoverage.flush()')
        coverage = browser.coverage
        assert {(r['page'], r['role'], r['width'], r['control_role'], r['name']) for r in coverage.rows['actions'].values()} == {
            ('first', 'staff', PHONE_WIDTH, 'button', 'Next screen'),
            ('second', 'staff', PHONE_WIDTH, 'combobox', 'Choice'),
            ('second', 'staff', PHONE_WIDTH, 'searchbox', 'Entry'),
            ('second', 'staff', DESKTOP_WIDTH, 'button', 'Keyboard'),
        }
        assert {r['page'] for r in coverage.rows['visits'].values()} == {'first', 'second'}
        page.get_by_role('tab', name='Summary').evaluate("node => node.setAttribute('aria-selected', 'false')")
        page.get_by_role('tab', name='Details').evaluate("node => node.setAttribute('aria-selected', 'true')")
        page.evaluate('window.__uiCoverage.flush()')
        assert ('second', 'Details') in {
            (row['page'], tab['name']) for row in coverage.rows['visits'].values() for tab in row['tabs']}
        page.evaluate("document.querySelector('main').dataset.loadedView = 'last'")
    finally:
        context.close()
    assert {r['page'] for r in coverage.rows['visits'].values()} == {'first', 'second', 'last'}


def test_inventory_probes_allow_reads_and_block_writes():
    assert read_request('GET', '/api/feedback')
    assert read_request('POST', '/api/commands/preview')
    assert read_request('POST', '/api/tags/example/preview')
    assert read_request('POST', '/api/bulk/rows')
    assert not any(read_request('POST', path) for path in (
        '/api/commands', '/auth/logout', '/api/feedback', '/api/admin/auth-config/undo', '/api/account-onboarding/apply'))
    assert not any(read_request(method, '/api/commands/preview') for method in ('PUT', 'PATCH', 'DELETE'))

    handlers = []

    class FakeContext:
        def route(self, pattern, handler):
            handlers.append((pattern, handler))

    class FakeRoute:
        def __init__(self, method, url):
            self.request = type('Request', (), {'method': method, 'url': url})()
            self.calls = []

        def fallback(self):
            self.calls.append(('fallback',))

        def fulfill(self, **kw):
            self.calls.append(('fulfill', kw))

        def abort(self):
            self.calls.append(('abort',))

    prevent_writes(FakeContext())
    assert len(handlers) == 1 and handlers[0][0] == '**/*'
    guard = handlers[0][1]

    read_route = FakeRoute('GET', 'http://127.0.0.1:8000/api/notifications')
    guard(read_route)
    assert read_route.calls == [('fallback',)]

    write_route = FakeRoute('POST', 'http://127.0.0.1:8000/api/commands')
    guard(write_route)
    assert len(write_route.calls) == 1 and write_route.calls[0][0] == 'fulfill'
    assert write_route.calls[0][1]['status'] == 405
    assert write_route.calls[0][1]['content_type'] == 'application/json'
