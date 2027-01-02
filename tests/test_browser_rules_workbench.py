"""The new Rules page (`?look=new`): the side list, one rule from everyone to one person, clashes settled in place,
staffing as a table, the week, and that drafts, checks, approval and reader rights are today's."""
import datetime as dt
import re

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.rule_catalogue import V2_CATALOGUE_BY_ID

from .browser_seed import seeded
from .conftest import TEST_NOW
from .governance_support import add_department_people
from .test_browser import browser, holding, live_server, navigate, reads_settled, sign_in, wait_until  # noqa: F401
from .test_browser_rule_catalogue import catalogue_rule, flag
from .test_browser_rule_catalogue_v2 import line, v2_rule
from .test_rule_catalogue_api import approve, person, propose
from .test_rule_catalogue_conflicts import tag_people
from .test_rule_damage import alone
from .test_rule_map import U, rule as policy_row

pytestmark = pytest.mark.browser
WEEK = {'measure': 'duties', 'period': {'kind': 'calendar_week'}}


def at(field, *values):
    return {'match': 'all', 'conditions': [{'field': field, 'op': 'any', 'values': list(values)}]}


def cap(n, **more):
    return line({'max': {'value': n, 'level': 'mandatory'}}, **WEEK, **more)


def workload(h):
    """Everyone 5, the demo rank 4 and one person 3 at all clinics; everyone 6 at two clinics each."""
    first, second = h.seed['services'][:2]
    lines = [cap(5), cap(4, who=at('category_ids', h.seed['category'])), cap(3, who=person(h.seed['people'][0])),
             cap(6, where=at('service_ids', first)), cap(6, where=at('service_ids', second))]
    v2_rule(h, 'days_in_a_row', [line({'max': {'value': 6, 'level': 'mandatory'}})])
    v2_rule(h, 'workload_limit', lines)
    return lines


def opened(browser, live_server, role, route, **options):
    context, page = sign_in(browser, live_server, role, {'width': 1440, 'height': 900}, **options)
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    navigate(page, route + '?look=new')
    expect(page.locator('#main .wr')).to_be_visible()
    return context, page, errors


def view(page, name):
    """Open a view by its tab, or from All views when its tab has no room."""
    tab = page.get_by_role('tab', name=re.compile('^' + re.escape(name)))
    if not tab.is_visible():
        page.get_by_role('button', name='All views', exact=True).click()
        page.get_by_role('menuitemradio', name=re.compile('^' + re.escape(name))).click()
    elif tab.get_attribute('aria-selected') != 'true':
        tab.click()
    expect(tab).to_have_attribute('aria-selected', 'true')


def test_a_rule_reads_from_everyone_to_one_person_and_what_else_counts(browser, live_server, h):
    flag(h, legacy=False)
    lines = workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        # What today's page offers in its menu is here too.
        page.get_by_role('button', name='More for Workload limit', exact=True).click()
        expect(page.get_by_role('menuitem', name=re.compile('^Preview impact'))).to_be_visible()
        page.keyboard.press('Escape')
        item = page.get_by_role('navigation', name='Rules', exact=True).get_by_role('button', name=re.compile('^Workload limit,'))
        expect(item).to_have_attribute('aria-current', 'true')
        for level, number in (('Everyone', '5'), ('Group', '4'), ('Person', '3')):
            expect(page.get_by_role('region', name=level, exact=True).locator('.rule-num')).to_contain_text(number)
        # The two clinics say the same, so they are one row beside the numbers for all clinics.
        also = page.locator('.wr-also > li')
        expect(also).to_have_count(1)
        expect(also).to_contain_text('Each of 2 clinics')
        page.locator('.wr-card').filter(has_text='5').first.locator('.wr-num').click()
        panel = page.locator('.rc-line-panel')
        expect(panel.get_by_label('Maximum', exact=True)).to_have_value('5')
        page.get_by_role('button', name='Close panel', exact=True).click()
        # A link to one line opens it at its own place.
        navigate(page, f"rules/workload_limit/{lines[3]['id']}")
        expect(panel.get_by_label('Maximum', exact=True)).to_have_value('6')
        expect(page.locator('.wr-place[aria-pressed=true]')).not_to_have_text('All clinics')
        assert errors == []
    finally:
        context.close()


def test_a_change_is_proposed_from_the_page_and_the_rule_waits_for_an_approver(browser, live_server, h):
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        page.get_by_role('region', name='Everyone', exact=True).locator('.wr-num').click()
        panel = page.locator('.rc-line-panel')
        panel.get_by_label('Maximum', exact=True).fill('7')
        panel.get_by_role('button', name='Keep change', exact=True).click()
        page.get_by_role('button', name='Close panel', exact=True).click()
        expect(page.get_by_role('region', name='Everyone', exact=True).locator('.wr-card')).to_contain_text('Changed')
        expect(page.get_by_role('navigation', name='Rules', exact=True).get_by_role('button', name=re.compile('^Workload limit,'))
               ).to_have_attribute('aria-label', re.compile('1 change not proposed'))
        # Undo takes the change back; making it again stays possible.
        undo = page.get_by_role('button', name='Undo your last change')
        undo.click()
        expect(page.get_by_role('region', name='Everyone', exact=True).locator('.rule-num')).to_contain_text('5')
        expect(undo).to_be_disabled()
        page.get_by_role('region', name='Everyone', exact=True).locator('.wr-num').click()
        panel.get_by_label('Maximum', exact=True).fill('7')
        # Held from here on: Propose shares a check that Keep change already asked for.
        page.route('**/check', lambda route: None)
        panel.get_by_role('button', name='Keep change', exact=True).click()
        page.get_by_role('button', name='Close panel', exact=True).click()
        # A check that takes a while is said on the button, and the page read again never holds the dialog open.
        propose = page.locator('.topbar .button.primary', has=page.locator('.label', has_text='Propose'))
        propose.click()
        expect(page.locator('.topbar')).to_contain_text('Checking…')
        # Leaving a route lets what it still holds go on its way.
        page.unroute('**/check')
        dialog = page.get_by_role('dialog')
        dialog.get_by_label('Reason', exact=True).fill('Synthetic reason')
        page.route('**/api/rules/catalogue?**', lambda route: None)
        dialog.get_by_role('button', name='Propose', exact=True).click()
        expect(page.locator('dialog[open]')).to_have_count(0)
        expect(page.locator('.wr-rule')).to_have_attribute('aria-busy', 'true')
        page.unroute('**/api/rules/catalogue?**')
        expect(page.locator('.rc-waiting')).to_contain_text('waiting for approval')
        expect(page.locator('.rc-waiting')).to_be_focused()
        expect(page.locator('.topbar').get_by_role('button', name='1 waiting')).to_be_visible()
        # The waiting rule cannot be edited; the rule in force still reads 5.
        expect(page.get_by_role('button', name='Add a line', exact=True)).to_have_count(0)
        expect(page.get_by_role('region', name='Everyone', exact=True).locator('.rule-num').first).to_contain_text('5')
        page.locator('.topbar').get_by_role('button', name='1 waiting').click()
        expect(page.get_by_role('tab', name='Waiting for approval')).to_have_attribute('aria-selected', 'true')
        expect(page.locator('.wr-item')).to_have_count(1)
        assert errors == []
    finally:
        context.close()


def test_a_long_name_leaves_the_proposed_number_in_view(browser, live_server, h):
    flag(h, legacy=False)
    who = h.seed['people'][0]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, who).display_name = 'Dr Alexandria-Wilhelmina Featherstonehaugh-Cholmondeley van der Westhuizen'
    everyone, one = cap(5), cap(4, who=person(who))
    rule = v2_rule(h, 'workload_limit', [everyone, one])
    propose(h, 'workload_limit', [everyone, {**one, 'numbers': {'max': {'value': 2, 'level': 'mandatory'}}}],
            revision=rule['revision'], policy_id=rule['id'], catalogue_version=2, acknowledged=[one['id']])
    context, page, errors = opened(browser, live_server, 'approver', 'rules/workload_limit')
    try:
        table = page.locator('.rc-waiting .rc-prop-scroll')
        expect(table).to_contain_text('Dr Alexandria-Wilhelmina')
        number = table.locator('tbody td').nth(3)
        expect(number).to_contain_text('2')
        box, cell = table.bounding_box(), number.bounding_box()
        assert cell['x'] + cell['width'] <= box['x'] + box['width'] + 1, (cell, box)
        assert errors == []
    finally:
        context.close()


