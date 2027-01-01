"""Pure deadline and foreground activity checks with synthetic session state."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from apps.api import auth

START = datetime(2026, 2, 1, tzinfo=UTC)
CAP = START + timedelta(hours=2)


def state(**values):
    return SimpleNamespace(**{
        "created_at": START, "last_active_at": START, "revoked": False,
        "expires_at": CAP, "expiry_unlimited": False, "remember_me": False,
        "authentication_expires_at": CAP, "context_changed": True, **values,
    })


@pytest.mark.parametrize("remembered", [False, True])
def test_activity_and_pending_marks_respect_the_sign_in_limit(remembered):
    row = state(remember_me=remembered)
    arrived = CAP - timedelta(minutes=2)
    values = auth._activity_values(row, arrived, (10, 8))
    assert values["expires_at"] == CAP
    mark = SimpleNamespace(last_active_at=arrived, expires_at=None, policy_revision=1)
    pending = auth._session_with_activity(None, row, mark, 1)
    assert auth.session_deadline(pending, (None, None)) == CAP
    assert auth.session_active(pending, arrived, (None, None))
    assert not auth.session_active(pending, CAP, (None, None))


@pytest.mark.parametrize("remembered", [False, True])
def test_destination_idle_limit_slides_inside_the_absolute_limit(remembered):
    row = state(remember_me=remembered)
    assert auth.session_deadline(row, (5, 1)) == START + timedelta(minutes=5)
    values = auth._activity_values(row, START + timedelta(minutes=4), (5, 1))
    assert values["expires_at"] == START + timedelta(minutes=9)


def test_original_remembered_sign_in_keeps_its_fixed_policy():
    row = state(remember_me=True, context_changed=False)
    assert auth.session_deadline(row, (5, 1)) == CAP
    assert auth._activity_values(row, START + timedelta(minutes=10), (5, 1))["expires_at"] == CAP


def test_unlimited_and_sliding_legacy_sessions():
    row = state(authentication_expires_at=None, context_changed=False, expiry_unlimited=True)
    assert auth.session_deadline(row, (None, None)) is None
    row.expires_at, row.expiry_unlimited = START + timedelta(minutes=5), False
    assert auth._activity_values(row, START + timedelta(minutes=4), (5, 8))["expires_at"] == (
        START + timedelta(minutes=9))


def test_fixed_legacy_term_survives_a_later_activity_mark():
    row = state(authentication_expires_at=None, remember_me=True, context_changed=False)
    mark = SimpleNamespace(last_active_at=START + timedelta(minutes=1), expires_at=CAP + timedelta(hours=1),
                           policy_revision=1)
    pending = auth._session_with_activity(None, row, mark, 1)
    assert auth.session_deadline(pending, (None, None)) == CAP
