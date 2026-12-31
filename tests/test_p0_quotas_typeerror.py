"""Legacy rotation rows must not crash quota report, validation, or CP-SAT preparation."""
import copy

from packages.domain.cp_sat import generate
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

    # The quota report is the shared evaluator used by GET /quotas and workspace.validate.
    checked = evaluate(copy.deepcopy(data))
    assert checked['quota_report']['complete']

    # CP-SAT preparation evaluates the same report before constructing constraints.
    generated = generate(copy.deepcopy(data), 5, feasibility_only=True)
    assert generated['status'] != 'invalid_inputs'


def test_quotas_export_route_survives_open_ended_legacy_rotation(h, monkeypatch):
    data = _open_ended_rotation_data(h)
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
