"""Legacy rotation rows must not crash quota report, validation, or CP-SAT preparation."""
import copy

import pytest

from packages.domain.cp_sat import generate
from packages.domain.quotas import departmental_dates
from packages.domain.validation import evaluate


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
