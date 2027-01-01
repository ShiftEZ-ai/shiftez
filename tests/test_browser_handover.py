"""Replacing a team lead who also supervises a trainee, on a published duty, in a real browser: one press, read by the approver."""
import re
from datetime import timedelta

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in  # noqa: F401
from .test_browser_published_changes import DESKTOP, local_today
from .test_browser_schedule import show
from .test_governed_leadership import activate, line, proposal
from .test_published_replace_hands_over import colleague, duty_type

pytestmark = pytest.mark.browser


def test_the_coordinator_names_who_leads_and_who_supervises_and_the_approver_reads_it(browser, live_server, h):  # noqa: F811
    leaves = h.seed['people'][0]
    trainee = colleague(h, 'Fictional Trainee', supervises=False, trainee=True)
    anna, ben = colleague(h, 'Fictional Anna'), colleague(h, 'Fictional Ben')
    colleague(h, 'Fictional Newcomer', supervises=False)
    typ = duty_type(h, 2, minimum=4)
    activate(h, proposal(h, [line(typ, [leaves, anna, ben])]))
    day = local_today() + timedelta(days=1)
    start, end = (f'{day.isoformat()}T{hour}:00:00+02:00' for hour in (13, 16))
    at = {'start': start, 'end': end}
    w = h.workspace('Hand over rota', local_today().isoformat(), (day + timedelta(days=13)).isoformat())
    w = h.shift(w, **at, typ=typ, people=[
        {'person_id': leaves, 'team_lead': True, **at}, {'person_id': anna, **at}, {'person_id': ben, **at},
        {'person_id': trainee, 'participation': 'trainee', 'supervisor_person_id': leaves, **at}])['workspace']
    publication = h.publish(w)['publication_id']
    [duty] = h.get('coordinator', '/api/publications/' + publication)['snapshot']['shifts']
    name = next(x['display_name'] for x in h.get('admin', '/api/catalogues?include=people')['people'] if x['id'] == leaves)

    def pending():
        rows = h.get('coordinator', f'/api/publications/{publication}/pending-changes')['changes']
        return [row for row in rows if row['status'] != 'withdrawn']
    context, page = sign_in(browser, live_server, 'coordinator', DESKTOP)

    def choose():
        show(page, f'schedule/week/{day.isoformat()}')
        page.locator(f'#schedule-view .pchip[data-shift="{duty["id"]}"][data-person="{leaves}"]:visible').first.click()
        panel = page.locator('.dock-panel')
        panel.get_by_role('button', name=f'Change {name} on this session').click()
        page.get_by_role('menuitem', name='Replace…').click()
        card = panel.locator('.wk-cand').filter(has_text='Fictional Newcomer')
        press = card.get_by_role('button', name=re.compile('^Assign'))
        expect(card).to_be_visible()
        expect(press).to_have_count(0)
        card.get_by_label('Team lead', exact=True).select_option(anna)
        expect(press).to_have_count(0)
        card.get_by_label('Who supervises Fictional Trainee', exact=True).select_option(ben)
        return panel, press

    def assign():
        panel, press = choose()
        expect(press).to_be_disabled()
        panel.get_by_role('radio', name='Not absent').click()
        press.click()
        expect(panel.locator('.change-summary')).to_contain_text('No new absence will be recorded')
        expect(panel.get_by_text('Passes every check')).to_be_visible()
        expect(panel.locator('.change-summary')).to_contain_text('Team lead: Fictional Anna')
        expect(panel.locator('.change-summary')).to_contain_text('Fictional Trainee: supervised by Fictional Ben')
        expect(panel.locator('.pc-told')).to_have_text(
            f'Fictional Newcomer, {name}, Fictional Anna, Fictional Trainee and Fictional Ben are told once it is approved.')
    try:
        # Chosen, and the panel closed: only Assign makes the change, so nothing is unsaved.
        panel, _ = choose()
        page.keyboard.press('Escape')
        expect(panel).to_have_count(0)
        expect(page.locator('.unsaved-bar')).to_have_count(0)
        assert not pending()
        assign()
        # The change is in the list: going there asks nothing about unsaved work.
        page.locator('.pc-chip').click()
        rows = page.locator('.dock-panel.pc-panel .pc-changes li')
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text('No new absence will be recorded')
        expect(page.locator('.unsaved-bar')).to_have_count(0)
        rows.first.get_by_role('button', name=re.compile('^Undo this change')).click()
        expect(rows).to_have_count(0)
        assert not pending()
        assign()
        page.locator('.dock-panel').get_by_role('button', name='Send for approval').click()
        expect(page.get_by_text(re.compile('^Sent for approval'))).to_be_visible()
        [change] = pending()
        assert change['status'] == 'submitted'
        assert change['records_absence'] is False and 'absence_reason' not in change
        there, approver = sign_in(browser, live_server, 'approver', DESKTOP, route=f"schedule?approve={change['workspace_id']}")
        try:
            region = approver.get_by_role('dialog', name='Approve changes').get_by_role('region', name='What changes')
            expect(region).to_contain_text(f'{name} → Fictional Newcomer')
            expect(region).to_contain_text('No new absence will be recorded')
            expect(region).to_contain_text(f'Team lead: Fictional Anna, was {name}')
            expect(region).to_contain_text(f'Fictional Trainee: supervised by Fictional Ben, was {name}')
        finally:
            there.close()
    finally:
        context.close()
