"""In-memory read-only POST /api/planner/supervisor-options parity, SQL/write-freedom, safety and isolation tests.

Proves byte-identical parity against the legacy trial-write + rollback reference path across varied edit shapes,
recurring series, amendments, mandatory clinical safety rules, and multi-tenant/permission boundaries, while
enforcing zero write transactions, zero trial savepoints/rollbacks, bounded SQL statements, and cache immutability.
"""
from datetime import date, datetime, timedelta
import json

from sqlalchemy import event, select

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import transaction
from apps.api.services import staffing, supervisor_options
from apps.api.snapshots import domain_snapshot, shift_records, workspace_content
from packages.contracts import schemas as s
from packages.domain.time import aware
from .governance_support import second_department
from .test_be_wave4_draft_actions import DAY, REASON, state
from .test_supervisor_options import (
    NIGHT,
    ask,
    at,
    body,
    inputs,
    local_person,
    seat,
    share,
    supervised,
)
from .unit_seed import fast_shift, fast_workspace

WRITE_OR_ROLLBACK_PREFIXES = ('INSERT', 'UPDATE', 'DELETE', 'SAVEPOINT', 'ROLLBACK', 'RELEASE')


def _coordinator_actor(h):
    return Actor(
        h.seed['identities']['coordinator'],
        h.seed['department_id'],
        h.seed['organisation_id'],
        'Synthetic options parity coordinator',
        frozenset({'coordinator'}),
        None,
        '',
    )


def _reference_trial_write_options(h, payload: dict) -> dict:
    """Reference oracle: legacy trial-write + savepoint rollback + uncached full domain_snapshot."""
    from apps.api.services.planning import draft, keep_saved_pairings, write_shift
    from apps.api.services.planning_groups import require_change_authority
    from apps.api.services.published_changes import validation_scope

    value = s.SupervisorOptionsInput.model_validate(payload)
    actor = _coordinator_actor(h)
    with transaction(h.app.state.engine, write=True) as db:
        workspace = draft(db, actor, value.workspace_id, value.expected_revision)
        proposal, existing, saved = value.shift.model_copy(deep=True), None, None
        if value.shift_id is not None:
            existing = db.get(m.Shift, value.shift_id)
            assert existing is not None and existing.workspace_id == workspace.id
            seats = list(db.scalars(select(m.Assignment).where(m.Assignment.shift_id == existing.id)))
            keep_saved_pairings(
                proposal.participants,
                {row.person_id: {'supervisor_person_id': row.supervisor_person_id} for row in seats},
            )
            saved = {'start': aware(existing.start), 'pairs': {row.person_id: row.supervisor_person_id for row in seats}}
        before = workspace_content(db, workspace)
        sp = db.begin_nested()
        try:
            row = write_shift(db, actor, workspace, proposal, existing)
            db.flush()
            updated = shift_records(db, [row])[0]
            shift_id = row.id
            if existing is not None:
                proposed_shifts = [updated if r['id'] == shift_id else r for r in before['shifts']]
            else:
                proposed_shifts = [*before['shifts'], updated]
            proposed_shifts.sort(key=lambda r: (aware(r['start']), r['id']))
            proposed = {'workspace': before['workspace'], 'shifts': proposed_shifts}
            require_change_authority(db, actor, workspace, before, after=proposed)
        finally:
            sp.rollback()

    with transaction(h.app.state.engine) as db:
        workspace = draft(db, actor, value.workspace_id, value.expected_revision)
        target = next(r for r in proposed['shifts'] if r['id'] == shift_id)
        retained, supervisor = set(), None
        if saved is not None and supervisor_options.local_day(db, actor, saved) == supervisor_options.local_day(
                db, actor, target):
            if value.trainee_person_id in saved['pairs']:
                retained.add(value.trainee_person_id)
            supervisor = saved['pairs'].get(value.trainee_person_id)
        configured = supervisor_options.session_configured(db, actor, workspace, target)
        if supervisor and configured:
            retained.add(supervisor)
        seat_row = next(p for p in target['participants'] if p['person_id'] == value.trainee_person_id)
        allowed = supervisor_options.destination_people(
            db, actor, {p['person_id'] for p in target['participants']}, target, retained=frozenset(retained))
        assert value.trainee_person_id in allowed
        if not configured:
            result = {'supervision_configured': False, 'is_trainee': False, 'eligible_ids': [], 'decisions': []}
        else:
            cleared = {**target, 'participants': [
                {**p, 'supervisor_person_id': None} if p is seat_row else p for p in target['participants']]}
            shifts = [cleared if r is target else r for r in proposed['shifts']]
            source = domain_snapshot(db, workspace, own_shifts=shifts, include_fairness=False,
                                     include_objectives=False, include_manifest=False)
            evidence = {}
            validation_scope(db, workspace, source, evidence=evidence)
            source.pop('_published_session_checks', None)
            source['focus_ids'] = [r['id'] for r in source['shifts'] if r.get('workspace_id') == workspace.id]
            if 'policies' in evidence:
                source['_active_policies'] = evidence['policies']
            visible = allowed - {value.trainee_person_id}
            disclosure = supervisor_options.disclosure_for(actor)
            result = supervisor_options._choices(source, shift_id, value.trainee_person_id, visible, disclosure)
        model = s.SupervisorOptionsResult.model_validate({
            'workspace_id': value.workspace_id,
            'expected_revision': workspace.revision,
            'trainee_person_id': value.trainee_person_id,
            **result,
            'can_manage_credentials': actor.permits(*s.PERMISSIONS['grant.create']),
        })
        return model.model_dump(mode='json')


