"""A Workload line counting worked weekends: its weekend start and length are edited in the line's Settings popover,
saved on the line and read back after approval. Desktop 1440, light and dark. Synthetic data only."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate  # noqa: F401
from .test_browser_rule_catalogue import flag
from .test_browser_rule_catalogue_v2 import choose, facts_panel, line, v2_rule
from .test_browser_source_parity import THEMES, activate, entry, propose, themed
from .test_department_weekend import saturday_sunday

pytestmark = [pytest.mark.browser, pytest.mark.todays_rules]


def own(settings, label):
    row = settings.locator('.rc-line-setting').filter(has_text=label)
    row.get_by_role('radio', name='Own value', exact=True).click()
    return row


@pytest.mark.parametrize('theme', THEMES)
def test_weekend_start_and_length_edit_through_the_line_settings_popover(browser, live_server, h, theme):
    flag(h, legacy=False)
    rule = v2_rule(h, 'workload_limit', [line({'max': {'value': 1, 'level': 'mandatory'}}, measure='weekends',
        starts_on='2026-09-01', period={'kind': 'fixed', 'days': 28, 'starts_on': '2026-09-01', 'ends_on': '2026-12-01'})])
    line_id = rule['definition']['rule']['lines'][0]['id']
    context, page = themed(browser, live_server, 'coordinator', 1440, theme)
    try:
        navigate(page, f'rules/workload_limit/{line_id}')
        panel = page.locator('.rc-line-panel')
        panel.get_by_role('button', name='Edit…', exact=True).click()
        settings = page.locator('.rc-settings')
        own(settings, 'Weekend starts on').get_by_role('combobox', name='Weekend starts on', exact=True).select_option(label='Saturday')
        own(settings, 'Days in a weekend').get_by_role('spinbutton', name='Days in a weekend', exact=True).fill('3')
        settings.get_by_role('button', name='Keep', exact=True).click()
        expect(settings).to_have_count(0)
        summary = panel.locator('.rc-lp-settings').get_by_role('listitem')
        expect(summary.filter(has_text='Days in a weekend').locator('b')).to_have_text('3')
        panel.get_by_role('button', name='Keep change', exact=True).click()
        panel.get_by_role('button', name='Close panel', exact=True).click()
        propose(page, 'Weekends run Saturday to Monday')
        [saved] = entry(h, 'workload_limit')['proposed']['definition']['rule']['lines']
        quota = saved['settings']['block_quota']
        assert (quota['metric'], quota['weekend_start'], quota['weekend_days']) == ('weekends', 5, 3)
        activate(h, 'workload_limit')
        navigate(page, f'rules/workload_limit/{line_id}')
        expect(summary.filter(has_text='Days in a weekend').locator('b')).to_have_text('3')
        # The approved line reopens with the saved shape in its own controls.
        panel.get_by_role('button', name='Edit…', exact=True).click()
        start = settings.get_by_role('combobox', name='Weekend starts on', exact=True)
        expect(start).to_have_value('5')
        expect(start.locator('option:checked')).to_have_text('Saturday')
        expect(settings.get_by_role('spinbutton', name='Days in a weekend', exact=True)).to_have_value('3')
    finally:
        context.close()


def test_a_line_that_starts_counting_weekends_shows_and_saves_the_departments(browser, live_server, h):
    flag(h, legacy=False)
    saturday_sunday(h)
    rule = v2_rule(h, 'workload_limit', [line({'max': {'value': 2, 'level': 'mandatory'}}, measure='duties', period={'kind': 'calendar_month'})])
    context, page = themed(browser, live_server, 'coordinator', 1440, 'light')
    try:
        navigate(page, f"rules/workload_limit/{rule['definition']['rule']['lines'][0]['id']}")
        panel = page.locator('.rc-line-panel')
        measure, start = panel.get_by_role('combobox', name='Measure'), panel.locator('.rc-lp-settings li').filter(has_text='Weekend starts on')
        expect(start).to_have_count(0)
        measure.select_option('weekends')
        expect(start.locator('b')).to_have_text('Saturday')
        measure.select_option('duties')
        expect(start).to_have_count(0)
        measure.select_option('weekends')
        panel.get_by_role('button', name='Keep change', exact=True).click()
        panel.get_by_role('button', name='Close panel', exact=True).click()
        propose(page, 'Count weekends')
        [saved] = entry(h, 'workload_limit')['proposed']['definition']['rule']['lines']
        quota = saved['settings']['block_quota']
        assert (quota['metric'], quota['weekend_start'], quota['weekend_days']) == ('weekends', 5, 2)
    finally:
        context.close()


def test_a_personal_quota_of_weekends_keeps_the_departments_through_its_settings(browser, live_server, h):
    flag(h, legacy=False)
    saturday_sunday(h)
    context, page = themed(browser, live_server, 'coordinator', 1440, 'light')
    try:
        facts_panel(page, h.seed['people'][1]).get_by_role('button', name='Add a personal quota', exact=True).click()
        dialog = page.get_by_role('dialog', name='Add a personal quota', exact=True)
        dialog.get_by_label('Maximum', exact=True).fill('2')
        choose(page, dialog, 'Measure', 'Weekends')
        choose(page, dialog, 'Period', 'Calendar month')
        settings = page.locator('.rc-settings')
        for _ in range(2):  # kept once, it reads the same again
            dialog.get_by_role('button', name='Settings…', exact=True).click()
            expect(settings.get_by_role('combobox', name='Weekend starts on', exact=True)).to_have_value('5')
            settings.get_by_role('button', name='Keep', exact=True).click()
            expect(settings).to_have_count(0)
    finally:
        context.close()
