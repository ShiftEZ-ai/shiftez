"""Stored checks, scoped proposals and publication across a change of extra-cover mode."""
from uuid import UUID

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import generation_reconciliation, planning
from packages.domain import candidate_evidence, cp_sat, solver_rules, validation
from packages.domain.time import aware
from tests.test_be18_command_latency import worker_up
from tests.test_generation_apply_scale import completed_proposal
from tests.test_handover_overlap import assert_stale_job_refused
from tests.test_scoped_job_inputs import apply
from tests.test_template_scheduler_audit import use_cp_sat
from tests.unit_seed import fast_publish, fast_shift, fast_workspace


def restrict_grant(h, extra_first):
    with transaction(h.app.state.engine, write=True) as db:
        grant = db.scalars(select(m.Eligibility).where(
            m.Eligibility.person_id == h.seed['people'][0], m.Eligibility.service_id == h.seed['services'][0])).one()
        grant.duty_mode = 'overtime' if extra_first else 'regular'
        grant.revision += 1
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1


def revisions(h, extra_first, old_first, *, amendment):
    """Give the earlier revision the earlier time and smaller ID, or reverse both independently of generated IDs."""
    person, other = h.seed['people'][:2]
    value = {'name': 'Synthetic duty', 'starts_on': '2020-01-01', 'definition': {
        'extra_cover': extra_first, 'extra_cover_unfilled': 'gap', 'requirements': [{'minimum': 1, 'maximum': 1}]}}
    old = h.configure('assignment_types', value)['record']
    h.policy({'kind': 'allocation_overtime'}, {'assignment_type_id': old['id']}, severity='advisory')
    days = ('04', '06') if old_first else ('06', '04')

    def times(day):
        return f'2026-10-{day}T08:00:00+02:00', f'2026-10-{day}T12:00:00+02:00'

    publication = None
    if amendment:
        original = fast_shift(h, fast_workspace(h), *times(days[0]), people=[other], typ=old['id'])
        publication = fast_publish(h, original['workspace'])['publication_id']
    new = h.configure('assignment_types', {**value, 'definition': {
        **value['definition'], 'extra_cover': not extra_first}}, old['id'], old['revision'])['record']
    workspace = fast_workspace(h, base=publication)
    # Seed exactly the two stored revisions left by a partial refresh. A clone keeps its published lineage.
    with transaction(h.app.state.engine, write=True) as db:
        def insert(typ, day, high):
            start, end = times(day)
            duty = m.Shift(id=str(UUID(int=(1 << 128) - 1 if high else 1)), workspace_id=workspace['id'],
                           start=aware(start), end=aware(end), type_snapshot=typ, type_revision=typ['revision'],
                           assignment_type_id=typ['id'], location_id=h.seed['locations'][0])
            db.add(duty)
            db.flush()
            db.add(m.ShiftService(shift_id=duty.id, service_id=h.seed['services'][0]))
            return duty

        if amendment:
            previous = db.scalars(select(m.Shift).where(m.Shift.workspace_id == workspace['id'])).one()
            # The amendment changes the holder too, so both duties need a live session check.
            db.scalars(select(m.Assignment).where(m.Assignment.shift_id == previous.id)).one().person_id = person
        else:
            previous = insert(old, days[0], not old_first)
            db.add(m.Assignment(shift_id=previous.id, person_id=person, start=previous.start, end=previous.end))
        selected = insert(new, days[1], old_first)
        assert (previous.id < selected.id) is old_first
        return workspace, previous.id, selected.id


def stored_places(h, workspace):
    with transaction(h.app.state.engine) as db:
        return set(db.execute(select(m.Assignment.shift_id, m.Assignment.person_id, m.Assignment.overtime)
                              .join(m.Shift).where(m.Shift.workspace_id == workspace['id'])).tuples())


def assert_refused(check, old, new):
    assert not check['valid']
    assert {f['shift_id'] for f in check['findings'] if f['code'] == 'NOT_ELIGIBLE'} == {new}
    assert not any(f['code'] == 'TYPE_VERSION_CHANGED' for f in check['findings'])
    assert {r['shift_id']: r['available_eligible'] for r in check['coverage']} == {old: 1, new: 0}


