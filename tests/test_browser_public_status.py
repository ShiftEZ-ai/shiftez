"""A signed-out browser can send a structured report but cannot read the inbox."""
import pytest

from .test_browser import browser, live_server, new_context  # noqa: F401


@pytest.mark.browser
def test_signed_out_status_report(browser, live_server):  # noqa: F811
    with new_context(browser) as context:
        page = context.new_page()
        page.goto(live_server + "/api/status")
        result = page.evaluate("""async () => {
            const status = await (await fetch('/api/status')).json();
            const sent = await fetch('/api/status/intake', {
                method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({kind: 'support', area: 'calendar', symptom: 'error'})
            });
            const inbox = await fetch('/api/status/intake');
            return [status.components.map(item => item.name), sent.status, Object.keys(await sent.json()), inbox.status];
        }""")
        assert result == [["api", "database", "worker"], 201, ["id", "received_at"], 401]
