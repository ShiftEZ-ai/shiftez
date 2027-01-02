"""#4591: a planner's session change is shown at once, honestly marked "Saving…", while its form goes on saving out of sight.
One test for each rule of the issue and the waiting-saves decision. The server's answers are held or replaced, so every order is forced."""
import json
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, reads_settled, route_fetch, sign_in, wait_held, wait_until  # noqa: F401
from .test_browser_check_status_next_editor import FIRST, choose, month, open_editor
from .test_browser_live_scopes import command
from .test_browser_session import end_sessions, identify_again
from .test_home import identity

pytestmark = pytest.mark.browser
COMMANDS = '**/api/commands'
REFUSED = {'error': {'code': 'SCHEMA_INVALID', 'message': 'This fictional rule does not allow it. More words follow.', 'details': None}}


def assert_as_fresh(page, label: str):
    """After closing any session panel, the Schedule grid and footer status equal a freshly loaded page."""
    close_panel = page.locator('.wk-panel .side-head button[aria-label="Close panel"]')
    if close_panel.count():
        close_panel.first.click()
        expect(page.locator('.wk-panel')).to_have_count(0)
    reads_settled(page)
    snapshot_js = """() => {
      const read = root => {
        if (!root) return [];
        const copy = root.cloneNode(true);
        for (const n of [copy, ...copy.querySelectorAll('*')]) for (const a of [...n.attributes])
          if (/^(id|for|list|name|tabindex|aria-(labelledby|describedby|controls|owns)|data-((lg|rk|focus).*|placing-scroll|bar))$/.test(a.name)) n.removeAttribute(a.name);
        for (const n of [copy, ...copy.querySelectorAll('*')]) for (const a of [...n.attributes].sort((x, y) => x.name < y.name ? -1 : 1)) {
          n.removeAttribute(a.name); n.setAttributeNode(a);
        }
        copy.querySelectorAll('[style=""]').forEach(n => n.removeAttribute('style'));
        copy.querySelectorAll('.fade-in,.is-changed,.is-new,.pv-enter,.pv-next,.pv-prev').forEach(n => n.classList.remove('fade-in', 'is-changed', 'is-new', 'pv-enter', 'pv-next', 'pv-prev'));
        return copy.outerHTML.replace(/></g, '>\\n<').split('\\n');
      };
      return [...read(document.querySelector('#schedule-view')), ...read(document.querySelector('.app-footer .footer-status'))];
    }"""
    after = page.evaluate(snapshot_js)
    page.reload()
    page.locator('#schedule-view .team-box').first.wait_for()
    reads_settled(page)
    fresh = page.evaluate(snapshot_js)
    assert after == fresh, f'Schedule diverged from a freshly loaded page after {label}'


