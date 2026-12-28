"""Archiving a published rota (issue 4840), from the real compiled client in Node: the dialog says before the press what
goes on counting and what is withdrawn, names the rotas concerned, and says that its days after today are free; where a new rota is refused, Restore is offered to whoever may do
it and everyone else reads whom to ask."""
import pytest

from .test_client_rota_lifecycle import _run_node as _run

HELD = {'id': 'p1', 'workspace_id': 'w1', 'revision': 7, 'name': 'October rota', 'starts_on': '2026-10-04',
        'ends_on': '2026-10-11', 'overlap': {'starts_on': '2026-10-08', 'ends_on': '2026-10-11'},
        'can_restore': True, 'ask': 'coordinator'}

# A command is hashed on another thread before it is sent, so a busy machine needs more than a few turns of the loop.
UNTIL = """const until = async ready => { for (let i = 0; i < 2000 && !ready(); i++) await new Promise(r => setTimeout(r, 5)); await settle(); };
"""


def _run_node(client_modules, body, payload=None):
    return _run(client_modules, UNTIL + body, payload)


DIALOG = r"""
const {w, reply, choose} = JSON.parse(process.argv[1]), asked = [], sent = [];
globalThis.fetch = async (url, init) => {
  if (init?.body) { sent.push(JSON.parse(String(init.body))); return json({workspace: {id: 'w1', revision: 7}}); }
  asked.push(String(url));
  return reply ? json(reply) : new Response(JSON.stringify({error: {code: 'NOT_FOUND', message: 'Rota not found'}}), {status: 404, headers: {'Content-Type': 'application/json'}}); };
const item = (label, glyph, run) => { const n = document.createElement('button'); n._run = run; return n; };
mod.lifecycleItems(w, item, () => {})[0]._run();
await settle(); await settle();
const dialog = [...document.querySelectorAll('dialog')].at(-1);
const no = dialog?.querySelectorAll('input').find(n => n.value === 'no'), yes = dialog?.querySelectorAll('input').find(n => n.value === 'yes');
if (choose && no) { yes.checked = false; no.checked = true; no.dispatchEvent(new Event('change')); }
const text = dialog?.textContent || '', rotas = dialog?.querySelectorAll('li').map(n => n.textContent) || [];
if (dialog && w.status === 'published') {
  dialog.querySelector('textarea').value = 'Tidy up';
  // As a browser: a press that nothing stops submits the form. The first one only asks to confirm.
  const press = () => { const e = new Event('click', {cancelable: true}); dialog.querySelector('button[type="submit"]').dispatchEvent(e);
    if (!e.defaultPrevented) dialog.querySelector('form').dispatchEvent(new Event('submit', {cancelable: true})); };
  press(); await settle(); if (sent.length) failures.push('sent by the first press');
  press(); await until(() => sent.length); }
console.log(JSON.stringify({open: Boolean(dialog), text, asked, rotas, asks: Boolean(no), sent: sent.map(c => [c.kind, c.payload]), failures}));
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
if (press) { press.click(); await until(() => shown); }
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


READERS = {'rotas': [{'workspace_id': 'n', 'name': 'November rota', 'status': 'published'},
                     {'workspace_id': 'd', 'name': 'December plan', 'status': 'draft'}], 'unread': 2, 'worked': 3, 'coming': 0, 'people': 0, 'no_sign_in': 0, 'on_duty': 0}
TO_COME = {**READERS, 'worked': 0, 'coming': 12, 'people': 5}


def dialog(client_modules, w, reply=READERS, choose=False):
    got = _run_node(client_modules, DIALOG, {'w': w, 'reply': reply, 'choose': choose})
    assert got['failures'] == []
    return got


def test_worked_duties_go_on_counting_unless_the_coordinator_says_otherwise(client_modules):
    got = dialog(client_modules, rota(ends_on='2020-02-01'))
    assert '3 duties until now go on counting for rest, hours and fairness.' in got['text'] and 'still to come' not in got['text']
    assert 'No longer counted in' not in got['text']  # nothing stops counting
    assert got['sent'] == [['workspace.archive', {'reason': 'Tidy up', 'worked': True}]]
    said = dialog(client_modules, rota(ends_on='2020-02-01'), choose=True)
    assert 'No longer counted in' in said['text'] and {'November rota · Published', 'December plan · Draft'} <= set(said['rotas'])
    assert '2 later rotas not checked.' in said['text']
    assert said['sent'] == [['workspace.archive', {'reason': 'Tidy up', 'worked': False}]]


def test_duties_to_come_are_withdrawn_by_name_and_number(client_modules):
    got = dialog(client_modules, rota(), TO_COME)
    assert 'Withdraw 12 duties' in got['text'] and '12 duties still to come leave the schedule. 5 people are told.' in got['text']
    assert 'November rota · Published' in got['rotas'] and not got['asks']  # nothing was worked yet, so nothing to ask
    alone = dialog(client_modules, rota(), {**TO_COME, 'people': 0})['text']  # the person archiving is the only one affected
    assert '12 duties still to come leave the schedule. Nobody else is told.' in alone and 'sign-in' not in alone + got['text']
    for number, said in (1, '1 person has'), (2, '2 people have'):
        assert f'5 people are told. {said} no sign-in: tell them yourself.' in dialog(client_modules, rota(), {**TO_COME, 'no_sign_in': number})['text']
    assert got['sent'] == [['workspace.archive', {'reason': 'Tidy up', 'worked': True}]]


def test_people_on_duty_now_are_said_with_their_number_and_that_they_stay_until_their_duty_ends(client_modules):
    for number, said in (2, '2 people are on duty now and stay on'), (1, '1 person is on duty now and stays on'):
        text = dialog(client_modules, rota(), {**TO_COME, 'worked': number, 'on_duty': number})['text']
        assert said + ' the schedule until their duty ends.' in text and 'tell them yourself' not in text
    assert 'on duty now' not in dialog(client_modules, rota(), TO_COME)['text']


def test_a_duty_that_still_runs_after_the_archive_is_only_shown(client_modules):
    """No change for a coordinator, and neither Offer swap nor Can't make it for its person; the same duty of a rota in force has both."""
    got = _run_node(client_modules, f"const from = {client_modules.as_uri() + '/'!r};" + r"""
const home = await import(from + 'home.js'), sets = await import(from + 'change_sets.js');
const person = {me: {person_id: 'p', staff_swap_access: true, organisation: {timezone: 'UTC'}}, permits: () => true, navigate() {}};
const at = hours => new Date(Date.now() + hours * 3600000).toISOString(), duty = {id: 'a', start: at(1), end: at(9)};
const has = e => [sets.changeable(e), ...home.dutyButtons(person, e, 'Ward').map(Boolean)];
console.log(JSON.stringify([has(duty), has({...duty, rota_archived: true})])); process.exit(0);
""")
    assert got == [[True, True, True], [False, False, False]]


