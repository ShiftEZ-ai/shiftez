"""What the merge preview promises is what the merge does (issue 4873): a supervisor goes together with the trainee named to
them, "Keep assigned" is left to the Rota Coordinator and named, and a press on an outdated preview merges nothing."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest

from packages.domain.workspace_merge import overlay, plan
from .governance_support import identity
from .test_merge_names_people import content, left_out, on, session
from .test_p2_groups import _p2_groups_pg_pool, _p2_groups_sqlite_pool, apply, fork, h, pg, preview  # noqa: F401
from .test_planning_groups_drafts import edit, group, integrated

S1, S2, T = (str(uuid4()) for _ in range(3))
BOTH = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)


def merged(copied, draft, rota=None, coordinator=True):
    settled = []
    return plan('draft', copied, copied, draft, rota or copied, {'s': 's'}, assignment_allowed=lambda *_: True,
                adjustment_allowed=lambda *_: True, settled=settled, coordinator=coordinator), settled


def test_a_supervisor_is_replaced_together_with_the_trainees_link():
    copied = content(session(people=[S1, on(T, supervisor_person_id=S1)]))
    [row], _ = merged(copied, content(session(people=[S2, on(T, supervisor_person_id=S2)])))
    assert row['kind'] == 'fits' and row['facts']['people'] == sorted([S1, S2, T])
    after = overlay(copied, [row], {row['id']: 'yours'})['shifts'][0]['participants']
    assert {p['person_id']: p.get('supervisor_person_id') for p in after} == {S2: None, T: S2}


def test_a_supervisor_somebody_still_relies_on_stays():
    copied = content(session(people=[S1, on(T, supervisor_person_id=S1)]))
    [row], _ = merged(copied, content(session(people=[S2, on(T, supervisor_person_id=S1)])))
    assert row['kind'] == 'protected_coupling' and row['facts']['protection_reasons'] == ['Another assignment relies on this supervisor.']


def test_a_new_trainee_goes_only_with_their_new_supervisor():
    copied = content(session())
    draft = content(session(people=[S1, on(T, supervisor_person_id=S1)]))
    [row], _ = merged(copied, draft)
    assert row['kind'] == 'fits' and row['facts']['people'] == sorted([S1, T])
    # The group of one of them is another planner's: neither goes, and both are named.
    [row] = plan('draft', copied, copied, draft, copied, {'s': 's'}, assignment_allowed=lambda pid, *_: pid != S1, adjustment_allowed=lambda *_: True)
    assert row['kind'] == 'out_of_scope' and row['facts']['people'] == sorted([S1, T])


def test_a_link_to_a_supervisor_the_rota_took_off_meanwhile_is_not_merged():
    copied = content(session(people=[S1]))
    [row], _ = merged(copied, content(session(people=[S1, on(T, supervisor_person_id=S1)])), content(session()))
    assert row['kind'] == 'protected_coupling'
    assert row['facts']['protection_reasons'] == ['The supervisor named here is no longer on this session in the rota.']


def test_a_group_editor_cannot_shorten_a_supervisor_somebody_relies_on():
    copied = content(session(people=[S1, on(T, supervisor_person_id=S1)]))
    draft = content(session(people=[on(S1, end='2026-10-04T10:00:00+02:00'), on(T, supervisor_person_id=S1)]))
    assert [b['kind'] for b in merged(copied, draft, coordinator=False)[0]] == ['protected_coupling']
    assert [b['kind'] for b in merged(copied, draft)[0]] == ['fits']  # the Rota Coordinator may; the check decides


def test_keep_assigned_is_left_to_the_rota_coordinator_and_named():
    copied = content(session())
    draft = content(session(people=[on(T, fixed=True)]))
    [row], _ = merged(copied, draft)
    assert row['changes'][0]['yours']['fixed'] is True
    bundles, _ = merged(copied, draft, coordinator=False)
    person = next(b for b in bundles if b['kind'] == 'fits')
    assert person['changes'][0]['yours']['fixed'] is False
    assert left_out(next(b for b in bundles if b is not person)) == ('out_of_scope', ['keep_assigned'], [T], ['s'])
    # The tick alone: named, and never "the rota already has it".
    copied = content(session(people=[T]))
    [row], settled = merged(copied, draft, coordinator=False)
    assert left_out(row) == ('out_of_scope', ['keep_assigned'], [T], ['s']) and settled == []


@BOTH
def test_keep_assigned_in_a_group_editors_draft_no_longer_makes_the_merge_fail(h):  # noqa: F811
    person = h.seed['people'][0]
    workspace, _, _ = integrated(h)
    source = fork(h, workspace)
    local = h.detail(source)['shifts'][0]
    source = edit(h, source, local, [{'person_id': person, 'start': local['start'], 'end': local['end'], 'fixed': True}])['workspace']
    proposal = preview(h, source, workspace)['merge']
    assert proposal['can_apply'] and len(proposal['selected_bundle_ids']) == 1
    behind = next(b for b in proposal['bundles'] if b['kind'] == 'out_of_scope')
    assert behind['facts']['sentence'] == 'Keep assigned' and behind['facts']['people'] == [person]
    result = apply(h, workspace, {'merge': proposal})['workspace']
    [placed] = h.detail(result)['shifts'][0]['participants']
    assert placed['person_id'] == person and placed['fixed'] is False


def two_planners(h):  # noqa: F811
    """Two planners, each with a group of one person and a private draft that puts that person on the same session."""
    first, second = h.seed['people'][:2]
    typ = h.configure('assignment_types', {'name': 'Two places', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 2}]}})['record']['id']
    identity(h, 'other_planner', ['coordinator'])
    with_id = h.get('other_planner', '/api/me')['identity_id']
    h.seed['identities']['other_planner'] = with_id
    workspace, _, _ = integrated(h, typ=typ)
    group(h, people=[second], owner='other_planner', name='Second group')
    drafts = {}
    for role, person in (('coordinator', first), ('other_planner', second)):
        source = fork(h, workspace, role=role)
        local = h.get(role, '/api/workspaces/' + source['id'])['shifts'][0]
        drafts[role] = edit(h, source, local, [{'person_id': person, 'start': local['start'], 'end': local['end']}], role=role)['workspace']
    return workspace, drafts, {'coordinator': first, 'other_planner': second}


def on_the_rota(h, workspace):  # noqa: F811
    return {p['person_id'] for p in h.detail(workspace)['shifts'][0]['participants']}


@BOTH
def test_the_second_of_two_planners_is_refused_and_a_new_preview_has_both(h):  # noqa: F811
    workspace, drafts, people = two_planners(h)
    previews = {role: preview(h, source, workspace, role=role) for role, source in drafts.items()}
    changed = apply(h, workspace, previews['coordinator'])['workspace']
    refused = apply(h, workspace, previews['other_planner'], status=409, role='other_planner')
    assert refused['error']['code'] == 'STALE_REVISION'
    assert on_the_rota(h, workspace) == {people['coordinator']}
    held = h.get('other_planner', '/api/workspaces/' + drafts['other_planner']['id'])['workspace']
    assert held['archived_at'] is None and held['visibility'] == 'private'
    # The new state, and then both.
    again = preview(h, drafts['other_planner'], changed, role='other_planner')
    assert [b['kind'] for b in again['merge']['bundles']] == ['fits']
    apply(h, changed, again, role='other_planner')
    assert on_the_rota(h, workspace) == set(people.values())


@BOTH
def test_of_two_presses_at_the_same_moment_exactly_one_merges(h):  # noqa: F811
    workspace, drafts, people = two_planners(h)
    previews = {role: preview(h, source, workspace, role=role) for role, source in drafts.items()}
    together = Barrier(2)

    def press(role):
        together.wait(30)
        return role, apply(h, workspace, previews[role], status=(200, 409), role=role)
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = dict(pool.map(press, drafts))
    won = [role for role, reply in replies.items() if 'error' not in reply]
    assert len(won) == 1 and on_the_rota(h, workspace) == {people[won[0]]}
    [lost] = set(drafts) - set(won)
    assert replies[lost]['error']['code'] in {'STALE_REVISION', 'MERGE_STALE', 'STALE_INPUTS'}


def test_a_press_on_an_outdated_preview_reads_the_new_state_and_merges_nothing(client_modules):
    from .test_client_rota_lifecycle import _run_node
    got = _run_node(client_modules, r"""