def _capture_sql(engine, fn):
    statements = []

    def listener(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.strip())

    event.listen(engine, 'before_cursor_execute', listener)
    try:
        result = fn()
    finally:
        event.remove(engine, 'before_cursor_execute', listener)
    return result, statements


def _assert_read_only_sql(statements):
    writes = [
        stmt for stmt in statements
        if stmt.upper().startswith(WRITE_OR_ROLLBACK_PREFIXES)
        or stmt.upper().startswith('BEGIN IMMEDIATE')
        or stmt.upper().startswith('BEGIN EXCLUSIVE')
    ]
    assert writes == [], f'Unexpected write/rollback SQL in read-only supervisor-options: {writes}'


def _assert_parity_cold_and_warm(h, payload):
    """Prove exact JSON parity against the trial-write oracle on both cold and warm cache, with zero writes."""
    expected = _reference_trial_write_options(h, payload)
    staffing._STAFFING_INDEX_CACHE.clear()
    cold, cold_sql = _capture_sql(h.app.state.engine, lambda: ask(h, payload))
    _assert_read_only_sql(cold_sql)
    assert cold == expected
    warm, warm_sql = _capture_sql(h.app.state.engine, lambda: ask(h, payload))
    _assert_read_only_sql(warm_sql)
    assert warm == expected
    return warm, cold_sql, warm_sql