def test_without_an_answer_no_dialog_opens_and_nothing_is_archived(client_modules):
    got = _run_node(client_modules, DIALOG, {'w': rota(), 'reply': None})
    assert not got['open'] and got['sent'] == []


def test_archiving_a_published_rota_says_first_which_days_become_free(client_modules):
    got = dialog(client_modules, rota())
    assert 'Staff will stop seeing this rota. Its days after today are free for a new one.' in got['text']


@pytest.mark.parametrize('changes', [{'ends_on': '2020-02-01'}, {'status': 'draft'}])
def test_a_rota_that_is_over_or_never_published_gets_no_such_advice(client_modules, changes):
    got = dialog(client_modules, rota(**changes))
    assert 'free for a new one' not in got['text']
    assert bool(got['asked']) is got['asks'] is (changes.get('status') != 'draft')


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
if (first) { first.click(); await until(() => sent.length); }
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
                  'or change this rota first', 'Will be checked again: Draft beside it.',
                  'Checked with today’s people, leave and safety rules. Other limits stay as published.'):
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
    way = 'Take them off the duty and put them on again with the reason, or give it to somebody else.'
    assert way not in got['text']  # Asked at Submit, as for any other limit.
    got = restoring(client_modules, {'key': 'k', 'kind': 'reason', 'person': 'Staff 01', 'what': 'On approved leave or away', 'duties': [NIGHT],
                                     'put_on_again': True}, alone=False)
    assert got['text'].count(way) == 1
    assert [kind for kind, _ in got['sent']] == ['workspace.create']


def test_advice_is_shown_beside_a_restore_that_is_ready(client_modules):
    got = restoring(client_modules, alone=False, advice=[{'key': 'a', 'kind': 'advice', 'person': 'Staff 01', 'what': 'Two duties in a week', 'duties': [NIGHT]}])
    assert got['open'] and not got['off'] and got['reasons'] == 0 and not got['first'] and got['sent'] == []
    assert 'Good to know' in got['text'] and 'Two duties in a week' in got['text']


