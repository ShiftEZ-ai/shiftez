"""The answer to an edit changes its session's cell in Week and closes the editor; the page is redrawn a frame later (#4496)."""
import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction

from .test_browser import browser, live_server, sign_in  # noqa: F401
from .test_browser_check_status_next_editor import FIRST, choose, drawn, month, open_editor, save

pytestmark = pytest.mark.browser

# Every painted frame: the grid, the editor, what is said, and all that the session's cell says. Marks of a fresh change
# are left out: they come with the redraw.
FRAMES = """shift => { const seen = window.__frames = [], ids = new Map(); const look = () => {
  const grid = document.querySelector('#schedule-view .wk-grid'), cell = grid?.querySelector(`.wk-cell[data-session~="${shift}"]`);
  if (grid && !ids.has(grid)) ids.set(grid, ids.size);
  const now = {grid: ids.get(grid) ?? -1, editor: !!document.querySelector('.dock-panel form'),
    said: [...document.querySelectorAll('#toast-tray .toast:not([hidden])')].some(t => /session saved/i.test(t.textContent)),
    lock: !!cell?.classList.contains('has-lock'),
    cell: cell ? [...cell.querySelectorAll('*')].filter(n => !n.closest('svg')).map(n => [n.tagName, [...n.classList].filter(c => c !== 'is-new').sort().join(' '),
      n.getAttribute('aria-label') || '', n.dataset.tip || '', n.childElementCount ? '' : n.textContent].join('|')) : []};
  if (JSON.stringify(now) !== JSON.stringify(seen.at(-1))) seen.push(now); requestAnimationFrame(look); }; look(); }"""


def week(h, unsupervised):
    """A draft whose first session breaks a rule or not: its trainee names no supervisor."""
    w, (first, *_), names = month(h, 12)
    if unsupervised:
        with transaction(h.app.state.engine, write=True) as db:
            db.query(m.Assignment).filter_by(shift_id=first[0], person_id=first[1]).update({'supervisor_person_id': None})
        w = h.lifecycle(h.refresh_draft_baseline(h.detail(w)['workspace']), 'validate')['workspace']
    return w, first, names


@pytest.mark.both_looks
@pytest.mark.parametrize('unsupervised', [False, True], ids=['well', 'must_fix'])
def test_the_changed_cell_and_the_closed_editor_are_painted_before_the_redraw(browser, live_server, h, unsupervised):
    w, first, names = week(h, unsupervised)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 1000},
                            route=f"schedule/week/{FIRST}?edit={w['id']}")
    try:
        page.locator(drawn(first[0])).first.wait_for()
        before = page.locator(f".wk-cell[data-session~='{first[0]}'] .iss-mark").count()
        assert bool(before) == unsupervised
        choose(page, open_editor(page, first), names[first[2]])
        page.evaluate(FRAMES, first[0])
        save(page)
        page.wait_for_function('() => window.__frames.at(-1).said', timeout=60000)
        frames, new = page.evaluate('() => window.__frames'), 'with ' + names[first[2]]
        old = frames[0]['grid']
        shows = [any(new in line for line in f['cell']) for f in frames]
        early = [f for f, s in zip(frames, shows) if s and f['grid'] == old and not f['editor']]
        redrawn = next(f for f in frames if f['grid'] != old)
        assert early, frames
        assert early[-1]['cell'] == redrawn['cell'] and early[-1]['lock'] == redrawn['lock']  # nothing old stays in it
        assert not [f for f, s in zip(frames, shows) if not f['editor'] and not s]  # never closed beside the old names
        assert not [f for f in frames if f['said'] and f['grid'] == old]  # said with the page that shows all of it
    finally:
        context.close()


@pytest.mark.parametrize('schedule_look', ['default'])
def test_a_session_that_leaves_its_cell_waits_for_the_redraw(browser, live_server, h, schedule_look):
    """Moved to another time by the same edit: no cell of the old grid shows it half changed."""
    w, first, names = week(h, False)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 1000},
                            route=f"schedule/week/{FIRST}?edit={w['id']}")
    try:
        page.locator(drawn(first[0])).first.wait_for()
        choose(page, open_editor(page, first), names[first[2]])
        end = page.locator('.dock-panel form').get_by_label('End', exact=True).first
        end.fill('16:45')
        end.press('Tab')
        page.evaluate(FRAMES, first[0])
        save(page)
        page.wait_for_function('() => window.__frames.at(-1).said', timeout=60000)
        frames = page.evaluate('() => window.__frames')
        assert not [f for f in frames if f['grid'] == frames[0]['grid'] and f['cell'] != frames[0]['cell']]
        expect(page.locator(drawn(first[0])).first).to_be_visible()
    finally:
        context.close()
