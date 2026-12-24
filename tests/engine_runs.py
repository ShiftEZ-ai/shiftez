"""Runs of either engine for tests that judge what it chose.

A run that time cut short adds too few people, or none, so "nobody was given the forbidden duty" would hold for an engine
that ignores the rule. Such a test names how the run has to end.
"""
from copy import deepcopy

from packages.domain.cp_sat import generate as cp_sat_generate
from packages.domain.generation import generate as greedy_generate

# How each engine says that it has finished: every required place filled, or one the rules leave open.
COMPLETE = {'greedy': 'candidate_feasible', 'cp_sat': 'candidate_feasible'}
LEFT_OPEN = {'greedy': 'candidate_with_gaps', 'cp_sat': 'requirements_conflict'}
# Greedy has seconds only, and needs under 0.1 of them: a stalled machine does not reach 60. CP-SAT counts its work.
BUDGET = {'greedy': 60, 'cp_sat': 2}


def finished_run(generate, data, additions=None, ends=COMPLETE, case='', **options):
    """The result of a run that ended as named, with this many additions (None: the caller looks at them)."""
    engine = {greedy_generate: 'greedy', cp_sat_generate: 'cp_sat'}[generate]
    result = generate(deepcopy(data), BUDGET[engine], deterministic=True, **options)
    # CP-SAT calls a rota without open required places feasible even if time ended the search for more.
    assert result.get('search_stop', {}).get('reason') != 'time_limit', f'{engine}: {case}'
    count = len(result['additions'])
    assert (result['status'], count) == (ends[engine], count if additions is None else additions), f'{engine}: {case}'
    return result