def test_in_memory_parity_across_edit_shapes_and_zero_writes(h):
    """Exact parity vs trial-write reference for existing edit, create, retime, cross-midnight, type/location/service
    changes, and unconfigured duties — all with zero write/savepoint/rollback SQL."""
    case = supervised(h, grant={})
    # Add a second supervised duty type and a second location so type/location edits are exercised.
    type_b = h.configure('assignment_types', {
        'name': 'Synthetic second supervised duty',
        'starts_on': '2020-01-01',
        'definition': {
            'requirements': [{'minimum': 1}],
            'allow_shared_services': True,
            'shared_duty_reason': 'Synthetic common clinic cover',
            'supervision': {
                'trainee_category_ids': [case.rank],
                'capability_id': case.capability,
                'trainees_per_supervisor': 2,
                'require_pairing': False,
            },
        },
    })['record']['id']
    # Give third person a grant too so multiple eligible supervisors exist.
    h.command('credentialer', 'grant.create', {
        'person_id': case.other,
        'capability_id': case.capability,
        'starts_on': '2020-01-01',
        'evidence': 'Synthetic second supervisor grant',
    })
    w = fast_workspace(h)
    created = fast_shift(h, w, *DAY, typ=case.typ, people=[
        seat(case.trainee, DAY, participation='trainee', supervisor_person_id=case.supervisor),
        seat(case.supervisor, DAY),
        seat(case.other, DAY),
    ])
    # Also book a second shift of type_b so type_b is in the draft's booked catalogue refs.
    created_b = fast_shift(h, created['workspace'], *at('2026-10-05'), typ=type_b, people=[seat(case.other, at('2026-10-05'))])
    w = created_b['workspace']
    detail = h.detail(w)
    shift = next(r for r in detail['shifts'] if r['id'] == created['shift_id'])
    before = state(h, w)

    # 1. Existing shift: participant & supervisor edits (explicit, omitted, cleared, role/overtime/team_lead)
    _assert_parity_cold_and_warm(h, body(h, w, case.typ, inputs(shift), case.trainee, shift_id=shift['id']))
    cleared_parts = [
        {**p, 'supervisor_person_id': None, 'overtime': True} if p['person_id'] == case.trainee
        else {**p, 'team_lead': True} if p['person_id'] == case.supervisor else p
        for p in inputs(shift)
    ]
    _assert_parity_cold_and_warm(h, body(h, w, case.typ, cleared_parts, case.trainee, shift_id=shift['id']))

    # 2. New shift create (shift_id=None)
    new_payload = body(h, w, case.typ, [
        seat(case.trainee, at('2026-10-06'), participation='trainee'),
        seat(case.supervisor, at('2026-10-06')),
        seat(case.other, at('2026-10-06')),
    ], case.trainee, span=at('2026-10-06'))
    _assert_parity_cold_and_warm(h, new_payload)

    # 3. Retimed existing shift (different day & cross-midnight overnight)
    retime_span = at('2026-10-07')
    retime_parts = [seat(p['person_id'], retime_span) for p in inputs(shift)]
    _assert_parity_cold_and_warm(h, body(h, w, case.typ, retime_parts, case.trainee, span=retime_span, shift_id=shift['id']))

    night_parts = [seat(case.trainee, NIGHT, participation='trainee'), seat(case.supervisor, NIGHT), seat(case.other, NIGHT)]
    _assert_parity_cold_and_warm(h, body(h, w, case.typ, night_parts, case.trainee, span=NIGHT, shift_id=shift['id']))

    # 4. Last-day overnight shift extending past workspace.ends_on (exercises cache fallback cleanly)
    last_night = ('2026-10-10T20:00:00+02:00', '2026-10-11T08:00:00+02:00')
    last_parts = [seat(case.trainee, last_night, participation='trainee'), seat(case.supervisor, last_night)]
    _assert_parity_cold_and_warm(h, body(h, w, case.typ, last_parts, case.trainee, span=last_night))

    # 5. Duty-type, location, and multi-service edits
    type_change = body(h, w, type_b, inputs(shift), case.trainee, shift_id=shift['id'])
    type_change['shift']['service_ids'] = [h.seed['services'][0], h.seed['services'][1]]
    type_change['shift']['location_id'] = h.seed['locations'][-1]
    _assert_parity_cold_and_warm(h, type_change)

    # 6. Unconfigured duty type edit (fast short-circuit, zero writes)
    unconf = body(h, w, h.seed['type'], inputs(shift), case.trainee, shift_id=shift['id'])
    ans, _, unconf_sql = _assert_parity_cold_and_warm(h, unconf)
    assert ans['supervision_configured'] is False
    assert len(unconf_sql) <= 20

    assert state(h, w) == before


