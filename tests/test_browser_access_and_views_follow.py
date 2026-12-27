"""What a colleague changed while this page's live stream was away shows when the page, or the list of views, is opened (#4515).
Synthetic data only."""
import re

import pytest
from playwright.sync_api import expect

from .governance_support import identity
from .test_browser import browser, live_server, navigate, press_escape, reads_settled, sign_in, toolbar  # noqa: F401
from .test_browser_live_scopes import command

pytestmark = pytest.mark.browser
ACCESS, VIEWS = re.compile(r'/api/access$'), re.compile(r'/api/table-views\?table=planner$')
# The page's streams, closed by the test as the server's own `error` closes them.
STREAMS = """(() => {const All = window.EventSource, open = []; window.streamAway = () => open.at(-1).dispatchEvent(new MessageEvent('error', {data: '{"retry":true}'}));
  window.EventSource = class extends All {constructor(...a) {super(...a); open.push(this);}};})()"""


def two(browser, live_server, role, route):
    context, page = sign_in(browser, live_server, role, viewport={'width': 1440, 'height': 900})
    context.add_init_script(STREAMS)
    with page.expect_response(lambda r: '/api/events' in r.url):
        page.reload()
    navigate(page, route)
    reads_settled(page)
    other, colleague = sign_in(browser, live_server, 'admin')
    return context, page, other, colleague


def settle(page):
    page.clock.run_for(6000)  # past the seconds for which a read counts as new
    reads_settled(page)


def stream_away(page):
    page.route('**/api/events*', lambda route: route.abort())
    page.evaluate('streamAway()')


def test_access_opened_again_shows_a_role_given_while_the_stream_was_away(browser, live_server, h):
    member = identity(h, 'synthetic_member', ['staff'])
    context, page, other, colleague = two(browser, live_server, 'admin', 'access/people')
    try:
        roles, reads = page.locator(f'#main tr[data-row="{member}"] .role-chip'), []
        expect(roles).to_have_text(['Staff'])
        stream_away(page)
        command(colleague, 'role.grant', {'identity_id': member, 'role': 'coordinator', 'starts_on': '2026-01-01', 'reason': 'Synthetic'})
        page.on('request', lambda r: reads.append(r) if ACCESS.search(r.url) else None)
        navigate(page, 'inbox')
        settle(page)
        navigate(page, 'access/people')
        expect(roles).to_have_text(['Staff', 'Coordinator'])
        reads_settled(page)
        assert len(reads) == 1  # the one that checks what was kept
    finally:
        context.close()
        other.close()


def test_a_role_somebody_else_has_just_given_is_said_and_what_was_typed_stays(browser, live_server, h):
    member = identity(h, 'synthetic_member', ['staff'])
    context, page, other, colleague = two(browser, live_server, 'admin', 'access/people')
    try:
        page.locator(f'#main tr[data-row="{member}"]').get_by_role('button', name='More actions').click()
        page.get_by_role('menuitem', name='Give a role', exact=True).click()
        form = page.get_by_role('dialog')
        form.get_by_label('Role', exact=True).select_option('coordinator')
        form.get_by_label('Reason', exact=True).fill('What I typed')
        command(colleague, 'role.grant', {'identity_id': member, 'role': 'coordinator', 'starts_on': '2026-01-01', 'reason': 'Synthetic'})
        settle(page)
        form.get_by_role('button', name='Give role', exact=True).click()
        expect(form).to_contain_text('already has the Coordinator role for some of these dates: someone else has just given it.')
        expect(form.get_by_label('Reason', exact=True)).to_have_value('What I typed')
    finally:
        context.close()
        other.close()


@pytest.mark.parametrize('stream', ['there', 'away'])
def test_shared_schedule_views_follow_without_moving_what_is_on_screen(browser, live_server, h, stream):
    def shared(name, **planner):
        return {'table_key': 'planner', 'scope': 'department', 'name': name, 'definition': {'planner': planner}}
    context, page, other, colleague = two(browser, live_server, 'coordinator', 'schedule/week/2026-10-05?edit=none')
    try:
        reads, sent, bar = [], [], page.locator('.planner-toolbar')
        page.on('request', lambda r: reads.append(r) if VIEWS.search(r.url) else sent.append(r) if r.url.endswith('/api/commands') else None)
        if stream == 'away':
            stream_away(page)
        view = command(colleague, 'table_view.create', shared('Ward wall', mode='week', range='week', density='compact'))
        settle(page)
        assert not reads  # nothing asks for the views but their own menu
        menu = toolbar(bar, 'Saved views')
        choice = menu.get_by_role('menuitemradio', name=re.compile('^Ward wall'))
        expect(choice).to_be_visible()
        assert len(reads) == 1
        choice.click()
        name = bar.get_by_role('button', name=re.compile('^Saved views: Ward wall'))
        expect(name).to_be_visible()
        settle(page)
        on_screen = page.locator('#schedule-view').get_attribute('aria-label')

        row = h.get('admin', '/api/table-views?table=planner')['views'][0]
        command(colleague, 'table_view.update', shared('Ward wall, month', mode='month', range='month'), row['id'], row['revision'])
        settle(page)
        sent.clear()
        menu = toolbar(bar, 'Saved views')
        expect(bar.get_by_role('button', name='Saved views: Ward wall, month (changed)', exact=True)).to_be_visible()
        expect(page.locator('#schedule-view')).to_have_attribute('aria-label', on_screen)
        menu.get_by_role('menuitem', name='Update “Ward wall, month”', exact=True).click()
        expect(page.locator('.toast').filter(has_text='“Ward wall, month” was changed by someone else.')).to_be_visible()
        assert not sent and h.get('admin', '/api/table-views?table=planner')['views'][0]['definition']['planner']['mode'] == 'month'

        row = h.get('admin', '/api/table-views?table=planner')['views'][0]
        command(colleague, 'table_view.delete', {}, row['id'], row['revision'])
        settle(page)
        menu = toolbar(bar, 'Saved views')
        expect(menu.get_by_role('menuitemradio', name=re.compile('^Ward wall'))).to_have_count(0)
        press_escape(page)
        settle(page)
        expect(page.locator('#schedule-view')).to_have_attribute('aria-label', on_screen)
        expect(bar.get_by_role('button', name=re.compile('^Saved views: Ward wall'))).to_have_count(0)
    finally:
        context.close()
        other.close()


def test_a_link_opens_a_view_shared_since_the_list_was_read(browser, live_server, h):
    context, page, other, colleague = two(browser, live_server, 'coordinator', 'schedule/week/2026-10-05?edit=none')
    try:
        reads = []
        page.on('request', lambda r: reads.append(r) if VIEWS.search(r.url) else None)
        stream_away(page)
        command(colleague, 'table_view.create', {'table_key': 'planner', 'scope': 'department', 'name': 'Ward month',
                                                 'definition': {'planner': {'mode': 'month', 'range': 'month'}}})
        view, = h.get('admin', '/api/table-views?table=planner')['views']
        settle(page)
        navigate(page, f"schedule/v.{view['id']}/2026-10-05?edit=none")
        expect(page.get_by_role('button', name='Saved views: Ward month', exact=True)).to_be_visible()
        expect(page.locator('#schedule-view')).to_have_attribute('aria-label', re.compile('^Month'))
        assert len(reads) == 1
    finally:
        context.close()
        other.close()
