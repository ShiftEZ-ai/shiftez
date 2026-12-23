"""A save that is checked at once (no job follows: a session added, moved or removed, its Undo, any edit while no worker
runs) is drawn from its reply alone. The score on screen must be that check's, never the one before the save."""
import json
import re
from uuid import uuid4

import pytest
from playwright.sync_api import expect

from apps.api.serialization import score_summary
from .api_command_cases import CASES
from .api_command_sweep import request_body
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
        assert patched['workspace']['validation']['score'] == score_summary(held['workspace']['validation']['score']), name
        blocking.append(held['workspace']['validation']['score']['blocking_count'])
    assert blocking == [0, 1, 0, 1, 0]


def send(h, body, role='coordinator'):
    reply = h.client(role).post('/api/commands', headers={'idempotency-key': str(uuid4())}, json=body)
    assert reply.status_code == 200, reply.text
    return reply.json()


def says_what_a_full_read_says(h, reply):
    """Of every edit the reply carries for the page to draw. Whether its check was made at once."""
    check, rota = reply['validation'], read(h, reply['workspace']['id'])['workspace']
    if check.get('scope') == 'command_changes':  # the whole rota's check follows
        assert 'score' not in check
        return False
    assert isinstance(reply['delta'], dict) and rota['revision'] == reply['workspace']['revision']
    assert check.get('score') == score_summary(rota['validation'].get('score'))
    return True


def test_a_reply_says_of_the_score_what_the_page_draws_and_no_more():
    """At department scale the whole score, with every lost point, is hundreds of kilobytes."""
    lost = {'component': 'rules', 'points': 0.1, 'text': 'Synthetic', 'person_id': None, 'shift_id': None, 'rule_id': None}
    people = {f'p{n:03}': {'score': float(n // 2), 'rules': 0.5, 'issues': [] if n == 1 else [{'points': 0.1, 'text': 'Synthetic'}]}
              for n in reversed(range(160))}
    drawn = {'score': 49.0, 'uncapped_score': 68.2, 'blocking_count': 1, 'publishable': False, 'gate': {'code': 'X', 'message': 'Synthetic'},
             'components': {'rules': {'value': 0.5, 'weight': 25, 'lost': 31.8}}, 'why': [lost] * 13}
    whole = {**drawn, 'version': 'v', 'raw': 68.2, 'settings': {'weights': {}}, 'people': people, 'contributions': [lost] * 900,
             'coverage_fraction': 1.0, 'rule_weights': [{'rule_id': 'r'}] * 40}
    # The five lowest who lost something; of one score, in the order the whole list has them.
    said = {**drawn, 'people': {pid: people[pid] for pid in ('p000', 'p003', 'p002', 'p005', 'p004')}}
    assert score_summary(whole) == said and [*score_summary(whole)['people']] == [*said['people']]
    assert score_summary(said) == said and score_summary(None) is None


# Every command that edits a rota's sessions. A change list of a published rota has no score, here as in a full read.
@pytest.mark.parametrize('name,scored', [*((name, True) for name in (
    'shift.create', 'shift.update', 'shift.action', 'shift.copy', 'draft.swap', 'draft.move', 'issues.resolve', 'generation.apply',
    'workspace.reconcile_closures')), ('publication.change', False), ('swap.prepare', False)])
def test_the_reply_to_an_edit_its_undo_and_its_redo_says_the_score_a_full_read_says(h, name, scored):
    change = CASES[name](h, name)
    reply = send(h, request_body(name, change), change.role)
    assert says_what_a_full_read_says(h, reply) and ('score' in reply['validation']) is scored
    for step in ('workspace.undo', 'workspace.redo') if scored else ():
        reply = send(h, {'kind': step, 'payload': {'reason': 'Synthetic'}, 'target_id': reply['workspace']['id'],
                         'expected_revision': reply['workspace']['revision']})
        assert says_what_a_full_read_says(h, reply) and 'score' in reply['validation'], step


@pytest.mark.parametrize('kind', ['shift.create', 'shift.update', 'shift.action'])
def test_the_reply_to_a_bulk_edit_says_it_too(h, kind):
    typ, rota = two_sessions(h)
    session = {'workspace_id': rota['id'], 'assignment_type_id': typ, 'location_id': h.seed['locations'][0],
               'service_ids': [h.seed['services'][0]], 'start': '2026-10-06T08:00:00+02:00', 'end': '2026-10-06T12:00:00+02:00',
               'participants': []}
    first = read(h, rota['id'])['shifts'][0]['id']
    payload = {'shift.create': session, 'shift.update': {**session, 'shift_id': first}, 'shift.action': {
        'workspace_id': rota['id'], 'action': 'cancel', 'reason': 'Synthetic', 'shift_ids': [first]}}[kind]
    reply = send(h, {'kind': 'bulk.apply', 'payload': {'item_kind': kind, 'reason': 'Synthetic', 'items': [
        {'expected_revision': rota['revision'], 'payload': payload}]}, 'target_id': None, 'expected_revision': None})
    assert says_what_a_full_read_says(h, reply) and 'score' in reply['validation']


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

    def why(page):
        score(page).click()
        panel = page.get_by_role('dialog', name='Why this score')
        expect(panel).to_contain_text('Lost points below add up to')
        said = panel.inner_text()
        page.keyboard.press('Escape')
        return said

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
        said = [(score(page).get_attribute('aria-label'), why(page)) for _, page in desks]
        if h.app.state.engine.dialect.name == 'sqlite':  # (PostgreSQL's notice holds 8000 bytes: a longer save is read whole)
            assert whole == [], 'the live update was not drawn as it came'
        for (_, page), (label, reasons) in zip(desks, said):
            page.reload()
            expect(score(page)).to_have_attribute('aria-label', label, timeout=30_000)
            assert why(page) == reasons
    finally:
        for context, _ in desks:
            context.close()
