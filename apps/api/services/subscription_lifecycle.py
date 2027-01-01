"""Persisted subscription state, monotonic transitions and bounded dunning work."""
from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import insert, or_, select

from apps.api import models as m
from apps.api.db import bind_organisation
from apps.api.errors import require
from packages.contracts.schemas import BILLING_ROLE, EmailSettings
from packages.domain.time import aware

from .billing import _subscription as subscription
from .common import expected

DUNNING_STATES = frozenset(("past_due", "restricted", "read_only", "suspended"))
BLOCKED_WRITE_STATES = frozenset(("restricted", "read_only", "suspended", "closed"))
SAFE_WRITE_KINDS = frozenset((
    "notification.ack", "notification.unack", "notification.acknowledge", "notification.ack_all", "notification.preferences.update",
    "notification.preferences.undo", "push.subscribe", "push.rotate", "push.unsubscribe", "push.test",
    "account.end_other_sessions", "session.revoke", "agent_grant.revoke", "calendar_feed.revoke",
))

ALLOWED_TRANSITIONS = {
    "trialing": frozenset(("trialing", "trial_ended", "active", "past_due", "restricted", "suspended", "closed")),
    "trial_ended": frozenset(("active", "past_due", "restricted", "read_only", "suspended", "closed")),
    "active": frozenset(("active", "past_due", "restricted", "suspended", "closed")),
    "past_due": frozenset(("past_due", "active", "restricted", "read_only", "suspended", "closed")),
    "restricted": frozenset(("restricted", "active", "read_only", "suspended", "closed")),
    "read_only": frozenset(("read_only", "active", "restricted", "suspended", "closed")),
    "suspended": frozenset(("suspended", "active", "closed")),
    "closed": frozenset(("closed",)),
}


def effective_state(row: m.OrganisationSubscription | None) -> str | None:
    if row is None:
        return None
    return row.lifecycle_state or ("trialing" if row.activated_on is None else "active")


def trial_without_debt(db, row):
    from .invoices import balance
    return (row.activated_on is None and row.trial_ends_on is not None and row.ends_on is None and row.agreement == 0
            and balance(db, row.organisation_id) <= 0)


def require_plan_change(db, row):
    current = effective_state(row)
    require(row is None or current == "active" or (current in {"trialing", "trial_ended"} and trial_without_debt(db, row)),
            "SUBSCRIPTION_PLAN_LOCKED", "Resolve the subscription status before choosing a plan", 409)


def invalidate_cache(db, organisation_id: str) -> None:
    db.info.get("_subscription_lifecycle_state", {}).pop(organisation_id, None)


def state(db, organisation_id: str) -> str | None:
    cache = db.info.setdefault("_subscription_lifecycle_state", {})
    if organisation_id not in cache:
        cache[organisation_id] = effective_state(subscription(db, organisation_id))
    return cache[organisation_id]


def enforce_write(db, actor, command_kind: str) -> None:
    """Refuse unsafe mutations after dunning restriction, while leaving reads and billing available."""
    if command_kind.startswith("billing.") or command_kind in SAFE_WRITE_KINDS:
        return
    current = state(db, actor.organisation_id)
    if current in BLOCKED_WRITE_STATES:
        require(False, "SUBSCRIPTION_READ_ONLY", "This organisation is read-only while its subscription is unresolved", 423,
                {"state": current})


