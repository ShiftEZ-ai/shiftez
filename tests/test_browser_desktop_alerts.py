"""Desktop alerts of an open tab, in a real browser: in front, in the background, in two tabs, after the level changed in
another tab and when it cannot be read."""
import pytest

from apps.worker import main as worker
from packages.contracts import schemas as s
from .test_browser import browser, live_server, navigate, open_app, expect_loaded, reads_settled, sign_in, wait_until  # noqa: F401
from .test_browser_pwa import policy, push  # noqa: F401

pytestmark = pytest.mark.browser
GENERIC = s.NotificationPolicy().generic_message
APP = s.BRANDING_DEFAULTS['short_name']
WORDS = 'Independent test review decision'
# Alerts are on for this browser; the tab says it is in the background when the test says so, and what it shows is noted.
DEVICE = """(() => {
  localStorage.setItem('rota.alerts', 'on'); window.__shown = [];
  Object.defineProperty(document, 'hidden', {configurable: true, get: () => window.__hidden === true});
  window.Notification = class { static permission = 'granted'; static requestPermission = async () => 'granted';
    constructor(title, options) { window.__shown.push([title, options.body, JSON.stringify(options)]); } };
  if (navigator.serviceWorker) Object.defineProperty(navigator.serviceWorker, 'getRegistration', {configurable: true,
    value: async () => ({showNotification: async (title, options) => { window.__shown.push([title, options.body, JSON.stringify(options)]); }})});
})()"""


def test_alerts_follow_the_chosen_level_in_every_tab(browser, push, live_server):
    h = push
    policy(h, lock_screen_detail='event_date')
    prefer = lambda level: h.command('coordinator', 'notification.preferences.update', {
        'department_id': h.seed['department_id'], 'detail': level, 'reason': 'Choose my alert level'},
        revision=h.get('coordinator', '/api/me/notification-preferences')['revision'])
    prefer('generic')
    context, _ = sign_in(browser, live_server, 'coordinator', service_workers='block')
    try:
        context.add_init_script(DEVICE)
        tabs = [open_app(context, live_server) for _ in range(2)]
        for tab in tabs:
            expect_loaded(tab, 'home')
            reads_settled(tab)

        names = []

        def arrives(name, hidden):
            """A rota comes back from its approver; what each tab alerts then."""
            names.append(name)
            label = lambda tab: tab.locator('.bell').get_attribute('aria-label') or ''
            before = [label(tab) for tab in tabs]
            for tab in tabs:
                tab.evaluate('hidden => { window.__hidden = hidden; window.__shown = []; }', hidden)
            rota = h.shift(h.workspace(name))['workspace']
            for action in ('validate', 'submit'):
                rota = h.lifecycle(rota, action)['workspace']
            h.lifecycle(rota, 'reopen', 'approver')
            worker.dispatch_pending(h.app.state.engine)
            for tab, was in zip(tabs, before):
                tab.evaluate("window.dispatchEvent(new Event('online'))")
                wait_until(tab, lambda: label(tab) != was, lambda: f'the bell still says {was}')
                if hidden:
                    tab.wait_for_function('() => window.__shown.length > 0')
                reads_settled(tab)
            return [tab.evaluate('() => window.__shown') for tab in tabs]

        got = {'in front': arrives('Rota Alder', False), 'in the background': arrives('Rota Birch', True)}
        prefer('event')  # the level is changed in another tab
        got['level raised'] = arrives('Rota Cedar', True)
        prefer('generic')
        got['level lowered'] = arrives('Rota Elm', True)
        for tab in tabs:
            tab.route('**/api/notifications/*/destination', lambda route: route.fulfill(status=503, json={'error': {'code': 'BUSY', 'message': 'Busy'}}))
        got['level not known'] = arrives('Rota Fir', True)
        told = {when: [[alert[:2] for alert in tab] for tab in tabs] for when, tabs in got.items()}
        least, review = [[APP, GENERIC]], [['Rota review', GENERIC]]
        assert told == {'in front': [[], []], 'in the background': [least, least], 'level raised': [review, review],
                       'level lowered': [least, least], 'level not known': [least, least]}
        # An alert is made of its level's words only, in every field: title, text, tag, link and the rest.
        assert not [word for word in (WORDS, *names) if word in str(got)]
    finally:
        context.close()
