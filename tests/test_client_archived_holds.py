"""Archiving a published rota (issue 4840), from the real compiled client in Node: the dialog says before the press that
its duties leave the checks of other rotas, names those rotas, and says that its days stay taken; where a new rota is refused, Restore is offered to whoever may do
it and everyone else reads whom to ask."""
import pytest

from .test_client_rota_lifecycle import _run_node

HELD = {'id': 'p1', 'workspace_id': 'w1', 'revision': 7, 'name': 'October rota', 'starts_on': '2026-10-04',
        'ends_on': '2026-10-11', 'overlap': {'starts_on': '2026-10-08', 'ends_on': '2026-10-11'},
        'can_restore': True, 'ask': 'coordinator'}

DIALOG = r"""
const {w, reply} = JSON.parse(process.argv[1]), asked = [];
let answer; const held = new Promise(done => { answer = done; });
globalThis.fetch = async url => { asked.push(String(url)); await held;
  return reply ? json(reply) : new Response(JSON.stringify({error: {code: 'NOT_FOUND', message: 'Rota not found'}}), {status: 404, headers: {'Content-Type': 'application/json'}}); };
const item = (label, glyph, run) => { const n = document.createElement('button'); n._run = run; return n; };
mod.lifecycleItems(w, item, () => {})[0]._run();
const dialog = [...document.querySelectorAll('dialog')].at(-1);
const submit = dialog.querySelector('button[type="submit"]'), waited = Boolean(submit.disabled);
answer(); await settle(); await settle();
console.log(JSON.stringify({text: dialog.textContent, asked, waited, ready: !submit.disabled,
  rotas: dialog.querySelectorAll('li').map(n => n.textContent), failures}));
process.exit(0);
"""

HOLDS = r"""
const row = JSON.parse(process.argv[1]), sent = [];
globalThis.fetch = async (url, init) => {
  if (String(url).endsWith('/restore-effect')) return json({unchanged: true, alone: false, conflicts: [], advice: [], drafts: []});
  sent.push(JSON.parse(String(init.body))); return json({workspace: {id: 'w1', revision: 8}}); };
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


LOST = 'Its duties no longer count for rest, hours and fairness in other rotas. Archive only a rota that was not worked.'
READERS = {'rotas': [{'workspace_id': 'n', 'name': 'November rota', 'status': 'published'},
                     {'workspace_id': 'd', 'name': 'December plan', 'status': 'draft'}], 'unread': 2}


def dialog(client_modules, w, reply=READERS):
    got = _run_node(client_modules, DIALOG, {'w': w, 'reply': reply})
    assert got['failures'] == []
    return got


@pytest.mark.parametrize('ends_on', ['2020-02-01', '2999-01-01'])
def test_every_published_rota_finished_or_not_names_what_other_rotas_lose_before_the_press(client_modules, ends_on):
    got = dialog(client_modules, rota(ends_on=ends_on))
    assert LOST in got['text'] and got['asked'][0].endswith('/api/workspaces/w1/archive-effect')
    assert {'November rota · Published', 'December plan · Draft'} <= set(got['rotas'])
    assert '2 later rotas not checked.' in got['text']
    assert got['waited'] and got['ready']  # the press waits for the names


def test_a_published_rota_nobody_reads_says_so_and_a_failed_read_never_locks_the_dialog(client_modules):
    assert 'No open draft or coming rota reads them now.' in dialog(client_modules, rota(), {'rotas': [], 'unread': 0})['text']
    failed = dialog(client_modules, rota(), None)
    assert LOST in failed['text'] and 'Couldn’t load the rotas that read it.' in failed['text'] and failed['ready']


def test_archiving_a_published_rota_says_first_that_its_days_stay_taken_and_what_to_do_instead(client_modules):
    got = dialog(client_modules, rota())
    assert 'Staff will stop seeing this rota. Its days stay taken: no other rota can be made for them.' in got['text']
    assert 'Replace from a date' in got['text'] and 'Change a published rota…' in got['text']


@pytest.mark.parametrize('changes', [{'ends_on': '2020-02-01'}, {'status': 'draft'}])
def test_a_rota_that_is_over_or_never_published_gets_no_such_advice(client_modules, changes):
    got = dialog(client_modules, rota(**changes))
    assert 'stay taken' not in got['text'] and 'Replace from a date' not in got['text']
    assert (LOST in got['text']) is (changes.get('status') != 'draft') is bool(got['asked'])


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


RESTORE = r"""
const effect = JSON.parse(process.argv[1]), sent = [];
globalThis.fetch = async (url, init) => {
  if (String(url).endsWith('/restore-effect')) return json(effect);
  sent.push(JSON.parse(String(init.body))); return json({workspace: {id: 'w1', revision: 8}}); };
