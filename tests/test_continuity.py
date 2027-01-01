"""A returned rota workbook against the rota in force: one reviewable proposal a row, and nothing decided for anybody."""
import copy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from packages.domain.continuity import reconcile

NOW = datetime(2030, 1, 10, 12, tzinfo=UTC)
MORNING = datetime(2030, 1, 12, 8, tzinfo=UTC)


@dataclass(frozen=True)
class Row:
    row: int
    action: str
    shift_id: str
    assignment_id: str | None
    person_id: str | None
    covering_id: str | None
    start: datetime
    end: datetime

    @property
    def reference(self):
        return f'ref-{self.row}'


def place(shift_id, person, start, hours=8, **fields):
    return {'id': f'{shift_id}:{person}', 'shift_id': shift_id, 'person_id': person, 'start': start.isoformat(),
            'end': (start + timedelta(hours=hours)).isoformat(), 'participation': 'staff', 'overtime': False,
            'supervisor_person_id': None, 'team_lead': False, 'segments': [], **fields}


def session(ident, *people, start=MORNING, lineage=None, **fields):
    return {'id': ident, 'lineage_id': lineage, 'assignment_type_id': 'duty', 'location_id': 'clinic', 'service_ids': ['s1'],
            'start': start.isoformat(), 'end': (start + timedelta(hours=8)).isoformat(), 'cancelled': False, 'locked': False,
            'participants': [place(ident, person, start) for person in people], **fields}


def amended(shift, *people, **fields):
    """The copy of a session that another publication holds: new ids, the same lineage."""
    ident = f"{shift['id']}-v2"
    start = datetime.fromisoformat(shift['start'])
    kept = {p['person_id']: p for p in shift['participants']}
    return {**copy.deepcopy(shift), 'id': ident, 'lineage_id': shift['lineage_id'] or shift['id'],
            'participants': [{**kept.get(person, place(ident, person, start)), 'id': f'{ident}:{person}', 'shift_id': ident}
                             for person in people], **fields}


def with_place(shift, person, **fields):
    return {**shift, 'participants': [{**p, **fields} if p['person_id'] == person else p for p in shift['participants']]}


def edit(row, action, shift, person=None, cover=None, **fields):
    seat = next((p for p in shift['participants'] if p['person_id'] == person), None)
    written = seat or shift
    return Row(**{'row': row, 'action': action, 'shift_id': shift['id'], 'assignment_id': seat and seat['id'], 'person_id': person,
                  'covering_id': cover, 'start': datetime.fromisoformat(written['start']),
                  'end': datetime.fromisoformat(written['end']), **fields})


def change(ident, kind, before, after, status='draft'):
    return {'id': ident, 'kind': kind, 'status': status, 'before': [before], 'after': [after]}


def one(source, current, row, changes=(), now=NOW):
    (result,) = reconcile([source], current, [row], changes, now=now)
    return result


def verdict(result):
    return result.status, result.code


def test_an_untouched_workbook_proposes_nothing():
    shift = session('a', 'ann')
    assert reconcile([shift], [shift], [], now=NOW) == ()


@pytest.mark.parametrize(('action', 'person', 'cover', 'kind'), [
    ('replace', 'ann', 'bob', 'replace'), ('absent', 'ann', None, 'absence'), ('extra', None, 'bob', 'add')])
def test_an_edit_points_to_its_row_and_to_the_ids_in_force(action, person, cover, kind):
    shift = session('a', 'ann')
    current = [amended(shift, 'ann')]
    given = copy.deepcopy(([shift], current))
    result = one(shift, current, edit(7, action, shift, person, cover))
    assert verdict(result) == ('ready', 'ready')
    assert (result.row, result.reference, result.change_kind, result.timing) == (7, 'ref-7', kind, 'future')
    assert (result.source_shift_id, result.shift_id) == ('a', 'a-v2')
    assert (result.source_assignment_id, result.assignment_id) == (('a:ann', 'a-v2:ann') if person else (None, None))
    assert (result.changed, result.related_rows) == ((), (7,))
    assert ([shift], current) == given


@pytest.mark.parametrize(('now', 'expected', 'timing'), [
    (MORNING - timedelta(seconds=1), ('ready', 'ready'), 'future'),
    (MORNING, ('hold', 'in_progress'), 'in_progress'),
    (MORNING + timedelta(hours=8, seconds=-1), ('hold', 'in_progress'), 'in_progress'),
    (MORNING + timedelta(hours=8), ('correction', 'historical_correction'), 'ended')])
def test_only_a_duty_that_has_not_begun_is_ready(now, expected, timing):
    shift = session('a', 'ann')
    result = one(shift, [shift], edit(1, 'replace', shift, 'ann', 'bob'), now=now)
    assert (verdict(result), result.timing) == (expected, timing)


