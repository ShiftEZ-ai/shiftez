"""After every edit an open page shows the Fix list a reload shows (issue 4305): order, New marks, counts and evidence."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json

import pytest

from apps.api.services.rota_summary import lean_fix_list
from packages.contracts import schemas as s
from packages.domain import fix_list_delta as delta
from packages.domain.rota_summary import fix_list_context, planning_projection, remember_fix_list, rota_summary
from packages.domain.score import schedule_score
from packages.domain.validation import evaluate
from tests.fix_list_pages import assert_every_edit_is_a_reload, visit
from tests.scheduler_departments import department
from tests.test_be18_command_latency import edit, worker_up
from tests.test_be5_rota_adjustments import binding_fixture, scoped_payload
from tests.test_bulk_draft_session_creation import creation
from tests.test_edit_reply_fix_list import drafted
from tests.test_p2_groups import apply as merge_apply, fork, integrated, preview

DATABASES = ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)]
# A receipt is bounded independently of rota size.  The two limits are the
# principled envelope used by the domain code: at most 64 changed rows and at
# most 32 KiB of canonical JSON, with larger edits taking the authoritative
# read.  The synthetic API fixture creates policy UUIDs with uuid4, so exact
# byte counts for a changed row vary between CI processes.  The test therefore
# checks this fixed envelope and the exact page/reload result instead of a
# process-dependent byte threshold.
PATCH_BYTES = delta.MAX_PATCH_BYTES
size_of = lambda value: len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode())


class Rota:
    """One draft and what a page and a reload each get at every step."""
    def __init__(self, h, workspace):
        self.h, self.workspace, self.edits = h, workspace, []
        self.states = [self.read()]

    def read(self):
        path = f"/api/workspaces/{self.workspace['id']}/fix-list?view="
        return {view: self.h.get('coordinator', path + view) for view in ('lean', 'full')}

    def shifts(self):
        return self.h.detail(self.workspace)['shifts']

    def step(self, name, reply):
        self.workspace = reply.get('workspace') or self.workspace
        self.edits.append({'name': name, 'reply': reply})
        self.states.append(self.read())
        return reply

    def seat(self, shift, *people, name='assign', **times):
        shift = {**shift, **times}
        return self.step(name, edit(self.h, self.workspace, shift, [
            {'person_id': pid, 'start': shift['start'], 'end': shift['end']} for pid in people], hydrate_validation=False))

    def undo(self, kind='undo'):
        return self.step(kind, self.h.command('coordinator', f'workspace.{kind}', {'reason': kind.title()},
            target=self.workspace['id'], revision=self.workspace['revision'], hydrate_validation=False))

    def check(self):
        self.h.process_jobs()
        self.edits.append({'name': 'check finished', 'reply': None})
        self.states.append(self.read())


def ruled(h):
    """A draft with open places where every duty of two of its people adds a cause of its own."""
    for pid in h.seed['people'][:2]:
        h.policy({'kind': 'max_duties', 'maximum': 0, 'window': 'day'}, {'person_id': pid}, severity='advisory')
    return drafted(h)


def later(shift, minutes=15):
    return (datetime.fromisoformat(shift['end']) + timedelta(minutes=minutes)).isoformat()


@pytest.mark.parametrize('h', DATABASES, indirect=True)
def test_every_kind_of_edit_leaves_the_list_a_reload_shows(h, client_modules, tmp_path):
    """No worker: each save is checked in full. A cause an edit adds is New only until the next edit."""
    rota, people = Rota(h, ruled(h)), h.seed['people']
    first, second, third = rota.shifts()[:3]
    rota.seat(first, people[0])
    rota.seat(second, people[0], people[1])
    rota.seat(first, name='remove')
    rota.undo()
    rota.undo('redo')
    rota.seat(second, people[0], people[1], name='time', end=later(second))
    rota.undo()
    rota.step('create', h.shift(rota.workspace, start='2026-10-10T08:00:00+02:00', end='2026-10-10T12:00:00+02:00', people=[]))
    rota.step('create in bulk', h.command('coordinator', 'bulk.apply', {'items': [creation(h, rota.workspace)],
              'reason': 'Synthetic session'}, hydrate_validation=False))
    rota.step('delete', h.command('coordinator', 'shift.action', {'workspace_id': rota.workspace['id'],
              'shift_ids': [third['id']], 'action': 'remove', 'reason': 'Not needed'},
              revision=rota.workspace['revision'], hydrate_validation=False))
    rota.undo()
    seen = visit(client_modules, tmp_path, rota.states, rota.edits)
    assert_every_edit_is_a_reload(seen)
    assert any(row['new'] for row in seen) and any(not row['new'] for row in seen)


@pytest.mark.parametrize('h', DATABASES, indirect=True)
def test_a_check_after_the_save_clears_the_new_marks_the_edit_made(h, client_modules, tmp_path):
    """With a worker the check lands later and calls the edit's own causes known: no New mark outlives it."""
    rota, people = Rota(h, ruled(h)), h.seed['people']
    first, second = rota.shifts()[:2]
    rota.seat(first, people[0])
    worker_up(h)
    rota.seat(first, name='remove, checked later')
    rota.seat(second, people[1], name='assign, checked later')
    rota.check()
    rota.undo()
    rota.check()
    rota.step('check again', h.command('coordinator', 'workspace.validate', {'reason': 'Check'}, target=rota.workspace['id'],
              revision=rota.workspace['revision'], hydrate_validation=False))
    seen = visit(client_modules, tmp_path, rota.states, rota.edits)
    assert_every_edit_is_a_reload(seen, kept=False)
    assert [row['edit'] for row in seen if row['load'] is False and row['kept']][:3] == [
        'assign', 'remove, checked later', 'assign, checked later']


