from datetime import date

import pytest
from pydantic import ValidationError

from packages.contracts.schemas import RotationBlock, RotationInput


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
    saved = rotation(include_service_ids=[ident(4), ident(5)], exclude_service_ids=[ident(6)])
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
