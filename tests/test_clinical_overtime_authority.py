"""Current overtime authority across worker placement, Apply and Continue."""
import uuid

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.conditions import resolved_rule_context
from packages.domain.generation import allocation_overtime_allowed
from tests.governance_support import retire_rule
from tests.test_autoschedule_budget_api import budget_h
from tests.test_overtime_extra_cover import extra_type
from tests.test_overtime_volunteer import conditions, decide, offer


START, END = '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00'


def standing_offer(h, person, typ, cap, volunteer=False, clock=None):
    line = {'id': str(uuid.uuid4()), 'who': conditions('person_ids', person), 'where': conditions('assignment_type_ids', typ),
            'numbers': {'apply': {'value': None, 'level': 'medium'}},
            'settings': {'allocation_overtime': {'required_policy_ids': [cap['id']], 'volunteer_required': volunteer}}}
    if clock:
        line.update(start_time=clock[0], end_time=clock[1])
    standing = h.command('coordinator', 'rule.propose', {'catalogue_id': 'overtime_offers', 'lines': [line],
        'reason': 'Synthetic standing overtime offer'})['record']
    standing = h.command('approver', 'policy.activate', {'reason': 'Approve scoped synthetic offer'},
                         standing['id'], standing['revision'])['record']
    return standing


def revise_offer(h, workspace_id, standing, line):
    proposal = h.command('coordinator', 'rule.propose', {
        'catalogue_id': 'overtime_offers', 'expected_policy_id': standing['id'],
        'expected_revision': standing['revision'], 'reason': 'Change the approved offer',
        'lines': [line]})['record']
    approve_replacement(h, workspace_id, proposal)


def approve_replacement(h, workspace_id, proposal):
    workspace = h.detail(workspace_id)['workspace']
    check_job = h.command('approver', 'job.create', {
        'kind': 'feasibility', 'workspace_id': workspace['id'],
        'rule_changes': [{'policy_id': proposal['id'], 'expected_revision': proposal['revision']}]},
        revision=workspace['revision'])['job']
    assert h.process_jobs()
    h.command('approver', 'policy.activate', {'reason': 'Approve the revised offer', 'check_job_ids': [check_job['id']],
              'acknowledge_unresolved': True}, proposal['id'], proposal['revision'])


def scenario(h, *, extra=False, volunteer=False, leads=False, clock=None, duty=(START, END)):
    person = h.seed['people'][0]
    typ = extra_type(h, extra_cover=extra, lead={'minimum': 0} if leads else None)['id']
    scope = {'assignment_type_id': typ}
    if not extra:
        h.policy({'kind': 'max_hours', 'hours': 1, 'window': 'week', 'include_overtime': False}, scope)
    cap = h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
                    'metric': 'lead_turns' if leads else 'scheduled_hours', 'comparison': 'maximum',
                    'amount': 1 if leads else 5}, {**scope, 'person_id': person})
    standing = standing_offer(h, person, typ, cap, volunteer, clock)
    request = decide(h, offer(h)['record'])['record'] if volunteer else None
    draft = h.shift(h.workspace(), start=duty[0], end=duty[1], people=[], typ=typ)
    regular = h.shift(draft['workspace'], people=[])
    unchanged = h.shift(regular['workspace'], start='2026-10-06T08:00:00+02:00',
                        end='2026-10-06T12:00:00+02:00', people=h.seed['people'][1:2])
    return {'workspace': unchanged['workspace']['id'], 'duty': draft['shift_id'], 'regular': regular['shift_id'],
            'unchanged': unchanged['shift_id'], 'cap': cap, 'standing': standing, 'request': request, 'person': person}


def transition(h, case, change):
    cap, standing = case['cap'], case['standing']
    if change == 'pause':
        w = h.detail(case['workspace'])['workspace']
        h.command('coordinator', 'workspace.rule_adjust', {'policy_id': cap['id'], 'mode': 'off',
                  'reason': 'Pause synthetic overtime limit'}, w['id'], w['revision'])
    elif change in {'retire', 'retire-offer'}:
        target = cap if change == 'retire' else standing
        retired = retire_rule(h, target, 'Synthetic overtime authority ended')
        assert retired['record']['status'] == 'retired'
    elif change == 'withdraw':
        assert decide(h, case['request'], 'withdraw', 'staff')['record']['status'] == 'withdrawn'


def queue(h, case):
    w = h.detail(case['workspace'])['workspace']
    return h.command('coordinator', 'job.create', {'kind': 'generation', 'workspace_id': w['id']},
                     revision=w['revision'])['job']['id']


def result(h, job):
    with transaction(h.app.state.engine) as db:
        saved = db.get(m.Job, job)
        assert saved.status == 'succeeded', (saved.status, saved.error_code)
        return saved.input_snapshot, saved.result


def placements(proposal, duty):
    return [row['participant'] for row in proposal['additions'] if row['shift_id'] == duty]


def assert_apply(h, case, job, change):
    frozen, proposal = result(h, job)
    assert [(p['person_id'], p['overtime']) for p in placements(proposal, case['duty'])] == [(case['person'], True)]
    before = h.detail(case['workspace'])
    w = before['workspace']
    key = 'apply-current-overtime'
    reply = h.command('coordinator', 'generation.apply', {
        'workspace_id': w['id'], 'job_id': job, 'reason': 'Apply synthetic worker proposal'},
        revision=w['revision'], key=key)
    after = h.get('approver', '/api/workspaces/' + w['id'])
    old = {s['id']: s['participants'] for s in before['shifts']}
    saved = {s['id']: s['participants'] for s in after['shifts']}
    assert saved[case['unchanged']] == old[case['unchanged']]
    if change == 'live':
        [row] = saved[case['duty']]
        assert row['overtime'] and row['source'] == 'auto_schedule' and row['source_run_id'] == job
    else:
        assert saved[case['duty']] == []
    receipt = reply['reconciliation']
    if change in {'retire', 'retire-offer'}:
        assert saved == old and receipt['status'] in {'revalidation_required', 'unresolved'}
        assert after['workspace']['content_revision'] == w['content_revision']
    else:
        assert receipt['status'] == 'applied' and receipt['validation_current']
        assert receipt['content_revision'] == w['content_revision']
        assert after['workspace']['content_revision'] == w['content_revision'] + 1
        [ordinary] = saved[case['regular']]
        assert not ordinary['overtime'] and ordinary['source_run_id'] == job
        if change != 'live':
            [conflict] = receipt['conflicting_placements']
            assert conflict['code'] == 'OVERTIME_NOT_ALLOWED'
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.Job, job)
        assert stored.input_snapshot == frozen and stored.result['additions'] == proposal['additions']
        assert stored.result['reconciliation']['id'] == receipt['id']
        command = db.scalar(select(m.CommandReceipt).where(m.CommandReceipt.key == key))
        audit = db.scalar(select(m.AuditEvent).where(
            m.AuditEvent.detail['receipt_id'].as_string() == command.id, m.AuditEvent.action == 'generation.apply'))
        assert audit.actor_id == h.seed['identities']['coordinator']


