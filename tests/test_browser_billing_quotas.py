"""Classic plan quota edits and agreement snapshots, with the real billing service."""
import pytest
from playwright.sync_api import expect

from packages.contracts import schemas as s
from .test_billing_plans import PLAN, REASON, choose, save_plan
from .test_browser import PAGE_LOAD_MS, browser, live_server, save_dialog, sign_in  # noqa: F401

pytestmark = pytest.mark.browser


def test_operator_sets_and_clears_period_quotas_and_can_undo(h, browser, live_server):  # noqa: F811
    limits = {**PLAN['limits'], 'solver_jobs': 37, 'ai_jobs': None, 'api_jobs': 84}
    plan = save_plan(h, limits=limits)
    context, page = sign_in(browser, live_server, 'operator', route='configuration/plans')
    try:
        edit = page.get_by_role('button', name='Edit ' + plan['name'], exact=True)
        edit.click()
        form = page.get_by_role('dialog', name='Edit ' + plan['name'])
        group = form.get_by_role('group', name='Job quotas')
        fields = {k: group.get_by_role('spinbutton', name=label, exact=True)
                  for k, label in s.PLAN_QUOTA_LIMITS.items()}
        for key, field in fields.items():
            expect(field).to_have_value(str(limits[key] or ''))
        form.get_by_label('Reason').fill(REASON)
        low, high = s.PLAN_COUNT_LIMITS['min'], s.PLAN_COUNT_LIMITS['max']
        sent = []
        page.on('request', lambda r: sent.append(r.post_data_json) if r.url.endswith('/api/commands') else None)
        for invalid in (low - 1, low + 0.5, high + 1):
            fields['solver_jobs'].fill(str(invalid))
            form.get_by_role('button', name='Save plan').click()
            expect(fields['solver_jobs']).to_have_attribute('aria-invalid', 'true')
            expect(form).to_be_visible()
        assert not sent

        fields['solver_jobs'].clear()
        fields['ai_jobs'].fill(str(low))
        fields['api_jobs'].fill(str(high))
        save_dialog(form, 'Save plan')
        expected = {**limits, 'solver_jobs': None, 'ai_jobs': low, 'api_jobs': high}
        [command] = sent
        assert command['kind'] == 'billing.plan.save'
        assert command['target_id'] == plan['id'] and command['expected_revision'] == plan['revision']
        assert command['payload']['limits'] == expected and command['payload']['reason'] == REASON
        [saved] = h.get('operator', '/api/billing/plans')['plans']
        assert saved == {**plan, 'revision': plan['revision'] + 1, 'limits': expected}
        page.locator('#toast-tray .toast').filter(has_text='Plan saved.').get_by_role('button', name='Undo').click()
        expect(page.get_by_text('Undone. The previous values are back.')).to_be_visible()
        page.reload(wait_until='domcontentloaded')
        edit.click(timeout=PAGE_LOAD_MS)
        for key, field in fields.items():
            expect(field).to_have_value(str(limits[key] or ''))
        assert h.get('operator', '/api/billing/plans')['plans'] == [{**plan, 'revision': saved['revision'] + 1}]
    finally:
        context.close()


@pytest.mark.parametrize('width,trial', [(1280, False), (320, True)])
def test_billing_manager_sees_agreed_and_offered_period_quotas(h, browser, live_server, width, trial):  # noqa: F811
    agreed = {**PLAN['limits'], 'solver_jobs': 37, 'ai_jobs': 46, 'api_jobs': 55}
    offered = {**PLAN['limits'], 'solver_jobs': 91, 'ai_jobs': None, 'api_jobs': s.PLAN_COUNT_LIMITS['max']}
    plan = save_plan(h, limits=agreed)
    choose(h, plan, trial=trial)
    changed = save_plan(h, plan['id'], plan['revision'], limits=offered)
    alternate = save_plan(h, name='Alternate', limits={**offered, 'solver_jobs': 76})
    context, page = sign_in(browser, live_server, 'billing', {'width': width, 'height': 844},
                            phone_notice=trial, has_touch=trial)
    try:
        billing = page.locator('.billing')
        current = billing.locator('.rule-facts').first
        row = billing.get_by_role('article' if trial else 'row').filter(has_text=plan['name'])
        expect(row.get_by_text('Quotas differ', exact=True)).to_be_visible()
        for key, label in s.PLAN_QUOTA_LIMITS.items():
            expect(current.get_by_text(label, exact=True).locator('+ dd')).to_have_text(str(agreed[key]))
            value = f'{offered[key]:,}' if offered[key] else 'No limit'
            expect(row.get_by_text(f'{label} {value}', exact=True)).to_be_visible()
        expect(billing.get_by_role('button', name='Edit ' + plan['name'])).to_have_count(0)
        assert context.request.get(live_server + '/api/billing/plans').status == 403
        h.command('billing', 'billing.plan.save', {**PLAN, 'limits': agreed, 'reason': REASON},
                  plan['id'], changed['revision'], status=403)
        assert h.get('operator', '/api/billing/plans')['plans'].count(changed) == 1
        action = ('Start a trial of ' if trial else 'Choose ') + alternate['name']
        choose_button = billing.get_by_role('button', name=action, exact=True)
        if trial:
            assert billing.evaluate('root => [root, ...root.querySelectorAll("article, dd, .plan-name, .plan-name > span")]'
                                    '.every(e => e.scrollWidth <= e.clientWidth)')
            choose_button.tap()
        else:
            choose_button.click()
        dialog = page.get_by_role('dialog', name=('Try ' if trial else 'Choose ') + alternate['name'])
        for key, label in s.PLAN_QUOTA_LIMITS.items():
            quota = alternate['limits'][key]
            expect(dialog.get_by_text(label, exact=True).locator('+ dd')).to_have_text(f'{quota:,}' if quota else 'No limit')
        assert dialog.evaluate('e => e.scrollWidth <= e.clientWidth')
        save_dialog(dialog, 'Start trial' if trial else 'Choose plan')
        subscription = h.get('billing', '/api/billing')['subscription']
        assert subscription['plan_id'] == alternate['id'] and subscription['terms']['limits'] == alternate['limits']
        expect(current.get_by_text(s.PLAN_QUOTA_LIMITS['solver_jobs'], exact=True).locator('+ dd')).to_have_text('76')
    finally:
        context.close()


@pytest.mark.parametrize('route,path', [('plan-and-billing', '/api/billing'), ('plans', '/api/billing/plans')])
def test_staff_cannot_read_quota_terms_or_edit_plans(h, browser, live_server, route, path):  # noqa: F811
    save_plan(h, limits={'solver_jobs': 4567})
    context, page = sign_in(browser, live_server, 'staff')
    try:
        page.goto(live_server + '/#configuration/' + route)
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'restricted')
        expect(page.locator('.billing')).to_have_count(0)
        assert context.request.get(live_server + path).status == 403
    finally:
        context.close()
