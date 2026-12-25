"""The Rules list acts on what it shows and says what happened: one refused rule does not hold the others back, Undo of a
batch says its changes are unsent again, a safety limit that stays Mandatory is named, a tick that a search hides is left
out, and Shift-click ticks a range."""
import pytest
from playwright.sync_api import expect

from .rules_support import rules_by_family
from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_rule_catalogue import catalogue_rule, flag, line, selection, set_numbers, weekly
from .test_browser_rules_database import entry

pytestmark = [pytest.mark.browser, pytest.mark.todays_rules]


def most(value):
    return line({'max': {'value': value, 'level': 'mandatory'}})


def on_day(day, value):
    return line({'max': {'value': value, 'level': 'mandatory'}}, note=f'Only day {day}', weekdays=[day])


def two_rules(h):
    flag(h)
    weekly(h)
    return catalogue_rule(h, 'duties_per_month', [most(20)])


def open_proposal(page, changes):
    page.locator('.topbar').get_by_role('button', name=f'Propose {changes} changes', exact=True).click()
    dialog = page.get_by_role('dialog')
    dialog.get_by_label('Reason', exact=True).fill('Lower both limits')
    return dialog


def toast(page, text):
    return page.locator('#toast-tray .toast').filter(has_text=text)


def rule_row(page, name):
    return page.locator('#main li.rt-item').filter(has=page.get_by_role('button', name=name, exact=True))


def set_both(page):
    page.get_by_label('Select all lines shown', exact=True).check()
    set_numbers(page, max=2)


def test_a_refused_rule_does_not_hold_back_the_others(browser, live_server, h):
    monthly = two_rules(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'rules')
        set_both(page)
        dialog = open_proposal(page, 3)
        first, second = ('duties_per_month', 'duties_per_week')
        # Another window proposes one of them after this one was checked.
        lines = monthly['definition']['rule']['lines']
        lines[0]['numbers']['max']['value'] = 9
        h.command('admin', 'rule.propose', {'catalogue_id': first, 'expected_policy_id': monthly['id'],
                  'expected_revision': monthly['revision'], 'lines': lines, 'reason': 'Another window was faster'})
        dialog.get_by_role('button', name='Propose', exact=True).click()
        said = toast(page, '1 of 2 proposed. Not sent, and kept as unsent changes: Duties per month: ')
        expect(said).to_be_visible()
        expect(dialog).to_have_count(0)
        values = lambda rule: [x['numbers']['max']['value'] for x in entry(h, rule)['proposed']['definition']['rule']['lines']]
        assert values(second) == [2, 2]
        assert values(first) == [9]
        # What was not sent is still there to compare, and Undo takes back only what was sent.
        expect(page.locator('#main .notice.warning').filter(has_text='Duties per month changed while you were editing')).to_be_visible()
        said.get_by_role('button', name='Undo', exact=True).click()
        expect(toast(page, 'Proposal withdrawn.')).to_be_visible()
        assert entry(h, second)['proposed'] is None and values(first) == [9]
    finally:
        context.close()


def test_without_a_clear_answer_nothing_more_is_sent(browser, live_server, h):
    two_rules(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'rules')
        set_both(page)
        dialog, sent = open_proposal(page, 3), []

        def busy(route):
            if (route.request.post_data_json or {}).get('kind') != 'rule.propose':
                return route.continue_()
            sent.append(route.request.post_data_json['payload']['catalogue_id'])
            route.fulfill(status=503, json={'error': {'code': 'BUSY_FOR_TEST', 'message': 'The server is busy.'}})
        page.route('**/api/commands', busy)
        asked = []

        def second(request):  # the client asks again for the same rule, never for the next one
            if '"rule.propose"' in (request.post_data or ''):
                asked.append(request)
            return len(asked) == 2
        with page.expect_request(second):
            dialog.get_by_role('button', name='Propose', exact=True).click()
        assert len(set(sent)) == 1, sent
        assert entry(h, 'duties_per_week')['proposed'] is None and entry(h, 'duties_per_month')['proposed'] is None
        expect(toast(page, 'proposed')).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('undone', [False, True])
def test_proposing_again_after_a_stop_sends_only_what_is_left(browser, live_server, h, undone):
    two_rules(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'rules')
        set_both(page)
        dialog, sent = open_proposal(page, 3), []

        def second_waits(route):
            if (route.request.post_data_json or {}).get('kind') != 'rule.propose':
                return route.continue_()
            sent.append(route.request.post_data_json['payload']['catalogue_id'])
            if len(sent) == 2:  # not about this rule: nobody's change is taken now
                return route.fulfill(status=429, json={'error': {'code': 'RATE_LIMITED', 'message': 'Too many requests.'}})
            route.continue_()
        page.route('**/api/commands', second_waits)
        propose = dialog.get_by_role('button', name='Propose', exact=True)
        propose.click()
        expect(dialog).to_contain_text('1 of 2 proposed. Stopped at')
        first = toast(page, 'Rule proposed')  # what was sent has its own Undo
        expect(first).to_be_visible()
        if undone:
            first.get_by_role('button', name='Undo', exact=True).click()
            expect(toast(page, 'Proposal withdrawn')).to_be_visible()
        propose.click()
        # The message counts what its own Undo takes back.
        said = toast(page, 'Proposed 2 rules' if undone else 'Proposed 1 rule (')
        expect(said).to_be_visible()
        expect(toast(page, 'Not sent')).to_have_count(0)
        first_rule, second_rule = sent[:2]
        assert sent[2:] == ([first_rule, second_rule] if undone else [second_rule])
        assert entry(h, first_rule)['proposed'] and entry(h, second_rule)['proposed']
        said.get_by_role('button', name='Undo', exact=True).click()
        expect(toast(page, 'Proposals withdrawn' if undone else 'Proposal withdrawn')).to_be_visible()
        assert entry(h, second_rule)['proposed'] is None and (entry(h, first_rule)['proposed'] is None) is undone
    finally:
        context.close()


