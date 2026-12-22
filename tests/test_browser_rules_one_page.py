"""There is one Rules page, for every department: with the old display switch on, off or never set, every rule in force is on
it. A rule the catalogue has no row for keeps its details, history, approval and retire, and moves into the catalogue only
through Simplify rules."""
import re
import uuid
from datetime import date

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.schemas import DisplaySettingsInput

from .test_browser import browser, live_server, navigate, open_config, outside_rule, sign_in  # noqa: F401
from .test_rule_catalogue_in_force import add_policy
from .test_rule_templates import activate, propose

pytestmark = pytest.mark.browser


def switch(h, value):
    """The department's stored value of the old switch: True, False, or None for a department that never stored one."""
    with transaction(h.app.state.engine, write=True) as db:
        department = db.scalar(select(m.Department).where(m.Department.id == h.seed['department_id']))
        kept = {k: v for k, v in (department.display_settings or {}).items() if k != 'rule_catalogue'}
        department.display_settings = kept if value is None else {**kept, 'rule_catalogue': value}


def line(numbers):
    return {'id': str(uuid.uuid4()), 'numbers': numbers}


def every_kind_of_rule(h):
    """One of each rule that can be in force without a row: an older kind, copies of one, one rota's own, a rule of the older
    catalogue whose name changed, and an advisory cover target; beside a catalogue rule that has a row."""
    person = h.seed['people'][0]
    add_policy(h, {'kind': 'min_rest', 'hours': 11}, name='Old rest rule')
    for n in range(12):
        add_policy(h, {'kind': 'max_duties', 'maximum': 5}, name=f'Copy {n:02} of a duty limit')
    rota = h.workspace('Rota with its own rule')
    add_policy(h, {'kind': 'max_consecutive_days', 'maximum': 6}, name='Own rule of one rota', definition={'workspace_id': rota['id']})
    add_policy(h, {'kind': 'catalogue', 'id': 'kind_per_session', 'lines': [line({'min': {'value': 1}})]}, name='Older catalogue rule')
    add_policy(h, {'kind': 'max_hours', 'hours': 40, 'window': 'week'}, name='Preferred hours', definition={'severity': 'advisory', 'scope': {'person_id': person}})
    add_policy(h, {'kind': 'minimum_cover', 'minimum': 1}, name='Starts later', starts_on=date(2027, 6, 1))
    add_policy(h, {'kind': 'catalogue', 'id': 'days_in_a_row', 'lines': [line({'max': {'value': 7}})]}, name='Days in a row')


def in_force(h):
    with transaction(h.app.state.engine) as db:
        return {p.id: p.name for p in db.scalars(select(m.Policy).where(m.Policy.department_id == h.seed['department_id'],
                                                                        m.Policy.status == 'active', m.Policy.active.is_(True)))}


def shown(page):
    """The ids of the rules named in the group outside the catalogue."""
    return set(' '.join(page.locator('.rt-out-one').evaluate_all('(all) => all.map(x => x.dataset.keptRule)')).split())


@pytest.mark.parametrize('stored', [True, False, None], ids=['switch on', 'switch off', 'never set'])
@pytest.mark.parametrize('role', ['coordinator', 'approver', 'auditor'])
def test_every_rule_in_force_is_on_the_page(browser, live_server, h, stored, role):
    every_kind_of_rule(h)
    switch(h, stored)
    expected = in_force(h)
    assert len(expected) >= 18
    context, page = sign_in(browser, live_server, role)
    try:
        navigate(page, 'rules')
        # A rule with a row is there under its catalogue name, whatever name it was stored with.
        rows = set(page.locator('.rt-item[data-rule]').evaluate_all('(all) => all.map(x => x.dataset.rule)'))
        with_row = {e['rule']['id'] for e in h.get(role, '/api/rules/catalogue')['entries'] if e['id'] in rows and (e.get('rule') or {}).get('id') in expected}
        outside_rule(page, 'Old rest rule')  # opens every kind and every name
        assert with_row | shown(page) == set(expected), {expected[i] for i in set(expected) - with_row - shown(page)}
        assert not with_row & shown(page)
        # Counted with the rest: nothing on this page says there are fewer rules than there are.
        expect(page.get_by_role('button', name=re.compile(r'^All rules \d+$'))).to_have_text(re.compile(rf'\b{len(expected)}$'))
        for name in ('Old rest rule', 'Own rule of one rota', 'Starts later', 'Preferred hours'):
            expect(outside_rule(page, name)).to_have_count(1)
        expect(outside_rule(page, 'Own rule of one rota')).to_contain_text('One rota only')
        expect(outside_rule(page, 'Starts later')).to_contain_text('Starts 1 Jun 2027')
        expect(outside_rule(page, 'Preferred hours')).to_contain_text('Advisory')
        # Twelve copies say it once.
        expect(outside_rule(page, 'Copy 03 of a duty limit')).to_contain_text('Copy 11 of a duty limit')
        # No filter hides them in silence.
        page.get_by_role('searchbox', name='Search rules').fill('Copy 07')
        expect(page.locator('.rt-out-one')).to_have_count(1)
    finally:
        context.close()


