"""An edit reply says what its save changed in the Fix list (`fix_list_delta`), never the whole list (issue 4305)."""
from contextlib import contextmanager
import json
from uuid import uuid4

from pydantic import TypeAdapter
import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.schemas import FIX_LIST_WIRE, BulkApplyResult
from tests.test_be18_command_latency import edit
from tests.test_bulk_draft_session_creation import creation
from tests.test_client_draft_edit_lifecycle import app_fn
from tests.test_client_read_recovery import run
from tests.test_scoped_job_inputs import apply, proposal

DATABASES = ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)]


def whole_list(h, workspace, view='full'):
    return h.get('coordinator', f"/api/workspaces/{workspace['id']}/fix-list?view={view}")


def receipt_of(db, key):
    return db.scalar(select(m.CommandReceipt).where(m.CommandReceipt.key == key))


@contextmanager
def stored_as_before(shape):
    """Receipts are immutable, so one from the release before is written in that release's shape as it is stored."""
    def reshape(mapper, connection, receipt):
        receipt.result = shape(json.loads(json.dumps(receipt.result)))
    event.listen(m.CommandReceipt, 'before_insert', reshape)
    try:
        yield
    finally:
        event.remove(m.CommandReceipt, 'before_insert', reshape)


def drafted(h, sessions=6):
    """A draft with open places on several days, so its Fix list is much longer than what one edit changes."""
    workspace = h.workspace()
    for day in range(sessions):
        workspace = h.shift(workspace, start=f'2026-10-{4 + day:02}T08:00:00+02:00',
                            end=f'2026-10-{4 + day:02}T12:00:00+02:00', people=[])['workspace']
    return workspace


def fill(h, workspace, *, key=None):
    """Seat one person on the first session: a save checked in full, with no worker running."""
    shift = h.detail(workspace)['shifts'][0]
    return edit(h, workspace, shift, [{'person_id': h.seed['people'][0], 'start': shift['start'], 'end': shift['end']}],
                key=key or str(uuid4()), hydrate_validation=False)


@pytest.mark.parametrize('h', DATABASES, indirect=True)
def test_an_edit_its_retry_and_its_undo_carry_the_delta_and_no_whole_list(h):
    workspace, key = drafted(h), str(uuid4())
    before = whole_list(h, workspace)
    reply = fill(h, workspace, key=key)
    after = whole_list(h, workspace)
    assert 'fix_list' not in reply
    delta = reply['fix_list_delta']
    assert {'cleared', 'new', 'changed', 'lean_patch', 'summary'} <= delta.keys()
    assert 'causes' not in delta  # Older clients only apply a reply with top-level causes and changed.
    assert set(delta['lean_patch']['patches']) == set(delta['changed'])
    assert delta['cleared'] or delta['new'] or delta['changed']
    assert (delta['summary']['must'], delta['summary']['could']) == (after['summary']['must'], after['summary']['could'])
    assert reply['health']['checked'] and reply['delta'] and reply['issues'] and reply['shifts']
    assert reply['health']['summary']['fix_list']['summary']['must'] == after['summary']['must']
    # The receipt is this reply again: it keeps no copy of the list, and a retry gets exactly the reply.
    with transaction(h.app.state.engine) as db:
        assert 'fix_list' not in receipt_of(db, key).result
    assert h.get('coordinator', '/api/commands/' + key)['result'] == reply

    # Negotiation is per read, including idempotent retries. It must never alter a stored receipt.
    client = h.client('coordinator')
    del client.headers[FIX_LIST_WIRE[0]]
    older = fill(h, workspace, key=key)
    assert older['workspace_reread_required'] is True and 'fix_list_delta' not in older
    assert older['workspace'] == reply['workspace'] and older['health'] == reply['health']
    assert h.get('coordinator', '/api/commands/' + key)['result'] == older
    client.headers[FIX_LIST_WIRE[0]] = 'unknown'
    assert h.get('coordinator', '/api/commands/' + key)['result'] == older
    client.headers.update([FIX_LIST_WIRE])
    assert h.get('coordinator', '/api/commands/' + key)['result'] == reply

    undo_key = str(uuid4())
    undone = h.command('coordinator', 'workspace.undo', {'reason': 'Take the person off again'}, target=workspace['id'],
                       revision=reply['workspace']['revision'], key=undo_key, hydrate_validation=False)
    assert 'fix_list' not in undone and undone['fix_list_delta']['summary']['must'] == before['summary']['must']
    restored = whole_list(h, workspace)
    assert [c['id'] for c in restored['causes']] == [c['id'] for c in before['causes']]
    with transaction(h.app.state.engine) as db:
        assert 'fix_list' not in receipt_of(db, undo_key).result


