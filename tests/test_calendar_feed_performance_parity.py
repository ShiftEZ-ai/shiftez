"""A calendar feed reads each stored rota a fixed number of times, and answers with the bytes it always did (#4648)."""
import json
import re
import sqlite3
import uuid
from contextlib import closing
from copy import deepcopy
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import JSON, and_, column, func, select, true

from apps.api import models as m
from apps.api.auth import PASSWORDS
from apps.api.db import transaction
from apps.api.services import calendar_feeds
from apps.api.services.schedule import current_publications, in_force_shifts
from packages.domain.reports import publication_duty_ids
from packages.domain.time import aware, local_midnight
from . import once_a_minute
from .conftest import TEST_PASSWORD
from .test_organisation_isolation import OTHER, second_organisation

BACKENDS = ['h', pytest.param('pg', marks=pytest.mark.postgres)]
ZONE = 'Etc/GMT-2'


def previous_publication_calendars(db, pubs, person_id, zone):
    """The reader before #4648, kept as the reference: it opens the whole snapshot for the zone and predecessor of every duty."""
    if not pubs:
        return []
    P = m.Publication
    ids = [p.id for p in pubs]
    postgres = db.get_bind().dialect.name == 'postgresql'
    fields = ('workspace', 'timezone', 'organisation', 'metric_version', 'date_sets', 'people', 'locations', 'services')
    if postgres:
        issued = func.json_to_record(P.snapshot).table_valued(*[column(key, JSON) for key in fields]).render_derived(
            name='feed_metadata', with_types=True)
        query = select(P.id, *issued.c).select_from(P).join(issued, true())
    else:
        query = select(P.id, func.json_extract(P.snapshot, *['$.' + key for key in fields], type_=JSON))
    metadata = {}
    for row in db.execute(query.where(P.id.in_(ids))):
        metadata[row.id] = {key: value for key, value in zip(fields, row[1:] if postgres else row[1]) if value is not None}
    shifts = (func.json_array_elements(P.snapshot['shifts']).table_valued(column('value', JSON), with_ordinality='ordinality', joins_implicitly=True)
              if postgres else func.json_each(P.snapshot, '$.shifts').table_valued(column('value', JSON), 'key', joins_implicitly=True)).alias('feed_shift')
    people = (func.json_array_elements(shifts.c.value['participants']) if postgres else
              func.json_each(shifts.c.value, '$.participants')).table_valued(column('value', JSON), joins_implicitly=True).alias('feed_person')
    subject = people.c.value['person_id'].as_string() if postgres else func.json_extract(people.c.value, '$.person_id')
    mine = select(1).select_from(people).where(subject == person_id).correlate(shifts).exists()
    source_ids = ids
    replacement = P.snapshot[('workspace', 'replaces_publication_id')].as_string()
    predecessor = func.coalesce(P.supersedes_id, replacement).label('predecessor')
    if any(pub.calendar_lineage for pub in pubs):
        columns = (P.id, P.department_id, P.calendar_lineage, predecessor)
        chain = select(*columns).where(P.id.in_(ids)).cte('feed_publications', recursive=True)
        chain = chain.union(select(*columns).join(chain, and_(
            P.id == chain.c.predecessor, P.department_id == chain.c.department_id,
            chain.c.calendar_lineage.is_(True))))
        source_ids = select(chain.c.id)
    grouped, lineage = {}, {}
    shift_rows = select(P.id, predecessor, P.calendar_lineage, P.supersedes_id, P.starts_on,
                        P.snapshot['timezone'].as_string(), shifts.c.value).select_from(P)
    shift_rows = shift_rows.outerjoin(shifts, mine).where(P.id.in_(source_ids))
    for publication_id, previous_id, tracked, supersedes, starts, tz, shift in db.execute(
            shift_rows.order_by(P.id, shifts.c.ordinality if postgres else shifts.c.key)):
        lineage[publication_id] = (previous_id, tracked, starts if not supersedes else None, tz or zone)
        group = grouped.setdefault(publication_id, [])
        if shift is not None:
            group.append(shift)
    result = []
    for pub in pubs:
        snapshot = metadata[pub.id]
        snapshot['shifts'] = in_force_shifts(pub, grouped[pub.id], snapshot.get('timezone') or zone)
        if pub.calendar_lineage:
            history, seen = [], set()
            current_id = pub.id
            while current_id in lineage and current_id not in seen:
                seen.add(current_id)
                previous_id, tracked, replace_from, _ = lineage[current_id]
                cutoff = None
                if tracked and replace_from and previous_id in lineage:
                    cutoff = local_midnight(replace_from, lineage[previous_id][3])
                history.append((grouped[current_id], tracked, cutoff))
                if not tracked:
                    break
                current_id = previous_id
            snapshot['_calendar_duty_ids'] = publication_duty_ids(reversed(history), person_id)
        if pub.effective_until:
            snapshot['effective_until'] = pub.effective_until.isoformat()
        result.append((snapshot, pub.sequence, pub.created_at))
    return result


