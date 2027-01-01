"""A condition's value pressed before its choices are in opens once they are, unless the person has gone on (issue 4284)."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, holding, live_server, navigate, sign_in, toolbar, wait_held, whole_list  # noqa: F401
from .test_browser_filters_relative import choose_field, filter_row
from .test_browser_rule_catalogue import flag
from .test_duty_relative_dates import NEVER, catalogue_cover, store  # noqa: F401

pytestmark = pytest.mark.browser

CHOICES = '**/api/conditions/catalogue*'
PHONE, DESKTOP = {'width': 390, 'height': 844}, {'width': 1440, 'height': 900}


def busy(value):
    expect(value).to_have_attribute('aria-busy', 'true')
    expect(value.locator('.spinner')).to_be_visible()


def at_rest(value):
    expect(value.locator('.spinner')).to_have_count(0)
    expect(value).not_to_have_attribute('aria-busy', 'true')


def remember(value):
    """The button as it stands: the arriving choices draw another in its place."""
    value.evaluate('node => {window.valueBefore = node;}')


def drawn_anew(page):
    page.wait_for_function('() => !window.valueBefore.isConnected')


@pytest.fixture
def rule_line(browser, live_server, h, store):  # noqa: F811
    """A rule's line with a date value, its choices still on their way."""
    flag(h, legacy=False)
    line = store('rule.propose', catalogue_cover(NEVER))['definition']['rule']['lines'][1]['id']
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        with holding(page) as held:
            held.hold(CHOICES)
            navigate(page, 'rules/people_per_session/' + line)
            value = page.locator('.rc-line-panel .rc-lp-section').nth(1).locator('.cond-value')
            expect(value).to_be_visible()
            wait_held(page, held[CHOICES])
            remember(value)
            yield page, value, held
    finally:
        context.close()


@pytest.mark.parametrize('how', ['mouse', 'keyboard'])
def test_a_value_pressed_early_opens_when_its_choices_arrive(rule_line, how):
    page, value, held = rule_line
    if how == 'mouse':
        value.click()
    else:
        value.focus()
        page.keyboard.press('Enter')
    busy(value)
    expect(value).to_be_focused()
    expect(page.locator('.picker')).to_have_count(0)
    held.release(CHOICES)
    expect(page.locator('.picker').get_by_role('combobox')).to_be_focused()
    at_rest(value)
    page.keyboard.press('Escape')
    expect(page.locator('.picker')).to_have_count(0)
    expect(value).to_be_focused()


def test_a_value_that_only_has_the_focus_keeps_it(rule_line):
    page, value, held = rule_line
    value.focus()
    held.release(CHOICES)
    drawn_anew(page)
    expect(value).to_be_focused()
    expect(page.locator('.picker')).to_have_count(0)


def test_choices_that_cannot_be_loaded_still_leave_an_exact_date(rule_line):
    page, value, held = rule_line
    value.click()
    busy(value)
    for route in held[CHOICES]:
        route.fulfill(status=403, json={'error': {'code': 'SYNTHETIC', 'message': 'Synthetic refusal'}})
    held[CHOICES].clear()
    expect(page.locator('.picker')).to_be_visible()
    at_rest(value)


@pytest.mark.parametrize('then', ['tab', 'escape', 'another_press', 'page_left'])
def test_an_early_press_is_dropped_once_the_person_goes_on(rule_line, then):
    page, value, held = rule_line
    value.click()
    busy(value)
    if then == 'page_left':
        navigate(page, 'home')
        with page.expect_response(CHOICES):
            held.release(CHOICES)
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'home')
    else:
        if then == 'another_press':
            page.locator('.rc-line-panel .rc-lp-section').nth(1).locator('.cond-hint, .cond-where, h3, h4').first.click()
        else:
            page.keyboard.press({'tab': 'Tab', 'escape': 'Escape'}[then])
        if then != 'escape':  # Escape closes the line itself
            at_rest(value)
        held.release(CHOICES)
        drawn_anew(page)
    expect(page.locator('.picker')).to_have_count(0)


@pytest.mark.parametrize('viewport', [PHONE, DESKTOP], ids=['phone', 'desktop'])
def test_in_a_filter_the_last_value_pressed_is_the_one_that_opens(browser, live_server, h, viewport):
    """A field just chosen asks for its value by itself; a press on the second value takes over from it."""
    context, page = sign_in(browser, live_server, 'staff', viewport=viewport)
    try:
        navigate(page, 'requests')
        with holding(page) as held:
            held.hold(CHOICES)
            row = filter_row(toolbar(page, 'Filter'))
            choose_field(row, 'Dates')
            first = row.locator('.cond-value').first
            busy(first)
            expect(first).to_be_focused()
            row.get_by_label('Operator', exact=True).select_option('between')
            first, second = row.locator('.cond-value').nth(0), row.locator('.cond-value').nth(1)
            busy(first)
            second.click()
            busy(second)
            at_rest(first)
            wait_held(page, held[CHOICES])
            held.release(CHOICES)
        picker = page.locator('.picker')
        expect(picker).to_have_count(1)
        picker.get_by_role('option', name=re.compile('^Today')).click()
        expect(second.locator('.cond-value-name')).to_have_text('Today')
        expect(first.locator('.cond-value-name')).to_have_text('Choose…')
        expect(second).to_be_focused()
    finally:
        context.close()
