"""The retire and restore dialogs say what the change will do, as the server decides it, on both entry points (Rules >
Days in a row > More actions > Retire rule, and a rule sheet's Retire rule and Restore…): each version that comes back,
or is retired again, is named as its history names it (when it was made, who approved it, what it asks), or the dialog
says that none comes back. A change that would do anything else (its reason or the rules changed) is refused and
changes nothing. A retired rule's Preview impact says what restoring it leaves in force."""
import re

import pytest
from playwright.sync_api import expect

from packages.contracts.schemas import ENDED_REASON
from .rules_support import retired_rules
from .test_browser import browser, expect_loaded, live_server, navigate, open_rule, sign_in  # noqa: F401
from .test_browser_autoschedule_budget import confirm
from .test_browser_rule_catalogue import rule_action
from .test_browser_rules_simplified import copies, policies
from .test_bulk_inverse_gates import generations
from .test_rule_templates import activate
from .test_rule_version_retire_undo import grouped, in_force, statuses, versions

pytestmark = pytest.mark.browser


@pytest.fixture(autouse=True)
def provenance_writer(monkeypatch):
    """These tests prove the new history format (common.RULE_PROVENANCE_WRITER: off, writing the previous format, until
    its follow-up switches it on); a test of the previous format switches it off again."""
    from apps.api.services import common
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', True)
REFUSED = 'The rules changed since this was shown (or the reason changes what happens), so nothing was changed.'


def returning(h, row):
    return h.get('approver', f"/api/policies/{row['id']}/retirement")['brings_back']


def test_retire_dialog_says_whether_an_earlier_version_comes_back(browser, live_server, h):
    check_retire_dialog_says_whether_an_earlier_version_comes_back(browser, live_server, h)


def test_retire_dialog_says_whether_an_earlier_version_comes_back_with_writer_off(browser, live_server, h, monkeypatch):
    from apps.api.services import common
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', False)
    check_retire_dialog_says_whether_an_earlier_version_comes_back(browser, live_server, h)


def check_retire_dialog_says_whether_an_earlier_version_comes_back(browser, live_server, h):
    a, b, c = versions(h)
    [back] = returning(h, c)
    context, page = sign_in(browser, live_server, 'approver')
    try:
        # C replaced B, which no later version replaced: retiring C brings B back, named as History names it: when it
        # was made, who approved it, and what changes back (rank line at most 3 now, at most 4 in B).
        navigate(page, 'rules/days_in_a_row')
        rule_action(page, 'Retire rule')
        dialog = page.get_by_role('dialog', name=re.compile('^Retire '))
        expect(dialog).to_contain_text('This version stops applying and the version it replaced applies again, as approved: the version of ')
        expect(dialog).to_contain_text(f"approved by {back['approved_by_name']}.")
        expect(dialog.locator('.rc-diff')).to_contain_text(re.compile(r'3\s*→\s*≤?\s*4'))
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        expect(dialog).to_have_count(0)
        assert in_force(h) == (c['id'], 3)

        h.command('approver', 'policy.retire', {'reason': 'Back to the earlier limit'}, c['id'], c['revision'])
        assert in_force(h) == (b['id'], 4)
        # B replaced A, but C, a later approved version, replaced B: retiring B brings nothing back.
        page.reload()
        expect_loaded(page, 'rules/days_in_a_row')
        rule_action(page, 'Retire rule')
        dialog = page.get_by_role('dialog', name=re.compile('^Retire '))
        expect(dialog).to_contain_text('No earlier version comes back: the version it replaced stays retired.')
        expect(dialog).not_to_contain_text('applies again')
        dialog.get_by_label('Reason', exact=True).fill('No longer needed')
        dialog.get_by_role('button', name='Retire rule', exact=True).click()
        expect(page.get_by_role('status').filter(has_text='It no longer applies to rotas being planned.')).to_be_visible()
    finally:
        context.close()
    assert statuses(h, a, b, c) == ['retired', 'retired', 'retired']


