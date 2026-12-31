"""New rota (audit G-01, G-02, G-30, G-42): a start that cannot succeed is disabled with its reason, the dialog has no
taglines, and a rota created with "Run auto-schedule after setup" opens on its Auto-schedule panel, which shows the run
and then its result without any click. Coordinator, 1440 light and 390 dark."""
import re
from contextlib import contextmanager

import pytest
from playwright.sync_api import expect

from apps.worker.main import process_one
from .test_browser import browser, holding, live_server, sign_in, navigate, new_draft, save_dialog  # noqa: F401
from .test_browser_cp_sat import cp_server  # noqa: F401
from .test_series_reconciliation import template

pytestmark = pytest.mark.browser
VIEWS = [pytest.param({'width': 1440, 'height': 900}, 'light', id='1440-light'),
         pytest.param({'width': 390, 'height': 844}, 'dark', id='390-dark')]


def start_choice(dialog, value):
    return dialog.get_by_label('Start from', exact=True).locator(f'option[value="{value}"]')


@pytest.mark.parametrize('view,scheme', VIEWS)
def test_a_start_that_cannot_succeed_is_disabled_with_its_reason(browser, live_server, h, view, scheme):
    series = [r for r in h.get('admin', '/api/catalogues')['recurring_series'] if r.get('active')]
    rotas = h.get('coordinator', '/api/workspaces?limit=1')['workspaces']
    context, page = sign_in(browser, live_server, 'coordinator', viewport=view)
    page.emulate_media(color_scheme=scheme)
    try:
        navigate(page, 'planner')
        new_draft(page)
        dialog = page.get_by_role('dialog', name='New rota', exact=True)
        expect(dialog).not_to_contain_text('Nothing is shared with staff until it is approved and published')
        expect(dialog).not_to_contain_text('Current rules and eligibility apply')
        if series:
            expect(start_choice(dialog, 'patterns')).to_be_enabled()
        else:
            expect(start_choice(dialog, 'patterns')).to_be_disabled()
            expect(start_choice(dialog, 'patterns')).to_have_attribute('data-hint', 'None set up yet · Configuration')
        if rotas:
            expect(start_choice(dialog, 'previous')).to_be_enabled()
        else:
            expect(start_choice(dialog, 'previous')).to_be_disabled()
            expect(start_choice(dialog, 'previous')).to_have_attribute('data-hint', 'no rota to copy yet')
        # An empty rota has nothing to auto-schedule: no toggle for it.
        expect(dialog.get_by_label('Run auto-schedule after setup', exact=True)).to_be_hidden()
    finally:
        context.close()


@pytest.mark.parametrize('start_from', ['patterns', 'previous'], ids=['recurring', 'copy'])
def test_new_rota_creates_a_draft_without_starting_auto_schedule(browser, live_server, h, start_from):
    if start_from == 'patterns':
        template(h, days=(0,), ends_on=None)
    else:
        source = h.shift(h.workspace('Copy source'), people=[])['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'schedule/week/2026-10-04' if start_from == 'patterns' else 'planner')
        new_draft(page)
        dialog = page.get_by_role('dialog', name='New rota', exact=True)
        dialog.get_by_label('Start from', exact=True).select_option(start_from)
        automate = dialog.get_by_label('Run auto-schedule after setup', exact=True)
        expect(automate).to_be_visible()
        expect(automate).not_to_be_checked()
        # The previous rota loads separately once the suggested dates are known.
        expect(dialog.get_by_label('Rota name', exact=True)).to_have_value(re.compile(r'^Rota '))
        if start_from == 'previous':
            expect(dialog.get_by_label('Previous rota', exact=True)).to_have_value(source['id'])

        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.method == 'POST'
                                  and r.request.post_data_json.get('kind') == 'workspace.create') as created:
            save_dialog(dialog, 'Create draft')
        assert created.value.ok, created.value.text()
        assert created.value.request.post_data_json['payload']['generate_assignments'] is False
        result = created.value.json()
        assert result['setup']['created'] > 0
        jobs = h.get('coordinator', '/api/jobs?workspace_id=' + result['workspace']['id'])['jobs']
        assert not any(job['kind'] == 'generation' for job in jobs)
    finally:
        context.close()


