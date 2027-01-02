"""Cover discovery across departments in one organisation, before any delivery decisions."""
from datetime import UTC, datetime, timedelta

import pytest

from apps.api import models as m
from apps.api.db import organisation_engine, transaction
from apps.api.services import published_cover_alerts
from apps.worker import cover_alerts, main as worker
from packages.domain.validation import check_contracts
from .test_publication_facts import statements

NOW = datetime(2026, 10, 24, 23, 30, tzinfo=UTC)
HOUR = timedelta(hours=1)


def issued(db, actor, department, days_back, start):
    period = dict(department_id=department, starts_on=NOW.date() - timedelta(days=days_back),
                  ends_on=NOW.date() + timedelta(days=4))
    common = dict(department_id=department, starts_on=period['starts_on'], name=department)
    db.add_all([m.LocationType(id=department, **common), m.AssignmentType(id=department, definition={}, **common)])
    db.flush()
    db.add(m.Location(id=department, location_type_id=department, **common))
    workspace = m.Workspace(id=department, name=department, created_by=actor, last_edited_by=actor, **period)
    db.add(workspace)
    db.flush()
    db.add(m.Shift(id=department, workspace_id=department, location_id=department, assignment_type_id=department,
                   lineage_id='shared', start=start, end=start + HOUR, type_revision=1, type_snapshot={}))
    db.flush()
    workspace.status = 'published'
    db.flush()
    db.add(m.Publication(id=department, workspace_id=department, sequence=1, snapshot={},
                         validation={'contracts': check_contracts()},
                         published_by=actor, fingerprint='synthetic', created_at=start - 24 * HOUR, **period))


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_due_checks_keep_department_and_lead_order_and_skip_settled_publications(h):
    engine, org = h.app.state.engine, h.seed['organisation_id']
    bound = organisation_engine(engine, org)
    with transaction(bound, write=True) as db:
        db.get(m.Organisation, org).timezone = 'Europe/Berlin'
        db.get(m.Department, h.seed['department_id']).cover_alert_lead_hours = [24, 2]
        for i, name in enumerate(('east', 'west', 'yard')):
            db.add(m.Department(id=name, name=name, organisation_id=org, cover_alert_lead_hours=[24, 2]))
            db.flush()
            # Later departments have earlier publications. The first duty falls in the repeated hour.
            issued(db, h.seed['identities']['admin'], name, i, NOW + (2 if i == 0 else 24) * HOUR)

    def expected(name, hours, start, day):
        return dict(department_id=name, event_key=f'{published_cover_alerts.KIND}:{name}:shared:{hours}',
                    next_attempt_at=NOW, publication_id=name, shift_id=name, lead_hours=hours,
                    duty_start=start.isoformat(), duty_date=day)

    due = [expected('east', hours, NOW + 2 * HOUR, '2026-10-25') for hours in (24, 2)]
    due += [expected(name, 24, NOW + 24 * HOUR, '2026-10-26') for name in ('west', 'yard')]
    before = NOW - timedelta(seconds=1)
    assert worker.due_cover_checks(engine, before, 10) == {org: [{**due[0], 'next_attempt_at': before}]}
    assert worker.due_cover_checks(engine, NOW, 1) == {org: due[:1]}
    assert worker.due_cover_checks(engine, NOW, 3) == {org: due[:3]}
    with transaction(bound, write=True) as db:
        # A lead change in the middle must neither reorder the others nor borrow their longer window.
        db.get(m.Department, 'west').cover_alert_lead_hours = [2]
        db.flush()
        assert cover_alerts.due_checks(db, org, NOW, 10) == [*due[:2], due[3]]
        db.get(m.Department, 'west').cover_alert_lead_hours = [24, 2]
        cover_alerts.enqueue(db, due[:1])
    assert worker.due_cover_checks(engine, NOW, 10) == {org: due[1:]}
    with transaction(bound, write=True) as db:
        cover_alerts.enqueue(db, due)
    with transaction(bound) as db:
        db.connection()  # Set PostgreSQL's organisation context before counting discovery reads.
        with statements(engine) as reads:
            assert cover_alerts.due_checks(db, org, NOW, 10) == []
    assert len(reads) == 2  # Departments, then their current publications with a possible unchecked duty.