await mod.restoreRota({id: 'w1', revision: 7, name: 'October rota', status: 'published'}, () => {});
await settle();
const dialog = [...document.querySelectorAll('dialog')].at(-1);
const submit = dialog?.querySelector('button[type="submit"]'), first = dialog?.querySelectorAll('button').find(b => b.textContent === 'Change this rota first');
const text = dialog?.textContent || '', off = Boolean(submit?.disabled), reasons = dialog?.querySelectorAll('textarea').length || 0;
if (first) { first.click(); await settle(); await settle(); }
console.log(JSON.stringify({open: Boolean(dialog), text, off, reasons, first: Boolean(first), sent: sent.map(c => [c.kind, c.payload]), failures}));
process.exit(0);
"""
NIGHT = {'shift_id': 's1', 'name': 'Night', 'start': '2026-10-10T18:00:00Z', 'end': '2026-10-11T00:00:00Z',
         'workspace_id': 'w1', 'rota': 'October rota', 'restored': True}
DAY = {'shift_id': 's2', 'name': 'Day', 'start': '2026-10-11T06:00:00Z', 'end': '2026-10-11T10:00:00Z',
       'workspace_id': 'w2', 'rota': 'Next rota', 'restored': False}


def restoring(client_modules, *conflicts, alone=True, advice=()):
    got = _run_node(client_modules, RESTORE, {'unchanged': False, 'alone': alone, 'advice': list(advice), 'drafts': [{'name': 'Draft beside it'}], 'publication_id': 'p1',
                                              'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'conflicts': list(conflicts)})
    assert got['failures'] == []
    return got


def test_restore_without_a_conflict_is_one_press(client_modules):
    got = restoring(client_modules)
    assert not got['open'] and got['sent'] == [['workspace.restore', {'reason': 'Restored', 'acknowledgements': []}]]


def test_a_conflict_that_must_be_solved_names_both_duties_and_the_way_out(client_modules):
    got = restoring(client_modules, {'key': 'k', 'kind': 'solve', 'person': 'Staff 01', 'what': '6 h of rest, 11 h needed', 'duties': [NIGHT, DAY]})
    assert got['open'] and got['off'] and got['reasons'] == 0
    for words in ('Must be solved first', 'Staff 01 · 6 h of rest, 11 h needed', 'Night', 'this rota', 'Day', 'Next rota',
                  'or change this rota first', 'Will be checked again: Draft beside it.'):
        assert words in got['text'], words
    # The draft that comes back in its place, never a press that restores it with the conflict.
    assert got['sent'] == [['workspace.create', {'name': 'October rota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
                                                 'replaces_publication_id': 'p1'}]]


def test_what_may_be_excused_asks_for_a_reason_and_another_department_is_not_named(client_modules):
    got = restoring(client_modules, {'key': 'k', 'kind': 'reason', 'person': 'Staff 01', 'what': 'On approved leave or away', 'duties': [NIGHT]},
                    {'key': 'o', 'kind': 'over', 'person': 'Staff 02', 'what': 'Double booking', 'duties': [NIGHT, {'outside': True}]})
    assert got['open'] and not got['off'] and got['reasons'] == 1 and not got['first'] and got['sent'] == []
    assert 'Needs a reason' in got['text'] and 'Already over' in got['text'] and 'another commitment' in got['text']


def test_without_the_permission_a_reason_is_not_offered_and_the_draft_is_the_way(client_modules):
    got = restoring(client_modules, {'key': 'k', 'kind': 'reason', 'person': 'Staff 01', 'what': 'On approved leave or away', 'duties': [NIGHT]},
                    alone=False)
    assert got['open'] and got['off'] and got['reasons'] == 0 and got['first']
    assert 'Needs a second person' in got['text'] and 'A second person approves it before it is in force.' in got['text']
    assert [kind for kind, _ in got['sent']] == ['workspace.create']


def test_advice_is_shown_beside_a_restore_that_is_ready(client_modules):
    got = restoring(client_modules, alone=False, advice=[{'key': 'a', 'kind': 'advice', 'person': 'Staff 01', 'what': 'Two duties in a week', 'duties': [NIGHT]}])
    assert got['open'] and not got['off'] and got['reasons'] == 0 and not got['first'] and got['sent'] == []
    assert 'Good to know' in got['text'] and 'Two duties in a week' in got['text']
