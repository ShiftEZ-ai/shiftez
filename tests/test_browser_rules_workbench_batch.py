"""A change to several rules at once on the new Rules page: what is not taken is named and kept, what is sent is sent once,
and nothing of it reaches the next person who signs in. Today's page has the same in test_browser_rules_list_batch.py."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, keyboard_focus, live_server, navigate, sign_in  # noqa: F401
from .test_browser_bulk_changes import switch_account
from .test_browser_bulk_sheet import cell, open_sheet, stage_bar
from .test_browser_rule_catalogue import flag, line, selection, set_numbers
from .test_browser_rule_catalogue_v2 import v2_rule
from .test_browser_rules_workbench import cap, view
from .test_browser_rules_workbench_others import replaced
from .test_rule_catalogue_api import person

pytestmark = pytest.mark.browser
BOTH = ('Workload limit', 'Days in a row')


def most(value):
    return line({'max': {'value': value, 'level': 'mandatory'}})


def two_rules(h):
    """Workload limit with two lines and Days in a row with one, in force."""
    flag(h, legacy=False)
    v2_rule(h, 'workload_limit', [cap(5), cap(4, who=person(h.seed['people'][0]))])
    return v2_rule(h, 'days_in_a_row', [most(6)])


def entry(h, key):
    return next(e for e in h.get('approver', '/api/rules/catalogue?version=2')['entries'] if e['id'] == key)


def proposed(h, key):
    """The maximum of each line that waits for approval; None: nothing waits."""
    waiting = entry(h, key)['proposed']
    return waiting and [row['numbers']['max']['value'] for row in waiting['definition']['rule']['lines']]


def opened(browser, live_server):  # noqa: F811
    """The new page as somebody meets it: opening it needs no rule check."""
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    navigate(page, 'rules')
    expect(page.locator('#main .wr')).to_be_visible()
    drawn(page)
    return context, page, errors


def drawn(page):
    page.evaluate('() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))')


def tick(page, *names):
    for name in names:
        page.get_by_label(f'Select {name}', exact=True).check()


def lower_both(page):
    """One change to every line of both rules: at most 2."""
    tick(page, *BOTH)
    expect(selection(page)).to_contain_text('2 rules · 3 lines')
    set_numbers(page, max=2)


def propose_button(page, changes):
    return page.locator('.topbar').get_by_role('button', name=f'Propose {changes} change{"" if changes == 1 else "s"}', exact=True)


def open_proposal(page, changes=3):
    propose_button(page, changes).click()
    dialog = page.get_by_role('dialog')
    dialog.get_by_label(re.compile('^Reason')).fill('Lower both limits')
    return dialog


def toast(page, text):
    return page.locator('#toast-tray .toast').filter(has_text=text)


def answers(page, answer):
    """Calls `answer(route, how many so far)` for each proposal sent; the rule of each is kept in the list returned."""
    sent = []

    def held(route):
        if (route.request.post_data_json or {}).get('kind') != 'rule.propose':
            return route.continue_()
        sent.append(route.request.post_data_json['payload']['catalogue_id'])
        return answer(route, len(sent))
    page.route('**/api/commands', held)
    return sent


def test_a_batch_set_to_advisory_names_the_safety_limit_that_stays_mandatory(browser, live_server, h):
    flag(h, legacy=False)
    v2_rule(h, 'duty_spacing', [line({'min': {'value': 11, 'level': 'mandatory'}})])
    v2_rule(h, 'days_in_a_row', [most(6)])
    context, page, errors = opened(browser, live_server)
    try:
        tick(page, 'Rest between duties', 'Days in a row')
        set_numbers(page, level='Advisory')
        expect(toast(page, 'Rest between duties: 1 line still Mandatory. Safety limits are always Mandatory.')).to_be_visible()
        # Only the other rule changed, and only it is sent.
        dialog = open_proposal(page, 1)
        expect(dialog).to_contain_text('Days in a row')
        expect(dialog).not_to_contain_text('Rest between duties')
        dialog.get_by_role('button', name='Propose', exact=True).click()
        expect(page.get_by_role('button', name='Days in a row, 1 line, waiting for approval', exact=True)).to_be_visible()
        assert entry(h, 'duty_spacing')['proposed'] is None
        [changed] = entry(h, 'days_in_a_row')['proposed']['definition']['rule']['lines']
        assert changed['numbers']['max']['value'] == 6 and changed['numbers']['max']['level'] != 'mandatory'
        assert errors == []
    finally:
        context.close()


@pytest.mark.parametrize('undone', [False, True])
def test_after_a_stop_only_what_is_left_is_sent(browser, live_server, h, undone):
    two_rules(h)
    context, page, errors = opened(browser, live_server)
    try:
        lower_both(page)
        dialog = open_proposal(page)
        sent = answers(page, lambda route, n: route.fulfill(  # not about this rule: nobody's change is taken now
            status=429, json={'error': {'code': 'RATE_LIMITED', 'message': 'Too many requests.'}}) if n == 2 else route.continue_())
        propose = dialog.get_by_role('button', name='Propose', exact=True)
        propose.click()
        expect(dialog).to_contain_text('1 of 2 proposed. Stopped at')
        first = toast(page, 'Rule proposed')  # what was sent has its own Undo
        expect(first).to_be_visible()
        if undone:
            first.get_by_role('button', name='Undo', exact=True).click()
            expect(toast(page, 'Proposal withdrawn')).to_be_visible()
        propose.click()
        said = toast(page, 'Proposed 2 rules' if undone else 'Proposed 1 rule (')
        expect(said).to_be_visible()
        first_rule, second_rule = sent[:2]
        assert {first_rule, second_rule} == {'workload_limit', 'days_in_a_row'}
        assert sent[2:] == ([first_rule, second_rule] if undone else [second_rule])
        assert proposed(h, 'workload_limit') == [2, 2] and proposed(h, 'days_in_a_row') == [2]
        # The last message takes back what it counts, no more.
        said.get_by_role('button', name='Undo', exact=True).click()
        expect(toast(page, 'Proposals withdrawn' if undone else 'Proposal withdrawn')).to_be_visible()
        assert proposed(h, second_rule) is None and (proposed(h, first_rule) is None) is undone
        assert errors == []
    finally:
        context.close()


def test_without_a_clear_answer_nothing_more_is_sent(browser, live_server, h):
    two_rules(h)
    context, page, errors = opened(browser, live_server)
    try:
        lower_both(page)
        dialog = open_proposal(page)
        sent = answers(page, lambda route, _: route.fulfill(status=503, json={'error': {'code': 'BUSY_FOR_TEST', 'message': 'The server is busy.'}}))
        asked = []

        def again(request):  # the client asks again for the same rule, never for the next one
            if '"rule.propose"' in (request.post_data or ''):
                asked.append(request)
            return len(asked) == 2
        with page.expect_request(again):
            dialog.get_by_role('button', name='Propose', exact=True).click()
        assert len(set(sent)) == 1, sent
        assert proposed(h, 'workload_limit') is None and proposed(h, 'days_in_a_row') is None
        expect(toast(page, 'proposed')).to_have_count(0)
        assert errors == []
    finally:
        context.close()


def test_a_refused_rule_does_not_hold_back_the_others(browser, live_server, h):
    days = two_rules(h)
    context, page, errors = opened(browser, live_server)
    try:
        lower_both(page)
        dialog = open_proposal(page)
        # Another window proposes one of them after this one was checked.
        lines = days['definition']['rule']['lines']
        lines[0]['numbers']['max']['value'] = 9
        h.command('admin', 'rule.propose', {'catalogue_id': 'days_in_a_row', 'catalogue_version': 2, 'expected_policy_id': days['id'],
                  'expected_revision': days['revision'], 'lines': lines, 'reason': 'Another window was faster'})
        dialog.get_by_role('button', name='Propose', exact=True).click()
        said = toast(page, '1 of 2 proposed. Not sent, and kept as unsent changes: Days in a row: ')
        expect(said).to_be_visible()
        expect(dialog).to_have_count(0)
        assert proposed(h, 'workload_limit') == [2, 2] and proposed(h, 'days_in_a_row') == [9]
        # What was not sent is still there to compare, and Undo takes back only what was sent.
        page.get_by_role('navigation', name='Rules', exact=True).get_by_role('button', name=re.compile('^Days in a row,')).click()
        expect(page.locator('#main .notice.warning').filter(has_text='Days in a row changed while you were editing')).to_be_visible()
        said.get_by_role('button', name='Undo', exact=True).click()
        expect(toast(page, 'Proposal withdrawn.')).to_be_visible()
        assert proposed(h, 'workload_limit') is None and proposed(h, 'days_in_a_row') == [9]
        assert errors == []
    finally:
        context.close()


def test_a_batch_of_unsent_changes_never_reaches_the_next_account(browser, live_server, h):
    two_rules(h)
    context, page, errors = opened(browser, live_server)
    page.on('dialog', lambda d: d.accept())
    try:
        lower_both(page)
        expect(propose_button(page, 3)).to_be_visible()
        switch_account(page, 'admin')
        navigate(page, 'rules')
        expect(page.locator('#main .wr')).to_be_visible()
        rules = page.get_by_role('navigation', name='Rules', exact=True)
        for name, number in (('Workload limit', '5'), ('Days in a row', '6')):
            rules.get_by_role('button', name=re.compile(f'^{name},')).click()
            expect(page.locator('.wr-card').first).to_contain_text(number)
        # No change of the other person, no tick, and nothing that Undo would bring back.
        expect(page.locator('.topbar').get_by_role('button', name=re.compile(r'^Propose \d'))).to_have_count(0)
        expect(page.locator('.wr-nav input:checked')).to_have_count(0)
        expect(page.get_by_role('button', name='Undo your last change')).to_be_disabled()
        assert proposed(h, 'workload_limit') is None and proposed(h, 'days_in_a_row') is None
        assert errors == []
    finally:
        context.close()


def test_the_bulk_editor_waits_for_unsent_changes_of_the_same_rule(browser, live_server, h):
    flag(h, legacy=False)
    v2_rule(h, 'days_in_a_row', [line({'max': {'value': 6, 'level': 'mandatory'}}, note='Sheet line')])
    context, page, errors = opened(browser, live_server)
    try:
        tick(page, 'Days in a row')
        set_numbers(page, max=5)
        page.evaluate("location.hash='system/bulk'")
        # The Rules page keeps its change, so leaving offers no Discard.
        leave = page.get_by_role('dialog', name='Leave this page?')
        expect(leave.get_by_role('button', name='Discard changes')).to_have_count(0)
        leave.get_by_role('button', name=re.compile(r'^Go to ')).click()
        main, grid = open_sheet(page, 'Rule lines')
        cell(grid, 'Note', 'Sheet line').click()
        page.keyboard.press('Enter')
        box = main.get_by_label(re.compile('^Note for '))
        box.fill('Changed in the sheet')
        box.press('Enter')
        stage_bar(main).get_by_role('button', name='Save 1 change').click()
        expect(page.locator('#toast-tray')).to_contain_text('unsaved edits on the Rules page')
        assert proposed(h, 'days_in_a_row') is None
        expect(stage_bar(main)).to_contain_text('1 change in 1 row')
        assert errors == []
    finally:
        context.close()


def test_undo_of_a_proposed_batch_says_its_changes_are_unsent_again(browser, live_server, h):
    two_rules(h)
    context, page, errors = opened(browser, live_server)
    try:
        lower_both(page)
        open_proposal(page).get_by_role('button', name='Propose', exact=True).click()
        toast(page, 'Proposed 2 rules').get_by_role('button', name='Undo', exact=True).click()
        expect(toast(page, 'Proposals withdrawn. The changes are unsent again.')).to_be_visible()
        expect(propose_button(page, 3)).to_be_visible()
        assert proposed(h, 'workload_limit') is None and proposed(h, 'days_in_a_row') is None
        assert errors == []
    finally:
        context.close()


def test_a_tick_that_a_search_hides_is_left_out_until_it_shows_again(browser, live_server, h):
    two_rules(h)
    context, page, errors = opened(browser, live_server)
    try:
        tick(page, *BOTH)
        search = page.get_by_label('Search rules, people, clinics and tags', exact=True)
        search.fill('Days in a row')
        expect(page.get_by_label('Select Workload limit', exact=True)).to_have_count(0)
        expect(selection(page)).to_contain_text('1 rule · 1 line')
        expect(selection(page)).to_contain_text('hidden, left out')
        set_numbers(page, max=2)
        search.fill('')
        expect(selection(page)).to_contain_text('2 rules · 3 lines')
        expect(selection(page)).not_to_contain_text('hidden')
        expect(propose_button(page, 1)).to_be_visible()  # the hidden rule did not change
        assert errors == []
    finally:
        context.close()


def test_shift_click_ticks_every_line_between(browser, live_server, h):
    flag(h, legacy=False)
    v2_rule(h, 'workload_limit', [cap(5), *(cap(4, weekdays=[day]) for day in (1, 2, 3, 4))])
    context, page, errors = opened(browser, live_server)
    try:
        view(page, 'Table')
        page.get_by_role('button', name='Workload limit lines', exact=True).click()
        row = page.locator('#main li.rt-item').filter(has=page.get_by_role('button', name='Workload limit', exact=True))
        lines = row.locator('li.rt-ln input.bulk-check')
        expect(lines).to_have_count(5)
        lines.nth(1).click()
        lines.nth(3).click(modifiers=['Shift'])
        assert [lines.nth(n).is_checked() for n in range(5)] == [False, True, True, True, False]
        expect(selection(page)).to_contain_text('1 rule · 3 lines')
        lines.nth(2).click(modifiers=['Shift'])  # the range takes the state of the box clicked
        assert [lines.nth(n).is_checked() for n in range(5)] == [False, True, False, False, False]
        assert errors == []
    finally:
        context.close()


def test_numbers_being_typed_stay_while_the_open_rules_check_answers(browser, live_server, h):
    """An edit to the open rule triggers a check. Whoever is quicker than that answer keeps what they typed."""
    two_rules(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    held, released = [], []
    page.route('**/api/rules/catalogue/*/check', lambda route: route.continue_() if released else held.append(route))
    try:
        navigate(page, 'rules')
        expect(page.locator('#main .wr')).to_be_visible()
        # Edit the open rule's first line so its 300 ms /check is in flight while Numbers… is opened.
        page.locator('.wr-lines .wr-num').first.click()
        panel = page.locator('.rc-line-panel')
        panel.get_by_label('Maximum', exact=True).fill('6')
        with page.expect_request(lambda asked: asked.url.endswith('/check')):
            panel.get_by_role('button', name='Keep change', exact=True).click()
            page.get_by_role('button', name='Close panel', exact=True).click()
        tick(page, *BOTH)
        selection(page).get_by_role('button', name='Numbers…').click()
        window = page.get_by_role('dialog', name='Numbers')
        window.get_by_label('Max', exact=True).fill('2')
        with page.expect_response(lambda reply: reply.url.endswith('/check')):
            released.append(True)  # Apply asks for a check of its own
            for route in held:
                route.continue_()
        drawn(page)
        expect(window).to_be_visible()
        expect(window.get_by_label('Max', exact=True)).to_have_value('2')
        window.get_by_role('button', name='Apply', exact=True).click()
        expect(propose_button(page, 3)).to_be_visible()
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_numbers_typed_while_somebody_else_changes_the_rule_are_not_sent_over_it(browser, live_server, h):
    """The window stays open under the other person's change. What it wrote was meant for the rule as it was: the page says
    so and keeps it to compare, and only the rule that nobody changed can be proposed."""
    two_rules(h)
    context, page, errors = opened(browser, live_server)
    try:
        tick(page, *BOTH)
        selection(page).get_by_role('button', name='Numbers…').click()
        window = page.get_by_role('dialog', name='Numbers')
        window.get_by_label('Max', exact=True).fill('2')
        replaced(h)  # the first line of Workload limit becomes 7, approved by two other people
        expect(window).to_be_visible()
        expect(window.get_by_label('Max', exact=True)).to_have_value('2')
        window.get_by_role('button', name='Apply', exact=True).click()
        expect(propose_button(page, 3)).to_be_visible()
        # Each step to another rule asks whether a rule has changed since: unsent changes had held that back.
        rules = page.get_by_role('navigation', name='Rules', exact=True)
        rules.get_by_role('button', name=re.compile('^Days in a row,')).click()
        said = page.locator('#main .notice.warning').filter(has_text='Workload limit changed while you were editing')
        expect(said).to_contain_text('Your unsent change is kept to compare; it is not in the rule.')
        rules.get_by_role('button', name=re.compile('^Workload limit,')).click()
        expect(page.locator('.wr-card').first).to_contain_text('7')
        expect(propose_button(page, 1)).to_be_visible()  # Days in a row alone
        assert errors == []
    finally:
        context.close()


def test_a_waiting_rules_box_in_the_side_list_says_why_and_the_arrows_pass_over_it(browser, live_server, h):
    """The held box keeps the Tab stop its checkbox had, shows itself on focus and says why; ↑↓ still go rule to rule."""
    days = two_rules(h)
    h.command('coordinator', 'rule.propose', {'catalogue_id': 'days_in_a_row', 'catalogue_version': 2, 'expected_policy_id': days['id'],
                                              'expected_revision': days['revision'], 'lines': [most(5)], 'reason': 'Waiting fixture',
                                              'acknowledged_overlaps': []})
    context, page, errors = opened(browser, live_server)
    try:
        nav, tip = page.locator('.wr-nav'), page.get_by_role('tooltip')
        rule = nav.locator('.wr-item[data-rule=days_in_a_row]')
        held = nav.locator('.wr-tick').filter(has=page.locator('.wr-item[data-rule=days_in_a_row]'))
        ask, why = held.locator('.check-why'), 'Days in a row already has a change waiting for approval.'
        here = page.url
        keyboard_focus(rule)
        page.keyboard.press('Shift+Tab')
        expect(ask).to_be_focused()
        expect(held.locator('.dt-check-hit')).to_have_css('opacity', '1')  # drawn on focus, as the free boxes are
        expect(tip).to_have_text(why)
        page.keyboard.press('Escape')
        expect(tip).to_have_count(0)
        page.keyboard.press('Enter')
        expect(tip).to_have_text(why)
        expect(held.get_by_role('checkbox')).to_be_disabled()
        expect(nav.locator('input:checked')).to_have_count(0)
        assert page.url == here
        # From the button before it, one arrow reaches the rule itself, not its box.
        keys = nav.locator('button:not(.check-why)').evaluate_all("all => all.map(b => b.dataset.key)")
        keyboard_focus(nav.locator(f'[data-key="{keys[keys.index("rule:days_in_a_row") - 1]}"]'))
        page.keyboard.press('ArrowDown')
        expect(rule).to_be_focused()
        assert errors == []
    finally:
        context.close()
