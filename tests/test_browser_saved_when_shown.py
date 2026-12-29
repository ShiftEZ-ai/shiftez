"""A save is said, and the page's session panel changes hands, with the page that shows the change: never while that page is
still made off screen (#5136, #5114)."""
import re

import pytest
from playwright.sync_api import expect

from .test_be18_command_latency import worker_up
from .test_browser import browser, live_server, route_fetch, sign_in, wait_held  # noqa: F401
from .test_browser_check_status_next_editor import FIRST, choose, drawn, month, open_editor

pytestmark = pytest.mark.browser

# Every painted state: the messages on screen and which draw revision of the grid stands beside them (full redraws replace
# the view and bump __drawRev; incremental cell patches keep #schedule-view connected and bump __drawRev at commit).
FRAMES = """() => { const seen = window.__frames = [], ids = new Map(); const look = () => {
  const view = document.querySelector('#schedule-view'); if (view && !ids.has(view)) ids.set(view, ids.size);
  const rev = view ? `${ids.get(view)}:${view.__drawRev || ''}` : '-1';
  seen.push([[...document.querySelectorAll('#toast-tray .toast:not([hidden])>span')].map(n => n.textContent), rev]);
  requestAnimationFrame(look); }; look(); }"""


def said_after(page, words, act):
    """Runs `act` and asserts that its message was never painted beside the grid from before it."""
    before = page.evaluate('() => window.__frames.at(-1)[1]')
    page.evaluate('() => { window.__frames.length = 0; }')
    act()
    expect(page.locator('#toast-tray .toast').filter(has_text=words).first).to_be_visible(timeout=60000)
    page.wait_for_function('n => window.__frames.some(([, grid]) => grid !== n)', arg=before, timeout=60000)
    frames = page.evaluate('() => window.__frames')
    early = [f for f in frames if f[1] == before and any(words.search(t) for t in f[0])]
    assert early == [], f'{words.pattern}: said for {len(early)} frames beside the old grid'
    page.locator('#toast-tray').hover()


@pytest.mark.parametrize('schedule_look', ['default'])
@pytest.mark.parametrize('layout', ['week', 'month', 'day', 'people'])
def test_a_change_is_said_with_the_page_that_shows_it(browser, live_server, h, schedule_look, layout):
    """A change in the editor, its Undo, Redo and a person taken off the session, in every layout."""
    w, ((shift, person, other), *_), names = month(h, 12)
    worker_up(h)
    h.live_worker = True
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 1000},
                            route=f"schedule/{layout}/{FIRST}?edit={w['id']}")
    toast = page.locator('#toast-tray .toast')
    try:
        page.locator(drawn(shift)).first.wait_for()
        page.evaluate(FRAMES)
        choose(page, open_editor(page, (shift, person, other)), names[other])
        said_after(page, re.compile('Session saved'), lambda: page.get_by_role('button', name='Save draft session', exact=True).click())
        said_after(page, re.compile('Undone|back'), lambda: toast.get_by_role('button', name='Undo', exact=True).first.click())
        said_after(page, re.compile('Redone'), lambda: toast.get_by_role('button', name='Redo', exact=True).first.click())
        if layout == 'week':
            while toast.count():  # only the next message counts
                toast.first.get_by_role('button', name='Dismiss message').click()
            page.locator(f"#schedule-view .pchip[data-shift='{shift}'][data-person='{person}']").first.click(button='right')
            said_after(page, re.compile('Session saved'), lambda: page.get_by_role('menuitem', name='Remove from this session').click())
            expect(page.locator(f"#schedule-view .pchip[data-shift='{shift}'][data-person='{person}']")).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('schedule_look', ['default'])
def test_a_change_whose_page_cannot_be_read_again_says_that_it_is_saved(browser, live_server, h, schedule_look):
    """The reply asks for the rota to be read again and that read fails: saved, with its Undo, and the page is not fresh."""
    w, (first, *_), names = month(h, 12)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 1000},
                            route=f"schedule/week/{FIRST}?edit={w['id']}")

    def commands(route):
        if route.request.post_data_json['kind'] != 'shift.update':
            return route.continue_()
        reply = route_fetch(route)
        body = reply.json()
        body['workspace_reread_required'] = True
        page.route('**/api/workspaces/**', lambda r: r.abort())
        route.fulfill(response=reply, json=body)

    try:
        choose(page, open_editor(page, first), names[first[2]])
        page.route('**/api/commands', commands)
        page.get_by_role('button', name='Save draft session', exact=True).click()
        said = page.locator('#toast-tray .toast').filter(has_text='Session saved')
        expect(said).to_contain_text('This page isn’t up to date yet.', timeout=60000)
        expect(said.get_by_role('button', name='Undo', exact=True)).to_be_visible()
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.both_looks
def test_a_session_pressed_while_the_changed_page_is_made_opens_its_panel(browser, live_server, h):
    """#5114: the changed page is ready while a session of the page before it is still held down; letting go opens the
    session's own panel, on the page that then takes its place too."""
    w, (first, second, _), names = month(h, 12)
    worker_up(h)
    h.live_worker = True
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 1000},
                            route=f"schedule/month/{FIRST}?edit={w['id']}")
    replies = []
    try:
        choose(page, open_editor(page, first), names[first[2]])
        page.route('**/api/commands', lambda route: replies.append((route, route_fetch(route)))
                   if route.request.post_data_json['kind'] == 'shift.update' else route.continue_())
        page.get_by_role('button', name='Save draft session', exact=True).click()
        wait_held(page, replies)
        before_rev = page.evaluate('() => document.querySelector("#schedule-view")?.__drawRev || 0')
        page.locator(drawn(second[0])).first.hover()
        page.mouse.down()
        route, reply = replies[0]
        route.fulfill(response=reply)
        expect(page.locator('.dock-panel form')).to_have_count(0, timeout=30000)
        # Thirty painted frames with the press held: the changed page is ready and waits for it.
        page.evaluate("""() => new Promise(done => { let n = 30; const next = () => n-- ? requestAnimationFrame(next) : done(); next(); })""")
        assert page.evaluate('() => document.querySelector("#schedule-view")?.__drawRev || 0') == before_rev
        page.mouse.up()
        page.wait_for_function('rev => (document.querySelector("#schedule-view")?.__drawRev || 0) !== rev', arg=before_rev, timeout=30000)
        panel = page.locator('.wk-panel')
        expect(panel).to_be_visible()
        expect(panel).to_contain_text(names[second[1]])
        expect(panel.get_by_role('tab', name='Changes')).to_be_visible()
        expect(page.locator('.dock-panel')).to_have_count(0)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()
