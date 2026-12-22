"""Home in a browser: Today's strip and list at every width (long names, a duty from yesterday, an open place, many clinics,
one clinic, an empty day), one card failing alone, the rota months beside the day, and the staff hero's colleagues.
Synthetic people and clinics only; the model's own rules are in test_client_home_today.py."""
import json
import re
from datetime import datetime, timedelta

import pytest
from playwright.sync_api import expect

from .test_browser import browser, expect_loaded, live_server, navigate, route_fetch, sign_in  # noqa: F401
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


def sessions(page, change):
    """Today's real answer, changed by the test (its reload reads it afresh)."""
    def handle(route):
        response = route_fetch(route)
        body = response.json()
        change(body)
        route.fulfill(response=response, body=json.dumps(body))
    page.route('**/api/schedule/sessions?**', handle)
    page.reload()
    expect_loaded(page, 'home')


def test_today_fits_every_width_and_opens_the_gap(browser, live_server, h):
    populated(h)
    context, page = sign_in(browser, live_server, 'coordinator', DESKTOP)
    try:
        gap = {}

        def change(body):
            for service in body['services'].values():
                if service['name'] == 'Continuity clinic':
                    service['name'] = LONG_CLINIC
            next(iter(body['people'].values()))['display_name'] = LONG_PERSON
            shift = max(body['shifts'], key=lambda s: s['start'])  # tonight: 17:00–21:00
            shift['staffing'] = {**(shift.get('staffing') or {}), 'places_open': 1}
            gap['id'] = shift['id']
        sessions(page, change)
        today = page.locator('#main .home-today')
        for width in (1440, 1280, 1100, 390):
            page.set_viewport_size({'width': width, 'height': 1000})
            expect(today.locator('.home-today-list' if width == 390 else '.home-strip')).to_be_visible()
            expect(today.locator('.home-today-now')).to_contain_text('1 open place')
            assert page.evaluate(CUT) == [], width
        page.set_viewport_size(DESKTOP)
        row = today.locator('.home-strip-row').filter(has_text=LONG_CLINIC)
        expect(today.locator('.home-strip-clinic').first).to_have_text(LONG_CLINIC)  # its gap puts it first
        # The night that began yesterday is drawn from the strip's start, and says so in its name.
        night = row.get_by_role('button', name=re.compile(r', \w{3} 22:00–06:00, '))
        assert abs(night.bounding_box()['x'] - row.locator('.home-strip-track').bounding_box()['x']) <= 1
        row.get_by_role('button', name=re.compile(r'^Open .*17:00–21:00, 1 open$')).click()
        expect(page).to_have_url(re.compile(rf"#schedule/day/{local_today().isoformat()}\?.*shift={gap['id']}"))
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_many_clinics_stay_short_and_one_clinic_names_everyone(browser, live_server, h):
    populated(h)
    context, page = sign_in(browser, live_server, 'coordinator', DESKTOP)
    try:
        def many(body):
            first = next(s for s in body['shifts'] if len(s['participants']) == 2)
            body['shifts'], body['services'] = [], {f'c{n:02}': {'id': f'c{n:02}', 'name': f'Clinic {n:02}'} for n in range(1, 15)}
            for n in range(1, 15):
                body['shifts'].append({**first, 'id': f's{n}', 'service_ids': [f'c{n:02}'],
                                       'staffing': {'on_duty': 2, 'places_open': 2 if n == 14 else 0}})
        sessions(page, many)
        today = page.locator('#main .home-today')
        names = today.locator('.home-strip-clinic')
        expect(names).to_have_count(10)
        expect(names.first).to_have_text('Clinic 14')  # a gap is never behind Show all
        today.get_by_role('button', name='Show all 14 clinics', exact=True).click()
        expect(names).to_have_count(14)
        expect(today.get_by_role('button', name='Show all 14 clinics', exact=True)).to_have_count(0)
        assert page.evaluate(CUT) == []
        page.unroute_all(behavior='ignoreErrors')

        def one(body):
            body['shifts'] = [s for s in body['shifts'] if len(s['participants']) == 2]
        sessions(page, one)
        expect(names).to_have_count(1)
        expect(today.locator('.home-strip-now .rp.person')).to_have_count(2)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_the_strip_follows_the_clock(browser, live_server, h):
    populated(h)
    context, page = sign_in(browser, live_server, 'coordinator', DESKTOP)
    try:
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
    finally:
        context.close()


