"""Inbox: a notification's kind is the server's `kind`, said the same on its card and in the Kind filter (audit R-09), and
the saved-view button names the view shown (R-23)."""
from datetime import date
import os
import re
import uuid

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from .outbox_support import process_one_after_undo
from .test_browser import browser, live_server, sign_in, navigate, filter_by, holding, route_fetch, wait_held  # noqa: F401

pytestmark = pytest.mark.browser
# The worker's titles for each kind; the weekly-unavailability title once fell under "Leave or absence" by its words.
KINDS = {'request': ('Weekly unavailability to approve for Staff 01(test)', 'Request'),
         'availability': ('Leave or absence recorded for Staff 01(test)', 'Leave or absence'),
         'swap': ('Swap offer from Staff 01(test)', 'Swap'),
         'review': ('Rota sent for review', 'Review'),
         'publication': ('October rota published', 'Rota published'),
         'announcement': ('Clinic closed on Friday', 'Announcement'),
         'rule': ('A proposal or decision on a rule', 'Rule')}  # ruleNotice's words: no policy id, so "a rule"


def _announcement_content(db, h, name):
    content = m.DepartmentContent(department_id=h.seed['department_id'], kind='announcement', name=name,
                                  starts_on=date(2020, 1, 1), active=False)
    db.add(content)
    db.flush()
    return content


def notify_all(h, recipient):
    with transaction(h.app.state.engine, write=True) as db:
        for kind, (title, _) in KINDS.items():
            content = _announcement_content(db, h, title) if kind == 'announcement' else None
            event = m.Outbox(department_id=h.seed['department_id'], event_key=str(uuid.uuid4()), kind=kind,
                             payload={'content_id': content.id} if content is not None else {},
                             state='available_in_app', next_attempt_at=m.now())
            db.add(event)
            db.flush()
            db.add(m.Notification(
                outbox_id=event.id, identity_id=recipient, title=title, message='Fictional inbox check',
                source_kind='department_content' if content is not None else None,
                source_id=content.id if content is not None else None))


def test_each_kind_reads_the_same_on_its_card_and_in_the_kind_filter(browser, live_server, h):
    notify_all(h, h.get('coordinator', '/api/me')['identity_id'])
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'inbox')
        for title, word in KINDS.values():
            card = page.locator('.note-item').filter(has_text=title)
            expect(card.locator('.note-top small')).to_contain_text(word + ' · ')
        # The Kind filter offers the same words, and filtering by one keeps exactly its card.
        filter_by(page, 'Kind', ['Request'])
        expect(page.locator('.note-item')).to_have_count(1)
        expect(page.locator('.note-item')).to_contain_text(KINDS['request'][0])
    finally:
        context.close()


def test_a_finished_run_opens_its_auto_schedule_panel_from_the_inbox(browser, live_server, h):
    from apps.api.db import retry_write
    from apps.worker.main import claim_job, dispatch_batch, finish_job

    w = h.shift(h.workspace('Schedule result'), people=[])['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'},
                    revision=w['revision'])['job']
    engine = h.app.state.engine
    claim = retry_write(engine, claim_job)
    assert claim['id'] == job['id']
    assert retry_write(engine, lambda db: finish_job(db, claim, None, 'TEST_FAILURE'))
    retry_write(engine, dispatch_batch)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'inbox')
        page.locator('.note-main').filter(has_text='Auto-schedule could not finish').click()
        expect(page.locator('#auto-panel')).to_be_visible()
        expect(page.locator('#auto-panel')).to_contain_text('Schedule result')
    finally:
        context.close()


def test_the_saved_view_button_names_the_view_shown(browser, live_server, h):
    notify_all(h, h.get('coordinator', '/api/me')['identity_id'])
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'inbox')
        views = page.get_by_role('button', name='Saved views', exact=False)
        expect(views).to_contain_text('Unread')  # opens on what is unread
        expect(views).not_to_contain_text('Default view')
        views.click()
        page.get_by_role('menuitemradio', name='All notifications', exact=False).click()
        expect(views).to_contain_text('All notifications')
    finally:
        context.close()


