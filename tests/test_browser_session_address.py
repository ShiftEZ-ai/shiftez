"""A linked session (?shift=…&panel=session) opens and stays in the address whatever a live update does to the page.

Every order is forced. A colleague's change empties the page's kept rota and starts a refresh, whose first read is held:
the page then opens the linked session with no kept rota at hand, the moment CI met by chance."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, expect_loaded, fill_sign_in, live_server, navigate, press_escape, reads_settled, sign_in, wait_held  # noqa: F401
from .test_browser_live_scopes import command
from .test_browser_published_absence_journey import published_absence_case  # noqa: F401
from .test_home import identity
from .test_published_operational import attention

pytestmark = pytest.mark.browser

# Animation frames wait while `hold` is set, as on a page too busy to draw; live updates wait while `deaf` is.
FRAMES = """(() => {const frame = window.requestAnimationFrame.bind(window), frames = window.frames_ = {hold: false, waiting: [], deaf: false, updates: [], streams: 0};
  window.requestAnimationFrame = f => frame(t => {if (frames.hold) frames.waiting.push(f); else f(t);});
  frames.release = () => {frames.hold = false; frames.waiting.splice(0).forEach(f => frame(f));};
  const add = EventSource.prototype.addEventListener;
  EventSource.prototype.addEventListener = function (type, listener, options) {
    if (type === 'pulse') frames.streams++;  // the page opened a stream
    return add.call(this, type, type === 'pulse' ? e => frames.deaf ? frames.updates.push(() => listener(e)) : listener(e) : listener, options);};
  frames.hear = () => {frames.deaf = false; frames.updates.splice(0).forEach(update => update());};})()"""
CHECK = re.compile(r'/api/pulse(\?|$)')
LISTS = re.compile(r'/api/(me|catalogues)(\?|$)')  # a refresh reads the account, the lists or both before it draws
ROTA = re.compile(r'/api/workspaces/[^/?]+\?view=schedule')
ADDRESS = re.compile(r'[?&]shift=.*&panel=session')


class Held:
    """The reads that match wait until `go`; later ones pass."""
    def __init__(self, page, pattern):
        self.page, self.routes, self.holding = page, [], True
        page.route(pattern, lambda route: self.routes.append(route) if self.holding else route.continue_())

    def wait(self):
        wait_held(self.page, self.routes)

    def go(self):
        self.holding = False
        while self.routes:
            self.routes.pop().continue_()


class Desk:
    """A planner's page, and a colleague who retires a rule at the chosen moment."""
    def __init__(self, browser, live_server, h):
        self.h = h
        self.rules = [h.policy({'kind': 'max_duties', 'maximum': 20 + n, 'window': 'week'}, severity='advisory') for n in range(2)]
        identity(h, 'second', ['coordinator', 'approver', 'admin'])
        self.context, self.page = sign_in(browser, live_server, 'coordinator')
        self.other, self.colleague = sign_in(browser, live_server, 'second')
        self.context.add_init_script(FRAMES)
        with self.page.expect_response(lambda r: '/api/events' in r.url):  # the page hears its colleague from here on
            self.page.reload()
        expect_loaded(self.page, 'home')
        reads_settled(self.page)

    def close(self):
        self.context.close()
        self.other.close()

    @property
    def panel(self):
        return self.page.locator('.wk-panel')

    def go(self, route):
        self.page.evaluate('route => {location.hash = route}', route)

    def colleague_changes(self, named=True):
        """Until the page has emptied its kept rota for it and its refresh asks for the lists, which are held.
        A redraw waits for the lists as well (the change outdated them), so expect no finished draw before `go`.
        Not `named`: no update tells the page; its own check (/api/pulse) finds that something moved, not what."""
        lists = Held(self.page, LISTS)
        rule = self.rules.pop()
        change = 'policy.retire', {'reason': 'Synthetic'}, rule['id'], rule['revision']
        if named:
            command(self.colleague, *change)
        else:
            self.h.command('second', *change)
            self.page.evaluate("() => {dispatchEvent(new Event('online'));}")
        lists.wait()
        return lists

    def two_frames(self):
        self.page.evaluate('() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))')

    def opened(self, shift):
        expect(self.panel).to_be_visible()
        expect(self.page).to_have_url(re.compile('shift=' + shift + '.*panel=session'))
        expect(self.page.locator('.toast').filter(has_text='This session was removed')).to_have_count(0)


@pytest.fixture
def desk(browser, live_server, h):
    made = Desk(browser, live_server, h)
    yield made
    made.close()


