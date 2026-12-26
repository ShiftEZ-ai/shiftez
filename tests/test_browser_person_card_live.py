"""An open person card on Home and on the Schedule follows changes made elsewhere and the turn of the department's day,
without losing the reader's place; another account never finds it. Synthetic names only."""
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from playwright.sync_api import expect

from packages.domain.time import now as clock_now
from .test_browser import browser, live_server, navigate, reconnect, sign_in, wait_until  # noqa: F401
from .test_browser_person_card import PAGER, TRAINEE, fixture
from .test_browser_session import end_sessions, identify_again

pytestmark = pytest.mark.browser


# Where the page and each of its cards stand.
PLACES = """() => [...document.querySelectorAll('#main, #main .panel')].map(n => {const r = n.getBoundingClientRect(); return [n.className, r.x, r.y, r.width, r.height];})"""


def today(h):
    zone = ZoneInfo(h.get('staff', '/api/me')['organisation']['timezone'])
    return clock_now().astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)


def new_rank(h, person):
    rank = h.configure('categories', {'name': 'Synthetic new rank', 'starts_on': '2020-01-01'})['record']['id']
    h.command('coordinator', 'membership.create', {'person_id': person, 'starts_on': '2020-01-01', 'category_id': rank})


def later_rota(h, person):
    """A draft some days ahead with the person on duty, beside the published rota of today."""
    supervisor, day = h.seed['people'][0], today(h) + timedelta(days=9)
    w = h.workspace('Synthetic later rota', day.date().isoformat(), (day.date() + timedelta(days=3)).isoformat())
    a, b = (day + timedelta(hours=8)).isoformat(), (day + timedelta(hours=12)).isoformat()
    typ = next(t['id'] for t in h.get('admin', '/api/catalogues')['assignment_types'] if t['name'] == 'Fictional card clinic')
    return h.shift(w, a, b, typ=typ, people=[{'person_id': supervisor, 'start': a, 'end': b, 'participation': 'supervisor'},
        {'person_id': person, 'start': a, 'end': b, 'participation': 'trainee', 'supervisor_person_id': supervisor}])['workspace']


def away(h, person, first, days=1):
    start = today(h) + timedelta(days=first)
    h.command('coordinator', 'availability.record', {'person_id': person, 'kind': 'recorded_leave', 'private_reason': 'Synthetic leave',
                                                     'start': start.isoformat(), 'end': (start + timedelta(days=days)).isoformat()})


def reads(page):
    asked = []
    page.on('request', lambda r: asked.append(r.url) if '/card?' in r.url else None)
    return asked


@pytest.mark.parametrize('screen', ['home', 'schedule'])
def test_a_colleagues_open_card_shows_a_new_rank_and_duty_and_the_new_day(browser, live_server, h, screen):
    trainee = fixture(h)
    context, page = sign_in(browser, live_server, 'staff')
    asked = reads(page)
    try:
        if screen == 'home':
            page.locator('.home-hero .team-box').get_by_role('button', name=TRAINEE, exact=True).click()
        else:
            navigate(page, f'schedule/week/{today(h).date()}')
            page.locator('#schedule-view .pchip[data-shift]').first.click()
            page.locator('.wk-people').get_by_role('button', name=TRAINEE, exact=True).click()
        # On Home it stands at the name, on the Schedule in the panel beside the page.
        card = page.get_by_role('dialog' if screen == 'home' else 'region', name=TRAINEE, exact=True).locator('.pc')
        expect(card.locator('.pc-duty')).to_contain_text('Fictional card clinic')
        expect(card).not_to_contain_text('Synthetic new rank')
        new_rank(h, trainee)
        h.publish(later_rota(h, trainee))
        reconnect(page)
        expect(card.locator('.pc-who')).to_contain_text('Synthetic new rank')
        expect(card.get_by_role('heading', name='Next', exact=True)).to_be_visible()
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', screen)  # still over its own page
        # The department's day turns with the card open: it asks for the new day by itself.
        before = len(asked)
        page.clock.set_system_time((today(h) + timedelta(days=1, minutes=1)).isoformat())
        page.clock.fast_forward(20_000)
        wait_until(page, lambda: len(asked) > before, 'the new day was not asked for')
    finally:
        context.close()


