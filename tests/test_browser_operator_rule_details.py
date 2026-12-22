"""Visible rule information, truthful lazy history and readable phone scope rows."""
import json

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from .governance_support import identity, retire_rule
from .test_browser import browser, live_server, sign_in, navigate, open_rule, outside_rule  # noqa: F401
from .test_rule_templates import propose, activate
from .rules_support import retired_rules

pytestmark = pytest.mark.browser


def test_rule_tabs_label_metadata_and_build_only_open_details(browser, live_server, h):
    activate(h, propose(h, {'kind': 'minimum_cover', 'minimum': 1}, name='Named cover',
                        listed_only=True, per_person=[{'person_id': h.seed['people'][0]}]))
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 390, 'height': 844})
    try:
        navigate(page, 'rules')
        expect(outside_rule(page, 'Named cover')).to_contain_text('At least 1 person per session')
        expect(page.locator('.rule-detail')).to_have_count(0)
        item = open_rule(page, 'Named cover')
        expect(item.locator('.rule-detail')).to_have_count(1)
        expect(item.locator('.rule-detail .rule-facts dt')).to_have_text(['Effective', 'Exception requests', 'Checked against'])
        expect(item.locator('.rl-sentence')).to_contain_text('Applies only to the people and programmes listed below.')
        expect(item.locator('.rule-detail summary')).to_have_count(0)
        tabs = item.get_by_role('tablist', name='Rule information')
        details = tabs.get_by_role('tab', name='Details', exact=True)
        source = tabs.get_by_role('tab', name='Source', exact=True)
        details.press('End')
        expect(source).to_be_focused()
        source.press('Enter')  # tabs activate manually: arrows and Home/End move focus, Enter opens
        expect(source).to_have_attribute('aria-selected', 'true')
        panel = item.locator('#' + source.get_attribute('aria-controls'))
        expect(panel).to_be_visible()
        assert panel.get_attribute('aria-labelledby') == source.get_attribute('id')
        expect(panel).to_contain_text('Policy owner')
        expect(panel).to_contain_text('Source or decision')
        source.press('Home')
        expect(details).to_be_focused()
        details.press('Enter')
        expect(item.locator('.rl-excs')).to_be_visible()
        assert page.evaluate('() => document.scrollingElement.scrollWidth <= innerWidth')
        source.click()
        page.keyboard.press('Escape')  # closing and reopening the sheet keeps the rule's tab
        expect(item).to_have_count(0)
        item = open_rule(page, 'Named cover')
        expect(item.locator('.rule-detail')).to_have_count(1)
        expect(source).to_have_attribute('aria-selected', 'true')
        page.keyboard.press('Escape')
        page.get_by_role('searchbox', name='Search rules').fill('Named cover')  # so does a re-render of the list
        item = open_rule(page, 'Named cover')
        source = item.get_by_role('tab', name='Source', exact=True)
        expect(source).to_have_attribute('aria-selected', 'true')
        expect(item.locator('#' + source.get_attribute('aria-controls'))).to_be_visible()
    finally:
        context.close()


def test_rule_history_shares_inflight_read_and_retries_failure(browser, live_server, h):
    activate(h, propose(h, {'kind': 'min_rest', 'hours': 11}, name='Rest requirement'))
    activate(h, propose(h, {'kind': 'max_hours', 'hours': 40, 'window': 'week'}, name='Hours requirement'))
    response = h.get('coordinator', '/api/policies?status=retired&effective=true')
    context, page = sign_in(browser, live_server, 'coordinator')
    held = []
    try:
        page.route('**/api/policies?status=retired&effective=true', lambda route: held.append(route))
        navigate(page, 'rules')
        for title in ('Rest requirement', 'Hours requirement'):
            if title == 'Hours requirement':
                page.keyboard.press('Escape')
                expect(page.locator('.dock-panel.rule-sheet')).to_have_count(0)
            sheet = open_rule(page, title)
            sheet.get_by_role('tab', name='History', exact=True).click()
            expect(sheet.get_by_text('Loading earlier versions…', exact=True)).to_be_visible()
        assert len(held) == 1  # the second rule shares the read already in flight
        held.pop().fulfill(status=503, content_type='application/json', body=json.dumps({'detail': 'History unavailable'}))
        expect(sheet.get_by_role('button', name='Retry loading history')).to_have_count(1)
        sheet.get_by_role('button', name='Retry loading history').click()
        expect(sheet.get_by_text('Loading earlier versions…', exact=True)).to_have_count(1)
        assert len(held) == 1
        held.pop().fulfill(status=200, content_type='application/json', body=json.dumps(response))
        expect(sheet.get_by_text('No earlier versions. This is the first version of this rule.', exact=True)).to_have_count(1)
        # The first rule's history, opened again (on its History tab), reads the successful page-owned cache.
        page.keyboard.press('Escape')
        expect(sheet).to_have_count(0)
        sheet = open_rule(page, 'Rest requirement')
        expect(sheet.get_by_role('tab', name='History', exact=True)).to_have_attribute('aria-selected', 'true')
        expect(sheet.get_by_text('No earlier versions. This is the first version of this rule.', exact=True)).to_have_count(1)
        assert not held
    finally:
        context.close()


