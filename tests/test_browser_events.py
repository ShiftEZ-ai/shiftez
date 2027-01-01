"""Configuration › Events and Home › Events: a coordinator makes, changes, cancels and follows an event; the people it is
for see it on Home and answer. Everything goes through the real screens; what was stored is read back through the API."""
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from playwright.sync_api import expect
import pytest

from packages.domain.time import now
from packages.web_assets import WEB, bundle_directory
from .test_browser import browser, live_server, sign_in, navigate  # noqa: F401
from .test_events import event, event_type, occurrences

pytestmark = pytest.mark.browser
PHONE = {'width': 390, 'height': 844}


def stored(h, heading):
    day = now().date()
    return [o for o in occurrences(h, start=str(day - timedelta(days=1)), end=str(day + timedelta(days=300)))
            if o['data']['heading'] == heading]


def ahead(days, clock):
    return f'{now().date() + timedelta(days=days)}T{clock}:00+00:00'


def coming(h, **changes):
    typ = event_type(h, name='Synthetic seminar', rsvp=True, attendance='optional')
    return event(h, typ, start=ahead(3, '10:00'), end=ahead(3, '11:00'), **changes)


def test_coordinator_creates_a_weekly_event_and_changes_one_date(browser, live_server, h):
    event_type(h, name='Synthetic teaching', default_start_time='13:00', default_length_minutes=90)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'configuration/events')
        page.get_by_role('button', name='New event').first.click()
        dialog = page.get_by_role('dialog', name='New event')
        dialog.get_by_label('Event type', exact=True).select_option(label='Synthetic teaching')
        expect(dialog.get_by_label('Starts', exact=True)).to_have_value('13:00')
        expect(dialog.get_by_label('Ends', exact=True)).to_have_value('14:30')
        dialog.get_by_label('Title').fill('Synthetic grand round')
        dialog.get_by_label('Repeats', exact=True).select_option(label='Every week')
        dialog.get_by_role('button', name='Add event').click()
        expect(dialog.get_by_text('Choose a location or write the place.').first).to_be_visible()
        dialog.get_by_label('Place', exact=True).fill('Synthetic lecture hall')
        dialog.get_by_role('button', name='Add event').click()
        expect(dialog).to_have_count(0)
        rows = page.locator('.config-pane tbody tr').filter(has_text='Synthetic grand round')
        expect(rows.first).to_be_visible()
        made = stored(h, 'Synthetic grand round')
        assert len(made) > 2 and made[0]['data']['type']['name'] == 'Synthetic teaching'
        audience = made[0]['data']['audience']
        assert not audience['everyone'] and audience['where']['conditions'][0]['values'] == ['staff'], 'the audience follows the type'

        rows.first.get_by_role('button', name='More').or_(rows.first.locator('[aria-haspopup=menu]')).first.click()
        page.get_by_role('menuitem', name='Edit this date').click()
        dialog = page.get_by_role('dialog', name='Edit this date')
        dialog.get_by_label('Place', exact=True).fill('Synthetic annex')
        dialog.get_by_label('What changed').fill('Room is taken')
        dialog.get_by_role('button', name='Save').click()
        expect(rows.first).to_contain_text('Synthetic annex')
        after = stored(h, 'Synthetic grand round')
        assert [o['data']['place'] for o in after[:2]] == ['Synthetic annex', 'Synthetic lecture hall']
        assert after[0]['overridden'] and not after[1]['overridden']
    finally:
        context.close()


def test_a_single_event_needs_no_repeat_choice(browser, live_server, h):
    event_type(h, name='Synthetic talk')
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'configuration/events')
        page.get_by_role('button', name='New event').first.click()
        dialog = page.get_by_role('dialog', name='New event')
        dialog.get_by_label('Title').fill('Synthetic single talk')
        dialog.get_by_label('Place', exact=True).fill('Synthetic room')
        dialog.get_by_role('button', name='Add event').click()
        expect(dialog).to_have_count(0)
        [made] = stored(h, 'Synthetic single talk')
        assert not made['data'].get('repeat')
    finally:
        context.close()


def test_coordinator_cancels_and_restores_the_whole_event(browser, live_server, h):
    coming(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'configuration/events')
        row = page.locator('.config-pane tbody tr').filter(has_text='Synthetic meeting')
        for button, state, cancelled in (('Cancel event', 'Cancelled', True), ('Restore event', 'Planned', False)):
            row.locator('[aria-haspopup=menu]').first.click()
            page.get_by_role('menuitem', name='Cancel or restore the whole event').click()
            page.get_by_role('dialog').get_by_label('Reason').fill('Synthetic change')
            page.get_by_role('dialog').get_by_role('button', name=button).click()
            expect(row).to_contain_text(state)
            assert [o['cancelled'] for o in stored(h, 'Synthetic meeting')] == [cancelled]
    finally:
        context.close()


