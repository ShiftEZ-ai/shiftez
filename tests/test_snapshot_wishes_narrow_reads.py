"""Narrow publication and workspace reads in snapshot_wishes (#4827)."""
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, time, timedelta, timezone
import json
import re
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import JSON, Text, cast, event, literal, select, text, update
from sqlalchemy.dialects import postgresql

from apps.api import models as m
from apps.api.db import bind_organisation, transaction
from apps.api.services import wishes
from apps.api.services.schedule import current_publications, in_force_snapshot, until
from packages.domain.validation import check_contracts
from .test_organisation_isolation import OTHER, second_organisation
from .test_organisation_row_security import owned  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401
from .test_standing_wishes import configure, standing

ZONE = 'Etc/GMT-2'
FIRST = date(2026, 10, 4)
LAST = FIRST + timedelta(weeks=4)

# Whole JSON columns selected bare (not inside a SQL JSON operator or strpos cast).
FULL_PUB_SNAPSHOT = re.compile(r'(?:SELECT|,)\s+publications\.snapshot(?: AS \w+)?\s*(?:,|FROM)')
FULL_PUB_VALIDATION = re.compile(r'(?:SELECT|,)\s+publications\.validation(?: AS \w+)?\s*(?:,|FROM)')
FULL_WS_VALIDATION = re.compile(r'(?:SELECT|,)\s+workspaces\.validation(?: AS \w+)?\s*(?:,|FROM)')
FULL_WS_REVIEW = re.compile(r'(?:SELECT|,)\s+workspaces\.review_snapshot(?: AS \w+)?\s*(?:,|FROM)')


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)])
def backend(request):
    return request.getfixturevalue(request.param)


def place(h):
    return SimpleNamespace(
        organisation=h.seed['organisation_id'], department=h.seed['department_id'],
        identity=h.seed['identities']['coordinator'], type=h.seed['type'], location=h.seed['locations'][0],
    )


def as_bytes(value):
    return json.dumps(value, ensure_ascii=False, default=str).encode()


def make_wish(person_id, day, points=2, *, standing_id=None, kind='prefer_off', extra=None):
    iso = day.isoformat()
    row = {
        'id': f'standing:{standing_id}:{iso}' if standing_id else f'wish:{uuid.uuid4()}',
        'person_id': person_id, 'kind': kind, 'points': points,
        'first_day': iso, 'last_day': iso, 'label': 'Überstunden – 研修',
    }
    if standing_id is not None:
        row['standing_wish_id'] = standing_id
    if extra:
        row.update(extra)
    return row


def insert_publication(h, starts, ends, *, sequence, at=None, snapshot=None, status='published',
                       effective_until=None, current=True, validation_extra=None):
    at = at or place(h)
    with transaction(h.app.state.engine, write=True) as db:
        bind_organisation(db, at.organisation)
        workspace = m.Workspace(
            department_id=at.department, name=f'Synthetic pub {sequence}',
            starts_on=starts, ends_on=ends, status=status,
            created_by=at.identity, last_edited_by=at.identity,
        )
        db.add(workspace)
        db.flush()
        payload = {'workspace': {'starts_on': starts.isoformat(), 'ends_on': ends.isoformat()},
                   'timezone': ZONE, 'shifts': []} if snapshot is None else snapshot
        validation = {'contracts': check_contracts(), **(validation_extra or {})}
        pub = m.Publication(
            workspace_id=workspace.id, department_id=at.department, sequence=sequence,
            starts_on=starts, ends_on=ends, current=current, effective_until=effective_until,
            published_by=at.identity, fingerprint='0' * 64, snapshot=payload, validation=validation,
        )
        db.add(pub)
        db.flush()
        return SimpleNamespace(id=pub.id, workspace_id=workspace.id, starts_on=starts, ends_on=ends)


def insert_settled_workspace(h, starts, ends, *, status='submitted', at=None, validation=None,
                             raw_sql_null=False, submitted_at=None):
    at = at or place(h)
    raw_non_dict = not raw_sql_null and validation is not None and not isinstance(validation, dict)
    with transaction(h.app.state.engine, write=True) as db:
        bind_organisation(db, at.organisation)
        workspace = m.Workspace(
            department_id=at.department, name=f'Synthetic {status} {starts}',
            starts_on=starts, ends_on=ends, status=status,
            submitted_at=submitted_at or datetime.combine(starts, time(9), timezone.utc),
            validation=None if (raw_sql_null or raw_non_dict) else validation,
            review_snapshot={'heavy': 'x' * 64},
            created_by=at.identity, last_edited_by=at.identity,
        )
        db.add(workspace)
        db.flush()
        if raw_sql_null:
            db.execute(text('UPDATE workspaces SET validation = NULL WHERE id = :wid'), {'wid': workspace.id})
        elif raw_non_dict:
            raw = json.dumps(validation)
            value = cast(literal(raw, Text), JSON) if db.get_bind().dialect.name == 'postgresql' else literal(raw, Text)
            db.execute(update(m.Workspace).where(m.Workspace.id == workspace.id).values(validation=value))
        return workspace.id


