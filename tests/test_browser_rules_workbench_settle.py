"""The new Rules page (`?look=new`): one count of what is to settle, in every place that says it, and the messages of the
page: a refused line, a rule's description, an empty catalogue, rules without words and whose rules are shown."""
import json
import re

import pytest
from playwright.sync_api import expect

from .test_browser import add_filter, browser, condition, live_server, navigate, route_fetch, sign_in  # noqa: F401
from .test_browser_rule_catalogue import _flag_captured_rules, flag
from .test_browser_rule_catalogue_v2 import v2_rule
from .test_browser_rules_workbench import at, cap, opened, view, workload
from .test_duty_relative_dates import EVERY, catalogue_cover, store  # noqa: F401
from .test_mandatory_number import NONE, RULE, before, offer  # noqa: F401
from .test_rule_catalogue_api import approve, line
from .test_rule_catalogue_conflicts import tag_people

pytestmark = pytest.mark.browser


def clash_at_two_clinics(h):
    """One clash, the same at two clinics: two issues for the server, one to settle for the reader."""
    tagged = tag_people(h, 'evening_course', h.seed['people'][:1])
    v2_rule(h, 'workload_limit', [cap(9), *[cap(n, who=who, where=at('service_ids', c)) for c in h.seed['services'][:2]
                                            for n, who in ((4, at('category_ids', h.seed['category'])), (5, at('tags', tagged)))]])
    attention = h.get('coordinator', '/api/rules/catalogue?version=2')['attention']
    assert [x['kind'] for x in attention] == ['both', 'both']


def side(page):
    return page.get_by_role('navigation', name='Rules', exact=True)


def names(page):
    return page.locator('.wr-nav .wr-item[data-rule] .wr-item-name')


def test_a_rule_without_a_number_is_to_settle_beside_a_clash_and_both_are_one_count(browser, live_server, h, before):  # noqa: F811
    flag(h, legacy=False)
    before(lambda: approve(h, offer(h, [line(numbers=NONE)])))
    clash_at_two_clinics(h)
    rule = next(e['name'] for e in h.get('coordinator', '/api/rules/catalogue?version=2')['entries'] if e['id'] == RULE)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules')
    try:
        footer = page.locator('.app-footer')
        expect(footer.locator('.wr-settle-count')).to_have_text('2 to settle')
        view(page, 'To settle')
        expect(names(page)).to_have_count(2)
        expect(side(page).get_by_role('button', name=re.compile(f'^{rule},.*1 to settle'))).to_be_visible()
        findings = side(page).get_by_role('button', name=re.compile('^All findings'))
        expect(findings.locator('.wr-item-count')).to_have_text('2')
        findings.click()
        # The clash at two clinics is one, as in the count beside it; the rule without a number makes the other.
        expect(footer.locator('.dt-count')).to_have_text('1 could improve · 1 rule limits nothing, number missing')
        expect(page.locator('.rt-kind')).to_contain_text('1')
        expect(page.locator('.rt-issue')).to_have_count(2)
        side(page).get_by_role('button', name=re.compile(f'^{rule},')).click()
        expect(page.locator('.rule-problem-details')).to_contain_text('This rule has no number')
        view(page, 'Table')
        expect(page.locator(f'.rt-item[data-rule="{RULE}"]')).to_contain_text('1 to settle')
        assert errors == []
    finally:
        context.close()


@pytest.mark.parametrize('approved', [True, False], ids=['every-date', 'waiting'])
def test_a_rule_problem_that_is_the_only_one_is_counted_and_opens(browser, live_server, h, store, approved):  # noqa: F811
    flag(h, legacy=False)
    store('rule.propose', catalogue_cover(EVERY), approved)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules')
    try:
        page.locator('.app-footer').get_by_role('button', name='1 to settle').click()
        expect(names(page)).to_have_count(1)
        expect(side(page).locator('[data-rule]')).to_have_attribute('aria-current', 'true')
        expect(page.locator('.rule-problem-details')).to_be_visible()
        expect(side(page).locator('.wr-all .wr-item-count')).to_have_text('1')
        assert errors == []
    finally:
        context.close()


