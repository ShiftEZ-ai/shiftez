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


def absence(seat, **fields):
    """The record that the writer stores with an absence, and with a replacement when the reason was an absence."""
    return {'id': f"absent-{seat['person_id']}", 'person_id': seat['person_id'], 'start': seat['start'], 'end': seat['end'],
            'kind': 'actual_absence', **fields}


def change(ident, kind, before, after, status='draft', absences=None):
    if absences is None:
        stay = {p['person_id'] for p in after['participants']}
        absences = [absence(p) for p in before['participants'] if p['person_id'] not in stay] if kind == 'absence' else []
    return {'id': ident, 'kind': kind, 'status': status, 'before': [before], 'after': [after], 'absences': absences}


def made(shift, *steps, status='published', absent=()):
    """(the session after these changes, the changes): each step is a kind and who is on the session after it."""
    changes, before = [], amended(shift, *(p['person_id'] for p in shift['participants']))
    for number, (kind, *people) in enumerate(steps, 1):
        after = amended(shift, *people)
        gone = [absence(p) for p in before['participants'] if p['person_id'] in absent and p['person_id'] not in people]
        changes.append(change(f'c{number}', kind, before, after, status, gone or None))
        before = after
    return before, changes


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


RECORDED, PUBLISHED_CHANGE = ('recorded', 'already_recorded'), ('decision', 'published_change')


@pytest.mark.parametrize(('action', 'person', 'cover', 'steps', 'ids'), [
    ('replace', 'ann', 'bob', [('replace', 'bob', 'cat'), ('replace', 'ann', 'cat')], ('c1', 'c2')),
    ('replace', 'ann', 'bob', [('swap', 'bob', 'cat'), ('swap', 'ann', 'cat')], ('c1', 'c2')),
    ('replace', 'ann', 'bob', [('replace', 'dan', 'cat'), ('replace', 'bob', 'cat'), ('replace', 'ann', 'cat')], ('c2', 'c3')),
    ('replace', 'ann', 'bob', [('replace', 'bob', 'cat'), ('absence', 'cat'), ('add', 'ann', 'cat')], ('c1', 'c2', 'c3')),
    ('replace', 'ann', 'bob', [('replace', 'bob', 'cat'), ('replace', 'dan', 'cat')], ('c1', 'c2')),
    ('absent', 'ann', None, [('absence', 'cat'), ('add', 'ann', 'cat')], ('c1', 'c2')),
    ('extra', None, 'bob', [('add', 'ann', 'cat', 'bob'), ('absence', 'ann', 'cat')], ('c1', 'c2'))])
def test_a_change_that_was_undone_by_a_later_publication_is_not_ready_again(action, person, cover, steps, ids):
    shift = session('a', 'ann', 'cat')
    held, changes = made(shift, *steps)
    for now in (NOW, MORNING, MORNING + timedelta(days=1)):
        result = one(shift, [held], edit(1, action, shift, person, cover), changes, now=now)
        assert (verdict(result), result.change_ids) == (PUBLISHED_CHANGE, ids)


def test_a_change_undone_by_a_whole_new_rota_is_not_ready_again():
    shift = session('a', 'ann', 'cat')
    _, changes = made(shift, ('replace', 'bob', 'cat'))
    result = one(shift, [amended(shift, 'ann', 'cat')], edit(1, 'replace', shift, 'ann', 'bob'), changes)
    assert (verdict(result), result.change_ids) == (PUBLISHED_CHANGE, ('c1',))


def test_a_change_made_again_after_it_was_undone_counts():
    shift = session('a', 'ann', 'cat')
    row, steps = edit(1, 'replace', shift, 'ann', 'bob'), [('replace', 'bob', 'cat'), ('replace', 'ann', 'cat'), ('replace', 'bob', 'cat')]
    held, changes = made(shift, *steps)
    result = one(shift, [held], row, changes)
    assert (verdict(result), result.change_ids) == (RECORDED, ('c3',))
    changes[-1]['status'] = 'draft'
    result = one(shift, [changes[1]['after'][0]], row, changes)
    assert (verdict(result), result.change_ids) == (('pending', 'already_pending'), ('c3',))