SIZES = {'S': (20, 28, 1), 'M': (60, 25, 6), 'L': (160, 31, 13)}  # people, days, clinics a day: 84, 325 and 837 sessions


def seated(data):
    """Every place filled the plain way: the least busy person who is free that day. Some rules break, as they do by hand."""
    data, load, busy, need = deepcopy(data), {}, set(), {}
    types = {row['id']: row for row in data['types'].values()} if isinstance(data['types'], dict) else {r['id']: r for r in data['types']}
    people = sorted(data['people'])
    for shift in data['shifts']:
        kind = shift['assignment_type_id']
        need.setdefault(kind, max((r['minimum'] for r in types[kind]['definition']['requirements']), default=1))
        for _ in range(need[kind]):
            free = [pid for pid in people if (pid, shift['start'][:10]) not in busy]
            pid = min(free or people, key=lambda p: (load.get(p, 0), p))
            load[pid] = load.get(pid, 0) + 1
            busy.add((pid, shift['start'][:10]))
            shift['participants'].append(seat(shift, pid))
    return data


def seat(shift, pid):
    return {**s.ParticipantInput(person_id=pid, start=shift['start'], end=shift['end']).model_dump(mode='json'),
            'id': f"{shift['id']}:{pid}", 'person_id': pid, 'start': shift['start'], 'end': shift['end']}


