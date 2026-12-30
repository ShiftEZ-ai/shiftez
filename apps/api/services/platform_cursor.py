"""Signed cursors shared by bounded platform selectors.

The cursor carries only the last deterministic sort key and the search term. It is opaque to
callers and cannot be changed to skip or repeat arbitrary rows.
"""
import base64
import binascii
import hashlib
import hmac
import json

from apps.api.auth import purpose_key
from apps.api.errors import require

VERSION = 'v1'
PURPOSE = b'platform-selector-cursor:v1'


def _encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode('ascii').rstrip('=')


def _decode(value: str) -> bytes:
    if not value or '=' in value:
        raise ValueError
    raw = base64.b64decode(value + '=' * (-len(value) % 4), altchars=b'-_', validate=True)
    if _encode(raw) != value:
        raise ValueError
    return raw


def encode(*, kind: str, search: str, key: tuple[str, str], settings) -> str:
    payload = json.dumps({'k': kind, 'q': search, 'n': key[0], 'i': key[1]},
                         separators=(',', ':'), sort_keys=True).encode('utf-8')
    signature = hmac.digest(purpose_key(settings, PURPOSE), payload, 'sha256')
    return f'{VERSION}.{_encode(payload)}.{_encode(signature)}'


def decode(token: str | None, *, kind: str, search: str, settings) -> tuple[str, str] | None:
    if token is None:
        return None
    try:
        version, encoded, signed = token.split('.')
        if version != VERSION:
            raise ValueError
        payload = _decode(encoded)
        signature = _decode(signed)
        expected = hmac.digest(purpose_key(settings, PURPOSE), payload, 'sha256')
        if not hmac.compare_digest(signature, expected):
            raise ValueError
        value = json.loads(payload.decode('utf-8'))
        if (set(value) != {'k', 'q', 'n', 'i'} or value['k'] != kind or value['q'] != search
                or not all(isinstance(value[field], str) and value[field] for field in ('n', 'i'))
                or len(value['n']) > 200 or len(value['i']) > 64):
            raise ValueError
        return value['n'], value['i']
    except (ValueError, TypeError, UnicodeError, binascii.Error, json.JSONDecodeError):
        require(False, 'INVALID_CURSOR', 'Invalid or expired cursor', 422)


def opaque_reference(identity_id: str) -> str:
    """Stable reference for a person that does not disclose their identity primary key."""
    return 'admin_' + hashlib.sha256(('platform-admin-reference:v1:' + identity_id).encode('utf-8')).hexdigest()[:24]
