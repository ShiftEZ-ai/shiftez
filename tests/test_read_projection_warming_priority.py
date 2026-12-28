"""Warming prioritizes today's published rota, then recently active drafts, then older unarchived rotas."""
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import and_, select
from sqlalchemy.dialects import postgresql

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import read_projection_warming as warming, rota_summary
from tests.clock_support import freeze_clock
from tests.test_fix_list_performance import backend  # noqa: F401
from tests.test_series_overlap_schedule import publish_synthetic_rows


def _observe_warm_order(monkeypatch):
    original = rota_summary.summary_check
    seen = []

    def observed(db, workspace, *, current_fingerprint):
        seen.append(workspace.id)
        return original(db, workspace, current_fingerprint=current_fingerprint)

    monkeypatch.setattr(rota_summary, 'summary_check', observed)
    return seen


def _invalidate_org(engine, organisation_id):
    with transaction(engine, write=True) as db:
        db.get(m.Organisation, organisation_id).input_revision += 1


def test_warm_one_and_warm_all_prioritize_current_published_then_recent_drafts_then_older_rotas(backend, monkeypatch):
    h = backend
    engine = h.app.state.engine
    clock = [datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)]
    freeze_clock(monkeypatch, lambda: clock[0])

    # Create two rotas and assign the higher UUID to today's published rota so ID order would get this wrong.
    pair = sorted([
        h.workspace('Candidate A', '2026-04-01', '2026-05-01'),
        h.workspace('Candidate B', '2026-04-01', '2026-05-01'),
    ], key=lambda w: w['id'])
    older_published, current_published = pair[0], pair[1]
    assert current_published['id'] > older_published['id']

    with transaction(engine, write=True) as db:
        row = db.get(m.Workspace, current_published['id'])
        row.starts_on, row.ends_on = date(2026, 6, 1), date(2026, 7, 1)

    clock[0] += timedelta(minutes=1)
    publish_synthetic_rows(h, older_published, sequence=1)

    clock[0] += timedelta(minutes=1)
    publish_synthetic_rows(h, current_published, sequence=2)

    # Older draft is created AFTER recent_draft, then recent_draft is edited later via a shift (ChangeSet).
    clock[0] += timedelta(minutes=1)
    recent_draft = h.workspace('Recently edited draft', '2026-07-01', '2026-08-01')

    clock[0] += timedelta(minutes=1)
    older_draft = h.workspace('Older open draft', '2026-07-01', '2026-08-01')

    clock[0] += timedelta(minutes=5)
    h.shift(recent_draft, '2026-07-02T08:00:00Z', '2026-07-02T16:00:00Z')

    # Archived workspaces must remain strictly excluded.
    clock[0] += timedelta(minutes=1)
    archived_draft = h.workspace('Archived draft', '2026-07-01', '2026-08-01')
    with transaction(engine, write=True) as db:
        db.get(m.Workspace, archived_draft['id']).archived_at = clock[0]

    expected = [
        current_published['id'],  # Tier 1: today's current published rota (even with higher Workspace.id)
        recent_draft['id'],       # Tier 2: most recently edited open draft
        older_draft['id'],        # Tier 2: older open draft
        older_published['id'],    # Tier 3: older unarchived rota last
    ]

    # Sequential warm_one calls must follow exact priority order and skip archived workspaces.
    _invalidate_org(engine, h.seed['organisation_id'])
    seen = _observe_warm_order(monkeypatch)
    for _ in expected:
        assert warming.warm_one(engine)
    assert not warming.warm_one(engine)
    assert seen == expected
    assert archived_draft['id'] not in seen

    # warm_all drains in the exact same order after a subsequent invalidation.
    _invalidate_org(engine, h.seed['organisation_id'])
    seen.clear()
    assert warming.warm_all(engine) == len(expected)
    assert seen == expected
    assert warming.warm_all(engine) == 0


def test_replaced_published_rota_drops_out_of_tier_one(backend, monkeypatch):
    h = backend
    engine = h.app.state.engine
    clock = [datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)]
    freeze_clock(monkeypatch, lambda: clock[0])

    replaced = h.workspace('Replaced rota', '2026-06-01', '2026-07-01')
    publish_synthetic_rows(h, replaced, sequence=1)

    clock[0] += timedelta(minutes=1)
    with transaction(engine, write=True) as db:
        pub = db.scalar(select(m.Publication).where(m.Publication.workspace_id == replaced['id']))
        pub.effective_until = date(2026, 6, 15)
    replacement = h.workspace('Replacement rota', '2026-06-15', '2026-07-01')
    publish_synthetic_rows(h, replacement, sequence=2)

    clock[0] += timedelta(minutes=1)
    active_draft = h.workspace('Active draft', '2026-07-01', '2026-08-01')

    _invalidate_org(engine, h.seed['organisation_id'])
    seen = _observe_warm_order(monkeypatch)
    assert warming.warm_all(engine) == 3
    assert seen == [replacement['id'], active_draft['id'], replaced['id']]


