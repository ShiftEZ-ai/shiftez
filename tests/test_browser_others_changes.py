"""What somebody else changed is read by the open page, whatever the page's own person saved around that moment.

A page may skip only what a live pulse names as its own change. Every order is forced: the page's pulses are held back
and let go again, or its own save is."""
import re
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, open_rota, reads_settled, sign_in, wait_held  # noqa: F401
from .test_browser_live_scopes import command
from .test_browser_rule_catalogue import flag
from .test_duty_relative_dates import NEVER, cover, store, where  # noqa: F401
from .test_home import identity

pytestmark = pytest.mark.browser

# Every pulse the event stream delivers, as the app receives it; while `held`, it waits.
PULSES = """(() => {const add = EventSource.prototype.addEventListener, live = window.live = {held: false, waiting: [], seen: [], app: null};
  EventSource.prototype.addEventListener = function (type, listener, options) {
    if (type !== 'pulse') return add.call(this, type, listener, options);
    live.app = data => {live.seen.push(JSON.parse(data)); listener({data});};
    return add.call(this, type, e => {if (live.held) live.waiting.push(e.data); else live.app(e.data);}, options);};
  live.release = () => {live.held = false; live.waiting.splice(0).forEach(live.app);};})()"""
RULE, ABSENCE, DRAFT = 'a_rule_retired', 'an_absence', 'a_new_draft'


