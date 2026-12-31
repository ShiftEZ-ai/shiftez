"""A save checked in full names the check it was compared with. A page whose findings come from another check, because one
or more ended on the server unread, reads the rota again instead of patching findings that no delta accounts for."""
import pytest

from apps.worker.main import process_one

from .test_apply_check_delta_parity import _run_edit_delta, _schedule_read, _shift_payload
from .test_be18_command_latency import worker_up


def drain(h):
    while process_one(h.app.state.engine):
        pass


def patch(client_modules, held, reply):
    return _run_edit_delta(client_modules, '(m, i) => m.applyEditDelta(i.held, i.reply)', {'held': held, 'reply': reply})


def finish(client_modules, held, reply):
    return _run_edit_delta(client_modules, '(m, i) => m.applyCheckDelta(i.held, i.reply)', {'held': held, 'reply': reply})


def remove_second(h, held, index):
    shift = held['shifts'][index]
    return h.command('coordinator', 'shift.update', _shift_payload(held['workspace'], shift, participants=[
        {k: shift['participants'][0].get(k) for k in ('person_id', 'participation', 'start', 'end')}]),
        revision=held['workspace']['revision'])


def lock(h, held, index):
    return h.command('coordinator', 'shift.action', {
        'workspace_id': held['workspace']['id'], 'shift_ids': [held['shifts'][index]['id']], 'action': 'lock',
        'reason': 'Synthetic lock'}, revision=held['workspace']['revision'])


def shown(copy):
    return sorted((f['code'], str(f.get('shift_id')), str(f.get('person_id'))) for f in copy['workspace']['validation']['findings'])


@pytest.fixture
def held(h):
    """Two crowded sessions and one in order, as a page that has read their complete check holds them."""
    a, b, c = h.seed['people'][:3]
    w = h.workspace('Synthetic rota', end='2026-10-18')
    for day, people in ((7, [a, b]), (8, [a, b]), (9, [c])):
        w = h.shift(w, f'2026-10-{day:02}T08:00:00+02:00', f'2026-10-{day:02}T12:00:00+02:00', people=people)['workspace']
    worker_up(h)
    drain(h)
    return _schedule_read(h, w['id'])


def test_a_check_read_as_it_ends_leaves_the_next_save_to_its_delta(h, client_modules, held):
    """The ordinary course costs no read: every check is applied before the next save, or none has ended yet."""
    wid = held['workspace']['id']
    for index in (0, 1):
        held = patch(client_modules, held, remove_second(h, held, index))
        assert held and 'check_behind' not in held
    after = patch(client_modules, held, lock(h, held, 2))  # both removals still wait for their check
    assert shown(after) == shown(_schedule_read(h, wid))
    after = patch(client_modules, after, lock(h, after, 0))
    assert after['workspace']['validation_current'] and shown(after) == shown(_schedule_read(h, wid))


@pytest.mark.parametrize('again', [False, True], ids=['one edit', 'a second edit still waiting for its check'])
def test_a_save_over_an_unread_check_is_read_whole(h, client_modules, held, again):
    held = patch(client_modules, held, remove_second(h, held, 0))
    drain(h)  # ends on the server; this page never hears of it
    if again:
        held = patch(client_modules, held, remove_second(h, held, 1))
        assert held['check_behind']  # drawn at once: the check it queued brings the findings whole
    assert patch(client_modules, held, lock(h, held, 2)) is None


def test_the_check_an_edit_queued_settles_a_copy_behind(h, client_modules, held):
    wid = held['workspace']['id']
    held = patch(client_modules, held, remove_second(h, held, 0))
    drain(h)
    reply = remove_second(h, held, 1)
    held = patch(client_modules, held, reply)
    drain(h)
    job = h.get('coordinator', f"/api/jobs/{reply['delta']['validation_job_id']}/status")['job']
    settled = finish(client_modules, held, job)
    assert settled and 'check_behind' not in settled and shown(settled) == shown(_schedule_read(h, wid))
    after = patch(client_modules, settled, lock(h, settled, 2))
    assert after['workspace']['validation_current'] and shown(after) == shown(_schedule_read(h, wid))


