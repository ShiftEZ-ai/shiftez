"""A staff member's own published duties in the Schedule List say the cover the server sends them, on a phone too."""
import re

import pytest
from playwright.sync_api import expect

from .browser_acceptance_support import shot
from .test_browser import browser, holding, live_server, sign_in, wait_held  # noqa: F401
from .test_browser_new_schedule_layouts import show_new
from .test_browser_schedule import at, show, watch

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


def test_staff_read_their_own_absence_in_the_new_month_and_nothing_of_a_colleagues(browser, live_server, h):
    """Both people on a published duty go on leave afterwards. The reader sees their own, in the earlier look's words and
    without a count of places; the colleague's is neither sent nor drawn."""
    me, colleague = h.seed['people'][:2]
    name = next(p['display_name'] for p in h.get('coordinator', '/api/catalogues')['people'] if p['id'] == colleague)
    w = h.shift(h.workspace('Both away'), *at(6), people=[me, colleague])['workspace']
    h.publish(h.lifecycle(w, 'validate')['workspace'])
    for person in (me, colleague):
        h.command('coordinator', 'availability.record', {'person_id': person, 'kind': 'recorded_leave', 'leave_type': 'Annual leave',
                  'start': '2026-10-06T00:00:00+02:00', 'end': '2026-10-07T00:00:00+02:00', 'private_reason': 'Synthetic leave'})
    sent, = h.get('staff', '/api/schedule/sessions?start=2026-10-04&end=2026-10-11')['shifts']
    assert {c['person_id'] for c in sent.get('double_booking_conflicts', [])} == {me}
    assert not sent.get('absence_reports')
    context, page = sign_in(browser, live_server, 'staff', viewport={'width': 1440, 'height': 900}, todays_look=False)
    errors = watch(page)
    try:
        show_new(page, 'schedule/month/2026-10-04')
        assert not errors, errors
        line = page.locator('#schedule-view .wl-day .wl-line').first
        expect(line).to_contain_text(re.compile('Leave approved|Your duty overlaps unavailability'))
        expect(line).not_to_have_accessible_name(re.compile('places filled'))
        # No open place beside it either, and its long words end inside the day.
        expect(line).not_to_contain_text('+1')
        assert line.evaluate('''n=>{const day=n.closest('.wl-day').getBoundingClientRect();
            return [n,...n.querySelectorAll('*')].every(x=>x.getBoundingClientRect().right<=day.right+.5)}''')
        view = page.locator('#schedule-view')
        expect(view).not_to_contain_text(re.compile(rf'{re.escape(name)} away'))
        assert not view.locator(f'[aria-label*="{name} away"], [data-tip*="{name} away"]').count()
        shot(page, 'own-absence-month-new', full_page=False)
    finally:
        context.close()
