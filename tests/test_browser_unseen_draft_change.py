"""Two planners, each with their own sign-in, change the same draft. One of them presses Save in a dialog that was opened
before the other one's change. Without a check on screen nothing is saved over that change, or a second time, unseen."""
import re

import pytest
from playwright.sync_api import expect

from .browser_acceptance_support import shot
from .governance_support import identity
from .test_browser import browser, live_server, open_session, planner_tool, sign_in  # noqa: F401
from .test_browser_schedule import at, show
from .test_browser_schedule_views import view
from .test_browser_save_maybe_stored import close_exchange as close, stored
from .test_series_reconciliation import amend_template, template

pytestmark = pytest.mark.browser
COPIED = ('The rota changed before this copy was checked, so nothing was saved. Another planner may have made the same copy. '
          'Close this and look at the rota first. Copy again only if these sessions are missing.')
UPDATED = ('The rota changed before this update was checked, so nothing was saved. Another planner may have changed these '
           'sessions, and this update would replace that. See below what would change now, and save again only if you still want it.')
THU, FRI, MON = 15, 16, 19


@pytest.fixture
def planners(browser, live_server, h):
    """The two planners' pages: two browser contexts, two sessions."""
    identity(h, 'second_coordinator', ['coordinator'])
    opened = []
    try:
        for name in ('coordinator', 'second_coordinator'):
            opened.append(sign_in(browser, live_server, name))
        yield [page for _, page in opened]
    finally:
        for context, _ in opened:
            context.close()


def quiet_rota(h, *days):
    """Sessions that need nobody: every check of this draft finds nothing, the case in which a second save went unseen."""
    kind = h.configure('assignment_types', {'name': 'Open clinic', 'starts_on': '2020-01-01',
        'definition': {'purpose': 'staffed', 'requirements': [{'from_minute': 0, 'minimum': 0}]}})['record']['id']
    w = h.workspace('Quiet draft', '2026-10-14', '2026-10-21')
    for day in days:
        w = h.shift(w, *at(day), people=[], typ=kind)['workspace']
    return w, kind


def recurring_rota(h):
    """Morning clinic on Thursday and Friday, and a session of its own on Monday."""
    w, kind = quiet_rota(h, MON)
    series = template(h, days=(3, 4), assignment_type_id=kind)
    w = h.command('coordinator', 'series.expand', {'workspace_id': w['id'], 'series_ids': [series['id']]},
                  revision=w['revision'])['workspace']
    return w, series


def starts(h, w):
    """What the server holds: the day and hour each session starts, in the department's time."""
    return [(int(s['start'][8:10]), int(s['start'][11:13]) + 2) for s in sorted(h.detail(w)['shifts'], key=lambda s: s['start'])]


def week(page, w):
    show(page, f"schedule/week/2026-10-14?edit={w['id']}")


def open_copy(page, w):
    """Copy to… for the draft's first session, to the Friday."""
    week(page, w)
    view(page).locator('.wk-check').first.click()
    expect(view(page).locator('.wk-check').first).to_be_checked()
    bar = page.locator('#selection-bar')
    expect(bar).to_contain_text('1')  # drawn after the tick
    copy = bar.get_by_role('button', name='Copy', exact=True)
    if copy.count():
        copy.click()
    else:
        bar.get_by_role('button', name=re.compile('More')).click()
        page.get_by_role('menuitem', name='Copy', exact=True).click()
    dialog = page.get_by_role('dialog', name=re.compile(r'^Copy 1 session to'))
    dialog.get_by_label('First day of the copies', exact=True).fill('2026-10-16')
    return dialog, dialog.get_by_role('button', name='Copy into draft', exact=True)


def open_update(page, w, replace=True):
    week(page, w)
    planner_tool(page, 'Update recurring sessions')
    dialog = page.get_by_role('dialog', name='Update recurring sessions', exact=True)
    if replace:
        dialog.get_by_role('checkbox', name=re.compile('^I reviewed replacing manual changes')).check()
    dialog.get_by_label('Change reason', exact=True).fill('Synthetic update note')
    return dialog, dialog.get_by_role('button', name='Update sessions', exact=True)


def move_to_ten(page, w, day):
    """The other planner moves that day's session from 08:00 to 10:00 in its own form."""
    week(page, w)
    open_session(page, f'{day} Oct')
    page.get_by_role('button', name='Edit session', exact=True).click()
    form = page.locator('.dock-panel')
    form.get_by_label('Session start', exact=True).fill(f'2026-10-{day}T10:00')
    form.get_by_label('Session end', exact=True).fill(f'2026-10-{day}T14:00')
    with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.post_data_json['kind'] == 'shift.update') as saved:
        form.get_by_role('button', name='Save draft session', exact=True).click()
    assert saved.value.ok, saved.value.text()


def commands(page, kind):
    sent = []
    page.on('request', lambda r: sent.append(r.post_data_json['expected_revision'])
            if r.url.endswith('/api/commands') and r.post_data_json['kind'] == kind else None)
    return sent


def answered(page):
    """The press has had its answer: the dialog closed as saved, or says why not."""
    page.wait_for_function("""() => {const open = document.querySelector('dialog[open]');
        return !open || !!open.querySelector('.notice.warning, .notice.error, [role=alert]');}""")


def check_on_screen(dialog):
    dialog.get_by_role('button', name='Calculate draft impact', exact=True).click()
    expect(dialog.get_by_text('Not saved yet')).to_be_visible()


