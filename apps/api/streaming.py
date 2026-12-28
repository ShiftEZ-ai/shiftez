"""Streaming responses own and close their iterators, including interrupted downloads."""
from collections.abc import AsyncIterable
import logging
from threading import Lock

from anyio import CancelScope
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from starlette.responses import StreamingResponse

log = logging.getLogger("rota.api")


class _OwnedIterator:
    def __init__(self, content):
        self.iterator, self.lock = iter(content), Lock()

    def __iter__(self):
        return self

    def __next__(self):
        with self.lock:
            return next(self.iterator)

    def close(self):
        # A cancelled response may still have a worker finishing next().
        with self.lock:
            if close := getattr(self.iterator, "close", None):
                close()


class ClosingStreamingResponse(StreamingResponse):
    def __init__(self, content, *args, **kwargs):
        self._iterator = aiter(content) if isinstance(content, AsyncIterable) else _OwnedIterator(content)
        super().__init__(self._iterator, *args, **kwargs)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        except ClientDisconnect:
            raise
        except Exception as exc:
            # The request line already reported the status sent with the first byte.
            state = scope.get("state")
            correlation_id = state.get("correlation_id") if isinstance(state, dict) else getattr(state, "correlation_id", None)
            log.error("response_stream_failed", exc_info=exc, extra={
                "correlation_id": correlation_id, "error_code": type(exc).__name__})
            raise
        finally:
            with CancelScope(shield=True):
                try:
                    if close := getattr(self._iterator, "aclose", None):
                        await close()
                    elif close := getattr(self._iterator, "close", None):
                        await run_in_threadpool(close)
                finally:
                    if self.body_iterator is not self._iterator:
                        await self.body_iterator.aclose()