@pytest.fixture
def rota(h):
    w = h.shift(h.workspace('Synthetic rota'))['workspace']
    w = h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')['workspace']
    first, second = sorted(h.detail(w)['shifts'], key=lambda s: s['start'])
    return {'id': w['id'], 'first': first['id'], 'second': second['id'],
            'link': f"schedule/week/2026-10-04?edit={w['id']}&shift={first['id']}&panel=session"}


def change_lands_before_the_panel_opens(desk, open_it, named=True):
    """The rota is drawn; before the frame that opens the session, the kept rota is emptied and the refresh waits."""
    page = desk.page
    page.evaluate('() => {frames_.hold = true}')
    open_it()
    expect(page.locator('#main[data-loaded-view=schedule] .planner-main .wk')).to_be_visible()
    lists = desk.colleague_changes(named)
    page.evaluate('() => frames_.release()')
    desk.two_frames()
    expect(page).to_have_url(ADDRESS)  # an emptied cache is not a session that is gone
    return lists


@pytest.mark.parametrize('named', [True, False], ids=['update', 'own_check'])
def test_a_link_opens_its_session_when_a_change_lands_before_the_panel(desk, rota, named):
    lists = change_lands_before_the_panel_opens(desk, lambda: desk.go(rota['link']), named)
    lists.go()
    reads_settled(desk.page)
    desk.opened(rota['first'])
    desk.colleague_changes().go()  # and once more, right after
    reads_settled(desk.page)
    desk.opened(rota['first'])
    desk.page.reload()
    desk.opened(rota['first'])
    # Only the person closes it: then the address and a reload respect that.
    desk.panel.get_by_role('button', name='Close panel', exact=True).click()
    expect(desk.panel).to_have_count(0)
    expect(desk.page).not_to_have_url(re.compile(r'[?&](shift|panel)='))
    desk.page.reload()
    expect_loaded(desk.page, 'schedule')
    expect(desk.panel).to_have_count(0)


def test_a_link_opened_again_keeps_its_address(desk, rota):
    """The planner still has the panel of the first visit: it stood open while the address forgot it."""
    desk.go(rota['link'])
    desk.opened(rota['first'])
    navigate(desk.page, 'home')
    lists = change_lands_before_the_panel_opens(desk, lambda: desk.go(rota['link']))
    lists.go()
    reads_settled(desk.page)
    desk.opened(rota['first'])
    desk.page.go_back()
    expect_loaded(desk.page, 'home')
    desk.page.go_forward()
    desk.opened(rota['first'])
    desk.page.keyboard.press('Escape')
    expect(desk.panel).to_have_count(0)
    expect(desk.page).not_to_have_url(re.compile(r'[?&](shift|panel)='))


def test_escape_before_the_session_opens_closes_its_panel_for_good(desk, rota):
    """After Forward the panel is seen a frame before the link opens it: Escape in between counts."""
    page = desk.page
    desk.go(rota['link'])
    desk.opened(rota['first'])
    page.go_back()
    expect_loaded(page, 'home')
    page.evaluate('() => {frames_.hold = true}')
    page.go_forward()
    desk.opened(rota['first'])
    page.keyboard.press('Escape')
    expect(desk.panel).to_have_count(0)
    page.evaluate('() => frames_.release()')
    desk.two_frames()
    reads_settled(page)
    expect(desk.panel).to_have_count(0)
    expect(page).not_to_have_url(re.compile(r'[?&](shift|panel)='))


def test_escape_before_a_first_link_opens_its_session_leaves_it_closed(desk, rota):
    """The rota is drawn and nothing of the session is seen yet: Escape gives up the link."""
    page = desk.page
    page.evaluate('() => {frames_.hold = true}')
    desk.go(rota['link'])
    expect(page.locator('#main[data-loaded-view=schedule] .planner-main .wk')).to_be_visible()
    expect(desk.panel).to_have_count(0)
    page.keyboard.press('Escape')
    page.evaluate('() => frames_.release()')
    desk.two_frames()
    reads_settled(page)
    expect(desk.panel).to_have_count(0)
    expect(page).not_to_have_url(re.compile(r'[?&](shift|panel)='))


