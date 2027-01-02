"""A failed module must offer recovery without changing normal load initialization."""
from contextlib import contextmanager, suppress
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from queue import Queue
import re
from threading import Thread
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from packages.web_assets import WEB
from scripts.preload_web import module_names
from .test_browser import browser, live_server, bundle_file, route_fetch, wait_until  # noqa: F401
from .test_browser_rule_catalogue import shot

pytestmark = pytest.mark.browser

# The same words as the app's own start-up failure screen (app.ts bootFailure, N-12).
BOOT_FAILURE = ("This is not an empty rota. No schedule could be retrieved. "
                "Use the approved departmental fallback and contact support.")


@pytest.mark.parametrize("width,scheme,saved_theme", [
    (1440, "light", "system"), (390, "light", "system"),
    (1440, "dark", "system"), (390, "dark", "system"),
    (1440, "dark", "light"), (390, "light", "dark"),
])
def test_failed_import_offers_keyboard_reload_and_recovers(browser, live_server, width, scheme, saved_theme):
    context = browser.new_context(service_workers="allow", viewport={"width": width, "height": 844}, color_scheme=scheme,
        storage_state={"cookies": [], "origins": [{"origin": live_server,
            "localStorage": [{"name": "rota.prefs", "value": json.dumps({"theme": saved_theme})}]}]})
    page = context.new_page()
    module = bundle_file(module_names(WEB)[0])  # a file start.js imports

    def unavailable(route):
        route.fulfill(status=502, content_type="text/plain", body="Bad Gateway")

    try:
        page.route(module, unavailable)
        with page.expect_response(module) as failed:
            page.goto(live_server)
        assert failed.value.status == 502
        expect(page.get_by_role("heading", name="Rota can’t be reached", exact=True)).to_be_visible()
        expect(page.get_by_role("alert")).to_have_text(BOOT_FAILURE)
        reload = page.get_by_role("button", name="Reload", exact=True)
        expect(reload).to_be_focused()
        expect(page.get_by_text("Connecting to the shared rota service…", exact=True)).to_have_count(0)
        theme = scheme if saved_theme == "system" else saved_theme
        if saved_theme != "system":
            expect(page.locator("html")).to_have_attribute("data-theme", saved_theme)
        expect(page.locator("html")).to_have_css("color-scheme", theme)
        shot(page, f"startup-recovery-{width}-{scheme}-{saved_theme}")
        page.unroute(module, unavailable)
        with page.expect_response(module) as recovered:
            reload.press("Enter")
        assert recovered.value.status == 200
        expect(page.get_by_label("Username or email", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Continue", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Reload", exact=True)).to_have_count(0)
        expect(page.get_by_role("alert")).to_have_count(0)
        expect(page.locator("html")).to_have_css("color-scheme", theme)
        # The unchanged static module still registers the worker from window.load.
        wait_until(
            page,
            lambda: page.evaluate("async () => !!(await navigator.serviceWorker.getRegistration())?.active"),
            "service worker did not become active",
        )
    finally:
        context.close()


def test_a_burst_of_failed_requests_from_the_first_module_still_offers_reload(browser, live_server):
    """Issue 3273: under load, every request from some point of the start-up on can fail before it reaches the server
    (nothing pending, nothing logged). The browser asks in document order; the start-up script, asked for after the
    module preloads and the app module, failed with them, and the page stayed on "Connecting to the shared rota
    service…" with no account read, no error and no Retry. Here every request from the first module on fails: the
    start-up script, asked for before the module graph, offers Reload, and the reloaded app reads the account."""
    context = browser.new_context()
    page = context.new_page()
    failed = []

    def burst(route):
        name = urlsplit(route.request.url).path.rsplit("/", 1)[-1]
        if failed or (name.endswith(".js") and name != "startup.js"):
            failed.append(name)
            route.abort("failed")
        else:
            route.continue_()

    try:
        page.route(bundle_file("**"), burst)
        page.goto(live_server)
        expect(page.get_by_role("heading", name="Rota can’t be reached", exact=True)).to_be_visible()
        expect(page.get_by_role("alert")).to_have_text(BOOT_FAILURE)
        reload = page.get_by_role("button", name="Reload", exact=True)
        expect(reload).to_be_focused()
        assert "startup.js" not in failed and failed, failed
        page.unroute(bundle_file("**"), burst)
        with page.expect_request(re.compile(r"/api/me(\?|$)")):
            reload.press("Enter")
        expect(page.get_by_label("Username or email", exact=True)).to_be_visible()
        expect(page.get_by_role("alert")).to_have_count(0)
    finally:
        context.close()

