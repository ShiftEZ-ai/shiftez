"""Focused regression coverage for the privileged platform step-up policy."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from apps.api.errors import Problem
from apps.api.services.auth_assurance import (
    PHISHING_RESISTANT,
    PRIVILEGED_WRITES_DISABLED,
    STEP_UP_REQUIRED,
    claim_from_oidc_claims,
    require_recent_phishing_resistant_step_up,
    require_recovery_authority,
)
from apps.api.settings import Settings

NOW = datetime(2026, 10, 3, 7, tzinfo=UTC)
SETTINGS = Settings(environment="test", privileged_step_up_grace_seconds=300)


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
                    Settings(environment="test", privileged_writes_kill_switch=True))
    assert (error.code, error.status) == (PRIVILEGED_WRITES_DISABLED, 503)


def test_oidc_webauthn_claim_is_the_only_claim_that_establishes_assurance():
    assert claim_from_oidc_claims({"amr": ["mfa"], "auth_time": NOW.timestamp()}, now=NOW) == (None, None)
    assurance, issued = claim_from_oidc_claims({"amr": ["webauthn"], "auth_time": NOW.timestamp()}, now=NOW)
    assert assurance == PHISHING_RESISTANT and issued == NOW


@pytest.mark.parametrize("seconds", [0, 3601])
def test_step_up_grace_window_is_bounded(seconds):
    with pytest.raises(RuntimeError, match="ROTA_PRIVILEGED_STEP_UP_GRACE_SECONDS"):
        Settings(environment="test", privileged_step_up_grace_seconds=seconds).check(require_authentication=False)


@pytest.mark.parametrize("claims", [
    {"amr": "webauthn"}, {"acr": ["fido2"]}, {"amr": ["webauthn", None]},
    {"amr": ["webauthn"], "auth_time": True}, {"acr": "fido2", "auth_time": None},
    {"amr": ["webauthn"], "auth_time": NOW.timestamp() + 31},
])
def test_invalid_authentication_evidence_is_not_assurance(claims):
    assert claim_from_oidc_claims({"auth_time": NOW.timestamp(), **claims}, now=NOW) == (None, None)


def test_configured_grace_is_inclusive_and_cannot_be_extended_by_session_refresh():
    settings = Settings(environment="test", privileged_step_up_grace_seconds=45)
    operator = actor(auth_assurance=PHISHING_RESISTANT, auth_assurance_at=NOW - timedelta(seconds=45))
    require_recent_phishing_resistant_step_up(operator, settings, moment=NOW)
    operator.auth_assurance_at -= timedelta(microseconds=1)
    assert refused(operator, settings).code == STEP_UP_REQUIRED


@pytest.mark.parametrize("disabled,issuer,subject", [
    (False, "maintenance", "owner"), (True, "local-development", "maintenance"), (True, "maintenance", "unrelated"),
])
def test_maintenance_session_label_alone_confers_no_recovery_access(disabled, issuer, subject):
    from scripts.system_command import MAINTENANCE_ISSUER, MAINTENANCE_SUBJECT
    identity = SimpleNamespace(disabled=disabled, issuer=MAINTENANCE_ISSUER if issuer == "maintenance" else issuer,
                               subject=MAINTENANCE_SUBJECT if subject == "owner" else subject)
    db = SimpleNamespace(get=lambda model, key: identity)
    with pytest.raises(Problem) as denied:
        require_recovery_authority(db, actor(session_id="maintenance", identity_id="owner"), SETTINGS)
    assert denied.value.code == STEP_UP_REQUIRED