def test_escape_before_a_published_session_opens_leaves_it_closed(published_absence_case, desk):
    """A published rota hears it as a draft does, though its page draws no session of its own."""
    case, page = published_absence_case, desk.page
    page.evaluate('() => {frames_.hold = true}')
    desk.go(f"schedule/week/2026-10-06?source={case['publication_id']}&shift={case['shift_id']}&panel=session")
    expect(page.locator('#main[data-loaded-view=schedule] .planner-main .wk')).to_be_visible()
    page.keyboard.press('Escape')
    page.evaluate('() => frames_.release()')
    desk.two_frames()
    reads_settled(page)
    expect(page.locator('.wk-panel, .dock-panel')).to_have_count(0)
    expect(page).not_to_have_url(re.compile(r'[?&](shift|panel)='))


def escape_from_nowhere(page):
    """Escape with the focus on nothing (the page's body), and no help card under the pointer to take it."""
    assert page.evaluate('() => {document.activeElement.blur(); return document.activeElement === document.body;}')
    press_escape(page)


def test_escape_closes_the_panel_when_the_focus_is_on_nothing(desk, rota):
    """What is in front takes its own Escape first: a menu, a dialog, a field, a drag, a selection."""
    page = desk.page
    desk.go(rota['link'])
    desk.opened(rota['first'])
    reads_settled(page)

    page.get_by_role('button', name='Rota tools', exact=True).click()
    expect(page.locator('.popover')).to_be_visible()
    escape_from_nowhere(page)
    expect(page.locator('.popover')).to_have_count(0)
    expect(desk.panel).to_be_visible()

    page.keyboard.press('ControlOrMeta+k')
    expect(page.locator('dialog[open]')).to_be_visible()
    escape_from_nowhere(page)
    expect(page.locator('dialog[open]')).to_have_count(0)
    expect(desk.panel).to_be_visible()

    page.get_by_role('searchbox', name='Search sessions', exact=True).press('Escape')
    expect(desk.panel).to_be_visible()

    grip = desk.panel.locator(':scope > .panel-grip').bounding_box()
    page.mouse.move(grip['x'] + grip['width'] / 2, grip['y'] + grip['height'] / 2)
    page.mouse.down()
    expect(desk.panel).to_have_class(re.compile(r'\bresizing\b'))
    assert page.evaluate('() => {document.activeElement.blur(); return document.activeElement === document.body;}')
    page.keyboard.press('Escape')  # the pointer stays: it holds the grip
    page.mouse.up()
    expect(desk.panel).to_be_visible()

    page.locator('#schedule-view input.wk-check').first.check(force=True)
    expect(page.locator('#selection-bar')).to_be_visible()
    escape_from_nowhere(page)
    expect(page.locator('#selection-bar')).to_be_hidden()
    expect(desk.panel).to_be_visible()

    escape_from_nowhere(page)
    expect(desk.panel).to_have_count(0)
    expect(page).not_to_have_url(re.compile(r'[?&](shift|panel)='))


def test_a_link_opens_its_session_when_a_change_lands_while_the_rota_is_read(desk, rota):
    read = Held(desk.page, ROTA)
    desk.go(rota['link'])
    read.wait()
    lists = desk.colleague_changes()
    read.go()  # answered after the change: drawn, and not kept
    reads_settled(desk.page, lists.routes)  # all but the lists; a redraw may be waiting for those
    desk.two_frames()
    expect(desk.page).to_have_url(ADDRESS)
    lists.go()
    reads_settled(desk.page)
    desk.opened(rota['first'])


def test_open_amendment_opens_its_session_when_a_change_lands_before_the_panel(published_absence_case, desk, h):
    case, page = published_absence_case, desk.page
    h.command('coordinator', 'publication.changes.prepare', {'reason': 'Synthetic change'}, case['publication_id'])
    action = attention(h)[0]['action']
    assert action['amendment_shift_state'] == 'matched'
    navigate(page, 'home')
    row = page.locator('[data-need=published_absence_conflicts]').get_by_role('button', name='Open amendment', exact=True)
    expect(row).to_be_visible()
    lists = change_lands_before_the_panel_opens(desk, row.click)
    lists.go()
    reads_settled(page)
    desk.opened(action['amendment_shift_id'])
    page.reload()
    desk.opened(action['amendment_shift_id'])


def test_a_session_opened_by_a_click_stays_open_when_a_change_lands(desk, rota):
    """A click never put the session in the address, and an update leaves both as they are."""
    page = desk.page
    navigate(page, f"schedule/week/2026-10-04?edit={rota['id']}")
    page.locator(f'''[data-rk*='"shift":"{rota['second']}"']''').first.click()
    expect(desk.panel).to_be_visible()
    title = desk.panel.get_by_role('heading', level=2).inner_text()
    lists = desk.colleague_changes()
    lists.go()
    reads_settled(page)
    expect(desk.panel.get_by_role('heading', level=2)).to_have_text(title)


