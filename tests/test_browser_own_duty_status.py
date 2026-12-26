"""A staff member's own published duties in the Schedule List say the cover the server sends them, on a phone too."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, holding, live_server, sign_in, wait_held  # noqa: F401
from .test_browser_schedule import at, show

pytestmark = pytest.mark.browser
COVERAGE = re.compile(r'/api/publications/[^/]+/coverage\b')


def test_staff_see_their_duties_covered_or_open_and_unknown_only_until_it_is_read(browser, live_server, h):
    two = h.configure('assignment_types', {'name': 'Three-person clinic', 'starts_on': '2020-01-01',
                      'definition': {'extra_cover': True, 'requirements': [{'minimum': 3}]}})['record']['id']
    w = h.shift(h.workspace('Own duties'), *at(4), people=h.seed['people'][:1])['workspace']
    w = h.shift(w, *at(6), people=h.seed['people'][:2], typ=two)['workspace']
    published = h.publish(h.lifecycle(w, 'validate')['workspace'])
    # A colleague's leave, recorded after it was published, opens their place beside the reader's own duty.
    h.command('coordinator', 'availability.record', {'person_id': h.seed['people'][1], 'kind': 'recorded_leave', 'leave_type': 'Annual leave',
              'start': '2026-10-06T00:00:00+02:00', 'end': '2026-10-07T00:00:00+02:00', 'private_reason': 'Synthetic leave'})
    sent = h.get('staff', f"/api/publications/{published['publication_id']}/coverage")['evaluation']
    assert sorted((r['status'], r['places_open']) for r in sent['coverage']) == [('covered', 0), ('covered', 1)], sent['coverage']
    assert sent['findings'] == []  # withheld: the page never says there is no rule problem
    context, page = sign_in(browser, live_server, 'staff', viewport={'width': 390, 'height': 844})
    try:
        with holding(page) as held:
            held.hold(COVERAGE)
            show(page, 'schedule/list/2026-10-04')
            cards = page.locator('#schedule-view .dt-card')
            expect(cards).to_have_count(2)
            wait_held(page, held[COVERAGE])
            expect(cards.get_by_text('Unknown', exact=True)).to_have_count(2)  # not read yet: said, never guessed
            held.release(COVERAGE)
            expect(cards.nth(0).get_by_text('Covered', exact=True)).to_be_visible()
            expect(cards.nth(1).get_by_text('1 place open', exact=True)).to_be_visible()
            expect(cards.get_by_text('Unknown', exact=True)).to_have_count(0)
    finally:
        context.close()