def test_retire_dialog_refuses_a_reason_that_changes_what_comes_back(browser, live_server, h):
    check_retire_dialog_refuses_a_reason_that_changes_what_comes_back(browser, live_server, h)


def test_retire_dialog_refuses_a_reason_that_changes_what_comes_back_with_writer_off(browser, live_server, h, monkeypatch):
    from apps.api.services import common
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', False)
    check_retire_dialog_refuses_a_reason_that_changes_what_comes_back(browser, live_server, h)


def check_retire_dialog_refuses_a_reason_that_changes_what_comes_back(browser, live_server, h):
    a, b, c = versions(h)
    context, page = sign_in(browser, live_server, 'approver')
    try:
        navigate(page, 'rules/days_in_a_row')
        rule_action(page, 'Retire rule')
        dialog = page.get_by_role('dialog', name=re.compile('^Retire '))
        expect(dialog).to_contain_text('the version it replaced applies again')
        # A retire because the rule has ended brings nothing back: not what the dialog showed, so nothing is retired.
        dialog.get_by_label('Reason', exact=True).fill(f'{ENDED_REASON}: synthetic')
        dialog.get_by_role('button', name='Retire rule', exact=True).click()
        expect(dialog).to_contain_text(REFUSED)
    finally:
        context.close()
    assert statuses(h, a, b, c) == ['retired', 'retired', 'active'] and in_force(h) == (c['id'], 3)


def test_rule_sheet_retire_names_each_returning_rule_and_refuses_another_outcome(browser, live_server, h):
    check_rule_sheet_retire_names_each_returning_rule_and_refuses_another_outcome(browser, live_server, h)


def test_rule_sheet_retire_names_each_returning_rule_and_refuses_another_outcome_with_writer_off(browser, live_server, h, monkeypatch):
    from apps.api.services import common
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', False)
    check_rule_sheet_retire_names_each_returning_rule_and_refuses_another_outcome(browser, live_server, h)


def check_rule_sheet_retire_names_each_returning_rule_and_refuses_another_outcome(browser, live_server, h):
    old = copies(h)
    preview = h.get('coordinator', '/api/policies/groups')
    [group] = [g for g in preview['groups'] if 'payload' in g and set(g['rule_ids']) == {p['id'] for p in old}]
    [grouped] = h.command('coordinator', 'policy.group', {'groups': [group['rule_ids']], 'reason': 'One rule with lines'})['records']
    grouped = activate(h, grouped)
    back = {r['id']: r for r in returning(h, grouped)}
    assert set(back) == {p['id'] for p in old}
    context, page = sign_in(browser, live_server, 'approver', route='rules')
    try:
        sheet = open_rule(page, 'Duty cap')
        sheet.locator('.rl-sheet-foot').get_by_role('button', name='Retire rule').click()
        dialog = page.get_by_role('dialog', name='Retire rule')
        expect(dialog).to_contain_text('The 3 rules it replaced apply again, as they were approved: ')
        # Each by its name, when it was made and who approved it, and what it asked (as Version history lists them).
        for row, limit in zip(old, (4, 5, 6)):
            expect(dialog).to_contain_text(f"{row['name']}, the version of ")
            expect(dialog).to_contain_text(f'At most {limit} duties')
        expect(dialog).to_contain_text(f"approved by {back[old[0]['id']]['approved_by_name']}")
        dialog.get_by_label('Reason', exact=True).fill(f'{ENDED_REASON}: synthetic')
        dialog.get_by_role('button', name='Retire rule').click()
        expect(dialog).to_contain_text(REFUSED)
    finally:
        context.close()
    assert {p['id'] for p in policies(h, 'active')} >= {grouped['id']}
    assert not {p['id'] for p in policies(h, 'active')} & {p['id'] for p in old}


