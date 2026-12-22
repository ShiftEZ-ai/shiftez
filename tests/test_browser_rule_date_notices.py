"""A stored rule whose date is compared with the duty itself is named where rules and rotas are read, and opens from there."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, open_rota, sign_in  # noqa: F401
from .test_browser_rule_catalogue import flag
from .test_duty_relative_dates import EVERY, NEVER, catalogue_cover, cover, store  # noqa: F401
from packages.contracts import schemas as s

pytestmark = pytest.mark.browser


WORDS = {'never': '1 rule protects no one', 'every_date': '1 rule applies every day'}


def mark(scope):
    return scope.locator('.notice.rule-problem')


def details(scope):
    return scope.locator('.notice.rule-problem-details')


@pytest.mark.parametrize('op,effect', [(NEVER, 'never'), (EVERY, 'every_date')])
def test_the_rules_page_names_it_and_opens_the_line_with_its_present_values(browser, live_server, h, store, op, effect):
    flag(h, legacy=False)
    row = store('rule.propose', catalogue_cover(op))
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'rules')
        main = page.locator('#main')
        main.locator('button.dt-saved').click()
        page.get_by_role('menuitemradio', name=re.compile(r'^Needs attention.*[1-9]')).click()
        expect(mark(main)).to_have_text(re.compile('^' + WORDS[effect]))
        expect(main.get_by_text('Nothing needs attention')).to_have_count(0)
        mark(main).get_by_role('button').click()
        expect(page).to_have_url(re.compile('rules/people_per_session/' + row['definition']['rule']['lines'][1]['id']))
        # The rule itself explains it, and the line opens with what is stored, ready to change.
        for said in (s.DUTY_RELATIVE_EFFECTS[effect], s.DUTY_RELATIVE_FIX, 'Line 2'):
            expect(details(main)).to_contain_text(said)
        expect(details(main).get_by_text(s.DUTY_RELATIVE_UNPROTECTED)).to_have_count(1 if effect == 'never' else 0)
        chip = page.locator('.rc-line-panel .rc-lp-section').nth(1).locator('.cond-value')
        expect(chip.locator('.cond-value-name')).to_have_text("The duty's week")
        chip.click()
        expect(page.locator('.picker')).to_be_visible()
        expect(page.locator('.picker').get_by_role('option')).to_have_count(0)
    finally:
        context.close()


def test_a_draft_and_home_say_it_where_they_would_say_that_all_is_well(browser, live_server, h, store):
    flag(h, legacy=False)
    store('policy.create', cover(NEVER))
    draft = h.lifecycle(h.shift(h.workspace())['workspace'], 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        need = page.locator('.home-needs [data-need=rule_problems]')
        navigate(page, 'home')
        expect(need).to_contain_text(WORDS['never'])
        expect(page.locator('.home-needs')).not_to_contain_text('All clear')
        need.get_by_role('button', name='Open rule').click()
        # An older kind opens as its own sheet, which explains it.
        expect(details(page.locator('.rule-detail-content'))).to_contain_text(s.DUTY_RELATIVE_EFFECTS['never'])
        open_rota(page, draft['id'])
        expect(page.locator('.app-footer .health-pill.rule-problem')).to_have_text(WORDS['never'])
        navigate(page, f"schedule/issues?draft={draft['id']}")
        expect(mark(page.locator('#main'))).to_contain_text(WORDS['never'])
        page.locator('.app-footer .health-pill.rule-problem').click()
        expect(details(page.locator('.rule-detail-content'))).to_contain_text(s.DUTY_RELATIVE_FIX)
    finally:
        context.close()


def test_a_published_rota_says_it_in_place_of_all_clear(browser, live_server, h, store):
    flag(h, legacy=False)
    h.publish(h.shift(h.workspace())['workspace'])
    store('policy.create', cover(NEVER))
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        navigate(page, 'schedule/week/2026-10-04?edit=none')
        expect(page.locator('.app-footer .health-pill.rule-problem')).to_have_text(WORDS['never'])
        expect(page.locator('.app-footer')).not_to_contain_text('All clear')
    finally:
        context.close()


def test_a_rota_outside_the_dates_of_the_rule_says_nothing(browser, live_server, h, store):
    flag(h, legacy=False)
    store('policy.create', cover(NEVER, ends_on='2026-01-01'))
    draft = h.lifecycle(h.shift(h.workspace())['workspace'], 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        open_rota(page, draft['id'])
        expect(page.locator('.fix-pills')).to_be_visible()
        expect(page.locator('.rule-problem')).to_have_count(0)
    finally:
        context.close()
