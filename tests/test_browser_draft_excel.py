"""Desktop planners review the workbook's own draft, then save every edit or none."""

import re

import pytest
from playwright.sync_api import expect

from packages.contracts import schemas as s
from packages.contracts.draft_grid import DRAFT_GRID_MAX_DAYS, DRAFT_GRID_REMOVE

from .test_browser import browser, live_server, planner_tool, sign_in  # noqa: F401
from .test_browser_published_currency import WIDE
from .test_browser_qa_planner import settled
from .test_browser_schedule_excel import RETURN, WEEK, choose
from .test_bulk_single_commands import availability
from .test_draft_grid import download, edited, preview, scope, seed, state
from .unit_seed import fast_shift, fast_workspace

pytestmark = pytest.mark.browser


def open_draft(browser, live_server, value):
    context, page = sign_in(
        browser,
        live_server,
        'coordinator',
        WIDE,
        route='schedule/week/2026-10-04?edit=' + value['source']['id'],
    )
    settled(page)
    return context, page


def batch(response):
    request = response.request
    return (
        request.url.endswith('/api/commands')
        and request.method == 'POST'
        and request.post_data_json['kind'] == 'bulk.apply'
    )


def test_review_every_draft_assignment_before_one_commit_and_one_undo(
    browser, live_server, h, tmp_path
):
    value = seed(h)
    context, page = open_draft(browser, live_server, value)
    try:
        before = state(h, value)
        tools = page.get_by_role('button', name='Rota tools', exact=True)
        tools.press('Enter')
        menu = page.get_by_role('menu', name='Rota tools', exact=True)
        expect(menu.get_by_role('menuitem', name=RETURN)).to_have_count(1)
        menu.get_by_role('menuitem', name='Work in Excel…').press('Enter')
        panel = page.get_by_role('region', name='Work in Excel', exact=True)
        expect(panel).to_contain_text('October draft')
        expect(panel).to_contain_text(DRAFT_GRID_REMOVE)
        expect(panel).to_contain_text('Filters don’t apply')
        with (
            page.expect_request('**' + s.DRAFT_GRID_DOWNLOAD_PATH) as sent,
            page.expect_download() as saved,
        ):
            panel.get_by_role('button', name='Download working copy (.xlsx)').press(
                'Enter'
            )
        assert sent.value.post_data_json == value
        path = tmp_path / 'grid.xlsx'
        saved.value.save_as(path)
        original = path.read_bytes()
        page.keyboard.press('Escape')
        expect(tools).to_be_focused()

        planner_tool(page, RETURN)
        panel = page.get_by_role('region', name='Bring changes back', exact=True)
        expect(panel.get_by_role('radio', name='Draft grid')).to_be_checked()
        choose(page, panel, original)
        expect(panel).to_contain_text('4 unchanged')
        apply = panel.get_by_role('button', name=re.compile('^Apply '))
        expect(apply).to_have_count(0)
        with page.expect_response('**' + s.DRAFT_GRID_PREVIEW_PATH) as reviewed:
            choose(
                page,
                panel,
                edited(original, I2='TH', J2=DRAFT_GRID_REMOVE, I3='Second'),
            )
        proposal = reviewed.value.json()
        expect(panel).to_contain_text('October draft')
        expect(panel).to_contain_text('4–10 Oct 2026')
        expect(panel).to_contain_text('1 unchanged')
        expect(panel).to_contain_text('1 removal')
        changes = panel.get_by_role('list', name='Changes')
        expect(changes.locator('strong')).to_have_text(
            ['Assignments!I2', 'Assignments!J2', 'Assignments!I3']
        )
        expect(changes.locator('dd')).to_have_text(
            ['First', 'Third', 'First', 'Open place', 'Open place', 'Second']
        )
        expect(apply).to_have_text('Apply 3 changes to draft')
        assert state(h, value) == before
        with page.expect_response(batch) as write:
            apply.press('Enter')
        assert write.value.ok and write.value.request.headers['idempotency-key']
        assert write.value.request.post_data_json == {
            k: v for k, v in proposal['command'].items() if v is not None
        }
        assert write.value.json()['counts']['changed'] == 2
        expect(panel).to_have_count(0)
        after = state(h, value)
        assert [
            {p['person_id'] for p in shift['participants']} for shift in after[1]
        ] == [set(h.seed['people'][1:]), set()]
        with page.expect_response(batch) as undo:
            page.locator('.toast').get_by_role('button', name='Undo', exact=True).press(
                'Enter'
            )
        assert undo.value.ok
        assert state(h, value)[1] == before[1]
    finally:
        context.close()


