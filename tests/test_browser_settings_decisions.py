"""Configuration in a real browser: the pages that used to save by themselves use the save bar like every other page and
keep the confirmation they need; the Setup guide leads with what is left; record lists say what uses a record."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, open_config, sign_in, navigate  # noqa: F401
from .test_browser_w3_setup_today import finish_required_steps

DESKTOP = {'width': 1440, 'height': 900}


def display(h):
    return h.get('admin', '/api/me')['department'].get('display_settings') or {}


def test_the_person_label_switch_waits_for_save_and_keeps_its_required_reason(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin', DESKTOP)
    try:
        open_config(page, 'Names & codes')
        pane = page.locator('.config-pane')
        bar = pane.get_by_role('region', name='Unsaved changes')
        switch = pane.get_by_role('checkbox', name='Design the department’s person label', exact=True)
        switch.check()
        expect(bar).to_contain_text('Design the department’s person label')
        expect(pane.locator('.names-label')).to_be_visible()  # the label can be designed before anything is saved
        assert not display(h).get('person_labels_enabled')
        bar.get_by_role('button', name='Save defaults', exact=True).click()
        dialog = page.get_by_role('dialog', name='Save display defaults', exact=True)
        expect(dialog).to_contain_text('Names everywhere follow the department’s Person label')
        dialog.get_by_role('button', name='Save defaults', exact=True).click()
        expect(dialog).to_be_visible()  # no reason, no save
        dialog.get_by_label('Reason', exact=True).fill('One label for every list')
        dialog.get_by_role('button', name='Save defaults', exact=True).click()
        expect(dialog).to_have_count(0)
        expect(bar).to_be_hidden()
        assert display(h)['person_labels_enabled'] is True
        # An ordinary change on the same page still takes an optional note.
        pane.get_by_role('checkbox', name='Avoid duplicate codes automatically', exact=True).uncheck()
        bar.get_by_role('button', name='Save defaults', exact=True).click()
        dialog.get_by_role('button', name='Save defaults', exact=True).click()
        expect(dialog).to_have_count(0)
        assert display(h)['avoid_duplicate_codes'] is False and display(h)['person_labels_enabled'] is True
    finally:
        context.close()


@pytest.mark.usefixtures('branding_editor')
def test_an_unsaved_name_change_is_guarded_and_discarded(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin', DESKTOP)
    try:
        navigate(page, 'configuration/name-and-logo')
        panel = page.locator('.brand-settings')
        name = panel.get_by_label('Short name', exact=True)
        saved = name.input_value()
        name.fill('Another name')
        page.locator('.nav button', has_text='People').first.click()
        expect(page.get_by_role('dialog')).to_contain_text(re.compile('unsaved|discard', re.I))
        page.keyboard.press('Escape')
        expect(name).to_have_value('Another name')
        bar = panel.get_by_role('region', name='Unsaved changes')
        bar.get_by_role('button', name='Discard').click()
        bar.get_by_role('button', name='Discard?').click()
        expect(name).to_have_value(saved)
    finally:
        context.close()


def test_the_setup_guide_leads_with_what_is_left(browser, live_server, h):
    finish_required_steps(h, clinic_hours=True)
    context, page = sign_in(browser, live_server, 'admin', DESKTOP)
    try:
        navigate(page, 'configuration/setup')
        guide = page.locator('.setup-steps')
        done = guide.get_by_role('list', name='Done', exact=True)
        expect(done.locator('.setup-step.done').first).to_be_visible()
        expect(guide.locator('.setup-list').last).to_have_attribute('aria-label', 'Done')
        expect(guide.locator('.setup-list:not(.setup-done) .setup-step.done')).to_have_count(0)
        # A step undone again is first, above everything finished.
        h.configure('services', {'name': 'New clinic without hours', 'starts_on': '2026-01-01', 'active': True, 'description': ''})
        page.reload()
        first = guide.get_by_role('list').first
        expect(first).to_have_attribute('aria-label', 'Next')
        expect(first.locator('.setup-step.current')).to_contain_text('Opening hours')
    finally:
        context.close()


@pytest.mark.parametrize('width,scheme', [(1440, 'light'), (1100, 'dark')])
def test_ranks_say_who_holds_them_and_open_those_people(browser, live_server, h, width, scheme):
    people = [p for p in h.get('admin', '/api/catalogues')['people'] if p['active']]
    ranks = {r['id']: r['name'] for r in h.get('admin', '/api/catalogues')['categories']}
    rank, holders = next((r, n) for r in ranks if (n := sum(r in (p.get('current_category_ids') or []) for p in people)))
    h.configure('categories', {'name': 'Rank nobody holds', 'starts_on': '2026-01-01', 'active': True, 'description': ''})
    context, page = sign_in(browser, live_server, 'admin', {'width': width, 'height': 900}, color_scheme=scheme)
    try:
        navigate(page, 'configuration/categories')
        pane = page.locator('.config-pane[data-kind=categories]')
        unused = pane.get_by_role('row').filter(has_text='Rank nobody holds')
        expect(unused).to_contain_text('Not used')
        expect(unused).not_to_contain_text('From ')  # in force with no end: its dates say nothing
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
        words = f"{holders} {'person' if holders == 1 else 'people'}"
        pane.get_by_role('button', name=f'{words} with {ranks[rank]}', exact=True).click()
        expect(page).to_have_url(re.compile(r'#people'))
        expect(page.locator('#main .person-cell')).to_have_count(holders)
    finally:
        context.close()


def test_a_page_that_goes_with_the_role_gives_every_unsaved_setting_back_by_name(browser, live_server, h):
    """The administrator role ends while settings are changed and not saved. The page and its save bar go at once, nothing
    is saved, and what was changed comes back once, together: a number or a choice says nothing without its name."""
    from .test_browser_access_pages import RELOADED, Reader
    reader = Reader(browser, live_server, h, 'staff', 'admin')
    page, before = reader.page, h.get('admin', '/api/me')['department']
    navigate(page, 'configuration/department')
    pane = page.locator('.config-pane')
    name = pane.get_by_label('Department name', exact=True)
    name.press('ControlOrMeta+a')
    page.keyboard.type('Fictional unsaved name')
    pane.get_by_label('Leave on planning issues', exact=True).select_option('none')
    pane.get_by_label('Offline duties copy', exact=True).fill('12')
    bar = page.get_by_role('region', name='Unsaved changes')
    expect(bar).to_contain_text('Department name, Leave on planning issues, Offline duties copy')
    chosen = pane.get_by_label('Leave on planning issues', exact=True).evaluate('s => s.selectedOptions[0].textContent')
    reader.lose('admin')
    given = page.get_by_role('dialog', name='What you typed', exact=True)
    expect(given.get_by_role('textbox')).to_have_count(1, timeout=RELOADED)  # the name typed is not given twice
    expect(given.get_by_role('textbox')).to_have_value(
        f'Department name: Fictional unsaved name\nLeave on planning issues: {chosen}\nOffline duties copy: 12 hours')
    expect(page.get_by_role('dialog', name='Leave this page?')).to_have_count(0)
    expect(bar).to_have_count(0)
    after = h.get('admin', '/api/me')['department']
    assert after['name'] == before['name'] and after['revision'] == before['revision']
