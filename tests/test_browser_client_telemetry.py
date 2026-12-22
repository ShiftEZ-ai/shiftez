"""System › Telemetry in a real browser: a page's own error and waits reach the Developer without naming anyone, and a
feedback report shows the steps before it. TELEMETRY_SHOTS=<folder> keeps a screenshot of each state for review."""
import json
import os
from pathlib import Path

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401

pytestmark = pytest.mark.browser
DESKTOP = {'width': 1440, 'height': 900}
POST = '/api/client-telemetry'
NAME = 'Zephyrine'


def shot(page, name):
    if folder := os.getenv('TELEMETRY_SHOTS'):
        Path(folder).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(folder) / f'{name}.png'))


def test_a_browser_error_reaches_the_developer_without_naming_anyone(browser, live_server, h, monkeypatch):
    # Waits are measured as they are: the installed test clock has no performance timeline and hides errors thrown in timers.
    monkeypatch.setattr('playwright.sync_api._generated.Clock.install', lambda *args, **options: None)
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    sent = []
    page.on('request', lambda r: sent.append(r.post_data or '') if POST in r.url else None)
    try:
        navigate(page, 'people')
        with page.expect_response(lambda r: POST in r.url and 'uncaught_error' in (r.request.post_data or ''), timeout=30000) as answered:
            page.evaluate(f"""() => {{
                setTimeout(() => {{ throw new TypeError("{NAME} fell over"); }});
                setTimeout(() => {{ throw new TypeError("Cannot read properties of undefined (reading 'rows')"); }});
            }}""")
        assert answered.value.status == 202
        body = answered.value.request.post_data
        assert NAME not in body and '[details redacted]' in body and '/api/' in body
        # Leaving the page sends what is still waiting.
        page.evaluate("""() => {Object.defineProperty(document, 'visibilityState', {value: 'hidden', configurable: true});
                document.dispatchEvent(new Event('visibilitychange'));}""")
        assert page.evaluate("() => fetch('/health/live').then(reply => reply.status)") == 200  # asked after the page's own report
        measured = [(e['metric_name'], e['route']) for text in sent for e in json.loads(text)['events'] if e['kind'] == 'vital']
        assert sum(name == 'LCP' for name, _ in measured) == 1 and ('route_render', '/people') in measured, measured
        expect(page.locator('.toast.error')).to_have_count(0)
    finally:
        context.close()

    context, page = sign_in(browser, live_server, 'operator', viewport=DESKTOP)
    refused = []
    page.on('console', lambda message: refused.append(message.text) if 'Content Security Policy' in message.text else None)
    try:
        navigate(page, 'system/telemetry')
        main = page.locator('#main')
        expect(main.locator('.ops-tile')).to_have_count(5)
        expect(main.locator('.ops-tile').first).to_contain_text('2')
        for scheme in ('light', 'dark'):
            page.emulate_media(color_scheme=scheme)
            shot(page, 'telemetry-' + scheme)
        page.get_by_text("TypeError: Cannot read properties of undefined (reading 'rows')").click()
        panel = page.locator('.dock-panel')
        expect(panel.get_by_role('heading', name='Uncaught error')).to_be_visible()
        expect(panel.get_by_role('button', name='Copy references')).to_be_visible()
        steps = panel.locator('.fb-steps > li')
        assert steps.count() > 1
        expect(steps.filter(has_text='/people').first).to_be_visible()
        assert NAME not in page.content()
        shot(page, 'telemetry-panel')
        assert not refused
    finally:
        context.close()


def test_feedback_lists_the_steps_before_it(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        navigate(page, 'people')
        page.locator('#main input[type=search], #main input').first.fill(NAME)
        page.keyboard.press('Control+Shift+F')
        dialog = page.get_by_role('dialog', name='Send feedback')
        expect(dialog).to_have_attribute('data-captured', 'yes')
        dialog.get_by_text('Details sent:').click()
        details = dialog.locator('.fb-details')
        details.locator('dt', has_text='Interaction timeline').locator('+ dd summary').click()
        expect(details.locator('.fb-steps > li').filter(has_text='/people').first).to_be_visible()
        assert NAME not in details.inner_text()
        shot(page, 'feedback-steps')
        dialog.get_by_label('What went wrong?').fill('The list jumped')
        dialog.get_by_role('button', name='Send').click()
        expect(dialog).to_have_count(0)
    finally:
        context.close()
    report, = h.get('operator', '/api/feedback')['rows']
    assert {'route', 'api'} <= {step['kind'] for step in report['breadcrumbs']}
