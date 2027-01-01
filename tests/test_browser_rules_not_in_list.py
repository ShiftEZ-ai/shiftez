"""A version 2 rule the Rules list has no row for, beside an older rule: the page names it, and its name opens the
detail where a waiting one is reviewed and approved. One in force has its ordinary page, to change it or retire it."""
import re
from datetime import date

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .governance_support import retirement_vote
from .test_browser import browser, live_server, navigate, reads_settled, sign_in  # noqa: F401
from .test_browser_rule_catalogue import flag, rule_action, shot
from .test_waiting_rule_beside_older_rule import WEEKLY_CAP, activate, version, waiting_rest

NAME = 'Rest between duties'


def of_one_rota(h, like):
    """A version 2 rule of a single rota, as an earlier release could store it."""
    rota = h.workspace('Synthetic single rota')['id']
    rule = {'kind': 'catalogue', 'id': 'duty_alternation', 'on': True, 'settings': {}, 'lines': [], 'catalogue_version': 2}
    definition = s.PolicyDefinition.model_validate({'rule': rule}, context={'historical': True}).model_dump(mode='json')
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Policy(department_id=h.seed['department_id'], name='Synthetic single rota rule', owner='Department', source='Constructed fixture',
            kind='catalogue', definition={**definition, 'workspace_id': rota}, created_by=db.get(m.Policy, like['id']).created_by,
            status='proposed', active=True, starts_on=date(2020, 1, 1)))


def test_a_waiting_rule_is_approved_and_one_in_force_retired_from_the_sentence(h, browser, live_server):  # noqa: F811
    flag(h, legacy=False)
    waiting = waiting_rest(h)
    h.policy(WEEKLY_CAP)
    of_one_rota(h, waiting)
    assert version(h) == 1
    context, page = sign_in(browser, live_server, 'approver', viewport={'width': 1300, 'height': 850})
    main = page.locator('#main')
    sentence = main.get_by_role('note').filter(has_text='here: ')
    sheet = page.locator('.rule-sheet')

    def state():
        policies = h.get('approver', '/api/catalogues?include=policies')['policies']
        return next((row['status'] for row in policies if row['id'] == waiting['id']), 'gone')

    try:
        navigate(page, 'rules')
        reads_settled(page)
        expect(sentence).to_have_text(f'Open this rule here: {NAME} (waiting for approval).')
        expect(main.get_by_text(NAME, exact=True)).to_have_count(1)  # no row of that name reads Off below it
        # picture 1-waiting-list
        # Home and every finding link a rule by its entry: that address is no dead end.
        navigate(page, 'rules/duty_spacing')
        page.reload()
        expect(sentence).to_have_text(f'Open this rule here: {NAME} (waiting for approval).')
        sentence.get_by_role('button', name=NAME).click()
        expect(sheet).to_contain_text('11')
        # picture 2-waiting-open
        sheet.get_by_role('button', name=re.compile('^Review')).click()
        review = page.get_by_role('dialog', name=re.compile(f'^Review {NAME}'))
        go = review.get_by_role('button', name=re.compile('^Activate'))
        expect(go).to_be_visible()
        expect(review.get_by_role('button', name=re.compile('^Decline'))).to_be_visible()
        # picture 3-review
        review.get_by_label('Reason', exact=True).fill('Independent review')
        go.click()
        # In force, this address is the rule's own page.
        expect(main.locator('.rc-crumb').get_by_role('heading', name=NAME, exact=True)).to_be_visible(timeout=30000)
        assert state() == 'active' and version(h) == 1

        navigate(page, 'rules')
        reads_settled(page)
        expect(main.get_by_role('navigation', name='Rules', exact=True).get_by_role(
            'button', name=re.compile(f'^{re.escape(NAME)},'))).to_have_count(1)
        listed = main.get_by_role('note').filter(has_text='in force: ')
        expect(listed).to_have_count(0)
        shot(page, '4640-list')
        main.get_by_role('navigation', name='Rules', exact=True).get_by_role(
            'button', name=re.compile(f'^{re.escape(NAME)},')).click()
        expect(main.get_by_text('a coordinator proposes changes')).to_be_visible()
        shot(page, '4640-page')
        # What it changes, as the sheet offered it, from the page too.
        rule_action(page, 'Preview impact')
        effect = page.get_by_role('dialog', name='What this rule changes', exact=True)
        expect(effect).to_be_visible()
        page.keyboard.press('Escape')
        expect(effect).to_have_count(0)
        rule_action(page, 'Retire rule')
        confirm = page.get_by_role('dialog', name=f'Retire {NAME}')
        confirm.get_by_label(re.compile('^Reason')).fill('No longer needed')
        # picture 5-retire
        confirm.get_by_role('button', name='Retire rule').click()
        # A safety rule needs a second approver, here as on a rule's own page.
        expect(page.locator('#toast-tray')).to_contain_text('1 more approval needed', timeout=30000)
        rule = next(row for row in h.get('approver', '/api/catalogues?include=policies')['policies'] if row['id'] == waiting['id'])
        assert retirement_vote(h, rule, 'Second person')['record']['status'] == 'retired'
        navigate(page, 'home')
        navigate(page, 'rules')
        reads_settled(page)
        expect(listed).to_have_count(0, timeout=60000)
        expect(main.get_by_role('navigation', name='Rules', exact=True).get_by_role(
            'button', name=re.compile(f'^{re.escape(NAME)},'))).to_have_count(1)  # the first catalogue's own row is back
        # picture 6-retired
    finally:
        context.close()


@pytest.mark.parametrize('state', ['waiting', 'in_force'])
def test_only_people_who_may_read_rules_are_sent_the_rule(h, state):
    """The page names what these lists hold; the Rules page itself is refused to the others."""
    rule = waiting_rest(h)
    h.policy(WEEKLY_CAP)
    if state == 'in_force':
        rule = activate(h, rule)['record']
    for role in ('admin', 'coordinator', 'approver', 'auditor', 'staff'):
        client = h.client(role)
        readable = client.get('/api/rules/catalogue').status_code == 200
        assert readable == (role != 'staff'), role
        assert (rule['id'] in client.get('/api/catalogues?include=policies').text) == readable, role