def test_inbox_counts_are_the_servers_and_show_more_reads_the_next_page(browser, live_server, h):
    """maintenance/maintenance: the bell, the bell's menu and the inbox say the server's unread total (not the rows of one page);
    the inbox says how many of the total it shows, and Show more reads the next page."""
    import json
    import re
    from datetime import timedelta
    at = m.now()
    notes = [{'id': str(uuid.uuid4()), 'revision': 1, 'kind': 'announcement', 'title': f'Synthetic note {i}', 'message': 'Read me',
              'created_at': (at - timedelta(minutes=i)).isoformat(), 'read_at': None} for i in range(150)]
    def page_of(route):
        query = dict(re.findall(r'(\w+)=(\d+)', route.request.url.split('?', 1)[1] if '?' in route.request.url else ''))
        offset, limit = int(query.get('offset', 0)), int(query.get('limit', 100))
        rows = notes[offset:offset + limit]
        route.fulfill(status=200, content_type='application/json', body=json.dumps(
            {'notifications': rows, 'total': 150, 'unread_total': 525, 'limit': limit, 'offset': offset, 'has_more': offset + limit < 150}))
    # The bell also follows the live pulse's unread count, read from the server: the server holds the same 525, so a
    # pulse landing after the routed read (a loaded runner) agrees with it instead of resetting the bell.
    with transaction(h.app.state.engine, write=True) as db:
        content = _announcement_content(db, h, 'Synthetic unread note')
        boxes = [m.Outbox(id=str(uuid.uuid4()), department_id=h.seed['department_id'], event_key=f'inbox-count:{n}',
                          kind='announcement', payload={'content_id': content.id}) for n in range(525)]
        db.add_all(boxes)
        db.flush()
        db.add_all([m.Notification(outbox_id=box.id, identity_id=h.seed['identities']['coordinator'],
                                   title='Synthetic unread note', message='Read me',
                                   source_kind='department_content', source_id=content.id) for box in boxes])
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.route(re.compile(r'/api/notifications(\?.*)?$'), page_of)
        navigate(page, 'inbox')
        expect(page.locator('.note-item').get_by_text('Synthetic note 0', exact=True)).to_be_visible()
        line = page.locator('.inbox-more')
        expect(line).to_contain_text('Showing 100 of 150 notifications.')
        line.get_by_role('button', name='Show more', exact=True).click()
        expect(page.locator('.note-item').get_by_text('Synthetic note 149', exact=True)).to_be_attached()
        expect(line).to_be_hidden()
        # The bell's menu: the same unread total as the bell's name, and how many of all it lists.
        bell = page.locator('.topbar .bell')
        box = bell.bounding_box()
        page.mouse.click(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)  # one real pointer click opens it
        menu = page.locator('.note-pop')
        expect(menu.locator('.note-pop-head')).to_contain_text('525 unread')
        expect(menu.locator('.note-pop-foot')).to_contain_text('Latest 8 of 150')
        expect(bell).to_have_attribute('aria-label', 'Inbox · 525 unread')
        expect(bell.locator('.count')).to_have_text('99+')
    finally:
        context.close()


