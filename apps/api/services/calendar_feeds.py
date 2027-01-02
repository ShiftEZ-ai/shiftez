"""Personal calendar subscriptions: a private link a calendar app refreshes; revoking or a new link ends the old one."""
import hashlib
import logging
import secrets
from datetime import timedelta
from time import monotonic
from zoneinfo import ZoneInfo
from sqlalchemy import JSON, and_, column, func, or_, select, true, update
from apps.api import models as m
from apps.api.db import bind_organisation, liveness_write, organisation_engine
from packages.contracts import schemas as s
from apps.api.errors import require
from apps.api.models import now as utc_now
from packages.domain.reports import calendar_feed, publication_duty_ids
from packages.domain.time import aware, local_midnight
from . import pwa
from .common import expected

digest = lambda token: hashlib.sha256(token.encode()).hexdigest()

log = logging.getLogger(__name__)
USAGE_INTERVAL = timedelta(minutes=1)
USAGE_WRITE_SECONDS = 0.25


def feed_binding(db, actor):
    # Each create keeps its row; Stop marks it revoked. Read both facts in the same snapshot.
    row = db.execute(select(m.CalendarFeed, func.count().over()).where(
        m.CalendarFeed.identity_id == actor.identity_id, m.CalendarFeed.department_id == actor.department_id
    ).order_by(m.CalendarFeed.revoked).limit(1)).first()
    feed, created = row if row else (None, 0)
    active = feed if feed and not feed.revoked else None
    return active, 2 * created + (1 if active is None else 0)


def feed_command(db, actor, command):
    require(bool(actor.person_id), "PERSON_REQUIRED", "Your account is not linked to a person in the rota", 409)
    old, binding_revision = feed_binding(db, actor)
    if command.kind == "calendar_feed.settings":
        value = s.CalendarFeedSettingsInput.model_validate(command.payload)
        require(old is not None, "NOT_FOUND", "Create a calendar link before changing its settings", 404)
        require(command.target_id is None or command.target_id == old.id, "STALE_REVISION",
                "Your calendar link has changed. Review its current settings.", 409)
        expected(old, command.expected_revision)
        if "hidden_event_type_ids" in value.model_fields_set:
            ids = set(value.hidden_event_type_ids)
            available = set(db.scalars(select(m.EventType.id).where(m.EventType.department_id == actor.department_id,
                m.EventType.id.in_(ids))))
            require(ids <= available, "NOT_FOUND", "Event type not found", 404)
            old.hidden_event_type_ids = sorted(ids)
        old.detail = value.detail or old.detail
        old.revision += 1
        return {"active": True, "feed_id": old.id, "revision": old.revision, "hidden_event_type_ids": old.hidden_event_type_ids,
                "detail": old.detail}
    if command.payload:  # an empty payload is the unguarded form older clients send
        change = s.CalendarFeedChangeInput.model_validate(command.payload)
        # The person shown when the control was offered: a binding changed since then never gets this reader's link.
        require(change.expected_person_id == actor.person_id and change.expected_feed_id == (old.id if old else None),
                "STALE_CALENDAR_FEED", "The calendar subscription changed. Check its current state before trying again.", 409)
        if old:
            expected(old, command.expected_revision)
        elif command.kind == "calendar_feed.create" and command.expected_revision is not None:
            # An older Subscribe cannot make a new link after someone else created and then stopped one.
            require(command.expected_revision == binding_revision, "STALE_CALENDAR_FEED",
                    "The calendar subscription changed. Check its current state before trying again.", 409)
    if old:
        old.revoked, old.revision = True, old.revision + 1
    if command.kind == "calendar_feed.revoke":
        return {"revoked": bool(old)}
    token = secrets.token_urlsafe(32)
    feed = m.CalendarFeed(department_id=actor.department_id, identity_id=actor.identity_id,
        person_id=actor.person_id, token_hash=digest(token), hidden_event_type_ids=list(old.hidden_event_type_ids or []) if old else [],
        **({"detail": old.detail} if old else {}))
    db.add(feed)
    db.flush()
    # The secret is shown once; only its hash is stored.
    return {"created": True, "path": f"/calendar/{token}.ics", "feed_id": feed.id, "revision": feed.revision,
            "hidden_event_type_ids": feed.hidden_event_type_ids, "detail": feed.detail}


def _has_feed_access(db, feed):
    from apps.api.auth import current_roles
    identity = db.get(m.Identity, feed.identity_id)
    return (
        identity is not None
        and not identity.disabled
        and identity.person_id == feed.person_id
        and bool(current_roles(db, identity.id, feed.department_id))
    )


