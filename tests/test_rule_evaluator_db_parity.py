"""Catalogue, inspector, proposed changes and the lead pool on one real department snapshot."""
from copy import deepcopy
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import authenticate
from apps.api.db import transaction
from apps.api.serialization import record
from apps.api.services.policies import people_period
from packages.domain.cp_sat import generate
from packages.domain.leadership import catalogue_staffing_pool
from packages.domain.rule_evaluator import (
    RuleEvaluationSnapshot, evaluate_proposal_impact, evaluate_rule_reach, evaluate_schedule_rules, evaluate_staffing_pool,
)
from packages.domain.rule_lines import scope_of
from packages.domain.validation_scope import assignment_scope
from .test_one_reach_answer import among, people_of, tree
from .test_rule_catalogue_api import approve, line, propose

DAY = date(2026, 10, 5)
ROOT = '/api/rules/catalogue'


@pytest.mark.parametrize('expired', [False, True])
def test_dated_lead_pool_across_consumers(h, expired):
    first, second, learner = h.seed['people']
    tags = [h.configure('tags', {'name': f'lead-tier-{n}', 'labels': ['people']})['record'] for n in (1, 2)]
    people = {p['id']: p for p in h.get('admin', '/api/catalogues')['people']}
    for pid, tag in zip((first, second, learner), (tags[0], tags[1], tags[1]), strict=True):
        h.configure('people', {'display_name': people[pid]['display_name'], 'tags': [tag['name']]},
                    pid, people[pid]['revision'])
    services = [h.configure('services', {'name': f'Synthetic service {n}', 'short_code': f'S{n}',
                                          'starts_on': '2020-01-01'})['record']['id'] for n in (1, 2)]
    duty = h.configure('assignment_types', {'name': 'Synthetic joint duty', 'starts_on': '2020-01-01',
        'definition': {'allow_shared_services': True, 'shared_duty_reason': 'Synthetic joint service',
                       'allowed_category_ids': [h.seed['category']]}})['record']['id']
    with transaction(h.app.state.engine, write=True) as db:
        db.scalar(select(m.Membership).where(m.Membership.person_id == learner)).category_id = h.seed['trainee_category']
        other = m.Person(organisation_id=h.seed['organisation_id'], display_name='Synthetic untagged')
        db.add(other)
        db.flush()
        db.add(m.Membership(person_id=other.id, department_id=h.seed['department_id'],
                            category_id=h.seed['category'], starts_on=DAY))
    for pid in (first, second, learner):
        h.command('credentialer', 'eligibility.create', {
            'person_id': pid, 'service_id': services[0], 'scope_service_ids': services,
            'starts_on': '2026-10-01', 'ends_on': str(DAY) if expired and pid == second else None})
    order = [tree(among('tags', tag['id'])) for tag in tags]
    settings = {'team_lead_requirement': {'selection_order': order}}
    source = line(starts_on=str(DAY), numbers={'min': {'value': 2, 'level': 'mandatory'}},
                  where=tree(among('service_ids', services[1]), among('assignment_type_ids', duty)))
    draft = {'catalogue_version': 2, 'settings': settings}
    saved = approve(h, propose(h, 'team_leads', [source], **draft)['record'])
    lid = source['id']
    expected = {first} if expired else {first, second}
    day_before = DAY - timedelta(days=1)
    detail = h.get('coordinator', f'{ROOT}/team_leads/detail?version=2&day={day_before}&line_id={lid}')
    assert detail['day'] == str(DAY)
    listed = next(e for e in h.get('coordinator', f'{ROOT}?version=2&day={DAY}')['entries'] if e['id'] == 'team_leads')
    assert listed['people'] == len(expected)
    assert people_of(detail['reach'], saved['id'], lid) == expected
    response = h.client('coordinator').post(f'{ROOT}/team_leads/check', json={**draft, 'lines': [source], 'day': str(DAY)})
    assert response.status_code == 200, response.text
    preview = response.json()
    assert not preview['issues']
    assert {p['person_id'] for row in preview['reach_details']['lines'] for p in row['people']} == expected

    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, h.client('coordinator').cookies['rota_session'])
        data, a, b = people_period(db, actor, DAY, DAY + timedelta(days=1))
        policy = record(db.get(m.Policy, saved['id']))
    before = deepcopy(data)
    rule = policy['definition']['rule']
    [stored] = rule['lines']
    snapshot = RuleEvaluationSnapshot.from_people_period((data, a, b), [policy])
    assert snapshot.target_window == (DAY, DAY + timedelta(days=1))
    pool = evaluate_staffing_pool(snapshot, policy, line=stored)
    reach = evaluate_rule_reach(snapshot, policy, query_day=day_before, line=stored)
    impact = evaluate_proposal_impact(snapshot, policy, baseline_rule=policy, query_day=day_before, line=stored)
    assert reach == impact.proposed == impact.baseline
    assert reach.effective_day == DAY
    assert reach.matched_person_ids == pool.eligible_person_ids == expected
    assert pool.priority_tiers == ({first}, {second, learner})
    args = data, data['people'], scope_of(stored), a, b
    assert catalogue_staffing_pool(*args, line=stored, rule=rule) == expected
    explanation = catalogue_staffing_pool(*args, line=stored, rule=rule, explain=True)
    assert explanation.stage_counts == pool.stage_counts and explanation.shortfall == pool.shortfall
    assert data == before
    assert pool.shortfall == int(expired)
    assert pool.stage_counts == {'matched_reach': 4, 'after_category': 4, 'after_tag_tiers': 3,
                                 'after_service_eligibility': 3 - int(expired), 'after_duty_type': len(expected),
                                 'after_availability': len(expected)}
    for result in (listed, detail['entry'], detail['check'], preview):
        assert result['reach'] == {lid: len(expected)}
        warnings = [w for w in result['warnings'] if w['kind'] == 'pool_shortfall']
        if not expired:
            assert warnings == []
            continue
        [warning] = warnings
        assert (warning['required'], warning['eligible_people']) == (2, 1)
        assert warning['stage_counts'] == pool.stage_counts
        assert warning['dropoff_counts'] == pool.dropoff_counts == {
            'matched_reach': 0, 'after_category': 0, 'after_tag_tiers': 1, 'after_service_eligibility': 1,
            'after_duty_type': 1, 'after_availability': 0}

    if not expired:
        # Move the proposed line onto a real draft duty with no leads. An unchanged draft has no such finding.
        workspace = h.workspace()
        h.shift(workspace, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')
        changed = {**source, 'where': tree(among('service_ids', h.seed['services'][0]))}
        reply = h.client('coordinator').post(f'{ROOT}/team_leads/effect', json={
            'catalogue_version': 2, 'expected_policy_id': saved['id'], 'expected_revision': saved['revision'],
            'line': changed})
        assert reply.status_code == 200, reply.text
        [change] = reply.json()['effects'][lid]
        assert change['workspace_id'] == workspace['id']
        assert change['effect']['adds'] > 0 and change['effect']['clears'] == 0
        proposal = propose(h, 'team_leads', [changed], policy_id=saved['id'], revision=saved['revision'], **draft)['record']
        with transaction(h.app.state.engine) as db:
            proposed = record(db.get(m.Policy, proposal['id']))
        delta = evaluate_proposal_impact(snapshot, proposed, baseline_rule=policy, query_day=DAY, line=stored)
        assert delta.added_person_ids == {learner} and not delta.removed_person_ids

    # Create empty duties on both sides of the cutover. Composite credentials
    # authorize the exact joint duty, never either single service in isolation.
    workspace = h.workspace(name='Dated joint cover')
    for day in (day_before, DAY):
        created = h.command('coordinator', 'shift.create', {
            'workspace_id': workspace['id'], 'assignment_type_id': duty, 'service_ids': services,
            'location_id': h.seed['locations'][0], 'participants': [],
            'start': f'{day}T08:00:00+02:00', 'end': f'{day}T12:00:00+02:00',
        }, revision=workspace['revision'])
        workspace = created['workspace']
    sid = created['shift_id']
    schedule = h.snapshot(workspace)
    before_schedule = deepcopy(schedule)
    active = next(s for s in schedule['shifts'] if s['id'] == sid)
    scope = assignment_scope(schedule, [], [active])
    manual = evaluate_schedule_rules(snapshot, data=schedule)
    partial = evaluate_schedule_rules(snapshot, data=schedule, scope=scope)
    for check in (manual, partial):
        [gap] = [row for row in check.findings if row['code'] == 'LEAD_GAP']
        assert (gap['shift_id'], gap['rule_id'], gap['severity']) == (sid, saved['id'], 'error')
        assert gap['cause']['eligible_people'] == len(expected)
        assert gap['cause']['stage_counts'] == pool.stage_counts
        assert gap['cause']['dropoff_counts'] == pool.dropoff_counts
        [evidence] = check.explanation_evidence
        assert evidence['shift_id'] == sid and evidence['stage_counts'] == pool.stage_counts

    # Both tiers are potential leads, but only the first occupied tier can
    # contribute. One person per tier cannot satisfy two simultaneous leads.
    strict = generate(schedule, 5, workers=1, deterministic=True, feasibility_only=True)
    assert strict['solver_status'] == 'INFEASIBLE', strict
    solved = generate(schedule, 5, workers=1, deterministic=True, diagnostic_proposal=True)
    assert solved['solver_status'] in {'FEASIBLE', 'OPTIMAL'}, solved
    assert not solved['validation']['valid']
    assert {row['person_id'] for row in solved['candidate_evidence']
            if row['shift_id'] == sid and row['eligible_and_available']} == expected
    [decision] = solved['summary']['lead_decisions']
    assert decision['shift_id'] == sid
    people_by_tier = {row['person_id']: row['matched_tier'] for row in decision['selected'] + decision['skipped']}
    assert (people_by_tier[first], people_by_tier[second]) == (1, 2)
    [shortfall] = solved['summary']['staffing_shortfalls']
    assert shortfall == manual.explanation_evidence[0]
    assert schedule == before_schedule
    assert data == before