@pytest.mark.parametrize("fault", ["invalid-preferences", "blocked-theme", "malformed-theme"])
def test_theme_failure_keeps_system_styling_and_keyboard_recovery(browser, live_server, fault):
    preferences = "{invalid" if fault == "invalid-preferences" else json.dumps({"theme": "light"})
    context = browser.new_context(viewport={"width": 390, "height": 844}, color_scheme="dark",
        storage_state={"cookies": [], "origins": [{"origin": live_server,
            "localStorage": [{"name": "rota.prefs", "value": preferences}]}]})
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    theme = bundle_file(module_names(WEB)[0])  # the bundled code, the theme module's included

    def unavailable(route):
        route.fulfill(status=502, content_type="text/plain", body="Bad Gateway")

    def broken_theme(route):
        if fault == "blocked-theme":
            unavailable(route)
        else:
            route.fulfill(status=200, content_type="text/javascript", body="export const = broken;")

    try:
        # Even the app entry point can fail: recovery must remain a classic script, independent of theme imports.
        page.route(bundle_file("start.js"), unavailable)
        if fault != "invalid-preferences":
            page.route(theme, broken_theme)
        # The stored theme is applied by the start-up script itself, before the first paint (LIVE-15), so a broken
        # theme module no longer matters; unreadable preferences leave the system theme.
        page.goto(live_server)
        expect(page.get_by_role("heading", name="Rota can’t be reached", exact=True)).to_be_visible()
        expect(page.get_by_role("alert")).to_have_text(BOOT_FAILURE)
        reload = page.get_by_role("button", name="Reload", exact=True)
        expect(reload).to_be_focused()
        if fault == "invalid-preferences":
            expect(page.locator("html")).to_have_css("color-scheme", "dark")
            expect(page.locator("html")).not_to_have_attribute("data-theme", "light")
        else:
            expect(page.locator("html")).to_have_attribute("data-theme", "light")
        shot(page, f"startup-theme-fallback-{fault}")
        page.unroute(bundle_file("start.js"), unavailable)
        if fault != "invalid-preferences":
            page.unroute(theme, broken_theme)
        reload.press("Enter")
        expect(page.get_by_label("Username or email", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Continue", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Reload", exact=True)).to_have_count(0)
        expect(page.get_by_role("alert")).to_have_count(0)
        expect(page.locator("html")).to_have_css("color-scheme", "dark" if fault == "invalid-preferences" else "light")
        assert not errors, [str(error) for error in errors]
    finally:
        context.close()


def test_the_sign_in_form_does_not_wait_for_the_app(browser, live_server):
    """Signed out, the form is drawn from the page's first module: the app's own code is a later download, behind it."""
    context = browser.new_context()
    page = context.new_page()
    held = []
    page.route(bundle_file('app.js'), lambda route: held.append(route))
    try:
        page.goto(live_server)
        expect(page.get_by_label('Username or email', exact=True)).to_be_visible()
        assert page.evaluate("""() => performance.getEntriesByType('resource')
          .filter(r => /\\/(planner|rules_pages|generated_tables)\\.js$/.test(r.name)).length""") == 0
    finally:
        context.close()


