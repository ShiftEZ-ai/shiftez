"""A planner checking week three should see the same rolling limits as one planning all three weeks."""
from itertools import pairwise

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.serialization import job_read_metadata
from apps.api.services.jobs import application_toolchain_current
from apps.worker.main import generation_refusal
from packages.domain.solver_rules import COMPILER_VERSION
from tests.test_block_quotas import codes, quota
from tests.test_generation_population import create
from tests.test_generation_sequence import work
from tests.test_participation_segments import at

pytestmark = pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
WEEKS = ('2026-10-04', '2026-10-11', '2026-10-18', '2026-10-25')


def assign(h, draft, day):
    return h.shift(draft, at('08:00', day), at('12:00', day), people=[h.seed['people'][0]])['workspace']


def chain(h, days):
    quota(h, starts_on=WEEKS[0], ends_on=WEEKS[-1], window_alignment='rolling', window_days=days, amount=3)
    drafts = []
    for start, end in pairwise(WEEKS):
        previous = {'context_draft_id': drafts[-1]['id']} if drafts else {}
        draft = h.command('coordinator', 'workspace.create', {
            'name': 'Week of ' + start, 'starts_on': start, 'ends_on': end, **previous})['workspace']
        drafts.append(assign(h, draft, start))
    return drafts


def validate(h, draft):
    h.lifecycle(draft, 'validate')
    return h.detail(draft)['workspace']


def receipt(draft, *, whole=False):
    check = draft['validation']
    report = check['quota_report']
    # Windows ending on or before the 18th do not intersect the final week.
    rows = sorted((r['ends_on'], r['actual']) for r in report['rows'] if not whole or r['ends_on'] > WEEKS[2])
    return {'windows': rows, 'current': draft['validation_current'], 'complete': report['complete'],
            'valid': check['valid'], 'errors': codes(check)}


@pytest.mark.parametrize('days', [21, 7])
def test_last_week_matches_whole_period_after_each_ancestor_edit(request, backend, days):
    h = request.getfixturevalue(backend)
    first, second, third = chain(h, days)
    whole = h.workspace('All three weeks', WEEKS[0], WEEKS[-1])
    for day in WEEKS[:-1]:
        whole = assign(h, whole, day)

    third, whole = validate(h, third), validate(h, whole)
    actual = {'initial': {'chain': receipt(third), 'whole': receipt(whole, whole=True)}}
    for ancestor, day in ((first, '2026-10-06'), (second, '2026-10-13')):
        assign(h, ancestor, day)
        detail = h.detail(third)
        with transaction(h.app.state.engine) as db:
            saved = db.get(m.Workspace, third['id']).validation
        old = {'retained': saved['fingerprint'] == third['validation']['fingerprint'],
               'current': detail['workspace']['validation_current'],
               'fingerprint_changed': h.snapshot(third)['fingerprint'] != saved['fingerprint']}
        third = validate(h, detail['workspace'])
        whole = validate(h, assign(h, whole, day))
        actual[day] = {'old': old, 'chain': receipt(third), 'whole': receipt(whole, whole=True)}

    def expected(*counts):
        ends = [WEEKS[-1]] if days == 21 else [f'2026-10-{day}' for day in range(19, 26)]
        valid = max(counts) <= 3
        return {'windows': list(zip(ends, counts, strict=True)), 'current': True, 'complete': True,
                'valid': valid, 'errors': set() if valid else {'QUOTA_ABOVE_MAXIMUM'}}

    stale = {'retained': True, 'current': False, 'fingerprint_changed': True}
    fresh = {'retained': True, 'current': True, 'fingerprint_changed': False}
    before = expected(3) if days == 21 else expected(1, 1, 1, 1, 1, 1, 1)
    after_first = expected(4) if days == 21 else before
    after_second = expected(5) if days == 21 else expected(2, 2, 1, 1, 1, 1, 1)
    assert actual == {
        'initial': {'chain': before, 'whole': before},
        '2026-10-06': {'old': stale if days == 21 else fresh, 'chain': after_first, 'whole': after_first},
        '2026-10-13': {'old': stale, 'chain': after_second, 'whole': after_second},
    }, str(actual)


def test_worker_and_apply_reject_only_the_unproven_frozen_proposal(cp_sat_engine, backend):
    h = cp_sat_engine
    engine = h.app.state.engine
    _, _, third = chain(h, 21)
    third = h.shift(third, at('08:00', '2026-10-20'), at('12:00', '2026-10-20'), people=[])['workspace']
    job_id = create(h, third)['id']
    with transaction(engine) as db:
        queued = db.get(m.Job, job_id)
        assert queued.input_snapshot['_deferred_generation'] and 'input_manifest' not in queued.input_snapshot
        assert generation_refusal(db, queued) is None

    work(h)
    with transaction(engine, write=True) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and job.result['status'] == 'candidate_feasible'
        assert job.input_snapshot['input_manifest'] and job.input_snapshot['generation_manifest']
        assert application_toolchain_current(job) and generation_refusal(db, job) is None
        # Recreate a pre-manifest row, including the launch copy normally retained by the read projection.
        job.input_snapshot = {k: v for k, v in job.input_snapshot.items() if k not in ('input_manifest', 'generation_manifest')}
        job.result = {k: v for k, v in job.result.items() if k != 'generation_manifest'}
        job.read_metadata = job_read_metadata(job.input_snapshot, job.result)

    with transaction(engine) as db:
        legacy = db.get(m.Job, job_id)
        frozen = legacy.input_snapshot
        assert frozen['context_draft'] and frozen['quota_context'] and not frozen.get('_deferred_generation')
        assert frozen['compiler_version'] == legacy.result['algorithm_version'] == COMPILER_VERSION
        assert 'input_manifest' not in frozen
        assert all('generation_manifest' not in part for part in (frozen, legacy.result, legacy.read_metadata['result']))
        guards = {'worker': generation_refusal(db, legacy), 'apply_current': application_toolchain_current(legacy)}
        assert guards == {'worker': 'STALE_SCHEDULER', 'apply_current': False}
