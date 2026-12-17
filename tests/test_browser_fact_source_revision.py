"""Browser regression tests for scheduling-fact revision mismatch warning and role access in openRuleSource."""
import re

import pytest
from playwright.sync_api import expect

from packages.contracts.schemas import FIX_ACTION_LABELS
from .governance_support import identity
from .test_browser import browser, live_server, navigate, sign_in, fix_list_reply  # noqa: F401
from .test_scheduling_facts_api import workload, decide

pytestmark = pytest.mark.browser
FACT_REASON = 'Synthetic approved personal workload limit revision 2'


def _approved_fact(h, person):
    """Create and approve a personal workload scheduling fact so live DB holds revision 2 (status=active)."""
    proposed = h.command('coordinator', 'person.workload.propose',
                         workload(h, 3, person_id=person, reason=FACT_REASON))['fact']
    approved = decide(h, proposed, 'activate')['fact']
    assert approved['revision'] == 2 and approved['status'] == 'active'
    return approved


def _fact_cause(cid, fact, *, person_id, revision, sentence):
    rule_line = {
        'rule_id': fact['id'],
        'line_id': None,
        'line': None,
        'slot': 'max',
        'name': 'Personal workload',
        'source_kind': 'fact',
        'policy_revision': revision,
        'person_id': person_id,
    }
    return {
        'id': cid,
        'level': 'must',
        'checks': 1,
        'sentence': sentence,
        'meta': 'Personal workload',
        'who': [],
        'person_ids': [person_id] if person_id else [],
        'shift_ids': [],
        'safety': False,
        'new': False,
        'evidence': [],
        'action': {'kind': 'open_line', 'scope': {'person_ids': [person_id] if person_id else [], 'shift_ids': []}},
        'rule_lines': [rule_line],
        'score_gain': None,
        'finding_keys': [],
        'evidence_hash': cid,
        'acknowledgeable': True,
        'acknowledgement': None,
    }


def _fix_payload(workspace, causes):
    return {
        'workspace_id': workspace['id'],
        'revision': workspace['revision'],
        'fingerprint': 'fact-rev-check',
        'causes': causes,
        'review_items': [],
        'summary': {
            'must': len(causes),
            'could': 0,
            'places_filled': 1,
            'places_total': 1,
            'places_open': 0,
            'checks_must': len(causes),
            'checks_could': 0,
            'fairness_checks': 0,
            'acknowledged': 0,
            'submit_blocked': True,
        },
    }


