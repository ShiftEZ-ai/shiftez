"""A mandatory limit needs a number: the editor says so beside None, the approver sees what goes and for whom."""
import re

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from .test_browser import browser, live_server, navigate, open_rota, sign_in  # noqa: F401
from .test_browser_rule_catalogue import flag, shot
from .test_mandatory_number import NONE, NUMBER, RULE, SEEN, before, number, offer  # noqa: F401
from .test_rule_catalogue_api import approve, line, person
from .test_rule_changes_before_publishing import approved

pytestmark = pytest.mark.browser

WIDE = {'width': 1440, 'height': 900}
ALONE = 'Without a number this rule limits nothing.'
WORDS = '1 rule limits nothing, number missing'


@pytest.mark.todays_rules
def test_the_editor_says_beside_none_that_the_rule_then_limits_nothing(browser, live_server, h):
    flag(h, legacy=False)
    everyone, exception = line(numbers=NUMBER, note='Everyone'), line(numbers=NUMBER, who=person(h.seed['people'][0]), note='One person')
    approve(h, offer(h, [everyone, exception]))
    context, page = sign_in(browser, live_server, 'coordinator', WIDE)
    try:
        navigate(page, f'rules/{RULE}/{exception["id"]}')
        panel, bar = page.locator('.rc-line-panel'), page.locator('#main .rc-checkbar')
        none, said = panel.get_by_role('button', name='No limit', exact=True), panel.locator('.rc-none-alone')
        # An exception beside a number: healthy, and nothing is said.
        with page.expect_response(lambda reply: f'/{RULE}/check' in reply.url):
            none.click()
        expect(none).to_have_attribute('aria-pressed', 'true')
        expect(panel.locator('.rc-says')).to_contain_text('no limit')
        expect(said).to_have_text('')
        panel.get_by_role('button', name='Keep change').click()
        expect(bar).not_to_contain_text(ALONE)
        # None on the only line that still has a number.
        page.locator('#main tbody tr[data-row]').filter(has_text='Everyone').first.locator('td[data-col="who"]').click()
        expect(panel.get_by_label('Maximum', exact=True)).to_have_value('2')
        none.click()
        expect(said).to_have_text(ALONE)
        expect(panel.locator('.rc-lp-ok')).to_have_count(0)
        shot(page, 'editor-none', full_page=False)
        none.click()
        expect(said).to_have_text('')
        none.click()
        panel.get_by_role('button', name='Keep change').click()
        expect(bar).to_contain_text(ALONE)
        page.locator('.topbar').get_by_role('button', name=re.compile('^Propose 2 changes')).click()
        dialog = page.get_by_role('dialog', name=re.compile('^Propose'))
        dialog.get_by_label('Reason', exact=True).fill('No limit for anyone')
        dialog.get_by_role('button', name='Propose', exact=True).click()
        expect(page.get_by_text('This rule has no number, so it limits nothing. Enter one, or retire the rule.').first).to_be_visible()
        shot(page, 'editor-refused', full_page=False)
    finally:
        context.close()


def test_the_approver_sees_each_number_that_goes_and_for_whom(browser, live_server, h, before):  # noqa: F811
    flag(h, legacy=False)
    first, second = h.seed['people'][:2]
    with transaction(h.app.state.engine) as db:
        names = {ident: db.get(m.Person, ident).display_name for ident in (first, second)}
    changed = line(numbers={'max': {'value': 3, 'level': 'mandatory'}}, who=person(first))
    row = approve(h, offer(h, [line(numbers=NUMBER), changed]))
    waiting = offer(h, [line(numbers=NUMBER, id=row['definition']['rule']['lines'][0]['id']), {**changed, 'numbers': NONE},
                        line(numbers=NONE, who=person(second))], row)
    context, page = sign_in(browser, live_server, 'approver', WIDE)
    try:
        navigate(page, f'rules/{RULE}')
        table = page.locator('#main .rc-prop-table')
        expect(table.locator('tr.rc-prop-changed .rc-prop-gone')).to_have_text('≤ 3 weekends → no limit on this line')
        expect(table.locator('tr.rc-prop-added .rc-prop-gone')).to_have_text('≤ 2 weekends → no limit on this line')
        shot(page, 'approval-table', full_page=False)
        page.get_by_role('button', name='Review and approve').click()
        gone = page.locator('.rc-gone-list li')
        expect(gone).to_have_count(2)
        expect(gone.filter(has_text=names[first])).to_have_text(f'{names[first]}: ≤ 3 weekends → no limit on this line')
        expect(gone.filter(has_text=names[second])).to_have_text(f'{names[second]}: ≤ 2 weekends → no limit on this line')
        expect(page.get_by_text('This rule has no number')).to_have_count(0)
        shot(page, 'approval-panel', full_page=False)
        page.get_by_role('button', name='Approve and activate').click()
        expect(page.get_by_text('the change is active')).to_be_visible()
    finally:
        context.close()
    assert h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices'] == [] and waiting['id'] != row['id']


