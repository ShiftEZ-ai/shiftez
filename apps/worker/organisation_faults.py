"""An organisation whose own work fails waits a minute before its next try, so it never holds up the others. A fault of the
whole database holds up nobody afterwards, but while it lasts the worker stops saying that it is healthy."""
import logging
import threading
import time
from weakref import WeakKeyDictionary

from sqlalchemy.exc import DBAPIError

from apps.api.db import DatabaseWriteDeferred, DatabaseWriteTimeout, is_transient_database_error
from apps.api.errors import Problem
from .failure_logging import failure_code

log = logging.getLogger('rota.worker')
REST_SECONDS = 60
LOG_SECONDS = 60  # a fault of the whole database is logged once in this time, however many passes meet it
LASTING_SECONDS = 60  # after this long a fault of the whole database shows in the health check
_RESTING = WeakKeyDictionary()  # engine -> {(kind of work, organisation): the time.monotonic() of its next try}
_DATABASE_FAULTS = WeakKeyDictionary()  # engine -> {kind of work: the time.monotonic() it began}
_LOGGED = WeakKeyDictionary()  # engine -> {code of a fault of the whole database: the time.monotonic() of its last line}
_lock = threading.Lock()


def database_fault(exc):
    """A busy writer or a lost database, which every organisation meets. A timeout counts, even if one organisation's own
    work was slow: the two cannot be told apart, and going on would wait as long again for each of the others."""
    return isinstance(exc, (DatabaseWriteDeferred, DatabaseWriteTimeout)) or is_transient_database_error(exc)


def _refusing(exc):
    """A full or read-only database, no connection left, a connection that was cut, or a schema that is not migrated yet:
    every organisation meets it, and unlike the faults above it may need somebody."""
    if isinstance(exc, Problem):
        return exc.code in ('MIGRATION_REQUIRED', 'DATABASE_NOT_READY')
    return isinstance(exc, DBAPIError) and (exc.connection_invalidated
                                            or getattr(exc.orig, 'sqlstate', None) in ('53100', '53300', '25006'))


def everyones(exc):
    return database_fault(exc) or _refusing(exc)


def _code(exc):
    return getattr(getattr(exc, 'orig', None), 'sqlstate', None) or failure_code(exc)


def failed(engine, work, organisation_id, exc, message):
    """Log the fault. Whether the pass ends, because every organisation would meet it. If not, this one waits a minute."""
    if database_fault(exc):
        if not isinstance(exc, DatabaseWriteDeferred):  # a busy writer is routine
            log.warning(message, extra={'organisation_id': organisation_id, 'error_code': _code(exc), 'retry_seconds': 0})
        return True
    if _refusing(exc):
        code, now = _code(exc), time.monotonic()
        with _lock:
            _DATABASE_FAULTS.setdefault(engine, {}).setdefault(work, now)
            logged = _LOGGED.setdefault(engine, {})
            if say := now - logged.get(code, -LOG_SECONDS) >= LOG_SECONDS:
                logged[code] = now
        if say:  # with the organisation that met it: now and then it is one's own, such as a query that fills the disk
            log.error('worker_database_refuses_work', extra={'organisation_id': organisation_id, 'error_code': code})
        return True
    rest(engine, work, organisation_id)
    log.warning(message, extra={'organisation_id': organisation_id, 'error_code': _code(exc), 'retry_seconds': REST_SECONDS})
    return False


def passed(engine, work):
    """One organisation's part of this work succeeded, or a pass found nothing to do: the database does not refuse it."""
    with _lock:
        _DATABASE_FAULTS.get(engine, {}).pop(work, None)


def lasting():
    """Whether a fault of the whole database has lasted so long that the worker is not healthy."""
    now = time.monotonic()
    with _lock:
        return any(now - since >= LASTING_SECONDS for faults in _DATABASE_FAULTS.values() for since in faults.values())


def rest(engine, work, organisation_id):
    _RESTING.setdefault(engine, {})[work, organisation_id] = time.monotonic() + REST_SECONDS


def resting(engine, work):
    now, waiting = time.monotonic(), _RESTING.get(engine, {})
    for key, until in list(waiting.items()):
        if until <= now:
            waiting.pop(key, None)
    return [organisation_id for kind, organisation_id in list(waiting) if kind == work]
