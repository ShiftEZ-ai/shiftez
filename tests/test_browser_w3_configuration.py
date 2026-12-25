"""Configuration IA: every configuration-like setting lives under Configuration (department settings, sign-in sessions,
auto-schedule & scoring), Access is only about people and roles, and the auto-schedule options are one component used
both for the department defaults and for a single run in the planner."""
import re
import time

import pytest
from playwright.sync_api import expect

from packages.contracts.schemas import FINDING_MESSAGES, INSTALLATION_ADMIN_ROLE
from .governance_support import identity
from .test_browser import config_section, auto_setup, browser, fill_catalogue, live_server, sign_in, navigate, open_config, open_scheduling, route_fetch, save_dialog, save_settings, wait_held  # noqa: F401
from .test_browser_configuration_shell import expect_coordinator_sections
from .test_browser_audit_date_units import stored_theme
from .test_browser_cp_sat import cp_server  # noqa: F401 (one fixture: server and in-test worker both on CP-SAT)
from .test_department_create import name_test_administrators, payload, token

pytestmark = pytest.mark.browser

GROUPS = {'Duties & hours': ['Duty types', 'Recurring sessions', 'Times of day', 'Opening hours', 'Holidays & dates off'],
          'Places & services': ['Locations', 'Location types', 'Services', 'Resource pools'],
          'People': ['Ranks', 'Skills & capabilities', 'Leave types', 'Names & codes', 'Tags'],
          'Planning': ['Auto-schedule & scoring', 'Swaps', 'Approvals & bulk changes'],
          'Messages & alerts': ['Announcements', 'Event types', 'Notifications', 'Reminders & alerts'],
          'Department': ['Department details', 'Name and logo', 'Page display'],
          'Access & connections': ['Sign-in sessions', 'AI & agents']}
IDLE, LONGEST = 'Sign out after inactivity', 'Longest session'


def no_overflow(page):
    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth + 1')