def test_running_bundle_owns_branding_and_unversioned_assets_fail_loudly(browser, live_server):
    context = browser.new_context()
    page = context.new_page()
    requests = []
    page.on('request', lambda r: requests.append((r.url.removeprefix(live_server), r.resource_type)))
    try:
        page.goto(live_server)
        expect(page.get_by_role('heading', name='Sign in', exact=True)).to_be_visible()
        result = page.evaluate('''async () => {
            const {brand,BRANDING_DEFAULTS}=await window.importBundle('brand.js');
            const publicBrand=await (await fetch('/api/branding')).json();
            const base=new URL('.',document.querySelector('script[type="module"]').src);
            return {same:(await window.importBundle('api.js'))===(await import(new URL('api.js',base).href)),
                emblem:brand().emblem_url,expected:BRANDING_DEFAULTS.emblem_url,publicEmblem:publicBrand.emblem_url,
                wordmark:BRANDING_DEFAULTS.wordmark_url,publicWordmark:publicBrand.wordmark_url,bundle:base.pathname,
                icons:await (async()=>{const link=document.querySelector('link[rel=manifest]').href;
                  return (await (await fetch(link)).json()).icons.map(i=>new URL(i.src,link).pathname);})()};
        }''')
        assert result['same'] and result['emblem'] == result['expected'] == result['publicEmblem']
        assert result['wordmark'] == result['publicWordmark'] == ''
        expect(page.locator('img.brand-wordmark')).to_have_count(0)
        paths = [path for path, _ in requests]
        assert result['bundle'] not in paths and result['bundle'].rstrip('/') not in paths
        assert (result['bundle'] + 'brand.js', 'image') not in requests
        assert not [p for p in paths if p.startswith('/assets/') and not re.match(r'/assets/[0-9a-f]{64}/', p)]
        assert {p for p in paths if p.endswith('/brand/emblem.png')} == {result['emblem']}
        for name in ('app.js', 'api.js', 'brand/emblem.png', 'print.css', 'sw.js'):
            assert page.request.get(live_server + '/assets/' + name).status == 404
        for path in result['icons']:
            assert page.request.get(live_server + path).ok
        assert page.request.get(live_server + '/sw.js').headers['cache-control'] == 'no-cache'
    finally:
        context.close()


def test_service_worker_starts_the_whole_versioned_shell_offline(browser, live_server):
    context = browser.new_context(service_workers='allow')
    page = context.new_page()
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    try:
        page.goto(live_server)
        expect(page.get_by_role('heading', name='Sign in', exact=True)).to_be_visible()
        page.evaluate('''async () => {
            await navigator.serviceWorker.ready;
            if(!navigator.serviceWorker.controller)await new Promise(ok=>navigator.serviceWorker.addEventListener('controllerchange',ok,{once:true}));
        }''')
        keys = page.evaluate('() => caches.keys()')
        assert len(keys) == 1 and keys[0].startswith('rota-shell-')
        context.set_offline(True)
        page.reload()
        expect(page.get_by_role('heading', name='Rota can’t be reached')).to_be_visible()
        assert not errors, errors
        kept = page.evaluate('''async () => (await (await caches.open((await caches.keys())[0])).keys()).map(r=>new URL(r.url).pathname)''')
        assert kept and all(p == '/' or re.match(r'/assets/[0-9a-f]{64}/', p) for p in kept)
    finally:
        context.close()


