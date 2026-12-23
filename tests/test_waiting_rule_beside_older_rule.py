"""A waiting version 2 rule and an approved rule of an older kind: approval, the true reason for a refusal, and which
older rules decide the department's catalogue version on its own day."""
import uuid
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.conditions import active_rules
from packages.domain.rule_lines import SCORING_DEFAULT_SOURCE, department_catalogue_version
from .clock_support import freeze_clock
from .governance_support import retire_rule
from .test_rule_catalogue_api import approve, propose
from .test_rule_catalogue_v2_api import preview

databases = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)

REST_HOURS = 11
WEEKLY_CAP = {'kind': 'max_duties', 'maximum': 9, 'window': 'week'}
OLDER = {
    'overtime': ({'kind': 'allocation_overtime'}, 'advisory'),
    'one_rota': ({'kind': 'min_rest', 'hours': 8}, 'mandatory'),
    'preference_quota': ({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 30,
                          'starts_on': '2026-10-01', 'ends_on': '2027-10-01'}, 'advisory'),
}


def number(value, key='min'):
    return {'id': str(uuid.uuid4()), 'numbers': {key: {'value': value, 'level': 'mandatory'}}}


def waiting_rest(h):
    return propose(h, 'duty_spacing', [number(REST_HOURS)], catalogue_version=2)['record']


def version(h):
    return h.get('coordinator', '/api/me')['catalogue_version']


def activate(h, record, **more):
    return h.command('approver', 'policy.activate', {'reason': 'Independent review'}, record['id'], record['revision'], **more)


def older_policy(h, rule=WEEKLY_CAP, **dates):
    """An approved older-kind rule with its own dates or switched off, through the real commands."""
    row = h.command('coordinator', 'policy.create', {'name': 'Synthetic weekly cap', 'owner': 'Department',
        'source': 'Constructed fixture', 'starts_on': '2020-01-01', 'definition': {'rule': rule}, **dates})['record']
    return activate(h, row)['record']


def short_rest(h, name='Short rest'):
    """One person's two duties, eight hours apart: against the waiting rest rule only."""
    w = h.workspace(name)
    w = h.shift(w, '2026-10-04T08:00:00+02:00', '2026-10-05T00:00:00+02:00')['workspace']
    return h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')['workspace']


def findings(h, workspace):
    checked = h.lifecycle(h.detail(workspace)['workspace'], 'validate')['workspace']['validation']['findings']
    return sorted((f['code'], f['severity'], f.get('rule_id') or '', tuple(sorted(f.get('shift_ids') or ()))) for f in checked)


@pytest.mark.parametrize('kind', OLDER)
@databases
def test_waiting_safety_rule_starts_beside_an_approved_older_rule(h, kind):
    waiting, rota = waiting_rest(h), short_rest(h)
    rule, severity = OLDER[kind]
    older = h.policy(rule, severity=severity, workspace_id=rota['id'] if kind == 'one_rota' else None)
    assert version(h) == 1
    before = findings(h, rota)
    # The proposer still cannot approve their own rule, and a role without approval rights is refused.
    h.command('coordinator', 'policy.activate', {'reason': 'Same proposer'}, waiting['id'], waiting['revision'], status=403)
    approved = activate(h, waiting)['record']
    assert approved['status'] == 'active' and approved['definition'] == waiting['definition']
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Policy, older['id'])
        assert (row.status, row.active, row.revision, row.definition) == ('active', True, older['revision'], older['definition'])
    # The saved check notices the rule that just started, and keeps everything it found before.
    after = findings(h, rota)
    assert set(before) <= set(after)
    assert {(code, severity) for code, severity, rule_id, _ in set(after) - set(before) if rule_id == waiting['id']} == {
        ('MIN_REST', 'error')}
    # Retiring it stops it. It can start again in the mixed department, and as a new proposal once the older rule is gone.
    retired = retire_rule(h, approved, 'Independent retirement')['record']
    assert findings(h, rota) == before
    restored = h.command('approver', 'policy.restore', {'reason': 'Independent restoration'}, retired['id'], retired['revision'])
    assert restored['record']['status'] == 'active' and findings(h, rota) == after
    retire_rule(h, restored['record'], 'Independent retirement')
    retire_rule(h, older, 'Independent retirement')
    again = activate(h, waiting_rest(h))['record']
    assert any(row[2] == again['id'] for row in findings(h, rota))


