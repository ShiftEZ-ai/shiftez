"""A bulk edit's reply in the client (#4900): every row names the rota's last revision, and only the first row carries the
check. The person may have any of the duties open, so the page must never need the open duty's own row: it reads the
batch's one delta, rota, check and Fix list change beside the rows. The server's real reply, applied by the compiled
client's own save path to the rota read before it, must leave what a fresh read of the rota says."""
import json

from tests.test_bulk_published_duties_batched import REASON, duty, edit, open_type, post, route
from tests.test_client_app_fragments import node
from tests.test_client_draft_edit_lifecycle import save_harness


def test_a_batch_whose_first_row_is_not_the_open_duty_still_updates_it(h, client_modules, monkeypatch, tmp_path):
    typ, (a, b, c) = open_type(h), h.seed['people'][:3]
    rota = h.workspace(end='2026-10-11')
    h.command('coordinator', 'bulk.apply', {'reason': REASON, 'items': [
        {'item_kind': 'shift.create', 'target_id': rota['id'], 'expected_revision': rota['revision'], 'payload': payload}
        for payload in (duty(h, rota, 0, [b], typ=typ),
                        duty(h, rota, 0, [c], typ=typ, times=('T10:00:00+01:00', 'T12:00:00+01:00'), location=1),
                        duty(h, rota, 1, [c], typ=typ))]})
    held = h.detail(rota)
    first, opened, untouched = held['shifts']
    with route(monkeypatch, batched=True) as checks:
        status, reply = post(h, '/api/commands', {'payload': {'reason': REASON, 'items': [
            edit(held['workspace'], first, people=[a]), edit(held['workspace'], opened, people=[a])]}})
    assert status == 200 and len(checks) == 1, reply
    fresh = h.detail(rota)

    # What the client gets: the open duty's row is the second, on the last revision, without the check's evidence.
    rows = [row['results'][0] for row in reply['items']]
    assert [row['shift_id'] for row in rows] == [first['id'], opened['id']]
    assert {row['workspace']['revision'] for row in rows} == {fresh['workspace']['revision']}
    assert 'delta' in rows[0] and not {'delta', 'issues', 'fix_list_delta'} & rows[1].keys()
    assert reply['delta']['base_revision'] == held['workspace']['revision']

    scene = tmp_path / 'scene.json'
    scene.write_text(json.dumps({'held': held, 'reply': reply}), encoding='utf-8')
    script = save_harness(client_modules) + f"""
const {{bulkSessionOutcomes}}=await import({json.dumps((client_modules / 'api.js').as_uri())});
const {{held,reply}}=JSON.parse((await import('node:fs')).readFileSync({json.dumps(str(scene))},'utf8'));
""" + r"""
const id=held.workspace.id,seenDraft=result=>{
  known=result.workspace.revision;workspaceId=id;forgot=[];wholeCalls=[];
  scheduleCache={drafts:new Map([[id,structuredClone(held)]]),windows:new Map()};
  plannerMemo={id,page:{workspaces:[{...held.workspace,health:held.health}],has_more:false}};
  const ok=patchDraft(result,'bulk.apply'),d=scheduleCache.drafts.get(id),v=d.workspace.validation;
  return {ok,reads:wholeCalls.length,revision:d.workspace.revision,listed:plannerMemo.page.workspaces[0].revision,
    current:d.current_fingerprint,errors:v.error_count,
    people:Object.fromEntries(d.shifts.map(s=>[s.id,s.participants.map(p=>p.person_id)])),
    clashes:Object.fromEntries(d.shifts.map(s=>[s.id,(s.double_booking_conflicts||[]).length])),
    findings:v.findings.map(f=>f.code+' '+f.shift_id).sort()};
};
const result=bulkSessionOutcomes(reply,{},false);
// The rows in the other order, or none at all: what the page shows does not hang on any row.
console.log(JSON.stringify([result,{...result,items:[...result.items].reverse()},{...result,items:[]}].map(seenDraft)));
"""
    seen = node(script)
    check = fresh['workspace']['validation']
    assert seen[0] == {
        'ok': True, 'reads': 0, 'revision': fresh['workspace']['revision'], 'listed': fresh['workspace']['revision'],
        'current': fresh['current_fingerprint'], 'errors': check['error_count'],
        'people': {first['id']: [a], opened['id']: [a], untouched['id']: [c]},
        'clashes': {row['id']: len(row.get('double_booking_conflicts') or ()) for row in fresh['shifts']},
        'findings': sorted(f"{f['code']} {f['shift_id']}" for f in check['findings'])}
    # The check's one overlap finding names the pair, and the open duty shows its own mark.
    assert f"TIME_OVERLAP {first['id']}" in seen[0]['findings'] and seen[0]['clashes'][opened['id']] == 1
    assert seen[1] == seen[2] == seen[0]
