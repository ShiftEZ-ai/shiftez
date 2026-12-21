"""A saved session edit's patch stays within the protocol limits and names the check it queued, or is omitted whole.

The id lets its author follow the check of exactly that revision; it is never proof the check passed."""
import json
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import event, func, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.serialization import record
from apps.api.services import planning
from apps.worker.main import process_one
from packages.contracts import schemas as s
from tests.clock_support import freeze_clock
from tests.test_be18_command_latency import worker_up
from tests.test_session_edit_preview_currency import (check_pending, commit, link_edit, live_checks,
                                                      only_link_changed, stored, supervised_draft)

LIMITS = s.EDIT_DELTA_LIMITS
# planning.admit_assignment_change: an edit that adds a blocking finding, one a reason could override or not.
EDIT_REFUSALS = {'EDIT_INVALID', 'PERSON_UNAVAILABLE'}
POSTGRES = pytest.param('postgresql', marks=pytest.mark.postgres)


def measured_deltas(monkeypatch):
    """Record each edit's whole patch size before the limits apply."""
    sizes, original = [], planning.edit_delta

    def edit_delta(*args, **kwargs):
        whole = original(*args, **{**kwargs, 'bounded': False})
        if whole is not None:
            sizes.append({'sessions': len(whole['findings']['shift_ids']), 'people': len(whole['findings']['person_ids']),
                          'findings': len(whole['findings']['items']), 'coverage': len(whole['coverage']['items']),
                          'codes': dict(Counter(row['code'] for row in whole['findings']['items']))})
        return original(*args, **kwargs)
    monkeypatch.setattr(planning, 'edit_delta', edit_delta)
    return sizes


def single_clinic(h, staff=1):
    """A `staff`-person duty in a hall that holds any number of sessions: staffed by eligible colleagues, it raises no
    finding of its own."""
    typ = h.configure('assignment_types', {'name': 'Synthetic single clinic', 'starts_on': '2020-01-01',
                                           'definition': {'requirements': [{'minimum': staff}]}})['record']['id']
    hall = h.configure('locations', {'name': 'Synthetic hall', 'starts_on': '2020-01-01', 'capacity': 1000,
                                     'location_type_id': h.get('admin', '/api/catalogues')['location_types'][0]['id']})
    return typ, hall['record']['id']


def insert_sessions(h, w, place, rows):
    """Insert sessions of a `single_clinic` place directly, for the first service: `rows` is (start, end, [person ids])."""
    typ, location = place
    with transaction(h.app.state.engine, write=True) as db:
        typ = db.get(m.AssignmentType, typ)
        for start, end, people in rows:
            shift = m.Shift(id=str(uuid4()), workspace_id=w['id'], assignment_type_id=typ.id, type_revision=typ.revision,
                            type_snapshot=record(typ), location_id=location, start=start, end=end, attributes={})
            db.add(shift)
            db.flush()
            db.add(m.ShiftService(shift_id=shift.id, service_id=h.seed['services'][0]))
            db.add_all(m.Assignment(shift_id=shift.id, person_id=person, start=start, end=end) for person in people)


def extra_people(h, count, like):
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        category = db.scalar(select(m.Membership.category_id).where(m.Membership.person_id == like,
                                                                     m.Membership.category_id != h.seed['trainee_category']))
        people = [m.Person(organisation_id=department.organisation_id, display_name=f'Synthetic colleague {i:03}')
                  for i in range(count)]
        db.add_all(people)
        db.flush()
        db.add_all(m.Membership(person_id=p.id, category_id=category, department_id=department.id,
                                starts_on=date(2020, 1, 1)) for p in people)
        db.add_all(m.Eligibility(person_id=p.id, service_id=h.seed['services'][0], department_id=department.id,
                                 starts_on=date(2020, 1, 1)) for p in people)
        return [p.id for p in people]


def reported(case, size):
    """The whole patch measured for a limit case, printed for the run record and used as the assertion message."""
    text = json.dumps({'case': case, **size}, sort_keys=True)
    print('PATCH-SIZE', text)
    return text


def assert_saved_without_patch(h, w, before, saved, key, supervisor):
    assert saved['delta'] is None
    assert 'validation_job_id' not in json.dumps(saved)
    # Saved exactly: only that link, every other assignment field, session and service unchanged, still a draft.
    only_link_changed(before, stored(h, w), {'id': key[0]}, key[1], supervisor)
    [queued] = [row for row in live_checks(h, w) if row[1] == 'queued']
    # The client's fallback asks for the check again: it joins the one this edit queued.
    job = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'validation'},
                    revision=saved['workspace']['revision'])['job']
    assert job['id'] == queued[0]
    assert [row for row in live_checks(h, w) if row[1] == 'queued'] == [queued]


