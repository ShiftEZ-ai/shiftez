"""Home in a browser: Today's strip and list at every width (long names, a duty from yesterday, an open place, many clinics,
one clinic, an empty day), one card failing alone, the rota months beside the day, and the staff hero's colleagues.
Synthetic people and clinics only; the model's own rules are in test_client_home_today.py."""
import json
import re
from contextlib import contextmanager
from datetime import datetime, timedelta

import pytest
from playwright.sync_api import expect

from .test_browser import browser, expect_loaded, live_server, route_fetch, sign_in  # noqa: F401
from .test_browser_home import DESKTOP, PHONE, local_today, populated

pytestmark = pytest.mark.browser
LONG_CLINIC = 'Comprehensive Multidisciplinary Rehabilitation & Follow-up'
LONG_PERSON = 'Aleksandra Wojciechowska-Brzęczyszczykiewicz de Villeneuve y Montenegro'
# Everything inside a card stays inside it, and the page never scrolls sideways.
CUT = """() => {
  const bad = document.documentElement.scrollWidth > innerWidth + 1 ? ['page'] : [];
  for (const card of document.querySelectorAll('#main .panel')) {
    if (!card.offsetParent) continue;
    const edge = card.getBoundingClientRect();
    for (const n of card.querySelectorAll('*')) {
      const r = n.getBoundingClientRect();
      if (r.width && getComputedStyle(n).visibility !== 'hidden' && !n.closest('.sr-only') && (r.right > edge.right + 1 || r.left < edge.left - 1)) bad.push(n.className || n.tagName);
    }
  }
  for (const n of document.querySelectorAll('.home-strip-clinic, .home-strip-now .rp, .home-today-list .home-clinic, .home-today-now > *'))
    if (n.offsetParent && n.scrollWidth > n.clientWidth + 1) bad.push('cut: ' + n.textContent);
  return bad;
}"""


SESSIONS = '**/api/schedule/sessions?**'
UNAVAILABLE = json.dumps({'error': {'code': 'SERVER_ERROR', 'message': 'Unavailable'}})


@contextmanager
def home(browser, live_server, role, size=DESKTOP, *routes):
    """Home opened once, with its reads already routed: the sign-in lands on the Inbox, so no read is kept from before."""
    context, page = sign_in(browser, live_server, role, size, route='inbox', phone_notice=True)
    try:
        for path, handle in routes:
            page.route(path, handle)
        page.evaluate("location.hash = 'home'")  # navigate() would refuse the failures some of these tests show
        expect_loaded(page, 'home')
        yield page
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def changed(change):
    """The real answer, changed by the test."""
    def handle(route):
        response = route_fetch(route)
        body = response.json()
        change(body)
        route.fulfill(response=response, body=json.dumps(body))
    return SESSIONS, handle


def unavailable(route):
    route.fulfill(status=503, content_type='application/json', body=UNAVAILABLE)


def test_today_fits_every_width_and_opens_the_gap(browser, live_server, h):
    populated(h)
    gap = {}

    def change(body):
        for service in body['services'].values():
            if service['name'] == 'Continuity clinic':
                service['name'] = LONG_CLINIC
        next(iter(body['people'].values()))['display_name'] = LONG_PERSON
        shift = max(body['shifts'], key=lambda s: s['start'])  # tonight: 17:00–21:00
        shift['staffing'] = {**(shift.get('staffing') or {}), 'places_open': 1}
        gap['id'] = shift['id']
    with home(browser, live_server, 'coordinator', DESKTOP, changed(change)) as page:
        today = page.locator('#main .home-today')
        for width in (1440, 1280, 1100):
            page.set_viewport_size({'width': width, 'height': 1000})
            expect(today.locator('.home-strip')).to_be_visible()
            expect(today.locator('.home-today-now')).to_contain_text('1 open place')
            assert page.evaluate(CUT) == [], width
        row = today.locator('.home-strip-row').filter(has_text=LONG_CLINIC)
        expect(today.locator('.home-strip-clinic').first).to_have_text(LONG_CLINIC)  # its gap puts it first
        # The night that began yesterday is drawn from the strip's start, and says so in its name.
        night = row.get_by_role('button', name=re.compile(r', \w{3} 22:00–06:00, '))
        assert abs(night.bounding_box()['x'] - row.locator('.home-strip-track').bounding_box()['x']) <= 1
        page.set_viewport_size(PHONE)
        expect(today.locator('.home-today-list')).to_be_visible()
        expect(today.locator('.home-today-now')).to_contain_text('1 open place')
        assert page.evaluate(CUT) == []
        today.get_by_role('button', name=re.compile(r'^Open .*17:00–21:00, 1 open$')).click()
        expect(page).to_have_url(re.compile(rf"#schedule/day/{local_today().isoformat()}\?.*shift={gap['id']}"))