@pytest.mark.parametrize('engine', ['h', 'cp_sat_engine'], ids=['greedy', 'cp-sat'])
@pytest.mark.parametrize('change', ['pause', 'live', 'withdraw', 'retire-offer'])
def test_clinical_overtime_authority(request, engine, change):
    h = request.getfixturevalue(engine)
    case = scenario(h, extra=True, volunteer=change == 'withdraw', leads=True)
    duty = next(s for s in h.snapshot({'id': case['workspace']})['shifts'] if s['id'] == case['duty'])
    transition(h, case, change)
    job = queue(h, case)
    assert h.process_jobs()
    snapshot, proposal = result(h, job)
    context = resolved_rule_context(snapshot)
    candidate = {'person_id': case['person'], 'participation': 'staff', 'overtime': True,
                 'start': duty['start'], 'end': duty['end']}
    assert not allocation_overtime_allowed(context, duty, case['person'], participant=candidate)
    lead = {**candidate, 'team_lead': True}
    assert allocation_overtime_allowed(context, duty, case['person'], participant=lead) is (change == 'live')
    assert [(p['person_id'], p['team_lead'], p['overtime']) for p in placements(proposal, case['duty'])] == (
        [(case['person'], True, True)] if change == 'live' else [])


@pytest.mark.parametrize('change', ['live', 'retire-offer'])
def test_clinical_offered_hours_need_the_live_offer(h, change):
    from datetime import date
    from packages.domain.fairness import offered_amounts, offered_duties

    case = scenario(h, extra=True)
    transition(h, case, change)
    job = queue(h, case)
    assert h.process_jobs()
    snapshot, _ = result(h, job)
    person, day = case['person'], (date(2026, 10, 5), date(2026, 10, 6))
    # The captured offer and its cap are still in force for this draft. Without the live overlay they earn hours.
    captured = {key: value for key, value in snapshot.items() if key != '_overtime_current_offers'}
    assert offered_amounts(captured, *day, [person])[person] > 0
    # Scheduling, offered hours and distribution duties read the same live offer.
    duty = next(s for s in snapshot['shifts'] if s['id'] == case['duty'])
    allowed = allocation_overtime_allowed(resolved_rule_context(snapshot), duty, person)
    assert allowed is (change == 'live')
    assert (offered_amounts(snapshot, *day, [person])[person] > 0) is allowed
    rule = {'metric': 'overtime_hours'}
    assert bool(offered_duties(snapshot, *day, [person], rule)) is allowed


@pytest.mark.parametrize('change,live,hours,bounds', [
    ('unchanged', None, 8, [(8, 16)]),
    ('narrower', ('08:00', '12:00'), 4, [(8, 12)]),
    ('volunteered', ('08:00', '12:00'), 4, [(8, 12)]),
    ('volunteer-retired', None, 0, []),
    ('disjoint', ('16:00', '20:00'), 0, []),
    ('overnight', ('22:00', '04:00'), 6, [(0, 4), (22, 24)]),
    ('retire-offer', None, 0, []),
])
def test_captured_and_approved_offer_have_one_common_clock(cp_sat_engine, change, live, hours, bounds):
    from copy import deepcopy
    from datetime import date, timedelta
    from packages.domain.fairness import goal_report, offered_amounts, offered_duties
    from packages.domain.time import aware

    h = cp_sat_engine
    person = h.seed['people'][0]
    goal = h.policy({'kind': 'balance_goal', 'metric': 'overtime_hours', 'share_by': 'offered',
                     'period': 'custom', 'starts_on': '2026-10-05', 'ends_on': '2026-10-06'},
                    scope={'person_ids': [person]}, severity='advisory')
    overnight = change == 'overnight'
    volunteer = change in ('volunteered', 'volunteer-retired')
    case = scenario(h, extra=True, volunteer=volunteer,
                    clock=('20:00', '06:00') if overnight else ('08:00', '16:00'),
                    duty=('2026-10-05T22:00:00+02:00', '2026-10-06T02:00:00+02:00') if overnight else (START, END))
    standing = case['standing']
    if live:
        [line] = standing['definition']['rule']['lines']
        revise_offer(h, case['workspace'], standing, {**line, 'start_time': live[0], 'end_time': live[1]})
    else:
        transition(h, case, 'retire-offer' if change == 'volunteer-retired' else change)
    job = queue(h, case)
    assert h.process_jobs()
    snapshot, proposal = result(h, job)
    assert snapshot['generation_engine'] == 'cp_sat'
    duty = next(s for s in snapshot['shifts'] if s['id'] == case['duty'])
    assert [(p['person_id'], p['overtime']) for p in placements(proposal, duty['id'])] == (
        [(person, True)] if hours else [])
    midnight = aware('2026-10-05T00:00:00+02:00')

    def at(hour):
        return midnight + timedelta(hours=hour)

    def check(data, total, spans, permitted):
        args = data, date(2026, 10, 5), date(2026, 10, 6), [person]
        assert offered_amounts(*args) == {person: total}
        duties = offered_duties(*args, {'metric': 'overtime_hours'})
        assert {(aware(s['start']), aware(s['end'])) for s in duties} == {(at(a), at(b)) for a, b in spans}
        assert all(s['assignment_type_id'] == duty['assignment_type_id'] for s in duties)
        assert allocation_overtime_allowed(resolved_rule_context(data), duty, person) is permitted

    check(snapshot, hours, bounds, bool(hours))
    reported = goal_report(snapshot, goal)['people']
    if hours:
        assert len(reported) == 1 and reported[0]['person_id'] == person and reported[0]['overtime_offered_hours'] == hours
    else:
        assert reported == [] or (len(reported) == 1 and reported[0]['person_id'] == person and reported[0]['overtime_offered_hours'] == 0)
    if volunteer:
        from apps.api.auth import authenticate
        from apps.api.services.fairness import department_data

        client = h.client('coordinator')
        with transaction(h.app.state.engine) as db:
            actor = authenticate(db, client.cookies['rota_session'])
            department = department_data(db, actor, date(2026, 10, 5), date(2026, 10, 6), include_offers=True)
        check(department, hours, bounds, bool(hours))
        afternoon = {**duty, 'start': at(12).isoformat(), 'end': at(16).isoformat()}
        assert not allocation_overtime_allowed(resolved_rule_context(department), afternoon, person)
        reference = h.get('coordinator', '/api/fairness/distribution?metric=overtime_hours'
                          '&starts_on=2026-10-05&ends_on=2026-10-06')
        assert [r['overtime_offered_hours'] for r in reference['people'] if r['person_id'] == person] == (
            [hours] if hours else [])
    if change == 'narrower':
        [row] = snapshot['_overtime_current_offers']
        assert standing['id'] in row['sources'] and row['offer']['id'] != standing['id']
        assert not allocation_overtime_allowed(resolved_rule_context(snapshot),
                                               {**duty, 'end': at(13).isoformat()}, person)
        overlapping = deepcopy(snapshot)
        duplicate = deepcopy(row)
        duplicate['offer']['definition']['scope'].update(start_time='10:00', end_time='14:00')
        overlapping['_overtime_current_offers'].append(duplicate)
        overlapping['availability'].extend({'person_id': person, 'start': at(a).isoformat(), 'end': at(b).isoformat()}
                                            for a, b in [(9, 11), (10, 13)])
        check(overlapping, 2, [(8, 9), (13, 14)], True)
        limited = deepcopy(snapshot)
        cap = next(r['cap'] for r in limited['_overtime_authority'] if case['cap']['id'] in r['sources'])
        cap['definition']['scope'].update(start_time='09:00', end_time='11:00')
        check(limited, 2, [(9, 11)], False)
        for mismatch in ('source', 'volunteer', 'type'):
            changed = deepcopy(snapshot)
            [current] = changed['_overtime_current_offers']
            if mismatch == 'source':
                current['sources'] = []
            elif mismatch == 'volunteer':
                current['offer']['definition']['rule']['volunteer_required'] = True
            else:
                current['offer']['definition']['scope']['assignment_type_id'] = h.seed['type']
            check(changed, 0, [], False)


