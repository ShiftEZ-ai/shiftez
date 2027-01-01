"""Reclaim after the complete ASGI response, including dependency/background cleanup."""
from threading import Event as ThreadEvent

from anyio import Event
from anyio.lowlevel import RunVar
from starlette.concurrency import run_in_threadpool

from apps.process_memory import memory_probe, release_memory, resident_bytes


class _QueuedReclaim:
    def __init__(self):
        self.started = ThreadEvent()
        self.finished = Event()
        self.succeeded = False

    def run(self):
        # A graph released after this point may miss this collection.
        self.started.set()
        return release_memory()


class MemoryReclamationMiddleware:
    def __init__(self, app, threshold_mb):
        self.app, self.threshold_bytes = app, threshold_mb * 1024 * 1024
        # Lowest RSS since the last reclaim. A process whose steady working set already exceeds the threshold
        # must not run a full collection (one uninterruptible GIL hold) after every response; uvicorn
        # kills a worker that cannot answer its health ping for 5 s.
        self.floor = None
        self._queued: RunVar[_QueuedReclaim | None] = RunVar('queued_reclaim', default=None)

    async def _reclaim(self):
        # Share a submission only within this event loop and while it is queued.
        # A waiter takes its turn on cancellation, failure or a busy process lock.
        while (queued := self._queued.get()) is not None and not queued.started.is_set():
            await queued.finished.wait()
            if queued.succeeded:
                return

        queued = _QueuedReclaim()
        self._queued.set(queued)
        try:
            if not await run_in_threadpool(queued.run):
                return
            # An older pass may still be trimming when a later one misses the lock.
            # Keep that growth eligible for the next response.
            if self._queued.get() is queued:
                self.floor = resident_bytes() or None
            memory_probe('after_reclaim')
            queued.succeeded = True
        finally:
            if self._queued.get() is queued:
                self._queued.set(None)
            queued.finished.set()

    async def __call__(self, scope, receive, send):
        try:
            await self.app(scope, receive, send)
        finally:
            if scope['type'] == 'http' and scope['path'].startswith('/api/'):
                memory_probe('after_response')
                rss = resident_bytes()
                if rss:  # Zero means the resident size was unavailable.
                    self.floor = rss if self.floor is None else min(self.floor, rss)
                    if self.threshold_bytes and rss >= self.floor + self.threshold_bytes:
                        await self._reclaim()
