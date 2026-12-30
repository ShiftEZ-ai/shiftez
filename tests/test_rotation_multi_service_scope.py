from copy import deepcopy
from datetime import date, datetime
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from apps.api.serialization import _finish_record
from apps.api.services import timeline_commands, training
from packages.domain.candidate_evidence import candidate_evidence
from packages.contracts.schemas import RotationBlock, RotationInput
from packages.domain.validation import qualification_failures
from tests.test_schedule_score import data, shift


def ident(number):
    return f"00000000-0000-0000-0000-{number:012d}"


def rotation(**changes):
    value = {
        "person_id": ident(1), "cohort_id": ident(2), "rotation_type_id": ident(3),
        "starts_on": date(2027, 1, 1), "ends_on": date(2027, 1, 8),
        **changes,
    }
    return RotationInput.model_validate(value)


def test_legacy_service_id_projects_to_one_included_service():
    saved = rotation(service_id=ident(4))
    assert saved.include_service_ids == [ident(4)]


def test_multi_service_scope_keeps_include_and_exclude_ids():
    saved = rotation(include_service_ids=[ident(4), ident(5)], exclude_service_ids=[ident(6)])  # noqa: E501
    assert saved.service_id is None
    assert saved.include_service_ids == [ident(4), ident(5)]
    assert saved.exclude_service_ids == [ident(6)]


@pytest.mark.parametrize("schema", [RotationInput, RotationBlock])
def test_scope_rejects_overlap(schema):
    value = {
        "include_service_ids": [ident(4)], "exclude_service_ids": [ident(4)],
        **({"person_id": ident(1), "cohort_id": ident(2), "starts_on": date(2027, 1, 1),
            "ends_on": date(2027, 1, 8)} if schema is RotationInput else {}),
    }
    with pytest.raises(ValidationError, match="both included and excluded"):
        schema.model_validate(value)


def test_rotation_value_reconciles_single_scope_edits_and_legacy_rows():
    source = SimpleNamespace(
        rotation_type_id=ident(3), person_id=ident(1), cohort_id=ident(2), service_id=ident(4),
        include_service_ids=[ident(4)], exclude_service_ids=[ident(6)], mentor_id=None,
        attachment_mentor_id=None, department_available=True, starts_on=date(2027, 1, 1),
        ends_on=date(2027, 8, 1),
    )
    changed_service = training._rotation_value(source, service_id=ident(5))
    assert changed_service.service_id == ident(5)
    assert changed_service.include_service_ids == [ident(5)]
    assert changed_service.exclude_service_ids == [ident(6)]

    changed_include = training._rotation_value(source, include_service_ids=[ident(4), ident(5)])
    assert changed_include.service_id is None
    assert changed_include.include_service_ids == [ident(4), ident(5)]


def test_timeline_prepare_reconciles_each_scope_field(monkeypatch):
    source = SimpleNamespace(
        id=ident(7), revision=3, rotation_type_id=ident(3), person_id=ident(1), cohort_id=ident(2),
        service_id=ident(4), include_service_ids=[ident(4)], exclude_service_ids=[ident(6)], mentor_id=None,
        attachment_mentor_id=None, department_available=True, starts_on=date(2027, 1, 1), ends_on=date(2027, 8, 1),
    )

    class Actor:
        person_id = ident(1)

        def permits(self, *roles):
            return True

    monkeypatch.setattr(timeline_commands, 'scoped', lambda db, cls, row_id, actor: source)
    monkeypatch.setattr(timeline_commands, 'person_access', lambda *args, **kwargs: None)
    monkeypatch.setattr(timeline_commands.catalogue, 'programme_write_access', lambda *args, **kwargs: None)

    value = timeline_commands.s.TimelineRotationInput(
        action='move', person_id=ident(1), rotation_id=source.id, expected_revision=3,
        starts_on=date(2027, 2, 1), service_id=ident(5), reason='Synthetic scope edit')
    [prepared], _, _ = timeline_commands._prepare(None, Actor(), value)
    assert prepared.service_id == ident(5) and prepared.include_service_ids == [ident(5)]

    value = timeline_commands.s.TimelineRotationInput(
        action='move', person_id=ident(1), rotation_id=source.id, expected_revision=3,
        starts_on=date(2027, 2, 1), include_service_ids=[ident(4), ident(5)], reason='Synthetic scope edit')
    [prepared], _, _ = timeline_commands._prepare(None, Actor(), value)
    assert prepared.service_id is None and prepared.include_service_ids == [ident(4), ident(5)]