def test_a_session_really_removed_says_so_and_leaves_the_address(desk, rota):
    w = desk.h.detail(rota)['workspace']
    desk.h.command('coordinator', 'shift.action', {'workspace_id': rota['id'], 'shift_ids': [rota['first']], 'action': 'remove',
                                                   'reason': 'Synthetic'}, revision=w['revision'])
    desk.go(rota['link'])
    expect(desk.page.locator('.toast').filter(has_text='This session was removed')).to_be_visible()
    expect(desk.page).not_to_have_url(re.compile(r'[?&](shift|panel)='))
    expect(desk.panel).to_have_count(0)


def rota_not_read(desk, rota):
    """A link to a rota that cannot be read. Returned: what makes it readable again.

    No session opens over the failure, and the address still names it."""
    page, failing = desk.page, [True]
    page.route(ROTA, lambda route: route.fulfill(status=503, json={'error': {'code': 'UNAVAILABLE', 'message': 'Synthetic'}})
               if failing else route.continue_())
    desk.go(rota['link'])
    expect(page.locator('#main')).to_contain_text('Couldn’t load the schedule')
    expect(desk.panel).to_have_count(0)
    expect(page).to_have_url(ADDRESS)
    return failing.clear


def test_a_rota_that_cannot_be_read_ends_there_and_retry_opens_the_session(desk, rota):
    """The page also reads again by itself (the next test), so live updates and its own check wait until Retry has asked."""
    page = desk.page
    desk.context.add_init_script('frames_.deaf = true')  # from its start: an update heard just before is applied 300 ms later
    page.reload()
    expect_loaded(page, 'home')
    checks = Held(page, CHECK)
    readable = rota_not_read(desk, rota)
    reads_settled(page, checks.routes)
    readable()
    with page.expect_request(ROTA):
        page.locator('#main').get_by_role('button', name='Retry', exact=True).click()
    desk.opened(rota['first'])
    checks.go()
    page.evaluate('() => frames_.hear()')
    reads_settled(page)
    desk.opened(rota['first'])


@pytest.mark.parametrize('named', [True, False], ids=['update', 'own_check'])
def test_a_rota_that_could_not_be_read_opens_its_session_when_the_page_reads_it_again_by_itself(desk, rota, named):
    """Nobody presses Retry: a colleague's change, or the page's own check, makes the page read it."""
    rota_not_read(desk, rota)()
    desk.colleague_changes(named).go()
    desk.opened(rota['first'])
    reads_settled(desk.page)
    expect(desk.page.locator('#main')).not_to_contain_text('Couldn’t load the schedule')
    desk.page.reload()
    desk.opened(rota['first'])


def test_the_next_account_on_the_page_sees_nothing_of_a_session_the_last_one_was_opening(desk, rota, h):
    """Signed out before the session opened: an account without a person, on the same link, gets no session."""
    page = desk.page
    identity(h, 'nobody', ['staff'])
    page.evaluate('() => {frames_.hold = true; window.samePage = true}')
    desk.go(rota['link'])
    expect(page.locator('#main[data-loaded-view=schedule] .planner-main .wk')).to_be_visible()
    page.get_by_role('button', name=re.compile('^Account menu, ')).click()
    page.get_by_role('menuitem', name='Sign out', exact=True).click()
    page.evaluate('() => frames_.release()')
    fill_sign_in(page, 'nobody')
    expect(page.get_by_role('button', name=re.compile('^Account menu, '))).to_be_visible()
    expect(page.locator('#main[data-loaded-view]')).to_have_count(1)
    desk.go('home')
    expect_loaded(page, 'home')
    # The rota itself is closed to this account; the same session without its rota opens the account's own Schedule.
    for link, view in ((rota['link'], 'restricted'), (f"schedule/week/2026-10-04?shift={rota['first']}&panel=session", 'schedule')):
        desk.go(link)
        expect(page.locator(f'#main[data-loaded-view={view}]')).to_have_count(1)
        reads_settled(page)
        desk.two_frames()
        expect(page.locator('.wk-panel, .dock-panel')).to_have_count(0)
        expect(page.locator('body')).not_to_contain_text(re.compile('Synthetic rota|Clinical review session'))
    assert page.evaluate('() => window.samePage'), 'The page was loaded again: this would prove nothing'