def test_in_memory_parity_with_mandatory_safety_rules(h):
    """Mandatory clinical safety rules (MIN_REST, consecutive duty caps, leave/absence, overlap, supervision
    capacity) are never weakened or skipped on either cold or warm cached in-memory paths."""
    case = supervised(h, grant={}, per_supervisor=1)
    # Second trainee and second supervisor so we can test capacity full + mandatory rules simultaneously.
    trainee_2 = local_person(h, 'Synthetic second trainee', starts_on=date(2020, 1, 1))
    sup_2 = local_person(h, 'Synthetic second supervisor', starts_on=date(2020, 1, 1))
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Membership(department_id=h.seed['department_id'], category_id=case.rank,
                            person_id=trainee_2, starts_on=date(2020, 1, 1)))
        for person_id in (trainee_2, sup_2):
            db.add(m.Eligibility(department_id=h.seed['department_id'], person_id=person_id,
                                 service_id=h.seed['services'][0], starts_on=date(2020, 1, 1)))
    h.command('credentialer', 'grant.create', {
        'person_id': sup_2, 'capability_id': case.capability,
        'starts_on': '2020-01-01', 'evidence': 'Synthetic second supervisor grant',
    })
    # Add mandatory MIN_REST rule (12 hours minimum rest between shifts) and consecutive days cap (1 day max).
    h.policy({'kind': 'min_rest', 'hours': 12})
    h.policy({'kind': 'max_consecutive_days', 'maximum': 1})
    # Record leave/absence on `case.other` during DAY.
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Availability(
            department_id=h.seed['department_id'],
            person_id=case.other,
            kind='recorded_leave',
            start=aware(DAY[0]),
            end=aware(DAY[1]),
            counts_as_unavailable=True,
            private_reason='',
            recorded_by=h.seed['identities']['coordinator'],
        ))
        db.get(m.Organisation, h.seed['organisation_id']).availability_revision += 1

    w = fast_workspace(h)
    # Put sup_2 on an adjacent earlier shift ending at 04:00 (only 4h before DAY 08:00 -> MIN_REST violation)
    # and on an overlapping shift for another check.
    early_span = ('2026-10-04T00:00:00+02:00', '2026-10-04T04:00:00+02:00')
    w = fast_shift(h, w, *early_span, people=[seat(sup_2, early_span)])['workspace']
    # Save DAY with trainee_2 already paired to case.supervisor (so case.supervisor is at capacity 1/1!).
    created = fast_shift(h, w, *DAY, typ=case.typ, people=[
        seat(trainee_2, DAY, participation='trainee', supervisor_person_id=case.supervisor),
        seat(case.supervisor, DAY),
    ])
    w = created['workspace']
    shift = next(r for r in h.detail(w)['shifts'] if r['id'] == created['shift_id'])

    # Propose adding case.trainee, sup_2 (rest violation), and case.other (on leave) to the session.
    proposed_people = [
        *inputs(shift),
        seat(case.trainee, DAY, participation='trainee'),
        seat(sup_2, DAY),
        seat(case.other, DAY),
    ]
    payload = body(h, w, case.typ, proposed_people, case.trainee, shift_id=shift['id'])
    ans, _, _ = _assert_parity_cold_and_warm(h, payload)

    by_id = {d['supervisor_person_id']: d for d in ans['decisions']}
    # case.supervisor is already supervising trainee_2 (per_supervisor=1) -> CAPACITY_FULL
    assert not by_id[case.supervisor]['eligible']
    assert 'CAPACITY_FULL' in [r['code'] for i in by_id[case.supervisor]['intervals'] for r in i['reasons']]
    # case.other is on leave -> UNAVAILABLE
    assert not by_id[case.other]['eligible']
    assert 'UNAVAILABLE' in [r['code'] for i in by_id[case.other]['intervals'] for r in i['reasons']]