class Desk:
    """A planner's month with three sessions to edit, each on a day of its own, and every save held until the test lets it go."""
    def __init__(self, browser, live_server, h):
        self.h = h
        self.w, self.targets, self.names = month(h, 9)
        self.context, self.page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 1000},
                                          route=f"schedule/month/{FIRST}?edit={self.w['id']}", todays_look=True)
        self.held, self.sent = [], []
        self.page.locator('#schedule-view .team-box').first.wait_for()

    def hold(self):
        def take(route):
            body = route.request.post_data_json
            if body['kind'] != 'shift.update':
                return route.continue_()
            self.sent.append(body['payload'])
            self.held.append(route)
        self.page.route(COMMANDS, take)

    def edit(self, n):
        """The nth session gets its other supervisor in the editor; not saved yet."""
        box = open_editor(self.page, self.targets[n])
        choose(self.page, box, self.new(n))
        return box

    def save(self, n):
        self.edit(n)
        self.page.get_by_role('button', name='Save draft session', exact=True).click()

    def new(self, n):
        return self.names[self.targets[n][2]]

    def chip(self, n):
        shift, person, _ = self.targets[n]
        return self.page.locator(f"#schedule-view .wk-cell .pchip[data-shift='{shift}'][data-person='{person}']").first

    def cell(self, n):
        return self.page.locator(f"#schedule-view .wk-cell[data-session~='{self.targets[n][0]}']")

    def answer(self, reply=None):
        """The oldest held save is answered: by the server, or with `reply` instead of ever reaching it."""
        wait_until(self.page, lambda: self.held, lambda: 'no save was sent; the page says: ' + repr(self.page.evaluate(
            "() => [...document.querySelectorAll('#toast-tray .toast, .dock-panel form .notice, .dock-panel form .form-error, .wk-saving')].map(n => n.textContent)")))
        route = self.held.pop(0)
        if reply is None:
            route.continue_()
        else:
            route.fulfill(status=422, content_type='application/json', body=json.dumps(reply))

    def again(self, n):
        """The nth session once more, on top of its open change: overtime is turned over and saved. The value it gets."""
        open_editor(self.page, self.targets[n])
        overtime = self.page.locator('.shell > .dock-panel form').get_by_role('checkbox', name=re.compile('^Overtime')).first
        now = not overtime.is_checked()
        overtime.set_checked(now)
        self.page.get_by_role('button', name='Save draft session', exact=True).click()
        expect(self.panel).to_have_count(0)
        return now

    def stored(self, n):
        return next(s for s in self.h.detail(self.w)['shifts'] if s['id'] == self.targets[n][0])['participants']

    def supervisor(self, n):
        return next(p for p in self.stored(n) if p['person_id'] == self.targets[n][1])['supervisor_person_id']

    @property
    def lost(self):
        """The lasting messages of what was not saved or not sent."""
        return self.page.locator('#toast-tray .toast').filter(has_text=re.compile('was not (saved|sent)'))

    @property
    def warns(self):
        return self.page.evaluate("""() => {const e = new Event('beforeunload', {cancelable: true}); dispatchEvent(e); return e.defaultPrevented;}""")

    @property
    def panel(self):
        return self.page.locator('.shell > .dock-panel')

    @property
    def saved(self):
        return self.page.locator('#toast-tray .toast').filter(has_text=re.compile('saved', re.I))


@pytest.fixture
def desk(browser, live_server, h):
    d = Desk(browser, live_server, h)
    yield d
    d.page.unroute_all(behavior='ignoreErrors')
    d.context.close()


def with_name(name):
    return re.compile('with ' + re.escape(name))


def test_rule_1_and_2_the_change_shows_at_once_as_saving_and_never_as_saved(desk):
    was = desk.chip(0).get_attribute('aria-label')
    assert desk.new(0) not in was
    desk.hold()
    desk.save(0)
    wait_held(desk.page, desk.held)  # sent, and not answered
    expect(desk.panel).to_have_count(0)
    expect(desk.chip(0)).to_have_attribute('aria-label', with_name(desk.new(0)))
    expect(desk.cell(0).locator('.wk-saving')).to_have_text('Saving…')
    expect(desk.cell(0).locator('.wk-saving')).to_have_attribute('role', 'status')
    expect(desk.page.locator('#save-state')).to_have_attribute('aria-label', re.compile('Saving'))
    expect(desk.saved).to_have_count(0)
    expect(desk.page.locator('#toast-tray').get_by_role('button', name='Undo')).to_have_count(0)
    desk.answer()
    expect(desk.saved.first).to_contain_text('Session saved')
    expect(desk.page.locator('.wk-saving')).to_have_count(0)
    expect(desk.chip(0)).to_have_attribute('aria-label', with_name(desk.new(0)))


def test_rule_3_submit_waits_for_every_own_save(desk):
    submit = desk.page.locator('.rota-decisions [data-step]').first
    expect(submit).not_to_have_attribute('aria-disabled', 'true')
    desk.hold()
    desk.save(0)
    desk.save(1)
    wait_held(desk.page, desk.held)
    expect(submit).to_have_attribute('aria-disabled', 'true')
    desk.answer()
    wait_held(desk.page, desk.held)  # the second one left only now
    expect(desk.cell(0).locator('.wk-saving')).to_have_count(0)
    expect(desk.cell(1).locator('.wk-saving')).to_have_count(1)
    expect(submit).to_have_attribute('aria-disabled', 'true')
    sent = []
    desk.page.on('request', lambda r: sent.append(r.post_data_json['kind']) if r.url.endswith('/api/commands') else None)
    submit.click(force=True)  # a real press on a button that says it is not available
    desk.answer()
    expect(desk.page.locator('.wk-saving')).to_have_count(0)
    assert 'workspace.submit' not in sent