def test_a_clash_is_settled_by_choosing_the_number_that_wins(browser, live_server, h):
    flag(h, legacy=False)
    tagged = tag_people(h, 'evening_course', h.seed['people'][:1])
    v2_rule(h, 'workload_limit', [cap(6), cap(4, who=at('category_ids', h.seed['category'])), cap(5, who=at('tags', tagged))])
    attention = h.get('coordinator', '/api/rules/catalogue?version=2')['attention']
    assert 'both' in [x['kind'] for x in attention]
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        card = page.locator('.wr-settle')
        expect(card).to_contain_text('Which wins?')
        expect(card).to_contain_text('Keep both, stricter counts')
        card.get_by_role('button', name=re.compile('^This number wins')).first.click()
        # The other line now leaves these people out, as a change that is still to be proposed.
        expect(card.filter(has_text='Which wins?')).to_have_count(0)
        expect(page.locator('.topbar').get_by_role('button', name='Propose 1 change')).to_be_visible()
        assert errors == []
    finally:
        context.close()


def test_a_wish_never_takes_people_out_of_a_must(browser, live_server, h):
    """Two lines of one tier for the same person: the must can win over the wish, the wish never over the must, and what
    is stored after choosing leaves the must as it was."""
    flag(h, legacy=False)
    tagged = tag_people(h, 'evening_course', h.seed['people'][:1])
    rank = at('category_ids', h.seed['category'])
    wish = line({'max': {'value': 5, 'level': 'high'}}, **WEEK, who=at('tags', tagged))
    v2_rule(h, 'workload_limit', [cap(4, who=rank), wish])
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        card = page.locator('.wr-settle').filter(has_text='Which wins?')
        expect(card).to_contain_text('The mandatory number always counts.')
        expect(card).to_contain_text('Keep both, stricter counts')
        expect(card.get_by_role('button', name=re.compile('^This number wins'))).to_have_count(1)
        card.get_by_role('button', name=re.compile('^This number wins: line 1: ')).click()
        page.locator('.topbar').get_by_role('button', name='Propose 1 change').click()
        dialog = page.get_by_role('dialog')
        dialog.get_by_label('Reason', exact=True).fill('Synthetic reason')
        dialog.get_by_role('button', name='Propose', exact=True).click()
        expect(page.locator('dialog[open]')).to_have_count(0)
        with transaction(h.app.state.engine) as db:
            must, wished = db.query(m.Policy).filter_by(kind='catalogue', status='proposed').one().definition['rule']['lines']
        assert must['who'] == rank and must['numbers']['max'] == {'value': 4, 'level': 'mandatory'}
        assert {'field': 'tags', 'op': 'any', 'values': [tagged]}.items() <= wished['who']['conditions'][0].items()
        assert wished['who']['conditions'][1]['op'] == 'none' and wished['who']['conditions'][1]['field'] == 'category_ids'
        assert errors == []
    finally:
        context.close()


def checks(page):
    """Holds back the server's check of a rule: `held` turned off lets what waits go on, and what follows through."""
    waiting, state = [], {'held': False}

    def answer(route):
        waiting.append(route) if state['held'] else route.continue_()

    def hold(on):
        state['held'] = on
        while not on and waiting:
            waiting.pop(0).continue_()
    page.route('**/check', answer)
    return hold


def edit_open_line(page, change):
    panel = page.locator('.rc-line-panel')
    expect(panel.get_by_label('Note', exact=True)).to_be_visible()
    change(panel)
    panel.get_by_role('button', name='Keep change', exact=True).click()
    page.get_by_role('button', name='Close panel', exact=True).click()


def test_a_number_that_wins_at_several_clinics_leaves_out_the_line_that_has_moved(browser, live_server, h):
    """The same finding at two clinics is settled with one press. The second clinic's line now holds at all clinics: until
    the check has answered there is nothing to press, and then the finding is about the first clinic alone."""
    flag(h, legacy=False)
    tagged = tag_people(h, 'evening_course', h.seed['people'][:1])
    rank, clinics = at('category_ids', h.seed['category']), [at('service_ids', c) for c in h.seed['services'][:2]]
    lines = [cap(n, who=who, where=where) for where in clinics for n, who in ((4, rank), (5, at('tags', tagged)))]
    v2_rule(h, 'workload_limit', lines)
    context, page, errors = opened(browser, live_server, 'coordinator', f'rules/workload_limit/{lines[2]["id"]}')
    try:
        card, hold = page.locator('.wr-settle').filter(has_text='Which wins?'), checks(page)
        wins = card.get_by_role('button', name=re.compile('^This number wins'))
        expect(card).to_contain_text('2 clinics')
        expect(wins).to_have_count(2)

        def anywhere(panel):
            panel.get_by_role('button', name='Filter actions', exact=True).nth(1).click()  # Who has one row, then Where
            page.get_by_role('menuitem', name='Remove', exact=True).click()
        hold(True)
        edit_open_line(page, anywhere)
        expect(card).to_contain_text('Being checked')
        expect(wins).to_have_count(0)
        hold(False)
        expect(wins).to_have_count(2)
        expect(card).not_to_contain_text('2 clinics')
        card.get_by_role('button', name=re.compile('^This number wins: line 2: ')).click()
        page.locator('.topbar').get_by_role('button', name='Propose 2 changes').click()
        dialog = page.get_by_role('dialog')
        dialog.get_by_label('Reason', exact=True).fill('Synthetic reason')
        dialog.get_by_role('button', name='Propose', exact=True).click()
        expect(page.locator('dialog[open]')).to_have_count(0)
        with transaction(h.app.state.engine) as db:
            stored = db.query(m.Policy).filter_by(kind='catalogue', status='proposed').one().definition['rule']['lines']
        assert [c['op'] for c in stored[0]['who']['conditions']] == ['any', 'none']
        assert stored[2]['who'] == rank and not stored[2]['where']
        assert errors == []
    finally:
        context.close()


def test_a_finding_is_settled_only_as_the_check_found_it(browser, live_server, h):
    """Whatever changes in one of its lines, no number can win until the check of the lines as they now stand has answered."""
    flag(h, legacy=False)
    tagged = tag_people(h, 'evening_course', h.seed['people'][:1])
    lines = [cap(4, who=at('category_ids', h.seed['category'])), cap(5, who=at('tags', tagged))]
    v2_rule(h, 'workload_limit', lines)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')

    def number(panel):
        panel.get_by_label('Maximum', exact=True).fill('3')

    def note(panel):
        panel.get_by_label('Note', exact=True).fill('Synthetic note')

    def wish(panel):
        panel.locator('button.rc-strength:not(.is-idle)').locator('visible=true').first.click()
        page.get_by_role('menuitemradio').filter(has_text='Advisory').first.click()

    def last_day(panel):
        until = panel.get_by_role('group', name='Valid', exact=True).get_by_label('Last day (included)', exact=True)
        until.fill('2027-06-30')
        until.press('Tab')

    def friday(panel):
        panel.get_by_role('group', name='Days', exact=True).locator('visible=true').first.get_by_role('button', name='Friday', exact=True).click()
    try:
        card, hold = page.locator('.wr-settle').filter(has_text='Which wins?'), checks(page)
        wins = card.get_by_role('button', name=re.compile('^This number wins'))
        expect(wins).to_have_count(2)
        for of, change, then in ((0, number, 2), (1, note, 2), (0, wish, 1), (1, last_day, 0), (1, friday, None)):
            page.locator(f'''#main .wr-lines [data-row="{lines[of]["id"]}"] .wr-num''').click()  # an address would first ask about the changes made so far
            expect(page.locator('.rc-line-panel').get_by_label('Note', exact=True)).to_be_visible()
            hold(True)
            edit_open_line(page, change)
            expect(card).to_contain_text('Being checked')
            expect(wins).to_have_count(0)
            hold(False)
            expect(page.locator('.wr-settle').filter(has_text='Being checked')).to_have_count(0)
            expect(card).to_have_count(0 if then is None else 1)  # on other days the two lines no longer meet
            expect(wins).to_have_count(then or 0)
        assert errors == []
    finally:
        context.close()


