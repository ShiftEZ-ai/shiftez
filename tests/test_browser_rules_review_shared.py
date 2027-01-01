"""Rules UI/UX review maintenance, maintenance and maintenance (11 Nov 2026), in the browser: a disabled Propose says why with Open it, the All
rules key lists the marks the list draws on one line, and a rank wears one tint on its rule page and in Needs attention
while that page's key covers every mark its lines draw."""
import re
from datetime import date, timedelta

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, keyboard_focus, navigate, sign_in  # noqa: F401
from .test_browser_audit_attention_layout import view
from .test_browser_rule_catalogue import catalogue_rule, flag, line

pytestmark = [pytest.mark.browser, pytest.mark.todays_rules]

WAITING = 'Duties per week already has a change waiting for approval'
# Every [data-rule-mark] drawn and shown is entered in a key on screen under each of its marks (the Rules key's SSOT).
UNKEYED = """root => {const r=document.querySelector(root),keys=[...r.querySelectorAll('.view-legend li[data-lg-entry]')].map(li=>li.dataset.lgEntry);
  return [...r.querySelectorAll('[data-rule-mark]')].filter(n=>n.checkVisibility()&&!n.closest('.view-legend'))
    .flatMap(n=>n.dataset.ruleMark.split(' ').filter(k=>!(n.getAttribute('data-lg')||'').split(' ').some(s=>s.endsWith(':'+k)&&keys.includes(s)))
    .map(k=>k+' '+n.outerHTML.slice(0,80)));}"""


def _waiting(h):
    """Duties per week, not in force, with a change waiting for another person's approval."""
    flag(h)
    h.command('coordinator', 'rule.propose', {'catalogue_id': 'duties_per_week', 'lines': [line({'max': {'value': 5, 'level': 'mandatory'}})],
                                              'reason': 'Waiting fixture', 'acknowledged_overlaps': []})


def _in_force_and_waiting(h):
    """Duties per week in force with one line, and a change to that line waiting for another person's approval: the Rules
    list draws the lines in force, so the rule opens to one."""
    flag(h)
    rule = catalogue_rule(h, 'duties_per_week', [line({'max': {'value': 5, 'level': 'mandatory'}})])
    kept = rule['definition']['rule']['lines'][0]
    h.command('coordinator', 'rule.propose', {'catalogue_id': 'duties_per_week', 'expected_policy_id': rule['id'], 'expected_revision': rule['revision'],
                                              'lines': [{'id': kept['id'], 'numbers': {'max': {'value': 4, 'level': 'mandatory'}}}],
                                              'reason': 'Waiting fixture', 'acknowledged_overlaps': []})


def _description(locator):
    return locator.evaluate("b => (b.getAttribute('aria-describedby')||'').split(' ').map(id => document.getElementById(id)?.textContent||'').join(' ')")


