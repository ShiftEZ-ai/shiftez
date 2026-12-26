"""A person's own schedule, and a published rota, when the read that refreshes it fails (#4397): what was read stays on
screen, said to be possibly old and from when, until the server answers again. A refusal takes everything of it away.
Synthetic data only."""
import os
import re
from collections import Counter
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, reads_settled, reconnect, sign_in, wait_held  # noqa: F401
from .test_browser_fe_c4 import DESKTOP, PHONE, my_duties
from .test_browser_live_5x import sign_out_and_in
from .test_browser_published_changes import local_today
from .test_fairness_dashboard import publish_amendment

pytestmark = pytest.mark.browser
DAYS = re.compile(r'/api/schedule/sessions\?')
SHOTS = os.getenv('PUBLISHED_REFRESH_SHOTS')  # a folder: pictures of the states, for a hand-off


def shot(page, name):
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        for scheme in ('light', 'dark'):
            page.emulate_media(color_scheme=scheme)
            page.screenshot(path=str(Path(SHOTS) / f'{name}-{scheme}.png'), animations='disabled')
        page.emulate_media(color_scheme='light')


def refusal(status, code):
    return lambda route: route.fulfill(status=status, json={'error': {'code': code, 'message': 'Synthetic failure.'}})


FAILURES = {
    'unavailable': refusal(503, 'DATABASE_UNAVAILABLE'),
    'no_answer': lambda route: route.abort('connectionreset'),
    'unreadable': lambda route: route.fulfill(status=200, content_type='text/html', body='<html>Sign in to this network</html>'),
}


def settle(page):
    for _ in range(3):
        page.clock.run_for(500)
        reads_settled(page)


def opened(browser, live_server, role, size, day, more=''):
    context, page = sign_in(browser, live_server, role, size, route=f'schedule/week/{day}{more}', phone_notice=size is PHONE)
    settle(page)
    expect(page.locator('#schedule-view [data-session]').first).to_be_visible()
    return context, page


def open_duty(page, size):
    page.locator('#schedule-view [data-session]' if size is PHONE else '#schedule-view [data-person]:visible').first.click()
    expect(page.locator('.dock-panel')).to_be_visible()


def seen(page):
    return page.locator('#schedule-view [data-session]').evaluate_all('ns => ns.map(n => n.dataset.session)')


def nothing_stays(page):
    expect(page.locator('#schedule-view [data-session], .dock-panel, #main > .stale-banner, .app-footer .health-pill')).to_have_count(0)
    expect(page.locator('body')).not_to_contain_text('Continuity clinic')


@pytest.mark.parametrize('role,size,failure', [('staff', PHONE, 'unavailable'), ('staff', DESKTOP, 'no_answer'),
                                               ('staff', PHONE, 'unreadable'), ('coordinator', DESKTOP, 'unavailable')])
def test_published_duties_stay_as_possibly_old_and_come_back_by_themselves(browser, live_server, h, role, size, failure):
    _, days, ids = my_duties(h)
    context, page = opened(browser, live_server, role, size, days[1], '?edit=none')
    name = f"{role}-{size['width']}-{failure}"
    try:
        before, footer, banner = seen(page), page.locator('.app-footer'), page.locator('#main > .stale-banner')
        shot(page, f'{name}-1-current')
        page.route(DAYS, FAILURES[failure])
        reconnect(page)
        settle(page)
        shot(page, f'{name}-2-failed')
        expect(banner).to_contain_text(re.compile(r'Couldn’t refresh · showing data from \d\d:\d\d'))
        expect(banner).to_have_css('display', 'flex')  # its words and its buttons apart, on a phone too
        assert before and seen(page) == before
        expect(footer).to_contain_text('May be out of date')
        expect(page.locator('#main .read-failed')).to_have_count(0)
        # The panel people act from says it too: a sheet can cover the notice on a phone.
        open_duty(page, size)
        old = page.locator('.dock-panel [data-may-be-old]')
        expect(old).to_be_visible()
        shot(page, f'{name}-3-panel')
        settle(page)
        page.clock.run_for(61_000)  # asked again by itself, and refused again: once more the same, never twice
        settle(page)
        expect(banner).to_have_count(1)
        expect(footer.locator('[data-may-be-old]')).to_have_count(1)
        expect(old).to_have_count(1)
        assert seen(page) == before
        # Retry: it stays while it is read, says so past 15 s, and a read that fails too ends that line, never the notice.
        held, line = [], page.locator('#main .sk-slow')
        page.route(DAYS, lambda route: held.append(route))
        if size is PHONE:  # its sheet covers the notice
            page.locator('.dock-panel').get_by_role('button', name='Close panel', exact=True).click()
        banner.get_by_role('button', name='Retry', exact=True).click()
        wait_held(page, held)
        page.clock.run_for(16_000)
        expect(line).to_have_text(re.compile(r'^Still loading · 0:1\d$'))
        assert seen(page) == before
        shot(page, f'{name}-5-waiting')
        page.route(DAYS, FAILURES[failure])
        for route in held:
            FAILURES[failure](route)
        settle(page)
        page.clock.run_for(1000)
        expect(line).to_have_count(0)
        expect(banner).to_have_count(1)
        expect(footer).to_contain_text('May be out of date')
        page.unroute(DAYS)
        page.clock.run_for(61_000)
        settle(page)
        expect(banner).to_have_count(0)
        expect(old).to_have_count(0)
        expect(footer).not_to_contain_text('May be out of date')
        assert seen(page) == before
        shot(page, f'{name}-4-back')
    finally:
        context.close()


