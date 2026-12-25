"""Every person's name shows their main facts on hover and keyboard focus (person_summary.ts); a tap opens the card and
shows no hover. Synthetic names only."""
import re

import pytest
from playwright.sync_api import expect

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
    page.mouse.move(1, 1)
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


def test_a_tap_opens_the_card_and_shows_no_hover(browser, live_server, h):
    facts(h)
    context, page = sign_in(browser, live_server, 'staff', {'width': 390, 'height': 844}, has_touch=True)
    try:
        page.locator('.home-hero .team-box').get_by_role('button', name=TRAINEE, exact=True).tap()
        expect(page.get_by_role('region', name=TRAINEE, exact=True)).to_be_visible()
        expect(page.locator('.hovercard')).to_have_count(0)
    finally:
        context.close()
