"""A dated, fully elapsed publication still has a change list and independent review."""
from datetime import timedelta

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in  # noqa: F401
from .test_browser_published_changes import DESKTOP, local_today
from .test_browser_schedule import show

pytestmark = pytest.mark.browser


def test_undo_then_confirm_only_the_remaining_worked_duty(browser, live_server, h):
    from .test_published_cover_batch import stage
    from .test_worked_duty_corrections import correction

    first, second, actual = h.seed['people']
    day = local_today() - timedelta(days=4)
    rota = h.workspace('Previous cover', str(day), str(day + timedelta(days=2)))
    for offset, person in enumerate((first, second)):
        on = day + timedelta(days=offset)
        rota = h.shift(rota, f'{on}T08:00:00+02:00', f'{on}T12:00:00+02:00', people=[person])['workspace']
    pub = h.publish(rota)['publication_id']
    issued = h.get('coordinator', f'/api/publications/{pub}')['snapshot']['shifts']
    a, b = sorted(issued, key=lambda shift: shift['start'])
    staged = stage(h, pub, [correction(a, actual), correction(b, first)])
    kept = staged['changes'][0]['id']
    context, page = sign_in(browser, live_server, 'coordinator', DESKTOP)
    try:
        show(page, f'schedule/week/{day}?edit=none&source={pub}')
        page.locator('.pc-chip').click()
        panel = page.locator('.pc-panel')
        past = panel.get_by_role('region', name='What happened')
        expect(past.get_by_role('listitem')).to_have_count(2)
        past.get_by_role('button', name='Undo this change: Staff 01(test) covered for Staff 02(test)').click()
        expect(past.get_by_role('listitem')).to_have_count(1)
        expect(past).to_contain_text('Staff 03(test) covered for Staff 01(test)')
        with page.expect_response(lambda r: r.url.endswith('/api/commands')
                                  and r.request.post_data_json['kind'] == 'publication.changes.submit') as sent:
            panel.get_by_role('button', name='Send 1 change for approval').click()
        candidate = sent.value.json()['workspace']['id']
    finally:
        context.close()

    context, page = sign_in(browser, live_server, 'approver', DESKTOP)
    try:
        show(page, f'schedule?approve={candidate}')
        dialog = page.get_by_role('dialog', name='Approve changes')
        history = dialog.get_by_role('region', name='What happened')
        expect(dialog.get_by_role('region', name='What changes')).to_have_count(0)
        expect(history).to_contain_text('08:00–12:00')
        confirm = history.get_by_role('checkbox', name='I confirm Staff 03(test) covered for Staff 01(test)')
        approve = dialog.get_by_role('button', name='Approve changes', exact=True)
        expect(confirm).not_to_be_checked()
        expect(approve).to_be_disabled()
        confirm.press('Space')
        expect(approve).to_be_enabled()
        with page.expect_response(lambda r: r.url.endswith('/api/commands')
                                  and r.request.post_data_json['kind'] == 'workspace.approve') as saved:
            approve.click()
        assert saved.value.request.post_data_json['payload']['worked_duty_ids'] == [kept]
        assert saved.value.json()['workspace']['status'] == 'approved'
        assert h.get('coordinator', f'/api/publications/{pub}')['snapshot']['shifts'] == issued
    finally:
        context.close()
