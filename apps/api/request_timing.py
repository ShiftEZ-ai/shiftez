"""Opt-in request completions for a dedicated local collector. Never consume log records."""

from datetime import UTC, datetime
import json
import logging
import math
import os
from pathlib import Path
import re
import socket
import time


_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"})
_DIAGNOSTIC = logging.getLogger(__name__)


def check_socket_path(path: str) -> None:
    # A named filesystem socket only. No abstract namespace, aliases, traversal or system log destinations.
    if (not hasattr(socket, "AF_UNIX") or type(path) is not str or len(path) > 103
            or not re.fullmatch(r"(?:/[A-Za-z0-9_-][A-Za-z0-9_.-]*)+\.sock", path)
            or path.startswith(("/dev/", "/proc/", "/sys/", "/run/systemd/"))):
        raise RuntimeError("ROTA_REQUEST_TIMING_SOCKET requires an absolute dedicated Unix .sock path (max 103 ASCII bytes)")


def _milliseconds(value: int | float) -> int | float:
    # Reject bool, numeric strings and values outside the exact integer range of JSON consumers.
    if type(value) not in (int, float) or not 0 <= value <= 2**53 - 1 or not math.isfinite(value):
        raise ValueError
    rounded = round(value, 2)
    return int(rounded) if rounded.is_integer() else rounded


class RequestTimings:
    """One nonblocking sender per API process, used synchronously on its event loop."""

    def __init__(self, path, routes):
        self._path = Path(path)
        # Bound the only variable-length field at registration, never by truncating client input.
        self._templates = frozenset(
            route.path for route in routes
            if route.path.startswith("/") and not route.path.startswith("//")
            and route.path.isprintable() and "?" not in route.path and "#" not in route.path
            and len(route.path.encode()) <= 256
        )
        self._sender = None
        self._reconnect_at = 0
        self._attempted = 0
        self.dropped = 0
        self._active = 0
        self._phase = "new"

    def receipt(self) -> dict[str, int] | None:
        if self._phase != "ready":
            return None
        self._phase = "consumed"
        return {"attempted": self._attempted, "dropped": self.dropped}

    def middleware(self, app):
        """Observe the whole ASGI call, including streaming and background cleanup."""
        async def track(scope, receive, send):
            if scope["type"] == "lifespan":
                return await self._lifespan(app, scope, receive, send)
            if self._phase != "running":
                self._phase = "invalid"
            self._active += 1
            try:
                await app(scope, receive, send)
            finally:
                self._active -= 1

        return track

    async def _lifespan(self, app, scope, receive, send):
        # The lifespan context exits *before* Starlette sends shutdown.complete.
        # A failed acknowledgement, repeated lifespan or overlapping work vetoes the receipt.
        self._phase = "starting" if self._phase == "new" else "invalid"

        async def incoming():
            message = await receive()
            if self._phase == "starting" and message["type"] == "lifespan.startup":
                self._phase = "startup"
            elif self._phase == "running" and message["type"] == "lifespan.shutdown" and not self._active:
                self._phase = "shutdown"
            else:
                self._phase = "invalid"
            return message

        async def outgoing(message):
            await send(message)
            if self._phase == "startup" and message["type"] == "lifespan.startup.complete":
                self._phase = "running"
            elif self._phase == "shutdown" and message["type"] == "lifespan.shutdown.complete":
                self._phase = "acknowledged"
            else:
                self._phase = "invalid"

        await app(scope, incoming, outgoing)
        if self._phase == "acknowledged":
            self._phase = "ready"

    def _drop(self):
        self.dropped += 1
        # Report the first loss and each doubling, even if the collector remains down.
        if self.dropped & (self.dropped - 1) == 0:
            _DIAGNOSTIC.warning("request_timing_dropped", extra={"dropped": self.dropped})

    def close(self):
        sender, self._sender = self._sender, None
        if sender is not None:
            try:
                sender.close()
            except OSError:
                _DIAGNOSTIC.warning("request_timing_close_failed")

    def _connect(self):
        # The deployment owns the directory. Recheck it on every reconnect, then
        # address the connected peer even if the filesystem entry is replaced.
        if os.path.realpath(self._path, strict=True) != str(self._path) or not self._path.is_socket():
            raise OSError
        self._sender = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self._sender.setblocking(False)
        self._sender.connect(str(self._path))

    def emit(self, *, message, method, route, status, duration_ms, db_time_ms, write_lock_wait_ms):
        self._attempted += 1
        if self._phase != "running":
            self._phase = "invalid"
        if (type(message) is not str or message not in ("http_request", "client_aborted")
                or type(method) is not str or method not in _METHODS
                or type(route) is not str or (route != "unmatched" and route not in self._templates)
                or type(status) is not int or not 100 <= status <= 599
                or (message == "client_aborted" and status != 499)):
            self._drop()
            return
        try:
            event = {
                "logger": "rota.api",
                "message": message,
                "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
                "method": method,
                "route": route,
                "status": status,
                "duration_ms": _milliseconds(duration_ms),
                "db_time_ms": _milliseconds(db_time_ms),
                "write_lock_wait_ms": _milliseconds(write_lock_wait_ms),
            }
            payload = json.dumps(event, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        except ValueError:
            self._drop()
            return

        if self._sender is None and time.monotonic() < self._reconnect_at:
            self._drop()
            return
        try:
            if self._sender is None:
                self._connect()
            try:
                sent = self._sender.send(payload)
            except BlockingIOError:
                # A full receiver queue must never stall a request or create a retry backlog.
                self._drop()
                return
            if sent != len(payload):
                raise OSError
        except OSError:
            self.close()
            self._reconnect_at = time.monotonic() + 1
            self._drop()