def transition(db, organisation_id: str, to_state: str, transition_key: str, *, reason="", actor_id=None,
               occurred_at=None, source_sequence=None, target_id=None, expected_revision=None, scheduled=False):
    """A replay returns the original transition, even if the subscription has moved on."""
    require(to_state in ALLOWED_TRANSITIONS, "SUBSCRIPTION_STATE", "Unknown subscription lifecycle state", 422)
    require(transition_key and len(transition_key) <= 180, "TRANSITION_KEY", "A transition key is required", 422)
    row = subscription(db, organisation_id, lock=True)
    require(row is not None and (target_id is None or target_id == row.id), "SUBSCRIPTION_NOT_FOUND",
            "Subscription not found", 404)
    existing = db.scalar(select(m.SubscriptionTransition).where(
        m.SubscriptionTransition.organisation_id == organisation_id,
        m.SubscriptionTransition.transition_key == transition_key))
    if existing is not None:
        return existing
    if expected_revision is not None:
        expected(row, expected_revision)
    if source_sequence is not None:
        require(source_sequence > row.lifecycle_sequence, "STALE_TRANSITION", "An older subscription transition was ignored", 409)
    old = effective_state(row)
    require(to_state in ALLOWED_TRANSITIONS[old], "INVALID_SUBSCRIPTION_TRANSITION",
            f"Cannot move subscription from {old} to {to_state}", 409)
    now = occurred_at or m.now()
    sequence = row.lifecycle_sequence + 1
    row.lifecycle_state = to_state
    row.lifecycle_sequence = sequence
    # Only past_due and its scheduled escalations are payment-driven. A manual hold
    # (even one repeating the current restriction) severs that link.
    if to_state == "past_due":
        if old != to_state:
            row.dunning_sequence = sequence
    elif not scheduled:
        row.dunning_sequence = None
    if to_state != old:
        row.lifecycle_changed_at = now
    row.revision += 1
    item = m.SubscriptionTransition(id=m.uid(), organisation_id=organisation_id, subscription_id=row.id,
                                   transition_key=transition_key, sequence=sequence, from_state=old,
                                   to_state=to_state, reason=str(reason)[:500], actor_id=actor_id, occurred_at=now)
    db.add(item)
    db.flush()
    db.info.setdefault("_subscription_lifecycle_state", {})[organisation_id] = to_state
    return item


def transition_result(item):
    return {"id": item.id, "subscription_id": item.subscription_id, "sequence": item.sequence,
            "from_state": item.from_state, "to_state": item.to_state,
            "transition_key": item.transition_key, "occurred_at": item.occurred_at.isoformat()}


def configure_schedule(db, organisation_id: str, *, name: str, delay_seconds: int, target_state="past_due",
                       channel="in_app", enabled=True, expected_revision=None, target_id=None):
    require(name and len(name) <= 80, "DUNNING_SCHEDULE_NAME", "A schedule name is required", 422)
    require(isinstance(delay_seconds, int) and not isinstance(delay_seconds, bool)
            and 0 <= delay_seconds <= 31_536_000,
            "DUNNING_SCHEDULE_DELAY", "Choose a delay of at most one year", 422)
    require(target_state in DUNNING_STATES, "DUNNING_SCHEDULE_STATE", "Invalid dunning target", 422)
    require(channel in {"in_app", "email"}, "DUNNING_SCHEDULE_CHANNEL", "Invalid dunning channel", 422)
    row = db.scalar(select(m.SubscriptionDunningSchedule).where(
        m.SubscriptionDunningSchedule.organisation_id == organisation_id,
        m.SubscriptionDunningSchedule.name == name).with_for_update())
    if target_id is not None:
        require(row is not None and row.id == target_id, "DUNNING_SCHEDULE_NOT_FOUND", "Dunning schedule not found", 404)
    if row is None:
        require(expected_revision is None, "STALE_REVISION", "Schedule changed; reload and save again", 409)
        row = m.SubscriptionDunningSchedule(id=m.uid(), organisation_id=organisation_id, name=name,
                                            delay_seconds=delay_seconds, target_state=target_state,
                                            channel=channel, enabled=enabled)
        db.add(row)
    else:
        if expected_revision is not None:
            expected(row, expected_revision)
        row.delay_seconds, row.target_state, row.channel, row.enabled = delay_seconds, target_state, channel, enabled
        row.revision += 1
    db.flush()
    return row


DUNNING_BATCH = 100


def _dunning_timezone(db, organisation_id, limit):
    bind_organisation(db, organisation_id)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError("Dunning requires a positive batch size")
    # Recheck a pause after discovery, holding it stable through the handoff.
    return db.scalar(select(m.Organisation.timezone).where(
        m.Organisation.id == organisation_id, m.Organisation.paused_at.is_(None)).with_for_update(read=True))


def enqueue_due(db, organisation_id: str, *, now=None, limit=DUNNING_BATCH):
    """Create due reminder rows and advance scheduled restriction states atomically."""
    if _dunning_timezone(db, organisation_id, limit) is None:
        return 0
    return _enqueue_due(db, subscription(db, organisation_id, lock=True), now or m.now(), limit)


