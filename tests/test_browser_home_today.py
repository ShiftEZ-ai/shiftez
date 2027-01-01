"""Home in a browser: Today's strip and list at every width (long names, a duty from yesterday, an open place, many clinics,
one clinic, an empty day), one card failing alone, the rota months beside the day, and the staff hero's colleagues.
Synthetic people and clinics only; the model's own rules are in test_client_home_today.py."""
import json
import re
from contextlib import contextmanager
from datetime import datetime, timedelta

import pytest
from playwright.sync_api import expect

from .test_browser import browser, expect_loaded, live_server, navigate, pause_clock, reads_settled, reads_settled_in_press, route_fetch, sign_in, wait_held  # noqa: F401
from .test_browser_home import DESKTOP, PHONE, local_today, populated
from .test_browser_live_scopes import RECORD_PULSES, command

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


@pytest.mark.parametrize('size,rtl', [
    (DESKTOP, False), (PHONE, False), (DESKTOP, True), (PHONE, True),
], ids=['desktop-en', 'phone-en', 'desktop-ar-rtl', 'phone-ar-rtl'])
def test_published_full_duty_recorded_away_after_publication_marks_home_today(browser, live_server, h, size, rtl):
    """Home reuses the published-session #5014 away projection after leave is recorded, without disclosing its reason."""
    person = h.seed['people'][0]
    day = local_today()
    start = f'{day}T08:00:00+02:00'
    end = f'{day}T12:00:00+02:00'
    workspace = h.workspace('Away after publication', day.isoformat(), (day + timedelta(days=2)).isoformat())
    workspace = h.shift(workspace, start=start, end=end, people=[{'person_id': person, 'start': start, 'end': end}])['workspace']
    h.publish(workspace)
    h.command('coordinator', 'availability.record', {
        'person_id': person, 'kind': 'recorded_leave', 'leave_type': 'Annual leave',
        'start': f'{day}T00:00:00+02:00', 'end': f'{day + timedelta(days=1)}T00:00:00+02:00',
        'private_reason': 'Synthetic private reason that must stay hidden',
    })
    with home(browser, live_server, 'coordinator', size) as page:
        if rtl:
            page.evaluate("document.documentElement.lang='ar'; document.documentElement.dir='rtl'")
        today = page.locator('#main .home-today')
        expect(today.locator('.home-today-now')).to_contain_text('1 away')
        expect(today).not_to_contain_text('No open places')
        expect(today).not_to_contain_text('Synthetic private reason')
        if size is DESKTOP:
            expect(today.locator('.home-strip-row.away')).to_have_count(1)
            expect(today.locator('.home-strip-row.away .home-strip-now .rp.open')).to_have_text('1 away · 08:00')
            expect(today.locator('.home-strip-row.away .home-strip-now .rp.person')).to_have_count(0)
            expect(today.locator('.home-strip-row.away .home-filled')).to_have_text('0')
        else:
            expect(today.locator('.home-today-now')).to_contain_text('Nobody is on duty now')
            expect(today.locator('.home-today-list li')).to_have_count(1)
            row = today.locator('.home-today-row.away')
            expect(row).to_have_count(1)
            expect(row.locator('.rp.open')).to_be_visible()
            expect(row.locator('.rp.open')).to_have_text('1 away')
        clinic = today.locator('.home-strip-row.away .home-strip-clinic, .home-today-row.away .home-clinic')
        expect(clinic).to_be_visible()
        expect(clinic).to_have_css('direction', 'rtl' if rtl else 'ltr')
        warn = clinic.evaluate("el => getComputedStyle(el).getPropertyValue('--warn-text').trim()")
        expect(clinic).to_have_css('color', f'rgb{tuple(bytes.fromhex(warn.removeprefix("#")))}')
        assert page.evaluate(CUT) == []


@pytest.mark.parametrize('size,rtl', [
    (DESKTOP, False), (PHONE, False), (DESKTOP, True), (PHONE, True),
], ids=['desktop-en', 'phone-en', 'desktop-ar-rtl', 'phone-ar-rtl'])
def test_published_full_duty_without_away_keeps_no_open_places(browser, live_server, h, size, rtl):
    person = h.seed['people'][0]
    day = local_today()
    start = f'{day}T08:00:00+02:00'
    end = f'{day}T12:00:00+02:00'
    workspace = h.workspace('Filled today', day.isoformat(), (day + timedelta(days=2)).isoformat())
    workspace = h.shift(workspace, start=start, end=end, people=[{'person_id': person, 'start': start, 'end': end}])['workspace']
    h.publish(workspace)
    with home(browser, live_server, 'coordinator', size) as page:
        if rtl:
            page.evaluate("document.documentElement.lang='ar'; document.documentElement.dir='rtl'")
        today = page.locator('#main .home-today')
        expect(today.locator('.home-today-now')).to_contain_text('No open places')
        expect(today).not_to_contain_text('1 away')
        expect(today.locator('.home-strip-row.away, .home-today-row.away')).to_have_count(0)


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
        night = row.get_by_role('button', name=re.compile(r'^1, \w{3} 22:00–06:00: '))
        assert abs(night.bounding_box()['x'] - row.locator('.home-strip-track').bounding_box()['x']) <= 1
        page.set_viewport_size(PHONE)
        expect(today.locator('.home-today-list')).to_be_visible()
        expect(today.locator('.home-today-now')).to_contain_text('1 open place')
        assert page.evaluate(CUT) == []
        today.locator('.home-today-list li[data-row$="17:00–21:00"] .home-today-row').click()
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
        now = today.locator('.home-strip-now .rp.person')
        expect(now).to_have_count(2)
        line = today.locator('.home-strip-line').first
        before = line.bounding_box()['x']
        page.clock.pause_at(page.evaluate('new Date(Date.now() + 4.5 * 36e5).toISOString()'))  # about 13:30
        page.clock.run_for(31_000)
        expect(now).to_have_count(1)
        expect(today.locator('.home-strip-now')).to_contain_text(['1 away · 17:00'])
        assert line.bounding_box()['x'] > before + 50


