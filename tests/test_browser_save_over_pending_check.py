"""A save checked in full lands on a page still holding an earlier edit's unfinished check."""
import re

import pytest
from playwright.sync_api import expect

from apps.worker.main import process_one

from .test_browser import browser, live_server, sign_in, wait_until  # noqa: F401
from .test_browser_live_scopes import command
from .test_browser_schedule import settled
from .test_home import identity

pytestmark = pytest.mark.browser


def test_a_finding_an_unread_check_cleared_does_not_outlive_the_next_save(browser, live_server, h):
    """A colleague's removal clears a finding, but only the worker's check says so. That check ends on the server before
    this page has read it, and the planner locks another session: the reply's delta compares with that newer check and
    names only the locked session, so it is no account of the findings held here: the rota is read again."""
    a, b, c = h.seed['people'][:3]
    identity(h, 'second', ['coordinator', 'approver', 'admin'])
    w = h.workspace('Synthetic rota', end='2026-10-18')
    for day, people in ((7, [a, b]), (8, [c])):
        w = h.shift(w, f'2026-10-{day:02}T08:00:00+02:00', f'2026-10-{day:02}T12:00:00+02:00', people=people)['workspace']
    crowded, other = sorted(h.detail(w)['shifts'], key=lambda s: s['start'])
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1500, 'height': 1000},
                            route=f"schedule/week/2026-10-04?edit={w['id']}")
    elsewhere, colleague = sign_in(browser, live_server, 'second')
    held, chip = [], lambda s: page.locator(f"#schedule-view .wk-cell .pchip[data-shift='{s['id']}'][data-assignment]")
    surplus = page.locator('#schedule-view .iss-mark[aria-label*="More people are scheduled than"][aria-label^="Wed 7 Oct"]')
    try:
        process_one(h.app.state.engine)  # a worker answers, so a removal's complete check is left to it
        settled(page)
        chip(other).first.click()  # the first use reads the whole rota
        expect(page.locator('.wk-panel')).to_be_visible()
        page.keyboard.press('Escape')
        expect(page.locator('.wk-panel')).to_have_count(0)
        settled(page)
        expect(surplus).to_have_count(1)
        # The check's answers wait on their way to this page.
        page.route('**/api/jobs/*/status*', lambda route: held.append(route))
        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.post_data_json['kind'] == 'job.create'):
            command(colleague, 'shift.update', {
                **{k: crowded[k] for k in ('assignment_type_id', 'location_id', 'service_ids', 'attributes', 'start', 'end')},
                'workspace_id': w['id'], 'shift_id': crowded['id'],
                'participants': [{'person_id': a, 'start': crowded['start'], 'end': crowded['end']}]},
                revision=h.detail(w)['workspace']['revision'])
        expect(chip(crowded)).to_have_count(1)
        while process_one(h.app.state.engine):
            pass
        wait_until(page, lambda: held, 'the page follows no check of the removal')
        assert h.detail(w)['workspace']['validation_current']
        # Until a check of the rota as it now is, the page hides what an older one found: it is judged after the save.
        whole = lambda r: r.request.method == 'GET' and r.url.endswith(f"/api/workspaces/{w['id']}?view=schedule")
        with page.expect_response(whole), page.expect_response(
                lambda r: r.url.endswith('/api/commands') and r.request.post_data_json['kind'] == 'shift.action') as answer:
            chip(other).first.click(button='right')
            page.get_by_role('menuitem', name=re.compile('^Lock')).click()
        reply = answer.value.json()
        assert reply['validation'].get('scope') is None
        assert crowded['id'] not in reply['delta']['findings']['shift_ids']
        for route in held:
            route.continue_()
        page.unroute('**/api/jobs/*/status*')
        settled(page)
        expect(surplus).to_have_count(0)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        elsewhere.close()
        context.close()