@pytest.mark.parametrize('engine', ['h', 'cp_sat_engine'], ids=['greedy', 'cp-sat'])
@pytest.mark.parametrize('change', ['pause', 'live', 'withdraw', 'retire'])
def test_clinical_saved_apply(request, engine, change):
    h = request.getfixturevalue(engine)
    case = scenario(h, extra=engine == 'cp_sat_engine', volunteer=change == 'withdraw')
    job = queue(h, case)
    assert h.process_jobs()
    transition(h, case, change)
    assert_apply(h, case, job, change)


@pytest.mark.parametrize('change', ['pause', 'live'])
def test_clinical_apply_compatible_snapshot_without_authority(h, monkeypatch, change):
    from apps.api.snapshots import domain_snapshot

    def compatible_snapshot(*args, **kwargs):
        snapshot = domain_snapshot(*args, **kwargs)
        snapshot.pop('_overtime_authority')
        snapshot.pop('_overtime_current_offers')
        return snapshot

    case = scenario(h)
    job = queue(h, case)
    # Run the current Greedy worker with the authority fields absent from its prepared input.
    with monkeypatch.context() as preparation:
        preparation.setattr('apps.api.snapshots.domain_snapshot', compatible_snapshot)
        assert h.process_jobs()
    frozen, _ = result(h, job)
    assert frozen['generation_engine'] == 'legacy'
    assert not {'_overtime_authority', '_overtime_current_offers'} & frozen.keys()
    transition(h, case, change)
    assert_apply(h, case, job, change)


@pytest.mark.parametrize('change', ['paused', 'retired', 'legacy', 'unrelated', 'unchanged',
                                    'successor', 'catalogue', 'holder'])
def test_clinical_continue_refreshes_before_actual_cp_sat_solve(budget_h, monkeypatch, change):
    from ortools.sat.python import cp_model
    from packages.domain.solver_control import SolverControl
    from apps.worker import main as worker
    from tests.test_overtime_extra_cover import _late_extra_cover_draft

    from copy import deepcopy

    from apps.api.snapshots import domain_snapshot
    from apps.worker.main import prepare_deferred_generation, process_one

    h = budget_h
    cap = h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-18',
                    'metric': 'duties', 'comparison': 'maximum', 'amount': 2, 'overtime': 'only'})
    other = h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-18',
                      'metric': 'scheduled_hours', 'comparison': 'maximum', 'amount': 40})
    if change == 'catalogue':
        person, typ = h.seed['people'][0], extra_type(h)['id']
        standing = standing_offer(h, person, typ, cap)
        draft = h.shift(h.workspace(), start=START, end=END, typ=typ, people=[])['workspace']
        [line] = deepcopy(standing['definition']['rule']['lines'])
        line['settings']['allocation_overtime']['required_policy_ids'].append(other['id'])
        revise_offer(h, draft['id'], standing, line)
        draft = h.detail(draft)['workspace']
    elif change in ('successor', 'holder'):
        from tests.test_rule_templates import propose
        person, typ = h.seed['people'][0], extra_type(h)['id']
        scope = {'person_id': person, 'assignment_type_id': typ}
        rule = {'kind': 'allocation_overtime', 'required_policy_ids': [cap['id']]}
        standing = h.policy(rule, scope, severity='advisory')
        draft = h.shift(h.workspace(), start=START, end=END, typ=typ, people=[])['workspace']
        proposal = propose(h, {**rule, 'required_policy_ids': [cap['id'], other['id']]},
                           scope, severity='advisory', replaces_id=standing['id'])
        approve_replacement(h, draft['id'], proposal)
        draft = h.detail(draft)['workspace']
        if change == 'holder':
            from packages.domain import generation
            authority = generation.overtime_authority

            def converted_authority(*args, **kwargs):
                # Supply the expanded holder shape at both reads without enabling a conversion writer.
                caps, offers = authority(*args, **kwargs)
                offers = deepcopy(offers)
                for live in offers:
                    if live['offer']['id'] == proposal['id']:
                        live['offer']['definition']['rule']['required_policy_ids'] = [cap['id']]
                        live['offer']['_overtime_holders'] = [other['id']]
                return caps, offers

            monkeypatch.setattr(generation, 'overtime_authority', converted_authority)
    else:
        draft, person = _late_extra_cover_draft(h, offer={'required_policy_ids': [cap['id']]})

    def withdraw(limit):
        h.command('approver', 'policy.retire', {'reason': 'Withdraw one synthetic limit'},
                  limit['id'], limit['revision'])

    if change == 'legacy':
        withdraw(cap)
    job = h.command('coordinator', 'job.create', {'workspace_id': draft['id'], 'kind': 'generation'},
                    revision=draft['revision'])['job']
    with monkeypatch.context() as interrupted:
        interrupted.setattr(SolverControl, 'solve', lambda *args: cp_model.UNKNOWN)
        if change == 'legacy':
            # Simulate a snapshot created before the worker received live cap evidence.
            def previous_snapshot(*args, **kwargs):
                data = domain_snapshot(*args, **kwargs)
                data.pop('_overtime_authority', None)
                data.pop('_overtime_current_offers', None)
                return data
            interrupted.setattr('apps.api.snapshots.domain_snapshot', previous_snapshot)
        assert process_one(h.app.state.engine)
    with transaction(h.app.state.engine) as db:
        original = db.get(m.Job, job['id'])
        assert original.result['status'] == 'needs_more_time' and original.resume_state
        frozen = deepcopy(original.input_snapshot)
        predecessor_result = deepcopy(original.result)
        assert ('_overtime_authority' not in frozen) == (change == 'legacy')
    resumed = h.command('coordinator', 'job.continue', {'minutes': 1, 'reason': 'Continue saved search'},
                        job['id'])['job']
    successor = change in ('successor', 'catalogue', 'holder')
    if successor or change in ('retired', 'unrelated'):
        withdraw(cap if change == 'retired' else other)
    if change == 'paused':
        transition(h, {'workspace': draft['id'], 'cap': cap, 'standing': None}, 'pause')
    if successor:
        current = h.snapshot(draft)
        assert current['policies'] == frozen['policies']
        assert current['_overtime_current_offers'] == frozen['_overtime_current_offers']
        assert current['_overtime_authority'] == [
            entry for entry in frozen['_overtime_authority'] if other['id'] not in entry['pins']]
        assert not worker.overtime_limits_unchanged(frozen, current)
        [live] = frozen['_overtime_current_offers']
        required = live['offer']['definition']['rule']['required_policy_ids']
        assert set(required) == ({cap['id']} if change == 'holder' else {cap['id'], other['id']})
        if change == 'holder':
            assert live['offer']['_overtime_holders'] == [other['id']]
        # Catalogue measure identity includes the pins. A primitive replacement
        # keeps the approved source and genuinely allows the duty before withdrawal.
        assert (standing['id'] in live['sources']) is (change != 'catalogue')
        for data, expected in ((frozen, change != 'catalogue'), (current, False)):
            context = resolved_rule_context(deepcopy(data))
            [duty] = context['shifts']
            assert allocation_overtime_allowed(context, duty, person) is expected
        # An offer for a different line cannot authorize this duty or invalidate its checkpoint.
        unrelated = deepcopy(frozen)
        unrelated['_overtime_current_offers'][0]['offer']['template_line'] = {'id': str(uuid.uuid4())}
        assert worker.overtime_limits_unchanged(unrelated, {**unrelated,
            '_overtime_authority': current['_overtime_authority']})
    refresh = successor or change in ('paused', 'retired', 'legacy')
    if refresh:
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Job, resumed['id'])
            assert row.resume_state and row.resume_checkpoint
            row.result = {'status': 'candidate_feasible', 'input_fingerprint': row.input_fingerprint,
                          'checkpointed': True}
    prepared = []

    def observe(engine, claim, settings, **kwargs):
        rebuilt = prepare_deferred_generation(engine, claim, settings, **kwargs)
        with transaction(engine) as db:
            after = db.get(m.Job, resumed['id'])
            cleared = (after.resume_state is after.resume_checkpoint is after.result is None
                       and claim['resume_state'] is claim['resume_checkpoint'] is None)
            prepared.append((bool(rebuilt), cleared))
        return rebuilt

    monkeypatch.setattr(worker, 'prepare_deferred_generation', observe)
    assert process_one(h.app.state.engine)
    assert prepared == [(refresh, refresh)]
    with transaction(h.app.state.engine) as db:
        predecessor = db.get(m.Job, job['id'])
        assert predecessor.input_snapshot == frozen and predecessor.result == predecessor_result
        after = db.get(m.Job, resumed['id'])
        assert after.status == 'succeeded'
        result = after.result
    assert bool(result.get('preparation_reused')) == (not refresh)
    assert result['status'] == 'candidate_feasible'
    assert [(a['participant']['person_id'], a['participant']['overtime']) for a in result['additions']] == (
        [] if refresh else [(person, True)])


