"""Score review (owner, 7 Nov 2026; docs/design/score-review.md): Configuration › Auto-schedule & scoring › Score review
lists every soft rule line of a draft with its tier, weight and points lost (the server's read), Must lines last and not
editable; a tier is changed through the governed rule proposal (another person approves; Undo withdraws); the score's
weights and tiers have a History with Restore; the footer's "Why this score" links to it. 1440 and 390, light and dark."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import (browser, config_section, live_server, navigate, open_rota, pause_clock, reads_settled,  # noqa: F401
                           reads_settled_in_press, sign_in, step_clock, wait_held, wait_until)
from .test_browser_rule_catalogue import flag
from .test_browser_rule_catalogue_v2 import line, v2_rule

pytestmark = pytest.mark.browser
VIEWS = [pytest.param(1440, 'light', id='1440-light'), pytest.param(1440, 'dark', id='1440-dark'),
         pytest.param(390, 'light', id='390-light'), pytest.param(390, 'dark', id='390-dark')]


# Two turns of the page's task queue, which a held clock does not stop: an answered read has drawn by then.
OUTLINE_AGE = "() => {const sk = document.querySelector('#main .page-sk'); return sk ? performance.now() - Number(sk.dataset.born) : -1;}"
DRAWN = '''async () => { for (let i = 0; i < 2; i++) await new Promise(done => {
  const c = new MessageChannel(); c.port1.onmessage = done; c.port2.postMessage(0); }); }'''


def _world(h):
    """An advisory weekly cap (medium) the draft breaks, and a Must rest rule it breaks too (so it has must-fix)."""
    flag(h, legacy=False)
    cap = v2_rule(h, 'workload_limit', [line({'max': {'value': 1, 'level': 'medium'}}, measure='duties', period={'kind': 'calendar_week'})])
    v2_rule(h, 'duty_spacing', [line({'min': {'value': 11, 'level': 'mandatory'}})])
    a = h.seed['people'][0]
    w = h.shift(h.workspace('Score review draft'), start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[a])['workspace']
    w = h.shift(w, start='2026-10-05T13:00:00+02:00', end='2026-10-05T17:00:00+02:00', people=[a])['workspace']
    w = h.command('coordinator', 'workspace.validate', {'reason': 'Routine rota check'}, w['id'], w['revision'])['workspace']
    review = h.get('coordinator', f"/api/workspaces/{w['id']}/score-review")
    soft = next(l for l in review['lines'] if l['rule_id'] == cap['id'])
    return w, review, soft


def _open(browser, origin, role, w, width, theme):
    context, page = sign_in(browser, origin, role, viewport={'width': width, 'height': 900 if width > 400 else 844})
    page.emulate_media(color_scheme=theme)
    navigate(page, f"configuration/auto_schedule?tab=score&draft={w['id']}")
    return context, page


@pytest.mark.parametrize('width,theme', VIEWS)
def test_every_soft_line_with_its_tier_weight_and_points_lost(browser, live_server, h, width, theme):
    w, review, soft = _world(h)
    context, page = _open(browser, live_server, 'admin', w, width, theme)
    try:
        expect(page.get_by_role('tab', name='Score review')).to_have_attribute('aria-selected', 'true')
        pane = page.locator('.score-review')
        # The score as the footer says it, and the parts that lost points (no zero parts).
        shown = review['score']['score']
        expect(pane.locator('.sr-score b')).to_have_text(str(int(shown)) if float(shown).is_integer() else str(shown))
        expect(pane.get_by_role('button', name='About the score')).to_have_attribute('data-tip', re.compile('fills required places first'))
        for part, c in review['score']['components'].items():
            if not c['lost']:
                expect(pane.locator('.sr-parts')).not_to_contain_text(part.capitalize())
        # The soft line: its tier is a choice, its points and reach the server's.
        tier = pane.get_by_role('combobox', name=re.compile(f"^Tier of {re.escape(soft['name'])}"))
        expect(tier).to_have_value(soft['level'])
        lost = round(soft['lost_points'], 1)
        said = str(int(lost)) if float(lost).is_integer() else str(lost)
        expect(pane.locator('.sr-lost b').filter(has_text=re.compile(f'^{re.escape(said)}$')).first).to_be_visible()
        expect(pane).to_contain_text(f"{soft['session_count']} session")
        # The Must line: listed, never a choice.
        expect(pane.get_by_text('Must', exact=True).first).to_be_visible()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
    finally:
        context.close()


@pytest.mark.parametrize('first', ['review', 'page'])
def test_the_line_count_sits_in_the_footer_whichever_read_ends_first(browser, live_server, h, first):
    """The list's count has one place, the status footer (E13), whether the review was read before the page was shown or
    after it (it stayed in the list's toolbar)."""
    w, _, _ = _world(h)
    context, page = sign_in(browser, live_server, 'admin', viewport={'width': 1440, 'height': 900})
    held = []
    try:
        reads_settled(page)  # Home's own late refresh would draw the next page a second time, straight over its outline
        reading = '**/api/policies/capabilities' if first == 'review' else f"**/api/workspaces/{w['id']}/score-review*"
        page.route(reading, lambda route: held.append(route))
        if first == 'review':
            # The page's clock stands from here and moves by hand only. What Home still had in hand is done before the page
            # is left: a live update (it waits 300 ms) would draw the next page a second time, straight over its outline.
            pause_clock(page)
            reads_settled_in_press(page)
        page.evaluate("id => { location.hash = `configuration/auto_schedule?tab=score&draft=${id}`; }", w['id'])
        if first == 'review':
            # Once its skeleton has shown (300 ms), a page stays off screen until that has stood 400 ms (loading.ts settle):
            # with the clock held in between, the review is read while the page is still off screen.
            wait_until(page, lambda: held or step_clock(page), 'the request was never intercepted')
            page.clock.fast_forward(400)
            assert 300 <= page.evaluate(OUTLINE_AGE) < 700
            with page.expect_response(lambda r: '/score-review' in r.url) as lines_read, \
                    page.expect_response(lambda r: '/api/rules/catalogue' in r.url) as rules_read:
                held.pop().continue_()
            for read in (lines_read, rules_read):
                read.value.finished()
            page.evaluate(DRAWN)
            expect(page.locator('#main .page-sk')).to_have_count(1)
            expect(page.locator('.score-review')).to_have_count(0)
            page.clock.resume()
        else:
            expect(page.get_by_role('tab', name='Score review')).to_have_attribute('aria-selected', 'true')
            wait_held(page, held)
            expect(page.locator('.score-review')).to_have_count(0)
            held.pop().continue_()
        shown = page.locator('.score-review tbody tr[data-row]')
        expect(shown.first).to_be_visible()
        expect(page.locator('.app-footer .page-status .dt-count')).to_have_text(f'{shown.count()} rule lines')
        expect(page.locator('.dt-count')).to_have_count(1)  # in one place
    finally:
        for route in held:
            route.continue_()
        context.close()


def test_a_tier_change_is_a_governed_proposal_with_undo(browser, live_server, h):
    w, review, soft = _world(h)
    context, page = _open(browser, live_server, 'coordinator', w, 1440, 'light')
    try:
        # A coordinator's section is the Score review only: no department settings tabs.
        expect(page.get_by_role('tab', name='Main choices')).to_have_count(0)
        nav = page.get_by_role('navigation', name='Configuration sections')
        expect(config_section(page, 'Auto-schedule & scoring')).to_be_visible()
        tier = page.get_by_role('combobox', name=re.compile(f"^Tier of {re.escape(soft['name'])}"))
        tier.select_option('high')
        dialog = page.get_by_role('dialog', name=re.compile(f"^Propose High for {re.escape(soft['name'])}"))
        dialog.get_by_label('Reason', exact=True).fill('This cap matters more than other goals')
        dialog.get_by_role('button', name='Propose', exact=True).click()
        toast = page.locator('.toast').filter(has_text='Proposed')
        expect(toast).to_be_visible()
        expect(toast.get_by_role('button', name='Undo')).to_be_visible()
        # Nothing applies until another person approves: the line shows the proposal and is not editable meanwhile.
        pane = page.locator('.score-review')
        expect(pane.get_by_text('Proposed', exact=True).first).to_be_visible()
        expect(pane.get_by_role('combobox', name=re.compile(f"^Tier of {re.escape(soft['name'])}"))).to_have_count(0)
        entries = h.get('coordinator', '/api/rules/catalogue?version=2')['entries']
        entry = next(e for e in entries if (e.get('rule') or {}).get('id') == soft['rule_id'])
        assert entry['proposed'] and h.get('coordinator', f"/api/workspaces/{w['id']}/score-review")['lines']  # still in force
    finally:
        context.close()


def test_score_settings_history_restores_an_earlier_version(browser, live_server, h):
    w, _, _ = _world(h)
    current = h.get('admin', '/api/score-settings')
    h.command('admin', 'score.settings', {'definition': {**current['definition'], 'strengths': {'low': 1, 'medium': 4, 'high': 12, 'critical': 30}},
                                          'reason': 'Calibrate tiers'}, h.seed['department_id'], current['settings']['revision'])
    context, page = sign_in(browser, live_server, 'admin', viewport={'width': 1440, 'height': 900})
    try:
        navigate(page, 'configuration/auto_schedule')
        page.get_by_role('tab', name='Main choices').click()
        page.get_by_role('button', name='History', exact=True).click()
        dialog = page.get_by_role('dialog', name='Score settings history')
        versions = h.get('admin', '/api/score-settings?history=true')['versions']
        expect(dialog.get_by_role('row')).to_have_count(len(versions) + 1)  # header + every version, newest first
        expect(dialog.get_by_role('row').nth(1)).to_contain_text('tiers 1 / 4 / 12 / 30')
        expect(dialog.get_by_role('row').nth(1).get_by_role('button', name=re.compile('^Restore'))).to_have_count(0)  # current
        dialog.get_by_role('button', name=f"Restore version {current['settings']['revision']}").click()
        confirm = page.get_by_role('dialog', name=f"Restore version {current['settings']['revision']}")
        confirm.get_by_label('Reason', exact=True).fill('Back to the agreed tiers')
        confirm.get_by_role('button', name='Restore', exact=True).click()
        expect(page.locator('.toast').filter(has_text='Score settings restored.')).to_be_visible()
        assert h.get('admin', '/api/score-settings')['definition'] == current['definition']
    finally:
        context.close()


def test_why_this_score_opens_the_drafts_score_review(browser, live_server, h):
    w, _, _ = _world(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        open_rota(page, w['id'])
        page.locator('.app-footer .score-pill').first.click()
        page.get_by_role('button', name='Review rule scores', exact=True).click()
        expect(page).to_have_url(re.compile(rf"#configuration/auto_schedule\?.*draft={w['id']}"))
        expect(page.locator('.score-review .sr-tier').first).to_be_visible()
    finally:
        context.close()