def test_another_change_that_was_undone_stops_nothing():
    shift = session('a', 'ann', 'cat')
    held, changes = made(shift, ('replace', 'dan', 'cat'), ('replace', 'ann', 'cat'))
    for action, cover in (('replace', 'bob'), ('absent', None)):
        assert verdict(one(shift, [held], edit(1, action, shift, 'ann', cover), changes)) == ('ready', 'ready')


@pytest.mark.parametrize('status', ['published', 'draft', 'submitted', 'approved'])
@pytest.mark.parametrize(('kind', 'people'), [('absence', ('cat',)), ('replace', ('bob', 'cat'))])
def test_an_absence_is_known_by_its_own_record_of_the_whole_duty(status, kind, people):
    shift, half = session('a', 'ann', 'cat'), (MORNING + timedelta(hours=4)).isoformat()
    row, before, after = edit(1, 'absent', shift, 'ann'), amended(shift, 'ann', 'cat'), amended(shift, *people)
    seat = before['participants'][0]

    def read(absences, before=before):
        return one(shift, [after if status == 'published' else before], row, [change('c1', kind, before, after, status, absences)])

    known = RECORDED if status == 'published' else ('pending', 'already_pending')
    longer = {'start': (MORNING - timedelta(hours=1)).isoformat(), 'end': (MORNING + timedelta(hours=9)).isoformat()}
    for record in (absence(seat), absence(seat, **longer)):
        result = read([record])
        assert (verdict(result), result.change_ids) == (known, ('c1',))
    shorter = with_place(before, 'ann', end=half)
    for absences, was in (([absence(seat, end=half)], before), ([absence(seat, start=half)], before), ([], before),
                          ([absence(seat, person_id='cat')], before), ([absence(seat, retracted=True)], before),
                          ([absence(seat, end=half)], shorter), ([absence(seat)], shorter)):
        assert read(absences, was).status == 'decision'


def test_an_absence_taken_back_is_not_ready_again():
    shift = session('a', 'ann', 'cat')
    for kind, people in (('absence', ('cat',)), ('replace', ('bob', 'cat'))):
        held, changes = made(shift, (kind, *people), ('replace' if kind == 'replace' else 'add', 'ann', 'cat'), absent=('ann',))
        changes[0]['absences'] = [{**a, 'retracted': True} for a in changes[0]['absences']]
        result = one(shift, [held], edit(1, 'absent', shift, 'ann'), changes)
        assert (verdict(result), result.change_ids) == (PUBLISHED_CHANGE, ('c1', 'c2'))


@pytest.mark.parametrize('status', ['published', 'draft'])
def test_an_absence_does_not_explain_a_later_departure(status):
    shift = session('a', 'ann', 'cat')
    held, changes = made(shift, ('absence', 'cat'), ('add', 'ann', 'cat'), ('move', 'cat'), status=status)
    current = held if status == 'published' else shift
    assert one(shift, [current], edit(1, 'absent', shift, 'ann'), changes).status == 'decision'


@pytest.mark.parametrize('status', ['published', 'draft'])
@pytest.mark.parametrize(('action', 'person', 'cover', 'steps'), [
    ('replace', 'ann', 'bob', [('replace', 'dan', 'cat'), ('replace', 'dan', 'bob')]),
    ('replace', 'ann', 'bob', [('replace', 'ann', 'bob'), ('replace', 'dan', 'bob')]),
    ('replace', 'ann', 'bob', [('absence', 'cat'), ('replace', 'bob')]),
    ('replace', 'ann', 'bob', [('replace', 'bob', 'cat'), ('replace', 'dan', 'cat'), ('replace', 'dan', 'bob')]),
    ('extra', None, 'bob', [('replace', 'bob', 'cat'), ('add', 'bob', 'cat', 'dan')]),
    ('extra', None, 'bob', [('add', 'ann', 'cat', 'dan'), ('swap', 'bob', 'cat', 'dan')]),
    ('extra', None, 'bob', [('absence', 'cat'), ('move', 'cat', 'bob')])])
def test_cover_that_came_for_somebody_else_is_not_the_change_asked_for(action, person, cover, steps, status):
    shift = session('a', 'ann', 'cat')
    held, changes = made(shift, *steps, status=status)
    current = held if status == 'published' else shift
    assert one(shift, [current], edit(1, action, shift, person, cover), changes).status == 'decision'


