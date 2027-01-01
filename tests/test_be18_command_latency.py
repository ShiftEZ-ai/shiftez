"""Scoped command checks never authorize a whole rota; the worker stores canonical complete evidence."""
import copy
import logging

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import planning
from apps.worker import main as worker
from apps.worker.main import process_one
from packages.domain import proposal_reconciliation, rota_summary, score
from packages.domain.validation import evaluate
from packages.domain.validation_scope import assignment_scope, evaluate_assignments
from packages.contracts.schemas import ParticipantInput
from .clock_support import freeze_clock
from .test_be_wave4_draft_actions import edit_command, post
from .test_resources_calendars import pool, typ
from .test_scoped_job_inputs import proposal, apply, h_assignments
from .test_writer_preparation import writer_evaluations  # noqa: F401


def worker_up(h):
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.WorkerHeartbeat(worker_id='be18-test-worker', started_at=m.now(), last_seen_at=m.now()))


def test_push_only_pass_does_not_defer_participant_check(h, monkeypatch, tmp_path):
    monkeypatch.setattr(worker, 'ALIVE_FILE', str(tmp_path / 'worker-alive'))
    monkeypatch.setattr(worker, '_beat', {})
    worker.process_push_one(h.app.state.engine, h.settings, record_worker_heartbeat=False)
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.WorkerHeartbeat.worker_id)) is None
        assert not planning.background_checks_available(db)
    w = h.refresh_draft_baseline(h.workspace())
    w = h.shift(w, typ=optional_type(h))['workspace']
    shift = h.detail(w)['shifts'][0]
    result = edit(h, w, shift, [])
    assert result['workspace']['validation'].get('scope') != 'command_changes'
    summary = h.get('coordinator', f'/api/workspaces/{w["id"]}/summary')
    assert summary['worker_liveness'] == 'never_seen'
    assert summary['worker_heartbeat_max_age_seconds'] == h.settings.worker_heartbeat_max_age_seconds
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.Job.id).where(m.Job.workspace_id == w['id'], m.Job.kind == 'validation')) is None


def optional_type(h):
    return h.configure('assignment_types', {'name': 'Optional attendance',
        'starts_on': '2020-01-01', 'definition': {'requirements': []}})['record']['id']


