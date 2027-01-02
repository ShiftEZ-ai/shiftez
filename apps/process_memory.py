"""Release completed request/job graphs and native solver arenas, with opt-in RSS evidence."""
import gc
import json
import logging
import os
from pathlib import Path
import sys
from threading import Lock

log = logging.getLogger('rota.memory')
_reclaiming = Lock()


def resident_bytes():
    if not sys.platform.startswith('linux'):
        return 0
    try:
        return next(int(line.split()[1]) * 1024 for line in Path('/proc/self/status').read_text().splitlines()
                    if line.startswith('VmRSS:'))
    except (OSError, StopIteration, ValueError):
        return 0


def memory_probe(stage, claim=None):
    path = os.getenv('ROTA_MEMORY_PROBE_FILE')
    if not path:
        return
    try:
        with Path(path).open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'stage': stage, 'pid': os.getpid(), 'rss_bytes': resident_bytes(),
                                     'job_id': claim.get('id') if claim else None}) + '\n')
    except OSError:
        log.debug('memory_probe_unavailable', exc_info=True)


def release_memory() -> bool:
    """Return False if another collection already holds the process lock."""
    # Request-local closures and CP-SAT callbacks form cycles. On glibc, collection
    # frees their objects but malloc_trim is also needed to return native arenas.
    if not _reclaiming.acquire(blocking=False):
        return False
    try:
        gc.collect()
        if sys.platform.startswith('linux'):
            try:
                import ctypes
                ctypes.CDLL(None).malloc_trim(0)
            except (AttributeError, OSError):
                pass
        return True
    finally:
        _reclaiming.release()


# A full collection stops every thread of its process, in the middle of a request, and reads every long-lived object.
# Measured in an API process with a synthetic department, 11 minutes of an ordinary day, one run each: 43 of them, 0.77 s
# each, about 5% of the time. Most of what they read are the roughly 395,000 objects of the loaded program, which never go
# away. Frozen once after the start, and with this many collections of the middle generation between two full ones
# (Python's default is 10), 9 of 0.46 s were left, 0.6% of the time, and the memory grew no more than before (issue 4248).
MIDDLE_COLLECTIONS_BETWEEN_FULL = 100


def settle_collections():
    """Leave the loaded program out of every later collection of this process, and make full collections rarer.

    Both hold for the whole process, so only a process that serves the API and nothing else calls this, or a test worker
    (tests/conftest.py): once, after it has loaded and before its first request. Objects of a request under way would
    stay for good if they form a cycle."""
    gc.collect()
    gc.freeze()
    young, middle, _ = gc.get_threshold()
    gc.set_threshold(young, middle, MIDDLE_COLLECTIONS_BETWEEN_FULL)