class Desk:
    """A planner's open rota, and a colleague at work in the same department."""
    def __init__(self, browser, live_server, h, store):
        flag(h, legacy=False)
        identity(h, 'second', ['coordinator', 'approver'])
        self.h, first = h, h.seed['people'][0]
        self.rule = store('policy.create', {**cover(NEVER), 'definition': {  # it never applies: the footer says so
            'scope': {'conditions': where('duty_week', NEVER)}, 'rule': {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}}})
        rota = h.shift(h.workspace('Synthetic rota'), people=[first])['workspace']
        for day in (5, 6, 7):
            rota = h.shift(rota, f'2026-10-0{day}T08:00:00+02:00', f'2026-10-0{day}T12:00:00+02:00')['workspace']
        self.id = rota['id']
        self.context, self.page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
        self.other, self.colleague = sign_in(browser, live_server, 'second')
        self.context.add_init_script(PULSES)
        self.reads = []
        self.page.on('request', self.sent)
        self.page.reload()
        open_rota(self.page, self.id)
        self.page.wait_for_function('() => window.live.seen.length > 0', timeout=15_000)
        self.settle()
        expect(self.pill).to_have_count(1)
        expect(self.page.locator('.app-footer')).not_to_contain_text(re.compile('must fix|Needs a check|other draft'))

    def close(self):
        self.context.close()
        self.other.close()

    @property
    def pill(self):
        return self.page.locator('.app-footer .health-pill.rule-problem')

    def sent(self, request):
        url = urlsplit(request.url)
        if request.method == 'GET' and url.path.startswith('/api/') and url.path not in ('/api/events', '/api/pulse'):
            self.reads.append(url.path.replace(self.id, '{rota}') if hasattr(self, 'id') else url.path)

    def settle(self):
        """Past the 300 ms in which pulses are merged, and every read answered and drawn."""
        for _ in range(3):
            self.page.clock.run_for(500)
            self.page.wait_for_timeout(200)
            reads_settled(self.page)

    def hold(self):
        self.page.evaluate('() => {window.live.held = true;}')

    def release(self):
        self.page.evaluate('() => window.live.release()')

    def held(self, scope):
        """Until the server has pushed the pulse naming `scope`, still held back from the app."""
        self.page.wait_for_function("""scope => window.live.waiting.some(p => (JSON.parse(p).changes || []).some(c => c.scope === scope))""",
                                    arg=scope, timeout=15_000)

    def undo(self):
        with self.page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.method == 'POST'):
            self.page.locator('.planner-bar').get_by_role('button', name=re.compile('^Undo')).first.click()

    def change(self, what, named=True):
        """The colleague's change; not `named`: made by another process, which this server does not announce."""
        kind, payload, *target = {
            RULE: ('policy.retire', {'reason': 'It never applied'}, self.rule['id'], self.rule['revision']),
            ABSENCE: ('availability.record', {'person_id': self.h.seed['people'][0], 'kind': 'recorded_leave', 'private_reason': 'Synthetic',
                                              'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-05T00:00:00+02:00'}),
            DRAFT: ('workspace.create', {'name': 'Colleague rota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'base_publication_id': None}),
        }[what]
        command(self.colleague, kind, payload, *target) if named else self.h.command('second', kind, payload, *target)

    def shows(self, what, checked=False):
        """`checked`: my own save came after the change, so the check it ran on the server counts it already."""
        self.settle()
        expect(self.page.locator('.app-footer .health-pill').first).to_be_visible()
        if what == RULE:
            expect(self.pill).to_have_count(0)
            outdated = expect(self.page.locator('.app-footer'))  # never a check that looks current and is not
            outdated.not_to_contain_text('Needs a check') if checked else outdated.to_contain_text('Needs a check')
        elif what == ABSENCE:
            expect(self.page.locator('.app-footer')).to_contain_text('1 must fix' if checked else 'Needs a check')
            expect(self.page.locator('#main')).to_contain_text(re.compile('leave', re.I))
        else:  # it covers the same days
            expect(self.page.locator('.app-footer')).to_contain_text('1 other draft')


@pytest.fixture
def desk(browser, live_server, h, store):
    opened = []
    yield lambda: opened.append(Desk(browser, live_server, h, store)) or opened[-1]
    for one in opened:
        one.close()


SCOPE = {RULE: 'rules', ABSENCE: 'availability', DRAFT: 'workspace'}


@pytest.mark.parametrize('what', [RULE, ABSENCE, DRAFT])
@pytest.mark.parametrize('order', ['no_edit_of_mine', 'long_after_my_edit', 'before_my_undo', 'during_my_undo', 'after_my_undo'])
def test_a_colleagues_named_change_is_read_around_an_edit_of_ones_own(desk, order, what):
    d = desk()
    if order == 'no_edit_of_mine':
        d.change(what)
    elif order == 'long_after_my_edit':
        d.undo()
        d.settle()
        d.page.clock.run_for(61_000)
        d.settle()
        d.change(what)
    elif order == 'during_my_undo':  # sent, not yet taken: the colleague's pulse reaches the page while it saves
        held = []
        d.page.route('**/api/commands', lambda route: held.append(route))
        d.page.locator('.planner-bar').get_by_role('button', name=re.compile('^Undo')).first.click()
        wait_held(d.page, held)
        seen = d.page.evaluate('() => window.live.seen.length')
        d.change(what)
        d.page.wait_for_function('n => window.live.seen.length > n', arg=seen, timeout=15_000)
        with d.page.expect_response(lambda r: r.url.endswith('/api/commands')):
            held[0].continue_()
        d.page.unroute('**/api/commands')
        d.settle()
        d.page.clock.run_for(11_000)  # a pulse kept while saving is applied at the page's 10 s check
    else:  # its pulse reaches the page only after the reply of my own Undo
        d.hold()
        if order == 'after_my_undo':
            d.undo()
        d.change(what)
        d.held(SCOPE[what])
        if order == 'before_my_undo':
            d.undo()
        d.release()
    d.shows(what, checked=order in {'before_my_undo', 'during_my_undo'})


@pytest.mark.parametrize('what,order', [(RULE, 'before'), (RULE, 'after'), (ABSENCE, 'before'), (DRAFT, 'after')])
def test_a_change_nobody_names_is_read_beside_an_edit_of_ones_own(desk, order, what):
    """The pulse of my own edit names only that edit, yet carries the newest counters."""
    d = desk()
    if order == 'before':
        d.change(what, named=False)
    d.undo()
    if order == 'after':
        d.change(what, named=False)
    d.settle()
    d.page.clock.run_for(61_000)  # at the latest the page's own periodic check hears it
    d.shows(what, checked=order == 'before')


def test_ones_own_edits_read_no_more_than_the_draft(desk):
    """No read for a pulse that names only what this page saved, however many saves follow each other or how often it comes."""
    d = desk()
    d.reads.clear()
    d.undo()
    d.settle()
    one = list(d.reads)
    print('READS one own edit', len(one), sorted(one))
    assert set(one) <= {'/api/workspaces/{rota}', '/api/workspaces/{rota}/parts', '/api/jobs', '/api/schedule/sessions'}
    d.reads.clear()
    d.hold()
    d.undo()
    d.undo()
    d.settle()
    drawn = len(d.reads)
    d.page.wait_for_function('() => window.live.waiting.length > 0', timeout=15_000)
    d.page.evaluate("""() => {const own = window.live.waiting.slice(); window.live.release(); own.reverse().forEach(window.live.app);}""")
    d.settle()
    d.page.clock.run_for(61_000)
    d.settle()
    print('READS two quick own edits', drawn, 'then their pulses, twice and out of order', len(d.reads) - drawn, sorted(d.reads[drawn:]))
    assert not d.reads[drawn:]


def test_the_same_person_in_another_tab_is_somebody_else(desk):
    d = desk()
    other = d.context.new_page()
    other.goto(d.page.url)
    expect(other.locator('.app-footer .health-pill').first).to_be_visible(timeout=30_000)
    chips = d.page.locator('#schedule-view .pchip')
    d.undo()
    d.settle()
    before = chips.count()
    other.reload()
    expect(other.locator('.app-footer .health-pill').first).to_be_visible(timeout=30_000)
    with other.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.method == 'POST'):
        other.locator('.planner-bar').get_by_role('button', name=re.compile('^Undo')).first.click()
    d.settle()
    expect(chips).not_to_have_count(before)


def test_ten_colleagues_saving_together_are_read_together(desk):
    d = desk()
    d.undo()
    d.settle()
    d.hold()
    for n in range(10):
        command(d.colleague, 'workspace.create', {'name': f'Colleague rota {n}', 'starts_on': '2026-10-11', 'ends_on': '2026-10-18', 'base_publication_id': None})
    d.held('workspace')
    d.settle()
    d.reads.clear()
    d.release()
    d.settle()
    print('READS ten colleagues', len(d.reads), sorted(d.reads))
    assert d.reads.count('/api/workspaces') <= 2