def test_the_clock_must_name_its_zone():
    with pytest.raises(ValueError, match='time zone'):
        reconcile([], [], [], now=datetime(2030, 1, 1))


def test_a_replay_of_what_is_in_force_is_recorded_and_not_made_again():
    shift = session('a', 'ann', 'cat', 'dan')
    after = amended(shift, 'cat', 'bob', 'eve')
    edits = [edit(1, 'replace', shift, 'ann', 'bob'), edit(2, 'absent', shift, 'dan'), edit(3, 'extra', shift, None, 'eve')]
    steps = [(('ann', 'cat', 'dan'), ('bob', 'cat', 'dan'), 'replace'), (('bob', 'cat', 'dan'), ('bob', 'cat'), 'absence'),
             (('bob', 'cat'), ('bob', 'cat', 'eve'), 'add')]
    made = [change(f'c{n}', kind, amended(shift, *old), amended(shift, *new), 'published') for n, (old, new, kind) in enumerate(steps)]
    results = reconcile([shift], [after], edits, made, now=NOW)
    assert [verdict(r) for r in results] == [('recorded', 'already_recorded')] * 3
    assert [r.change_ids for r in results] == [('c0',), ('c1',), ('c2',)]


def test_a_missing_person_never_proves_an_absence():
    shift = session('a', 'ann', 'cat')
    row, gone = edit(1, 'absent', shift, 'ann'), [amended(shift, 'cat')]
    assert verdict(one(shift, gone, row)) == ('decision', 'person_left')
    moved = change('c', 'move', shift, gone[0], 'published')
    assert verdict(one(shift, gone, row, [moved])) == ('decision', 'person_left')
    undone = change('c', 'absence', shift, gone[0], 'withdrawn')
    assert verdict(one(shift, gone, row, [undone])) == ('decision', 'person_left')


def test_an_extra_person_is_not_recorded_by_a_replacement():
    shift = session('a', 'ann')
    assert verdict(one(shift, [amended(shift, 'bob')], edit(1, 'extra', shift, None, 'bob'))) == ('decision', 'covering_joined')
    assert verdict(one(shift, [amended(shift, 'ann', 'bob')], edit(1, 'extra', shift, None, 'bob'))) == ('recorded', 'already_recorded')


def test_a_cover_with_other_hours_is_not_recorded():
    shift = session('a', 'ann')
    half = with_place(amended(shift, 'bob'), 'bob', end=(MORNING + timedelta(hours=4)).isoformat())
    assert verdict(one(shift, [half], edit(1, 'replace', shift, 'ann', 'bob'))) == ('decision', 'covering_joined')


@pytest.mark.parametrize(('people', 'action', 'cover', 'code'), [
    (('cat',), 'replace', 'bob', 'person_left'),
    (('ann', 'cat', 'dan'), 'replace', 'bob', 'people_joined'),
    (('ann', 'cat', 'bob'), 'replace', 'bob', 'covering_joined')])
def test_people_who_came_or_went_meanwhile_ask_for_a_decision(people, action, cover, code):
    shift = session('a', 'ann', 'cat')
    result = one(shift, [amended(shift, *people)], edit(1, action, shift, 'ann', cover))
    assert verdict(result) == ('decision', code)
    assert 'people' in result.changed


def test_a_colleague_who_left_is_shown_and_stops_nothing():
    shift = session('a', 'ann', 'cat')
    result = one(shift, [amended(shift, 'ann')], edit(1, 'replace', shift, 'ann', 'bob'))
    assert (verdict(result), result.changed) == (('ready', 'ready'), ('people',))


@pytest.mark.parametrize(('fields', 'changed'), [
    ({'start': (MORNING + timedelta(hours=1)).isoformat()}, 'time'), ({'location_id': 'ward'}, 'location'),
    ({'assignment_type_id': 'night'}, 'duty_type'), ({'service_ids': ['s2']}, 'services')])
def test_a_session_that_is_another_duty_now_asks_for_a_decision(fields, changed):
    shift = session('a', 'ann')
    result = one(shift, [amended(shift, 'ann', **fields)], edit(1, 'replace', shift, 'ann', 'bob'))
    assert (verdict(result), result.changed) == (('decision', 'session_changed'), (changed,))
    # The cover is there, but on a duty that the row does not describe.
    assert verdict(one(shift, [amended(shift, 'bob', **fields)], edit(1, 'replace', shift, 'ann', 'bob'))) == ('decision', 'session_changed')


@pytest.mark.parametrize(('fields', 'changed'), [
    ({'participation': 'trainee'}, 'role'), ({'overtime': True}, 'overtime'), ({'team_lead': True}, 'team_lead'),
    ({'supervisor_person_id': 'cat'}, 'supervisor'),
    ({'segments': [{'start': MORNING.isoformat(), 'end': (MORNING + timedelta(hours=2)).isoformat()}]}, 'hours')])