class Rotas:
    """Issues synthetic publications straight into the database, all shaped after one really published rota."""

    def __init__(self, h):
        self.h, self.sequence = h, 100
        self.me = h.get('staff', '/api/me')['person_id']
        self.other = next(pid for pid in h.seed['people'] if pid != self.me)
        issued = h.publish(h.shift(h.workspace(), people=[self.me])['workspace'])
        with transaction(h.app.state.engine, write=True) as db:
            pub = db.get(m.Publication, issued['publication_id'])
            self.snapshot, self.validation = deepcopy(pub.snapshot), deepcopy(pub.validation)
            pub.current = False  # only its shape is used
        created = h.command('staff', 'calendar_feed.create', {})
        # The widest detail level: type, place, role and date label all come from the stored rota.
        h.command('staff', 'calendar_feed.settings', {'detail': 'event_date'}, revision=created['revision'])
        self.path = created['path']

    def duty(self, start, *people, hours=4, **changes):
        template, = self.snapshot['shifts']
        end = (datetime.fromisoformat(start) + timedelta(hours=hours)).isoformat()
        participant = {**template['participants'][0], 'start': start, 'end': end, 'segments': []}
        ident = str(uuid.uuid4())
        return {**deepcopy(template), 'id': ident, 'lineage_id': ident, 'start': start, 'end': end,
                'participants': [{**participant, 'person_id': pid} for pid in people or (self.me,)], **changes}

    def issue(self, starts, ends, shifts, *, ident=None, current=True, supersedes=None, replaces=None, tracked=True,
              effective_until=None, department_id=None, created_by=None, **changes):
        day = date.fromisoformat
        department_id = department_id or self.h.seed['department_id']
        created_by = created_by or self.h.seed['identities']['coordinator']
        ident, self.sequence = ident or str(uuid.uuid4()), self.sequence + 1
        snapshot = {**deepcopy(self.snapshot), 'shifts': shifts, **changes}
        snapshot['workspace'].update(starts_on=starts, ends_on=ends, replaces_publication_id=replaces)
        for key in [key for key, value in snapshot.items() if value is ...]:
            del snapshot[key]
        with transaction(self.h.app.state.engine, write=True) as db:
            workspace = m.Workspace(department_id=department_id, name=f'Synthetic rota {self.sequence}', starts_on=day(starts),
                                    ends_on=day(ends), status='published', created_by=created_by, last_edited_by=created_by)
            db.add(workspace)
            db.flush()
            db.add(m.Publication(
                id=ident, department_id=department_id, workspace_id=workspace.id, sequence=self.sequence,
                starts_on=day(starts), ends_on=day(ends), current=current, published_by=created_by, supersedes_id=supersedes,
                calendar_lineage=tracked, effective_until=effective_until and day(effective_until), snapshot=snapshot,
                validation=self.validation, fingerprint='0' * 64))
        return ident


def own_uid(duty, person):
    """The identifier of a tracked duty that inherits none."""
    return f"UID:{uuid.uuid5(uuid.NAMESPACE_URL, 'rota.invalid/duty/' + duty['id'])}-{person}-presence-1@rota.invalid"


def uids(response, person):
    lines = response.text.replace('\r\n ', '').split('\r\n')
    return [line for line in lines if line.startswith('UID:') and f'-{person}-presence-' in line]


