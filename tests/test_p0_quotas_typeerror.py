"""Legacy rotation rows must not crash quota report, validation, or CP-SAT preparation."""
import copy
from datetime import UTC, datetime, timedelta

import pytest
from ortools.sat.python import cp_model

from packages.domain.cp_sat import generate
from packages.domain.cp_sat_quotas import add_quotas
from packages.domain.input_manifest import manifest
from packages.domain.quotas import departmental_dates
from packages.domain.quotas import _credit_amounts
from packages.domain.validation import evaluate
from packages.domain.time import aware

from .test_blank_dated import MUST, rule, world

THU = 17
NIGHT = 'night'


def _open_ended_rotation_data(h):
    workspace = h.shift(h.workspace('P0 open-ended rotation'), people=[])['workspace']
    data = h.snapshot(workspace)
    data['policies'], data['availability'], data['rotations'], data['recurring_series'] = [], [], [], []
    data['quota_context'] = {
        'complete': True, 'start': '2026-10-01T00:00:00+02:00',
        'end': '2026-11-01T00:00:00+02:00', 'publications': [],
    }
    person_id = h.seed['people'][0]
    service_id = data['shifts'][0]['service_ids'][0]
    data['rotations'].append({
        'id': 'legacy-open-ended-rotation', 'person_id': person_id,
        'department_id': data['workspace']['department_id'],
        'starts_on': '2020-01-01', 'ends_on': None,
        'service_id': service_id, 'department_available': True,
    })
    data['policies'].append({
        'id': 'legacy-rotation-quota', 'name': 'Legacy rotation quota',
        'department_id': data['workspace']['department_id'], 'revision': 1,
        'status': 'active', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None,
        'kind': 'block_quota',
        'definition': {
            'rule': {
                'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
                'metric': 'duties', 'comparison': 'minimum', 'amount': 1,
                'assignment_type_ids': [], 'participation': [], 'overtime': 'include',
                'proration_basis': 'rotation_weekdays',
            },
            'scope': {'person_id': person_id}, 'severity': 'mandatory',
        },
    })
    return data


def test_open_ended_legacy_rotation_survives_report_validation_and_cp_sat(h):
    data = _open_ended_rotation_data(h)
    away = data['rotations'][0]
    away['department_available'] = False
    away['starts_on'] = None

    # The quota report is the shared evaluator used by GET /quotas and workspace.validate.
    assert departmental_dates(
        data, data['rotations'][0]['person_id'], {}, '2026-10-01', '2026-11-01',
    ) == ()
    checked = evaluate(copy.deepcopy(data))
    assert checked['quota_report']['complete']

    # CP-SAT preparation evaluates the same report before constructing constraints.
    generated = generate(copy.deepcopy(data), 5, feasibility_only=True)
    assert generated['status'] != 'invalid_inputs'


@pytest.mark.parametrize('missing_dates', [False, True])
def test_away_rotation_with_open_or_missing_dates_survives_workspace_validate(h, monkeypatch, missing_dates):
    data = _open_ended_rotation_data(h)
    away = data['rotations'][0]
    away['department_available'] = False
    if missing_dates:
        away.pop('starts_on')
        away.pop('ends_on')
    else:
        away['starts_on'] = None
        away['ends_on'] = None

    from apps.api.services import planning

    monkeypatch.setattr(planning, 'domain_snapshot', lambda *args, **kwargs: copy.deepcopy(data))
    checked = h.command(
        'coordinator', 'workspace.validate', {'reason': 'Check open-ended away rotation'},
        data['workspace']['id'], data['workspace']['revision'], hydrate_validation=False,
    )
    assert checked['validation']['valid'] is not None
    stored = h.detail(data['workspace'])['workspace']['validation']
    assert stored['quota_report']['complete']


def test_quotas_export_route_survives_open_ended_legacy_rotation(h, monkeypatch):
    data = _open_ended_rotation_data(h)
    data['rotations'][0].update({'department_available': False, 'starts_on': None})
    from apps.api import snapshots
    from apps.api.services import planning

    monkeypatch.setattr(snapshots, 'domain_snapshot', lambda *args, **kwargs: copy.deepcopy(data))
    monkeypatch.setattr(
        planning, 'command_evaluate',
        lambda _db, snapshot, **_kwargs: evaluate(snapshot),
    )
    response = h.get(
        'coordinator',
        f"/api/workspaces/{data['workspace']['id']}/quotas?format=json",
    )
    assert response['complete']


