"""Person workload: issued sources, shared metric meanings, scoped rules and bounded reads."""
import copy
from datetime import date, datetime, timedelta
from time import process_time
import uuid

import pytest

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import transaction
from apps.api.services.person_workload import _limits, _rota_display_end, _scope_mentions_person, _totals, read
from packages.contracts.schemas import PERMISSIONS, ROLE_NAMES
from packages.domain.quotas import METRIC_VERSION as QUOTA_METRIC_VERSION
from packages.domain.time import aware, local_midnight
from tests.governance_support import identity
from tests.rota_strategies import policy as synthetic_policy, uid
from tests.test_changes_inside_a_duty import SUNDAY, world as changed_rank_world
from tests.test_replaced_limits import DUTIES, rota as replaced_limits_rota
from tests.test_backend_reads_scale import insert_read_policies, read_department, scale_read_quota
from tests.test_rule_templates import activate, propose
from tests.test_performance_budget import python_budget
from . import once_a_minute


def endpoint(person, **query):
    return '/api/people/' + person + '/workload?on=2026-10-06' + ''.join('&' + k + '=' + v for k, v in query.items())


def periods(result):
    return {row['key']: row for row in result['periods']}


def test_workload_endpoint_accepts_duties_per_period_clinic_weekday_scope(h):
    """A fixed duties-per-period maximum with a clinic and weekday scope must stay readable on a person record."""
    from packages.domain.time import now

    clinic = h.seed['services'][0]
    first = now().astimezone().date().replace(day=1)
    until = first.replace(year=first.year + 1).isoformat()
    quota = {
        'starts_on': first.isoformat(), 'ends_on': until, 'metric': 'duties',
        'assignment_type_ids': [], 'participation': [], 'overtime': 'exclude',
        'window_days': 28, 'window_alignment': 'fixed', 'prorate_department_days': False,
        'reference_days': 28, 'rounding': 'nearest',
    }
    from .test_browser_rule_catalogue import catalogue_rule, line
    rule = catalogue_rule(h, 'duties_per_period', [line(
        {'max': {'value': 2, 'level': 'mandatory'}}, weekdays=[4, 5],
        where={'conditions': [{'field': 'service_ids', 'values': [clinic]}]},
        settings={'block_quota': quota}, starts_on=first.isoformat(), ends_on=until,
    )])
    from .test_browser_person_profile import related
    related(h)
    pubs = h.get('coordinator', '/api/publications')['publications']
    starts_on = max(pubs, key=lambda p: p['starts_on'])['starts_on']
    card = h.get('coordinator', f"/api/people/{h.seed['people'][0]}/card")
    assert card['workload']
    result = h.get('coordinator', f"/api/people/{h.seed['people'][0]}/workload?on={starts_on}")

    assert result['person_id'] == h.seed['people'][0]
    quota_rows = [row for period in result['periods'] for row in period['quotas']
                  if row['policy_name'] == 'Duties per period']
    assert quota_rows
    assert all(row['scope']['service_ids'] == [clinic] and row['scope']['weekdays'] == [4, 5]
               for row in quota_rows)


def test_workload_keeps_unaffected_colleague_limit_when_another_person_changes_rank():
    general = synthetic_policy('rank workload', {'kind': 'max_hours', 'hours': 40, 'window': 'week'},
                               {'conditions': {'match': 'all', 'conditions': [
                                   {'field': 'category_ids', 'op': 'any', 'values': [uid('rank')]}
                               ]}})
    data = changed_rank_world(SUNDAY, [general], [('p0', 'rank', 7)])
    for membership in data['memberships']:
        if membership['person_id'] == uid('p1'):
            membership['category_id'] = uid('rank')
    rows = _limits(data, uid('p1'), date(2027, 6, 14), date(2027, 6, 21))
    assert [(row['maximum'], row['actual']) for row in rows] == [(40.0, 18.0)]


def test_workload_shows_overridden_general_limit_when_person_has_zero_shifts():
    general = synthetic_policy('general max hours', {'kind': 'max_hours', 'hours': 40, 'window': 'week'})
    clinic = synthetic_policy('clinic max hours', {'kind': 'max_hours', 'hours': 48, 'window': 'week'}, DUTIES['a clinic'],
                              overrides=[general['id']])
    data = replaced_limits_rota([], [general, clinic])
    rows = _limits(data, uid('p0'), date(2027, 6, 14), date(2027, 6, 21))
    assert {(row['policy_name'], row['maximum'], row['actual']) for row in rows} == {
        ('general max hours', 40.0, 0), ('clinic max hours', 48.0, 0)}