def test_a_check_repeated_at_the_same_revision_is_not_passed_over(h, client_modules, held):
    """Leave recorded after the check: the page reads the rota before the check that finds it, at the same revision."""
    person, wid = held['shifts'][2]['participants'][0]['person_id'], held['workspace']['id']
    h.command('coordinator', 'availability.record', {
        'person_id': person, 'kind': 'recorded_leave', 'leave_type_id': h.get('coordinator', '/api/catalogues')['leave_types'][0]['id'],
        'start': '2026-10-09T00:00:00+02:00', 'end': '2026-10-10T00:00:00+02:00', 'private_reason': 'Synthetic leave'})
    held = _schedule_read(h, wid)
    assert not held['workspace']['validation_current'] and not any(code == 'UNAVAILABLE' for code, *_ in shown(held))
    h.command('coordinator', 'job.create', {'workspace_id': wid, 'kind': 'validation'}, revision=held['workspace']['revision'])
    drain(h)
    assert any(code == 'UNAVAILABLE' for code, *_ in shown(_schedule_read(h, wid)))
    assert patch(client_modules, held, lock(h, held, 0)) is None


def test_two_unread_checks_keep_both_pending_sessions_and_do_not_restore_cleared_findings(client_modules):
    """A check ending between two saves cannot clear the first save's pending session or resurrect its finding."""
    held = {
        'workspace': {'id': 'w', 'revision': 1, 'validation': {
            'evaluated_at': '2026-10-04T08:00:00Z', 'fingerprint': 'base',
            'findings': [{'shift_id': 's1', 'code': 'REST_SHORT'}], 'coverage': []}},
        'shifts': [
            {'id': 's1', 'start': '2026-10-04T08:00:00Z', 'participants': []},
            {'id': 's2', 'start': '2026-10-05T08:00:00Z', 'participants': []},
        ],
        'current_fingerprint': 'base',
    }
    def reply(base, revision, shift, fingerprint, stale, items, evaluated='2026-10-04T08:00:00Z'):
        return {'workspace': {'id': 'w', 'revision': revision, 'validation': {
            'scope': 'command_changes', 'stale_shift_ids': stale, 'evaluated_at': evaluated}},
            'delta': {'base_revision': base, 'revision': revision, 'current_fingerprint': fingerprint,
                      'base_evaluated_at': '2026-10-04T07:59:59Z',
                      'shifts': [{'id': shift, 'start': f'2026-10-0{4 if shift == "s1" else 5}T08:00:00Z', 'participants': []}],
                      'findings': {'shift_ids': [shift], 'items': items}, 'coverage': {'shift_ids': [shift], 'items': []}}}
    first = reply(1, 2, 's1', 'edit-1', ['s1'], [])
    second = reply(2, 3, 's2', 'edit-2', ['s2'],
                   [{'shift_id': 's1', 'code': 'REST_SHORT'}, {'shift_id': 's2', 'code': 'SKILL_GAP'}],
                   '2026-10-04T08:00:01Z')
    one = _run_edit_delta(client_modules, '(m, i) => m.applyEditDelta(i.held, i.reply)', {'held': held, 'reply': first})
    assert one['workspace']['validation']['stale_shift_ids'] == ['s1']
    two = _run_edit_delta(client_modules, '(m, i) => m.applyEditDelta(i.held, i.reply)', {'held': one, 'reply': second})
    assert two['check_behind'] is True
    assert set(two['workspace']['validation']['stale_shift_ids']) == {'s1', 's2'}
    assert not any(f.get('shift_id') == 's1' and f.get('code') == 'REST_SHORT'
                   for f in two['workspace']['validation']['findings'])
    assert any(f.get('shift_id') == 's2' and f.get('code') == 'SKILL_GAP'
               for f in two['workspace']['validation']['findings'])


def test_two_rapid_edits_keep_both_sessions_checking_until_second_check_is_read(h, client_modules, held):
    """The real edit/check flow keeps both stale sessions pending and settles both from the second check."""
    wid = held['workspace']['id']
    first = patch(client_modules, held, remove_second(h, held, 0))
    drain(h)  # The first check ends while this page has not read it.
    second_reply = remove_second(h, first, 1)
    pending = patch(client_modules, first, second_reply)
    stale = set(pending['workspace']['validation']['stale_shift_ids'])
    assert {pending['shifts'][0]['id'], pending['shifts'][1]['id']} <= stale
    assert not any(f.get('shift_id') == pending['shifts'][0]['id'] for f in
                   pending['workspace']['validation']['findings'])
    assert pending.get('check_behind') is True

    drain(h)  # The second check now completes, and its result is read by the client.
    job = h.get('coordinator', f"/api/jobs/{second_reply['delta']['validation_job_id']}/status")['job']
    settled = finish(client_modules, pending, job)
    assert settled and 'check_behind' not in settled
    assert not set(settled['workspace']['validation'].get('stale_shift_ids', [])) & stale
    assert shown(settled) == shown(_schedule_read(h, wid))
