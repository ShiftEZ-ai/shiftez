"""A mandatory limit needs a number: the editor says so beside None, the approver sees what goes and for whom."""
import re

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from .test_browser import browser, live_server, navigate, open_rota, sign_in  # noqa: F401
from .test_browser_rule_catalogue import flag, shot
from .test_mandatory_number import NONE, NUMBER, RULE, SEEN, before, beside_none, number, offer  # noqa: F401
from .test_rule_catalogue_api import approve, line, person
from .test_rule_changes_before_publishing import approved

pytestmark = pytest.mark.browser

WIDE = {'width': 1440, 'height': 900}
ALONE = 'Without a number this rule limits nothing.'
WORDS = '1 rule limits nothing, number missing'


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
        expect(table.locator('tr.rc-prop-changed .rc-prop-gone')).to_have_text('≤ 3 weekends → no limit')
        expect(table.locator('tr.rc-prop-added .rc-prop-gone')).to_have_text('≤ 2 weekends → no limit')
        shot(page, 'approval-table', full_page=False)
        page.get_by_role('button', name='Review and approve').click()
        gone = page.locator('.rc-gone-list li')
        expect(gone).to_have_count(2)
        expect(gone.filter(has_text=names[first])).to_have_text(f'{names[first]}: ≤ 3 weekends → no limit')
        expect(gone.filter(has_text=names[second])).to_have_text(f'{names[second]}: ≤ 2 weekends → no limit')
        expect(page.get_by_text('This rule has no number')).to_have_count(0)
        shot(page, 'approval-panel', full_page=False)
        page.get_by_role('button', name='Approve and activate').click()
        expect(page.get_by_text('the change is active')).to_be_visible()
    finally:
        context.close()
    assert h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices'] == [] and waiting['id'] != row['id']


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


@pytest.mark.parametrize('on', [True, False], ids=['in_force', 'off'])
def test_the_editor_says_what_still_applies_beside_no_minimum(browser, live_server, h, on):
    """A rule that is off protects nobody, so nothing is promised there."""
    flag(h, legacy=False)
    everyone, longer = line(numbers=number('min', 8)), line(numbers=number('min', 11), who=person(h.seed['people'][0]))
    approve(h, offer(h, [everyone, longer], catalogue_id='duty_spacing', on=on))
    context, page = sign_in(browser, live_server, 'coordinator', WIDE)
    try:
        navigate(page, f'rules/duty_spacing/{longer["id"]}')
        panel = page.locator('.rc-line-panel')
        panel.get_by_role('button', name='No minimum', exact=True).click()
        if on:
            expect(panel.locator('.rc-relation')).to_have_text('The 8 hours for everyone still apply.')
            expect(panel).not_to_contain_text('Does not override')
            shot(page, 'editor-still-applies', full_page=False)
        else:
            expect(panel.locator('.rc-relation')).to_contain_text('Does not override line 1')
            expect(panel).not_to_contain_text('still apply')
    finally:
        context.close()


def test_the_approver_reads_hours_of_rest_that_go(browser, live_server, h):
    flag(h, legacy=False)
    who = h.seed['people'][0]
    everyone, longer = line(numbers=number('min', 8)), line(numbers=number('min', 11), who=person(who))
    row = approve(h, offer(h, [everyone, longer], catalogue_id='duty_spacing'))
    offer(h, [everyone, {**longer, 'numbers': number('min', None)}], row, catalogue_id='duty_spacing')
    with transaction(h.app.state.engine) as db:
        name = db.get(m.Person, who).display_name
    context, page = sign_in(browser, live_server, 'approver', WIDE)
    try:
        navigate(page, 'rules/duty_spacing')
        page.get_by_role('button', name='Review and approve').click()
        # Safety lines all apply: it is no exemption from everyone's eight hours.
        kept = 'The 8 hours for everyone still apply.'
        expect(page.locator('.rc-gone-list li')).to_have_text(f'{name}: ≥ 11 hours between duties → no minimum. {kept}')
        expect(page.locator('.rc-effect li').first).to_be_visible()  # the review has answered
        expect(page.locator('.rc-says')).not_to_contain_text('Does not override')
        expect(page.locator('.rc-line-panel').get_by_text(kept)).to_have_count(1)
        shot(page, 'approval-hours', full_page=False)
    finally:
        context.close()


def test_nothing_is_promised_where_it_is_not_certain(browser, live_server, h):
    """The approver reads what goes, and no number that "still applies": it is another measure, other days, or over."""
    flag(h, legacy=False)
    gone = {'workload': ('max', 'no limit'), 'run': ('min', 'no minimum'), 'people': ('min', 'no minimum'), 'ended': ('min', 'no minimum')}
    for case, (key, _) in gone.items():
        rule, everyone, own = beside_none(h, case)
        had = {**own, 'numbers': {**own['numbers'], **number(key, 3 if case == 'workload' else 11 if key == 'min' and case != 'people' else 1)}}
        rest = [line(numbers=number('min', 9), who=person(h.seed['people'][1]))] if case == 'ended' else []  # a number is left
        row = approve(h, offer(h, [everyone, had, *rest], catalogue_id=rule))
        offer(h, [everyone, own, *rest], row, catalogue_id=rule)
    context, page = sign_in(browser, live_server, 'approver', WIDE)
    try:
        for case, (_, words) in gone.items():
            navigate(page, 'rules/' + beside_none(h, case)[0])
            expect(page.locator('.rc-prop-changed')).to_contain_text('→ ' + words)
            expect(page.locator('.rc-prop-changed')).not_to_contain_text(re.compile('still appl'))
            page.get_by_role('button', name='Review and approve').click()
            expect(page.locator('.rc-gone-list li')).to_have_text(re.compile('→ ' + words + '$'))
            expect(page.locator('.rc-effect li').first).to_be_visible()  # the review has answered
            expect(page.locator('.rc-line-panel')).not_to_contain_text(re.compile('still appl'))
            shot(page, 'approval-silent-' + case, full_page=False)
            page.keyboard.press('Escape')
    finally:
        context.close()
