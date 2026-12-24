"""fix_delta.ts: the page's half of an edit's Fix list patch, against the server's (packages/domain/fix_list_delta.py), and
replaceableSession. The real compiled modules in Node (logic only, no DOM). Whole edits: test_fix_list_delta_parity.py."""
import json
from pathlib import Path
import subprocess

import pytest

from packages.domain import fix_list_delta as server


def patched(client_modules, before, after):
    """The page's rows after each server patch, with the digests both sides give the rows."""
    rows = lambda causes: [({key: value for key, value in cause.items() if key != 'new'}, cause['new']) for cause in causes]
    old, new = rows(before), rows(after)
    was = {row['id']: row for row, _ in old}
    order = [row['id'] for row, _ in new]
    patch = {'base': server.list_digest(old), 'result': server.list_digest(new),
             'rows': {row['id']: server.difference(was[row['id']], row) if row['id'] in was else {'set': row}
                      for row, _ in new if was.get(row['id']) != row},
             'place': server._placed([cid for cid in was if cid in order], order)}
    delta = {'cleared': [cid for cid in was if cid not in order],
             'new': [cid for cid in order if cid not in was],
             'new_marks': [row['id'] for row, mark in new if mark]}
    script = (f"const m=await import({json.dumps((client_modules/'fix_delta.js').as_uri())});"
              "const a=JSON.parse(process.argv[1]),held=JSON.stringify(a.before),rows=m.patchedRows(a.before,a.delta,a.patch);"
              "console.log(JSON.stringify({rows,digests:[m.listDigest(a.before),m.listDigest(a.after)],same:JSON.stringify(a.before)===held}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(
        {'before': before, 'after': after, 'delta': delta, 'patch': patch})], capture_output=True, text=True, check=True, timeout=15)
    result = json.loads(out.stdout)
    assert result['digests'] == [patch['base'], patch['result']]  # one text for one value, in both languages
    assert result['same'], 'the rows held are never changed in place'
    return result['rows'], patch


def cause(cid, new=False, **more):
    return {'id': cid, 'new': new, 'sentence': cid, 'shift_ids': ['s1', 's2', 's3'], 'where': None, **more}


@pytest.mark.parametrize('before,after', [
    ([cause('a'), cause('b')], [cause('a'), cause('b')]),
    ([cause('a', True)], [cause('a')]),  # only the New mark went
    ([cause('a')], [cause('a', True)]),  # an existing cause becomes New
    ([cause('a'), cause('b'), cause('c')], [cause('c'), cause('d', True), cause('a')]),  # moved, added, cleared
    ([cause('a')], [cause('a', shift_ids=['s1', 's9', 's3'])]),
    ([cause('a')], [cause('a', shift_ids=['s3', 's1'])]),  # its sessions in another order
    ([cause('a', where={'label': 'Room 1'})], [cause('a', where=None)]),  # a null is a value
    ([cause('a', scope={'days': [1, 2], 'x': 1})], [cause('a', scope={'days': [1, 3], 'y': None})]),
    ([cause('a', fixes=[{'kind': 'x', 'n': 1}, {'kind': 'y'}])], [cause('a', fixes=[{'kind': 'x', 'n': 2}, {'kind': 'y'}])]),
    ([], [cause('a', True)]), ([cause('a')], []),
    ([cause('a')], [cause('a', sentence='Zoë’s “rest”\u2028\n\t\x01 😀', points=[1.0, 0.1, 2.5, 1e-05 * 10, -3])]),
], ids=['same', 'new-mark-off', 'new-mark-on', 'order', 'sessions', 'sessions-moved', 'null', 'object', 'list', 'first', 'last', 'text'])
def test_the_page_rebuilds_the_servers_rows(client_modules, before, after):
    rows, patch = patched(client_modules, before, after)
    assert rows == json.loads(json.dumps(after))
    if before == after:
        assert not patch['rows'] and not patch['place']