@pytest.mark.parametrize('h', DATABASES, indirect=True)
def test_a_receipt_stored_with_the_whole_list_still_answers_a_repeated_save(h):
    workspace, key = drafted(h), str(uuid4())
    shift = h.detail(workspace)['shifts'][0]
    seated = [{'person_id': h.seed['people'][0], 'start': shift['start'], 'end': shift['end']}]
    listed = whole_list(h, workspace)
    with stored_as_before(lambda result: {**result, 'fix_list': listed}):
        reply = edit(h, workspace, shift, seated, key=key, hydrate_validation=False)
    old = {**reply, 'fix_list': listed}
    # The same save again, and a page asking what became of it: the stored reply, saved once.
    assert edit(h, workspace, shift, seated, key=key, hydrate_validation=False) == old
    assert h.get('coordinator', '/api/commands/' + key)['result'] == old
    assert h.detail(workspace)['workspace']['revision'] == reply['workspace']['revision']
    # The rota moved on: the replay says to read it again and drops the old list with the rest.
    h.command('coordinator', 'workspace.undo', {'reason': 'Take the person off again'}, target=workspace['id'],
              revision=reply['workspace']['revision'])
    later = edit(h, workspace, shift, seated, key=key, hydrate_validation=False)
    assert later['workspace_reread_required'] is True and not {'fix_list', 'fix_list_delta'} & later.keys()


@pytest.mark.parametrize('h', DATABASES, indirect=True)
@pytest.mark.parametrize('sessions', [1, 2])
def test_a_bulk_save_sends_no_whole_list_and_its_older_receipt_still_answers(h, sessions):
    workspace, key = drafted(h, 2), str(uuid4())
    items = [creation(h, workspace) for _ in range(sessions)]
    listed = whole_list(h, workspace)

    def save(key):
        return h.command('coordinator', 'bulk.apply', {'items': items, 'reason': 'Synthetic sessions'}, key=key,
                         hydrate_validation=False)

    def before(result):
        """One session's batch is one patch, with the list beside it; every batch's first child reply had it too."""
        result['items'][0]['results'][0]['fix_list'] = listed
        return {**result, 'fix_list': listed} if result['delta'] else result
    with stored_as_before(before):
        result = save(key)
    assert result['counts']['changed'] == sessions and bool(result['delta']) == (sessions == 1)
    replies = [reply for item in result['items'] for reply in item['results']]
    assert 'fix_list' not in result and not any('fix_list' in reply for reply in replies)
    assert [bool(reply.get('fix_list_delta')) for reply in replies] == [True, False][:sessions]
    assert bool(result.get('fix_list_delta')) == (sessions == 1)
    replayed = save(key)
    assert replayed['items'][0]['results'][0]['fix_list'] == listed
    assert replayed.get('fix_list') == (listed if sessions == 1 else None)
    same = [key for key in result if key not in ('items', 'rows')]
    assert {key: replayed[key] for key in same} == {key: result[key] for key in same}
    del h.client('coordinator').headers[FIX_LIST_WIRE[0]]
    older = save(key)
    assert older['workspace_reread_required'] is True and older['workspace']['id'] == workspace['id']
    assert 'fix_list_delta' not in older and older['counts'] == result['counts']
    child = older['items'][0]['results'][0]
    assert child['workspace_reread_required'] is True and 'fix_list_delta' not in child
    # The published contract accepts a reply with the list and one without it.
    field = BulkApplyResult.model_fields['fix_list']
    assert not field.is_required() and field.default is None
    assert TypeAdapter(field.annotation).validate_python(listed) == listed


