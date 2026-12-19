"""Issue 3851: a real ranked run, persisted with its pools under the writes switch, applied through the commands.

A ranked line (first tier, then second) on two open duties: the worker's run is reviewed by its identity, a partial
Apply of one addition writes, the same command (same operation key) replays its receipt without a second write, and
another selection of the same run (a competing editor) is refused. The applied command's receipt is the only thing
that confirms it after a lost reply; another key's receipt is not this command's.
"""
from uuid import uuid4

from packages.contracts import schemas
from packages.contracts.schemas import RANKED_TURNS
from .test_generation_superseded_apply import _superseded_apply_sqlite_pool, cp_sat_engine, h  # noqa: F401
from .unit_seed import fast_shift, fast_workspace


def ranked(h, people):
    return {'kind': 'balance_goal', 'metric': 'duties', 'service_ids': [h.seed['services'][0]], 'aim': RANKED_TURNS,
            'turn_period': 'rota', 'history_length': 0,
            'tiers': [{'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [person]}]}
                      for person in people]}


def test_a_real_ranked_run_applies_in_part_replays_and_refuses_a_competing_selection(cp_sat_engine, monkeypatch):
    h = cp_sat_engine
    monkeypatch.setattr(schemas, 'CANDIDATE_TIER_WRITES', True)
    h.policy(ranked(h, h.seed['people'][:2]))
    w = fast_shift(h, fast_workspace(h, 'Synthetic ranked run'), people=[])['workspace']
    w = fast_shift(h, w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'},
                    revision=h.detail(w)['workspace']['revision'])['job']
    h.process_jobs()  # the worker on the run's own engine
    detail = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert detail['status'] == 'succeeded', (detail['status'], detail.get('error_code'))
    report = detail['result']['validation']['ranked_turns']
    assert report['pools'] and report['decision'] == 'proven', report
    assert detail['proposal_identity'] and len(detail['result']['additions']) >= 2
    # The part applied is a first-tier place: a selection of only a fallback place is rightly not proved, since the
    # first tier could take that place instead (the order is proved over what the selection leaves).
    additions = [row['participant']['person_id'] for row in detail['result']['additions']]
    first = additions.index(h.seed['people'][0])
    other = next(i for i in range(len(additions)) if i != first)
    revision = h.detail(w)['workspace']['revision']
    base = {'workspace_id': w['id'], 'job_id': job['id'], 'reason': 'Apply the reviewed run',
            'reviewed_identity': detail['proposal_identity'], 'removal_indexes': []}
    # A strict result is never applied without the identity reviewed.
    unreviewed = {key: value for key, value in base.items() if key != 'reviewed_identity'}
    refused = h.command('coordinator', 'generation.apply', {**unreviewed, 'addition_indexes': [first]}, revision=revision,
                        status=409)
    assert refused['error']['code'] == 'PROPOSAL_REVIEW_REQUIRED'
    key = str(uuid4())
    applied = h.command('coordinator', 'generation.apply', {**base, 'addition_indexes': [first]}, revision=revision, key=key)
    assert applied['reconciliation']['status'] == 'applied', (additions, first, applied['reconciliation'])
    assert applied['reconciliation']['addition_indexes'] == [first]
    after = h.snapshot(w)
    # The same command again: its receipt, with no second write.
    replay = h.command('coordinator', 'generation.apply', {**base, 'addition_indexes': [first]}, revision=revision, key=key)
    assert replay['reconciliation'] == applied['reconciliation'] and h.snapshot(w) == after
    assert h.committed('coordinator', key)['reconciliation']['status'] == 'applied'
    # A competing editor's other selection of the same reviewed run writes nothing.
    current = h.detail(w)['workspace']['revision']
    h.command('coordinator', 'generation.apply', {**base, 'addition_indexes': [other]}, revision=current, status=409)
    assert h.snapshot(w) == after
    assert h.committed('coordinator', str(uuid4())) is None  # no receipt confirms a command that never committed
    assert h.get('coordinator', '/api/jobs/' + job['id'])['job']['status'] == 'applied'