@databases
def test_the_order_of_the_two_approvals_does_not_matter(h):
    """Approving the older rule last was always possible. The other order leaves the same rules in force."""
    waiting, rota = waiting_rest(h), short_rest(h)

    def in_force():
        return sorted((p['kind'], p['definition']['severity'], p['definition']['rule'].get('hours') or
                       p['definition']['rule'].get('maximum') or 0) for p in active_rules(h.snapshot(h.detail(rota)['workspace']))
                      if p['kind'] in ('min_rest', 'max_duties'))

    first = activate(h, waiting)['record']
    cap = h.policy(WEEKLY_CAP)
    expected, checked = in_force(), findings(h, rota)
    retire_rule(h, first, 'Try the other order')
    retire_rule(h, cap, 'Try the other order')
    waiting = waiting_rest(h)
    h.policy(WEEKLY_CAP)
    activate(h, waiting)
    assert in_force() == expected and len(expected) == 2
    assert [row[:2] for row in findings(h, rota)] == [row[:2] for row in checked]


@databases
def test_the_conversion_stays_blocked_before_and_after_approval_until_the_rule_is_gone(h):
    """The one thing the approval settles for later: a waiting rule and a native rule both block the conversion."""
    def blocked():
        return {row['reason_code'] for row in preview(h, proof=False)['blocked']}

    waiting = waiting_rest(h)
    h.policy(WEEKLY_CAP)
    assert blocked() == {'pending_proposals'}
    approved = activate(h, waiting)['record']
    assert blocked() == {'already_converted'}
    retire_rule(h, approved, 'Independent retirement')
    assert blocked() == set()


@databases
def test_solver_and_saved_check_keep_both_versions(h):
    """CP-SAT on one mixed department: each rule alone makes a one-person rota impossible, and the plan keeps both."""
    from apps.api.main import create_app
    from packages.domain import cp_sat

    h.settings = replace(h.settings, generation_engine='cp_sat')
    h.app = create_app(h.settings, engine=h.app.state.engine)
    h.clients.clear()
    w = h.workspace('Mixed department')
    # The duties of days 4 and 5 are eight hours apart; the other two are far from everything.
    for start, end in (('04T08:00', '05T00:00'), ('05T08:00', '05T12:00'), ('07T08:00', '07T12:00'), ('09T08:00', '09T12:00')):
        w = h.shift(w, f'2026-10-{start}:00+02:00', f'2026-10-{end}:00+02:00', people=[])['workspace']
    waiting = waiting_rest(h)
    cap = h.policy({'kind': 'max_duties', 'maximum': 2, 'window': 'week'}, checked=[w])
    w = h.detail(w)['workspace']
    job = h.command('approver', 'job.create', {'workspace_id': w['id'], 'kind': 'feasibility',
        'rule_changes': [{'policy_id': waiting['id'], 'expected_revision': waiting['revision']}]}, revision=w['revision'])['job']
    assert h.process_jobs()
    h.command('approver', 'policy.activate', {'reason': 'Independent review', 'check_job_ids': [job['id']]},
              waiting['id'], waiting['revision'])
    assert version(h) == 1
    data = h.snapshot(h.detail(w)['workspace'])
    data['generation_options'] = {'mode': 'fill_gaps', 'shortlist_width': 0}

    def solved(people, *without):
        view = deepcopy(data)
        view['people'] = {ident: view['people'][ident] for ident in h.seed['people'][:people]}
        view['policies'] = [p for p in view['policies'] if p['id'] not in without]
        return cp_sat.generate(view, 5, 1, deterministic=True)

    def keeps_both(result, shifts):
        """Read the plan itself, not through the product's own checker."""
        assert result['solver_status'] == 'OPTIMAL', result['solver_status']
        spans, duties = {s['id']: (datetime.fromisoformat(s['start']), datetime.fromisoformat(s['end'])) for s in shifts}, {}
        assert {a['shift_id'] for a in result['additions']} == set(spans)
        for addition in result['additions']:
            duties.setdefault(addition['participant']['person_id'], []).append(spans[addition['shift_id']])
        for own in map(sorted, duties.values()):
            assert len(own) <= 2
            assert all(later[0] - earlier[1] >= timedelta(hours=REST_HOURS) for earlier, later in zip(own, own[1:]))

    assert solved(1, waiting['id'], cap['id'])['solver_status'] == 'OPTIMAL'
    assert solved(1, waiting['id'])['solver_status'] == 'INFEASIBLE'  # the older rule alone binds
    assert solved(1, cap['id'])['solver_status'] == 'INFEASIBLE'      # the newly approved rule alone binds
    keeps_both(solved(2), data['shifts'])
    # The worker's own run, from its own captured inputs.
    w = h.detail(w)['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation',
                                                  'generation_options': {'mode': 'fill_gaps'}}, revision=w['revision'])['job']
    assert h.process_jobs()
    keeps_both(h.get('coordinator', '/api/jobs/' + job['id'])['job']['result'], data['shifts'])
    # The saved check reads the same two rules: a rota that breaks both names both.
    rota = short_rest(h, 'Breaks both')
    rota = h.shift(h.detail(rota)['workspace'], '2026-10-07T08:00:00+02:00', '2026-10-07T12:00:00+02:00')['workspace']
    assert {waiting['id'], cap['id']} <= {row[2] for row in findings(h, rota) if row[1] == 'error'}