def test_bulk_snapshot_backfills_legacy_service_scope_without_row():
    service_id = ident(4)
    value = {'id': ident(9), 'service_id': service_id, 'include_service_ids': [], 'exclude_service_ids': []}
    assert _finish_record('rotations', value) is value
    assert value['include_service_ids'] == [service_id]


def test_rotation_scope_is_shared_by_validator_and_candidate_evidence():
    session = shift('scope-duty', 4, [])
    session['service_ids'] = ['service-a']
    snapshot = data([session])
    snapshot['eligibilities'] = [{'id': 'elig-a', 'person_id': 'a', 'service_id': 'service-a',
                                  'starts_on': '2020-01-01', 'ends_on': None}]
    snapshot['rotations'] = [{'id': 'rotation-a', 'person_id': 'a', 'starts_on': '2026-10-01',
                              'ends_on': '2026-11-01', 'department_available': True,
                              'include_service_ids': ['service-a'], 'exclude_service_ids': ['service-b']}]
    a, b = datetime.fromisoformat(session['start']), datetime.fromisoformat(session['end'])
    definition = session['type_snapshot']['definition']
    assert qualification_failures(snapshot, 'a', session, definition, a, b) == []
    assert candidate_evidence(snapshot, 'a', session)['eligible_and_available']

    outside = deepcopy(session)
    outside['service_ids'] = ['service-b']
    excluded = qualification_failures(snapshot, 'a', outside, definition, a, b)
    assert excluded[0]['code'] == 'ELIGIBILITY_MISSING'
    assert excluded[0]['rotation_scope'] == 'excluded'
    evidence = candidate_evidence(snapshot, 'a', outside)
    assert evidence['exclusions'][0]['rotation_scope'] == 'excluded'


def test_catalogue_rotation_update_preserves_scope_and_rejects_overlap(h):
    programme = h.configure('programmes', {'name': 'Synthetic scope programme', 'starts_on': '2026-01-01'})['record']
    h.configure('programme_memberships', {'person_id': h.seed['people'][0], 'programme_id': programme['id'],
        'starts_on': '2026-01-01', 'ends_on': '2027-01-01'}, role='coordinator')
    cohort = h.configure('cohorts', {'name': 'Synthetic scope cohort', 'programme_id': programme['id'],
        'starts_on': '2026-01-01', 'ends_on': '2027-01-01'})['record']
    rotation_type = h.configure('rotation_types', {
        'name': 'Synthetic scope rotation', 'starts_on': '2026-01-01'}, role='coordinator')['record']
    rotation = h.configure('rotations', {
        'person_id': h.seed['people'][0], 'cohort_id': cohort['id'], 'rotation_type_id': rotation_type['id'],
        'include_service_ids': [h.seed['services'][0]], 'exclude_service_ids': [h.seed['services'][1]],
        'starts_on': '2026-10-01', 'ends_on': '2026-11-01'}, role='coordinator')['record']
    partial = h.configure('rotations', {'person_id': h.seed['people'][0], 'cohort_id': cohort['id'],
        'rotation_type_id': rotation_type['id'], 'starts_on': '2026-10-02', 'ends_on': '2026-11-01'},
        rotation['id'], rotation['revision'], role='coordinator')['record']
    assert partial['include_service_ids'] == [h.seed['services'][0]]
    assert partial['exclude_service_ids'] == [h.seed['services'][1]]
    h.configure('rotations', {'person_id': h.seed['people'][0], 'cohort_id': cohort['id'],
        'rotation_type_id': rotation_type['id'], 'exclude_service_ids': [h.seed['services'][0]],
        'starts_on': partial['starts_on'], 'ends_on': partial['ends_on']},
        partial['id'], partial['revision'], role='coordinator', status=422)