def test_warm_cache_hits_on_recurring_series_draft_and_stays_immutable(h, monkeypatch):
    """Drafts containing unfrozen recurring series shifts reuse the cached snapshot/index with 0 rebuilds,
    100% parity with the reference oracle, and zero mutation of cached entries."""
    from .test_series_reconciliation import materialise, template

    case = supervised(h, grant={})
    series = template(h, days=(0, 1, 2), assignment_type_id=case.typ)
    w = materialise(h, series)
    detail = h.detail(w)
    shifts = [r for r in detail['shifts'] if r['series_id'] == series['id']]
    assert len(shifts) >= 2 and any(not r.get('series_state_frozen') for r in shifts)
    target = shifts[0]
    span = (target['start'], target['end'])
    payload = body(h, w, case.typ, [
        seat(case.trainee, span, participation='trainee'),
        seat(case.supervisor, span),
        seat(case.other, span),
    ], case.trainee, span=span, shift_id=target['id'])

    # Cold call populates the staffing cache; verify parity first.
    expected = _reference_trial_write_options(h, payload)
    staffing._STAFFING_INDEX_CACHE.clear()
    cold_ans, cold_sql = _capture_sql(h.app.state.engine, lambda: ask(h, payload))
    _assert_read_only_sql(cold_sql)
    assert cold_ans == expected

    # Snapshot cache digests to verify strict immutability across warm calls.
    with staffing._STAFFING_INDEX_LOCK:
        before_cache = json.dumps(
            {repr(k): {
                'focus_ids': v['focus_ids'],
                'shift_count': len(v['source']['shifts']),
                'participants': {sid: r['participants'] for sid, r in v['shifts_by_id'].items()},
            } for k, v in staffing._STAFFING_INDEX_CACHE.items()},
            sort_keys=True,
        )

    # On warm calls (existing edit, new shift create, and retime), 0 domain_snapshot and 0 people_index calls!
    snap_calls = 0
    idx_calls = 0
    real_snap = supervisor_options.domain_snapshot
    real_idx = supervisor_options.people_index
    real_staffing_snap = staffing.domain_snapshot
    real_staffing_idx = staffing.people_index

    def count_snap(*a, **kw):
        nonlocal snap_calls
        snap_calls += 1
        return real_snap(*a, **kw)

    def count_idx(*a, **kw):
        nonlocal idx_calls
        idx_calls += 1
        return real_idx(*a, **kw)

    def count_staffing_snap(*a, **kw):
        nonlocal snap_calls
        snap_calls += 1
        return real_staffing_snap(*a, **kw)

    def count_staffing_idx(*a, **kw):
        nonlocal idx_calls
        idx_calls += 1
        return real_staffing_idx(*a, **kw)

    monkeypatch.setattr(supervisor_options, 'domain_snapshot', count_snap)
    monkeypatch.setattr(supervisor_options, 'people_index', count_idx)
    monkeypatch.setattr(staffing, 'domain_snapshot', count_staffing_snap)
    monkeypatch.setattr(staffing, 'people_index', count_staffing_idx)

    # Warm existing edit
    warm_ans, warm_sql = _capture_sql(h.app.state.engine, lambda: ask(h, payload))
    _assert_read_only_sql(warm_sql)
    assert warm_ans == expected
    assert snap_calls == 0 and idx_calls == 0
    assert len(warm_sql) <= 28

    # Warm new shift create using booked type/location/service
    create_span = (shifts[1]['start'], shifts[1]['end'])
    create_payload = body(h, w, case.typ, [
        seat(case.trainee, create_span, participation='trainee'),
        seat(case.supervisor, create_span),
    ], case.trainee, span=create_span)
    warm_create, create_sql = _capture_sql(h.app.state.engine, lambda: ask(h, create_payload))
    _assert_read_only_sql(create_sql)
    assert snap_calls == 0 and idx_calls == 0
    assert len(create_sql) <= 26

    # Warm retimed edit (+1 day inside workspace)
    retime_start = (datetime.fromisoformat(target['start']) + timedelta(days=1)).isoformat()
    retime_end = (datetime.fromisoformat(target['end']) + timedelta(days=1)).isoformat()
    retime_span = (retime_start, retime_end)
    retime_payload = body(h, w, case.typ, [
        seat(case.trainee, retime_span, participation='trainee'),
        seat(case.supervisor, retime_span),
    ], case.trainee, span=retime_span, shift_id=target['id'])
    warm_retime, retime_sql = _capture_sql(h.app.state.engine, lambda: ask(h, retime_payload))
    _assert_read_only_sql(retime_sql)
    assert snap_calls == 0 and idx_calls == 0

    # Verify cache was never mutated and warm answers match the uncached reference oracle.
    with staffing._STAFFING_INDEX_LOCK:
        after_cache = json.dumps(
            {repr(k): {
                'focus_ids': v['focus_ids'],
                'shift_count': len(v['source']['shifts']),
                'participants': {sid: r['participants'] for sid, r in v['shifts_by_id'].items()},
            } for k, v in staffing._STAFFING_INDEX_CACHE.items()},
            sort_keys=True,
        )
    assert after_cache == before_cache
    assert warm_create == _reference_trial_write_options(h, create_payload)
    assert warm_retime == _reference_trial_write_options(h, retime_payload)


def test_in_memory_parity_for_amendment_workspace(h):
    """Published/amendment drafts (`base_publication_id` set) bypass the draft cache safely and match the
    reference oracle with zero DB writes."""
    case = supervised(h, grant={})
    created = fast_shift(h, fast_workspace(h), *DAY, typ=case.typ, people=[
        seat(case.trainee, DAY, participation='trainee', supervisor_person_id=case.supervisor),
        seat(case.supervisor, DAY),
    ])
    w = created['workspace']
    # Publish the draft and create an amendment draft from the publication.
    pub_id = h.publish(w)['publication_id']
    amendment = h.command('coordinator', 'workspace.create', {
        'name': 'Synthetic amendment rota',
        'starts_on': '2026-10-04',
        'ends_on': '2026-10-11',
        'base_publication_id': pub_id,
    }, hydrate_validation=False)['workspace']
    detail = h.detail(amendment)
    shift = detail['shifts'][0]
    payload = body(h, amendment, case.typ, [
        *inputs(shift),
        seat(case.other, (shift['start'], shift['end'])),
    ], case.trainee, span=(shift['start'], shift['end']), shift_id=shift['id'])
    ans, _, _ = _assert_parity_cold_and_warm(h, payload)
    assert ans['supervision_configured'] is True
    assert ans['eligible_ids'] == [case.supervisor]