def test_a_planners_open_card_on_the_schedule_keeps_the_place_while_it_follows(browser, live_server, h):
    trainee = fixture(h)
    for n in range(4):
        away(h, trainee, 20 + 3 * n)
    draft = later_rota(h, trainee)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 520})
    try:
        # A draft's names have the menu with View person, which opens the page over the Schedule.
        navigate(page, f"schedule/week/{draft['starts_on']}?edit={draft['id']}")
        page.locator('#schedule-view .pchip', has_text=TRAINEE).first.click(button='right')
        page.get_by_role('menuitem', name='View person', exact=True).click()
        panel = page.get_by_role('region', name=TRAINEE, exact=True)
        card = panel.locator('.pc')
        leave = card.locator('.pc-group').filter(has=page.get_by_role('heading', name='Leave', exact=True))
        expect(leave.locator('.pc-line')).to_have_count(3)
        leave.locator('.pill-more').click()
        expect(leave.locator('.pc-line')).to_have_count(4)
        held = card.get_by_role('button', name='Open in Schedule', exact=True)
        held.focus()
        body = panel.locator('.dock-body')
        place = body.evaluate('n => n.scrollTop')
        assert place > 0
        # A tag, a rank and a leave from elsewhere.
        row = next(p for p in h.get('admin', '/api/catalogues')['people'] if p['id'] == trainee)
        h.command('admin', 'catalogue.update', {'catalogue': 'people', 'value': {'display_name': TRAINEE, 'tags': ['Synthetic new tag']},
                                                'reason': 'Synthetic tag'}, trainee, row['revision'])
        new_rank(h, trainee)
        away(h, trainee, 40)
        reconnect(page)
        expect(card.locator('.pc-who')).to_contain_text('Synthetic new tag')
        expect(card.locator('.pc-who')).to_contain_text('Synthetic new rank')
        expect(leave.locator('.pc-line')).to_have_count(5)  # the list the reader opened stays open
        expect(held).to_be_focused()
        # What stands above grew by its new lines; the place is kept, not thrown to the top.
        assert body.evaluate('n => n.scrollTop') >= place
        # The records under the card say the same as the card.
        expect(panel.locator('.ph-section').filter(has=page.get_by_role('heading', name='Rank', exact=True))).to_contain_text('Synthetic new rank')
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule')
        # The control in use disappears with a change: the focus goes to the open tab, never to the page behind.
        pager = next(t for t in h.get('admin', '/api/contact-types')['contact_types'] if t['legacy_field'] == 'pager')
        gone = card.get_by_role('button', name=f"Copy {pager['name']} {PAGER}", exact=True)
        gone.focus()
        kept = next(c for c in h.get('admin', f'/api/people/{trainee}/card')['contacts'] if c['contact_type_id'] == pager['id'])
        h.command('admin', 'person.contact.set', {'person_id': trainee, 'contact_type_id': pager['id'], 'value': '', 'reason': 'Synthetic removal'},
                  kept['id'], kept['revision'])
        reconnect(page)
        expect(gone).to_have_count(0)
        expect(panel.get_by_role('tab', name='Overview', exact=True)).to_be_focused()
    finally:
        context.close()


def test_on_people_the_keyboard_keeps_its_place_in_the_open_card(browser, live_server, h):
    trainee = fixture(h)
    context, page = sign_in(browser, live_server, 'coordinator', route=f'people?open={trainee}')
    try:
        card = page.get_by_role('region', name=TRAINEE, exact=True).locator('.pc')
        held = card.get_by_role('button', name='Open in Schedule', exact=True)
        held.focus()
        new_rank(h, trainee)
        reconnect(page)
        expect(card.locator('.pc-who')).to_contain_text('Synthetic new rank')
        expect(page.locator('#main .dt-body [data-row]', has_text=TRAINEE)).to_contain_text('Synthetic new rank')  # the list is redrawn too
        expect(held).to_be_focused()
    finally:
        context.close()