def test_negative_person_selector_does_not_make_a_scope_person_specific():
    """A selector excluding Bob still describes the general population for Alice's workload."""
    scope = {'conditions': {'match': 'all', 'conditions': [
        {'field': 'person_ids', 'op': 'none', 'values': [uid('bob')]},
    ]}}
    assert not _scope_mentions_person(scope, uid('alice'))


@pytest.mark.parametrize('has_shifts', [True, False], ids=['with shifts', 'with zero shifts'])
def test_workload_keeps_rank_limit_overridden_by_clinic_when_colleague_changes_rank(has_shifts):
    """Rank-scoped 40 h overridden by Clinic A 48 h while p0 changes rank keeps p1's rank limit with or without shifts."""
    general = synthetic_policy('rank max hours', {'kind': 'max_hours', 'hours': 40, 'window': 'week'},
                               {'conditions': {'match': 'all', 'conditions': [
                                   {'field': 'category_ids', 'op': 'any', 'values': [uid('rank')]},
                               ]}})
    clinic = synthetic_policy('clinic max hours', {'kind': 'max_hours', 'hours': 48, 'window': 'week'},
                              DUTIES['a clinic'], overrides=[general['id']])
    data = changed_rank_world(SUNDAY if has_shifts else [], [general, clinic], [('p0', 'rank', 7)])
    for membership in data['memberships']:
        if membership['person_id'] == uid('p1'):
            membership['category_id'] = uid('rank')
    rows = _limits(data, uid('p1'), date(2027, 6, 14), date(2027, 6, 21))
    by_name = {row['policy_name']: (row['maximum'], row['actual']) for row in rows}
    assert by_name['rank max hours'][0] == 40.0
    assert by_name['clinic max hours'][0] == 48.0
    if not has_shifts:
        assert by_name == {'rank max hours': (40.0, 0), 'clinic max hours': (48.0, 0)}


def test_workload_preserves_explicit_person_exclusion_rule_for_other_people():
    """An explicit `person_ids op='none' [p0]` rule stays visible for p1 and hidden for p0."""
    excluded = synthetic_policy('everyone except p0', {'kind': 'max_hours', 'hours': 36, 'window': 'week'},
                                {'conditions': {'match': 'all', 'conditions': [
                                    {'field': 'person_ids', 'op': 'none', 'values': [uid('p0')]},
                                ]}})
    data = changed_rank_world(SUNDAY, [excluded], [])
    alice_rows = _limits(data, uid('p1'), date(2027, 6, 14), date(2027, 6, 21))
    bob_rows = _limits(data, uid('p0'), date(2027, 6, 14), date(2027, 6, 21))
    assert [(row['policy_name'], row['maximum'], row['actual']) for row in alice_rows] == [
        ('everyone except p0', 36.0, 18.0)]
    assert bob_rows == []



def test_person_workload_does_not_mutate_the_input_snapshot():
    general = synthetic_policy('immutable max hours', {'kind': 'max_hours', 'hours': 40, 'window': 'week'})
    data = changed_rank_world(SUNDAY, [general], [('p0', 'rank', 7)])
    before = copy.deepcopy(data)
    _limits(data, uid('p0'), date(2027, 6, 14), date(2027, 6, 21))
    assert data == before


@pytest.mark.parametrize('role', ROLE_NAMES)
def test_workload_read_permissions_follow_existing_fairness_roles(h, role):
    if role not in h.seed['identities']:
        identity(h, role, [role])
    person, other, _ = h.seed['people']
    team = role in PERMISSIONS['fairness.read_team']
    expected = 200 if team or role == 'staff' else 403
    result = h.get(role, endpoint(person), status=expected)
    if expected == 200:
        assert result['person_id'] == person
        assert result['unsupported_metrics'] == ['nights']
    h.get(role, endpoint(other), status=200 if team else 403)


def test_unlinked_staff_and_people_without_department_affiliation_are_denied(h):
    identity(h, 'unlinked', ['staff'])
    h.get('unlinked', endpoint(h.seed['people'][0]), status=403)
    with transaction(h.app.state.engine, write=True) as db:
        person = m.Person(organisation_id=db.get(m.Person, h.seed['people'][0]).organisation_id,
                          display_name='Unrelated synthetic employee')
        db.add(person)
        db.flush()
        person_id = person.id
    h.get('admin', endpoint(person_id), status=404)


