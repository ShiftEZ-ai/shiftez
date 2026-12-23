"""A save that is checked at once (no job follows: a session added, moved or removed, its Undo, any edit while no worker
runs) is drawn from its reply alone. The score on screen must be that check's, never the one before the save."""
import json
import re
from uuid import uuid4

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, reads_settled, sign_in  # noqa: F401
from .test_browser_planner import needing_type
from .test_client_app_fragments import node
from .test_home import identity


def patch(client_modules, held, reply):
    """The page's copy of a rota after it took in a save's reply (the real compiled module)."""
    return node(f"""const m = await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});
console.log(JSON.stringify(m.applyEditDelta({json.dumps(held)}, {json.dumps(reply)})));""")


def read(h, rota):
    return h.get('coordinator', f'/api/workspaces/{rota}?view=schedule')


def two_sessions(h):
    kind = needing_type(h)
    rota = h.shift(h.workspace('Synthetic rota'), people=[h.seed['people'][0]], typ=kind)['workspace']
    return kind, h.shift(rota, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[h.seed['people'][1]], typ=kind)['workspace']


def test_the_patched_copy_has_the_score_a_full_read_has(h, client_modules):
    kind, rota = two_sessions(h)
    held = read(h, rota['id'])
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
        patched = patch(client_modules, held, reply.json())
        held = read(h, rota['id'])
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
    patched = patch(client_modules, held, reply)
    assert patched['workspace']['validation'].get('score') == kept


@pytest.mark.browser
@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_the_footer_says_the_score_of_a_save_checked_at_once(browser, live_server, h):
    """On the page that saved and on a colleague's, which draws the save from its live update: what a reload says."""
    _, rota = two_sessions(h)
    identity(h, 'second', ['coordinator', 'approver'])
    whole, desks = [], [sign_in(browser, live_server, role, viewport={'width': 1700, 'height': 1000},
                                route=f"schedule/week/2026-10-04?edit={rota['id']}") for role in ('coordinator', 'second')]
    (_, mine), (_, theirs) = desks
    theirs.on('request', lambda r: whole.append(r.url) if f"/api/workspaces/{rota['id']}?view=schedule" in r.url else None)

    def score(page):
        return page.locator('.app-footer .score-pill')

    def staffed(count):
        for _, page in desks:
            expect(page.locator('#schedule-view button.pchip.draggable')).to_have_count(count, timeout=30_000)
            reads_settled(page)

    def saves(page, act, left):
        with page.expect_response(lambda r: r.url.endswith('/api/commands')) as reply:
            act()
        assert reply.value.ok, reply.value.text()
        staffed(left)

    def remove(page):
        page.locator('#schedule-view button.pchip.draggable').first.click(button='right')
        page.get_by_role('menuitem', name=re.compile('^Remove')).click()

    try:
        staffed(2)
        for page in (mine, theirs):  # the first save of a page just opened reads the draft behind its window
            saves(page, lambda: remove(page), 1)
            saves(page, lambda: page.locator('.planner-bar').get_by_role('button', name=re.compile('^Undo')).first.click(), 2)
        whole.clear()
        saves(mine, lambda: remove(mine), 1)
        said = [score(page).get_attribute('aria-label') for _, page in desks]
        if h.app.state.engine.dialect.name == 'sqlite':  # (PostgreSQL's notice holds 8000 bytes: a longer save is read whole)
            assert whole == [], 'the live update was not drawn as it came'
        for (_, page), label in zip(desks, said):
            page.reload()
            expect(score(page)).to_have_attribute('aria-label', label, timeout=30_000)
    finally:
        for context, _ in desks:
            context.close()