def test_the_offline_page_is_the_last_one_the_server_sent(browser, live_server):
    """A release that changes no web file keeps the worker and its cache, so each visit must refresh the kept page."""
    context = browser.new_context(service_workers='allow')
    page = context.new_page()
    try:
        page.goto(live_server)
        page.evaluate('''async () => {
            await navigator.serviceWorker.ready;
            if(!navigator.serviceWorker.controller)await new Promise(ok=>navigator.serviceWorker.addEventListener('controllerchange',ok,{once:true}));
        }''')

        def released(route):
            reply = route_fetch(route)
            route.fulfill(response=reply, body=reply.text().replace('name="rota-web-commit" content="', 'name="rota-web-commit" content="abcdef1'))
        context.route(live_server + '/', released)
        page.reload()
        expect(page.locator('meta[name="rota-web-commit"][content^="abcdef1"]')).to_have_count(1)
        wait_until(
            page,
            lambda: page.evaluate('''async () => {
                const cache = await caches.open((await caches.keys())[0]);
                const hit = await cache.match('/');
                return !!hit && (await hit.text()).includes('content="abcdef1');
            }'''),
            'updated index.html was not written to the service worker cache',
        )
        # The page of a release with other files stays out: offline, this worker could not serve the files it names.
        text = "async () => (await (await (await caches.open((await caches.keys())[0])).match('/')).text())"
        before = page.evaluate(text)
        context.unroute(live_server + '/')

        def other_files(route):
            reply = route_fetch(route)
            route.fulfill(response=reply, body=re.sub(r'/assets/[0-9a-f]{64}/', '/assets/' + 'b' * 64 + '/', reply.text()))
        context.route(live_server + '/', other_files)
        page.evaluate("async () => {await (await fetch('/')).text(); await new Promise(r=>setTimeout(r,500));}")
        assert page.evaluate(text) == before
    finally:
        context.close()


# What the front server sends on: its headers come from here, never from the request.
SERVED = ('text/html; charset=utf-8', 'text/javascript; charset=utf-8', 'text/css; charset=utf-8', 'application/json',
          'application/manifest+json', 'image/png', 'image/svg+xml', 'image/vnd.microsoft.icon', 'font/woff2')


@contextmanager
def slow_front(origin):
    """The app behind a server that can hold its start page back. Holding it in the browser (`context.route`) turns the
    HTTP cache off, and the worker then takes every start for a reload."""
    held, state = Queue(), {'slow': False}

    class Front(BaseHTTPRequestHandler):
        def log_message(self, *_): pass

        def do_GET(self):
            status, kind, cache, body = 500, 'application/json', 'no-cache', b'{}'
            if state['slow'] and self.path == '/':
                held.put(answer := Queue())
                if (body := answer.get()) is None:
                    self.wfile.write(b'not an answer')  # just ending the connection makes the browser ask once more
                    return
                status, kind = 200, 'text/html; charset=utf-8'
            elif not (state['slow'] and self.path == '/api/me'):
                app = HTTPConnection(urlsplit(origin).netloc)
                app.request('GET', self.path, headers={k: v for k, v in self.headers.items() if k.lower() not in {'accept-encoding', 'connection'}})
                reply = app.getresponse()
                status, body, said = reply.status, reply.read(), reply.getheader('content-type', '').split(';')[0]
                kind = next((k for k in SERVED if k.split(';')[0] == said), 'application/octet-stream')
                cache = 'public, max-age=31536000, immutable' if 'immutable' in reply.getheader('cache-control', '') else 'no-cache'
                app.close()
            self.send_response(status)
            self.send_header('content-type', kind)
            self.send_header('cache-control', cache)
            self.send_header('content-length', str(len(body)))
            self.end_headers()
            with suppress(OSError):  # the page has gone on
                self.wfile.write(body)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Front)
    server.daemon_threads = True
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f'http://127.0.0.1:{server.server_port}/', state, held
    finally:
        while not held.empty():
            held.get().put(None)
        server.shutdown()
        server.server_close()


