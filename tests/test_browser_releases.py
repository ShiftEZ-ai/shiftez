"""What's new in a real browser: the Developer writes notes and moves a rollout, an administrator uses the feature,
everyone reads the notes. RELEASES_SHOTS=<folder> keeps a picture of each state for review."""
import os
import re
from uuid import uuid4
from pathlib import Path

import pytest
from playwright.sync_api import expect
from sqlalchemy import delete

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import releases
from apps.api.version import __version__
from .conftest import TEST_PASSWORD, grant_branding_editor
from .test_browser import browser, live_server, navigate, pick, save_dialog, sign_in  # noqa: F401

pytestmark = pytest.mark.browser


def shot(page, name):
    if folder := os.getenv('RELEASES_SHOTS'):
        Path(folder).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(folder) / f'{name}.png'), full_page=True)


def test_notes_are_written_published_and_read(browser, live_server, h):
    # Clear startup-synced rows to exercise authoring notes from an empty release_notes table.
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(delete(m.ReleaseNote))
    context, page = sign_in(browser, live_server, 'operator', viewport={'width': 1440, 'height': 900})
    navigate(page, 'releases')
    page.get_by_role('button', name='Write notes', exact=True).click()
    dialog = page.get_by_role('dialog', name='Write release notes')
    expect(dialog.get_by_label('Version', exact=True)).to_have_value(__version__)
    dialog.get_by_label('Title', exact=True).fill('Synthetic winter release')
    dialog.get_by_label('Summary (optional)').fill('Shared views and faster checks.')
    dialog.get_by_label('New: one change per line').fill('Shared views\nRelease notes in the app')
    dialog.get_by_label('Fixed: one change per line').fill('A night over the clock change')
    shot(page, 'write-notes')
    save_dialog(dialog, 'Save')
    card = page.locator(f'.rel-note[data-version="{__version__}"]')
    expect(card.get_by_text('Draft', exact=True)).to_be_visible()

    card.get_by_role('button', name=f'Edit the notes for {__version__}').click()
    dialog = page.get_by_role('dialog', name=f'Notes for {__version__}')
    dialog.get_by_label('Published', exact=True).check()
    save_dialog(dialog, 'Save')
    expect(card.get_by_text('Draft', exact=True)).to_have_count(0)
    context.close()

    context, page = sign_in(browser, live_server, 'staff', viewport={'width': 390, 'height': 844})
    navigate(page, 'releases')
    expect(page.locator('.rel-note li')).to_have_count(3)
    expect(page.get_by_text('This version', exact=True)).to_be_visible()
    expect(page.get_by_role('button', name='Write notes')).to_have_count(0)
    expect(page.get_by_role('heading', name='Optional features')).to_have_count(0)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    shot(page, 'staff-phone')
    context.close()


def test_a_rollout_offers_the_feature_and_the_organisation_turns_it_off(browser, live_server, h):
    grant_branding_editor(h)
    organisation = h.get('admin', '/api/me')['organisation']['name']
    context, page = sign_in(browser, live_server, 'operator', viewport={'width': 1440, 'height': 900})
    navigate(page, 'releases')
    page.get_by_role('button', name='Add feature', exact=True).click()
    dialog = page.get_by_role('dialog', name='Add a feature')
    dialog.get_by_label('Key in the code').fill('shared_views')
    dialog.get_by_label('Name', exact=True).fill('Shared views')
    dialog.get_by_label('Description (optional)').fill('One set of views for the whole department.')
    expect(dialog.get_by_label('Share of all organisations (%)')).to_be_hidden()
    dialog.locator('select[name="Who gets it"]').select_option('gradual', force=True)
    pick(dialog, 'Always include', [organisation])
    shot(page, 'rollout')
    save_dialog(dialog, 'Save')
    row = page.locator('.rel-row[data-feature=shared_views]')
    expect(row).to_contain_text('1 of 1 organisation')
    shot(page, 'operator')

    # Undo brings back what an edit replaced, and takes back a new rollout.
    row.get_by_role('button', name='Change the rollout of Shared views').click()
    dialog = page.get_by_role('dialog', name='Rollout of Shared views')
    expect(dialog.get_by_text('loses it until')).to_be_hidden()
    dialog.locator('select[name="Who gets it"]').select_option('off', force=True)
    save_dialog(dialog, 'Save')
    expect(row).to_contain_text('0 of 1 organisation')
    page.locator('.toast', has_text='Shared views reaches 0').get_by_role('button', name='Undo', exact=True).click()
    expect(row).to_contain_text('1 of 1 organisation')
    page.get_by_role('button', name='Add feature', exact=True).click()
    dialog = page.get_by_role('dialog', name='Add a feature')
    expect(dialog.get_by_text('loses it until')).to_be_visible()
    dialog.get_by_label('Key in the code').fill('second_feature')
    dialog.get_by_label('Name', exact=True).fill('Second feature')
    shot(page, 'takes-over')
    save_dialog(dialog, 'Save')
    second = page.locator('.rel-row[data-feature=second_feature]')
    expect(second).to_be_visible()
    page.locator('.toast', has_text='Second feature').get_by_role('button', name='Undo', exact=True).click()
    expect(second).to_have_count(0)
    expect(row).to_be_visible()
    context.close()

    context, page = sign_in(browser, live_server, 'admin', viewport={'width': 1440, 'height': 900})
    navigate(page, 'releases')
    expect(page.get_by_role('heading', name='Feature rollouts')).to_have_count(0)
    page.get_by_role('button', name='Turn off Shared views').click()
    expect(page.get_by_role('button', name='Turn on Shared views')).to_be_visible()
    assert h.get('admin', '/api/me')['features'] == []
    shot(page, 'admin')
    page.locator('.sidebar button[aria-haspopup]').last.click()
    expect(page.get_by_role('menuitem', name='What’s new')).to_be_visible()
    context.close()