@pytest.mark.parametrize('schedule_look,role,size,status,code', [
    pytest.param('default', 'staff', DESKTOP, 404, 'NOT_FOUND', id='default_look-staff-404'),
    pytest.param('earlier', 'staff', DESKTOP, 404, 'NOT_FOUND', id='earlier_look-staff-404'),
    pytest.param('default', 'coordinator', DESKTOP, 403, 'FORBIDDEN', id='default_look-coordinator-403'),
    pytest.param('earlier', 'coordinator', DESKTOP, 403, 'FORBIDDEN', id='earlier_look-coordinator-403'),
    pytest.param('earlier', 'staff', PHONE, 403, 'FORBIDDEN', id='phone-staff-403'),  # a phone has the earlier page only
])
def test_nothing_stays_of_published_duties_that_may_no_longer_be_read(browser, live_server, h, role, size, status, code):
    """At once, with the open panel and the notice of an earlier failure, and neither Back nor another page brings it again."""
    _, days, _ = my_duties(h)
    context, page = opened(browser, live_server, role, size, days[1], '?edit=none')
    try:
        open_duty(page, size)
        page.route(DAYS, FAILURES['unavailable'])
        reconnect(page)
        settle(page)
        expect(page.locator('#main > .stale-banner')).to_have_count(1)
        page.route(DAYS, refusal(status, code))
        page.clock.run_for(61_000)
        settle(page)
        shot(page, f"{role}-{size['width']}-{status}")
        nothing_stays(page)
        navigate(page, 'inbox')
        page.go_back()
        settle(page)
        nothing_stays(page)
    finally:
        context.close()


def test_another_week_that_fails_never_shows_the_old_days(browser, live_server, h):
    _, days, _ = my_duties(h)
    context, page = opened(browser, live_server, 'coordinator', DESKTOP, days[1], '?edit=none')
    try:
        page.route(DAYS, FAILURES['unavailable'])
        page.get_by_role('button', name=re.compile('^Next')).first.click()
        settle(page)
        expect(page.locator('#main .notice')).to_contain_text('Couldn’t load')
        expect(page.locator('#schedule-view [data-session], #main > .stale-banner')).to_have_count(0)
    finally:
        context.close()


def test_an_earlier_version_that_fails_never_shows_the_current_days(browser, live_server, h):
    """An earlier version is not the days on screen: its failure is an error. Read once, it stays as every published rota
    does, and goes with a refusal."""
    day = local_today() + timedelta(days=1)
    rota = h.workspace('Two versions', day.isoformat(), (day + timedelta(days=7)).isoformat())
    earlier = h.publish(h.shift(rota, start=f'{day}T13:00:00+02:00', end=f'{day}T16:00:00+02:00')['workspace'])['publication_id']
    assert publish_amendment(h, earlier) != earlier
    context, page = opened(browser, live_server, 'coordinator', DESKTOP, day, '?edit=none')
    exact = re.compile('/api/publications/' + earlier + '$')
    try:
        page.route(exact, FAILURES['unavailable'])
        page.evaluate(f"location.hash = 'schedule/week/{day}?edit=none&source={earlier}'")
        settle(page)
        expect(page.locator('#main')).to_contain_text('Couldn’t load')
        expect(page.locator('#schedule-view [data-session], #main > .stale-banner')).to_have_count(0)
        page.unroute(exact)
        page.get_by_role('button', name='Retry', exact=True).click()
        settle(page)
        before = seen(page)
        assert before
        page.route(exact, FAILURES['unavailable'])
        reconnect(page)
        settle(page)
        expect(page.locator('#main > .stale-banner')).to_have_count(1)
        assert seen(page) == before
        page.route(exact, refusal(404, 'NOT_FOUND'))
        page.clock.run_for(61_000)
        settle(page)
        nothing_stays(page)
    finally:
        context.close()


