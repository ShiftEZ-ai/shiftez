"""Persisted subscription state, monotonic transitions and bounded dunning work."""
from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError

from apps.api import models as m
from apps.api.errors import require
from packages.domain.time import aware

from .common import expected

STATES = frozenset(("trialing", "active", "past_due", "restricted", "read_only", "suspended", "closed"))
BLOCKED_WRITE_STATES = frozenset(("restricted", "read_only", "suspended", "closed"))
SAFE_WRITE_KINDS = frozenset((
    "notification.ack", "notification.unack", "notification.acknowledge", "notification.ack_all", "notification.preferences.update",
    "notification.preferences.undo", "push.subscribe", "push.rotate", "push.unsubscribe", "push.test",
    "account.end_other_sessions", "session.revoke", "agent_grant.revoke", "calendar_feed.revoke",
))

# State changes are intentionally explicit. A recovery may return to active, while a
# closed subscription remains terminal.
ALLOWED_TRANSITIONS = {
    "trialing": frozenset(("trialing", "active", "past_due", "restricted", "suspended", "closed")),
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
    if row.lifecycle_state is not None:
        return row.lifecycle_state
    return "trialing" if row.activated_on is None else "active"


def require_plan_change(row):
    require(row is None or effective_state(row) in {"trialing", "active"}, "SUBSCRIPTION_PLAN_LOCKED",
            "Resolve the subscription status before choosing a plan", 409)


def subscription(db, organisation_id: str, *, lock=False):
    query = select(m.OrganisationSubscription).where(m.OrganisationSubscription.organisation_id == organisation_id)
    if lock:
        query = query.with_for_update()
    return db.scalar(query)


def invalidate_cache(db, organisation_id: str) -> None:
    cache = db.info.get("_subscription_lifecycle_state")
    if isinstance(cache, dict):
        cache.pop(organisation_id, None)


def state(db, organisation_id: str) -> str | None:
    cache = db.info.setdefault("_subscription_lifecycle_state", {})
    if organisation_id in cache:
        return cache[organisation_id]
    current = effective_state(subscription(db, organisation_id))
    cache[organisation_id] = current
    return current


def enforce_write(db, actor, command_kind: str) -> None:
    """Refuse unsafe mutations after dunning restriction, while leaving reads and billing available."""
    if command_kind.startswith("billing.") or command_kind in SAFE_WRITE_KINDS:
        return
    current = state(db, actor.organisation_id)
    if current in BLOCKED_WRITE_STATES:
        require(False, "SUBSCRIPTION_READ_ONLY", "This organisation is read-only while its subscription is unresolved", 423,
                {"state": current})


def transition(db, organisation_id: str, to_state: str, transition_key: str, *, reason="", actor_id=None,
               occurred_at=None, source_sequence=None, target_id=None, expected_revision=None):
    """Apply one ordered transition exactly once and return its durable result.

    ``source_sequence`` lets retrying/out-of-order workers fail closed. A previously
    recorded key always returns the original row, making duplicate execution harmless.
    """
    require(to_state in STATES, "SUBSCRIPTION_STATE", "Unknown subscription lifecycle state", 422)
    require(transition_key and len(transition_key) <= 180, "TRANSITION_KEY", "A transition key is required", 422)
    existing = db.scalar(select(m.SubscriptionTransition).where(
        m.SubscriptionTransition.organisation_id == organisation_id,
        m.SubscriptionTransition.transition_key == transition_key))
    if existing is not None:
        return existing
    row = subscription(db, organisation_id, lock=True)
    require(row is not None and (target_id is None or target_id == row.id), "SUBSCRIPTION_NOT_FOUND",
            "Subscription not found", 404)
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
    # A self-transition is an idempotent lifecycle notification. Keep the
    # original occurrence timestamp stable so retries cannot create new
    # reminder dedupe keys.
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
    require(target_state in {"past_due", "restricted", "read_only", "suspended"}, "DUNNING_SCHEDULE_STATE", "Invalid dunning target", 422)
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


def enqueue_due(db, organisation_id: str, *, now=None):
    """Create due reminder rows and advance scheduled restriction states atomically."""
    current_time = now or m.now()
    row = subscription(db, organisation_id, lock=True)
    current = effective_state(row)
    if row is None or current not in {"past_due", "restricted", "read_only", "suspended"}:
        return 0
    # Keep the occurrence anchored to the latest genuine entry into past_due.
    # Repeated notifications may record past_due -> past_due transitions, but
    # those self-transitions are part of the same occurrence and must not
    # reopen every reminder. A later return from another state starts a new
    # occurrence and is intentionally selected here.
    entered = db.scalar(select(m.SubscriptionTransition.occurred_at).where(
        m.SubscriptionTransition.subscription_id == row.id,
        m.SubscriptionTransition.to_state == "past_due",
        m.SubscriptionTransition.from_state != "past_due").order_by(
            m.SubscriptionTransition.sequence.desc()).limit(1)) or row.lifecycle_changed_at or row.created_at
    entered = aware(entered)
    schedules = db.scalars(select(m.SubscriptionDunningSchedule).where(
        m.SubscriptionDunningSchedule.organisation_id == organisation_id,
        m.SubscriptionDunningSchedule.enabled.is_(True)).order_by(
            m.SubscriptionDunningSchedule.delay_seconds, m.SubscriptionDunningSchedule.id)).all()
    created = 0
    for schedule in schedules:
        due = entered + timedelta(seconds=schedule.delay_seconds)
        if due > current_time:
            continue
        current = effective_state(row)
        # A schedule is one occurrence relative to entering the dunning state.  The
        # lifecycle sequence changes when a schedule itself advances the state, so
        # including it here would create the same reminder again after every step.
        key = f"{row.id}:{entered.isoformat()}:{schedule.id}"
        if db.scalar(select(m.SubscriptionDunningOutbox.id).where(
                m.SubscriptionDunningOutbox.organisation_id == organisation_id,
                m.SubscriptionDunningOutbox.dedupe_key == key)) is not None:
            continue
        item = m.SubscriptionDunningOutbox(id=m.uid(), organisation_id=organisation_id, subscription_id=row.id,
                                           schedule_id=schedule.id, dedupe_key=key,
                                           payload={"state": current, "target_state": schedule.target_state,
                                                    "channel": schedule.channel, "sequence": row.lifecycle_sequence},
                                           next_attempt_at=current_time)
        try:
            with db.begin_nested():
                db.add(item)
                db.flush()
        except IntegrityError:
            continue
        created += 1
        if schedule.target_state != current and schedule.target_state in ALLOWED_TRANSITIONS[current]:
            transition(db, organisation_id, schedule.target_state, f"dunning-transition:{key}",
                       reason=f"Dunning schedule {schedule.name}")
    return created


def _dunning_departments(db, organisation_id):
    """Return all department boundaries through which org notifications are delivered."""
    return list(db.scalars(select(m.Department.id).where(m.Department.organisation_id == organisation_id)
                          .order_by(m.Department.id)))


def _billing_recipients(db, department_id, day):
    """Return active billing managers for one department without leaking another tenant."""
    return list(db.scalars(select(m.RoleBinding.identity_id).join(
        m.Identity, m.Identity.id == m.RoleBinding.identity_id).where(
        m.RoleBinding.department_id == department_id,
        m.RoleBinding.role == "billing",
        m.RoleBinding.revoked.is_(False),
        m.RoleBinding.starts_on <= day,
        or_(m.RoleBinding.ends_on.is_(None), m.RoleBinding.ends_on > day),
        m.Identity.disabled.is_(False))))


def _enqueue_dunning_delivery(db, item):
    """Bridge one dunning item into the durable notification/email outbox."""
    departments = _dunning_departments(db, item.organisation_id)
    if not departments:
        raise RuntimeError("DUNNING_NO_DELIVERY_BOUNDARY")
    day = m.now().date()
    for department_id in departments:
        key = f"subscription-dunning:{item.dedupe_key}:{department_id}"
        if db.scalar(select(m.Outbox.id).where(m.Outbox.event_key == key)) is not None:
            continue
        recipient_ids = _billing_recipients(db, department_id, day)
        db.add(m.Outbox(
            id=m.uid(), department_id=department_id, event_key=key,
            kind="subscription_dunning", payload={
                "recipient_ids": recipient_ids,
                "subscription_id": item.subscription_id,
                "schedule_id": item.schedule_id,
                "dedupe_key": item.dedupe_key,
                "state": item.payload.get("state"),
                "target_state": item.payload.get("target_state"),
                "channel": item.payload.get("channel", "in_app"),
                "title": "Subscription payment reminder",
                "message": "Your organisation's subscription needs attention. Open Billing to review it.",
            }, next_attempt_at=m.now()))
    db.flush()
    return len(departments)


def process_outbox(db, *, now=None, limit=100, organisation_id=None):
    """Hand due dunning work to the normal notification/email outbox.

    The dunning row is marked sent only after the durable handoff succeeds. Any
    bridge failure retains a bounded retry schedule and an actionable error code.
    """
    current_time = now or m.now()
    query = select(m.SubscriptionDunningOutbox).where(
        m.SubscriptionDunningOutbox.state.in_(("queued", "failed")),
        m.SubscriptionDunningOutbox.next_attempt_at <= current_time)
    if organisation_id is not None:
        query = query.where(m.SubscriptionDunningOutbox.organisation_id == organisation_id)
    rows = db.scalars(query.order_by(
        m.SubscriptionDunningOutbox.next_attempt_at, m.SubscriptionDunningOutbox.id).limit(limit).with_for_update()).all()
    processed = 0
    for row in rows:
        try:
            with db.begin_nested():
                _enqueue_dunning_delivery(db, row)
            row.state, row.attempts, row.last_error = "sent", row.attempts + 1, None
        except Exception as exc:
            row.attempts += 1
            row.state = "failed"
            row.last_error = type(exc).__name__[:500]
            row.next_attempt_at = current_time + timedelta(seconds=min(3600, 2 ** min(row.attempts, 12)))
        processed += 1
    return processed


def process_due(db, *, now=None, limit=100, organisation_id=None):
    current_time = now or m.now()
    if organisation_id is not None:
        row = subscription(db, organisation_id, lock=True)
        organisation = db.get(m.Organisation, organisation_id)
        local_day = current_time.astimezone(ZoneInfo(organisation.timezone)).date() if organisation else current_time.date()
        current = effective_state(row)
        if row is not None and current == "trialing" and row.trial_ends_on and local_day >= row.trial_ends_on:
            transition(db, organisation_id, "past_due", f"trial-expired:{row.trial_ends_on.isoformat()}",
                       reason="Trial ended")
        elif row is not None and current == "active" and row.ends_on and local_day >= row.ends_on:
            transition(db, organisation_id, "closed", f"subscription-ended:{row.ends_on.isoformat()}",
                       reason="Subscription ended")
        created = enqueue_due(db, organisation_id, now=current_time)
        return created + process_outbox(db, now=current_time, limit=limit, organisation_id=organisation_id)
    query = select(m.Organisation.id).join(
        m.OrganisationSubscription, m.OrganisationSubscription.organisation_id == m.Organisation.id
    ).order_by(m.Organisation.id)
    organisations = db.scalars(query.limit(limit)).all()
    return sum(process_due(db, now=current_time, limit=limit, organisation_id=ident) for ident in organisations)