def test_workload_counts_current_publications_once_and_drafts_only_when_selected(h):
    person = h.seed['people'][0]
    w = h.shift(h.workspace(), people=[person])['workspace']
    publication = h.publish(w)['publication_id']
    amendment = h.detail(h.workspace(base=publication))['workspace']
    amendment = h.shift(amendment, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', people=[person])['workspace']
    published = periods(h.get('staff', endpoint(person)))
    selected = periods(h.get('coordinator', endpoint(person, workspace_id=amendment['id'])))
    assert published['this_rota']['totals']['duties'] == 1
    assert selected['this_rota']['totals']['duties'] == 2
    h.get('staff', endpoint(person, workspace_id=amendment['id']), status=403)
    h.publish(amendment)
    replaced = periods(h.get('coordinator', endpoint(person)))
    assert replaced['this_rota']['totals']['duties'] == 2
    assert replaced['this_month']['totals']['hours'] == 8
    assert replaced['rolling_12_weeks']['totals']['duties'] == 2


def test_workload_uses_effective_until_for_replaced_rotas(h):
    person = h.seed['people'][0]
    w = h.shift(h.workspace(), people=[person])['workspace']
    w = h.shift(w, '2026-10-08T08:00:00+02:00', '2026-10-08T12:00:00+02:00', people=[person])['workspace']
    publication = h.publish(w)['publication_id']
    replacement = h.command('coordinator', 'workspace.create', {
        'name': 'Synthetic replacement', 'starts_on': '2026-10-07', 'ends_on': '2026-10-11',
        'replaces_publication_id': publication})['workspace']
    replacement = h.shift(replacement, '2026-10-09T08:00:00+02:00', '2026-10-09T12:00:00+02:00', people=[person])['workspace']
    h.publish(replacement)
    result = periods(h.get('coordinator', endpoint(person)))
    assert result['this_month']['totals']['duties'] == 2  # October 4 + 9; October 8 is no longer in force.
    assert result['this_rota']['ends_on'] == '2026-10-07'


def test_workload_rota_period_reaches_the_limit_window_of_an_overnight_duty(h):
    person = h.seed['people'][0]
    workspace = h.workspace('Synthetic Sunday night', '2026-10-04', '2026-10-13')
    workspace = h.shift(workspace, '2026-10-11T22:00:00+02:00', '2026-10-12T06:00:00+02:00',
                        people=[person])['workspace']
    h.publish(workspace)
    h.policy({'kind': 'max_hours', 'hours': 4}, {'person_id': person}, severity='advisory')

    rota = periods(h.get('coordinator', endpoint(person)))['this_rota']

    assert rota['starts_on'] == '2026-10-04'
    assert rota['ends_on'] == '2026-10-18'


def test_limits_returns_every_week_in_a_four_week_range(h):
    person = h.seed['people'][0]
    workspace = h.workspace('Synthetic four week ceiling', '2026-10-04', '2026-11-01')
    for day in (4, 11, 18, 25):
        workspace = h.shift(workspace, f'2026-10-{day:02d}T08:00:00+02:00',
                            f'2026-10-{day:02d}T12:00:00+02:00', people=[person])['workspace']
    policy = h.policy({'kind': 'max_duties', 'maximum': 2, 'window': 'week'}, {'person_id': person})
    data = h.snapshot(workspace)
    rows = [row for row in _limits(data, person, date(2026, 10, 4), date(2026, 11, 1))
            if row['policy_id'] == policy['id']]
    assert len(rows) == 4
    starts = [datetime.fromisoformat(row['start']) for row in rows]
    assert len({start.date() for start in starts}) == 4
    assert [later - earlier for earlier, later in zip(starts, starts[1:])] == [timedelta(days=7)] * 3


def test_workload_rota_period_reaches_the_month_quota_of_an_overnight_duty(h):
    person = h.seed['people'][0]
    workspace = h.workspace('Synthetic Sunday night quota', '2026-10-04', '2026-10-13')
    workspace = h.shift(workspace, '2026-10-11T22:00:00+02:00', '2026-10-12T06:00:00+02:00',
                        people=[person])['workspace']
    h.publish(workspace)
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
              'metric': 'duties', 'comparison': 'target', 'amount': 1}, {'person_id': person}, severity='advisory')

    rota = periods(h.get('coordinator', endpoint(person)))['this_rota']

    assert rota['ends_on'] == '2026-11-01'
    assert any(row['starts_on'] == '2026-10-01' and row['ends_on'] == '2026-11-01'
               for row in rota['quotas'])


