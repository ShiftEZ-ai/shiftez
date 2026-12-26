"""An organisation whose own work fails waits a minute before its next try, so it never holds up the others."""
import time
from weakref import WeakKeyDictionary

from apps.api.db import DatabaseWriteDeferred, DatabaseWriteTimeout, is_transient_database_error

REST_SECONDS = 60
_RESTING = WeakKeyDictionary()  # engine -> {(kind of work, organisation): the time.monotonic() of its next try}


def database_fault(exc):
    """A busy writer or a lost database, which every organisation meets. A timeout counts, even if one organisation's own
    work was slow: the two cannot be told apart, and going on would wait as long again for each of the others."""
    return isinstance(exc, (DatabaseWriteDeferred, DatabaseWriteTimeout)) or is_transient_database_error(exc)


def rest(engine, work, organisation_id):
    _RESTING.setdefault(engine, {})[work, organisation_id] = time.monotonic() + REST_SECONDS


def resting(engine, work):
    now, waiting = time.monotonic(), _RESTING.get(engine, {})
    for key, until in list(waiting.items()):
        if until <= now:
            waiting.pop(key, None)
    return [organisation_id for kind, organisation_id in list(waiting) if kind == work]