def same_as_before(client, path, monkeypatch):
    """Poll with today's reader and with the reference: one body, one ETag, and a 304 across the two."""
    calls = []

    def reference(*args):
        calls.append(args)
        return previous_publication_calendars(*args)

    current = client.get(path)
    with monkeypatch.context() as patch:
        patch.setattr(calendar_feeds, 'publication_calendars', reference)
        before = client.get(path)
        cached = client.get(path, headers={'If-None-Match': current.headers['etag']})
    assert len(calls) == 2, 'The reference reader answered both polls'
    assert current.status_code == before.status_code == 200
    assert current.content == before.content
    assert current.headers['etag'] == before.headers['etag']
    assert cached.status_code == 304
    assert client.get(path, headers={'If-None-Match': before.headers['etag']}).status_code == 304
    return current


# Each scenario returns how many duties the feed lists and the identifiers that must be among them.

def nothing_published(rotas):
    return 0, []


def no_duty_of_mine(rotas):
    rotas.issue('2026-10-04', '2026-10-11', [rotas.duty('2026-10-05T08:00:00+02:00', rotas.other)])
    rotas.issue('2026-10-11', '2026-10-18', [])
    return 0, []


def many_duties(rotas):
    shifts = []
    for day in range(4, 11):
        shifts += [rotas.duty(f'2026-10-{day:02}T08:00:00+02:00'),
                   rotas.duty(f'2026-10-{day:02}T08:00:00+02:00', rotas.other),
                   rotas.duty(f'2026-10-{day:02}T14:00:00+02:00', rotas.other, rotas.me)]
    shifts.append(rotas.duty('2026-10-06T20:00:00+02:00', cancelled=True))
    shifts.append(rotas.duty('2026-10-07T20:00:00+02:00', closed=True))
    rotas.issue('2026-10-04', '2026-10-11', shifts)
    return 14, [own_uid(shifts[0], rotas.me), own_uid(shifts[2], rotas.me)]


def amended_twice(rotas):
    moved, dropped, copied = (rotas.duty(f'2026-10-0{day}T08:00:00+02:00') for day in (5, 6, 7))
    span = ('2026-10-04', '2026-10-11')
    first = rotas.issue(*span, [moved, dropped, copied], current=False)
    later = rotas.duty('2026-10-05T10:00:00+02:00', lineage_id=moved['id'])
    second = rotas.issue(*span, [later, rotas.duty('2026-10-06T08:00:00+02:00', lineage_id=dropped['id'], cancelled=True),
                                 rotas.duty('2026-10-07T08:00:00+02:00', lineage_id=copied['id'])],
                         current=False, supersedes=first)
    new = rotas.duty('2026-10-09T08:00:00+02:00', lineage_id=None)
    twins = [rotas.duty(start, lineage_id=copied['id']) for start in ('2026-10-07T08:00:00+02:00', '2026-10-08T08:00:00+02:00')]
    # A recorded amendment outranks the replacement its rota names.
    rotas.issue(*span, [new, rotas.duty('2026-10-05T12:00:00+02:00', lineage_id=moved['id']), *twins],
                supersedes=second, replaces=str(uuid.uuid4()))
    return 4, [own_uid(moved, rotas.me), own_uid(new, rotas.me), *(own_uid(twin, rotas.me) for twin in twins)]


def legacy_root(rotas):
    span = ('2026-10-04', '2026-10-11')
    duty = rotas.duty('2026-10-05T08:00:00+02:00')
    oldest = rotas.issue(*span, [duty], current=False, tracked=None)
    legacy = rotas.duty('2026-10-05T10:00:00+02:00', lineage_id=None)
    root = rotas.issue(*span, [legacy], current=False, tracked=None, supersedes=oldest)
    rotas.issue(*span, [rotas.duty('2026-10-05T12:00:00+02:00', lineage_id=legacy['id'])], supersedes=root)
    return 1, []


def only_untracked(rotas):
    rotas.issue('2026-10-04', '2026-10-11', [rotas.duty(f'2026-10-0{day}T08:00:00+02:00') for day in (5, 6)], tracked=None)
    return 2, []


