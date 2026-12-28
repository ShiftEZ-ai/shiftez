"""Whom an open line reaches is answered a moment after it opens, and draws the rule's lines anew: what a planner has in
hand just then stays. The answer is held back until the planner is in the middle of it."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server  # noqa: F401
from .test_browser_rule_catalogue import flag
from .test_browser_rule_catalogue_v2 import v2_rule
from .test_browser_rules_workbench import at, cap, opened
from .test_rule_catalogue_api import person
from .test_rule_catalogue_conflicts import tag_people

pytestmark = pytest.mark.browser

REACH = re.compile(r'/api/policies/reach\?')


def reach_held(page):
    waiting = []
    page.route(REACH, lambda route: waiting.append(route))
    return waiting


def answered(page, waiting, drawn):
    """Lets the answer in, and waits until it would be drawn."""
    drawn.evaluate("n => n.dataset.drawn = 'before'")
    page.wait_for_function('() => document.querySelector(".rc-line-panel")')
    assert waiting, 'nobody asked whom the line reaches'
    with page.expect_response(REACH) as answer:
        waiting.pop(0).continue_()
    answer.value.finished()
    page.evaluate('() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))')


def clash(h):
    """Everyone, and two lines that both hold for one person: each says so in a mark of its own."""
    flag(h, legacy=False)
    tagged = at('tags', tag_people(h, 'evening_course', h.seed['people'][:1]))
    v2_rule(h, 'workload_limit', [cap(9), cap(4, who=at('category_ids', h.seed['category'])), cap(5, who=tagged)])


def table_of(page):
    page.get_by_role('button', name='As a table', exact=True).click()
    lines = page.locator('.wr-lines .table-scroll')
    expect(lines).to_be_visible()
    return lines


def test_a_press_on_a_line_survives_the_answer_whom_another_reaches(browser, live_server, h):
    clash(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        waiting, lines = reach_held(page), page.locator('.wr-lines-in')
        numbers = lines.locator('.wr-card .wr-num')
        expect(numbers).to_have_count(3)
        with page.expect_request(REACH):
            numbers.first.click()
        panel = page.locator('.rc-line-panel')
        expect(panel).to_contain_text('Line 1 of 3')
        numbers.nth(1).hover()
        page.mouse.down()
        answered(page, waiting, lines)
        page.mouse.up()
        expect(panel).to_contain_text('Line 2 of 3')
        expect(lines).not_to_have_attribute('data-drawn', 'before')  # and the answer is drawn after it
        assert errors == []
    finally:
        context.close()


def test_the_words_of_a_mark_stay_open_when_the_table_is_drawn_anew(browser, live_server, h):
    clash(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        waiting, lines = reach_held(page), table_of(page)
        marks = lines.locator('.rc-overlap[data-rule-mark=both]')
        expect(marks).to_have_count(2)
        row = lines.locator('tbody tr[data-row]').first
        with page.expect_request(REACH):
            row.locator('td[data-col=reach]').click()
        expect(page.locator('.rc-line-panel')).to_be_visible()
        words = page.get_by_role('dialog', name='Both apply', exact=True)
        marks.first.click()
        expect(words).to_be_visible()
        answered(page, waiting, lines)
        expect(lines).not_to_have_attribute('data-drawn', 'before')
        expect(words).to_be_visible()
        expect(marks.first).to_have_attribute('aria-expanded', 'true')  # they belong to the mark as drawn now
        page.keyboard.press('Escape')
        expect(words).to_have_count(0)
        assert errors == []
    finally:
        context.close()


def test_the_place_in_the_table_and_what_is_typed_stay_when_it_is_drawn_anew(browser, live_server, h):
    """Opened by the link of one line, with another line opened further down: the address names a line no more."""
    flag(h, legacy=False)
    month = lambda n: f'{2090 + n // 12}-{n % 12 + 1:02}-01'
    rows = v2_rule(h, 'workload_limit', [cap(9), *[cap(4, who=person(h.seed['people'][0]), starts_on=month(n), ends_on=month(n + 1)) for n in range(30)]])
    first = rows['definition']['rule']['lines'][0]['id']
    context, page, errors = opened(browser, live_server, 'coordinator', f'rules/workload_limit/{first}')
    try:
        panel = page.locator('.rc-line-panel')
        expect(panel).to_contain_text('Line 1 of 31')
        expect(panel.locator('.rc-reach-link').first).to_be_visible()
        waiting, lines = reach_held(page), table_of(page)
        row = lines.locator('tbody tr[data-row]').nth(24)
        row.scroll_into_view_if_needed()
        with page.expect_request(REACH):
            row.locator('td[data-col=reach]').click()
        expect(panel).not_to_contain_text('Line 1 of 31')
        expect(page).not_to_have_url(re.compile(re.escape(first)))
        expect(lines.locator(f'tbody tr[data-row="{first}"].is-pointed')).to_have_count(1)
        note = panel.get_by_label('Note', exact=True)
        note.fill('Return from leave')
        note.evaluate('n => n.setSelectionRange(6, 6)')
        place = lines.evaluate('n => n.scrollTop')
        assert place > 100
        answered(page, waiting, lines)
        expect(lines).not_to_have_attribute('data-drawn', 'before')
        assert lines.evaluate('n => n.isConnected && n.scrollTop') == place
        page.keyboard.type(' early')
        expect(note).to_have_value('Return early from leave')
        assert errors == []
    finally:
        context.close()
