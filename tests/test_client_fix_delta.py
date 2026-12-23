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
  fix_list_delta_v2:{cleared:[],new:[],changed:['a'],lean_patch:{base:'x',result:'y',rows:{},place:[]},summary:{must:1,could:0},wire_version:2}};
const legacy={workspace:{id:'r',revision:2},
  fix_list_delta:{cleared:[],new:[],changed:['a'],lean_patch:{base:'x',result:'y',rows:{},place:[]},summary:{must:1,could:0}}};
const stale={causes:[{id:'a',level:'must',new:false,sentence:'old'}]};
const d=old.fixDeltaOf(legacy),staleAfter=old.applyFixDelta(stale,d);
let reads=0;
if(old.fixDeltaOf(reply)!==null)throw Error('pre-release must reject the new reply');
if(staleAfter.causes[0].sentence!=='old')throw Error('fixture did not prove stale-row behavior');
if(old.fixDeltaOf(reply)===null)reads++;
if(reads!==1)throw Error('old tab did not choose the full-read branch');
console.log(JSON.stringify({completeWithoutMarker:d.complete,oldLeavesChangedRow:staleAfter.causes[0].sentence,reads}));
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script, snippet], capture_output=True, text=True, check=True)
    result = json.loads(out.stdout)
    assert result == {'completeWithoutMarker': False, 'oldLeavesChangedRow': 'old', 'reads': 1}


def test_old_stored_check_without_compact_patch_falls_back(client_modules):
    script = (f"const m=await import({json.dumps((client_modules/'fix_list.js').as_uri())});"
              "const r={workspace:{id:'r',revision:2},fix_list_delta:{cleared:[],new:[],changed:[]}};"
              "if(m.fixDeltaOf(r)!==null)throw Error('old stored reply was accepted');console.log('ok');")
    subprocess.run(['node', '--input-type=module', '-e', script], check=True, capture_output=True, text=True)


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