# On either side of the date line: the same moment is a different day in each.
@pytest.mark.parametrize('zone', ['Pacific/Auckland', 'Pacific/Honolulu'])
@databases
def test_only_rules_that_can_still_apply_decide_the_version_on_the_departments_day(h, monkeypatch, zone):
    today = date(2026, 10, 14)
    edge = datetime(2026, 10, 14, tzinfo=ZoneInfo(zone))  # the department's own midnight
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = zone
    clock = [edge - timedelta(minutes=1)]
    freeze_clock(monkeypatch, lambda: clock[0].astimezone(timezone.utc))
    ending = older_policy(h, ends_on=today.isoformat())  # the end is exclusive: its last day is the 13th
    assert version(h) == 1
    clock[0] = edge
    assert version(h) == 2
    clock[0] = edge + timedelta(minutes=1)
    fresh = propose(h, 'days_in_a_row', [number(6, 'max')], catalogue_version=2)['record']
    assert activate(h, fresh)['record']['status'] == 'active'
    retire_rule(h, ending, 'Independent retirement')
    off = older_policy(h, active=False)
    assert off['status'] == 'active' and off['active'] is False
    assert version(h) == 2
    # A rule that begins tomorrow will bind, and nothing will ask again when it starts: it counts from its approval.
    future = older_policy(h, starts_on=(today + timedelta(days=1)).isoformat())
    assert version(h) == 1
    retire_rule(h, future, 'Independent retirement')
    assert version(h) == 2


@databases
def test_a_quota_is_over_with_its_block_unless_it_repeats(h):
    quota = {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 3,
             'starts_on': '2020-01-01', 'ends_on': '2020-02-01'}
    older_policy(h, quota)
    assert version(h) == 2
    older_policy(h, {**quota, 'ends_on': None, 'repeat': True, 'window_alignment': 'calendar_month'})
    assert version(h) == 1


@databases
def test_a_refused_new_rule_names_the_older_rule_and_the_next_step(h):
    older = h.policy(WEEKLY_CAP)
    denied = propose(h, 'workload_limit', [], catalogue_version=2, status=409)['error']
    assert denied['code'] == 'DEPARTMENT_CONVERSION_REQUIRED'
    assert denied['message'] == (f'"{older["name"]}" is stored in the older form. Move it into the catalogue or retire it, '
                                 'then propose this rule again.')
    h.policy({'kind': 'min_rest', 'hours': 8})
    assert '" and 1 more rule are stored in the older form. ' in propose(
        h, 'workload_limit', [], catalogue_version=2, status=409)['error']['message']


@databases
def test_a_refused_new_rule_offers_no_conversion_that_would_be_blocked(h):
    waiting, rota = waiting_rest(h), short_rest(h)
    one_rota = h.policy({'kind': 'min_rest', 'hours': 8}, workspace_id=rota['id'])
    expected = f'"{one_rota["name"]}" is stored in the older form. Retire it, then propose this rule again.'
    # A one-rota rule never moves, and a department with its own version 2 rule cannot be converted.
    assert propose(h, 'workload_limit', [], catalogue_version=2, status=409)['error']['message'] == expected
    activate(h, waiting)
    retire_rule(h, one_rota, 'Independent retirement')
    cap = h.policy(WEEKLY_CAP)
    assert propose(h, 'workload_limit', [], catalogue_version=2, status=409)['error']['message'] == expected.replace(
        one_rota['name'], cap['name'])


def test_the_older_rule_is_named_only_to_rule_readers():
    from types import SimpleNamespace
    from apps.api.services.catalogue_version import older_form_refusal
    from packages.contracts.schemas import PERMISSIONS

    older = [{'name': 'Synthetic private cap', 'definition': {}}]
    reader = SimpleNamespace(permits=lambda *roles: bool(set(roles) & {'coordinator'}))
    other = SimpleNamespace(permits=lambda *roles: bool(set(roles) & {'staff'}))
    assert 'staff' not in PERMISSIONS['rules.read']
    assert 'Synthetic private cap' in older_form_refusal(reader, older)
    hidden = older_form_refusal(other, older)
    assert 'Synthetic private cap' not in hidden and 'older form' in hidden