def test_possibly_old_duties_never_decide_and_never_reach_the_next_person(browser, live_server, h):
    """While the server is down no page is read again (its pulse, and who is signed in once). What is pressed on possibly old duties is decided by the server,
    and signing out takes them along: the next person's own failed read shows an error, not the last person's days."""
    _, days, ids = my_duties(h)
    publication = next(p['id'] for p in h.get('staff', '/api/publications')['publications'] if p['current'])
    context, page = opened(browser, live_server, 'staff', PHONE, days[1], '?edit=none')
    banner = page.locator('#main > .stale-banner')
    try:
        api = re.compile(r'/api/(?!events)')
        page.route(api, FAILURES['unavailable'])
        reconnect(page)
        settle(page)
        expect(banner).to_have_count(1)
        asked = []
        page.on('request', lambda q: asked.append(urlsplit(q.url).path) if api.search(q.url) else None)
        page.clock.run_for(180_000)
        settle(page)
        assert set(asked) <= {'/api/pulse', '/api/me'} and asked.count('/api/me') <= 1, Counter(asked)
        page.unroute(api)
        page.route(DAYS, FAILURES['unavailable'])
        page.clock.run_for(61_000)
        settle(page)
        expect(banner).to_have_count(1)
        # Reported from another device meanwhile: this page still offers it.
        h.command('staff', 'request.create', {'kind': 'absence_report', 'publication_id': publication,
                                              'assignment_id': ids[days[0].isoformat()], 'reason': 'sick'})
        open_duty(page, PHONE)
        page.locator('.dock-panel').get_by_role('button', name=re.compile('make it')).click()
        dialog = page.get_by_role('dialog', name=re.compile('make it'))
        with page.expect_response(lambda q: q.url.endswith('/api/commands')) as sent:
            dialog.get_by_role('button', name='Tell the coordinator').click()
        assert sent.value.status == 409, sent.value.text()
        page.keyboard.press('Escape')
        page.keyboard.press('Escape')
        for _ in range(2):  # the open dialog asks before its words are dropped
            drop = page.get_by_role('button', name=re.compile('^Discard'))
            if drop.count():
                drop.first.click()
        sign_out_and_in(page, 'staff_two')
        page.evaluate(f"location.hash = 'schedule/week/{days[1]}?edit=none'")
        settle(page)
        expect(page.locator('#main')).to_contain_text('Couldn’t load')
        nothing_stays(page)
    finally:
        context.close()


@pytest.mark.parametrize('how', ['year', 'opened_again'])
def test_the_year_and_a_page_opened_again_keep_what_was_read(browser, live_server, h, how):
    _, days, _ = my_duties(h)
    context, page = opened(browser, live_server, 'coordinator', DESKTOP, days[1], '?edit=none')
    banner = page.locator('#main > .stale-banner')
    try:
        if how == 'year':
            navigate(page, f'schedule/year/{days[1]}?edit=none')
            settle(page)
            shown, reads = page.locator('#schedule-view .sd-host'), re.compile(r'/api/schedule/(days|calendar|sessions)')
        else:
            shown, reads = page.locator('#schedule-view'), DAYS
            navigate(page, 'home')
            settle(page)
            page.clock.run_for(6_000)  # a reply checked in the last 5 s is shown without asking again
        before = shown.inner_text() if how == 'year' else None
        page.route(reads, FAILURES['no_answer'])
        if how == 'year':
            reconnect(page)
        else:
            page.go_back()
        settle(page)
        expect(banner).to_have_count(1)
        expect(page.locator('.app-footer')).to_contain_text('May be out of date')
        expect(page.locator('.app-footer')).not_to_contain_text('All clear')
        if how == 'year':
            assert before and shown.inner_text() == before
        else:
            assert len(seen(page)) == 3
        page.unroute(reads)
        page.clock.run_for(61_000)
        settle(page)
        expect(banner).to_have_count(0)
        expect(page.locator('.app-footer')).not_to_contain_text('May be out of date')
    finally:
        context.close()
