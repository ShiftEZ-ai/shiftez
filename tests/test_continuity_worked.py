"""A returned sheet can propose who actually worked a completed duty, subject to explicit review."""
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from packages.domain.time import aware

from . import test_continuity_api as api
from .clock_support import freeze_clock
from .test_continuity_api import download, edited, preview
from .test_continuity_stage import KIND, stage, untouched
from .test_reason_stays_with_its_person import send

pool, issued = api.pool, api.issued
WORKED = {'row': 2, 'decision': 'worked_duty'}
FUTURE = {'row': 3, 'decision': 'not_absent'}


def at(h, monkeypatch, moment):
    for client in h.clients.values():
        client.close()
    h.clients.clear()
    freeze_clock(monkeypatch, moment)


def both(h, source):
    return edited(download(h, source), H2='Th', I2='Replace', H3='Th', I3='Replace')


def approve(h, candidate, ids, *, status=200, key=None):
    return h.command('approver', 'workspace.approve', {'worked_duty_ids': ids},
                     candidate['id'], candidate['revision'], status=status, key=key, hydrate_validation=False)


def test_elapsed_publication_requires_the_exact_worked_duties_at_every_boundary(issued, monkeypatch):
    h, source, _ = issued
    with transaction(h.app.state.engine) as db:
        original = db.get(m.Publication, source['id']).snapshot
    data = both(h, source)
    early = preview(h, data)
    at(h, monkeypatch, aware(source['in_force_until'] + 'T12:00:00+00:00'))
    review = preview(h, data)
    assert not review['held'] and not review['issues']
    assert [(r['row'], r['timing'], r['required_decision'], r['correction_kind'], r['code'])
            for r in review['changed']] == [(n, 'ended', 'worked_duty', 'worked_duty', 'worked_duty') for n in (2, 3)]
    rows = [WORKED, {**WORKED, 'row': 3}]
    assert stage(h, data, early, rows, status=409)['code'] == 'CONTINUITY_STALE'
    key = str(uuid4())
    result = stage(h, data, review, rows, key=key)
    ids = [c['id'] for c in result['changes']]
    assert len(ids) == 2 and all(c['correction_kind'] == 'worked_duty' and not c['records_absence']
                                and 'absence_reason' not in c for c in result['changes'])
    assert stage(h, data, review, rows, key=key) == result == h.get('coordinator', '/api/commands/' + key)['result']
    assert stage(h, data, review, [WORKED, FUTURE], key=key, status=409)['code'] == 'IDEMPOTENCY_CONFLICT'
    assert stage(h, data, review, rows, status=409)['code'] == 'CONTINUITY_STALE'
    assert all(r['correction_kind'] == 'worked_duty' for r in preview(h, data)['held'])
    candidate = send(h, source['id'], result)['workspace']
    diff = h.get('approver', '/api/workspaces/' + candidate['id'])['change_diff']
    changes = [s.PublicationReviewChange.model_validate(c) for r in diff['sessions'] for c in r['changes']]
    assert {c.id for c in changes} == set(ids)
    assert all(c.correction_kind == 'worked_duty' and c.person_id == h.seed['people'][2]
               and c.records_absence is False for c in changes)
    assert h.lifecycle(candidate, 'approve', 'approver', status=409)['error']['code'] == 'WORKED_DUTY_REVIEW_REQUIRED'
    for wrong in ([], ids[:1], ids * 2, [ids[0], ids[0]], [ids[0], m.uid()]):
        assert approve(h, candidate, wrong, status=409)['error']['code'] == 'WORKED_DUTY_REVIEW_REQUIRED'
    with transaction(h.app.state.engine) as db:
        assert not db.scalar(select(m.ReviewDecision.id).where(m.ReviewDecision.workspace_id == candidate['id']))
    key = str(uuid4())
    approved = approve(h, candidate, ids[::-1], key=key)
    assert approve(h, candidate, ids[::-1], key=key)['workspace'] == approved['workspace']
    published = h.lifecycle(approved['workspace'], 'publish')
    repeat = preview(h, data)
    assert repeat['target']['id'] == published['publication_id'] and not repeat['changed']
    assert [(r['row'], r['correction_kind']) for r in repeat['recorded']] == [(2, 'worked_duty'), (3, 'worked_duty')]
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Publication, source['id']).snapshot == original
        final = db.get(m.Publication, published['publication_id'])
        assert all(r['participants'][0]['person_id'] == h.seed['people'][2] for r in final.snapshot['shifts'])
        assert not db.scalar(select(m.Availability.id).where(m.Availability.kind == 'actual_absence'))
        for action, target in ((KIND, source['id']), ('workspace.approve', candidate['id'])):
            event, = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == action, m.AuditEvent.target_id == target))
            assert sorted(event.detail['worked_duty_ids']) == sorted(ids)


def test_mixed_review_can_be_returned_and_undone_without_relabelling_a_sibling(issued, monkeypatch):
    h, source, shifts = issued
    at(h, monkeypatch, aware(shifts[0]['end']))
    data = both(h, source)
    review = preview(h, data)
    assert [(r['timing'], r['required_decision']) for r in review['changed']] == [
        ('ended', 'worked_duty'), ('future', 'absence_or_not_absent')]
    result = stage(h, data, review, [WORKED, FUTURE])
    worked, ordinary = result['changes']
    assert worked['correction_kind'] == 'worked_duty' and 'correction_kind' not in ordinary
    candidate = send(h, source['id'], result)['workspace']
    assert approve(h, candidate, [ordinary['id']], status=409)['error']['code'] == 'WORKED_DUTY_REVIEW_REQUIRED'
    h.lifecycle(candidate, 'reopen', 'approver')
    pending = h.get('coordinator', f"/api/publications/{source['id']}/pending-changes")
    restored = h.command('coordinator', 'publication.changes.withdraw', {'reason': 'Check the corrected duty'},
                         source['id'], pending['workspace']['revision'])
    undone = h.command('coordinator', 'publication.change.undo', {'change_id': worked['id'], 'reason': 'Undo correction'},
                       source['id'], restored['workspace']['revision'])
    assert [(c['id'], c['status']) for c in undone['changes']] == [(worked['id'], 'withdrawn'), (ordinary['id'], 'draft')]
    future_only = send(h, source['id'], undone)['workspace']
    assert approve(h, future_only, [worked['id']], status=409)['error']['code'] == 'WORKED_DUTY_REVIEW_REQUIRED'
    assert h.lifecycle(future_only, 'approve', 'approver')['workspace']['status'] == 'approved'