def test_undo_of_a_batch_says_its_changes_are_unsent_again(browser, live_server, h):
    two_rules(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'rules')
        set_both(page)
        open_proposal(page, 3).get_by_role('button', name='Propose', exact=True).click()
        toast(page, 'Proposed 2 rules').get_by_role('button', name='Undo', exact=True).click()
        expect(toast(page, 'Proposals withdrawn. The changes are unsent again.')).to_be_visible()
        expect(toast(page, 'previous values')).to_have_count(0)
        expect(page.locator('.topbar').get_by_role('button', name='Propose 3 changes', exact=True)).to_be_visible()
        assert entry(h, 'duties_per_week')['proposed'] is None and entry(h, 'duties_per_month')['proposed'] is None
    finally:
        context.close()


def test_advisory_names_the_safety_limit_that_stays_mandatory(browser, live_server, h):
    flag(h)
    weekly(h)
    catalogue_rule(h, 'rest_between_duties', [line({'min': {'value': 11, 'level': 'mandatory'}})])
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'rules')
        page.get_by_label('Select all lines shown', exact=True).check()
        set_numbers(page, level='Advisory')
        expect(toast(page, 'Rest between duties: 1 line still Mandatory. Safety limits are always Mandatory.')).to_be_visible()
        # The others did change.
        expect(rule_row(page, 'Duties per week')).to_contain_text('2 changes')
        expect(rule_row(page, 'Rest between duties')).not_to_contain_text('change')
    finally:
        context.close()


def test_a_tick_that_a_search_hides_is_left_out_until_it_shows_again(browser, live_server, h):
    flag(h)
    weekly(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'rules')
        page.get_by_label('Select Duties per week', exact=True).check()
        expect(selection(page)).to_contain_text('1 rule · 2 lines')
        search = page.get_by_role('searchbox', name='Search rules')
        search.fill('Return from leave')
        expect(page.locator('li.rt-ln')).to_have_count(1)
        expect(rule_row(page, 'Duties per week').locator('.rt-picked')).to_have_text('1 of 2 selected')
        expect(selection(page)).to_contain_text('1 rule · 1 line · 1 more hidden, left out')
        set_numbers(page, max=2)
        search.fill('')
        expect(selection(page)).to_contain_text('1 rule · 2 lines')
        expect(selection(page)).not_to_contain_text('hidden')
        expect(page.locator('.topbar').get_by_role('button', name='Propose 1 change', exact=True)).to_be_visible()
    finally:
        context.close()


def test_shift_click_ticks_every_line_between(browser, live_server, h):
    flag(h)
    weekly(h, extra_lines=[on_day(n, 4) for n in (1, 2, 3)])
    catalogue_rule(h, 'duties_per_month', [most(20)])
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        rules_by_family(h, page)
        navigate(page, 'rules')
        page.get_by_role('button', name='Duties per week lines', exact=True).click()
        lines = rule_row(page, 'Duties per week').locator('li.rt-ln input.bulk-check')
        expect(lines).to_have_count(5)
        lines.nth(1).click()
        lines.nth(3).click(modifiers=['Shift'])
        assert [lines.nth(n).is_checked() for n in range(5)] == [False, True, True, True, False]
        expect(selection(page)).to_contain_text('1 rule · 3 lines')
        lines.nth(2).click(modifiers=['Shift'])  # the range takes the state of the box clicked
        assert [lines.nth(n).is_checked() for n in range(5)] == [False, True, False, False, False]
        # From an open rule's own box to one of its lines: only the lines up to it.
        page.keyboard.press('Escape')
        own = page.get_by_label('Select Duties per week', exact=True)
        own.click()
        lines.nth(1).click(modifiers=['Shift'])
        assert [lines.nth(n).is_checked() for n in range(5)] == [False, False, True, True, True]
        # From rule to rule: whole rules.
        page.keyboard.press('Escape')
        expect(selection(page)).to_have_count(0)
        boxes = page.locator('#main li.rt-item > .rt-row input.bulk-check')
        rules = boxes.count()
        assert rules > 2  # the seed has a rule of its own
        boxes.first.click()
        boxes.last.click(modifiers=['Shift'])
        expect(selection(page)).to_contain_text(f'{rules} rules')
        expect(page.get_by_label('Select all lines shown', exact=True)).to_be_checked()
    finally:
        context.close()
