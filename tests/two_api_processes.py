"""With API_PROCESSES=2, requests go to two API processes on each test's PostgreSQL database.

Production may run more than one API process. What one of them keeps in memory (permissions, settings, checks, rotas) must
never be older than what the other has just saved. The quality lane runs the role sweeps and the core journeys this way:

    API_PROCESSES=2 python -m pytest tests/test_api_command_sweep_people.py -m postgres
"""
from contextlib import ExitStack, contextmanager
from functools import partial
import json
import multiprocessing
import os
import socket
import threading
import time

import httpx


def wanted():
    return os.getenv("API_PROCESSES") == "2"


def _serve(make_app, sock, other):
    """One API process, forked from the test, so that it has the settings and stand-ins that the test prepared."""
    other.close()  # Only the serving child should keep its port open.
    import uvicorn
    uvicorn.Server(uvicorn.Config(make_app(), log_level="warning", access_log=False, timeout_graceful_shutdown=1,
                                  headers=[("connection", "close")])).run(sockets=[sock])


@contextmanager
def ports(*, shared):
    """Linux spreads new connections over both listeners. A single shared socket can wake the same process every time."""
    with socket.socket() as first, socket.socket() as second:
        if shared:
            for sock in (first, second):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        first.bind(("127.0.0.1", 0))
        second.bind(first.getsockname() if shared else ("127.0.0.1", 0))
        yield first, second


def stop(processes):
    for process in processes:
        process.terminate()
    for process in processes:
        process.join(15)
        if process.is_alive():
            process.kill()
            process.join()


@contextmanager
def listeners(make_app, sockets):
    """Wait for both Uvicorn lifespans to start before handing either listener a request."""
    processes = []
    try:
        fork = multiprocessing.get_context("fork")
        for sock, other in zip(sockets, reversed(sockets), strict=True):
            process = fork.Process(target=_serve, args=(make_app, sock, other), daemon=True)
            process.start()
            processes.append(process)
        deadline = time.monotonic() + 30
        for process, sock in zip(processes, sockets, strict=True):
            while not sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
                if not process.is_alive() or time.monotonic() > deadline:
                    raise RuntimeError(f"API process {process.pid} failed to listen")
                process.join(0.05)
        for sock in sockets:
            sock.close()  # The parent must not keep an exited child's listener alive.
        yield processes
        if not all(process.is_alive() for process in processes):
            raise AssertionError("An API process stopped during the test")
    finally:
        stop(processes)


def require_both(lines, pids):
    """Only requests handled by these two children count. The harness also logs its own setup requests here."""
    served = set()
    for line in lines:
        if '"http_request"' in line:
            record = json.loads(line)
            if record.get("route", "").startswith(("/api/", "/auth/")):
                served.add(record.get("test_process_pid"))
    if len(pids) != 2 or not pids <= served:
        raise AssertionError("One of the two API processes never served a request")


class TwoProcesses:
    """An ASGI app that hands each request to the next of two API processes. They start with the first request, because a
    test changes its settings before that."""

    def __init__(self, settings, stack):
        if not settings.database_url.startswith("postgresql"):
            raise RuntimeError("Two API processes need PostgreSQL")
        self.settings, self.stack = settings, stack
        self.served = [0, 0]
        self.processes, self.starting = [], threading.Lock()

    def start(self):
        with self.starting:
            if self.processes:
                return
            from apps.api.main import create_app
            with ports(shared=False) as sockets:
                self.origins = [httpx.URL(f"http://127.0.0.1:{sock.getsockname()[1]}") for sock in sockets]
                self.processes = self.stack.enter_context(listeners(partial(create_app, self.settings), sockets))

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":  # The processes run their own.
            async with httpx.AsyncClient(timeout=120, trust_env=False) as self.client:
                await receive()
                await send({"type": "lifespan.startup.complete"})
                await receive()
            await send({"type": "lifespan.shutdown.complete"})
            return
        body, more = b"", True
        while more:
            message = await receive()
            body, more = body + message.get("body", b""), message.get("more_body", False)
        self.start()
        turn = sum(self.served) % 2
        target = scope["raw_path"].partition(b"?")[0]
        if scope["query_string"]:
            target += b"?" + scope["query_string"]
        # Construct each request directly so the shared client's cookies never pass from one actor to another.
        headers = [(key, value) for key, value in scope["headers"] if key != b"accept-encoding"]
        request = httpx.Request(scope["method"], self.origins[turn].copy_with(raw_path=target), headers=headers, content=body)
        reply = await self.client.send(request)
        self.served[turn] += 1
        dropped = {b"content-encoding", b"transfer-encoding", b"connection"}
        await send({"type": "http.response.start", "status": reply.status_code,
                    "headers": [(name.lower(), value) for name, value in reply.headers.raw if name.lower() not in dropped]})
        await send({"type": "http.response.body", "body": reply.content})


@contextmanager
def serving(app, settings):
    """The app itself, or two processes that serve it in turn."""
    if not wanted():
        yield app
        return
    with ExitStack() as stack:
        pair = TwoProcesses(settings, stack)
        yield pair
    if 0 in pair.served:
        raise AssertionError("One of the two API processes never served a request")
