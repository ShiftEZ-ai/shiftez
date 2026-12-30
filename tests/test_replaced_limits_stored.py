"""What an earlier build stored while a rule for one clinic took a general period limit away from everybody (#4930): an open
draft says the breach when it is checked again, without new rules; a published rota stays as it was issued, and its live pages say it."""
from contextlib import contextmanager

import pytest

from packages.domain import conditions, quotas
from tests.test_blank_strength_stored import breaches, finished_run, numbered, refused_at_apply, rota, stored
from tests.test_generation_superseded_apply import (_superseded_apply_pg_pool, _superseded_apply_sqlite_pool,  # noqa: F401
                                                    cp_sat_engine, h as sqlite, pg)  # noqa: F401
from tests.test_rule_catalogue_in_force import add_policy

RULE = 'Synthetic hours a month'


@pytest.fixture(params=['sqlite', pytest.param('pg', marks=pytest.mark.postgres)])
def h(request):
    return request.getfixturevalue(request.param)


@contextmanager
def earlier_build(patch):
    """v0.1.5: its engine numbers, and its reading, in which a rule for a clinic answered for the whole person."""
    with numbered(patch, 'manual-core-80', 'cp-sat-80', 'bounded-greedy-58') as past:
        past.setattr(quotas, 'replaced_people', lambda data, scope: scope, raising=False)
        past.setattr(conditions, '_beside', lambda *_: None)
        original_lines_count_together = conditions._lines_count_together

        def legacy_lines_count_together(copies, *args, **kwargs):
            result = original_lines_count_together(copies, *args, **kwargs)
            return [{**copy, '_legacy_replacement_read': True}
                    if copy['definition']['rule'].get('kind') == 'block_quota'
                    and copy['definition']['rule'].get('comparison') == 'maximum' else copy
                    for copy in result]

        past.setattr(conditions, '_lines_count_together', legacy_lines_count_together)
        original_evaluate_quotas = quotas.evaluate_quotas

        def legacy_evaluate_quotas(data, *args, **kwargs):
            policies = [policy for policy in data.get('policies', ())
                        if not policy.get('_legacy_replacement_read')]
            if len(policies) != len(data.get('policies', ())):
                data = {**data, 'policies': policies}
            return original_evaluate_quotas(data, *args, **kwargs)

        past.setattr(quotas, 'evaluate_quotas', legacy_evaluate_quotas)
        yield


def limits(h):  # noqa: F811
    """Everyone at most 8 h a month; the second clinic has 40 h instead. Nobody here works at the second clinic."""
    month = {'kind': 'block_quota', 'comparison': 'maximum', 'metric': 'scheduled_hours', 'starts_on': '2026-10-01',
             'ends_on': '2027-01-01', 'window_alignment': 'calendar_month'}
    approver = h.seed['identities']['approver']
    general = add_policy(h, {**month, 'amount': 8}, name=RULE, approved_by=approver)
    other = add_policy(h, {**month, 'amount': 40}, name='Synthetic hours at the second clinic', approved_by=approver,
                       definition={'scope': {'service_ids': [h.seed['services'][1]]}, 'overrides': [general['id']]})
    return general, other


def test_an_open_draft_says_the_breach_without_new_rules(h, monkeypatch):  # noqa: F811
    general, _ = limits(h)
    with earlier_build(monkeypatch):
        draft = rota(h, [h.seed['people'][0]])  # 12 h, all at the first clinic
        assert h.lifecycle(draft, 'validate')['validation']['valid']
        draft = h.detail(draft)['workspace']
    rules = h.get('coordinator', f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    assert not rules['changes']  # nothing in the department has changed: there is nothing to refresh
    assert h.detail(draft)['workspace']['validation_current'] is False
    fresh = h.lifecycle(draft, 'validate')['validation']
    assert not fresh['valid'] and breaches(fresh['findings'], general) == {'QUOTA_ABOVE_MAXIMUM'}


def test_a_rota_sent_for_approval_is_checked_again_first(h, monkeypatch):  # noqa: F811
    general, _ = limits(h)
    with earlier_build(monkeypatch):
        draft = h.lifecycle(rota(h, [h.seed['people'][0]]), 'submit')['workspace']
    assert h.lifecycle(draft, 'approve', 'approver', status=409)['error']['code'] == 'STALE_INPUTS'
    draft = h.lifecycle(h.detail(draft)['workspace'], 'reopen')['workspace']
    refused = h.lifecycle(draft, 'submit', status=422)['error']
    assert refused['code'] == 'VALIDATION_FAILED' and breaches(refused['details']['findings'], general) == {'QUOTA_ABOVE_MAXIMUM'}


def test_a_published_rota_stays_as_issued_and_its_live_pages_say_the_breach(h, monkeypatch):  # noqa: F811
    general, other = limits(h)
    person = h.seed['people'][0]
    with earlier_build(monkeypatch):
        draft = rota(h, [person])
        for step, role in (('submit', 'coordinator'), ('approve', 'approver'), ('publish', 'coordinator')):
            draft = h.lifecycle(draft, step, role)['workspace']
    [publication] = h.get('coordinator', '/api/publications')['publications']
    issued = h.get('coordinator', f"/api/publications/{publication['id']}")
    assert issued['original_validation']['valid'] and len(issued['snapshot']['shifts']) == 3
    for page in ('summary', 'fix-list'):
        shown = h.get('coordinator', f"/api/workspaces/{draft['id']}/{page}")
        shown = shown.get('fix_list', shown)
        assert shown['summary']['must'] == 1 and shown['summary']['since']['new'] == 1  # this one, and nothing else
        [cause] = [row for row in shown['causes'] if row['level'] == 'must']
        assert cause['person_ids'] == [person] and general['name'] in cause['meta']
    report = h.get('coordinator', f"/api/workspaces/{draft['id']}/quotas?format=json&person_id={person}")
    assert {(row['policy_id'], row['actual'], row['amount'], row['status']) for row in report['rows']} == {
        (general['id'], 12, 8, 'above_maximum'), (other['id'], 0, 40, 'met')}
    assert h.detail(draft)['workspace']['status'] == 'published' and stored(h, draft)[1]['valid']  # the stored answer stays
    again = h.get('coordinator', f"/api/publications/{publication['id']}")
    assert (again['snapshot'], again['original_validation']) == (issued['snapshot'], issued['original_validation'])


def test_a_finished_result_of_the_earlier_build_is_never_applied(h, monkeypatch, cp_sat_engine):  # noqa: F811
    limits(h)
    with earlier_build(monkeypatch):
        draft = rota(h, [])
        job = finished_run(h, draft)
    refused_at_apply(h, draft, job)