def test_permitted_role_warns_on_stale_fact_revision_and_handles_current_and_unavailable(browser, live_server, h):
    person = h.seed['people'][1]
    fact = _approved_fact(h, person)
    w = h.shift(h.workspace('Fact revision rota'))['workspace']
    causes = [
        _fact_cause('c-p1-stale', fact, person_id=person, revision=1, sentence='Path 1 stale fact link'),
        _fact_cause('c-p1-current', fact, person_id=person, revision=2, sentence='Path 1 current fact link'),
        _fact_cause('c-p2-stale', fact, person_id=None, revision=1, sentence='Path 2 stale fact link'),
        _fact_cause('c-p2-current', fact, person_id=None, revision=2, sentence='Path 2 current fact link'),
    ]
    fix = _fix_payload(w, causes)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.route(f"**/api/workspaces/{w['id']}/fix-list*", lambda route: fix_list_reply(route, fix))
        navigate(page, f"schedule/issues?draft={w['id']}")
        open_label = FIX_ACTION_LABELS['open_line']

        # Unavailable backend (500): shows clear error notice on both paths without claiming current or navigating.
        fail_500 = lambda route: route.fulfill(  # noqa: E731
            status=500,
            json={'error': {'code': 'SERVER_ERROR', 'message': 'The service had a problem. Try again in a moment.'}},
        )
        page.route(f'**/api/people/{person}/scheduling-facts*', fail_500)
        page.route(f"**/api/scheduling-facts/{fact['id']}*", fail_500)
        page.locator('#main .fix-list > li[data-cause=c-p1-stale]').get_by_role('button', name=open_label, exact=True).click()
        unavailable_toasts = page.locator('#toast-tray .toast').filter(has_text='Couldn’t load this scheduling fact.')
        expect(unavailable_toasts).to_have_count(1)
        expect(page.locator('.dock-panel.rule-sheet')).to_have_count(0)
        assert f'people?open={person}' not in page.url

        page.locator('#main .fix-list > li[data-cause=c-p2-stale]').get_by_role('button', name=open_label, exact=True).click()
        expect(unavailable_toasts).to_have_count(2)
        expect(page.locator('.dock-panel.rule-sheet')).to_have_count(0)
        assert f'people?open={person}' not in page.url
        page.unroute(f'**/api/people/{person}/scheduling-facts*', fail_500)
        page.unroute(f"**/api/scheduling-facts/{fact['id']}*", fail_500)

        # Path 1 (person-specific): stale revision 1 link -> live revision 2 shows warning panel without auto-navigating.
        fact_requests = []
        page.on('request', lambda req: fact_requests.append(req.url) if '/scheduling-facts' in req.url else None)
        page.locator('#main .fix-list > li[data-cause=c-p1-stale]').get_by_role('button', name=open_label, exact=True).click()
        panel = page.locator('.dock-panel.rule-sheet')
        expect(panel).to_be_visible()
        warning = panel.locator('.notice.warning[role="status"]')
        expect(warning).to_contain_text('This finding came from revision 1, while revision 2 is now active.')
        expect(panel).to_contain_text(FACT_REASON)
        expect(panel).to_contain_text('Status: active')
        assert panel.locator('[style]').count() == 0 or all(
            not el.get_attribute('style') or '--panel-w' in el.get_attribute('style')
            for el in panel.locator('[style]').all()
        )
        assert f'people?open={person}' not in page.url
        assert any(f'/api/people/{person}/scheduling-facts' in u for u in fact_requests)
        assert not any(f"/api/scheduling-facts/{fact['id']}" in u for u in fact_requests)

        # Explicit action navigates to the person's facts tab only when clicked.
        panel.get_by_role('button', name='Open revision 2', exact=True).click()
        expect(page).to_have_url(re.compile(rf'#people\?.*open={re.escape(person)}.*tab=facts.*fact={re.escape(fact["id"])}'))
        expect(page.locator('.person-panel')).to_be_visible()

        # Path 2 (direct lookup): stale revision 1 link -> live revision 2 shows warning panel without auto-navigating.
        navigate(page, f"schedule/issues?draft={w['id']}")
        fact_requests.clear()
        page.locator('#main .fix-list > li[data-cause=c-p2-stale]').get_by_role('button', name=open_label, exact=True).click()
        expect(panel).to_be_visible()
        expect(panel.locator('.notice.warning[role="status"]')).to_contain_text(
            'This finding came from revision 1, while revision 2 is now active.'
        )
        expect(panel).to_contain_text(FACT_REASON)
        assert any(f"/api/scheduling-facts/{fact['id']}" in u for u in fact_requests)
        assert f'people?open={person}' not in page.url
        panel.get_by_role('button', name='Open revision 2', exact=True).click()
        expect(page).to_have_url(re.compile(rf'#people\?.*open={re.escape(person)}.*tab=facts.*fact={re.escape(fact["id"])}'))

        # Path 1 current revision (rev 2 -> rev 2): opens directly with no mismatch warning.
        navigate(page, f"schedule/issues?draft={w['id']}")
        page.locator('#main .fix-list > li[data-cause=c-p1-current]').get_by_role('button', name=open_label, exact=True).click()
        expect(page).to_have_url(re.compile(rf'#people\?.*open={re.escape(person)}.*tab=facts.*fact={re.escape(fact["id"])}'))
        expect(page.locator('.dock-panel.rule-sheet')).to_have_count(0)

        # Path 2 current revision (rev 2 -> rev 2): opens directly with no mismatch warning.
        navigate(page, f"schedule/issues?draft={w['id']}")
        page.locator('#main .fix-list > li[data-cause=c-p2-current]').get_by_role('button', name=open_label, exact=True).click()
        expect(page).to_have_url(re.compile(rf'#people\?.*open={re.escape(person)}.*tab=facts.*fact={re.escape(fact["id"])}'))
        expect(page.locator('.dock-panel.rule-sheet')).to_have_count(0)
    finally:
        context.close()