def test_organisation_fields_follow_the_grant_after_department_creation(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin')
    try:
        open_config(page, 'Department details')
        for field in ('Organisation name', 'Scheduling timezone', 'First day of week', 'Allow searches across departments'):
            expect(page.get_by_label(field, exact=True)).to_be_disabled()
        expect(page.get_by_label('Department name', exact=True)).to_be_editable()
    finally:
        context.close()

    h.command('operator', 'role.grant', {'identity_id': h.seed['identities']['admin'], 'role': INSTALLATION_ADMIN_ROLE,
        'starts_on': '2020-01-01', 'reason': 'Approve test organisation settings access'})
    name_test_administrators(h)
    value = payload(h, first_admin_identity_id=h.seed['identities']['coordinator'])
    assert h.command('operator', 'department.create', value, expected_fingerprint=token(h, value))['created']

    context, page = sign_in(browser, live_server, 'admin')
    try:
        open_config(page, 'Department details')
        name = page.get_by_label('Organisation name', exact=True)
        expect(page.get_by_label('Scheduling timezone', exact=True)).to_be_enabled()
        expect(page.get_by_label('First day of week', exact=True)).to_be_enabled()
        expect(page.get_by_label('Allow searches across departments', exact=True)).to_be_enabled()
        chosen = 'Renamed test organisation'
        name.fill(chosen)
        changes = page.get_by_role('region', name='Unsaved changes')
        changes.get_by_role('button', name='Save settings', exact=True).click()
        dialog = page.get_by_role('dialog', name='Save department settings')
        dialog.get_by_label('Reason', exact=True).fill('Verify organisation settings after creating a department')
        save_dialog(dialog, 'Save settings')
        expect(changes).to_be_hidden()
        assert h.get('admin', '/api/me')['organisation']['name'] == chosen
        page.reload()
        open_config(page, 'Department details')
        expect(name).to_have_value(chosen)
    finally:
        context.close()


@pytest.fixture
def legacy_session_server(h, request, idle):
    h.server_env = {'ROTA_SESSION_IDLE_MINUTES': str(idle), 'ROTA_SESSION_HOURS': '4'}
    department = h.get('admin', '/api/me')['department']
    h.command('admin', 'department.sessions', {'idle_minutes': None, 'max_hours': None},
              department['id'], department['revision'])
    return request.getfixturevalue('live_server')


@pytest.mark.parametrize('idle,width,theme', [(1, 1440, 'light'), (2, 390, 'dark'),
                                             (3, 1440, 'dark'), (4, 390, 'light')])
def test_inherited_short_timeout_survives_unchanged_save_edits_and_undo(browser, legacy_session_server, idle, width, theme):
    context, page = sign_in(browser, legacy_session_server, 'admin', {'width': width, 'height': 900})
    try:
        stored_theme(page, theme)
        open_config(page, 'Sign-in sessions')
        pane = page.locator('.config-pane')
        field, longest = pane.get_by_label(IDLE, exact=True), pane.get_by_label(LONGEST, exact=True)
        undo = page.locator('.toast').filter(has_text='Session settings saved').first.get_by_role('button', name='Undo', exact=True)
        expect(field).to_have_value(str(idle))
        expect(longest).to_have_value('4')
        expect(pane).to_contain_text(f'Inherited deployment setting: {idle} minute{'' if idle == 1 else 's'}. Keep it unchanged or choose at least 5 minutes.')
        assert field.evaluate('(input) => input.validity.valid')
        field.fill(str(4 if idle != 4 else 3))
        assert field.evaluate('(input) => input.validationMessage') == 'New inactivity limits must be at least 5 minutes.'
        page.get_by_role('button', name='Save settings', exact=True).click()
        expect(page.get_by_role('dialog')).to_have_count(0)
        field.fill(str(idle))
        expect(page.get_by_role('region', name='Unsaved changes')).to_be_hidden()  # put back: nothing to save
        longest.fill('2')
        save_settings(page, 'Shorter sessions')
        expect(longest).to_have_value('2')
        saved = page.evaluate("fetch('/api/me').then(response => response.json())")['department']
        assert saved['session_idle_minutes'] is None and saved['session_max_hours'] == 2
        undo.click()
        expect(longest).to_have_value('4')
        field.fill('5')
        save_settings(page, 'A clearer limit')
        expect(field).to_have_value('5')
        undo.click()
        expect(field).to_have_value(str(idle))
        page.reload()
        expect(field).to_have_value(str(idle))
        saved = page.evaluate("fetch('/api/me').then(response => response.json())")['department']
        assert saved['session_idle_minutes'] is None and saved['session_max_hours'] is None
        no_overflow(page)
    finally:
        context.close()


@pytest.mark.parametrize('idle', [2])
def test_undo_after_a_dropped_redraw_shows_what_the_server_has(browser, legacy_session_server, idle):
    """A background redraw that read before a save gives way to it. The Undo of that save is then drawn from the server,
    whose answer is word for word the one kept from before the save: the page shows it, not the undone value."""
    context, page = sign_in(browser, legacy_session_server, 'admin')
    held = []

    def someone_changed(route):
        reply = route_fetch(route)
        body = reply.json()
        changes = [{'scope': scope, 'id': None} for scope in ('people', 'settings')]
        route.fulfill(response=reply, json={**body, 'changes': changes, 'activity': body['activity'] + 1})
    try:
        open_config(page, 'Sign-in sessions')
        field = page.locator('.config-pane').get_by_label(IDLE, exact=True)
        expect(field).to_have_value('2')
        page.route('**/api/access', lambda route: held.append((route, route_fetch(route))), times=1)
        page.route('**/api/pulse', someone_changed, times=1)
        page.evaluate("() => {dispatchEvent(new Event('online'));}")
        wait_held(page, held)
        field.fill('5')
        save_settings(page, 'A clearer limit')
        expect(field).to_have_value('5')
        with page.expect_response('**/api/access'):  # the older read comes after the save, and draws nothing
            route, before = held.pop()
            route.fulfill(response=before)
        page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
        expect(field).to_have_value('5')
        page.locator('.toast').filter(has_text='Session settings saved').first.get_by_role('button', name='Undo', exact=True).click()
        expect(page.locator('.toast').filter(has_text='Undone. The previous values are back.')).to_be_visible(timeout=20000)
        expect(field).to_have_value('2')
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_configuration_groups_every_setting_and_access_keeps_only_people_and_roles(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin')
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    try:
        navigate(page, 'configuration')
        nav = page.get_by_role('navigation', name='Configuration sections')
        for group, sections in GROUPS.items():
            area = nav.get_by_role('button', name=group, exact=True)
            box = nav.locator('.config-group').filter(has=page.get_by_role('button', name=group, exact=True))
            if area.get_attribute('aria-expanded') == 'false':
                area.click()
            for section in sections:
                expect(box.get_by_role('button', name=section, exact=True)).to_be_visible()
        # Record lists carry a count; settings pages do not.
        expect(config_section(page, 'Duty types').locator('.nav-count-muted')).to_have_count(1)
        for section in ('Department details', 'Auto-schedule & scoring'):
            expect(config_section(page, section).locator('.nav-count-muted')).to_have_count(0)
        open_config(page, 'Department details')
        pane = page.locator('.config-pane')
        expect(pane.get_by_label('Scheduling timezone', exact=True)).to_have_value('Etc/GMT-2')
        expect(pane.get_by_role('region', name='Unsaved changes')).to_be_hidden()  # nothing changed: no save control
        open_config(page, 'Sign-in sessions')
        pane.get_by_label(IDLE, exact=True).fill('45')
        save_settings(page, 'Shared desks')
        expect(page.get_by_text('Session settings saved.', exact=True)).to_be_visible()
        expect(pane.get_by_label(IDLE, exact=True)).to_have_value('45')
        # No upper limit beyond the server's technical ceiling: the bounds come from the server, not a copy.
        expect(pane.get_by_label(IDLE, exact=True)).to_have_attribute('min', '5')
        pane.get_by_label(IDLE, exact=True).fill('1440')
        pane.get_by_label(LONGEST, exact=True).fill('720')
        save_settings(page, 'Long quiet shifts of the rota office')
        expect(pane.get_by_label(LONGEST, exact=True)).to_have_value('720')
        # Access: people and role history only; the settings moved out.
        navigate(page,'access/people')
        main = page.locator('#main')
        expect(main.get_by_text('Department details', exact=True)).to_have_count(0)
        expect(main.get_by_role('button', name='Edit department settings')).to_have_count(0)
        expect(main.get_by_role('heading', name='Sign-in sessions', exact=True)).to_have_count(0)
        expect(main.locator('details')).to_have_count(0)
        people = main.get_by_role('tab', name=re.compile('^People & roles'))
        expect(people).to_have_attribute('aria-selected', 'true')
        expect(people.locator('.tab-count')).to_have_text(re.compile(r'^\d+$'))  # the count sits beside the name
        expect(main.get_by_role('button', name='Give a role', exact=True)).to_have_count(0)  # header button replaced by the row action
        main.get_by_role('tab', name=re.compile(r'^Role history')).click()
        expect(main.get_by_role('tabpanel').get_by_role('row').filter(has_text='Admin').first).to_be_visible()
        assert not errors, errors
    finally:
        context.close()


@pytest.mark.parametrize('width,theme', [(1440, 'light'), (1440, 'dark'), (390, 'light'), (390, 'dark')])
def test_session_unlimited_is_explicit_warned_persisted_and_undoable(browser, live_server, h, width, theme):
    context, page = sign_in(browser, live_server, 'admin', {'width': width, 'height': 900})
    try:
        stored_theme(page, theme)
        open_config(page, 'Sign-in sessions')
        pane = page.locator('.config-pane')
        idle, maximum = pane.get_by_label(IDLE, exact=True), pane.get_by_label(LONGEST, exact=True)
        no_idle, no_maximum = pane.get_by_label('No inactivity limit', exact=True), pane.get_by_label('No maximum session length', exact=True)
        warning = pane.get_by_text('Without a limit, an unattended device', exact=False)
        expect(idle).to_have_value('480')
        expect(maximum).to_have_value('24')
        expect(no_idle).not_to_be_checked()
        expect(no_maximum).not_to_be_checked()
        expect(warning).to_be_hidden()
        no_maximum.check()
        expect(maximum).to_be_disabled()
        expect(idle).to_be_enabled()
        expect(warning).to_be_visible()
        expect(pane).to_contain_text('an unattended device or a stolen session stays signed in')
        no_overflow(page)
        save_settings(page, 'Rota office desk')
        expect(no_maximum).to_be_checked()
        page.locator('.toast').filter(has_text='Session settings saved').get_by_role('button', name='Undo', exact=True).click()
        expect(no_maximum).not_to_be_checked()
        expect(maximum).to_have_value('24')
        no_idle.check()
        no_maximum.check()
        save_settings(page, 'No limits for now')
        page.reload()
        expect(no_idle).to_be_checked()
        expect(no_maximum).to_be_checked()
        expect(idle).to_be_disabled()
        expect(maximum).to_be_disabled()
        expect(warning).to_be_visible()
        no_overflow(page)
        no_idle.uncheck()
        no_maximum.uncheck()
        idle.fill('5')
        maximum.fill('1')
        no_overflow(page)
        save_settings(page, 'Short limits again')
        expect(idle).to_have_value('5')
        expect(maximum).to_have_value('1')
        expect(warning).to_be_hidden()
        no_overflow(page)
    finally:
        context.close()


@pytest.mark.parametrize('inherited,width,theme', [
    pytest.param(False, 1440, 'light', id='finite-desktop'),
    pytest.param(True, 390, 'dark', id='inherited-phone'),
])
def test_disabled_session_limits_ignore_invalid_drafts_and_preserve_saved_values(browser, request, h, inherited, width, theme):
    if inherited:
        h.server_env = {'ROTA_SESSION_IDLE_MINUTES': '2', 'ROTA_SESSION_HOURS': '4'}
        department = h.get('admin', '/api/me')['department']
        h.command('admin', 'department.sessions', {'idle_minutes': None, 'max_hours': None},
                  department['id'], department['revision'])
    server = request.getfixturevalue('live_server')
    context, page = sign_in(browser, server, 'admin', {'width': width, 'height': 900})
    try:
        stored_theme(page, theme)
        before = context.request.get(server + '/api/me').json()['department']
        open_config(page, 'Sign-in sessions')
        pane = page.locator('.config-pane')
        idle, maximum = pane.get_by_label(IDLE, exact=True), pane.get_by_label(LONGEST, exact=True)
        no_idle, no_maximum = pane.get_by_label('No inactivity limit', exact=True), pane.get_by_label('No maximum session length', exact=True)
        idle.fill('3' if inherited else '4')
        maximum.fill('0')
        no_idle.check()
        no_maximum.check()
        expect(idle).to_be_disabled()
        expect(maximum).to_be_disabled()
        save_settings(page, 'No limits')
        saved = context.request.get(server + '/api/me').json()['department']
        assert saved['session_idle_unlimited'] is True and saved['session_max_unlimited'] is True
        assert saved['session_idle_minutes'] == before['session_idle_minutes']
        assert saved['session_max_hours'] == before['session_max_hours']
        page.reload()
        expect(idle).to_have_value('2' if inherited else '480')
        expect(maximum).to_have_value('4' if inherited else '24')
        no_idle.uncheck()
        no_maximum.uncheck()
        idle.fill('3' if inherited else '4')
        page.get_by_role('button', name='Save settings', exact=True).click()
        expect(page.get_by_role('dialog')).to_have_count(0)
        assert idle.evaluate('(input) => input.validity.valid') is False
        idle.fill('2' if inherited else '480')
        save_settings(page, 'The usual limits')
        restored = context.request.get(server + '/api/me').json()['department']
        assert restored['session_idle_unlimited'] is False and restored['session_max_unlimited'] is False
        assert restored['session_idle_minutes'] == before['session_idle_minutes']
        assert restored['session_max_hours'] == before['session_max_hours']
        no_overflow(page)
    finally:
        context.close()


def test_give_a_role_from_the_person_row(browser, live_server, h):
    access = h.get('admin', '/api/access')
    staff_id = h.get('staff', '/api/me')['identity_id']
    target = next(i for i in access['identities'] if i['id'] == staff_id)
    context, page = sign_in(browser, live_server, 'admin')
    try:
        navigate(page,'access/people')
        row = page.get_by_role('row').filter(has_text=target['display_name']).first
        row.get_by_role('button', name=re.compile('^(More actions|Actions)')).click()
        page.get_by_role('menuitem', name='Give a role', exact=True).click()
        dialog = page.get_by_role('dialog')
        expect(dialog).to_contain_text('Give a role to ' + target['display_name'])
        dialog.get_by_label('Role', exact=True).select_option('credentialer')
        dialog.get_by_label('Reason', exact=True).fill('Fictional credential cover')
        dialog.get_by_role('button', name='Give role', exact=True).click()
        expect(page.get_by_role('dialog')).to_have_count(0)
        roles = [b['role'] for b in h.get('admin', '/api/access')['bindings'] if b['identity_id'] == target['id'] and not b['revoked']]
        assert 'credentialer' in roles
    finally:
        context.close()


def test_command_menu_jumps_to_configuration_sections(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin')
    try:
        navigate(page,'home')
        page.keyboard.press('Control+k')
        page.keyboard.type('scoring weights')
        page.get_by_role('option', name=re.compile('Auto-schedule & scoring')).first.click()
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'configuration')
        expect(page.locator('.config-pane .section-head h2').first).to_have_text('Auto-schedule & scoring')
        page.keyboard.press('Control+k')
        page.keyboard.type('timezone')
        page.get_by_role('option', name=re.compile('Scheduling timezone')).first.click()  # the setting itself, not only its section
        expect(page.locator('.config-pane .section-head h2').first).to_have_text('Department details')
        expect(page.get_by_label('Scheduling timezone', exact=True)).to_be_in_viewport()
    finally:
        context.close()


@pytest.mark.parametrize('role,found', [('admin', ['Leave types', 'New request', 'Record leave']), ('coordinator', ['New request', 'Record leave']), ('staff', ['New request']), ('auditor', [])])
def test_the_search_finds_leave_for_whoever_has_it(browser, live_server, h, role, found):
    """A person who types "leave" finds the action and the page that has it, as far as their role goes. An administrator
    holds a coordinator's powers too, so they find all three."""
    context, page = sign_in(browser, live_server, role)
    try:
        page.keyboard.press('Control+k')
        page.keyboard.type('leave')
        menu = page.get_by_role('listbox', name='Results')
        for name in ('Leave types', 'New request', 'Record leave'):
            expect(menu.get_by_role('option', name=re.compile(f'^{name}')).first).to_be_visible() if name in found else \
                expect(menu.get_by_role('option', name=re.compile(f'^{name}'))).to_have_count(0)
        if found:
            menu.get_by_role('option', name=re.compile(f'^{found[-1]}')).first.click()
            expect(page.get_by_role('dialog', name=found[-1], exact=True)).to_be_visible()
    finally:
        context.close()


@pytest.mark.parametrize('role', ['coordinator', 'approver', 'credentialer', 'programme_lead', 'auditor', 'staff'])
def test_configuration_settings_are_admin_only(browser, live_server, h, role):
    """Only admins change settings; coordinators also see every permitted record section and their score review."""
    if role == 'programme_lead':
        identity(h, 'programme_lead', ['programme_lead'])
    context, page = sign_in(browser, live_server, role)
    try:
        expect(page.locator('#department-nav [data-route=configuration]')).to_have_count(1 if role == 'coordinator' else 0)
        expect(page.locator('#department-nav [data-route=access]')).to_have_count(0 if role in ('credentialer', 'staff') else 1)
        if role == 'coordinator':
            navigate(page, 'configuration')
            expect(page).to_have_url(re.compile(r'#configuration/setup$'))
            expect(page.locator('.setup-steps')).to_be_visible()
            nav = page.get_by_role('navigation', name='Configuration sections')
            expect_coordinator_sections(page, h)
            expect(config_section(page, 'Scheduling groups')).to_be_visible()
            config_section(page, 'Tags').click()
            expect(page.locator('.config-pane').get_by_role('button', name='New tag', exact=True)).to_be_visible()  # header, or the empty state (C-03)
        page.keyboard.press('Control+k')
        page.keyboard.type('auto-schedule & scoring')
        expect(page.get_by_role('option', name=re.compile('Auto-schedule & scoring'))).to_have_count(1 if role == 'coordinator' else 0)
    finally:
        context.close()


def test_run_options_start_from_department_defaults_and_do_not_change_them(browser, cp_server, h):
    h.shift(h.workspace('Options rota'), people=[])
    me = h.get('admin', '/api/me')
    dept, org = me['department'], me['organisation']
    factory = h.get('admin', '/api/policies/capabilities')['generation_defaults']
    defaults = {**factory, 'scoring': {**factory['scoring'], 'weights': {**factory['scoring']['weights'], 'coverage': 60}}}
    h.command('admin', 'department.settings', {'department_name': dept['name'], 'department_revision': dept['revision'],
        'organisation_name': org['name'], 'timezone': org['timezone'], 'week_start': org['week_start'],
        'generation_defaults': defaults, 'reason': 'Fictional department defaults'}, dept['id'], org['revision'])
    context, page = sign_in(browser, cp_server, 'coordinator')
    try:
        navigate(page, 'planner')
        open_scheduling(page)
        panel = page.locator('#auto-panel')
        expect(panel.locator('.auto-body')).to_have_attribute('data-state', 'setup')
        expect(panel.get_by_role('button', name='Run auto-schedule', exact=True)).to_be_visible()
        expect(panel.get_by_role('button', name='Check the whole rota', exact=True)).to_be_visible()
        expect(panel.locator('details')).to_have_count(0)
        auto_setup(panel, fields=False)
        # A run picks one of four presets and its own search time (83ae3d14b names that field "Search time", as
        # Configuration does); department scoring, strengths and wishes stay in Configuration.
        for label in ('Coverage weight', 'Catch-up for declined wishes', 'Low strength (×)'):
            expect(panel.get_by_label(label, exact=True)).to_have_count(0)
        expect(panel.get_by_label('Search time', exact=True)).to_be_visible()
        assert panel.get_by_role('radiogroup', name='Priorities', exact=True).evaluate("""group =>
            [...group.querySelectorAll('button')].every(button => button.scrollWidth <= button.clientWidth + 1)""")
        panel.get_by_role('radio', name='Fairness first', exact=True).click()
        # The chosen step and preset survive leaving and reopening the planner.
        navigate(page,'home')
        navigate(page, 'planner')
        open_scheduling(page)
        expect(panel.locator('.auto-body')).to_have_attribute('data-state', 'setup')
        expect(panel.get_by_role('radio', name='Fairness first')).to_be_checked()
        assert h.get('admin', '/api/me')['department']['generation_defaults']['scoring']['weights']['coverage'] == 60
    finally:
        context.close()


@pytest.mark.parametrize('scheme', ['light', 'dark'])
def test_settings_pages_fit_a_phone(browser, live_server, h, scheme):
    context, page = sign_in(browser, live_server, 'admin', viewport={'width': 390, 'height': 844})
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    try:
        page.emulate_media(color_scheme=scheme)
        for section in ('Auto-schedule & scoring', 'Department details'):
            open_config(page, section)
            no_overflow(page)
        navigate(page,'access/people')
        no_overflow(page)
        assert not errors, errors
    finally:
        context.close()


@pytest.fixture
def department_scale_configuration(browser, live_server, h):
    for i in range(120):
        h.configure('people', {'display_name': f'Scale person {i:03}'})
    context, page = sign_in(browser, live_server, 'admin')
    try:
        timings = {}
        for section in ('Names & codes', 'Auto-schedule & scoring', 'Department details', 'Duty types'):
            navigate(page, 'configuration')
            started = time.perf_counter()
            config_section(page, section).click()
            expect(page.locator('.config-pane .section-head h2').first).to_have_text(section)
            timings[section] = round(time.perf_counter() - started, 2)
        print('Configuration section open (s):', timings)
        yield page, timings
    finally:
        context.close()


def test_configuration_opens_quickly_at_department_scale(department_scale_configuration):
    page, _ = department_scale_configuration
    expect(page.locator('.names-table')).to_have_count(0)


@pytest.mark.wall_benchmark
def test_department_scale_configuration_cpu_budget(department_scale_configuration):
    _, timings = department_scale_configuration
    assert max(timings.values()) < 10, timings  # generous: shared CI hosts; typical well under 1 s


def test_pooled_equipment_on_a_duty_type_saves_edits_and_reports_a_pool_too_small(browser, live_server, h):
    pools = {name: h.configure('resource_pools', {'name': name, 'starts_on': '2020-01-01', 'capacity': capacity})['record']['id']
             for name, capacity in (('Portable scanners', 2), ('Treatment rooms', 5))}

    def stored():
        duty, = (r for r in h.get('admin', '/api/catalogues')['assignment_types'] if r['name'] == 'Scanner clinic')
        return duty

    def need(pool, units, start, end):
        return {'resource_pool_id': pools[pool], 'units': units, 'from_minute': start, 'to_minute': end}

    def expect_row(form, index, pool, units, start, end):
        for label, value in (('Resource pool', pools[pool]), ('Required resource units', units),
                             ('Start after session begins - minutes', start), ('End after session begins - minutes', end)):
            expect(form.get_by_label(label, exact=True).nth(index)).to_have_value(str(value))

    def reopen(page):
        page.goto(f'{live_server}/#configuration/assignment_types?open={stored()["id"]}')
        page.reload()
        form = page.get_by_role('dialog', name='Edit duty type', exact=True)
        expect(form.get_by_role('heading', name='Pooled equipment and resources', exact=True)).to_be_visible()
        return form

    context, page = sign_in(browser, live_server, 'admin')
    try:
        open_config(page, 'Duty types')
        page.get_by_role('button', name='New duty type', exact=True).click()
        form = fill_catalogue(page, 'Scanner clinic')
        for index, (pool, units, start, end) in enumerate((('Portable scanners', 2, 30, 90), ('Treatment rooms', 1, None, None))):
            form.get_by_role('button', name='Add resource requirement', exact=True).click()
            form.get_by_label('Resource pool', exact=True).nth(index).select_option(label=pool)
            form.get_by_label('Required resource units', exact=True).nth(index).fill(str(units))
            if start is not None:
                form.get_by_label('Start after session begins - minutes', exact=True).nth(index).fill(str(start))
                form.get_by_label('End after session begins - minutes', exact=True).nth(index).fill(str(end))
        save_dialog(form)
        # A blank end is the session's end, stored as no minute rather than zero.
        assert stored()['definition']['resources'] == [need('Portable scanners', 2, 30, 90), need('Treatment rooms', 1, 0, None)]
        draft = h.shift(h.workspace('Rota that needs scanners'), typ=stored()['id'])['workspace']

        form = reopen(page)
        expect_row(form, 0, 'Portable scanners', 2, 30, 90)
        expect_row(form, 1, 'Treatment rooms', 1, 0, '')
        form.get_by_role('button', name='Remove resource requirement', exact=True).nth(1).click()
        expect(form.get_by_label('Resource pool', exact=True)).to_have_count(1)
        form.get_by_label('Required resource units', exact=True).fill('3')
        form.get_by_label('End after session begins - minutes', exact=True).fill('120')
        # The pool holds two: the impact check says so before anything is saved.
        form.get_by_role('button', name='Preview impact', exact=True).click()
        expect(form.get_by_role('cell', name=FINDING_MESSAGES['POOLED_RESOURCE_CAPACITY'], exact=True)).to_be_visible(timeout=20000)
        expect(form.get_by_role('row').filter(has_text=draft['name'])).to_contain_text(re.compile('0 → [1-9]'))
        assert len(stored()['definition']['resources']) == 2
        form.get_by_label('Change reason', exact=True).fill('Three scanners for each clinic')
        save_dialog(form)
        assert stored()['definition']['resources'] == [need('Portable scanners', 3, 30, 120)]

        form = reopen(page)
        expect_row(form, 0, 'Portable scanners', 3, 30, 120)
        form.get_by_role('button', name='Remove resource requirement', exact=True).click()
        form.get_by_label('Change reason', exact=True).fill('Scanners are no longer pooled')
        save_dialog(form)
        assert stored()['definition']['resources'] == []
        expect(reopen(page).get_by_label('Resource pool', exact=True)).to_have_count(0)
    finally:
        context.close()