def test_a_duty_that_ends_never_moves_the_strip_under_a_held_button(browser, live_server, h):
    """The strip is drawn again by its own clock when a duty ends, and waits for a button held down on it (#4532)."""
    populated(h)
    with home(browser, live_server, 'coordinator') as page:
        # Its half-minute clock is moved by hand: a press may hold a redraw for five seconds only.
        page.evaluate("""() => {const real = window.setInterval; window.halfMinutes = [];
          window.setInterval = (run, ms, ...rest) => {if (ms === 30000) window.halfMinutes.push(run); return real(run, ms, ...rest);};}""")
        navigate(page, 'inbox')
        navigate(page, 'home')
        today = page.locator('#main .home-today')
        now = today.locator('.home-strip-now .rp.person')
        expect(now).to_have_count(2)
        reads_settled(page)
        pause_clock(page)
        today.locator('.home-strip-row:not(.home-strip-head) button.home-block').first.hover()
        page.mouse.down()
        noon = page.evaluate('new Date().setHours(12, 0, 1, 0)')
        page.clock.set_system_time(noon / 1_000)  # the morning is over; no timer has run
        assert page.evaluate('() => {window.halfMinutes.forEach(run => run()); return window.halfMinutes.length;}') > 0
        page.clock.run_for(1_000)
        assert now.count() == 2
        page.mouse.move(2, 2)
        page.mouse.up()
        page.clock.run_for(1_000)
        expect(now).to_have_count(0)
        expect(today.locator('.home-strip-now')).to_contain_text(['1 away · 17:00'])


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
        expect(card.locator('.home-strip-now .rp.person' if size is DESKTOP else '.home-today-list li').first).to_be_visible()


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


# Every frame from now on: placeholders on the page, how far the row being read moved, where the focus is.
WATCH = """selector => {
  const row = () => document.querySelector(selector), from = row().getBoundingClientRect().top; window.placeFrames = [];
  const step = () => { const now = row();
    window.placeFrames.push({loading: document.querySelectorAll('#main .loading').length, focus: document.activeElement.getAttribute('aria-label'),
      moved: now ? Math.round(Math.abs(now.getBoundingClientRect().top - from)) : null}); requestAnimationFrame(step); };
  step(); }"""
# Today's half-minute clocks still running.
CLOCKS = """const start = window.setInterval, stop = window.clearInterval; window.todayClocks = new Set();
window.setInterval = (run, ms, ...rest) => { const id = start(run, ms, ...rest); if (ms === 30000) window.todayClocks.add(id); return id; };
window.clearInterval = id => { window.todayClocks.delete(id); stop(id); };"""


@contextmanager
def live_home(browser, live_server, role, size, *routes):
    """Home open for `role`, hearing of what an admin elsewhere changes: yields the page and `update`, one such change."""
    planner = sign_in(browser, live_server, 'admin')[1]
    context, page = sign_in(browser, live_server, role, size, route='inbox', phone_notice=True)
    context.add_init_script(RECORD_PULSES)
    context.add_init_script(CLOCKS)
    names = iter('First Second Third Fourth'.split())

    def update():
        since = page.evaluate('window.livePulses.length')
        command(planner, 'catalogue.create', {'catalogue': 'department_content', 'reason': 'Tell the team', 'value': {
            'name': f'{next(names)} synthetic notice', 'description': 'Synthetic', 'starts_on': '2020-01-01', 'kind': 'announcement',
            'audience': {'roles': [role]}, 'importance': 'normal'}})
        page.wait_for_function('n => window.livePulses.slice(n).some(p => (p.changes || []).length)', arg=since, timeout=15000)
        page.clock.run_for(400)  # the pushed pulse's burst window (app.ts queuePulse)
    try:
        for path, handle in routes:
            page.route(path, handle)
        page.evaluate("location.hash = 'home'")
        page.reload()
        expect_loaded(page, 'home')
        page.wait_for_function('() => window.livePulses.length > 0', timeout=15000)
        expect(page.locator('#main .loading')).to_have_count(0)
        yield page, update
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()
        planner.context.close()


