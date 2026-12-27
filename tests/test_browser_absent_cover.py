"""A submitted rota whose only assignee on a session goes on leave after the check: the grid strikes the person through
and the day reads short in words and number (the absent person fills no place), not 1 of 1 filled."""
import re

import pytest
from playwright.sync_api import expect

from .browser_acceptance_support import shot
from .test_browser import browser, live_server, sign_in, navigate, pick_calendar_layout, pick_view  # noqa: F401

pytestmark = pytest.mark.browser


@pytest.mark.both_looks
def test_the_only_assignee_on_leave_leaves_the_day_short(browser, live_server, h):
    person = h.seed['people'][0]
    w = h.shift(h.workspace('Leave after the check rota'), people=[person])['workspace']
    w = h.lifecycle(w, 'validate')['workspace']
    w = h.lifecycle(w, 'submit')['workspace']
    detail = h.detail(w)
    shift, = detail['shifts']
    need = max(r.get('places_needed', r['required']) for r in detail['workspace']['validation']['coverage']
               if r['shift_id'] == shift['id'])
    assert need >= 1  # the session needs its one assignee: before the leave its day reads filled
    h.command('coordinator', 'availability.record', {'person_id': person, 'kind': 'recorded_leave',
        'leave_type': 'Annual leave', 'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-05T00:00:00+02:00',
        'private_reason': 'Synthetic leave'})
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, f"schedule/week/2026-10-04?edit={w['id']}")
        # Struck through as absent (the grid's key adds its own sample chip, .lg-mark).
        expect(page.locator('#schedule-view .pchip.absent:not(.lg-mark)')).to_have_count(1)
        day = page.get_by_role('columnheader', name=re.compile(rf'\b0 of {need} places filled'))
        expect(day).to_have_count(1)
        expect(day).to_have_class(re.compile(r'\bshort\b'))
        expect(day.locator('.wk-cov')).to_have_text(f'0/{need}')
        expect(page.get_by_role('columnheader', name=re.compile(rf'\b1 of {need} places filled'))).to_have_count(0)
    finally:
        context.close()


def test_leave_recorded_after_the_check_is_said_in_every_view_and_in_the_session_panel(browser, live_server, h):
    """No second check: the phone's agenda and Month, the earlier Coverage and Day, and the panel in both looks name who is
    away, and count the place that person leaves; "Covered" is not said."""
    person = h.seed['people'][0]
    name = next(p['display_name'] for p in h.get('coordinator', '/api/catalogues')['people'] if p['id'] == person)
    w = h.lifecycle(h.shift(h.workspace('Leave after the check'), people=[person])['workspace'], 'validate')['workspace']
    shift, = h.detail(w)['shifts']
    h.command('coordinator', 'availability.record', {'person_id': person, 'kind': 'recorded_leave', 'leave_type': 'Annual leave',
        'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-05T00:00:00+02:00', 'private_reason': 'Synthetic leave'})
    away, week = re.compile(rf'{re.escape(name)} away'), f"schedule/week/2026-10-04?edit={w['id']}"
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 390, 'height': 844})
    try:
        navigate(page, week)
        item = page.locator(f'#schedule-view .ag-item[data-session="{shift["id"]}"]')
        expect(item).to_contain_text(away)
        expect(item).to_contain_text('1 open')
        shot(page, 'away-agenda-phone', full_page=False)
        item.click()
        panel = page.locator('.wk-session').first
        expect(panel).to_contain_text(re.compile(r'1 open place: .* away'))
        expect(panel).not_to_contain_text('Covered')
        shot(page, 'away-panel-phone', full_page=False)
    finally:
        context.close()
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, week)
        pick_view(page, 'Coverage')
        cell = page.locator(f'#schedule-view .cov-cell[data-session~="{shift["id"]}"]')
        expect(cell).to_have_accessible_name(away)
        expect(cell).to_contain_text('1 open')
        shot(page, 'away-coverage-today', full_page=False)
        navigate(page, f"schedule/day/2026-10-04?edit={w['id']}")
        bar = page.locator(f'#schedule-view .sd-bar[data-session="{shift["id"]}"]')
        expect(bar).to_have_accessible_name(away)
        expect(bar).to_contain_text('1 away')
        shot(page, 'away-day-today', full_page=False)
        navigate(page, week + '&look=new')
        page.locator(f'#schedule-view .pchip.absent[data-shift="{shift["id"]}"]').click()
        page.locator('.wk-panel').get_by_role('button', name='Whole session', exact=True).click()  # a name opens its own part first
        panel = page.locator('.wk-session').first
        expect(panel).to_contain_text(re.compile(r'1 open place: .* away'))
        expect(panel).not_to_contain_text('Covered')
        shot(page, 'away-panel-new', full_page=False)
    finally:
        context.close()


def test_a_double_booking_is_marked_in_month_on_a_phone(browser, live_server, h):
    """One person on two sessions at the same time, saved and not checked again."""
    person = h.seed['people'][0]
    w = h.lifecycle(h.shift(h.workspace('Twice at once'), people=[person])['workspace'], 'validate')['workspace']
    first, = h.detail(w)['shifts']
    w = h.shift(w, people=[person], service=1, start=first['start'], end=first['end'])['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 390, 'height': 844})
    try:
        navigate(page, f"schedule/month/2026-10-04?edit={w['id']}")
        pick_calendar_layout(page, 'Grid')  # a phone opens Month as an agenda, which has said it before
        mark = page.locator('#schedule-view .wk-cell .wk-cell-mark .iss-mark')
        expect(mark).to_have_count(1)
        expect(mark).to_be_visible()
        expect(mark).to_have_accessible_name(re.compile('is already in'))
        shot(page, 'twice-month-phone', full_page=False)
    finally:
        context.close()
