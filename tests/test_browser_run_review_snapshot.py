"""A proposal that fills every place, reviewed against a saved draft that still has open places (issue 4548): what the
review counts opens the run's own causes, in place, and says the same before Apply, after Apply and after a later edit;
the saved draft's Fix list has one way in, apart and named. Coordinator, desktop 1440."""
import json
import re

import pytest
from playwright.sync_api import expect

from .browser_acceptance_support import shot
from .test_browser import auto_result, browser, live_server, open_rota, open_scheduling, route_fetch, sign_in  # noqa: F401
from .test_browser_cp_sat import _apply, cp_server  # noqa: F401
from .test_client_run_findings import day, fix_list, read_job, run_that_fills_every_place

pytestmark = pytest.mark.browser


def reconciles(page, review, result, *, panel=False):
    """Each number and the causes it opens are the run's, and nothing leaves the review."""
    before, after = result['fix_list_before'], result['fix_list_after']
    where = page.url
    numbers = review.get_by_role('group', name='Result')
    then = review.get_by_role('region', name='Before the run')
    for label, now, was in (('Must fix', after['summary']['must'], before['summary']['must']),
                            ('Open places', after['summary']['places_open'], before['summary']['places_open'])):
        tile = numbers.locator('.auto-stat').filter(has_text=label)
        expect(tile).to_have_text(re.compile(rf'^{label}\s*{now}\s*−{was - now} from {was}$'))
        opens = tile.get_by_role('button', name=re.compile(rf'^from {was}: '))
        opens.click()
        expect(opens).to_have_attribute('aria-expanded', 'true')
        expect(then.get_by_role('heading')).to_contain_text(str(was))
    # The must-fix causes the draft had, each with its occurrences behind it.
    numbers.locator('.auto-stat').filter(has_text='Must fix').get_by_role('button').click()
    must = [c for c in before['causes'] if c['level'] == 'must']
    rows = then.locator('li[data-cause]')
    expect(rows).to_have_count(len(must))
    for row, cause in zip(rows.all(), must, strict=True):
        expect(row).to_contain_text(cause['sentence'])
        row.get_by_role('button', name='Show evidence', exact=True).click()
        expect(row.locator('.fix-detail')).to_contain_text('8:00–12:00')
        row.get_by_role('button', name='Hide evidence', exact=True).click()
    # What the run does, never the problem it works on.
    changes = review.get_by_role('region', name='Changes', exact=True)
    if panel:  # the results window lists every change
        expect(changes.locator('li')).to_have_text([re.compile(r'^4\s*places filled'), re.compile(r'^1\s*person taken off, on leave or away')])
    # Nothing is left to fix, so nothing is offered to fix.
    expect(review.get_by_role('region', name='Still to fix')).to_have_count(0)
    assert page.url == where
    # The only way to the Fix list is the saved draft's own.
    draft = review.get_by_role('region', name='In the saved draft')
    expect(review.get_by_role('button', name=re.compile('Fix list'))).to_have_count(1)
    expect(draft.get_by_role('button', name='Open Fix list', exact=True)).to_be_visible()
    return draft