def authorize_feed(db, token):
    require(pwa.system(db)[0].calendar_feeds_enabled, "NOT_FOUND", "Calendar not found", 404)
    # Resolve the complete tenant boundary in one read. The token is untrusted, so
    # joins stay scoped by the feed's foreign keys before any access check runs.
    row = db.execute(select(m.CalendarFeed, m.Identity, m.Department, m.Organisation)
        .join(m.Identity, m.Identity.id == m.CalendarFeed.identity_id)
        .join(m.Department, m.Department.id == m.CalendarFeed.department_id)
        .join(m.Organisation, m.Organisation.id == m.Department.organisation_id)
        .where(m.CalendarFeed.token_hash == digest(token), m.CalendarFeed.revoked.is_(False))).first()
    feed, identity, department, organisation = row if row else (None, None, None, None)
    from apps.api.auth import ORGANISATION_PAUSED, ORGANISATION_PAUSED_MESSAGE, current_roles
    # The link dies with the person's access to the department, not only with their sign-in.
    require(feed is not None and identity is not None and not identity.disabled and identity.person_id == feed.person_id
            and bool(current_roles(db, identity.id, feed.department_id)),
            "NOT_FOUND", "Calendar not found", 404)
    # Refused, not empty: a calendar app then keeps the duties it already has.
    require(organisation.paused_at is None,
            ORGANISATION_PAUSED, ORGANISATION_PAUSED_MESSAGE, 403)
    bind_organisation(db, organisation.id)
    return feed, department, organisation


def feed_calendar(db, feed, *, department, organisation):
    from .schedule import running_publications, zone_of
    zone = zone_of(db, feed.department_id)
    since = (utc_now().astimezone(ZoneInfo(zone)) - timedelta(days=60)).date()
    pubs = running_publications(db, feed.department_id, since, zone=zone, light=True, person_id=feed.person_id)
    return calendar_feed(publication_calendars(db, pubs, feed.person_id, zone),
                          feed.person_id, f"{department.name} rota", detail=feed.detail,
                          events=feed_events(db, feed, since, department=department, organisation=organisation))


def record_feed_use(
        engine, feed_id, organisation_id, *, observed_last_used_at=None):
    """Best-effort telemetry that cannot fail or delay the feed response."""
    moment = utc_now()
    cutoff = moment - USAGE_INTERVAL
    if observed_last_used_at is not None and aware(observed_last_used_at) > cutoff:
        return

    usage_engine = organisation_engine(engine, organisation_id)

    def touch(db):
        bind_organisation(db, organisation_id)
        if not pwa.system(db)[0].calendar_feeds_enabled:
            return
        row = db.execute(
            select(m.CalendarFeed)
            .join(m.Department, m.Department.id == m.CalendarFeed.department_id)
            .join(m.Organisation, m.Organisation.id == m.Department.organisation_id)
            .where(
                m.CalendarFeed.id == feed_id,
                m.CalendarFeed.revoked.is_(False),
                m.Department.organisation_id == organisation_id,
                m.Organisation.paused_at.is_(None),
            )
        ).first()
        current = row[0] if row else None
        if current is None or not _has_feed_access(db, current):
            return
        db.execute(
            update(m.CalendarFeed)
            .execution_options(synchronize_session=False)
            .where(
                m.CalendarFeed.id == feed_id,
                m.CalendarFeed.department_id == current.department_id,
                m.CalendarFeed.identity_id == current.identity_id,
                m.CalendarFeed.person_id == current.person_id,
                m.CalendarFeed.revoked.is_(False),
                or_(
                    m.CalendarFeed.last_used_at.is_(None),
                    m.CalendarFeed.last_used_at <= cutoff,
                ),
            )
            .values(last_used_at=moment)
        )

    try:
        liveness_write(
            usage_engine,
            touch,
            deadline=monotonic() + USAGE_WRITE_SECONDS,
            context={"route": "calendar.subscription", "phase": "usage"},
        )
    except Exception as exc:
        log.warning(
            "calendar_feed_usage_write_skipped",
            extra={"error_code": type(exc).__name__},
        )


def publication_calendars(db, pubs, person_id, zone):
    """Only frozen ICS fields and this person's sessions; never decode checks or re-evaluate wishes."""
    from .schedule import in_force_shifts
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
    from .publication_facts import calendar_duties
    issued_duties = calendar_duties(db, pubs, person_id, zone, _read_calendar_duties)
    per_pub = [in_force_shifts(pub, issued_duties[pub.id][0], metadata[pub.id].get('timezone') or zone) for pub in pubs]
    flat = [{**shift, 'workspace_id': shift.get('workspace_id') or pub.workspace_id}
            for pub, pub_shifts in zip(pubs, per_pub, strict=True) for shift in pub_shifts]
    if flat:
        from .leadership import qualified_lead_marks
        flat = qualified_lead_marks(db, pubs[0].department_id, flat, publications=pubs)
    offset = 0
    result = []
    for pub, pub_shifts in zip(pubs, per_pub, strict=True):
        snapshot = metadata[pub.id]
        count = len(pub_shifts)
        snapshot['shifts'] = flat[offset:offset + count]
        offset += count
        if pub.calendar_lineage:
            snapshot['_calendar_duty_ids'] = issued_duties[pub.id][1]
        if pub.effective_until:
            snapshot['effective_until'] = pub.effective_until.isoformat()
        result.append((snapshot, pub.sequence, pub.created_at))
    return result