def test_rule_4_a_refusal_takes_exactly_its_own_change_back(desk):
    before = [desk.chip(n).get_attribute('aria-label') for n in range(3)]
    desk.hold()
    desk.save(0)
    desk.save(1)
    desk.answer(REFUSED)
    expect(desk.chip(0)).to_have_attribute('aria-label', before[0])
    expect(desk.cell(0).locator('.wk-saving')).to_have_count(0)
    expect(desk.chip(1)).to_have_attribute('aria-label', with_name(desk.new(1)))  # the later one stays, still being saved
    expect(desk.cell(1).locator('.wk-saving')).to_have_count(1)
    desk.answer()
    expect(desk.saved.filter(has_text='Session saved')).to_have_count(1)
    expect(desk.chip(1)).to_have_attribute('aria-label', with_name(desk.new(1)))
    expect(desk.chip(0)).to_have_attribute('aria-label', before[0])
    expect(desk.chip(2)).to_have_attribute('aria-label', before[2])


def test_rule_5_saves_of_one_session_keep_their_order(desk):
    desk.hold()
    desk.save(0)
    open_editor(desk.page, desk.targets[0])  # the same session again: the form starts from what is on screen
    overtime = desk.page.locator('.shell > .dock-panel form').get_by_role('checkbox', name=re.compile('^Overtime')).first
    now = not overtime.is_checked()
    overtime.set_checked(now)
    desk.page.get_by_role('button', name='Save draft session', exact=True).click()
    expect(desk.panel).to_have_count(0)
    wait_held(desk.page, desk.held)
    assert len(desk.sent) == 1  # the second waits for the first
    desk.answer()
    wait_held(desk.page, desk.held)
    first, second = desk.sent[0]['participants'], desk.sent[1]['participants']
    names = lambda people: sorted((p['person_id'], p.get('supervisor_person_id')) for p in people)
    assert names(first) == names(second)  # the later one carries the earlier change with it
    desk.answer()
    expect(desk.page.locator('.wk-saving')).to_have_count(0)
    stored = next(s for s in desk.h.detail(desk.w)['shifts'] if s['id'] == desk.targets[0][0])['participants']
    trainee = next(p for p in stored if p['person_id'] == desk.targets[0][1])
    assert trainee['supervisor_person_id'] == desk.targets[0][2]
    assert any(p['overtime'] == now for p in stored)


def test_rule_6_a_refusal_never_touches_the_open_editor_and_opens_again(desk):
    desk.hold()
    desk.save(0)
    box = desk.edit(1)
    box.focus()
    desk.page.evaluate("""() => {window.__form = document.querySelector('.shell > .dock-panel form'); window.__focus = document.activeElement;}""")
    desk.answer(REFUSED)
    message = desk.page.locator('#toast-tray .toast').filter(has_text='was not saved')
    expect(message).to_be_visible()
    expect(message).to_contain_text('Synthetic supervised duty')
    expect(message).to_contain_text('This fictional rule does not allow it.')
    expect(message).not_to_contain_text('More words follow')
    assert desk.page.evaluate("""() => [document.querySelector('.shell > .dock-panel form') === window.__form, document.activeElement === window.__focus]""") == [True, True]
    expect(box).to_contain_text(desk.new(1))
    desk.page.clock.run_for(60_000)  # it stays until it is dealt with
    expect(message).to_be_visible()
    desk.page.get_by_role('button', name='Save draft session', exact=True).click()
    desk.answer()
    expect(desk.saved.filter(has_text='Session saved')).to_have_count(1)
    message.get_by_role('button', name='Open again', exact=True).click()
    form = desk.page.locator('.shell > .dock-panel form')
    expect(form).to_be_visible()
    expect(form.locator('.nested-card').filter(has=desk.page.locator(f'option[value="{desk.targets[0][1]}"]:checked'))
           .get_by_label('Named supervisor', exact=True)).to_contain_text(desk.new(0))  # what was typed
    expect(form).to_contain_text('This fictional rule does not allow it.')