@pytest.mark.parametrize('extra_first', [False, True])
@pytest.mark.parametrize('old_first', [True, False])
@pytest.mark.parametrize('amendment', [False, True], ids=['reduced-draft', 'full-amendment'])
def test_apply_rechecks_mixed_revisions_and_keeps_the_original_booking(h, monkeypatch, extra_first, old_first, amendment):
    use_cp_sat(h)
    workspace, old, new = revisions(h, extra_first, old_first, amendment=amendment)
    restrict_grant(h, extra_first)
    person, other = h.seed['people'][:2]
    source = h.snapshot(workspace)
    target = next(s for s in source['shifts'] if s['id'] == new)
    assert stored_places(h, workspace) == {(old, person, False)}

    def proposal(pid):
        job = completed_proposal(h, workspace, [{'shift_id': new, 'participant': {
            'person_id': pid, 'start': target['start'], 'end': target['end'], 'overtime': False}}],
            session_ids=[new], generation_options={'mode': 'rebalance'})
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Job, job['id'])
            assert row.input_snapshot['compiler_version'] == solver_rules.COMPILER_VERSION
            row.result = {**row.result, 'algorithm_version': solver_rules.COMPILER_VERSION}
            return job, row.input_snapshot

    invalid, frozen = proposal(person)
    assert set(frozen['focus_ids']) == {old, new} and frozen['generation_session_ids'] == [new]
    if not amendment:
        # Exercise the real solver on the worker's frozen draft, independently of the injected bad proposal.
        generated = cp_sat.generate(frozen, 5, workers=1, deterministic=True)
        assert (generated['status'], generated['solver_status']) == ('candidate_with_gaps', 'OPTIMAL')
        assert not generated['removals']
        [addition] = generated['additions']
        booking = addition['participant']
        assert addition['shift_id'] == new
        if booking['person_id'] == person:
            assert extra_first and booking['overtime']
        assert not validation.qualification_failures(
            frozen, booking['person_id'], validation.booked_duty(target, booking),
            validation.effective_type_definition(frozen, target), aware(target['start']), aware(target['end']))
        worker_up(h)

    paths = []
    original = generation_reconciliation.reconcile

    def observe(*args, **kwargs):
        result = original(*args, **kwargs)
        paths.append(result['validation'].get('scope'))
        return result

    monkeypatch.setattr(generation_reconciliation, 'reconcile', observe)
    reply = apply(h, workspace, invalid)
    assert paths and set(paths) == ({None} if amendment else {'command_changes'})
    receipt = reply['reconciliation']
    assert reply['proposal_retained'] and receipt['status'] == 'unresolved'
    assert receipt['addition_indexes'] == receipt['removal_indexes'] == []
    [conflict] = receipt['conflicting_placements']
    assert conflict['code'] == 'MANDATORY_CONFLICT'
    assert ('NOT_ELIGIBLE', new) in {(f['code'], f['shift_id']) for f in conflict['findings']}
    assert stored_places(h, workspace) == {(old, person, False)}
    valid, _ = proposal(other)
    applied = apply(h, workspace, valid)
    assert applied['reconciliation']['status'] == 'applied'
    assert stored_places(h, workspace) == {(old, person, False), (new, other, False)}
    if amendment:
        with transaction(h.app.state.engine) as db:
            check, _ = planning.review_gate_check(db, db.get(m.Workspace, workspace['id']))
            assert check['valid'] and check['scope'] == 'published_changes'
            assert {r['shift_id']: r['available_eligible'] for r in check['coverage']} == {old: 1, new: 1}


def place_regular(h, new):
    with transaction(h.app.state.engine, write=True) as db:
        duty = db.get(m.Shift, new)
        db.add(m.Assignment(shift_id=new, person_id=h.seed['people'][0], start=duty.start, end=duty.end))


@pytest.mark.parametrize('extra_first', [False, True])
@pytest.mark.parametrize('old_first', [True, False])
def test_amendment_cannot_publish_after_losing_one_mode(h, extra_first, old_first):
    workspace, old, new = revisions(h, extra_first, old_first, amendment=True)
    place_regular(h, new)
    submitted = h.lifecycle(workspace, 'submit')['workspace']
    approved = h.lifecycle(submitted, 'approve', 'approver')['workspace']
    restrict_grant(h, extra_first)
    error = h.lifecycle(approved, 'publish', status=422)['error']
    assert error['code'] == 'VALIDATION_FAILED'
    assert_refused(error['details'], old, new)
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Workspace, workspace['id']).status == 'approved'
        assert db.scalar(select(m.Publication.id).where(m.Publication.workspace_id == workspace['id'])) is None
        assert db.get(m.Publication, workspace['base_publication_id']).current


def test_stored_pre_fix_amendment_is_rechecked_at_submit(h, monkeypatch):
    workspace, old, new = revisions(h, True, True, amendment=True)
    place_regular(h, new)
    restrict_grant(h, True)
    setup = validation._qualification_setup

    def old_setup(data, duty, definition):
        return setup(data, duty, {**definition, 'extra_cover': False})

    with monkeypatch.context() as before:
        before.setattr(validation, 'ENGINE_VERSION', 'manual-core-132')
        for module in (validation, candidate_evidence):
            before.setattr(module, '_qualification_setup', old_setup)
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Workspace, workspace['id'])
            stored = planning.revalidate(db, row, current_mandatory=True)
            assert stored['valid'] and stored['engine_version'] == 'manual-core-132'
            assert {r['shift_id']: r['available_eligible'] for r in stored['coverage']} == {old: 1, new: 1}
    error = h.lifecycle(workspace, 'submit', status=422)['error']
    assert error['code'] == 'VALIDATION_FAILED' and error['details']['engine_version'] == validation.ENGINE_VERSION
    assert_refused(error['details'], old, new)


@pytest.mark.parametrize('previous', ['cp-sat-130', 'bounded-greedy-101'])
def test_apply_refuses_pre_fix_scheduler_and_accepts_current_one(h, previous):
    assert_stale_job_refused(h, previous)


@pytest.mark.parametrize('keep_overtime', [False, True])
def test_unchanged_amendment_retains_only_authorized_overtime_coverage(h, keep_overtime):
    person = h.seed['people'][0]
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    h.policy({'kind': 'allocation_overtime'}, {'person_id': person}, severity='advisory')
    original = fast_shift(h, fast_workspace(h), start, end, people=[{
        'person_id': person, 'start': start, 'end': end, 'overtime': True}])
    publication = fast_publish(h, original['workspace'])['publication_id']
    workspace = fast_workspace(h, base=publication)
    restrict_grant(h, keep_overtime)
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, workspace['id'])
        check, data = planning.review_gate_check(db, row)
        [sid] = data['focus_ids']
        assert check['scope'] == 'published_changes'
        assert {r['shift_id']: r['available_eligible'] for r in check['coverage']} == {sid: int(keep_overtime)}
        refused = {f['shift_id'] for f in check['findings'] if f['code'] == 'NOT_ELIGIBLE'}
        assert refused == (set() if keep_overtime else {sid})