@contextmanager
def recorded_sql(h):
    found = SimpleNamespace(all=[], pub_snapshot=[], pub_validation=[], ws_validation=[], ws_review=[])

    def executed(_connection, _cursor, statement, _parameters, _context, _many):
        found.all.append(statement)
        if FULL_PUB_SNAPSHOT.search(statement):
            found.pub_snapshot.append(statement)
        if FULL_PUB_VALIDATION.search(statement):
            found.pub_validation.append(statement)
        if FULL_WS_VALIDATION.search(statement):
            found.ws_validation.append(statement)
        if FULL_WS_REVIEW.search(statement):
            found.ws_review.append(statement)

    event.listen(h.app.state.engine, 'before_cursor_execute', executed)
    try:
        yield found
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', executed)


def reference_own_publication_wishes(db, workspace):
    """Pre-#4827 full-row publication read, kept as parity reference."""
    pub = db.scalar(select(m.Publication).where(m.Publication.workspace_id == workspace.id))
    if pub and isinstance(pub.snapshot, dict) and 'wishes' in pub.snapshot:
        return True, in_force_snapshot(db, pub)['wishes']
    return pub is not None, None


def reference_issued_reservations(db, department_ids, lo, hi, base_id, replaces_id, replaces_on):
    """Pre-#4827 full-row current publication read, kept as parity reference."""
    found = []
    for pub in current_publications(db, department_ids, lo, hi):
        if base_id and pub.id == base_id:
            continue
        if replaces_id and pub.id == replaces_id:
            pub = SimpleNamespace(
                id=pub.id, snapshot=pub.snapshot, department_id=pub.department_id,
                starts_on=pub.starts_on, ends_on=pub.ends_on,
                effective_until=min(until(pub), replaces_on), created_at=pub.created_at,
            )
        found.append((pub, in_force_snapshot(db, pub).get('wishes', [])))
    return found


def reference_settled_workspace_reservations(db, department_ids, lo, hi):
    """Pre-#4827 full-row Workspace read, kept as parity reference."""
    found = []
    for settled in db.scalars(select(m.Workspace).outerjoin(
        m.Publication, m.Publication.workspace_id == m.Workspace.id,
    ).where(
        m.Workspace.department_id.in_(list(department_ids)), m.Workspace.archived_at.is_(None),
        m.Workspace.status.in_(wishes.SETTLED), m.Publication.id.is_(None),
        m.Workspace.starts_on < hi, m.Workspace.ends_on > lo,
    )):
        if not isinstance(settled.validation, dict) or not isinstance(settled.validation.get('wishes'), list):
            continue
        found.append((SimpleNamespace(
            starts_on=settled.starts_on, ends_on=settled.ends_on, effective_until=None,
            created_at=settled.submitted_at or settled.created_at,
        ), settled.validation['wishes']))
    return found


def run_with_parity(h, monkeypatch, call):
    with transaction(h.app.state.engine) as db, recorded_sql(h) as narrow_sql:
        actual = call(db)
    with transaction(h.app.state.engine) as db, monkeypatch.context() as patch, recorded_sql(h) as ref_sql:
        patch.setattr(wishes, '_own_publication_wishes', reference_own_publication_wishes)
        patch.setattr(wishes, '_issued_reservations', reference_issued_reservations)
        patch.setattr(wishes, '_settled_workspace_reservations', reference_settled_workspace_reservations)
        expected = call(db)
    assert as_bytes(actual) == as_bytes(expected)
    return actual, narrow_sql, ref_sql


