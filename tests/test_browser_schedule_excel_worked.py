"""A workbook can stage reported whole duties and future cover together, without assuming attendance."""

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_published_currency import WIDE
from .test_browser_qa_planner import settled
from .test_browser_schedule_excel import WEEK, choose, open_return
from .test_continuity_api import download, edited, preview
from .test_schedule_export import published_source
from .unit_seed import fast_publish, fast_shift, fast_workspace

pytestmark = pytest.mark.browser
WORKER = 'سلمى 7'


def workbook(h, mixed):
    # Straddle the suite's fixed 3 October clock, including when the API runs in separate processes.
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, h.seed['people'][2]).display_name = WORKER
    w = fast_workspace(h, start='2026-10-01')
    for person, day in zip(h.seed['people'][:2], ['01', '05' if mixed else '02'], strict=True):
        w = fast_shift(h, w, f'2026-10-{day}T08:00:00+02:00', f'2026-10-{day}T12:00:00+02:00',
                       people=[person])['workspace']
    source = published_source(h, fast_publish(h, w)['publication_id'])
    return edited(download(h, source), H2=WORKER, I2='Replace', H3=WORKER, I3='Replace')


def confirmation(panel, row):
    return panel.get_by_role('checkbox', name=f'Row {row} · I confirm {WORKER} worked the entire duty', exact=True)


@pytest.mark.parametrize('mixed', [False, True], ids=['past-only', 'past-and-upcoming'])
def test_confirm_each_worker_before_staging_one_list(browser, live_server, h, mixed):
    content = workbook(h, mixed)
    context, page = sign_in(browser, live_server, 'coordinator', WIDE)
    try:
        navigate(page, WEEK)
        settled(page)
        panel = open_return(page)
        page.evaluate("document.documentElement.dir='rtl'")
        choose(page, panel, content)
        first = confirmation(panel, 2)
        expect(first).to_be_disabled()
        expect(first).not_to_be_checked()
        expect(panel.get_by_label('Absence · Row 2')).to_have_count(0)
        expect(panel.get_by_text('What happened', exact=True)).to_have_count(1 if mixed else 2)
        expect(panel.get_by_text('Upcoming', exact=True)).to_have_count(int(mixed))
        expect(panel.get_by_role('listitem').first.locator('dt')).to_have_text(['Scheduled', 'Reported'])
        panel.get_by_role('button', name='Select all 2').press('Enter')
        expect(panel).to_contain_text('2 decisions needed')
        expect(first).not_to_be_checked()
        stage = panel.get_by_role('button', name='Stage selected')
        expect(stage).to_be_disabled()
        next_answer = panel.get_by_role('button', name='Next decision')
        next_answer.press('Enter')
        expect(first).to_be_focused()
        first.press('Space')
        expect(stage).to_be_disabled()
        next_answer.press('Enter')
        if mixed:
            second = panel.get_by_label('Absence · Row 3')
            expect(second).to_be_focused()
            expect(second).to_have_value('')
            second.select_option('not_absent')
        else:
            second = confirmation(panel, 3)
            expect(second).to_be_focused()
            expect(second).not_to_be_checked()
            second.press('Space')
        expect(stage).to_be_enabled()
        first.press('Space')
        expect(stage).to_be_disabled()
        first.press('Space')
        assert panel.locator('.dock-body').evaluate('e => e.scrollWidth <= e.clientWidth')
        with page.expect_response('**' + s.CONTINUITY_STAGE_PATH) as staged:
            stage.press('Enter')
        result = staged.value.json()
        assert result['staged_rows'] == [2, 3]
        assert [c.get('correction_kind') for c in result['changes']] == [
            'worked_duty', None if mixed else 'worked_duty']
        assert all(c['status'] == 'draft' and c['records_absence'] is False for c in result['changes'])
        expect(panel).to_contain_text('2 staged · Nothing sent for approval')
        expect(panel).to_contain_text(f'What happened · {1 if mixed else 2}')
        if mixed:
            expect(panel).to_contain_text('Upcoming · 1')
        else:
            expect(panel).not_to_contain_text('Upcoming')
        expect(panel.get_by_role('button', name='Review changes or undo')).to_be_focused()
        panel.locator('summary').filter(has_text='Staged · 2').press('Enter')
        expect(panel.get_by_role('listitem').first).to_contain_text(WORKER)
        expect(panel.get_by_role('checkbox')).to_have_count(0)
    finally:
        context.close()


def test_mixed_links_never_answer_for_a_worker_or_enable_unsupported_rows(browser, live_server, h):
    content = workbook(h, True)
    data = preview(h, content)
    past, future = data['changed']
    # Exercise cross-page links and mismatched server markers without manufacturing real assignments.
    invalid = [{'correction_kind': None}, {'required_decision': None}, {'timing': 'in_progress'},
               {'action': 'extra'}, {'status': 'blocked', 'code': 'partial_duty'}, {'after': None}]
    data['changed'] = [
        {**past, 'related_rows': [2, 22]},
        *[{**past, **invalid[i % len(invalid)], 'row': i, 'related_rows': [i]} for i in range(3, 22)],
        {**future, 'row': 22, 'related_rows': [2, 22]},
    ]
    context, page = sign_in(browser, live_server, 'coordinator', WIDE)
    try:
        navigate(page, WEEK)
        settled(page)
        panel = open_return(page)
        page.route('**' + s.CONTINUITY_PREVIEW_PATH, lambda route: route.fulfill(json=data))
        choose(page, panel, content)
        expect(panel.get_by_role('checkbox')).to_have_count(2)
        panel.get_by_role('button', name='Select all 2').press('Enter')
        expect(panel).to_contain_text('1 off page · 2 decisions needed')
        first = confirmation(panel, 2)
        first.press('Space')
        panel.get_by_role('button', name='Next decision').press('Enter')
        future_choice = panel.get_by_label('Absence · Row 22')
        expect(future_choice).to_be_focused()
        future_choice.select_option('not_absent')
        stage = panel.get_by_role('button', name='Stage selected')
        expect(stage).to_be_enabled()
        linked = panel.get_by_role('checkbox', name='Select row 22 and 1 linked row')
        linked.uncheck()
        expect(panel).to_contain_text('0 of 21 selected')
        linked.check()
        expect(future_choice).to_have_value('')
        future_choice.select_option('not_absent')
        expect(stage).to_be_disabled()
        panel.get_by_role('button', name='Next decision').press('Enter')
        expect(first).to_be_focused()
        expect(first).not_to_be_checked()
    finally:
        context.close()