def test_return_from_published_schedule_and_clear_stale_or_blocked_changes(
    browser, live_server, h
):
    value = seed(h)
    original = download(h, value)
    availability(h, person_id=h.seed['people'][1])
    before = state(h, value)
    context, page = sign_in(browser, live_server, 'coordinator', WIDE, route=WEEK)
    try:
        settled(page)
        planner_tool(page, RETURN)
        panel = page.get_by_role('region', name='Bring changes back', exact=True)
        expect(panel.get_by_role('radio', name='Published rota')).to_be_checked()
        panel.get_by_role('radio', name='Draft grid').press('Space')
        page.evaluate(
            "document.documentElement.dir='rtl';document.documentElement.dataset.theme='dark'"
        )
        choose(page, panel, b'invalid')
        expect(
            panel.get_by_role('button', name='Switch to published rota')
        ).to_be_visible()
        choose(page, panel, edited(original, I2='', J2=DRAFT_GRID_REMOVE))
        blockers = panel.get_by_role('list', name='Blockers')
        expect(blockers).to_contain_text('Assignments!I2')
        expect(blockers).to_contain_text(DRAFT_GRID_REMOVE)
        apply = panel.get_by_role('button', name=re.compile('^Apply '))
        expect(apply).to_have_count(0)

        content = edited(original, I2='Second', J2=DRAFT_GRID_REMOVE)
        choose(page, panel, content)
        expect(blockers).to_have_count(0)
        expect(panel.get_by_role('list', name='Warnings')).to_contain_text(
            'Assignments!I2'
        )
        expect(panel).not_to_contain_text('PRIVATE')
        expect(apply).to_be_enabled()
        assert panel.locator('.dock-body').evaluate(
            'e => e.scrollWidth <= e.clientWidth'
        )
        apply.focus()
        page.evaluate(
            """id => dispatchEvent(new CustomEvent('live-changes',
            {detail: [{scope:'workspace', id}]}))""",
            value['source']['id'],
        )
        again = panel.get_by_role('button', name='Check file again')
        expect(again).to_be_visible()
        expect(panel).not_to_contain_text('copy across')
        expect(apply).to_have_count(0)
        expect(panel.get_by_role('listitem')).to_have_count(0)
        page.keyboard.press('Tab')
        expect(again).to_be_focused()
        with page.expect_response('**' + s.DRAFT_GRID_PREVIEW_PATH) as rechecked:
            page.keyboard.press('Enter')
        assert [row['cell_ref'] for row in rechecked.value.json()['changed']] == [
            'Assignments!I2',
            'Assignments!J2',
        ]
        expect(apply).to_have_text('Apply 2 changes to draft')
        expect(again).to_have_count(0)
        assert state(h, value) == before

        # The next file replaces the review. Large lists keep exact spreadsheet
        # addresses and the first row on each new page receives keyboard focus.
        invalid = edited(original, I2='')
        data = preview(h, invalid)
        issue = data['issues'][0]
        data['issues'] = [
            {**issue, 'cell_ref': f'Assignments!AK{i}'} for i in range(2, 24)
        ]
        page.route(
            '**' + s.DRAFT_GRID_PREVIEW_PATH,
            lambda route: route.fulfill(json=data),
            times=1,
        )
        choose(page, panel, invalid)
        expect(panel).to_contain_text('22 blockers')
        expect(blockers.get_by_role('listitem')).to_have_count(20)
        panel.get_by_role('button', name='Next page').press('Enter')
        expect(blockers.get_by_role('listitem')).to_have_count(2)
        expect(blockers.get_by_role('listitem').first).to_be_focused()
        expect(blockers.locator('strong')).to_have_text(
            ['Assignments!AK22', 'Assignments!AK23']
        )
        expect(apply).to_have_count(0)
    finally:
        context.close()


