"""The settings change summary reuses its form controls instead of rescanning every panel on each repaint."""
import json
import subprocess

from tests.test_client_settings_sections import DEPT_DOM


def test_field_changes_snapshots_controls_for_repeated_repaints(client_modules):
    script = DEPT_DOM + f"""
for (const k of ['Element', 'HTMLElement', 'HTMLInputElement', 'HTMLSelectElement', 'HTMLTextAreaElement'])
  if (!globalThis[k]) globalThis[k] = N;
const {{fieldChanges}} = await import({json.dumps((client_modules / 'settings_changes.js').as_uri())});
const root = document.createElement('section'), input = document.createElement('input');
input.value = 'before'; root.append(input); document.body.append(root);
let scans = 0; const query = root.querySelectorAll.bind(root);
root.querySelectorAll = selector => {{ scans++; return query(selector); }};
const changes = fieldChanges([root]);
const afterBuild = scans;
input.value = 'after';
const first = changes();
input.value = 'again';
const second = changes();
console.log(JSON.stringify({{afterBuild, scans, first, second}}));
process.exit(0);
"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr[-3000:]
    assert json.loads(run.stdout.strip().splitlines()[-1]) == {
        'afterBuild': 1,
        'scans': 1,
        'first': [{'label': '', 'was': 'before', 'now': 'after'}],
        'second': [{'label': '', 'was': 'before', 'now': 'again'}],
    }
