"""A change to a published rota that was discarded leaves no draft behind (#4573): not on Home, not in the footer, and an old
link to the working copy opens the published rota."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, expect_loaded, live_server, navigate, sign_in  # noqa: F401
from .test_browser_published_changes import published

pytestmark = pytest.mark.browser


def test_a_discarded_change_leaves_no_draft_and_its_old_link_opens_the_published_rota(browser, live_server, h):
    day, _ = published(h)
    pub = h.get('coordinator', '/api/publications')['publications'][0]['id']
    shift = next(s for s in h.get('coordinator', '/api/publications/' + pub)['snapshot']['shifts'] if len(s['participants']) == 2)
    changed = h.command('coordinator', 'publication.change', {'kind': 'replace', 'shift_id': shift['id'],
        'assignment_id': shift['participants'][0]['id'], 'person_id': h.seed['people'][2], 'reason': 'Arrange cover'}, target=pub)
    copy = changed['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        for state in ('open', 'discarded'):
            if state == 'discarded':
                h.command('coordinator', 'publication.change.undo', {'change_id': changed['change']['id'], 'reason': 'Keep it as issued'},
                          target=pub, revision=copy['revision'])
            navigate(page, 'home')
            page.reload()
            expect_loaded(page, 'home')
            strip = page.locator('#main')
            expect(strip).to_contain_text(re.compile(r'Published \d'))
            expect(page.locator(f'[href*="{copy["id"]}"]')).to_have_count(0)
            expect(strip.get_by_text(re.compile(r'\bdraft\b', re.I))).to_have_count(0)
            expect(page.locator('.app-footer')).not_to_contain_text(re.compile('draft|needs a check', re.I))
            navigate(page, f'schedule/week/{day.isoformat()}?edit={copy["id"]}')
            expect(page.locator(f'#schedule-view [data-person~="{h.seed["people"][0]}"]:visible').first).to_be_visible()
            expect(page).to_have_url(re.compile('source=' + pub))
            expect(page).not_to_have_url(re.compile(copy['id']))
            expect(page.get_by_role('button', name=re.compile('^Submit'))).to_have_count(0)
            expect(page.locator('#main')).not_to_contain_text(re.compile(r'Amendment\s*·\s*Draft'))
    finally:
        context.close()