def tracked_beside_untracked(rotas):
    rotas.issue('2026-10-04', '2026-10-11', [rotas.duty('2026-10-05T08:00:00+02:00')], tracked=None)
    duty = rotas.duty('2026-10-12T08:00:00+02:00')
    rotas.issue('2026-10-11', '2026-10-18', [duty])
    return 2, [own_uid(duty, rotas.me)]


def replaced_from_a_date(rotas):
    # Midnight of 11 October is 10 October 11:00 UTC in Auckland and 11 October 04:00 UTC in New York: only the
    # predecessor's own zone puts this duty after the replacement date.
    slot = '2026-10-10T12:00:00+00:00'
    kept, given = rotas.duty('2026-10-05T08:00:00+00:00'), rotas.duty(slot)
    old = rotas.issue('2026-10-04', '2026-10-18', [kept, given], effective_until='2026-10-11', timezone='Pacific/Auckland')
    new = rotas.duty('2026-10-12T08:00:00+00:00')
    rotas.issue('2026-10-11', '2026-10-18', [rotas.duty(slot), new], replaces=old, timezone='America/New_York')
    return 3, [own_uid(kept, rotas.me), own_uid(given, rotas.me), own_uid(new, rotas.me)]


def clock_changes_and_zones(rotas):
    # A recorded null, a missing key and an empty name all fall back to the organisation's zone.
    first = rotas.issue('2026-10-04', '2026-10-13', [rotas.duty('2026-10-05T08:00:00+02:00'), rotas.duty('2026-10-12T08:00:00+02:00')],
                        timezone=None, effective_until='2026-10-11')
    second = rotas.issue('2026-10-11', '2026-10-18', [rotas.duty('2026-10-12T08:00:00+02:00')], timezone=..., replaces=first)
    third = rotas.issue('2026-10-18', '2026-10-24', [rotas.duty('2026-10-19T08:00:00+02:00')], timezone='', replaces=second)
    # Both nights with a repeated hour: Berlin on 25 October, New York on 1 November.
    fourth = rotas.issue('2026-10-24', '2026-10-31', [
        rotas.duty('2026-10-24T22:00:00+02:00', hours=10), rotas.duty('2026-10-25T02:30:00+02:00', hours=1),
        rotas.duty('2026-10-25T02:30:00+01:00', hours=1)], timezone='Europe/Berlin', replaces=third)
    rotas.issue('2026-10-31', '2026-11-07', [
        rotas.duty('2026-10-31T22:00:00-04:00', hours=10), rotas.duty('2026-11-01T01:30:00-05:00', hours=1)],
        timezone='America/New_York', replaces=fourth)
    return 8, []


def broken_links(rotas):
    itself, one, two = (str(uuid.uuid4()) for _ in range(3))
    duties = [rotas.duty(f'2026-10-{day}T08:00:00+02:00') for day in ('05', '12', '19', '26')]
    rotas.issue('2026-10-04', '2026-10-11', duties[:1], replaces=str(uuid.uuid4()))
    rotas.issue('2026-10-11', '2026-10-18', duties[1:2], ident=itself, replaces=itself)
    rotas.issue('2026-10-18', '2026-10-25', duties[2:3], ident=one, replaces=two)
    rotas.issue('2026-10-25', '2026-11-01', duties[3:], ident=two, replaces=one)
    return 4, [own_uid(duty, rotas.me) for duty in duties]


@pytest.mark.parametrize('backend', BACKENDS)
@pytest.mark.parametrize('scenario', [
    nothing_published, no_duty_of_mine, many_duties, amended_twice, legacy_root, only_untracked, tracked_beside_untracked,
    replaced_from_a_date, clock_changes_and_zones, broken_links], ids=lambda scenario: scenario.__name__)
def test_feed_bytes_and_etag_match_the_previous_reader(request, backend, scenario, monkeypatch):
    rotas = Rotas(request.getfixturevalue(backend))
    count, expected = scenario(rotas)
    with TestClient(rotas.h.app, base_url=rotas.h.settings.public_origin) as client:
        feed = same_as_before(client, rotas.path, monkeypatch)
    listed = uids(feed, rotas.me)
    assert len(listed) == len(set(listed)) == count
    assert set(expected) <= set(listed)
    assert rotas.other not in feed.text