def test_warm_priority_respects_organisation_timezone_and_isolation(backend, monkeypatch):
    h = backend
    engine = h.app.state.engine
    # 2026-06-14 22:00 UTC is 2026-06-15 01:00 in Asia/Riyadh (UTC+3), still 2026-06-14 in UTC.
    clock = [datetime(2026, 6, 14, 22, 0, tzinfo=timezone.utc)]
    freeze_clock(monkeypatch, lambda: clock[0])

    # Org 1 (UTC, today = 2026-06-14): rota starting 2026-06-15 is still future (Tier 3), behind its open draft.
    with transaction(engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = 'UTC'
    org1_future_pub = h.workspace('Org1 tomorrow pub', '2026-06-15', '2026-07-01')
    publish_synthetic_rows(h, org1_future_pub, sequence=1)
    clock[0] += timedelta(minutes=1)
    org1_draft = h.workspace('Org1 draft', '2026-07-01', '2026-08-01')

    # Org 2 (Asia/Riyadh, today = 2026-06-15): rota starting 2026-06-15 IS today's published rota (Tier 1).
    with transaction(engine, write=True) as db:
        org2 = m.Organisation(id=m.uid(), name='Riyadh synthetic org', timezone='Asia/Riyadh')
        db.add(org2)
        db.flush()
        dept2 = m.Department(id=m.uid(), organisation_id=org2.id, name='Riyadh synthetic dept')
        db.add(dept2)
        db.flush()
        actor2 = h.seed['identities']['coordinator']
        org2_today_pub = m.Workspace(
            id=m.uid(), department_id=dept2.id, name='Org2 today pub',
            starts_on=date(2026, 6, 15), ends_on=date(2026, 7, 1), status='published',
            created_by=actor2, last_edited_by=actor2, created_at=clock[0],
        )
        org2_draft = m.Workspace(
            id=m.uid(), department_id=dept2.id, name='Org2 draft',
            starts_on=date(2026, 7, 1), ends_on=date(2026, 8, 1), status='draft',
            created_by=actor2, last_edited_by=actor2, created_at=clock[0] + timedelta(minutes=1),
        )
        db.add_all([org2_today_pub, org2_draft])
        db.flush()
        validation = db.get(m.Workspace, org1_future_pub['id']).validation
        db.add(m.Publication(
            workspace_id=org2_today_pub.id, department_id=dept2.id, sequence=1,
            starts_on=org2_today_pub.starts_on, ends_on=org2_today_pub.ends_on, current=True,
            published_by=actor2, snapshot={}, validation=validation, fingerprint='0' * 64,
            created_at=clock[0],
        ))
        org2_id, org2_pub_id, org2_draft_id = org2.id, org2_today_pub.id, org2_draft.id

    _invalidate_org(engine, h.seed['organisation_id'])
    seen = _observe_warm_order(monkeypatch)
    assert warming.warm_all(engine) == 4
    org1_order = [wid for wid in seen if wid in {org1_future_pub['id'], org1_draft['id']}]
    org2_order = [wid for wid in seen if wid in {org2_pub_id, org2_draft_id}]
    assert org1_order == [org1_draft['id'], org1_future_pub['id']]
    assert org2_order == [org2_pub_id, org2_draft_id]

    # Verify each organisation's workspaces only exist and warm within their own organisation scope.
    with transaction(engine) as db:
        rows = db.execute(select(m.Workspace.id, m.Department.organisation_id).join(m.Department)).all()
        by_id = dict(rows)
    assert by_id[org1_draft['id']] == h.seed['organisation_id']
    assert by_id[org2_pub_id] == org2_id


def test_warm_priority_compiles_for_postgresql_dialect():
    W, P = m.Workspace, m.Publication
    query = (
        select(W.id)
        .outerjoin(P, and_(P.workspace_id == W.id, P.current.is_(True)))
        .order_by(*warming._warm_priority(date(2026, 6, 15)))
        .limit(1)
    )
    compiled = str(query.compile(dialect=postgresql.dialect())).lower()
    assert 'order by case when' in compiled
    assert 'coalesce(publications.effective_until, publications.ends_on)' in compiled
    assert 'from change_sets' in compiled
    assert 'coalesce(publications.created_at, workspaces.submitted_at,' in compiled
    assert 'desc, workspaces.id' in compiled
