"""A coordinator reviews an edited workbook and stages selected rows for approval."""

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
from .test_continuity_api import download, edited, issue, preview
from .test_schedule_export import published_source

pytestmark = pytest.mark.browser
WEEK = 'schedule/week/2026-10-04?edit=none'
RETURN = 'Bring changes back…'


def open_return(page):
    planner_tool(page, RETURN)
    panel = page.get_by_role('region', name='Bring changes back', exact=True)
    expect(panel.get_by_text('Review edits before staging')).to_be_visible()
    return panel


def choose(page, panel, content, name='working copy.xlsx'):
    with page.expect_file_chooser() as chooser:
        panel.get_by_role('button', name='Choose Excel file').press('Enter')
    chooser.value.set_files({'name': name, 'mimeType': XLSX_MEDIA, 'buffer': content})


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
                'menuitem', name=RETURN, exact=True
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
        expect(panel).to_contain_text('Edits in rows hidden by Excel filters count too.')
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
            'Absence · Row 2',
        ):
            assert label
            expect(rows.last).to_contain_text(label)
        expect(
            panel.get_by_role(
                'button', name=re.compile('Save|Apply|Approve|Send')
            )
        ).to_have_count(0)
        stage = panel.get_by_role('button', name='Stage selected')
        expect(stage).to_be_disabled()
        panel.get_by_role('checkbox', name='Select row 2').press('Space')
        expect(stage).to_be_disabled()
        expect(panel.get_by_label('Absence · Row 2')).to_have_value('')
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
        category = panel.get_by_label('Absence · Row 3')
        expect(category).to_be_disabled()
        expect(category.locator('option[value=not_absent]')).to_have_count(0)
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
        expect(panel.get_by_role('button', name='Stage selected')).to_have_count(0)
        expect(panel.get_by_role('button', name='Review published changes')).to_be_visible()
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


def test_lost_stage_reply_reuses_the_receipt_then_undo_opens_on_the_successor(browser, live_server, h):
    source, _ = issue(h)
    content = edited(download(h, source), H2='Th', I2='Replace', H3='Th', I3='Replace')
    successor = h.lifecycle(moved(h, source['id']), 'publish')['publication_id']
    context, page = sign_in(browser, live_server, 'coordinator', WIDE)
    attempts, saved = [], []

    def lose_first_answer(route):
        attempts.append(route.request.headers['idempotency-key'])
        assert route.request.headers['x-csrf-token']
        if len(attempts) == 1:
            reply = route.fetch()
            assert reply.ok, reply.text()
            saved.append(reply.json())
            route.abort()
        else:
            route.continue_()

    try:
        navigate(page, WEEK + '&source=' + source['id'])
        settled(page)
        panel = open_return(page)
        choose(page, panel, content)
        expect(panel).to_contain_text('1 already recorded')
        panel.get_by_role('checkbox', name='Select row 3').press('Space')
        stage = panel.get_by_role('button', name='Stage selected')
        expect(stage).to_be_disabled()
        panel.get_by_label('Absence · Row 3').select_option('not_absent')
        page.route('**' + s.CONTINUITY_STAGE_PATH, lose_first_answer)
        stage.press('Enter')
        expect(panel).to_contain_text('1 staged · Nothing sent for approval')
        assert len(attempts) == 2 and attempts[0] == attempts[1]
        assert saved[0]['publication_id'] == successor and saved[0]['staged_rows'] == [3]
        assert [c['status'] for c in saved[0]['changes']] == ['draft']
        assert not saved[0]['changes'][0]['records_absence']
        panel.get_by_role('button', name='Review changes or undo').press('Enter')
        changes = page.locator('.pc-panel')
        expect(changes).to_contain_text('Third')
        expect(page).to_have_url(re.compile('source=' + re.escape(successor)))
        with page.expect_request(lambda r: r.url.endswith('/api/commands')
                                 and r.post_data_json['kind'] == 'publication.change.undo') as undo:
            changes.get_by_role('button', name=re.compile('^Undo this change')).press('Enter')
        assert undo.value.post_data_json['target_id'] == successor
        expect(changes).to_contain_text('No changes.')
    finally:
        context.close()