@pytest.mark.parametrize('stored', [True, False], ids=['it was stored', 'it was not stored'])
def test_rule_7_a_lost_connection_is_said_as_not_confirmed_and_nothing_is_sent_again_unasked(desk, stored):
    before, tries = desk.chip(0).get_attribute('aria-label'), []

    def lose(route):
        if route.request.method == 'POST' and route.request.post_data_json['kind'] == 'shift.update':
            tries.append(route.request.headers['idempotency-key'])
            if stored and len(tries) == 1:
                route_fetch(route)
        route.abort()
    desk.page.route('**/api/commands**', lose)
    desk.save(0)
    expect(desk.cell(0).locator('.wk-saving')).to_have_text('Saving…')
    wait_until(desk.page, lambda: desk.cell(0).locator('.wk-saving').inner_text() == 'Not confirmed' or desk.page.clock.run_for(5_000),
               'the save was never given up as unconfirmed', seconds=90)
    expect(desk.chip(0)).to_have_attribute('aria-label', with_name(desk.new(0)))  # it may be stored: not taken back
    expect(desk.saved.filter(has_text='Session saved')).to_have_count(0)
    assert len(set(tries)) == 1  # one save, asked about under its one key
    asked = len(tries)
    desk.page.unroute('**/api/commands**')
    later = []
    desk.page.on('request', lambda r: later.append(r) if r.method == 'POST' and r.url.endswith('/api/commands')
                 and r.post_data_json['kind'] == 'shift.update' else None)
    desk.page.get_by_role('button', name='Check the rota', exact=True).first.click()
    expect(desk.page.locator('.wk-saving')).to_have_count(0)
    if stored:
        expect(desk.chip(0)).to_have_attribute('aria-label', with_name(desk.new(0)))
        expect(desk.page.locator('#toast-tray .toast').filter(has_text='was not saved')).to_have_count(0)
    else:
        expect(desk.chip(0)).to_have_attribute('aria-label', before)
        expect(desk.page.locator('#toast-tray .toast').filter(has_text='was not saved').get_by_role('button', name='Open again')).to_be_visible()
    assert not later and len(tries) == asked


def test_rule_8_leaving_the_page_warns_while_a_save_is_open(desk):
    leaving = """() => {const e = new Event('beforeunload', {cancelable: true}); dispatchEvent(e); return e.defaultPrevented;}"""
    assert desk.page.evaluate(leaving) is False
    desk.hold()
    desk.save(0)
    wait_held(desk.page, desk.held)
    assert desk.page.evaluate(leaving) is True
    desk.answer()
    expect(desk.page.locator('.wk-saving')).to_have_count(0)
    wait_until(desk.page, lambda: desk.page.evaluate(leaving) is False, 'the page still warns after the save ended')


def test_rule_9_and_10_findings_come_from_the_server_alone(desk):
    """While the change is saving nothing is said about its rules, and what was counted stays. The mandatory finding the
    server answers with then shows as today."""
    counted = "() => [...document.querySelectorAll('.app-footer .health-pill, #schedule-view .wk-day .wk-cov')].map(n => n.textContent)"
    was = desk.page.evaluate(counted)
    shift, _, person = desk.targets[0]
    desk.hold()
    desk.save(0)
    wait_held(desk.page, desk.held)
    expect(desk.cell(0).locator('.wk-saving')).to_have_count(1)
    expect(desk.cell(0).locator('.iss-mark')).to_have_count(0)
    assert desk.page.evaluate(counted) == was
    route = desk.held.pop(0)
    response = route_fetch(route)
    body = response.json()
    finding = {'code': 'RESTRICTION', 'severity': 'error', 'shift_id': shift, 'person_id': person, 'message': 'Fictional mandatory limit', 'detail': {}}
    body['delta']['findings'] = {'shift_ids': [shift], 'person_ids': [], 'items': [finding]}
    for check in (body['workspace'].get('validation'), body.get('validation')):
        if check:
            check['stale_shift_ids'] = []
    route.fulfill(response=response, json=body)
    expect(desk.page.locator('.wk-saving')).to_have_count(0)
    expect(desk.cell(0).locator('.iss-mark.error').first).to_be_visible()


def test_after_a_confirmed_and_a_refused_save_the_page_is_a_fresh_one(desk):
    desk.hold()
    desk.save(0)
    desk.save(1)
    desk.answer()
    desk.answer(REFUSED)
    expect(desk.page.locator('#toast-tray .toast').filter(has_text='was not saved')).to_be_visible()
    expect(desk.page.locator('.wk-saving')).to_have_count(0)
    assert_as_fresh(desk.page, 'one confirmed and one refused save')


