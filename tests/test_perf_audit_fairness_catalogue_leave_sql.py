"""SQL-count and response-parity regressions for audit log, fairness, catalogues, settings history, and leave reads."""
from contextlib import contextmanager
from datetime import date, datetime, timezone
import json

from sqlalchemy import event, select

from apps.api import models as m
from apps.api.auth import authenticate
from apps.api.db import transaction
from apps.api.serialization import record
from apps.api.services import (
    audit_log, catalogue, contacts, fairness, leave_balances, leave_types,
    people as people_service, person_fairness, policies as policies_service,
    settings_history, tags as tags_service,
)

FIRST, LAST = date(2026, 10, 1), date(2026, 11, 1)


@contextmanager
def capture_selects(engine):
    seen = []

    def before_exec(_conn, _cursor, statement, *_args):
        normalized = ' '.join(statement.split())
        if normalized.upper().startswith(('SELECT', 'WITH')):
            seen.append(normalized)

    event.listen(engine, 'before_cursor_execute', before_exec)
    try:
        yield seen
    finally:
        event.remove(engine, 'before_cursor_execute', before_exec)


def actor_for(h, db, role='admin'):
    return authenticate(db, h.client(role).cookies['rota_session'])


def test_audit_log_subjects_and_displayed_reason_batch_sql_with_parity(h):
    h.client('admin')
    with transaction(h.app.state.engine) as db:
        actor = actor_for(h, db, 'admin')
        membership = db.scalar(select(m.Membership).where(m.Membership.department_id == actor.department_id).limit(1))
        eligibility = db.scalar(select(m.Eligibility).where(m.Eligibility.department_id == actor.department_id).limit(1))
        role_binding = db.scalar(select(m.RoleBinding).where(m.RoleBinding.department_id == actor.department_id).limit(1))
        policy = db.scalar(select(m.Policy).where(m.Policy.department_id == actor.department_id).limit(1))
        assert membership and eligibility and role_binding and policy

        base = select(m.AuditEvent).where(m.AuditEvent.department_id == actor.department_id).limit(20)
        with capture_selects(h.app.state.engine) as stmts:
            query, reason = audit_log.with_displayed_reason(db, actor, base)
            db.execute(query.add_columns(reason)).all()
        assert len(stmts) == 2 and all('json_each' not in s.lower() for s in stmts)

        events = [
            {'id': 'ev-mem', 'kind': 'membership', 'action': 'membership.create', 'target_id': membership.id,
             'actor_id': actor.identity_id, 'detail': {}, 'count': 1},
            {'id': 'ev-elig', 'kind': 'eligibility', 'action': 'eligibility.create', 'target_id': eligibility.id,
             'actor_id': actor.identity_id, 'detail': {}, 'count': 1},
            {'id': 'ev-role', 'kind': 'role', 'action': 'role.grant', 'target_id': role_binding.id,
             'actor_id': actor.identity_id, 'detail': {}, 'count': 1},
            {'id': 'ev-acct', 'kind': 'account', 'action': 'account.invite', 'target_id': actor.identity_id,
             'actor_id': actor.identity_id, 'detail': {}, 'count': 1},
            {'id': 'ev-rule', 'kind': 'policy', 'action': 'policy.activate', 'target_id': policy.id,
             'actor_id': actor.identity_id, 'detail': {}, 'count': 1},
        ]
        with capture_selects(h.app.state.engine) as stmts:
            projected = audit_log.subjects(db, actor.department_id, events)
        assert len(stmts) <= 5, stmts
        by_id = {row['id']: row for row in projected}
        assert ': ' in by_id['ev-mem']['target_label'] and ': ' in by_id['ev-elig']['target_label']
        assert ' to ' in by_id['ev-role']['target_label'] and by_id['ev-acct']['target_label']
        assert all(row.get('summary') for row in projected)