@pytest.mark.parametrize('backend', BACKENDS)
def test_feed_stays_inside_its_organisation_and_ends_with_its_link(request, backend, monkeypatch):
    rotas = Rotas(request.getfixturevalue(backend))
    h, token = rotas.h, 'synthetic-second-organisation-link'
    with transaction(h.app.state.engine, write=True) as db:
        there = second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
        stranger = there['people'][0]
        db.add(m.CalendarFeed(department_id=there['department_id'], identity_id=there['identities'][OTHER + 'staff'],
                              person_id=stranger, token_hash=calendar_feeds.digest(token), detail='event_date'))
    # Rows no command can write: this rota lists the stranger, and theirs names it as the one it replaces.
    mine, shared = rotas.duty('2026-10-05T08:00:00+02:00'), rotas.duty('2026-10-06T08:00:00+02:00', stranger)
    here = rotas.issue('2026-10-04', '2026-10-11', [mine, shared])
    theirs = rotas.duty('2026-10-06T08:00:00+02:00', stranger, lineage_id=shared['id'])
    rotas.issue('2026-10-04', '2026-10-11', [theirs, rotas.duty('2026-10-07T08:00:00+02:00')], replaces=here,
                department_id=there['department_id'], created_by=there['identities'][OTHER + 'coordinator'])
    path = f'/calendar/{token}.ics'
    with TestClient(h.app, base_url=h.settings.public_origin) as client:
        own = same_as_before(client, rotas.path, monkeypatch)
        foreign = same_as_before(client, path, monkeypatch)
        assert uids(own, rotas.me) == [own_uid(mine, rotas.me)] and stranger not in own.text
        # Following the link would have handed over the first organisation's identifier.
        assert uids(foreign, stranger) == [own_uid(theirs, stranger)] and rotas.me not in foreign.text
        with transaction(h.app.state.engine, write=True) as db:
            db.scalar(select(m.CalendarFeed).where(m.CalendarFeed.person_id == stranger)).revoked = True
        for ended in (path, '/calendar/not-a-real-link.ics'):
            refused = client.get(ended, headers={'If-None-Match': foreign.headers['etag']})
            assert refused.status_code == 404 and 'BEGIN:VCALENDAR' not in refused.text
        assert client.get(rotas.path).content == own.content


def snapshot_reads(h, reader, person):
    """How often `reader` opens a stored rota for its fields, as counted by the database that runs its statements."""
    statements = []

    def executed(conn, cursor, statement, parameters, context, many):
        statements.append((statement, parameters))

    engine = h.app.state.engine
    with transaction(engine) as db:
        pubs = current_publications(db, [h.seed['department_id']], light=True)
        once_a_minute.listen(engine, executed)
        try:
            reader(db, pubs, person, ZONE)
        finally:
            once_a_minute.remove(engine, executed)
        assert len(statements) == 2
        if engine.dialect.name == 'postgresql':
            plans = [db.connection().exec_driver_sql('EXPLAIN (ANALYZE, VERBOSE, FORMAT JSON) ' + sql, values).scalar()
                     for sql, values in statements]
            return sum(plan_reads(json.loads(plan) if isinstance(plan, str) else plan) for plan in plans)
    return sum(sqlite_reads(engine.url.database, *statement) for statement in statements)


def plan_reads(plan):
    """Rows for which the plan takes a field out of a snapshot (a parent repeats its child's columns, so the largest
    count, not the sum), and each scan that unfolds a snapshot."""
    def nodes(node):
        yield node
        for child in node.get('Plans', ()):
            yield from nodes(child)

    found = list(nodes(plan[0]['Plan']))
    fields = [node['Actual Rows'] * node['Actual Loops'] for node in found
              if any(re.search(r'snapshot\s*(->|#>)', output) for output in node.get('Output', ()))]
    return max(fields, default=0) + sum(node['Actual Loops'] for node in found if 'snapshot' in node.get('Function Call', ''))


def sqlite_reads(path, sql, values):
    """Run the statement again on its own connection, whose json_extract counts the whole snapshots it is given."""
    count = 0
    with closing(sqlite3.connect(path)) as metered, closing(sqlite3.connect(':memory:')) as plain:
        stored = {row[0] for row in metered.execute('SELECT snapshot FROM publications')}

        def extract(*values):
            nonlocal count
            count += values[0] in stored
            return plain.execute(f"SELECT json_extract({', '.join('?' * len(values))})", values).fetchone()[0]

        metered.create_function('json_extract', -1, extract, deterministic=True)
        metered.execute(sql, values).fetchall()
    return count


