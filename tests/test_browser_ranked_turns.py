"""Ranked fair turns (issue 3851) in a real browser.

As it ships, writing the strict order is switched off: neither rule screen offers it, and a rule stored earlier reads in
plain words with what it blocks and the way out. Switched on here only, a coordinator writes one in the rule form, an
approver activates it, and the auto-schedule review shows the proved order person by person."""
import re

import pytest
from playwright.sync_api import expect

from packages.contracts import schemas
from .test_browser import browser, condition, live_server, navigate, open_rule, save_dialog, sign_in  # noqa: F401
from .test_browser_autoschedule_review import DESKTOP, _open, _run
from .test_browser_cp_sat import cp_server  # noqa: F401
from .test_browser_rule_catalogue import flag
from .test_ranked_apply_flow import FIRST_DAY, SECOND_DAY, ranked

pytestmark = pytest.mark.browser
OFFER = re.compile('ranked fair turns', re.I)


@pytest.fixture
def writes_on(monkeypatch):
    """Before the live server starts: it is forked from this process and keeps the switch it finds."""
    monkeypatch.setattr(schemas, 'CANDIDATE_TIER_WRITES', True)


@pytest.fixture
def stored_then_off(h, monkeypatch):
    assert schemas.CANDIDATE_TIER_WRITES is False  # what this version ships with
    monkeypatch.setattr(schemas, 'CANDIDATE_TIER_WRITES', True)
    rule = h.policy(ranked(h, h.seed['people'][:2]))
    monkeypatch.setattr(schemas, 'CANDIDATE_TIER_WRITES', False)
    return rule


def goal_form(page):
    page.get_by_role('button', name='Add rule', exact=True).click()
    form = page.get_by_role('dialog', name='Add rule', exact=True)
    form.get_by_role('radio', name='Balance goal', exact=True).check()
    return form, form.locator('[data-goal-builder]')


def test_switched_off_nothing_offers_ranked_turns_and_a_stored_rule_reads_in_words(browser, h, stored_then_off, live_server):  # noqa: F811
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        navigate(page, 'rules')
        row = page.locator('.rule-item').filter(has_text='Ranked fair turns')
        expect(row).to_have_count(1)
        for words in ('Strict order', 'Fewest turns first within each tier', '2 tiers', 'Each rota, with no history'):
            expect(row).to_contain_text(words)
        expect(row).not_to_contain_text('tiered_turns')
        form, builder = goal_form(page)
        for measure in ('duties', 'pair_exposure'):  # the two it could count
            builder.get_by_label('Count', exact=True).select_option(measure)
            expect(builder.get_by_label('Aiming for', exact=True).locator('option').filter(has_text=OFFER)).to_have_count(0)
        expect(form.get_by_text(OFFER)).to_have_count(0)
        page.reload()
        navigate(page, 'rules')
        sheet = open_rule(page, stored_then_off['name'])
        expect(sheet).to_contain_text('Ranked fair turns')
        expect(sheet).not_to_contain_text('tiered_turns')
        # What it blocks and the way out, and no change offered that would be refused.
        expect(sheet).to_contain_text('Read-only in this version: ranked fair turns are switched off.')
        expect(sheet).to_contain_text('to continue, retire it')
        expect(sheet.get_by_role('button', name='Preview impact', exact=True)).to_be_visible()
        expect(sheet.get_by_role('button', name=re.compile('^(Change…|Edit)$'))).to_have_count(0)
    finally:
        context.close()
    flag(h, legacy=False)
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        navigate(page, 'rules/fair_share')
        page.get_by_role('button', name='Settings', exact=True).click()
        settings = page.locator('.rc-settings')
        expect(settings).to_be_visible()
        expect(settings.locator('select').first).to_be_attached()
        expect(settings.locator('option').filter(has_text=OFFER)).to_have_count(0)
        expect(settings.get_by_text(re.compile('^(Turn period|History to include|Tier)'))).to_have_count(0)
    finally:
        context.close()