def _enqueue_due(db, row, current_time, limit):
    if row is None or effective_state(row) not in DUNNING_STATES:
        return 0
    if row.lifecycle_state == "past_due" and row.dunning_sequence is None:
        row.dunning_sequence = 0  # initial state, before any transition
    if row.dunning_sequence is None:
        return 0
    organisation_id = row.organisation_id
    entered = aware(db.scalar(select(m.SubscriptionTransition.occurred_at).where(
        m.SubscriptionTransition.organisation_id == organisation_id,
        m.SubscriptionTransition.subscription_id == row.id,
        m.SubscriptionTransition.sequence == row.dunning_sequence)) or row.lifecycle_changed_at or row.created_at)
    prefix = f"{row.id}:{row.dunning_sequence or entered.isoformat()}:"
    schedule_row, outbox = m.SubscriptionDunningSchedule, m.SubscriptionDunningOutbox
    # Exclude prior occurrences before LIMIT. Already-issued reminders must never crowd out later overdue ones.
    issued = select(outbox.id).where(
        outbox.organisation_id == organisation_id, outbox.dedupe_key == prefix + schedule_row.id).exists()
    schedules = db.scalars(select(schedule_row).where(
        schedule_row.organisation_id == organisation_id, schedule_row.enabled.is_(True),
        schedule_row.delay_seconds <= (current_time - entered) // timedelta(seconds=1), ~issued
    ).order_by(schedule_row.delay_seconds, schedule_row.id).limit(limit)).all()
    created = 0
    for schedule in schedules:
        current = effective_state(row)
        key = prefix + schedule.id
        db.add(outbox(organisation_id=organisation_id, subscription_id=row.id, schedule_id=schedule.id,
                      dedupe_key=key, next_attempt_at=current_time,
                      payload={"state": current, "target_state": schedule.target_state, "channel": schedule.channel,
                               "dunning_sequence": row.dunning_sequence}))
        created += 1
        if schedule.target_state != current and schedule.target_state in ALLOWED_TRANSITIONS[current]:
            transition(db, organisation_id, schedule.target_state, f"dunning-transition:{key}",
                       reason=f"Dunning schedule {schedule.name}", scheduled=True, occurred_at=current_time)
    return created


def current_occurrence(organisation_id, subscription_id, sequence):
    sub = m.OrganisationSubscription
    return select(sub.id).where(sub.organisation_id == organisation_id, sub.id == subscription_id,
                                sub.dunning_sequence.is_not(None), sub.dunning_sequence == sequence).exists()


def _billing_grants(day):
    grant = m.RoleBinding
    return select(grant.department_id, grant.identity_id).join(m.Identity, m.Identity.id == grant.identity_id).where(
        grant.role == BILLING_ROLE, grant.revoked.is_(False), grant.starts_on <= day,
        or_(grant.ends_on.is_(None), grant.ends_on > day), m.Identity.disabled.is_(False))


def current_recipients(db, event, identity_id=None):
    """Recheck the named recipients, including the source tenant and occurrence, at delivery time."""
    ids = event.payload.get("recipient_ids", ())
    if not ids or (identity_id is not None and identity_id not in ids):
        return set()
    source = db.execute(select(m.Organisation.id, m.Organisation.timezone).join(
        m.Department, m.Department.organisation_id == m.Organisation.id).where(
        m.Department.id == event.department_id, m.Organisation.paused_at.is_(None))).one_or_none()
    if source is None:
        return set()
    day = m.now().astimezone(ZoneInfo(source.timezone)).date()
    current = current_occurrence(source.id, event.payload["subscription_id"], event.payload.get("dunning_sequence"))
    grant = m.RoleBinding
    return set(db.scalars(_billing_grants(day).with_only_columns(grant.identity_id).where(
        grant.department_id == event.department_id, grant.identity_id.in_([identity_id] if identity_id else ids),
        current).distinct()))


