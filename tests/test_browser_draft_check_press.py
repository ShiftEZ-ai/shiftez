"""Exchange and Move check by themselves while the person is still in the note. One press on their button then saves what was
checked, once; anything that really changed since is checked or saved anew."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in, navigate, planner_tool  # noqa: F401
from .test_browser_manual_supervision_journey import open_manual_week
from .test_browser_schedule import at
from .test_browser_w3_session_form import edit_session

pytestmark = pytest.mark.browser
CHECKED = re.compile('Not saved yet')


def open_exchange(page, h):
    first, second, _ = h.seed['people']
    w = h.shift(h.workspace(), people=[first])['workspace']
    w = h.shift(w, *at(6), people=[second])['workspace']
    navigate(page, 'planner/' + w['id'])
    planner_tool(page, 'Exchange two assignments')
    dialog = page.get_by_role('dialog', name='Exchange two assignments')
    for index, label in enumerate(('First assignment', 'Second assignment')):
        pick(dialog.get_by_label(label, exact=True), index)
    return dialog, dialog.get_by_role('button', name='Exchange', exact=True), 'draft.swap'


def open_move(page, h):
    person = h.seed['people'][0]
    w = h.shift(h.workspace(), people=[person])['workspace']
    source = h.detail(w)['shifts'][0]
    w = h.shift(w, *at(6), people=[])['workspace']
    w = h.lifecycle(w, 'validate')['workspace']
    open_manual_week(page, w)
    page.locator(f"button.pchip[data-shift='{source['id']}'][data-person='{person}']").press('Shift+F10')
    page.get_by_role('menuitem', name='Move to…', exact=True).press('Enter')
    dialog = page.get_by_role('dialog').filter(has=page.get_by_label('Move to session', exact=True))
    return dialog, dialog.get_by_role('button', name='Move', exact=True), 'draft.move'


def pick(field, index):
    """What the shared picker does with a choice: the value, then input and change."""
    field.evaluate("""(select, index) => {
        select.value = [...select.options].filter(o => o.value && !o.disabled)[index].value;
        for (const type of ['input', 'change']) select.dispatchEvent(new Event(type, {bubbles: true}));}""", index)


def requests_of(page):
    """The dialog's own checks and saves; the page also sends commands of its own, such as the rota check."""
    own = ('draft.swap', 'draft.move')
    checks, saves = [], []
    page.on('request', lambda r: checks.append(r.post_data_json) if r.url.endswith('/api/planner/preview') and r.post_data_json['kind'] in own else None)
    page.on('request', lambda r: saves.append(r.post_data_json) if r.url.endswith('/api/commands') and r.post_data_json['kind'] in own else None)
    return checks, saves


DIALOGS = pytest.mark.parametrize('opened', [open_exchange, open_move], ids=['exchange', 'move'])


@DIALOGS
def test_one_press_after_the_check_saves_what_was_checked_once(browser, live_server, h, opened):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        dialog, save, kind = opened(page, h)
        note = dialog.get_by_label('Change reason', exact=True)
        checks, saves = requests_of(page)
        with page.expect_response(lambda r: r.url.endswith('/api/planner/preview')
                and r.request.post_data_json['payload']['reason'] == 'Typed note') as checked:
            note.press_sequentially('Typed note')
        expect(dialog.get_by_text(CHECKED)).to_be_visible()
        expect(note).to_be_focused()
        expect(save).to_be_enabled()
        asked = len(checks)
        save.click()
        expect(dialog).to_have_count(0)
        assert [(s['kind'], s['payload']['reason'], s['expected_fingerprint']) for s in saves] == [
            (kind, 'Typed note', checked.value.json()['source_fingerprint'])]
        assert len(checks) == asked
    finally:
        context.close()


@DIALOGS
def test_text_pasted_after_the_check_is_what_one_press_saves(browser, live_server, h, opened):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        dialog, save, kind = opened(page, h)
        note = dialog.get_by_label('Change reason', exact=True)
        _, saves = requests_of(page)
        note.press_sequentially('Typed note')
        expect(dialog.get_by_text(CHECKED)).to_be_visible()
        page.keyboard.insert_text(', and pasted')  # one input event, as a paste
        save.click()
        expect(dialog).to_have_count(0)
        assert [(s['kind'], s['payload']['reason'], s.get('expected_fingerprint')) for s in saves] == [
            (kind, 'Typed note, and pasted', None)]
    finally:
        context.close()


@DIALOGS
@pytest.mark.parametrize('typed', [True, False])
def test_text_that_changed_without_typing_is_checked_again(browser, live_server, h, opened, typed):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        dialog, _, _ = opened(page, h)
        note = dialog.get_by_label('Change reason', exact=True)
        if typed:
            note.press_sequentially('Typed note')
        expect(dialog.get_by_text(CHECKED)).to_be_visible()
        with page.expect_response(lambda r: r.url.endswith('/api/planner/preview')
                and r.request.post_data_json['payload']['reason'] == 'Filled in by a tool'):
            note.evaluate("n => {n.value = 'Filled in by a tool'; n.dispatchEvent(new Event('change', {bubbles: true}));}")
        expect(dialog.get_by_text(CHECKED)).to_be_visible()
    finally:
        context.close()


def test_a_pick_changed_after_the_check_is_checked_again(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        dialog, _, _ = open_exchange(page, h)
        expect(dialog.get_by_text(CHECKED)).to_be_visible()
        with page.expect_request('**/api/planner/preview'):
            pick(dialog.get_by_label('Second assignment', exact=True), 0)
    finally:
        context.close()


def test_a_time_changed_after_the_check_is_checked_again(browser, live_server, h):
    h.shift(h.workspace())
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        form = edit_session(page)
        end = form.get_by_label('Session end', exact=True)
        ends = []
        page.on('request', lambda r: ends.append(r.post_data_json['payload']['end']) if r.url.endswith('/api/planner/preview') else None)
        end.fill('2026-10-04T11:00')
        expect(form.get_by_text(CHECKED)).to_be_visible(timeout=20000)
        asked = ends[-1]
        with page.expect_request(lambda r: r.url.endswith('/api/planner/preview') and r.post_data_json['payload']['end'] != asked):
            end.fill('2026-10-04T10:30')
            end.press('Tab')
    finally:
        context.close()