def _split_period_snapshot(h):
    """A normal, fully dated rotation with a weekly quota line changing at local midnight."""
    workspace = h.workspace('P0 split-period overnight', start='2027-06-28', end='2027-07-05')
    data = world([16], duty=NIGHT)
    data['workspace'].update(id=workspace['id'], revision=workspace['revision'],
                             department_id=workspace['department_id'])
    for membership in data['memberships']:
        membership['department_id'] = workspace['department_id']
    for shift in data['shifts']:
        shift['workspace_id'] = workspace['id']
    for duty_type in data['types'].values():
        duty_type['department_id'] = workspace['department_id']
    person_id = data['memberships'][0]['person_id']
    quota = rule('a quota each calendar week', [(1, 1, MUST, None, None), (3, 5, MUST, THU, None)], hours=True)
    quota['department_id'] = data['workspace']['department_id']
    data['policies'] = [quota]
    data['quota_context'] = {
        'complete': True, 'start': '2027-06-01T00:00:00+00:00',
        'end': '2027-08-01T00:00:00+00:00', 'publications': [],
    }
    # Keep the production shape that triggered the crash. Rotation dates are normal and
    # no service scope fields are present.
    data['rotations'] = [{
        'id': 'normal-dated-rotation', 'person_id': person_id,
        'department_id': data['workspace']['department_id'],
        'starts_on': '2027-01-01', 'ends_on': '2027-12-31',
        'department_available': True,
    }]
    data['input_manifest'] = manifest(data)
    return data


def test_split_period_overnight_quota_has_no_typeerror_across_all_three_paths(h, monkeypatch):
    """The normal non-null rotation shape stays safe in report export, validate, and preparing."""
    data = _split_period_snapshot(h)
    checked = evaluate(copy.deepcopy(data))
    assert checked['quota_report']['complete']

    from apps.api import snapshots
    from apps.api.services import planning

    monkeypatch.setattr(snapshots, 'domain_snapshot', lambda *args, **kwargs: copy.deepcopy(data))
    monkeypatch.setattr(planning, 'domain_snapshot', lambda *args, **kwargs: copy.deepcopy(data))
    monkeypatch.setattr(
        planning, 'command_evaluate',
        lambda _db, snapshot, **_kwargs: evaluate(snapshot),
    )
    path = f"/api/workspaces/{data['workspace']['id']}/quotas?format=json"
    exported = h.get('coordinator', path)
    assert exported['complete']

    validated = h.command(
        'coordinator', 'workspace.validate', {'reason': 'Check split-period overnight quota'},
        data['workspace']['id'], data['workspace']['revision'], hydrate_validation=False,
    )
    assert validated['validation']['valid'] is not None

    prepared = generate(copy.deepcopy(data), 5, feasibility_only=True)
    assert prepared['status'] != 'invalid_inputs'


def test_split_period_session_units_use_only_the_clipped_day_parts(h):
    start = datetime(2027, 6, 30, 20, tzinfo=UTC)
    midnight = start + timedelta(hours=4)
    end = start + timedelta(hours=12)
    shift = {
        'start': start.isoformat(), 'end': end.isoformat(),
        'type_snapshot': {'definition': {'session_units': 12, 'session_unit_basis': 'proportional'}},
    }
    participant = {'person_id': 'person-1', 'start': start.isoformat(), 'end': end.isoformat()}
    result = _credit_amounts(
        {}, {'metric': 'session_units'}, shift['type_snapshot']['definition'], shift,
        participant, None, start, end, True, start, end, [(start, midnight)],
    )
    assert result['session_units'] == pytest.approx(4)


def test_cp_sat_split_period_session_units_use_only_the_clipped_day_parts(h):
    data = _split_period_snapshot(h)
    shift = data['shifts'][0]
    participant = shift['participants'][0]
    shift['type_snapshot']['definition'].update({
        'session_units': 12,
        'session_unit_basis': 'proportional',
    })
    for line in data['policies'][0]['definition']['rule']['lines']:
        line['settings']['block_quota']['metric'] = 'session_units'
    report = evaluate(copy.deepcopy(data))['quota_report']
    assert {row['metric'] for row in report['rows']} == {'session_units'}
    model = cp_model.CpModel()
    var = model.new_bool_var('split_period_session_units')
    pid = participant['person_id']
    by_person = {pid: [(shift, participant, aware(shift['start']), aware(shift['end']), var)]}
    assert add_quotas(model, data, by_person, lambda *_: None) == []
    model.maximize(var)
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    assert solver.solve(model) == cp_model.OPTIMAL
    assert solver.value(var) == 1