def test_the_bell_opens_on_the_first_click_while_its_read_is_slow(browser, live_server):
    """maintenance: the menu opens at once (busy) and fills in when its read lands; it used to wait for the read, so the
    first click looked dead and a second one closed what the first opened."""
    import re
    held, menu_read = [], re.compile(r'/api/notifications\?limit=8$')
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'home')
        page.route(menu_read, lambda route: held.append(route))
        bell = page.locator('.topbar .bell')
        box = bell.bounding_box()
        page.mouse.click(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
        menu = page.locator('.note-pop')
        expect(menu).to_be_visible()
        expect(menu).to_have_attribute('aria-busy', 'true')
        wait_held(page, held)
        held.pop().continue_()
        page.unroute(menu_read)
        expect(menu).not_to_have_attribute('aria-busy', 'true')
        expect(menu.get_by_role('button', name='Open inbox', exact=True)).to_be_visible()
        page.mouse.click(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)  # a second click closes it
        expect(menu).to_have_count(0)
    finally:
        context.close()


def test_unread_view_pages_and_searches_unread_on_server_behind_hundred_read_notices(browser, live_server, h):
    """Older unread notices behind 100+ newer read notices appear on page 1 of Unread, and Search, counts and Show more
    all respect the active Unread filter on the server."""
    import re
    from datetime import timedelta
    at = m.now()
    recipient = h.seed['identities']['coordinator']
    with transaction(h.app.state.engine, write=True) as db:
        content = _announcement_content(db, h, 'Synthetic duty notice')
        read_boxes = [m.Outbox(id=str(uuid.uuid4()), department_id=h.seed['department_id'],
                               event_key=f'inbox-unread-read:{i}', kind='announcement',
                               payload={'content_id': content.id}) for i in range(105)]
        unread_boxes = [m.Outbox(id=str(uuid.uuid4()), department_id=h.seed['department_id'],
                                 event_key=f'inbox-unread-open:{i}', kind='announcement',
                                 payload={'content_id': content.id}) for i in range(105)]
        db.add_all(read_boxes + unread_boxes)
        db.flush()
        db.add_all([m.Notification(
            outbox_id=box.id, identity_id=recipient, title=f'Newer read duty notice {i}',
            message='Synthetic read archive notice', created_at=at - timedelta(minutes=i),
            read_at=at - timedelta(minutes=i),
            source_kind='department_content', source_id=content.id) for i, box in enumerate(read_boxes)])
        db.add_all([m.Notification(
            outbox_id=box.id, identity_id=recipient,
            title=('Older unread duty change 0' if i == 0
                   else 'Deepest unread duty change 104' if i == 104
                   else f'Older unread notice {i}'),
            message='Synthetic unread notice', created_at=at - timedelta(minutes=200 + i),
            read_at=None,
            source_kind='department_content', source_id=content.id) for i, box in enumerate(unread_boxes)])
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'inbox')
        main = page.locator('#main')
        count = page.locator('.app-footer .dt-count')
        more = page.locator('.inbox-more')
        views_btn = main.get_by_role('button', name=re.compile('^Saved views'))

        # Page 1 of Unread shows the older unread notice sitting behind 105 newer read notices.
        expect(views_btn).to_contain_text('Unread')
        expect(page.locator('.note-item').get_by_text('Older unread duty change 0', exact=True)).to_be_visible()
        expect(page.locator('.note-item').get_by_text('Newer read duty notice 0', exact=True)).to_have_count(0)
        expect(page.locator('.topbar .bell')).to_have_attribute('aria-label', 'Inbox · 105 unread')
        expect(count).to_have_text('105 notifications')
        expect(more).to_contain_text('Showing 100 of 105 notifications.')

        # Saved views menu reports both server totals accurately (not capped at 100 or conflated).
        views_btn.click()
        menu = page.get_by_role('menu', name='Saved views')
        expect(menu.get_by_role('menuitemradio', name=re.compile('^All notifications'))).to_contain_text('210')
        expect(menu.get_by_role('menuitemradio', name=re.compile('^Unread'))).to_contain_text('105')
        page.keyboard.press('Escape')

        # Show more pages the remaining unread notices on the server.
        more.get_by_role('button', name='Show more', exact=True).click()
        expect(page.locator('.note-item').get_by_text('Deepest unread duty change 104', exact=True)).to_be_attached()
        expect(page.locator('.note-item').get_by_text('Newer read duty notice 0', exact=True)).to_have_count(0)
        expect(more).to_be_hidden()
        expect(count).to_have_text('105 notifications')

        # Search under Unread runs on the server with unread=true: finds both unread matches and excludes 105 read matches.
        search = main.get_by_role('searchbox', name='Search notifications', exact=True)
        search.fill('duty')
        expect(page.locator('.note-item').get_by_text('Older unread duty change 0', exact=True)).to_be_visible()
        expect(page.locator('.note-item').get_by_text('Deepest unread duty change 104', exact=True)).to_be_visible()
        expect(page.locator('.note-item').get_by_text('Newer read duty notice 0', exact=True)).to_have_count(0)
        expect(count).to_have_text('2 notifications')
        expect(more).to_be_hidden()

        # Switching to All notifications while searching reloads all matching notices (read + unread).
        views_btn.click()
        menu = page.get_by_role('menu', name='Saved views')
        expect(menu.get_by_role('menuitemradio', name=re.compile('^All notifications'))).to_contain_text('107')
        expect(menu.get_by_role('menuitemradio', name=re.compile('^Unread'))).to_contain_text('2')
        menu.get_by_role('menuitemradio', name=re.compile('^All notifications')).click()
        expect(page.locator('.note-item').get_by_text('Newer read duty notice 0', exact=True)).to_be_visible()
        expect(count).to_have_text('107 notifications')
        expect(more).to_contain_text('Showing 100 of 107 notifications.')

        # Clearing search on All shows the latest 100 of 210; switching back to Unread reloads older unread on page 1.
        search.fill('')
        expect(count).to_have_text('210 notifications')
        expect(more).to_contain_text('Showing 100 of 210 notifications.')
        expect(page.locator('.note-item').get_by_text('Older unread duty change 0', exact=True)).to_have_count(0)
        # Let an All background read answer while Show more is still loading in Unread.
        all_read = re.compile(r'/api/notifications$')
        next_unread = re.compile(r'/api/notifications\?unread=true&offset=100$')
        with holding(page) as held:
            held.hold(all_read)
            views_btn.focus()  # The poll waits while the search box has focus.
            page.clock.fast_forward(60_000)
            wait_held(page, held[all_read])
            views_btn.click()
            page.get_by_role('menu', name='Saved views').get_by_role('menuitemradio', name=re.compile('^Unread')).click()
            expect(page.locator('.note-item').get_by_text('Older unread duty change 0', exact=True)).to_be_visible()
            expect(count).to_have_text('105 notifications')
            expect(more).to_contain_text('Showing 100 of 105 notifications.')
            held.hold(next_unread)
            more.get_by_role('button', name='Show more', exact=True).click()
            wait_held(page, held[next_unread])
            # The poll repaints the connection status when it handles the reply.
            status = page.locator('#connection > span').element_handle()
            held.release(all_read)
            page.wait_for_function('status => !status.isConnected', arg=status)
            held.release(next_unread)
            expect(page.locator('.note-item').get_by_text('Deepest unread duty change 104', exact=True)).to_be_attached()
            expect(more).to_be_hidden()

        # Filter popover still offers Read even while only unread rows are loaded, and switching to Read loads read rows.
        main.get_by_role('button', name=re.compile('^Filter')).click()
        pop = page.get_by_role('dialog', name='Filter')
        expect(pop).to_be_visible()
        pop.get_by_role('button', name=re.compile('^Read: ')).click()
        picker = page.locator('.picker')
        expect(picker.get_by_role('option', name='Read', exact=True)).to_be_visible()
        picker.get_by_role('option', name='Unread', exact=True).uncheck()
        picker.get_by_role('option', name='Read', exact=True).check()
        page.keyboard.press('Escape')
        page.keyboard.press('Escape')
        expect(page.locator('.note-item').get_by_text('Newer read duty notice 0', exact=True)).to_be_visible()
    finally:
        context.close()