@pytest.mark.parametrize('view,scheme', VIEWS)
def test_new_rota_with_auto_schedule_opens_on_its_run_and_result(browser, cp_server, h, view, scheme):
    source = h.shift(h.workspace('Copy source for auto-schedule'), people=[])['workspace']
    context, page = sign_in(browser, cp_server, 'coordinator', viewport=view)
    page.emulate_media(color_scheme=scheme)
    try:
        navigate(page, 'planner')
        new_draft(page)
        dialog = page.get_by_role('dialog', name='New rota', exact=True)
        dialog.get_by_label('Start from', exact=True).select_option('previous')
        expect(dialog.get_by_label('Previous rota', exact=True)).to_have_value(source['id'])
        automate = dialog.get_by_label('Run auto-schedule after setup', exact=True)
        expect(automate).not_to_be_checked()
        expect(dialog.get_by_role('button', name=re.compile('^Create draft'))).to_be_visible()
        # F-N1: the button says the run starts too; unticked, it is a plain Create draft.
        automate.check()
        create = dialog.get_by_role('button', name=re.compile('^Create and auto-schedule'))
        expect(create).to_be_visible()
        automate.uncheck()
        expect(dialog.get_by_role('button', name=re.compile('^Create draft'))).to_be_visible()
        automate.check()
        save_dialog(dialog, re.compile('^Create and auto-schedule'))
        panel = page.locator('#auto-panel')
        expect(panel).to_be_visible()  # opened for the run, not left closed on an unstaffed draft
        expect(panel.locator('.auto-body')).to_have_attribute('data-state', 'run')
        process_one(h.app.state.engine)
        expect(panel.get_by_role('region', name='Review')).to_be_visible(timeout=20000)
    finally:
        context.close()


FIRST_WEEK_NAME = 'Rota 4–10 Oct 2026'


@contextmanager
def pending_first_week(page, route='planner'):
    """Keep the initial overlap check in flight until the first edit or submit is complete."""
    overlaps = '**/api/schedule/overlaps?starts_on=2026-10-04&ends_on=2026-10-11'
    navigate(page, route)
    with holding(page) as held:
        held.hold(overlaps)
        with page.expect_request(overlaps):
            if route == 'home':
                page.get_by_role('button', name='New rota', exact=True).first.click()
            else:
                new_draft(page)
        dialog = page.get_by_role('dialog', name='New rota', exact=True)
        name = dialog.get_by_label('Rota name', exact=True)
        expect(name).to_have_value(FIRST_WEEK_NAME)
        yield dialog, name
        with page.expect_response(overlaps) as overlap:
            held.release(overlaps)
        assert overlap.value.json()['suggested_name'] == FIRST_WEEK_NAME


def test_new_rota_creates_with_the_generated_name_before_overlap_returns(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        with pending_first_week(page) as (dialog, _):
            with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.method == 'POST'
                                      and r.request.post_data_json.get('kind') == 'workspace.create') as created:
                dialog.get_by_role('button', name='Create draft', exact=True).click()
            assert created.value.ok, created.value.text()
            assert created.value.request.post_data_json['payload']['name'] == FIRST_WEEK_NAME
            assert created.value.json()['workspace']['name'] == FIRST_WEEK_NAME
        expect(dialog).to_have_count(0)
    finally:
        context.close()


def test_new_rota_suggestion_clears_the_error_for_an_emptied_name(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        with pending_first_week(page) as (dialog, name):
            name.fill('')
            dialog.get_by_role('button', name='Create draft', exact=True).click()
            expect(name).to_have_attribute('aria-invalid', 'true')
            error = dialog.locator('.field-error').filter(has_text=re.compile(r'^Add a rota name$'))
            expect(error).to_be_visible()
        expect(name).to_have_value(FIRST_WEEK_NAME)
        expect(name).not_to_have_attribute('aria-invalid', 'true')
        expect(error).to_be_hidden()
    finally:
        context.close()


def test_new_rota_from_schedule_starts_after_latest_rota_unless_viewing_future_empty_period(browser, live_server, h):
    from datetime import datetime, timedelta
    from .test_browser_home import local_today, month_start
    from .test_browser_schedule_views import show

    day = local_today()
    this_month = month_start(day, 0)
    next_month = month_start(day, 1)
    after_next = month_start(day, 2)
    future_month = month_start(day, 3)
    after_future = month_start(day, 4)

    w = h.workspace('Current month rota', this_month.isoformat(), next_month.isoformat())
    w = h.shift(w, start=f'{this_month.isoformat()}T08:00:00+02:00', end=f'{this_month.isoformat()}T12:00:00+02:00')['workspace']
    h.publish(w)

    def dialog_span(dialog):
        parse = lambda label: datetime.strptime(dialog.get_by_label(label, exact=True).input_value(), '%a %d %b %Y').date().isoformat()
        return parse('First day'), parse('Last day')

    expected_next = (next_month.isoformat(), (after_next - timedelta(days=1)).isoformat())
    expected_future = (future_month.isoformat(), (after_future - timedelta(days=1)).isoformat())

    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'home')
        page.get_by_role('button', name='New rota', exact=True).first.click()
        dialog = page.get_by_role('dialog', name='New rota', exact=True)
        assert dialog_span(dialog) == expected_next
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        expect(dialog).to_have_count(0)

        show(page, f'schedule/week/{day.isoformat()}?edit=none')
        page.get_by_role('button', name='New rota', exact=True).click()
        dialog = page.get_by_role('dialog', name='New rota', exact=True)
        assert dialog_span(dialog) == expected_next
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        expect(dialog).to_have_count(0)

        show(page, f'schedule/month/{future_month.isoformat()}?edit=none')
        page.get_by_role('button', name='New rota', exact=True).click()
        dialog = page.get_by_role('dialog', name='New rota', exact=True)
        assert dialog_span(dialog) == expected_future
    finally:
        context.close()


