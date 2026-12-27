"""Add rule chooses no rule type for the person: without their own choice nothing is proposed (#4578). Synthetic data only."""
import os

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, reads_settled, sign_in  # noqa: F401

pytestmark = pytest.mark.browser
SHOTS = os.getenv('RULE_TYPE_SHOTS')  # a folder: pictures of the form, for a hand-off


def shot(page, name):
    if SHOTS:
        page.screenshot(path=f'{SHOTS}/{name}.png', animations='disabled')


def test_add_rule_proposes_nothing_until_a_type_is_chosen(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        navigate(page, 'rules')
        page.get_by_role('button', name='Add rule', exact=True).first.click()
        form = page.get_by_role('dialog', name='Add rule', exact=True)
        kinds = form.get_by_role('radiogroup', name='Rule type', exact=True)
        expect(kinds).to_be_visible()
        reads_settled(page)
        shot(page, 'opened')
        expect(kinds.locator('input:checked')).to_have_count(0)
        expect(form.get_by_label('Rule title', exact=True)).to_have_value('')
        sent = []
        page.on('request', lambda r: sent.append(r.post_data_json) if r.method == 'POST' and r.url.endswith(('/api/commands', '/api/policies/check')) else None)

        # Only what stands at the end is filled in, as somebody does who never saw the choice.
        form.get_by_label('Rule title', exact=True).fill('Department rule')
        form.get_by_label('Source or departmental decision', exact=True).fill('Department meeting, agreed by the chair')
        page.clock.run_for(1000)  # past the pause after which the form checks itself
        form.get_by_role('button', name='Propose rule', exact=True).click()
        said = kinds.get_by_text('Choose a rule type', exact=True)
        expect(said).to_be_in_viewport()
        expect(kinds.get_by_role('radio').first).to_be_in_viewport()
        first = kinds.get_by_role('radio').first
        expect(first).to_be_focused()
        expect(first).to_have_accessible_description('Choose a rule type')
        shot(page, 'refused')
        # The same in a phone's sheet: the message stands with the first choice, not below all of them.
        page.set_viewport_size({'width': 390, 'height': 700})
        form.get_by_role('button', name='Propose rule', exact=True).click()
        expect(said).to_be_in_viewport()
        page.set_viewport_size({'width': 1440, 'height': 900})
        reads_settled(page)
        assert not sent, 'a rule without a type was checked or proposed'

        # Their own choice brings its settings, and the rule is theirs.
        kinds.get_by_role('radio', name='Minimum rest', exact=True).check()
        expect(form.get_by_label('Minimum rest hours', exact=True)).to_have_value('11')
        expect(said).to_have_count(0)
        with page.expect_response(lambda r: r.url.endswith('/api/commands')) as saved:
            form.get_by_role('button', name='Propose rule', exact=True).click()
        assert saved.value.ok
        assert saved.value.request.post_data_json['payload']['definition']['rule']['kind'] == 'min_rest'
    finally:
        context.close()