def staff_note(h, title):
    identity = h.get('staff', '/api/me')['identity_id']
    with transaction(h.app.state.engine, write=True) as db:
        content = _announcement_content(db, h, title)
        event = m.Outbox(department_id=h.seed['department_id'], event_key=str(uuid.uuid4()), kind='announcement',
                         payload={'content_id': content.id}, state='available_in_app', next_attempt_at=m.now())
        db.add(event)
        db.flush()
        note = m.Notification(outbox_id=event.id, identity_id=identity, title=title, message='Fictional read check',
                              source_kind='department_content', source_id=content.id)
        db.add(note)
        db.flush()
        return note.id


def staff_read_at(h, note_id):
    return next(n for n in h.get('staff', '/api/notifications')['notifications'] if n['id'] == note_id)['read_at']


def test_phone_inbox_long_unread_title_wraps_and_names_unread_state(
    browser, live_server, h
):
    title = 'Announcement' * 12
    note_id = staff_note(h, title)
    context, page = sign_in(
        browser, live_server, 'staff', {'width': 390, 'height': 844}, route='inbox'
    )
    try:
        card = page.locator('.inbox-panel .note-item').filter(has_text=title)
        heading = card.locator('.note-top strong')
        expect(heading).to_have_text(title)
        assert heading.evaluate("""title => {
            const range = document.createRange();
            range.selectNodeContents(title);
            const lines = [...range.getClientRects()];
            const box = title.closest('button').getBoundingClientRect();
            return lines.length > 1 && lines.every(line =>
                line.left >= box.left - 1 && line.right <= box.right + 1);
        }""")
        details = card.locator('.note-top small').inner_text()
        assert re.fullmatch(r'Announcement · .+', details)
        name = f'{title} {details} Fictional read check'
        main = card.locator('.note-main')
        expect(main).to_have_accessible_name('Unread: ' + name)
        card.get_by_role('button', name='Mark as read: ' + title, exact=True).click()
        expect(main).to_have_accessible_name(name)
        expect(card.get_by_role('img', name='Read', exact=True)).to_be_visible()
        assert staff_read_at(h, note_id)
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
    finally:
        context.close()