def test_only_explicit_whole_duty_confirmation_is_valid_for_the_current_time_and_tenant(issued, monkeypatch):
    from .test_organisation_isolation import second_organisation

    h, source, shifts = issued
    data = both(h, source)
    at(h, monkeypatch, aware(shifts[0]['end']) - timedelta(seconds=1))
    active = preview(h, data)
    assert [(r['row'], r['code']) for r in active['held']] == [(2, 'in_progress')]
    assert stage(h, data, active, [WORKED], status=422)['code'] == 'CONTINUITY_SELECTION'
    at(h, monkeypatch, aware(shifts[0]['end']))
    review = preview(h, data)
    assert stage(h, data, active, [WORKED], status=409)['code'] == 'CONTINUITY_STALE'
    for choice in ({'row': 2}, {'row': 2, 'decision': 'sick'}, {'row': 2, 'decision': 'not_absent'}):
        assert stage(h, data, review, [choice, FUTURE], status=422)['code'] == 'WORKED_DUTY_REQUIRED'
    assert stage(h, data, review, [{**WORKED, 'row': 3}], status=422)['code'] == 'CONTINUITY_SELECTION'
    assert stage(h, data, review, [WORKED], role='staff', status=403)['code'] == 'FORBIDDEN'
    with transaction(h.app.state.engine, write=True) as db:
        second_organisation(db, db.get(m.Identity, h.seed['identities']['staff']).password_hash)
    assert stage(h, data, review, [WORKED], role='b_coordinator', status=404)['code'] == 'NOT_FOUND'
    for edit in ({'I2': 'Absent'}, {'H2': 'Th', 'I2': 'Extra'},
                 {'H2': 'Second', 'I2': 'Replace', 'H3': 'First', 'I3': 'Replace'}):
        file = edited(download(h, source), **edit)
        held = preview(h, file)
        assert not held['changed'] and all(r['required_decision'] is None for r in held['held'])
        assert stage(h, file, held, [WORKED], status=422)['code'] == 'CONTINUITY_SELECTION'
    untouched(h, source, shifts)


def test_live_safety_changes_hold_the_correction_without_losing_independent_cover(issued, monkeypatch):
    h, source, shifts = issued
    data = both(h, source)
    at(h, monkeypatch, aware(shifts[0]['end']))
    review = preview(h, data)
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Availability(department_id=h.seed['department_id'], person_id=h.seed['people'][2],
            start=aware(shifts[0]['start']), end=aware(shifts[0]['end']), kind='actual_absence',
            private_reason='Synthetic private note', recorded_by=h.seed['identities']['coordinator']))
        db.get(m.Organisation, h.seed['organisation_id']).availability_revision += 1
    assert stage(h, data, review, [WORKED, FUTURE], status=409)['code'] == 'CONTINUITY_STALE'
    current = preview(h, data)
    assert [(r['row'], r['code'], r['required_decision']) for r in current['held']] == [(2, 'cover_ineligible', None)]
    assert 'Synthetic private note' not in str(current)
    assert stage(h, data, current, [WORKED, FUTURE], status=422)['code'] == 'CONTINUITY_SELECTION'
    untouched(h, source, shifts)
    assert stage(h, data, current, [FUTURE])['held_rows'] == [2]


def test_completed_duties_that_together_break_mandatory_rest_are_held(issued, monkeypatch):
    h, source, shifts = issued
    h.policy({'kind': 'min_rest', 'hours': 24}, {})
    data = both(h, source)
    at(h, monkeypatch, aware(shifts[1]['end']))
    review = preview(h, data)
    assert [(r['row'], r['code']) for r in review['held']] == [(2, 'worked_duty_unsafe'), (3, 'worked_duty_unsafe')]
    assert stage(h, data, review, [WORKED], status=422)['code'] == 'CONTINUITY_SELECTION'
    untouched(h, source, shifts)


def test_split_duties_locked_places_and_handovers_never_offer_a_confirmation():
    from apps.api.services.continuity import _worked_duties
    from .test_continuity import edit, one, session, with_place

    person, worker = m.uid(), m.uid()
    duty = with_place(session(m.uid(), person), person, id=m.uid(), fixed=False)
    end = aware(duty['end'])
    for fields, reason in (
        ({'segments': [{'start': duty['start'], 'end': duty['end']}]}, 'partial_duty'),
        ({'start': (end - timedelta(hours=1)).isoformat()}, 'partial_duty'),
        ({'fixed': True}, 'session_locked'),
        ({'team_lead': True}, 'handover_required'),
        ({'supervisor_person_id': m.uid()}, 'handover_required'),
    ):
        issued = with_place(duty, person, **fields)
        row = edit(2, 'replace', issued, person, worker)
        proposal = one(issued, [issued], row, now=end)
        (held,), confirmations = _worked_duties([proposal], [issued], {row.reference: row}, end)
        assert (held.status, held.code) == ('blocked', reason) and confirmations == {}
