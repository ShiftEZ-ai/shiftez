"""Worked cover is a reviewed correction of an issued assignment, never a backdated absence."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import published_changes as changes, swaps
from packages.domain.time import aware
from .clock_support import freeze_clock
from .governance_support import identity, other_department_person
from .test_published_changes import issued
from .test_published_cover_batch import both, cover, cover_pool, harness, stage
from .test_reason_stays_with_its_person import send
from .test_timeline_data import actor_for
from .unit_seed import fast_publish, fast_shift, fast_workspace


def correction(duty, covering):
    seat = duty['participants'][0]
    return changes.WorkedDutyCorrection(kind='worked_duty', shift_id=duty['id'], assignment_id=seat['id'],
        person_id=seat['person_id'], covering_id=covering, start=aware(duty['start']), end=aware(duty['end']))


def after_duty(h, monkeypatch, duty):
    # New sessions after the outage. The clients that issued the rota can have expired.
    for client in h.clients.values():
        client.close()
    h.clients.clear()
    return freeze_clock(monkeypatch, aware(duty['end']) + timedelta(minutes=1))


@both
def test_worked_and_future_cover_share_one_review_and_retain_issued_evidence(h, monkeypatch):
    pub, (done, future) = issued(h)
    with transaction(h.app.state.engine) as db:
        original = db.get(m.Publication, pub).snapshot
    editor = identity(h, 'cover_editor', ['coordinator', 'approver'])
    now = after_duty(h, monkeypatch, done)
    old, _, actual = h.seed['people']
    result = stage(h, pub, [correction(done, actual), cover(future, old, absence_reason='')], role='cover_editor')
    worked, planned = result['changes']
    assert worked['correction_kind'] == 'worked_duty' and 'correction_kind' not in planned
    assert not worked['records_absence'] and worked['status'] == planned['status'] == 'draft'
    assert aware(worked['created_at']) == now and worked['actor_id'] == editor
    with transaction(h.app.state.engine) as db:
        row = changes.change_list(db, pub)
        entry, = db.scalars(select(m.DefinitionHistory).where(m.DefinitionHistory.object_id == row.id))
        recorded = entry.snapshot['changes'][0]
        assert entry.actor_id == editor and recorded['correction_kind'] == 'worked_duty'
        assert recorded['before'][0]['participants'][0]['person_id'] == old
        assert recorded['after'][0]['participants'][0]['person_id'] == actual
        assert aware(recorded['after'][0]['participants'][0]['source_at']) == now
    sent = send(h, pub, result)['workspace']
    review = h.get('approver', '/api/workspaces/' + sent['id'])['change_diff']['sessions']
    assert len(review) == 2
    reasons = {s['before']['id']: s['changes'][0] for s in review}
    assert reasons[done['id']]['correction_kind'] == 'worked_duty'
    assert reasons[done['id']]['assignment_id'] == done['participants'][0]['id']
    assert 'correction_kind' not in reasons[future['id']]
    assert h.lifecycle(sent, 'approve', 'cover_editor', status=403)['error']['code'] == 'SELF_APPROVAL'
    approved = h.lifecycle(sent, 'approve', 'approver')['workspace']
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Publication, pub).current
        assert db.get(m.Publication, pub).snapshot == original
    final = h.lifecycle(approved, 'publish')
    with transaction(h.app.state.engine) as db:
        previous, current = db.get(m.Publication, pub), db.get(m.Publication, final['publication_id'])
        assert previous.snapshot == original and not previous.current
        assert current.current and current.supersedes_id == pub and aware(current.created_at) == now
        assert [s['participants'][0]['person_id'] for s in current.snapshot['shifts']] == [actual, old]
        assert not db.scalar(select(m.Availability.id).where(m.Availability.kind == 'actual_absence'))
        assert changes.change_list(db, pub).changes[0]['status'] == 'published'


def test_only_explicit_completed_whole_duty_for_the_issued_person_is_accepted(h, monkeypatch):
    pub, (done, later) = issued(h)
    person = h.seed['people'][2]
    outside = other_department_person(h)
    worked = correction(done, person)
    for instant in ('start', 'end'):
        freeze_clock(monkeypatch, aware(done[instant]) - timedelta(seconds=1))
        with pytest.raises(Problem) as exc:
            stage(h, pub, [worked])
        assert exc.value.code == 'INVALID_CHANGE'
    after_duty(h, monkeypatch, done)
    for field, value, code in (
        ('person_id', h.seed['people'][1], 'CHANGE_ASSIGNMENT_CHANGED'),
        ('assignment_id', later['participants'][0]['id'], 'CHANGE_ASSIGNMENT_CHANGED'),
        ('shift_id', m.uid(), 'NOT_FOUND'),
        ('covering_id', outside, 'NOT_FOUND'),
        ('covering_id', worked.person_id, 'INVALID_CHANGE'),
        ('start', worked.start + timedelta(minutes=1), 'PARTIAL_DUTY'),
        ('end', worked.end - timedelta(seconds=1), 'PARTIAL_DUTY'),
    ):
        with pytest.raises(Problem) as exc:
            stage(h, pub, [worked.model_copy(update={field: value})])
        assert exc.value.code == code
    with pytest.raises(Problem) as exc:
        stage(h, pub, [worked], role='staff')
    assert exc.value.code == 'FORBIDDEN'
    with pytest.raises(Problem) as exc:
        stage(h, pub, [worked, worked])
    assert exc.value.code == 'INVALID_CHANGE'
    normal = cover(done, person, absence_reason='')
    with pytest.raises(Problem) as exc:
        stage(h, pub, [normal])
    assert exc.value.code == 'NOT_FOUND'
    rejected = h.command('coordinator', 'publication.change', normal.model_dump(), target=pub, status=404)
    assert rejected['error']['code'] == 'NOT_FOUND'
    with transaction(h.app.state.engine) as db:
        with pytest.raises(Problem) as exc:
            swaps.assignment(db, db.get(m.Publication, pub), worked.assignment_id, worked.person_id)
        assert exc.value.code == 'SWAP_ALREADY_STARTED'
        assert changes.change_list(db, pub) is None


def test_foreign_coordinator_and_cover_are_out_of_scope(h, monkeypatch):
    from types import SimpleNamespace
    from .test_organisation_isolation import second_organisation

    pub, (done, _) = issued(h)
    after_duty(h, monkeypatch, done)
    with transaction(h.app.state.engine, write=True) as db:
        other = second_organisation(db, db.get(m.Identity, h.seed['identities']['staff']).password_hash)
        foreign = actor_for(SimpleNamespace(seed=other), db, 'b_coordinator')
        for actor, covering in ((foreign, h.seed['people'][2]), (actor_for(h, db), other['people'][0])):
            with pytest.raises(Problem) as exc:
                changes.stage_cover_batch(db, actor, pub, [correction(done, covering)], expected_revision=None)
            assert exc.value.code == 'NOT_FOUND'
        assert changes.change_list(db, pub) is None


def test_do_not_infer_a_whole_assignment_or_a_handover_from_an_issued_seat():
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    seat = dict(id=m.uid(), person_id=m.uid(), start=start, end=end, fixed=False)
    duty = dict(id=m.uid(), start=start, end=end, locked=False, participants=[seat])
    worked = correction(duty, m.uid())
    changes._require_worked_duty(worked, duty, aware(end))
    for amended, code in (
        ({'locked': True}, 'ASSIGNMENT_LOCKED'),
        ({'closed': True}, 'ASSIGNMENT_LOCKED'),
        ({'cancelled': True}, 'ASSIGNMENT_LOCKED'),
        ({'participants': [seat, seat]}, 'CHANGE_ASSIGNMENT_CHANGED'),
        ({'participants': [dict(seat, fixed=True)]}, 'ASSIGNMENT_LOCKED'),
        ({'participants': [dict(seat, start='2026-10-04T09:00:00+02:00')]}, 'PARTIAL_DUTY'),
        ({'participants': [dict(seat, segments=[dict(start=start, end='2026-10-04T10:00:00+02:00')])]}, 'PARTIAL_DUTY'),
        ({'participants': [dict(seat, team_lead=True)]}, 'HANDOVER_REQUIRED'),
        ({'participants': [dict(seat, supervisor_person_id=m.uid())]}, 'HANDOVER_REQUIRED'),
    ):
        with pytest.raises(Problem) as exc:
            changes._require_worked_duty(worked, {**duty, **amended}, aware(end))
        assert exc.value.code == code


def overnight(h, *, tomorrow):
    rest = h.policy({'kind': 'min_rest', 'hours': 11})
    hours = h.policy({'kind': 'max_hours', 'window': 'week', 'hours': 8})
    night = fast_shift(h, fast_workspace(h, start='2026-10-05', end='2026-10-07'),
                       '2026-10-06T20:00:00+02:00', '2026-10-07T04:00:00+02:00')
    pub = fast_publish(h, night['workspace'])['publication_id']
    with transaction(h.app.state.engine) as db:
        duty, = db.get(m.Publication, pub).snapshot['shifts']
    if tomorrow:
        morning(h)
    return pub, duty, {('MIN_REST', rest['id']), ('MAX_HOURS', hours['id'])}


def morning(h):
    day = fast_shift(h, fast_workspace(h, start='2026-10-07', end='2026-10-09'),
                     '2026-10-07T08:00:00+02:00', '2026-10-07T12:00:00+02:00', people=[h.seed['people'][2]])
    return fast_publish(h, day['workspace'])['publication_id']


@both
def test_overnight_correction_checks_later_published_rota_and_rolls_back(h, monkeypatch):
    pub, night, rules = overnight(h, tomorrow=True)
    after_duty(h, monkeypatch, night)
    actual = h.seed['people'][2]
    with transaction(h.app.state.engine, write=True) as db:
        with pytest.raises(Problem) as exc:
            changes.stage_cover_batch(db, actor_for(h, db), pub, [correction(night, actual)], expected_revision=None)
        assert exc.value.code == 'VALIDATION_FAILED'
        assert {(f['code'], f['rule_id']) for f in exc.value.details['findings'] if f['person_id'] == actual} == rules
        assert changes.change_list(db, pub) is None
        assert not db.scalar(select(m.Workspace.id).where(m.Workspace.base_publication_id == pub))
        assert db.get(m.Publication, pub).snapshot['shifts'] == [night]


def test_publishing_rechecks_future_duties_added_since_approval(h, monkeypatch):
    pub, night, rules = overnight(h, tomorrow=False)
    after_duty(h, monkeypatch, night)
    actual = h.seed['people'][2]
    staged = stage(h, pub, [correction(night, actual)])
    sent = send(h, pub, staged)['workspace']
    approved = h.lifecycle(sent, 'approve', 'approver')['workspace']
    later = morning(h)
    failure = h.lifecycle(approved, 'publish', status=422)['error']
    assert failure['code'] == 'VALIDATION_FAILED'
    assert {(f['code'], f['rule_id']) for f in failure['details']['findings'] if f['person_id'] == actual} == rules
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Publication, pub).current and db.get(m.Publication, later).current
        assert db.get(m.Publication, pub).snapshot['shifts'] == [night]


def test_reopened_draft_cannot_present_a_different_person_as_the_confirmed_cover(h, monkeypatch):
    from .test_reason_stays_with_its_person import place

    pub, (done, _) = issued(h)
    after_duty(h, monkeypatch, done)
    staged = stage(h, pub, [correction(done, h.seed['people'][2])])
    sent = send(h, pub, staged)['workspace']
    returned = h.lifecycle(sent, 'reopen', 'approver')['workspace']
    duty = next(d for d in h.detail(returned)['shifts'] if d['lineage_id'] == done['id'])
    edited = place(h, returned, duty, h.seed['people'][1], None)
    refused = h.lifecycle(edited, 'submit', status=409)
    assert refused['error']['code'] == 'CHANGE_ASSIGNMENT_CHANGED'


def test_overtaken_correction_only_carries_to_the_same_unchanged_duty():
    from .test_carried_changes import REPLACE, carried, person, session

    issued_duty = session('s', person('ann', fixed=False))
    worked = {**REPLACE, 'correction_kind': 'worked_duty'}
    going, ended = carried([worked], [issued_duty], [issued_duty])
    assert not ended and going[0]['correction_kind'] == 'worked_duty'
    assert going[0]['after'][0]['participants'][0]['person_id'] == 'cy'
    for later, code in ((session('s', 'ann', 'dee'), 'correction_changed'),
                        (session('s', person('ann', fixed=True)), 'locked')):
        going, ended = carried([worked], [issued_duty], [later])
        assert not going and ended[0]['ended']['code'] == code
