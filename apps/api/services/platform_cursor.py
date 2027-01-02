"""Signed cursors shared by bounded platform selectors.

The cursor carries the last deterministic sort key. Its signature binds it to the selector and search.
"""
import base64
import binascii
import hashlib
import hmac
import json

from sqlalchemy import func, or_, select
from sqlalchemy.orm import load_only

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


def _signature(settings, kind, search, payload):
    # The request already supplies this context. Keep the cursor small enough for full-length Unicode names.
    context = json.dumps([kind, search], separators=(',', ':')).encode()
    return hmac.digest(purpose_key(settings, PURPOSE), context + b'\0' + payload, 'sha256')


def encode(*, kind: str, search: str, key: tuple[str, str], settings) -> str:
    payload = json.dumps({'n': key[0], 'i': key[1]}, separators=(',', ':'), ensure_ascii=False).encode()
    signature = _signature(settings, kind, search, payload)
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
        expected = _signature(settings, kind, search, payload)
        if not hmac.compare_digest(signature, expected):
            raise ValueError
        value = json.loads(payload.decode('utf-8'))
        if (set(value) != {'n', 'i'}
                or not all(isinstance(value[field], str) and value[field] for field in ('n', 'i'))
                or len(value['n']) > 200 or len(value['i']) > 64):
            raise ValueError
        return value['n'], value['i']
    except (ValueError, TypeError, UnicodeError, binascii.Error, json.JSONDecodeError):
        require(False, 'INVALID_CURSOR', 'Invalid or expired cursor', 422)


def name_matches(column, search):
    return func.lower(column).contains(func.lower(search))


def name_page(db, model, *, kind, search, cursor, limit, settings, where=(), row_loader=None):
    """Use the database's exact sort value for the boundary, including on non-ASCII names."""
    sort_name = func.lower(model.name)
    query = select(model, sort_name).where(*where)
    query = query.options(row_loader if row_loader is not None else load_only(model.id, model.name))
    if search:
        query = query.where(name_matches(model.name, search))
    bound = decode(cursor, kind=kind, search=search, settings=settings) if settings else None
    if bound:
        last_name, last_id = bound
        query = query.where(or_(sort_name > last_name, (sort_name == last_name) & (model.id > last_id)))
    rows = db.execute(query.order_by(sort_name, model.id).limit(limit + 1)).all()
    next_cursor = None
    if len(rows) > limit and settings:
        last, key = rows[limit - 1]
        next_cursor = encode(kind=kind, search=search, key=(key, last.id), settings=settings)
    return [row for row, _ in rows[:limit]], next_cursor


def opaque_reference(identity_id: str) -> str:
    """Stable reference for a person that does not disclose their identity primary key."""
    return 'admin_' + hashlib.sha256(('platform-admin-reference:v1:' + identity_id).encode('utf-8')).hexdigest()[:24]