def test_new_rota_keeps_a_filled_or_programmatic_name_across_date_changes(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'home')
        page.get_by_role('button', name='New rota', exact=True).first.click()
        dialog = page.get_by_role('dialog', name='New rota', exact=True)
        name = dialog.get_by_label('Rota name', exact=True)
        first = dialog.get_by_label('First day', exact=True)
        last = dialog.get_by_label('Last day', exact=True)
        expect(name).to_have_value(FIRST_WEEK_NAME)

        # An untouched suggested name continues to track date changes.
        with page.expect_response(lambda r: '/api/schedule/overlaps?' in r.url and 'starts_on=2027-02-01' in r.url and 'ends_on=2027-03-01' in r.url):
            first.fill('2027-02-01')
            last.fill('2027-02-28')
        expect(name).to_have_value('Rota 1–28 Feb 2027')

        # A competing draft's notice proves the form has applied the response before we check a preserved value.
        h.workspace('March draft', '2027-03-01', '2027-04-01')
        h.workspace('May draft', '2027-05-01', '2027-06-01')

        # Filling a custom name before changing dates keeps it.
        name.fill('Custom coverage rota')
        with page.expect_response(lambda r: '/api/schedule/overlaps?' in r.url and 'starts_on=2027-03-01' in r.url and 'ends_on=2027-04-01' in r.url):
            first.fill('2027-03-01')
            last.fill('2027-03-31')
        expect(dialog).to_contain_text('Also being planned for these days: March draft')
        expect(name).to_have_value('Custom coverage rota')

        # Clearing the field hands it back to the suggested name on the next date change.
        name.fill('')
        with page.expect_response(lambda r: '/api/schedule/overlaps?' in r.url and 'starts_on=2027-04-01' in r.url and 'ends_on=2027-05-01' in r.url):
            first.fill('2027-04-01')
            last.fill('2027-04-30')
        expect(name).to_have_value('Rota 1–30 Apr 2027')

        # Programmatic input (autofill/paste/extension without trusted typing) is also kept across date changes.
        name.evaluate("""el => {
            el.value = 'Autofilled spring rota';
            el.dispatchEvent(new Event('input', {bubbles: true}));
        }""")
        with page.expect_response(lambda r: '/api/schedule/overlaps?' in r.url and 'starts_on=2027-05-01' in r.url and 'ends_on=2027-06-01' in r.url):
            first.fill('2027-05-01')
            last.fill('2027-05-31')
        expect(dialog).to_contain_text('Also being planned for these days: May draft')
        expect(name).to_have_value('Autofilled spring rota')
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        page.get_by_role('button', name='Discard changes', exact=True).click()
        expect(dialog).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('entry', ['typed', 'programmatic'])
def test_new_rota_keeps_a_name_entered_before_overlap_returns(browser, live_server, h, entry):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        with pending_first_week(page, 'home') as (dialog, name):
            if entry == 'typed':
                name.fill('Early coverage rota')
            else:
                name.evaluate("""el => {
                    el.value = 'Early coverage rota';
                    el.dispatchEvent(new Event('change', {bubbles: true}));
                }""")
            h.workspace('Competing draft')
        expect(dialog).to_contain_text('Also being planned for these days: Competing draft')
        expect(name).to_have_value('Early coverage rota')
    finally:
        context.close()
