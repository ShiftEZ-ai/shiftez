"""Issue 3851: a real ranked run, persisted with its pools under the writes switch, applied through the commands.

A ranked line (first tier, then second) on two open duties: one asks for two people, the other for one. The worker's
run on its own engine proposes the first tier's person on both duties and the second tier's person as the fallback on
the duty that asks for two. Each selection below is taken by the tier and duty the run's report gives a place, never by its
position in the proposal: the proposal lists places by duty and person id, both random per run, so the same index
names a different place in another run.

Each single place is the first Apply of its own run: a first-tier place applies alone, since no choice the selection
leaves could give a better order; the fallback alone is refused, since the first tier could take that place instead,
and the receipt says so (the selection's turn order, avoidable) with no write. The whole run applies with every
proposed place saved. A partial Apply replays its receipt for the same operation key with no second write, and a
competing editor's other selection of the same run is refused.
"""
from uuid import uuid4

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas
from packages.contracts.schemas import RANKED_TURNS
from packages.domain.ranked_turns import requires_ranked_solver
from tests.test_stored_check_after_apply import assert_check_current
from .test_generation_superseded_apply import _superseded_apply_sqlite_pool, cp_sat_engine, h  # noqa: F401
from .test_manual_supervision_staffing import propose
from .unit_seed import fast_shift, fast_workspace

FIRST_DAY, SECOND_DAY = '2026-10-04', '2026-10-05'


def ranked(h, people):
    return {'kind': 'balance_goal', 'metric': 'duties', 'service_ids': [h.seed['services'][0]], 'aim': RANKED_TURNS,
            'turn_period': 'rota', 'history_length': 0,
            'tiers': [{'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [person]}]}
                      for person in people]}


def placements(h, w):
    """Saved people on each duty, keyed by its local day."""
    return {shift['start'][:10]: sorted(p['person_id'] for p in shift['participants'] if p.get('person_id'))
            for shift in h.snapshot(w)['shifts']}


def catalogue_line(h, people):
    """The same ranked goal as one line of the department's Fair share rule, proposed and approved through the app."""
    goal = {key: value for key, value in ranked(h, people).items() if key != 'kind'}
    return propose(h, 'fair_share', [{'numbers': {'apply': {'value': None, 'level': 'medium'}},
                                      'settings': {'balance_goal': goal}}])


def proposed_run(h, monkeypatch, *, in_catalogue=False):
    """A fresh persisted ranked run, its proven report and its places by role: the fallback, the first tier's place on
    the fallback's duty and the first tier's place on the other duty, each {'index', 'day', 'person'}."""
    monkeypatch.setattr(schemas, 'CANDIDATE_TIER_WRITES', True)
    first, second = h.seed['people'][:2]
    if in_catalogue:
        catalogue_line(h, [first, second])
    else:
        h.policy(ranked(h, [first, second]))
    # The third place is asked for: a ranked line never adds a place that no requirement needs.
    pair = h.configure('assignment_types', {'name': 'Synthetic duty for two', 'starts_on': '2020-01-01',
                                            'definition': {'requirements': [{'minimum': 2, 'maximum': 2}]}})['record']['id']
    w = fast_shift(h, fast_workspace(h, 'Synthetic ranked run'), people=[], typ=pair)['workspace']
    w = fast_shift(h, w, start=SECOND_DAY + 'T08:00:00+02:00', end=SECOND_DAY + 'T12:00:00+02:00', people=[])['workspace']
    days = {shift['id']: shift['start'][:10] for shift in h.snapshot(w)['shifts']}
    assert sorted(days.values()) == [FIRST_DAY, SECOND_DAY] and placements(h, w) == {FIRST_DAY: [], SECOND_DAY: []}
    job = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'},
                    revision=h.detail(w)['workspace']['revision'])['job']
    h.process_jobs()  # the worker on the run's own engine
    detail = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert detail['status'] == 'succeeded', (detail['status'], detail.get('error_code'))
    report = detail['result']['validation']['ranked_turns']
    assert (report['decision'], report['reason']) == ('proven', 'OPTIMAL') and report['pools'], report
    # Eligibility: one row per tier member, the first tier with both turns, the second with the one left.
    assert {row['person_id']: (row['tier'], row['turns']) for row in report['rows']} == {first: (1, 2), second: (2, 1)}
    tiers = {(days[link['shift_id']], row['person_id']): (link['tier'], link['reason'])
             for row in report['rows'] for link in row['links']}
    proposed = {}
    for index, row in enumerate(detail['result']['additions']):
        key = (days[row['shift_id']], row['participant']['person_id'])
        proposed[key] = (index, *tiers[key])
    # What was proposed, whatever order the proposal lists it in: the first tier on both duties, the second tier's
    # person as the fallback on one.
    fallback_day = next((day for day, person in proposed if person == second), None)
    other_day = {FIRST_DAY: SECOND_DAY, SECOND_DAY: FIRST_DAY}.get(fallback_day)
    assert {key: value[1:] for key, value in proposed.items()} == {
        (FIRST_DAY, first): (1, None), (SECOND_DAY, first): (1, None), (fallback_day, second): (2, 'fallback')}, proposed
    places = {role: {'index': proposed[day, person][0], 'day': day, 'person': person}
              for role, day, person in (('fallback', fallback_day, second), ('first tier, same duty', fallback_day, first),
                                        ('first tier, other duty', other_day, first))}
    base = {'workspace_id': w['id'], 'job_id': job['id'], 'reason': 'Apply the reviewed run',
            'reviewed_identity': detail['proposal_identity'], 'removal_indexes': []}
    return w, detail, places, base


