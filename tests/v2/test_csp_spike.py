"""Gate 0B live CSP spike against the v2 production build."""
from __future__ import annotations
from functools import partial
import http.server
import logging
import subprocess
import threading
from pathlib import Path
import pytest
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None
ROOT = Path(__file__).parents[2]
V2 = ROOT / 'apps' / 'web-v2'
class Handler(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; style-src-attr 'none'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'")
        super().end_headers()
@pytest.mark.browser
def test_csp_spike_all_browsers():
    if sync_playwright is None:
        pytest.skip('Playwright is not installed')
    if (V2 / 'dist' / 'index.html').exists():
        pass
    elif (V2 / 'node_modules').exists():
        subprocess.run(['npm', 'run', 'build'], cwd=V2, check=True)
    else:
        pytest.skip('apps/web-v2 not built in this environment')
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), partial(Handler, directory=str(V2 / 'dist')))
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    ran = []
    try:
        with sync_playwright() as pw:
            for name in ('chromium', 'firefox', 'webkit'):
                browser_type = getattr(pw, name)
                try:
                    browser = browser_type.launch()
                except Exception as exc:
                    logging.getLogger(__name__).debug(
                        'Skipping unavailable browser %s: %s', name, exc
                    )
                    continue
                try:
                    page = browser.new_page()
                    page.add_init_script("window.__cspViolations=[]; window.addEventListener('securitypolicyviolation', e => window.__cspViolations.push(e.violatedDirective));")
                    page.goto(f'http://127.0.0.1:{server.server_port}/?csp-spike=1', wait_until='networkidle')
                    for label in ('Dialog', 'Popover', 'Menu', 'Tooltip', 'Combobox', 'Select'):
                        assert page.get_by_text(label, exact=True).count() >= 1, f'{name} missing {label}'
                    page.get_by_text('Dialog', exact=True).click()
                    page.get_by_text('Close', exact=True).click()
                    page.get_by_text('Popover', exact=True).click()
                    page.get_by_text('Popover content', exact=True).click()
                    page.get_by_text('Menu', exact=True).click()
                    page.get_by_text('Item', exact=True).click()
                    page.get_by_text('Tooltip', exact=True).hover()
                    page.get_by_role('combobox', name='Combobox').click()
                    page.get_by_role('option', name='Alpha').first.click()
                    page.get_by_role('combobox', name='Select').click()
                    page.get_by_role('option', name='Alpha').last.click()
                    assert page.evaluate('window.__cspViolations') == [], f'{name} CSP violations: {page.evaluate("window.__cspViolations")}'
                    assert page.locator('[style]').count() == 0, f'{name} rendered style attribute'
                    ran.append(name)
                finally:
                    browser.close()
    finally:
        server.shutdown()
    assert 'chromium' in ran, 'Chromium is required for the CSP spike'
