"""Two people edit one record (issue 4626): the second save is refused, the form shows what changed beside the typed
values, and one more press saves both. Real Chromium and API."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, open_config, sign_in  # noqa: F401

pytestmark = pytest.mark.browser
KEYS = ('name', 'description', 'active', 'starts_on', 'ends_on', 'mode', 'calendar_id', 'colour', 'short_code')


def clinic(h, name):
    return next(r for r in h.get('admin', '/api/catalogues')['services'] if r['name'] == name)


def elsewhere(h, row, **changes):
    """The other administrator saves the same clinic."""
    return h.configure('services', {**{k: row[k] for k in KEYS}, **changes}, row['id'], row['revision'])['record']


def test_the_second_editor_sees_the_other_changes_and_saves_both(browser, live_server, h):
    row = h.configure('services', {'name': 'Two editors clinic', 'description': 'Old words', 'starts_on': '2026-01-01', 'mode': 'physical'})['record']
    context, page = sign_in(browser, live_server, 'admin')
    try:
        open_config(page, 'Services')
        page.get_by_role('row').filter(has_text='Two editors clinic').get_by_role('button', name=re.compile('^Edit')).click()
        dialog = page.get_by_role('dialog')
        name, words = dialog.get_by_label('Name', exact=True), dialog.get_by_label('Description', exact=True)
        page.set_viewport_size({'width': 390, 'height': 600})
        name.fill('Clinic of mine')
        words.fill('My own words')
        first = elsewhere(h, row, name='Clinic of theirs', mode='virtual')
        save = dialog.get_by_role('button', name='Save version')
        # While the save is on its way the fields only show (dom.ts holdWhileSent). The refusal lets them go before the
        # comparison is drawn, so that its first question can take the focus.
        dialog.locator('form').evaluate("""form => {const slot = form.querySelector('.two-editors');
            new MutationObserver((_, seen) => {if (slot.hidden) return; seen.disconnect();
                window.heldWhenDrawn = form.querySelectorAll('[data-sent],[inert]').length;}).observe(slot, {attributes: true, childList: true});}""")
        sent = []
        page.route('**/api/commands', lambda route: sent.append(route))
        save.click()
        expect(name).to_have_js_property('readOnly', True)
        for route in sent:  # released first: unroute would release them too
            route.continue_()
        page.unroute('**/api/commands')

        shown = dialog.get_by_role('group', name='Changed by someone else')
        expect(shown).to_be_visible()
        assert page.evaluate('() => window.heldWhenDrawn') == 0
        expect(name).to_have_js_property('readOnly', False)
        expect(shown).to_contain_text('Choose where you both changed something')
        expect(shown.get_by_role('radio').first).to_be_focused()  # the first open question, in view on a short window
        expect(shown.get_by_role('radio').first).to_be_in_viewport()
        expect(shown.locator('tbody tr')).to_have_count(2)  # the name both changed, the mode only the other changed
        expect(shown.get_by_role('radio', name=re.compile('^Virtual: .*Use theirs$'))).to_be_checked()
        expect(dialog.get_by_text('Another session changed this record')).to_have_count(0)
        expect(name).to_have_value('Clinic of mine')
        expect(words).to_have_value('My own words')
        save.click()  # an open question is never settled by itself
        assert clinic(h, 'Clinic of theirs')['revision'] == first['revision']

        shown.get_by_role('radio', name=re.compile('^Clinic of mine: .*Use mine$')).check()
        second = elsewhere(h, first, name='Clinic of theirs again', mode='virtual')
        save.click()  # a further change in between is noticed, and asks again
        expect(shown).to_contain_text('Clinic of theirs again')
        expect(shown.get_by_role('radio', name=re.compile('Clinic of'), checked=True)).to_have_count(0)
        assert clinic(h, 'Clinic of theirs again')['revision'] == second['revision']
        shown.get_by_role('radio', name=re.compile('^Clinic of mine: .*Use mine$')).check()
        save.click()
        expect(dialog).to_have_count(0)
        saved = clinic(h, 'Clinic of mine')
        assert (saved['id'], saved['mode'], saved['description']) == (row['id'], 'virtual', 'My own words')
    finally:
        context.close()


def test_a_recurring_session_shows_the_other_change_when_its_own_check_meets_it(browser, live_server, h):
    """The double-booking check runs while typing, so it meets the newer version before Save does."""
    values = {'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'assignment_type_id': h.seed['type'],
              'location_id': h.seed['locations'][0], 'definition': {
                  'timezone': 'Etc/GMT-2', 'anchor': '2026-10-01', 'service_ids': [h.seed['services'][0]],
                  'days': [{'weekday': 0, 'start_time': '08:00', 'end_time': '12:00'}]}}
    row = h.configure('recurring_series', {'name': 'Weekly two editors', **values})['record']
    context, page = sign_in(browser, live_server, 'admin')
    try:
        page.evaluate("id=>{location.hash='#configuration/recurring_series?open='+id}", row['id'])
        form = page.get_by_role('dialog').locator('form')
        expect(form).to_contain_text('No one is double-booked')
        h.configure('recurring_series', {'name': 'Weekly of theirs', **values}, row['id'], row['revision'])
        form.get_by_label('Description', exact=True).fill('My own words')

        shown = form.get_by_role('group', name='Changed by someone else')
        expect(shown).to_contain_text('Weekly of theirs')
        expect(form).to_contain_text('No one is double-booked')
        expect(form).not_to_contain_text('could not be checked')
        expect(form.get_by_label('Description', exact=True)).to_be_focused()  # typing goes on undisturbed
        save = form.get_by_role('button', name='Save version')
        save.click()  # shown before it is saved
        expect(shown).to_be_in_viewport()
        assert next(r for r in h.get('admin', '/api/catalogues')['recurring_series'] if r['id'] == row['id'])['description'] == ''
        save.click()
        expect(page.get_by_role('dialog')).to_have_count(0)
        saved = next(r for r in h.get('admin', '/api/catalogues')['recurring_series'] if r['id'] == row['id'])
        assert (saved['name'], saved['description']) == ('Weekly of theirs', 'My own words')
    finally:
        context.close()