@pytest.mark.parametrize('change', ['new-lead', 'new-non-lead', 'existing-lead', 'expanded-booking'])
def test_clinical_apply_replacement_atomicity(h, change):
    from tests.test_generation_apply_scale import completed_proposal

    a, b = h.seed['people'][:2]
    cap = h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
                    'metric': 'lead_turns', 'comparison': 'maximum', 'amount': 1})
    h.policy({'kind': 'allocation_overtime', 'required_policy_ids': [cap['id']]},
             {'person_id': b}, severity='advisory')
    typ = extra_type(h, extra_cover=False, lead={'minimum': 0})['id']
    start, end = '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00'
    existing_overtime = change in {'existing-lead', 'expanded-booking'}
    segments = [{'start': start, 'end': '2026-10-05T09:00:00+02:00'},
                {'start': '2026-10-05T11:00:00+02:00', 'end': end}]
    w = h.shift(h.workspace(), start=start, end=end, typ=typ, people=[{
        'person_id': a, 'start': start, 'end': end, 'overtime': existing_overtime,
        'segments': segments if existing_overtime else []}])['workspace']
    [shift] = h.snapshot(w)['shifts']
    [old] = shift['participants']
    proposed = {'person_id': a if existing_overtime else b, 'start': start, 'end': end, 'overtime': True,
                'team_lead': change != 'new-non-lead', 'segments': segments if change == 'existing-lead' else []}
    job = completed_proposal(h, w, [{'shift_id': shift['id'], 'participant': proposed}],
        [{'shift_id': shift['id'], 'assignment_id': old['id'], 'person_id': a}])
    applied = h.command('coordinator', 'generation.apply', {'workspace_id': w['id'], 'job_id': job['id'],
        'reason': 'Apply reviewed overtime replacement'}, revision=w['revision'])
    [reopened] = h.get('approver', '/api/workspaces/' + w['id'])['shifts']
    [row] = reopened['participants']
    receipt = applied['reconciliation']
    if change in {'new-lead', 'existing-lead'}:
        assert receipt['status'] == 'applied' and receipt['addition_indexes'] == receipt['removal_indexes'] == [0]
        assert row['person_id'] == proposed['person_id'] and row['team_lead'] and row['overtime']
        assert row['source_run_id'] == job['id']
    else:
        assert h.snapshot(w)['shifts'] == [shift]
        assert applied['proposal_retained'] and receipt['addition_indexes'] == receipt['removal_indexes'] == []
        [conflict] = receipt['conflicting_placements']
        assert conflict['code'] == 'OVERTIME_NOT_ALLOWED'
        assert conflict['addition_indexes'] == conflict['removal_indexes'] == [0]
        assert row['id'] == old['id'] and row['source'] == 'manual' and not row['team_lead']


