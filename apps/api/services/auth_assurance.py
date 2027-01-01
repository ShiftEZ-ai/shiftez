"""Server-derived authentication assurance for privileged platform writes.

Only a verified identity-provider claim can establish this assurance.  A browser header, role, or ordinary password
session is never accepted as a substitute.  The claim is intentionally small and immutable for the lifetime of a
session so revocation and existing session liveness checks remain the source of truth.
"""
from datetime import UTC, datetime, timedelta

from apps.api import models as m

PHISHING_RESISTANT = "phishing_resistant"

# These values are interoperable OIDC amr/acr spellings used by WebAuthn-capable identity providers.  A bare mfa
# claim is deliberately excluded because it does not prove phishing resistance.
_WEBAUTHN_AMR = frozenset(("webauthn", "fido2", "fido"))
_WEBAUTHN_ACR = frozenset(("webauthn", "fido2", "phishing_resistant", "phishing-resistant"))


def claim_from_oidc_claims(
    claims: dict, *, now: datetime | None = None
) -> tuple[str | None, datetime | None]:
    """Return the trusted assurance and its authentication instant from verified OIDC claims.

    The caller must invoke this only after ``oidc.exchange`` has verified the issuer, audience, nonce and signature.
    Invalid optional claims fail closed by returning no assurance.
    """
    amr, acr = claims.get("amr"), claims.get("acr")
    strong_method = (isinstance(amr, list) and all(isinstance(item, str) for item in amr)
                     and any(item.casefold() in _WEBAUTHN_AMR for item in amr))
    if not strong_method and not (isinstance(acr, str) and acr.casefold() in _WEBAUTHN_ACR):
        return None, None
    authenticated = claims.get("auth_time")
    if type(authenticated) not in (int, float):
        return None, None
    try:
        issued = datetime.fromtimestamp(authenticated, UTC)
    except (OverflowError, OSError, ValueError):
        return None, None
    moment = now or m.now()
    if issued > moment + timedelta(seconds=30):
        return None, None
    return PHISHING_RESISTANT, issued
