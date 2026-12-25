"""A long form with a step bar: only its content scrolls. The window, its step bar and its buttons stay where they are, whatever
step is pressed or field is reached (#4569). Synthetic data only."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, reads_settled, sign_in  # noqa: F401

pytestmark = pytest.mark.browser
FORMS = {'Add rule': ('coordinator', 'rules', 'Add rule'),
         'New duty type': ('admin', 'configuration/assignment_types', 'New duty type'),
         'New recurring session': ('admin', 'configuration/recurring_series', 'New recurring session'),
         'New person': ('admin', 'people', 'New person')}
# A large window, a small one, one at 200 % zoom (half as many CSS pixels), a phone's sheet.
SIZES = [(1440, 900), (1024, 520), (720, 450), (390, 700)]
STATE = """() => {const d = [...document.querySelectorAll('dialog[open]')].at(-1), body = d.querySelector('.dialog-body'), at = n => n.getBoundingClientRect(),
    w = at(d), steps = at(d.querySelector('.stepper-head')), foot = at(d.querySelector('.form-footer')), head = at(d.querySelector('.dialog-head'));
    const now = document.activeElement, f = d.contains(now) ? at(now) : null, inside = now?.closest('.form-step');
    return {scrolled: d.scrollTop, at: Math.round(body.scrollTop), shown: Math.round(foot.top - steps.bottom),
        steps: steps.top >= head.bottom - 1 && steps.bottom <= w.bottom, foot: foot.top >= steps.bottom && foot.bottom <= w.bottom + 1,
        focus: !inside || f.bottom > steps.bottom - 1 && f.top < foot.top + 1, on: now?.name || now?.textContent?.trim().slice(0, 30)};}"""


# At rest once the content stood at one place for ten frames in a row (a step scrolls smoothly).
AT_REST = """() => {const at = [...document.querySelectorAll('dialog[open]')].at(-1).querySelector('.dialog-body').scrollTop, was = window.stepRest;
    window.stepRest = {at, frames: was?.at === at ? was.frames + 1 : 0}; return window.stepRest.frames >= 10;}"""


def still(page):
    """The state once the smooth scroll to a step has ended."""
    page.evaluate('() => {window.stepRest = null;}')
    page.wait_for_function(AT_REST, polling='raf')
    return page.evaluate(STATE)


@pytest.mark.parametrize('name', FORMS)
def test_only_the_content_of_a_stepped_form_scrolls(browser, live_server, h, name):
    role, address, press = FORMS[name]
    context, page = sign_in(browser, live_server, role, viewport={'width': 1440, 'height': 900})
    try:
        navigate(page, address)
        page.locator('.topbar, #main').get_by_role('button', name=press, exact=True).first.click()
        form = page.get_by_role('dialog', name=name, exact=True)
        expect(form.locator('.stepper-head')).to_be_visible()
        reads_settled(page)
        links, moved = form.locator('.stepper .step-link'), 0
        for width, height in SIZES:
            page.set_viewport_size({'width': width, 'height': height})
            for n in [*range(links.count()), 0, links.count() - 1]:  # one after the other, then from the last to the first and back
                links.nth(n).click()
                state = still(page)
                where = f'{name} at {width}x{height}, step {n + 1}: {state}'
                assert state['scrolled'] == 0 and state['steps'] and state['foot'], where
                assert state['shown'] > 40, where  # some of the content is in view between the two
                moved = max(moved, state['at'])
            links.first.focus()
            for _ in range(24):  # the keyboard alone, across the steps and into the fields
                page.keyboard.press('Tab')
                state = page.evaluate(STATE)
                assert state['scrolled'] == 0 and state['steps'] and state['foot'] and state['focus'], f'{name} at {width}x{height}: {state}'
        assert moved > 100  # the content did scroll
        # Nothing in the form can scroll its window, by hand or by a browser that brings something into view.
        assert form.evaluate("d => {d.scrollTop = 500; d.querySelector('.form-footer').scrollIntoView(); return d.scrollTop;}") == 0
    finally:
        context.close()