@pytest.mark.parametrize('change', ['fixed-only', 'live', 'paused', 'demote', 'transfer', 'unqualified', 'mandatory'])
def test_clinical_apply_rechecks_counted_overtime_role_edits(h, change):
    from tests.test_generation_apply_scale import completed_proposal

    staff, peer = h.seed['people'][:2]
    lead = None if change == 'unqualified' else {'minimum': 0}
    typ = extra_type(h, extra_cover=False, lead=lead)['id']
    cap = h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
                    'metric': 'lead_turns', 'comparison': 'maximum', 'amount': int(change != 'mandatory')})
    h.policy({'kind': 'allocation_overtime', 'required_policy_ids': [cap['id']]},
             {'person_id': staff, 'assignment_type_id': typ}, severity='advisory')
    w = h.shift(h.workspace(), start=START, end=END, typ=typ, people=[{
        'person_id': staff, 'start': START, 'end': END, 'overtime': True,
        'team_lead': change == 'demote'}])['workspace']
    [duty] = h.snapshot(w)['shifts']
    [old] = duty['participants']
    proposed = {'person_id': peer if change == 'transfer' else staff, 'start': START, 'end': END,
                'overtime': True, 'team_lead': change not in {'demote', 'fixed-only'},
                'fixed': change == 'fixed-only'}
    job_id = completed_proposal(h, w, [{'shift_id': duty['id'], 'participant': proposed}],
                                [{'shift_id': duty['id'], 'assignment_id': old['id'], 'person_id': staff}])['id']
    if change in {'paused', 'fixed-only'}:
        workspace = h.detail(w)['workspace']
        h.command('coordinator', 'workspace.rule_adjust', {'policy_id': cap['id'], 'mode': 'off',
                  'reason': 'Pause counted overtime limit'}, workspace['id'], workspace['revision'])
    before = h.get('approver', '/api/workspaces/' + w['id'])
    current = before['workspace']
    [saved_duty] = before['shifts']
    [previous] = saved_duty['participants']
    key = 'apply-overtime-role'
    applied = h.command('coordinator', 'generation.apply', {'workspace_id': w['id'], 'job_id': job_id,
        'reason': 'Apply synthetic overtime role edit'}, revision=current['revision'], key=key)
    reopened = h.get('approver', '/api/workspaces/' + w['id'])
    [session] = reopened['shifts']
    [row] = session['participants']
    receipt = applied['reconciliation']
    assert receipt['job_id'] == job_id
    if change in {'fixed-only', 'live'}:
        assert receipt['status'] == 'applied' and receipt['addition_indexes'] == receipt['removal_indexes'] == [0]
        assert reopened['workspace']['content_revision'] == current['content_revision'] + 1
        assert {k: row[k] for k in ('person_id', 'start', 'end', 'participation', 'segments', 'overtime')} == {
            k: previous[k] for k in ('person_id', 'start', 'end', 'participation', 'segments', 'overtime')}
        assert row['team_lead'] == proposed['team_lead'] and row['fixed'] == proposed['fixed']
        assert row['source'] == 'auto_schedule' and row['source_run_id'] == job_id
    else:
        assert applied['proposal_retained'] and receipt['addition_indexes'] == receipt['removal_indexes'] == []
        assert reopened['workspace']['content_revision'] == current['content_revision']
        [conflict] = receipt['conflicting_placements']
        assert conflict['addition_indexes'] == conflict['removal_indexes'] == [0]
        if change == 'mandatory':
            assert conflict['code'] == 'MANDATORY_CONFLICT'
            assert any(finding['code'] == 'QUOTA_ABOVE_MAXIMUM' for finding in conflict['findings'])
        else:
            assert conflict['code'] == ('LEAD_NOT_QUALIFIED' if change == 'unqualified' else 'OVERTIME_NOT_ALLOWED')
        assert row['id'] == old['id'] and row['source'] == 'manual' and row['team_lead'] == old['team_lead']
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.Job, job_id)
        assert stored.result['reconciliation']['id'] == receipt['id']
        command = db.scalar(select(m.CommandReceipt).where(m.CommandReceipt.key == key))
        event = db.scalar(select(m.AuditEvent).where(
            m.AuditEvent.detail['receipt_id'].as_string() == command.id, m.AuditEvent.action == 'generation.apply'))
        assert event.actor_id == h.seed['identities']['coordinator']


def test_clinical_overtime_permission_needs_duty_type_evidence(h):
    case = scenario(h)
    context = resolved_rule_context(h.snapshot({'id': case['workspace']}))
    duty = next(row for row in context['shifts'] if row['id'] == case['duty'])
    [cap] = [row for row in context['policies'] if row['id'] == case['cap']['id']]
    assert cap['definition']['rule']['metric'] == 'scheduled_hours'
    participant = {'person_id': case['person'], 'start': duty['start'], 'end': duty['end'],
                   'overtime': True, 'participation': 'staff'}
    assert allocation_overtime_allowed(context, duty, case['person'], participant=participant)
    probe = {k: v for k, v in duty.items() if k not in {'type_snapshot', 'type_revision'}}
    assert allocation_overtime_allowed(context, probe, case['person'], participant=participant)
    missing = {**context, 'types': {key: row for key, row in context['types'].items()
                                   if key != duty['assignment_type_id']}}
    assert not allocation_overtime_allowed(missing, probe, case['person'], participant=participant)


def test_clinical_volunteer_offer_requires_cap_for_actual_person_duty_and_window(h):
    from tests.test_overtime_volunteer import eligibility, facts
    from tests.test_rule_templates import activate, propose

    staff, peer = h.seed['people'][:2]
    duty = h.seed['type']
    bound = {'kind': 'block_quota', 'starts_on': '2026-10-05', 'ends_on': '2026-10-07',
             'metric': 'duties', 'comparison': 'maximum', 'amount': 2}
    scope = {'person_id': staff, 'assignment_type_id': duty, 'start_time': '08:00', 'end_time': '12:00'}
    cap = h.policy(bound, scope)
    standing = h.command('coordinator', 'rule.propose', {'catalogue_id': 'overtime_offers', 'lines': [{
        'id': str(uuid.uuid4()), 'numbers': {'apply': {'value': None, 'level': 'medium'}},
        'settings': {'allocation_overtime': {'required_policy_ids': [cap['id']], 'volunteer_required': True}},
    }], 'reason': 'Publish synthetic volunteer opportunity'})['record']
    standing = h.command('approver', 'policy.activate', {'reason': 'Approve standing volunteer opportunity'},
                         standing['id'], standing['revision'])['record']
    allowed = eligibility(h)
    assert [(row['starts_on'], row['start_time'], row['end_time']) for row in allowed['offers']] == [
        ('2026-10-05', '08:00', '12:00'), ('2026-10-06', '08:00', '12:00')]
    valid = {'assignment_type_id': duty, 'start_time': '08:00', 'end_time': '12:00'}
    request = offer(h, **valid)['record']
    assert decide(h, request)['record']['status'] == 'approved'
    [approved] = facts(h)
    assert approved['request_id'] == request['id'] and approved['person_id'] == staff
    assert approved['data']['offer_source']['policy_id'] == standing['id']
    line = approved['data']['line']
    assert (line['starts_on'], line['ends_on'], line['start_time'], line['end_time']) == (
        '2026-10-05', '2026-10-06', '08:00', '12:00')
    [selector] = line['where']['conditions']
    assert (selector['field'], selector['op'], selector['values']) == ('assignment_type_ids', 'any', [duty])
    assert line['settings']['allocation_overtime']['required_policy_ids'] == [cap['id']]
    for options in ({'person': peer, 'role': 'coordinator'}, {'dates': ['2026-10-07']},
                    {'start_time': '12:00', 'end_time': '16:00'}):
        denied = offer(h, status=400, **{**valid, **options})
        assert denied['error']['code'] in {'OVERTIME_NOT_ELIGIBLE', 'OVERTIME_SCOPE_NOT_ELIGIBLE'}
    wrong_type = extra_type(h)['id']
    denied = offer(h, status=400, **{**valid, 'assignment_type_id': wrong_type})
    assert denied['error']['code'] == 'OVERTIME_SCOPE_NOT_ELIGIBLE'

    pending = offer(h, **valid, dates=['2026-10-06'])['record']
    replacement = activate(h, propose(h, bound, {**scope, 'assignment_type_id': wrong_type},
                                     replaces_id=cap['id']))
    assert replacement['status'] == 'active' and replacement['definition']['replaces_id'] == cap['id']
    current = eligibility(h)
    assert {row['policy_id'] for row in current['offers']} == {standing['id']}
    assert {row['id'] for row in current['choices']['assignment_types']} == {wrong_type}
    retained = next(entry['rule'] for entry in h.get('coordinator', '/api/rules/catalogue')['entries']
                    if entry['id'] == 'overtime_offers')
    assert (retained['id'], retained['revision']) == (standing['id'], standing['revision'])
    assert decide(h, pending, status=400)['error']['code'] == 'OVERTIME_SCOPE_NOT_ELIGIBLE'
    saved = h.get('staff', '/api/requests/all?id=' + pending['id'])['item']
    assert saved['status'] == 'submitted' and saved['revision'] == pending['revision']
    [unchanged] = facts(h)
    assert (unchanged['id'], unchanged['request_id'], unchanged['revision']) == (
        approved['id'], request['id'], approved['revision'])


