"""This rota's configuration (issues 195, 199, 2340): the docked desktop panel on the per-item commands. "Differs from
the department" and "Department changed" are separate facts, a kept item says "Department changed" again after the
department's next change, a stale review is read again and never resent, Use all defaults asks for its reason, a
viewer who cannot edit reads only, and the rules group follows the department while this rota's adjustments stay."""
import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.auth import authenticate
from apps.api.db import transaction
from apps.api.services.workspace_access import append_access
from .governance_support import identity, retire_rule
from .test_browser import browser, live_server, navigate, planner_tool, sign_in  # noqa: F401
from .test_resources_calendars import update

pytestmark = pytest.mark.browser
TITLE = 'This rota’s configuration'
DESKTOP = {'width': 1440, 'height': 900}
NAME = 'Synthetic kept rank'


def captured_category(h, rota='Configuration panel rota'):
    """A category the new draft captures, then renamed by the department: one ordinary (not safety) item."""
    category = h.configure('categories', {'name': NAME, 'starts_on': '2020-01-01'})['record']
    draft = h.workspace(rota)
    category = update(h, 'categories', category, name='Synthetic first rename')
    return draft, category, f"categories.{category['id']}"


def open_panel(page, draft):
    navigate(page, f"planner/{draft['id']}")
    planner_tool(page, TITLE)
    panel = page.get_by_role('region', name=TITLE, exact=True)
    expect(panel.get_by_role('heading', name=TITLE)).to_be_visible()
    return panel


def facts(panel, item):
    return panel.locator(f'tr[data-row="{item}"] .cfg-badges .badge')


def commands_sent(page):
    """The kind of every command the page sends, in order."""
    sent = []
    page.on('request', lambda r: sent.append((r.post_data_json or {}).get('kind'))
            if r.method == 'POST' and r.url.endswith('/api/commands') else None)
    return sent




@pytest.mark.parametrize('scheme', ['light', 'dark'])
def test_two_facts_read_alone_and_a_kept_item_shows_the_next_department_change(browser, live_server, h, scheme):
    draft, category, item = captured_category(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP, color_scheme=scheme)
    try:
        panel = open_panel(page, draft)
        expect(panel.get_by_role('columnheader')).to_have_text(['Item', 'This rota', 'Department', 'Actions'])
        expect(facts(panel, item)).to_have_text(['Department changed', 'Differs from the department'])
        expect(panel.locator('.cfg-foot')).to_have_text('1 of 1 item')

        panel.get_by_role('button', name=f'Keep {NAME}', exact=True).click()
        done = page.locator('#toast-tray .toast').filter(has_text=f'Kept {NAME} for this rota.')
        expect(done.get_by_role('button', name='Undo')).to_be_visible()
        # Answered: out of the default view, still differing from the department, with no Keep to offer again.
        expect(panel.locator(f'tr[data-row="{item}"]')).to_have_count(0)
        expect(panel.locator('.cfg-empty')).to_contain_text('Nothing left to answer.')
        expect(panel.locator('.cfg-foot')).to_have_text('0 of 1 item')
        panel.get_by_role('button', name='Show all 1', exact=True).click()
        expect(panel.locator('.cfg-foot')).to_have_text('1 of 1 item')
        expect(facts(panel, item)).to_have_text(['Differs from the department', 'Kept'])
        expect(panel.get_by_role('button', name=f'Keep {NAME}', exact=True)).to_have_count(0)
        expect(panel.get_by_role('button', name=f'Use default for {NAME}', exact=True)).to_be_visible()

        update(h, 'categories', category, name='Synthetic second rename')
        page.keyboard.press('Escape')
        panel = open_panel(page, draft)
        expect(facts(panel, item)).to_have_text(['Department changed', 'Differs from the department'])
        expect(panel.get_by_role('button', name=f'Keep {NAME}', exact=True)).to_be_visible()
    finally:
        context.close()


