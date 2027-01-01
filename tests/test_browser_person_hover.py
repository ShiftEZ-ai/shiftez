"""Every person's name shows their main facts on hover and keyboard focus (person_summary.ts); a tap opens the card and
shows no hover. Synthetic names only."""
import os
import re

import pytest
from playwright.sync_api import Error, expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_person_card import TRAINEE, fixture

pytestmark = pytest.mark.browser
TAGS = ['Synthetic evenings', 'Synthetic first aid']


def facts(h):
    trainee = fixture(h)
    row = next(p for p in h.get('admin', '/api/catalogues')['people'] if p['id'] == trainee)
    h.command('admin', 'catalogue.update', {'catalogue': 'people', 'value': {'display_name': TRAINEE, 'tags': TAGS}, 'reason': 'Synthetic tags'}, trainee, row['revision'])
    return trainee


def reads_whole(page, name, full):
    """Pointing at a name says it in full, however much of it its column shows."""
    name.hover()
    expect(page.locator('.hovercard.who-card .who-name')).to_have_text(full)
    page.mouse.move(page.viewport_size['width'] - 1, 1)  # not over the sidebar: folded, it opens over the names
    expect(page.locator('.hovercard')).to_have_count(0)


def test_a_name_shows_the_main_facts_once_rested_on_and_escape_closes_them(browser, live_server, h):
    trainee = facts(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    asked = []
    page.on('request', lambda r: asked.append(r.url) if '/card?' in r.url else None)
    try:
        navigate(page, 'people')
        page.get_by_label('Search people', exact=True).fill(TRAINEE)
        name = page.locator('#main .person-cell strong span').filter(has_text=TRAINEE).first
        name.hover()
        card = page.locator('.hovercard.who-card')
        # Rank and tags from the lists at once; today's duty when the one read lands.
        expect(card).to_contain_text(TRAINEE)
        for tag in TAGS:
            expect(card).to_contain_text(tag)
        expect(card.locator('.who-lines')).to_contain_text('Fictional card clinic')
        assert len(asked) == 1 and trainee in asked[0], asked
        page.keyboard.press('Escape')
        expect(card).to_have_count(0)
        # The keyboard reaches the same card on the row's own button; the answer is kept, so nothing is asked again.
        page.mouse.move(2, 2)
        opener = page.get_by_role('button', name='Open ' + TRAINEE, exact=True)
        opener.focus()
        page.keyboard.press('Tab')
        page.keyboard.press('Shift+Tab')
        expect(opener).to_be_focused()
        expect(card.locator('.who-lines')).to_contain_text('Fictional card clinic')
        assert card.get_attribute('id') in opener.get_attribute('aria-describedby').split()
        page.keyboard.press('Escape')
        expect(card).to_have_count(0)
        expect(opener).to_be_focused()
        assert len(asked) == 1, asked
    finally:
        context.close()


def test_pointing_at_a_name_and_opening_it_share_one_answer_until_the_person_changes(browser, live_server, h):
    facts(h)
    context, page = sign_in(browser, live_server, 'admin')
    asked = []
    page.on('request', lambda r: asked.append(r.url) if '/card?' in r.url else None)
    try:
        navigate(page, 'people')
        page.get_by_label('Search people', exact=True).fill(TRAINEE)
        name = page.locator('#main .person-cell strong span').filter(has_text=TRAINEE).first
        name.hover()
        expect(page.locator('.hovercard.who-card .who-lines')).to_contain_text('Fictional card clinic')
        name.click()
        panel = page.get_by_role('region', name=TRAINEE, exact=True)
        expect(panel.locator('.pc-duty')).to_contain_text('Fictional card clinic')
        assert len(asked) == 1, asked
        # A changed contact: the open card asks again and says the new number.
        pager = next(t['name'] for t in h.get('admin', '/api/contact-types')['contact_types'] if t['legacy_field'] == 'pager')
        panel.get_by_role('button', name='Edit ' + pager, exact=True).click()
        form = page.get_by_role('dialog', name='Edit ' + pager)
        form.get_by_label(pager, exact=True).fill('4418')
        form.get_by_role('button', name='Save', exact=True).click()
        expect(panel.get_by_role('list', name='Contact')).to_contain_text('4418')
        assert len(asked) > 1, asked
    finally:
        context.close()


def test_staff_see_a_colleagues_card_facts_on_hover(browser, live_server, h):
    facts(h)
    context, page = sign_in(browser, live_server, 'staff')
    try:
        navigate(page, 'people')
        page.get_by_label('Search people', exact=True).fill(TRAINEE)
        page.locator('#main .person-cell strong span').filter(has_text=TRAINEE).first.hover()
        card = page.locator('.hovercard.who-card')
        expect(card.locator('.role-chip')).to_have_count(1)
        expect(card.locator('.who-lines')).to_contain_text('Fictional card clinic')
        expect(card).not_to_contain_text(re.compile('|'.join(TAGS)))
    finally:
        context.close()


# Every chip of a card: its words, whether some of them are cut off, and whether it stays inside the card.
CHIPS = """card => {const c=getComputedStyle(card),room=card.getBoundingClientRect().right-parseFloat(c.paddingRight)-parseFloat(c.borderRightWidth)+.5;
  return [...card.querySelectorAll('.who-chips .chip-text')].map(n=>({text:n.textContent,cut:n.scrollHeight>n.clientHeight+1||n.scrollWidth>n.clientWidth+1,
    inside:n.parentElement.getBoundingClientRect().right<=room}));}"""


def test_a_very_long_rank_or_tag_wraps_whole_inside_the_card(browser, live_server, h):
    """On hover and on the opened card: nothing is cut off and nothing is wider than the card."""
    from apps.api import models as m
    from apps.api.db import transaction
    trainee = facts(h)
    rank = 'Senior synthetic practitioners of the extended family medicine track, year four and later, evenings and weekends'
    tag = 'Synthetic continuity of care and chronic disease management clinic, adult, with extended hours on weekdays'
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Category, h.seed['trainee_category']).name = rank
        db.get(m.Person, trainee).tags = [tag, *TAGS]
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    shots, faults = os.getenv('CARD_SHOTS'), []

    def look(place, card):
        expect(card).to_contain_text(tag)
        chips = {c['text']: c for c in card.evaluate(CHIPS)}
        if not {rank, tag} <= chips.keys() or any(c['cut'] or not c['inside'] for c in chips.values()):
            faults.append((place, chips))
        for scheme in ('light', 'dark') if shots else ():
            page.emulate_media(color_scheme=scheme)
            card.screenshot(path=os.path.join(shots, f'{place}-{scheme}.png'))
    try:
        for width in (1440, 1024, 390, 320):
            page.set_viewport_size({'width': width, 'height': 900})
            navigate(page, 'people')
            page.get_by_label('Search people', exact=True).fill(TRAINEE)
            name = page.locator('#main strong').filter(has_text=TRAINEE).first
            if width > 390:
                name.locator('span').first.hover()
                look(f'hover-{width}', page.locator('.hovercard.who-card'))
                page.mouse.move(1, 1)
                expect(page.locator('.hovercard')).to_have_count(0)
            name.click()
            look(f'opened-{width}', page.get_by_role('region', name=TRAINEE, exact=True).locator('.pc'))
            page.mouse.move(1, 1)  # where it was pressed, the pointer shows no card until it has moved
            page.keyboard.press('Escape')
        assert not faults, faults
    finally:
        context.close()