def holds_both(desk, n, overtime):
    """The open form has the session's new supervisor and the overtime of the later change."""
    form = desk.page.locator('.shell > .dock-panel form')
    expect(form).to_be_visible()
    expect(form.locator('.nested-card').filter(has=desk.page.locator(f'option[value="{desk.targets[n][1]}"]:checked'))
           .get_by_label('Named supervisor', exact=True)).to_contain_text(desk.new(n))
    expect(form.get_by_role('checkbox', name=re.compile('^Overtime')).first).to_be_checked(checked=overtime)
    assert desk.warns  # Open again hands the unsaved edit to the docked form.
    return form


def test_a_refusal_holds_the_later_change_of_the_same_session(desk):
    before, was = desk.chip(0).get_attribute('aria-label'), desk.supervisor(0)
    desk.hold()
    desk.save(0)
    overtime = desk.again(0)
    desk.answer(REFUSED)
    expect(desk.lost).to_have_count(1)  # one message for both
    expect(desk.lost).to_contain_text('was not saved: This fictional rule does not allow it. Your later change of this session was not sent either.')
    expect(desk.lost.get_by_role('button', name='Dismiss message')).to_have_count(0)  # it never goes by a slip
    expect(desk.page.locator('.wk-saving')).to_have_count(0)
    expect(desk.chip(0)).to_have_attribute('aria-label', before)
    assert len(desk.sent) == 1 and not desk.held and desk.supervisor(0) == was
    assert desk.warns
    desk.lost.get_by_role('button', name='Open again', exact=True).click()
    form = holds_both(desk, 0, overtime)
    expect(form).to_contain_text('This fictional rule does not allow it.')
    expect(desk.lost).to_have_count(0)
    desk.page.get_by_role('button', name='Save draft session', exact=True).click()  # now by the person's own press
    desk.answer()
    expect(desk.saved.filter(has_text='Session saved')).to_have_count(1)
    assert desk.supervisor(0) == desk.targets[0][2] and any(p['overtime'] == overtime for p in desk.stored(0))
    wait_until(desk.page, lambda: not desk.warns, 'the page still warns after everything was saved')


def test_an_editor_open_on_a_refused_change_says_so_before_it_is_sent(desk):
    desk.hold()
    desk.save(0)
    open_editor(desk.page, desk.targets[0])
    desk.answer(REFUSED)
    expect(desk.lost).to_have_count(1)
    save = desk.page.get_by_role('button', name='Save draft session', exact=True)
    save.click()
    form = desk.page.locator('.shell > .dock-panel form')
    expect(form).to_contain_text('An earlier change of this session was not saved: This fictional rule does not allow it. It is still in this form.')
    assert len(desk.sent) == 1
    save.click()
    desk.answer()
    expect(desk.saved.filter(has_text='Session saved')).to_have_count(1)
    expect(desk.lost).to_have_count(0)  # saved with everything it held
    assert desk.supervisor(0) == desk.targets[0][2]


def test_a_refusal_lets_the_changes_of_other_sessions_go_on(desk):
    was = desk.supervisor(0)
    desk.hold()
    for n in range(3):
        desk.save(n)
    desk.answer(REFUSED)
    desk.answer()
    desk.answer()
    expect(desk.page.locator('.wk-saving')).to_have_count(0)
    expect(desk.lost).to_have_count(1)
    assert [desk.supervisor(n) for n in range(3)] == [was, desk.targets[1][2], desk.targets[2][2]]
    assert len(desk.sent) == 3


@pytest.mark.parametrize('stored', [True, False], ids=['it was stored', 'it was not stored'])
def test_a_later_change_waits_until_an_unconfirmed_one_has_its_answer(desk, stored):
    tries = {}

    def lose(route):
        if route.request.method != 'POST' or route.request.post_data_json['kind'] != 'shift.update':
            return route.abort()
        key = route.request.headers['idempotency-key']
        tries[key] = tries.get(key, 0) + 1
        if stored and sum(tries.values()) == 1:
            route_fetch(route)
        route.abort()
    desk.page.route('**/api/commands**', lose)
    desk.save(0)
    overtime = desk.again(0)
    wait_until(desk.page, lambda: desk.cell(0).locator('.wk-saving').inner_text() == 'Not confirmed' or desk.page.clock.run_for(5_000),
               'the save was never given up as unconfirmed', seconds=90)
    desk.page.clock.run_for(20_000)
    assert len(tries) == 1 and desk.warns  # the later change has not left
    desk.page.unroute('**/api/commands**')
    desk.hold()
    desk.page.get_by_role('button', name='Check the rota', exact=True).first.click()
    if stored:
        desk.answer()
        expect(desk.page.locator('.wk-saving')).to_have_count(0)
        expect(desk.lost).to_have_count(0)
        assert desk.supervisor(0) == desk.targets[0][2] and any(p['overtime'] == overtime for p in desk.stored(0))
    else:
        expect(desk.lost).to_have_count(1)
        expect(desk.lost).to_contain_text('Your later change of this session was not sent either.')
        expect(desk.page.locator('.wk-saving')).to_have_count(0)
        assert not desk.sent and desk.warns
        desk.lost.get_by_role('button', name='Open again', exact=True).click()
        holds_both(desk, 0, overtime)


