"""An organisation whose own work fails waits a minute before its next try, so it never holds up the others."""
import logging
import time
from weakref import WeakKeyDictionary

from sqlalchemy.exc import DBAPIError, OperationalError

from apps.api.db import DatabaseWriteDeferred, DatabaseWriteTimeout, is_transient_database_error
from apps.api.errors import Problem

log = logging.getLogger('rota.worker')

REST_SECONDS = 60
_RESTING = WeakKeyDictionary()  # engine -> {(kind of work, organisation): the time.monotonic() of its next try}


def database_fault(exc):
    """A busy writer or a lost database, which every organisation meets. A timeout counts, even if one organisation's own
    work was slow: the two cannot be told apart, and going on would wait as long again for each of the others."""
    return isinstance(exc, (DatabaseWriteDeferred, DatabaseWriteTimeout)) or is_transient_database_error(exc)


def _whole_database(exc):
    """Other faults that every organisation meets: a full or read-only database, no connection left, a connection that ended
    (its error has no code), or a schema that is not migrated yet."""
    if isinstance(exc, Problem):
        return exc.code in ('MIGRATION_REQUIRED', 'DATABASE_NOT_READY')
    code = getattr(getattr(exc, 'orig', None), 'sqlstate', None)
    return isinstance(exc, DBAPIError) and (code in ('53100', '53300', '25006') or exc.connection_invalidated
                                            or code is None and isinstance(exc, OperationalError))


def failed(engine, work, organisation_id, exc, message):
    """Log the fault. Whether the pass ends, because every organisation would meet it. If not, this one waits a minute."""
    ends = database_fault(exc) or _whole_database(exc)
    if not ends:
        rest(engine, work, organisation_id)
    log.warning(message, extra={'organisation_id': organisation_id, 'error_code': type(exc).__name__,
                                'retry_seconds': 0 if ends else REST_SECONDS})
    return ends


def rest(engine, work, organisation_id):
    _RESTING.setdefault(engine, {})[work, organisation_id] = time.monotonic() + REST_SECONDS


def resting(engine, work):
    now, waiting = time.monotonic(), _RESTING.get(engine, {})
    for key, until in list(waiting.items()):
        if until <= now:
            waiting.pop(key, None)
    return [organisation_id for kind, organisation_id in list(waiting) if kind == work]
