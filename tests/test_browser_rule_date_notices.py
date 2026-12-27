"""A stored rule whose date is compared with the duty itself is named where rules and rotas are read, and opens from there."""
import re
from datetime import date

import pytest
from playwright.sync_api import expect

from .test_browser import wait_held, browser, live_server, navigate, open_rota, sign_in, reads_settled, route_fetch  # noqa: F401
from .test_browser_live_scopes import RECORD_PULSES, command
from .test_browser_rule_catalogue import flag
from .test_home import identity
from .test_duty_relative_dates import EVERY, NEVER, catalogue_cover, cover, store, where  # noqa: F401
from .test_rule_catalogue_api import line
from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s

pytestmark = pytest.mark.browser


WORDS = {'never': '1 rule protects no one', 'every_date': '1 rule applies on every date'}
ENDED = '2026-10-01'  # before the test clock's day, inside a rota that starts earlier
CATALOGUE = re.compile(r'/api/rules/catalogue(\?|$)')
WIDE = {'width': 1440, 'height': 900}


def mark(scope):
    return scope.locator('.notice.rule-problem')


def details(scope):
    return scope.locator('.notice.rule-problem-details')


@pytest.mark.todays_rules
@pytest.mark.parametrize('op,effect', [(NEVER, 'never'), (EVERY, 'every_date')])
def test_the_rules_page_names_it_and_opens_the_line_with_its_present_values(browser, live_server, h, store, op, effect):
    flag(h, legacy=False)
    row = store('rule.propose', catalogue_cover(op))
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'rules')
        main = page.locator('#main')
        main.locator('button.dt-saved').click()
        page.get_by_role('menuitemradio', name=re.compile(r'^Needs attention.*[1-9]')).click()
        expect(mark(main)).to_have_text(re.compile('^' + WORDS[effect]))
        expect(main.get_by_text('Nothing needs attention')).to_have_count(0)
        mark(main).get_by_role('button').click()
        expect(page).to_have_url(re.compile('rules/people_per_session/' + row['definition']['rule']['lines'][1]['id']))
        # The rule itself explains it, and the line opens with what is stored, ready to change.
        for said in (s.DUTY_RELATIVE_EFFECTS[effect], s.DUTY_RELATIVE_FIX, 'Line 2'):
            expect(details(main)).to_contain_text(said)
        expect(details(main).get_by_text(s.DUTY_RELATIVE_UNPROTECTED)).to_have_count(1 if effect == 'never' else 0)
        chip = page.locator('.rc-line-panel .rc-lp-section').nth(1).locator('.cond-value')
        expect(chip.locator('.cond-value-name')).to_have_text("The duty's week")
        chip.click()
        expect(page.locator('.picker')).to_be_visible()
        expect(page.locator('.picker').get_by_role('option')).to_have_count(0)
    finally:
        context.close()


