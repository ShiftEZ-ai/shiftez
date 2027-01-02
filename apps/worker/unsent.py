"""A timed duty alert is stored as "delivery unconfirmed" before it is sent, so that no fault can send it twice. When the
database fails before a provider was asked, nothing was sent: the alert is put back here, once the database answers again.
An error of the alert's own holds up no other alert: it is tried again after a minute, then two, four and so on.

The message that a job has ended waits here as well, when it could not be stored with the end (main.tell_job_end_later)."""
import logging
import threading
import time
from weakref import WeakKeyDictionary

from apps.api.db import organisation_engine, retry_write
from . import organisation_faults
from .failure_logging import failure_code

log = logging.getLogger('rota.worker')
TRIES, WAIT_SECONDS = 10, 60  # the last try comes eight and a half hours after the first: an alert is of no use much later
# connection pool, which every engine of one database shares -> {channel: [(organisation, write, failed tries, when due)]}
_WAITING = WeakKeyDictionary()
_lock = threading.Lock()


def remember(engine, channel, organisation_id, write, failures=0, due=0):
    """`write(db)` puts the alert back. It runs in the next pass, and changes nothing if the alert has changed since."""
    with _lock:
        _WAITING.setdefault(engine.pool, {}).setdefault(channel, []).append((organisation_id, write, failures, due))


def put_back(engine, channel):
    with _lock:
        waiting = _WAITING.get(engine.pool, {}).pop(channel, [])
    writer = engine.execution_options(rota_defer_busy_writer=False)
    for place, (organisation_id, write, failures, due) in enumerate(waiting):
        if due > time.monotonic():
            remember(engine, channel, organisation_id, write, failures, due)
            continue
        try:
            retry_write(organisation_engine(writer, organisation_id), write)
        except Exception as exc:
            everyones = organisation_faults.everyones(exc)
            failures += not everyones
            again = everyones or failures < TRIES
            log.log(logging.WARNING if again else logging.ERROR, 'unsent_alert_not_put_back', extra={
                'organisation_id': organisation_id, 'channel': channel, 'error_code': failure_code(exc), 'will_retry': again})
            if everyones:  # the others would meet the same
                for left in waiting[place:]:
                    remember(engine, channel, *left)
                return
            if again:
                remember(engine, channel, organisation_id, write, failures,
                         time.monotonic() + WAIT_SECONDS * 2 ** (failures - 1))