def test_a_rule_without_a_row_keeps_its_details_history_approval_and_retire(browser, live_server, h):
    switch(h, False)
    rest = activate(h, propose(h, {'kind': 'min_rest', 'hours': 11}, name='Old rest rule'))
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'rules')
        group = page.get_by_role('region', name=re.compile('Also in force')).or_(page.locator('.rt-out'))
        expect(group.first).to_contain_text('Minimum rest')
        expect(group.first.get_by_role('img', name=re.compile('safety', re.I)).first).to_be_visible()  # locked, in words
        outside_rule(page, 'Old rest rule').get_by_role('button', name='Old rest rule', exact=True).click()
        sheet = page.locator('.dock-panel.rule-sheet')
        expect(sheet.get_by_role('tab')).to_have_text(['Details', 'History', 'Source'])
        sheet.get_by_role('button', name='Change…', exact=True).click()
        form = page.get_by_role('dialog')
        form.get_by_label(re.compile('^Hours')).first.fill('12')
        form.get_by_role('button', name=re.compile('^Propose')).click()
        waits = outside_rule(page, 'Old rest rule').get_by_role('button', name=re.compile('^Waiting for approval'))
        expect(waits).to_be_visible()
        expect(page.get_by_role('button', name='Waiting for approval 1', exact=True)).to_be_visible()
        # The rule in force still says what it says until someone else approves the change.
        expect(outside_rule(page, 'Old rest rule')).to_contain_text('11 hours')
    finally:
        context.close()
    context, page = sign_in(browser, live_server, 'approver')
    try:
        navigate(page, 'rules')
        outside_rule(page, 'Old rest rule').get_by_role('button', name=re.compile('^Waiting for approval')).click()
        review = page.get_by_role('dialog')
        review.get_by_role('button', name=re.compile('^Activate')).first.click()
        confirm = page.get_by_role('dialog').last
        if confirm.get_by_role('textbox').count():
            confirm.get_by_role('textbox').first.fill('Independent review')
            confirm.get_by_role('button', name=re.compile('^(Activate|Confirm)')).last.click()
        expect(outside_rule(page, 'Old rest rule')).to_contain_text('12 hours')
    finally:
        context.close()
    now = h.get('coordinator', '/api/catalogues')['policies']
    assert not any(p['id'] == rest['id'] and p['status'] == 'active' for p in now)


def test_the_switch_is_gone_and_an_older_client_that_sends_it_changes_nothing(browser, live_server, h):
    switch(h, False)
    activate(h, propose(h, {'kind': 'min_rest', 'hours': 11}, name='Old rest rule'))
    context, page = sign_in(browser, live_server, 'admin')
    try:
        for value in (True, False):
            department = h.get('admin', '/api/me')['department']
            h.command('admin', 'department.display', {'rule_catalogue': value, 'reason': 'An older client'}, department['id'], department['revision'])
            page.reload()
            navigate(page, 'rules')
            expect(outside_rule(page, 'Old rest rule')).to_have_count(1)
            assert page.locator('.rt').count() == 1
        open_config(page, 'department')
        expect(page.get_by_text('Show the Rules page as the rule catalogue')).to_have_count(0)
    finally:
        context.close()
    assert 'rule_catalogue' in DisplaySettingsInput.model_fields  # still accepted, stored and restored