@pytest.mark.parametrize('reason', ['access lost', 'no longer a draft'])
def test_a_reason_that_concerns_the_whole_rota_holds_everything_that_waits(desk, reason):
    h, was = desk.h, [desk.supervisor(n) for n in range(3)]
    desk.hold()
    for n in range(3):
        desk.save(n)
    wait_held(desk.page, desk.held)
    if reason == 'access lost':
        binding = next(x for x in h.get('admin', '/api/access')['bindings']
                       if x['identity_id'] == h.seed['identities']['coordinator'] and x['role'] == 'coordinator')
        h.command('admin', 'role.revoke', {'reason': 'Synthetic end of a role'}, binding['id'], binding['revision'])
    else:
        h.lifecycle(h.detail(desk.w)['workspace'], 'submit')
    desk.answer()
    expect(desk.lost).to_have_count(3)
    expect(desk.lost.filter(has_text='was not saved')).to_have_count(1)
    expect(desk.lost.filter(has_text='was not sent')).to_have_count(2)
    assert len(desk.sent) == 1 and not desk.held
    assert desk.warns
    role = 'admin' if reason == 'access lost' else 'coordinator'
    rows = h.get(role, '/api/workspaces/' + desk.w['id'])['shifts']
    assert [next(p for s in rows if s['id'] == shift for p in s['participants'] if p['person_id'] == person)['supervisor_person_id']
            for shift, person, _ in desk.targets] == was


def test_a_held_change_outlives_redraws_live_updates_and_other_pages(browser, live_server, desk):
    identity(desk.h, 'second', ['coordinator'])
    desk.hold()
    desk.save(0)
    overtime = desk.again(0)
    desk.answer(REFUSED)
    expect(desk.lost).to_have_count(1)
    # A colleague's change of another session arrives by itself.
    other, colleague = sign_in(browser, live_server, 'second')
    try:
        row = next(s for s in desk.h.detail(desk.w)['shifts'] if s['id'] == desk.targets[2][0])
        people = [{k: p.get(k) for k in ('person_id', 'start', 'end', 'participation', 'supervisor_person_id')} for p in row['participants']]
        next(p for p in people if p['person_id'] == desk.targets[2][1])['supervisor_person_id'] = desk.targets[2][2]
        command(colleague, 'shift.update', {**{k: row[k] for k in ('assignment_type_id', 'location_id', 'service_ids', 'attributes', 'start', 'end')},
                'workspace_id': desk.w['id'], 'shift_id': row['id'], 'participants': people}, revision=desk.h.detail(desk.w)['workspace']['revision'])
    finally:
        other.close()
    expect(desk.chip(2)).to_have_attribute('aria-label', with_name(desk.new(2)))
    expect(desk.lost).to_be_visible()
    # Another view, and another page of the app.
    desk.page.evaluate("location.hash = location.hash.replace('/month/', '/week/')")
    desk.page.locator('#schedule-view .wk-grid').wait_for()
    expect(desk.lost).to_be_visible()
    desk.page.evaluate("location.hash = '#requests'")
    expect(desk.page.locator('#schedule-view')).to_have_count(0)
    expect(desk.lost).to_be_visible()
    assert desk.warns
    desk.lost.get_by_role('button', name='Open again', exact=True).click()  # from the other page
    form = holds_both(desk, 0, overtime)
    expect(desk.page.locator('#schedule-view')).to_have_count(1)
    # The colleague moved the rota on: the form checks its change against that, as any form does, and then one press saves.
    expect(form).to_contain_text('Not saved yet.', timeout=30_000)
    desk.page.get_by_role('button', name='Save draft session', exact=True).click()
    desk.answer()
    expect(desk.saved.filter(has_text='Session saved')).to_have_count(1)
    assert [desk.supervisor(n) for n in (0, 2)] == [desk.targets[0][2], desk.targets[2][2]]


