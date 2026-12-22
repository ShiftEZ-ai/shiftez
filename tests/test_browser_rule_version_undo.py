"""The Undo toast after retiring a revised rule (Rules > Days in a row > More actions > Retire rule) puts back exactly
the retired version in one server step; it never leaves an older, looser version in force."""
import json
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, open_rule, sign_in  # noqa: F401
from .test_browser_rule_catalogue import rule_action
from .test_rule_version_retire_undo import in_force, versions
from .rules_support import retired_rules
from .test_browser_autoschedule_budget import confirm
from .test_bulk_inverse_gates import generations
from .test_bulk import REASON

pytestmark = pytest.mark.browser


@pytest.fixture(autouse=True)
def provenance_writer(monkeypatch):
    """Start with the current history format unless a journey switches before server startup."""
    from apps.api.services import common
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', True)


def test_undo_after_retiring_a_revised_rule_restores_the_retired_version(browser, live_server, h):
    check_retirement_undo(browser, live_server, h, 'policy.restore')


def test_retirement_undo_with_the_previous_history_format(browser, request, h, monkeypatch):
    from apps.api.services import common
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', False)
    live_server = request.getfixturevalue('live_server')
    check_retirement_undo(browser, live_server, h, 'bulk.apply')


def check_retirement_undo(browser, live_server, h, expected_command):
    a, b, c = versions(h)
    context, page = sign_in(browser, live_server, 'approver')
    sent = []
    page.on('request', lambda r: sent.append(json.loads(r.post_data or '{}').get('kind'))
            if r.method == 'POST' and r.url.endswith('/api/commands') else None)
    try:
        navigate(page, 'rules/days_in_a_row')
        rule_action(page, 'Retire rule')
        dialog = page.get_by_role('dialog', name=re.compile('^Retire '))
        dialog.get_by_label('Reason', exact=True).fill('Back to the earlier limit')
        dialog.get_by_role('button', name='Retire rule', exact=True).click()
        toast = page.locator('.toast').filter(has_text='The version it replaced applies again')
        expect(toast).to_be_visible()
        assert in_force(h) == (b['id'], 4)
        sent.clear()
        toast.get_by_role('button', name='Undo', exact=True).click()
        expect(page.get_by_text('Retirement undone: the rule is back as it was approved.', exact=True)).to_be_visible()
        expect(page.get_by_text(re.compile(r'\d+ of \d+ undone'))).to_have_count(0)
        # One atomic server step in both formats.
        assert [k for k in sent if k in ('bulk.apply', 'policy.retire', 'policy.restore')] == [expected_command]
    finally:
        context.close()
    assert in_force(h) == (c['id'], 3)


def test_rule_sheet_restore_undo_puts_back_the_versions_the_restore_retired(browser, request, h):
    """Review B2: Restore on the rule sheet retires the rules the group's retirement had brought back; its Undo is the
    server's exact inverse (never a retire that brings nothing back, which would leave no rule in force)."""
    check_restore_undo(browser, request, h)


def test_rule_sheet_restore_undo_after_writer_rollback(browser, request, h, monkeypatch):
    check_restore_undo(browser, request, h, rollback=monkeypatch)


def check_restore_undo(browser, request, h, *, rollback=None):
    originals, group = generations(h, 'legacy_group')
    retired = h.command('approver', 'policy.retire', {'reason': REASON}, group['id'], group['revision'])
    assert set(retired['restored_ids']) == {row['id'] for row in originals}
    if rollback:
        from apps.api.services import common
        rollback.setattr(common, 'RULE_PROVENANCE_WRITER', False)

    def statuses():
        found = {p['id']: p['status'] for s in ('active', 'retired') for p in h.get('approver', '/api/policies?status=' + s)['policies']}
        return found[group['id']], [found[row['id']] for row in originals]

    live_server = request.getfixturevalue('live_server')
    context, page = sign_in(browser, live_server, 'approver')
    sent = []
    page.on('request', lambda r: sent.append(json.loads(r.post_data or '{}').get('kind'))
            if r.method == 'POST' and r.url.endswith('/api/commands') else None)
    try:
        navigate(page, 'rules')
        retired_rules(page).get_by_role('button', name=group['name'], exact=True).click()
        page.locator('.dock-panel.rule-sheet').get_by_role('button', name='Restore…', exact=True).click()
        confirm(page, 'Restore rule', 'Restore rule', 'Back to the grouped rule')
        toast = page.locator('.toast').filter(has_text='Rule restored.')
        expect(toast).to_contain_text('the 2 versions it replaced are retired again')
        assert statuses() == ('active', ['retired', 'retired'])
        sent.clear()
        toast.get_by_role('button', name='Undo', exact=True).click()
        expect(page.locator('.toast').filter(has_text='Rule retired again.')).to_contain_text(
            'The 2 rules it replaced apply again, as they were approved: ')
        # One server step: the retire of the group that brings back exactly those two versions.
        assert [k for k in sent if k in ('bulk.apply', 'policy.retire', 'policy.restore')] == ['policy.retire']
    finally:
        context.close()
    assert statuses() == ('retired', ['active', 'active'])
