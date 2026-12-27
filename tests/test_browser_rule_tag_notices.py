"""A mandatory line that names a tag its department does not have: named as an error on the Rules page and on a rota, its
button opens the line at its tags, and the page says it once."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, open_rota, sign_in  # noqa: F401
from .test_browser_rule_catalogue import flag
from .test_browser_rule_date_notices import WIDE, details, mark
from .test_one_reach_answer import among, limit, tree
from .test_tags_of_two_departments import NAME, rule

pytestmark = pytest.mark.browser
WORDS = '1 mandatory rule names a missing tag'


@pytest.mark.parametrize('look', [pytest.param('today', marks=pytest.mark.todays_rules), 'new'])
def test_a_missing_tag_is_an_error_and_its_button_opens_the_tags_of_the_line(browser, live_server, h, look):  # noqa: F811
    flag(h, legacy=False)
    line = limit(1, who=tree(among('tags', NAME)))
    rule(h, limit(9), line)
    draft = h.lifecycle(h.shift(h.workspace())['workspace'], 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', viewport=WIDE)
    try:
        main, tags = page.locator('#main'), page.locator('.rc-line-panel .cond-line[data-field=tags] .pick-button')
        open_rota(page, draft['id'])
        expect(page.locator('.app-footer .health-pill.rule-problem')).to_have_text(WORDS)
        navigate(page, f"schedule/issues?draft={draft['id']}")
        expect(mark(main)).to_have_class(re.compile(r'\berror\b'))
        expect(mark(main)).to_contain_text(WORDS)
        # From the rota: the rule's page, with the line open at its tags.
        mark(main).get_by_role('button', name='Choose a tag in').click()
        expect(page).to_have_url(re.compile(f"rules/workload_limit/{line['id']}"))
        expect(tags).to_be_focused()
        expect(details(main)).to_have_class(re.compile(r'\berror\b'))
        expect(details(main).locator('strong')).to_have_text(f'No tag "{NAME}" in this department')
        expect(details(main)).to_contain_text('The line finds nobody by it.')
        # Said once: no second finding that could be acknowledged while the cause stays, and no tick beside the line.
        expect(page.locator('.rc-line-panel')).to_contain_text('at most 1')
        expect(page.locator('.rc-lp-ok')).to_have_count(0)
        expect(main).not_to_contain_text('Reaches nobody')
        if look == 'new':
            expect(page.locator('.wr-settle-count')).to_have_text('1 to settle')
        # From the notice on the page itself, after the line was closed.
        page.locator('.rc-line-panel').get_by_role('button', name='Cancel').click()
        expect(tags).to_have_count(0)
        details(main).get_by_role('button', name='Choose a tag in line 2').click()
        expect(tags).to_be_focused()
        # The other way out: the line goes, as a change to propose. The rule in force keeps its notice until then.
        page.locator('.rc-line-panel').get_by_role('button', name='Cancel').click()
        remove = details(main).get_by_role('button', name='Remove line 2')
        remove.click()
        details(main).get_by_role('button', name='Remove this line?').click()
        expect(details(main)).to_be_focused()
        expect(details(main).get_by_role('button')).to_have_count(0)
        expect(main).not_to_contain_text('Reaches nobody')
        expect(page.get_by_role('button', name='Propose 1 change').first).to_be_visible()
    finally:
        context.close()
