"""A real browser page with the built client's own files and styles, but without the app, its API or a sign-in: for tests
of a shared control that the test itself draws. It costs a page load of a few files instead of a whole signed-in app.
What a screen does with the control stays tested on the screen."""
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import threading

import pytest

DIST = Path(__file__).resolve().parents[1] / 'apps/web/dist'
# As the server sends it (test_browser_ui_primitives.py compares them): a control that needs an inline style or script
# fails here too.
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'")


def shell():
    """The app's own index.html with its styles, and the shared controls in place of the script that starts the app."""
    html = (DIST / 'index.html').read_text(encoding='utf-8')
    html, started = re.subn(r'(<script type="module" src="[^"]*/)start\.js"', r'\1dom.js"', html)
    assert started == 1, 'index.html no longer starts the app with start.js'
    html = re.sub(r'<link[^>]*(?:/api/|modulepreload)[^>]*>|<script src="[^"]*startup\.js"></script>', '', html)
    return re.sub(r'<main id="main".*?</main>', '<main id="main" tabindex="-1"></main>', html, flags=re.S).encode()


class Files(SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/':
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(self.server.page)))
            self.end_headers()
            self.wfile.write(self.server.page)
        elif self.path.startswith('/assets/'):
            super().do_GET()
        else:
            self.send_error(404)

    def end_headers(self):
        self.send_header('Content-Security-Policy', CSP)
        super().end_headers()

    def log_message(self, *_args):
        pass


@pytest.fixture(scope='session')
def component_origin():
    server = ThreadingHTTPServer(('127.0.0.1', 0), partial(Files, directory=str(DIST)))
    server.page = shell()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f'http://127.0.0.1:{server.server_port}'
    server.shutdown()
    thread.join(5)
    server.server_close()


@pytest.fixture
def component_page(browser, component_origin):
    """Open the page at a width and colour scheme. An error the page throws fails the test."""
    from .test_browser import fonts_ready, new_context
    errors = []

    def open_page(width=1440, scheme='light'):
        context = new_context(browser, {'width': width, 'height': 900}, color_scheme=scheme)
        page = context.new_page()
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.goto(component_origin + '/')
        fonts_ready(page)
        return context, page
    yield open_page
    assert errors == []
