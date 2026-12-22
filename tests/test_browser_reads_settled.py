"""reads_settled waits for the reads of the pages that are open, and for nothing a page that went away had asked for."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

import pytest

from .test_browser import browser, new_context, reads_settled  # noqa: F401

pytestmark = pytest.mark.browser


@contextmanager
def slow_reads():
    """A server whose every page asks for /read at once, and which answers no /read until `release` is set."""
    release = Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            read = self.path == '/read'
            if read:
                release.wait(60)
            body = b'{}' if read else b'<!doctype html><title>Page</title><script>fetch("/read").catch(() => {})</script>'
            try:
                self.send_response(200)
                self.send_header('Content-Type', 'application/json' if read else 'text/html')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass  # the page that asked has gone

        def log_message(self, *_):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f'http://127.0.0.1:{server.server_port}', release
    finally:
        release.set()
        server.shutdown()
        server.server_close()


def another_page(page, origin):
    page.close()
    page = page.context.new_page()
    page.goto(origin + '/next')
    return page


LEAVE = {'reload': lambda page, origin: page.reload() and page,
         'another document': lambda page, origin: page.goto(origin + '/next') and page,
         'closed page': another_page,
         'same document': lambda page, origin: page.evaluate("location.hash = 'next'") and page}


@pytest.mark.parametrize('leave', LEAVE)
def test_only_the_reads_of_an_open_page_are_waited_for(browser, leave):
    context = new_context(browser)
    try:
        with slow_reads() as (origin, release):
            page = context.new_page()
            page.goto(origin)
            page = LEAVE[leave](page, origin)
            # The open page's own read is still waited for, and it alone.
            with pytest.raises(AssertionError, match=r"requests still open: \['[^',]*/read'\]"):
                reads_settled(page, seconds=0)
            release.set()
            reads_settled(page)
    finally:
        context.close()