def test_an_applied_auto_schedule_and_a_check_still_carry_the_whole_list(h):
    workspace = h.shift(h.workspace(), people=[])['workspace']
    job, _, _ = proposal(h, workspace)
    key = str(uuid4())
    applied = apply(h, workspace, job, key=key, hydrate_validation=False)
    listed = whole_list(h, workspace)
    assert [c['id'] for c in applied['fix_list']['causes']] == [c['id'] for c in listed['causes']]
    assert applied['fix_list']['revision'] == applied['workspace']['revision'] == listed['revision']
    assert applied['fix_list_delta']['cleared']
    assert h.get('coordinator', '/api/commands/' + key)['result']['fix_list'] == applied['fix_list']
    checked = h.command('coordinator', 'workspace.validate', {'reason': 'Check'}, target=workspace['id'],
                        revision=applied['workspace']['revision'], hydrate_validation=False)
    assert [c['id'] for c in checked['fix_list']['causes']] == [c['id'] for c in listed['causes']]


def test_a_whole_list_beside_the_delta_changes_nothing_on_the_page(h, client_modules):
    """The page can still receive a stored whole list alongside the edit receipt."""
    workspace = drafted(h)
    held = whole_list(h, workspace, 'lean')
    reply = fill(h, workspace)
    undone = h.command('coordinator', 'workspace.undo', {'reason': 'Take the person off again'}, target=workspace['id'],
                       revision=reply['workspace']['revision'], hydrate_validation=False)
    full = whole_list(h, workspace)
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    run(client_modules, app_fn(source, 'forgetDraftFixes') + app_fn(source, 'applyFixReply') + app_fn(source, 'settleDone')
        + f"const held={json.dumps(held)},replies={json.dumps([reply, undone])},full={json.dumps(full)};" + r"""
const {applyFixDelta,fixDeltaOf,agrees,deltaWords,lastFixList,forgetFixList}=await mod('fix_list.js');
const causeShifts=c=>[...new Set([...(c.shift_ids||[]),...(c.action?.scope?.shift_ids||[])])];
const fixKey=(revision,v)=>JSON.stringify([revision,v?.evaluated_at??null,v?.scope??null]);
const fixReading=new Map(),fixInputs=new WeakMap(),scheduleCache={drafts:new Map()},id=replies[0].workspace.id;
let fixCache,fixFocus,fixPanelRota='',fixDraws=0;
const draw=shape=>{
  fixCache=new Map([[id,{key:'held',list:structuredClone(held)}]]);fixFocus={rota:id,done:new Map()};
  return replies.map(r=>{const seen=shape(structuredClone(r));applyFixReply(seen);
    assert.ok(fixCache.has(id),'the list held is kept and brought up to date, not dropped');
    return structuredClone({words:deltaWords(seen),entry:fixCache.get(id),done:[...fixFocus.done]});});
};
const now=draw(r=>r),before=draw(r=>({...r,fix_list:full}));
assert.ok(replies.every(r=>!('fix_list' in r)));
assert.deepEqual(now,before);
assert.equal(now[0].entry.list.revision,replies[0].workspace.revision);
assert.equal(now[0].entry.list.summary.must,replies[0].fix_list_delta.summary.must);
assert.ok(now[0].done.length,'the session just filled is ticked off');
assert.equal(now[1].done.length,0);
assert.equal(now[1].entry.list.summary.must,held.summary.must);
// With no combined patch even a closed panel must discard each affected draft, including rows-only receipts.
fixPanelRota='';
for(const field of ['items','rows']){
  fixCache.set(id,{key:'held',list:held});
  fixCache.set('other',{key:'held',list:held});
  applyFixReply({batch_id:'batch',delta:null,[field]:[{results:[replies[0],{workspace:{id:'other',revision:held.revision+1}}]}]});
  assert.equal(fixCache.size,0);
}
""")