def test_many_clinics_stay_short_with_the_gap_in_view(browser, live_server, h):
    populated(h)

    def many(body):
        first = next(s for s in body['shifts'] if len(s['participants']) == 2)
        body['shifts'], body['services'] = [], {f'c{n:02}': {'id': f'c{n:02}', 'name': f'Clinic {n:02}'} for n in range(1, 15)}
        for n in range(1, 15):
            body['shifts'].append({**first, 'id': f's{n}', 'service_ids': [f'c{n:02}'],
                                   'staffing': {'on_duty': 2, 'places_open': 2 if n == 14 else 0}})
    with home(browser, live_server, 'coordinator', DESKTOP, changed(many)) as page:
        today = page.locator('#main .home-today')
        names = today.locator('.home-strip-clinic')
        expect(names).to_have_count(10)
        expect(names.first).to_have_text('Clinic 14')  # a gap is never behind Show all
        today.get_by_role('button', name='Show all 14 clinics', exact=True).click()
        expect(names).to_have_count(14)
        expect(today.get_by_role('button', name='Show all 14 clinics', exact=True)).to_have_count(0)
        assert page.evaluate(CUT) == []


def test_the_strip_follows_the_clock(browser, live_server, h):
    populated(h)
    with home(browser, live_server, 'coordinator') as page:
        today = page.locator('#main .home-today')
        expect(today.locator('.home-today-now strong')).to_have_text('2 people on duty now')
        line = today.locator('.home-strip-line').first
        before = line.bounding_box()['x']
        today.get_by_role('button', name='Show people', exact=True).click()
        page.clock.pause_at(page.evaluate('new Date(Date.now() + 4.5 * 36e5).toISOString()'))  # about 13:30
        page.clock.run_for(31_000)
        expect(today.locator('.home-today-now strong')).to_have_text('1 person on duty now')
        expect(today.locator('.home-today-now')).to_contain_text('Next 17:00')
        assert line.bounding_box()['x'] > before + 50
        expect(today.locator('.home-today-people')).to_be_visible()  # what was opened stays open


def test_an_empty_day_is_said_in_one_line(browser, live_server, h):
    populated(h)
    with home(browser, live_server, 'coordinator', DESKTOP, changed(lambda body: body.update(shifts=[]))) as page:
        expect(page.get_by_role('region', name='Today', exact=True)).to_contain_text('No published sessions today.')
        expect(page.locator('#main .home-strip')).to_have_count(0)


@pytest.mark.parametrize('size', [DESKTOP, PHONE], ids=['desktop', 'phone'])
def test_a_failed_day_fails_and_recovers_alone(browser, live_server, h, size):
    populated(h)
    with home(browser, live_server, 'coordinator', size, (SESSIONS, unavailable)) as page:
        card = page.get_by_role('region', name='Today', exact=True)
        expect(card).to_contain_text('Couldn’t load today.')
        expect(page.locator('#main .home-needs-list li').first).to_be_visible()  # the rest of Home stands
        expect(page.get_by_role('region', name='Away today')).to_contain_text('Staff 03(test)')
        expect(page.locator('#main .home-offline')).to_have_count(0)
        page.unroute_all(behavior='ignoreErrors')
        card.get_by_role('button', name=re.compile('^Retry')).click()
        expect(card.locator('.home-today-now strong')).to_have_text('2 people on duty now')