def test_the_review_adds_up_within_the_run_and_the_saved_draft_stands_apart(browser, cp_server, h):  # noqa: F811
    w, ready = run_that_fills_every_place(h)
    result = ready['result']
    assert result['additions'] and result['removals'] and result['open_places_after'] == 0
    assert fix_list(h, w)['summary']['places_open'] == 4
    context, page = sign_in(browser, cp_server, 'coordinator', viewport={'width': 1440, 'height': 1000})
    try:
        open_rota(page, w['id'])
        open_scheduling(page)
        panel = page.locator('#auto-panel')
        review = panel.get_by_role('region', name='Review')
        expect(review).to_be_visible(timeout=15000)
        shot(page, 'review-before-apply-1440', full_page=False)
        draft = reconciles(page, review, result, panel=True)
        expect(draft).not_to_contain_text('Changed since')
        shot(page, 'review-draft-then-1440', full_page=False)

        # The results window keeps what decides in view, however long its list (F28).
        dialog = page.get_by_role('dialog', name='Auto-schedule results')
        page.set_viewport_size({'width': 1440, 'height': 900})
        panel.get_by_role('button', name='Review latest result', exact=True).click()
        expect(dialog.get_by_role('button', name='Apply all 5 changes', exact=True)).to_be_in_viewport(ratio=1)
        shot(page, 'review-window-buttons-1440', full_page=False)
        dialog.get_by_role('button', name='Close dialog', exact=True).click()
        page.set_viewport_size({'width': 1440, 'height': 1000})

        _apply(page, h, panel, re.compile(r'^Apply \d+ changes$'))
        panel.get_by_role('button', name='Review latest result', exact=True).click()
        expect(dialog).to_contain_text('Applied to this draft.')
        expect(dialog).not_to_contain_text('Apply checks it')  # applied: nothing is left to check or apply
        expect(reconciles(page, dialog.get_by_role('region', name='Review', exact=True), result)).not_to_contain_text('Changed since')
        shot(page, 'review-after-apply-1440', full_page=False)

        # A later edit: one open place again, in the draft only.
        page.keyboard.press('Escape')
        h.shift(h.detail(w)['workspace'], **day(9), people=[])
        page.reload()
        open_rota(page, w['id'])
        open_scheduling(page)
        auto_result(panel)  # after a reload the panel opens on its setup; Recent runs stands with the result
        panel.locator('.run-list').get_by_role('button', name=re.compile('^Review Auto-schedule of ')).click()
        assert read_job(h, ready['id'])['result']['fix_list_before'] == result['fix_list_before']
        draft = reconciles(page, dialog.get_by_role('region', name='Review', exact=True), result)
        expect(draft).to_contain_text('Changed since')
        shot(page, 'review-after-later-edit-1440', full_page=False)
        draft.get_by_role('button', name='Open Fix list', exact=True).click()
        expect(dialog).to_have_count(0)
        listed = page.get_by_role('region', name='Fix list', exact=True)
        expect(listed.locator('li[data-cause][data-level="must"]')).to_have_count(fix_list(h, w)['summary']['must'], timeout=15000)
    finally:
        context.close()


def test_an_old_result_says_once_whose_names_and_times_it_shows(browser, cp_server, h):  # noqa: F811
    """A result stored before runs kept their Fix lists reads its people and sessions from the draft of now: said once, at
    the head of its findings. A run of today reads its own and says nothing."""
    w, ready = run_that_fills_every_place(h)
    problem = {'code': 'TIME_OVERLAP', 'severity': 'error', 'message': 'Two duties at once', 'rule_id': None, 'shift_id': h.detail(w)['shifts'][0]['id'],
               'person_id': h.seed['people'][1], 'start': None, 'end': None, 'detail': {}}
    old = [True]

    def stored(route):
        response = route_fetch(route)
        body = response.json()
        result = body['job'].get('result')
        if old and result:
            for key in ('fix_list_before', 'fix_list_after', 'score_delta', 'open_places_before', 'open_places_after', 'changes_by_cause'):
                result.pop(key, None)
            result['validation'].update(findings=[problem], error_count=1, valid=False)
        route.fulfill(response=response, body=json.dumps(body))
    context, page = sign_in(browser, cp_server, 'coordinator', viewport={'width': 1440, 'height': 1000})
    try:
        page.route('**/api/jobs/' + ready['id'], stored)
        note = page.locator('#auto-panel').get_by_text('Names and times as in the draft of now', exact=True)
        for expected in (1, 0):
            open_rota(page, w['id'])
            open_scheduling(page)
            review = page.locator('#auto-panel').get_by_role('region', name='Review')
            expect(review).to_be_visible(timeout=15000)
            expect(review.locator('.auto-needs')).to_have_count(expected)
            expect(note).to_have_count(expected)
            if old:
                shot(page, 'review-old-result-1440', full_page=False)
            old.clear()
            page.reload()
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()
