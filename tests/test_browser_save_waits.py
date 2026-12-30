"""Save pressed while the people list is still on its way (#4510), on the real page and server. Every other case of the wait
is in test_client_save_waits.py; here: that one real press saves, that a failure is said where the person looks, and what
only a browser does (the one person in a list is filled in by itself)."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, expect_loaded, holding, live_server  # noqa: F401
from .test_browser_session_address import desk, rota  # noqa: F401

pytestmark = pytest.mark.browser
PEOPLE = '**/api/people-picker?*'


def edit_first(desk, rota):
    desk.go(rota['link'])
    expect_loaded(desk.page, 'schedule')  # on a busy machine this alone can take the time the panel is given
    desk.opened(rota['first'])
    desk.panel.get_by_role('button', name='Edit session', exact=True).click()
    return desk.page.locator('.dock-panel form')


def commands(page):
    sent = []
    page.on('request', lambda r: sent.append(r.post_data_json['kind']) if r.url.endswith('/api/commands') else None)
    return sent


def participants(desk, rota):
    return next(s for s in desk.h.detail(rota)['shifts'] if s['id'] == rota['first'])['participants']


def test_one_press_while_the_people_list_is_on_its_way_saves_once(desk, rota):
    page, sent = desk.page, commands(desk.page)
    with holding(page) as held:
        held.hold(PEOPLE)
        form = edit_first(desk, rota)
        role = form.get_by_label('Participation role', exact=True).first
        role.select_option('supervisor')
        form.get_by_role('button', name='Save draft session', exact=True).click()
        expect(form.get_by_role('button', name='Waiting for the people list…', exact=True)).to_be_disabled()
        assert sent == []
        held.release(PEOPLE)
        expect(form).to_have_count(0)
        expect(page.locator('#save-state.saving, .wk-saving')).to_have_count(0)
    assert sent == ['shift.update']
    assert [p['participation'] for p in participants(desk, rota)] == ['supervisor']


def test_a_failed_people_list_is_said_in_view_and_is_one_press_away(desk, rota):
    page, sent = desk.page, commands(desk.page)
    with holding(page) as held:
        held.hold(PEOPLE)
        form = edit_first(desk, rota)
        save = form.get_by_role('button', name='Save draft session', exact=True)
        save.click()
        expect(form.get_by_role('button', name='Waiting for the people list…', exact=True)).to_be_visible()
        held[PEOPLE].pop().abort()
        said = form.get_by_text('Couldn’t load the people list. Nothing was saved.')
        expect(said).to_be_in_viewport(ratio=1)
        expect(save).to_be_enabled()
        # One failure, one box, one button: the list's own box is back as soon as this one goes.
        failures = form.get_by_text('Couldn’t load the people list').filter(visible=True)
        again = form.get_by_role('button', name='Retry loading the people list', exact=True)
        expect(failures).to_have_count(1)
        expect(again).to_have_count(0)
        form.get_by_label('Participation role', exact=True).first.select_option('supervisor')
        expect(said).to_have_count(0)
        expect(failures).to_have_count(1)
        expect(again).to_be_visible()
        save.click()
        expect(said).to_be_in_viewport(ratio=1)
        expect(failures).to_have_count(1)
        expect(again).to_have_count(0)
        held.release(PEOPLE)
    form.get_by_role('button', name='Try again', exact=True).click()
    expect(form.get_by_text('Loaded. Press “Save draft session” to save.')).to_be_in_viewport(ratio=1)
    expect(said).to_have_count(0)
    expect(save).to_be_focused()
    assert sent == []
    save.click()
    expect(form).to_have_count(0)
    expect(page.locator('#save-state.saving, .wk-saving')).to_have_count(0)
    assert sent == ['shift.update']


def test_the_only_person_in_the_list_is_shown_before_they_are_saved(desk, rota):
    page, sent = desk.page, commands(desk.page)
    before = participants(desk, rota)
    held = []
    page.route(PEOPLE, lambda route: held.append(route))
    form = edit_first(desk, rota)
    form.get_by_role('button', name='Remove participant', exact=True).click()
    form.get_by_role('button', name='Add participant', exact=True).click()
    form.get_by_role('button', name='Save draft session', exact=True).click()
    expect(form.get_by_role('button', name='Waiting for the people list…', exact=True)).to_be_visible()
    one = before[0]['person_id']
    for route in held:
        route.fulfill(json={'people': [{'id': one, 'name': 'Synthetic only one', 'ambiguous': False}], 'has_more': False, 'sharing': False})
    expect(form.get_by_text('This changed while the people list loaded. Nothing was saved. Check it, then save again.')).to_be_visible()
    expect(form.locator('select[name="Participant"]')).to_have_value(one)
    assert sent == []
    assert participants(desk, rota) == before
