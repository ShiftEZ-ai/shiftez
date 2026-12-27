"""A planner's page left open while the rota changes shows, after every change, exactly what a page loaded afresh shows
(#4496: a redraw keeps the grid's cells that did not change; tests/test_browser_kept_cells.py covers the grid alone)."""
import difflib
import re

import pytest
from playwright.sync_api import expect

from apps.worker.main import process_one

from .test_browser import browser, live_server, sign_in, wait_until  # noqa: F401
from .test_browser_autoschedule_live import start_run
from .test_browser_cp_sat import cp_server  # noqa: F401
from .test_browser_live_scopes import command
from .test_browser_schedule import settled
from .test_home import identity

pytestmark = pytest.mark.browser

# The grid as text: without what belongs to this one page (serial numbers, focus, widths, a change just marked).
GRID = r"""() => { const view = document.querySelector('#schedule-view'); if (!view || !view.querySelector('.wk-grid')) return null; const root = view.cloneNode(true);
  for (const n of root.querySelectorAll('.wk-panel, .lg-more, .dt-resize, .rk-mark')) n.remove();
  for (const n of [root, ...root.querySelectorAll('*')]) { n.classList.remove('is-changed', 'is-new', 'is-explained', 'rk-pinnable', 'rk-hit', 'asl-changed');
    for (const a of ['tabindex', 'style', 'aria-current', 'aria-selected', 'aria-busy', 'data-lg-width', 'data-lg-key', 'data-rk-pin']) n.removeAttribute(a);
    if (n.matches('.view-legend li')) n.removeAttribute('hidden');
    const list = [...n.attributes].map(a => [a.name, a.value.replace(/\bk\d+:/g, 'k:').replace(/(why|lock-why|field)-?\d+/g, '$1-N')]).filter(([k, v]) => k !== 'class' || v.trim()).sort();
    for (const a of [...n.attributes]) n.removeAttribute(a.name); for (const [k, v] of list) n.setAttribute(k, v); }
  return root.outerHTML.replace(/></g, '>\n<').split('\n'); }"""
# How many of the grid's drawn names and marks are the nodes seen last time.
KEPT = """() => { const all = [...document.querySelectorAll('#schedule-view .wk-cell>*')], old = all.filter(n => n.__seen).length;
  for (const n of all) n.__seen = 1; return [old, all.length]; }"""


def whole(page):
    """A page just opened reads its window first; its first use draws the whole rota, as the open page has it."""
    settled(page)
    page.locator('#schedule-view .wk-cell button.pchip:not(.sd-greychip)').first.click()
    expect(page.locator('.wk-panel')).to_be_visible()
    page.keyboard.press('Escape')
    expect(page.locator('.wk-panel')).to_have_count(0)
    settled(page)


def assert_as_fresh(page, h, what):
    """`page` comes to show what a page loaded now shows, and stays so; both let the rota's check end first."""
    fresh = page.context.new_page()
    try:
        fresh.goto(page.url)
        whole(fresh)
        seen = {}

        def same():
            while process_one(h.app.state.engine):
                pass
            seen.update(mine=page.evaluate(GRID), theirs=fresh.evaluate(GRID))
            # Not while either still waits for the check: the two hear its answer a moment apart, and alike before it proves nothing.
            waits = any(mark in line for grid in (seen['mine'], seen['theirs']) for line in grid or () for mark in ('being checked', 'wk-pending"'))
            return bool(seen['mine']) and not waits and seen['mine'] == seen['theirs']

        def differ():
            lines = difflib.unified_diff(seen['theirs'] or [], seen['mine'] or [], 'loaded afresh', 'left open', lineterm='', n=0)
            return f'after {what} the open page differs:\n' + '\n'.join([line[:400] for line in lines][:12])
        wait_until(page, same, differ)
    finally:
        fresh.close()