def test_a_held_change_stays_held_when_the_open_editor_is_kept(desk):
    desk.hold()
    desk.save(0)
    desk.edit(1)
    desk.answer(REFUSED)
    desk.lost.get_by_role('button', name='Open again', exact=True).click()
    ask = desk.page.get_by_role('button', name='Keep editing', exact=True)
    expect(ask).to_be_visible()
    ask.click()
    expect(desk.panel.locator('form')).to_contain_text(desk.new(1))
    expect(desk.lost).to_have_count(1)
    assert desk.warns


def test_signed_out_holds_everything_that_waits_until_the_same_person_is_back(desk):
    was = [desk.supervisor(n) for n in range(3)]
    desk.hold()
    for n in range(3):
        desk.save(n)
    wait_held(desk.page, desk.held)
    end_sessions(desk.h, desk.page)
    desk.answer()
    shade = desk.page.locator('dialog.login-resume')
    expect(shade.get_by_role('status')).to_be_visible()
    identify_again(shade, 'coordinator')[1].click()
    expect(shade).to_have_count(0)
    expect(desk.lost).to_have_count(3)
    assert len(desk.sent) == 1 and not desk.held and desk.warns  # signing in sends nothing by itself
    assert [desk.supervisor(n) for n in range(3)] == was
    desk.lost.filter(has_text='was not saved').get_by_role('button', name='Open again', exact=True).click()
    expect(desk.panel.locator('form .nested-card').filter(has=desk.page.locator(f'option[value="{desk.targets[0][1]}"]:checked'))
           .get_by_label('Named supervisor', exact=True)).to_contain_text(desk.new(0))
    desk.page.get_by_role('button', name='Save draft session', exact=True).click()
    desk.answer()
    expect(desk.saved.filter(has_text='Session saved')).to_have_count(1)
    expect(desk.lost).to_have_count(2)
    assert [desk.supervisor(n) for n in range(3)] == [desk.targets[0][2], *was[1:]]


def test_a_stored_change_edited_by_a_colleague_is_never_called_lost_nor_written_over(desk):
    """The first save is stored without an answer, a colleague edits the session after it, and a later change waits."""
    h, tries = desk.h, []

    def lose(route):
        if route.request.method != 'POST' or route.request.post_data_json['kind'] != 'shift.update':
            return route.abort()
        tries.append(route.request.headers['idempotency-key'])
        if len(tries) == 1:
            route_fetch(route)
        route.abort()
    desk.page.route('**/api/commands**', lose)
    desk.save(0)
    desk.again(0)
    wait_until(desk.page, lambda: desk.cell(0).locator('.wk-saving').inner_text() == 'Not confirmed' or desk.page.clock.run_for(5_000),
               'the save was never given up as unconfirmed', seconds=90)
    row = next(s for s in h.detail(desk.w)['shifts'] if s['id'] == desk.targets[0][0])
    people = [{k: p.get(k) for k in ('person_id', 'start', 'end', 'participation', 'supervisor_person_id', 'overtime')} for p in row['participants']]
    people[-1]['overtime'] = not people[-1]['overtime']
    h.command('coordinator', 'shift.update', {**{k: row[k] for k in ('assignment_type_id', 'location_id', 'service_ids', 'attributes', 'start', 'end')},
              'workspace_id': desk.w['id'], 'shift_id': row['id'], 'participants': people}, revision=h.detail(desk.w)['workspace']['revision'])
    theirs = {p['person_id']: (p['supervisor_person_id'], p['overtime']) for p in desk.stored(0)}
    desk.page.unroute('**/api/commands**')
    desk.hold()
    desk.page.get_by_role('button', name='Check the rota', exact=True).first.click()
    expect(desk.lost).to_have_count(1)  # the later change alone: the session is not the one it was made on
    expect(desk.lost).not_to_contain_text('never reached')
    expect(desk.page.locator('.wk-saving')).to_have_count(0)
    assert not desk.sent and len(set(tries)) == 1 and desk.warns
    assert {p['person_id']: (p['supervisor_person_id'], p['overtime']) for p in desk.stored(0)} == theirs