def test_a_live_update_keeps_the_place_and_focus_on_today(browser, live_server, h):
    """Another person fills tonight's open place: it is gone from Today at once, and nothing else about the reading changes.
    One clock runs however many updates came, and none once Home is left."""
    populated(h)
    places = [1]

    def change(body):
        shift = max(body['shifts'], key=lambda s: s['start'])
        shift['staffing'] = {**(shift.get('staffing') or {}), 'places_open': places[0]}
    with live_home(browser, live_server, 'coordinator', {'width': 1280, 'height': 300}, changed(change)) as (page, update):
        today = page.locator('#main .home-today')
        expect(today.locator('.rp.open[data-tip="1 open · 17:00"]')).to_have_text('1 open · 17:00')
        block = today.get_by_role('button', name=re.compile('^1, 13:00–17:00: Review clinic'))
        block.focus()
        label = block.get_attribute('aria-label')
        row = '.home-strip-row[data-row="Review clinic"]'
        # The row being read is the first in view (home.ts holdPlace holds that one); the row that changes is above it.
        page.locator(row).evaluate("n => scrollTo(0, scrollY + n.getBoundingClientRect().top - document.querySelector('.topbar').getBoundingClientRect().bottom + 4)")
        assert page.evaluate('scrollY') > 100
        assert page.locator(row).evaluate("n => n.getBoundingClientRect().top <= document.querySelector('.topbar').getBoundingClientRect().bottom"), 'the row can reach the top'
        page.evaluate(WATCH, row)
        places[0] = 0
        update()
        expect(today.locator('.rp.open[data-tip="1 open · 17:00"], .home-block.short:not(.away)')).to_have_count(0)
        expect(today.locator('.rp.open[data-tip="1 away · 17:00"]')).to_have_count(1)
        expect(page.locator('#main .home-notice-list')).to_contain_text('First synthetic notice')
        update()
        expect(page.locator('#main .home-notice-list')).to_contain_text('Second synthetic notice')
        frames = page.evaluate('window.placeFrames')
        bad = [f for f in frames if f['loading'] or f['moved'] is None or f['moved'] > 1 or f['focus'] != label]
        assert frames and not bad, json.dumps(bad[:5])
        assert page.evaluate('window.todayClocks.size') == 1
        now = "document.querySelector('#main .home-strip').style.getPropertyValue('--now')"
        was = page.evaluate(now)
        page.clock.run_for(31_000)
        page.wait_for_function(f'was => {now} !== was', arg=was, timeout=15000)  # the card on screen still keeps time
        expect(today.locator('.rp.open[data-tip="1 open · 17:00"]')).to_have_count(0)
        navigate(page, 'inbox')
        assert page.evaluate('window.todayClocks.size') == 0


@pytest.mark.parametrize('answer', ['slow', 'failed'])
def test_a_live_update_never_hides_who_staff_are_with(browser, live_server, h, answer):
    a, b, _ = h.seed['people']
    day = local_today() + timedelta(days=1)
    w = h.workspace('Colleagues rota', day.isoformat(), (day + timedelta(days=7)).isoformat())
    w = h.shift(w, start=f'{day}T08:00:00+02:00', end=f'{day}T12:00:00+02:00', people=[a, b])['workspace']
    h.publish(w)
    with live_home(browser, live_server, 'staff', PHONE) as (page, update):
        line = page.locator('#main .home-hero-with')
        expect(line).to_have_text('With Staff 02(test)')
        page.evaluate(WATCH, '#main .home-hero-with')
        held = []
        page.route(SESSIONS, unavailable if answer == 'failed' else lambda route: held.append((route, route_fetch(route))))
        update()
        if answer == 'failed':
            # What was shown stays. The page says it is out of date, or, when the failure came after the wait for slow cards,
            # the line itself does.
            expect(page.locator('#main>.stale-banner, #main .home-hero-with .read-failed')).to_have_count(1)
        else:
            wait_held(page, held)
            page.clock.run_for(5000)  # past the wait for slow cards: the rest of Home has changed around it
            expect(page.locator('#main .home-notice-list')).to_contain_text('First synthetic notice')
            expect(line).to_have_text('With Staff 02(test)')
            route, reply = held.pop()
            route.fulfill(response=reply)
        expect(line).to_contain_text('With Staff 02(test)')
        assert not [f for f in page.evaluate('window.placeFrames') if f['loading'] or f['moved'] is None]