def test_rota_display_end_includes_a_quota_window_reached_by_an_overnight_duty():
    person = 'synthetic-person'
    data = {'organisation': {'timezone': 'Etc/GMT-2', 'week_start': 6}, 'policies': []}
    shifts = [{'start': '2026-10-11T22:00:00+02:00', 'end': '2026-10-12T06:00:00+02:00',
               'participants': [{'person_id': person, 'start': '2026-10-11T22:00:00+02:00',
                                 'end': '2026-10-12T06:00:00+02:00'}]}]

    assert _rota_display_end(data, person, date(2026, 10, 4), date(2026, 10, 12), shifts,
                             [(local_midnight(date(2026, 10, 1), 'Etc/GMT-2'),
                               local_midnight(date(2026, 11, 1), 'Etc/GMT-2'))]) == date(2026, 11, 1)


def test_workload_compares_exact_quota_bounds_and_dated_person_line_limits(h):
    person, other, _ = h.seed['people']
    w = h.shift(h.workspace(), people=[person])['workspace']
    w = h.shift(w, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', people=[person])['workspace']
    h.publish(w)
    quota = h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
                      'metric': 'duties', 'comparison': 'target', 'amount': 3},
                     {'person_id': person}, severity='advisory')
    cap = activate(h, propose(h, {'kind': 'max_duties', 'maximum': 5},
                   per_person=[{'person_id': person, 'amount': 2, 'starts_on': '2026-10-05'}]))
    h.policy({'kind': 'max_hours', 'hours': 40}, {'person_id': other})
    result = periods(h.get('staff', endpoint(person)))['this_month']
    row = next(r for r in result['quotas'] if r['policy_id'] == quota['id'])
    assert (row['starts_on'], row['ends_on'], row['actual'], row['amount'], row['status']) == (
        '2026-10-01', '2026-11-01', 2, 3, 'below_target')
    limits = [r for r in result['limits'] if r['policy_id'] == cap['id']]
    week_start = local_midnight(date(2026, 10, 4), 'Etc/GMT-2')
    # Once a dated person line is in force it counts its whole weekly window (the full-window design), so it sees both duties.
    assert {(r['maximum'], r['actual']) for r in limits if aware(r['start']) == week_start} == {(5, 1), (2, 2)}
    assert not [r for r in result['limits'] if r['kind'] == 'max_hours']


@pytest.mark.parametrize('op', ['any', 'none'])
def test_workload_date_set_limits_and_quotas_match_validator(h, op):
    person = h.seed['people'][0]
    dates = h.configure('date_sets', {'name': 'Workload holidays', 'entries': [
        {'id': str(uuid.uuid4()), 'name': 'Holiday', 'first_day': '2026-10-06',
         'last_day': '2026-10-06', 'repeat': 'once'}]})['record']
    scope = {'person_id': person, 'conditions': {'conditions': [
        {'field': 'date_set_ids', 'op': op, 'values': [dates['id']], 'entry_names': ['Holiday']}]}}
    cap = h.policy({'kind': 'max_hours', 'hours': 1}, scope, severity='advisory')
    quota = h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
                      'metric': 'reserved_hours', 'comparison': 'maximum', 'amount': 1}, scope, severity='advisory')
    workspace = h.workspace()
    for day in ('06', '07'):
        workspace = h.shift(workspace, f'2026-10-{day}T08:00:00+02:00',
                            f'2026-10-{day}T12:00:00+02:00', people=[person])['workspace']
    validation = h.detail(workspace)['workspace']['validation']
    checked_limit = next(row for row in validation['findings']
                         if row['rule_id'] == cap['id'] and row['code'] == 'MAX_HOURS')
    checked_quota = next(row for row in validation['quota_report']['rows'] if row['policy_id'] == quota['id'])
    assert checked_limit['detail']['actual'] == checked_quota['actual'] == 4
    h.publish(workspace)
    result = h.get('staff', endpoint(person))
    rota = periods(result)['this_rota']
    limit = next(row for row in rota['limits'] if row['policy_id'] == cap['id'])
    counted = next(row for row in rota['quotas'] if row['policy_id'] == quota['id'])
    assert result['rule_basis'] == 'current_rules' and rota['complete'] is True
    assert rota['totals']['hours'] == 8
    assert limit['actual'] == checked_limit['detail']['actual'] == 4
    assert counted['actual'] == checked_quota['actual'] == 4
    assert counted['status'] == checked_quota['status'] == 'above_maximum'