def test_published_and_superseded_own_reads_avoid_full_blobs(backend, monkeypatch):
    h, person = backend, backend.seed['people'][0]
    w1 = make_wish(person, FIRST + timedelta(days=1), points=2, standing_id='s1')
    w2 = make_wish(person, FIRST + timedelta(days=5), points=3, standing_id='s1')
    shift_day1 = {
        'id': str(uuid.uuid4()), 'assignment_type_id': h.seed['type'],
        'start': datetime.combine(FIRST + timedelta(days=1), time(8), timezone.utc).isoformat(),
        'end': datetime.combine(FIRST + timedelta(days=1), time(12), timezone.utc).isoformat(),
        'participants': [{'person_id': person,
                          'start': datetime.combine(FIRST + timedelta(days=1), time(8), timezone.utc).isoformat(),
                          'end': datetime.combine(FIRST + timedelta(days=1), time(12), timezone.utc).isoformat()}],
    }

    uncut = insert_publication(h, FIRST, FIRST + timedelta(weeks=1), sequence=201, snapshot={
        'workspace': {'starts_on': FIRST.isoformat(), 'ends_on': (FIRST + timedelta(weeks=1)).isoformat()},
        'timezone': ZONE, 'shifts': [shift_day1], 'wishes': [w1, w2],
    })
    superseded = insert_publication(h, FIRST + timedelta(weeks=1), FIRST + timedelta(weeks=2), sequence=202,
                                    status='superseded', current=False, snapshot={
        'workspace': {'starts_on': (FIRST + timedelta(weeks=1)).isoformat(),
                      'ends_on': (FIRST + timedelta(weeks=2)).isoformat()},
        'timezone': ZONE, 'shifts': [], 'wishes': [],
    })
    cut = insert_publication(h, FIRST + timedelta(weeks=2), FIRST + timedelta(weeks=3), sequence=203,
                             effective_until=FIRST + timedelta(weeks=2, days=3), snapshot={
        'workspace': {'starts_on': (FIRST + timedelta(weeks=2)).isoformat(),
                      'ends_on': (FIRST + timedelta(weeks=3)).isoformat()},
        'timezone': ZONE, 'shifts': [],
        'wishes': [
            make_wish(person, FIRST + timedelta(weeks=2, days=1), points=2, standing_id='s2'),
            make_wish(person, FIRST + timedelta(weeks=2, days=5), points=2, standing_id='s2'),
        ],
    })
    nul_pub = insert_publication(h, FIRST + timedelta(weeks=3), FIRST + timedelta(weeks=4), sequence=204, snapshot={
        'workspace': {'starts_on': (FIRST + timedelta(weeks=3)).isoformat(),
                      'ends_on': (FIRST + timedelta(weeks=4)).isoformat()},
        'timezone': ZONE, 'shifts': [], 'note': 'synthetic\x00note',
        'wishes': [make_wish(person, FIRST + timedelta(weeks=3, days=2), points=4, standing_id='s3')],
    })

    def read_own(workspace_id):
        def _call(db):
            ws = db.get(m.Workspace, workspace_id)
            return wishes.snapshot_wishes(db, [ws.department_id], ws)
        return _call

    # Uncut published: zero full snapshot or validation reads.
    rows, narrow, ref = run_with_parity(h, monkeypatch, read_own(uncut.workspace_id))
    assert len(rows) == 2
    assert not narrow.pub_snapshot and not narrow.pub_validation
    assert len(ref.pub_snapshot) == 1 and len(ref.pub_validation) == 1

    # Superseded with empty wishes list: returns [] immediately, zero full blobs.
    rows, narrow, _ = run_with_parity(h, monkeypatch, read_own(superseded.workspace_id))
    assert rows == []
    assert not narrow.pub_snapshot and not narrow.pub_validation

    # Cut-short publication: retains in_force_snapshot (opens snapshot once) while still deferring validation!
    rows, narrow, ref = run_with_parity(h, monkeypatch, read_own(cut.workspace_id))
    assert [row['first_day'] for row in rows] == [(FIRST + timedelta(weeks=2, days=1)).isoformat()]
    assert len(narrow.pub_snapshot) == 1 and not narrow.pub_validation
    assert len(ref.pub_validation) == 1

    # Escaped NUL in snapshot: SQLite stays narrow; PostgreSQL falls back to snapshot only (validation stays deferred).
    rows, narrow, _ = run_with_parity(h, monkeypatch, read_own(nul_pub.workspace_id))
    assert [row['points'] for row in rows] == [4]
    assert len(narrow.pub_snapshot) == (1 if h.app.state.engine.dialect.name == 'postgresql' else 0)
    assert not narrow.pub_validation


