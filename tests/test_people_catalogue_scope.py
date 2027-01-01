"""People catalogue scope, conditional reads and the organisation read audit."""
from datetime import date, datetime, timezone

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from .clock_support import freeze_clock
from .governance_support import identity


ACTIVE = '/api/catalogues?include=people'
DEPARTMENT = ACTIVE + '&people_scope=department'
ORGANISATION = ACTIVE + '&people_scope=organisation'


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_people_catalogue_scopes_are_distinct_and_organisation_reads_are_audited(h, monkeypatch):
    day = date(2026, 10, 6)
    freeze_clock(monkeypatch, datetime(2026, 10, 6, 12, tzinfo=timezone.utc))
    organisation, department, rank = (h.seed[key] for key in ('organisation_id', 'department_id', 'category'))
    unranked = h.configure('people', {'display_name': 'Unranked staff'})['record']['id']
    withdrawn = h.configure('people', {'display_name': 'Withdrawn member'})['record']['id']
    with transaction(h.app.state.engine, write=True) as db:
        sibling = m.Department(organisation_id=organisation, name='Sibling department')
        outside = m.Organisation(name='Other synthetic organisation', timezone='UTC')
        db.add_all([sibling, outside])
        db.flush()
        sibling_rank = m.Category(department_id=sibling.id, name='Sibling rank', starts_on=date(2020, 1, 1))
        people = {label: m.Person(organisation_id=organisation, display_name=label) for label in (
            'Sibling member', 'Inactive staff', 'Upcoming member', 'Ended member', 'Current member',
            'Leaves before start')}
        people['Inactive staff'].active = False
        people['Leaves before start'].active = False
        people['Leaves before start'].inactive_from = date(2026, 10, 7)
        unrelated = m.Person(organisation_id=outside.id, display_name='Other organisation member')
        db.add_all([*people.values(), unrelated, sibling_rank])
        db.flush()
        db.add_all([
            m.Membership(department_id=sibling.id, category_id=sibling_rank.id, person_id=people['Sibling member'].id,
                         starts_on=day),
            m.Membership(department_id=sibling.id, category_id=sibling_rank.id, person_id=people['Sibling member'].id,
                         starts_on=date(2026, 10, 7)),
            m.Membership(department_id=department, category_id=rank, person_id=people['Inactive staff'].id,
                         starts_on=date(2026, 10, 1)),
            m.Membership(department_id=department, category_id=rank, person_id=people['Inactive staff'].id,
                         starts_on=date(2026, 10, 7)),
            m.Membership(department_id=department, category_id=rank, person_id=people['Upcoming member'].id,
                         starts_on=date(2026, 10, 7)),
            m.Membership(department_id=department, category_id=rank, person_id=people['Leaves before start'].id,
                         starts_on=date(2026, 10, 8)),
            m.Membership(department_id=department, category_id=rank, person_id=people['Ended member'].id,
                         starts_on=date(2026, 10, 1), ends_on=day),
            m.Membership(department_id=department, category_id=rank, person_id=withdrawn,
                         starts_on=day, withdrawn=True),
            m.Membership(department_id=department, category_id=rank, person_id=withdrawn,
                         starts_on=date(2026, 10, 7), withdrawn=True),
            m.Membership(department_id=department, category_id=rank, person_id=people['Current member'].id,
                         starts_on=day),
        ])
        ids = {label: person.id for label, person in people.items()}
        sibling_id = sibling.id
    identity(h, 'sibling_admin', ['admin'], department=sibling_id)

    def ids_in(reply):
        return {row['id'] for row in reply['people']}

    client = h.client('admin')
    assert h.get('admin', '/api/me')['person_id'] is None
    managed = client.get(DEPARTMENT)
    assert managed.status_code == 200
    expected_active = {*h.seed['people'], ids['Current member']}
    all_people = {*h.seed['people'], *ids.values(), unranked, withdrawn}
    assert ids_in(managed.json()) == all_people - {ids['Sibling member']}
    default = client.get(ACTIVE + '&known=' + managed.json()['_versions']['people'],
                         headers={'If-None-Match': managed.headers['etag']})
    assert default.status_code == 200
    assert ids_in(default.json()) == expected_active
    assert default.json()['_versions']['people'] != managed.json()['_versions']['people']
    assert ids_in(h.get('sibling_admin', ACTIVE)) == {ids['Sibling member']}
    identity(h, 'programme_lead', ['programme_lead'])
    # Reviewer pickers add upcoming starters only: never inactive, withdrawn, ended, unaffiliated or sibling people.
    for role in ('approver', 'auditor', 'credentialer', 'programme_lead'):
        assert ids_in(h.get(role, ACTIVE)) == expected_active | {ids['Upcoming member']}, role
    for role in ('admin', 'coordinator'):
        assert ids_in(h.get(role, ACTIVE)) == expected_active, role
    assert h.get('approver', DEPARTMENT, status=403)['error']['code'] == 'FORBIDDEN'
    assert h.get('admin', ORGANISATION, status=403)['error']['code'] == 'FORBIDDEN'
    assert h.get('auditor', ORGANISATION, status=403)['error']['code'] == 'FORBIDDEN'
    h.get('admin', ACTIVE + '&people_scope=unknown', status=422)
    for extra in ('&include=memberships', '&counts_only=true'):
        assert h.get('operator', ORGANISATION + extra, status=422)['error']['code'] == 'PEOPLE_SCOPE'

    operator = h.client('operator')
    traces = {}
    agent = 'Synthetic catalogue client ' + 'x' * 300
    for trace in ('catalogue-first', 'catalogue-repeat'):
        result = operator.get(ORGANISATION, headers={
            'If-None-Match': '*', 'X-Trace-ID': trace, 'User-Agent': agent,
            'X-Correlation-ID': 'client-supplied', 'X-Forwarded-For': '192.0.2.1',
        })
        assert result.status_code == 200
        assert result.headers['cache-control'] == 'private, no-store'
        assert set(result.json()) == {'people'}
        assert ids_in(result.json()) == all_people
        correlation = result.headers['x-correlation-id']
        assert correlation != 'client-supplied'
        traces[correlation] = trace
    with transaction(h.app.state.engine) as db:
        events = list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'person.organisation_read')))
        assert len(events) == len(traces) == 2
        assert {event.correlation_id: event.trace_id for event in events} == traces
        for event in events:
            assert (event.actor_id, event.department_id, event.target_id) == (
                h.seed['identities']['operator'], department, organisation)
            assert (event.organisation_id, event.target_type) == (organisation, 'organisation')
            assert (event.outcome, event.schema_version) == ('success', 1)
            assert event.request_id == event.correlation_id
            assert (event.ip_address, event.user_agent) == ('testclient', agent[:300])
            assert event.impersonator_id is None and event.support_grant_id is None
            assert event.before_summary is None and event.after_summary is None
            assert event.reason == 'Organisation people catalogue read'
            assert event.detail == {'count': len(all_people)}


