"""Offline own upcoming duties on a phone after restart (issue 2386):
signs in at 390x844 with the service worker active, confirms a small local copy of ONLY the signed-in person's own
upcoming published duties is stored (zero colleagues' names or contact details), goes offline, opens a new tab, and
verifies the own upcoming duties and last-synced timestamp render cleanly at 390 px with zero horizontal overflow,
then recovers online and purges the local copy on sign-out.
"""
import json
import re
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from playwright.sync_api import expect

from packages.domain.time import now as clock_now
from .test_browser import browser, expect_loaded, live_server, sign_in  # noqa: F401

pytestmark = pytest.mark.browser
PHONE = {'width': 390, 'height': 844}
OFFLINE_KEY = 'rota.offline.duties.v1'


def _publish_upcoming_duties(h):
    a, b, _c = h.seed['people']
    day = clock_now().astimezone(ZoneInfo('Etc/GMT-2')).date()
    at = lambda d, hour: f'{d.isoformat()}T{hour:02}:00:00+02:00'
    start = day
    end = day + timedelta(days=7)
    w = h.workspace('Offline phone published rota', start.isoformat(), end.isoformat())
    # Tomorrow: signed-in staff leads alongside colleague b (colleague must NEVER enter offline storage).
    w = h.shift(
        w,
        start=at(day + timedelta(days=1), 8),
        end=at(day + timedelta(days=1), 12),
        service=0,
        people=[
            {'person_id': a, 'team_lead': True, 'start': at(day + timedelta(days=1), 8), 'end': at(day + timedelta(days=1), 12)},
            {'person_id': b, 'start': at(day + timedelta(days=1), 8), 'end': at(day + timedelta(days=1), 12)},
        ],
    )['workspace']
    # Two days later: a second upcoming duty for staff alone.
    w = h.shift(
        w,
        start=at(day + timedelta(days=3), 13),
        end=at(day + timedelta(days=3), 17),
        service=1,
        people=[
            {'person_id': a, 'start': at(day + timedelta(days=3), 13), 'end': at(day + timedelta(days=3), 17)},
        ],
    )['workspace']
    # Colleague-only duty that must never appear in staff's offline copy.
    w = h.shift(
        w,
        start=at(day + timedelta(days=2), 9),
        end=at(day + timedelta(days=2), 13),
        service=1,
        people=[
            {'person_id': b, 'start': at(day + timedelta(days=2), 9), 'end': at(day + timedelta(days=2), 13)},
        ],
    )['workspace']
    h.publish(w)


def test_phone_offline_restart_shows_own_upcoming_duties_with_sync_time_and_purges_on_sign_out(browser, live_server, h):
    _publish_upcoming_duties(h)
    context, page = sign_in(browser, live_server, 'staff', viewport=PHONE, phone_notice=True, service_workers='allow')
    errors = []
    page.on('pageerror', lambda err: errors.append(str(err)))
    try:
        expect_loaded(page, 'home')
        expect(page.locator('.home-hero')).to_be_visible()
        # Wait for the service worker to control this page and for the offline copy to be stored.
        page.evaluate('''async () => {
            await navigator.serviceWorker.ready;
            if (!navigator.serviceWorker.controller) {
                await new Promise(ok => navigator.serviceWorker.addEventListener('controllerchange', ok, {once: true}));
            }
        }''')
        page.wait_for_function('key => !!localStorage.getItem(key)', arg=OFFLINE_KEY)
        raw = page.evaluate('key => localStorage.getItem(key)', OFFLINE_KEY)
        assert raw is not None
        snapshot = json.loads(raw)
        assert snapshot['v'] == 1
        assert len(snapshot['duties']) == 2
        assert snapshot['synced_at'] and snapshot['expires_at']
        # Zero colleague names or contact details in localStorage.
        assert 'Staff 02' not in raw
        assert h.seed['people'][1] not in raw

        # Start in a new document without any of the signed-in tab's in-memory state.
        page.close()
        context.set_offline(True)
        page = context.new_page()
        page.on('pageerror', lambda err: errors.append(str(err)))
        page.goto(live_server)

        offline_root = page.locator('#main[data-offline-duties="1"]')
        expect(offline_root).to_be_visible()
        expect(offline_root.get_by_role('heading', name='My upcoming duties', exact=True)).to_be_visible()
        banner = offline_root.locator('.offline-duties-banner[role="status"]')
        expect(banner).to_be_visible()
        expect(banner).to_have_text(re.compile(r'^Offline · Last synced (today|[A-Z][a-z]{2} \d+ [A-Z][a-z]{2}) at \d\d:\d\d$'))
        expect(offline_root.locator('.offline-duties-hero')).to_be_visible()
        expect(offline_root.locator('.home-duty-list li')).to_have_count(1)
        expect(offline_root).not_to_contain_text('Staff 02')
        # Zero horizontal overflow at 390 px.
        assert page.evaluate('() => document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1')

        expect(banner).to_have_attribute('data-offline-sync', snapshot['synced_at'])
        for duty in snapshot['duties']:
            expect(offline_root).to_contain_text(duty['place'])
        expect(offline_root.locator('.offline-duties-hero')).to_contain_text('08:00')
        expect(offline_root.locator('.home-duty-list')).to_contain_text('13:00')
        # Reconnect auto-retries. A manual click here would race the replacement Home.
        expect(offline_root.get_by_role('button', name='Retry connection', exact=True)).to_be_enabled()
        context.set_offline(False)
        expect_loaded(page, 'home')
        expect(page.locator('#main[data-offline-duties="1"]')).to_have_count(0)

        # Sign out immediately removes the local offline copy.
        page.get_by_role('button', name=re.compile(r'^Account menu, ')).click()
        page.get_by_role('menuitem', name='Sign out', exact=True).click()
        expect(page.get_by_role('heading', name='Sign in', exact=True)).to_be_visible()
        assert page.evaluate('key => localStorage.getItem(key)', OFFLINE_KEY) is None
        assert not errors, errors
    finally:
        context.close()
