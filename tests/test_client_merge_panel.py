"""The merge panel names people, days and causes before the press, and its button counts what happens (issue 4873)."""
import json

from .test_client_rota_lifecycle import _run_node

PANEL = r"""
const {merge, url} = JSON.parse(process.argv[1]);
const {mergePanel} = await import(url);
globalThis.fetch = async (path, init) => String(path) === '/api/commands' ? json({job: {id: 'j1', status: 'queued'}})
  : String(path).startsWith('/api/jobs/j1/status') ? json({job: {id: 'j1', status: 'succeeded'}}) : json({job: {result: {merge}}});
await mergePanel({id: 'd', name: 'Mine', visibility: 'private', revision: 1}, {rota: {id: 'r', name: 'Rota', revision: 1},
  time: x => x.slice(11, 16), day: x => 'day ' + x.slice(8, 10), ring() {}, done() {}, person: id => ({a: 'Alex', b: 'Blair'})[id] || id});
const panel = document.querySelector('.merge-panel');
for (let i = 0; i < 40 && !panel.querySelector('footer'); i++) { await settle(); await new Promise(r => setTimeout(r, 50)); }
const texts = s => panel.querySelectorAll(s).map(n => n.textContent),
  look = panel.querySelector('.merge-look')?.querySelectorAll('li') || [],
  fits = panel.querySelector('.merge-fits')?.querySelectorAll('li') || [],
  go = panel.querySelectorAll('button').find(b => /^Merge /.test(b.textContent));
console.log(JSON.stringify({head: texts('.auto-outcome')[0], look: [...look].map(n => n.textContent), fits: [...fits].map(n => n.textContent), text: panel.textContent,
  go: go?.textContent, off: Boolean(go?.disabled), failures}));
process.exit(0);
"""


def at(day):
    return {'shift_id': f's{day}', 'draft_shift_id': f'd{day}', 'start': f'2026-10-{day:02}T08:00:00Z', 'end': f'2026-10-{day:02}T12:00:00Z'}


def bundle(ident, kind='fits', person=None, days=(), **facts):
    return {'id': ident, 'kind': kind, 'allowed_choices': ['yours'] if kind == 'fits' else ['not_merged'], 'person_id': person,
            'changes': [{'shift_id': f's{d}', 'person_id': person} for d in days] if kind == 'fits' else [],
            'facts': {'sessions': [at(d) for d in days], 'people': [], 'causes': [], **facts}}


def panel(client_modules, *bundles, already=0):
    merge = {'id': 'm', 'target_revision': 1, 'bundles': list(bundles), 'can_apply': True, 'after': {'must': 0}, 'already_in_rota': already}
    got = _run_node(client_modules, PANEL, {'merge': merge, 'url': (client_modules / 'drafts.js').as_uri()})
    assert got['failures'] == [], json.dumps(got)
    return got


def test_every_row_names_its_people_its_days_and_why_it_is_not_merged(client_modules):
    got = panel(client_modules, bundle('1', person='a', days=[3, 4]),
                bundle('2', 'out_of_scope', days=[5], people=['a', 'b'], causes=['moved'], detail='You changed the times in your draft.'),
                bundle('3', 'out_of_scope', days=[3, 4], causes=['locked'], sentence='Locks', detail='The people are merged, the lock is not.'))
    assert '2 of 4 changes fit' in got['head'] and got['go'] == 'Merge 2 changes' and not got['off']
    moved, locks = got['look']
    assert 'Alex, Blair' in moved and 'day 05, 08:00–12:00' in moved and 'You changed the times in your draft.' in moved
    assert 'Locks' in locks and 'day 03, 08:00–12:00' in locks
    assert 'Alex · 2 changes' in got['fits'][0] and 'day 03, 08:00–12:00 · day 04, 08:00–12:00' in got['fits'][0]
    assert 'What is not merged stays in this draft.' in got['text']


def test_changes_the_rota_already_has_are_said_and_not_promised_by_the_button(client_modules):
    got = panel(client_modules, bundle('1', person='a', days=[3]), already=2)
    assert 'The rota already has 2 other changes of yours.' in got['head'] and got['go'] == 'Merge 1 change'
    nothing = panel(client_modules, already=1)
    assert 'Nothing to merge' in nothing['head'] and 'The rota already has your 1 change.' in nothing['head'] and nothing['off']