def test_the_rota_months_stand_beside_the_day_and_below_it_when_narrow(browser, live_server, h):
    populated(h)
    with home(browser, live_server, 'coordinator') as page:
        box = lambda name: page.locator(f'#main .home-{name}').bounding_box()
        expect(page.locator('#main .home-month')).to_have_count(4)
        expect(page.locator('#main .home-strip')).to_be_visible()
        for width, beside in ((1440, True), (1280, True), (1100, False)):
            page.set_viewport_size({'width': width, 'height': 1000})
            today, rota = box('today'), box('rota')
            assert (rota['x'] >= today['x'] + today['width']) is beside, width
            assert beside or rota['y'] >= today['y'] + today['height'], width


@pytest.mark.parametrize('size', [DESKTOP, PHONE], ids=['desktop', 'phone'])
def test_staff_see_their_place_and_who_they_are_with(browser, live_server, h, size):
    """The next duty names its place and colleagues; when that one read fails, only that line says so and its Retry works."""
    a, b, c = h.seed['people']
    day = local_today() + timedelta(days=1)
    at = lambda hour: datetime(day.year, day.month, day.day, hour).isoformat() + '+02:00'
    w = h.workspace('Colleagues rota', day.isoformat(), (day + timedelta(days=7)).isoformat())
    w = h.shift(w, start=at(8), end=at(12), people=[a, b, c])['workspace']
    h.publish(w)
    with home(browser, live_server, 'staff', size, (SESSIONS, unavailable)) as page:
        hero = page.locator('#main .home-hero')
        expect(hero).to_contain_text('Next duty · tomorrow')
        expect(hero.locator('.home-hero-place strong')).to_contain_text('Continuity clinic')
        expect(hero.locator('.home-hero-with')).to_contain_text('Couldn’t load who you’re with.')
        expect(hero.get_by_role('button', name=re.compile('Can’t make it'))).to_be_visible()
        expect(page.locator('#main [role=alert]')).to_have_count(0)  # said quietly: the duty itself is there
        page.unroute_all(behavior='ignoreErrors')
        hero.get_by_role('button', name='Retry loading who you’re with', exact=True).click()
        expect(hero.locator('.home-hero-with')).to_have_text('With Staff 02(test), Staff 03(test)')
        tops = hero.locator('.actions button').evaluate_all('bs => bs.map(b => Math.round(b.getBoundingClientRect().top))')
        assert len(tops) == 3 and max(tops) - min(tops) <= 1, tops  # all three actions on one line, on a phone too
        assert page.evaluate(CUT) == []


@pytest.mark.parametrize('size', [DESKTOP, PHONE], ids=['desktop', 'phone'])
def test_add_to_calendar_never_moves_while_the_duties_load(browser, live_server, h, size):
    """On a slow connection the button was first drawn beside Coming up and then jumped to the next duty's card, so an early
    tap missed. It appears once, in its place: on the card, or beside Coming up when the duties could not be read."""
    populated(h)
    held = []
    with home(browser, live_server, 'staff', size, ('**/api/calendar?**', lambda route: held.append(route))) as page:
        coming = page.get_by_role('region', name='Coming up', exact=True)
        expect(coming.get_by_role('button', name='All my duties', exact=True)).to_be_visible()
        add = page.locator('#main').get_by_role('button', name='Add to calendar', exact=True)
        expect(add).to_have_count(0)  # the duties are still on their way
        for route in held:
            unavailable(route)
        expect(coming).to_contain_text('Couldn’t load coming up.')
        page.unroute_all(behavior='ignoreErrors')
        expect(coming.get_by_role('button', name='Add to calendar', exact=True)).to_be_visible()
        expect(add).to_have_count(1)
        coming.get_by_role('button', name='Retry loading coming up', exact=True).click()
        expect(page.locator('#main .home-hero').get_by_role('button', name='Add to calendar', exact=True)).to_be_visible()
        expect(add).to_have_count(1)