def test_home_asks_once_about_rotas_archived_earlier_with_one_press_each(client_modules):
    got = _run_node(client_modules, r"""
const rows = JSON.parse(process.argv[1]), sent = []; let done = 0;
globalThis.fetch = async (url, init) => { sent.push(JSON.parse(String(init.body))); return json({workspace: {id: 'w1', revision: 8}}); };
mod.askWorked(rows, () => { done++; });
const dialog = [...document.querySelectorAll('dialog')].at(-1), press = name => dialog.querySelectorAll('button').find(b => b.getAttribute('aria-label') === name);
const text = dialog.textContent;
press('Not worked: Test rota').click(); await until(() => done === 1);
const left = dialog.querySelectorAll('li').length;
press('Worked: September rota').click(); await until(() => done === 2);
console.log(JSON.stringify({text, left, done, sent: sent.map(c => [c.kind, c.target_id, c.expected_revision, c.payload.worked]), failures}));
process.exit(0);
""", [{'workspace_id': 'w1', 'revision': 3, 'name': 'Test rota', 'starts_on': '2026-09-01', 'ends_on': '2026-09-08'},
      {'workspace_id': 'w2', 'revision': 5, 'name': 'September rota', 'starts_on': '2026-09-08', 'ends_on': '2026-10-01'}])
    assert got['failures'] == []
    assert 'until you say that nobody worked them' in got['text'] and '1–7 Sep 2026' in got['text']
    assert got['sent'] == [['workspace.worked', 'w1', 3, False], ['workspace.worked', 'w2', 5, True]]
    assert got['left'] == 1 and got['done'] == 2


def test_worked_days_name_the_first_free_day_and_lead_to_changing_that_rota_first(client_modules):
    got = _run_node(client_modules, r"""
const row = JSON.parse(process.argv[1]), sent = [];
globalThis.location = {hash: ''};
globalThis.fetch = async (url, init) => { sent.push(JSON.parse(String(init.body))); return json({workspace: {id: 'd1', revision: 1}}); };
const box = mod.archivedHolds([row], () => {}); document.body.append(box);
const text = box.textContent, press = box.querySelectorAll('button').find(b => b.textContent === 'Change this rota first');
press.click(); await until(() => location.hash);
console.log(JSON.stringify({text, sent: sent.map(c => [c.kind, c.payload]), hash: location.hash, failures}));
process.exit(0);
""", {**HELD, 'overlap': {'starts_on': '2026-09-28', 'ends_on': '2026-10-04'}, 'free_from': '2026-10-04',
      'change': {'starts_on': '2026-09-28', 'ends_on': '2026-10-07'}})
    assert got['failures'] == []
    assert 'A new rota can start on 4 Oct 2026' in got['text']
    assert got['sent'] == [['workspace.create', {'name': 'October rota', 'starts_on': '2026-09-28', 'ends_on': '2026-10-07',
                                                 'replaces_publication_id': 'p1'}]]
    assert got['hash'] == 'planner/d1'


def test_restore_says_with_its_dates_what_a_newer_rota_has_taken(client_modules):
    effect = {'unchanged': False, 'alone': False, 'conflicts': [], 'advice': [], 'drafts': [], 'publication_id': 'p1',
              'starts_on': '2026-09-28', 'ends_on': '2026-10-04', 'taken': {'name': 'New rota', 'from': '2026-10-04'}}
    got = _run_node(client_modules, RESTORE, effect)
    assert got['failures'] == [] and got['open'] and not got['off'] and got['sent'] == []
    assert 'Only 28 Sep 2026 – 3 Oct 2026 comes back. “New rota” has the days from 4 Oct 2026.' in got['text']


def test_publish_says_what_can_no_longer_be_restored(client_modules):
    got = _run_node(client_modules, r"""
console.log(JSON.stringify({said: mod.archivedTaken(JSON.parse(process.argv[1])).map(n => n.textContent), failures}));
process.exit(0);
""", [{'name': 'Running rota', 'left': {'starts_on': '2026-09-28', 'ends_on': '2026-10-04'}}, {'name': 'Test rota', 'left': None}])
    assert got['failures'] == []
    partly, wholly = got['said']
    assert 'After this, “Running rota” can only be restored for 28 Sep 2026 – 3 Oct 2026. It stays readable in Published versions.' in partly
    assert 'After this, “Test rota” cannot be restored. It stays readable in Published versions.' in wholly
