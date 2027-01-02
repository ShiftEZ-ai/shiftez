"""Until activation the reminder controls stay hidden. Active, staff can set, reopen and turn off a reminder,
then follow an alert on a phone."""
from datetime import timedelta

import pytest
from playwright.sync_api import expect

from apps.worker import main as worker
from packages.domain.time import aware
from .clock_support import freeze_clock
from .test_browser import browser, expect_loaded, live_server, open_config, sign_in  # noqa: F401
from .test_browser_pwa import PHONE, _account, _device, policy
from .test_duty_reminders import RELEASE_C_PENDING, START, active, choose, notes, preferences, publish  # noqa: F401


# The shell reports alerts as denied, and the settings then show other controls.
pytestmark = [pytest.mark.browser, pytest.mark.full_browser]


def test_reader_first_release_shows_no_reminder_controls(browser, h, live_server):
    context, page = sign_in(browser, live_server, 'staff', PHONE)
    try:
        _account(page, 'Notifications')
        panel = _device(page)
        expect(panel.get_by_role('heading', name='This device')).to_be_visible()
        expect(panel.get_by_label('Minutes before my duty', exact=True)).to_have_count(0)
    finally:
        context.close()
    context, page = sign_in(browser, live_server, 'admin')
    try:
        open_config(page, 'Notifications')
        pane = page.locator('.config-pane')
        expect(pane.get_by_role('heading', name='Events')).to_be_visible()
        expect(pane.get_by_label('Minimum minutes before duty')).to_have_count(0)
    finally:
        context.close()


@pytest.mark.usefixtures('active')
def test_staff_reminder_is_off_until_saved_and_survives_reload(browser, h, live_server):
    policy(h, duty_reminder_range={'minimum': 10, 'maximum': 60})
    context, page = sign_in(browser, live_server, 'staff', PHONE)
    try:
        _account(page, 'Notifications')
        panel = _device(page)
        minutes = panel.get_by_label('Minutes before my duty', exact=True)
        expect(minutes).to_have_value('')
        minutes.fill('9')
        panel.get_by_role('button', name='Set reminder').click()
        expect(minutes).to_have_attribute('aria-invalid', 'true')
        assert preferences(h)['duty_reminder_minutes'] is None
        minutes.fill('30')
        panel.get_by_role('button', name='Set reminder').click()
        expect(panel.get_by_role('button', name='Turn off reminder')).to_be_visible()
        page.reload()
        expect_loaded(page, 'home')
        _account(page, 'Notifications')
        expect(minutes).to_have_value('30')
        panel.get_by_role('button', name='Turn off reminder').click()
        expect(minutes).to_have_value('')
        assert preferences(h)['duty_reminder_minutes'] is None
    finally:
        context.close()


@pytest.mark.usefixtures('active')
def test_admin_sets_reminder_range_in_notification_policy(browser, h, live_server):
    context, page = sign_in(browser, live_server, 'admin')
    try:
        open_config(page, 'Notifications')
        pane = page.locator('.config-pane')
        pane.get_by_label('Minimum minutes before duty').fill('30')
        high = pane.get_by_label('Maximum minutes before duty')
        high.fill('25')
        expect(high).to_have_attribute('aria-invalid', 'true')
        high.fill('120')
        pane.get_by_role('button', name='Save…', exact=True).click()
        dialog = page.get_by_role('dialog', name='Save notifications')
        dialog.get_by_label('Reason', exact=True).fill('Choose the staff reminder range')
        dialog.get_by_role('button', name='Save', exact=True).click()
        expect(page.get_by_text('Notifications saved.', exact=True)).to_be_visible()
        assert preferences(h)['duty_reminder_range'] == {'minimum': 30, 'maximum': 120}
    finally:
        context.close()


@RELEASE_C_PENDING
@pytest.mark.usefixtures('active')
def test_staff_alert_opens_current_published_session_on_phone(browser, h, live_server, monkeypatch):
    now = aware(START) - timedelta(minutes=30)
    freeze_clock(monkeypatch, now)
    choose(h, 30)
    _, shift = publish(h)
    worker.dispatch_pending(h.app.state.engine)
    [note] = notes(h)
    context, page = sign_in(browser, live_server, 'staff', PHONE)
    try:
        page.clock.set_system_time(now)
        page.goto(live_server + '/n/' + note['id'])
        expect(page.locator(f'[data-session-dock="{shift}"]')).to_be_visible()
    finally:
        context.close()