@pytest.mark.parametrize('place', ['first tier, same duty', 'first tier, other duty', 'fallback'])
def test_each_place_alone_is_the_first_apply_of_its_run(cp_sat_engine, monkeypatch, place):
    h = cp_sat_engine
    w, detail, places, base = proposed_run(h, monkeypatch)
    first, second = h.seed['people'][:2]
    index, day, person = (places[place][key] for key in ('index', 'day', 'person'))
    revision, before = h.detail(w)['workspace']['revision'], h.snapshot(w)
    out = h.command('coordinator', 'generation.apply', {**base, 'addition_indexes': [index]}, revision=revision)
    receipt = out['reconciliation']
    if place != 'fallback':
        assert (receipt['status'], receipt['addition_indexes']) == ('applied', [index]), receipt
        assert (receipt['ranked_turns']['decision'], receipt['ranked_turns']['reason']) == ('proven', 'OPTIMAL')
        assert 'rejected_turns' not in receipt
        assert placements(h, w) == {FIRST_DAY: [], SECOND_DAY: [], day: [person]}
        assert h.get('coordinator', '/api/jobs/' + detail['id'])['job']['status'] == 'applied'
        return
    # The fallback alone: the first tier could take that very place, so the selection's order is not proved.
    assert (receipt['status'], receipt['addition_indexes'], receipt['removal_indexes']) == ('unresolved', [], [])
    assert [(c['bundle_id'], c['addition_indexes'], c['person_ids'], c['code'], c['findings'])
            for c in receipt['conflicting_placements']] == [
        ('addition:%d' % index, [index], [second], 'RECONCILIATION_UNRESOLVED', [])]
    rejected = receipt['rejected_turns']
    assert (rejected['decision'], rejected['reason']) == ('avoidable', 'OPTIMAL'), rejected
    assert {row['person_id']: (row['tier'], row['turns']) for row in rejected['rows']} == {first: (1, 0), second: (2, 1)}
    assert 'ranked_turns' not in receipt
    # Nothing written: the draft, its revision and the run are as they were.
    assert h.detail(w)['workspace']['revision'] == revision and h.snapshot(w) == before
    job_path = '/api/jobs/' + detail['id']
    after = h.get('coordinator', job_path)['job']
    assert after['status'] == 'succeeded' and after['proposal_identity'] == detail['proposal_identity']
    # The named rejected order is the detail receipt's only: never in history, status or another role's read.
    assert after['reconciliation']['rejected_turns'] == rejected
    assert h.client('staff').get(job_path).status_code == 403
    history = h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs']
    summary = next(row for row in history if row['id'] == detail['id'])['result']['reconciliation']
    assert summary['status'] == 'unresolved' and 'rejected_turns' not in summary
    assert 'reconciliation' not in h.get('coordinator', job_path + '/status')['job']['result']


