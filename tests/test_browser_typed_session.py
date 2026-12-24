"""Two planners in one rota, with the real server: a save of one session never costs the other planner what they typed.

The cases, the wording and every order of events are in test_client_duty_now.py. Here: that a real save elsewhere is heard,
that the real readings compare as the same session, and that both changes are in the rota at the end."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, reads_settled  # noqa: F401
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
    return desk.h.command('second', 'shift.update', payload, revision=detail['workspace']['revision'])['workspace']['revision']


def edit_first(desk, rota):
    desk.go(rota['link'])
    desk.opened(rota['first'])
    desk.panel.get_by_role('button', name='Edit session', exact=True).click()
    form = desk.page.locator('.dock-panel form')
    expect(form.get_by_role('button', name='Save draft session', exact=True)).to_be_enabled()
    reads_settled(desk.page)
    return form


def test_a_colleagues_save_elsewhere_keeps_the_form_and_both_changes_are_saved(desk, rota):
    page, form = desk.page, edit_first(desk, rota)
    role = form.get_by_label('Participation role', exact=True).first
    role.select_option('supervisor')
    with page.expect_response(lambda r: r.url.endswith('/api/planner/preview') and r.ok
                              and r.request.post_data_json['expected_revision'] >= now[0]) as checked:
        now = [edit_second(desk, rota, participants=[])]
    assert checked.value.json()['impact']['changes']
    expect(form).to_contain_text('Not saved yet')
    expect(form).not_to_contain_text(re.compile('reopen', re.I))
    expect(role).to_have_value('supervisor')
    form.get_by_role('button', name='Save draft session', exact=True).click()
    expect(form).to_have_count(0)
    shifts = {s['id']: s for s in desk.h.detail(rota)['shifts']}
    assert [p['participation'] for p in shifts[rota['first']]['participants']] == ['supervisor']
    assert shifts[rota['second']]['participants'] == []


def test_a_colleagues_save_of_the_same_session_stops_the_form_and_keeps_the_typed_value(desk, rota):
    form = edit_first(desk, rota)
    role = form.get_by_label('Participation role', exact=True).first
    role.select_option('supervisor')
    edit_second(desk, rota, shift=rota['first'], participants=[])
    expect(form).to_contain_text('This session changed: the people on it. Nothing of yours is saved yet.')
    expect(role).to_have_value('supervisor')
    assert not next(s for s in desk.h.detail(rota)['shifts'] if s['id'] == rota['first'])['participants']


def test_taking_someone_off_and_locking_go_through_after_an_unheard_save(desk, rota):
    """The page has not heard of the colleague's save yet: the first sending is refused, the second carries the new version."""
    page = desk.page
    desk.go(rota['link'])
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