def test_legacy_publication_without_wishes_key_falls_back_to_live_one_offs(backend, monkeypatch):
    h, person = backend, backend.seed['people'][0]
    configure(h, wish_period='month', wish_budget_points=10)
    # Add one live one-off and one standing wish; legacy pre-P6 publications only include one-offs.
    day = (FIRST + timedelta(days=2)).isoformat()
    h.command('coordinator', 'wish.create', {
        'person_id': person, 'kind': 'prefer_off', 'first_day': day, 'last_day': day, 'points': 3,
    })
    standing(h, points=2)
    legacy = insert_publication(h, FIRST, FIRST + timedelta(weeks=1), sequence=210, snapshot={
        'workspace': {'starts_on': FIRST.isoformat(), 'ends_on': (FIRST + timedelta(weeks=1)).isoformat()},
        'timezone': ZONE, 'shifts': [],
    })

    def _call(db):
        ws = db.get(m.Workspace, legacy.workspace_id)
        return wishes.snapshot_wishes(db, [ws.department_id], ws)

    rows, narrow, _ = run_with_parity(h, monkeypatch, _call)
    assert len(rows) == 1 and rows[0]['points'] == 3 and not rows[0].get('standing_wish_id')
    assert not narrow.pub_snapshot and not narrow.pub_validation


def test_submitted_and_approved_workspaces_narrow_validation_and_edge_shapes(backend, monkeypatch):
    h, person = backend, backend.seed['people'][0]
    configure(h, wish_period='month', wish_budget_points=20)
    standing(h, points=2)  # Mondays in October 2026: Oct 5, 12, 19, 26

    # Submitted with wishes -> reserves 3 points and closes Oct 4..11 (Oct 5 standing blocked).
    insert_settled_workspace(
        h, date(2026, 10, 4), date(2026, 10, 11), status='submitted',
        validation={'issues': [{'heavy': 'blob'}], 'wishes': [make_wish(person, date(2026, 10, 6), points=3, standing_id='sub')]},
    )
    # Approved with empty wishes list -> closes Oct 11..15 (Oct 12 standing blocked!) with 0 points.
    insert_settled_workspace(
        h, date(2026, 10, 11), date(2026, 10, 15), status='approved',
        validation={'issues': [], 'wishes': []},
    )
    # Submitted with missing 'wishes', SQL NULL, JSON null, non-dict JSON, non-list 'wishes' -> all skipped safely!
    insert_settled_workspace(h, date(2026, 10, 15), date(2026, 10, 17), status='submitted', validation={'issues': []})
    insert_settled_workspace(h, date(2026, 10, 17), date(2026, 10, 18), status='approved', raw_sql_null=True)
    insert_settled_workspace(h, date(2026, 10, 18), date(2026, 10, 19), status='submitted', validation=None)
    insert_settled_workspace(h, date(2026, 10, 19), date(2026, 10, 20), status='approved', validation=['not', 'a', 'dict'])
    insert_settled_workspace(h, date(2026, 10, 20), date(2026, 10, 21), status='submitted', validation=123)
    insert_settled_workspace(h, date(2026, 10, 21), date(2026, 10, 22), status='approved', validation={'wishes': None})
    insert_settled_workspace(h, date(2026, 10, 22), date(2026, 10, 23), status='submitted', validation={'wishes': 'bad'})

    draft = SimpleNamespace(id=None, department_id=h.seed['department_id'],
                            starts_on=date(2026, 10, 1), ends_on=date(2026, 11, 1))

    def _call(db):
        report = []
        rows = wishes.snapshot_wishes(db, [draft.department_id], draft, person_id=person, report=report)
        return rows, report

    (rows, report), narrow, ref = run_with_parity(h, monkeypatch, _call)
    # Oct 5 and Oct 12 are closed by the two valid settled workspaces; Oct 19 and Oct 26 stay open!
    assert sorted(r['first_day'] for r in rows) == ['2026-10-06', '2026-10-19', '2026-10-26']
    assert report[0]['used'] == 3 + 2 + 2
    assert not narrow.ws_validation and not narrow.ws_review
    assert not narrow.pub_snapshot and not narrow.pub_validation
    assert len(ref.ws_validation) >= 1 and len(ref.ws_review) >= 1