@pytest.mark.parametrize('answer', ['late', 'failing'])
def test_a_line_just_made_for_everyone_never_becomes_a_group(browser, live_server, h, answer):
    """Left out of a line for everyone, a tag's people would make it a line for a group, which takes the mandatory number
    of the third line away from everybody else."""
    flag(h, legacy=False)
    tagged = tag_people(h, 'evening_course', h.seed['people'][:1])
    lines = [line({'session_priority': {'value': value, 'level': level}}, **({'who': who} if who else {})) for value, level, who in (
        (1, 'high', at('category_ids', h.seed['category'])), (4, 'mandatory', at('tags', tagged)), (2, 'mandatory', None))]
    v2_rule(h, 'allocation_order', lines)
    context, page, errors = opened(browser, live_server, 'coordinator', f'rules/allocation_order/{lines[0]["id"]}')
    try:
        card, hold = page.locator('.wr-settle').filter(has_text='Which wins?'), checks(page)
        wins = card.get_by_role('button', name=re.compile('^This number wins'))
        expect(wins).to_have_count(1)
        if answer == 'late':
            hold(True)
        else:
            page.route('**/check', lambda route: route.fulfill(status=503, body='{}'))

        def everyone(panel):
            panel.get_by_role('button', name='Filter actions', exact=True).first.click()
            page.get_by_role('menuitem', name='Remove', exact=True).click()
        edit_open_line(page, everyone)
        expect(card).to_contain_text('Being checked' if answer == 'late' else 'Not checked', timeout=30000)
        expect(wins).to_have_count(0)
        if answer == 'late':
            hold(False)
        else:
            page.unroute_all()
            page.locator('.rc-checkbar').get_by_role('button', name=re.compile('Retry|Try again|Check again')).click()
        expect(card).to_have_count(0)  # a line for everyone and one for a group never tie
        assert errors == []
    finally:
        context.close()


def test_people_a_line_already_leaves_out_stay_left_out(browser, live_server, h):
    """However the line names them: here as one stored value, not as a list."""
    flag(h, legacy=False)
    evening = tag_people(h, 'evening_course', h.seed['people'][:2])
    out = {'field': 'category_ids', 'op': 'none', 'values': [], 'value': {'kind': 'absolute', 'value': [h.seed['trainee_category']]}}
    lines = [cap(4, who={'match': 'all', 'conditions': [*at('tags', evening)['conditions'], out]}), cap(5, who=at('category_ids', h.seed['category']))]
    v2_rule(h, 'workload_limit', lines)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        page.locator('.wr-settle').get_by_role('button', name=re.compile('^This number wins: line 2: ')).click()
        page.locator('.topbar').get_by_role('button', name='Propose 1 change').click()
        dialog = page.get_by_role('dialog')
        dialog.get_by_label('Reason', exact=True).fill('Synthetic reason')
        dialog.get_by_role('button', name='Propose', exact=True).click()
        expect(page.locator('dialog[open]')).to_have_count(0)
        with transaction(h.app.state.engine) as db:
            who = db.query(m.Policy).filter_by(kind='catalogue', status='proposed').one().definition['rule']['lines'][0]['who']
        assert who == {'match': 'all', 'conditions': [*at('tags', evening)['conditions'], out,
                                                          {'field': 'category_ids', 'op': 'none', 'values': [h.seed['category']]}]}
        assert errors == []
    finally:
        context.close()


def test_staffing_for_many_clinics_reads_as_a_table_moved_through_with_the_arrows(browser, live_server, h):
    flag(h, legacy=False)
    kinds = [t['id'] for t in h.get('admin', '/api/catalogues')['assignment_types']][:1]
    clinics = h.seed['services'][:2]
    lines = [line({'min': {'value': 1 + (d == 2 and c == clinics[0]), 'level': 'mandatory'}}, weekdays=[d], where={'match': 'all', 'conditions': [
        {'field': 'service_ids', 'op': 'any', 'values': [c]}, {'field': 'assignment_type_ids', 'op': 'any', 'values': [t]}]})
        for c in clinics for t in kinds for d in (1, 2, 3, 4)]
    v2_rule(h, 'people_per_session', lines)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/people_per_session')
    try:
        table = page.locator('.wr-sheet')
        expect(table.locator('tbody tr')).to_have_count(len(clinics))
        expect(table.locator('.wr-cell:not(.wr-add)')).to_have_count(len(lines))
        # The table needs the width: the right side is a strip of icons until one is pressed.
        expect(page.locator('.wr-side')).to_have_class(re.compile('is-rail'))
        # Only icons are left there: the open part keeps its name, for a reader and as a tip.
        expect(page.locator('.wr-side').get_by_role('button', name='Which rule applies?', exact=True)).to_have_attribute('data-tip', 'Which rule applies?')
        cells = table.locator('tbody button[tabindex="0"]')
        expect(cells).to_have_count(1)
        cells.focus()
        page.keyboard.press('ArrowRight')
        assert page.evaluate("document.activeElement.closest('td').cellIndex") == 2
        page.keyboard.press('Enter')
        expect(page.locator('.rc-line-panel')).to_be_visible()
        assert errors == []
    finally:
        context.close()


def test_which_rule_applies_marks_the_line_that_holds_and_a_reader_cannot_edit(browser, live_server, h):
    flag(h, legacy=False)
    workload(h)
    who = h.seed['people'][0]
    context, page, errors = opened(browser, live_server, 'auditor', 'rules/workload_limit')
    try:
        side = page.get_by_role('complementary', name='Beside the rule')
        side.locator('select').first.evaluate(
            "(s, id) => { s.value = id; s.dispatchEvent(new Event('change', {bubbles: true})); }", who)
        expect(side.locator('.wr-applies')).to_contain_text('Workload limit')
        expect(page.get_by_role('region', name='Person', exact=True).locator('.wr-card')).to_have_class(re.compile('is-wins'))
        expect(page.locator('#main .wr input[type=checkbox]')).to_have_count(0)
        expect(page.locator('.topbar').get_by_role('button', name=re.compile('Propose|Add rule'))).to_have_count(0)
        for name in ('Table', 'Week map', 'To settle', 'All rules'):
            view(page, name)
        assert errors == []
    finally:
        context.close()


def test_the_side_list_is_grouped_filtered_sorted_and_saved_as_a_view(browser, live_server, h):
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        names, panel = page.locator('.wr-nav .wr-item-name'), page.locator('.wb-panel')
        expect(names).to_have_count(3)
        page.get_by_role('button', name=re.compile('^Group')).click()
        panel.get_by_role('radio', name='Family').click()
        families = page.locator('.wr-group')
        expect(families).to_have_count(3)
        first = families.first.inner_text().strip()
        panel.get_by_role('button', name=f'Hide {first}').click()
        expect(names).to_have_count(2)
        strip = page.locator('.wb-strip')
        expect(strip).to_contain_text('2 of 3 rules')
        strip.get_by_role('button', name='Show all').click()
        expect(names).to_have_count(3)

        panel.get_by_role('radio', name='None').click()
        page.get_by_role('button', name=re.compile('^Sort')).first.click()
        panel.get_by_role('button', name='Lines', exact=True).click()
        panel.get_by_role('radio', name='Many').click()
        expect(names.first).to_have_text('Workload limit')
        page.locator('.wb-tools').get_by_role('button', name='Save', exact=True).click()
        expect(page.locator('.wb-tools').get_by_role('button', name='Save', exact=True)).to_have_count(0)
        page.keyboard.press('Escape')

        page.get_by_label('Search rules, people, clinics and tags').fill('days in')
        expect(names).to_have_text(['Days in a row'])
        expect(strip).to_contain_text('1 of 3 rules')
        strip.get_by_role('button', name='Show all').click()
        expect(names).to_have_count(3)
        assert errors == []
        page.reload()
        expect(names.first).to_have_text('Workload limit')
        expect(page.locator('.wr-group')).to_have_count(0)
    finally:
        context.close()


def test_a_search_redraws_the_open_rule_only_when_other_lines_of_it_match(browser, live_server, h):
    """And never what stands beside it: a hundred lines, or a choice of everybody, drawn for each letter typed was felt."""
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        who = next(p['display_name'] for p in h.get('coordinator', '/api/directory')['people'] if p['id'] == h.seed['people'][0])
        search, lines = page.get_by_label('Search rules, people, clinics and tags'), page.locator('.wr-lines-in')
        names, strip = page.locator('.wr-nav .wr-item-name'), page.locator('.wb-strip')
        cards = lines.locator('.wr-card')
        # Opening a saved rule on the new Rules page sends no /check, so no late check answer redraws the lines.
        checked = []
        page.on('request', lambda req: req.url.endswith('/check') and checked.append(req.url))
        expect(cards).to_have_count(3)
        lines.evaluate("n => n.dataset.drawn = 'first'")
        beside = page.locator('.wr-side-body')
        beside.evaluate("n => n.dataset.drawn = 'first'")
        search.fill('workload limit')
        expect(names).to_have_text(['Workload limit'])
        search.fill('days in')
        expect(names).to_have_text(['Days in a row'])
        expect(lines).to_have_attribute('data-drawn', 'first')
        expect(beside).to_have_attribute('data-drawn', 'first')

        person = page.get_by_role('region', name='Person', exact=True).locator('.wr-card')
        search.fill(who)
        expect(lines).to_contain_text('1 line of 5 match')
        expect(cards).to_have_count(1)
        expect(person).to_have_count(1)
        expect(beside).to_have_attribute('data-drawn', 'first')
        strip.get_by_role('button', name='Show all').click()
        expect(cards).to_have_count(3)
        assert checked == []
        assert errors == []
    finally:
        context.close()