def within_limits(size):
    return (size['sessions'] <= LIMITS['coverage'] and size['people'] <= LIMITS['coverage']
            and size['findings'] <= LIMITS['findings'] and size['coverage'] <= LIMITS['coverage'])


def assert_patch_names_its_check(h, saved):
    delta = saved['delta']
    assert delta['revision'] == saved['workspace']['revision'] == delta['base_revision'] + 1
    with transaction(h.app.state.engine) as db:
        job = db.get(m.Job, delta['validation_job_id'])
        assert (job.kind, job.status) == ('validation', 'queued')
        assert job.input_snapshot['workspace']['revision'] == delta['revision']


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('peers', [LIMITS['coverage'] - 10, LIMITS['coverage'] + 10])
def test_a_patch_touching_more_sessions_than_the_limit_is_omitted(h, monkeypatch, peers):
    freeze_clock(monkeypatch)
    start, end = datetime(2026, 10, 4, 6, tzinfo=timezone.utc), datetime(2026, 10, 4, 10, tzinfo=timezone.utc)

    def staffed_peers(w, trainee, first, second):
        # Staffed sessions at the same time as the edit, two per colleague: every one is in the edit's scope. The patch
        # carries no finding of theirs (measured: only the edited session's own three), so the colleagues and the
        # findings stay well inside the people and findings limits.
        colleagues = extra_people(h, peers // 2, first)
        insert_sessions(h, w, single_clinic(h), [(start, end, [person]) for person in colleagues for _ in range(2)])
    w, session, trainee, first, second = supervised_draft(h, staffed_peers)
    sizes = measured_deltas(monkeypatch)
    before = stored(h, w)
    saved = commit(h, link_edit(w, session, trainee, second))
    [size] = sizes
    shown = reported({'peers': peers}, size)
    assert size['sessions'] > peers and size['coverage'] == size['sessions'], shown
    assert size['people'] <= LIMITS['coverage'] and size['findings'] <= LIMITS['findings'], shown
    assert (size['sessions'] > LIMITS['coverage']) is (peers > LIMITS['coverage']), shown
    if within_limits(size):
        assert_patch_names_its_check(h, saved)
        assert len(saved['delta']['coverage']['shift_ids']) == size['sessions']
    else:
        assert_saved_without_patch(h, w, before, saved, (session['id'], trainee), second)


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('per_slot', [9, 10])
def test_a_patch_carrying_more_findings_than_the_limit_is_omitted(h, monkeypatch, per_slot):
    freeze_clock(monkeypatch)
    slots = [(day, hour) for day in (7, 8, 9, 10) for hour in (6, 12, 18)]

    def double_booked(w, trainee, first, second):
        # Both supervisors share `per_slot` two-person sessions at each of twelve other times: an overlap finding for each
        # of them on every session but the last of its time, against about half as many sessions.
        insert_sessions(h, w, single_clinic(h, staff=2), [(datetime(2026, 10, day, hour, tzinfo=timezone.utc),
                                datetime(2026, 10, day, hour + 4, tzinfo=timezone.utc), [first, second])
                               for day, hour in slots for _ in range(per_slot)])
    w, session, trainee, first, second = supervised_draft(h, double_booked)
    sizes = measured_deltas(monkeypatch)
    before = stored(h, w)
    saved = commit(h, link_edit(w, session, trainee, second))
    [size] = sizes
    shown = reported({'per_slot': per_slot}, size)
    assert size['sessions'] <= LIMITS['coverage'] and size['people'] <= LIMITS['coverage'], shown
    assert size['coverage'] <= LIMITS['coverage'] and abs(size['findings'] - LIMITS['findings']) <= 2 * len(slots), shown
    assert (size['findings'] > LIMITS['findings']) is (per_slot == 10), shown
    if within_limits(size):
        assert_patch_names_its_check(h, saved)
        assert len(saved['delta']['findings']['items']) == size['findings']
    else:
        assert_saved_without_patch(h, w, before, saved, (session['id'], trainee), second)


def department_month(h):
    """October with 496 sessions and 1,075 assignments inserted directly on a duty configured for supervision: a
    supervisor and a trainee named to them on each, a second supervisor on every sixth, leads, overtime and closures,
    under seven department rules. Trainees hold the supervised rank, supervisors a current supervision grant, and
    everyone is eligible for both clinics, so each target trainee can take either supervisor."""
    first_day, people_count, per_day, days = date(2026, 10, 1), 150, 16, 31
    supervised = h.configure('assignment_types', {'name': 'Synthetic supervised month duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1}], 'supervision': {
            'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
            'trainees_per_supervisor': 1, 'require_pairing': True}}})['record']['id']
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        category = db.scalar(select(m.Membership.category_id).where(m.Membership.person_id == h.seed['people'][0]))
        extra = [m.Person(organisation_id=department.organisation_id, display_name=f'Synthetic person {i:03}')
                 for i in range(people_count - 3)]
        db.add_all(extra)
        db.flush()
        db.add_all(m.Membership(person_id=p.id, category_id=category, department_id=department.id,
                                starts_on=date(2020, 1, 1)) for p in extra)
        people = list(h.seed['people']) + [p.id for p in extra]
        eligible = set(db.execute(select(m.Eligibility.person_id, m.Eligibility.service_id).where(
            m.Eligibility.department_id == department.id, m.Eligibility.withdrawn.is_(False))))
        db.add_all(m.Eligibility(person_id=person, service_id=service, department_id=department.id,
                                 starts_on=date(2020, 1, 1))
                   for person in people for service in h.seed['services'][:2] if (person, service) not in eligible)
        # Trainees also hold the supervised rank, as membership.create allows (concurrent ranks are not refused).
        db.add_all(m.Membership(person_id=person, category_id=h.seed['trainee_category'], department_id=department.id,
                                starts_on=date(2020, 1, 1)) for person in people[45:])
        db.add_all(m.CapabilityGrant(person_id=person, capability_id=h.seed['supervisor_capability'],
                                     department_id=department.id, granted_by=h.seed['identities']['admin'],
                                     evidence='Synthetic supervision qualification', starts_on=date(2020, 1, 1))
                   for person in people[:45])
    for rule, severity in (({'kind': 'min_rest', 'hours': 11}, 'mandatory'),
                           ({'kind': 'max_duties', 'maximum': 1, 'window': 'day'}, 'mandatory'),
                           ({'kind': 'max_duties', 'maximum': 5, 'window': 'week'}, 'mandatory'),
                           ({'kind': 'max_hours', 'hours': 40, 'window': 'week'}, 'mandatory'),
                           ({'kind': 'max_consecutive_days', 'maximum': 4}, 'mandatory'),
                           ({'kind': 'max_duties', 'maximum': 3, 'window': 'week'}, 'advisory'),
                           ({'kind': 'max_hours', 'hours': 6, 'window': 'day'}, 'advisory')):
        h.policy(rule, severity=severity)
    w = h.workspace('Synthetic October', first_day.isoformat(), (first_day + timedelta(days=days)).isoformat())
    supervisors, trainees, targets, rows, n = people[:45], people[45:], [], [], 0
    for day in range(days):
        on = first_day + timedelta(days=day)
        for k in range(per_day):
            hours = [(6, 10), (11, 15), (18, 21)][k % 3]
            start = datetime(on.year, on.month, on.day, hours[0], tzinfo=timezone.utc)
            end = datetime(on.year, on.month, on.day, hours[1], tzinfo=timezone.utc)
            index = day * per_day + k
            sup, trainee = supervisors[n % len(supervisors)], trainees[n % len(trainees)]
            n += 1
            group = [(sup, 'supervisor', None, k % 4 == 0), (trainee, 'trainee', sup, False)]
            if index % 6 == 3 and (second := supervisors[(n + 17) % len(supervisors)]) != sup:
                group.append((second, 'supervisor', None, False))
                if index % 25 != 24 and 8 <= day <= 22:
                    targets.append((start, trainee, sup, second))
            rows.append((start, end, group, index % 25 == 24))
    with transaction(h.app.state.engine, write=True) as db:
        typ = db.get(m.AssignmentType, supervised)
        shift_ids, a = {}, 0
        for start, end, group, closed in rows:
            shift = m.Shift(id=str(uuid4()), workspace_id=w['id'], assignment_type_id=typ.id, type_revision=typ.revision,
                            type_snapshot=record(typ), location_id=h.seed['locations'][len(shift_ids) % 2], start=start,
                            end=end, attributes={}, cancelled=closed, cancellation_reason='Synthetic closure' if closed else None)
            db.add(shift)
            db.flush()
            shift_ids[start, group[1][0]] = shift.id
            db.add(m.ShiftService(shift_id=shift.id, service_id=h.seed['services'][len(shift_ids) % 2]))
            for person, kind, named, lead in group:
                db.add(m.Assignment(shift_id=shift.id, person_id=person, start=start, end=end, participation=kind,
                                    supervisor_person_id=named, team_lead=lead, overtime=a % 10 == 9))
                a += 1
    w = h.refresh_draft_baseline(h.detail(w)['workspace'])
    w = h.lifecycle(w, 'validate')['workspace']
    worker_up(h)
    return w, [(shift_ids[start, trainee], trainee, sup, second) for start, trainee, sup, second in targets]


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_a_month_session_link_edit_returns_a_bounded_patch_or_none(h, monkeypatch):
    freeze_clock(monkeypatch)
    w, targets = department_month(h)
    with transaction(h.app.state.engine) as db:
        shape = {'sessions': db.scalar(select(func.count()).select_from(m.Shift).where(m.Shift.workspace_id == w['id'])),
                 'assignments': db.scalar(select(func.count()).select_from(m.Assignment).join(m.Shift)
                                          .where(m.Shift.workspace_id == w['id']))}
    assert shape['sessions'] >= 490 and shape['assignments'] >= 1000
    client = h.client('coordinator')

    def relink(target):
        shift_id, trainee, _, other = target
        detail = h.detail(w)
        session = next(row for row in detail['shifts'] if row['id'] == shift_id)
        return link_edit(detail['workspace'], session, trainee, other), shift_id, trainee, other

    def admitted(target):
        """Whether the rules admit this relink. Only the edit admission's own refusals (a new blocking finding) pass
        over a target: anything else, such as a busy 503, fails."""
        reply = client.post('/api/planner/preview', json=relink(target)[0])
        if reply.status_code != 200:
            assert reply.status_code == 422 and reply.json()['error']['code'] in EDIT_REFUSALS, reply.text
        return reply.status_code == 200

    def options(target):
        """The supervisor options for the target's trainee on its saved session, as the editor asks for them."""
        shift_id, trainee, _, _ = target
        detail = h.detail(w)
        session = next(row for row in detail['shifts'] if row['id'] == shift_id)
        reply = client.post('/api/planner/supervisor-options', json={
            'workspace_id': w['id'], 'expected_revision': detail['workspace']['revision'], 'shift_id': shift_id,
            'trainee_person_id': trainee, 'shift': {
                **{key: session[key] for key in s.ShiftInput.model_fields if key != 'participants'},
                'participants': [{key: p[key] for key in s.ParticipantInput.model_fields if key in p}
                                 for p in session['participants']]}})
        assert reply.status_code == 200, reply.text
        return reply.json()

    # The first admitted edit leaves its whole-rota check pending before the measured one.
    first = next(target for target in targets if admitted(target))
    commit(h, relink(first)[0])
    assert check_pending(h, w)
    # While that check is pending the editor's options are answered on the genuine configuration: the measured
    # target's trainee may take either supervisor, and the rules admit the relink.
    measured = None
    for target in targets:
        if target == first:
            continue
        answer = options(target)
        assert answer['supervision_configured'] is True and answer['is_trainee'] is True, answer
        if {target[2], target[3]} <= set(answer['eligible_ids']) and admitted(target):
            measured = target
            break
    assert measured is not None and check_pending(h, w)
    admitted = [first, measured]
    edit, shift_id, trainee, other = relink(admitted[1])
    before = stored(h, w)
    with Statements(h.app.state.engine) as counted:
        previewed = counted.timed('preview', lambda: client.post('/api/planner/preview', json=edit))
        assert previewed.status_code == 200, previewed.text
        sizes = measured_deltas(monkeypatch)
        reply = counted.timed('write', lambda: client.post('/api/commands', headers={'idempotency-key': str(uuid4())},
                                                          json={**edit, 'expected_fingerprint': previewed.json()['source_fingerprint']}))
    assert reply.status_code == 200, reply.text
    saved = reply.json()
    [size] = sizes
    delta = saved['delta']
    print('PENDING-PATCH', h.app.state.engine.dialect.name, json.dumps({
        **shape, 'whole_patch': size, 'patch': delta is not None, 'preview_bytes': len(previewed.content),
        'save_bytes': len(reply.content)}))
    if not within_limits(size):
        # Its rules reach past the limits: no patch, the edit is saved and the read fallback joins its check.
        assert_saved_without_patch(h, w, before, saved, (shift_id, trainee), other)
    else:
        assert_patch_names_its_check(h, saved)
        # The prior edit's check was replaced; this edit's is the one queued.
        checks = live_checks(h, w)
        assert [row[0] for row in checks if row[1] == 'queued'] == [delta['validation_job_id']]
        assert ('failed', 'STALE_INPUTS') in [row[1:] for row in checks]
        # Exactly the changed link: one session, and on reread only that trainee's named supervisor differs.
        [row] = delta['shifts']
        assert row['id'] == shift_id
        assert {p['person_id']: p.get('supervisor_person_id') for p in row['participants']}[trainee] == other
        only_link_changed(before, stored(h, w), {'id': shift_id}, trainee, other)
        reread = next(row for row in h.detail(w)['shifts'] if row['id'] == shift_id)
        assert reread['participants'] == row['participants'], participant_differences(reread, row)
        assert (len(delta['findings']['items']) <= LIMITS['findings']
                and len(delta['coverage']['items']) <= LIMITS['coverage'] and len(delta['shifts']) <= LIMITS['shifts'])
    print('PENDING-STAGES', h.app.state.engine.dialect.name, json.dumps({
        **counted.stages, **check_and_refresh_stages(h, w, client, (shift_id, trainee), other)}))