const {mergePanel} = await import(JSON.parse(process.argv[1]));
const at = {shift_id: 's', draft_shift_id: 'd', start: '2026-10-03T08:00:00Z', end: '2026-10-03T12:00:00Z'}, sent = [];
const merge = n => ({id: 'm' + n, target_revision: n, can_apply: true, after: {must: 0}, bundles: Array.from({length: n}, (_, i) => ({id: 'b' + i, kind: 'fits',
  allowed_choices: ['yours'], person_id: 'p' + i, changes: [{shift_id: 's' + i, person_id: 'p' + i}], facts: {sessions: [at], people: ['p' + i], causes: []}}))});
let previews = 0, last;
globalThis.fetch = async (path, init) => {
  const body = init?.body ? JSON.parse(init.body) : null;
  if (body) { sent.push(body.kind); last = body.kind; if (last === 'workspace.merge.preview') previews++; return json({job: {id: 'j', status: 'queued'}}); }
  if (String(path).endsWith('/summary')) return json({revision: 2});
  if (String(path).startsWith('/api/jobs/j/status')) return json({job: {id: 'j', status: last === 'workspace.merge.apply' ? 'failed' : 'succeeded', error_code: 'STALE_REVISION'}});
  return json({job: {result: {merge: merge(previews)}}}); };