def test_an_open_change_is_asked_about_before_another_view_and_folding_changes_no_view(browser, live_server, h):
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        page.locator('.wr-group').first.click()
        expect(page.locator('.wr-group').first).to_have_attribute('aria-expanded', 'false')
        expect(page.locator('.wb-tools').get_by_role('button', name='Save', exact=True)).to_have_count(0)

        page.locator('.wr-card').filter(has_text='5').first.locator('.wr-num').click()
        number = page.locator('.rc-line-panel').get_by_label('Maximum', exact=True)
        number.fill('2')
        page.get_by_role('tab', name=re.compile('^To settle')).click()
        expect(page.get_by_role('tab', name=re.compile('^All rules'))).to_have_attribute('aria-selected', 'true')
        expect(number).to_have_value('2')
        page.get_by_role('button', name='Discard changes', exact=True).last.click()
        expect(page.get_by_role('tab', name=re.compile('^To settle'))).to_have_attribute('aria-selected', 'true')
        assert errors == []
    finally:
        context.close()


def test_preferred_people_read_by_place_the_highest_first(browser, live_server, h):
    flag(h, legacy=False)
    people, (first, second) = h.seed['people'][:3], h.seed['services'][:2]
    def choice(n, who, service):
        return line({'priority': {'value': n, 'level': 'medium'}}, who=person(who), where=at('service_ids', service))
    v2_rule(h, 'preferences', [choice(1, people[0], first), choice(7, people[1], first), choice(-2, people[2], first), choice(3, people[0], second)])
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/preferences')
    try:
        rows = page.locator('.wr-sheet.is-order tbody tr')
        expect(rows).to_have_count(2)
        found = page.locator('.wr-sheet.is-order td').evaluate_all("cells => cells.map(c => [...c.querySelectorAll('.wr-choice b')].map(b => Number(b.textContent)))")
        assert sorted(found, key=len) == [[3], [7, 1, -2]]
        expect(page.get_by_text('Higher is chosen first; below 0 is avoided')).to_be_visible()
        assert errors == []
    finally:
        context.close()


def test_the_new_page_opens_by_default_and_today_s_when_asked_and_on_a_phone(browser, live_server, h):
    flag(h, legacy=False)
    workload(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        new = page.locator('#main .wr')
        navigate(page, 'rules')
        expect(new).to_be_visible()
        # Today's look stays chosen in this browser until the new one is asked for again.
        for look, is_new in (('?look=today', False), ('', False), ('?look=new', True), ('', True)):
            navigate(page, 'home')
            navigate(page, 'rules' + look)
            expect(new).to_have_count(1 if is_new else 0)
            expect(new if is_new else page.locator('#main .rt')).to_be_visible()
    finally:
        context.close()
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 390, 'height': 844})
    try:
        navigate(page, 'rules')
        expect(page.locator('#main .rt')).to_be_visible()
        expect(page.locator('#main .wr')).to_have_count(0)
    finally:
        context.close()


def test_keyboard_column_resize_keeps_separator_aria_width_in_sync(
    browser, live_server, h
):
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(
        browser, live_server, 'coordinator', 'rules/workload_limit'
    )
    try:
        splitter = page.locator('.wr-split.is-nav')
        expect(splitter).to_have_attribute('aria-valuenow', '224')
        splitter.focus()
        page.keyboard.press('ArrowRight')
        expect(splitter).to_have_attribute('aria-valuenow', '240')
        expect(page.locator('.wr')).to_have_attribute(
            'style', re.compile(r'--wr-nav:\s*240px')
        )
        splitter.press('Home')
        expect(splitter).to_have_attribute('aria-valuenow', '56')
        assert errors == []
    finally:
        context.close()


def test_catalogue_v2_deep_link_stays_in_new_workbench(browser, live_server, h):
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(
        browser, live_server, 'coordinator', 'rules/workload_limit'
    )
    try:
        navigate(page, 'rules/workload_limit?look=new')
        expect(page.locator('#main .wr')).to_be_visible()
        expect(page.locator('.wr-head h2')).to_have_text('Workload limit')
        navigate(page, 'rules/workload_limit?look=today')
        expect(page.locator('#main .wr')).to_have_count(0)
        expect(page.locator('#main .rc-crumb h2')).to_have_text('Workload limit')
        expect(page.locator('#main table.dt-table')).to_be_visible()
        navigate(page, 'rules/workload_limit?look=new')
        expect(page.locator('#main .wr')).to_be_visible()
        expect(page.locator('.wr-head h2')).to_have_text('Workload limit')
        assert errors == []
    finally:
        context.close()


def test_week_map_shows_dated_line_ended_earlier_in_the_week(
    browser, live_server, h
):
    flag(h, legacy=False)
    who = h.seed['people'][0]
    day = dt.date.fromisoformat(TEST_NOW[:10])
    # Today is Saturday; Tue-Thu ended yesterday (exclusive ends_on = Fri).
    dated = line(
        {'max': {'value': 2, 'level': 'mandatory'}},
        starts_on=str(day - dt.timedelta(days=4)),
        ends_on=str(day - dt.timedelta(days=1)),
    )
    rule = v2_rule(h, 'weekends_in_a_row', [dated])
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Policy, rule['id']).starts_on = dt.date(2020, 1, 1)
    choose = (
        "(s, id) => { s.value = id;"
        " s.dispatchEvent(new Event('change', {bubbles: true})); }"
    )
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules')
    try:
        view(page, 'Week map')
        page.locator('.wr-week').get_by_role(
            'radio', name='A person', exact=True
        ).click()
        page.locator('.wr-week select').evaluate(choose, who)
        side = page.locator('.wr-week-side')
        item = side.get_by_role(
            'button', name=re.compile('^Weekends in a row')
        )
        expect(item).to_be_visible()
        expect(item.locator('.wr-week-on')).to_have_text('Tue, Wed, Thu')
        assert errors == []
    finally:
        context.close()


def test_week_map_shows_older_rules_for_person_only_and_hides_zero_line_rules(
    browser, live_server, h
):
    flag(h, legacy=False)
    who, other = h.seed['people'][:2]
    first, second = h.seed['services'][:2]
    older = h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'day'})
    # Scoped to another person and the second clinic so only the older rule
    # holds for `who`, and this catalogue rule has 0 lines at `first` clinic.
    scoped = catalogue_rule(
        h,
        'duties_per_week',
        [
            line(
                {'max': {'value': 4, 'level': 'mandatory'}},
                who=person(other),
                where=at('service_ids', second),
            )
        ],
    )
    with transaction(h.app.state.engine, write=True) as db:
        for policy in db.scalars(
            select(m.Policy).where(
                m.Policy.department_id == h.seed['department_id']
            )
        ):
            if policy.id in (older['id'], scoped['id']):
                policy.starts_on = dt.date(2020, 1, 1)
            else:
                policy.status = 'retired'
                policy.active = False
    choose = (
        "(s, id) => { s.value = id;"
        " s.dispatchEvent(new Event('change', {bubbles: true})); }"
    )
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules')
    try:
        view(page, 'Week map')
        page.locator('.wr-week').get_by_role(
            'radio', name='A person', exact=True
        ).click()
        page.locator('.wr-week select').evaluate(choose, who)
        side = page.locator('.wr-week-side')
        expect(
            side.get_by_role('heading', name='Older rules', exact=True)
        ).to_be_visible()
        expect(
            side.get_by_role(
                'button', name=re.compile('^' + re.escape(older['name']))
            )
        ).to_be_visible()
        expect(side).not_to_contain_text('No rule shown reaches here')
        # Switching to A clinic hides Older rules and hides 0-line rules.
        page.locator('.wr-week').get_by_role(
            'radio', name='A clinic', exact=True
        ).click()
        page.locator(f'[data-key="clinic:{first}"]').click()
        expect(
            side.get_by_role('heading', name='Older rules', exact=True)
        ).to_have_count(0)
        expect(
            side.get_by_role('button', name=re.compile('^Duties per week'))
        ).to_have_count(0)
        expect(side).to_contain_text('No rule shown reaches here')
        page.locator(f'[data-key="clinic:{second}"]').click()
        expect(
            side.get_by_role('heading', name='Older rules', exact=True)
        ).to_have_count(0)
        expect(
            side.get_by_role('button', name=re.compile('^Duties per week'))
        ).to_be_visible()
        assert errors == []
    finally:
        context.close()


