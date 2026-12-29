"""The top of a phone's Schedule: what it keeps in sight, what Rota tools holds, and where the focus goes back to."""
import re

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from .test_be18_command_latency import worker_up
from .test_browser import browser, live_server, navigate, planner_tool, reads_settled, sign_in  # noqa: F401
from .test_browser_requests import PHONE

pytestmark = pytest.mark.browser


def _draft(h, checked=True):
    person = h.seed['people'][0]
    w = h.workspace('Phone top', '2026-10-04', '2026-10-11')
    for day in (5, 6):
        w = h.shift(w, f'2026-10-{day:02}T08:00:00+02:00', f'2026-10-{day:02}T12:00:00+02:00', [person])['workspace']
    if checked:
        return h.lifecycle(w, 'validate')['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, w['id']).validation = None  # nobody checked it yet
    return w


def _open(page, w):
    navigate(page, f"schedule/week/2026-10-05?edit={w['id']}")
    expect(page.locator('.ag-day').first).to_be_visible()
    reads_settled(page)


def test_a_phone_schedule_starts_with_the_rota_and_keeps_the_rest_one_press_away(browser, live_server, h):
    w = _draft(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport=PHONE)
    try:
        _open(page, w)
        bar = page.locator('.topbar .planner-bar')
        assert [b.get_attribute('aria-label') for b in bar.locator('button:visible').all()][-2:] == ['Rota tools', 'Add session']
        assert page.locator('.ag-day').first.bounding_box()['y'] < PHONE['height'] / 3
        tools = page.get_by_role('button', name='Rota tools', exact=True)
        # Each panel opened from Rota tools gives the focus back to it.
        for item, panel, close in (('Auto-schedule', page.locator('#auto-panel'), 'Close auto-schedule'),
                                   ('How to read this schedule', page.locator('.wk-panel'), 'Close help')):
            planner_tool(page, item)
            expect(panel).to_be_visible()
            panel.get_by_role('button', name=close, exact=True).click()
            expect(panel).not_to_be_visible()
            expect(tools).to_be_focused()
        planner_tool(page, 'Submit for review…')
        expect(page.get_by_role('dialog', name=re.compile('^Submit'))).to_be_visible()
    finally:
        context.close()


def test_a_phone_says_in_rota_tools_why_submit_waits(browser, live_server, h):
    worker_up(h)  # the page asks for the check, which nobody runs here
    h.live_worker = True
    w = _draft(h, checked=False)
    context, page = sign_in(browser, live_server, 'coordinator', viewport=PHONE)
    try:
        _open(page, w)
        expect(page.locator('.topbar').get_by_text(re.compile('complete check|Waits for'))).to_be_hidden()
        page.get_by_role('button', name='Rota tools', exact=True).click()
        item = page.get_by_role('menuitem', name=re.compile('^Submit for review…'))
        expect(item).to_have_attribute('aria-disabled', 'true')
        expect(item.locator('.hint')).to_have_text(re.compile('complete check|Waits for the rota check'))
    finally:
        context.close()


# The steps in the bar, and (on a phone, whose menu this opens) those in Rota tools' first group with the reason each says there
# and the one its hidden button holds: read in one go, for a check may end between two looks. A countdown's seconds don't count.
STEPS = """phone => {
  const bar = document.querySelector('.planner-bar'), name = n => n.getAttribute('aria-label') || n.textContent.trim();
  const why = (n, said) => n.getAttribute('aria-disabled') === 'true' ? said.replace(/\\d+:\\d\\d/, '') : '';
  const all = [...bar.querySelectorAll('.rota-decisions button, .auto-button, .icon-button[aria-label="How to read this schedule"]')];
  const shown = all.filter(n => n.getClientRects().length).map(name);
  if (!phone) return {steps: shown.sort()};
  bar.closest('.topbar').querySelector('[aria-label="Rota tools"]').click();
  const items = [...document.querySelector('[role=menu][aria-label="Rota tools"] [role=group][aria-label="Rota"]').querySelectorAll('[role=menuitem]')];
  const moved = items.map(n => n.querySelector('span:not(.hint)').textContent);
  return {steps: [...shown, ...moved].sort(), says: items.map(n => why(n, n.querySelector('.hint')?.textContent ?? '')),
          holds: moved.map(m => { const b = all.find(n => name(n) === m); return why(b, b.dataset.tip ?? ''); })};
}"""


@pytest.mark.parametrize('role,state,step', [('coordinator', 'draft', 'Submit for review…'), ('coordinator', 'alone', 'Merge into rota…'),
                                             ('coordinator', 'private', 'Merge into rota…'), ('approver', 'review', 'Approve rota')])
def test_a_phone_offers_every_step_a_computer_offers(browser, live_server, h, role, state, step):
    """A draft, a private draft without and with a rota to merge into, and a rota in review: the same steps on both."""
    from .test_browser_p2_groups import fork, real_rota, run_jobs
    if state == 'private':
        w = fork(h, real_rota(h)[0])
    else:
        w = _draft(h)
        run_jobs(h)
        w = h.detail(w)['workspace']
        w = fork(h, w) if state == 'alone' else h.lifecycle(w, 'submit')['workspace'] if state == 'review' else w
    context, page = sign_in(browser, live_server, role, viewport={'width': 1440, 'height': 900})
    try:
        navigate(page, f"schedule/week/{w['starts_on']}?edit={w['id']}")
        reads_settled(page)
        computer = page.evaluate(STEPS, False)
        assert step in computer['steps'], computer
        page.set_viewport_size(PHONE)
        reads_settled(page)
        phone = page.evaluate(STEPS, True)
        assert phone['steps'] == computer['steps'] and phone['says'] == phone['holds'], (phone, computer)
        expect(page.get_by_role('menu', name='Rota tools', exact=True)).to_be_visible()
    finally:
        context.close()


def test_a_phone_search_in_use_stays_in_sight_when_its_tools_fold(browser, live_server, h):
    w = _draft(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport=PHONE)
    try:
        _open(page, w)
        fold = page.locator('.planner-toolbar > .dt-fold')
        search = page.get_by_role('searchbox', name='Search sessions', exact=True)
        expect(search).to_be_hidden()
        fold.click()
        search.fill('nobody at all')
        expect(page.locator('.ag-item')).to_have_count(0)
        fold.click()
        expect(fold).to_have_attribute('aria-expanded', 'false')
        expect(search).to_be_visible()
        expect(page.locator('.planner-toolbar > .dt-saved')).to_be_hidden()
    finally:
        context.close()


def test_a_phone_says_on_the_folded_button_that_saved_views_failed(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator', viewport=PHONE)
    try:
        page.route('**/api/table-views*', lambda route: route.fulfill(
            status=500, json={'error': {'code': 'INTERNAL_ERROR', 'message': 'Temporary read error.'}}))
        _open(page, _draft(h))
        fold = page.locator('.planner-toolbar > .dt-fold')
        expect(fold).to_have_accessible_name(re.compile('Saved views unavailable$'))
        expect(fold).to_have_text('!')
        fold.click()
        page.locator('.planner-toolbar .dt-saved').click()
        page.unroute('**/api/table-views*')
        page.get_by_role('button', name='Retry loading saved views', exact=True).click()
        expect(fold).to_have_accessible_name('Search, view and filters')
        expect(fold).to_have_text('')
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_a_phone_schedule_calls_a_rest_tight_where_the_department_does(browser, live_server, h):
    """12.5 h is short on Home where the department's minimum is 11 h, and so on the Schedule: this week's and an issue's."""
    own = h.seed['people'][0]
    h.policy({'kind': 'min_rest', 'hours': 11})
    w = h.workspace('Rest rota', '2026-10-04', '2026-10-11')
    for start, end in (('05T08:00', '05T19:30'), ('06T08:00', '06T16:00')):
        w = h.shift(w, f'2026-10-{start}:00+02:00', f'2026-10-{end}:00+02:00', [own])['workspace']
    issued = h.publish(w)['publication_id']
    context, page = sign_in(browser, live_server, 'staff', viewport=PHONE)
    try:
        for query in ('', f'?source={issued}'):
            navigate(page, 'schedule/week/2026-10-05' + query)
            tight = page.locator('#schedule-view .ag-list .turnaround-meta.tight')
            expect(tight).to_have_count(2)
            expect(tight.nth(1)).to_have_text('Tight turnaround · Rest 12.5 h before · 2 days in a row')
    finally:
        context.close()
