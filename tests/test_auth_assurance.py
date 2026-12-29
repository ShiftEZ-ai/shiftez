"""Focused regression coverage for the privileged platform step-up policy."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from apps.api.errors import Problem
from apps.api.services.auth_assurance import (
    PHISHING_RESISTANT,
    PRIVILEGED_WRITES_DISABLED,
    STEP_UP_REQUIRED,
    claim_from_oidc_claims,
    require_recent_phishing_resistant_step_up,
)
from apps.api.settings import Settings


NOW = datetime(2026, 10, 3, 7, tzinfo=timezone.utc)
SETTINGS = Settings(environment="test", privileged_step_up_required=True, privileged_step_up_grace_seconds=300)


def actor(**changes):
    values = {"roles": frozenset({"operator"}), "auth_assurance": None, "auth_assurance_at": None}
    values.update(changes)
    return SimpleNamespace(**values)


def refused(a, settings=SETTINGS):
    with pytest.raises(Problem) as error:
        require_recent_phishing_resistant_step_up(a, settings, moment=NOW)
    return error.value


def test_missing_assurance_fails_closed():
    error = refused(actor())
    assert (error.code, error.status) == (STEP_UP_REQUIRED, 403)


def test_stale_assurance_fails_closed():
    error = refused(actor(auth_assurance=PHISHING_RESISTANT,
                          auth_assurance_at=NOW - timedelta(seconds=301)))
    assert error.code == STEP_UP_REQUIRED


def test_recent_phishing_resistant_assurance_is_accepted():
    require_recent_phishing_resistant_step_up(
        actor(auth_assurance=PHISHING_RESISTANT, auth_assurance_at=NOW - timedelta(seconds=300)), SETTINGS, moment=NOW)


@pytest.mark.parametrize("roles", [{"operator", "installation_admin"}, {"operator", "auditor"}, {"operator", "admin"}])
def test_composite_roles_do_not_weaken_the_assurance_requirement(roles):
    error = refused(actor(roles=frozenset(roles)))
    assert error.code == STEP_UP_REQUIRED


def test_kill_switch_stops_privileged_writes_without_affecting_read_policy():
    error = refused(actor(auth_assurance=PHISHING_RESISTANT, auth_assurance_at=NOW),
                    Settings(environment="test", privileged_step_up_required=True, privileged_writes_kill_switch=True))
    assert (error.code, error.status) == (PRIVILEGED_WRITES_DISABLED, 503)


def test_oidc_webauthn_claim_is_the_only_claim_that_establishes_assurance():
    assert claim_from_oidc_claims({"amr": ["mfa"], "auth_time": NOW.timestamp()}, now=NOW) == (None, None)
    assurance, issued = claim_from_oidc_claims({"amr": ["webauthn"], "auth_time": NOW.timestamp()}, now=NOW)
    assert assurance == PHISHING_RESISTANT and issued == NOW


@pytest.mark.parametrize("seconds", [0, 3601])
def test_step_up_grace_window_is_bounded(seconds):
    with pytest.raises(RuntimeError, match="ROTA_PRIVILEGED_STEP_UP_GRACE_SECONDS"):
        Settings(environment="test", privileged_step_up_grace_seconds=seconds).check(require_authentication=False)
