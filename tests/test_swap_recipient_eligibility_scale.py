"""Choosing a duty to swap checks 150 colleagues whose return duties share one time without re-checking every peer."""
import time

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import swaps
from packages.domain import validation
from tests.swap_picker_support import ALWAYS_BLOCKED, DUTY_ONE_BLOCKED, ZOE, seed_department_swap_fixture
from tests.test_performance_budget import python_budget


@pytest.fixture(scope='module')
def department(scale_harness):
    """One seeded 150-staff department: every test here only reads its swap options."""
    h = scale_harness()
    fixture = seed_department_swap_fixture(h)
    h.get('staff', path(fixture['duty2_id']))  # warm the app
    return h, fixture


def path(assignment_id):
    return f"/api/swaps/options?assignment_id={assignment_id}&kind=exchange"


@pytest.fixture(scope='module')
def picker(department):
    """The checks one colleague read runs, counted on its own untimed request."""
    h, fixture = department
    setups, resolved = [], []
    setup, resolve = validation.validate_session_setup, validation.effective_type_definition

    def counted(data, shift, *args, **kwargs):
        setups.append(shift['id'])
        return setup(data, shift, *args, **kwargs)

    def resolved_definition(data, shift):
        resolved.append(shift['id'])
        return resolve(data, shift)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(validation, 'validate_session_setup', counted)
        patch.setattr(validation, 'effective_type_definition', resolved_definition)
        result = h.get('staff', path(fixture['duty1_id']))
    return h, fixture, result, setups, resolved


@pytest.fixture(scope='module')
def elapsed(department):
    """CPU seconds of the uninstrumented request: the best of three, so one scheduler stall cannot decide it."""
    h, fixture = department
    timings = []
    for _ in range(3):
        started = time.process_time()
        h.get('staff', path(fixture['duty1_id']))
        timings.append(time.process_time() - started)
    print('colleague eligibility cpu seconds', [round(t, 3) for t in timings])
    return min(timings)


def test_colleague_eligibility_reuses_unchanged_peer_checks_with_the_same_answers(picker):
    h, fixture, result, setups, _ = picker
    names = {pid: name for name, pid in fixture['by_name'].items()}
    recipients = result['recipients']
    assert len(recipients) == 149
    assert {names.get(r['id']) for r in recipients if not r['eligible']} == {ALWAYS_BLOCKED, DUTY_ONE_BLOCKED}
    assert all(r['findings'] for r in recipients if not r['eligible'])
    # Each colleague's swap re-checks its own two duties; the 147 peers at the return time are checked once.
    assert len(setups) < 10 * len(recipients), len(setups)
    with transaction(h.app.state.engine) as db:
        offered = db.get(m.Shift, db.get(m.Assignment, fixture['duty1_id']).shift_id)
        publication = db.scalar(select(m.Publication).where(m.Publication.workspace_id == offered.workspace_id,
                                                            m.Publication.current.is_(True)))
        shared = swaps.Eligibility(db, publication, audience=True)
        answers = {r['id']: shared.recipient(fixture['duty1_id'], r['id'], kind='exchange') for r in recipients}
        alone = swaps.Eligibility(db, publication, audience=True)
        # The last colleagues reuse the most peer checks; each must match a check that reuses none.
        sample = [r['id'] for r in recipients[-10:]] + [fixture['by_name'][n] for n in (ZOE, DUTY_ONE_BLOCKED, ALWAYS_BLOCKED)]
        for pid in sample:
            alone.peer_checks.clear()
            assert alone.recipient(fixture['duty1_id'], pid, kind='exchange') == answers[pid], names.get(pid)
    assert {pid for pid, answer in answers.items() if answer['eligible']} == {r['id'] for r in recipients if r['eligible']}


@pytest.mark.cpu_budget
def test_colleague_eligibility_cpu_budget(elapsed):
    assert elapsed < python_budget(3), elapsed


def test_colleague_trials_resolve_duty_definitions_only_for_sessions_they_check(picker):
    _, _, result, _, resolved = picker
    recipients = result['recipients']
    # Each trial resolves its own exchanged duties; the 147 peers at the return time are not resolved per trial.
    assert len(resolved) < 40 * len(recipients), len(resolved)


@pytest.mark.cpu_budget
def test_colleague_eligibility_stays_under_one_second_cpu_budget(elapsed):
    # Before peer setup and resource checks were shared across colleagues, this request took 1.1-1.8 s; it now takes
    # about 0.7-0.9 s on a loaded host. The ceiling keeps the calibrated headroom of test_performance_budget.py.
    assert elapsed < python_budget(1.25), elapsed
