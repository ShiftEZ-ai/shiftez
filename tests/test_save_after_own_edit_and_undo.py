"""A save previewed against the opening revision, after the same coordinator's own edit and Undo, is refused as stale
with nothing written; a fresh preview at the current revision saves exactly once. Real API, synthetic data only.

The draft's content is back where it was, but its revision moved, so the old save is refused before it is
dispatched, rather than resubmitted or substituted. Which refusal depends on what the save binds (assert_precondition
runs before the handler): a session edit's assignment stamp includes the rota revision and a Move's full preview
fingerprint includes its content revision, so both are stale previews; an unpreviewed save reaches the revision check.
The client reopens, previews again (eligibility is decided afresh) and saves; an uncertain save is retried with its
own key and replays its receipt."""
import uuid

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from tests.clock_support import freeze_clock
from .test_draft_move_named_supervisor import move, moving, post, preview, state
from .test_session_edit_preview_currency import LATER, lead_edit, link_edit, supervised_draft

POSTGRES = pytest.param('postgresql', marks=pytest.mark.postgres)
# Each case's exact refusal on this branch: code and message. A stale preview carries no details; an unpreviewed
# session edit's stale revision is marked recoverable with the current revision and the edit as submitted.
STALE = {
    'session edit': ('STALE_PREVIEW', 'The rota or scheduling inputs changed. Check who can work the session again.'),
    'named move': ('STALE_PREVIEW', 'Inputs changed since the impact preview. Refresh the preview before applying '
                   'this change.'),
    'session edit without preview': ('STALE_REVISION', 'Another session changed this record; reload and reconcile'),
}
BOTH = pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)


def own_edit_then_undo(h, w):
    """The coordinator adds a session, then undoes it: the content is as it was, two revisions later."""
    added = h.shift(w, *LATER, people=[])['workspace']
    return h.command('coordinator', 'workspace.undo', {'reason': 'Take the added session back'}, w['id'],
                     added['revision'])['workspace']


def seat(h, w, assignment_id):
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Assignment, assignment_id)
        return row.shift_id, row.person_id, row.supervisor_person_id


@BOTH
@pytest.mark.parametrize('kind', ['session edit', 'session edit without preview', 'named move'])
def test_a_save_from_before_the_coordinators_own_edit_and_undo_is_refused_unchanged(h, monkeypatch, kind):
    if kind == 'named move':
        f = moving(h)
        w, opening = f.w, move(f.w, f.seat, f.target, f.second)
        expected = lambda: seat(h, w, f.seat['id']) == (f.target['id'], f.trainee, f.second)
    else:
        freeze_clock(monkeypatch)
        w, session, trainee, _, second = supervised_draft(h)
        opening = link_edit(w, session, trainee, second)

        def expected():
            # A session save writes the session's seats afresh, so the trainee is found by session and person.
            with transaction(h.app.state.engine) as db:
                return db.scalar(select(m.Assignment.supervisor_person_id).where(
                    m.Assignment.shift_id == session['id'], m.Assignment.person_id == trainee)) == second
    binding = {}
    if kind != 'session edit without preview':
        checked = preview(h, opening)
        assert checked.status_code == 200, checked.text
        binding = {'expected_fingerprint': checked.json()['source_fingerprint']}
    current = own_edit_then_undo(h, w)
    assert current['revision'] == w['revision'] + 2
    before = state(h, w)
    key = str(uuid.uuid4())
    refused = post(h, {**opening, **binding}, status=409, key=key)['error']
    assert (refused['code'], refused['message']) == STALE[kind], refused
    if kind == 'session edit without preview':
        details = refused['details']
        assert set(details) == {'current_revision', 'recoverable', 'stale', 'submitted_edit'}, refused
        assert (details['current_revision'], details['recoverable'], details['stale']) == (current['revision'], True, True)
        submitted = details['submitted_edit']
        assert (submitted['kind'], submitted['expected_revision'], submitted['payload']['shift_id']) == (
            'shift.update', w['revision'], session['id']) and 'expected_fingerprint' not in submitted, refused
    else:
        assert refused['details'] is None, refused
    assert state(h, w) == before, 'Assignments, links, revision, history and receipts unchanged'
    assert not expected(), 'Nothing of the opening edit was saved, nor anything in its place'
    # The same request again is the same refusal: nothing is resubmitted or substituted.
    assert post(h, {**opening, **binding}, status=409, key=key)['error'] == refused
    assert state(h, w) == before

    # Reopened at the current revision: a fresh preview decides again, then one save writes exactly that change.
    if kind == 'named move':
        fresh = move(current, f.seat, f.target, f.second)
    else:
        row = next(row for row in h.detail(w)['shifts'] if row['id'] == session['id'])
        fresh = link_edit(current, row, trainee, second)
    checked = preview(h, fresh)
    assert checked.status_code == 200, checked.text
    fresh = {**fresh, 'expected_fingerprint': checked.json()['source_fingerprint']}
    key = str(uuid.uuid4())
    saved = post(h, fresh, key=key)
    assert expected() and saved['workspace']['revision'] == current['revision'] + 1
    after = state(h, w)
    assert after[1] == tuple(count + 1 for count in before[1]), 'One change set, one audit event, one receipt'
    # An uncertain save is retried with its own key: the receipt replays, nothing is written twice.
    assert post(h, fresh, key=key) == saved and state(h, w) == after