def test_denied_role_preserves_access_control_on_both_fact_paths(browser, live_server, h):
    own_person = h.seed['people'][0]
    colleague = h.seed['people'][1]
    fact = _approved_fact(h, colleague)
    w = h.shift(h.workspace('Denied fact revision rota'))['workspace']
    causes = [
        _fact_cause('c-p1-denied', fact, person_id=colleague, revision=1, sentence='Path 1 denied fact link'),
        _fact_cause('c-p2-denied', fact, person_id=None, revision=1, sentence='Path 2 denied fact link'),
    ]
    fix = _fix_payload(w, causes)

    # Create a real user with coordinator + staff (linked to own_person), load Fix list, then revoke coordinator
    # so the live backend enforces 403 on Path 1 and 404 on Path 2 for colleague's scheduling fact.
    user_id = identity(h, 'revoked-coord', ['coordinator', 'staff'], person=own_person)
    bindings = h.get('admin', '/api/access')['bindings']
    coord_binding = next(b for b in bindings if b['identity_id'] == user_id and b['role'] == 'coordinator')

    context, page = sign_in(browser, live_server, 'revoked-coord')
    try:
        # Hold live pulse/stream updates while testing the stale pre-revocation Fix list against live backend 403/404.
        page.route('**/api/stream*', lambda route: None)
        page.route('**/api/pulse*', lambda route: None)
        page.route(f"**/api/workspaces/{w['id']}/fix-list*", lambda route: fix_list_reply(route, fix))
        navigate(page, f"schedule/issues?draft={w['id']}")
        expect(page.locator('#main .fix-list > li[data-cause=c-p1-denied]')).to_be_visible()

        # Revoke coordinator role in live DB; the signed-in account now holds only staff (linked to own_person).
        h.command('admin', 'role.revoke', {'reason': 'Access ended'}, coord_binding['id'], coord_binding['revision'])

        seen_urls = []
        seen_statuses = []
        page.on('response', lambda res: (
            seen_urls.append(res.url),
            seen_statuses.append((res.url, res.status)),
        ) if '/scheduling-facts' in res.url else None)

        open_label = FIX_ACTION_LABELS['open_line']

        # Path 1: live backend returns 403 -> safe refusal toast, no Path 2 fallback, no leak, no navigation.
        page.locator('#main .fix-list > li[data-cause=c-p1-denied]').get_by_role('button', name=open_label, exact=True).click()
        expect(page.locator('#toast-tray .toast').filter(has_text='Not available for your role.')).to_be_visible()
        expect(page.locator('.dock-panel.rule-sheet')).to_have_count(0)
        assert any(f'/api/people/{colleague}/scheduling-facts' in u and s == 403 for u, s in seen_statuses), seen_statuses
        assert not any(f"/api/scheduling-facts/{fact['id']}" in u for u in seen_urls), seen_urls
        assert FACT_REASON not in page.locator('body').inner_text()
        assert f'people?open={colleague}' not in page.url

        # Path 2: live backend returns 404 (anti-enumeration) -> safe warning, no leak, no navigation.
        seen_statuses.clear()
        page.locator('#main .fix-list > li[data-cause=c-p2-denied]').get_by_role('button', name=open_label, exact=True).click()
        expect(page.locator('#toast-tray .toast').filter(has_text='This scheduling fact is no longer available.')).to_be_visible()
        expect(page.locator('.dock-panel.rule-sheet')).to_have_count(0)
        assert any(f"/api/scheduling-facts/{fact['id']}" in u and s == 404 for u, s in seen_statuses), seen_statuses
        assert FACT_REASON not in page.locator('body').inner_text()
        assert f'people?open={colleague}' not in page.url
    finally:
        context.close()

    # Also verify a standard denied role (credentialer) directly from sign-in: backend rejects both endpoints
    # and navigating to People with ?open=<colleague>&tab=facts never exposes the Quotas tab or fact content.
    cred_ctx, cred_page = sign_in(browser, live_server, 'credentialer')
    try:
        statuses = cred_page.evaluate("""async ({ person, factId }) => {
          const r1 = await fetch(`/api/people/${encodeURIComponent(person)}/scheduling-facts`);
          const r2 = await fetch(`/api/scheduling-facts/${encodeURIComponent(factId)}`);
          return { personFacts: r1.status, directFact: r2.status };
        }""", {'person': colleague, 'factId': fact['id']})
        assert statuses == {'personFacts': 403, 'directFact': 404}
        navigate(cred_page, f"people?open={colleague}&tab=facts&fact={fact['id']}")
        expect(cred_page.locator('.person-panel')).to_be_visible()
        expect(cred_page.locator('.person-panel [role="tab"]', has_text='Quotas')).to_have_count(0)
        assert FACT_REASON not in cred_page.locator('body').inner_text()
    finally:
        cred_ctx.close()
