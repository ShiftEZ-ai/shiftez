"""Issue 1605: work saved by an earlier compiler without the final staffing limit semantics is stale.

The limit and its handover/fixed-balance-target scoping change which choices CP-SAT may make, so
every compiler-bound result from an earlier compiler must be refused even on unchanged inputs, and
the current compiler must still be accepted.
"""
import pytest

from apps.api import models as m
from apps.api.auth import authenticate
from apps.api.db import transaction
from apps.api.services import jobs
from apps.api.services.jobs import application_recheckable
from packages.domain.input_manifest import digest, toolchain
from packages.domain.solver_rules import COMPILER_REVISIONS, COMPILER_VERSION
from packages.domain.versioning import is_revision_stamp
from tests import test_catalogue_proof_jobs_rc12 as proofs
from tests.test_approval_completeness import approval_receipt, assert_stale_compiler_receipt, backend  # noqa: F401
from tests.test_handover_overlap import assert_stale_job_refused

# Earlier compilers before the final session staffing limit follow-ups (cp-sat-62 pre-limit, cp-sat-63 #3801).
PRE_STAFFING_LIMIT = ('cp-sat-62', 'cp-sat-63')


def test_compiler_moves_past_every_version_without_the_limit():
    assert COMPILER_VERSION not in PRE_STAFFING_LIMIT
    assert is_revision_stamp(COMPILER_VERSION, 'cp-sat')
    assert {'cp-sat-169', 'cp-sat-164', 'cp-sat-171'} <= COMPILER_REVISIONS


def test_pre_staffing_limit_runs_and_checks_cannot_be_rechecked():
    current = toolchain(7)
    assert application_recheckable({'input_manifest': {'components': {'toolchain': digest(current)}},
                                    'quota_policy_limit': 7}, {})
    run = {'generation_engine': 'cp_sat', 'compiler_version': COMPILER_VERSION}
    assert application_recheckable(run, {'algorithm_version': COMPILER_VERSION})
    for previous in PRE_STAFFING_LIMIT:
        # Validation and rota-check manifests bind the compiler in their toolchain.
        manifest = digest({**current, 'compiler': previous})
        assert not application_recheckable({'input_manifest': {'components': {'toolchain': manifest}},
                                            'quota_policy_limit': 7}, {})
        assert not application_recheckable({**run, 'compiler_version': previous}, {'algorithm_version': previous})
        assert not application_recheckable({**run, 'compiler_version': previous}, {'algorithm_version': COMPILER_VERSION})
        assert not application_recheckable(run, {'algorithm_version': previous})


@pytest.mark.parametrize('previous', PRE_STAFFING_LIMIT)
def test_pre_staffing_limit_run_cannot_be_applied(h, previous):
    assert_stale_job_refused(h, previous)


@pytest.mark.parametrize('previous', PRE_STAFFING_LIMIT)
def test_pre_staffing_limit_rule_receipt_needs_a_fresh_review(approval_receipt, previous):  # noqa: F811
    assert_stale_compiler_receipt(approval_receipt, previous)


def test_pre_staffing_limit_rule_proof_is_stale(h):
    proofs.fixture(h)
    job = proofs.queue(h)
    client = h.client('coordinator')
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, client.cookies['rota_session'])
        snapshot = db.get(m.Job, job['id']).input_snapshot
        assert snapshot['toolchain']['compiler'] == COMPILER_VERSION
        assert not jobs.catalogue_proof_stale(db, actor, snapshot)
        for previous in PRE_STAFFING_LIMIT:
            old = {**snapshot, 'toolchain': {**snapshot['toolchain'], 'compiler': previous}}
            assert jobs.catalogue_proof_stale(db, actor, old), previous
