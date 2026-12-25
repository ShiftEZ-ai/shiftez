"""The calendar subscription stays in use while a live update reads it again: a press on Subscribe counts, and one made
on an old state is refused by the server and said (never lost without a word)."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, holding, live_server, navigate, pause_clock, reads_settled, reconnect, sign_in, wait_held  # noqa: F401
from .test_browser_autoschedule_held_press import INPUTS, Press
from .test_browser_score_review import DRAWN

pytestmark = pytest.mark.browser
FEED = '**/api/calendar-feed'


def opened(page):
    navigate(page, 'insights/exports')
    subscribe = page.locator('#main .subscription').get_by_role('button', name='Subscribe in my calendar', exact=True)
    expect(subscribe).to_be_visible()
    reads_settled(page)
    return subscribe


def sent(page):
    """The Subscribe command's answer, whatever it is."""
    return page.expect_response(lambda r: r.url.endswith('/api/commands')
                                and r.request.post_data_json['kind'] == 'calendar_feed.create')


@pytest.mark.parametrize('pointer', INPUTS)
def test_subscribe_counts_while_a_live_update_reads_the_panel_again(browser, live_server, h, pointer):
    context, page = sign_in(browser, live_server, 'staff', has_touch=pointer == 'touch')
    try:
        subscribe = opened(page)
        with holding(page) as held:
            held.hold(FEED)
            reconnect(page)
            wait_held(page, held[FEED])
            with sent(page) as answer:
                Press(page, pointer, subscribe).release()
            assert answer.value.ok
            held.release(FEED)
        expect(page.get_by_label('Your private calendar link', exact=True)).to_be_visible()
        assert h.get('staff', '/api/calendar-feed')['active'] is True
    finally:
        context.close()


@pytest.mark.parametrize('pointer', INPUTS)
def test_the_answer_never_takes_subscribe_from_under_a_press(browser, live_server, h, pointer):
    context, page = sign_in(browser, live_server, 'staff', has_touch=pointer == 'touch')
    try:
        subscribe = opened(page)
        with holding(page) as held:
            held.hold(FEED)
            reconnect(page)
            wait_held(page, held[FEED])
            pause_clock(page)  # the press never lasts as long as its limit, however slow the answer is
            press = Press(page, pointer, subscribe)
            with page.expect_response(FEED) as read:
                held.release(FEED)
            read.value.finished()
            page.evaluate(DRAWN)
            expect(page.locator('.subscription [data-test-held]')).to_have_count(1)  # the very button pressed
            with sent(page) as answer:
                press.release()
            assert answer.value.ok
            page.clock.resume()
        expect(page.get_by_label('Your private calendar link', exact=True)).to_be_visible()
    finally:
        context.close()


def test_subscribe_on_an_old_state_is_refused_and_said(browser, live_server, h):
    """Subscribed elsewhere meanwhile: the press goes to the server, which keeps that link; the panel then shows it."""
    context, page = sign_in(browser, live_server, 'staff')
    try:
        subscribe = opened(page)
        with holding(page) as held:
            held.hold(FEED)
            elsewhere = h.command('staff', 'calendar_feed.create', {})
            reconnect(page)
            wait_held(page, held[FEED])
            with sent(page) as answer:
                Press(page, 'mouse', subscribe).release()
            assert answer.value.status == 409 and answer.value.json()['error']['code'] == 'STALE_CALENDAR_FEED'
            held.release(FEED)
        expect(page.locator('.toast').filter(has_text='The calendar subscription changed.')).to_be_visible()
        expect(page.get_by_role('button', name='More link actions', exact=True)).to_be_visible()
        expect(subscribe).to_have_count(0)
        assert h.get('staff', '/api/calendar-feed')['feed_id'] == elsewhere['feed_id']
    finally:
        context.close()