def test_clinical_converted_range_distinguishes_min_and_max_pauses(h):
    from tests.test_overtime_offered_api import offer as personal_offer
    from tests.test_overtime_volunteer import eligibility
    from tests.test_rule_catalogue_v2_api import proposed

    person = h.seed['people'][0]
    quota = h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
                      'metric': 'scheduled_hours', 'comparison': 'range', 'amount': 0, 'maximum_amount': 5})
    personal_offer(h, person, '2026-10-05', '2026-10-06', '08:00', '16:00',
                   required_policy_ids=[quota['id']])
    w = h.shift(h.workspace(), start=START, end=END, people=[])['workspace']
    conversion = proposed(h)
    activated = h.command('approver', 'rule.catalogue.activate', {'reason': 'Approve synthetic workload range'},
                          conversion['id'], conversion['revision'])['record']
    reopened_conversion = h.get(
        'approver', '/api/rules/catalogue/conversions/' + activated['id'] + '?details=true')['record']
    assert reopened_conversion['status'] == 'active' and reopened_conversion['proof']['identical']
    [binding] = [row for row in reopened_conversion['plan']['bindings'] if row['source_policy_id'] == quota['id']]
    assert binding['source_revision'] == quota['revision']
    [target] = binding['destinations']
    [destination] = [row['row'] for row in reopened_conversion['plan']['targets'] if row['row']['id'] == target['id']]
    [line] = [row for row in destination['definition']['rule']['lines'] if row['id'] == target['line_id']]
    assert {key: value['value'] for key, value in line['numbers'].items()} == {'min': 0, 'max': 5}
    [discovered] = eligibility(h)['offers']
    assert discovered['required_policy_ids'] == [quota['id']]
    assert (discovered['starts_on'], discovered['start_time'], discovered['end_time']) == ('2026-10-05', '08:00', '16:00')

    def check(minimum_active=True):
        reopened = h.get('approver', '/api/workspaces/' + w['id'])['workspace']
        data = resolved_rule_context(h.snapshot(reopened))
        [duty] = data['shifts']
        parts = {part['comparison']: part['amount'] for row in data['policies'] if row['id'] == quota['id']
                 for part in (row['definition']['rule'],)}
        assert parts['maximum'] == 5
        if minimum_active:
            assert parts['minimum'] == 0
        return reopened, allocation_overtime_allowed(data, duty, person)

    current, allowed = check()
    assert allowed
    for number, mode, expected, saved in [('min', 'off', True, {'min'}),
                                          ('min', 'clear', True, set()),
                                          ('max', 'off', False, {'max'})]:
        h.command('coordinator', 'workspace.rule_adjust', {
            'policy_id': target['id'], 'line_id': target['line_id'], 'number': number, 'mode': mode,
            'reason': 'Pause one bound on the synthetic workload range'}, w['id'], current['revision'])
        reopened, allowed = check(minimum_active=saved != {'min'})
        assert reopened['revision'] == current['revision'] + 1 and allowed is expected
        assert {row['number'] for row in reopened['rule_adjustments']} == saved
        current = reopened


