"""Archived published rotas that keep their days (issue 4840), from the real compiled client in Node: the Archive dialog
says so before the press and names what to do instead; where a new rota is refused, Restore is offered to whoever may do
it and everyone else reads whom to ask."""
import pytest

from .test_client_rota_lifecycle import _run_node

HELD = {'id': 'p1', 'workspace_id': 'w1', 'revision': 7, 'name': 'October rota', 'starts_on': '2026-10-04',
        'ends_on': '2026-10-11', 'overlap': {'starts_on': '2026-10-08', 'ends_on': '2026-10-11'},
        'can_restore': True, 'ask': 'coordinator'}

DIALOG = r"""
const w = JSON.parse(process.argv[1]);
const item = (label, glyph, run) => { const n = document.createElement('button'); n._run = run; return n; };
mod.lifecycleItems(w, item, () => {})[0]._run();
const dialog = [...document.querySelectorAll('dialog')].at(-1);
console.log(JSON.stringify({text: dialog.textContent, failures}));
process.exit(0);
"""

HOLDS = r"""
const row = JSON.parse(process.argv[1]), sent = [];
globalThis.fetch = async (url, init) => { sent.push(JSON.parse(String(init.body))); return json({workspace: {id: 'w1', revision: 8}}); };
let shown = null;
const box = mod.archivedHolds([row], w => { shown = w.id; });
document.body.append(box);
const press = box.querySelectorAll('button').find(b => b.textContent === 'Restore');
if (press) { press.click(); await settle(); await settle(); }
console.log(JSON.stringify({text: box.textContent, name: press?.getAttribute('aria-label') || null, shown,
  sent: sent.map(c => [c.kind, c.target_id, c.expected_revision]), failures}));
process.exit(0);
"""

REFUSED = r"""
const row = JSON.parse(process.argv[1]);
const {ApiError} = await import(new URL('./api.js', MODULE).href);
const refusal = (code, rows) => new ApiError(code, 'Refused', 409, {archived: rows});
console.log(JSON.stringify({
  mine: mod.restoreRefused(refusal('ARCHIVED_ROTA_KEEPS_DAYS', [row]), () => {})?.getAttribute('aria-label') || null,
  theirs: mod.restoreRefused(refusal('ARCHIVED_ROTA_KEEPS_DAYS', [{...row, can_restore: false}]), () => {}) || null,
  other: mod.restoreRefused(refusal('OVERLAPPING_PUBLICATION', [row]), () => {}) || null,
  outside: mod.saidWithRestore(refusal('STALE_REVISION', [row])), failures}));
process.exit(0);
"""


def rota(**changes):
    return {'id': 'w1', 'name': 'October rota', 'status': 'published', 'revision': 6, 'archived_at': None,
            'starts_on': '2020-01-01', 'ends_on': '2999-01-01', 'allowed_actions': ['workspace.archive'], **changes}


def test_archiving_a_published_rota_says_first_that_its_days_stay_taken_and_what_to_do_instead(client_modules):
    got = _run_node(client_modules, DIALOG, rota())
    assert got['failures'] == []
    assert 'Staff will stop seeing this rota. Its days stay taken: no other rota can be made for them.' in got['text']
    assert 'Replace from a date' in got['text'] and 'Change a published rota…' in got['text']


@pytest.mark.parametrize('changes', [{'ends_on': '2020-02-01'}, {'status': 'draft'}])
def test_a_rota_that_is_over_or_never_published_gets_no_such_advice(client_modules, changes):
    got = _run_node(client_modules, DIALOG, rota(**changes))
    assert got['failures'] == []
    assert 'stay taken' not in got['text'] and 'Replace from a date' not in got['text']


def test_the_archived_rota_is_named_with_its_days_and_restored_from_there(client_modules):
    got = _run_node(client_modules, HOLDS, HELD)
    assert got['failures'] == []
    assert 'October rota · Archived' in got['text'] and 'Keeps 8–10 Oct 2026' in got['text']
    assert got['name'] == 'Restore October rota' and 'Ask a' not in got['text']
    assert got['sent'] == [['workspace.restore', 'w1', 7]] and got['shown'] == 'w1'


def test_whoever_may_not_restore_it_reads_whom_to_ask(client_modules):
    got = _run_node(client_modules, HOLDS, {**HELD, 'can_restore': False, 'ask': 'Rota Coordinator'})
    assert got['failures'] == []
    assert 'Ask a Rota Coordinator to restore it' in got['text'] and got['name'] is None and got['sent'] == []


def test_only_this_refusal_and_only_for_who_may_restore_carries_the_button(client_modules):
    body = REFUSED.replace('MODULE', repr((client_modules / 'rota_lifecycle.js').as_uri()))
    got = _run_node(client_modules, body, HELD)
    assert got == {'mine': 'Restore October rota', 'theirs': None, 'other': None, 'outside': False, 'failures': []}