@pytest.mark.parametrize('idle', ['off', 'ended'])
@databases
def test_an_idle_older_catalogue_rule_keeps_its_place(h, idle):
    """It no longer decides the version, but one catalogue place holds one rule: the refusal says so at once."""
    older = approve(h, propose(h, 'days_in_a_row', [number(6, 'max')], **({'on': False} if idle == 'off' else {}))['record'])
    if idle == 'ended':
        with transaction(h.app.state.engine, write=True) as db:  # no command dates a whole catalogue rule
            row = db.get(m.Policy, older['id'])
            row.starts_on, row.ends_on = date(2020, 1, 1), date(2020, 2, 1)
    assert version(h) == 2
    for query in ('', '?version=2&include_hidden=true'):
        h.get('coordinator', '/api/rules/catalogue' + query)
    denied = propose(h, 'days_in_a_row', [number(5, 'max')], policy_id=older['id'], revision=older['revision'],
                     catalogue_version=2, status=409)['error']
    assert denied['code'] == 'DEPARTMENT_CONVERSION_REQUIRED'
    assert denied['message'].startswith(f'"{older["name"]}" is stored in the older form. Retire it, ')
    assert propose(h, 'workload_limit', [], catalogue_version=2)['record']['status'] == 'proposed'
    retire_rule(h, older, 'Independent retirement')
    assert activate(h, propose(h, 'days_in_a_row', [number(5, 'max')], catalogue_version=2)['record'])['record']['status'] == 'active'


@databases
def test_a_waiting_line_entry_is_refused_with_the_true_reason_while_conversion_is_possible(h):
    """Spread, order and closure lines stay out of a department that could still be converted (test_rule_catalogue_v2_api
    pins it), even spread, which is a safety rule. The refusal must then be true and say how to start the rule."""
    waiting = propose(h, 'spread_evenly', [{'id': str(uuid.uuid4()), 'numbers': {'max': {'value': 1}}}],
                      catalogue_version=2)['record']
    older = h.policy(WEEKLY_CAP)
    denied = activate(h, waiting, status=409)['error']
    assert denied['code'] == 'STALE_REVISION'
    assert denied['message'] == (f'"{older["name"]}" is stored in the older form. Retire it, then approve this rule. '
                                 'Or decline this rule, move it into the catalogue and propose it again.')
    retire_rule(h, older, 'Independent retirement')
    assert activate(h, waiting)['record']['status'] == 'active'


@databases
def test_a_changed_original_is_still_refused_beside_an_older_rule(h):
    current = activate(h, waiting_rest(h))['record']
    h.policy(WEEKLY_CAP)
    changed = propose(h, 'duty_spacing', [number(12)], policy_id=current['id'], revision=current['revision'],
                      catalogue_version=2)['record']
    retire_rule(h, current, 'Retire the reviewed original')
    assert activate(h, changed, status=409)['error']['code'] == 'STALE_REVISION'


@pytest.mark.parametrize('state', ['active', 'retired-off', 'ended'])
@databases
def test_a_converted_department_admits_no_older_rule_because_it_is_idle(h, state):
    """Being ended or switched off never stands in for the provenance of a seeded default."""
    from types import SimpleNamespace
    from apps.api.errors import Problem
    from apps.api.services.policies import require_policy_version

    goal = h.policy({'kind': 'balance_goal', 'metric': 'hours', 'aim': 'equal_share'}, severity='advisory')
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, goal['id'])
        if state == 'retired-off':
            row.status, row.active = 'retired', False
        if state == 'ended':
            row.starts_on, row.ends_on = date(2020, 1, 1), date(2020, 2, 1)
        db.flush()
        actor = SimpleNamespace(department_id=h.seed['department_id'])
        successor = {**row.definition, 'replaces_id': row.id}
        for definition, retained in ((row.definition, [row]), (successor, [])):
            with pytest.raises(Problem) as refused:
                require_policy_version(db, actor, definition, retained=retained, converted='synthetic-conversion')
            assert refused.value.code == 'USE_CATALOGUE_V2'
        db.rollback()


def test_the_domain_answer_needs_a_day_to_leave_a_rule_out():
    rule = {'id': 'older', 'kind': 'max_duties', 'status': 'active', 'active': True, 'starts_on': '2020-01-01',
            'ends_on': '2026-10-14', 'source': 'Constructed fixture', 'definition': {'rule': WEEKLY_CAP}}
    day = date(2026, 10, 14)
    assert rule['source'] != SCORING_DEFAULT_SOURCE
    assert department_catalogue_version([rule]) == 1
    assert department_catalogue_version([rule], day=day) == 2
    assert department_catalogue_version([rule], day=day - timedelta(days=1)) == 1
    assert department_catalogue_version([{**rule, 'ends_on': None, 'active': False}], day=day) == 2
    assert department_catalogue_version([{**rule, 'starts_on': '2027-01-01', 'ends_on': None}], day=day) == 1
