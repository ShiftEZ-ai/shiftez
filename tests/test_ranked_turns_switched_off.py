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
