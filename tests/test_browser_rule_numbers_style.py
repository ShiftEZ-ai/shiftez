"""Rule numbers read in one style everywhere (approved mockups, DESIGN.md › Rule numbers): plain text in the UI font,
tabular numerals, weight 500 — no pill, no monospace — "≤ 10", "1↰ – 10" and a labelled strength badge ("Mandatory"), an inherited number muted. The Rules
database, a rule's lines table, the line panel's title, Needs attention and Which rule applies? all draw them through
`numbersEl` (`.rule-num`)."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_rule_catalogue import catalogue_rule, flag, line, rules_action

pytestmark = pytest.mark.browser


def plain(locator):
    expect(locator).to_be_visible()
    # A rule check may redraw the row; native expectations read its current connected number each time.
    expect(locator).not_to_have_css('font-family', re.compile(r'.*(mono|consol|courier).*', re.I))
    expect(locator).to_have_css('font-variant-numeric', re.compile(r'.*tabular-nums.*'))
    expect(locator).to_have_css('font-weight', '500')
    expect(locator).to_have_css('background-color', 'rgba(0, 0, 0, 0)')
    expect(locator).to_have_css('border-top-width', '0px')


@pytest.mark.parametrize('scheme', ['light', 'dark'])
def test_rule_numbers_read_in_one_style_everywhere(browser, live_server, h, scheme):
    flag(h)
    a = h.seed['people'][0]
    catalogue_rule(h, 'duties_per_month', [line({'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 20, 'level': 'mandatory'}}, note='Everyone line', ends_on='2026-10-20'),
                                           line({'max': {'value': 10, 'level': 'mandatory'}}, who={'conditions': [{'field': 'person_ids', 'values': [a]}]}, note='Staff 01 line')])
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        page.emulate_media(color_scheme=scheme)
        navigate(page, 'rules')
        main = page.locator('#main')
        main.get_by_role('button', name='Duties per month lines').click()
        alex = main.locator('li.rt-ln').filter(has_text='Staff 01(test)')
        expect(alex.locator('.rs-text')).to_contain_text('between 1 and 10 duties')  # the numbers and their measure, one sentence
        expect(alex.locator('.rs-facts')).to_contain_text('Minimum: 1, from the broader line')  # the number not its own, said
        expect(page.locator('.rl-val, .rt-num')).to_have_count(0)  # the pill and the mono variant are gone
        # An ending issue names its line and carries the same number style.
        main.locator('button.dt-saved').click()
        page.get_by_role('menuitemradio', name=re.compile('^Needs attention')).click()
        issue = main.locator('li.rt-issue').first
        expect(issue.locator('.rs-text').first).to_contain_text('between 1 and 20 duties')
        # A rule's lines table and the line panel's title.
        navigate(page, 'rules/duties_per_month')
        row = main.locator('tr[data-row]').filter(has_text='Staff 01 line')
        max_ = row.get_by_label(re.compile('^Max: ')).locator('.rule-num')
        expect(max_).to_have_text('10 Mandatory')
        plain(max_)
        row.locator('td[data-col="who"]').click()
        expect(page.locator('.rc-line-panel').get_by_role('heading', level=2)).to_contain_text('Staff 01(test)')
        # Which rule applies?: the number each person gets.
        navigate(page, 'rules')
        page.get_by_role('button', name='Which rule applies?', exact=True).click()
        dialog = page.get_by_role('dialog', name='Which rule applies?')
        dialog.get_by_label('Person', exact=True).select_option(a)
        # Said in the line's own sentence, under what must hold, not as a pill.
        told = dialog.locator('.which-rule-rows .ra-line').filter(has_text='Line 2')
        expect(told).to_contain_text('at most 10')
        expect(told.locator('.rule-num')).to_have_count(0)
    finally:
        context.close()


def test_advisory_level_tooltip_names_its_weight(browser, live_server, h):
    """RU-18: "Advisory · medium" says what medium weighs (the department's strengths, Configuration › Auto-schedule &
    scoring) where the word appears."""
    flag(h)
    catalogue_rule(h, 'duties_per_week', [line({'max': {'value': 5, 'level': 'medium'}})])
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'rules')
        page.locator('#main').get_by_role('button', name='Duties per week lines').click()
        expect(page.locator('#main .rt-item .rg-step')).to_have_class(re.compile('is-pref'))  # the row draws it as a preference
        badge = page.locator('#main li.rt-ln .rc-level[data-level="advisory"]').first
        expect(badge).to_have_text('Advisory · medium')
        expect(badge).to_have_attribute('data-tip', re.compile(r'^Counts \d+× a low advisory rule in the schedule score$'))
    finally:
        context.close()
