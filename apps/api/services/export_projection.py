"""Shared, non-mutating projections for exported rows."""
import re
from collections.abc import Mapping

_PUSH_KEY = 'export-push:'


class UnsafePushOutbox(ValueError):
    def __init__(self):
        super().__init__('Unsafe push outbox record')


def project_push_outbox(row: Mapping) -> dict:
    """Project every transport state, including terminal rows. Importers can compare for equality."""
    if any(not isinstance(row.get(field), str) or not row[field].strip() for field in ('id', 'kind', 'event_key')):
        raise UnsafePushOutbox()
    if row['kind'] in ('push', 'push_test'):
        # Keep the primary key for references. Neither stale payloads nor provider errors are portable.
        return dict(row, event_key=_PUSH_KEY + row['id'], payload={}, last_error=None)
    # No unrelated row may collide with a projected key or carry a misclassified push key.
    key = row['event_key'].strip().casefold()
    if key.startswith(_PUSH_KEY) or re.match(r'push(?:[^a-z0-9]|$)', key):
        raise UnsafePushOutbox()
    return dict(row)
