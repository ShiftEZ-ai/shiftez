"""Signed positions for department-scoped lists ordered by UTC instant and UUID."""
import base64
from datetime import datetime
import hmac
import json
from uuid import UUID

from apps.api.auth import purpose_key
from apps.api.errors import Problem
from packages.domain.time import aware


class SignedCursor:
    def __init__(self, settings, actor, *, purpose: bytes, filters: dict):
        # Authenticate the effective filters without copying them into URLs or growing the token.
        self.key = purpose_key(settings, purpose)
        self.scope = json.dumps([actor.organisation_id, actor.department_id, filters], sort_keys=True).encode()

    def _signature(self, position: str) -> str:
        return hmac.digest(self.key, self.scope + b"\0" + position.encode("ascii"), "sha256").hex()

    def encode(self, instant: datetime, row_id: str) -> str:
        raw = f"{aware(instant).isoformat()}|{row_id}".encode("ascii")
        position = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        return f"v1.{position}.{self._signature(position)}"

    def decode(self, token: str) -> tuple[datetime, str]:
        try:
            version, position, signature = token.split(".")
            if version != "v1" or not signature.isascii() or not hmac.compare_digest(signature, self._signature(position)):
                raise ValueError
            raw = base64.b64decode(position + "=" * (-len(position) % 4), altchars=b"-_", validate=True)
            stamp, row_id = raw.decode("ascii").split("|")
            instant = datetime.fromisoformat(stamp)
            if instant.tzinfo is None or str(UUID(row_id)) != row_id:
                raise ValueError
            return aware(instant), row_id
        except (ValueError, OverflowError):
            raise Problem(422, "INVALID_CURSOR", "Invalid or expired cursor") from None