def test_the_same_copy_by_another_planner_is_not_made_a_second_time_unseen(planners, h):
    mine, other = planners
    w, _ = quiet_rota(h, 14)
    dialog, save = open_copy(mine, w)
    theirs, their_save = open_copy(other, w)
    their_save.click()
    expect(theirs).to_have_count(0)
    once = stored(h, w)
    assert starts(h, w) == [(14, 8), (FRI, 8)]
    sent = commands(mine, 'shift.copy')
    save.click()
    answered(mine)
    assert stored(h, w) == once, 'copied a second time without a second press'
    expect(dialog.get_by_text(COPIED)).to_be_in_viewport()
    expect(dialog.locator('.fx-session').filter(has_text='New session')).to_be_visible()  # what would be added
    assert sent == [w['revision']]
    shot(mine, 'copy-notice', full_page=False)
    save.click()  # the planner's own decision
    expect(dialog).to_have_count(0)
    assert starts(h, w) == [(14, 8), (FRI, 8), (FRI, 8)]


def test_closing_the_copy_as_told_shows_the_other_planners_copy(planners, h):
    mine, other = planners
    w, _ = quiet_rota(h, 14)
    dialog, save = open_copy(mine, w)
    theirs, their_save = open_copy(other, w)
    their_save.click()
    expect(theirs).to_have_count(0)
    save.click()
    said = dialog.get_by_text(COPIED)
    wide = mine.viewport_size
    mine.set_viewport_size({'width': 390, 'height': 844})
    said.scroll_into_view_if_needed()
    expect(said).to_be_in_viewport(ratio=1)  # whole, also in a window as narrow as a phone
    shot(mine, 'copy-notice-narrow', full_page=False)
    mine.set_viewport_size(wide)
    close(mine, dialog)
    expect(view(mine).locator('.wk-check')).to_have_count(2)  # the first session and its copy
    assert starts(h, w) == [(14, 8), (FRI, 8)]


def test_another_planners_change_to_a_recurring_session_is_not_replaced_unseen(planners, h):
    mine, other = planners
    w, _ = recurring_rota(h)
    dialog, save = open_update(mine, w)
    move_to_ten(other, w, THU)
    theirs = stored(h, w)
    assert starts(h, w) == [(THU, 10), (FRI, 8), (MON, 8)]
    sent = commands(mine, 'series.reconcile')
    save.click()
    answered(mine)
    assert stored(h, w) == theirs, 'replaced without a second press'
    expect(dialog.get_by_text(UPDATED)).to_be_in_viewport()
    row = dialog.locator('.fx-session').filter(has_text='15 Oct')
    expect(row.locator('.fx-what')).to_contain_text(re.compile(r'was .*15 Oct · 10:00'))  # what the other planner chose
    expect(row.locator('.fx-spot')).to_contain_text('08:00')
    assert sent == [w['revision']]
    shot(mine, 'update-notice', full_page=False)
    save.click()  # the planner's own decision
    expect(dialog).to_have_count(0)
    assert starts(h, w) == [(THU, 8), (FRI, 8), (MON, 8)]


def test_an_update_whose_check_was_on_screen_and_is_still_the_same_saves_with_one_press(planners, h):
    mine, other = planners
    w, series = recurring_rota(h)
    amend_template(h, series)  # 09:00 from now on
    dialog, save = open_update(mine, w)
    check_on_screen(dialog)
    move_to_ten(other, w, MON)  # a session that is not one of the series
    sent = commands(mine, 'series.reconcile')
    save.click()
    expect(dialog).to_have_count(0)
    assert starts(h, w) == [(THU, 9), (FRI, 9), (MON, 10)]
    assert sent == [w['revision'], w['revision'] + 1]


def test_a_copy_checked_before_another_planner_made_the_same_one_is_not_made_a_second_time_unseen(planners, h):
    """Nothing in the new check tells the two apart: the server names the sessions to be added anew in every check, and that
    alone keeps a copy from ever saving again by itself."""
    mine, other = planners
    w, _ = quiet_rota(h, 14)
    dialog, save = open_copy(mine, w)
    check_on_screen(dialog)
    theirs, their_save = open_copy(other, w)
    their_save.click()
    expect(theirs).to_have_count(0)
    once = stored(h, w)
    save.click()
    expect(dialog.get_by_text(re.compile('^The rota changed while you were working'))).to_be_in_viewport()
    assert stored(h, w) == once
    save.click()
    expect(dialog).to_have_count(0)
    assert starts(h, w) == [(14, 8), (FRI, 8), (FRI, 8)]


def test_an_update_without_the_tick_saves_by_itself_when_nothing_of_its_own_was_changed(planners, h):
    mine, other = planners
    w, series = recurring_rota(h)
    amend_template(h, series)  # 09:00 from now on
    dialog, save = open_update(mine, w, replace=False)
    move_to_ten(other, w, MON)
    sent = commands(mine, 'series.reconcile')
    save.click()
    expect(dialog).to_have_count(0)
    assert starts(h, w) == [(THU, 9), (FRI, 9), (MON, 10)]
    assert sent == [w['revision'], w['revision'] + 1]


def test_an_update_without_the_tick_is_still_refused_over_another_planners_change(planners, h):
    mine, other = planners
    w, _ = recurring_rota(h)
    dialog, save = open_update(mine, w, replace=False)
    move_to_ten(other, w, THU)
    theirs = stored(h, w)
    save.click()
    answered(mine)
    expect(dialog.get_by_text(re.compile('^This slice contains manual changes'))).to_be_visible()
    assert stored(h, w) == theirs
