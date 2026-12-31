"""The open rule on the new Rules page with many lines, clashes and an open line: work is counted, never timed."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate  # noqa: F401
from .test_browser_rule_catalogue import duplicate, flag
from .test_browser_rule_catalogue_v2 import line, v2_rule
from .test_browser_rules_catalogue_scale import LINES, big_rule
from .test_browser_rules_workbench import WEEK, at, cap, opened, workload
from .test_rule_catalogue_api import person
from .test_rule_catalogue_conflicts import tag_people

pytestmark = pytest.mark.browser


def shown_line(page, row):
    return page.locator(f'#main .wr-lines [data-row="{row["id"]}"]')


def test_a_thousand_lines_are_drawn_fifty_at_a_time_and_a_change_is_counted_once(browser, live_server, h):
    lines = big_rule(h)['definition']['rule']['lines']
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/duties_per_week')
    try:
        cards = page.locator('.wr-card')
        expect(cards).to_have_count(50)
        page.get_by_role('button', name=f'Show 50 more of {LINES - 50} in Everyone', exact=True).click()
        expect(cards).to_have_count(100)
        expect(cards.nth(50).locator('.wr-num')).to_be_focused()
        # A line far down, opened by its link, is drawn too; so is the next one.
        navigate(page, f"rules/duties_per_week/{lines[899]['id']}")
        panel = page.locator('.rc-line-panel')
        expect(panel).to_contain_text(f'Line 900 of {LINES}')
        expect(shown_line(page, lines[899])).to_be_visible()
        panel.get_by_role('button', name='Next line', exact=True).click()
        expect(panel).to_contain_text(f'Line 901 of {LINES}')
        expect(shown_line(page, lines[900])).to_be_visible()
        assert cards.count() < 110
        # One change compares the lines with the saved ones a few times, not once for each line.
        panel.get_by_label('Note', exact=True).fill('Harbour roster')
        work = page.evaluate("""() => {const keep=[...document.querySelectorAll('.rc-line-panel button')].find(b=>b.textContent.trim()==='Keep change');
            const real=JSON.stringify;let n=0;JSON.stringify=function(...a){n++;return real.apply(this,a);};
            try{keep.click();}finally{JSON.stringify=real;}return n;}""")
        assert work < 30 * LINES, work
        expect(shown_line(page, lines[900])).to_contain_text('Changed')
        page.get_by_role('button', name='Close panel', exact=True).click()
        # Search looks in every line, and a print holds every line.
        page.get_by_role('searchbox', name='Search rules, people, clinics and tags').fill('Harbour')
        expect(page.locator('.wr-lines')).to_contain_text(f'1 line of {LINES} match')
        expect(cards).to_have_count(1)
        page.get_by_role('searchbox', name='Search rules, people, clinics and tags').fill('')
        expect(cards.nth(49)).to_be_visible()
        page.evaluate("dispatchEvent(new Event('beforeprint'))")
        expect(page.locator('#main li.rt-item[data-rule=duties_per_week] li.rt-ln')).to_have_count(LINES)
        page.evaluate("dispatchEvent(new Event('afterprint'))")
        expect(page.locator('#main li.rt-ln')).to_have_count(0)
        assert errors == []
    finally:
        context.close()


def test_the_line_before_and_after_follow_a_sort_and_stay_the_same_at_another_place(browser, live_server, h):
    flag(h, legacy=False)
    lines = [cap(n, who=person(p)) for n, p in zip((8, 9, 7), h.seed['people'])] + [cap(5), cap(6, where=at('service_ids', h.seed['services'][0]))]
    v2_rule(h, 'workload_limit', lines)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        page.get_by_role('button', name=re.compile('^Sort')).first.click()
        page.locator('.wb-panel').get_by_role('button', name='Lines by numbers', exact=True).click()
        numbers = page.get_by_role('region', name='Person', exact=True).locator('.rule-num')
        expect(numbers).to_have_text([re.compile(n) for n in '789'])
        shown_line(page, lines[2]).locator('.wr-num').click()
        panel = page.locator('.rc-line-panel')
        expect(panel).to_contain_text('Line 3 of 5')
        before, following = (panel.get_by_role('button', name=f'{x} line', exact=True) for x in ('Previous', 'Next'))
        expect(following).to_be_enabled()
        # Sorted the other way with the line open, it comes last of these.
        page.locator('.wb-panel').get_by_role('radio').nth(1).click()
        expect(numbers).to_have_text([re.compile(n) for n in '987'])
        page.locator('.wb-panel').get_by_role('button', name='Close', exact=True).click()
        # Turning to another place leaves the line before it as it was.
        page.locator('.wr-place[aria-pressed=false]').click()
        expect(page.locator('.wr-place').last).to_have_attribute('aria-pressed', 'true')
        before.click()
        expect(panel.get_by_label('Maximum', exact=True)).to_have_value('8')
        expect(shown_line(page, lines[0])).to_be_visible()
        # The arrows reach every line, at every place, and stop at the last.
        following.click()
        expect(panel.get_by_label('Maximum', exact=True)).to_have_value('7')
        following.click()
        expect(panel.get_by_label('Maximum', exact=True)).to_have_value('6')
        expect(following).to_be_disabled()
        assert errors == []
    finally:
        context.close()


def test_the_broader_line_named_in_the_panel_is_marked_under_also_counts(browser, live_server, h):
    flag(h, legacy=False)
    lines = [cap(5), cap(6, who=person(h.seed['people'][0]), where=at('service_ids', h.seed['services'][0])),
             cap(4, who=at('category_ids', h.seed['category']))]
    v2_rule(h, 'workload_limit', lines)
    context, page, errors = opened(browser, live_server, 'coordinator', f"rules/workload_limit/{lines[1]['id']}")
    try:
        expect(page.locator('.rc-line-panel .rc-relation')).to_contain_text('line 3')
        expect(page.get_by_role('button', name=re.compile('^Line 3, .*: open$'))).to_have_class(re.compile('is-pointed'))
        page.get_by_role('button', name='Close panel', exact=True).click()
        expect(page.locator('.is-pointed')).to_have_count(0)
        assert errors == []
    finally:
        context.close()


def test_why_two_lines_clash_is_read_with_the_keyboard_while_editing(browser, live_server, h):
    flag(h, legacy=False)
    tagged = tag_people(h, 'evening_course', h.seed['people'][:1])
    lines = [cap(6), cap(4, who=at('category_ids', h.seed['category'])),
             line({'min': {'value': 1, 'level': 'mandatory'}}, **WEEK, who=at('tags', tagged))]
    v2_rule(h, 'workload_limit', lines)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        clash = page.locator('.wr-card').get_by_role('button', name=re.compile('Both apply$'))
        expect(clash).to_have_count(0)
        shown_line(page, lines[2]).locator('.wr-num').click()
        panel = page.locator('.rc-line-panel')
        panel.get_by_label('Maximum', exact=True).fill('5')
        panel.get_by_role('button', name='Keep change', exact=True).click()
        expect(clash).to_have_count(2)
        why = shown_line(page, lines[2]).get_by_role('button', name=re.compile('Both apply$'))
        why.focus()
        page.keyboard.press('Enter')
        dialog = page.get_by_role('dialog', name='Both apply', exact=True)
        expect(dialog).to_contain_text('≤ 4 duties per calendar week')
        dialog.get_by_role('button', name='Show the other line', exact=True).press('Enter')
        expect(panel).to_contain_text('Line 2 of 3')
        expect(panel.get_by_label('Maximum', exact=True)).to_have_value('4')
        assert errors == []
    finally:
        context.close()


def test_safety_lines_that_all_apply_are_named_and_opened(browser, live_server, h):
    flag(h, legacy=False)
    lines = [line({'min': {'value': 1, 'level': 'mandatory'}}),
             line({'min': {'value': 2, 'level': 'mandatory'}}, who=person(h.seed['people'][0]))]
    v2_rule(h, 'team_leads', lines)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/team_leads')
    try:
        card = page.get_by_role('region', name='Lines that apply together', exact=True)
        expect(card).to_contain_text('Team leads has overlapping lines that apply together. Lines 1 and 2.')
        expect(page.get_by_text('Cannot both hold')).to_have_count(0)
        # Nothing to settle: the lines of a safety rule all hold, so the side list does not warn of them.
        expect(page.get_by_role('navigation', name='Rules', exact=True).get_by_role('button', name=re.compile('^Team leads,'))
               .locator('.wr-warn')).to_have_count(0)
        expect(shown_line(page, lines[1]).get_by_role('button', name=re.compile('Rule cannot be met$'))).to_be_visible()
        # One person cannot be two leads: said of the rule in force, with a way to that line.
        bar = page.locator('.rc-checkbar')
        expect(bar).to_contain_text('1 cannot be met with the eligible pool')
        bar.get_by_role('button', name='Show these lines', exact=True).click()
        expect(page.locator('.wr-card')).to_have_count(1)
        card.get_by_role('button', name=re.compile('^Open line 2: ')).click()
        expect(page.locator('.rc-line-panel')).to_contain_text('Line 2 of 2')
        assert errors == []
    finally:
        context.close()


def test_a_line_names_the_line_it_overrides_by_the_number_shown_on_it_beside_a_copy(browser, live_server, h):
    """Every line duplicated, then two of the first ones removed: line 2 is a copy of line 1, and the lines after it keep
    the numbers they show, also in the words of the editor."""
    flag(h, legacy=False)
    tagged = at('tags', tag_people(h, 'evening_course', h.seed['people'][1:2]))
    lines = [cap(4, who=tagged), cap(5), cap(3, who=person(h.seed['people'][0]))]
    v2_rule(h, 'workload_limit', lines)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')

    def numbered(n):
        return page.locator('#main .wr-card').filter(has=page.locator('.wr-no').filter(has_text=re.compile(f'^{n}$')))
    try:
        page.get_by_label('Select Workload limit', exact=True).check()
        duplicate(page)
        page.get_by_role('button', name='Clear selection', exact=True).click()
        panel = page.locator('.rc-line-panel')
        for row, left in ((lines[1], 5), (lines[2], 4)):
            shown_line(page, row).locator('.wr-num').click()  # by its card: a link would ask first, with changes not proposed yet
            expect(panel).to_contain_text(f'of {left + 1}')
            remove = panel.get_by_role('button', name=re.compile('^Remove (this )?line'))
            remove.click()
            remove.click()  # the second press confirms
            expect(page.locator('#main .wr-card')).to_have_count(left)
        expect(numbered(3)).to_contain_text('5')
        numbered(4).locator('.wr-num').click()
        expect(panel).to_contain_text('Line 4 of 4')
        expect(panel.locator('.rc-relation')).to_contain_text('Overrides line 3')
        assert errors == []
    finally:
        context.close()


def _hold_edit_check(page, note='Hold check'):
    """Edit one line and hold its POST /check in flight, returning a callback to release it."""
    lines = page.locator('.wr-lines-in')
    expect(lines.locator('.wr-card')).to_have_count(3)
    lines.locator('.wr-num').first.click()
    panel = page.locator('.rc-line-panel')
    expect(panel.get_by_label('Note', exact=True)).to_be_visible()
    panel.get_by_label('Note', exact=True).fill(note)
    waiting, state = [], {'held': True}

    def answer(route):
        if state['held'] and any(row.get('note') == note for row in route.request.post_data_json.get('lines', [])):
            waiting.append(route)
        else:
            route.continue_()

    def release():
        state['held'] = False
        while waiting:
            waiting.pop(0).continue_()

    page.route('**/check', answer)
    with page.expect_request(lambda req: req.url.endswith('/check')
                             and any(row.get('note') == note for row in req.post_data_json.get('lines', []))):
        panel.get_by_role('button', name='Keep change', exact=True).click()
        page.get_by_role('button', name='Close panel', exact=True).click()
    expect(panel).to_have_count(0)
    return release


@pytest.mark.parametrize('what', ['the box of a rule', 'the number of a line'])
def test_a_press_survives_the_answer_of_the_check(browser, live_server, h, what):
    """A check answers by itself after an edit, and draws its lines and the list of rules anew. A box or a
    number held down just then is still what is pressed when it is let go."""
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        release = _hold_edit_check(page)
        lines = page.locator('.wr-lines-in')
        expect(lines.locator('.wr-card')).to_have_count(3)
        box, number = page.get_by_label('Select Workload limit', exact=True), lines.locator('.wr-num').first
        pressed = box if what == 'the box of a rule' else number
        lines.evaluate("n => n.dataset.drawn = 'before'")
        pressed.hover(force=True)
        page.mouse.down()
        with page.expect_response(lambda reply: reply.url.endswith('/check')) as answer:
            release()
        answer.value.finished()
        page.evaluate('() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))')  # it would be drawn by now
        page.mouse.up()
        if pressed is box:
            expect(box).to_be_checked()
            expect(page.locator('.selection-bar')).to_contain_text('1 rule')
        else:
            expect(page.locator('.rc-line-panel')).to_be_visible()
        expect(lines).not_to_have_attribute('data-drawn', 'before')  # and the answer is drawn after it
        assert errors == []
    finally:
        context.close()


# The parts of each line that touch another one, with the rule's column `width` wide and `digits` in both numbers.
TOUCHING = """([width, digits]) => { document.querySelector('.wr-main').style.width = width + 'px'; const found = [];
    for (const card of document.querySelectorAll('.wr-lines .wr-card')) {
        for (const reach of card.querySelectorAll('.wr-reach')) if (/^\\d+$/.test(reach.textContent)) reach.lastChild.textContent = '8'.repeat(digits);
        card.querySelector('.wr-no').textContent = '8'.repeat(digits);
        const parts = [...card.querySelectorAll('.wr-num, .wr-who .rp, .wr-says > small, .wr-marks > *, .wr-no, .wr-said')].filter(n => n.getBoundingClientRect().width);
        const box = n => n.getBoundingClientRect(), name = n => n.className + ' "' + n.textContent + '"', all = box(card);
        parts.forEach((a, i) => { const p = box(a); if (p.left < all.left || p.right > all.right || p.bottom > all.bottom) found.push(name(a) + ' leaves its card');
            for (const b of parts.slice(i + 1)) { const q = box(b);
                if (Math.min(p.right, q.right) - Math.max(p.left, q.left) > .5 && Math.min(p.bottom, q.bottom) - Math.max(p.top, q.top) > .5) found.push(name(a) + ' over ' + name(b)); } });
    }
    return found; }"""


def test_the_number_of_a_line_has_a_place_of_its_own(browser, live_server, h):
    """It never stands on the count of people nor on anything else of its line: with dates and without, one row or two, up
    to three digits in both, at every width of the rule's column."""
    flag(h, legacy=False)
    tagged = at('tags', tag_people(h, 'evening_course', h.seed['people'][1:3]))
    v2_rule(h, 'workload_limit', [cap(6), cap(5, who=tagged), cap(4, who=person(h.seed['people'][0]), starts_on='2020-01-01', ends_on='2090-03-15'),
                                  cap(3, who=person(h.seed['people'][1]), starts_on='2090-03-01', ends_on='2090-03-15')])
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        cards = page.locator('.wr-lines .wr-card')
        expect(cards).to_have_count(4)
        expect(page.locator('.wr-lines .wr-card .wr-reach').filter(has_text=re.compile(r'^\d+$'))).to_have_count(2)  # who is reached today
        expect(page.locator('.wr-lines .wr-card .wr-reach').filter(has_text='Holds from 15 Mar 2090')).to_have_count(1)
        for width in (1100, 861, 860, 720, 560, 480):
            for digits in (1, 2, 3):
                assert page.evaluate(TOUCHING, [width, digits]) == [], (width, digits)
        assert errors == []
    finally:
        context.close()