def _enqueue_dunning_delivery(db, item, current_time, day, limit):
    """Commit a keyset position with its events. Even a page of empty departments advances."""
    payload = dict(item.payload)
    department, identity, delivered = payload.pop("audience_cursor", (None, None, False))
    dept, grant = m.Department, m.RoleBinding
    query = select(dept.id, dept.email_settings).where(dept.organisation_id == item.organisation_id)
    if department:
        query = query.where(dept.id >= department if identity else dept.id > department)
    departments = db.execute(query.order_by(dept.id).limit(limit + 1)).all()
    settings = dict(departments[:limit])
    audience = _billing_grants(day).where(grant.department_id.in_(list(settings)))
    if identity:
        audience = audience.where(or_(grant.department_id > department, grant.identity_id > identity))
    # Overlapping grants count once, including at the page boundary.
    people = db.execute(audience.distinct().order_by(grant.department_id, grant.identity_id).limit(limit + 1)).all()
    groups = {}
    for dept_id, recipient in people[:limit]:
        groups.setdefault(dept_id, []).append(recipient)
    if groups:
        # Bulk insert bypasses the per-department ORM hook. Dunning never sends push.
        default_sender = EmailSettings().default_sender
        db.execute(insert(m.Outbox.__table__), [{
            "department_id": key, "kind": "subscription_dunning", "next_attempt_at": current_time,
            "event_key": f"subscription-dunning:{item.id}:{key}:{targets[0]}",
            "payload": {**payload, "recipient_ids": targets, "subscription_id": item.subscription_id,
                        "schedule_id": item.schedule_id, "dedupe_key": item.dedupe_key,
                        "delivery_at_enqueue": {**m.email_switches(settings[key]), "push": False,
                                                "default_sender": settings[key].get("default_sender", default_sender)}},
        } for key, targets in groups.items()])
    if len(people) > limit:
        after = list(people[limit - 1])
    elif len(departments) > limit:
        after = [departments[limit - 1].id, None]
    else:
        if not (delivered or groups):
            item.payload = payload
            return "failed"
        # The constrained "sent" state belongs to this queue only. Provider acceptance lives on EmailDelivery.
        item.payload = {**payload, "handoff": "notification_outbox"}
        return "sent"
    item.payload = {**payload, "audience_cursor": [*after, delivered or bool(groups)]}
    return "queued"


def process_outbox(db, *, organisation_id: str, now=None, limit=DUNNING_BATCH):
    """Mark sent only after the durable notification handoff succeeds."""
    timezone = _dunning_timezone(db, organisation_id, limit)
    if timezone is None:
        return 0
    current_time = now or m.now()
    return _process_outbox(db, organisation_id, current_time, current_time.astimezone(ZoneInfo(timezone)).date(), limit)


def _process_outbox(db, organisation_id, current_time, day, limit):
    item = m.SubscriptionDunningOutbox
    occurrence = current_occurrence(organisation_id, item.subscription_id, item.payload["dunning_sequence"].as_integer())
    schedule = m.SubscriptionDunningSchedule
    owned = select(schedule.id).where(schedule.organisation_id == organisation_id, schedule.id == item.schedule_id).exists()
    query = select(item, occurrence & owned).where(
        item.organisation_id == organisation_id, item.state.in_(("queued", "failed")), item.next_attempt_at <= current_time)
    limit = min(limit, DUNNING_BATCH)
    rows = db.execute(query.order_by(item.next_attempt_at, item.attempts, item.id).limit(limit)
                      .with_for_update().execution_options(populate_existing=True)).all()
    # Share one audience budget across due schedules, giving each a turn even during a large fan-out.
    page = limit // max(1, len(rows))
    processed = 0
    for row, current in rows:
        if not current:
            row.state, row.last_error = "superseded", None
            continue
        try:
            with db.begin_nested():
                row.state = _enqueue_dunning_delivery(db, row, current_time, day, page)
            row.last_error = "DUNNING_NO_RECIPIENTS" if row.state == "failed" else None
        except Exception as exc:
            row.state, row.last_error = "failed", type(exc).__name__[:500]
        row.attempts += 1
        row.next_attempt_at = current_time
        if row.state == "failed":
            row.next_attempt_at = current_time + timedelta(seconds=min(3600, 2 ** min(row.attempts, 12)))
        processed += 1
    return processed


def process_due(db, *, organisation_id: str, now=None, limit=DUNNING_BATCH):
    """Process one organisation in its own transaction, including legacy date-derived states."""
    timezone = _dunning_timezone(db, organisation_id, limit)
    if timezone is None:
        return 0
    row = subscription(db, organisation_id, lock=True)
    if row is None:
        return 0
    current_time = now or m.now()
    local_day = current_time.astimezone(ZoneInfo(timezone)).date()
    current = effective_state(row)
    if current == "trialing" and row.trial_ends_on and local_day >= row.trial_ends_on:
        target = "trial_ended" if trial_without_debt(db, row) else "past_due"
        transition(db, organisation_id, target, f"trial-expired:{row.trial_ends_on.isoformat()}",
                   reason="Trial ended", occurred_at=current_time)
    elif current == "active" and row.ends_on and local_day >= row.ends_on:
        transition(db, organisation_id, "closed", f"subscription-ended:{row.ends_on.isoformat()}",
                   reason="Subscription ended", occurred_at=current_time)
    created = _enqueue_due(db, row, current_time, limit)
    return created + _process_outbox(db, organisation_id, current_time, local_day, limit)
