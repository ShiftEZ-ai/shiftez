"""The trainee keeps a supervisor when somebody drops out, on the real server: marked absent, somebody named, sent, approved, read (#5095)."""
from datetime import timedelta

import pytest
from playwright.sync_api import expect

from .governance_support import identity
from .test_browser import browser, live_server, sign_in  # noqa: F401
from .test_browser_published_changes import DESKTOP, PHONE, local_today
from .test_browser_schedule import show
from .test_published_replace_hands_over import colleague, told

pytestmark = pytest.mark.browser


@pytest.mark.parametrize('size', ['desktop', 'phone'])
def test_the_trainee_of_an_absent_supervisor_gets_the_one_chosen_and_both_read_it(browser, live_server, h, size):  # noqa: F811
    absent, stays = h.seed['people'][:2]  # both may supervise
    chosen = colleague(h, 'Fictional Colleague')
    trainee = h.configure('people', {'display_name': 'Fictional Trainee'})['record']['id']
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    h.command('credentialer', 'eligibility.create', {'person_id': trainee, 'service_id': h.seed['services'][0], 'starts_on': '2020-01-01'})
    identity(h, 'trainee_login', ['staff'], trainee)
    identity(h, 'chosen_login', ['staff'], chosen)
    typ = h.configure('assignment_types', {'name': 'Duty with a trainee', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 1}], 'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 1, 'require_pairing': True}}})['record']['id']
    today = local_today()
    day = today + timedelta(days=2)
    start, end = (f'{day.isoformat()}T{hour}:00:00+02:00' for hour in (13, 16))
    w = h.workspace('Duty with a trainee', today.isoformat(), (today + timedelta(days=14)).isoformat())
    w = h.shift(w, start=start, end=end, typ=typ, people=[{'person_id': p, 'start': start, 'end': end, **more} for p, more in (
        (absent, {}), (stays, {}), (chosen, {}), (trainee, {'participation': 'trainee', 'supervisor_person_id': absent}))])['workspace']
    publication = h.publish(w)['publication_id']
    viewport, phone = (PHONE, True) if size == 'phone' else (DESKTOP, False)

    def fits(page):
        assert page.evaluate('() => document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1')

    context, page = sign_in(browser, live_server, 'coordinator', viewport, phone_notice=phone)
    try:
        show(page, f'schedule/week/{day.isoformat()}')
        panel = page.locator('.dock-panel')

        def choose(item):
            page.locator(f'#schedule-view [data-person~="{absent}"]:visible').first.click()
            name = 'Staff 01(test)' if item.startswith('Mark') else 'Fictional Trainee'
            panel.get_by_role('button', name=f'Change {name} on this session').click()
            page.get_by_role('menuitem', name=item).click()
            who = panel.get_by_label('Who supervises Fictional Trainee', exact=True)
            expect(who).to_be_visible()
            who.select_option(chosen)
            # Every name stays on offer after a choice.
            assert set(who.locator('option').evaluate_all('rows => rows.map(o => o.value).filter(Boolean)')) == {stays, chosen}
            # Nothing is saved yet: who supervises the trainee is asked in the same step.
            assert not h.get('coordinator', f'/api/publications/{publication}/pending-changes')['changes']
        if not phone:
            # Chosen, and the panel closed: only the button makes the change, so nothing is unsaved.
            for item in ('Mark absent · Sick', 'Change supervisor…'):
                choose(item)
                page.keyboard.press('Escape')
                expect(panel).to_have_count(0)
                expect(page.locator('.unsaved-bar')).to_have_count(0)
        choose('Mark absent · Sick')
        fits(page)
        panel.get_by_role('button', name='Mark absent', exact=True).click()
        expect(page.locator('.toast').filter(has_text='Staff 01(test) marked absent')).to_be_visible()
        if not phone:
            page.locator('.pc-chip').click()
            changes = page.locator('.dock-panel.pc-panel')
            expect(changes.locator('.pc-changes li')).to_have_count(1)
            expect(page.locator('.unsaved-bar')).to_have_count(0)
        row = page.locator('.dock-panel .pc-state' if phone else '.dock-panel .pc-changes li')
        expect(row).to_have_count(1)
        expect(row).to_contain_text('Staff 01(test) · absent')
        expect(row).to_contain_text('Fictional Trainee: supervised by Fictional Colleague')
        expect(row).not_to_contain_text('must fix')
        fits(page)
        if phone:  # the change list, with Send, is on the computer
            made = h.get('coordinator', f'/api/publications/{publication}/pending-changes')
            h.command('coordinator', 'publication.changes.submit', {'reason': 'Send the change for review'},
                      target=publication, revision=made['workspace']['revision'])
        else:
            changes.get_by_role('button', name='Send 1 change for approval').click()
            expect(page.locator('.pc-chip')).to_contain_text('waiting')
    finally:
        context.close()

    [change] = h.get('coordinator', f'/api/publications/{publication}/pending-changes')['changes']
    assert (change['kind'], change['status']) == ('absence', 'submitted')
    approved = h.lifecycle(h.detail(change['workspace_id'])['workspace'], 'approve', 'approver')['workspace']
    after = h.lifecycle(approved, 'publish')['publication_id']
    [duty] = h.get('coordinator', '/api/publications/' + after)['snapshot']['shifts']
    assert {p['person_id']: p['supervisor_person_id'] for p in duty['participants']} == {stays: None, chosen: None, trainee: chosen}
    told(h, after, 'trainee_login')
    for login, words in (('trainee_login', 'new supervisor'), ('chosen_login', 'you supervise 1 trainee')):
        context, page = sign_in(browser, live_server, login, viewport, route='inbox', phone_notice=phone)
        try:
            expect(page.locator('.inbox-panel .note-item').filter(has_text=words)).to_have_count(1)
            fits(page)
        finally:
            context.close()