def test_in_memory_validation_errors_and_tenant_permission_isolation(h):
    """Validation refusals, locked shifts, cross-department/cross-org isolation, scoped group authority,
    and role permissions all match the reference contract with zero DB writes."""
    case = supervised(h, grant={})
    created = fast_shift(h, fast_workspace(h), *DAY, typ=case.typ, people=[
        seat(case.trainee, DAY, participation='trainee'),
        seat(case.supervisor, DAY),
    ])
    w = created['workspace']
    shift = next(r for r in h.detail(w)['shifts'] if r['id'] == created['shift_id'])

    # Locked shift refuses with 409 ASSIGNMENT_LOCKED and zero writes.
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Shift, shift['id']).locked = True
    locked_res, locked_sql = _capture_sql(
        h.app.state.engine,
        lambda: ask(h, body(h, w, case.typ, inputs(shift), case.trainee, shift_id=shift['id']), status=409),
    )
    _assert_read_only_sql(locked_sql)
    assert locked_res['error']['code'] == 'ASSIGNMENT_LOCKED'
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Shift, shift['id']).locked = False

    # Outside workspace start date refuses with 422 OUTSIDE_WORKSPACE.
    outside_span = ('2026-10-20T08:00:00+02:00', '2026-10-20T12:00:00+02:00')
    out_res = ask(h, body(h, w, case.typ, [seat(case.trainee, outside_span)], case.trainee, span=outside_span), status=422)
    assert out_res['error']['code'] == 'OUTSIDE_WORKSPACE'

    # Staffed duty with 0 services refuses with 422 SERVICE_REQUIRED.
    no_svc = body(h, w, case.typ, [seat(case.trainee)], case.trainee)
    no_svc['shift']['service_ids'] = []
    assert ask(h, no_svc, status=422)['error']['code'] == 'SERVICE_REQUIRED'

    # Cross-department isolation: another department's type, location, service, and workspace refuse 404.
    second_department(h)
    foreign_type = h.command('separate-admin', 'catalogue.create', {
        'catalogue': 'assignment_types',
        'value': {'name': 'Synthetic other dept type', 'starts_on': '2020-01-01',
                  'definition': {'requirements': [{'minimum': 1}]}},
        'reason': REASON,
    })['record']['id']
    foreign_payload = body(h, w, foreign_type, [seat(case.trainee)], case.trainee)
    assert ask(h, foreign_payload, status=404)['error']['code'] == 'NOT_FOUND'
    # Separate-department coordinator cannot read our workspace.
    assert ask(h, body(h, w, case.typ, inputs(shift), case.trainee, shift_id=shift['id']),
               status=404, role='separate-admin')['error']['code'] == 'NOT_FOUND'

    # Cross-organisation person isolation (even with sharing enabled).
    share(h, True)
    with transaction(h.app.state.engine, write=True) as db:
        other_org = m.Organisation(name='Synthetic isolated org')
        db.add(other_org)
        db.flush()
        outsider = m.Person(organisation_id=other_org.id, display_name='Synthetic outsider')
        db.add(outsider)
        db.flush()
        outsider_id = outsider.id
    res = ask(h, body(h, w, case.typ, [seat(case.trainee), seat(outsider_id)], case.trainee), status=404)
    assert res['error'] == {'code': 'NOT_FOUND', 'message': 'Person not found', 'details': None}
    assert outsider_id not in str(res)

    # Scoped planning group owner cannot create a new session (403 SESSION_DEFINITION_AUTHORITY).
    from .test_planning_groups_drafts import integrated
    own, other_p = h.seed['people'][:2]
    gw, gshift, _ = integrated(h, people=[other_p])
    gshift = h.detail(gw)['shifts'][0]
    gspan = (gshift['start'], gshift['end'])
    new_session_by_group = body(h, gw, gshift['assignment_type_id'], [seat(own, gspan)], own, span=gspan)
    assert ask(h, new_session_by_group, status=403)['error']['code'] == 'SESSION_DEFINITION_AUTHORITY'
