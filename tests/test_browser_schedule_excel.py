"""A coordinator downloads a published rota and returns edits for preview."""

import re

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from packages.domain.schedule_export import XLSX_MEDIA

from .test_browser import (
    browser,
    holding,
    live_server,
    navigate,
    planner_tool,
    sign_in,
    wait_held,
)  # noqa: F401
from .test_browser_published_currency import WIDE, moved, only_their_own, reading, week  # noqa: F401
from .test_browser_qa_planner import settled
from .governance_support import transition
from .test_continuity_api import download, edited, issue
from .test_continuity_swaps import exchange, offer
from .test_schedule_export import published_source

pytestmark = pytest.mark.browser
WEEK = 'schedule/week/2026-10-04?edit=none'
RETURN = 'Bring changes back…'


def open_return(page):
    planner_tool(page, RETURN)
    panel = page.get_by_role('region', name='Bring changes back', exact=True)
    expect(panel.get_by_text('Preview only · No changes saved')).to_be_visible()
    return panel


def choose(page, panel, content, name='working copy.xlsx'):
    with page.expect_file_chooser() as chooser:
        panel.get_by_role('button', name='Choose Excel file').press('Enter')
    chooser.value.set_files({'name': name, 'mimeType': XLSX_MEDIA, 'buffer': content})


@pytest.mark.parametrize('linked', [False, True])
def test_exchange_instructions_or_live_request(browser, live_server, h, linked):
    source, shifts = issue(h)
    data, first, second = exchange(h, source, shifts)
    if linked:
        swap = transition(h, offer(h, source, first), 'counteroffer', 'staff_two', {'assignment_id': second})['swap']
    context, page = sign_in(browser, live_server, 'coordinator', WIDE)
    try:
        navigate(page, WEEK)
        settled(page)
        panel = open_return(page)
        with page.expect_response('**' + s.CONTINUITY_PREVIEW_PATH) as reply:
            choose(page, panel, data)
        expect(panel).to_contain_text('2 need attention')
        links = panel.get_by_role('link', name=re.compile('Open swap'))
        steps = panel.get_by_text('Swap steps for staff')
        if linked:
            expect(steps).to_have_count(0)
            expect(links).to_have_count(2)
            expect(links.first).to_have_attribute('href', '#requests?open=' + swap['id'])
            expect(links.first).to_have_accessible_name('Open swap in new tab for row 2 in Requests')
            expect(links.first).to_have_text('Open swap in new tab')
            with context.expect_page() as opened:
                links.first.press('Enter')
            requests = opened.value
            expect(requests.locator('.request-panel')).to_contain_text('Private offer note')
            assert requests.evaluate('window.opener === null')
            requests.close()
            expect(panel).to_contain_text('working copy.xlsx')
            expect(links).to_have_count(2)
        else:
            expect(links).to_have_count(0)
            steps.press('Enter')
            page.evaluate("""Object.defineProperty(navigator, 'clipboard', {
                value: {writeText: async text => {window.copiedSteps = text;}}})""")
            panel.get_by_role('button', name='Copy swap steps').press('Enter')
            assert page.evaluate('window.copiedSteps') == reply.value.json()['swap_steps']
            with transaction(h.app.state.engine) as db:
                assert not db.scalar(select(m.SwapRequest.id))
    finally:
        context.close()


def test_download_and_preview_the_issued_workbook(browser, live_server, h, tmp_path):
    source, _ = issue(h)
    context, page = sign_in(browser, live_server, 'coordinator', WIDE)
    try:
        navigate(page, WEEK)
        settled(page)
        tools = page.get_by_role('button', name='Schedule tools', exact=True)
        tools.press('Enter')
        menu = page.get_by_role('menu', name='Schedule tools', exact=True)
        expect(menu.get_by_role('menuitem', name='Print or export…')).to_be_visible()
        expect(
            menu.get_by_role(
                'menuitem', name=re.compile('Bring changes back.*preview only')
            )
        ).to_be_visible()
        menu.get_by_role('menuitem', name='Work in Excel…').press('Enter')
        panel = page.get_by_role('region', name='Work in Excel', exact=True)
        expect(panel).to_contain_text('4–10 Oct 2026 · Version 1')
        expect(panel).to_contain_text('Whole published rota')
        with (
            page.expect_request('**' + s.CONTINUITY_DOWNLOAD_PATH) as sent,
            page.expect_download() as saved,
        ):
            panel.get_by_role('button', name='Download working copy (.xlsx)').press(
                'Enter'
            )
        assert sent.value.post_data_json == source
        path = tmp_path / 'original.xlsx'
        saved.value.save_as(path)
        content = path.read_bytes()
        page.keyboard.press('Escape')
        expect(panel).to_have_count(0)
        expect(tools).to_be_focused()

        panel = open_return(page)
        choose(page, panel, content)
        expect(panel.get_by_text('No changes in this workbook')).to_be_visible()
        fold = panel.locator('details').filter(has_text='Unchanged · 2')
        expect(fold).to_have_js_property('open', False)
        fold.locator('summary').press('Enter')
        expect(
            fold.get_by_text('Rows without edits stay as published.')
        ).to_be_visible()
        with page.expect_response('**' + s.CONTINUITY_PREVIEW_PATH) as reply:
            choose(page, panel, edited(content, H2='Th', I2='Replace', I3='Extra'))
        (ready,) = reply.value.json()['changed']
        expect(panel).to_contain_text('1 needs attention')
        expect(panel).to_contain_text('1 changed')
        expect(panel).to_contain_text('Screened for review only.')
        rows = panel.get_by_role('listitem')
        expect(rows).to_have_count(2)
        expect(rows.first).to_contain_text('Row 3')
        expect(rows.first).to_contain_text('Enter a covering name or short code.')
        expect(rows.last.locator('dt')).to_have_text(['Before', 'After'])
        expect(rows.last.locator('dd')).to_have_text(['First', 'Third'])
        for label in (
            '08:00–12:00',
            ready['location'],
            ready['duty'],
            'Decide whether to record an absence.',
        ):
            assert label
            expect(rows.last).to_contain_text(label)
        expect(
            panel.get_by_role(
                'button', name=re.compile('Save|Apply|Approve|Send|Stage')
            )
        ).to_have_count(0)
        with transaction(h.app.state.engine) as db:
            assert not db.scalar(select(m.PublicationChangeList.id))
        choose(page, panel, b'invalid', 'report.xlsx')
        expect(panel).to_contain_text('Report exports can’t be brought back.')
        expect(rows).to_have_count(0)
    finally:
        context.close()


