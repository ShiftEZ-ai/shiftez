"""System › Operations › Monitor connection: the operator connects an outside monitor, replaces its token and turns it
off in the app. The token is shown once and is kept nowhere in the browser; an auditor reads Operations without it."""
from fastapi.testclient import TestClient
from playwright.sync_api import expect
import pytest

from .test_browser import browser, live_server, sign_in, navigate  # noqa: F401

pytestmark = pytest.mark.browser
EVENTS = '/api/system/monitor-events'


def post(h, token, event):
    return TestClient(h.app, base_url=h.settings.public_origin).post(
        EVENTS, json={'source': 'synthetic', 'state': 'down', 'event_id': event},
        headers={'authorization': 'Bearer ' + token}).status_code


def shown_token(page):
    dialog = page.get_by_role('dialog', name='Monitor token')
    expect(dialog).to_contain_text('It is not shown again.')
    token = dialog.get_by_label('Token', exact=True).input_value()
    assert dialog.get_by_label('Address', exact=True).input_value().endswith(EVENTS)
    dialog.get_by_role('button', name='Done').click()
    expect(dialog).to_have_count(0)
    return token


def test_operator_connects_replaces_and_turns_off_the_monitor(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'operator')
    try:
        navigate(page, 'system/operations')
        panel = page.locator('.monitor-connection')
        expect(panel).to_contain_text('Off')
        panel.get_by_role('button', name='Connect a monitor').click()
        first = shown_token(page)
        expect(panel).to_contain_text('On')
        assert post(h, first, 'one') == 200

        panel.get_by_role('button', name='Replace token').click()
        assert post(h, first, 'two') == 200, 'the first press only arms the button'
        panel.get_by_role('button', name='Replace token?').click()
        second = shown_token(page)
        assert second != first and post(h, first, 'three') == 403 and post(h, second, 'four') == 200

        page.reload()
        expect(panel).to_contain_text('On')
        kept = page.evaluate('() => JSON.stringify([{...localStorage}, {...sessionStorage}, location.href]) + document.body.innerHTML')
        assert first not in kept and second not in kept

        panel.get_by_role('button', name='Turn off').click()
        panel.get_by_role('button', name='Turn off?').click()
        expect(panel.get_by_role('button', name='Connect a monitor')).to_be_visible()
        assert post(h, second, 'five') == 403
    finally:
        context.close()


def test_auditor_reads_operations_without_the_connection(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'auditor')
    try:
        asked = []
        page.on('request', lambda request: asked.append(request.url) if 'monitor-integration' in request.url else None)
        navigate(page, 'system/operations')
        expect(page.get_by_role('heading', name='External monitor incidents', exact=True)).to_be_visible()
        expect(page.get_by_text('No agent calls recorded.', exact=True)).to_be_visible()
        expect(page.locator('.monitor-connection')).to_have_count(0)
        assert asked == []
    finally:
        context.close()
