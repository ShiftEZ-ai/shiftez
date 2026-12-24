"""A mandatory limit that holds for a year: the author reads its end, and before Submit, on Home and on Rules it is said and renewed."""
import re
from datetime import date

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from .test_block_limit_dates import limit
from .test_browser import browser, live_server, navigate, open_rota, sign_in  # noqa: F401
from .test_browser_rule_catalogue import flag
from .test_browser_rule_catalogue_v2 import v2_rule

pytestmark = pytest.mark.browser


def proposed(h):
    [rule] = h.get('approver', '/api/policies?status=proposed')['policies']
    return rule


def test_the_author_reads_the_end_before_proposing_and_the_approver_too(browser, live_server, h):  # noqa: F811
    flag(h, legacy=False)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    navigate(page, 'rules/workload_limit')
    page.get_by_role('button', name=re.compile('^New line')).click()
    page.get_by_role('option', name='Everyone', exact=True).click()
    panel = page.locator('.rc-line-panel')
    panel.get_by_label('Maximum', exact=True).fill('1')
    panel.get_by_role('button', name=re.compile('^Maximum: ')).click()
    page.get_by_role('menuitemradio', name='Mandatory', exact=True).click()
    panel.get_by_label('Period', exact=True).select_option('block')
    end = '3 Oct 2026 → 2 Oct 2027 (end set by the app)'
    expect(panel.locator('.rc-says')).to_contain_text(end)
    panel.get_by_role('button', name='Keep change', exact=True).click()
    expect(page.locator('main tbody .rule-valid')).to_have_text(end)
    panel.get_by_role('button', name='Close panel', exact=True).click()
    page.get_by_role('button', name='← Rules', exact=True).click()
    rule = page.locator('main li.rt-item').filter(has_text='Workload limit')
    rule.get_by_role('button', name='Workload limit lines', exact=True).click()
    expect(rule.locator('.rule-valid')).to_have_text(end)
    page.locator('.topbar').get_by_role('button', name=re.compile('^Propose')).click()
    dialog = page.get_by_role('dialog')
    expect(dialog).to_contain_text(end)
    dialog.get_by_label('Reason', exact=True).fill('Synthetic reason')
    dialog.get_by_role('button', name='Propose', exact=True).click()
    expect(dialog).to_have_count(0)
    navigate(page, 'rules/workload_limit')
    expect(page.locator('.rc-waiting')).to_contain_text('3 Oct 2026 → 2 Oct 2027after one year')
    context.close()
    [line] = proposed(h)['definition']['rule']['lines']
    assert (line['starts_on'], line['ends_on']) == ('2026-10-03', '2027-10-03')
    context, page = sign_in(browser, live_server, 'approver', {'width': 1440, 'height': 900})
    navigate(page, 'rules/workload_limit')
    page.get_by_role('button', name='Review and approve', exact=True).click()
    expect(page.locator('.rc-line-panel')).to_contain_text('Ends 2 Oct 2027, after one year.')
    context.close()


def test_after_its_end_it_is_said_everywhere_and_renewed_it_counts_again(browser, live_server, h):  # noqa: F811
    flag(h, legacy=False)
    rule = v2_rule(h, 'workload_limit', [limit(1)])
    with transaction(h.app.state.engine, write=True) as db:  # written a year and a day ago
        row = db.get(m.Policy, rule['id'])
        [last_year] = [{**line, 'starts_on': '2025-10-02', 'ends_on': '2026-10-02'} for line in row.definition['rule']['lines']]
        row.starts_on = date(2025, 10, 2)
        row.definition = {**row.definition, 'rule': {**row.definition['rule'], 'lines': [last_year]}}
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    draft = h.workspace(name='Week', start='2026-10-04', end='2026-10-18')
    for day in ('05', '07'):
        h.shift(h.detail(draft)['workspace'], start=f'2026-10-{day}T08:00:00+02:00', end=f'2026-10-{day}T12:00:00+02:00')

    def errors():
        h.command('coordinator', 'workspace.validate', {'reason': 'Synthetic check'}, draft['id'], h.detail(draft)['workspace']['revision'])
        return [one['code'] for one in h.detail(draft)['workspace']['validation']['findings'] if one['severity'] == 'error']
    assert errors() == []
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    said = '1 mandatory limit has run out'
    expect(page.locator('main')).to_contain_text(said)
    navigate(page, 'rules')
    expect(page.locator('main li.rt-item').filter(has_text='Workload limit')).to_contain_text('1 line needs attention')
    open_rota(page, draft['id'])
    page.get_by_role('button', name='Submit for review…', exact=True).click()
    dialog = page.get_by_role('dialog')
    expect(dialog).to_contain_text(said)
    expect(dialog.get_by_role('button', name='Submit for review', exact=True)).to_be_enabled()
    dialog.get_by_role('button', name=re.compile('^Open')).click()
    row = page.locator('tr.rt-issue')
    expect(row).to_contain_text('Ended 1 Oct 2026. No longer checked')
    expect(row).not_to_contain_text('Recommended')
    expect(row.get_by_role('button')).to_have_text(['Workload limit', 'Renew for a year from 2 Oct 2026', 'Leave it ended · acknowledge…'])
    row.get_by_role('button', name='Renew for a year from 2 Oct 2026', exact=True).click()
    page.locator('.topbar').get_by_role('button', name=re.compile('^Propose')).click()
    dialog = page.get_by_role('dialog')
    expect(dialog).to_contain_text('≤ 1 duties per block · Mandatory · 2 Oct 2026 → 1 Oct 2027')
    dialog.get_by_label('Reason', exact=True).fill('Synthetic reason')
    dialog.get_by_role('button', name='Propose', exact=True).click()
    expect(dialog).to_have_count(0)
    context.close()
    waiting = proposed(h)
    old, new = waiting['definition']['rule']['lines']
    assert old == last_year
    assert {**new, 'id': old['id'], 'starts_on': old['starts_on'], 'ends_on': old['ends_on']} == old
    assert (new['starts_on'], new['ends_on']) == ('2026-10-02', '2027-10-02')
    h.command('approver', 'policy.activate', {'reason': 'Independent review'}, waiting['id'], waiting['revision'])
    assert errors() == ['QUOTA_ABOVE_MAXIMUM']