def test_pre_release_delta_logic_rejects_the_versioned_reply_and_reads_again():
    """Execute the exact origin/main fixDeltaOf/applyFixDelta functions against the new wire shape."""
    source = subprocess.check_output(['git', 'show', 'origin/main:apps/web/src/fix_list.ts'], text=True)
    start = source.index('export type FixDelta=')
    end = source.index('/** R3:', start)
    snippet = source[start:end]
    script = r"""
const ts=await import('typescript');
const vm=await import('node:vm');
const code=ts.transpileModule(process.argv[1],{compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS}}).outputText;
const exports={};
vm.runInNewContext(code,{exports,Row:Object,console});
const old=exports;
const reply={workspace:{id:'r',revision:2},
  fix_list_delta:{cleared:[],new:[],changed:['a'],lean_patch:{base:'x',result:'y',rows:{},place:[]},summary:{must:1,could:0}}};
const stale={causes:[{id:'a',level:'must',new:false,sentence:'old'}]};
const authoritative={causes:[{id:'a',level:'must',new:true,sentence:'fresh'}]};
const d=old.fixDeltaOf(reply);
if(!d||d.complete!==false)throw Error('pre-release must reject compact rows without causes');
if(d.summary.must!==1)throw Error('pre-release lost the compact summary');
const incorrectlyApplied=old.applyFixDelta(stale,d);
if(incorrectlyApplied.causes[0].sentence!=='old')throw Error('pre-release fixture did not expose stale-row risk');
// This is the exact pre-release decision in app.ts.  An incomplete delta is
// never sent to applyFixDelta.  The page takes the authoritative read branch,
// so its next rendered row is fresh and the stale held row is never shown.
let reads=0,shown=stale;
if(d.complete)shown=old.applyFixDelta(stale,d);
else {reads++;shown=authoritative;}
if(reads!==1||shown.causes[0].sentence!=='fresh'||stale.causes[0].sentence!=='old')
  throw Error('pre-release did not fall back to the authoritative fix-list read');
console.log(JSON.stringify({complete:d.complete,summary:d.summary,reads,staleRow:stale.causes[0].sentence,shownRow:shown.causes[0].sentence}));
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script, snippet], capture_output=True, text=True, check=True)
    result = json.loads(out.stdout)
    assert result == {'complete': False, 'summary': {'must': 1, 'could': 0}, 'reads': 1,
                      'staleRow': 'old', 'shownRow': 'fresh'}


def test_old_stored_check_without_compact_patch_falls_back(client_modules):
    script = (f"const m=await import({json.dumps((client_modules/'fix_list.js').as_uri())});"
              "const r={workspace:{id:'r',revision:2},fix_list_delta:{cleared:[],new:[],changed:[],causes:[{id:'a'}]}};"
              "const d=m.fixDeltaOf(r),list={workspace_id:'r',causes:[{id:'a',new:false}],summary:{must:1,could:0}};"
              "if(!d||d.lean_patch!==null||m.applyFixDelta(list,d,{revision:2,fingerprint:null})!==null)throw Error('old stored reply was not rejected');console.log('ok');")
    subprocess.run(['node', '--input-type=module', '-e', script], check=True, capture_output=True, text=True)


def test_high_churn_cap_omits_patch_and_reads_the_authoritative_list(client_modules):
    before = {'causes': [{'id': f'c{i}', 'new': False, 'sentence': 'old'}
                         for i in range(server.MAX_PATCH_ROWS + 1)]}
    after = {'causes': [{**cause, 'sentence': 'fresh'} for cause in before['causes']]}
    compact = server.fix_list_delta(before, after)
    assert server.lean_patch(before, after) is None
    reply = {'workspace': {'id': 'r', 'revision': 2}, 'fix_list_delta': compact}
    script = (f"const m=await import({json.dumps((client_modules/'fix_list.js').as_uri())});"
              "const held={workspace_id:'r',causes:[{id:'c0',new:false,sentence:'old'}],summary:{must:1,could:0}};"
              "const authoritative={workspace_id:'r',causes:[{id:'c0',new:false,sentence:'fresh'}],summary:{must:1,could:0}};"
              f"const d=m.fixDeltaOf({json.dumps(reply)});let reads=0,shown=held;"
              "if(m.applyFixDelta(held,d,{revision:2,fingerprint:null})===null){reads++;shown=authoritative;}"
              "if(reads!==1||shown.causes[0].sentence!=='fresh')throw Error('capped patch did not reread');"
              "console.log(JSON.stringify({reads,patch:d.lean_patch}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True)
    assert json.loads(out.stdout) == {'reads': 1, 'patch': None}


def replaceable(client_modules, item, shifts, preferred=None):
    script = (f"const m=await import({json.dumps((client_modules/'fix_list.js').as_uri())});"
              "const a=JSON.parse(process.argv[1]);console.log(JSON.stringify(m.replaceableSession(a.item,a.shifts,a.preferred)));")
    out = subprocess.run(['node', '--input-type=module', '-e', script,
                          json.dumps({'item': item, 'shifts': shifts, 'preferred': preferred})],
                         capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def test_replaceable_session_targets_mandatory_open_line_breach(client_modules):
    shifts = [
        {'id': 's1', 'start': '2026-10-04T20:00:00Z', 'locked': False, 'participants': [{'id': 'a1', 'person_id': 'p1'}]},
        {'id': 's2', 'start': '2026-10-05T08:00:00Z', 'locked': False, 'participants': [{'id': 'a2', 'person_id': 'p1'}]},
        {'id': 's3', 'start': '2026-10-06T08:00:00Z', 'locked': True, 'participants': [{'id': 'a3', 'person_id': 'p1'}]},
    ]
    breach = {'id': 'c1', 'level': 'must', 'safety': True, 'shift_ids': ['s1', 's2'], 'person_ids': ['p1'],
              'session_findings': {'s2': 'f-rest'}, 'action': {'kind': 'open_line', 'scope': {'shift_ids': ['s1', 's2'], 'person_ids': ['p1']}}}
    # Prefers the session carrying the finding key, or the coordinator's focused chip when specified.
    hit = replaceable(client_modules, breach, shifts)
    assert hit['shift']['id'] == 's2' and hit['assignment']['id'] == 'a2'
    focused = replaceable(client_modules, breach, shifts, 's1')
    assert focused['shift']['id'] == 's1' and focused['assignment']['id'] == 'a1'
    # Skips locked sessions, advisory causes, and non-open_line actions.
    locked_only = {**breach, 'shift_ids': ['s3'], 'session_findings': {'s3': 'f-locked'},
                   'action': {'kind': 'open_line', 'scope': {'shift_ids': ['s3'], 'person_ids': ['p1']}}}
    assert replaceable(client_modules, locked_only, shifts) is None
    assert replaceable(client_modules, {**breach, 'level': 'could'}, shifts) is None
    assert replaceable(client_modules, {**breach, 'action': {'kind': 'autoschedule_scoped', 'scope': {}}}, shifts) is None