def test_older_working_copy_is_checked_against_the_new_publication(
    browser, live_server, h
):
    source, _ = issue(h)
    content = edited(download(h, source), H2='Th', I2='Replace', I3='Absent')
    approved = moved(h, source['id'])
    h.lifecycle(approved, 'publish')
    context, page = sign_in(browser, live_server, 'coordinator', WIDE)
    try:
        navigate(page, WEEK)
        settled(page)
        panel = open_return(page)
        page.evaluate(
            "document.documentElement.dir='rtl';"
            "document.documentElement.dataset.theme='dark'"
        )
        choose(page, panel, content)
        expect(panel).to_contain_text('Current version 2')
        expect(panel).to_contain_text('Version 1')
        expect(panel).to_contain_text('Choose an absence category in Schedule.')
        expect(panel).to_contain_text('1 already recorded')
        recorded = panel.locator('details').filter(has_text='Already recorded')
        expect(recorded).to_have_js_property('open', False)
        recorded.locator('summary').press('Enter')
        expect(recorded.locator('dd')).to_have_text(['First', 'Third'])
        assert panel.locator('.dock-body').evaluate(
            'e => e.scrollWidth <= e.clientWidth'
        )
        page.keyboard.press('Escape')
        navigate(page, WEEK + '&source=' + source['id'])
        settled(page)
        page.get_by_role('button', name='Schedule tools', exact=True).click()
        expect(page.get_by_role('menuitem', name=RETURN)).to_be_visible()
        expect(page.get_by_role('menuitem', name='Work in Excel…')).to_have_count(0)
    finally:
        context.close()


def test_pending_absence_requires_review_in_the_published_list(browser, live_server, h):
    source, shifts = issue(h)
    content = edited(download(h, source), I2='Absent')
    h.command(
        'coordinator',
        'publication.change',
        {
            'kind': 'absence',
            'shift_id': shifts[0]['id'],
            'assignment_id': shifts[0]['participants'][0]['id'],
            'reason': 'Synthetic absence detail',
        },
        target=source['id'],
    )
    context, page = sign_in(browser, live_server, 'coordinator', WIDE)
    try:
        navigate(page, WEEK)
        settled(page)
        panel = open_return(page)
        choose(page, panel, content)
        expect(panel).to_contain_text('Open the unsent changes in Schedule')
        expect(panel).to_contain_text('0 changed')
        expect(panel).to_contain_text('1 needs attention')
        expect(panel.get_by_role('listitem')).to_contain_text(
            'Open the published changes to review it.'
        )
        expect(panel).not_to_contain_text('Synthetic absence detail')
    finally:
        context.close()


def test_reselecting_the_file_and_losing_access_retire_old_previews(reading, h):
    page = reading
    content = download(h, published_source(h, page.publication))
    week(page, h)
    panel = open_return(page)
    endpoint = '**' + s.CONTINUITY_PREVIEW_PATH
    with holding(page) as held:
        held.hold(endpoint)
        choose(page, panel, content)
        wait_held(page, held[endpoint])
        choose(page, panel, edited(content, I2='Absent'))
        wait_held(page, held[endpoint], count=2)
        held[endpoint].pop().continue_()
        expect(panel).to_contain_text('1 changed')
        held.release(endpoint)
        expect(panel.get_by_role('listitem').locator('dd')).to_have_text(
            [re.compile('.+'), 'Absent']
        )
    page.evaluate(
        "dispatchEvent(new CustomEvent('live-changes',"
        " {detail: [{scope: 'publication'}]}))"
    )
    expect(panel).to_contain_text('The schedule changed.')
    expect(panel.get_by_role('listitem')).to_have_count(0)
    choose(page, panel, content)
    expect(panel).to_contain_text('No changes in this workbook')
    page.end()
    only_their_own(page, h)
    page.get_by_role('button', name='Schedule tools', exact=True).click()
    expect(page.get_by_role('menuitem', name=RETURN)).to_have_count(0)
    expect(page.get_by_role('menuitem', name='Work in Excel…')).to_have_count(0)