def _read_calendar_duties(db, pubs, person_id, zone):
    """Read all misses together. A missing predecessor may appear later, so only keep complete histories."""
    P = m.Publication
    ids = [p.id for p in pubs]
    postgres = db.get_bind().dialect.name == 'postgresql'
    shifts = (func.json_array_elements(P.snapshot['shifts']).table_valued(column('value', JSON), with_ordinality='ordinality', joins_implicitly=True)
              if postgres else func.json_each(P.snapshot, '$.shifts').table_valued(column('value', JSON), 'key', joins_implicitly=True)).alias('feed_shift')
    people = (func.json_array_elements(shifts.c.value['participants']) if postgres else
              func.json_each(shifts.c.value, '$.participants')).table_valued(column('value', JSON), joins_implicitly=True).alias('feed_person')
    subject = people.c.value['person_id'].as_string() if postgres else func.json_extract(people.c.value, '$.person_id')
    mine = select(1).select_from(people).where(subject == person_id).correlate(shifts).exists()
    replacement = P.snapshot[('workspace', 'replaces_publication_id')].as_string()
    # One row per publication holds every fact kept inside its snapshot. MATERIALIZED (PostgreSQL 12, SQLite 3.35) stops
    # the planner from moving these reads next to the sessions, where each duty would open the whole snapshot again.
    facts = (P.id, P.department_id, P.calendar_lineage, P.supersedes_id, P.starts_on,
             func.coalesce(P.supersedes_id, replacement).label('predecessor'),
             P.snapshot['timezone'].as_string().label('timezone'))
    walk = any(pub.calendar_lineage for pub in pubs)
    source = select(*facts).where(P.id.in_(ids)).cte('feed_publications', recursive=walk).prefix_with('MATERIALIZED')
    if walk:
        # Read same-department lineage only as far back as the first already-issued legacy version.
        source = source.union(select(*facts).join(source, and_(
            P.id == source.c.predecessor, P.department_id == source.c.department_id,
            source.c.calendar_lineage.is_(True))))
    grouped, lineage = {}, {}
    shift_rows = select(P.id, source.c.predecessor, source.c.calendar_lineage, source.c.supersedes_id,
                        source.c.starts_on, source.c.timezone, shifts.c.value).select_from(P)
    shift_rows = shift_rows.join(source, source.c.id == P.id).outerjoin(shifts, mine)
    for publication_id, previous_id, tracked, supersedes, starts, tz, shift in db.execute(
            shift_rows.order_by(source.c.id, shifts.c.ordinality if postgres else shifts.c.key)):
        lineage[publication_id] = (previous_id, tracked, starts if not supersedes else None, tz or zone)
        group = grouped.setdefault(publication_id, [])
        if shift is not None:
            group.append(shift)
    issued, complete = {}, set()
    for pub in pubs:
        duty_ids = {}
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
                if not tracked or previous_id is None:
                    complete.add(pub.id)
                    break
                current_id = previous_id
            duty_ids = publication_duty_ids(reversed(history), person_id)
        issued[pub.id] = grouped[pub.id], duty_ids
    return issued, complete


def feed_events(db, feed, since, *, department=None, organisation=None):
    """Calendar visibility uses the same dated audience evaluator as event delivery."""
    from .events import viewer_occurrences
    department = department or db.get(m.Department, feed.department_id)
    organisation = organisation or db.get(m.Organisation, department.organisation_id)
    zone = organisation.timezone
    until = utc_now().astimezone(ZoneInfo(zone)).date() + timedelta(days=department.event_horizon_days)
    rows = viewer_occurrences(db, feed, since, until)
    if not rows:
        return []
    responses = dict(db.execute(select(m.AnnouncementReceipt.event_occurrence_id, m.AnnouncementReceipt.response).where(
        m.AnnouncementReceipt.event_occurrence_id.in_([r.id for r in rows]), m.AnnouncementReceipt.identity_id == feed.identity_id)).all())
    locations = dict(db.execute(select(m.Location.id, m.Location.name).where(m.Location.department_id == feed.department_id)).all())
    hidden, events = set(feed.hidden_event_type_ids or []), []
    for row in rows:
        value = row.data
        settings = value["type"]
        if (value["event_type_id"] in hidden or settings["calendar"] == "none"
                or settings["calendar"] == "going_only" and responses.get(row.id) != "going"):
            continue
        place = ", ".join(dict.fromkeys(p for p in (locations.get(value.get("location_id"), ""), value.get("place")) if p))
        events.append({"id": row.id, "revision": row.revision, "created_at": row.created_at, "start": row.start, "end": row.end,
            "heading": value["heading"], "description": value.get("description", ""),
            "place": place, "attendance": settings["attendance"],
            "online_url": value.get("url") or "", "cancelled": row.cancelled})
    return events