def test_rule_sheet_restore_and_preview_name_the_versions_it_retires_again(browser, live_server, h):
    (a, b), group = generations(h, 'legacy_group')
    h.command('approver', 'policy.retire', {'reason': 'Back to the separate rules'}, group['id'], group['revision'])
    assert statuses(h, a, b, group) == ['active', 'active', 'retired']
    context, page = sign_in(browser, live_server, 'approver')
    try:
        navigate(page, 'rules')
        retired_rules(page).get_by_role('button', name=group['name'], exact=True).click()
        sheet = page.locator('.dock-panel.rule-sheet')
        # The preview is what restoring it leaves: in force as approved, without the two versions it retires again.
        sheet.get_by_role('button', name='Preview impact').click()
        preview = page.get_by_role('dialog', name='What this rule changes')
        expect(preview).to_contain_text('Restored, it applies again as it was approved. The 2 versions in force now are retired again, as shown.')
        page.keyboard.press('Escape')
        expect(preview).to_have_count(0)
        sheet.get_by_role('button', name='Restore…', exact=True).click()
        dialog = page.get_by_role('dialog', name='Restore rule')
        expect(dialog).to_contain_text('It applies again as it was approved, to rotas being planned. The 2 versions in force now are retired again: ')
        for row in (a, b):
            expect(dialog).to_contain_text(f"{row['name']}, the version of ")
        confirm(page, 'Restore rule', 'Restore rule', 'One rule again')
        expect(page.locator('.toast').filter(has_text='Rule restored.')).to_contain_text('the 2 versions it replaced are retired again')
    finally:
        context.close()
    assert statuses(h, a, b, group) == ['retired', 'retired', 'active']


def test_rule_sheet_says_which_versions_come_back_inactive_and_its_messages_agree(browser, live_server, h):
    # G23 review finding 2: a group of two versions, one approved inactive. The retire dialog and its message say which
    # applies again and which comes back inactive (never that an inactive version applies); the restore dialog names
    # the inactive one as such; the restore's Undo message says the same as the retire's.
    (a, b), g = grouped(h, (False, True))
    context, page = sign_in(browser, live_server, 'approver', route='rules')
    try:
        sheet = open_rule(page, g['name'])
        sheet.locator('.rl-sheet-foot').get_by_role('button', name='Retire rule').click()
        dialog = page.get_by_role('dialog', name='Retire rule')
        expect(dialog).to_contain_text('The 2 rules it replaced come back as they were approved. Applies again: Synthetic duty cap 2, the version of ')
        expect(dialog).to_contain_text('Back inactive or switched off, not applying to rotas being planned: Synthetic duty cap 1, the version of ')
        confirm(page, 'Retire rule', 'Retire rule', 'Back to the separate rules')
        toast = page.locator('.toast').filter(has_text='Rule retired.')
        expect(toast).to_contain_text('Applies again: Synthetic duty cap 2')
        expect(toast).to_contain_text('Back inactive or switched off, not applying to rotas being planned: Synthetic duty cap 1')
        assert statuses(h, a, b, g) == ['active', 'active', 'retired']

        navigate(page, 'rules')
        retired_rules(page).get_by_role('button', name=g['name'], exact=True).click()
        page.locator('.dock-panel.rule-sheet').get_by_role('button', name='Restore…', exact=True).click()
        dialog = page.get_by_role('dialog', name='Restore rule')
        expect(dialog).to_contain_text('It applies again as it was approved, to rotas being planned. The 2 versions in force now are retired again: ')
        expect(dialog).to_contain_text(re.compile(r'Synthetic duty cap 1, the version of [^;]* \(not applying now\)'))
        confirm(page, 'Restore rule', 'Restore rule', 'One rule again')
        toast = page.locator('.toast').filter(has_text='Rule restored.')
        expect(toast).to_contain_text('It applies again to rotas being planned, and the 2 versions it replaced are retired again.')
        assert statuses(h, a, b, g) == ['retired', 'retired', 'active']
        toast.get_by_role('button', name='Undo', exact=True).click()
        undone = page.locator('.toast').filter(has_text='Rule retired again.')
        expect(undone).to_contain_text('Applies again: Synthetic duty cap 2')
        expect(undone).to_contain_text('Back inactive or switched off, not applying to rotas being planned: Synthetic duty cap 1')
    finally:
        context.close()
    assert statuses(h, a, b, g) == ['active', 'active', 'retired']