def test_staff_see_the_weeks_ahead_and_what_is_not_published(browser, live_server, h):
    """The desktop's room holds the reader's own weeks: their duties open on the Schedule, and a day no published rota
    covers for them is marked and said, never left looking free. A phone keeps to the next duties."""
    populated(h)
    published, = [p for p in h.get('staff', '/api/publications')['publications'] if p['current']]
    day = local_today()
    with home(browser, live_server, 'staff') as page:
        weeks = page.get_by_role('region', name='Coming up', exact=True)
        expect(weeks.locator('tbody td')).to_have_count(35)  # this week and the four after it
        expect(weeks.locator('td.today')).to_have_count(1)
        expect(weeks.locator('td.today .hw-date')).to_contain_text(re.compile(rf'^Today\s*{day.day}\b'))
        expect(weeks).not_to_contain_text(re.compile('null|undefined|Next after this'))  # no later duty: nothing stands under the weeks
        # Three duties still to come or today; the leave that does not count as time away is not drawn.
        expect(weeks.locator('.hw-item.duty:not(.cont)')).to_have_count(3)
        expect(weeks.locator('.hw-item.away')).to_have_count(0)
        last = weeks.locator('tbody td').last
        shown_until = datetime.fromisoformat(published['ends_on']).date()
        if shown_until < day + timedelta(days=22):  # the last week is past what is published
            expect(last).to_have_class(re.compile(r'\bunknown\b'))
            expect(last).to_contain_text('Not published for you')
            expect(weeks.locator('.view-legend')).to_contain_text('Not published for you')
        for width in (1440, 1100):
            page.set_viewport_size({'width': width, 'height': 1000})
            assert page.evaluate(CUT) == [], width
            hero, card, needs = (page.locator(f'#main {s}').bounding_box() for s in ('.home-hero', '.home-weeks', '.home-needs'))
            if width == 1100:  # one column: the weeks take all of it
                assert card['width'] == hero['width'] and hero['y'] < needs['y'] < card['y'], (hero, card, needs)
                continue
            # The weeks stand right under the next duty, and Needs you beside both: no empty field between them.
            assert 0 < card['y'] - hero['y'] - hero['height'] <= 24 and abs(card['x'] - hero['x']) <= 1, (width, hero, card)
            assert needs['x'] >= hero['x'] + hero['width'] and abs(needs['y'] - hero['y']) <= 1, (width, hero, needs)
        weeks.get_by_role('button', name=re.compile(r'08:00–12:00')).last.click()
        page.get_by_role('menu', name=re.compile('^Actions for ')).get_by_role('menuitem', name='Open in Schedule').click()
        expect(page).to_have_url(re.compile(rf'#schedule/day/{(day + timedelta(days=1)).isoformat()}\?'))
    with home(browser, live_server, 'staff', PHONE) as page:
        expect(page.locator('#main .home-duties, #main .home-hero').first).to_be_visible()
        expect(page.locator('#main .hw')).to_have_count(0)


def test_the_weeks_stay_readable_in_the_room_they_have(browser, live_server, h):
    """By the room the card has, not the window's: seven days while a duty's time fits on one line, else the same duties and
    time away as a list, where a night says both its ends and time away its last day."""
    a, b, _ = h.seed['people']
    day = local_today()
    on = lambda n: day + timedelta(days=n)
    at = lambda n, hour: f'{on(n)}T{hour:02}:00:00+02:00'
    w = h.workspace('Weeks rota', day.isoformat(), on(10).isoformat())
    for start, end, people in ((at(1, 8), at(1, 12), [a, b]), (at(2, 22), at(3, 6), [a]), (at(5, 13), at(5, 17), [a])):
        w = h.shift(w, start=start, end=end, people=people)['workspace']
    h.publish(w)
    h.command('coordinator', 'availability.record', {'person_id': a, 'kind': 'recorded_leave', 'leave_type': 'Annual leave', 'start': at(7, 0), 'end': at(9, 0),
        'private_reason': 'Fictional family visit'})
    # One step: what each duty and time away shows, how many lines its time takes, and the form it all has.
    drawn = """() => {const card = document.querySelector('#main .home-weeks'), lines = n => {const r = document.createRange(); r.selectNodeContents(n); return new Set([...r.getClientRects()].map(x => Math.round(x.top))).size;};
        const seen = n => n.getClientRects().length > 0, words = n => n.innerText.replace(/\\s+/g, ' ').trim();
        const items = [...card.querySelectorAll('.hw-item')].filter(seen);
        return {list: getComputedStyle(card.querySelector('.hw')).display === 'block', card: card.clientWidth, whole: card.offsetWidth === document.querySelector('#main .home-hero').offsetWidth,
            days: [...card.querySelectorAll('.hw-day')].filter(seen).length, hatch: [...card.querySelectorAll('.hw-key')].filter(seen).length, items: items.map(words),
            times: items.flatMap(n => [...n.querySelectorAll('.hw-time, .hw-span')].filter(seen).map(lines)), tallest: Math.max(...items.map(n => n.offsetHeight))};}"""
    with home(browser, live_server, 'staff', {'width': 1024, 'height': 900}) as page:
        expect(page.locator('#main .hw-item.away').first).to_be_visible()

        def look(width):
            page.set_viewport_size({'width': width, 'height': 900})
            found = page.evaluate(drawn)
            assert found['whole'] and found['times'] and set(found['times']) == {1} and found['tallest'] <= 90, (width, found)
            assert found['list'] == (found['card'] < 732), (width, found)  # 700 px of room and the card's own space
            assert page.evaluate(CUT) == [], width
            return found
        closed = [look(width) for width in (900, 1024, 1225)]  # 1225: the first width with Needs you beside the weeks
        assert all(not c['list'] and c['days'] == 35 for c in closed), closed
        # A wide window with little room for the page, as beside an open side panel.
        page.evaluate("document.querySelector('.workspace-shell').style.maxWidth = '360px'")
        opened = look(1024)
        assert opened['list'] and opened['days'] == len(opened['items']) == 4 and not opened['hatch'], opened
        assert [i.split(' ')[0] for i in opened['items'][:3]] == ['08:00–12:00', '22:00–06:00', '13:00–17:00'], opened
        last = on(8)
        assert re.fullmatch(rf'until \w{{3}} {last.day} \w{{3}} Annual', opened['items'][3]), opened
        expect(page.locator('#main .home-weeks')).to_have_accessible_name('Coming up')
        for width in (1100, 1200):
            assert look(width)['list'], width
        # A duty in the list keeps its own menu.
        page.locator('#main .hw-item.duty:not(.cont)').nth(1).click()
        expect(page.get_by_role('menu', name=re.compile('^Actions for '))).to_be_visible()