def test_a_stale_review_is_read_again_and_waits_for_a_new_choice(browser, live_server, h):
    draft, category, item = captured_category(h, 'Stale review rota')
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    sent = commands_sent(page)
    try:
        panel = open_panel(page, draft)
        expect(facts(panel, item)).to_have_text(['Department changed', 'Differs from the department'])
        update(h, 'categories', category, name='Synthetic rename after the review')  # behind the open panel
        panel.get_by_role('button', name=f'Use default for {NAME}', exact=True).click()
        expect(panel.locator('.cfg-status')).to_have_text('The department or this draft changed since you looked; review the items again')
        expect(panel.locator(f'tr[data-row="{item}"] .cfg-dep')).to_contain_text('Synthetic rename after the review')
        assert sent.count('workspace.input.use_default') == 1, sent  # never resent with values nobody reviewed
        expect(page.locator('#toast-tray .toast')).to_have_count(0)  # said once, in the panel
        assert h.get('coordinator', f"/api/workspaces/{draft['id']}/inputs")['items'][0]['default_changed']
    finally:
        context.close()


def test_use_all_defaults_asks_for_a_reason_and_binds_what_was_reviewed(browser, live_server, h):
    draft, _, item = captured_category(h, 'Use all defaults rota')
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    sent = commands_sent(page)
    try:
        panel = open_panel(page, draft)
        panel.get_by_role('button', name='Use all defaults', exact=True).click()
        ask = page.get_by_role('dialog', name='Use all defaults')
        ask.get_by_role('button', name='Use all defaults', exact=True).click()
        expect(ask.get_by_label('Reason')).to_be_focused()
        assert 'workspace.input.use_all_defaults' not in sent, sent  # the reason is required: nothing is sent without it
        ask.get_by_label('Reason').fill('Follow the department again (test)')
        ask.get_by_role('button', name='Use all defaults', exact=True).click()
        done = page.locator('#toast-tray .toast').filter(has_text='This rota uses the department’s values.')
        expect(done.get_by_role('button', name='Undo')).to_be_visible()
        expect(panel.locator('.cfg-empty')).to_contain_text('Everything matches the department.')
        done.get_by_role('button', name='Undo').click()
        expect(facts(panel, item)).to_have_text(['Department changed', 'Differs from the department'])
    finally:
        context.close()


def test_a_viewer_who_cannot_edit_reads_the_facts_with_no_actions(browser, live_server, h):
    draft, _, item = captured_category(h, 'Shared configuration rota')
    identity(h, 'other_coordinator', ['coordinator'])
    with transaction(h.app.state.engine, write=True) as db:
        actor = authenticate(db, h.client('coordinator').cookies.get('rota_session'), settings=h.settings)
        append_access(db, actor, db.get(m.Workspace, draft['id']), 'shared', 'sandbox', 'Synthetic sandbox sharing')
    context, page = sign_in(browser, live_server, 'other_coordinator', viewport=DESKTOP)
    try:
        panel = open_panel(page, draft)
        expect(facts(panel, item)).to_have_text(['Department changed', 'Differs from the department'])
        expect(panel.get_by_role('columnheader')).to_have_text(['Item', 'This rota', 'Department'])
        for name in ('Keep all', 'Use all defaults', 'Use defaults', 'Keep', 'Use default'):
            expect(panel.get_by_role('button', name=name)).to_have_count(0)
    finally:
        context.close()


def test_rules_group_follows_the_department_and_keeps_this_rotas_adjustments(browser, live_server, h):
    adjusted = h.policy({'kind': 'max_hours', 'hours': 12, 'window_days': 7})
    retired = h.policy({'kind': 'max_hours', 'hours': 40, 'window_days': 7})
    draft = h.workspace('Rules group rota')
    draft = h.command('coordinator', 'workspace.rule_adjust', {'policy_id': adjusted['id'], 'mode': 'off',
                      'reason': 'Rule paused for this rota'}, draft['id'], draft['revision'])['workspace']
    retire_rule(h, retired, 'Synthetic department retirement')
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        panel = open_panel(page, draft)
        rules = panel.locator('tbody').filter(has=page.get_by_role('heading', name='Rules and adjustments'))
        expect(rules.locator('.cfg-rule .badge')).to_have_text('1 department change')
        rules.get_by_role('button', name='Use defaults for Rules and adjustments', exact=True).click()
        expect(page.locator('#toast-tray .toast').filter(has_text='Rules and adjustments use the department values.')).to_be_visible()
        expect(rules.locator('.cfg-rule .badge')).to_have_count(0)
        workspace = h.detail(draft)['workspace']
        assert [a['policy_id'] for a in workspace['rule_adjustments']] == [adjusted['id']]
        assert retired['id'] not in {p['id'] for p in h.snapshot(workspace)['policies']}
    finally:
        context.close()
