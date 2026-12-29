"""Gate 0B live CSP spike. Run with pytest and the installed Playwright browsers."""
from __future__ import annotations
import http.server, os, subprocess, threading
from pathlib import Path
import pytest
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None
ROOT=Path(__file__).parents[2]
V2=ROOT/'apps'/'web-v2'
class Handler(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; style-src-attr 'none'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'")
        super().end_headers()
@pytest.mark.browser
def test_csp_spike_all_browsers():
    if sync_playwright is None: pytest.skip('Playwright is not installed')
    subprocess.run(['npm','run','build'],cwd=V2,check=True)
    server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
    server_thread=threading.Thread(target=lambda: (os.chdir(V2/'dist'),server.serve_forever()),daemon=True); server_thread.start()
    ran=[]
    with sync_playwright() as pw:
        for name in ('chromium','firefox','webkit'):
            
            try:
                browser=getattr(pw,name).launch()
            except Exception as exc:
                pytest.skip(f'{name} unavailable in this environment: {exc}')
            page=browser.new_page(); violations=[]
            page.add_init_script("window.__cspViolations=[]; window.addEventListener('securitypolicyviolation', e => window.__cspViolations.push(e.violatedDirective));")
            page.goto(f'http://127.0.0.1:{server.server_port}/?csp-spike=1')
            page.wait_for_load_state('networkidle')
            
            for label in ('Dialog','Popover','Menu','Tooltip','Combobox','Select'):
                assert page.get_by_text(label, exact=True).count() >= 1, f'{name} missing {label}'
            page.get_by_text('Dialog', exact=True).click(); page.get_by_text('Close', exact=True).click()
            page.get_by_text('Popover', exact=True).click(); page.get_by_text('Menu', exact=True).click()
            assert page.locator('[style]').count()==0, f'{name} rendered style attribute'
            assert page.evaluate('window.__cspViolations')==[], f'{name} CSP violations: {page.evaluate("window.__cspViolations")}'
            ran.append(name); browser.close()
    server.shutdown()
    assert ran==['chromium','firefox','webkit'], f'browsers run: {ran}'