def test_grey_in_the_four_weeks_means_past_wherever_the_pointer_is(browser, live_server, h):
    """The table style that greys the row under the pointer made a week still to come look past."""
    populated(h)
    grounds = """weeks => [...weeks.querySelectorAll('tbody td')].map(td => {
        const s = getComputedStyle(td); return [td.classList.contains('past'), s.backgroundColor, s.backgroundImage]; })"""
    with home(browser, live_server, 'staff') as page:
        weeks = page.locator('#main .hw')
        expect(weeks.locator('tbody tr')).to_have_count(5)
        page.mouse.move(720, 8)  # the top bar: the left edge would open the sidebar over the calendar
        rest = weeks.evaluate(grounds)
        past = {colour for gone, colour, _ in rest if gone}
        assert len(past) <= 1 and not past & {colour for gone, colour, _ in rest if not gone}, rest
        for week in range(5):
            weeks.locator('tbody tr').nth(week).locator('.hw-date').first.hover()
            assert weeks.locator('tbody tr').nth(week).evaluate("n => n.matches(':hover')")
            assert weeks.evaluate(grounds) == rest, week


def test_the_weeks_fail_and_retry_without_taking_the_next_duty(browser, live_server, h):
    populated(h)
    # Only this card reads 31 days of the calendar here: the next duty is within the first fourteen.
    four = re.compile(r'/api/calendar\?')

    def weeks_only(route):
        q = dict(p.split('=') for p in route.request.url.split('?')[1].split('&'))
        if (datetime.fromisoformat(q['end'][:10]) - datetime.fromisoformat(q['start'][:10])).days == 31:
            return unavailable(route)
        return route.fallback()
    with home(browser, live_server, 'staff', DESKTOP, (four, weeks_only)) as page:
        weeks = page.get_by_role('region', name='Coming up', exact=True)
        expect(weeks).to_contain_text('Couldn’t load coming up.')
        expect(page.locator('#main .home-hero-place strong')).to_be_visible()
        page.unroute(four)
        weeks.get_by_role('button', name='Retry loading coming up', exact=True).click()
        expect(weeks.locator('tbody td')).to_have_count(35)


def test_only_short_rest_is_put_in_words(browser, live_server, h):
    """Enough rest is the gap itself (and said to a screen reader); short rest is marked and worded, on both sizes."""
    me = h.seed['people'][0]
    day = local_today() + timedelta(days=1)
    w = h.workspace('Rest rota', day.isoformat(), (day + timedelta(days=9)).isoformat())
    for start, end in ((13, 21), (31, 35), (127, 131)):  # the second starts ten hours after the first ends; the third days later
        at = [(datetime(day.year, day.month, day.day) + timedelta(hours=n)).isoformat() + '+02:00' for n in (start, end)]
        w = h.shift(w, start=at[0], end=at[1], people=[me])['workspace']
    h.publish(w)
    for size in (DESKTOP, PHONE):
        with home(browser, live_server, 'staff', size) as page:
            coming = page.get_by_role('region', name='Coming up', exact=True)
            if size is DESKTOP:
                duties = coming.locator('.hw-item.duty')
                expect(duties).to_have_count(3)
                for one in (0, 1):  # both duties around the short gap
                    expect(duties.nth(one).locator('.hw-note')).to_have_text('Short rest · 10 h')
                expect(duties.nth(1)).to_have_accessible_name(re.compile('Short rest · 10 h before · 92 h after · 2 days in a row'))
                expect(duties.nth(2).locator('.hw-note')).to_have_count(0)
                expect(duties.nth(2)).to_have_accessible_name(re.compile(r'\d+ h rest before'))
            else:
                rows = coming.locator('.home-duty-list li')
                expect(rows).to_have_count(2)
                expect(page.locator('#main .home-hero .turnaround-meta.tight')).to_have_text('Short rest · 10 h after · 2 days in a row')
                expect(rows.nth(0).locator('.turnaround-meta.tight')).to_have_text('Short rest · 10 h before · 92 h after · 2 days in a row')
                expect(rows.nth(1).locator('.turnaround-meta')).to_have_count(0)
                expect(rows.nth(1).locator('.sr-only')).to_contain_text(re.compile(r'\d+ h rest before'))
            assert page.evaluate(CUT) == []


