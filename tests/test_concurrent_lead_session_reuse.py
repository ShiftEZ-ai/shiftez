"""Reused session checks equal fresh checks when supervised duties share a concurrent team lead line."""
import copy

import pytest

from packages.domain import leadership, validation
from tests.test_engine_workload_review import policy
from tests.test_governed_leadership import line
from tests.test_solver_supervision_cache import assignment, snapshot


def lead_snapshot(h):
    """Supervised duties plus an overlapping plain duty, all counted by one mandatory concurrent lead line."""
    data, first, adjacent, distant, independent, trainee, supervisor, leader = snapshot(h)
    shared = line(first['assignment_type_id'], [leader], minimum=1, maximum=1, continuity='continuous')
    shared['where']['conditions'][0]['values'].append(independent['assignment_type_id'])
    shared['settings']['team_lead_requirement']['count_scope'] = 'concurrent_duties'
    rule = policy(data, {'kind': 'catalogue', 'id': 'team_leads', 'lines': [shared]})
    rule['id'] = '00000000-0000-4000-8000-000000000095'
    data['policies'] = [*data['policies'], rule]
    # The group's first duty reports its shared count: keep it unchanged so its checks are the ones reused.
    anchor, changed = sorted((first, independent), key=lambda shift: shift['id'])
    return data, anchor, changed, (trainee, supervisor, leader)


def candidates(changed, people):
    """Every person in the lead seat, flagged or not, beside the duty's own supervised pair or alone."""
    kept = [p for p in changed['participants'] if p['participation'] in {'supervisor', 'trainee'}]
    rows = [[]]
    for person in people:
        for flagged in (True, False):
            seat = assignment(changed, person, id=f'lead-{person}-{flagged}', team_lead=flagged)
            rows.append([seat] if any(p['person_id'] == person for p in kept) else [*kept, seat])
            rows.append([seat])
    return rows


def observations(result):
    rows = result['findings'] if 'findings' in result else result['session_findings'] + result['person_findings']
    return list(validation.finding_observations({'findings': rows}))


def finding_keys(result):
    return sorted(repr(sorted(row.items())) for row in observations(result))


@pytest.mark.parametrize('mode', ['complete', 'swap_peers'])
def test_concurrent_lead_counts_never_reuse_a_stale_peer_session(h, mode):
    data, anchor, changed, people = lead_snapshot(h)
    original = copy.deepcopy(data)
    trials = []
    for participants in candidates(changed, people):
        duty = {**changed, 'participants': participants}
        trial = {**data, 'shifts': [duty if shift is changed else shift for shift in data['shifts']]}
        if mode == 'swap_peers':
            trial['_partial'] = {'shifts': {anchor['id'], changed['id']}, 'people': set(people),
                                 'include_resources': True, 'reuse_sessions': True}
        trials.append(trial)
    # Forward and back, so every candidate follows both a qualified and an unqualified lead.
    sequence = trials + trials[::-1]
    cache, outcomes = {}, set()
    for trial in sequence:
        fresh = validation.evaluate(trial, explain_findings=False)
        reused = validation.evaluate(trial, explain_findings=False, session_cache=cache)
        assert finding_keys(reused) == finding_keys(fresh)
        assert reused == fresh
        outcomes.add(tuple(sorted((f['start'], f['end'], repr(f['detail'])) for f in observations(fresh)
                                  if f['code'] == 'LEAD_GAP' and f['shift_id'] == anchor['id'])))
    # The reused duty reports the shared count, which changes with the changed duty's attendees.
    assert len(outcomes) > 1, outcomes
    assert cache[anchor['id']][0] is anchor
    assert data == original


def test_concurrent_peer_signature_names_only_duties_on_the_same_shared_line(h):
    data, anchor, changed, (trainee, _, leader) = lead_snapshot(h)
    leadership.prepare(data)
    before = leadership.concurrent_peer_participants(data, anchor)
    assert [sid for sid, _ in before] == [changed['id']]
    seat = assignment(changed, leader, team_lead=True)
    moved = {**data, 'shifts': [{**changed, 'participants': [seat]} if s is changed else s for s in data['shifts']]}
    leadership.prepare(moved)
    assert leadership.concurrent_peer_participants(moved, anchor) != before
    # A duty with no concurrent line reads no other duty's attendees.
    data['policies'] = [p for p in data['policies'] if p['id'] != '00000000-0000-4000-8000-000000000095']
    leadership.prepare(data)
    assert leadership.concurrent_peer_participants(data, anchor) == ()