def edit(h, workspace, shift, participants, **kwargs):
    payload = {key: shift[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')}
    payload.update(workspace_id=workspace['id'], shift_id=shift['id'], participants=[
        ParticipantInput.model_validate({key: p[key] for key in ParticipantInput.model_fields if key in p}).model_dump(mode='json')
        for p in participants])
    return h.command('coordinator', 'shift.update', payload, revision=workspace['revision'], **kwargs)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_edit_queues_coalesced_check_and_worker_stores_exact_complete_result(h, monkeypatch, caplog):
    freeze_clock(monkeypatch)
    w = h.workspace()
    typ = optional_type(h)
    w = h.refresh_draft_baseline(w)
    w = h.shift(w, typ=typ)['workspace']
    shift = h.detail(w)['shifts'][0]
    worker_up(h)
    from apps.api.services import jobs
    queued, queue_validation = [], jobs.queue_validation
    def queue_once(db, *args, **kwargs):
        preparation = db.info.get('_planning_preparation')
        assert preparation is None or preparation['replay']
        queued.append(args[1].id)
        return queue_validation(db, *args, **kwargs)
    monkeypatch.setattr(jobs, 'queue_validation', queue_once)
    def no_empty_pairing(*args):
        pytest.fail('An empty assignment edit has no supervisor pairs to name')
    monkeypatch.setattr(planning, 'name_attached_supervisors', no_empty_pairing)

    def no_display_check(*args, **kwargs):
        pytest.fail('A pending assignment reply must leave display work to its check job')

    with monkeypatch.context() as patch:
        patch.setattr(rota_summary, 'rota_summary', no_display_check)
        patch.setattr(rota_summary, 'fix_list_context', no_display_check)
        patch.setattr(score, 'schedule_score', no_display_check)
        result = post(h, edit_command(w, shift, []))
    assert result['health']['checked'] is False and 'fix_list' not in result
    assert result['health']['summary']['fix_list']['summary']['stale'] is True
    assert not result['delta'].get('summary_counts')
    assert not result['fix_list_delta']['causes']
    assert queued == [w['id']]
    w = result['workspace']
    refused = h.command('coordinator', 'workspace.submit', {'reason': 'Submit draft'}, w['id'], w['revision'], status=409)
    assert refused['error']['code'] == 'CHECK_NOT_CURRENT'
    from apps.api.services import rota_summary as reader_summary
    with monkeypatch.context() as patch:
        patch.setattr(reader_summary, 'evaluate', no_display_check)
        assert not h.detail(w)['workspace']['validation'].get('score')
    summary = h.get('coordinator', f'/api/workspaces/{w["id"]}/summary')
    assert summary['worker_liveness'] == 'running'
    assert summary['worker_heartbeat_max_age_seconds'] == h.settings.worker_heartbeat_max_age_seconds
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, w['id'])
        assert row.validation['scope'] == 'command_changes'
        assert row.validation['stale_since'] == m.now().isoformat()
        assert row.validation['fingerprint'] != h.snapshot(w)['fingerprint']
        assert 'score' not in row.validation
        job = db.scalar(select(m.Job).where(m.Job.workspace_id == w['id'], m.Job.kind == 'validation'))
        job_id = job.id
        assert job.status == 'queued'
        expected = planning.revalidate(db, row, store=False, include_internal=True)
    same = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'validation'},
                     revision=w['revision'])['job']
    assert same['id'] == job_id
    assert h.get('coordinator', f'/api/workspaces/{w["id"]}/summary')['fix_list']['summary']['checking']
    with caplog.at_level(logging.INFO, logger=worker.log.name):
        assert process_one(h.app.state.engine)
    [settled] = [row for row in caplog.records if row.message == 'job_finished' and getattr(row, 'job_id', None) == job_id]
    assert settled.settle_ms >= 0
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, w['id'])
        assert row.validation == expected
        assert not row.validation.get('scope') and 'stale_since' not in row.validation
        assert row.revision == w['revision']
        assert db.get(m.Job, job_id).status == 'succeeded'


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_pending_assignment_coverage_matches_reply_on_schedule_read(h):
    w = h.workspace()
    for day in (5, 6):
        w = h.shift(w, f'2026-10-0{day}T08:00:00Z', f'2026-10-0{day}T12:00:00Z', people=[])['workspace']
    w = h.lifecycle(w, 'validate')['workspace']
    path = f'/api/workspaces/{w["id"]}?view=schedule'
    before = h.get('coordinator', path)
    shifts = before['shifts']
    settled = before['workspace']['validation']

    def open_places(rows):
        return {row['shift_id']: row['places_open'] for row in rows}

    expected = {shift['id']: 1 for shift in shifts}
    assert open_places(settled['coverage']) == expected
    worker_up(h)
    for shift in shifts:
        participant = {'person_id': h.seed['people'][0], 'start': shift['start'], 'end': shift['end']}
        saved = edit(h, w, shift, [participant])
        w = saved['workspace']
        expected[shift['id']] = 0
        delta = open_places(saved['delta']['coverage']['items'])
        assert delta[shift['id']] == 0
        assert delta == {shift_id: expected[shift_id] for shift_id in delta}
        current = h.get('coordinator', path)
        pending = current['workspace']['validation']
        assert open_places(pending['coverage']) == expected
        assert pending['findings'] == settled['findings']
        assert pending['fingerprint'] == settled['fingerprint']
        assert pending['scope'] == 'command_changes' and 'score' not in pending
        assert current['workspace']['validation_current'] is False

    with transaction(h.app.state.engine) as db:
        held = db.get(m.Workspace, w['id']).validation
        assert open_places(held['coverage']) == open_places(settled['coverage'])
    assert process_one(h.app.state.engine)
    final = h.get('coordinator', path)['workspace']
    assert final['validation_current'] is True
    assert open_places(final['validation']['coverage']) == expected
    assert not final['validation'].get('scope')


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('filled, earlier_edit', [
    (False, False), (True, False), (False, True),
], ids=['add', 'remove', 'unrelated-edit'])
def test_pending_assignment_undo_invalidates_affected_coverage(h, monkeypatch, filled, earlier_edit):
    freeze_clock(monkeypatch)
    w = h.workspace()
    if earlier_edit:
        w = h.shift(w, '2026-10-05T08:00:00Z', '2026-10-05T12:00:00Z', people=[])['workspace']
    person = h.seed['people'][0]
    w = h.shift(w, '2026-10-06T08:00:00Z', '2026-10-06T12:00:00Z', people=[person] if filled else [])['workspace']
    w = h.lifecycle(w, 'validate')['workspace']
    base = f'/api/workspaces/{w["id"]}'
    schedule = f'{base}?view=schedule'
    window = f'{base}/parts?part=validation&start=2026-10-04&end=2026-10-11'
    shifts = h.get('coordinator', schedule)['shifts']

    def assign(shift):
        participant = {'person_id': person, 'start': shift['start'], 'end': shift['end']}
        return edit(h, w, shift, [participant])

    def open_places(rows):
        return {row['shift_id']: row['places_open'] for row in rows}

    worker_up(h)
    if earlier_edit:
        w = assign(shifts[0])['workspace']
    target = shifts[-1]
    target_id = target['id']
    saved = edit(h, w, target, []) if filled else assign(target)
    assert open_places(saved['delta']['coverage']['items'])[target_id] == int(filled)

    w = saved['workspace']
    undone = h.command('coordinator', 'workspace.undo', {'reason': 'Restore the previous assignment'},
                       w['id'], w['revision'])
    w = undone['workspace']
    current = h.get('coordinator', schedule)
    check = current['workspace']['validation']
    expected = {shift['id']: 0 for shift in shifts[:-1]}
    expected[target_id] = int(not filled)
    delta = open_places(undone['delta']['coverage']['items'])
    assert (delta.get(target_id), open_places(check['coverage']), open_places(h.get('coordinator', window)['coverage'])) == (
        expected[target_id], expected, expected)
    assert delta == {shift_id: expected[shift_id] for shift_id in delta}
    assert check['scope'] == 'command_changes'
    assert current['workspace']['validation_current'] is False

    redone = h.command('coordinator', 'workspace.redo', {'reason': 'Reapply the assignment'},
                       w['id'], w['revision'])
    assert redone['validation']['scope'] == 'command_changes'
    assert process_one(h.app.state.engine)
    settled = h.get('coordinator', schedule)['workspace']
    expected[target_id] = int(filled)
    assert open_places(settled['validation']['coverage']) == expected
    assert settled['validation_current'] is True


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_waiting_session_is_counted_only_when_its_places_are_from_after_the_change(h, monkeypatch):
    """The page shows open places beside the clock from these sessions alone; on every other waiting session the
    coverage is the old check's. Whatever is counted equals what the finished check then finds."""
    freeze_clock(monkeypatch)
    h.policy({'kind': 'minimum_cover', 'minimum': 2, 'aggregation': 'service_group'},
             {'service_ids': [h.seed['services'][1]]})
    w = h.workspace()
    # Two on days of their own, and two at the same time that share the cover of their service.
    for day, service in (('05', 0), ('06', 0), ('07', 1), ('07', 1)):
        w = h.shift(w, f'2026-10-{day}T08:00:00Z', f'2026-10-{day}T12:00:00Z', people=[], service=service)['workspace']
    w = h.lifecycle(w, 'validate')['workspace']
    path = f'/api/workspaces/{w["id"]}'
    first, second, shares, peer = h.get('coordinator', f'{path}?view=schedule')['shifts']
    person = h.seed['people'][0]
    worker_up(h)

    def open_places(rows):
        return {row['shift_id']: row['places_open'] for row in rows}

    def state(reply=None):
        """Counted sessions, the same in every answer, each with the open places a complete check finds now."""
        schedule = h.get('coordinator', f'{path}?view=schedule')['workspace']['validation']
        compact = h.get('coordinator', f'{path}?view=compact')['workspace']['validation']
        counted = schedule['counted_shift_ids']
        assert compact['counted_shift_ids'] == counted and set(counted) <= set(schedule['stale_shift_ids'])
        if reply:
            assert reply['validation']['counted_shift_ids'] == counted
        with transaction(h.app.state.engine) as db:
            now = open_places(planning.revalidate(db, db.get(m.Workspace, w['id']), store=False)['coverage'])
        shown = open_places(schedule['coverage'])
        assert {sid: shown[sid] for sid in counted} == {sid: now[sid] for sid in counted}
        return set(counted), set(schedule['stale_shift_ids']), shown

    def assign(shift, *people):
        nonlocal w
        saved = edit(h, w, shift, [{'person_id': p, 'start': shift['start'], 'end': shift['end']} for p in people])
        w = saved['workspace']
        return state(saved)

    def step(kind):
        nonlocal w
        saved = h.command('coordinator', f'workspace.{kind}', {'reason': 'Try it again'}, w['id'], w['revision'])
        w = saved['workspace']
        return state(saved)

    counted, waiting, shown = assign(first, person)
    assert counted == waiting == {first['id']} and shown[first['id']] == 0
    counted, waiting, shown = assign(second, person)  # a second edit before the check answered
    assert counted == waiting == {first['id'], second['id']} and shown[second['id']] == 0
    counted, waiting, shown = assign(first)  # taken off again
    assert counted == waiting == {first['id'], second['id']} and shown[first['id']] == 1
    for kind in ('undo', 'redo'):
        counted, waiting, _ = step(kind)
        assert first['id'] not in counted and second['id'] in counted and waiting == {first['id'], second['id']}, kind
    counted, waiting, _ = assign(shares, person)
    # The session that only shares their cover is counted again with this save, so its places hold too (`state`).
    assert {shares['id'], peer['id']} <= waiting & counted
    # A rule or a catalogue changed after the edits: nothing counted before it holds.
    h.configure('assignment_types', {'name': 'Added later', 'starts_on': '2020-01-01', 'definition': {'requirements': []}})
    counted, waiting, _ = state()
    assert not counted and waiting
    assert process_one(h.app.state.engine)
    settled = h.get('coordinator', f'{path}?view=schedule')['workspace']['validation']
    assert 'counted_shift_ids' not in settled and '_counted_sessions' not in settled