@pytest.mark.parametrize('size', [DESKTOP, PHONE], ids=['desktop', 'phone'])
def test_short_rest_before_the_next_duty_stands_on_its_card(browser, live_server, h, size):
    """The duty before it is over, so no list shows the gap: 12.5 h, short where the department's minimum is 11 h."""
    me, day = h.seed['people'][0], local_today()
    h.policy({'kind': 'min_rest', 'hours': 11})
    at = lambda hours: (datetime(day.year, day.month, day.day) + timedelta(hours=hours)).isoformat() + '+02:00'
    w = h.workspace('Rest rota', (day - timedelta(days=1)).isoformat(), (day + timedelta(days=6)).isoformat())
    for start, end in ((-7, -.5), (12, 16)):
        w = h.shift(w, start=at(start), end=at(end), people=[me])['workspace']
    h.publish(w)
    with home(browser, live_server, 'staff', size) as page:
        expect(page.locator('#main .home-hero .turnaround-meta.tight')).to_have_text('Short rest · 12.5 h before · 2 days in a row')
        if size is DESKTOP:
            expect(page.locator('#main td.today .hw-item.duty .hw-note')).to_have_text('Short rest · 12.5 h')
        assert page.evaluate(CUT) == []


def test_a_gap_that_is_over_is_no_open_place(browser, live_server, h):
    """Last night's gap keeps its mark on the strip, never behind Show all, and nothing beside the clinic calls it open."""
    populated(h)
    day = local_today()
    night = {'start': f'{day - timedelta(days=1)}T22:00:00+02:00', 'end': f'{day}T06:00:00+02:00'}

    def many(body):
        first = next(s for s in body['shifts'] if len(s['participants']) == 2)
        body['shifts'], body['services'] = [], {f'c{n:02}': {'id': f'c{n:02}', 'name': f'Clinic {n:02}'} for n in range(1, 15)}
        for n in range(1, 15):
            over = night if n == 14 else {}
            body['shifts'].append({**first, **over, 'id': f's{n}', 'service_ids': [f'c{n:02}'], 'participants': [{**p, **over} for p in first['participants']],
                                   'staffing': {'on_duty': 2, 'places_open': 1 if over else 0}})
        body['coverage'] = [{'shift_id': s['id'], 'status': 'covered', 'required': 1, 'scheduled': 1} for s in body['shifts']]
    with home(browser, live_server, 'coordinator', DESKTOP, changed(many)) as page:
        today = page.locator('#main .home-today')
        expect(today.locator('.home-today-now')).to_have_text('No open places')
        expect(today.locator('.rp.open')).to_have_count(0)
        row = today.locator('.home-strip-row[data-row="Clinic 14"]')
        expect(row.locator('.home-strip-now')).to_have_text('Finished 06:00')
        expect(row.get_by_role('button', name=re.compile('1 not filled'))).to_be_visible()
        expect(today.locator('.view-legend')).to_contain_text('Was not filled')
        expect(today.locator('.view-legend')).not_to_contain_text('Open place')
        assert page.evaluate(CUT) == []


def test_a_duty_far_ahead_is_never_denied_by_the_weeks(browser, live_server, h):
    """The next duty's card looks 107 days ahead; the weeks under it name the duty after that one, and never say no rota."""
    me, start = h.seed['people'][0], local_today() + timedelta(days=68)
    w = h.workspace('Far rota', start.isoformat(), (start + timedelta(days=14)).isoformat())
    for days in (2, 7):
        day = start + timedelta(days=days)
        w = h.shift(w, start=f'{day}T08:00:00+02:00', end=f'{day}T12:00:00+02:00', people=[me])['workspace']
    h.publish(w)
    after = start + timedelta(days=7)
    with home(browser, live_server, 'staff') as page:
        expect(page.locator('#main .home-hero')).to_contain_text('in 70 days')
        weeks = page.get_by_role('region', name='Coming up', exact=True)
        expect(weeks.locator('.hw-later')).to_contain_text(re.compile(rf'^Next after this: \w{{3}} {after.day} \w{{3}}'))
        expect(weeks).not_to_contain_text('No published rota')