def test_a_failed_history_read_says_so_and_can_retry_beside_the_rules_in_force(browser, live_server, h):
    activate(h, propose(h, {'kind': 'min_rest', 'hours': 11}, name='Current rest requirement'))
    context, page = sign_in(browser, live_server, 'coordinator')
    pattern, errors = '**/api/policies?status=retired&effective=true', []
    page.on('pageerror', lambda error: errors.append(str(error)))
    try:
        page.route(pattern, lambda route: route.fulfill(status=503, json={'detail': 'History unavailable'}), times=1)
        navigate(page, 'rules')
        with page.expect_response(pattern):
            history = retired_rules(page)
        expect(history).not_to_contain_text('No retired older rules')  # a failed read is never "none"
        expect(outside_rule(page, 'Current rest requirement')).to_have_count(1)
        history.get_by_role('button', name='Retry', exact=True).click()
        expect(history).to_contain_text('No retired older rules')
        assert not errors
    finally:
        context.close()


def test_rules_history_reads_every_retained_page(browser, live_server, h):
    """Retained history is paged (/api/policies has_more/offset): History lists the rules on every page, not the first."""
    for name in ('Retained rule one', 'Retained rule two'):
        rule = propose(h, {'kind': 'min_rest', 'hours': 11}, name=name)
        h.command('approver', 'policy.decline', {'reason': 'Synthetic retained history'}, rule['id'], rule['revision'])
    full = h.get('coordinator', '/api/policies?status=retired&effective=true')
    assert {'Retained rule one', 'Retained rule two'} <= {p['name'] for p in full['policies']} and not full['has_more']
    first = full['policies'][:1]
    page_one = {**full, 'policies': first, 'has_more': True, 'limit': 1,
                'effective': {k: v for k, v in (full.get('effective') or {}).items() if k == first[0]['id']}}
    context, page = sign_in(browser, live_server, 'coordinator')
    offsets = []
    try:
        page.route('**/api/policies?status=retired&effective=true', lambda route: route.fulfill(json=page_one))
        page.on('request', lambda r: offsets.append(r.url.split('offset=')[1]) if '/api/policies?status=retired' in r.url and 'offset=' in r.url else None)
        navigate(page, 'rules')
        history = retired_rules(page)
        for name in ('Retained rule one', 'Retained rule two'):  # page one holds one row, so one of them is on page two
            expect(history.get_by_role('button', name=name, exact=True)).to_have_count(1)
        assert offsets == ['1']
    finally:
        context.close()


@pytest.mark.parametrize('viewport', [{'width': 1440, 'height': 1000}, {'width': 390, 'height': 844}], ids=['desktop', 'phone'])
def test_retired_rules_are_read_only_when_asked_for(browser, live_server, h, viewport):
    with transaction(h.app.state.engine, write=True) as db:
        department = m.Department(organisation_id=h.seed['organisation_id'], name='Never authored synthetic department')
        db.add(department)
        db.flush()
        department_id = department.id
    for role in ('coordinator', 'approver'):
        identity(h, 'zero-' + role, [role], department=department_id)
    assert not h.get('zero-coordinator', '/api/catalogues')['policies']
    assert not h.get('zero-coordinator', '/api/policies?status=retired&limit=1')['policies']
    context, page = sign_in(browser, live_server, 'zero-coordinator', viewport)
    requests = []
    page.on('request', lambda request: requests.append(request.url) if request.url.endswith('/api/policies?status=retired&effective=true') else None)
    try:
        navigate(page, 'rules')
        expect(page.locator('.rt-out')).to_have_count(0)
        assert not requests

        proposal = h.command('zero-coordinator', 'policy.create', {'name': 'Fictional historical rest',
            'owner': 'Synthetic owner', 'source': 'Synthetic retired-only catalogue', 'starts_on': '2020-01-01',
            'definition': {'rule': {'kind': 'min_rest', 'hours': 11}}})['record']
        rule = h.command('zero-approver', 'policy.activate', {'reason': 'Independent synthetic review'},
                         proposal['id'], proposal['revision'])['record']
        retire_rule(h, rule, 'Synthetic retired-only catalogue', role='zero-approver', department=department_id)
        # 21e096a0d: retired versions left the operational catalogue; the paged history list holds them.
        assert not h.get('zero-coordinator', '/api/catalogues')['policies']
        history = h.get('zero-coordinator', '/api/policies?status=retired')['policies']
        assert [(p['id'], p['status']) for p in history] == [(rule['id'], 'retired')]
        page.reload()
        navigate(page, 'rules')
        expect(page.locator('.rt-out')).to_have_count(0)  # nothing in force
        assert not requests  # history is read when asked for
        expect(retired_rules(page)).to_contain_text(rule['name'])
        assert len(requests) == 1
    finally:
        context.close()
