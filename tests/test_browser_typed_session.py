"""Two planners in one rota, with the real server: a save of one session never costs the other planner what they typed.

The cases, the wording and every order of events are in test_client_duty_now.py. Here: that a real save elsewhere is heard,
that the real readings compare as the same session, and that both changes are in the rota at the end."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, expect_loaded, holding, live_server, reads_settled, route_fetch, wait_held, wait_until  # noqa: F401
from .test_browser_live_scopes import command
from .test_browser_session_address import desk, rota  # noqa: F401

pytestmark = pytest.mark.browser


def edit_second(desk, rota, **change):
    """The colleague saves the rota's other session (or the one given by `shift`)."""
    detail = desk.h.detail(rota)
    sid = change.pop('shift', rota['second'])
    shift = next(s for s in detail['shifts'] if s['id'] == sid)
    fields = ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')
    people = [{k: p[k] for k in ('person_id', 'start', 'end', 'fixed', 'participation')} for p in shift['participants']]
    payload = {'workspace_id': rota['id'], 'shift_id': sid, **{k: shift[k] for k in fields}, 'participants': people, **change}
    # Through the live server, as a colleague's own page does: its stream announces the save at once.
    command(desk.colleague, 'shift.update', payload, None, detail['workspace']['revision'])
    return desk.h.detail(rota)['workspace']['revision']


def edit_first(desk, rota):
    desk.go(rota['link'])
    expect_loaded(desk.page, 'schedule')  # on a busy machine this alone can take the time the panel is given
    desk.opened(rota['first'])
    desk.panel.get_by_role('button', name='Edit session', exact=True).click()
    form = desk.page.locator('.dock-panel form')
    expect(form.get_by_role('button', name='Save draft session', exact=True)).to_be_enabled()
    reads_settled(desk.page)
    return form


def test_a_colleagues_save_elsewhere_keeps_the_form_and_both_changes_are_saved(desk, rota):
    page, form = desk.page, edit_first(desk, rota)
    role = form.get_by_label('Participation role', exact=True).first
    answers = []
    page.on('response', lambda r: answers.append(r) if r.ok and r.url.endswith('/api/planner/preview') else None)
    # The form's own check waits for the colleague's save: one answered before it is repeated only when Save is pressed.
    with holding(page) as held:
        held.hold('**/api/planner/preview')
        role.select_option('supervisor')
        now = edit_second(desk, rota, participants=[])
        held.release('**/api/planner/preview')
        checked = lambda: [r for r in answers if r.request.post_data_json['expected_revision'] >= now]
        wait_until(page, checked, 'the form never checked again on the version after the save')
    assert checked()[-1].json()['impact']['changes']
    expect(form).to_contain_text('Not saved yet')
    expect(form).not_to_contain_text(re.compile('reopen', re.I))
    expect(role).to_have_value('supervisor')
    form.get_by_role('button', name='Save draft session', exact=True).click()
    expect(form).to_have_count(0)
    expect(page.locator('#save-state.saving, .wk-saving')).to_have_count(0)
    shifts = {s['id']: s for s in desk.h.detail(rota)['shifts']}
    assert [p['participation'] for p in shifts[rota['first']]['participants']] == ['supervisor']
    assert shifts[rota['second']]['participants'] == []


@pytest.mark.both_looks
def test_a_colleagues_save_of_the_same_session_asks_line_by_line(desk, rota):
    """Both changed the one person on it, one the role and one the overtime; the colleague also moved the end. Each keeps what the planner chose."""
    page, form = desk.page, edit_first(desk, rota)
    form.get_by_label('Participation role', exact=True).first.select_option('supervisor')
    first = next(s for s in desk.h.detail(rota)['shifts'] if s['id'] == rota['first'])
    start, end = first['start'], f"{first['end'][:11]}{int(first['end'][11:13]) + 1:02}{first['end'][13:]}"
    person = {'person_id': first['participants'][0]['person_id'], 'start': start, 'end': end, 'overtime': True}
    edit_second(desk, rota, shift=rota['first'], end=end, participants=[person])
    box = page.get_by_role('group', name='This session changed. Nothing of yours is saved yet.', exact=True)
    expect(box).to_be_visible(timeout=60000)
    expect(box.get_by_role('heading')).to_be_focused()
    go = box.get_by_role('button', name='Continue and check', exact=True)
    expect(go).to_be_disabled()
    expect(box.get_by_role('radiogroup', name='End', exact=True).get_by_role('radio', name=re.compile('^Now: '))).to_be_checked()
    box.get_by_role('radio', name='Yours: Supervisor', exact=True).click()
    go.click()
    expect(box).to_have_count(0)
    role = form.get_by_label('Participation role', exact=True).first
    expect(role).to_have_value('supervisor')
    expect(form).to_contain_text('Not saved yet')  # the check of what was chosen; a press before it would wait for it
    form.get_by_role('button', name='Save draft session', exact=True).click()
    expect(form).to_have_count(0)
    expect(page.locator('#save-state.saving, .wk-saving')).to_have_count(0)
    saved = next(s for s in desk.h.detail(rota)['shifts'] if s['id'] == rota['first'])
    assert (saved['end'], [p['participation'] for p in saved['participants']]) == (end, ['supervisor'])