def test_new_edit_supersedes_obsolete_check_and_old_claim_cannot_store(h):
    w = h.workspace()
    typ = optional_type(h)
    w = h.refresh_draft_baseline(w)
    w = h.shift(w, typ=typ)['workspace']
    shift = h.detail(w)['shifts'][0]
    original = copy.deepcopy(shift['participants'])
    worker_up(h)
    first = edit(h, w, shift, [])['workspace']
    from apps.worker.main import claim_job, finish_job
    with transaction(h.app.state.engine, write=True) as db:
        claim = claim_job(db)
    assert claim and claim['kind'] == 'validation'
    second = edit(h, first, shift, original)['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        assert not finish_job(db, claim, {'valid': True}, None)
        jobs = list(db.scalars(select(m.Job).where(m.Job.workspace_id == w['id'])))
        assert sorted(job.status for job in jobs) == ['failed', 'queued']
        assert db.get(m.Job, claim['id']).error_code == 'STALE_INPUTS'
        assert db.get(m.Workspace, w['id']).revision == second['revision']


def test_scoped_edit_retains_unrelated_overlap_evidence_and_clears_changed_peer_flags(h):
    typ = optional_type(h)
    first, other = h.seed['people'][:2]
    w = h.shift(h.workspace(), people=[first], typ=typ)['workspace']
    w = h.shift(w, people=[first], service=1, typ=typ)['workspace']
    for service in (0, 1):
        w = h.shift(w, people=[other], service=service, typ=typ, start='2026-10-05T08:00:00+02:00',
                    end='2026-10-05T12:00:00+02:00')['workspace']
    detail = h.detail(w)
    prior = [f for f in detail['workspace']['validation']['findings']
             if f['code'] == 'TIME_OVERLAP' and f['person_id'] == other]
    assert prior
    target = next(row for row in detail['shifts'] if row['participants'][0]['person_id'] == first)
    worker_up(h)
    result = post(h, edit_command(w, target, []))
    finding_delta = result['delta']['findings']
    assert first in finding_delta['person_ids']
    assert not any(f['code'] == 'TIME_OVERLAP' and f['person_id'] == first for f in finding_delta['items'])
    peers = [row for row in result['shifts'] if row['start'] == target['start']]
    assert len(peers) == 2 and all(not row['double_booking_conflicts'] for row in peers)
    assert set(result['validation']['stale_shift_ids']) == {row['id'] for row in peers}
    meta = h.get('coordinator', f'/api/workspaces/{w["id"]}?view=compact')
    assert meta['workspace']['validation']['stale_shift_ids'] == result['validation']['stale_shift_ids']
    assert meta['health']['checked'] is True
    assert not meta['health']['fresh'] and meta['health']['score'] is None
    assert meta['health']['summary']['fix_list']['summary']['must'] == result['health']['summary']['fix_list']['summary']['must']
    retained = h.detail(w)['workspace']['validation']['findings']
    assert all(f in retained for f in prior)
    assert any(f['code'] == 'TIME_OVERLAP' and f['person_id'] == first for f in retained)
    assert process_one(h.app.state.engine)
    settled = h.detail(w)['workspace']['validation']['findings']
    assert all(f in settled for f in prior)
    assert not any(f['code'] == 'TIME_OVERLAP' and f['person_id'] == first for f in settled)


def test_pending_reply_counts_match_the_findings_it_leaves_the_planner(h):
    def verdict(findings):
        errors = sum(f['severity'] == 'error' for f in findings)
        return not errors, errors, sum(f['severity'] == 'warning' for f in findings)

    def summary(check):
        return check['valid'], check['error_count'], check['warning_count']

    typ, person = optional_type(h), h.seed['people'][0]
    w = h.shift(h.workspace(), people=[person], typ=typ)['workspace']
    w = h.shift(w, people=[person], service=1, typ=typ)['workspace']
    held = h.detail(w)
    prior = held['workspace']['validation']
    assert any(f['code'] == 'TIME_OVERLAP' for f in prior['findings'])
    with transaction(h.app.state.engine) as db:
        stored = summary(db.get(m.Workspace, w['id']).validation)
    worker_up(h)
    reply = edit(h, w, held['shifts'][0], [], hydrate_validation=False)
    check, patch = reply['validation'], reply['delta']['findings']
    # The planner replaces the findings in the patch's scope and keeps the rest (edit_delta.ts replaceScoped).
    kept = [f for f in prior['findings']
            if f.get('shift_id') not in patch['shift_ids'] and f.get('person_id') not in patch['person_ids']]
    assert not any(f['code'] == 'TIME_OVERLAP' for f in kept + patch['items'])
    assert summary(check) == verdict(kept + patch['items']) != stored
    # Still a partial check of the last evidence, never a complete or current one.
    assert check['scope'] == 'command_changes' and check['stale_since']
    assert check['fingerprint'] == prior['fingerprint'] != reply['delta']['current_fingerprint']
    assert check['evaluated_at'] == prior['evaluated_at']
    assert reply['health']['checked'] is False and reply['health']['score'] is None
    with transaction(h.app.state.engine) as db:
        assert summary(db.get(m.Workspace, w['id']).validation) == stored


def test_manual_restriction_refusal_still_happens_before_queuing(h):
    pid = h.seed['people'][0]
    w = h.shift(h.workspace(), people=[])['workspace']
    shift = h.detail(w)['shifts'][0]
    h.policy({'kind': 'restriction'}, {'person_id': pid})
    worker_up(h)
    refused = edit(h, w, shift, [{'person_id': pid, 'start': shift['start'], 'end': shift['end']}], status=422)
    assert refused['error']['code'] == 'EDIT_INVALID'
    with transaction(h.app.state.engine) as db:
        assert not db.scalar(select(m.Job.id).where(m.Job.workspace_id == w['id'], m.Job.kind == 'validation'))
        assert db.get(m.Workspace, w['id']).revision == w['revision']


@pytest.mark.parametrize('rule', ['max_duties', 'min_rest', 'forbidden_transition', 'restriction'])
def test_apply_refuses_unsafe_bundles_synchronously_with_worker(h, rule):
    w = h.shift(h.workspace(), people=[])['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    pid = h.seed['people'][0]
    job, _, _ = proposal(h, w, [pid, pid])
    rules = {'max_duties': {'kind': 'max_duties', 'maximum': 1, 'window': 'week'},
             'min_rest': {'kind': 'min_rest', 'hours': 24},
             'forbidden_transition': {'kind': 'forbidden_transition', 'from_type_ids': [h.seed['type']],
                                      'to_type_ids': [h.seed['type']]},
             'restriction': {'kind': 'restriction'}}
    h.policy(rules[rule], {'person_id': pid})
    if rule == 'max_duties':
        # A non-safety limit stays frozen in the draft until its baseline is refreshed; the three safety kinds
        # must bind a draft live, without a refresh.
        w = h.refresh_draft_baseline(w)
    before = h.snapshot(w)
    worker_up(h)
    reply = apply(h, w, job)
    assigned = h_assignments(h, w)
    assert len(assigned) == 0
    assert reply['proposal_retained'] is True
    assert reply['reconciliation']['status'] == ('unresolved' if rule == 'restriction' else 'revalidation_required')
    assert reply['reconciliation']['addition_indexes'] == reply['reconciliation']['removal_indexes'] == []
    assert reply['reconciliation']['conflicting_placement_count'] >= 1
    assert proposal_reconciliation.comparison(evaluate(before), evaluate(h.snapshot(w)))['no_new_problems']


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_fresh_review_gates_reuse_evidence_and_publish_reuses_it(h, monkeypatch, writer_evaluations):
    """Fresh submit and approve reuse evidence. Publish evaluates the complete rota under the writer."""
    w = h.shift(h.workspace())['workspace']
    def forbidden(*args, **kwargs):
        pytest.fail('A fresh submit or approve recalculated the rota')
    from packages.domain import score
    with monkeypatch.context() as patch:
        patch.setattr(planning, 'evaluate', forbidden)
        patch.setattr(score, 'schedule_score', forbidden)
        for action, role in [('submit', 'coordinator'), ('approve', 'approver')]:
            w = h.lifecycle(w, action, role)['workspace']
    writer_evaluations.clear()
    evaluate = planning.evaluate
    def fresh(data, **options):
        assert '_partial' not in data and not options.get('quota_only'), 'Publish must check the complete rota'
        return evaluate(data, **options)
    monkeypatch.setattr(planning, 'evaluate', fresh)
    published = h.lifecycle(w, 'publish')
    assert writer_evaluations == [True], 'Publish evaluates once under the writer and never during admission'
    assert published['workspace']['status'] == 'published'
    assert published['publication_id']


def test_publish_rechecks_when_approved_evidence_is_incomplete(h, monkeypatch):
    w = h.shift(h.workspace('Publish stale evidence'))['workspace']
    w = h.lifecycle(w, 'submit')['workspace']
    w = h.lifecycle(w, 'approve', 'approver')['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, w['id'])
        check = copy.deepcopy(row.validation)
        check.pop('score', None)
        row.validation = check
    calls, evaluate = [], planning.evaluate

    def counted(*args, **kwargs):
        calls.append(True)
        return evaluate(*args, **kwargs)

    monkeypatch.setattr(planning, 'evaluate', counted)
    published = h.lifecycle(w, 'publish')
    assert published['workspace']['status'] == 'published'
    assert calls == [True], 'Incomplete approval evidence must fall back to one fresh final check'


@pytest.mark.parametrize('invalid', ['partial', 'engine', 'contracts', 'coverage', 'score', 'input'])
@pytest.mark.parametrize('stage', ['submit', 'approve'])
@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_invalid_stored_evidence_forces_complete_review_check(h, monkeypatch, invalid, stage):
    resource = pool(h, capacity=2) if invalid == 'input' else None
    duty = typ(h, resource)['id'] if resource else None
    w = h.shift(h.workspace(), typ=duty)['workspace']
    if stage == 'approve':
        w = h.lifecycle(w, 'submit')['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, w['id'])
        check = copy.deepcopy(row.validation)
        if invalid == 'partial':
            check['scope'] = 'command_changes'
        elif invalid == 'engine':
            check['engine_version'] = 'old'
        elif invalid == 'contracts':
            check['contracts'] = {}
        elif invalid == 'coverage':
            check['coverage'] = []
        elif invalid == 'score':
            check.pop('score')
        else:
            # Lower the live ceiling while leaving enough capacity for the booked duty.
            db.get(m.ResourcePool, resource['id']).capacity = 1
        row.validation = check
    calls, original = [], planning.evaluate
    def counted(*args, **kwargs):
        calls.append(args[0].get('_partial'))
        return original(*args, **kwargs)
    monkeypatch.setattr(planning, 'evaluate', counted)
    result = h.lifecycle(w, stage, 'approver' if stage == 'approve' else 'coordinator',
                         status=409 if stage == 'approve' and invalid == 'input' else 200)
    if stage == 'approve' and invalid == 'input':
        assert result['error']['code'] == 'STALE_INPUTS'
    assert calls == [None]


def test_multiple_assignment_edits_keep_one_stale_since_clock(h, monkeypatch):
    from datetime import timedelta

    time = [m.now()]
    freeze_clock(monkeypatch, lambda: time[0])
    shift_type = optional_type(h)
    workspace = h.refresh_draft_baseline(h.workspace())
    first = h.shift(workspace, typ=shift_type)
    second = h.shift(first['workspace'], '2026-10-05T08:00:00+03:00', '2026-10-05T12:00:00+03:00', typ=shift_type)
    workspace = second['workspace']
    shifts = {row['id']: row for row in h.detail(workspace)['shifts']}
    worker_up(h)

    first_edit = edit(h, workspace, shifts[first['shift_id']], [])
    time[0] += timedelta(seconds=2)
    second_edit = edit(h, first_edit['workspace'], shifts[second['shift_id']], [])
    assert first_edit['validation']['stale_shift_ids'] == [first['shift_id']]
    assert set(second_edit['validation']['stale_shift_ids']) == {first['shift_id'], second['shift_id']}
    assert second_edit['validation']['stale_since'] == first_edit['validation']['stale_since']
    assert second_edit['workspace']['revision'] > first_edit['workspace']['revision']
    assert process_one(h.app.state.engine)
    settled = h.detail(second_edit['workspace'])['workspace']['validation']
    assert not settled.get('scope') and 'stale_since' not in settled and 'stale_shift_ids' not in settled


@pytest.mark.parametrize(('state', 'action', 'role'), [
    ('submitted', 'approve', 'approver'), ('approved', 'publish', 'coordinator'),
])
def test_review_transitions_refuse_retained_partial_evidence(h, state, action, role):
    w = h.refresh_draft_baseline(h.workspace())
    w = h.shift(w, typ=optional_type(h))['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, w['id'])
        workspace.status = state
        workspace.validation = {**workspace.validation, 'scope': 'command_changes', 'display_pending': True}
    refused = h.command(role, f'workspace.{action}', {'reason': 'Review this rota'}, w['id'], w['revision'], status=409)
    assert refused['error']['code'] == 'CHECK_NOT_CURRENT'


@pytest.mark.parametrize('role, running', [('coordinator', True), ('coordinator', False), ('approver', True)])
def test_a_rota_its_coordinator_reopens_starts_its_check_by_itself(h, role, running):
    """Its review's check is gone. A return by an approver leaves none queued: the worker would refuse it."""
    w = h.refresh_draft_baseline(h.workspace())
    w = h.shift(w, typ=optional_type(h))['workspace']
    w = h.lifecycle(w, 'submit')['workspace']
    if running:
        worker_up(h)
    w = h.lifecycle(w, 'reopen', role=role)['workspace']
    starts = running and role == 'coordinator'
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Workspace, w['id']).validation is None
        jobs = db.scalars(select(m.Job).where(m.Job.workspace_id == w['id'], m.Job.kind == 'validation')).all()
        assert [job.status for job in jobs] == (['queued'] if starts else [])
    if not running:
        return
    # The coordinator's own Check rota joins the one that waits, or starts it.
    same = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'validation'},
                     revision=w['revision'])['job']
    assert not jobs or same['id'] == jobs[0].id
    assert process_one(h.app.state.engine)
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, w['id'])
        assert db.get(m.Job, same['id']).status == 'succeeded'
        assert row.status == 'draft' and row.revision == w['revision']
        assert row.validation['fingerprint'] == h.snapshot(w)['fingerprint'] and 'score' in row.validation


def test_without_worker_assignment_edit_still_stores_complete_check(h):
    w = h.workspace()
    typ = optional_type(h)
    w = h.refresh_draft_baseline(w)
    w = h.shift(w, typ=typ)['workspace']
    result = edit(h, w, h.detail(w)['shifts'][0], [])
    with transaction(h.app.state.engine) as db:
        check = db.get(m.Workspace, w['id']).validation
        assert not check.get('scope') and 'score' in check and '_session_parts' in check
        assert not db.scalar(select(m.Job.id).where(m.Job.workspace_id == w['id']))
    assert result['validation']['fingerprint'] == h.snapshot(w)['fingerprint']


def test_scoped_comparison_matches_full_for_pooled_cover_and_person_windows(h):
    h.policy({'kind': 'minimum_cover', 'minimum': 1, 'aggregation': 'service_group'},
             {'service_ids': h.seed['services'][:2]})
    h.policy({'kind': 'min_rest', 'hours': 12})
    w = h.shift(h.workspace(), people=[h.seed['people'][0]])['workspace']
    w = h.shift(w, people=[], service=1)['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00',
                people=[h.seed['people'][0]])['workspace']
    before = h.snapshot(w)
    after = copy.deepcopy(before)
    changed = next(row for row in after['shifts'] if row['participants'])
    original = copy.deepcopy(changed)
    changed['participants'] = []
    scope = assignment_scope(after, [original], [changed])
    simultaneous = {row['id'] for row in before['shifts'] if row['start'] == changed['start']}
    assert simultaneous <= scope['shifts']
    full = proposal_reconciliation.comparison(evaluate(before), evaluate(after))
    partial = proposal_reconciliation.comparison(evaluate_assignments(before, scope), evaluate_assignments(after, scope))
    assert partial['no_new_problems'] == full['no_new_problems']
    assert partial['new_or_worse_findings'] == full['new_or_worse_findings']


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_unclaimed_check_expires_across_disconnect_and_only_explicit_retry_requeues(h, monkeypatch):
    from datetime import timedelta

    now = freeze_clock(monkeypatch)
    object.__setattr__(h.settings, 'worker_heartbeat_max_age_seconds', 37)
    w = h.shift(h.workspace())['workspace']
    worker_up(h)
    w = edit(h, w, h.detail(w)['shifts'][0], [])['workspace']
    path = '/api/workspaces/' + w['id']
    jobs = '/api/jobs?workspace_id=' + w['id']
    summary = h.get('coordinator', path + '/summary')
    bound = now + timedelta(seconds=summary['worker_heartbeat_max_age_seconds'])
    client = h.client('coordinator')
    before = client.get(jobs)
    queued, = before.json()['jobs']
    fix = client.get(path + '/fix-list')
    job = '/api/jobs/' + queued['id']
    payload = {'workspace_id': w['id'], 'kind': 'validation'}
    freeze_clock(monkeypatch, bound - timedelta(microseconds=1))
    assert h.get('coordinator', job + '/status')['job']['status'] == 'queued'
    assert h.command('coordinator', 'job.create', payload, revision=w['revision'])['job']['id'] == queued['id']

    # No page timer, cancel command, worker pass or edit between the last poll and reload.
    freeze_clock(monkeypatch, bound)
    status = h.get('coordinator', job + '/status')['job']
    assert (status['status'], status['error_code']) == ('failed', 'CHECK_NOT_STARTED')
    assert status['delta'] is None and status['result'] is None and not status['started_at']
    with transaction(h.app.state.engine) as db:
        untouched = db.get(m.Job, queued['id'])
        assert untouched.status == 'queued' and untouched.dead_lettered_at is None
    assert h.get('coordinator', job)['job']['error_code'] == 'CHECK_NOT_STARTED'
    after = client.get(jobs, headers={'If-None-Match': before.headers['etag']})
    assert after.status_code == 200 and after.json()['jobs'][0]['error_code'] == 'CHECK_NOT_STARTED'
    assert not h.get('coordinator', jobs + '&status=queued')['jobs']
    operations = h.get('operator', '/api/operations')
    metrics = operations['metrics']
    assert metrics['job_states']['failed'] == 1 and metrics['oldest_queued_job_age_seconds'] is None
    assert not h.get('operator', jobs + '&status=queued')['jobs']
    failed, = h.get('operator', jobs + '&status=failed')['jobs']
    for row in (failed, operations['failed_jobs'][0]):
        assert (row['id'], row['status'], row['error_code']) == (queued['id'], 'failed', 'CHECK_NOT_STARTED')
        assert 'result' not in row and 'workspace_id' not in row
    assert h.get('coordinator', jobs + '&status=failed')['jobs'][0]['id'] == queued['id']
    reloaded = client.get(path + '/fix-list', headers={'If-None-Match': fix.headers['etag']})
    assert reloaded.status_code == 200
    for value in (reloaded.json(), h.get('coordinator', path + '/summary')['fix_list']):
        assert value['summary']['check_status'] == 'not_started' and not value['summary']['checking']
    assert not h.detail(w)['workspace']['validation_current']
    assert h.lifecycle(w, 'submit', status=409)['error']['code'] == 'CHECK_NOT_CURRENT'
    joined = h.command('coordinator', 'job.create', {**payload, 'automatic': True}, revision=w['revision'])['job']
    assert joined['id'] == queued['id'] and joined['error_code'] == 'CHECK_NOT_STARTED'
    with transaction(h.app.state.engine) as db:
        expired = db.get(m.Job, queued['id'])
        assert expired.first_failed_at is not None
        assert expired.dead_lettered_at == expired.first_failed_at
        assert expired.terminal_failure_code == 'CHECK_NOT_STARTED'
    dead_letters = h.get('operator', '/api/operator/dead-letters')
    expired_rows = [row for row in dead_letters['jobs'] if row['id'] == queued['id']]
    assert len(expired_rows) == 1
    assert expired_rows[0]['error_code'] == 'CHECK_NOT_STARTED'
    assert expired_rows[0]['first_failed_at'] and expired_rows[0]['dead_lettered_at']
    assert h.get('coordinator', path + '/summary')['fix_list']['summary']['check_status'] == 'not_started'
    freeze_clock(monkeypatch, bound + timedelta(seconds=1))
    again = h.command('coordinator', 'job.create', payload, revision=w['revision'])['job']
    assert again['status'] == 'queued' and again['id'] != queued['id']
    assert process_one(h.app.state.engine)
    assert h.detail(w)['workspace']['validation_current']
    assert h.get('coordinator', job + '/status')['job']['delta'] is None


@pytest.mark.parametrize('claim_first', [False, True])
def test_unclaimed_deadline_and_worker_claim_have_one_winner(h, monkeypatch, claim_first):
    from datetime import timedelta

    now = freeze_clock(monkeypatch)
    w = h.workspace()
    payload = {'workspace_id': w['id'], 'kind': 'validation'}
    job = h.command('coordinator', 'job.create', payload, revision=w['revision'])['job']
    deadline = now + timedelta(seconds=h.settings.worker_heartbeat_max_age_seconds)
    engine = h.app.state.engine
    if claim_first:
        freeze_clock(monkeypatch, deadline - timedelta(microseconds=1))
        assert worker.claim_pending(engine)['id'] == job['id']
    freeze_clock(monkeypatch, deadline + timedelta(microseconds=1))
    if claim_first:
        joined = h.command('coordinator', 'job.create', payload, revision=w['revision'])['job']
        assert (joined['id'], joined['status']) == (job['id'], 'running')
        cancel = h.command('coordinator', 'job.cancel', {'only_if_queued': True, 'reason': 'Check again'}, job['id'])
        assert not cancel['cancelled'] and cancel['job']['status'] == 'running'
    else:
        assert worker.claim_pending(engine) is None
        with transaction(engine) as db:
            expired = db.get(m.Job, job['id'])
            assert (expired.status, expired.error_code, expired.attempts) == ('failed', 'CHECK_NOT_STARTED', 0)
        assert h.command('coordinator', 'job.create', payload, revision=w['revision'])['job']['id'] != job['id']


def test_missed_validation_start_leaves_other_jobs_and_recovered_attempts_alone(h, monkeypatch):
    from datetime import timedelta

    now = freeze_clock(monkeypatch)
    w = h.workspace()
    payload = {'workspace_id': w['id']}
    check = h.command('coordinator', 'job.create', {**payload, 'kind': 'validation'}, revision=w['revision'])['job']
    engine = h.app.state.engine
    claim = worker.claim_pending(engine)
    assert claim['id'] == check['id']
    other = h.command('coordinator', 'job.create', {**payload, 'kind': 'generation'}, revision=w['revision'])['job']
    freeze_clock(monkeypatch, now + timedelta(seconds=h.settings.worker_heartbeat_max_age_seconds + 1))
    assert h.get('coordinator', '/api/jobs/' + other['id'] + '/status')['job']['status'] == 'queued'
    recovered = worker.claim_pending(engine, kinds={'validation'}, recovering_worker=worker.WORKER_ID)
    assert (recovered['id'], recovered['attempt']) == (check['id'], 2)
    assert worker.claim_pending(engine, kinds={'generation'})['id'] == other['id']