@pytest.mark.parametrize('view', ['Week', 'Month'])
def test_an_open_page_shows_every_change_as_a_fresh_one_does(browser, live_server, h, view):
    a, b, c = h.seed['people'][:3]
    identity(h, 'second', ['coordinator', 'approver', 'admin'])
    h.command('admin', 'role.grant', {'identity_id': h.seed['identities']['coordinator'], 'role': 'approver', 'starts_on': '2020-01-01',
                                      'reason': 'Synthetic second role'})
    w = h.workspace('Synthetic rota', end='2026-10-18')
    for day, people in ((4, [a]), (5, [b]), (6, []), (7, [a, b]), (8, [c]), (9, [a]), (12, [b, c]), (13, [])):
        w = h.shift(w, f'2026-10-{day:02}T08:00:00+02:00', f'2026-10-{day:02}T12:00:00+02:00', people=people)['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1500, 'height': 1000},
                            route=f"schedule/{view.lower()}/2026-10-04?edit={w['id']}")
    other, colleague = sign_in(browser, live_server, 'second')
    session = lambda day: next(s for s in h.detail(w)['shifts'] if s['start'].startswith(f'2026-10-{day:02}'))
    revision = lambda: h.detail(w)['workspace']['revision']

    def staff(day, people):
        s = session(day)
        command(colleague, 'shift.update', {**{k: s[k] for k in ('assignment_type_id', 'location_id', 'service_ids', 'attributes', 'start', 'end')},
                'workspace_id': w['id'], 'shift_id': s['id'],
                'participants': [{'person_id': p, 'start': s['start'], 'end': s['end']} for p in people]}, revision=revision())

    def rename(person, name):
        row = next(p for p in h.get('admin', '/api/catalogues')['people'] if p['id'] == person)
        command(colleague, 'catalogue.update', {'catalogue': 'people', 'value': {'display_name': name, 'active': True},
                                                'reason': 'Synthetic rename'}, person, row['revision'])

    def rule():
        proposal = h.command('coordinator', 'policy.create', {'name': 'Synthetic limit', 'owner': 'Synthetic owner', 'source': 'Constructed fixture',
            'starts_on': '2020-01-01', 'definition': {'rule': {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, 'scope': {},
                                                      'severity': 'mandatory', 'exception_allowed': False, 'workspace_id': None}})['record']
        command(colleague, 'policy.activate', {'reason': 'Synthetic review'}, proposal['id'], proposal['revision'])

    def lost_role():
        binding = next(x for x in h.get('admin', '/api/access')['bindings']
                       if x['identity_id'] == h.seed['identities']['coordinator'] and x['role'] == 'approver')
        command(colleague, 'role.revoke', {'reason': 'Synthetic end of a role'}, binding['id'], binding['revision'])

    def own(press, reply):
        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.method == 'POST'
                                  and r.request.post_data_json['kind'] == reply) as answer:
            press()
        assert answer.value.ok, answer.value.text()

    def remove():
        page.locator(f"#schedule-view .wk-cell .pchip[data-shift='{session(5)['id']}'][data-assignment]").first.click(button='right')
        page.get_by_role('menuitem', name=re.compile('^Remove')).click()

    def lock():
        page.locator(f"#schedule-view .wk-cell .pchip[data-shift='{session(8)['id']}'][data-assignment]").first.click(button='right')
        page.get_by_role('menuitem', name=re.compile('^Lock')).click()

    changes = [
        ('a colleague fills an open place', lambda: staff(6, [c])),
        ('a person is renamed', lambda: rename(b, 'Quite Another Name')),
        ('my own removal', lambda: own(remove, 'shift.update')),
        ('a colleague takes someone off elsewhere', lambda: staff(7, [a])),
        ('my own lock', lambda: own(lock, 'shift.action')),
        ('Undo of my lock', lambda: own(page.locator('.planner-bar [data-undo-edit]:not([aria-disabled=true])').click, 'workspace.undo')),
        ('an absence is recorded', lambda: command(colleague, 'availability.record', {
            'person_id': a, 'start': '2026-10-09T00:00:00+02:00', 'end': '2026-10-10T00:00:00+02:00', 'kind': 'recorded_leave', 'private_reason': 'Synthetic'})),
        ('a rule comes into force', rule),
        ('one of my roles ends', lost_role),
        ('a colleague empties a session', lambda: staff(12, [])),
    ]
    try:
        whole(page)
        page.evaluate(KEPT)
        kept = []
        for what, change in changes:
            change()
            assert_as_fresh(page, h, what)
            kept.append((what, *page.evaluate(KEPT)))
        print('KEPT', view, kept)
        assert sum(old for _, old, _ in kept) > sum(n for *_, n in kept) / 4, kept  # kept cells are what is compared
    finally:
        other.close()
        context.close()


def test_the_grid_after_a_live_run_is_a_fresh_one(browser, cp_server, h):
    """A live run moves names in the grid itself. Those cells are never taken for what was drawn: once the run has ended the
    grid shows the rota as saved."""
    a, b = h.seed['people'][:2]
    context, page, stream, w, (s1, s2, _) = start_run(browser, cp_server, h, [(4, 8, [a]), (4, 13, []), (6, 8, [b])], view='Week')
    try:
        grid = page.locator('#schedule-view .wk-grid')
        stream.progress = {'stage': 'improving', 'elapsed_seconds': 9, 'search_started_seconds': 3, 'time_limit_seconds': 120}
        stream.event(adds=[(s2, a)], removes=[(s1, a)])
        expect(grid.locator(f'.wk-cell .pchip[data-shift="{s2}"][data-person="{a}"]')).to_have_count(1)
        expect(grid.locator(f'.wk-cell .pchip[data-shift="{s1}"][data-person="{a}"]')).to_have_count(0)
        job = next(j for j in h.get('coordinator', f"/api/jobs?workspace_id={w['id']}")['jobs'] if j['kind'] == 'generation')
        h.command('coordinator', 'job.cancel', {'reason': 'Synthetic stop'}, job['id'])
        stream.on = False
        page.unroute_all(behavior='ignoreErrors')
        assert_as_fresh(page, h, 'a stopped live run')
        expect(page.locator(f'#schedule-view .wk-cell .pchip[data-shift="{s1}"][data-person="{a}"]')).to_have_count(1)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()