def test_a_draft_and_home_say_it_where_they_would_say_that_all_is_well(browser, live_server, h, store):
    flag(h, legacy=False)
    store('policy.create', cover(NEVER))
    draft = h.lifecycle(h.shift(h.workspace())['workspace'], 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', viewport=WIDE)
    try:
        need = page.locator('.home-needs [data-need=rule_problems]')
        navigate(page, 'home')
        expect(need).to_contain_text(WORDS['never'])
        expect(page.locator('.home-needs')).not_to_contain_text('All clear')
        need.get_by_role('button', name='Open rule').click()
        # An older kind opens as its own sheet, which explains it.
        expect(details(page.locator('.rule-detail-content'))).to_contain_text(s.DUTY_RELATIVE_EFFECTS['never'])
        open_rota(page, draft['id'])
        expect(page.locator('.app-footer .health-pill.rule-problem')).to_have_text(WORDS['never'])
        navigate(page, f"schedule/issues?draft={draft['id']}")
        expect(mark(page.locator('#main'))).to_contain_text(WORDS['never'])
        page.locator('.app-footer .health-pill.rule-problem').click()
        expect(details(page.locator('.rule-detail-content'))).to_contain_text(s.DUTY_RELATIVE_FIX)
    finally:
        context.close()


def test_a_published_rota_says_it_in_place_of_all_clear(browser, live_server, h, store):
    flag(h, legacy=False)
    h.publish(h.shift(h.workspace())['workspace'])
    store('policy.create', cover(NEVER))
    context, page = sign_in(browser, live_server, 'coordinator', viewport=WIDE)
    try:
        navigate(page, 'schedule/week/2026-10-04?edit=none')
        expect(page.locator('.app-footer .health-pill.rule-problem')).to_have_text(WORDS['never'])
        expect(page.locator('.app-footer')).not_to_contain_text('All clear')
    finally:
        context.close()


def test_a_rota_outside_the_dates_of_the_rule_says_nothing(browser, live_server, h, store):
    flag(h, legacy=False)
    store('policy.create', cover(NEVER, ends_on='2026-01-01'))
    draft = h.lifecycle(h.shift(h.workspace())['workspace'], 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', viewport=WIDE)
    try:
        open_rota(page, draft['id'])
        expect(page.locator('.fix-pills')).to_be_visible()
        expect(page.locator('.rule-problem')).to_have_count(0)
    finally:
        context.close()


def personal_limit(h, store):
    """A mandatory limit of one person that never applies."""
    fact = {'kind': 'workload', 'catalogue_id': 'workload_limit', 'catalogue_version': 2, 'person_id': h.seed['people'][0], 'reason': 'Synthetic limit',
            'line': line(numbers={'max': {'value': 2, 'level': 'mandatory'}}, where=where('duty_week', NEVER), settings={'max_duties': {'window': 'week'}})}
    return store('person.workload.propose', fact)


def test_a_failed_read_of_the_explanation_is_said_and_can_be_retried(browser, live_server, h, store):
    """Opened from a session, no notice is known yet: a failed read must not leave the rule looking fine."""
    flag(h, legacy=False)
    store('policy.create', cover(EVERY))
    draft = h.lifecycle(h.shift(h.workspace())['workspace'], 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', viewport=WIDE)
    try:
        # Refused from a fresh page on, so no earlier answer is held.
        page.route(CATALOGUE, lambda route: route.fulfill(status=500, json={'error': {'code': 'SYNTHETIC', 'message': 'Synthetic failure'}}))
        page.reload()
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'home', timeout=30_000)
        open_rota(page, draft['id'])
        page.locator('#schedule-view .pchip').first.click()
        panel = page.locator('.wk-panel')
        panel.get_by_role('tab', name='Rules', exact=True).click()
        row = panel.get_by_role('list', name='Rules for this session', exact=True).locator('.rk-row[data-rk-name="Synthetic cover"]')
        row.get_by_role('button').first.click()
        row.get_by_role('button', name='More actions').click()
        page.get_by_role('menuitem', name='Open rule').click()
        sheet = page.locator('.rule-detail-content')
        retry = sheet.get_by_role('button', name='Retry')
        expect(retry).to_be_visible()
        page.unroute(CATALOGUE)
        retry.click()
        expect(details(sheet)).to_contain_text(s.DUTY_RELATIVE_EFFECTS['every_date'])
        expect(retry).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('kept', ['one_rota', 'ended'])
def test_a_rule_the_rules_page_no_longer_lists_is_explained_when_a_rota_opens_it(browser, live_server, h, store, kept):
    """The Rules page leaves out a rule of one rota and an ended one; the rota it still applies to names it."""
    flag(h, legacy=False)
    draft = h.shift(h.workspace(start='2026-09-27'))['workspace']
    rule = cover(NEVER)
    store('policy.create', {**rule, 'definition': {**rule['definition'], 'workspace_id': draft['id']}} if kept == 'one_rota'
          else {**rule, 'ends_on': ENDED})
    assert h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices'] == []
    context, page = sign_in(browser, live_server, 'coordinator', viewport=WIDE)
    try:
        open_rota(page, draft['id'])
        page.locator('.app-footer .health-pill.rule-problem').click()
        expect(details(page.locator('.rule-detail-content'))).to_contain_text(s.DUTY_RELATIVE_EFFECTS['never'])
    finally:
        context.close()


@pytest.mark.parametrize('check', ['could_improve', 'none'])
@pytest.mark.both_looks
def test_a_published_rota_never_says_all_clear_beside_it(browser, live_server, h, store, check):
    flag(h, legacy=False)
    if check == 'could_improve':
        store('policy.create', {**cover(EVERY), 'name': 'Synthetic advice', 'definition': {'severity': 'advisory', 'rule': {'kind': 'max_hours', 'hours': 1, 'window': 'week'}}})
    h.publish(h.shift(h.workspace())['workspace'])
    store('policy.create', cover(NEVER))
    context, page = sign_in(browser, live_server, 'coordinator', viewport=WIDE)
    try:
        if check == 'none':
            # A publication from before checks were stored with it has none to show.
            page.route(re.compile(r'/api/schedule/sessions\?'), lambda route: route.fulfill(json={**route_fetch(route).json(), 'coverage': [], 'findings': []}))
        navigate(page, 'schedule/week/2026-10-04?edit=none')
        footer = page.locator('.app-footer')
        expect(footer.locator('.health-pill.rule-problem')).to_have_text(WORDS['never'])
        expect(footer).to_contain_text('could improve' if check == 'could_improve' else 'Not checked yet')
        expect(footer).not_to_contain_text(re.compile('All clear|Was clear'))
    finally:
        context.close()


@pytest.mark.todays_rules
def test_a_rule_page_explains_its_own_rules_only(browser, live_server, h, store):
    flag(h, legacy=False)
    store('rule.propose', {'catalogue_id': 'workload_limit', 'catalogue_version': 2, 'reason': 'Synthetic rule', 'lines': [
        line(numbers={'max': {'value': 6, 'level': 'mandatory'}}, settings={'max_duties': {'window': 'week'}})]})
    personal_limit(h, store)
    context, page = sign_in(browser, live_server, 'coordinator', viewport=WIDE)
    try:
        # Read alone, then drawn from the whole list: both also name personal limits, which open from their person.
        heading = page.locator('#main').get_by_role('heading', name=re.compile('Workload'))
        navigate(page, 'rules/workload_limit')
        expect(heading).to_be_visible()
        expect(details(page.locator('#main'))).to_have_count(0)
        missing = []
        page.route('**/api/rules/catalogue/workload_limit/detail?*', lambda route: (missing.append(route), route.fulfill(status=404, json={'error': {'code': 'NOT_FOUND', 'message': 'Not found'}})))
        navigate(page, 'rules')
        navigate(page, 'rules/workload_limit')
        wait_held(page, missing)  # not read alone: drawn from the whole list
        expect(heading).to_be_visible()
        expect(details(page.locator('#main'))).to_have_count(0)
        # An older kind in force beside the rule of a page is named there.
        store('policy.create', cover(NEVER))
        navigate(page, 'rules/people_per_session')
        page.reload()
        expect(details(page.locator('#main'))).to_contain_text('Synthetic cover')
    finally:
        context.close()


@pytest.mark.parametrize('role', ['coordinator', 'lead_of_another_programme'])
def test_a_personal_limit_is_explained_where_open_rule_leads(browser, live_server, h, store, role):
    """A programme lead reads the limits of everyone in the department (GET /api/people/{id}/scheduling-facts), so also of
    a person outside their programmes; the notice adds no person they could not read, and its button is never a dead end."""
    flag(h, legacy=False)
    fact = personal_limit(h, store)
    if role != 'coordinator':
        lead, programme = h.seed['people'][2], h.configure('programmes', {'name': 'Synthetic programme', 'starts_on': '2026-01-01'})['record']
        with transaction(h.app.state.engine, write=True) as db:
            db.add(m.ProgrammeMembership(department_id=h.seed['department_id'], person_id=lead, programme_id=programme['id'],
                                         starts_on=date(2026, 1, 1), ends_on=date(2027, 1, 1)))
        identity(h, role, ['programme_lead'], person=lead)
        # The same record, without this notice: what the role reads on main.
        assert [row['id'] for row in h.get(role, f"/api/people/{fact['person_id']}/scheduling-facts")['active']] == [fact['id']]
        h.get(role, f"/api/scheduling-facts/{fact['id']}", status=404)  # by its id alone it is not found; the notice names the person
    context, page = sign_in(browser, live_server, role, viewport=WIDE)
    try:
        page.locator('.home-needs [data-need=rule_problems]').get_by_role('button', name='Open rule').click()
        expect(details(page.locator(f'[data-fact="{fact["id"]}"]'))).to_contain_text(s.DUTY_RELATIVE_EFFECTS['never'])
        expect(page.locator('#toast-tray .toast').filter(has_text='Not available for your role.')).to_have_count(0)
    finally:
        context.close()


@pytest.mark.todays_rules
def test_a_waiting_rule_is_not_described_as_in_force(browser, live_server, h, store):
    flag(h, legacy=False)
    store('rule.propose', catalogue_cover(NEVER), False)
    context, page = sign_in(browser, live_server, 'coordinator', viewport=WIDE)
    try:
        navigate(page, 'rules')
        main = page.locator('#main')
        main.locator('button.dt-saved').click()
        page.get_by_role('menuitemradio', name=re.compile(r'^Needs attention.*[1-9]')).click()
        expect(mark(main)).to_have_text(re.compile('^1 waiting rule cannot be approved'))
        expect(mark(main)).not_to_contain_text('protects no one')
    finally:
        context.close()


def test_the_footer_of_a_draft_stops_saying_it_once_the_rule_is_retired(browser, live_server, h, store):
    flag(h, legacy=False)
    row = store('policy.create', {**cover(NEVER), 'definition': {  # not a safety rule, so one person can retire it
        'scope': {'conditions': where('duty_week', NEVER)}, 'rule': {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}}})
    draft = h.lifecycle(h.shift(h.workspace())['workspace'], 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', viewport=WIDE)
    try:
        navigate(page, f"schedule/issues?draft={draft['id']}")
        pill = page.locator('.app-footer .health-pill.rule-problem')
        expect(pill).to_have_text(WORDS['never'])
        h.command('approver', 'policy.retire', {'reason': 'It never applied'}, row['id'], row['revision'])
        # The open page reads its list again on the live update, which this other process's change reaches at the server's
        # 20-second check; the footer follows that answer, not the rota list read earlier.
        expect(mark(page.locator('#main'))).to_have_count(0, timeout=90_000)
        expect(pill).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('read_by', ['the_popover', 'the_fix_list', 'an_edit'])
def test_a_list_read_before_a_rule_was_retired_is_not_shown_again(browser, live_server, h, store, read_by):
    """However this page came by the list: Ready reads it again, and the footer does not go back to it."""
    flag(h, legacy=False)
    row = store('policy.create', {**cover(NEVER), 'definition': {  # not a safety rule, so one person can retire it
        'scope': {'conditions': where('duty_week', NEVER)}, 'rule': {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}}})
    draft = h.shift(h.shift(h.workspace())['workspace'], '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00')['workspace']
    if read_by != 'an_edit':
        draft = h.lifecycle(draft, 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', viewport=WIDE)
    try:
        ready, popover = page.locator('.app-footer .health-pill.ok'), page.get_by_role('dialog', name='Rota health')
        if read_by == 'the_fix_list':
            navigate(page, f"schedule/issues?draft={draft['id']}")
            expect(mark(page.locator('#main'))).to_contain_text(WORDS['never'])
        open_rota(page, draft['id'])
        ready.click(timeout=60_000)
        expect(mark(popover)).to_contain_text(WORDS['never'])
        page.keyboard.press('Escape')
        if read_by == 'an_edit':
            page.locator('.planner-bar').get_by_role('button', name=re.compile('^Undo')).first.click()
            expect(page.locator('#toast-tray .toast').filter(has_text=re.compile('^Undone'))).to_be_visible(timeout=30_000)
            reads_settled(page)  # the edit redraws the footer: its mark is back before the rule goes
        expect(page.locator('.app-footer .health-pill.rule-problem')).to_have_count(1)
        h.command('approver', 'policy.retire', {'reason': 'It never applied'}, row['id'], row['revision'])
        expect(page.locator('.app-footer .health-pill.rule-problem')).to_have_count(0, timeout=90_000)  # the page's own periodic check, slower on a busy host
        # The rules changed since the check, so the rota is not Ready until it is checked again, from here.
        expect(ready).to_have_count(0)
        page.locator('.app-footer').get_by_role('button', name='Needs a check', exact=True).click()
        ready.click(timeout=60_000)
        expect(popover.get_by_role('button', name='Open all in Fix list').or_(popover.locator('.fix-gate')).first).to_be_visible()
        expect(mark(popover)).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('retired', ['unannounced', 'by_name'])
def test_a_rule_retired_beside_an_edit_of_ones_own_is_heard(browser, live_server, h, store, retired):
    """The pulse of one's own edit names only that edit, yet carries the inputs' newest revision: a change of someone else
    it does not name (another process's here; `by_name`: one the server announces) is read, not taken for known."""
    flag(h, legacy=False)
    row = store('policy.create', {**cover(NEVER), 'definition': {  # not a safety rule, so one person can retire it
        'scope': {'conditions': where('duty_week', NEVER)}, 'rule': {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}}})
    draft = h.shift(h.shift(h.workspace())['workspace'], '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', viewport=WIDE)
    other, approver = sign_in(browser, live_server, 'approver')
    try:
        context.add_init_script(RECORD_PULSES)
        page.reload()
        open_rota(page, draft['id'])
        pill = page.locator('.app-footer .health-pill.rule-problem')
        expect(pill).to_have_count(1)
        page.wait_for_function('() => window.livePulses.length > 0', timeout=15_000)
        before = page.evaluate('() => window.livePulses.at(-1).input_revision')
        retire = 'policy.retire', {'reason': 'It never applied'}, row['id'], row['revision']
        h.command('approver', *retire) if retired == 'unannounced' else command(approver, *retire)
        page.locator('.planner-bar').get_by_role('button', name=re.compile('^Undo')).first.click()
        page.wait_for_function('before => window.livePulses.some(p => p.input_revision > before && p.changes?.some(c => c.scope === "workspace"))',
                               arg=before, timeout=15_000)
        for _ in range(2):  # past the 300 ms in which pulses are merged, then once more for one that came meanwhile
            page.clock.run_for(500)
            reads_settled(page)  # the edit's redraw takes the mark away for a moment: only the settled footer counts
        expect(page.locator('.app-footer .health-pill.ok')).to_be_visible()
        expect(pill).to_have_count(0)
    finally:
        context.close()
        other.close()


@pytest.mark.parametrize('role', ['auditor', 'programme'])
def test_open_rule_leads_a_role_that_only_reads_to_the_rule_page(browser, live_server, h, store, role):
    """Everyone the notice is shown to may read the rules, so its button is never a dead end."""
    flag(h, legacy=False)
    store('rule.propose', catalogue_cover(NEVER))
    if role == 'programme':
        identity(h, role, ['programme_lead'])
    context, page = sign_in(browser, live_server, role, viewport=WIDE)
    try:
        page.locator('.home-needs [data-need=rule_problems]').get_by_role('button', name='Open rule').click()
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'rules')
        expect(details(page.locator('#main'))).to_contain_text(s.DUTY_RELATIVE_EFFECTS['never'])
        expect(page.get_by_text('Restricted page')).to_have_count(0)
    finally:
        context.close()


def test_an_approvers_home_does_not_say_all_clear(browser, live_server, h, store):
    flag(h, legacy=False)
    store('policy.create', cover(NEVER))
    context, page = sign_in(browser, live_server, 'approver', viewport=WIDE)
    try:
        needs = page.locator('.home-needs')
        expect(needs.locator('[data-need=rule_problems]')).to_contain_text(WORDS['never'])
        expect(needs).not_to_contain_text('All clear')
    finally:
        context.close()