def test_opening_a_notification_keeps_it_unread_until_the_server_records_the_read(browser, live_server, h):
    """Opening marks a notification read through the one acknowledgement step (sendReceipts): a refused read leaves it
    unread and says so with Retry, and Retry records it. A read refused because a sibling reminder moved its revision is
    sent again at the revision the server names, with no error and no conflict message."""
    refused_id, moved_id = staff_note(h, 'Refused read notice'), staff_note(h, 'Moved revision notice')
    context, page = sign_in(browser, live_server, 'staff', route='inbox')
    try:
        expect(page.locator('.note-main').filter(has_text='Moved revision notice')).to_be_visible()
        refusals = []

        def refuse_once(route):
            value = route.request.post_data_json
            if value['kind'] == 'notification.ack' and value['target_id'] == refused_id and not refusals:
                refusals.append(value)
                route.fulfill(status=409, json={'error': {'code': 'SYNTHETIC_REFUSAL', 'message': 'The read was not recorded.'}})
            else:
                route.continue_()
        page.route('**/api/commands', refuse_once)
        page.locator('.note-main').filter(has_text='Refused read notice').click()
        failure = page.locator('.toast.error').filter(has_text='Couldn’t mark “Refused read notice” as read.')
        expect(failure).to_contain_text('The read was not recorded.')
        assert len(refusals) == 1 and staff_read_at(h, refused_id) is None
        with page.expect_response(lambda r: r.url.endswith('/api/commands')
                                  and r.request.post_data_json.get('target_id') == refused_id) as retried:
            failure.get_by_role('button', name='Retry').click()
        assert retried.value.ok
        assert staff_read_at(h, refused_id)

        # Another session moved this row's revision after the Inbox drew it.
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Notification, moved_id).revision += 1
        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.ok
                                  and r.request.post_data_json.get('target_id') == moved_id):
            page.locator('.note-main').filter(has_text='Moved revision notice').click()
        assert staff_read_at(h, moved_id)
        expect(page.locator('.toast.error')).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('width,scheme', [(1440, 'light'), (390, 'dark')])
