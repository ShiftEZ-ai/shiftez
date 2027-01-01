"""A tab's desktop alert has the words of a push, at the lock-screen level its reader allows now (GET …/destination)."""
from types import SimpleNamespace

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import pwa
from apps.worker import main as worker
from packages.contracts import schemas as s

GENERIC = s.NotificationPolicy().generic_message
APP = s.BRANDING_DEFAULTS['short_name']
WORDS = 'Some words of the notice'


def policy(h, level):
    h.command('admin', 'notification.policy.update', {'department_id': h.seed['department_id'], 'push_enabled': True,
        'lock_screen_detail': level, 'reason': 'Set the alert level'},
        revision=h.get('coordinator', '/api/me/notification-preferences')['policy_revision'])


def prefer(h, level):
    h.command('coordinator', 'notification.preferences.update', {'department_id': h.seed['department_id'], 'detail': level,
        'reason': 'Choose my alert level'}, revision=h.get('coordinator', '/api/me/notification-preferences')['revision'])


def test_an_alert_follows_the_level_its_reader_allows_now(h):
    rota = h.shift(h.workspace('Rota Alder'))['workspace']
    for action in ('validate', 'submit'):
        rota = h.lifecycle(rota, action)['workspace']
    h.lifecycle(rota, 'reopen', 'approver')
    worker.dispatch_pending(h.app.state.engine)
    [note] = [n for n in h.get('coordinator', '/api/notifications')['notifications'] if n['kind'] == 'returned']
    assert 'Rota Alder' in note['title'] and 'Independent test review decision' in note['message']

    def told():
        shown = h.get('coordinator', f'/api/notifications/{note["id"]}/destination')['notification']
        words = shown['tab_alert_title'], shown['tab_alert']
        assert not [word for word in ('Rota Alder', 'Independent test review decision') if word in ' '.join(words)]
        return words

    review = pwa.CATALOGUE['review']['label']
    assert told() == (APP, GENERIC)  # nobody chose a level: the strictest
    policy(h, 'event_date')
    assert told() == (review, GENERIC)  # this notice has no duty date
    prefer(h, 'generic')  # chosen in another tab meanwhile
    assert told() == (APP, GENERIC)
    prefer(h, 'event')
    assert told() == (review, GENERIC)
    policy(h, 'generic')  # the department's limit comes before the person's choice
    assert told() == (APP, GENERIC)


@pytest.mark.parametrize('level', s.PWA_DETAIL_LEVELS)
def test_every_kind_of_notice_is_worded_by_its_level(h, level):
    start = '2099-01-05T08:00:00+00:00'
    with transaction(h.app.state.engine) as db:
        value = pwa.policy(db, h.seed['department_id'])[0]
        identity = db.get(m.Identity, h.seed['identities']['staff'])
        for event_id, event in pwa.CATALOGUE.items():
            source = SimpleNamespace(kind=event_id, department_id=h.seed['department_id'], payload={
                'duty_date': start[:10], 'duty_start': start, 'reason': WORDS, 'title': WORDS, 'message': WORDS,
                'person_changes': {identity.person_id: {'added': [{'start': start, 'name': WORDS}]}}})
            note = SimpleNamespace(source_id=None, title=WORDS, message=WORDS)
            title, body = pwa.alert_words(db, value, level, event_id, source, identity, note)
            assert WORDS not in f'{title} {body}', event_id
            assert title == (APP if level == 'generic' else event['label']), event_id
            assert body in ({GENERIC, f'{start[:10]} · {GENERIC}'} if level == 'event_date' else {GENERIC}), event_id
        # A kind the levels do not know has the generic words.
        assert pwa.alert_words(db, value, level, 'not_a_kind', source, identity, note) == (APP, GENERIC)