@pytest.mark.parametrize(('action', 'person', 'cover', 'people', 'steps'), [
    ('replace', 'ann', 'bob', ('dan', 'bob'), []),
    ('extra', None, 'bob', ('cat', 'bob', 'dan'), []),
    ('extra', None, 'bob', ('cat', 'bob', 'dan'), [('add', 'ann', 'cat', 'dan')]),
    ('replace', 'ann', 'bob', ('dan', 'bob'), [('replace', 'dan', 'cat')]),
    ('replace', 'ann', 'bob', ('dan', 'bob'), [('replace', 'ann', 'bob')]),
    ('replace', 'ann', 'bob', ('dan', 'bob'), [('replace', 'ann', 'dan'), ('replace', 'ann', 'cat')]),
    ('replace', 'ann', 'bob', ('dan', 'bob'), [('swap', 'ann', 'dan'), ('swap', 'ann', 'eve'), ('swap', 'ann', 'cat')]),
    ('replace', 'ann', 'bob', ('bob',), [('replace', 'ann', 'dan')]),
    ('replace', 'ann', 'bob', ('cat', 'bob'), [('replace', 'ann', 'dan')]),
    ('replace', 'ann', 'bob', ('bob',), [('absence', 'ann'), ('add', 'ann', 'cat')]),
    ('replace', 'ann', 'bob', ('cat', 'bob', 'dan'), [('add', 'ann', 'cat', 'dan'), ('absence', 'ann', 'cat')])])
def test_cover_that_no_change_explains_is_not_guessed(action, person, cover, people, steps):
    """A whole new rota came between: who came for whom is not known, so a person says it."""
    shift = session('a', 'ann', 'cat')
    _, changes = made(shift, *steps)
    assert one(shift, [amended(shift, *people)], edit(1, action, shift, person, cover), changes).status == 'decision'


@pytest.mark.parametrize(('action', 'person', 'cover', 'steps', 'ids'), [
    ('replace', 'ann', 'bob', [('replace', 'bob', 'cat'), ('replace', 'bob', 'dan')], ('c1',)),
    ('replace', 'ann', 'bob', [('swap', 'bob', 'cat')], ('c1',)),
    ('replace', 'ann', 'bob', [('replace', 'dan', 'cat'), ('replace', 'bob', 'cat')], ('c1', 'c2')),
    ('extra', None, 'bob', [('replace', 'dan', 'cat'), ('add', 'dan', 'cat', 'bob')], ('c2',)),
    ('extra', None, 'bob', [('move', 'ann', 'cat', 'bob')], ('c1',)),
    ('absent', 'ann', None, [('absence', 'cat'), ('add', 'cat', 'bob')], ('c1',))])
def test_changes_that_bear_an_edit_out_record_it(action, person, cover, steps, ids):
    shift = session('a', 'ann', 'cat')
    held, changes = made(shift, *steps)
    result = one(shift, [held], edit(1, action, shift, person, cover), changes)
    assert (verdict(result), result.change_ids) == (RECORDED, ids)


@pytest.mark.parametrize(('people', 'steps'), [
    (('bob', 'dan'), [('replace', 'ann', 'dan')]),
    (('bob', 'cat'), [('replace', 'ann', 'dan'), ('replace', 'ann', 'cat')]),
    (('bob', 'eve'), [('replace', 'ann', 'dan'), ('replace', 'ann', 'eve')]),
    (('bob',), [('absence', 'ann')]),
    (('bob', 'cat', 'dan'), [('add', 'ann', 'cat', 'dan')])])
def test_a_single_pair_that_no_change_tells_of_is_still_recorded(people, steps):
    shift = session('a', 'ann', 'cat')
    _, changes = made(shift, *steps)
    result = one(shift, [amended(shift, *people)], edit(1, 'replace', shift, 'ann', 'bob'), changes)
    assert (verdict(result), result.change_ids) == (RECORDED, ())


def published(shift, *steps):
    """Published changes that do not follow on from each other: each is its kind and who was there before and after it."""
    return [change(f'c{n}', kind, amended(shift, *before), amended(shift, *after), 'published')
            for n, (kind, before, after) in enumerate(steps, 1)]


