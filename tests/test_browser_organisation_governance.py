"""Organisation hierarchy and governance is desktop-first and remains discoverable in Organisation details."""
import pytest
from playwright.sync_api import expect

from .conftest import grant_branding_editor
from .test_browser import sign_in

pytestmark = pytest.mark.browser


def test_governance_viewer_and_authoring_entry_points(browser, live_server, h):
    grant_branding_editor(h)
    context, page = sign_in(browser, live_server, 'admin', {'width': 1440, 'height': 1200}, route='configuration/organisation')
    try:
        expect(page.get_by_role('heading', name='Hierarchy & governance', exact=True)).to_be_visible()
        expect(page.get_by_role('tree', name='Effective organisation hierarchy', exact=True)).to_be_visible()
        expect(page.get_by_role('heading', name='Compliance floors', exact=True)).to_be_visible()
        expect(page.get_by_role('heading', name='Policy blueprints', exact=True)).to_be_visible()
        page.get_by_role('button', name='Propose floor', exact=True).click()
        expect(page.get_by_role('dialog', name='Propose a compliance floor', exact=True)).to_be_visible()
        page.keyboard.press('Escape')
    finally:
        context.close()


def test_governance_keeps_the_phone_boundary_explicit(browser, live_server, h):
    grant_branding_editor(h)
    context, page = sign_in(browser, live_server, 'admin', {'width': 390, 'height': 844}, route='configuration/organisation')
    try:
        expect(page.get_by_role('heading', name='Best on a desktop', exact=True)).to_be_visible()
        expect(page.get_by_text('Configuration is built for a larger screen.', exact=True)).to_be_visible()
    finally:
        context.close()