def test_stale_apply_rechecks_but_never_saves_a_partial_or_unverified_batch(
    browser, live_server, h
):
    value = seed(h)
    content = edited(download(h, value), I2='Third', J2=DRAFT_GRID_REMOVE)
    before = state(h, value)
    context, page = open_draft(browser, live_server, value)
    try:
        planner_tool(page, RETURN)
        panel = page.get_by_role('region', name='Bring changes back', exact=True)
        apply = panel.get_by_role('button', name=re.compile('^Apply '))
        again = panel.get_by_role('button', name='Check file again')
        path = '**' + s.DRAFT_GRID_PREVIEW_PATH
        with page.expect_response(path) as reviewed:
            choose(page, panel, content)
        data = reviewed.value.json()
        page.route(
            '**/api/commands',
            lambda route: route.fulfill(
                status=409,
                json={'error': {'code': 'STALE_REVISION', 'message': 'Draft changed.'}},
            ),
            times=1,
        )
        apply.press('Enter')
        expect(again).to_be_visible()
        expect(panel).not_to_contain_text('copy across')
        expect(apply).to_have_count(0)
        data['source']['revision'] += 1
        data['command'] = None
        data['changed'] = [data['changed'][1]]
        data['issues'] = [
            {
                'code': 'draft_conflict',
                'cell_ref': 'Assignments!I2',
                'message': 'This duty changed.',
            }
        ]
        page.route(path, lambda route: route.fulfill(json=data), times=1)
        with page.expect_request(path) as retry:
            again.press('Enter')
        assert content in retry.value.post_data_buffer
        blockers = panel.get_by_role('list', name='Blockers')
        expect(blockers).to_contain_text('Assignments!I2')
        expect(blockers).to_contain_text('This duty changed.')
        expect(panel.get_by_role('list', name='Changes')).to_contain_text(
            'Assignments!J2'
        )
        expect(apply).to_have_count(0)
        expect(again).to_have_count(0)
        page.route(
            path,
            lambda route: route.fulfill(
                status=409,
                json={
                    'error': {'code': 'STALE_REVISION', 'message': 'Unknown baseline.'}
                },
            ),
            times=1,
        )
        choose(page, panel, content)
        expect(panel).to_contain_text('copy across')
        expect(again).to_have_count(0)
        expect(apply).to_have_count(0)
        assert state(h, value) == before
    finally:
        context.close()


def test_download_month_clips_to_the_draft_and_rejects_long_typed_ranges(
    browser, live_server, h
):
    workspace = fast_workspace(h, 'Two months', '2026-09-20', '2026-11-12')
    value = scope(fast_shift(h, workspace)['workspace'])
    context, page = open_draft(browser, live_server, value)
    try:
        planner_tool(page, 'Work in Excel…')
        panel = page.get_by_role('region', name='Work in Excel', exact=True)
        last = panel.get_by_label('Last day (included)')
        expect(last).to_have_value('Sat 31 Oct 2026')
        last.fill('2026-11-01')
        go = panel.get_by_role('button', name='Download working copy (.xlsx)')
        go.press('Enter')
        expect(panel).to_contain_text(f'Choose at most {DRAFT_GRID_MAX_DAYS} days.')
        last.fill('2026-10-04')
        with (
            page.expect_request('**' + s.DRAFT_GRID_DOWNLOAD_PATH) as sent,
            page.expect_download(),
        ):
            go.press('Enter')
        assert sent.value.post_data_json == {
            **value,
            'range': {'start': '2026-10-01', 'end': '2026-10-05'},
        }
    finally:
        context.close()