def test_organisation_people_are_withheld_if_the_audit_write_fails(h):
    def fail_insert(_mapper, _connection, row):
        if row.action == 'person.organisation_read':
            raise RuntimeError('Synthetic audit failure')

    operator = h.client('operator')
    sa_event.listen(m.AuditEvent, 'after_insert', fail_insert)
    try:
        result = operator.get(ORGANISATION)
    finally:
        sa_event.remove(m.AuditEvent, 'after_insert', fail_insert)
    assert result.status_code == 500
    assert result.json()['error']['code'] == 'INTERNAL_ERROR'
    assert 'people' not in result.json()
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == 'person.organisation_read')) is None


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_upcoming_starters_replace_a_reviewer_picker_cached_before_they_were_listed(h, monkeypatch):
    """A tag from the previous catalogue validator, with the same revisions, must not answer 304."""
    from apps.api.services import conditional_reads
    freeze_clock(monkeypatch, datetime(2026, 10, 6, 12, tzinfo=timezone.utc))
    with transaction(h.app.state.engine, write=True) as db:
        starter = m.Person(organisation_id=h.seed['organisation_id'], display_name='Upcoming member')
        db.add(starter)
        db.flush()
        db.add(m.Membership(department_id=h.seed['department_id'], category_id=h.seed['category'],
                            person_id=starter.id, starts_on=date(2026, 10, 7)))
        starter_id = starter.id
    real_tag = conditional_reads.revision_etag

    def previous_validator(kind, *values):
        return real_tag('catalogues-v5' if kind == 'catalogues-v6' else kind, *values)

    monkeypatch.setattr(conditional_reads, 'revision_etag', previous_validator)
    client = h.client('credentialer')
    cached = client.get(ACTIVE)
    monkeypatch.setattr(conditional_reads, 'revision_etag', real_tag)
    assert cached.status_code == 200
    refreshed = client.get(ACTIVE, headers={'If-None-Match': cached.headers['etag']})
    assert refreshed.status_code == 200
    assert refreshed.headers['etag'] != cached.headers['etag']
    assert starter_id in {row['id'] for row in refreshed.json()['people']}
    unchanged = client.get(ACTIVE, headers={'If-None-Match': refreshed.headers['etag']})
    assert unchanged.status_code == 304 and not unchanged.content