@pytest.mark.parametrize('size, first', [(DESKTOP, 'sessions'), (PHONE, 'sessions'), (PHONE, 'nothing')], ids=['desktop', 'phone', 'phone-empty-day'])
def test_a_new_day_is_read_before_anything_is_said_about_now(browser, live_server, h, size, first):
    """Home left open over midnight, its tab asleep: yesterday's answer goes at once, and the new day speaks only when read."""
    populated(h)
    tomorrow, held, kept = local_today() + timedelta(days=1), [], []

    def day(route):
        if f'start={tomorrow}' in route.request.url:
            held.append(route)
            return
        response = route_fetch(route)
        body = response.json()
        kept[:] = [json.loads(json.dumps(body))]
        if first == 'nothing':
            body['shifts'] = []
        route.fulfill(response=response, body=json.dumps(body))
    with home(browser, live_server, 'coordinator', size, (SESSIONS, day)) as page:
        today = page.get_by_role('region', name='Today', exact=True)
        expect(today).to_contain_text('No published sessions today.' if first == 'nothing' else 'clinic')
        reads_settled(page)
        pause_clock(page)
        page.clock.set_system_time(datetime.fromisoformat(f'{tomorrow}T00:20:00+02:00'))  # no timer has run: the tab slept
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        wait_held(page, held)
        expect(today.locator('.home-today-view')).to_have_count(0)
        expect(today).not_to_contain_text(re.compile('on duty now|No published sessions|Finished'))
        body = kept[0]
        shift = next(s for s in body['shifts'] if len(s['participants']) == 2)
        now = {'start': f'{tomorrow}T00:00:00+02:00', 'end': f'{tomorrow}T08:00:00+02:00'}
        body['shifts'] = [{**shift, **now, 'participants': [{**p, **now} for p in shift['participants']]}]
        held[0].fulfill(json=body)
        page.clock.run_for(2_000)
        if size is PHONE:
            expect(today.locator('.home-today-now')).to_contain_text('2 people on duty now')
        else:
            expect(today.locator('.home-strip-now .rp.person')).to_have_count(2)


def test_who_you_are_with_says_when_it_may_not_be_read(browser, live_server, h):
    populated(h)
    refused = json.dumps({'error': {'code': 'FORBIDDEN', 'message': 'Not permitted'}})
    with home(browser, live_server, 'staff', PHONE, (SESSIONS, lambda route: route.fulfill(status=403, content_type='application/json', body=refused))) as page:
        line = page.locator('#main .home-hero-with')
        expect(line).to_have_text('Who you’re with: not available for your role.')
        expect(line.get_by_role('button')).to_have_count(0)


def left_open_overnight(h):
    """Staff 01 works tomorrow at 08:00; Staff 03 is away today and tomorrow, Staff 02 tomorrow only. Returns today and tomorrow."""
    populated(h)
    day = local_today()
    h.command('coordinator', 'availability.record', {'person_id': h.seed['people'][1], 'kind': 'recorded_leave', 'leave_type': 'Annual leave',
        'start': f'{day + timedelta(days=1)}T00:00:00+02:00', 'end': f'{day + timedelta(days=2)}T00:00:00+02:00', 'private_reason': 'Synthetic'})
    return day, day + timedelta(days=1)


def until(page, check):
    """Move the paused clock on until the page says it, never more than the time a waiting read may take."""
    for _ in range(40):
        page.clock.run_for(250)
        reads_settled_in_press(page)  # its frames come from the paused clock
        if check():
            return
    raise AssertionError(page.locator('#main').inner_text())


def test_a_phones_duty_keeps_its_actions_beside_the_time_and_its_clinic_across_the_row(browser, live_server, h):
    """A long clinic wraps beside the ⋯, which stays 44 px and on the row's first line, also beside a tag; no row's ⋯ reaches the next."""
    populated(h)

    def long_clinic(route):
        response = route_fetch(route)
        body = response.json()
        for event in body['events']:
            for service in event.get('services') or []:
                service['name'] = LONG_CLINIC
        route.fulfill(response=response, body=json.dumps(body))
    drawn = """rows => rows.map(li => {const at = s => {const r = li.querySelector(s).getBoundingClientRect(); return {x: r.left, y: r.top, right: r.right, bottom: r.bottom, w: r.width, h: r.height};};
        return {day: at('.home-day'), time: at('.mono'), clinic: at('.home-clinic'), more: at('.home-duty-more'), tag: !!li.querySelector('.wk-tag')};})"""
    middle = lambda r: r['y'] + r['h'] / 2
    with home(browser, live_server, 'staff', PHONE, ('**/api/calendar?**', long_clinic)) as page:
        rows = page.locator('#main .home-duties .home-duty-list li')
        expect(rows).to_have_count(2)
        expect(rows.first.locator('.home-clinic')).to_contain_text(LONG_CLINIC)
        for width in (390, 360):
            page.set_viewport_size({**PHONE, 'width': width})
            found = rows.evaluate_all(drawn)
            assert any(r['tag'] for r in found), found
            for r in found:
                assert r['more']['w'] >= 44 and r['more']['h'] >= 44, (width, r)
                assert abs(middle(r['more']) - middle(r['day'])) <= 3 and r['more']['x'] >= r['time']['right'], (width, r)
                # The clinic across the row under the time, on two lines at most.
                assert r['clinic']['y'] >= r['time']['bottom'] and r['clinic']['x'] <= r['day']['x'] + 1 and r['clinic']['right'] >= r['more']['right'] - 1, (width, r)
                assert r['clinic']['h'] < 3 * r['time']['h'], (width, r)
                assert r['clinic']['y'] >= r['more']['bottom'] - .5, (width, r)  # the whole ⋯ can be pressed
            assert all(a['more']['bottom'] <= b['more']['y'] for a, b in zip(found, found[1:])), (width, found)
            assert page.evaluate(CUT) == [], width
        # My requests: its count and All stay on the heading's line.
        page.set_viewport_size(PHONE)
        head = page.locator('#main .home-requests .home-head')
        parts = [head.get_by_role('heading'), head.get_by_text('1 waiting', exact=True), head.get_by_role('button', name=re.compile('^All'))]
        # All at one moment: the page above may still settle after the resize.
        at = page.evaluate('nodes => nodes.map(n => {const r = n.getBoundingClientRect(); return r.y + r.height / 2;})',
                           [part.element_handle() for part in parts])
        assert max(at) - min(at) <= 4, at


