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


@pytest.fixture(scope='module')
def shared_offer(scale_harness):
    """Ten returns each. Leave was recorded after publication for someone staying on the offer."""
    from tests.test_older_problems_stop import switch_older_problems
    from tests.test_organisation_isolation import second_organisation

    h = scale_harness()
    fixture = seed_department_swap_fixture(h, shared_offer=True, return_days=10)
    switch_older_problems(h, True)
    with transaction(h.app.state.engine, write=True) as db:
        other = second_organisation(db, db.get(m.Identity, h.seed['identities']['staff']).password_hash)
    h.seed['identities'].update(other['identities'])
    h.client('staff')
    return h, path(fixture['duty1_id'])


def measure_offer(h, url, monkeypatch):
    pairs = []
    pair = swaps.Eligibility.pair

    def counted(self, first_id, second_id, *args, **kwargs):
        pairs.append(second_id)
        return pair(self, first_id, second_id, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(swaps.Eligibility, 'pair', counted)
        started = time.process_time()
        result = h.get('staff', url)
        return result, len(pairs), time.process_time() - started


def test_one_staying_colleagues_absence_blocks_every_return_without_trials(shared_offer, monkeypatch):
    from tests.test_organisation_isolation import OTHER

    result, trials, _ = measure_offer(*shared_offer, monkeypatch)
    assert len(result['recipients']) == 149
    assert trials == 0
    assert result['no_eligible_recipients_reason'] == swaps.UNKNOWN_AUDIENCE_REASON
    for row in result['recipients']:
        assert row['eligible'] is False
        assert row['message'] == "Can't take this duty."
        assert row['findings'] == [{'code': 'COLLEAGUE_NOT_FREE', 'message': row['message']}]
    h, url = shared_offer
    foreign = h.get(OTHER + 'staff', url, status=404)
    assert foreign['error']['code'] == 'SWAP_ASSIGNMENT_NOT_FOUND'


@pytest.mark.cpu_budget
def test_shared_offer_matches_exhaustive_picker_at_department_scale(shared_offer, monkeypatch, record_property):
    actual, trials, elapsed = measure_offer(*shared_offer, monkeypatch)
    monkeypatch.setattr(swaps.Eligibility, 'staying_participant_away', lambda *_: False)
    expected, baseline_trials, baseline = measure_offer(*shared_offer, monkeypatch)
    for name, count, seconds in [('exhaustive', baseline_trials, baseline), ('shared', trials, elapsed)]:
        record_property(f'{name}_pairs', count)
        record_property(f'{name}_cpu_seconds', round(seconds, 4))
    # One already works on the offered session and another holds no duty to return.
    assert (baseline_trials, trials) == (147 * 10, 0)
    assert actual == expected
    assert elapsed < python_budget(0.5), (elapsed, baseline)


@pytest.mark.unit
def test_picker_keeps_return_specific_findings_and_can_use_a_later_return(monkeypatch):
    """First return conflicts with the proposer's leave. The other works unless the staying peer is away."""
    from datetime import UTC, date, datetime
    from types import SimpleNamespace

    from tests.clock_support import freeze_clock
    from tests.test_hotfix_placement_seniority import _base_snapshot

    freeze_clock(monkeypatch, datetime(2027, 1, 1, tzinfo=UTC))

    def duty(day, people):
        start, end = [f'2027-01-0{day}T{hour}:00:00Z' for hour in ('08', '12')]
        return dict(id=str(day), start=start, end=end, assignment_type_id='t', location_id='l', service_ids=['s'],
                    participants=[dict(id=f'{pid}{day}', person_id=pid, shift_id=str(day), start=start, end=end,
                                       overtime=False, participation='staff') for pid in people])

    issued = _base_snapshot(
        people_specs=[dict(id=p, name=p) for p in 'abc'], locations=[dict(id='l', name='Place')],
        services=[dict(id=s, name=s) for s in ('s', 'other')], types=[dict(id='t', name='Clinic', definition={})],
        shifts=[duty(4, 'ab'), duty(5, 'c'), duty(6, 'c')])
    offer, early, late = issued['shifts']
    late['service_ids'] = ['other']
    pub = SimpleNamespace(id='p', department_id=issued['workspace']['department_id'], snapshot=issued,
                          starts_on=date(2027, 1, 4), ends_on=date(2027, 1, 11), effective_until=None)
    away = dict(id='leave', person_id='b', kind='recorded_leave', start=offer['start'], end=offer['end'])
    leave = [away, dict(id='early', person_id='a', kind='recorded_leave', start=early['start'], end=early['end'])]
    settings = {'older_problems_stop': True}
    db = SimpleNamespace(get=lambda *_: SimpleNamespace(display_settings=settings))
    def snapshot(*args, own_shifts, **kwargs):
        return {**issued, 'shifts': own_shifts, 'availability': leave}

    monkeypatch.setattr(swaps, 'domain_snapshot', snapshot)
    monkeypatch.setattr(swaps, 'promised_duties', lambda *_: set())

    def option(planner=False):
        actor = SimpleNamespace(permits=lambda *_: planner, person_id='a')
        preview = swaps.Eligibility(db, pub, audience=True, reader=swaps.staff_reader(actor))
        person = SimpleNamespace(id='c', display_name='C')
        return swaps.recipient_options(actor, preview, 'a4', [person], 'exchange')[0]

    assert option()['findings'] == [{'code': 'COLLEAGUE_NOT_FREE', 'message': "Can't take this duty."}]
    assert [f['code'] for f in option(planner=True)['findings']] == ['UNAVAILABLE']
    grant = next(r for r in issued['eligibilities'] if r['service_id'] == 'other' and r['person_id'] == 'a')
    with monkeypatch.context() as patch:
        patch.setitem(grant, 'duty_mode', 'overtime')
        assert [f['code'] for f in option(planner=True)['findings']] == ['UNAVAILABLE', 'NOT_ELIGIBLE']
    settings['older_problems_stop'] = False
    grant['duty_mode'] = 'regular'
    assert option()['eligible']
    grant['duty_mode'] = 'overtime'
    assert not option()['eligible']
    grant['duty_mode'] = 'regular'
    settings['older_problems_stop'] = True
    for field, value in [('retracted', True), ('effective_until', offer['start']), ('person_id', 'a')]:
        with monkeypatch.context() as patch:
            patch.setitem(away, field, value)
            assert option()['eligible'], field
    offer['participants'][1]['override_reason'] = 'Synthetic audited override'
    assert option()['eligible']
    leave.append(dict(id='late', person_id='a', kind='recorded_leave', start=late['start'], end=late['end']))
    assert not option()['eligible']