def test_bidi_isolates_arabic_person_clinic_and_rule_titles(
    browser, live_server, h
):
    flag(h, legacy=False)
    who, clinic = h.seed['people'][0], h.seed['services'][0]
    ar_person = 'د. سارة العتيبي'
    ar_clinic = 'عيادة الطوارئ'
    ar_rule = 'حد المناوبات الأسبوعي'
    older = h.policy({'kind': 'max_duties', 'maximum': 4, 'window': 'week'})
    scoped = catalogue_rule(
        h,
        'duties_per_week',
        [
            line(
                {'max': {'value': 3, 'level': 'mandatory'}},
                who=person(who),
                where=at('service_ids', clinic),
            )
        ],
    )
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, who).display_name = ar_person
        db.get(m.Service, clinic).name = ar_clinic
        db.get(m.Policy, older['id']).name = ar_rule
        for pid in (older['id'], scoped['id']):
            db.get(m.Policy, pid).starts_on = dt.date(2020, 1, 1)
    choose = (
        "(s, id) => { s.value = id;"
        " s.dispatchEvent(new Event('change', {bubbles: true})); }"
    )
    context, page, errors = opened(
        browser, live_server, 'coordinator', 'rules/duties_per_week'
    )
    try:
        expect(
            page.locator('.wr-nav .wr-item-name bdi', has_text=ar_rule)
        ).to_have_count(1)
        side = page.get_by_role('complementary', name='Beside the rule')
        side.locator('select').first.evaluate(choose, who)
        expect(page.locator('.wr-wins bdi')).to_have_text(ar_person)
        expect(
            side.locator('.wr-applies-where bdi', has_text=ar_clinic)
        ).to_be_visible()
        view(page, 'Week map')
        page.locator('.wr-week').get_by_role(
            'radio', name='A person', exact=True
        ).click()
        page.locator('.wr-week select').evaluate(choose, who)
        week_side = page.locator('.wr-week-side')
        expect(
            week_side.locator('.wr-item-name bdi', has_text=ar_rule)
        ).to_be_visible()
        expect(
            week_side.locator('.wr-item-name bdi', has_text='Duties per week')
        ).to_be_visible()
        assert errors == []
    finally:
        context.close()


@pytest.mark.parametrize('legacy', [True, False], ids=['first-catalogue', 'current-catalogue'])
def test_every_view_opens_for_either_catalogue_and_old_addresses_find_their_rule(browser, live_server, h, legacy):
    flag(h, legacy=legacy)
    if not legacy:
        workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules')
    try:
        expect(page.locator('.wr-item').first).to_be_visible()
        for name in ('To settle', 'Safety', 'Advisory and targets', 'Waiting for approval', 'Recently changed', 'Table', 'Week map', 'All rules'):
            view(page, name)
            expect(page.locator('.wr-main')).not_to_be_empty()
        if not legacy:
            page.evaluate("location.hash = 'rules/duties_per_week'")
            expect(page).to_have_url(re.compile('#rules/workload_limit'))
            expect(page.locator('.wr-head h2')).to_have_text('Workload limit')
        assert errors == []
    finally:
        context.close()


def test_rules_are_ticked_in_the_side_list_and_one_undo_takes_a_change_to_all_of_them_back(browser, live_server, h):
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        bar, undo = page.locator('.selection-bar'), page.get_by_role('button', name='Undo your last change')
        for name in ('Workload limit', 'Days in a row'):
            page.get_by_label(f'Select {name}', exact=True).check()
        expect(bar).to_contain_text('2 rules')
        bar.get_by_role('button', name='Rule off', exact=True).click()
        expect(page.locator('.wr-item.is-off')).to_have_count(2)
        undo.click()
        expect(page.locator('.wr-item.is-off')).to_have_count(0)
        expect(undo).to_be_disabled()
        # Ticks belong to the view they were made in: another view starts with none, and so does this one again.
        expect(bar).to_be_visible()
        view(page, 'Safety')
        expect(bar).to_be_hidden()
        view(page, 'All rules')
        expect(page.locator('.wr-nav input:checked')).to_have_count(0)
        assert errors == []
    finally:
        context.close()


def test_select_all_leaves_out_the_rules_of_a_hidden_group(browser, live_server, h):
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules')
    try:
        view(page, 'Table')
        every = page.get_by_label('Select all lines shown', exact=True)
        every.check()
        bar = page.locator('.selection-bar')
        expect(bar).to_contain_text('3 rules · 7 lines')
        every.uncheck()
        page.get_by_role('button', name=re.compile('^Group')).first.click()
        page.locator('.wb-panel').get_by_role('button', name=re.compile('^Hide (?!all)')).first.click()
        page.keyboard.press('Escape')
        expect(page.get_by_text('1 group hidden')).to_be_visible()
        every.check()
        expect(bar).to_be_visible()
        expect(bar).not_to_contain_text('3 rules')
        expect(bar).not_to_contain_text('hidden')
        # Shown again, the group comes back without a tick.
        page.get_by_text('1 group hidden').click()
        expect(every).to_have_js_property('indeterminate', True)
        assert errors == []
    finally:
        context.close()


def test_a_line_says_when_it_ends_and_a_sort_by_lines_holds_in_the_open_rule(browser, live_server, h):
    flag(h, legacy=False)
    day = dt.date.fromisoformat(TEST_NOW[:10])
    v2_rule(h, 'workload_limit', [
        cap(5), cap(9, who=person(h.seed['people'][0]), ends_on=str(day + dt.timedelta(days=6))),
        cap(7, who=person(h.seed['people'][1])), cap(8, who=person(h.seed['people'][2]), starts_on=str(day - dt.timedelta(days=20)), ends_on=str(day - dt.timedelta(days=9)))])
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        cards = page.locator('.wr-card')
        expect(cards.filter(has_text='9')).to_contain_text(re.compile(r'Ends in \d days'))
        people = page.get_by_role('region', name='Person', exact=True).locator('.rule-num')
        panel = page.locator('.wb-panel')
        page.get_by_role('button', name=re.compile('^Sort')).first.click()
        panel.get_by_role('button', name='Lines by numbers', exact=True).click()
        expect(people).to_have_text([re.compile('7'), re.compile('9')])
        panel.get_by_role('radio').nth(1).click()
        expect(people).to_have_text([re.compile('9'), re.compile('7')])
        assert errors == []
    finally:
        context.close()


def test_an_exception_given_for_an_earlier_version_stays_with_its_rule(browser, live_server, h):
    flag(h, legacy=False)
    rule = v2_rule(h, 'weekends_in_a_row', [line({'max': {'value': 2, 'level': 'mandatory'}})])
    day = dt.date.fromisoformat(TEST_NOW[:10])
    with transaction(h.app.state.engine, write=True) as db:
        stored = db.get(m.Policy, rule['id'])
        stored.definition = {**stored.definition, 'exception_allowed': True}
    h.command('coordinator', 'exception.create', {'policy_id': rule['id'], 'person_id': h.seed['people'][0], 'starts_on': str(day),
                                                  'ends_on': str(day + dt.timedelta(days=9)), 'reason': 'Synthetic exception'})
    approve(h, propose(h, 'weekends_in_a_row', [line({'max': {'value': 1, 'level': 'mandatory'}})], revision=rule['revision'], policy_id=rule['id'], catalogue_version=2)['record'])
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/weekends_in_a_row')
    try:
        page.get_by_role('button', name='Exceptions', exact=True).click()
        card = page.locator('.wr-exception')
        expect(card).to_have_count(1)
        expect(card).to_contain_text('Weekends in a row')
        expect(page.locator('.wr-side-tabs').get_by_role('button', name='Exceptions', exact=True)).to_be_focused()
        assert errors == []
    finally:
        context.close()


def test_a_link_opens_its_view_and_the_keyboard_keeps_its_place(browser, live_server, h):
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules')
    try:
        navigate(page, 'rules?view=safety')
        expect(page.get_by_role('tab', name=re.compile('^Safety'))).to_have_attribute('aria-selected', 'true')
        view(page, 'Table')
        page.locator('.rt-rule-link', has_text='Workload limit').press('Enter')
        back = page.get_by_role('button', name='All rules', exact=True)
        expect(back).to_be_focused()
        back.press('Enter')
        expect(page.get_by_role('tab', name=re.compile('^Table'))).to_be_focused()
        view(page, 'All rules')
        group = page.locator('.wr-group').first
        group.press('Enter')
        expect(group).to_have_attribute('aria-expanded', 'false')
        expect(group).to_be_focused()
        assert errors == []
    finally:
        context.close()