def test_totals_use_planned_presence_units_and_reserved_limit_envelopes(h):
    person = h.seed['people'][0]
    w = h.shift(h.workspace(), people=[person])['workspace']
    data = h.snapshot(w)
    shift = data['shifts'][0]
    participant = shift['participants'][0]
    shift['end'] = participant['end'] = '2026-10-04T16:00:00+02:00'
    participant.update(overtime=True, team_lead=True, segments=[
        {'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T10:00:00+02:00'},
        {'start': '2026-10-04T12:00:00+02:00', 'end': '2026-10-04T16:00:00+02:00'}])
    shift['type_snapshot']['definition'].update(session_units=2, session_unit_basis='proportional')
    totals = _totals(data, person, date(2026, 10, 4), date(2026, 10, 11))
    assert totals == {'duties': 1, 'hours': 6, 'reserved_hours': 8, 'session_units': 1.5,
                      'overtime_duties': 1, 'overtime_hours': 6, 'overtime_offered_hours': 0, 'lead_turns': 1, 'nights': None}
    cap = h.policy({'kind': 'max_hours', 'hours': 10})
    data['policies'] = [cap]
    assert next(r for r in _limits(data, person, date(2026, 10, 4), date(2026, 10, 11))
                if r['start'] == '2026-10-03T22:00:00+00:00')['actual'] == 8
    shift['start'] = participant['start'] = '2026-10-31T22:00:00+02:00'
    shift['end'] = participant['end'] = '2026-11-01T02:00:00+02:00'
    participant['segments'] = []
    shift['type_snapshot']['definition']['session_unit_basis'] = 'fixed'
    november = _totals(data, person, date(2026, 11, 1), date(2026, 12, 1))
    assert november == {'duties': 0, 'hours': 2, 'reserved_hours': 2, 'session_units': 0,
                        'overtime_duties': 0, 'overtime_hours': 2, 'overtime_offered_hours': 0, 'lead_turns': 0, 'nights': None}


@pytest.fixture(scope='module')
def person_workload_scale(scale_harness):
    h = scale_harness('h')
    w = h.workspace('Synthetic department scale', '2026-10-01', '2026-11-01')
    with transaction(h.app.state.engine, write=True) as db:
        person = db.get(m.Person, h.seed['people'][0])
        department = db.get(m.Department, h.seed['department_id'])
        organisation = db.get(m.Organisation, department.organisation_id)
        peers = [m.Person(organisation_id=person.organisation_id, display_name='Synthetic peer ' + str(i)) for i in range(147)]
        db.add_all(peers)
        db.flush()
        people = h.seed['people'] + [p.id for p in peers]
        db.add_all(m.Membership(department_id=department.id, person_id=peer.id,
                                category_id=h.seed['category'], starts_on=date(2020, 1, 1)) for peer in peers)
        typ = db.get(m.AssignmentType, h.seed['type'])
        shifts = []
        for index in range(500):
            start = datetime.fromisoformat('2026-10-01T08:00:00+02:00') + timedelta(days=index % 30)
            shifts.append({'id': str(uuid.uuid4()), 'workspace_id': w['id'], 'assignment_type_id': typ.id,
                           'type_snapshot': {'name': typ.name, 'definition': copy.deepcopy(typ.definition)},
                           'service_ids': [], 'location_id': None, 'cancelled': False,
                           'start': start.isoformat(), 'end': (start + timedelta(hours=4)).isoformat(),
                           'participants': [{'id': str(uuid.uuid4()), 'person_id': people[index % len(people)],
                                             'start': start.isoformat(), 'end': (start + timedelta(hours=4)).isoformat(),
                                             'participation': 'staff', 'overtime': False}]})
        db.add(m.Publication(department_id=department.id, workspace_id=w['id'], sequence=1,
                             starts_on=date(2026, 10, 1), ends_on=date(2026, 11, 1), current=True,
                             published_by=h.seed['identities']['coordinator'],
                             validation={'contracts': {'block_quota': QUOTA_METRIC_VERSION, 'programmes': 'programmes-v1'}},
                             fingerprint='synthetic',
                             snapshot={'workspace': {**w, 'status': 'published'}, 'shifts': shifts,
                                       'timezone': organisation.timezone, 'metric_version': 'scheduled-v2'}))
        actor = Actor(h.seed['identities']['coordinator'], department.id, organisation.id, 'Synthetic reader',
                      frozenset({'coordinator'}), None, str(uuid.uuid4()))
    insert_read_policies(h, [scale_read_quota(h, w)])
    statements = []
    def count_statement(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)
    once_a_minute.listen(h.app.state.engine, count_statement)
    try:
        started = process_time()
        with transaction(h.app.state.engine) as db:
            result = read(db, actor, people[0], on=date(2026, 10, 6))
        elapsed = process_time() - started
    finally:
        once_a_minute.remove(h.app.state.engine, count_statement)
    return result, statements, elapsed