def test_a_tap_opens_the_card_and_shows_no_hover(browser, live_server, h):
    facts(h)
    context, page = sign_in(browser, live_server, 'staff', {'width': 390, 'height': 844}, has_touch=True)
    try:
        page.locator('.home-hero .team-box').get_by_role('button', name=TRAINEE, exact=True).tap()
        expect(page.get_by_role('region', name=TRAINEE, exact=True)).to_be_visible()
        expect(page.locator('.hovercard')).to_have_count(0)
    finally:
        context.close()


def test_every_name_of_the_new_schedule_shows_who_the_person_is(browser, live_server, h):
    """The new look (`?look=new`): a name on a duty has the duty's card with the person's facts first, a person's own row
    has the person card, in the Week, the Month, People by rank and a grid with people as rows. The person's rank changes
    the day before the duty: the duty's card has the rank of its day and says the day, in today's look too (#4954)."""
    from datetime import date
    from apps.api import models as m
    from apps.api.db import transaction
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_new_schedule_people import tab
    from .test_browser_schedule import _october_with_overlap
    from .test_browser_workbench_schedule import CHANGE
    _, d, other = _october_with_overlap(h)
    alex = h.seed['people'][0]
    with transaction(h.app.state.engine, write=True) as db:
        who = db.get(m.Person, alex)
        who.tags = TAGS
        name = who.display_name
        rank = m.Category(department_id=h.seed['department_id'], name='Synthetic next rank', starts_on=date(2020, 1, 1))
        db.add(rank)
        db.flush()
        for held in db.query(m.Membership).filter(m.Membership.person_id == alex):
            held.ends_on = date(2026, 10, 13)
        db.flush()
        db.add(m.Membership(department_id=h.seed['department_id'], person_id=alex, category_id=rank.id, starts_on=date(2026, 10, 13)))
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    card = page.locator('.hovercard')

    def facts_of(shown, facts):
        return shown.locator(facts) if facts else page.locator('.hovercard.who-card')

    def says(node, facts):
        node.scroll_into_view_if_needed()
        node.hover()
        expect(card).to_have_count(1)
        expect(card).to_contain_text(name)
        for tag in TAGS:
            expect(facts_of(card, facts)).to_contain_text(tag)
        expect(facts_of(card, facts).locator('.role-chip')).to_have_count(1)
        expect(card.locator('.pc-since')).to_have_text(['on 14 Oct'] if facts else [])
        assert ('Synthetic next rank' in card.inner_text()) == bool(facts)
    faults = {}

    def look(place, node, facts, opened):
        """One place; the others are looked at whatever it says."""
        try:
            opened()
            says(node, facts)
            page.mouse.move(720, 1)  # not over the collapsed sidebar, which opens over the grid
            expect(card).to_have_count(0)
        except (AssertionError, Error) as fault:
            faults[place] = str(fault)[-900:]
            page.mouse.move(720, 1)

    def rows(**view):
        page.evaluate(CHANGE, {'columns': 'weekday', 'group': 'none', 'then': 'none', **view})
    draft, view, matrix = f"?edit={d['id']}", page.locator('#schedule-view'), page.locator('#schedule-view .mx-grid')
    try:
        # The draft's own duty: a grey name of the published rota beside it has no card.
        look('Week', view.locator(f'button.pchip[data-assignment][data-person="{alex}"]').first, '.hc-who',
             lambda: show_new(page, f'schedule/week/2026-10-14{draft}&look=new'))
        look("the Week in today's look", view.locator(f'button.pchip[data-assignment][data-person="{alex}"]').first, '.hc-who',
             lambda: navigate(page, f'schedule/week/2026-10-14{draft}'))
        show_new(page, f'schedule/week/2026-10-14{draft}&look=new')
        look('People by rank', view.locator(f'[data-row-person="{alex}"] .pg-name strong').first, None, lambda: tab(page, 'People by rank'))
        look('Month', page.locator(f'.wl-day:not(.wl-out) .wl-line[data-assignment][data-person="{alex}"]:not(.wl-ctx)').first, '.hc-who',
             lambda: show_new(page, f'schedule/month/2026-10-14{draft}&look=new'))
        show_new(page, f'schedule/week/2026-10-14{draft}&look=new')
        look('a person as a row', matrix.locator('.wk-rowhead .clamp-2').filter(has_text=name).first, None, lambda: rows(rows='person'))
        look('a duty in any grid', matrix.locator(f'.mx-item .pchip[data-assignment][data-person="{alex}"]:not(.wl-ctx)').first, '.hc-who',
             lambda: rows(rows='service'))
        # Two drafts beside each other in a layout without the duty's card: the person's own.
        look('two drafts', page.locator(f'.wl-compare button.pchip[data-details="person:{alex}"]').first, None,
             lambda: show_new(page, f"schedule/day/2026-10-14{draft}&mode=side&compare={other['id']}&look=new"))
        assert not faults, '\n\n'.join(f'{place}: {fault}' for place, fault in faults.items())
    finally:
        context.close()