@pytest.mark.parametrize('size', [DESKTOP, PHONE], ids=['desktop', 'phone'])
def test_an_empty_day_and_a_failed_day_are_said_in_their_own_card(browser, live_server, h, size):
    populated(h)
    context, page = sign_in(browser, live_server, 'coordinator', size)
    try:
        sessions(page, lambda body: body.update(shifts=[]))
        card = page.get_by_role('region', name='Today', exact=True)
        expect(card).to_contain_text('No published sessions today.')
        page.unroute_all(behavior='ignoreErrors')
        page.route('**/api/schedule/sessions?**', lambda route: route.fulfill(status=503, content_type='application/json',
                   body=json.dumps({'error': {'code': 'SERVER_ERROR', 'message': 'Unavailable'}})))
        page.reload()
        expect_loaded(page, 'home')
        expect(card).to_contain_text('Couldn’t load today.')
        expect(page.locator('#main .home-needs-list li').first).to_be_visible()  # the rest of Home stands
        expect(page.get_by_role('region', name='Away today')).to_contain_text('Staff 03(test)')
        expect(page.locator('#main .home-offline')).to_have_count(0)
        page.unroute_all(behavior='ignoreErrors')
        card.get_by_role('button', name=re.compile('^Retry')).click()
        expect(card.locator('.home-today-now strong')).to_have_text('2 people on duty now')
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_the_rota_months_stand_beside_the_day_and_below_it_when_narrow(browser, live_server, h):
    populated(h)
    context, page = sign_in(browser, live_server, 'coordinator', DESKTOP)
    try:
        box = lambda name: page.locator(f'#main .home-{name}').bounding_box()
        for width, beside in ((1440, True), (1280, True), (1100, False)):
            page.set_viewport_size({'width': width, 'height': 1000})
            expect(page.locator('#main .home-month')).to_have_count(4)
            today, rota = box('today'), box('rota')
            assert (rota['x'] >= today['x'] + today['width']) is beside, width
            assert beside or rota['y'] >= today['y'] + today['height'], width
    finally:
        context.close()


@pytest.mark.parametrize('size', [DESKTOP, PHONE], ids=['desktop', 'phone'])
def test_staff_see_their_place_and_who_they_are_with(browser, live_server, h, size):
    """The next duty names its place and colleagues; when that one read fails, only that line says so and its Retry works."""
    a, b, c = h.seed['people']
    day = local_today() + timedelta(days=1)
    at = lambda hour: datetime(day.year, day.month, day.day, hour).isoformat() + '+02:00'
    w = h.workspace('Colleagues rota', day.isoformat(), (day + timedelta(days=7)).isoformat())
    w = h.shift(w, start=at(8), end=at(12), people=[a, b, c])['workspace']
    h.publish(w)
    context, page = sign_in(browser, live_server, 'staff', size)
    try:
        hero = page.locator('#main .home-hero')
        expect(hero).to_contain_text('Next duty · tomorrow')
        expect(hero.locator('.home-hero-place strong')).to_contain_text('Continuity clinic')
        expect(hero.locator('.home-hero-with')).to_have_text('With Staff 02(test), Staff 03(test)')
        assert page.evaluate(CUT) == []
        page.route('**/api/schedule/sessions?**', lambda route: route.abort())
        page.reload()
        expect_loaded(page, 'home')
        expect(hero.locator('.home-hero-with')).to_contain_text('Couldn’t load who you’re with.')
        expect(hero.get_by_role('button', name=re.compile('Can’t make it'))).to_be_visible()
        expect(page.locator('#main .home-offline')).to_have_count(0)
        page.unroute_all(behavior='ignoreErrors')
        hero.get_by_role('button', name='Retry loading who you’re with', exact=True).click()
        expect(hero.locator('.home-hero-with')).to_contain_text('With Staff 02(test)')
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()