def test_department_scale_workload_read_has_a_fixed_query_and_runtime_budget(person_workload_scale):
    result, statements, _ = person_workload_scale
    month = periods(result)['this_month']
    assert month['totals']['duties'] == 4
    assert month['complete'] and any(row['comparison'] == 'minimum' and row['actual'] == 4
                                     for row in month['quotas'])
    assert len(statements) <= 32, 'Workload must batch department records rather than query per person or duty'
    assert sum('publications.snapshot' in statement for statement in statements) == 1, (
        'Select the workload context without fetching large publication payloads twice')


@pytest.mark.cpu_budget
def test_department_scale_workload_read_has_a_fixed_query_and_runtime_budget_cpu_budget(person_workload_scale):
    _, _, elapsed = person_workload_scale
    assert elapsed < python_budget(1), f'150 people and 500 duties must remain a bounded read: {elapsed:.3f}s'


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_department_scale_workload_bounds_duty_applicability(scale_harness, monkeypatch, backend):
    from apps.api.snapshots import workspace_shifts
    from packages.domain import validation

    h = scale_harness(backend)
    w = read_department(h, quota=True)
    with transaction(h.app.state.engine) as db:
        shifts = workspace_shifts(db, w['id'])
    assert len(shifts) >= 500
    person = shifts[0]['participants'][0]['person_id']
    calls = 0
    original = validation.workload_matches

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(validation, 'workload_matches', counted)
    result = periods(h.get('coordinator', endpoint(person, workspace_id=w['id'])))
    rota = result['this_rota']
    assert rota['limits']
    assert rota['complete'] and any(
        row['person_id'] == person and row['line_id'] and row['comparison'] == 'minimum' and row['actual'] > 0
        and row['starts_on'] < rota['starts_on'] < row['ends_on']
        and 'proration' in row and 0 < row['amount'] < row['proration']['configured_amount']
        for row in rota['quotas'])
    assert 0 < calls <= 2_000, f'{calls} duty applicability checks for one person with 1,000 department rules'


def test_workload_resolves_department_rules_once_for_every_period(scale_harness, monkeypatch):
    from apps.api.services import person_workload
    from packages.domain import conditions

    h = scale_harness('h')
    w = read_department(h, quota=True)
    person = h.seed['people'][0]
    resolved, indexed, offered = [], [], []
    active, index, offers = person_workload.active_rules, conditions.source_index, person_workload.offered_context

    def counted_rules(policies, *args, context=None, **kwargs):
        rules = active(policies, *args, context=context, **kwargs)
        # Every period reads this one list, so resolving it again must change nothing.
        assert active(rules, context={**context, 'policies': rules}) == rules
        resolved.append(rules)
        return rules

    def counted_index(policies, cache=None):
        assert cache is not None, 'An unshared index is rebuilt from every rule for each line it is asked about'
        indexed.append(id(policies))
        return index(policies, cache)

    def counted_offers(data):
        offered.append(data)
        return offers(data)

    monkeypatch.setattr(person_workload, 'active_rules', counted_rules)
    monkeypatch.setattr(conditions, 'source_index', counted_index)
    monkeypatch.setattr(person_workload, 'offered_context', counted_offers)
    result = h.get('coordinator', endpoint(person, workspace_id=w['id']))
    assert len(result['periods']) == 4 and any(row['limits'] for row in result['periods'])
    assert len(resolved) <= 3 and len(offered) <= 2