@pytest.mark.parametrize('viewport', [None, PHONE], ids=['desktop', 'phone'])
def test_staff_answer_on_home_and_the_coordinator_sees_it(browser, live_server, h, viewport):
    long = ' '.join(['Synthetic words about the meeting.'] * 40)
    coming(h, format='online', url='https://example.org/join', description=long)
    context, page = sign_in(browser, live_server, 'staff', **({'viewport': viewport} if viewport else {}))
    try:
        navigate(page, 'home')
        card = page.locator('.home-events')
        expect(card).to_contain_text('Synthetic meeting')
        expect(card.get_by_role('link', name='Join: Synthetic meeting')).to_have_attribute('href', 'https://example.org/join')
        # The first lines, and the rest on request, as a notice.
        more = card.get_by_role('button', name='More: Synthetic meeting')
        expect(card.locator('.home-notice-text')).to_have_class(re.compile('folded'))
        more.click()
        expect(card.locator('.home-notice-text')).not_to_have_class(re.compile('folded'))
        card.get_by_role('radio', name='Going', exact=True).click()
        expect(page.get_by_text('You are going.')).to_be_visible()
        page.reload()
        expect(card.get_by_role('radio', name='Going', exact=True)).to_have_attribute('aria-checked', 'true')
    finally:
        context.close()
    assert stored(h, 'Synthetic meeting')[0]['counts']['going'] == 1
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'configuration/events')
        page.get_by_role('button', name='Who: Synthetic meeting').click()
        dialog = page.get_by_role('region', name='Synthetic meeting')
        expect(dialog.get_by_role('status').first).to_contain_text('1 going')
        expect(dialog.get_by_role('cell', name='Going', exact=True)).to_be_visible()
    finally:
        context.close()


def test_an_event_for_others_is_not_on_home_nor_managed_by_staff(browser, live_server, h):
    code = re.search(r'from"\.(/[^"]+)"', (bundle_directory(WEB) / 'events.js').read_text(encoding='utf-8'))[1]
    coming(h, audience={'roles': ['approver']})
    for role in ('staff', 'coordinator'):  # a planner reads every event, but Home shows only their own
        context, page = sign_in(browser, live_server, role)
        urls = []
        page.on('request', lambda request: urls.append(request.url))
        try:
            with page.expect_response(lambda r: '/api/events/occurrences' in r.url and 'mine=true' in r.url):
                page.reload()
            expect(page.locator('.home-events')).to_be_hidden()
            assert urls and not [u for u in urls if u.endswith(code)]  # nothing to show: its code is not loaded
        finally:
            context.close()
    h.get('staff', '/api/events/00000000-0000-0000-0000-000000000001/receipts', status=403)
    context, page = sign_in(browser, live_server, 'staff')
    try:
        page.evaluate("location.hash = 'configuration/events'")
        expect(page.get_by_role('heading', name='Restricted page')).to_be_visible()
    finally:
        context.close()


def test_staff_read_the_location_of_an_event(browser, live_server, h):
    location = h.seed['locations'][0]
    name = next(place['name'] for place in h.get('coordinator', '/api/catalogues')['locations'] if place['id'] == location)
    coming(h, place='', location_id=location)
    context, page = sign_in(browser, live_server, 'staff')
    try:
        navigate(page, 'home')
        expect(page.locator('.home-events')).to_contain_text(name)
    finally:
        context.close()


def test_editing_the_whole_event_keeps_the_times_of_its_other_weekdays(browser, live_server, h):
    zone = h.get('coordinator', '/api/me')['organisation']['timezone']
    first = (now().astimezone(ZoneInfo(zone)) + timedelta(days=3)).replace(hour=9, minute=0, second=0, microsecond=0)
    weekday = first.weekday()
    other = {'weekday': (weekday + 2) % 7, 'start_time': '13:00', 'end_time': '14:00'}
    typ = event_type(h, name='Synthetic seminar')
    row = event(h, typ, start=first.isoformat(), end=first.replace(hour=10).isoformat(), repeat={'timezone': zone, 'anchor': str(first.date()),
        'days': [{'weekday': weekday, 'start_time': '09:00', 'end_time': '10:00'}, other]})
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'configuration/events')
        page.locator('.config-pane tbody [aria-haspopup=menu]').first.click()
        page.get_by_role('menuitem', name='Edit the whole event').click()
        dialog = page.get_by_role('dialog', name='Edit the whole event')
        expect(dialog.get_by_text('keeps its own time, 13:00–14:00.')).to_be_visible()
        dialog.get_by_label('Ends', exact=True).fill('10:30')
        dialog.get_by_label('What changed').fill('Runs longer')
        dialog.get_by_role('button', name='Save').click()
        expect(dialog).to_have_count(0)
    finally:
        context.close()
    saved = h.get('coordinator', f"/api/events/definitions/{row['id']}")['record']['repeat']['days']
    assert {d['weekday']: (d['start_time'][:5], d['end_time'][:5]) for d in saved} == {
        weekday: ('09:00', '10:30'), other['weekday']: ('13:00', '14:00')}