def test_clinical_converted_limit_keeps_its_measure_and_captured_number(h):
    from tests.test_overtime_offered_api import offer as personal_offer
    from tests.test_rule_catalogue_v2_api import preview, proposed

    person = h.seed['people'][0]
    limits = [h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
                        'metric': metric, 'comparison': 'maximum', 'amount': bound})
              for metric, bound in [('scheduled_hours', 5), ('duties', 3)]]
    hours, duties = limits
    offer_fact = personal_offer(h, person, '2026-10-05', '2026-10-06', '08:00', '16:00',
                                required_policy_ids=[hours['id']])
    w = h.shift(h.workspace(), start=START, end=END, people=[])['workspace']
    [proof] = preview(h)['proof']['rotas']
    assert all(proof[key]['equal'] is True for key in ('expanded', 'quota', 'score', 'model'))
    conversion = proposed(h)
    active = h.command('approver', 'rule.catalogue.activate', {'reason': 'Approve synthetic conversion'},
                       conversion['id'], conversion['revision'])['record']
    [source] = [b for b in active['plan']['bindings'] if b['source_policy_id'] == hours['id']]
    assert source['source_revision'] == hours['revision']
    [destination] = source['destinations']
    assert destination['kind'] == 'policy' and destination['line_id']

    def permission(workspace):
        context = resolved_rule_context(h.snapshot(workspace))
        [duty] = context['shifts']
        [offer_row] = [row for row in context['policies'] if row['id'] == offer_fact['id']]
        assert offer_row['status'] == 'active' and offer_row['revision'] == offer_fact['revision']
        assert offer_row['definition']['rule']['required_policy_ids'] == [hours['id']]
        p = {'person_id': person, 'start': duty['start'], 'end': duty['end'], 'participation': 'staff'}
        caps = {row['id']: row['definition']['rule']['amount'] for row in context['policies']
                if row['id'] in {hours['id'], duties['id']} and row['definition']['rule']['kind'] == 'block_quota'}
        other = h.seed['people'][1]
        assert not allocation_overtime_allowed(context, duty, other, participant={**p, 'person_id': other})
        measures = {row['id']: row['definition']['rule']['metric'] for row in context['policies']
                    if row['id'] in caps}
        assert measures == {hours['id']: 'scheduled_hours', duties['id']: 'duties'}
        [live_duties] = [item['cap'] for item in context['_overtime_authority'] if duties['id'] in item['sources']]
        assert live_duties['definition']['rule']['amount'] == 3 and not live_duties.get('_overtime_pauses')
        return allocation_overtime_allowed(context, duty, person, participant=p), caps

    allowed, captured = permission(w)
    assert allowed and captured == {hours['id']: 5, duties['id']: 3}
    revision = h.detail(w)['workspace']['revision']
    pause = h.command('coordinator', 'workspace.rule_adjust', {
        'policy_id': destination['id'], 'line_id': destination['line_id'], 'number': 'max', 'mode': 'off',
        'reason': 'Pause only the converted hours limit'}, w['id'], revision)['workspace']
    reopened = h.get('approver', '/api/workspaces/' + w['id'])['workspace']
    assert reopened['revision'] == pause['revision'] == revision + 1
    [adjustment] = reopened['rule_adjustments']
    assert {key: adjustment[key] for key in ('policy_id', 'line_id', 'number', 'mode', 'starts_on', 'ends_on')} == {
        'policy_id': destination['id'], 'line_id': destination['line_id'], 'number': 'max', 'mode': 'off',
        'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
    assert adjustment['policy_revision'] == 1
    allowed, captured = permission(reopened)
    assert not allowed and captured == {hours['id']: 5, duties['id']: 3}


def test_clinical_converted_pause_respects_cap_line_dates_and_counted_role(h):
    from tests.test_overtime_offered_api import offer as personal_offer
    from tests.test_rule_catalogue_v2_api import proposed

    person = h.seed['people'][0]
    common = {'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'comparison': 'maximum'}
    hours = h.policy({**common, 'metric': 'scheduled_hours', 'amount': 5, 'participation': ['staff']})
    duties = h.policy({**common, 'metric': 'duties', 'amount': 3})
    personal_offer(h, person, '2026-10-05', '2026-10-07', '08:00', '16:00', required_policy_ids=[hours['id']])
    w = h.shift(h.workspace(), start=START, end=END, people=[])['workspace']
    w = h.shift(w, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', people=[])['workspace']
    conversion = proposed(h)
    active = h.command('approver', 'rule.catalogue.activate', {'reason': 'Approve counted hours and duties'},
                       conversion['id'], conversion['revision'])['record']
    links = {row['source_policy_id']: row['destinations'] for row in active['plan']['bindings']}
    [hour_line], [duty_line] = links[hours['id']], links[duties['id']]
    assert hour_line['id'] == duty_line['id'] and hour_line['line_id'] != duty_line['line_id']

    def check(workspace, staff):
        data = resolved_rule_context(h.snapshot(workspace))
        shifts = sorted(data['shifts'], key=lambda row: row['start'])
        for shift, expected in zip(shifts, staff, strict=True):
            row = {'person_id': person, 'start': shift['start'], 'end': shift['end'], 'overtime': True}
            assert allocation_overtime_allowed(data, shift, person, participant={**row, 'participation': 'staff'}) is expected
            assert not allocation_overtime_allowed(data, shift, person, participant={**row, 'participation': 'trainee'})
        amounts = {row['id']: row['definition']['rule']['amount'] for row in data['policies']
                   if row['id'] in {hours['id'], duties['id']}}
        assert amounts == {hours['id']: 5, duties['id']: 3}

    def pause(workspace, target):
        return h.command('coordinator', 'workspace.rule_adjust', {
            'policy_id': target['id'], 'line_id': target['line_id'], 'number': 'max', 'mode': 'off',
            'starts_on': '2026-10-05', 'ends_on': '2026-10-06', 'person_id': person,
            'reason': 'Pause one synthetic number for one person and day'},
            workspace['id'], workspace['revision'])['workspace']

    w = h.detail(w)['workspace']
    check(w, [True, True])
    w = pause(w, duty_line)
    check(w, [True, True])
    w = pause(w, hour_line)
    check(w, [False, True])


def test_clinical_mixed_conversion_preserves_existing_bindings_and_native_fact_once(h):
    from copy import deepcopy

    from apps.api.auth import Actor
    from apps.api.services import rule_catalogue_v2
    from apps.api.snapshots import domain_snapshot, prepared_snapshot_inputs
    from packages.domain.conditions import active_rules
    from packages.domain.rule_catalogue_migration import after_snapshot
    from packages.domain.validation import evaluate
    from tests.governance_support import identity, second_department
    from tests.test_overtime_offered_api import offer as personal_offer
    from tests.test_rule_catalogue_v2_api import preview

    other = second_department(h)
    identity(h, 'separate-coordinator', ['coordinator'], department=other)
    identity(h, 'separate-approver', ['approver'], department=other)
    prior = h.command('separate-coordinator', 'policy.create', {
        'name': 'Synthetic prior limit', 'owner': 'Synthetic owner', 'source': 'Synthetic rule',
        'starts_on': '2020-01-01', 'definition': {'rule': {'kind': 'max_duties', 'maximum': 5, 'window': 'week'}},
    })['record']
    prior = h.command('separate-approver', 'policy.activate', {'reason': 'Approve the prior cap'},
                      prior['id'], prior['revision'])['record']
    foreign = h.get('separate-coordinator', '/api/rules/catalogue/migration?version=2&proof=true')
    assert not foreign['blocked'] and foreign['proof']['identical']
    approved = h.command('separate-coordinator', 'rule.migrate_to_catalogue', {
        'version': 2, 'plan_hash': foreign['plan_hash'], 'reason': 'Propose scoped prior conversion',
    })['record']
    active = h.command('separate-approver', 'rule.catalogue.activate', {
        'reason': 'Independently approve the prior conversion'}, approved['id'], approved['revision'])['record']
    [prior_binding] = [b for b in active['plan']['bindings'] if b['source_policy_id'] == prior['id']]
    assert prior_binding['source_revision'] == prior['revision']

    new = h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
                    'metric': 'scheduled_hours', 'comparison': 'maximum', 'amount': 5})
    fact = personal_offer(h, h.seed['people'][0], '2026-10-05', '2026-10-06', '08:00', '16:00',
                          required_policy_ids=[new['id']])
    w = h.shift(h.workspace(), start=START, end=END, people=[])['workspace']

    # The local conversion is a preview. The prior binding is a genuine
    # approval in the same organisation, from a separate department.
    previewed = preview(h)
    [proof] = previewed['proof']['rotas']
    assert previewed['proof']['identical'] and all(
        proof[key]['equal'] is True for key in ('expanded', 'quota', 'score', 'model'))
    actor = Actor(h.seed['identities']['coordinator'], h.seed['department_id'],
                  h.seed['organisation_id'], 'Synthetic coordinator', frozenset({'coordinator'}), None, '')
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, w['id'])
        raw = prepared_snapshot_inputs(db, db.get(m.Organisation, actor.organisation_id))
        retained = deepcopy(raw)
        [saved_prior] = [b for b in raw['source_bindings'] if b['source_policy_id'] == prior['id']]
        assert saved_prior['source_revision'] == prior_binding['source_revision']
        assert saved_prior['destinations'] == prior_binding['destinations']
        [native] = [row for row in raw['scheduling_facts'] if row['id'] == fact['id']]
        assert native['status'] == 'active' and native['approved_by']
        plan = rule_catalogue_v2.plan(db, actor, proof=False)
        assert plan['plan_hash'] == previewed['plan_hash'] and not plan['blocked']
        [new_binding] = [b for b in plan['bindings'] if b['source_policy_id'] == new['id']]
        assert new_binding['source_revision'] == new['revision']
        converted = after_snapshot(raw, plan)
        converted_before = deepcopy(converted)
        current = domain_snapshot(db, workspace, current_scheduling=True, shared_inputs=converted)
        assert raw == retained and converted == converted_before

    saved = deepcopy(current)
    resolved = active_rules(current)
    assert resolved == active_rules(current)
    expected = {prior['id']: other, new['id']: actor.department_id, fact['id']: actor.department_id}
    for ident, department in expected.items():
        [copy] = [row for row in resolved if row['id'] == ident]
        assert copy['department_id'] == department
    for binding in (saved_prior, new_binding):
        [resolved_binding] = [b for b in current['source_bindings']
                              if b['source_policy_id'] == binding['source_policy_id']]
        assert resolved_binding == binding
    assert evaluate(current) == evaluate(current)
    assert current == saved