class Department:
    """A department in memory through the same check, delta and lean read as the server's, at any size."""
    def __init__(self, data):
        self.data, self.revision, self.checked, self.edits, self.states, self.past = data, 0, None, [], [], []
        self.save(None, data)

    def save(self, name, data):
        self.data, self.revision = data, self.revision + 1
        check = evaluate(data, _skip_rounds=True)
        check.update(score=schedule_score(data, check, data['department'].get('generation_defaults')),
                     fix_list_context=fix_list_context(data), fingerprint=delta.digest(self.revision),
                     evaluated_at=(datetime(2026, 10, 1, 8, tzinfo=timezone.utc) + timedelta(minutes=self.revision)).isoformat())
        self.checked = remember_fix_list(self.checked, check)
        fixes = rota_summary(self.checked, data['shifts'])['fix_list']
        fixes = planning_projection({'shifts': [], 'focus_ids': []}, [], {
            **fixes, 'workspace_id': 'rota', 'revision': self.revision, 'review_items': []}, identity_id=None)
        lean = s.FixListLean.model_validate(lean_fix_list(fixes)).model_dump(mode='json', exclude_unset=True)
        self.states.append(json.loads(json.dumps({'lean': lean, 'full': fixes}, default=str)))
        if name:
            found = self.checked['fix_list_delta']
            found = {**found, 'lean_patch': {**found['lean_patch'], 'review_items': delta.review_digest([])}}
            self.edits.append({'name': name, 'reply': {'workspace': {'id': 'rota', 'revision': self.revision},
                'validation': {key: check[key] for key in ('fingerprint', 'evaluated_at')},
                'fix_list_delta': found}})

    def edit(self, name, change):
        data = deepcopy({'shifts': self.data['shifts']})
        shift = data['shifts'][len(data['shifts']) // 2]
        change(shift, data['shifts'])
        self.past.append(self.data)
        self.save(name, {**self.data, **data, 'focus_ids': [row['id'] for row in data['shifts']]})

    def back_and_again(self, name):
        after, before = self.data, self.past[-1]
        self.save('undo ' + name, before)
        self.save('redo ' + name, after)


def move(shift, _):
    shift['end'] = later(shift)
    for person in shift['participants']:
        person['end'] = shift['end']


@pytest.mark.parametrize('filled', [False, True], ids=['sparse', 'filled'])
@pytest.mark.parametrize('size', SIZES)
def test_every_size_of_rota_is_a_reload_after_each_edit_and_its_patch_is_small(h, client_modules, tmp_path, size, filled):
    people, days, clinics = SIZES[size]
    data, _ = department(h, 0, people=people, days=days, clinics=clinics)
    rota = Department(seated(data) if filled else data)
    pid = sorted(data['people'])[0]
    rota.edit('time', move)
    rota.back_and_again('time')
    if filled:
        rota.edit('remove', lambda shift, _: shift['participants'].pop())
        rota.back_and_again('remove')
    rota.edit('assign', lambda shift, _: shift['participants'].append(seat(shift, pid)))
    rota.edit('delete', lambda shift, shifts: shifts.remove(shift))
    rota.back_and_again('delete')
    seen = visit(client_modules, tmp_path, rota.states, rota.edits)
    assert [(row['edit'], row['load'], row['diffs']) for row in seen if row['diffs']] == []
    by_name = {step['name']: bool(step['reply']['fix_list_delta'].get('lean_patch')) for step in rota.edits}
    for row in seen:
        if by_name[row['edit']]:
            assert row['kept'] and not row['reads']['lean']
        else:
            assert not row['kept'] and row['reads']['lean']
    sizes = {step['name']: size_of(step['reply']['fix_list_delta']) for step in rota.edits}
    print(size, 'filled' if filled else 'sparse', len(data['shifts']), 'sessions', sizes)
    assert max(sizes.values()) <= PATCH_BYTES, sizes
    for step in rota.edits:
        patch = step['reply']['fix_list_delta'].get('lean_patch')
        if patch:
            assert len(patch['rows']) <= delta.MAX_PATCH_ROWS


def broken(reply, ids, change):
    reply = deepcopy(reply)
    change(reply['fix_list_delta'], ids)
    return reply


@pytest.mark.parametrize('change', [
    lambda d, ids: d['lean_patch'].update(base='0' * 64),  # made for another list
    lambda d, ids: d['lean_patch'].update(result='0' * 64),  # gives another list than the server's
    lambda d, ids: d['lean_patch'].update(place=[[0, ids[-1]]]),  # another order
    lambda d, ids: next(iter(d['lean_patch']['rows'].values())).setdefault('in', {}).update(sentence={'set': 'Other words'}),
    lambda d, ids: d.update(new_marks=[*d.get('new_marks', []), d['changed'][0]]),  # another New mark
    lambda d, ids: d['lean_patch'].update(rows={}),
    lambda d, ids: d['lean_patch'].update(rows={cid: {'form': 'unknown'} for cid in d['lean_patch']['rows']}),
    lambda d, ids: d['lean_patch'].update(review_items='0' * 64),
    lambda d, ids: d['lean_patch'].update(base=None),
    lambda d, ids: d.update(lean_patch=None),
    lambda d, ids: d.pop('lean_patch'),  # a reply from the release before
], ids=['base', 'result', 'order', 'row', 'new', 'lost-rows', 'unknown-form', 'review-items', 'no-base', 'no-patch', 'older-reply'])
def test_a_patch_that_does_not_give_the_servers_list_is_never_shown(h, client_modules, tmp_path, change):
    """Fail closed: whatever differs, the page drops the list and reads it, so it still shows what a reload shows."""
    rota = Rota(h, ruled(h))
    reply = rota.seat(rota.shifts()[0], h.seed['people'][0])
    [good, _] = visit(client_modules, tmp_path, rota.states, rota.edits)
    assert good['kept'] and not good['reads']['lean'] and reply['fix_list_delta']['changed']
    ids = [cause['id'] for cause in rota.states[1]['lean']['causes']]
    assert len(ids) > 1
    seen = visit(client_modules, tmp_path, rota.states, [{'name': 'assign', 'reply': broken(reply, ids, change)}])
    assert_every_edit_is_a_reload(seen, kept=False)
    assert [(row['kept'], row['reads']['lean']) for row in seen] == [(False, 1)] * 2


def test_a_list_with_scheduling_groups_is_read_again(h, client_modules, tmp_path):
    """Each group's counts come only with a read, even when no cause belongs to a group and the rows would agree."""
    rota = Rota(h, ruled(h))
    rota.seat(rota.shifts()[0], h.seed['people'][0])
    states = deepcopy(rota.states)
    for state in states:
        state['lean']['planning_context']['groups'] = [{'group_id': 'g', 'name': 'Synthetic group'}]
    seen = visit(client_modules, tmp_path, states, rota.edits)
    assert_every_edit_is_a_reload(seen, kept=False)
    assert [(row['kept'], row['reads']['lean']) for row in seen] == [(False, 1)] * 2


def test_a_page_that_missed_an_edit_reads_the_list(h, client_modules, tmp_path):
    """The next reply was made for a list this page never had, although its counts could agree."""
    rota, people = Rota(h, ruled(h)), h.seed['people']
    first, second = rota.shifts()[:2]
    rota.seat(first, people[0])
    rota.seat(second, people[0])
    seen = visit(client_modules, tmp_path, [rota.states[0], rota.states[2]], rota.edits[1:])
    assert_every_edit_is_a_reload(seen, kept=False)
    assert [(row['kept'], row['reads']['lean']) for row in seen] == [(False, 1)] * 2


def test_a_rule_adjusted_for_the_rota_is_reviewed_as_a_reload_lists_it(h, client_modules, tmp_path):
    """The adjustment itself changes what is reviewed with the rota, so its page reads; later edits do not."""
    binding, policy, workspace = binding_fixture(h)
    rota, people = Rota(h, workspace), h.seed['people']
    rota.step('adjust', h.command('coordinator', 'workspace.rule_adjust', scoped_payload(policy, binding, people[0]),
              workspace['id'], workspace['revision'], hydrate_validation=False))
    assert rota.states[-1]['lean']['review_items'][0]['author_name']
    rota.step('create', h.shift(rota.workspace, start='2026-10-09T08:00:00+02:00', end='2026-10-09T12:00:00+02:00', people=[]))
    rota.undo()
    seen = visit(client_modules, tmp_path, rota.states, rota.edits)
    assert_every_edit_is_a_reload(seen, kept=False)
    assert [row['kept'] for row in seen] == [False, True, True] * 2


def test_a_merged_draft_replies_with_the_delta_and_no_whole_list(h, client_modules, tmp_path):
    """workspace.merge.apply. This rota has scheduling groups: whose each cause is comes only with a read, so the page
    reads. Without groups the same reply rebuilds the reload's list by itself."""
    workspace, _, _ = integrated(h)
    source = fork(h, workspace)
    own = h.detail(source)['shifts'][0]
    source = edit(h, source, own, [{'person_id': h.seed['people'][0], 'start': own['start'], 'end': own['end']}])['workspace']
    rota = Rota(h, workspace)
    proposal = preview(h, source, workspace)
    reply = rota.step('merge', merge_apply(h, workspace, proposal))
    assert 'fix_list' not in reply and reply['fix_list_delta']['lean_patch']['base']
    seen = visit(client_modules, tmp_path, rota.states, rota.edits)
    assert_every_edit_is_a_reload(seen, kept=False)
    assert [(row['kept'], row['reads']['lean']) for row in seen] == [(False, 1)] * 2

    def ungrouped(state):
        fixes = planning_projection({'shifts': [], 'focus_ids': []}, [], {**state['full'], 'review_items': []}, identity_id=None)
        lean = s.FixListLean.model_validate(lean_fix_list(fixes)).model_dump(mode='json', exclude_unset=True)
        return json.loads(json.dumps({'lean': lean, 'full': fixes}, default=str))
    assert_every_edit_is_a_reload(visit(client_modules, tmp_path, [ungrouped(row) for row in rota.states], rota.edits))


def test_the_patch_never_changes_the_lists_it_compares(h):
    rota = Rota(h, ruled(h))
    rota.seat(rota.shifts()[0], h.seed['people'][0])
    before, after = (deepcopy(state['full']) for state in rota.states)
    kept = deepcopy((before, after))
    found = delta.fix_list_delta(before, after), delta.lean_patch(before, after)
    found[1]['rows'].clear()
    assert (before, after) == kept


def test_list_digest_covers_summary_and_evidence_hash():
    row = {'id': 'a', 'sentence': 'A', 'summary': 'one', 'evidence_hash': 'h1'}
    assert delta.list_digest([(row, False)]) != delta.list_digest([({**row, 'summary': 'two'}, False)])
    assert delta.list_digest([(row, False)]) != delta.list_digest([({**row, 'evidence_hash': 'h2'}, False)])


def test_high_churn_lean_patch_is_capped_before_row_projection(monkeypatch):
    before = {'causes': [{'id': f'c{i}', 'new': False} for i in range(delta.MAX_PATCH_ROWS + 1)]}
    after = {'causes': [{**item, 'sentence': 'changed'} for item in before['causes']]}
    monkeypatch.setattr(delta, 'lean_rows', lambda _: pytest.fail('large rows must not be projected'))
    assert delta.lean_patch(before, after) is None


@pytest.mark.parametrize('kept,order', [([], []), (list('abc'), list('abc')), (list('abc'), list('cab')), (list('abcdef'), list('axcbdf')),
                                        (list('abcd'), list('dcba')), ([], list('ab'))])
def test_only_new_and_moved_causes_are_placed(kept, order):
    kept = [cid for cid in kept if cid in order]
    placed = delta._placed(kept, order)
    away = {cid for _, cid in placed}
    built = [cid for cid in kept if cid not in away]
    for index, cid in placed:
        built.insert(index, cid)
    assert built == order and len(placed) <= max(len(order) - 1, len(set(order) - set(kept)))