def test_a_long_message_can_be_read_whole_before_it_is_acknowledged(browser, live_server, h, width, scheme):
    """#4646: nothing is cut on a phone or where it must be acknowledged; on a computer a cut message opens in place."""
    long, duty = 'Fictional words that go on for a while. ' * 12, 'A fictional duty with a long name of several words'
    recipient = h.get('coordinator', '/api/me')['identity_id']
    with transaction(h.app.state.engine, write=True) as db:
        for title in ('To acknowledge', 'To read', 'Read before'):
            event = m.Outbox(department_id=h.seed['department_id'], event_key=str(uuid.uuid4()), kind='publication', payload={},
                             state='available_in_app', next_attempt_at=m.now())
            db.add(event)
            db.flush()
            db.add(m.Notification(outbox_id=event.id, identity_id=recipient, title=title, message=long))
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': width, 'height': 900}, color_scheme=scheme)

    def owed(route):  # the reply as the server sends it for a published change with an acknowledgement
        reply = route_fetch(route)
        body = reply.json()
        for row in body['notifications']:
            if row['title'] == 'To acknowledge':
                times = {'start': '2026-10-05T06:00:00Z', 'end': '2026-10-05T14:00:00Z', 'type': duty, 'location': 'A place'}
                row.update(acknowledgement_required=True, duty_changes={'removed': [times], 'added': [times]})
            if row['title'] == 'Read before':
                row['read_at'] = row['created_at']
        route.fulfill(response=reply, json=body)
    page.route('**/api/notifications?*', owed)
    page.route('**/api/notifications', owed)
    cut = 'n=>n.scrollHeight>n.clientHeight+1||n.scrollWidth>n.clientWidth+1'
    try:
        navigate(page, 'inbox')
        must, plain = (page.locator('.inbox-panel .note-item').filter(has_text=t) for t in ('To acknowledge', 'To read'))
        expect(must.get_by_role('button', name='I acknowledge: To acknowledge', exact=True)).to_be_visible()
        assert not any(must.locator('.note-msg, .note-duties li').nth(i).evaluate(cut) for i in range(3))
        expect(must.locator('.note-more')).to_be_hidden()
        more = plain.locator('.note-more')
        if width < 720:
            message, acknowledge = (must.locator(c).bounding_box() for c in ('.note-main', '.note-acknowledge'))
            assert acknowledge['y'] >= message['y'] + message['height']  # under what it acknowledges
            assert not plain.locator('.note-msg').evaluate(cut)
            expect(plain.locator('.note-more')).to_be_hidden()
        else:
            assert plain.locator('.note-msg').evaluate(cut)
            expect(more).to_have_accessible_name('More: To read')
            more.focus()
            page.keyboard.press('Enter')
            expect(more).to_have_attribute('aria-expanded', 'true')
            expect(more).to_have_accessible_name('Show less: To read')
            assert not plain.locator('.note-msg').evaluate(cut)
        if shots := os.environ.get('SHOTS'):
            page.locator('.inbox-panel').screenshot(path=f'{shots}/after-{width}-{scheme}.png')
        page.locator('.topbar').get_by_role('button', name=re.compile('^Inbox')).click()  # the bell lists read ones too
        read = page.locator('.note-pop .note-item').filter(has_text='Read before')
        expect(read.get_by_role('img', name='Read', exact=True)).to_be_visible()
    finally:
        context.close()


def test_a_request_notice_says_which_days_and_offers_the_next_step_only_to_who_decides(browser, live_server, h):
    asked = h.command('staff', 'request.create', {'person_id': h.seed['people'][0], 'kind': 'leave', 'private_reason': 'Synthetic private reason',
                                                  'start': '2026-10-05T00:00:00+02:00', 'end': '2026-10-07T00:00:00+02:00'})['record']
    while process_one_after_undo(h.app.state.engine):
        pass
    context, page = sign_in(browser, live_server, 'approver')
    try:
        navigate(page, 'inbox')
        card = page.locator('.note-item').filter(has_text='New leave request from')
        expect(card.locator('.note-msg')).to_have_text('5 Oct 2026 – 6 Oct 2026 · all day')
        review = card.get_by_role('button', name=re.compile('^Review: New leave request from'))
        assert review.evaluate('b => b.scrollWidth <= b.clientWidth && b.getBoundingClientRect().left >= b.parentElement.querySelector(".note-main").getBoundingClientRect().left')
        review.click()
        expect(page.locator('.request-panel')).to_be_visible()
        h.command('staff', 'request.decide', {'decision': 'withdraw', 'reason': 'Synthetic decision'}, asked['id'], asked['revision'])
        navigate(page, 'inbox')
        expect(card.locator('.badge')).to_have_text('Withdrawn')
        expect(card.locator('.note-main')).to_have_accessible_name(
            re.compile(r'Withdrawn 5 Oct 2026 – 6 Oct 2026 · all day')
        )
        expect(card.get_by_role('button', name=re.compile('^Review'))).to_have_count(0)
    finally:
        context.close()