def test_clinical_conversion_history_preserves_revision_and_department_scope(h):
    from tests.governance_support import identity, second_department
    from tests.test_rule_catalogue_v2_api import proposed

    other = second_department(h)
    identity(h, 'separate-coordinator', ['coordinator'], department=other)
    identity(h, 'separate-approver', ['approver'], department=other)
    identity(h, 'separate-auditor', ['auditor'], department=other)
    foreign = h.command('separate-coordinator', 'policy.create', {
        'name': 'Synthetic separate cap', 'owner': 'Synthetic owner', 'source': 'Synthetic rule',
        'starts_on': '2020-01-01', 'definition': {'rule': {'kind': 'max_duties', 'maximum': 4, 'window': 'week'}},
    })['record']
    foreign = h.command('separate-approver', 'policy.activate', {'reason': 'Approve the separate cap'},
                        foreign['id'], foreign['revision'])['record']
    source = h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'})
    conversion = proposed(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Approve the local conversion'},
              conversion['id'], conversion['revision'])
    local = h.get('auditor', '/api/policies?status=retired&effective=true')
    [stored] = [p for p in local['policies'] if p['id'] == source['id']]
    effective = local['effective'][source['id']]
    assert stored['revision'] == source['revision'] + 1 and stored['status'] == 'retired'
    assert stored['definition'] == source['definition']
    assert effective['id'] == source['id'] and effective['revision'] == source['revision']
    assert effective['definition']['rule'] == source['definition']['rule']
    foreign_read = h.get('separate-auditor', '/api/policies?status=active')['policies']
    assert source['id'] not in {row['id'] for row in foreign_read}
    assert foreign['id'] not in {row['id'] for row in local['policies']} | local['effective'].keys()
    [retained] = [row for row in foreign_read if row['id'] == foreign['id']]
    assert retained['department_id'] == other and retained['revision'] == foreign['revision']
    h.get('staff', '/api/policies?status=retired&effective=true', status=403)


def test_clinical_conversion_refuses_unequal_destination_without_writes(h, monkeypatch):
    from apps.api.serialization import record
    from packages.domain import rule_catalogue_migration as migration
    from tests.test_overtime_offered_api import offer as personal_offer
    from tests.test_rule_catalogue_v2_api import preview

    cap = h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
                    'metric': 'scheduled_hours', 'comparison': 'maximum', 'amount': 5})
    personal_offer(h, h.seed['people'][0], '2026-10-05', '2026-10-06', '08:00', '16:00',
                   required_policy_ids=[cap['id']])
    h.shift(h.workspace(), start=START, end=END, people=[])
    original = migration.after_snapshot

    def unequal(data, plan):
        after = original(data, plan)
        [line] = [line for row in after['policies'] for line in row['definition']['rule'].get('lines') or []
                  if any(pin['policy_id'] == cap['id'] for pin in line.get('source_bindings', {}).values())]
        line['numbers']['max']['value'] += 1
        return after

    def retained():
        with transaction(h.app.state.engine) as db:
            return {cls.__tablename__: [record(row) for row in db.scalars(select(cls).order_by(cls.id))]
                    for cls in (m.Policy, m.SchedulingFact, m.RuleSourceBinding, m.CatalogueConversion)} | {
                        'audit': [row.id for row in db.scalars(select(m.AuditEvent).where(
                                  m.AuditEvent.action.like('rule.catalogue.%')).order_by(m.AuditEvent.id))]}

    monkeypatch.setattr(migration, 'after_snapshot', unequal)
    plan = preview(h)
    assert not plan['blocked'] and plan['proof']['identical'] is False
    [proof] = plan['proof']['rotas']
    assert proof['expanded']['equal'] is False and proof['quota']['equal'] is False
    before = retained()
    refused = h.command('coordinator', 'rule.migrate_to_catalogue', {
        'version': 2, 'plan_hash': plan['plan_hash'], 'reason': 'Reject a changed synthetic bound'}, status=409)
    assert refused['error']['code'] == 'EQUIVALENCE_FAILED'
    assert retained() == before


def test_clinical_converted_weekend_prerequisite_pause_keeps_other_people_and_days(h):
    from datetime import date

    from tests.test_overtime_offered_api import offer as personal_offer
    from tests.test_rule_catalogue_v2_api import preview, proposed

    person, peer = h.seed['people'][:2]
    cap = h.policy({'kind': 'max_consecutive_weekends', 'maximum': 2, 'weekend_start': 5, 'weekend_days': 2})
    facts = [personal_offer(h, pid, '2026-10-10', '2026-10-12', '08:00', '16:00',
                            required_policy_ids=[cap['id']]) for pid in (person, peer)]
    w = h.workspace(end='2026-10-12')
    for day in ('2026-10-10', '2026-10-11'):
        w = h.shift(w, start=day+'T08:00:00+02:00', end=day+'T12:00:00+02:00', people=[])['workspace']
    [proof] = preview(h)['proof']['rotas']
    assert all(proof[key]['equal'] is True for key in ('expanded', 'quota', 'score', 'model'))
    conversion = proposed(h)
    activated = h.command('approver', 'rule.catalogue.activate', {'reason': 'Approve the synthetic weekend conversion'},
                          conversion['id'], conversion['revision'])['record']
    assert activated['status'] == 'active'
    [binding] = [row for row in activated['plan']['bindings'] if row['source_policy_id'] == cap['id']]
    assert binding['source_revision'] == cap['revision']
    [target] = binding['destinations']
    [destination] = [row for row in activated['plan']['targets'] if row['row']['id'] == target['id']]
    assert target['kind'] == 'policy' and destination['catalogue_id'] == 'weekends_in_a_row'

    def check(workspace):
        data = resolved_rule_context(h.snapshot(workspace))
        [captured] = [row for row in data['policies'] if row['id'] == cap['id']]
        rule = captured['definition']['rule']
        assert (rule['kind'], rule['maximum'], rule['weekend_start'], rule['weekend_days'], captured['definition']['severity']) == (
            'max_consecutive_weekends', 2, 5, 2, 'mandatory')
        shifts = sorted(data['shifts'], key=lambda row: row['start'])
        assert [date.fromisoformat(row['start'][:10]).weekday() for row in shifts] == [5, 6]
        answers = {}
        for pid, fact in zip((person, peer), facts, strict=True):
            [offer_row] = [row for row in data['policies'] if row['id'] == fact['id']]
            assert offer_row['status'] == 'active' and offer_row['revision'] == fact['revision']
            assert offer_row['definition']['rule']['required_policy_ids'] == [cap['id']]
            answers[pid] = [allocation_overtime_allowed(data, shift, pid, participant={
                'person_id': pid, 'start': shift['start'], 'end': shift['end'], 'participation': 'staff', 'overtime': True,
            }) for shift in shifts]
        return answers

    w = h.detail(w)['workspace']
    assert check(w) == {person: [True, True], peer: [True, True]}
    adjustment = {'policy_id': target['id'], 'line_id': target['line_id'], 'number': 'max', 'mode': 'off',
                  'person_id': person, 'starts_on': '2026-10-10', 'ends_on': '2026-10-11'}
    h.command('coordinator', 'workspace.rule_adjust', {**adjustment, 'reason': 'Pause one weekend cap for one day'},
              w['id'], w['revision'])
    reopened = h.get('approver', '/api/workspaces/' + w['id'])['workspace']
    assert reopened['revision'] == w['revision'] + 1
    [saved] = reopened['rule_adjustments']
    assert {key: saved[key] for key in adjustment} == adjustment and saved['policy_revision'] == 1
    answers = check(reopened)
    assert answers[peer] == [True, True] and answers[person][1] is True
    assert answers[person][0] is False