@pytest.mark.parametrize(('action', 'person', 'cover', 'people', 'steps', 'expected', 'ids'), [
    # A change that a whole new rota undid no longer tells how the same people came to be there, or away, once more.
    ('replace', 'ann', 'bob', 'bob dan', [('replace', 'ann cat', 'bob cat'), ('replace', 'ann cat', 'ann eve')], PUBLISHED_CHANGE, ('c1',)),
    ('absent', 'ann', None, 'eve', [('absence', 'ann cat', 'cat'), ('replace', 'ann cat', 'ann eve')], PUBLISHED_CHANGE, ('c1',)),
    ('extra', None, 'bob', 'ann bob', [('add', 'ann cat', 'ann cat bob'), ('add', 'ann cat', 'ann cat dan')], PUBLISHED_CHANGE, ('c1',)),
    # Two new rotas: each of them moved others too, though in the end only one pair is left over.
    ('replace', 'ann', 'bob', 'bob cat', [('replace', 'dan eve', 'dan cat')], ('decision', 'covering_joined'), ()),
    # A new rota made it and a change took it back.
    ('replace', 'ann', 'bob', 'ann cat', [('replace', 'bob cat', 'ann cat')], PUBLISHED_CHANGE, ('c1',)),
    ('extra', None, 'bob', 'ann cat', [('move', 'ann cat bob', 'ann cat')], PUBLISHED_CHANGE, ('c1',)),
    # It was made before or between changes of others, or a new rota moved only others: it stands.
    ('replace', 'ann', 'bob', 'bob dan', [('replace', 'bob cat', 'bob dan')], RECORDED, ()),
    ('replace', 'ann', 'bob', 'bob eve', [('replace', 'ann cat', 'ann dan'), ('replace', 'bob dan', 'bob eve')], RECORDED, ()),
    ('replace', 'ann', 'bob', 'bob eve', [('replace', 'ann cat', 'bob cat'), ('replace', 'bob dan', 'bob eve')], RECORDED, ('c1',)),
    ('absent', 'ann', None, 'eve', [('absence', 'ann cat', 'cat'), ('replace', 'dan', 'eve')], RECORDED, ('c1',)),
    ('extra', None, 'bob', 'ann dan bob', [('add', 'ann cat', 'ann cat bob')], RECORDED, ('c1',))])
def test_a_new_rota_between_changes_is_part_of_the_evidence(action, person, cover, people, steps, expected, ids):
    shift = session('a', 'ann', 'cat')
    changes = published(shift, *((kind, before.split(), after.split()) for kind, before, after in steps))
    result = one(shift, [amended(shift, *people.split())], edit(1, action, shift, person, cover), changes)
    assert (verdict(result), result.change_ids) == (expected, ids)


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


READY, JOINED = ('ready', 'ready'), ('decision', 'people_joined')
ANN_BOB, CAT_DAN = ('replace', 'ann', 'bob'), ('replace', 'cat', 'dan')


def returned(steps, *rows, people=None, now=NOW, staff=('ann', 'cat', 'eve')):
    """What becomes of these rows of one workbook after published changes, and a whole new rota of `people` if given."""
    shift = session('a', *staff)
    held, changes = made(shift, *steps)
    edits = [edit(n, action, shift, person, cover) for n, (action, person, cover) in enumerate(rows, 1)]
    return [verdict(r) for r in reconcile([shift], [amended(shift, *people) if people else held], edits, changes, now=now)]


@pytest.mark.parametrize(('steps', 'done', 'left'), [
    ([('replace', 'bob', 'cat', 'eve')], [ANN_BOB], CAT_DAN),
    ([('replace', 'ann', 'dan', 'eve')], [CAT_DAN], ANN_BOB),
    ([('replace', 'fay', 'cat', 'eve'), ('replace', 'bob', 'cat', 'eve')], [ANN_BOB], CAT_DAN),
    ([('replace', 'bob', 'cat', 'eve'), ('replace', 'bob', 'cat', 'fay')], [ANN_BOB, ('replace', 'eve', 'fay')], CAT_DAN)])
