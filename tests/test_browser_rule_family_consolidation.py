"""A rule's page names the other versions of its family before an edit and proposes the one version that replaces them."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_rule_catalogue import catalogue_rule, flag, line, shot

pytestmark = pytest.mark.browser


def test_a_rota_only_rule_is_named_and_combined_into_one_proposed_version(browser, live_server, h):  # noqa: F811
    flag(h)
    rota = h.workspace('Synthetic October rota')
    current = catalogue_rule(h, 'duties_per_week', [line({'max': {'value': 5}})])
    only = h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'week'}, workspace_id=rota['id'])
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    try:
        navigate(page, 'rules/duties_per_week')
        conflict = page.locator('.rc-family')
        expect(conflict).to_contain_text('2 versions of this rule apply on the same dates.')
        expect(conflict).to_contain_text(f'Rota-only rule “{only["name"]}” · Synthetic October rota · version {only["revision"]}')
        shot(page, 'rule-family-page', full_page=False)
        conflict.get_by_role('button', name='Combine into one version…').click()
        dialog = page.get_by_role('dialog', name='Combine into one version of Duties per week')
        expect(dialog).to_contain_text('only on the dates both apply')
        expect(dialog).to_contain_text(f'“{only["name"]}”')
        expect(dialog).to_contain_text('≤ 3')
        expect(dialog).to_contain_text('Published rotas keep the rules they were approved under.')
        shot(page, 'rule-family-dialog', full_page=False)
        dialog.get_by_label('Reason').fill('One version for this family')
        dialog.get_by_role('button', name='Propose', exact=True).click()
        expect(dialog).to_have_count(0)
        expect(page.locator('.rc-family')).to_have_count(0)  # a waiting change is decided first
        [entry] = [e for e in h.get('approver', '/api/rules/catalogue')['entries'] if e['id'] == 'duties_per_week']
        assert entry['proposed']['definition']['merged_ids'] == [current['id'], only['id']]
        expect(page.locator('.rc-waiting .rc-replaces')).to_contain_text(f'“{only["name"]}”')
        assert not errors
    finally:
        context.close()
    # The approver reads the replaced rule, its old and new number and which rotas follow, where they decide.
    context, page = sign_in(browser, live_server, 'approver', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'rules/duties_per_week')
        page.get_by_role('button', name='Review and approve').click()
        replaced = page.locator('.rc-line-panel .rc-replaces')
        expect(replaced).to_contain_text(f'“{only["name"]}”')
        expect(replaced).to_contain_text('≤ 3')
        expect(replaced).to_contain_text('Published rotas keep the rules they were approved under.')
        shot(page, 'rule-family-approver', full_page=False)
    finally:
        context.close()