def test_a_colleague_on_home_stands_at_the_name_and_leaves_the_page_as_it_is(browser, live_server, h):
    """Staff have a few lines about a colleague: all of them at once, in a small card; a phone keeps the full-width one."""
    trainee = fixture(h)
    context, page = sign_in(browser, live_server, 'staff', {'width': 1024, 'height': 900})
    try:
        # The people of the directory are known by now: a name on Home still leaves Home alone.
        navigate(page, 'people')
        expect(page.locator('#main')).to_contain_text(TRAINEE)
        navigate(page, 'home')
        name = page.locator('.home-hero .team-box').get_by_role('button', name=TRAINEE, exact=True)
        # Home fills after it opens: it is measured once its weeks are drawn and nothing has moved for a while.
        expect(name).to_be_visible()
        expect(page.locator('#main .home-weeks .hw-day')).to_have_count(35)
        page.wait_for_function(f"() => {{const now = JSON.stringify(({PLACES})()), t = performance.now(); if (now !== window.placesSeen) {{window.placesSeen = now; window.placesSince = t;}} return t - window.placesSince > 700;}}")
        before = page.evaluate(PLACES)
        assert len(before) > 3, before
        name.click()
        card = page.get_by_role('dialog', name=TRAINEE, exact=True)
        expect(card.locator('.pc-duty')).to_contain_text('Fictional card clinic')
        shown = h.get('staff', f'/api/people/{trainee}/card?partial=true')
        assert shown['contacts'] and shown['person']['categorys']
        for value in [c['value'] for c in shown['contacts']] + [r['name'] for r in shown['person']['categorys']]:
            expect(card).to_contain_text(value)
        expect(page.locator('.dock-panel')).to_have_count(0)
        assert page.evaluate(PLACES) == before
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'home')
        box, at = card.bounding_box(), name.bounding_box()
        assert box['width'] <= 360 and box['x'] >= 0 and box['x'] + box['width'] <= 1024 and box['y'] + box['height'] <= 900
        assert box['y'] >= at['y'] + at['height'] or box['y'] + box['height'] <= at['y']  # never over the name
        assert card.evaluate('n => n.scrollWidth <= n.clientWidth')
        page.keyboard.press('Escape')
        expect(card).to_have_count(0)
        expect(name).to_be_focused()
        page.set_viewport_size({'width': 390, 'height': 844})
        page.locator('.home-hero .team-box').get_by_role('button', name=TRAINEE, exact=True).click()
        expect(page.locator('.dock-panel.person-panel .pc-duty')).to_contain_text('Fictional card clinic')
    finally:
        context.close()


def test_another_account_that_signs_in_over_the_page_never_finds_the_open_card(browser, live_server, h):
    fixture(h)
    context, page = sign_in(browser, live_server, 'staff')
    try:
        page.locator('.home-hero .team-box').get_by_role('button', name=TRAINEE, exact=True).click()
        expect(page.get_by_role('dialog', name=TRAINEE, exact=True).locator('.pc-duty')).to_be_visible()
        end_sessions(h, page)
        reconnect(page)
        shade = page.locator('dialog.login-resume')
        name, another = shade.get_by_label('Username or email', exact=True), shade.get_by_role('button', name='Use another account', exact=True)
        expect(name.or_(another).first).to_be_visible()  # the page is covered before the form is there
        if not name.is_visible():
            another.click()
        identify_again(shade, 'auditor' if 'auditor' in h.seed['identities'] else 'approver')[1].click()
        expect(shade).to_have_count(0, timeout=20000)
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'home', timeout=20000)
        expect(page.locator('.dock-panel, .popover')).to_have_count(0)
        expect(page.locator('.pc')).to_have_count(0)
    finally:
        context.close()