def test_conflict_rechecks_the_same_file_and_requires_a_new_selection(browser, live_server, h):
    source, _ = issue(h)
    content = edited(download(h, source), H2='Th', I2='Extra', I3='Absent')
    context, page = sign_in(browser, live_server, 'coordinator', WIDE)
    try:
        navigate(page, WEEK)
        settled(page)
        panel = open_return(page)
        choose(page, panel, content)
        panel.get_by_role('button', name='Select all 2').press('Enter')
        expect(panel).to_contain_text('1 decision needed')
        stage = panel.get_by_role('button', name='Stage selected')
        expect(stage).to_be_disabled()
        panel.get_by_label('Absence · Row 3').select_option('leave')
        page.route('**' + s.CONTINUITY_STAGE_PATH, lambda route: route.fulfill(
            status=409, json={'error': {'code': 'CONTINUITY_STALE', 'message': 'Review again.'}}), times=1)
        with page.expect_response('**' + s.CONTINUITY_PREVIEW_PATH) as previewed:
            stage.press('Enter')
        assert [r['row'] for r in previewed.value.json()['changed']] == [2, 3]
        expect(panel).to_contain_text('Review the updated rows and select again.')
        expect(panel.get_by_role('checkbox', checked=True)).to_have_count(0)
        expect(panel.get_by_label('Absence · Row 3')).to_have_value('')
        expect(stage).to_be_disabled()
        panel.get_by_role('checkbox', name='Select row 2').check()
        with page.expect_response('**' + s.CONTINUITY_STAGE_PATH) as staged:
            stage.press('Enter')
        reply = staged.value.json()
        assert reply['staged_rows'] == [2] and reply['unselected_rows'] == [3]
        expect(panel).to_contain_text('Not selected · 1')
        expect(panel).to_contain_text('Staged · 1')
        skipped = panel.locator('details').filter(has_text='Not selected · 1')
        skipped.locator('summary').press('Enter')
        expect(skipped).to_contain_text('Row 3 · Absent')
        expect(panel.get_by_role('button', name='Stage selected')).to_have_count(0)
    finally:
        context.close()


def test_large_review_keeps_links_decisions_and_limits_across_pages(browser, live_server, h):
    source, _ = issue(h)
    content = edited(download(h, source), H2='Th', I2='Replace', I3='Absent')
    data = preview(h, content)
    replace, absent = data['changed']
    last = s.PUBLICATION_CHANGE_LIMIT + 3
    data['changed'] = [
        {**replace, 'row': i, 'related_rows': [i]} for i in range(2, last + 1)
    ]
    data['changed'][0]['related_rows'] = [2, last]
    data['changed'][-1] = {**absent, 'row': last, 'related_rows': [2, last]}
    data['changed'][1]['timing'] = 'ended'
    # Every available row except the first and last belongs to one of several complete groups.
    # The first page touches them all, so its bulk action would exceed the server limit by one.
    for start in range(2, 7):
        group = data['changed'][start:-1:5]
        for row in group:
            row['related_rows'] = [r['row'] for r in group]
    context, page = sign_in(browser, live_server, 'coordinator', WIDE)
    try:
        navigate(page, WEEK)
        settled(page)
        panel = open_return(page)
        page.route('**' + s.CONTINUITY_PREVIEW_PATH, lambda route: route.fulfill(json=data))
        choose(page, panel, content)
        expect(panel).to_contain_text(f'Up to {s.PUBLICATION_CHANGE_LIMIT} rows')
        expect(panel.get_by_role('button', name=re.compile('^Select all'))).to_have_count(0)
        expect(panel.get_by_role('checkbox', name='Select row 3', exact=True)).to_have_count(0)
        panel.get_by_role('button', name='Select page and linked rows').press('Enter')
        first = panel.get_by_role('checkbox', name='Select row 2 and 1 linked row')
        expect(panel).to_contain_text(f'Select up to {s.PUBLICATION_CHANGE_LIMIT} rows')
        expect(first).not_to_be_checked()
        expect(panel.get_by_role('checkbox', checked=True)).to_have_count(0)
        panel.get_by_role('checkbox', name=re.compile('^Select row 4 and ')).press('Space')
        expect(panel).to_contain_text(f'{len(data["changed"][2]["related_rows"])} of {len(data["changed"])} selected')
        panel.get_by_role('button', name='Clear selection').press('Enter')
        expect(first).not_to_be_checked()
        first.press('Space')
        expect(panel).to_contain_text('1 off page · 2 decisions needed')
        panel.get_by_label('Absence · Row 2', exact=True).select_option('not_absent')
        panel.get_by_role('button', name='Next decision').press('Enter')
        final = panel.get_by_label(f'Absence · Row {last}', exact=True)
        expect(final).to_be_focused()
        expect(final.locator('option[value=not_absent]')).to_have_count(0)
        stage = panel.get_by_role('button', name='Stage selected')
        expect(stage).to_be_disabled()
        final.select_option('sick')
        expect(stage).to_be_enabled()
        panel.get_by_role('checkbox', name=f'Select row {last} and 1 linked row').uncheck()
        expect(panel).to_contain_text(f'0 of {len(data["changed"])} selected')
        expect(stage).to_be_disabled()
    finally:
        context.close()
