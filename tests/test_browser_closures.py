"""Configuration › Closures: a coordinator shuts a location for whole days or hours, changes it, and opens it again."""
from datetime import timedelta
import re

from playwright.sync_api import expect
import pytest

from packages.domain.time import now
from .test_browser import browser, live_server, sign_in, navigate  # noqa: F401

pytestmark = pytest.mark.browser


def closures(h):
    return h.get('coordinator', '/api/catalogues')['closures']


def test_coordinator_closes_changes_and_reopens_a_location(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'configuration/closures')
        page.get_by_role('button', name='Close a location').click()
        dialog = page.get_by_role('dialog', name='Close a location')
        dialog.get_by_label('Location', exact=True).select_option(h.seed['locations'][0])
        dialog.get_by_label('Reason', exact=True).fill('Synthetic building work')
        dialog.get_by_role('button', name='Close location').click()
        row = page.locator('.config-pane tbody tr').filter(has_text='Synthetic building work')
        expect(row).to_contain_text('Closed now')
        [made] = closures(h)
        from datetime import datetime
        assert datetime.fromisoformat(made['end']) - datetime.fromisoformat(made['start']) in (
            timedelta(hours=23), timedelta(days=1), timedelta(hours=25)), 'one whole local day'

        row.get_by_role('button', name=re.compile('^Edit closure')).click()
        dialog = page.get_by_role('dialog', name='Edit closure')
        expect(dialog.get_by_label('Whole days', exact=True)).to_be_checked()
        dialog.get_by_label('Whole days', exact=True).uncheck()
        dialog.get_by_label('Closes at', exact=True).fill('09:00')
        dialog.get_by_label('Opens again at', exact=True).fill('11:30')
        dialog.get_by_role('button', name='Save closure').click()
        expect(row).to_contain_text('09:00')
        [changed] = closures(h)
        assert datetime.fromisoformat(changed['end']) - datetime.fromisoformat(changed['start']) == timedelta(hours=2, minutes=30)

        row.locator('[aria-haspopup=menu]').first.click()
        page.get_by_role('menuitem', name='Remove closure').click()
        expect(page.get_by_text('No closures yet')).to_be_visible()
        assert closures(h) == []
        page.get_by_role('button', name='Undo').first.click()
        expect(row).to_contain_text('09:00')
        assert closures(h)[0]['start'] == changed['start']
    finally:
        context.close()


def test_a_closure_is_changed_only_at_its_current_revision_and_never_by_staff(h):
    value = {'location_id': h.seed['locations'][0], 'start': '2026-10-06T08:00:00+00:00', 'end': '2026-10-07T08:00:00+00:00',
             'reason': 'Synthetic closure'}
    row = h.command('coordinator', 'closure.create', value)['record']
    saved = h.command('admin', 'closure.update', {**value, 'reason': 'Longer work'}, row['id'], row['revision'])
    assert saved['previous_value']['reason'] == 'Synthetic closure' and saved['record']['revision'] == row['revision'] + 1
    h.command('coordinator', 'closure.remove', {'reason': 'Stale page'}, row['id'], row['revision'], status=409)
    h.command('staff', 'closure.remove', {'reason': 'Not theirs'}, row['id'], saved['record']['revision'], status=403)
    assert [c['id'] for c in closures(h)] == [row['id']]
