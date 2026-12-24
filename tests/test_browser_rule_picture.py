"""A rule's page as a picture: read a week of sessions, open one, and say something about an empty day, by mouse and by key."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_rule_catalogue import flag, shot
from .test_browser_rule_catalogue_v2 import line, v2_rule

pytestmark = pytest.mark.browser


def week_of_sessions(h, silent=()):
    """Two clinics that say the same from Monday to Thursday, one line each day; the first says nothing on `silent` days."""
    flag(h, legacy=False)
    catalogues = h.get('admin', '/api/catalogues')
    clinics = [x for x in catalogues['services'] if x['id'] in h.seed['services'][:2]]
    duty = next(x for x in catalogues['assignment_types'] if x.get('active', True))
    where = lambda clinic: {'match': 'all', 'conditions': [{'field': 'service_ids', 'op': 'any', 'values': [clinic['id']]},  # noqa: E731
                                                          {'field': 'assignment_type_ids', 'op': 'any', 'values': [duty['id']]}]}
    lines = [line({'min': {'value': 1 + day % 2, 'level': 'mandatory'}}, where=where(clinic), weekdays=[day]) for clinic in clinics for day in range(4)
             if clinic is not clinics[0] or day not in silent]
    v2_rule(h, 'people_per_session', [*lines, line({'max': {'value': 6, 'level': 'mandatory'}}, weekdays=[5, 6])])
    return clinics


@pytest.mark.parametrize('width,scheme', [(1440, 'light'), (1024, 'dark')])
def test_a_week_is_read_opened_and_added_to_in_the_picture(browser, live_server, h, width, scheme):
    clinics = week_of_sessions(h)
    before = h.get('auditor', '/api/rules/catalogue?version=2')
    context, page = sign_in(browser, live_server, 'coordinator', {'width': width, 'height': 900}, rule_words=True)
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    try:
        page.emulate_media(color_scheme=scheme)
        page.evaluate("localStorage.removeItem('rota.rules.lines')")  # nothing chosen on this device: nine lines open as a picture
        context.add_init_script("try{localStorage.removeItem('rota.rules.lines')}catch(e){}")
        navigate(page, 'rules/people_per_session')
        expect(page.get_by_role('radio', name='Picture', exact=True)).to_be_checked()
        grid = page.locator('.pic-grid')
        expect(grid).to_have_count(1)  # both clinics say the same, so they are drawn once
        expect(grid.locator('.pic-block b')).to_have_text(['≥ 1', '≥ 2', '≥ 1', '≥ 2'])
        for clinic in clinics:
            expect(page.locator('.pic-card').first).to_contain_text(re.search(r'\d*$', clinic['name'])[0] or clinic['name'])
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        shot(page, f'rule-picture-{width}-{scheme}')

        # By key: one Tab stop, arrows inside, Enter asks which clinic is meant and opens that clinic's own line.
        first = grid.locator('.pic-block').first
        first.focus()
        page.keyboard.press('ArrowRight')
        expect(grid.locator('.pic-block').nth(1)).to_be_focused()
        page.keyboard.press('Enter')
        which = page.locator('.pic-which')
        expect(which.get_by_role('button')).to_have_count(2)
        which.get_by_role('button', name=clinics[1]['name'], exact=True).click()
        panel = page.locator('.rc-line-panel')
        expect(panel.get_by_label('Minimum', exact=True)).to_have_value('2')
        expect(panel.locator('.rc-says-text')).to_contain_text(clinics[1]['name'])
        panel.get_by_role('button', name='Close panel', exact=True).click()
        assert h.get('auditor', '/api/rules/catalogue?version=2') == before
    finally:
        context.close()
    assert not errors


def test_an_empty_day_starts_a_line_for_that_clinic_duty_and_day(browser, live_server, h):
    clinics = week_of_sessions(h, silent=[2])
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900}, rule_words=True)
    try:
        context.add_init_script("try{localStorage.setItem('rota.rules.lines','picture')}catch(e){}")
        page.evaluate("localStorage.setItem('rota.rules.lines','picture')")
        navigate(page, 'rules/people_per_session')
        empty = page.get_by_role('button', name=re.compile(re.escape(clinics[0]['name']) + '.*Wednesday: nothing said. Add a line$'))
        expect(empty).to_have_count(1)
        empty.click()
        panel = page.locator('.rc-line-panel')
        panel.get_by_label('Minimum', exact=True).fill('3')
        expect(panel.locator('.rc-says-text')).to_contain_text(clinics[0]['name'])
        expect(panel.locator('.rc-says-text')).to_contain_text('Wed')
        panel.get_by_role('button', name='Keep change', exact=True).click()
        expect(page.locator('.app-footer')).to_contain_text('1 change not yet proposed')
        expect(page.locator('.pic-grid .pic-block b').filter(has_text='≥ 3')).to_have_count(1)
    finally:
        context.close()