def participant_differences(reread, patched):
    """Each seat's fields that differ between the reread session and the patch, by assignment id."""
    left = {p['id']: p for p in reread['participants']}
    right = {p['id']: p for p in patched['participants']}
    return {'only_reread': sorted(left.keys() - right.keys()), 'only_patch': sorted(right.keys() - left.keys()),
            'order': [p['id'] for p in reread['participants']] == [p['id'] for p in patched['participants']],
            'fields': {seat: {key: (left[seat].get(key), right[seat].get(key))
                              for key in left[seat].keys() | right[seat].keys()
                              if left[seat].get(key) != right[seat].get(key)}
                       for seat in left.keys() & right.keys() if left[seat] != right[seat]}}


class Statements:
    """Each named stage's wall time and the SQL statements it ran, apart: what the backend observes of a request."""

    def __init__(self, engine):
        self.engine, self.stages, self.count = engine, {}, 0

    def counted(self, *args):
        self.count += 1

    def __enter__(self):
        event.listen(self.engine, 'before_cursor_execute', self.counted)
        return self

    def __exit__(self, *exc):
        event.remove(self.engine, 'before_cursor_execute', self.counted)

    def timed(self, stage, call):
        count, started = self.count, time.perf_counter()
        result = call()
        self.stages[stage] = {'ms': round((time.perf_counter() - started) * 1000, 1),
                              'statements': self.count - count, 'bytes': len(result.content)}
        return result