@BOTH
def test_reopening_a_move_decides_eligibility_afresh(h):
    """The second supervisor was free when the Move was first previewed; after the coordinator's own edit and Undo
    and a change that gives them a trainee, the reopened preview refuses them without naming anyone else, and the
    first supervisor, now free, is accepted."""
    f = moving(h)
    assert preview(h, move(f.w, f.seat, f.target, f.second)).status_code == 200
    current = own_edit_then_undo(h, f.w)
    with transaction(h.app.state.engine, write=True) as db:
        other = db.scalar(select(m.Assignment).where(m.Assignment.shift_id == f.target['id'],
                                                     m.Assignment.person_id == f.other))
        other.supervisor_person_id = f.second  # now the second supervisor's one trainee; the first is free
    before = state(h, f.w)
    refused = preview(h, move(current, f.seat, f.target, f.second))
    assert (refused.status_code, refused.json()['error']['code']) == (422, 'MOVE_INVALID'), refused.text
    assert post(h, move(current, f.seat, f.target, f.second), status=422)['error']['code'] == 'MOVE_INVALID'
    assert state(h, f.w) == before, 'Refused without substitution'
    post(h, move(current, f.seat, f.target, f.first))
    assert seat(h, f.w, f.seat['id']) == (f.target['id'], f.trainee, f.first)


@BOTH
def test_a_session_created_at_the_current_revision_stays_valid_after_own_edit_and_undo(h, monkeypatch):
    """After the coordinator's own edit and Undo, a session created at the current revision saves, and an edit
    previewed on it at the revision that creation made saves too."""
    freeze_clock(monkeypatch)
    w, session, trainee, first, second = supervised_draft(h)
    current = own_edit_then_undo(h, w)
    created = h.shift(current, *LATER, people=[first, second])
    w = created['workspace']
    row = next(row for row in h.detail(w)['shifts'] if row['id'] == created['shift_id'])
    edit = lead_edit(w, row, second)
    checked = preview(h, edit)
    assert checked.status_code == 200, checked.text
    saved = post(h, {**edit, 'expected_fingerprint': checked.json()['source_fingerprint']})
    assert saved['workspace']['revision'] == w['revision'] + 1
    with transaction(h.app.state.engine) as db:
        leads = {row.person_id: row.team_lead for row in db.scalars(
            select(m.Assignment).where(m.Assignment.shift_id == created['shift_id']))}
    assert leads == {first: False, second: True}
