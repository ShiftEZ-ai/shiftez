"""A Rota tools choice or a press on the schedule made while the whole rota still loads for an earlier one is never
dropped in silence: it waits for that one read and then opens instead (the latest choice wins; the same choice twice
opens once). A read that fails says so with Retry for the choice still waiting."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, holding, live_server, planner_tool, wait_held  # noqa: F401
from .test_browser_draft_window import CHIP, TARGETS, opened_window, whole_count, whole_read, window_rota  # noqa: F401

pytestmark = pytest.mark.browser
RULES = 'Rules in this rota'
GAP = '#schedule-view button.pchip.gap[data-open="fill"]'


def test_a_second_rota_tools_choice_during_the_whole_read_opens_instead_of_the_first(browser, live_server, window_rota):
    with opened_window(browser, live_server, window_rota) as (page, reads), holding(page) as held:
        pattern = whole_read(window_rota)
        held.hold(pattern)
        planner_tool(page, RULES)
        wait_held(page, held[pattern])
        planner_tool(page, TARGETS)
        expect(page.locator('.rk-panel, .dock-panel, dialog[open]')).to_have_count(0)
        held.release(pattern)
        expect(page.locator('[data-rota-targets]')).to_contain_text('No workload targets')
        expect(page.get_by_role('dialog', name=RULES, exact=True)).to_have_count(0)
        assert whole_count(reads, window_rota) == 1, reads


def test_the_same_rota_tools_choice_twice_during_the_whole_read_opens_once(browser, live_server, window_rota):
    with opened_window(browser, live_server, window_rota) as (page, reads), holding(page) as held:
        pattern = whole_read(window_rota)
        held.hold(pattern)
        planner_tool(page, RULES)
        wait_held(page, held[pattern])
        planner_tool(page, RULES)
        held.release(pattern)
        expect(page.get_by_role('dialog', name=RULES, exact=True)).to_be_visible()
        expect(page.get_by_role('dialog', name=RULES, exact=True)).to_have_count(1)
        expect(page.locator('[data-rota-targets]')).to_have_count(0)
        assert whole_count(reads, window_rota) == 1, reads


def test_a_failed_whole_read_offers_retry_for_the_waiting_choice(browser, live_server, window_rota):
    with opened_window(browser, live_server, window_rota) as (page, reads):
        pattern = whole_read(window_rota)
        page.route(pattern, lambda route: route.fulfill(status=502, json={
            'error': {'code': 'READ_FAILED', 'message': 'Synthetic whole read failure'}}))
        planner_tool(page, RULES)
        toast = page.locator('.toast.error', has_text='Couldn’t load the whole rota.')
        expect(toast).to_be_visible()
        expect(page.get_by_role('dialog', name=RULES, exact=True)).to_have_count(0)
        page.unroute(pattern)
        toast.get_by_role('button', name='Retry', exact=True).click()
        expect(page.get_by_role('dialog', name=RULES, exact=True)).to_be_visible()
        assert whole_count(reads, window_rota) == 2, reads


def test_a_second_press_on_the_schedule_during_the_whole_read_runs_instead_of_the_first(browser, live_server, window_rota):
    with opened_window(browser, live_server, window_rota) as (page, reads), holding(page) as held:
        pattern = whole_read(window_rota)
        held.hold(pattern)
        page.locator(CHIP).first.click()
        wait_held(page, held[pattern])
        page.locator(GAP).first.click()
        expect(page.locator('.wk-panel')).to_have_count(0)
        held.release(pattern)
        # The gap's own panel (its session, a place open), not the duty chip's (the person's name as its title).
        panel = page.locator('.wk-panel')
        expect(panel.locator('#wk-panel-sub')).to_contain_text('1 place open')
        expect(panel.locator('#wk-panel-title')).to_contain_text('Window duty')
        expect(panel).to_have_count(1)
        assert whole_count(reads, window_rota) == 1, reads