@pytest.mark.todays_rules
def test_a_stored_one_is_said_on_the_rules_pages_and_at_every_step_of_a_rota(browser, live_server, h, before):  # noqa: F811
    flag(h, legacy=False)
    row = before(lambda: approve(h, offer(h, [line(numbers=NONE)])))
    rota = h.lifecycle(h.shift(h.workspace())['workspace'], 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', WIDE)
    try:
        navigate(page, 'rules')
        item = page.locator(f'#main .rt-item[data-rule="{RULE}"]')
        expect(item).to_contain_text('Limits nothing, number missing')
        shot(page, 'stored-rules', full_page=False)
        page.locator('#main button.dt-saved').click()
        page.get_by_role('menuitemradio', name=re.compile(r'^Needs attention.*[1-9]')).click()
        mark = page.locator('#main .notice.rule-problem')
        expect(mark).to_contain_text(WORDS)
        shot(page, 'stored-attention', full_page=False)
        mark.get_by_role('button').click()
        expect(page.locator('#main .rule-problem-details')).to_have_text('This rule has no number, so it limits nothing. Enter one, or retire the rule.')
        shot(page, 'stored-rule-page', full_page=False)
        open_rota(page, rota['id'])
        pill = page.locator('.health-pill.rule-problem')
        expect(pill).to_contain_text(WORDS)
        page.get_by_role('button', name='Submit for review…', exact=True).click()
        dialog = page.get_by_role('dialog', name=re.compile('^Submit'))
        expect(dialog.locator('.rule-problem')).to_contain_text(WORDS)
        shot(page, 'stored-submit', full_page=False)
        dialog.get_by_role('button', name='Submit for review', exact=True).click()
        expect(dialog).to_have_count(0)
        rota = h.detail(rota)['workspace']
        assert rota['status'] == 'submitted'
        h.lifecycle(rota, 'approve', 'approver')
        page.reload()
        open_rota(page, rota['id'])
        page.get_by_role('button', name='Publish…', exact=True).click()
        dialog = page.get_by_role('dialog', name=re.compile('^Publish'))
        expect(dialog.locator('.rule-problem')).to_contain_text(WORDS)
        shot(page, 'stored-publish', full_page=False)
    finally:
        context.close()
    assert row['status'] == 'active'


def test_several_are_one_short_notice_that_leaves_submit_in_view(browser, live_server, h, before):  # noqa: F811
    flag(h, legacy=False)
    rules = {ident: row for ident, row in SEEN.items() if ident != 'duties_per_week'}  # the older catalogue's
    before(lambda: [approve(h, offer(h, [line(numbers=number(key, None), settings=settings)], catalogue_id=ident))
                    for ident, (key, _, settings) in rules.items()])
    rota = h.lifecycle(h.shift(h.workspace())['workspace'], 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', WIDE)
    try:
        open_rota(page, rota['id'])
        page.get_by_role('button', name='Submit for review…', exact=True).click()
        dialog = page.get_by_role('dialog', name=re.compile('^Submit'))
        expect(dialog.locator('.rule-problem')).to_have_count(1)
        expect(dialog.locator('.rule-problem')).to_contain_text(f'{len(rules)} rules limit nothing, number missing')
        submit = dialog.get_by_role('button', name='Submit for review', exact=True)
        expect(submit).to_be_enabled()
        expect(submit).to_be_in_viewport(ratio=1)
        shot(page, 'stored-submit-several', full_page=False)
    finally:
        context.close()


CHANGED = 'Rules changed since this rota was approved: Days in a row. A change may not affect this rota.'


@pytest.mark.parametrize('numberless,changed', [(True, False), (False, True), (True, True), (False, False)],
                         ids=['notice', 'rule_change', 'both', 'neither'])
def test_the_publisher_reads_each_line_once_and_can_publish(browser, live_server, h, before, numberless, changed):  # noqa: F811
    flag(h, legacy=False)
    before(lambda: approve(h, offer(h, [line(numbers=NONE if numberless else NUMBER)])))
    rota = approved(h)
    if changed:
        approve(h, offer(h, [line(numbers={'max': {'value': 6, 'level': 'medium'}})], catalogue_id='days_in_a_row'))
    context, page = sign_in(browser, live_server, 'coordinator', WIDE)
    try:
        open_rota(page, rota['id'])
        page.get_by_role('button', name='Publish…', exact=True).click()
        dialog = page.get_by_role('dialog', name=re.compile('^Publish'))
        publish = dialog.get_by_role('button', name='Publish', exact=True)
        expect(publish).to_be_enabled()
        expect(publish).to_be_in_viewport(ratio=1)
        notice, change = dialog.locator('.rule-problem'), dialog.get_by_text(CHANGED)
        expect(notice).to_have_count(int(numberless))
        expect(change).to_have_count(int(changed))
        expect(dialog.get_by_text('Rules changed since')).to_have_count(int(changed))
        expect(dialog.get_by_text('Weekends in a row')).to_have_count(0)  # it did not change
        if numberless:
            expect(notice).to_contain_text(WORDS)
        if numberless and changed:
            assert notice.bounding_box()['y'] < change.bounding_box()['y']
            shot(page, 'publish-both', full_page=False)
    finally:
        context.close()


def test_a_rota_that_is_out_of_date_is_reopened_not_published(browser, live_server, h, before):  # noqa: F811
    """Its own words come first: neither line offers a way to publish it."""
    flag(h, legacy=False)
    before(lambda: approve(h, offer(h, [line(numbers=NONE)])))
    rota = approved(h)
    approve(h, offer(h, [line(numbers={'max': {'value': 6, 'level': 'mandatory'}})], catalogue_id='days_in_a_row'))
    assert h.get('coordinator', f"/api/workspaces/{rota['id']}")['review_progress']['stale_inputs']
    context, page = sign_in(browser, live_server, 'coordinator', WIDE)
    try:
        open_rota(page, rota['id'])
        expect(page.get_by_role('button', name=re.compile('^Reopen'))).to_be_visible()
        expect(page.get_by_role('button', name='Publish…', exact=True)).to_have_count(0)
        expect(page.get_by_text('Rules changed since')).to_have_count(0)
        shot(page, 'publish-outdated', full_page=False)
    finally:
        context.close()


def test_the_words_speak_of_the_line_and_promise_nothing(browser, live_server, h):
    """What other lines do is said only by the relation text, in the approval, the change table and the editor."""
    flag(h, legacy=False)
    who = h.seed['people'][0]
    everyone, longer = line(numbers=number('min', 8)), line(numbers=number('min', 11), who=person(who))
    row = approve(h, offer(h, [everyone, longer], catalogue_id='duty_spacing'))
    with transaction(h.app.state.engine) as db:
        name = db.get(m.Person, who).display_name
    relation, promise = 'Does not override line 1: safety lines all apply, so the stricter number binds.', re.compile('still appl')
    context, page = sign_in(browser, live_server, 'coordinator', WIDE)
    try:
        navigate(page, f'rules/duty_spacing/{longer["id"]}')
        panel = page.locator('.rc-line-panel')
        panel.get_by_role('button', name='No minimum', exact=True).click()
        expect(panel.locator('.rc-says')).to_contain_text('no minimum on this line')
        expect(panel.locator('.rc-relation')).to_contain_text(relation)
        expect(panel).not_to_contain_text(promise)
        shot(page, 'editor-hours', full_page=False)
    finally:
        context.close()
    offer(h, [everyone, {**longer, 'numbers': number('min', None)}], row, catalogue_id='duty_spacing')
    context, page = sign_in(browser, live_server, 'approver', WIDE)
    try:
        navigate(page, 'rules/duty_spacing')
        expect(page.locator('.rc-prop-changed .rc-prop-gone')).to_have_text('≥ 11 hours between duties → no minimum on this line')
        page.get_by_role('button', name='Review and approve').click()
        expect(page.locator('.rc-gone-list li')).to_have_text(f'{name}: ≥ 11 hours between duties → no minimum on this line')
        expect(page.locator('.rc-effect li').first).to_be_visible()  # the review has answered
        expect(page.locator('.rc-says .rc-relation')).to_contain_text(relation)
        expect(page.locator('body')).not_to_contain_text(promise)
        shot(page, 'approval-hours', full_page=False)
    finally:
        context.close()


@pytest.mark.todays_rules
def test_a_rule_that_only_recommends_is_said_at_every_step(browser, live_server, h):
    """The editor, the approver and, once in force, the Rules pages: one short line each, and nothing is blocked."""
    flag(h, legacy=False)
    everyone, one = line(numbers=NUMBER), line(numbers={'max': {'value': 3, 'level': 'medium'}}, who=person(h.seed['people'][0]))
    row = approve(h, offer(h, [everyone, one]))
    words = 'This rule has no mandatory number, so it only recommends'
    context, page = sign_in(browser, live_server, 'coordinator', WIDE)
    try:
        navigate(page, f'rules/{RULE}/{everyone["id"]}')
        panel = page.locator('.rc-line-panel')
        panel.get_by_role('button', name='No limit', exact=True).click()
        panel.get_by_role('button', name='Keep change').click()
        expect(page.locator('#main .rc-checkbar')).to_contain_text(words)
        expect(page.locator('#main .rc-checkbar')).not_to_contain_text('limits nothing')
        shot(page, 'advice-editor', full_page=False)
    finally:
        context.close()
    offer(h, [{**everyone, 'numbers': NONE}, one], row)
    context, page = sign_in(browser, live_server, 'approver', WIDE)
    try:
        navigate(page, f'rules/{RULE}')
        page.get_by_role('button', name='Review and approve').click()
        expect(page.locator('.rc-line-panel').get_by_text(words + '.')).to_be_visible()
        shot(page, 'advice-approval', full_page=False)
        page.get_by_role('button', name='Approve and activate').click()
        expect(page.get_by_text('the change is active')).to_be_visible()
        said = page.locator('#main .rule-problem-details')
        expect(said).to_have_text(re.compile(re.escape(words + '.') + ' ?Make a number mandatory if it must hold.'))
        shot(page, 'advice-rule-page', full_page=False)
        navigate(page, 'rules')
        expect(page.locator(f'#main .rt-item[data-rule="{RULE}"]')).to_contain_text('Only recommends')
        shot(page, 'advice-rules', full_page=False)
        page.locator('#main button.dt-saved').click()
        page.get_by_role('menuitemradio', name=re.compile(r'^Needs attention.*[1-9]')).click()
        expect(page.locator('#main .notice.rule-problem')).to_contain_text('1 rule only recommends')
    finally:
        context.close()


@pytest.mark.todays_rules
def test_the_day_from_which_no_mandatory_number_is_left_is_said_before_it(browser, live_server, h):
    """To the approver, and to everyone who opens the rule; until then nothing is said of it elsewhere, for its number still holds."""
    flag(h, legacy=False)
    everyone, one = line(numbers=NUMBER, ends_on='2027-01-01'), line(numbers={'max': {'value': 3, 'level': 'medium'}}, who=person(h.seed['people'][0]))
    offer(h, [everyone, one, line(numbers=NONE, starts_on='2027-01-01')])
    words = 'From 1 Jan 2027 this rule has no mandatory number, so it only recommends'
    context, page = sign_in(browser, live_server, 'approver', WIDE)
    try:
        navigate(page, f'rules/{RULE}')
        page.get_by_role('button', name='Review and approve').click()
        expect(page.locator('.rc-line-panel').get_by_text(words + '.')).to_be_visible()
        shot(page, 'ceases-approval', full_page=False)
        page.get_by_role('button', name='Approve and activate').click()
        expect(page.get_by_text('the change is active')).to_be_visible()
    finally:
        context.close()
    context, page = sign_in(browser, live_server, 'coordinator', WIDE)
    try:
        navigate(page, f'rules/{RULE}')
        expect(page.locator('#main .rc-checkbar')).to_contain_text(words)
        expect(page.locator('#main .rule-problem-details')).to_have_count(0)
        shot(page, 'ceases-rule-page', full_page=False)
        navigate(page, 'rules')
        expect(page.locator(f'#main .rt-item[data-rule="{RULE}"]')).to_be_visible()
        expect(page.locator(f'#main .rt-item[data-rule="{RULE}"]')).not_to_contain_text('Only recommends')
    finally:
        context.close()