@pytest.mark.parametrize('backend', BACKENDS)
def test_snapshot_reads_do_not_grow_with_a_persons_duties(request, backend):
    rotas = Rotas(request.getfixturevalue(backend))
    first_start = aware('2026-10-04T08:00:00+02:00')
    span, replaces, duties = ('2026-10-04', '2026-10-18'), None, 30
    for index in range(3):
        shifts = [rotas.duty((first_start + timedelta(hours=8 * n)).isoformat(), rotas.other) for n in range(duties)]
        # The predecessor is named only inside the snapshot, as a replacement records it.
        replaces = rotas.issue(*span, [rotas.duty('2026-10-05T08:00:00+02:00'), *shifts], current=index == 2, replaces=replaces)
    reader = calendar_feeds.publication_calendars
    one, many = (snapshot_reads(rotas.h, reader, person) for person in (rotas.me, rotas.other))
    assert 0 < one == many <= 3 * 3, 'A fixed number of reads for each of the three rotas in the chain'
    # The same meter sees the previous reader open a snapshot again for every duty.
    assert snapshot_reads(rotas.h, previous_publication_calendars, rotas.other) >= 3 * duties


@pytest.mark.parametrize('backend', BACKENDS)
def test_amendment_refresh_skips_history_but_rechecks_detail_usage_and_access(request, backend, monkeypatch):
    # The use of a link is recorded only if that is quick, which a stalled machine is not: here always. The limit has its
    # own tests (test_calendar_feed_usage.py).
    monkeypatch.setattr(calendar_feeds, 'USAGE_WRITE_SECONDS', float('inf'))
    rotas = Rotas(request.getfixturevalue(backend))
    h, engine = rotas.h, rotas.h.app.state.engine
    span, previous = ('2026-10-04', '2026-10-11'), None
    first = rotas.duty('2026-10-05T08:00:00+02:00', rotas.me, rotas.other)
    for version in range(8):
        mine = first if not version else rotas.duty('2026-10-05T10:00:00+02:00', rotas.me, rotas.other,
                                                    lineage_id=first['id'])
        previous = rotas.issue(*span, [mine, rotas.duty('2026-10-06T08:00:00+02:00', rotas.other)],
                               current=version == 7, supersedes=previous)
    history = []

    def executed(conn, cursor, statement, parameters, context, many):
        if 'feed_shift' in statement:
            history.append(statement)

    once_a_minute.listen(engine, executed)
    try:
        with TestClient(h.app, base_url=h.settings.public_origin) as client:
            cold = client.get(rotas.path)
            assert cold.status_code == 200 and uids(cold, rotas.me) == [own_uid(first, rotas.me)]
            assert len(history) == 1
            with transaction(engine, write=True) as db:
                feed = db.scalar(select(m.CalendarFeed).where(m.CalendarFeed.person_id == rotas.me))
                feed.last_used_at = None
                revision, ident = feed.revision, feed.id
            tag = {'If-None-Match': cold.headers['etag']}
            repeat = client.get(rotas.path, headers=tag)
            assert repeat.status_code == 304 and not repeat.content and repeat.headers['etag'] == tag['If-None-Match']
            with transaction(engine) as db:
                assert db.get(m.CalendarFeed, ident).last_used_at is not None
            assert client.get(rotas.path).content == cold.content
            settings = h.command('staff', 'calendar_feed.settings', {'detail': 'generic'}, revision=revision)
            changed = client.get(rotas.path, headers=tag)
            assert changed.status_code == 200 and changed.headers['etag'] != cold.headers['etag']
            assert 'SUMMARY:Duty' in changed.text and rotas.other not in changed.text
            h.command('staff', 'calendar_feed.revoke', {}, revision=settings['revision'])
            assert client.get(rotas.path, headers={'If-None-Match': changed.headers['etag']}).status_code == 404
            assert len(history) == 1, 'Only the cold poll reads the eight linked snapshots'
    finally:
        once_a_minute.remove(engine, executed)
