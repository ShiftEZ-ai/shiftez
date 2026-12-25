"""Local only, never committed: the menu entry once in a real browser, and what a planner sees."""
import pytest
from playwright.sync_api import expect
from tests.test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from tests.test_browser_rule_catalogue import flag
from tests.test_browser_rule_catalogue_v2 import reason, v2_rule
from tests.test_blank_strength_stored import earlier_build
from tests.test_rule_catalogue_api import line, person, approve
from tests.unit_seed import fast_shift, fast_workspace
pytestmark = pytest.mark.browser
SHOT = '/tmp/blank-shots/'


def test_menu_and_draft(browser, live_server, h, monkeypatch):  # noqa: F811
    flag(h, legacy=False)
    who = h.seed['people'][0]
    rank = {'conditions': [{'field': 'category_ids', 'values': [h.seed['category']]}]}
    week = {'measure': 'duties', 'period': {'kind': 'calendar_week'}}
    rule = v2_rule(h, 'workload_limit', [line(numbers={'max': {'value': 3, 'level': 'mandatory'}}, **week), line(who=rank, numbers={'max': {'value': 2, 'level': 'mandatory'}}, **week),
                                         line(who=person(who), numbers={'max': {'value': 1, 'level': 'medium'}}, **week)])
    second = rule['definition']['rule']['lines'][1]['id']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, f'rules/workload_limit/{second}')
        panel = page.locator('.rc-line-panel')
        panel.get_by_role('button', name='Maximum: mandatory', exact=True).click()
        page.screenshot(path=SHOT + '1-menu.png')
        page.get_by_role('menuitemradio', name='Same as the broader line ↰', exact=True).click()
        expect(panel.locator('.rc-strength[data-level=inherit]').first).to_have_text('↰ Mandatory')
        page.wait_for_timeout(1500)
        page.screenshot(path=SHOT + '2-line.png')
        panel.get_by_role('button', name='Keep change', exact=True).click()
        panel.get_by_role('button', name='Close panel', exact=True).click()
        page.locator('.topbar').get_by_role('button', name='Propose 1 change', exact=True).click()
        reason(page, 'Take the strength of the broader line', 'Propose')
        expect(page.locator('.rc-waiting')).to_contain_text('waiting for approval')
        [waiting] = h.get('coordinator', '/api/policies?status=proposed')['policies']
        assert [x['numbers']['max']['level'] for x in waiting['definition']['rule']['lines']] == ['mandatory', None, 'medium']
        rule = approve(h, waiting)
        import tests.test_blank_strength_stored as stored
        monkeypatch.setattr(stored, 'RULE', rule['name'])
        with earlier_build(monkeypatch):
            draft = fast_workspace(h, 'Synthetic October rota')
            for day in ('05', '06', '07'):
                draft = fast_shift(h, draft, f'2026-10-{day}T08:00:00+02:00', f'2026-10-{day}T12:00:00+02:00', people=[who])['workspace']
            assert h.lifecycle(draft, 'validate')['validation']['valid']
            issued = fast_workspace(h, 'Synthetic issued rota', '2026-10-11', '2026-10-18')
            for day in ('12', '13', '14'):
                issued = fast_shift(h, issued, f'2026-10-{day}T08:00:00+02:00', f'2026-10-{day}T12:00:00+02:00', people=[who])['workspace']
            for step, role in (('submit', 'coordinator'), ('approve', 'approver'), ('publish', 'coordinator')):
                issued = h.lifecycle(issued, step, role)['workspace']
        navigate(page, f"schedule/week/2026-10-05?edit={draft['id']}")
        page.wait_for_timeout(2500)
        page.screenshot(path=SHOT + '3-draft-before-check.png')
        print('BEFORE', page.locator('.topbar').inner_text().replace('\n', ' | ')[:400])
        pill = page.locator('[data-check-request]').first
        if pill.count() and pill.is_visible():
            pill.click()
        page.wait_for_timeout(1500)
        from apps.worker.main import process_one
        while process_one(h.app.state.engine):
            pass
        expect(page.locator('body')).to_contain_text('must fix', timeout=30000)
        page.wait_for_timeout(1500)
        page.screenshot(path=SHOT + '4-draft-after-check.png')
        print('AFTER', page.locator('body').inner_text().replace('\n', ' | ')[-500:])
        page.get_by_role('button').filter(has_text='must fix').first.click()
        page.wait_for_timeout(2000)
        page.screenshot(path=SHOT + '5-fix-list.png')
        print('FIX', page.locator('body').inner_text().replace('\n', ' | ')[-1200:])
        navigate(page, 'schedule/week/2026-10-12')
        page.wait_for_timeout(5000)
        page.screenshot(path=SHOT + '6-published.png')
        print('ISSUED', page.locator('body').inner_text().replace('\n', ' | ')[-700:])
    finally:
        context.close()