def test_rollout_selector_follows_cursor_pages(browser, live_server):
    context, page = sign_in(browser, live_server, 'operator', viewport={'width': 1440, 'height': 900})
    requests = []
    try:
        def rollouts(route):
            query = route.request.url.split("?", 1)[1] if "?" in route.request.url else ""
            requests.append(query)
            start = 50 if "organisation_cursor=next" in query else 0
            organisations = [{"id": str(uuid4()), "name": f"Synthetic rollout organisation {n}"}
                            for n in range(start + 1, min(start + 50, 51) + 1)]
            route.fulfill(json={"rollouts": [], "organisations": organisations,
                                "organisations_next_cursor": "next" if start == 0 else None})

        page.route(re.compile(r"/api/feature-rollouts"), rollouts)
        navigate(page, 'releases')
        page.get_by_role('button', name='Add feature', exact=True).click()
        dialog = page.get_by_role('dialog', name='Add a feature')
        expect(dialog.locator('select[multiple] option')).to_have_count(51)
        assert len(requests) == 2 and "organisation_cursor=next" in requests[1], requests
    finally:
        context.close()


@pytest.mark.parametrize(
    ('viewport', 'scheme'),
    [
        ({'width': 1440, 'height': 900}, 'light'),
        ({'width': 1440, 'height': 900}, 'dark'),
        ({'width': 390, 'height': 844}, 'light'),
        ({'width': 390, 'height': 844}, 'dark'),
    ],
)
def test_shell_version_pill_unread_dot_and_synced_releases(browser, live_server, h, viewport, scheme):
    """Bundled release notes sync cleanly; the always-visible shell topbar version pill shows an unread dot on both
    desktop and phone in light and dark themes, opens #releases in 1 click, clears immediately, and stays cleared on reload."""
    releases.sync_bundled_notes_for_engine(h.app.state.engine)
    context, page = sign_in(browser, live_server, 'staff', viewport=viewport)
    try:
        page.emulate_media(color_scheme=scheme)
        navigate(page, 'home')

        pill = page.locator('.topbar [data-version-pill]')
        dot = pill.locator('.version-pill-dot')
        expect(page.locator('.app-footer [data-version-pill]')).to_have_count(0)
        expect(pill).to_be_visible()
        expect(pill).to_contain_text(f'v{__version__}')
        expect(pill).to_have_attribute('data-unread', 'true')
        expect(dot).to_be_visible()
        assert (pill.get_attribute('aria-label') or '').startswith(f'v{__version__}')
        # Strict CSP: zero inline [style] attributes on the shell topbar, footer, version pill, dot, or main view.
        assert pill.get_attribute('style') is None
        assert dot.get_attribute('style') is None
        assert page.locator('.topbar [style], .app-footer [style], #main [style]').count() == 0
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')

        # 1 click opens #releases with all bundled versions and clears the unread dot immediately.
        pill.click()
        versions = [entry.version for entry in releases.load_bundled_notes()]
        expect(page.locator('#main .rel-note')).to_have_count(len(versions))
        expect(page.get_by_text(f'Running v{__version__}', exact=True)).to_be_visible()
        for version in versions:
            expect(page.locator(f'.rel-note[data-version="{version}"]')).to_be_visible()
        expect(page.get_by_text('No release notes yet')).to_have_count(0)
        expect(pill).not_to_have_attribute('data-unread', 'true')
        expect(dot).to_be_hidden()
        assert pill.get_attribute('style') is None
        assert dot.get_attribute('style') is None
        assert page.locator('.topbar [style], .app-footer [style], #main [style]').count() == 0
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')

        # Navigating away and reloading keeps the unread dot cleared for this account.
        navigate(page, 'home')
        expect(pill).to_be_visible()
        expect(dot).to_be_hidden()
        page.reload()
        expect(pill).to_be_visible()
        expect(dot).to_be_hidden()
    finally:
        context.close()


def test_version_pill_seen_state_is_isolated_per_account_and_clears_via_direct_route(browser, live_server, h):
    """Seen state in localStorage is scoped per identity_id, and visiting #releases directly clears the unread dot."""
    releases.sync_bundled_notes_for_engine(h.app.state.engine)
    context, page = sign_in(browser, live_server, 'staff', viewport={'width': 1440, 'height': 900})
    try:
        navigate(page, 'home')
        pill = page.locator('.topbar [data-version-pill]')
        dot = pill.locator('.version-pill-dot')
        expect(dot).to_be_visible()
        # Direct route navigation (not only clicking the pill) clears the unread dot.
        navigate(page, 'releases')
        expect(page.locator(f'.rel-note[data-version="{__version__}"]')).to_be_visible()
        expect(dot).to_be_hidden()

        # Sign in as a different account in the same browser context: its own unread dot must still appear.
        page.locator('.sidebar .account-button').click()
        page.get_by_role('menuitem', name='Sign out').click()
        expect(page.get_by_role('button', name='Continue')).to_be_visible()
        page.get_by_label('Username or email').fill('admin')
        page.get_by_role('button', name='Continue').click()
        page.get_by_label('Password', exact=True).fill(TEST_PASSWORD)
        page.get_by_role('button', name='Sign in', exact=True).click()
        expect(pill).to_be_visible()
        expect(pill).to_have_attribute('data-unread', 'true')
        expect(dot).to_be_visible()
    finally:
        context.close()