def test_a_save_that_lands_during_the_forms_own_check_is_not_missed(desk, rota):
    """The check is answered for the version before it, and the page itself reads nothing while somebody types."""
    page, held = desk.page, []

    def hold(route):
        if held:
            route.continue_()
        else:
            held.append((route, route_fetch(route)))
    form = edit_first(desk, rota)
    page.route('**/api/planner/preview', hold)  # only now: held while the form opens, its opening check would never settle
    role = form.get_by_label('Participation role', exact=True).first
    role.select_option('supervisor')
    wait_held(page, held)
    role.focus()
    edit_second(desk, rota, shift=rota['first'], participants=[])
    route, answer = held[0]
    route.fulfill(response=answer)
    expect(page.get_by_role('group', name='This session changed. Nothing of yours is saved yet.', exact=True)).to_be_visible(timeout=30000)
    expect(role).to_be_focused()
    expect(role).to_have_value('supervisor')


@pytest.mark.both_looks
def test_without_any_news_the_server_refuses_the_save_and_nothing_is_overwritten(desk, rota):
    page = desk.page
    form = edit_first(desk, rota)
    form.get_by_label('Participation role', exact=True).first.select_option('supervisor')
    expect(form).to_contain_text('Not saved yet')
    page.evaluate('() => {frames_.deaf = true}')
    page.route(re.compile(r'/api/pulse(\?|$)'), lambda route: route.abort())
    theirs = edit_second(desk, rota, shift=rota['first'], participants=[])
    sent = []
    page.on('response', lambda r: sent.append(r.status) if r.url.endswith('/api/commands') else None)
    form.get_by_role('button', name='Save draft session', exact=True).click()
    # #4591: the same-day edit parks immediately; a 409 refusal rolls it back with a lasting toast whose Open again restores the conflict view.
    refused = page.locator('#toast-tray .toast').filter(has_text='was not saved')
    expect(refused).to_be_visible(timeout=30000)
    refused.get_by_role('button', name='Open again', exact=True).click()
    expect(page.get_by_role('group', name='This session changed. Nothing of yours is saved yet.', exact=True)).to_be_visible(timeout=30000)
    assert sent == [409]
    now = desk.h.detail(rota)
    assert now['workspace']['revision'] == theirs
    assert next(s for s in now['shifts'] if s['id'] == rota['first'])['participants'] == []


def test_taking_someone_off_and_locking_go_through_after_an_unheard_save(desk, rota):
    """The page has not heard of the colleague's save yet: the first sending is refused, the second carries the new version."""
    page = desk.page
    desk.go(rota['link'])
    expect_loaded(page, 'schedule')
    desk.opened(rota['first'])
    reads_settled(page)
    page.evaluate('() => {frames_.deaf = true}')
    edit_second(desk, rota, participants=[])
    sent = []
    page.on('response', lambda r: sent.append(r.status) if r.url.endswith('/api/commands') else None)
    desk.panel.get_by_role('button', name='Lock', exact=True).click()
    expect(desk.panel.get_by_role('button', name='Unlock', exact=True)).to_be_visible()
    assert sent == [409, 200]
    assert next(s for s in desk.h.detail(rota)['shifts'] if s['id'] == rota['first'])['locked']
    expect(page.locator('.toast').filter(has_text='changed while you were working')).to_have_count(0)