@pytest.mark.parametrize('role, size, wake', [('staff', DESKTOP, 'visibilitychange'), ('staff', PHONE, 'timer'),
                                              ('coordinator', DESKTOP, 'timer'), ('coordinator', PHONE, 'focus')],
                         ids=['staff-desktop', 'staff-phone', 'coordinator-desktop', 'coordinator-phone'])
def test_home_left_open_over_midnight_is_all_of_the_new_day(browser, live_server, h, role, size, wake):
    """Opened at 23:50, looked at again at 06:30: no card still speaks of yesterday as today, whoever reads it."""
    today, tomorrow = left_open_overnight(h)
    context, page = sign_in(browser, live_server, role, size, route='inbox', phone_notice=True)
    try:
        pause_clock(page)
        page.clock.set_system_time(datetime.fromisoformat(f'{today}T23:50:00+02:00'))
        page.evaluate("location.hash = 'home'")
        main = page.locator('#main')
        marked = main.locator('.hw td.today .hw-date span')
        if role == 'staff':
            until(page, lambda: 'Next duty · tomorrow' in main.inner_text() and (size is PHONE or marked.count() == 1))
            assert size is PHONE or marked.inner_text().split()[0] == str(today.day)
        else:
            until(page, lambda: main.locator('.home-away-list li').count() == 1 and main.locator('.home-today-view').count() == 1)
        page.clock.set_system_time(datetime.fromisoformat(f'{tomorrow}T06:30:00+02:00'))  # no timer has run: the device slept
        if wake == 'timer':
            page.clock.run_for(10_000)
        else:
            page.evaluate("name => (name === 'focus' ? window : document).dispatchEvent(new Event(name))", wake)
        if role == 'staff':
            until(page, lambda: 'Next duty · today' in main.inner_text())
            expect(main).not_to_contain_text('Next duty · tomorrow')
            if size is DESKTOP:
                expect(marked).to_have_text(re.compile(rf'^{tomorrow.day}\b'))
        else:
            until(page, lambda: main.locator('.home-away-list li').count() == 2)
            expect(main.locator('.home-away-list')).to_contain_text('Staff 02(test)')
            until(page, lambda: 'Continuity clinic' in main.locator('.home-today').inner_text())  # tomorrow's one duty
            expect(main.locator('.home-today')).not_to_contain_text('Review clinic')
        assert main.locator('[data-home]').count() <= 1 and page.locator('.stale-banner').count() == 0
        # Once: with the day drawn, the clocks ask for nothing more of it (the first two make up for the sleep).
        for _ in range(2):
            page.clock.run_for(10_000)
            reads_settled_in_press(page)
        asked = []
        page.on('request', lambda r: asked.append(r.url) if re.search(r'/api/(home|calendar|schedule/sessions)\b', r.url) else None)
        for _ in range(4):
            page.clock.run_for(10_000)
            reads_settled_in_press(page)
        assert asked == []
    finally:
        context.close()


def test_the_new_day_waits_for_an_open_menu_and_comes_right_after(browser, live_server, h):
    today, tomorrow = left_open_overnight(h)
    with home(browser, live_server, 'staff') as page:
        marked = page.locator('#main .hw td.today .hw-date span')
        expect(marked).to_have_text(re.compile(rf'^{today.day}\b'))
        reads_settled(page)
        pause_clock(page)
        page.locator('#main .hw-item.duty').last.click()
        menu = page.get_by_role('menu', name=re.compile('^Actions for '))
        page.clock.run_for(500)
        expect(menu).to_be_visible()
        page.clock.set_system_time(datetime.fromisoformat(f'{tomorrow}T06:30:00+02:00'))
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.clock.run_for(3_000)
        expect(menu).to_be_visible()
        expect(marked).to_have_text(re.compile(rf'^{today.day}\b'))
        page.keyboard.press('Escape')
        until(page, lambda: re.match(rf'{tomorrow.day}\b', marked.inner_text()) is not None)
        expect(page.locator('#main .home-hero')).to_contain_text('Next duty · today')
