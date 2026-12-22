"""The supervisor options never depend on the trainee's own proposed link, so the session editor may keep the answer on
screen when only that link changes (apps/web supervisor_options.ts questionOf). Compared through the real endpoint."""
import pytest

from .test_attachments import END, START
from .test_manual_attachment_pairing import pairing_setup, participants
from .test_supervisor_options import ask

SPLIT = [{'start': START, 'end': '2026-10-04T09:00:00+02:00'}, {'start': '2026-10-04T10:00:00+02:00', 'end': END}]


def change(rows, person, **fields):
    return [{**row, **fields} if row['person_id'] == person else row for row in rows]


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('case', ['capacity', 'two-trainees', 'split-times', 'pairing-and-continuity', 'supervisor-changed',
                                  'removed-and-added'])
def test_the_answer_is_the_same_whichever_supervisor_the_trainee_names(h, case):
    """Every choice, and none, gives the whole reply unchanged: who is eligible, the order, the intervals and reasons."""
    flexible, constrained, first, second, typ = pairing_setup(h, 'required')  # one trainee per supervisor; attachments
    if case == 'pairing-and-continuity':
        h.policy({'kind': 'supervision_continuity', 'minimum_pairings': 1, 'period_days': 28})
        h.policy({'kind': 'spread_evenly'})
    rows = participants([flexible, constrained], [first, second], {flexible: second, constrained: first})
    created = h.shift(h.workspace(), typ=typ, people=rows)
    w, shift = created['workspace'], next(s for s in h.detail(created['workspace'])['shifts'] if s['id'] == created['shift_id'])
    if case == 'split-times':
        rows = change(change(rows, flexible, segments=SPLIT), first, segments=[{'start': START, 'end': '2026-10-04T09:30:00+02:00'},
                                                                 {'start': '2026-10-04T10:00:00+02:00', 'end': END}])
    elif case == 'supervisor-changed':  # the second supervisor also turns into a supervised participant of this session
        rows = change(rows, second, participation='trainee', supervisor_person_id=first)
    others = [None, first, second] if case == 'two-trainees' else [first]
    if case == 'removed-and-added':
        w = h.command('coordinator', 'shift.update', {'workspace_id': w['id'], 'shift_id': shift['id'],
            **{key: shift[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')},
            'participants': [row for row in rows if row['person_id'] != flexible]}, revision=w['revision'])['workspace']
    answers = []
    for other in others:  # the other trainee's link is part of the question: each value is its own question
        replies = [ask(h, {'workspace_id': w['id'], 'expected_revision': w['revision'], 'trainee_person_id': flexible,
                           'shift_id': shift['id'], 'shift': {
                               **{key: shift[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end',
                                                              'attributes')},
                               'participants': change(change(rows, constrained, supervisor_person_id=other), flexible,
                                                      supervisor_person_id=own)}}) for own in (None, first, second)]
        assert replies[0] == replies[1] == replies[2]
        assert replies[0]['is_trainee'] and replies[0]['decisions']
        answers.append(replies[0]['eligible_ids'])
    if case == 'capacity':
        assert answers == [[second]], 'the full supervisor is refused whether or not the trainee names them'
    if case == 'two-trainees':
        assert len({tuple(ids) for ids in answers}) > 1, 'the other link does change the answer, so it stays in the question'
