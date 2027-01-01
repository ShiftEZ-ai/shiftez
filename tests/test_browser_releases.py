"""What's new in a real browser: the Developer writes notes and moves a rollout, an administrator uses the feature,
everyone reads the notes. RELEASES_SHOTS=<folder> keeps a picture of each state for review."""
import os
import re
from uuid import uuid4
from pathlib import Path
import re

import pytest
from playwright.sync_api import expect
from sqlalchemy import delete

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import releases
from apps.api.version import __version__
from .conftest import TEST_PASSWORD, grant_branding_editor
from .test_browser import browser, live_server, navigate, pick, route_fetch, save_dialog, sign_in  # noqa: F401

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
    context, page = sign_in(browser, live_server, 'operator', assured=True, viewport={'width': 1440, 'height': 900})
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


@pytest.mark.parametrize(
    'viewport',
    [{'width': 1024, 'height': 768}, {'width': 390, 'height': 844}],
    ids=['desktop-1024', 'phone-390'],
)
def test_calver_pill_tooltip_date_grouped_timeline_and_signal_only_dot(
    browser, live_server, h, monkeypatch, viewport
):
    """CalVer deploy renders compact date label ('Dec 30') in the topbar pill,
    exact build identity in tooltip, keeps unread dot off on 0-item deploys,
    and groups #releases by publication date with New/Faster/Fixed badges."""
    sha = 'a1b2c3d' + '0' * 33
    monkeypatch.setenv('SHIFTEZ_RELEASE_ID', '2026.12.30.1')
    monkeypatch.setenv('SHIFTEZ_RELEASE_COMMIT', sha)
    releases.sync_bundled_notes_for_engine(h.app.state.engine)
    # Publish a CalVer note covering all four item kinds.
    releases.publish_release_notes_for_engine(
        h.app.state.engine,
        release_id='2026.12.30.1',
        commit_sha=sha,
        title='Year-end continuous update',
        summary='Date-grouped updates and faster checks.',
        items=[
            {'kind': 'new', 'text': 'Compact release indicator in the top bar.'},
            {'kind': 'improved', 'text': 'Schedule pages respond faster.'},
            {'kind': 'fixed', 'text': 'Swap handover confirmation stays accurate.'},
            {'kind': 'security', 'text': 'Tightened export metadata checks.'},
        ],
        published_at='2026-12-30T09:00:00Z',
    )
    # Internal-only deploy (0 items) creates no DB row and keeps unread dot off.
    skipped = releases.publish_release_notes_for_engine(
        h.app.state.engine,
        release_id='2026.12.30.2',
        commit_sha=sha,
        title='Internal maintenance',
        summary='',
        items=[],
        published_at='2026-12-30T11:00:00Z',
    )
    assert skipped['status'] == 'skipped_empty'

    context, page = sign_in(browser, live_server, 'staff', viewport=viewport)
    try:
        navigate(page, 'home')
        pill = page.locator('.topbar [data-version-pill]')
        dot = pill.locator('.version-pill-dot')
        expect(pill).to_be_visible()
        expect(pill.locator('.version-pill-label')).to_have_text('Dec 30')
        expect(pill).to_have_attribute(
            'data-tip',
            'What’s new (2026.12.30.1 · a1b2c3d) · Unread updates',
        )
        expect(dot).to_be_visible()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        inline = page.locator('.topbar [style], .app-footer [style], #main [style]')
        assert inline.count() == 0

        # Click pill -> date-grouped #releases timeline with backfilled bundled releases.
        pill.click()
        bundled = releases.load_bundled_notes()
        expected_days = len({entry.published_at.date().isoformat() for entry in bundled} | {'2026-12-30'})
        expect(page.locator('#main .rel-day')).to_have_count(expected_days)
        expect(page.locator('#main .rel-day-head').first).to_have_text('Dec 30, 2026')
        running_badge = page.get_by_text('Running 2026.12.30.1', exact=True)
        expect(running_badge).to_be_visible()
        expect(running_badge).to_have_attribute('data-tip', '2026.12.30.1 · a1b2c3d')
        calver_card = page.locator('.rel-note[data-version="2026.12.30.1"]')
        expect(calver_card).to_be_visible()
        expect(calver_card.get_by_text('This version', exact=True)).to_be_visible()
        expect(calver_card.locator('li[data-kind="new"] .badge')).to_have_text('New')
        expect(
            calver_card.locator('li[data-kind="improved"] .badge')
        ).to_have_text('Faster')
        expect(
            calver_card.locator('li[data-kind="fixed"] .badge')
        ).to_have_text('Fixed')
        sec_badge = calver_card.locator('li[data-kind="security"] .badge')
        expect(sec_badge).to_have_text('Fixed')
        expect(sec_badge).to_have_class(re.compile(r'\bwarn\b'))
        expect(sec_badge).to_have_attribute('data-tip', 'Security fix')
        for version in ('0.1.10', '0.1.9', '0.1.8', '0.1.7', '0.1.6'):
            expect(page.locator(f'.rel-note[data-version="{version}"]')).to_be_visible()
        expect(dot).to_be_hidden()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        assert inline.count() == 0

        # Subsequent internal-only deploy (2026.12.30.2, 0 items): unread dot stays off.
        monkeypatch.setenv('SHIFTEZ_RELEASE_ID', '2026.12.30.2')
        page.reload()
        expect(pill.locator('.version-pill-label')).to_have_text('Dec 30')
        expect(pill).to_have_attribute(
            'data-tip', 'What’s new (2026.12.30.2 · a1b2c3d)'
        )
        expect(dot).to_be_hidden()
    finally:
        context.close()


def test_build_skew_prompt_only_on_commit_change_not_release_id_only(
    browser, live_server, h
):
    """Comparing stamped web commit vs deployed_release_commit shows 'New update ready
    — refresh' on commit skew, while a release-ID-only change updates the pill without
    prompting to reload."""
    context, page = sign_in(
        browser, live_server, 'staff', viewport={'width': 1280, 'height': 800}
    )
    try:
        def stamp_index(route):
            resp = route_fetch(route)
            body = resp.text().replace(
                '<meta name="rota-web-commit" content="">',
                '<meta name="rota-web-commit" content="1111111">',
            )
            route.fulfill(response=resp, body=body)

        page.route(live_server + '/', stamp_index)
        page.route(
            '**/api/me',
            h.route_json(
                'staff',
                '/api/me',
                lambda body: {
                    **body,
                    'deployed_release_id': '2026.12.30.2',
                    'deployed_release_commit': '1111111',
                },
            ),
        )
        page.reload()
        pill = page.locator('.topbar [data-version-pill]')
        expect(pill.locator('.version-pill-label')).to_have_text('Dec 30')
        expect(pill).to_have_attribute(
            'data-tip', re.compile(r'2026\.12\.30\.2 · 1111111')
        )
        expect(page.locator('.update-bar')).to_have_count(0)

        # Newer prod build commit -> quiet reload-safe prompt surfaces.
        page.unroute('**/api/me')
        page.route(
            '**/api/me',
            h.route_json(
                'staff',
                '/api/me',
                lambda body: {
                    **body,
                    'deployed_release_id': '2026.12.30.3',
                    'deployed_release_commit': '2222222',
                },
            ),
        )
        page.reload()
        bar = page.locator('.update-bar')
        expect(bar).to_be_visible()
        expect(bar).to_contain_text('New update ready — refresh')
        expect(bar.get_by_role('button', name='Reload', exact=True)).to_be_visible()
        expect(bar.get_by_role('button', name='Later', exact=True)).to_be_visible()
        assert bar.get_attribute('style') is None
    finally:
        context.close()
