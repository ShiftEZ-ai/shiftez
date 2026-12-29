"""Print or export from People: every chosen sheet and the web page show whom the page shows, the others only as a number."""
import re

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_export_layouts import choose, open_dialog, save
from .test_browser_schedule import at, checked, settled, watch
from .test_browser_schedule_export import open_export
from .test_browser_schedule_page import held_by

pytestmark = pytest.mark.browser

SHEETS = ('Services by day', 'Daily rota', 'Calendar', 'People by day', 'Coverage bars', 'Totals', 'List')
SAID = """n => [n.textContent, ...[...n.querySelectorAll('*')].flatMap(x => [...x.attributes].map(a => a.value))].join('\\n')"""


@pytest.mark.parametrize('how', ['a search', 'a hidden rank', 'a search in the earlier look'])
def test_the_sheets_and_the_web_page_show_whom_people_shows(browser, live_server, h, tmp_path, how):
    from .test_browser_new_schedule_export import CHANGE, open_tab
    from .test_browser_new_schedule_layouts import show_new
    alex, jordan, taylor = h.seed['people']
    learner = h.configure('people', {'display_name': 'Fictional Learner', 'short_code': 'QXL'})['record']['id']
    h.command('coordinator', 'membership.create', {'person_id': learner, 'starts_on': '2020-01-01', 'category_id': h.seed['trainee_category']})
    d = h.workspace('People draft', '2026-10-14', '2026-10-21')
    # One duty together with each of the others, and one that only others are on.
    for day, who in ((14, [alex, jordan]), (15, [alex, learner]), (16, [alex, taylor]), (17, [learner])):
        d = h.shift(d, *at(day), people=who)['workspace']
    checked(h, d)
    with transaction(h.app.state.engine) as db:
        names = {p: db.get(m.Person, p).display_name for p in (alex, jordan, taylor, learner)}
    shown, gone = ({alex, jordan, taylor}, {learner}) if how == 'a hidden rank' else ({alex}, {jordan, taylor, learner})
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors, wrong = watch(page), []
    try:
        if how == 'a search in the earlier look':
            navigate(page, f"schedule/people/2026-10-14?edit={d['id']}")
            settled(page)
        else:
            show_new(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
            open_tab(page, 'People by rank')
        rows = page.locator('#schedule-view [data-row-person]')
        expect(page.locator(f'#schedule-view [data-row-person="{learner}"]')).to_be_visible()
        if how == 'a hidden rank':
            page.evaluate(CHANGE, {'hiddenGroups': [h.seed['trainee_category']]})
            expect(page.locator(f'#schedule-view [data-row-person="{learner}"]')).to_have_count(0)
        else:
            page.get_by_role('searchbox', name='Search people', exact=True).fill(names[alex])
            expect(rows).to_have_count(1)
        settled(page)
        dialog, preview = open_export(page)

        def look(what, text):
            wrong.extend((what, 'has', names[p]) for p in gone if names[p] in text)
            wrong.extend((what, 'lacks', names[p]) for p in shown if names[p] not in text)
            if not re.search(rf'Filtered.*{len(shown)} of 4 people', text):
                wrong.append((what, 'does not say how many'))

        kinds = dialog.get_by_role('radiogroup', name='Layout', exact=True)
        # Every sheet is made of the same sessions: all of them once, then one of each shape.
        for name in SHEETS if how == 'a search' else ('Services by day', 'People by day', 'List'):
            kinds.get_by_role('radio', name=name, exact=True).click()
            expect(preview.locator('.export-body').first).to_be_visible()
            expect(preview).not_to_have_attribute('aria-busy', 'true')
            look(name, preview.evaluate(SAID))
        dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Web page (HTML)', exact=True).click()
        look('Web page', save(page, dialog, 'Save HTML', tmp_path).read_text(encoding='utf-8'))
        dialog = open_dialog(page)
        choose(dialog, 'Layout', 'Interactive')
        expect(dialog.locator('.export-page-card')).to_contain_text(f'{len(shown)} of 4 people')
        file = save(page, dialog, 'Save HTML', tmp_path)
        look('Interactive page', file.read_text(encoding='utf-8'))
        held = held_by(file)
        assert {p['n'] for p in held['people']} == {names[p] for p in shown}
        assert [s.get('more') for s in held['sessions']] == ([None, 1, None] if how == 'a hidden rank' else [1, 1, 1])
        # Excel has whole sessions, and its window says so only while somebody on them is not shown.
        for shows, words in ((False, 'Shown here (3 sessions, with everybody on them)'), (True, 'Shown here (4 sessions)')):
            if shows:
                if how == 'a hidden rank':
                    page.evaluate(CHANGE, {'hiddenGroups': []})
                else:
                    page.get_by_role('searchbox', name='Search people', exact=True).fill('')
                expect(page.locator(f'#schedule-view [data-row-person="{learner}"]')).to_be_visible()
                settled(page)
            dialog = open_dialog(page)
            choose(dialog, 'Format', 'Excel (.xlsx)')
            choose(dialog, 'What', 'Shown here')
            expect(dialog.locator('.export-tabular-facts')).to_contain_text(words)
            dialog.get_by_role('button', name='Cancel', exact=True).click()
            expect(dialog).to_have_count(0)
        assert not wrong, '\n'.join(map(str, wrong))
        assert not errors, errors
    finally:
        context.close()