def test_the_same_person_with_other_work_asks_for_a_decision(fields, changed):
    shift = session('a', 'ann', 'cat')
    for action, cover in (('replace', 'bob'), ('absent', None)):
        result = one(shift, [with_place(amended(shift, 'ann', 'cat'), 'ann', **fields)], edit(1, action, shift, 'ann', cover))
        assert (verdict(result), result.changed) == (('decision', 'assignment_changed'), (changed,))


def test_trainees_of_whoever_leaves_are_never_handed_over_silently():
    shift = with_place(session('a', 'ann', 'tom'), 'tom', participation='trainee', supervisor_person_id='ann')
    row = edit(1, 'replace', shift, 'ann', 'bob')
    assert verdict(one(shift, [shift], row)) == ('decision', 'handover_required')
    given = with_place(shift, 'tom', supervisor_person_id=None)
    result = one(given, [shift], edit(1, 'replace', given, 'ann', 'bob'))
    assert (verdict(result), result.changed) == (('decision', 'assignment_changed'), ('trainees',))


@pytest.mark.parametrize(('fields', 'code'), [
    ({'cancelled': True}, 'session_cancelled'), ({'closed': True}, 'session_cancelled'), ({'locked': True}, 'session_locked')])
def test_a_cancelled_or_locked_session_is_blocked_at_any_time(fields, code):
    shift = session('a', 'ann')
    for now in (NOW, MORNING + timedelta(days=1)):
        assert verdict(one(shift, [amended(shift, 'ann', **fields)], edit(1, 'absent', shift, 'ann'), now=now)) == ('blocked', code)


def test_twins_are_told_apart_and_a_twin_never_stands_in_for_a_session_that_is_gone():
    first, second = session('a', 'ann'), session('b', 'ann')
    edits = [edit(1, 'absent', first, 'ann'), edit(2, 'replace', second, 'ann', 'bob')]
    results = reconcile([first, second], [amended(second, 'ann'), amended(first, 'ann')], edits, now=NOW)
    assert [(r.status, r.shift_id, r.related_rows) for r in results] == [('ready', 'a-v2', (1,)), ('ready', 'b-v2', (2,))]
    gone = reconcile([first, second], [amended(second, 'ann')], edits, now=NOW)
    assert [(verdict(r), r.shift_id) for r in gone] == [(('blocked', 'session_missing'), None), (('ready', 'ready'), 'b-v2')]


def test_two_sessions_with_one_identity_are_ambiguous():
    shift = session('a', 'ann')
    row = edit(1, 'absent', shift, 'ann')
    result = one(shift, [amended(shift, 'ann'), {**amended(shift, 'ann'), 'id': 'a-v3'}], row)
    assert (verdict(result), result.shift_id) == (('decision', 'session_ambiguous'), None)
    (result,) = reconcile([shift, session('b', 'ann', lineage='a')], [amended(shift, 'ann')], [row], now=NOW)
    assert verdict(result) == ('decision', 'session_ambiguous')


@pytest.mark.parametrize('fields', [
    {'shift_id': 'elsewhere'}, {'assignment_id': 'a:cat'}, {'person_id': 'cat'}, {'assignment_id': None},
    {'start': MORNING + timedelta(hours=1)}])
def test_a_row_that_the_original_does_not_hold_is_blocked(fields):
    shift = session('a', 'ann', 'cat')
    assert verdict(one(shift, [shift], edit(1, 'replace', shift, 'ann', 'bob', **fields))) == ('blocked', 'source_mismatch')


def test_an_extra_row_names_nobody_on_the_session():
    shift = session('a', 'ann')
    assert verdict(one(shift, [shift], edit(1, 'extra', shift, 'ann', 'bob'))) == ('blocked', 'source_mismatch')


@pytest.mark.parametrize('fields', [
    {'end': (MORNING + timedelta(hours=4)).isoformat()},
    {'segments': [{'start': MORNING.isoformat(), 'end': (MORNING + timedelta(hours=2)).isoformat()}]}])
def test_part_of_a_duty_cannot_change_hands_from_a_workbook(fields):
    shift = with_place(session('a', 'ann'), 'ann', **fields)
    for action, cover in (('replace', 'bob'), ('absent', None)):
        assert verdict(one(shift, [shift], edit(1, action, shift, 'ann', cover))) == ('blocked', 'partial_duty')
    assert verdict(one(shift, [shift], edit(2, 'extra', shift, None, 'bob'))) == ('ready', 'ready')


@pytest.mark.parametrize(('action', 'cover', 'code'), [
    ('replace', None, 'covering_required'), ('extra', None, 'covering_required'), ('absent', 'bob', 'covering_not_allowed'),
    ('replace', 'ann', 'covering_already_assigned'), ('extra', 'cat', 'covering_already_assigned')])
