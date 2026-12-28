"""A timed duty alert is stored as "delivery unconfirmed" before it is sent, so that no fault can send it twice. When the
database fails before a provider was asked, nothing was sent: the alert is put back here, once the database answers again."""
import logging
import threading
from weakref import WeakKeyDictionary

from apps.api.db import organisation_engine, retry_write
from . import organisation_faults
from .failure_logging import failure_code

log = logging.getLogger('rota.worker')
_WAITING = WeakKeyDictionary()  # connection pool, which every engine of one database shares -> {channel: [(organisation, write)]}
_lock = threading.Lock()


def remember(engine, channel, organisation_id, write):
    """`write(db)` puts the alert back. It runs in the next pass, and changes nothing if the alert has changed since."""
    with _lock:
        _WAITING.setdefault(engine.pool, {}).setdefault(channel, []).append((organisation_id, write))


def put_back(engine, channel):
    with _lock:
        waiting = _WAITING.get(engine.pool, {}).pop(channel, [])
    writer = engine.execution_options(rota_defer_busy_writer=False)
    for place, (organisation_id, write) in enumerate(waiting):
        try:
            retry_write(organisation_engine(writer, organisation_id), write)
        except Exception as exc:
            again = organisation_faults.everyones(exc)
            log.warning('unsent_alert_not_put_back', extra={'organisation_id': organisation_id, 'channel': channel,
                                                            'error_code': failure_code(exc), 'will_retry': again})
            if again:  # the others would meet the same
                for left in waiting[place:]:
                    remember(engine, channel, *left)
                return