await mergePanel({id: 'd', name: 'Mine', visibility: 'private', revision: 1}, {rota: {id: 'r', name: 'Rota', revision: 1}, time: x => x, day: x => x, ring() {}, done() {}, person: id => id});
const panel = () => document.querySelector('.merge-panel'), go = () => panel()?.querySelectorAll('button').find(b => /^Merge /.test(b.textContent));
const until = async test => { for (let i = 0; i < 80 && !test(); i++) { await settle(); await new Promise(r => setTimeout(r, 50)); } };
await until(go); const before = go().textContent; go().click(); await until(() => previews === 2 && go());
console.log(JSON.stringify({before, after: go()?.textContent, notice: panel().querySelector('.notice')?.textContent, sent, failures}));
process.exit(0);
""", (client_modules / 'drafts.js').as_uri())
    assert got['failures'] == [], got
    assert got['before'] == 'Merge 1 change' and got['after'] == 'Merge 2 changes'
    assert got['notice'] == 'The draft or the rota changed meanwhile. Nothing was merged. This is how it stands now.'
    assert got['sent'] == ['workspace.merge.preview', 'workspace.merge.apply', 'workspace.merge.preview']


class _FakeSerializationFailure(Exception):
    sqlstate = '40001'


def test_merge_apply_does_not_hit_500_on_projection_or_snapshot_serialization_failure(h, monkeypatch):  # noqa: F811
    """Issue #5682: rolled-back merge preparation must neither write workspace_read_projections nor mask 40001 with PendingRollbackError."""
    from sqlalchemy import event
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import object_session
    from apps.api.services import workspace_merge, workspace_reads

    workspace, drafts, people = two_planners(h)
    proposal = preview(h, drafts['coordinator'], workspace)
    engine = h.app.state.engine

    # 1) A SerializationFailure on workspace_read_projections during preparation must never occur or poison the session.
    projection_writes_in_prep = []

    def fail_projection_write(conn, cursor, statement, parameters, context, executemany):
        sql = statement.lstrip().upper()
        if 'WORKSPACE_READ_PROJECTIONS' in sql and sql.startswith(('INSERT', 'UPDATE', 'DELETE')):
            projection_writes_in_prep.append(statement)
            raise OperationalError(statement, parameters, _FakeSerializationFailure('could not serialize access due to concurrent update'))

    original_store_check = workspace_reads.store_check

    def guarded_store_check(mapper, connection, ws):
        db = object_session(ws)
        prep = db.info.get('_planning_preparation') if db is not None else None
        if prep and not prep.get('replay'):
            event.listen(engine, 'before_cursor_execute', fail_projection_write)
            try:
                return original_store_check(mapper, connection, ws)
            finally:
                event.remove(engine, 'before_cursor_execute', fail_projection_write)
        return original_store_check(mapper, connection, ws)

    # 2) Even if a real 40001 SerializationFailure fires inside checked()'s domain_snapshot (e.g. concurrent update),
    # finally must not call db.flush() and turn it into a 500 PendingRollbackError; prepare_then_replay must retry cleanly.
    real_snapshot = workspace_merge.domain_snapshot
    injected = {'fired': False}

    def flaky_snapshot(db, ws, *args, **kwargs):
        prep = db.info.get('_planning_preparation')
        if prep and not prep.get('replay') and kwargs.get('own_shifts') is not None and not injected['fired']:
            injected['fired'] = True
            raise OperationalError('SELECT', {}, _FakeSerializationFailure('could not serialize access due to concurrent update'))
        return real_snapshot(db, ws, *args, **kwargs)

    monkeypatch.setattr(workspace_reads, 'store_check', guarded_store_check)
    monkeypatch.setattr(workspace_merge, 'domain_snapshot', flaky_snapshot)

    reply = apply(h, workspace, proposal, status=200)
    assert 'error' not in reply
    assert injected['fired'] is True
    assert projection_writes_in_prep == []
    assert on_the_rota(h, workspace) == {people['coordinator']}
