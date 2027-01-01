"""Focused regression coverage for the privileged platform step-up policy."""
from datetime import UTC, datetime

import pytest

from apps.api.services.auth_assurance import PHISHING_RESISTANT, claim_from_oidc_claims

NOW = datetime(2026, 10, 3, 7, tzinfo=UTC)


def test_oidc_webauthn_claim_is_the_only_claim_that_establishes_assurance():
    assert claim_from_oidc_claims({"amr": ["mfa"], "auth_time": NOW.timestamp()}, now=NOW) == (None, None)
    assurance, issued = claim_from_oidc_claims({"amr": ["webauthn"], "auth_time": NOW.timestamp()}, now=NOW)
    assert assurance == PHISHING_RESISTANT and issued == NOW


@pytest.mark.parametrize("claims", [
    {"amr": "webauthn"}, {"acr": ["fido2"]}, {"amr": ["webauthn", None]},
    {"amr": ["webauthn"], "auth_time": True}, {"acr": "fido2", "auth_time": None},
    {"amr": ["webauthn"], "auth_time": NOW.timestamp() + 31},
])
def test_invalid_authentication_evidence_is_not_assurance(claims):
    assert claim_from_oidc_claims({"auth_time": NOW.timestamp(), **claims}, now=NOW) == (None, None)
