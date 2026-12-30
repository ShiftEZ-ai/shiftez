import pytest
from pydantic import ValidationError

from apps.api import models as m
from apps.api.settings import Settings
from packages.contracts.schemas import SUPPORT_LIMITS, SUPPORT_MINUTES, SupportRequest

DEPARTMENT = '00000000-0000-0000-0000-000000000001'


def request(**values):
    return SupportRequest.model_validate({
        'department_id': DEPARTMENT,
        'duration_minutes': 15,
        'ticket': 'CASE-SYNTHETIC-3659',
        'justification': 'Synthetic incident investigation',
        **values,
    })


def test_support_request_requires_ticket_and_justification():
    with pytest.raises(ValidationError):
        SupportRequest.model_validate({'department_id': DEPARTMENT, 'duration_minutes': 15,
                                       'justification': 'Synthetic incident investigation'})
    with pytest.raises(ValidationError):
        SupportRequest.model_validate({'department_id': DEPARTMENT, 'duration_minutes': 15,
                                       'ticket': 'CASE-SYNTHETIC-3659'})


def test_support_request_scope_is_read_only_by_default():
    with pytest.raises(ValidationError):
        request(scope='read_only')
    with pytest.raises(ValidationError):
        request(scoped_actions=['support.read'])
    with pytest.raises(ValidationError):
        request(write_enabled=True)


def test_support_request_rejects_missing_evidence():
    with pytest.raises(ValidationError):
        request(ticket='  ')
    with pytest.raises(ValidationError):
        request(justification='  ')


@pytest.mark.parametrize('minutes', [0, 31])
def test_support_request_duration_is_bounded(minutes):
    with pytest.raises(ValidationError):
        request(duration_minutes=minutes)


def test_support_contract_minimum_is_fifteen_minutes():
    assert SUPPORT_LIMITS['minimum_minutes'] == 15


def test_support_duration_options_end_at_the_enforced_ceiling():
    assert SUPPORT_MINUTES[-1] == SUPPORT_LIMITS['minutes']
    assert all(SUPPORT_LIMITS['minimum_minutes'] <= minutes <= SUPPORT_LIMITS['minutes']
               for minutes in SUPPORT_MINUTES)


@pytest.mark.parametrize('minutes', [14, 31])
def test_settings_reject_an_unsafe_support_ceiling(minutes):
    with pytest.raises(RuntimeError, match='SUPPORT_MAX_MINUTES'):
        Settings(environment='test', support_max_minutes=minutes).check(require_authentication=False)


def test_support_audit_rows_are_append_only():
    row = object()
    with pytest.raises(ValueError, match='append-only'):
        m.refuse_support_audit_update(None, None, row)
    with pytest.raises(ValueError, match='append-only'):
        m.refuse_support_audit_delete(None, None, row)