def test_a_cover_that_cannot_be_meant_is_blocked(action, cover, code):
    shift = session('a', 'ann', 'cat')
    assert verdict(one(shift, [shift], edit(1, action, shift, None if action == 'extra' else 'ann', cover))) == ('blocked', code)


@pytest.mark.parametrize('status', ['draft', 'submitted', 'approved'])
def test_a_waiting_change_is_not_made_twice_or_overlooked(status):
    shift = session('a', 'ann', 'cat')
    row = edit(1, 'replace', shift, 'ann', 'bob')
    same = change('c1', 'replace', amended(shift, 'ann', 'cat'), amended(shift, 'bob', 'cat'), status)
    result = one(shift, [shift], row, [same])
    assert (verdict(result), result.change_ids) == (('pending', 'already_pending'), ('c1',))
    other = change('c2', 'replace', amended(shift, 'ann', 'cat'), amended(shift, 'dan', 'cat'), status)
    result = one(shift, [shift], row, [other])
    assert (verdict(result), result.change_ids) == (('decision', 'pending_change'), ('c2',))
    assert verdict(one(shift, [shift], row, [{**same, 'status': 'withdrawn'}])) == ('ready', 'ready')


def test_a_waiting_change_counts_only_while_later_ones_leave_it_standing():
    shift = session('a', 'ann', 'cat')
    row = edit(1, 'replace', shift, 'ann', 'bob')
    first = change('c1', 'replace', shift, amended(shift, 'bob', 'cat'))
    beside = change('c2', 'absence', amended(shift, 'bob', 'cat'), amended(shift, 'bob'))
    results = reconcile([shift], [shift], [row, edit(2, 'absent', shift, 'cat')], [first, beside], now=NOW)
    assert [(r.status, r.change_ids) for r in results] == [('pending', ('c1',)), ('pending', ('c2',))]
    for later in (change('c2', 'replace', amended(shift, 'bob', 'cat'), amended(shift, 'dan', 'cat')),
                  change('c2', 'cancel', amended(shift, 'bob', 'cat'), amended(shift, 'bob', 'cat', cancelled=True))):
        result = one(shift, [shift], row, [first, later])
        assert (verdict(result), result.change_ids) == (('decision', 'pending_change'), ('c1', 'c2'))


def test_copied_rows_are_kept_and_named():
    shift = session('a', 'ann')
    row = edit(1, 'replace', shift, 'ann', 'bob')
    results = reconcile([shift], [shift], [row, edit(2, 'replace', shift, 'ann', 'bob')], now=NOW)
    assert [(r.row, r.status, r.related_rows) for r in results] == [(1, 'ready', (1, 2)), (2, 'duplicate', (1, 2))]


@pytest.mark.parametrize('second', [('replace', 'ann', 'dan'), ('absent', 'ann', None), ('replace', 'cat', 'bob'), ('extra', None, 'bob')])
def test_rows_that_contradict_each_other_are_all_returned_for_a_decision(second):
    shift = session('a', 'ann', 'cat')
    action, person, cover = second
    results = reconcile([shift], [shift], [edit(1, 'replace', shift, 'ann', 'bob'), edit(2, action, shift, person, cover)], now=NOW)
    assert [(r.row, *verdict(r)) for r in results] == [(1, 'decision', 'contradictory_rows'), (2, 'decision', 'contradictory_rows')]


def test_an_exchange_of_two_people_is_held_together_and_consents_to_nothing():
    first, second = session('a', 'ann'), session('b', 'bob', start=MORNING + timedelta(days=1))
    third = session('c', 'cat')
    edits = [edit(1, 'replace', first, 'ann', 'bob'), edit(2, 'absent', third, 'cat'), edit(3, 'replace', second, 'bob', 'ann')]
    shifts = [first, second, third]
    results = reconcile(shifts, shifts, edits, now=NOW)
    assert [(r.row, r.code, r.related_rows) for r in results] == [
        (1, 'swap_unconfirmed', (1, 3)), (2, 'ready', (2,)), (3, 'swap_unconfirmed', (1, 3))]


def test_a_large_workbook_reads_each_session_once():
    class Counted(dict):
        reads = 0

        def __getitem__(self, key):
            Counted.reads += key == 'participants'
            return super().__getitem__(key)

    shifts = [Counted(session(f's{n}', 'ann', start=MORNING + timedelta(days=n))) for n in range(200)]
    edits = [edit(n, 'replace', shift, 'ann', 'bob') for n, shift in enumerate(shifts)]

    def reads(rows):
        Counted.reads = 0
        assert {r.status for r in reconcile(shifts, shifts, rows, now=NOW)} == {'ready'}
        return Counted.reads

    few, many = reads(edits[:100]), reads(edits)
    assert many - len(shifts) == 2 * (few - len(shifts))  # every session once to find its places, then only the ones named
