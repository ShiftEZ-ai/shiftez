"""A save that is checked at once (no job follows: a session added, moved or removed, its Undo, any edit while no worker
runs) is drawn from its reply alone. The score on screen must be that check's, never the one before the save."""
import re
from uuid import uuid4

import pytest
from playwright.sync_api import expect

from .test_apply_check_delta_parity import _run_edit_delta, _schedule_read
from .test_browser import browser, live_server, reads_settled, sign_in  # noqa: F401
from .test_browser_planner import needing_type


def two_sessions(h):
    kind = needing_type(h)
    rota = h.shift(h.workspace('Synthetic rota'), people=[h.seed['people'][0]], typ=kind)['workspace']
    return kind, h.shift(rota, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[h.seed['people'][1]], typ=kind)['workspace']


def test_the_patched_copy_has_the_score_a_full_read_has(h, client_modules):
    kind, rota = two_sessions(h)
    held = _schedule_read(h, rota['id'])
    steps = [('shift.create', {'workspace_id': rota['id'], 'assignment_type_id': kind, 'location_id': h.seed['locations'][0],
                               'service_ids': [h.seed['services'][0]], 'start': '2026-10-06T08:00:00+02:00',
                               'end': '2026-10-06T12:00:00+02:00', 'participants': []}, None),
             ('workspace.undo', {'reason': 'Synthetic'}, rota['id']),
             ('shift.action', {'workspace_id': rota['id'], 'shift_ids': [held['shifts'][1]['id']], 'action': 'unassign', 'reason': 'Synthetic'}, None),
             ('workspace.undo', {'reason': 'Synthetic'}, rota['id'])]
    blocking = [held['workspace']['validation']['score']['blocking_count']]
    for name, payload, target in steps:
        # As the page gets it: the harness's own `command` fills the reply's check in from the server.
        reply = h.client('coordinator').post('/api/commands', headers={'idempotency-key': str(uuid4())}, json={
            'kind': name, 'payload': payload, 'target_id': target, 'expected_revision': held['workspace']['revision']})
        assert reply.status_code == 200, reply.text
        patched = _run_edit_delta(client_modules, '(m, i) => m.applyEditDelta(i.held, i.reply)', {'held': held, 'reply': reply.json()})
        held = _schedule_read(h, rota['id'])
        assert patched['workspace']['validation_current'] is True
        assert patched['workspace']['validation']['score'] == held['workspace']['validation']['score'], name
        blocking.append(held['workspace']['validation']['score']['blocking_count'])
    assert blocking == [0, 1, 0, 1, 0]


@pytest.mark.parametrize('scope,kept', [(None, None), ('command_changes', {'score': 100})])
def test_a_reply_without_a_score_leaves_the_earlier_one_only_while_its_check_is_pending(client_modules, scope, kept):
    held = {'shifts': [], 'current_fingerprint': 'a', 'workspace': {'id': 'w', 'revision': 1, 'validation_current': True,
            'validation': {'fingerprint': 'a', 'findings': [], 'coverage': [], 'score': {'score': 100}}}}
    reply = {'workspace': {'id': 'w', 'revision': 2}, 'validation': {'fingerprint': 'b', **({'scope': scope} if scope else {})},
             'delta': {'base_revision': 1, 'revision': 2, 'current_fingerprint': 'b'}}
    patched = _run_edit_delta(client_modules, '(m, i) => m.applyEditDelta(i.held, i.reply)', {'held': held, 'reply': reply})
    assert patched['workspace']['validation'].get('score') == kept


@pytest.mark.browser
def test_the_footer_says_the_score_of_a_save_checked_at_once(browser, live_server, h):
    _, rota = two_sessions(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1700, 'height': 1000},
                            route=f"schedule/week/2026-10-04?edit={rota['id']}")
    score, undo = page.locator('.app-footer .score-pill'), page.locator('.planner-bar').get_by_role('button', name=re.compile('^Undo')).first

    def saves(act):
        with page.expect_response(lambda r: r.url.endswith('/api/commands')) as reply:
            act()
        assert reply.value.ok, reply.value.text()
        reads_settled(page)

    def remove(chip):
        page.locator('#schedule-view button.pchip.draggable').nth(chip).click(button='right')
        page.get_by_role('menuitem', name=re.compile('^Remove')).click()

    try:
        saves(lambda: remove(0))  # the first save of a page just opened reads the draft behind its window
        saves(lambda: undo.click())
        saves(lambda: remove(0))
        said = score.get_attribute('aria-label')
        page.reload()
        expect(score).to_have_attribute('aria-label', said, timeout=30_000)
    finally:
        context.close()