def test_a_duty_says_no_more_of_a_person_than_the_readers_lists(browser, live_server, h):
    """The published Schedule for somebody who holds no lists, in the new look and in today's: a name's card is the duty's
    alone, with no rank, programme, rotation or tag."""
    from apps.api import models as m
    from apps.api.db import transaction
    from .test_browser_schedule import october, show
    from .test_browser_workbench_schedule import CHANGE
    october(h)
    people = h.seed['people'][:2]
    with transaction(h.app.state.engine, write=True) as db:
        names = []
        for person in people:
            who = db.get(m.Person, person)
            who.tags = TAGS
            names.append(who.display_name)
    context, page = sign_in(browser, live_server, 'staff', {'width': 1440, 'height': 900})
    card = page.locator('.hovercard')

    def says_the_duty_alone(within):
        for person, name in zip(people, names):
            pill = page.locator(f'#schedule-view {within} .pchip[data-assignment][data-person="{person}"]').first
            pill.scroll_into_view_if_needed()
            pill.hover()
            expect(card).to_have_count(1)
            expect(card).to_contain_text(name)
            expect(card).to_contain_text('12 Oct')  # the duty's card, not another tip
            expect(card.locator('.hc-who, .role-chip, .tag-chip')).to_have_count(0)
            expect(card).not_to_contain_text(re.compile('|'.join(TAGS)))
            page.mouse.move(720, 1)
            expect(card).to_have_count(0)
    try:
        # Everyone's published duties, as every member of staff may open them.
        show(page, 'schedule/week/2026-10-12?duties=all&look=new')
        says_the_duty_alone('.wk-grid')
        page.evaluate(CHANGE, {'rows': 'service', 'columns': 'weekday', 'group': 'none', 'then': 'none'})
        says_the_duty_alone('.mx-grid')
        show(page, 'schedule/week/2026-10-12?duties=all&look=today')
        says_the_duty_alone('.wk-grid')
    finally:
        context.close()