def test_a_slow_start_opens_the_kept_page_and_reloads_onto_a_newer_version_once(browser, live_server):
    """#4699: with no answer the kept page opens; the answer that comes later names a newer version, and a kept page
    that could not start against that server reloads onto it once. That reload waits for the network, and when it ends
    on the kept page again nothing reloads any more. A second tab shows when each of these would have happened."""
    context = browser.new_context(service_workers='allow')
    page = context.new_page()
    newer = f'<script src="/assets/{"b" * 64}/startup.js"></script>'.encode()
    try:
        with slow_front(live_server) as (start, state, held):
            page.goto(start)
            expect(page.get_by_role('heading', name='Sign in', exact=True)).to_be_visible()
            page.wait_for_function('() => navigator.serviceWorker.controller')
            state['slow'] = True
            page.goto(start, timeout=20000)  # nothing answers: the kept page
            failed = page.get_by_role('heading', name='Rota can’t be reached')
            expect(failed).to_be_visible()
            opened, asked = [], []
            page.on('domcontentloaded', lambda: opened.append(1))
            page.on('request', lambda request: request.is_navigation_request() and asked.append(request.url))
            with page.expect_request(start):
                held.get(timeout=20).put(newer)
            other = context.new_page()
            other.goto(start, timeout=20000)  # started after the reload, and its wait for an answer is over
            assert not opened, 'a reload does not fall back to the kept page'
            with page.expect_event('domcontentloaded'):
                held.get(timeout=20).put(None)
            expect(failed).to_be_visible()
            expect(other.get_by_role('heading', name='Rota can’t be reached')).to_be_visible()
            page.evaluate("() => navigator.serviceWorker.addEventListener('message', e => { window.told = e.data.build; })")
            with other.expect_request(start):
                held.get(timeout=20).put(newer)  # both tabs hear of the same version; the other one reloads
            page.wait_for_function('() => window.told')
            with other.expect_event('domcontentloaded'):
                held.get(timeout=20).put(None)
            assert asked == [start] and len(opened) == 1, 'it reloads once for one version'
    finally:
        context.close()


def test_first_visit_downloads_the_bundle_into_the_worker_once(browser, live_server):
    """An install that fails on one file is retried from scratch by the next page load (Service Workers, Install step
    12); the retry fetches only that file, and later pages install nothing. Context routing sees the worker's own
    requests and turns off the HTTP cache, so every count is a network fetch."""
    context = browser.new_context(service_workers='allow')
    page = context.new_page()
    fetched, failed = {}, []

    def worker_requests(route):
        request = route.request
        if request.service_worker:
            path = request.url.removeprefix(live_server)
            fetched[path] = fetched.get(path, 0) + 1
            if path.endswith('/print.css') and not failed:  # a file the page itself never loads
                failed.append(path)
                return route.fulfill(status=503, body='busy')
        route.continue_()

    try:
        context.route('**/*', worker_requests)
        with context.expect_event('request', lambda r: bool(r.service_worker) and r.url.endswith('/print.css')):
            page.goto(live_server)
        # Wait for the failed install to end. wait_for_function takes a returned promise as truthy and does not poll,
        # and a page reloaded while the install still runs gets that dying registration back from register().
        state = page.evaluate('''async () => {
            const registration = await navigator.serviceWorker.getRegistration();
            if(!registration)return 'redundant';
            const worker = registration.installing;
            if(!worker)return 'not installing';
            if(worker.state==='installing')await new Promise(ok=>worker.addEventListener('statechange',ok,{once:true}));
            return worker.state;
        }''')
        assert failed and state == 'redundant', (state, fetched)
        first = dict(fetched)
        page.reload()
        page.evaluate('''async () => {
            await navigator.serviceWorker.ready;
            if(!navigator.serviceWorker.controller)await new Promise(ok=>navigator.serviceWorker.addEventListener('controllerchange',ok,{once:true}));
        }''')
        again = {p: fetched[p] - n for p, n in first.items() if fetched[p] > n and p != '/sw.js'}
        assert again == {failed[0]: 1}, again
        installed = dict(fetched)
        page.reload()
        expect(page.get_by_role('heading', name='Sign in', exact=True)).to_be_visible()
        assert not [p for p, n in fetched.items() if p.startswith('/assets/') and n > installed.get(p, 0)], fetched
    finally:
        context.close()