def test_help_opened_by_a_key_stays_while_the_check_answers(browser, live_server, h):
    """"About …" pressed with Enter as the check's answer comes in: its words open, stay while the lines are drawn anew, and
    open again after Escape, with the focus where it was. Once, on a busy runner, Enter opened nothing (issue 5410)."""
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        release = _hold_edit_check(page)
        lines, about, tip = page.locator('.wr-lines-in'), page.get_by_role('button', name='About Workload limit', exact=True), page.get_by_role('tooltip')
        expect(lines.locator('.wr-card')).to_have_count(3)
        lines.evaluate("n => n.dataset.drawn = 'before'")
        about.focus()
        page.keyboard.press('Escape')  # the words its focus alone may open
        expect(tip).to_have_count(0)
        release()
        page.keyboard.press('Enter')
        expect(tip).to_have_count(1)
        expect(lines).not_to_have_attribute('data-drawn', 'before')
        expect(tip).to_have_count(1)
        for key in ('Enter', 'Space'):
            page.keyboard.press('Escape')
            expect(tip).to_have_count(0)
            expect(about).to_be_focused()
            page.keyboard.press(key)
            expect(tip).to_have_count(1)
        assert errors == []
    finally:
        context.close()


def test_beside_an_open_panel_a_line_with_dates_and_marks_is_two_rows(browser, live_server, h):
    """At 1440 pixels with "Which rule applies?" open, the marks of a line stand beside its dates and not below them."""
    flag(h, legacy=False)
    tagged = at('tags', tag_people(h, 'evening_course', h.seed['people'][1:3]))
    lines = [cap(6), cap(4, who=tagged, starts_on='2090-03-01', ends_on='2090-03-15')]
    v2_rule(h, 'workload_limit', lines)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        expect(page.get_by_label('Person', exact=True)).to_be_visible()
        row = shown_line(page, lines[1])
        expect(row.locator('.wr-marks')).to_contain_text('Mandatory')
        expect(row.locator('.wr-marks')).to_contain_text('Starts later')
        # Found and measured in one step: the rule check's answer, which comes a moment later, draws the lines anew.
        box = page.evaluate("""id => {const card = document.querySelector(`#main .wr-lines [data-row="${id}"]`);
            const of = s => card.querySelector(s).getBoundingClientRect();
            const [num, who, dates, marks, no] = ['.wr-num', '.wr-who', '.wr-says>small', '.wr-marks', '.wr-no'].map(of);
            return {first: Math.max(num.bottom, who.bottom, no.bottom), dates: [dates.top, dates.bottom, dates.right],
                    marks: [marks.top, marks.bottom, marks.left], top: num.top, whoTop: who.top, whoBottom: who.bottom};}""", lines[1]['id'])
        assert box['whoTop'] < box['top'] + 24 and box['top'] < box['whoBottom'], box  # who stands beside the number
        assert box['dates'][0] >= box['first'] - 1 and box['marks'][0] >= box['first'] - 1, box
        assert box['marks'][0] < box['dates'][1] and box['dates'][0] < box['marks'][1], box  # one row
        assert box['dates'][2] <= box['marks'][2], box
        assert errors == []
    finally:
        context.close()