def test_a_heading_that_is_a_person_shows_who_they_are(browser, live_server, h):
    """The new look: a group or a column that is a person, "Cover for …" in the people panel, and the published names
    beside a draft (in today's look too) have the card every other name has (#4953)."""
    from apps.api import models as m
    from apps.api.db import transaction
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_schedule import checked, october
    from .test_browser_workbench_schedule import CHANGE
    _, d = october(h)
    alex = h.seed['people'][0]
    with transaction(h.app.state.engine, write=True) as db:
        who = db.get(m.Person, alex)
        who.tags = TAGS
        name = who.display_name
    h.command('coordinator', 'availability.record', {'person_id': alex, 'kind': 'recorded_leave', 'private_reason': 'Synthetic leave',
                                                     'start': '2026-10-14T00:00:00+02:00', 'end': '2026-10-15T00:00:00+02:00'})
    d = checked(h, d)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    card, view, draft, faults = page.locator('.hovercard'), page.locator('#schedule-view'), f"?edit={d['id']}", {}
    # The view writes "S. 01(test)", Coverage the whole name; the card always says the whole name.
    written = re.compile('(' + re.escape(name) + '|' + re.escape(name[0] + '. ' + name.split(' ', 1)[1]) + ')')

    def look(place, node, opened=None, keyboard=False):
        """One place; the others are looked at whatever it says."""
        try:
            if opened:
                page.evaluate(CHANGE, {'then': 'none', **opened})
            node = node.filter(has_text=written).first
            node.scroll_into_view_if_needed()
            if keyboard:
                page.keyboard.press('Shift')  # the keyboard is in use: focus shows what the pointer would
                node.focus()
            else:
                node.hover()
            expect(card).to_have_count(1)
            expect(card.locator('.who-name')).to_have_text(name)
            for tag in TAGS:
                expect(card).to_contain_text(tag)
        except (AssertionError, Error) as fault:
            faults[place] = str(fault)[-900:]
        page.evaluate('document.activeElement?.blur()')
        page.mouse.move(720, 1)
        try:
            expect(card).to_have_count(0)
        except AssertionError as fault:
            faults[place + ', after it'] = str(fault)[-300:]
    try:
        show_new(page, f'schedule/week/2026-10-14{draft}&look=new')
        look('a published name in the Week', view.locator(f'button.sd-greychip[data-person="{alex}"]'))
        look('a group of a grid', view.locator('.mx-grid .wk-group-head button'), {'layout': 'grid', 'group': 'person', 'rows': 'service', 'columns': 'weekday'})
        look('a group by the keyboard', view.locator('.mx-grid .wk-group-head button'), keyboard=True)
        look('a column of a grid', view.locator('.mx-grid .mx-day strong'), {'group': 'none', 'rows': 'service', 'columns': 'person'})
        look('a column of the board', view.locator('.wl-col-head .truncate'), {'layout': 'board', 'group': 'person', 'columns': 'status', 'rows': 'none'})
        look('a group of Coverage', view.locator('.wl-cover-group'), {'layout': 'coverage', 'group': 'person', 'columns': 'day', 'rows': 'type'})
        look('a group of Coverage by the keyboard', view.locator('.wl-cover-group'), keyboard=True)
        look('a column of Coverage', view.locator('.wl-cover thead b'), {'group': 'none', 'columns': 'person'})
        if re.search('null|undefined', heads := view.locator('.wl-cover thead').inner_text()):
            faults['the headings of Coverage'] = heads
        show_new(page, f'schedule/day/2026-10-14{draft}&look=new')
        look('a lane of the Day', view.locator('.wl-rh-name'), {'group': 'person'})
        show_new(page, f'schedule/week/2026-10-14{draft}&look=new')
        page.locator('.wg-bench').get_by_role('button', name=re.compile('^Cover: ')).first.click()
        look('Cover for', page.locator('.wg-bench .wg-name', has_text='Cover for'))
        navigate(page, f'schedule/week/2026-10-14{draft}')
        look("a published name in today's look", view.locator(f'button.sd-greychip[data-person="{alex}"]'))
        assert not faults, '\n\n'.join(f'{place}: {fault}' for place, fault in faults.items())
    finally:
        context.close()


