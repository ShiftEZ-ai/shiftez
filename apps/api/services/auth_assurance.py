"""Server-derived authentication assurance for privileged platform writes.

Only a verified identity-provider claim can establish this assurance.  A browser header, role, or ordinary password
session is never accepted as a substitute.  The claim is intentionally small and immutable for the lifetime of a
session so revocation and the existing session liveness checks remain the source of truth.
"""
from datetime import datetime, timedelta, timezone

from apps.api import models as m
from apps.api.errors import require


PHISHING_RESISTANT = "phishing_resistant"
STEP_UP_REQUIRED = "PRIVILEGED_STEP_UP_REQUIRED"
PRIVILEGED_WRITES_DISABLED = "PRIVILEGED_WRITES_DISABLED"

# These values are the interoperable OIDC amr/acr spellings used by WebAuthn-capable identity providers.  A bare mfa
# claim is deliberately excluded because it does not prove phishing resistance.
_WEBAUTHN_AMR = frozenset(("webauthn", "fido2", "fido"))
_WEBAUTHN_ACR = frozenset(("webauthn", "fido2", "phishing_resistant", "phishing-resistant"))


def _claim_values(value):
    if isinstance(value, str):
        return (value.casefold(),)
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(item.casefold() for item in value if isinstance(item, str))
    return ()


def claim_from_oidc_claims(claims: dict, *, now: datetime | None = None) -> tuple[str | None, datetime | None]:
    """Return the trusted assurance and its authentication instant from verified OIDC claims.

    The caller must invoke this only after ``oidc.exchange`` has verified the issuer, audience, nonce and signature.
    Invalid optional claims fail closed by returning no assurance.
    """
    amr = _claim_values(claims.get("amr"))
    acr = _claim_values(claims.get("acr"))
    if not (set(amr) & _WEBAUTHN_AMR or set(acr) & _WEBAUTHN_ACR):
        return None, None
    authenticated = claims.get("auth_time")
    if type(authenticated) not in (int, float):
        return None, None
    try:
        issued = datetime.fromtimestamp(authenticated, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None, None
    moment = now or datetime.now(timezone.utc)
    if issued > moment + timedelta(seconds=30):
        return None, None
    return PHISHING_RESISTANT, issued


def require_recent_phishing_resistant_step_up(actor, settings, *, moment: datetime | None = None) -> None:
    """Guard a sensitive platform write with a recent phishing-resistant authentication claim.

    The kill switch stops privileged writes while leaving reads available.  A missing or malformed deployment grace
    value is rejected by ``Settings.check`` before the app starts, and this function still uses a bounded safe default
    for lightweight callers that provide a settings-like object.
    """
    if getattr(settings, "privileged_writes_kill_switch", False):
        require(False, PRIVILEGED_WRITES_DISABLED,
                "Privileged platform changes are temporarily disabled", 503)
    if not getattr(settings, "privileged_step_up_required", True):
        return
    assurance = getattr(actor, "auth_assurance", None)
    issued = getattr(actor, "auth_assurance_at", None)
    now = moment or m.now()
    grace = getattr(settings, "privileged_step_up_grace_seconds", 300)
    valid = (assurance == PHISHING_RESISTANT and issued is not None
             and issued <= now + timedelta(seconds=30)
             and now - issued <= timedelta(seconds=grace))
    require(valid, STEP_UP_REQUIRED,
            "A recent phishing-resistant MFA or WebAuthn sign-in is required for this change", 403)


# Short alias for service callers and tests that describe the policy rather than its implementation.
require_privileged_step_up = require_recent_phishing_resistant_step_up
