"""With API_PROCESSES=2, a test's requests go in turn to two API processes on its one PostgreSQL database.

Production may run more than one API process. What one of them keeps in memory (permissions, settings, checks, rotas) must
never be older than what the other has just saved. The quality lane runs the role sweeps and the core journeys this way:

    API_PROCESSES=2 python -m pytest tests/test_api_command_sweep_people.py -m postgres
"""
from collections import Counter
from contextlib import contextmanager
import itertools
import json
import multiprocessing
import os
import socket
import threading
import time

import httpx


def wanted():
    return os.getenv("API_PROCESSES") == "2"


def _serve(settings, sock):
    """One API process, forked from the test, so that it has the settings and stand-ins that the test prepared."""
    import uvicorn
    from apps.api.main import create_app
    uvicorn.Server(uvicorn.Config(create_app(settings), log_level="warning", access_log=False, timeout_graceful_shutdown=1,
                                  headers=[("connection", "close")])).run(sockets=[sock])


def shared_port():
    """Two sockets on one port. Linux spreads new connections over their listeners; two processes that listen on one
    socket would not share a quiet test's requests, because the same one wakes each time."""
    first, second = socket.socket(), socket.socket()
    for sock in (first, second):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    first.bind(("127.0.0.1", 0))
    second.bind(first.getsockname())
    return [first, second]


def require_both(log_path):
    """Fail when a browser test sent all its requests to one of the two processes: it would prove nothing about the other."""
    served = Counter()
    for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if '"http_request"' in line:
            served[json.loads(line).get("test_process_pid")] += 1
    if sum(served.values()) >= 20 and len(served) < 2:
        raise AssertionError("One of the two API processes never served a request")


class TwoProcesses:
    """An ASGI app that hands each request to the next of two API processes. They start with the first request, because a
    test changes its settings before that."""

    def __init__(self, settings):
        if not settings.database_url.startswith("postgresql"):
            raise RuntimeError("Two API processes need PostgreSQL")
        self.settings, self.turns, self.served = settings, itertools.cycle((0, 1)), [0, 0]
        self.processes, self.origins, self.starting = [], [], threading.Lock()

    def start(self):
        with self.starting:
            if self.processes:
                return
            fork = multiprocessing.get_context("fork")
            for _ in range(2):
                sock = socket.socket()
                sock.bind(("127.0.0.1", 0))
                process = fork.Process(target=_serve, args=(self.settings, sock), daemon=True)
                process.start()
                self.processes.append(process)
                self.origins.append(f"http://127.0.0.1:{sock.getsockname()[1]}")
                sock.close()  # The child has its own copy.
            for process, origin in zip(self.processes, self.origins):
                self.wait(process, origin)

    def wait(self, process, origin):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if not process.is_alive():
                raise RuntimeError(f"An API process ended with status {process.exitcode} before it answered")
            try:
                httpx.get(origin + "/health/live", timeout=5, trust_env=False, verify=False)  # Plain loopback HTTP
                return
            except httpx.TransportError:
                process.join(0.05)
        raise RuntimeError("An API process did not answer in 60 seconds")

    def stop(self):
        for process in self.processes:
            process.terminate()
        for process in self.processes:
            process.join(15)
            if process.is_alive():
                process.kill()
                process.join()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":  # The processes run their own.
            while True:
                stage = (await receive())["type"]
                await send({"type": stage + ".complete"})
                if stage == "lifespan.shutdown":
                    return
        body, more = b"", True
        while more:
            message = await receive()
            body, more = body + message.get("body", b""), message.get("more_body", False)
        self.start()
        turn = next(self.turns)
        self.served[turn] += 1
        target = scope.get("raw_path", scope["path"].encode()).partition(b"?")[0] + (b"?" + scope["query_string"] if scope["query_string"] else b"")
        async with httpx.AsyncClient(timeout=120, trust_env=False, verify=False, follow_redirects=False) as client:
            request = client.build_request(scope["method"], httpx.URL(self.origins[turn]).copy_with(raw_path=target), content=body)
            request.headers = httpx.Headers([(name, value) for name, value in scope["headers"] if name != b"accept-encoding"])
            reply = await client.send(request)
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
    pair = TwoProcesses(settings)
    try:
        yield pair
    finally:
        pair.stop()
    if sum(pair.served) > 1 and 0 in pair.served:
        raise AssertionError("One of the two API processes never served a request")