def test_a_disabled_propose_says_why_and_opens_the_waiting_change(browser, live_server, h):
    _waiting(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        navigate(page, 'rules/duties_per_week')
        # The page's header actions sit in the top bar; a waiting proposal keeps the DEV page's "+ New line" control absent.
        main, top = page.locator('#main'), page.locator('.topbar')
        propose = top.get_by_role('button', name='Propose', exact=True)
        expect(propose).to_be_disabled()
        why = top.locator('.why-unavailable').filter(has_text=WAITING)
        expect(why).to_be_visible()  # visible words, not a tooltip only
        assert WAITING in _description(propose)
        expect(main.get_by_role('button', name='+ New line', exact=True)).to_have_count(0)
        why.get_by_role('button', name='Open it').click()
        expect(page.locator('.rc-line-panel')).to_be_visible()  # the waiting change, to approve or decline
        # The Rules list: nothing changed yet, so Propose says so.
        navigate(page, 'rules')
        listed = page.locator('.topbar').get_by_role('button', name='Propose', exact=True)
        expect(listed).to_be_disabled()
        assert 'Nothing to propose yet' in _description(listed)
        # Its words are not drawn in the bar, so the keyboard reaches them as its tip, and a press says them and opens nothing.
        keyboard_focus(listed)
        expect(listed).to_be_focused()
        expect(page.get_by_role('tooltip')).to_have_text('Nothing to propose yet: change a line first.')
        page.keyboard.press('Enter')
        expect(page.locator('#toast-tray .toast').filter(has_text='Nothing to propose yet')).to_have_count(1)
        expect(page.locator('dialog[open]')).to_have_count(0)
    finally:
        context.close()


def test_the_all_rules_key_lists_the_marks_the_list_draws_on_one_line(browser, live_server, h):
    _waiting(h)
    catalogue_rule(h, 'rest_between_duties', [line({'min': {'value': 11, 'level': 'mandatory'}})])
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        navigate(page, 'rules')
        view(page, 'All rules')
        main = page.locator('#main')
        waiting = main.locator('li.rt-item .rt-waiting-chip').first
        expect(waiting).to_be_visible()
        expect(waiting).to_have_class(re.compile(r'\binfo\b'))
        expect(waiting.locator('.icon')).to_have_count(1)  # information plus the shared clock mark.
        key = main.locator('.rt > .view-legend')
        expect(key).to_be_visible()
        # The marks drawn are listed (words in the key, including any behind "+N").
        expect(key).to_contain_text('read only until approved or declined')
        expect(key).to_contain_text('Off: not in force')
        assert page.evaluate(UNKEYED, '#main') == []
        # One line below the table, the rest behind "+N".
        box = key.evaluate('k => ({h:k.getBoundingClientRect().height,line:parseFloat(getComputedStyle(k).fontSize)*2.6,'
                           'below:k.getBoundingClientRect().top>=document.querySelector(".rt-body").getBoundingClientRect().bottom-1})')
        assert box['h'] <= box['line'] + 14 and box['below'], box
    finally:
        context.close()


def test_a_rank_wears_one_tint_and_the_rule_page_key_covers_its_marks(browser, live_server, h):
    flag(h)
    today = date.fromisoformat(h.get('coordinator', '/api/rules/catalogue')['day'])
    rank = h.seed['category']
    name = next(c['name'] for c in h.get('coordinator', '/api/catalogues')['categories'] if c['id'] == rank)
    who = {'conditions': [{'field': 'category_ids', 'values': [rank]}]}
    catalogue_rule(h, 'duties_per_week', [
        line({'max': {'value': 4, 'level': 'mandatory'}}, who=who, ends_on=str(today + timedelta(days=11))),  # ends soon: Needs attention
        line({'max': {'value': 3, 'level': 'mandatory'}}, starts_on=str(today + timedelta(days=40)))])        # Starts later
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        navigate(page, 'rules/duties_per_week')
        main = page.locator('#main')
        page_pill = main.locator('.rp', has_text=name).first
        expect(page_pill).to_be_visible()
        # The rule check rebuilds the rows, so find the pill and read its tint in the same browser call.
        on_page = page.wait_for_function("""name => {
            const pill = [...document.querySelectorAll('#main .rp')].find(n => n.title === name);
            return pill?.checkVisibility() && getComputedStyle(pill).backgroundColor;
        }""", arg=name).json_value()
        # The key names what the lines draw (an entry behind "+N" still counts: it is listed there).
        key = main.locator('.view-legend').filter(has_text='Rank, each in its own tint')
        expect(key).to_have_count(1)
        expect(key).to_contain_text('not in force yet')
        assert page.evaluate(UNKEYED, '#main') == []
        navigate(page, 'rules')
        view(page, 'Needs attention')
        listed = main.locator('.rt-ilines .rp', has_text=name).first
        expect(listed).to_be_visible()
        expect(listed).to_have_css('background-color', on_page)  # one rank, one tint (C21), never Group purple
    finally:
        context.close()


@pytest.mark.parametrize('touch', [False, True], ids=['keyboard', 'touch'])
def test_a_rule_that_cannot_be_selected_says_why_without_a_mouse(browser, live_server, h, touch):
    """A waiting rule's box stays natively disabled. Tab then Enter, or a tap anywhere on its target, shows the same reason as
    hover does, and ticks, opens and selects nothing, also as the far end of a Shift+click."""
    _in_force_and_waiting(h)
    catalogue_rule(h, 'rest_between_duties', [line({'min': {'value': 11, 'level': 'mandatory'}})])
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900}, has_touch=touch)
    try:
        navigate(page, 'rules')
        view(page, 'All rules')
        main, tip = page.locator('#main'), page.get_by_role('tooltip')
        row = main.locator('li.rt-item[data-rule=duties_per_week]')
        box = row.get_by_role('checkbox', name='Select Duties per week', exact=True)
        opener = row.get_by_role('button', name='Duties per week lines', exact=True)
        ask = row.locator('.rt-row .check-why')
        here = page.url

        def nothing_else():
            expect(box).to_be_disabled()
            expect(box).not_to_be_checked()
            expect(opener).to_have_attribute('aria-expanded', 'false')
            assert page.url == here

        expect(box).to_have_js_property('disabled', True)  # native, not aria-disabled
        expect(ask).to_have_accessible_name('Why unavailable')
        expect(ask).to_have_accessible_description(f'{WAITING}.')
        expect(row.get_by_text(f'{WAITING}.', exact=True).and_(row.locator(':not(.sr-only)'))).to_have_count(0)  # no words drawn
        ask.scroll_into_view_if_needed()
        target, covered = row.locator('.rt-row > .dt-check-hit').bounding_box(), ask.bounding_box()
        assert all(abs(target[k] - covered[k]) < 1 for k in target), (target, covered)
        if touch:
            for dx, dy in ((1, 1), (target['width'] / 2, target['height'] / 2), (target['width'] - 1, target['height'] - 1)):
                page.touchscreen.tap(target['x'] + dx, target['y'] + dy)
                expect(tip).to_have_text(f'{WAITING}.')
                nothing_else()
                page.keyboard.press('Escape')
                expect(tip).to_have_count(0)
        else:
            # The help stands where the enabled box's Tab stop would be: one Tab before the row's opener.
            keyboard_focus(opener)
            page.keyboard.press('Shift+Tab')
            expect(ask).to_be_focused()
            expect(tip).to_have_text(f'{WAITING}.')
            page.keyboard.press('Escape')
            expect(tip).to_have_count(0)
            for key in ('Enter', 'Space'):
                page.keyboard.press(key)
                expect(tip).to_have_text(f'{WAITING}.')
                nothing_else()
                page.keyboard.press('Escape')
                expect(tip).to_have_count(0)
            # Hover still says it (Escape keeps help shut on a control until the focus leaves it).
            page.keyboard.press('Tab')
            expect(opener).to_be_focused()
            page.keyboard.press('Escape')
            page.mouse.move(0, 0)
            ask.hover()
            expect(tip).to_have_text(f'{WAITING}.')
        # A range never starts, ends or moves at a held box: the one ticked rule stays the whole selection.
        free = main.locator('li.rt-item[data-rule=rest_between_duties] .rt-row .bulk-check')
        main.locator('li.rt-item[data-rule=rest_between_duties] .rt-row > label.dt-check-hit').click(position={'x': 1, 'y': 1})
        expect(free).to_be_checked()  # a free box keeps its native label: the target's corner, outside the box, ticks it
        ticked = main.locator('.rt-item .rt-row .bulk-check:checked')
        expect(ticked).to_have_count(1)
        ask.click(modifiers=['Shift'])
        nothing_else()
        expect(ticked).to_have_count(1)
        # Opened, its lines repeat the reason to a pointer or a tap, and add no Tab stop for the same words.
        opener.click()
        lines = row.locator('.rt-ln .check-why')
        expect(lines).to_have_count(1)
        expect(main.locator('label button')).to_have_count(0)  # HTML: a label holds no control but its own
        expect(lines).to_have_js_property('tabIndex', -1)
        expect(ask).to_have_js_property('tabIndex', 0)
        (lines.tap if touch else lines.click)()
        expect(tip).to_have_text(f'{WAITING}.')
        expect(row.locator('.rt-ln .bulk-check')).not_to_be_checked()
    finally:
        context.close()