def test_submitted_workspace_escaped_nul_falls_back_safely(backend, monkeypatch):
    h, person = backend, backend.seed['people'][0]
    configure(h, wish_period='month', wish_budget_points=20)
    insert_settled_workspace(
        h, date(2026, 10, 4), date(2026, 10, 11), status='submitted',
        validation={'note': 'synthetic\x00note', 'wishes': [make_wish(person, date(2026, 10, 6), points=5, standing_id='nul')]},
    )
    insert_settled_workspace(
        h, date(2026, 10, 11), date(2026, 10, 18), status='approved',
        validation={'issues': [], 'wishes': [make_wish(person, date(2026, 10, 13), points=4, standing_id='ok')]},
    )
    draft = SimpleNamespace(id=None, department_id=h.seed['department_id'],
                            starts_on=date(2026, 10, 1), ends_on=date(2026, 11, 1))

    def _call(db):
        report = []
        rows = wishes.snapshot_wishes(db, [draft.department_id], draft, person_id=person, report=report)
        return rows, report

    (rows, report), narrow, _ = run_with_parity(h, monkeypatch, _call)
    assert report[0]['used'] == 9
    assert sorted(r['points'] for r in rows) == [4, 5]
    assert len(narrow.ws_validation) == (1 if h.app.state.engine.dialect.name == 'postgresql' else 0)
    assert not narrow.ws_review


def test_empty_live_rows_still_count_published_and_settled_preferences(backend, monkeypatch):
    h, person = backend, backend.seed['people'][0]
    configure(h, wish_period='month', wish_budget_points=20)
    # Zero StaffWish rows exist in the DB!
    with transaction(h.app.state.engine) as db:
        assert db.scalars(select(m.StaffWish)).all() == []

    # Uncut publication, cut-short publication, and approved workspace all carry frozen wishes.
    insert_publication(h, date(2026, 10, 1), date(2026, 10, 8), sequence=301, snapshot={
        'workspace': {'starts_on': '2026-10-01', 'ends_on': '2026-10-08'}, 'timezone': ZONE, 'shifts': [],
        'wishes': [make_wish(person, date(2026, 10, 2), points=3, standing_id='pub-uncut')],
    })
    insert_publication(h, date(2026, 10, 8), date(2026, 10, 15), sequence=302,
                       effective_until=date(2026, 10, 11), snapshot={
        'workspace': {'starts_on': '2026-10-08', 'ends_on': '2026-10-15'}, 'timezone': ZONE, 'shifts': [],
        'wishes': [
            make_wish(person, date(2026, 10, 9), points=2, standing_id='pub-cut'),
            make_wish(person, date(2026, 10, 13), points=4, standing_id='pub-cut'),
        ],
    })
    insert_settled_workspace(
        h, date(2026, 10, 15), date(2026, 10, 22), status='approved',
        validation={'wishes': [make_wish(person, date(2026, 10, 16), points=4)]},
    )

    draft = SimpleNamespace(id=None, department_id=h.seed['department_id'],
                            starts_on=date(2026, 10, 1), ends_on=date(2026, 11, 1))

    def _call(db):
        report = []
        rows = wishes.snapshot_wishes(db, [draft.department_id], draft, person_id=person, report=report)
        return rows, report

    (rows, report), narrow, _ = run_with_parity(h, monkeypatch, _call)
    # 3 (uncut pub) + 2 (cut pub before Oct 11) + 4 (approved workspace one-off) = 9 points!
    assert report[0]['used'] == 9
    assert report[0]['standing_points'] == 5 and report[0]['one_off_points'] == 4
    assert sorted(r['first_day'] for r in rows) == ['2026-10-02', '2026-10-09', '2026-10-16']
    assert len(narrow.pub_snapshot) == 1  # only the cut-short publication
    assert not narrow.pub_validation and not narrow.ws_validation and not narrow.ws_review


