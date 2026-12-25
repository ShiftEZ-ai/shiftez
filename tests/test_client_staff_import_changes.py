"""The staff import preview says what changes on a person as fields, before Apply (issue 4623)."""
import json
import subprocess

from tests.test_client_shared_form_controls import HARNESS


def test_changes_are_named_fields_and_long_lists_fold(client_modules):
    rows = [
        {'title': ['Resident', 'Fellow'], 'staff_number': ['', 'S-100'], 'active': [False, True]},
        {'tags': [['cedar'], ['cedar', 'oak']]},
        {'tags': [[], ['a1', 'a2', 'a3', 'a4', 'a5', 'a6']]},
        {},
    ]
    script = HARNESS + 'const m=await import(%s);' % json.dumps((client_modules / 'staff_import.js').as_uri()) + """
const folds=n=>(n.children||[]).flatMap(c=>c.tagName?.toUpperCase()==='DETAILS'?[c.textContent]:folds(c));
console.log(JSON.stringify(JSON.parse(process.argv[1]).map(c=>{const n=m.personChanges(c);return n&&[n.children.map(x=>x.textContent),folds(n)];})));"""
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(rows)], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr[-3000:]
    fields, added, long, none = json.loads(out.stdout.strip().splitlines()[-1])
    assert fields[0][0] == 'Title: Resident → Fellow' and fields[0][1].endswith(': — → S-100') and fields[0][2].endswith(': No → Yes')
    assert added == [['Tags: + #oak'], []] or added == [['Tags: + oak'], []]
    assert long[1] and 'and 3 more' in long[1][0] and 'a3' not in long[1][0] and 'a6' in long[1][0]
    assert none == ''
    assert not any(c in json.dumps([fields, added, long], ensure_ascii=False) for c in ('["#', '\\"'))