def check_and_refresh_stages(h, w, client, seat, supervisor):
    """After a save, measured apart: the work queued ahead of its check, the check's own run, and a refresh while it
    is pending and once it has run. The saved link reads back the same both times; only the second is checked."""
    engine = h.app.state.engine
    [ours] = [row[0] for row in live_checks(h, w) if row[1] == 'queued']
    with transaction(engine) as db:
        ahead = db.scalar(select(func.count()).select_from(m.Job).where(
            m.Job.status.in_(('queued', 'running')), m.Job.id != ours))
    # Depth (jobs queued or running ahead) is not delay; the harness's delay is the wall time of the worker passes
    # that ran before ours. The refresh stages time the API's detail read only, never the planner grid's render.
    # These are test-harness measurements, not production timings.
    stages = {'queue_depth_ahead': ahead}

    def refresh(stage):
        with Statements(engine) as counted:
            detail = counted.timed(stage, lambda: client.get('/api/workspaces/' + w['id']))
        assert detail.status_code == 200, detail.text
        row = next(row for row in detail.json()['shifts'] if row['id'] == seat[0])
        assert {p['person_id']: p.get('supervisor_person_id') for p in row['participants']}[seat[1]] == supervisor
        stages.update(counted.stages)
    refresh('api_detail_read_pending')
    assert check_pending(h, w)

    def status():
        with transaction(engine) as db:
            return db.get(m.Job, ours).status
    started, passes, ahead_ms = time.perf_counter(), 0, None
    while passes <= ahead and check_pending(h, w):
        before_pass = time.perf_counter()
        assert process_one(engine)
        passes += 1
        if ahead_ms is None and status() != 'queued':
            ahead_ms = round((before_pass - started) * 1000, 1)  # passes that ran before ours claimed it
            stages['own_check_pass'] = {'ms': round((time.perf_counter() - before_pass) * 1000, 1)}
    stages['queue_delay_harness'] = {'ms': ahead_ms, 'passes_before_own': None if ahead_ms is None else passes - 1}
    assert status() == 'succeeded'
    assert not check_pending(h, w)
    refresh('api_detail_read_checked')
    return stages