def test_switched_on_a_ranked_rule_is_written_run_and_its_order_read(browser, h, writes_on, cp_server):  # noqa: F811
    first, second = h.seed['people'][:2]
    catalogues = h.get('coordinator', '/api/catalogues')
    names = {p['id']: p['display_name'] for p in catalogues['people']}
    [clinic] = [s['name'] for s in catalogues['services'] if s['id'] == h.seed['services'][0]]
    pair = h.configure('assignment_types', {'name': 'Synthetic duty for two', 'starts_on': '2020-01-01',
                                            'definition': {'requirements': [{'minimum': 2, 'maximum': 2}]}})['record']['id']
    context, page = sign_in(browser, cp_server, 'coordinator', viewport=DESKTOP)
    try:
        navigate(page, 'rules')
        form, builder = goal_form(page)
        form.get_by_label('Rule title', exact=True).fill('Synthetic fair turns')
        builder.get_by_role('button', name='Clinics: any clinic', exact=True).click()
        page.locator('.picker').get_by_role('option', name=clinic, exact=True).check()
        page.keyboard.press('Escape')
        builder.get_by_label('Aiming for', exact=True).select_option(label='Ranked fair turns')
        expect(builder).to_contain_text('Strict order · Fewest turns first within each tier')
        tiers = builder.get_by_role('group', name='Tier eligibility, in order')
        for number, person in enumerate((first, second), 1):
            tiers.get_by_role('button', name='+ Add next tier', exact=True).click()
            condition(tiers.get_by_role('group', name=f'Tier {number} eligibility'), 'Person', [names[person]])
        builder.get_by_label('Turn period', exact=True).select_option('rota')
        # A choice like any other: the picker's empty value once read as "not chosen", and the form could not be saved.
        expect(builder.get_by_label('History to include', exact=True).locator('option:checked')).to_have_text('No history')
        form.get_by_label('Source or departmental decision', exact=True).fill('Constructed browser test')
        save_dialog(form, 'Propose rule')
        expect(form).to_have_count(0)
    finally:
        context.close()
    [rule] = [p for p in h.get('approver', '/api/catalogues')['policies'] if p['name'] == 'Synthetic fair turns']
    assert rule['definition']['severity'] == 'mandatory'
    assert {k: rule['definition']['rule'][k] for k in ('aim', 'metric', 'turn_period', 'history_length')} == {
        'aim': schemas.RANKED_TURNS, 'metric': 'duties', 'turn_period': 'rota', 'history_length': 0}
    h.command('approver', 'policy.activate', {'reason': 'Independent review'}, rule['id'], rule['revision'])
    w = h.shift(h.workspace('Synthetic ranked rota'), start=FIRST_DAY + 'T08:00:00+02:00', end=FIRST_DAY + 'T12:00:00+02:00',
                people=[], typ=pair)['workspace']
    w = h.shift(w, start=SECOND_DAY + 'T08:00:00+02:00', end=SECOND_DAY + 'T12:00:00+02:00', people=[])['workspace']
    context, page, panel = _open(browser, cp_server, h, w, DESKTOP, 'light')
    try:
        _run(page, h, panel)
        review = panel.get_by_role('region', name='Review')
        expect(review).to_be_visible(timeout=15000)
        order = page.locator('details').filter(has=page.locator('summary', has_text='Ranked fair turns for the full proposal')).last
        expect(order.locator('summary')).to_contain_text('Order proven')
        order.locator('summary').click()
        for person, tier, turns in ((first, 'Tier 1', '2'), (second, 'Tier 2', '1')):
            row = order.locator('tbody tr').filter(has_text=names[person])
            expect(row).to_contain_text(tier)
            expect(row.locator('td').nth(7)).to_have_text(turns)
        expect(order.locator('tbody tr').filter(has_text=names[second])).to_contain_text('Fallback')
        expect(order).not_to_contain_text('Unknown')
    finally:
        context.close()