def test_a_message_above_the_page_leaves_the_columns_the_rest_of_the_window(browser, live_server, h):
    flag(h, legacy=False)
    workload(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        page.route('**/api/rules-explained**', lambda route: route.fulfill(status=503, json={'error': {'code': 'UNAVAILABLE', 'message': 'Synthetic'}}))
        page.evaluate("location.hash = 'rules/workload_limit?look=new'")
        expect(page.get_by_text('The list is grouped by family.')).to_be_visible()
        heading, columns = (page.locator(x).bounding_box() for x in ('.wr-head h2', '.wr-cols'))
        assert columns['height'] > 500
        assert heading['y'] > columns['y'] and columns['y'] + columns['height'] < 900
    finally:
        context.close()


def test_a_rule_on_the_week_opens_its_details_beside_it(browser, live_server, h):
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules')
    try:
        view(page, 'Week map')
        page.locator('.wr-week-side').get_by_role('button', name=re.compile('^Workload limit')).click()
        details = page.locator('.dock-panel')
        expect(details.get_by_text('Workload limit').first).to_be_visible()
        expect(page.locator('.wr-week')).to_be_visible()
        details.get_by_role('button', name='Change in Rules').click()
        expect(page.locator('.wr-head h2')).to_have_text('Workload limit')
        assert errors == []
    finally:
        context.close()


def test_undo_of_ones_own_saved_view_leaves_it_ones_own(browser, live_server, h):
    """Save, Undo, then change and save again on the page itself: nobody else changed the view."""
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules')
    try:
        tools, tab = page.locator('.wb-tools'), page.locator('.wb-tab[aria-selected=true]')

        def size(name):
            tools.get_by_role('button', name=re.compile('^View settings')).click()
            panel = page.get_by_role('dialog', name='View settings')
            panel.get_by_role('radiogroup', name='Size').get_by_role('radio', name=name).click()
            page.keyboard.press('Escape')
            tools.get_by_role('button', name='Save', exact=True).click()
            expect(tools.get_by_role('button', name='Save', exact=True)).to_have_count(0)

        messages = page.get_by_role('region', name='Messages')
        size('Small')
        expect(messages.get_by_role('button', name='Undo', exact=True)).to_be_visible()  # saves made before it are undone together
        size('Large')
        messages.locator('.toast').filter(has_text='View updated.').get_by_role('button', name='Undo', exact=True).click()
        tools.get_by_role('button', name=re.compile('^View settings')).click()
        chosen = page.get_by_role('dialog', name='View settings').get_by_role('radiogroup', name='Size')
        expect(chosen.get_by_role('radio', name='Small')).to_have_attribute('aria-checked', 'true')
        page.keyboard.press('Escape')
        expect(tab).not_to_have_accessible_name(re.compile('changed by someone else'))
        size('Large')
        assert errors == []
    finally:
        context.close()


def test_changing_the_line_that_won_says_who_is_left_without_a_mandatory_number(browser, live_server, h):
    """One person has a line of their own and is left out of the line for their rank. Made a wish, that line leaves them with no
    mandatory number: said before Propose, with the line they were left out of one press away, and gone once the change is taken back."""
    flag(h, legacy=False)
    one = h.seed['people'][0]
    ranks = cap(4, who={'match': 'all', 'conditions': [*at('category_ids', h.seed['category'])['conditions'], {'field': 'person_ids', 'op': 'none', 'values': [one]}]})
    own = cap(5, who=at('person_ids', one))
    v2_rule(h, 'workload_limit', [ranks, own])
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        says = page.locator('#main .rc-leaving')
        page.locator(f'''#main .wr-lines [data-row="{own["id"]}"] .wr-num''').click()
        panel = page.locator('.rc-line-panel')
        panel.locator('button.rc-strength:not(.is-idle)').locator('visible=true').first.click()
        page.get_by_role('menuitemradio').filter(has_text='Advisory').first.click()
        panel.get_by_role('button', name='Keep change').click()
        expect(says).to_contain_text('1 person leaves a mandatory line: at most 5')
        expect(says).to_contain_text('then only a wish: at most 5')
        expect(says).to_contain_text('Left out of: at most 4')
        page.locator('.topbar').get_by_role('button', name='Propose 1 change').click()
        dialog = page.get_by_role('dialog').filter(has_text='Reason')
        expect(dialog).to_contain_text('1 person leaves a mandatory line')
        dialog.get_by_role('button', name='Cancel').click()
        says.get_by_role('button', name=re.compile('^Open this line')).click()
        expect(page.locator('.rc-line-panel').get_by_label('Maximum', exact=True)).to_have_value('4')
        assert errors == []
    finally:
        context.close()


def test_a_line_that_an_exception_lifts_is_said_beside_the_rule_and_left_out_of_those_days_of_the_week(browser, live_server, h):
    flag(h, legacy=False)
    who, clinic = h.seed['people'][0], h.seed['services'][0]
    rule = v2_rule(h, 'workload_limit', [line({'max': {'value': 3, 'level': 'mandatory'}}, measure='duties', period={'kind': 'day'}, who=person(who))])
    v2_rule(h, 'days_in_a_row', [line({'max': {'value': 6, 'level': 'mandatory'}})])
    both = {'match': 'all', 'conditions': [*at('service_ids', clinic)['conditions'], *at('assignment_type_ids', h.seed['type'])['conditions']]}
    v2_rule(h, 'people_per_session', [line({'min': {'value': 1, 'level': 'mandatory'}}), line({'min': {'value': 2, 'level': 'mandatory'}}, where=both)])
    h.configure('recurring_series', {'name': 'Synthetic usual session', 'starts_on': '2026-01-01', 'location_id': h.seed['locations'][0],
                'assignment_type_id': h.seed['type'], 'definition': {'timezone': 'Etc/GMT-2', 'anchor': '2026-10-04', 'service_ids': [clinic],
                'days': [{'weekday': 6, 'start_time': '08:00', 'end_time': '12:00'}]}})
    day = dt.date.fromisoformat(TEST_NOW[:10])
    with transaction(h.app.state.engine, write=True) as db:
        for policy in db.scalars(select(m.Policy).where(m.Policy.department_id == h.seed['department_id'])):
            policy.starts_on = dt.date(2020, 1, 1)  # in force for the whole week, not from today on
        stored = db.get(m.Policy, rule['id'])
        stored.definition = {**stored.definition, 'exception_allowed': True}
    asked = h.command('coordinator', 'exception.create', {'policy_id': rule['id'], 'person_id': who, 'starts_on': str(day - dt.timedelta(days=1)),
                      'ends_on': str(day + dt.timedelta(days=2)), 'reason': 'Synthetic exception'})['record']
    h.command('approver', 'exception.approve', {'reason': 'Synthetic exception'}, asked['id'], asked['revision'])
    choose = "(s, id) => { s.value = id; s.dispatchEvent(new Event('change', {bubbles: true})); }"
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        side = page.get_by_role('complementary', name='Beside the rule')
        side.locator('select').first.evaluate(choose, who)
        row = side.locator('.wr-applies li').filter(has_text='Approved exception')
        expect(row.locator('s .rule-num')).to_contain_text('3')
        expect(page.locator('.wr-card').first).not_to_have_class(re.compile('is-wins'))
        view(page, 'Week map')
        reads = []
        page.on('request', lambda r: '/api/policies/applies' in r.url and reads.append(r.url))
        page.locator('.wr-week').get_by_role('radio', name='A person', exact=True).click()
        page.locator('.wr-week select').evaluate(choose, who)
        beside = page.locator('.wr-week-side')
        expect(beside.get_by_role('button', name=re.compile('^Days in a row'))).to_be_visible()
        expect(beside.get_by_role('button', name=re.compile('^Days in a row'))).not_to_contain_text('Sat')  # every day: no days said
        # Today is Saturday: the exception lifts yesterday and today, the last two days of this week.
        expect(beside.get_by_role('button', name=re.compile('^Workload limit'))).to_contain_text('Sun, Mon, Tue, Wed, Thu')
        expect(beside.get_by_role('button', name=re.compile('^Workload limit'))).not_to_contain_text('Sat')
        expect(beside).to_contain_text('Week of ')
        assert len(reads) <= 2 and all('days=7' in url for url in reads)  # one for each person shown
        # The clinic's usual session meets both staffing lines: neither is drawn as the one that holds.
        page.locator('.wr-week').get_by_role('radio', name='A clinic', exact=True).click()
        page.locator(f'[data-key="clinic:{clinic}"]').click()
        block = page.locator('.wr-block').filter(has_text='All clinics')
        expect(block).to_have_accessible_name(re.compile('more than one number'))
        expect(block.locator('b')).to_have_count(0)
        expect(page.locator('.wr-week-grid')).to_contain_text('the rota check decides which one holds')
        assert errors == []
    finally:
        context.close()


@pytest.mark.parametrize('step', ['another rule', 'another view', 'back', 'undo'])
def test_an_open_popover_is_asked_about_before_a_step_on_the_page(browser, live_server, h, step):
    """What waits in a popover for its own button (Numbers…, Settings) is never dropped by a step that stays on the page."""
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    off = page.locator('.wr-item.is-off')
    try:
        if step == 'undo':
            page.get_by_label('Select Workload limit', exact=True).check()
            page.locator('.selection-bar').get_by_role('button', name='Rule off', exact=True).click()
            expect(off).to_have_count(1)
        elif step == 'back':
            view(page, 'Table')
            page.locator('.rt-rule-link', has_text='Workload limit').press('Enter')
        tab = page.get_by_role('tab', name=re.compile('^To settle'))
        press = {'another rule': page.locator('.wr-nav .wr-item').filter(has_text='Days in a row'), 'another view': tab, 'back': page.get_by_role('button', name='All rules', exact=True),
                 'undo': page.get_by_role('button', name='Undo your last change')}[step]
        expect(press).to_be_visible()
        before = page.url
        page.evaluate("""async () => {
          const {popover} = await import(new URL('dom.js', document.querySelector('script[src*="start.js"]').src).href);
          const box = document.createElement('input'); box.setAttribute('aria-label', 'Waiting number');
          popover(document.querySelector('.wr-rule button'), panel => panel.append(box), {label: 'Waiting', edits: true});}""")
        waiting = page.get_by_role('dialog', name='Waiting', exact=True)
        number = waiting.get_by_label('Waiting number')
        number.fill('7')
        press.click()
        expect(waiting.locator('.unsaved-bar')).to_be_visible()
        expect(number).to_have_value('7')
        assert page.url == before and off.count() == (step == 'undo')  # nothing has moved behind the question
        if step == 'another view':
            expect(tab).to_have_attribute('aria-selected', 'false')
        waiting.get_by_role('button', name='Discard changes', exact=True).click()
        expect(waiting).to_have_count(0)
        if step == 'undo':
            expect(off).to_have_count(0)
        elif step == 'another view':
            expect(tab).to_have_attribute('aria-selected', 'true')
        else:
            expect(page).not_to_have_url(before)
        assert errors == []
    finally:
        context.close()


def test_typing_in_rules_search_patches_nav_in_place_without_toolbar_reflow_or_lost_focus(browser, live_server, h):
    """#5293: Typing in Rules search preserves search parity (catalogue rules, multi-line person hits, older-form
    rules, empty state, and clearing), keeps focus and keyboard navigation intact, and avoids toolbar fit()
    getBoundingClientRect reads and full .wr-nav teardown/rebuild."""
    flag(h, legacy=False)
    workload(h)
    v2_rule(h, 'team_leads', [line({'min': {'value': 1, 'level': 'mandatory'}})])
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        nav = page.locator('.wr-nav')
        search = page.get_by_role('searchbox', name='Search rules, people, clinics and tags', exact=True)
        expect(nav.locator('.wr-item[data-rule="workload_limit"]')).to_be_visible()
        initial_count = nav.locator('.wr-item').count()
        assert initial_count >= 3, initial_count
        # The tabs are fitted when the page is first laid out and when their font arrives: both before typing is counted.
        page.evaluate("() => document.fonts.ready.then(() => true)")
        reads_settled(page)
        page.evaluate("""() => {
            const nav = document.querySelector('.wr-nav');
            const tabs = document.querySelector('.wb-tabs');
            const wl = nav.querySelector('.wr-item[data-rule="workload_limit"]');
            wl.dataset.kept = 'yes';
            window.__perf = { navReplaces: 0, tabRects: 0, navAdded: 0, navRemoved: 0 };
            const origReplace = nav.replaceChildren.bind(nav);
            nav.replaceChildren = (...a) => { window.__perf.navReplaces++; return origReplace(...a); };
            const origRect = Element.prototype.getBoundingClientRect;
            Element.prototype.getBoundingClientRect = function() {
                if (tabs && (this === tabs || tabs.contains(this))) window.__perf.tabRects++;
                return origRect.call(this);
            };
            window.__perfObs = new MutationObserver(records => {
                for (const r of records) {
                    window.__perf.navAdded += r.addedNodes.length;
                    window.__perf.navRemoved += r.removedNodes.length;
                }
            });
            window.__perfObs.observe(nav, { childList: true, subtree: true });
        }""")

        search.click()
        page.keyboard.type('workload limit')
        expect(search).to_be_focused()
        expect(nav.locator('.wr-item-name')).to_have_text(['Workload limit'])
        expect(nav.locator('.wr-item[data-rule="workload_limit"]')).to_have_attribute('aria-current', 'true')
        # Strict CSP: no inline style attributes added on search, and zero extra attributes on #schedule-view.
        stats = page.evaluate("""() => {
            const wl = document.querySelector('.wr-nav .wr-item[data-rule="workload_limit"]');
            const sv = document.querySelector('#schedule-view');
            return {
                ...window.__perf,
                wlKept: !!wl && wl.dataset.kept === 'yes',
                scheduleViewAttrs: sv ? sv.getAttributeNames().length : 0,
            };
        }""")
        assert stats['navReplaces'] == 0, stats
        assert stats['tabRects'] == 0, stats
        assert stats['wlKept'] is True, stats
        assert stats['scheduleViewAttrs'] == 0, stats
        # Only non-matching items/sections (and the group's tri-state checkbox when its rule set shrinks) mutated.
        assert stats['navAdded'] <= 2 and stats['navRemoved'] <= initial_count * 2, stats

        # Multi-line person match, empty state, and clearing search.
        person_name = next(p['display_name'] for p in h.get('coordinator', '/api/directory')['people']
                           if p['id'] == h.seed['people'][0])
        search.fill(person_name)
        expect(page.locator('.wr-lines-in')).to_contain_text('1 line of 5 match')
        expect(nav.locator('.wr-item-name')).to_have_text(['Workload limit'])
        expect(search).to_be_focused()
        search.fill('no-such-rule-xyz')
        expect(nav.locator('.wr-item')).to_have_count(0)
        expect(nav).to_contain_text('No rule matches')
        page.get_by_role('button', name='Show all', exact=True).click()
        expect(nav.locator('.wr-item')).to_have_count(initial_count)
        assert page.evaluate("() => document.querySelector('.wr-nav .wr-item[data-rule=\"workload_limit\"]')?.dataset.kept === 'yes'")

        # Keyboard navigation in .wr-nav stays intact after search & clear.
        nav.evaluate("node => node.dir = 'rtl'")
        first_btn = nav.locator('button').first
        first_btn.focus()
        page.keyboard.press('ArrowDown')
        expect(nav.locator('button').nth(1)).to_be_focused()
        expect(nav.locator('button[tabindex="0"]')).to_have_count(1)
        page.keyboard.press('Home')
        expect(first_btn).to_be_focused()

        # Older-form non-catalogue rule search parity on #rules?look=new.
        older = h.policy({'kind': 'min_rest', 'hours': 11})
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Policy, older['id']).name = 'Legacy ward limit'
            org = db.get(m.Organisation, h.seed['organisation_id'])
            if org is not None:
                org.input_revision += 1
        page.reload()
        navigate(page, 'rules?look=new')
        expect(page.locator('#main .wr')).to_be_visible()
        search = page.get_by_role('searchbox', name='Search rules, people, clinics and tags', exact=True)
        expect(page.locator('.wr-nav .wr-item-name', has_text='Legacy ward limit')).to_be_visible()
        search.fill('Legacy ward')
        expect(page.locator('.wr-nav .wr-item-name')).to_have_text(['Legacy ward limit'])
        assert errors == []
    finally:
        context.close()


