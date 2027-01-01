"""Verify one organisation's ordered audit links against a supplied head.

V1 hashes UTF-8 text with SHA-256 (lowercase hex). After the literal prefix,
frame the department's authoritative organisation ID, decimal position (from 1),
previous hex digest (SQL NULL at genesis), then EVENT_FIELDS in order. Each
frame is decimal UTF-8 byte length, ':' and exact text. SQL NULL alone is '-:'.
Use octet_length(convert_to(value, 'UTF8')) or SQLite length(CAST(value AS BLOB))
on a UTF-8 database. The concatenation is text for PostgreSQL sha256(convert_to(
..., 'UTF8')) or SQLite sha256_hex.

Read JSON columns as TEXT. Restore must preserve the exact UTF-8 bytes including
whitespace, escapes, number spelling and key order, and distinguish SQL NULL
from JSON null. Decoded ORM JSON or a canonicalised archive cannot do this.
Keep source IDs and department ownership unchanged. Never remap tenants or
resequence links on restore. Integers are decimal. created_at is a stored
datetime rendered in UTC as YYYY-MM-DD HH24:MI:SS.US (PostgreSQL to_char after
AT TIME ZONE 'UTC', or the six-digit SQLAlchemy SQLite UTC timestamp verbatim).
"""
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json

from apps.api.serialization import AUDIT_ENVELOPE_FIELDS
from packages.domain.time import aware

HASH_VERSION = 1
_PREFIX = f'shiftez.audit.v{HASH_VERSION}|'.encode('ascii')
# The envelope order is part of v1. Freeze it here before any projection changes.
EVENT_FIELDS = (
    'id', 'revision', 'created_at', 'department_id', 'actor_id', 'action', 'target_id',
    'reason', 'detail', 'correlation_id', *AUDIT_ENVELOPE_FIELDS,
)
_NULLABLE = frozenset(('target_id', *AUDIT_ENVELOPE_FIELDS))
_EVENT_KEYS = frozenset(EVENT_FIELDS)


@dataclass(frozen=True, repr=False)
class AuditLink:
    """Link metadata joined to its source and the source department's owner."""
    organisation_id: str
    department_id: str
    event_id: str
    hash_version: int
    position: int
    previous_hash: str | None
    entry_hash: str
    department_organisation_id: str | None
    event: Mapping[str, object] | None


@dataclass(frozen=True, repr=False)
class AuditHead:
    organisation_id: str
    hash_version: int
    position: int
    entry_hash: str | None


class AuditChainError(ValueError):
    """Only a fixed reason and the verifier's own position are safe to report."""

    def __init__(self, code: str, position: int):
        self.code = code
        self.position = position
        super().__init__(f'{code} at position {position}')


def _reject_constant(_):
    raise ValueError


def _stored_text(field, value):
    if value is None and field in _NULLABLE:
        return None
    if field == 'created_at':
        if type(value) is not datetime:
            raise ValueError
        return aware(value).replace(tzinfo=None).isoformat(' ', timespec='microseconds')
    if field in ('revision', 'schema_version'):
        if type(value) is not int or value < 1:
            raise ValueError
        return str(value)
    if type(value) is not str or '\x00' in value:
        raise ValueError
    if field in ('id', 'department_id', 'actor_id', 'action', 'correlation_id') and not value.strip():
        raise ValueError
    if field in ('detail', 'before_summary', 'after_summary'):
        # Check shape without re-encoding. SQLAlchemy can store JSON null for absent summaries.
        parsed = json.loads(value, parse_constant=_reject_constant)
        if not isinstance(parsed, dict) and not (parsed is None and field != 'detail'):
            raise ValueError
    return value


def _frame(text):
    if text is None:
        return b'-:'
    raw = text.encode('utf-8')
    return str(len(raw)).encode('ascii') + b':' + raw


def _verify_link(link, organisation_id, position, previous_hash):
    if not isinstance(link, AuditLink):
        raise AuditChainError('missing_link', position)
    if type(link.hash_version) is not int or link.hash_version != HASH_VERSION:
        raise AuditChainError('unsupported_version', position)
    if type(link.position) is not int or link.position != position:
        raise AuditChainError('position_mismatch', position)
    if link.previous_hash != previous_hash:
        raise AuditChainError('predecessor_mismatch', position)
    event = link.event
    # SQLAlchemy's RowMapping.keys() compares in query order, unlike dict.keys().
    if not isinstance(event, Mapping) or len(event) != len(EVENT_FIELDS) or frozenset(event) != _EVENT_KEYS:
        raise AuditChainError('invalid_source', position)
    if (link.organisation_id != organisation_id or link.department_organisation_id != organisation_id
            or event['organisation_id'] not in (None, organisation_id)):
        raise AuditChainError('organisation_mismatch', position)
    if link.event_id != event['id'] or link.department_id != event['department_id']:
        raise AuditChainError('source_mismatch', position)
    if event['schema_version'] is not None and event['schema_version'] != 1:
        raise AuditChainError('unsupported_envelope', position)

    digest = hashlib.sha256(_PREFIX)
    try:
        for value in (link.department_organisation_id, str(position), previous_hash):
            digest.update(_frame(value))
        for field in EVENT_FIELDS:
            digest.update(_frame(_stored_text(field, event[field])))
    except (ValueError, OverflowError, RecursionError):
        raise AuditChainError('invalid_source', position) from None
    if link.entry_hash != digest.hexdigest():
        raise AuditChainError('hash_mismatch', position)


def verify_audit_chain(organisation_id: str, links: Iterable[AuditLink], head: AuditHead) -> int:
    """Return the verified count or fail at the first discrepancy. Empty requires an explicit zero head.

    Stream one snapshot in chain position order, never by insertion seq or time.
    The caller must establish membership, event uniqueness and legacy coverage
    separately. A matching local head cannot rule out a consistent rewrite.
    """
    if not isinstance(head, AuditHead) or type(head.position) is not int or head.position < 0:
        raise AuditChainError('invalid_head', 0)
    if type(head.hash_version) is not int or head.hash_version != HASH_VERSION:
        raise AuditChainError('unsupported_version', 0)
    if (type(organisation_id) is not str or not organisation_id.strip() or '\x00' in organisation_id
            or head.organisation_id != organisation_id):
        raise AuditChainError('organisation_mismatch', 0)
    if not isinstance(links, Iterable) or isinstance(links, (str, bytes, Mapping)):
        raise AuditChainError('missing_link', 1)
    count, previous_hash = 0, None
    for count, link in enumerate(links, 1):
        if count > head.position:
            raise AuditChainError('head_mismatch', count)
        _verify_link(link, organisation_id, count, previous_hash)
        previous_hash = link.entry_hash
    if head.position != count or head.entry_hash != previous_hash:
        raise AuditChainError('head_mismatch', count)
    return count