def test_the_side_list_of_to_settle_searches_and_filters_as_all_findings_does(browser, live_server, h, before):  # noqa: F811
    flag(h, legacy=False)
    before(lambda: approve(h, offer(h, [line(numbers=NONE)])))
    clash_at_two_clinics(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules')
    try:
        view(page, 'To settle')
        side(page).get_by_role('button', name=re.compile('^All findings')).click()
        search = page.get_by_label('Search rules, people, clinics and tags')
        # Words of the finding, not of the rule's name.
        search.fill('both apply')
        expect(names(page)).to_have_text(['Workload limit'])
        expect(page.locator('.rt-issue')).to_have_count(2)
        expect(page.locator('.notice.rule-problem')).to_have_count(0)
        search.fill('number missing')
        expect(names(page)).to_have_count(1)
        expect(names(page)).not_to_have_text(['Workload limit'])
        expect(page.locator('.notice.rule-problem')).to_be_visible()
        expect(page.get_by_text('No matching issues')).to_have_count(0)
        search.fill('no such words')
        expect(names(page)).to_have_count(0)
        expect(page.get_by_text('No matching issues')).to_be_visible()
        page.locator('.wb-strip').get_by_role('button', name='Show all').click()
        expect(names(page)).to_have_count(2)
        page.locator('.wb-tools').get_by_role('button', name=re.compile('^Filter')).click()
        add_filter(page.locator('.wb-panel'))
        condition(page.locator('.wb-panel'), 'Rule', ['Workload limit'])
        expect(names(page)).to_have_text(['Workload limit'])
        expect(page.locator('.notice.rule-problem')).to_have_count(0)
        assert errors == []
    finally:
        context.close()


def test_a_refused_line_holds_propose_until_another_page_of_rules_is_open(browser, live_server, h):
    flag(h, legacy=False)
    workload(h)
    why = 'Choose who is on duty in Settings first'

    def refuse(route):
        response = route_fetch(route)
        body = response.json()
        body['issues'] = [*body.get('issues', []), {'field': 'lines.0.numbers', 'message': why}]
        route.fulfill(response=response, body=json.dumps(body))
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        page.route('**/api/rules/catalogue/workload_limit/check', refuse)
        page.get_by_role('region', name='Everyone', exact=True).locator('.wr-num').click()
        panel = page.locator('.rc-line-panel')
        panel.get_by_label('Maximum', exact=True).fill('7')
        panel.get_by_role('button', name='Keep change', exact=True).click()
        page.get_by_role('button', name='Close panel', exact=True).click()
        expect(page.locator('#main')).to_contain_text(f'1 line refused: {why}')
        propose = page.locator('.topbar').get_by_role('button', name='Propose 1 change', exact=True)
        expect(propose).to_be_disabled()
        expect(page.locator('.topbar')).to_contain_text('1 line refused: change or remove it first.')
        view(page, 'Table')
        expect(propose).to_be_enabled()
        assert errors == []
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_what_a_rule_is_about_answers_a_press_and_the_keyboard(browser, live_server, h):
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit', has_touch=True)
    try:
        about, tip = page.get_by_role('button', name='About Workload limit', exact=True), page.get_by_role('tooltip')
        about.tap()
        expect(tip).to_have_count(1)
        # Chromium ends a tapped button's :active after 150 ms; between Space down and up that takes the click away.
        expect(about.and_(page.locator(':active'))).to_have_count(0)
        page.keyboard.press('Escape')
        expect(tip).to_have_count(0)
        for key in ('Enter', 'Space'):
            about.press(key)
            expect(tip).to_have_count(1)
            page.keyboard.press('Escape')
            expect(tip).to_have_count(0)
        assert errors == []
    finally:
        context.close()


def test_an_empty_catalogue_says_so_and_a_failed_search_says_that(browser, live_server, h):
    flag(h, legacy=False)
    [seeded] = h.get('coordinator', '/api/rules/catalogue?version=2')['entries']
    h.command('approver', 'policy.retire', {'reason': 'Exercise an empty catalogue'}, seeded['rule']['id'], seeded['rule']['revision'])
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules')
    try:
        main = page.locator('#main .wr')
        expect(main).to_contain_text('No rules in use. Add rule starts one, from its first line.')
        expect(main).not_to_contain_text('No rule matches')
        page.get_by_label('Search rules, people, clinics and tags').fill('no such words')
        expect(main).to_contain_text('No rule matches')
        expect(main).not_to_contain_text('No rules in use')
        assert errors == []
    finally:
        context.close()


def test_rules_that_cannot_be_put_in_words_are_counted_in_every_view(browser, live_server, h):
    flag(h, legacy=False)
    workload(h)

    def unexplained(route):
        response = route_fetch(route)
        body = response.json()
        body['rules'] = [{**r, 'unexplained': r['catalogue_id'] == 'workload_limit'} for r in body['rules']]
        route.fulfill(response=response, body=json.dumps(body))
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    try:
        page.route(re.compile(r'/api/rules-explained\?group_by=question'), unexplained)
        navigate(page, 'rules?look=new')
        said = page.locator('.app-footer').get_by_text('1 rule can’t be explained right now')
        for name in ('All rules', 'Table', 'Week map', 'To settle'):
            view(page, name)
            expect(said).to_be_visible()
        assert errors == []
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_whose_rules_are_shown_is_chosen_in_every_view(browser, live_server, h):
    _flag_captured_rules(h, False)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules')
    try:
        live = page.get_by_role('button', name='Live rules', exact=True)
        for name in ('Table', 'Week map', 'To settle', 'All rules'):
            view(page, name)
            expect(live).to_have_count(1)
            expect(live).to_be_visible()
        live.click()
        page.get_by_role('option', name=re.compile('^Saved rules source, as captured')).click()
        expect(page.get_by_text('These are the rules as a rota captured them.')).to_be_visible()
        page.get_by_role('button', name=re.compile('^Saved rules source, as captured')).click()
        page.get_by_role('option', name='Live rules').click()
        expect(page.locator('.wr-head h2')).to_be_visible()
        assert errors == []
    finally:
        context.close()


def test_a_rule_as_a_table_folds_the_right_side(browser, live_server, h):
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        beside, table = page.locator('.wr-side'), page.get_by_role('button', name='As a table', exact=True)
        expect(beside).not_to_have_class(re.compile('is-rail'))
        table.click()
        expect(beside).to_have_class(re.compile('is-rail'))
        # Another rule has the room again, and this one is a table still.
        side(page).get_by_role('button', name=re.compile('^Days in a row,')).click()
        expect(beside).not_to_have_class(re.compile('is-rail'))
        side(page).get_by_role('button', name=re.compile('^Workload limit,')).click()
        expect(beside).to_have_class(re.compile('is-rail'))
        table.click()
        expect(beside).not_to_have_class(re.compile('is-rail'))
        assert errors == []
    finally:
        context.close()


def test_many_findings_open_in_one_draw_and_a_finding_out_of_view_waits_for_its_turn(browser, live_server, h):
    """Every finding is in the page at once, but one out of view is not laid out until it is scrolled to: hundreds held the
    page for seconds. What was read keeps its place when the list is drawn again (a tick, or back from a rule)."""
    flag(h, legacy=False)
    clash_at_two_clinics(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        def many(route):
            response = route_fetch(route)
            data = response.json()
            data['attention'] = [{**x, 'id': f'{x["id"]}-{n}'} for n in range(40) for x in data['attention']]
            route.fulfill(response=response, json=data)

        page.route(re.compile(r'/api/rules/catalogue(\?|$)'), many)
        navigate(page, 'rules?look=new')
        view(page, 'To settle')
        draws = page.evaluate("""() => {const real=Element.prototype.replaceChildren;let n=0;
            Element.prototype.replaceChildren=function(...a){if(this.classList.contains('wr-nav'))n++;return real.apply(this,a);};
            try{document.querySelector('.wr-nav [data-key=all]').click();}finally{Element.prototype.replaceChildren=real;}return n;}""")
        assert draws == 1
        rows = page.locator('.rt-issue')
        expect(rows).to_have_count(80)
        assert all('both apply' in words for words in rows.locator('.rt-what-text').all_text_contents())
        laid_out = "row => row.querySelector('.rt-what-text').checkVisibility({contentVisibilityAuto: true})"
        page.wait_for_function(f"() => ({laid_out})(document.querySelector('.rt-issue'))")
        assert not rows.last.evaluate(laid_out)

        place = """() => {const main=document.querySelector('.wr-main'),y=main.getBoundingClientRect().top+60,rows=[...main.querySelectorAll('.rt-issue')];
            const row=rows.find(x=>x.getBoundingClientRect().bottom>y);return [row.dataset.issue,Math.round(row.getBoundingClientRect().top)];}"""
        page.locator('.wr-main').hover()
        for step in range(1, 26):
            page.mouse.wheel(0, 500)
            # Wait for the compositor's wheel scroll to land before letting the browser lay out the rows in view.
            page.wait_for_function("want => document.querySelector('.wr-main').scrollTop >= want", arg=step * 500)
            page.evaluate('() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))')
        read = page.evaluate(place)
        assert read[0] != rows.first.get_attribute('data-issue')
        page.evaluate("id => document.querySelector(`[data-issue='${id}'] input`).click()", read[0])
        expect(page.locator('.selection-bar:not([hidden])')).to_be_visible()
        assert page.evaluate(place) == read
        side(page).get_by_role('button', name=re.compile('^Workload limit,')).click()
        expect(page.locator('.wr-head h2')).to_have_text('Workload limit')
        side(page).get_by_role('button', name=re.compile('^All findings')).click()
        expect(rows).to_have_count(80)
        page.evaluate('() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))')
        assert page.evaluate(place) == read

        rows.last.scroll_into_view_if_needed()
        page.wait_for_function(f"() => ({laid_out})([...document.querySelectorAll('.rt-issue')].at(-1))")
    finally:
        context.close()