def test_the_tabs_are_fitted_when_their_font_arrives_and_never_while_typing(browser, live_server, h):
    """A font that comes after the tabs were drawn changes how wide they are. They are measured then, once, and not by
    the letters typed before or after it."""
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    font = re.compile(r'\.woff2')

    def reads():
        return page.evaluate('() => window.__tabRects')

    try:
        with holding(page) as held:
            held.hold(font)
            page.reload(wait_until='commit')  # the page is there without its font
            search = page.get_by_role('searchbox', name='Search rules, people, clinics and tags', exact=True)
            names = page.locator('.wr-nav .wr-item-name')
            expect(names.filter(has_text='Workload limit')).to_be_visible()
            reads_settled(page, held[font])
            assert page.evaluate('() => document.fonts.status') == 'loading'
            page.evaluate("""() => {
                const tabs = document.querySelector('.wb-tabs'), rect = Element.prototype.getBoundingClientRect;
                window.__tabRects = 0;
                Element.prototype.getBoundingClientRect = function() {
                    if (tabs.contains(this)) window.__tabRects++;
                    return rect.call(this);
                };
            }""")
            search.click()
            page.keyboard.type('workload limit')
            expect(names).to_have_text(['Workload limit'])
            assert reads() == 0
        page.evaluate('() => document.fonts.ready.then(() => true)')
        wait_until(page, lambda: reads() > 0, 'the tabs were not fitted to their font')
        fitted = reads()
        page.keyboard.type(' nowhere')
        expect(names).to_have_count(0)
        assert reads() == fitted
        assert errors == []
    finally:
        context.close()