def test_empty_distribution_omits_period_sql_until_an_audience_is_selected(h):
    client = h.client('coordinator')
    url = f'/api/fairness/distribution?metric=overtime_hours&starts_on={FIRST}&ends_on={LAST}'
    with fairness._fairness_cache_lock:
        fairness._department_data_cache.clear()
    with capture_selects(h.app.state.engine) as empty_reads:
        response = client.get(url)
    assert response.status_code == 200
    assert response.json() == {
        'metric': 'overtime_hours', 'unit': 'overtime h', 'starts_on': str(FIRST), 'ends_on': str(LAST),
        'people': [], 'basis': 'reference_offered', 'share_by': 'offered', 'months': {}, 'group_kind': None, 'groups': []}
    assert empty_reads and not any('FROM eligibilities' in sql for sql in empty_reads)
    assert client.get(url, headers={'If-None-Match': response.headers['etag']}).status_code == 304

    person = h.seed['people'][0]
    who = {'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [person]}]}
    with capture_selects(h.app.state.engine) as selected_reads:
        selected = client.get(url + '&who=' + json.dumps(who))
    assert selected.status_code == 200
    assert any('FROM eligibilities' in sql for sql in selected_reads)
    [row] = selected.json()['people']
    assert row['person_id'] == person and row['value'] == row['overtime_offered_hours'] == 0


def test_fairness_distribution_exposure_and_person_fairness_sql_bounds(h):
    h.client('coordinator')
    a, b, _ = h.seed['people']
    with fairness._fairness_cache_lock:
        fairness._department_data_cache.clear()
        fairness._eligibility_cache.clear()

    with transaction(h.app.state.engine) as db:
        actor = actor_for(h, db, 'coordinator')
        with capture_selects(h.app.state.engine) as stmts:
            exp = fairness.exposure(db, actor, starts_on=FIRST, ends_on=LAST)
        assert len(stmts) <= 4 and exp['total_rows'] == len(h.seed['people'])

    with fairness._fairness_cache_lock:
        fairness._department_data_cache.clear()
        fairness._eligibility_cache.clear()
    with transaction(h.app.state.engine) as db:
        actor = actor_for(h, db, 'coordinator')
        with capture_selects(h.app.state.engine) as stmts:
            dist = fairness.distribution(db, actor, 'duties', starts_on=FIRST, ends_on=LAST)
        assert len(stmts) <= 3 and dist['people'] == []

    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    w = h.shift(h.workspace(), start=start, end=end,
                people=[{'person_id': a, 'start': start, 'end': end}, {'person_id': b, 'start': start, 'end': end}])['workspace']
    h.publish(w)
    with fairness._fairness_cache_lock:
        fairness._department_data_cache.clear()
        fairness._eligibility_cache.clear()
    with transaction(h.app.state.engine) as db:
        actor = actor_for(h, db, 'coordinator')
        first_dist = fairness.distribution(db, actor, 'duties', starts_on=FIRST, ends_on=LAST)
        with capture_selects(h.app.state.engine) as stmts:
            warm_dist = fairness.distribution(db, actor, 'duties', starts_on=FIRST, ends_on=LAST)
        assert len(stmts) <= 3 and warm_dist == first_dist
        expected_avail = fairness.sums(db, actor.department_id, ['available_days'], FIRST, LAST,
                                       [r['person_id'] for r in warm_dist['people']])
        assert all(row['available_days'] == expected_avail.get(row['person_id'], 0.0) for row in warm_dist['people'])
        with capture_selects(h.app.state.engine) as stmts:
            standing = person_fairness.standing(db, actor, a, starts_on=FIRST, ends_on=LAST)
        assert standing['workspace']['id'] == w['id']
        assert not [s for s in stmts if s.startswith('SELECT workspaces.') and ' JOIN ' not in s]


def test_people_contacts_tags_policies_and_catalogue_batched_sql(h):
    h.client('admin')
    with transaction(h.app.state.engine) as db:
        actor = actor_for(h, db, 'admin')
        person_rows = [record(p) for p in db.scalars(select(m.Person).where(m.Person.organisation_id == actor.organisation_id))]

        with capture_selects(h.app.state.engine) as stmts:
            period = people_service.period_records(db, actor.department_id, FIRST, LAST)
        assert len(stmts) == 1 and set(period) == {
            'memberships', 'eligibilities', 'grants', 'rotation_type_service_grants',
            'rotations', 'programme_memberships'}

        with capture_selects(h.app.state.engine) as stmts:
            current = people_service.current_people(db, actor, FIRST, people={r['id']: r for r in person_rows})
        assert len(stmts) == 1 and current['active_people'] == len(h.seed['people'])

        with capture_selects(h.app.state.engine) as stmts:
            visible = contacts.visible_contacts(db, actor, person_rows)
        assert len(stmts) <= 2 and set(visible) == {r['id'] for r in person_rows}

        tag_rows = list(db.scalars(select(m.Tag).where(m.Tag.department_id == actor.department_id)))
        if not tag_rows:
            tag = m.Tag(department_id=actor.department_id, name='Synthetic Perf Tag', colour='', description='', labels=['people'], active=True)
            db.add(tag)
            db.flush()
            tag_rows = [tag]
        with capture_selects(h.app.state.engine) as stmts:
            used = tags_service.usage(db, actor.department_id, tag_rows)
        assert set(used) == {t.id for t in tag_rows}

        policy_rows = [record(p) for p in db.scalars(select(m.Policy).where(
            m.Policy.department_id == actor.department_id, m.Policy.status != 'retired'))]
        with capture_selects(h.app.state.engine) as stmts:
            versions = policies_service.policy_versions(db, actor, policy_rows)
        assert len(versions) == len(policy_rows) and len(stmts) <= 3

        with capture_selects(h.app.state.engine) as stmts:
            gaps = catalogue.eligibility_gaps(db, actor.department_id)
        assert len(stmts) == 1 and isinstance(gaps, list)

        with capture_selects(h.app.state.engine) as stmts:
            dups = catalogue.duplicate_rank_codes(db, actor)
        assert len(stmts) == 1 and 'categories.description' not in stmts[0] and dups['department_id'] == actor.department_id


def test_settings_history_and_leave_balances_sql_bounds_and_parity(h):
    h.client('admin')
    h.client('staff')
    with transaction(h.app.state.engine) as db:
        actor = actor_for(h, db, 'admin')
        with capture_selects(h.app.state.engine) as stmts:
            empty = settings_history.read(db, actor)
        assert len(stmts) == 1 and empty['entries'] == [] and empty['next_cursor'] is None

    h.command('admin', 'department.display', {'names_default': 'short', 'reason': 'Synthetic settings history benchmark update'},
              target=h.seed['department_id'], revision=1)
    with transaction(h.app.state.engine) as db:
        actor = actor_for(h, db, 'admin')
        with capture_selects(h.app.state.engine) as stmts:
            populated = settings_history.read(db, actor)
        assert len(stmts) <= 6 and populated['entries'] and all(entry.get('actor') for entry in populated['entries'])

    with transaction(h.app.state.engine) as db:
        actor = actor_for(h, db, 'admin')
        with capture_selects(h.app.state.engine) as stmts:
            cfg = leave_balances.settings(db, actor)
        assert len(stmts) == 1 and cfg.revision is None

    annual = h.get('admin', '/api/leave-types')['leave_types'][0]
    h.command('admin', 'department.leave_balance_settings', {
        'configuration': {'year_start_month': 1, 'year_start_day': 1, 'carry_over_days': 5,
                          'allowances': [{'leave_type_id': annual['id'], 'days': 25}]},
        'reason': 'Configure synthetic annual leave allowance',
    }, revision=None)
    with transaction(h.app.state.engine, write=True) as db:
        staff_person = actor_for(h, db, 'staff').person_id
        current_year = m.now().year
        db.add(m.Availability(department_id=h.seed['department_id'], person_id=staff_person, kind='approved_leave',
                              leave_type_id=annual['id'], private_reason='', recorded_by=h.seed['identities']['admin'],
                              start=datetime(current_year, 10, 5, 6, 0, tzinfo=timezone.utc),
                              end=datetime(current_year, 10, 7, 18, 0, tzinfo=timezone.utc)))

    with transaction(h.app.state.engine) as db:
        admin_actor, staff_actor = actor_for(h, db, 'admin'), actor_for(h, db, 'staff')
        with capture_selects(h.app.state.engine) as stmts:
            cfg_after = leave_balances.settings(db, admin_actor)
        assert len(stmts) == 1 and cfg_after.revision == 1
        with capture_selects(h.app.state.engine) as stmts:
            bals = leave_balances.balances(db, staff_actor, staff_person)
        assert len(stmts) <= 2 and len(bals) == 1
        assert (bals[0].leave_type_id, bals[0].allowance_days, bals[0].carried_days, bals[0].used_days, bals[0].remaining_days) == (
            annual['id'], 25, 5, 3, 27)
        with capture_selects(h.app.state.engine) as stmts:
            types_list = leave_types.catalogue(db, admin_actor.department_id, active_only=True)
        assert len(stmts) == 1 and any(lt['id'] == annual['id'] for lt in types_list)
