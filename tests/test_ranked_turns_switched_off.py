"""A stored ranked fair turns rule after the writes switch goes off again (issue 3851, rollback).

The rule and every earlier result stay readable and unchanged. Nothing that would carry the strict order is written:
no Apply, no draft edit, no completed run. Turning the switch on again continues from the same records."""
from packages.contracts import schemas
from .test_generation_superseded_apply import _superseded_apply_sqlite_pool, cp_sat_engine, h  # noqa: F401
from .test_ranked_apply_flow import proposed_run


def stored_rule(h):  # noqa: F811
    [row] = [p for p in h.get('coordinator', '/api/catalogues')['policies']
             if p['definition']['rule'].get('aim') == schemas.RANKED_TURNS]
    return row


def test_a_stored_rule_is_kept_read_only_and_resumes_when_switched_on(cp_sat_engine, monkeypatch):  # noqa: F811
    h = cp_sat_engine
    w, detail, places, base = proposed_run(h, monkeypatch)
    before, saved = stored_rule(h), h.snapshot(w)
    revision = h.detail(w)['workspace']['revision']
    every = {**base, 'addition_indexes': sorted(place['index'] for place in places.values())}
    monkeypatch.setattr(schemas, 'CANDIDATE_TIER_WRITES', False)
    assert stored_rule(h) == before and before['status'] == 'active'
    report = h.get('coordinator', '/api/jobs/' + detail['id'])['job']['result']['validation']['ranked_turns']
    assert report == detail['result']['validation']['ranked_turns']
    refused = h.command('coordinator', 'generation.apply', every, revision=revision, status=409)
    assert refused['error']['code'] == 'RANKED_TURNS_READ_ONLY'
    # Why drafts are blocked, and the way out.
    assert 'drafts cannot be scheduled or changed while one is active' in refused['error']['message']
    assert 'retire it in Rules, then use Refresh draft baseline' in refused['error']['message']
    queued = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'}, revision=revision)['job']
    h.process_jobs()
    ended = h.get('coordinator', '/api/jobs/' + queued['id'])['job']
    assert ended['status'] == 'failed' and ended['error_code'] == 'RANKED_TURNS_READ_ONLY', ended
    assert h.snapshot(w) == saved and stored_rule(h) == before
    monkeypatch.setattr(schemas, 'CANDIDATE_TIER_WRITES', True)
    fresh = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'},
                      revision=h.detail(w)['workspace']['revision'])['job']
    h.process_jobs()
    again = h.get('coordinator', '/api/jobs/' + fresh['id'])['job']
    assert again['status'] == 'succeeded' and again['result']['validation']['ranked_turns']['decision'] == 'proven'


def test_a_stored_rule_can_be_retired_while_switched_off_and_never_restored(cp_sat_engine, monkeypatch):  # noqa: F811
    """Retiring is the way out for a department whose drafts the active rule blocks. The retired record and its history
    stay readable; bringing the rule back is a write of the strict order, so it is refused until the switch is on."""
    h = cp_sat_engine
    w, *_ = proposed_run(h, monkeypatch)
    rule = stored_rule(h)
    monkeypatch.setattr(schemas, 'CANDIDATE_TIER_WRITES', False)
    retired = h.command('approver', 'policy.retire', {'reason': 'Leave ranked fair turns'}, rule['id'], rule['revision'])
    assert retired['record']['status'] == 'retired' and retired['record']['definition'] == rule['definition']
    # An open draft plans with the rules it was opened with until its rules are brought up to date, also in the app.
    draft = h.refresh_draft_baseline(h.detail(w)['workspace'])
    run = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'},
                    revision=draft['revision'])['job']
    h.process_jobs()
    ended = h.get('coordinator', '/api/jobs/' + run['id'])['job']
    assert ended['status'] == 'succeeded' and 'ranked_turns' not in ended['result']['validation'], ended.get('error_code')
    applied = h.command('coordinator', 'generation.apply', {
        'workspace_id': w['id'], 'job_id': run['id'], 'reason': 'Apply without the rule',
        'reviewed_identity': ended.get('proposal_identity')}, revision=h.detail(w)['workspace']['revision'])
    assert applied['workspace']['id'] == w['id']
    back = h.command('approver', 'policy.restore', {'reason': 'Bring it back'}, rule['id'],
                     retired['record']['revision'], status=409)
    assert back['error']['code'] == 'RANKED_TURNS_READ_ONLY'
    assert [p['status'] for p in h.get('coordinator', '/api/policies?status=retired')['policies']
            if p['id'] == rule['id']] in ([], ['retired'])


def test_a_new_record_is_refused_even_when_it_arrives_already_retired(cp_sat_engine, monkeypatch):  # noqa: F811
    """Only a stored rule may keep the format when it is retired. A new row has no earlier definition either, so
    "nothing changed" once let an inserted retired rule through the guard."""
    from uuid import uuid4

    import pytest
    from sqlalchemy import inspect

    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.errors import Problem
    h = cp_sat_engine
    proposed_run(h, monkeypatch)
    rule = stored_rule(h)
    monkeypatch.setattr(schemas, 'CANDIDATE_TIER_WRITES', False)

    def insert(db, definition):
        row = db.get(m.Policy, rule['id'])
        db.add(m.Policy(**{c.key: getattr(row, c.key) for c in inspect(m.Policy).column_attrs}
                        | {'id': str(uuid4()), 'status': 'retired', 'definition': definition}))
        db.flush()
    with pytest.raises(Problem) as refused, transaction(h.app.state.engine) as db:
        insert(db, rule['definition'])
    assert refused.value.code == 'RANKED_TURNS_READ_ONLY'
    with transaction(h.app.state.engine) as db:  # control: an ordinary retired rule is still an ordinary insert
        insert(db, {**rule['definition'], 'rule': {'kind': 'balance_goal', 'metric': 'duties', 'aim': 'equal_share'}})


def test_the_rules_table_still_opens_beside_a_stored_rule_and_reads_it_exactly(h, monkeypatch):  # noqa: F811
    """The table shows an older rule as a line. A line of Fair share is never mandatory by strength, so carrying the
    strict order's severity over as one refused the whole page."""
    from packages.domain.rule_catalogue_migration import lines_of
    from packages.domain.rule_lines import expand
    from .test_browser_rule_catalogue import flag
    from .test_ranked_apply_flow import ranked
    monkeypatch.setattr(schemas, 'CANDIDATE_TIER_WRITES', True)
    h.policy(ranked(h, h.seed['people'][:2]))
    monkeypatch.setattr(schemas, 'CANDIDATE_TIER_WRITES', False)
    rule = stored_rule(h)
    flag(h, legacy=False)
    page = h.client('coordinator').get('/api/rules/catalogue')
    assert page.status_code == 200, page.text
    entry_id, lines = lines_of(rule)
    assert entry_id == 'fair_share'
    [copy] = expand({**rule, 'definition': {**rule['definition'], 'rule': {
        'kind': 'catalogue', 'id': entry_id, 'catalogue_version': 2, 'on': True, 'settings': {}, 'lines': lines}}})
    assert (copy['definition']['severity'], copy['definition']['strength']) == ('mandatory', 'medium')
    assert {k: v for k, v in copy['definition']['rule'].items() if v is not None} == {
        k: v for k, v in rule['definition']['rule'].items() if v is not None}