def test_rapid_hover_across_adjacent_rows_and_failed_card_read_keeps_target_who_card(browser, live_server, h):
    """Crossing from an adjacent row's rule-summary tooltip (open or pending) onto a target person's name always replaces
    it with the target person's who-card, and a failed quiet /card read must not flash the global status strip or shift
    rows out from under the pointer (#5911)."""
    from .test_browser_schedule import show
    from .test_browser_schedule_clarity import LONG_PERSON, VIEW, rota
    draft, (short, long) = rota(h)
    adjacent = h.seed['people'][2]
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/people/2026-10-03?edit={draft['id']}")
        def row(pid):
            return page.locator(f'{VIEW} .pg-row[data-row-person="{pid}"] .pg-name')
        short_name = row(short).locator('strong')
        target_name = row(long).locator('strong')
        adjacent_code = row(adjacent).locator('small')
        expect(target_name).to_be_visible()
        expect(adjacent_code).to_be_visible()

        # 1. Open the adjacent row's rule-summary .hovercard (not .who-card), then move directly onto the target name.
        adjacent_code.hover()
        expect(page.locator('.hovercard:not(.who-card)')).to_have_count(1)
        expect(page.locator('.hovercard')).to_contain_text('Staff 03(test)')
        target_name.hover()
        expect(page.locator('.hovercard')).to_have_count(1)
        expect(page.locator('.hovercard.who-card .who-name')).to_have_text(LONG_PERSON)

        # 2. Rapidly hover the adjacent row's .pg-name (leaving its 400ms timer pending) and immediately cross back onto
        #    the target person's name: the pending adjacent card must cancel and the target's who-card must show.
        page.mouse.move(page.viewport_size['width'] - 1, 1)
        expect(page.locator('.hovercard')).to_have_count(0)
        adjacent_code.hover()
        target_name.hover()
        expect(page.locator('.hovercard')).to_have_count(1)
        expect(page.locator('.hovercard.who-card .who-name')).to_have_text(LONG_PERSON)

        # 3. A failed passive /card read must stay quiet (no global status strip layout shift) and keep the target card.
        page.mouse.move(page.viewport_size['width'] - 1, 1)
        expect(page.locator('.hovercard')).to_have_count(0)
        top_before = short_name.evaluate('n => Math.round(n.getBoundingClientRect().top)')
        page.route('**/api/people/*/card?**', lambda route: route.abort('failed'))
        with page.expect_event('requestfailed', lambda r: '/card?' in r.url):
            short_name.hover()
            expect(page.locator('.hovercard.who-card .who-name')).to_have_text('Li Wu')
        expect(page.locator('.global-status-strip')).to_be_hidden()
        assert short_name.evaluate('n => Math.round(n.getBoundingClientRect().top)') == top_before
        reads_whole(page, short_name, 'Li Wu')
    finally:
        context.close()
