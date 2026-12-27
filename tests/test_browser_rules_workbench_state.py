"""What the new Rules page keeps of a view as it was left, what its ticks pick, what Discard leaves, and what it prints."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate  # noqa: F401
from .test_browser_rule_catalogue import _pack_text, flag, rules_action
from .test_browser_rule_catalogue_v2 import line, v2_rule
from .test_browser_rules_workbench import at, cap, opened, view, workload
from .test_rule_catalogue_api import person
from .test_rule_catalogue_conflicts import tag_people

pytestmark = pytest.mark.browser


def low(page):
    """A window lower than the list."""
    page.set_viewport_size({'width': 1440, 'height': 400})


def scroll_to(page, y):
    page.locator('.wr-main').evaluate('(n, y) => { n.scrollTop = y; }', y)
    expect(page.locator('.wr-main')).to_have_js_property('scrollTop', y)
    # The page hears of it with the next frame.
    page.evaluate('() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))')


def test_the_table_keeps_its_open_rules_and_place_until_something_else_is_asked(browser, live_server, h):
    flag(h, legacy=False)
    v2_rule(h, 'days_in_a_row', [line({'max': {'value': 6, 'level': 'mandatory'}})])
    v2_rule(h, 'workload_limit', [cap(5), *(cap(6, where=at('service_ids', s)) for s in h.seed['services']),
                                  *(cap(4, who=person(p)) for p in h.seed['people'])])
    count = 1 + len(h.seed['services']) + len(h.seed['people'])
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules')
    try:
        low(page)
        view(page, 'Table')
        main, lines = page.locator('.wr-main'), page.locator('.rt-ln')
        page.get_by_role('button', name='Workload limit lines', exact=True).click()
        expect(lines).to_have_count(count)
        scroll_to(page, 120)
        # A change to a rule draws the list again.
        page.get_by_role('switch', name='Days in a row on or off', exact=True).evaluate('n => n.click()')
        expect(page.locator('.topbar').get_by_role('button', name='Propose 1 change', exact=True)).to_be_visible()
        expect(lines).to_have_count(count)
        expect(main).to_have_js_property('scrollTop', 120)
        page.reload()
        expect(lines).to_have_count(count)
        expect(main).to_have_js_property('scrollTop', 120)
        navigate(page, 'people')
        expect(page.locator('.wr')).to_have_count(0)
        navigate(page, 'rules')
        expect(lines).to_have_count(count)
        expect(main).to_have_js_property('scrollTop', 120)
        # Opening a rule and coming back is the same place; another view has its own.
        page.get_by_role('button', name='Workload limit', exact=True).evaluate('n => n.click()')
        page.get_by_role('button', name='All rules', exact=True).click()
        expect(main).to_have_js_property('scrollTop', 120)
        view(page, 'Safety')
        view(page, 'Table')
        expect(lines).to_have_count(count)
        expect(main).to_have_js_property('scrollTop', 120)
        # None of it is a change to the view.
        expect(page.locator('.wb-save').get_by_role('button', name=re.compile('^Save'))).to_have_count(0)
        # A search starts at the top, and so does taking it away.
        search = page.get_by_role('searchbox', name='Search rules, people, clinics and tags', exact=True)
        search.fill('Workload limit')
        search.press('Enter')
        expect(page.locator('.rt-item')).to_have_count(1)
        expect(main).to_have_js_property('scrollTop', 0)
        scroll_to(page, 60)
        search.fill('')
        search.press('Enter')
        expect(page.locator('.rt-item')).not_to_have_count(1)
        expect(main).to_have_js_property('scrollTop', 0)
        expect(lines).to_have_count(count)
        page.get_by_role('button', name='Workload limit lines', exact=True).click()
        page.reload()
        expect(page.locator('.rt-item').first).to_be_visible()
        expect(lines).to_have_count(0)
        assert errors == []
    finally:
        context.close()


def test_a_view_saved_under_its_own_name_keeps_the_rules_opened_in_it(browser, live_server, h):
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules')
    try:
        view(page, 'Table')
        page.get_by_role('button', name='Workload limit lines', exact=True).click()
        expect(page.locator('.rt-ln')).to_have_count(5)
        page.get_by_role('button', name=re.compile('^Sort')).first.click()
        page.locator('.wb-panel').get_by_role('button', name=re.compile('^Name')).first.click()
        page.keyboard.press('Escape')
        with page.expect_response(lambda r: r.request.method == 'POST' and 'table_view.create' in (r.request.post_data or '')):
            page.locator('.wb-save').get_by_role('button', name=re.compile('^Save')).first.click()
        expect(page.locator('.wb-save').get_by_role('button', name=re.compile('^Save'))).to_have_count(0)
        expect(page.locator('.rt-ln')).to_have_count(5)
        page.reload()
        expect(page.locator('.rt-ln')).to_have_count(5)
        assert errors == []
    finally:
        context.close()


def test_the_findings_keep_their_wrapped_columns_and_widths(browser, live_server, h):
    flag(h, legacy=False)
    tagged = tag_people(h, 'evening_course', h.seed['people'][:1])
    v2_rule(h, 'workload_limit', [cap(6), cap(4, who=at('category_ids', h.seed['category'])), cap(5, who=at('tags', tagged))])
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules')
    try:
        def findings():
            view(page, 'To settle')
            page.locator('.wr-all').click()
            expect(page.locator('.rt-issues')).to_be_visible()

        findings()
        wrapped, what = page.locator('.rt-issues th.dt-wrap'), page.locator('.rt-issues th[data-col=issue-what]')
        expect(wrapped).to_have_count(0)
        what.locator('.dt-resize').focus()
        page.keyboard.press('ArrowRight')
        width = what.evaluate('n => n.offsetWidth')
        page.locator('.rt-issues thead').get_by_role('button', name='Lines', exact=True).click()
        page.get_by_role('menuitemcheckbox', name='Wrap all columns', exact=True).click()
        expect(wrapped).to_have_count(4)
        page.reload()
        findings()
        expect(wrapped).to_have_count(4)
        expect(what).to_have_js_property('offsetWidth', width)
        navigate(page, 'people')
        expect(page.locator('.wr')).to_have_count(0)
        navigate(page, 'rules')
        findings()
        expect(wrapped).to_have_count(4)
        assert errors == []
    finally:
        context.close()


def test_a_group_s_tick_leaves_out_rules_without_lines(browser, live_server, h):
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules')
    try:
        # Retired data shows once the filter asks for it: the rules that have no lines yet.
        page.evaluate("""() => { const key = Object.keys(localStorage).find(k => k.endsWith('page:wb-rules')), kept = JSON.parse(localStorage[key]);
          kept.drafts.rules = {filter: {match: 'any', conditions: [{field: 'availability', op: 'any', values: ['Empty', 'In use']}]}}; localStorage[key] = JSON.stringify(kept); }""")
        page.reload()
        group = page.get_by_label('Select Not in force', exact=True)
        expect(group).to_be_disabled()
        # Not forced: the check of the open rule draws the list anew, and a forced press gives up on a tick replaced under it.
        for box in page.locator('.wr-nav .wr-tick:has(.wr-group) input:enabled').all():
            box.check()
        bar = page.locator('.selection-bar')
        expect(bar).to_contain_text(re.compile('^.*[1-9] rules · [1-9][0-9]* lines'))
        bar.get_by_role('button', name='Rule on', exact=True).click()
        expect(page.locator('.topbar').get_by_role('button', name='Propose', exact=True)).to_be_disabled()
        assert errors == []
    finally:
        context.close()


def new_line(page, button, who):
    button.click()
    page.get_by_role('combobox', name='Search New line').fill(who)
    page.get_by_role('option', name=re.compile('^' + re.escape(who))).first.click()
    panel = page.locator('.rc-line-panel')
    panel.get_by_label('Maximum', exact=True).fill('4')
    panel.get_by_role('button', name='Keep change', exact=True).click()
    return panel


def test_a_line_just_added_is_ticked_with_its_rule(browser, live_server, h):
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/days_in_a_row')
    try:
        new_line(page, page.get_by_role('button', name='Add a line', exact=True), 'Continuity clinic')
        expect(page.locator('.topbar').get_by_role('button', name='Propose 1 change', exact=True)).to_be_visible()
        # The answer of the line's check draws the side list once more; without `force` the box is found again in it.
        page.get_by_label('Select Days in a row', exact=True).check()
        bar = page.locator('.selection-bar')
        expect(bar).to_contain_text('1 rule · 2 lines')
        expect(bar).not_to_contain_text('hidden')
        assert errors == []
    finally:
        context.close()


@pytest.mark.parametrize('back', ['Discard', 'Undo'])
def test_a_new_line_taken_back_leaves_the_rule_without_a_warning(browser, live_server, h, back):
    flag(h, legacy=False)
    lines = workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules')
    try:
        def take_back():
            if back == 'Undo':
                page.get_by_role('button', name='Undo your last change').click()
            else:
                page.locator('.topbar').get_by_role('button', name='Discard changes').click()
                page.locator('.topbar').get_by_role('button', name='Discard all?').click()
            expect(page.locator('.topbar').get_by_role('button', name='Propose', exact=True)).to_be_disabled()

        view(page, 'Table')
        page.get_by_role('button', name='Days in a row lines', exact=True).click()
        panel = new_line(page, page.get_by_role('button', name='+ New line in Days in a row', exact=True), 'Continuity clinic')
        expect(page).to_have_url(re.compile('#rules/days_in_a_row/'))
        take_back()
        expect(panel).to_have_count(0)
        expect(page).to_have_url(re.compile('#rules/days_in_a_row$'))
        expect(page.locator('.wr-head h2')).to_have_text('Days in a row')
        expect(page.locator('#main')).not_to_contain_text('This line is not available')
        # A line opened by its address closes too.
        navigate(page, f"rules/workload_limit/{lines[0]['id']}")
        panel.get_by_label('Maximum', exact=True).fill('7')
        panel.get_by_role('button', name='Keep change', exact=True).click()
        expect(page.locator('.topbar').get_by_role('button', name='Propose 1 change', exact=True)).to_be_visible()
        take_back()
        expect(page.locator('.wr-head h2')).to_have_text('Workload limit')
        expect(panel).to_have_count(0)
        expect(page).to_have_url(re.compile('#rules/workload_limit$'))
        assert errors == []
    finally:
        context.close()


def test_print_or_export_names_the_open_view_offers_the_saved_ones_and_leaves_a_hidden_group_out(browser, live_server, h):
    flag(h, legacy=False)
    workload(h)
    h.command('coordinator', 'table_view.create', {'table_key': 'rule-tree', 'name': 'Only workload', 'definition': {'q': 'Workload limit'}})
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules')
    try:
        dialog = page.get_by_role('dialog', name='Print or export', exact=True)
        names = dialog.locator('.export-preview .rp-name strong')
        view(page, 'Table')
        rules_action(page, 'Print or export…')
        expect(dialog.locator('.export-title')).to_have_text('Table')
        everything = names.count()
        expect(names.filter(has_text='Days in a row')).to_have_count(1)
        dialog.get_by_label('What', exact=True).select_option(label='Only workload')
        expect(names).to_have_text(['Workload limit'])
        expect(dialog.locator('.export-title')).to_have_text('Only workload')
        page.keyboard.press('Escape')
        # A group the view hides is not printed, and the sheet says so.
        page.get_by_role('button', name=re.compile('^Group')).first.click()
        hide = page.locator('.wb-panel').get_by_role('button', name=re.compile('^Hide (?!all)')).first
        group = hide.get_attribute('aria-label')[len('Hide '):]
        hide.click()
        page.keyboard.press('Escape')
        expect(page.get_by_text('1 group hidden')).to_be_visible()
        rules_action(page, 'Print or export…')
        dialog.get_by_label('What', exact=True).select_option(label='Current view')
        expect(dialog.locator('.export-title')).to_have_text('Table')
        expect(dialog.locator('.export-filters').first).to_contain_text(f'Without {group}')
        assert 0 < names.count() < everything
        text = _pack_text(page, dialog)
        assert text[0] == 'Table'
        assert any(f'Without {group}' in row for row in text)
        assert errors == []
    finally:
        context.close()
