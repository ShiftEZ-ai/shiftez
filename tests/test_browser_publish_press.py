"""A press on Publish… or Submit for review… ends in its dialog or a plain message, whatever lands while it reads: the read
its dialog waits for is held, the page is changed under it, and the read is let go."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, holding, live_server, navigate, sign_in, wait_held  # noqa: F401

pytestmark = pytest.mark.browser
EVENTS = re.compile(r'/api/events(\?|$)')
FIX_LIST = re.compile(r'/api/workspaces/[^/]+/fix-list\b')


def approved(h, name='Press rota'):
    w = h.lifecycle(h.shift(h.workspace(name))['workspace'], 'submit')['workspace']
    return h.lifecycle(w, 'approve', 'approver')['workspace']


def live_change(page, h, w):
    """The live update that names `w`, as the approval's own reaches a page opened a moment before it (on the page's own
    stream, held until now)."""
    from .test_browser_autoschedule_state import one_pulse
    pulse = h.get('coordinator', '/api/pulse')
    pulse.update(activity=pulse['activity'] + 1, changes=[{'scope': 'workspace', 'id': w['id']}])
    return one_pulse(pulse)


@pytest.mark.parametrize('step,route', [('Publish', 'schedule/week/2026-10-04?edit={}'), ('Publish', 'planner/{}'),
                                        ('Publish', 'schedule/week/2026-10-04'), ('Submit', 'schedule/week/2026-10-04?edit={}')])
def test_a_live_update_of_the_rota_never_costs_a_press_its_dialog(browser, live_server, h, step, route):
    """An approval's live update lands while the Publish pressed on the approved rota reads its Fix list: the list is read
    again for the same press, which ends in its dialog. So does a Submit."""
    if step == 'Publish':
        w = approved(h)
    else:
        w = h.lifecycle(h.shift(h.workspace('Press rota'))['workspace'], 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        with holding(page) as held:
            held.hold(EVENTS)
            page.reload()
            navigate(page, route.format(w['id']))
            press = page.get_by_role('button', name=f'{step}…' if step == 'Publish' else 'Submit for review…', exact=True)
            expect(press).to_be_enabled()
            wait_held(page, held[EVENTS])
            held.hold(FIX_LIST)
            press.click()
            wait_held(page, held[FIX_LIST])
            before = page.locator('#schedule-view').element_handle()
            held[EVENTS].pop().fulfill(status=200, content_type='text/event-stream', body=live_change(page, h, w))
            page.wait_for_function('g => !g.isConnected', arg=before)
            held.release(FIX_LIST)
            title = f"Publish {w['name']}" if step == 'Publish' else f"Submit {w['name']} for review"
            expect(page.get_by_role('dialog', name=title, exact=True)).to_be_visible()
            expect(page.locator('#toast-tray .toast')).to_have_count(0)
    finally:
        context.close()


def test_a_redraw_between_press_and_release_never_loses_the_press(browser, live_server, h):
    """The top bar is drawn again (a live update) while the mouse is down on Publish: letting go still opens the dialog."""
    w = approved(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        with holding(page) as held:
            held.hold(EVENTS)
            page.reload()
            navigate(page, f"schedule/week/2026-10-04?edit={w['id']}")
            press = page.get_by_role('button', name='Publish…', exact=True)
            expect(press).to_be_enabled()
            wait_held(page, held[EVENTS])
            old, box = press.element_handle(), press.bounding_box()
            page.mouse.move(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
            page.mouse.down()
            held[EVENTS].pop().fulfill(status=200, content_type='text/event-stream', body=live_change(page, h, w))
            page.wait_for_function('b => !b.isConnected', arg=old)
            page.mouse.up()
            expect(page.get_by_role('dialog', name=f"Publish {w['name']}", exact=True)).to_be_visible()
    finally:
        context.close()