def test_cross_organisation_isolation_for_narrow_wish_reads(backend):
    h, person = backend, backend.seed['people'][0]
    configure(h, wish_period='month', wish_budget_points=20)
    with transaction(h.app.state.engine, write=True) as db:
        other = second_organisation(db, None)
    there = SimpleNamespace(
        organisation=other['organisation_id'], department=other['department_id'],
        identity=other['identities'][OTHER + 'coordinator'], type=other['type'], location=other['location'],
    )
    other_pub = insert_publication(h, FIRST, FIRST + timedelta(weeks=1), sequence=401, at=there, snapshot={
        'workspace': {'starts_on': FIRST.isoformat(), 'ends_on': (FIRST + timedelta(weeks=1)).isoformat()},
        'timezone': ZONE, 'shifts': [],
        'wishes': [make_wish(person, FIRST + timedelta(days=1), points=7, standing_id='other-pub')],
    })
    insert_settled_workspace(
        h, FIRST + timedelta(weeks=1), FIRST + timedelta(weeks=2), status='submitted', at=there,
        validation={'wishes': [make_wish(person, FIRST + timedelta(weeks=1, days=1), points=6, standing_id='other-ws')]},
    )

    draft = SimpleNamespace(id=None, department_id=h.seed['department_id'], starts_on=FIRST, ends_on=LAST)
    spoofed_published = SimpleNamespace(
        id=other_pub.workspace_id, department_id=h.seed['department_id'],
        status='published', starts_on=FIRST, ends_on=FIRST + timedelta(weeks=1),
    )
    with transaction(h.app.state.engine) as db:
        report = []
        assert wishes.snapshot_wishes(db, [draft.department_id], draft, person_id=person, report=report) == []
        assert report[0]['used'] == 0
        assert wishes._own_publication_wishes(db, spoofed_published) == (False, None)
        assert wishes._settled_workspace_reservations(db, [draft.department_id], FIRST, LAST) == []


@pytest.mark.postgres
def test_row_security_hides_other_organisations_narrow_wish_reads(pg, owned):  # noqa: F811
    runtime_harness, first, second = owned
    person = pg.seed['people'][0]
    # `owned` already publishes FIRST..FIRST+1w for first's department; seed non-overlapping weeks after it.
    start = FIRST + timedelta(weeks=1)
    pub_end = start + timedelta(weeks=1)
    settled_end = pub_end + timedelta(weeks=1)
    pub = insert_publication(pg, start, pub_end, sequence=402, snapshot={
        'workspace': {'starts_on': start.isoformat(), 'ends_on': pub_end.isoformat()},
        'timezone': ZONE, 'shifts': [],
        'wishes': [make_wish(person, start + timedelta(days=1), points=3, standing_id='rls-pub')],
    })
    insert_settled_workspace(
        pg, pub_end, settled_end, status='submitted',
        validation={'wishes': [make_wish(person, pub_end + timedelta(days=1), points=4, standing_id='rls-ws')]},
    )
    ws_ref = SimpleNamespace(id=pub.workspace_id, department_id=pg.seed['department_id'],
                             status='published', starts_on=start, ends_on=pub_end)

    def probe(organisation):
        with transaction(runtime_harness.app.state.engine) as db:
            bind_organisation(db, organisation['id'])
            own = wishes._own_publication_wishes(db, ws_ref)
            issued = wishes._issued_reservations(db, [pg.seed['department_id']], start, LAST, None, None, start)
            settled = wishes._settled_workspace_reservations(db, [pg.seed['department_id']], start, LAST)
            return own[0], len(own[1] or []), len(issued), len(settled)

    assert probe(first) == (True, 1, 1, 1)
    assert probe(second) == (False, 0, 0, 0)


def test_postgresql_dialect_compilation_is_cast_free_and_narrow():
    compiled = []

    class FakeResult:
        def first(self):
            return None

        def all(self):
            return []

    class FakePostgresSession:
        no_autoflush = nullcontext()

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name='postgresql'))

        def execute(self, statement):
            compiled.append(str(statement.compile(dialect=postgresql.dialect())))
            return FakeResult()

    db = FakePostgresSession()
    dept = str(uuid.uuid4())
    ws = SimpleNamespace(id=str(uuid.uuid4()), department_id=dept, status='published', starts_on=FIRST, ends_on=LAST)

    wishes._own_publication_wishes(db, ws)
    wishes._issued_reservations(db, [dept], FIRST, LAST, None, None, FIRST)
    wishes._settled_workspace_reservations(db, [dept], FIRST, LAST)

    assert len(compiled) == 3
    own_sql, issued_sql, settled_sql = compiled
    for sql in (own_sql, issued_sql, settled_sql):
        lower = sql.lower()
        assert 'case when' in lower
        assert ' -> ' in lower
        assert 'strpos(cast(' in lower
        assert '::jsonb' not in lower
        assert '::numeric' not in lower
        assert not FULL_PUB_SNAPSHOT.search(sql), sql
        assert not FULL_PUB_VALIDATION.search(sql), sql
        assert not FULL_WS_VALIDATION.search(sql), sql
        assert not FULL_WS_REVIEW.search(sql), sql
    assert 'workspaces.validation is not null and strpos(cast(' in settled_sql.lower()
    assert 'workspaces.department_id in' in settled_sql.lower()
    assert 'publications.department_id =' in own_sql.lower()