@pytest.mark.parametrize('in_catalogue', [False, True], ids=['own rule', 'Fair share line'])
def test_a_real_ranked_run_applies_in_full_with_every_place_saved(cp_sat_engine, monkeypatch, in_catalogue):
    """Issue 4290: a line of the Fair share rule is only a goal once expanded; it is run, applied, checked and
    submitted like a ranked rule of its own."""
    h = cp_sat_engine
    w, detail, places, base = proposed_run(h, monkeypatch, in_catalogue=in_catalogue)
    assert requires_ranked_solver(h.snapshot(w))  # whatever scheduler is configured, this rota needs the proving one
    first, second = h.seed['people'][:2]
    every = sorted(place['index'] for place in places.values())
    out = h.command('coordinator', 'generation.apply', {**base, 'addition_indexes': every},
                    revision=h.detail(w)['workspace']['revision'])
    receipt = out['reconciliation']
    assert (receipt['status'], receipt['addition_indexes'], receipt['conflicting_placements']) == ('applied', every, [])
    assert (receipt['ranked_turns']['decision'], receipt['ranked_turns']['reason']) == ('proven', 'OPTIMAL')
    assert_check_current(h, out['workspace'], selection_proof='ranked_turns')
    fallback_day = places['fallback']['day']
    assert placements(h, w) == {FIRST_DAY: [first], SECOND_DAY: [first], fallback_day: sorted([first, second])}
    assert h.get('coordinator', '/api/jobs/' + detail['id'])['job']['status'] == 'applied'
    checked = h.lifecycle(h.detail(w)['workspace'], 'validate')['workspace']
    with transaction(h.app.state.engine) as db:  # a general read leaves the named turns out
        turns = db.get(m.Workspace, w['id']).validation['ranked_turns']
    assert (turns['decision'], turns['reason']) == ('proven', 'OPTIMAL')
    assert {row['person_id']: (row['tier'], row['turns']) for row in turns['rows']} == {first: (1, 2), second: (2, 1)}
    assert h.lifecycle(h.detail(checked)['workspace'], 'submit')['workspace']['status'] == 'submitted'


def test_a_real_ranked_run_applies_in_part_replays_and_refuses_a_competing_selection(cp_sat_engine, monkeypatch):
    h = cp_sat_engine
    w, detail, places, base = proposed_run(h, monkeypatch)
    first = h.seed['people'][0]
    # The first tier's place on the duty the fallback shares: proved over what the selection leaves.
    index, other, day = places['first tier, same duty']['index'], places['fallback']['index'], places['fallback']['day']
    revision = h.detail(w)['workspace']['revision']
    # A strict result is never applied without the identity reviewed.
    unreviewed = {key: value for key, value in base.items() if key != 'reviewed_identity'}
    refused = h.command('coordinator', 'generation.apply', {**unreviewed, 'addition_indexes': [index]}, revision=revision,
                        status=409)
    assert refused['error']['code'] == 'PROPOSAL_REVIEW_REQUIRED'
    key = str(uuid4())
    applied = h.command('coordinator', 'generation.apply', {**base, 'addition_indexes': [index]}, revision=revision, key=key)
    assert (applied['reconciliation']['status'], applied['reconciliation']['addition_indexes']) == ('applied', [index])
    after = h.snapshot(w)
    assert placements(h, w) == {FIRST_DAY: [], SECOND_DAY: [], day: [first]}
    # The same command again: its receipt, with no second write.
    replay = h.command('coordinator', 'generation.apply', {**base, 'addition_indexes': [index]}, revision=revision, key=key)
    assert replay['reconciliation'] == applied['reconciliation'] and h.snapshot(w) == after
    assert h.committed('coordinator', key)['reconciliation']['status'] == 'applied'
    # A competing editor's other selection of the same reviewed run writes nothing.
    current = h.detail(w)['workspace']['revision']
    h.command('coordinator', 'generation.apply', {**base, 'addition_indexes': [other]}, revision=current, status=409)
    assert h.snapshot(w) == after
    assert h.committed('coordinator', str(uuid4())) is None  # no receipt confirms a command that never committed
    assert h.get('coordinator', '/api/jobs/' + detail['id'])['job']['status'] == 'applied'
