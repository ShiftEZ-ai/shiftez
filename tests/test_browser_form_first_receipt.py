"""A new record is saved, the answer is lost, and the person presses again: the form first asks for the receipt of that
save, so no second record arises (real server, real browser, #4295)."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, open_config, sign_in, wait_held  # noqa: F401
from .test_browser_leave_types import pick
from .test_browser_reload_saves import WAITS, deploy, open_page, press_reload
from .test_browser_requests import new_request
from .test_browser_save_maybe_stored import save_without_an_answer
from .test_browser_session import end_sessions, identify_again

pytestmark = pytest.mark.browser
STORED = 'Your earlier save went through after all, so nothing was saved again.'
EDITS = 'What you changed since is not in it.'


def absences(h):
    return sorted((r['id'], r['start'], r['end']) for r in
                  h.get('coordinator', '/api/availability?start=2026-11-01&end=2026-12-01')['availability'])


def leave_days(dialog):
    dialog.get_by_label('Type', exact=True).select_option(label='Annual')
    expect(dialog.get_by_label('All day')).to_be_checked()
    dialog.get_by_label('First day', exact=True).fill('2026-11-10')
    dialog.get_by_label('Last day', exact=True).fill('2026-11-11')
    dialog.get_by_label('Reason', exact=True).fill('Synthetic first')


def leave(page, h, people=('Staff 01(test)',)):
    dialog = new_request(page, 'Record leave or absence')
    pick(dialog, 'People', people)
    leave_days(dialog)
    return dialog, lambda: dialog.get_by_label('Reason', exact=True).fill('Synthetic second'), lambda: absences(h)


def leave_for_two(page, h):
    return leave(page, h, ('Staff 01(test)', 'Staff 02(test)'))


def leave_request(page, h):
    dialog = new_request(page, 'Leave')
    leave_days(dialog)
    return dialog, lambda: dialog.get_by_label('Last day', exact=True).fill('2026-11-12'), lambda: sorted(
        (r['id'], r['end']) for r in h.get('coordinator', '/api/requests/all?type=leave&limit=200')['items'])


FORMS = {'leave': (leave, 'coordinator', 'availability.record', 1), 'leave-for-two': (leave_for_two, 'coordinator', 'bulk.apply', 2),
         'leave-request': (leave_request, 'staff', 'request.create', 1)}


def opened(browser, live_server, h, name):
    form, role, kind, records = FORMS[name]
    context, page = sign_in(browser, live_server, role)
    navigate(page, 'requests')
    dialog, edit, stored = form(page, h)
    assert stored() == []
    return context, page, dialog, edit, stored, kind, records


def requests_from_now(page):
    sent, asked = [], []

    def note(request):
        if request.url.endswith(('/api/commands', '/api/commands/preview')):
            sent.append(request.url.rsplit('/api/', 1)[1])
        elif '/api/commands/' in request.url:
            asked.append(request.url.rsplit('/', 1)[1])
    page.on('request', note)
    return sent, asked


@pytest.mark.parametrize('name,changed', [('leave-for-two', False), ('leave', True), ('leave-request', True)])
def test_a_second_press_after_a_save_without_an_answer_creates_no_second_record(browser, live_server, h, name, changed):
    context, page, dialog, edit, stored, kind, records = opened(browser, live_server, h, name)
    try:
        save = dialog.locator('button[type=submit]')
        first = save_without_an_answer(page, dialog, save, kind)
        once = stored()
        assert len(once) == records
        if changed:
            edit()
        sent, asked = requests_from_now(page)
        save.click()
        page.wait_for_function('''() => {const open = document.querySelector('dialog[open]');
            return !open || /went through after all|may be saved already/.test(open.textContent);}''')
        assert stored() == once, 'the second press created another record'
        expect(dialog).to_contain_text(STORED)
        (expect(dialog).to_contain_text if changed else expect(dialog).not_to_contain_text)(EDITS)
        expect(save).to_be_disabled()
        assert sent == [] and set(asked) <= {first['key']}  # the page may have asked by itself before the press
        # The page behind shows what was saved.
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        if changed:
            page.get_by_role('button', name=re.compile('^Discard')).click()
        expect(dialog).to_have_count(0)
        if name == 'leave-request':
            expect(page.locator('#main tbody tr[data-row]')).to_have_count(records)
    finally:
        context.close()


def test_a_save_refused_because_the_session_ended_is_sent_again_after_signing_in(browser, live_server, h):
    """A 401 is an answer: nothing was stored, so there is no receipt to ask for and the changed values are the one record."""
    context, page, dialog, edit, stored, kind, records = opened(browser, live_server, h, 'leave')
    try:
        held = []

        def hold(route):
            if route.request.post_data_json.get('kind') == kind and not held:
                held.append(route)
            else:
                route.continue_()
        page.route('**/api/commands', hold)
        save = dialog.locator('button[type=submit]')
        save.click()
        wait_held(page, held)
        end_sessions(h, page)
        with page.expect_response(lambda r: r.url.endswith('/api/commands')) as answer:
            held[0].continue_()
        assert answer.value.status == 401
        shade = page.locator('dialog.login-resume')
        expect(shade.get_by_role('status')).to_be_visible()
        identify_again(shade, 'coordinator')[1].click()
        expect(shade).to_have_count(0)
        expect(save).to_be_enabled()
        expect(dialog).to_contain_text('You are signed in again, and what you entered is still here. Press “Record leave” to save it.')
        expect(dialog).not_to_contain_text('expired')
        assert stored() == []
        edit()
        sent, asked = requests_from_now(page)
        save.click()
        expect(dialog).to_have_count(0)
        assert (sent, asked, len(stored())) == (['commands'], [], 1)
    finally:
        context.close()


def tags(h):
    return [t['name'] for t in h.get('coordinator', '/api/catalogues')['tags'] if t['name'].startswith('Synthetic')]


def test_a_pressed_reload_waits_for_the_answer_about_the_first_save(browser, live_server, h):
    """The tag form stands beside the page, so the bar's Reload can be pressed while the form asks for the receipt."""
    context, page = open_page(browser, live_server, 'coordinator', 'home')
    held = []
    try:
        open_config(page, 'Tags')
        page.evaluate('() => {window.sameDocument = true;}')
        page.locator('.config-pane').get_by_role('button', name='New tag', exact=True).click()
        panel = page.get_by_role('region', name='New tag')
        name = panel.get_by_label('Name', exact=True)
        name.fill('Synthetic_first')
        save = panel.get_by_role('button', name='Save tag', exact=True)
        # Held from the start: the page may ask by itself before the form does, and both wait for that one answer.
        page.route('**/api/commands/*', lambda route: held.append(route))
        save_without_an_answer(page, panel, save, 'catalogue.create')
        assert tags(h) == ['Synthetic_first']
        name.fill('Synthetic_second')
        deploy(page)
        save.click()
        wait_held(page, held)
        press_reload(page)
        expect(page.locator('#toast-tray')).to_contain_text(WAITS, timeout=15000)
        question = page.get_by_role('dialog', name='Leave this page?', exact=True)
        expect(question).to_have_count(0)
        assert page.evaluate('() => window.sameDocument') is True
        held[0].continue_()
        # Answered: now the page asks about what was typed since, as before any reload.
        question.get_by_role('button', name='Keep editing', exact=True).click()
        expect(panel).to_contain_text('Your earlier save went through after all, so nothing was saved again. What you changed since is not in it.')
        expect(name).to_have_value('Synthetic_second')
        assert page.evaluate('() => window.sameDocument') is True and tags(h) == ['Synthetic_first']
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()