def _typing_policies(seed, people, second_type):
    """Keep the 24 catalogue kinds from #5293, with 12 lines each and 17 extra on the linked rule."""
    first = seed['type']
    needs = {'type_order': [first, second_type], 'from_type_ids': [first], 'assignment_type_ids': [first],
             'run_days': 2, 'from_location_id': seed['locations'][0], 'to_location_id': seed['locations'][1],
             'mode': 'together', 'person_ids': people[:2], 'service_id': seed['services'][0],
             'from_type_id': first, 'to_type_id': second_type, 'from_start': '08:00', 'to_start': '11:00'}
    policies = []
    for key in ('team_leads', 'handover_overlap', 'people_per_session', 'supervision', 'spread_evenly',
                'supervision_continuity', 'absence_closure', 'workload_limit', 'days_in_a_row', 'days_off_together',
                'weekends_in_a_row', 'weekend_shape', 'shift_order', 'duty_spacing', 'consecutive_duty_days',
                'rest_after_duty_run', 'rest_after_series', 'travel_between_places', 'together_apart',
                'duty_alternation', 'companion_cover', 'allocation_order', 'preferences', 'fair_share'):
        entry = V2_CATALOGUE_BY_ID[key]
        settings = {**entry['default_settings'],
                    **{kind: {field: needs[field] for field in fields} for kind, fields in entry['needs'].items()}}
        if key == 'companion_cover':
            settings['minimum_cover'] = {'when_person_ids': seed['people'][:1]}
        numbers = {name: {**slot, 'value': 2 if name != 'apply' and slot['value'] is None else slot['value']}
                   for name, slot in entry['default_line']['numbers'].items()}
        linked = key == 'workload_limit'
        lines = [{**entry['default_line'], 'numbers': numbers, 'id': U(f'{key} {i}'),
                  'who': person(people[i if linked else i + 1]),
                  'note': 'Bay' if key == 'days_in_a_row' and i == 0 else 'Bar' if i == 1 else ''}
                 for i in range(29 if linked else 12)]
        catalogue = {'kind': 'catalogue', 'catalogue_version': 2, 'id': key, 'settings': settings, 'lines': lines}
        policies.append(policy_row({'workspace': seed}, entry['name'], catalogue))
    return policies


@seeded
def _typing_department(h, older):
    from .test_backend_reads_scale import insert_read_policies

    flag(h, legacy=False)
    alone(h)  # retire the demo Fair share rule in both departments
    seed = h.seed
    # Each two-letter prefix has more matches, so a final assertion cannot pass on a pending debounce.
    names = ['Ash', 'Asa', 'Eli'] + [f'Synthetic clinician {i}' for i in range(150 - len(seed['people']) - 3)]
    extra = [m.Person(organisation_id=seed['organisation_id'], display_name=name) for name in names]
    with transaction(h.app.state.engine, write=True) as db:
        add_department_people(h, db, extra)
        people = [p.id for p in extra]
        db.add_all(m.Membership(department_id=seed['department_id'], person_id=p, category_id=seed['category'],
                                starts_on=dt.date(2020, 1, 1)) for p in people)
    if older:
        names = ['Ash', 'Asa', 'Eli', 'Bay', 'Bar'] + [f'Ward {i}' for i in range(95)]
        policies = [policy_row({'workspace': seed}, name, {'kind': 'max_hours', 'hours': 40 + i % 10},
                               {'person_ids': [people[i]]}) for i, name in enumerate(names)]
    else:
        second = h.configure('assignment_types', {'name': 'Second duty', 'starts_on': '2020-01-01',
                                                 'definition': {'maximum_duration_minutes': 960}})['record']
        policies = _typing_policies(seed, people, second['id'])
    insert_read_policies(h, policies)
    assert len(h.get('coordinator', '/api/directory')['people']) == 150
    if not older:
        entries = h.get('coordinator', '/api/rules/catalogue?version=2')['entries']
        rules = [e['rule']['definition']['rule'] for e in entries if e['rule']]
        assert (len(rules), sum(len(r['lines']) for r in rules)) == (24, 305)


def _type_word(page, search, names, word, expected, interval):
    # Native marks share the observer's timeline even under the test clock. Include the debounced
    # result and its paint, then drain undelivered entries before disconnecting.
    search.evaluate("""input => {
        const tasks = [], keys = [];
        if (!PerformanceObserver.supportedEntryTypes.includes('longtask')) throw Error('Long Tasks unavailable');
        const observer = new PerformanceObserver(list => tasks.push(...list.getEntries()));
        const key = () => keys.push([input.value, new PerformanceMark('input').startTime]);
        input.addEventListener('input', key);
        observer.observe({type: 'longtask'});
        window.finishTyping = () => {
            input.removeEventListener('input', key);
            tasks.push(...observer.takeRecords());
            observer.disconnect();
            const worst = tasks.sort((a,b) => b.duration - a.duration)[0];
            const before = worst && keys.findLast(([,time]) => time <= worst.startTime);
            return {focused: document.activeElement === input,
                    longest_ms: worst?.duration ?? null, tasks: tasks.length, after: before?.[0],
                    ms_since_input: before && Math.round(worst.startTime - before[1]),
                    inputs: keys.map(([value]) => value)};
        };
    }""")
    page.keyboard.type(word[:-1], delay=interval)
    page.keyboard.press(word[-1])
    matches = [expected] if expected else []
    expect(names).to_have_text(matches)
    reads_settled(page)
    result = page.evaluate('window.finishTyping()')
    assert result['inputs'] == [word[:i + 1] for i in range(len(word))]
    expect(search).to_have_value(word)
    assert result['focused'], result
    result['matches'] = [text.strip() for text in names.all_text_contents()]
    assert result['matches'] == matches
    return result


@pytest.mark.wall_benchmark
@pytest.mark.parametrize('older', [False, True], ids=['catalogue', 'older'])
@pytest.mark.parametrize('reverse', [False, True], ids=['forward', 'reverse'])
@pytest.mark.parametrize('interval', [130, 265, 300, 600])
def test_rules_typing_longest_block(browser, live_server, h, record_property, older, reverse, interval):
    """#5293: report every pass against 100 ms. A median could hide the one block that delayed a letter."""
    _typing_department(h, older)
    routes = [('today', 'rules?look=today'), ('new', 'rules?look=new')]
    if not older:
        routes.append(('linked', 'rules/workload_limit?look=new'))
    if reverse:
        routes.reverse()
    record_property('order', [name for name, _ in routes])
    for name, route in routes:
        context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900}, route=route)
        try:
            today = name == 'today'
            label = 'Search rules' if today else 'Search rules, people, clinics and tags'
            search = page.get_by_role('searchbox', name=label, exact=True)
            names = page.locator('#main .rt-item .rt-rule-link' if today else '.wr-nav .wr-item-name')
            if older:
                kept = page.locator('.rt-item[data-kept-rule]' if today else '.wr-nav [data-key^="older:"]')
                expect(kept).to_have_count(100)
            else:
                expect(names).to_have_count(24)
            if name == 'linked':
                expect(page.locator('.wr-head h2')).to_have_text('Workload limit')
            search.click()
            reads_settled(page)
            initial = names.count()
            samples = {}
            for word, match in [('Ash', 'Workload limit'), ('Bay', 'Days in a row'), ('Elm', None)]:
                expected = word if older and match else match
                samples[word] = _type_word(page, search, names, word, expected, interval)
                search.fill('')
                expect(names).to_have_count(initial)
                reads_settled(page)
            # No entry means below Chromium's 50 ms reporting floor, not a measured zero.
            longest = max((r['longest_ms'] for r in samples.values() if r['tasks']), default=None)
            record_property(f'{name}_longest_task_ms', longest if longest is not None else '<50')
            record_property(f'{name}_samples', samples)
        finally:
            context.close()