def test_a_replacement_beside_recorded_ones_goes_on_to_its_review(steps, done, left):
    for rows in ([*done, left], [left, *done]):
        expected = {row: RECORDED for row in done}
        assert returned(steps, *rows) == [expected.get(row, READY) for row in rows]
    assert returned(steps, left, *done, now=MORNING)[0] == ('hold', 'in_progress')
    assert returned(steps, left, *done, now=MORNING + timedelta(days=1))[0] == ('correction', 'historical_correction')


@pytest.mark.parametrize(('steps', 'people', 'rows'), [
    ([('replace', 'bob', 'cat', 'eve')], None, []),  # no row tells of it
    ([('replace', 'bob', 'cat', 'eve')], None, [ANN_BOB, ('absent', 'ann', None)]),  # the rows contradict each other
    ([('replace', 'bob', 'cat', 'eve')], None, [('replace', 'ann', 'fay')]),  # a row tells of another cover
    ([], ('bob', 'cat', 'eve'), [ANN_BOB]),  # recorded, but no change tells of it
    ([('swap', 'bob', 'cat', 'eve')], None, [ANN_BOB]),  # recorded, but not by a replacement
    ([('replace', 'bob', 'cat')], None, [ANN_BOB]),  # recorded, but two left at once: whose place it is is not known
    ([('replace', 'bob', 'cat', 'eve'), ('replace', 'ann', 'cat', 'eve'), ('replace', 'ann', 'cat', 'bob')], None, [ANN_BOB]),  # undone
    ([('replace', 'bob', 'cat', 'eve'), ('add', 'bob', 'cat', 'eve', 'fay')], None, [ANN_BOB]),  # one more came
    ([('replace', 'bob', 'cat', 'eve'), ('add', 'bob', 'cat', 'eve', 'fay')], None, [ANN_BOB, ('extra', None, 'fay')]),
    ([('replace', 'bob', 'cat', 'eve')], ('bob', 'cat', 'fay'), [ANN_BOB]),  # a new rota brought one more
    ([('replace', 'bob', 'cat', 'eve'), ('replace', 'fay', 'cat', 'eve')], None, [ANN_BOB]),  # another cover since
    ([('replace', 'bob', 'cat', 'eve'), ('add', 'ann', 'bob', 'cat', 'eve')], None, [ANN_BOB])])  # ann came back
def test_people_who_came_otherwise_still_hold_a_replacement(steps, people, rows):
    for order in ([CAT_DAN, *rows], [*rows, CAT_DAN]):
        assert returned(steps, *order, people=people)[order.index(CAT_DAN)] == JOINED


def test_a_recorded_replacement_clears_no_other_question():
    steps, extra = [('replace', 'bob', 'cat', 'eve')], ('extra', None, 'dan')
    assert returned(steps, extra, ANN_BOB) == [JOINED, RECORDED]
    assert returned(steps, CAT_DAN, ANN_BOB, CAT_DAN) == [READY, RECORDED, ('duplicate', 'duplicate_row')]
    assert returned([*steps, ('replace', 'bob', 'dan', 'eve'), ('replace', 'bob', 'cat', 'eve')], CAT_DAN, ANN_BOB) == [PUBLISHED_CHANGE, RECORDED]
    shift, other = session('a', 'ann', 'cat', 'tom'), session('b', 'dan', start=MORNING + timedelta(days=1))
    rows = [edit(1, *CAT_DAN[:1], shift, *CAT_DAN[1:]), edit(2, 'replace', shift, 'ann', 'bob')]
    held, changes = made(shift, ('replace', 'bob', 'cat', 'tom'))
    draft = change('c2', 'replace', held, amended(held, 'bob', 'fay', 'tom'))
    assert verdict(reconcile([shift], [held], rows, [*changes, draft], now=NOW)[0]) == ('decision', 'pending_change')
    swapped = reconcile([shift, other], [held, other], [*rows, edit(3, 'replace', other, 'dan', 'cat')], changes, now=NOW)
    assert verdict(swapped[0]) == ('decision', 'swap_unconfirmed')
    shift = with_place(shift, 'tom', participation='trainee', supervisor_person_id='cat')
    held, changes = made(shift, ('replace', 'bob', 'cat', 'tom'))
    assert verdict(reconcile([shift], [held], rows, changes, now=NOW)[0]) == ('decision', 'handover_required')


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
