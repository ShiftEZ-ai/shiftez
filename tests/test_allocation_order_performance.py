"""A mandatory allocation order stays bounded on a department-sized month: the validator groups requested places
once per whole check, and the greedy run's partial re-checks reuse the groups built for the run."""
import gc
import json
import time

import pytest

from packages.domain import fill_priority, generation
from packages.domain.validation import evaluate, finding_observations, prepare_assignment_trials
from tests.golden_checks import place
from tests.scheduler_departments import mandatory_allocation_order_department
from tests.test_generation_recheck import decisions


@pytest.fixture(scope="module")
def department_allocation_order(scale_harness):
    h = scale_harness()
    data, rule_id, info = mandatory_allocation_order_department(h)
    focus = set(data['focus_ids'])
    with pytest.MonkeyPatch.context() as monkeypatch:
        builds, matches = [], 0
        original_groups, original_matches = fill_priority.mandatory_order_groups, generation.allocation_policy_matches

        def counted_groups(*args):
            started = time.process_time()
            groups = original_groups(*args)
            builds.append(time.process_time() - started)
            return groups

        def counted_matches(*args):
            nonlocal matches
            matches += 1
            return original_matches(*args)

        # The validator imports the builder at call time; the greedy run's Recheck holds its own name.
        monkeypatch.setattr(fill_priority, 'mandatory_order_groups', counted_groups)
        monkeypatch.setattr(generation, 'mandatory_order_groups', counted_groups)
        monkeypatch.setattr(generation, 'allocation_policy_matches', counted_matches)

        # Group the active per-line rule copies every check reads, as the validator and the greedy run do.
        prepared = prepare_assignment_trials(data)
        groups = counted_groups(prepared, prepared['shifts'], focus)
        copies = sum(p['definition']['severity'] == 'mandatory'
                     for p in fill_priority.allocation_order_rules(prepared['policies']))
        group_matches, group_cpu = matches, builds[0]
        # The first week's earliest later-rank session in the morning clinic room, overfilled past its cover allowance.
        types = {s['id']: s['assignment_type_id'] for s in data['shifts']}
        candidates = [row for tiers in groups for row in tiers[-1]
                      if row.policy['id'] == rule_id and types[row.shift_id] == info['types']['am']]
        assert candidates, [[(len(rows), rows[0].policy['definition']['rule']['session_priority']) for rows in tiers]
                            for tiers in groups]
        later = candidates[0]
        breach = sorted(later.eligible)[:later.cover_allowance() + 1]
        place(data, later.shift_id, breach)

        del builds[:]
        gc.collect()
        started = time.process_time()
        whole = evaluate(data)
        whole_cpu = time.process_time() - started
        whole_builds = len(builds)

        del builds[:]
        started = time.process_time()
        recheck = generation.Recheck(data)
        recheck_cpu = time.process_time() - started
        recheck_builds = len(builds)

        del builds[:]
        shifts = {s['id']: s for s in recheck.prepared['shifts']}
        breached = shifts[later.shift_id]
        pid = breach[-1]
        participant = next(p for p in breached['participants'] if p['person_id'] == pid)
        trials, trial_cpu = [], 0.0
        # Remove and restore the overfilling member on every room session of that week: each trial reruns the order scan.
        week = {row.shift_id for tiers in groups for rows in tiers for row in rows
                if fill_priority.allocation_week(data, shifts[row.shift_id])
                == fill_priority.allocation_week(data, breached)
                and shifts[row.shift_id]['location_id'] == breached['location_id']}
        for sid in sorted(week):
            breached['participants'].remove(participant)
            started = time.process_time()
            without = recheck.trial([breached] + [shifts[sid]] * (sid != breached['id']), [pid])
            trial_cpu += time.process_time() - started
            breached['participants'].append(participant)
            trials.append(without)
        restored = recheck.trial([breached], [pid])
        trial_builds = len(builds)

        orders = [f for f in finding_observations(whole) if f['code'] == 'ALLOCATION_ORDER']
        measurement = {
            'people': len(data['people']), 'sessions': len(data['shifts']), 'mandatory_order_lines': copies,
            'order_groups': len(groups),
            'ordered_places': sum(len(rows) for tiers in groups for rows in tiers),
            'group_policy_matches': group_matches, 'group_cpu_seconds': group_cpu,
            'whole_check_cpu_seconds': whole_cpu, 'recheck_setup_cpu_seconds': recheck_cpu,
            'trials': len(trials) + 1, 'trial_cpu_seconds': trial_cpu,
            'builds': {'whole_check': whole_builds, 'recheck_setup': recheck_builds, 'trials': trial_builds},
        }
        print('mandatory allocation order department', measurement)
        return measurement, rule_id, later, orders, trials, restored, whole


def test_mandatory_allocation_order_at_department_scale(department_allocation_order, request):
    measurement, rule_id, later, orders, trials, restored, whole = department_allocation_order
    request.node.user_properties.append(('allocation_order_performance', json.dumps(measurement)))
    assert (measurement['people'], measurement['sessions']) == (150, 532)
    # Four weeks by two rooms, each with an earlier and a later place, under the one mandatory order.
    assert measurement['order_groups'] == 8, measurement
    assert [(f['shift_id'], f['rule_id']) for f in orders] == [(later.shift_id, rule_id)]
    assert decisions(restored) == decisions(whole)
    assert all(not [f for f in finding_observations(t) if f['code'] == 'ALLOCATION_ORDER'] for t in trials)
    # One build per whole check and per run; every partial re-check reuses the run's groups.
    assert measurement['builds'] == {'whole_check': 1, 'recheck_setup': 1, 'trials': 0}, measurement
    # Weekdays are clock conditions, so every session tests each line's people: linear in people, sessions and lines.
    assert measurement['mandatory_order_lines'] == 2, measurement
    assert 0 < measurement['group_policy_matches'] <= (
        measurement['people'] * measurement['sessions'] * measurement['mandatory_order_lines']), measurement
