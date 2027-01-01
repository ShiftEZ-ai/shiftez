"""Leased Web Push child outboxes; all external I/O runs after the database closes."""
import base64
import hashlib
import json
import logging
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from email.utils import parsedate_to_datetime
from types import SimpleNamespace

from sqlalchemy import case, func, or_, select, update

from apps.api import models as m
from apps.api.auth import current_roles, department_roles, session_active, session_activity_state, session_limits
from apps.api.data_crypto import decrypt_secret, encrypt_secret
from apps.api.data_regions import INCOMPATIBLE_DATA_REGION, delivery_regions
from apps.api.db import organisation_engine, retry_write, transaction
from apps.api.errors import Problem, require
from apps.api.schema import require_current_schema
from apps.api.settings import WORKER_IDLE_MAX_SECONDS
from apps.api.services import branding, notifications, published_cover_alerts, pwa
from apps.api.services import pwa_transport as transport
from apps.api.services.organisation_pause import not_paused
from packages.contracts.notification_audiences import TIMED_DUTY_UNCONFIRMED
from packages.domain.time import aware
from . import organisation_faults, unsent

log = logging.getLogger('rota.worker')
COVER_CHECK_UNAVAILABLE = 'PUSH_COVER_CHECK_UNAVAILABLE'
PREPARATION_FAILED = 'PUSH_PREPARATION_FAILED'


def _sendable(event, delivery):
    return event.state in ('queued', 'retry') or (
        delivery.event_id in TIMED_DUTY_UNCONFIRMED
        and event.state == 'failed' and event.last_error == TIMED_DUTY_UNCONFIRMED[delivery.event_id])


def _cancel(event, delivery, reason):
    event.state, event.last_error, delivery.failure_code = 'superseded', reason, reason
    event.revision += 1


def _allowed(db, delivery, subscription, install, settings):
    if pwa.readiness(db, delivery.department_id, settings) != 'ready':
        return 'PUSH_DISABLED'
    identity = db.get(m.Identity, delivery.identity_id)
    roles = current_roles(db, identity.id, delivery.department_id) if identity and not identity.disabled else ()
    if not roles:
        return 'PUSH_ACCESS_ENDED'
    if subscription.state != 'active' or install.state != 'enabled' or not db.scalar(select(m.PushEnrollment.id).where(
            m.PushEnrollment.installation_id == install.id, m.PushEnrollment.department_id == delivery.department_id)):
        return 'PUSH_REVOKED'
    if subscription.browser_expiration_at and aware(subscription.browser_expiration_at) <= m.now():
        return 'PUSH_SUBSCRIPTION_EXPIRED'
    if subscription.vapid_key_id not in transport.keyring(settings):
        return 'PUSH_KEY_UNAVAILABLE'
    if delivery.event_id == 'test':
        return None
    source = db.get(m.Outbox, delivery.source_outbox_id)
    if source is None or source.department_id != delivery.department_id:
        return 'PUSH_ACCESS_ENDED'
    if not pwa.push_enabled_at_enqueue(db, source):
        return 'PUSH_DISABLED_AT_ENQUEUE'
    if pwa.classify_event(source, identity, roles) != delivery.event_id:
        return 'PUSH_EVENT_AUDIENCE_CHANGED'
    if not pwa.channel_allowed(db, delivery.department_id, identity.id, delivery.event_id, 'push'):
        return 'PUSH_OPTED_OUT'
    note = db.get(m.Notification, delivery.notification_id)
    if note is None or note.outbox_id != source.id or note.identity_id != identity.id:
        return 'PUSH_ACCESS_ENDED'
    return None if pwa.notification_reaches(db, note) else 'PUSH_ACCESS_ENDED'


def payload(db, delivery):
    policy, _ = pwa.policy(db, delivery.department_id)
    preference, _ = pwa.preferences(db, delivery.department_id, delivery.identity_id)
    detail = min([delivery.detail_cap, pwa.detail_cap(policy, preference)], key=pwa.DETAIL.get)
    subscription = db.get(m.PushSubscriptionVersion, delivery.subscription_id)
    install = db.get(m.PushInstallation, subscription.installation_id)
    session = db.get(m.Session, install.session_id) if install.session_id else None
    department = db.get(m.Department, delivery.department_id)
    settings = db.bind.get_execution_options().get('rota_write_settings')
    if session is None or not session_active(session_activity_state(db, session, department.revision),
                                             limits=session_limits(department, settings) if settings else None):
        detail = 'generic'
    if delivery.event_id == 'test':
        title, body = branding.settings(db)['short_name'], policy['test_message']
    else:
        title, body = pwa.alert_words(db, policy, detail, delivery.event_id, db.get(m.Outbox, delivery.source_outbox_id),
            db.get(m.Identity, delivery.identity_id), db.get(m.Notification, delivery.notification_id) if delivery.notification_id else None)
    actor = SimpleNamespace(identity_id=delivery.identity_id, department_id=delivery.department_id,
                            person_id=db.get(m.Identity, delivery.identity_id).person_id,
                            roles=current_roles(db, delivery.identity_id, delivery.department_id))
    return json.dumps({'v': 1, 'notification_id': delivery.notification_id, 'delivery_id': delivery.id,
        'title': title, 'body': body, 'url': '/n/' + delivery.notification_id if delivery.notification_id else '/#inbox',
        'tag': delivery.notification_id or delivery.id,
        # A predecessor service worker badges `unread`, the count its tab lists; a current one badges `unread_current`,
        # which also counts the notice kinds a current tab shows.
        'unread': notifications.unread_snapshot(db, actor, kinds=frozenset()),
        'unread_current': notifications.unread_snapshot(db, actor, kinds=frozenset(pwa.NOTICE_KINDS))['count']},
        separators=(',', ':')).encode()


def _authorization(db, settings, config, key_id, origin):
    state = db.get(m.PushProviderState, (origin, key_id))
    if state is None:
        state = m.PushProviderState(origin=origin, key_id=key_id, paused=False)
        db.add(state)
    # A provider row is shared by organisations. A historical pause must not make every sender stop.
    # Only a rate-limit cooldown is shared at this boundary.
    state.paused = False
    if state.cooldown_until and aware(state.cooldown_until) > m.now():
        return None, state
    context = 'pwa-vapid:' + origin + ':' + key_id
    if state.expires_at and aware(state.expires_at) > m.now() + timedelta(seconds=config.jwt_refresh_margin_seconds):
        return decrypt_secret(state.authorization_ciphertext, context, settings), state
    expiry = m.now() + timedelta(seconds=config.jwt_lifetime_seconds)
    authorization = transport.authorization(settings, key_id, origin, int(expiry.timestamp()))
    state.authorization_ciphertext = encrypt_secret(authorization, context, settings)
    state.expires_at = expiry
    return authorization, state


def _due():
    return (m.Outbox.kind == 'push', not_paused(m.Outbox.department_id), m.Outbox.state.in_(('queued', 'retry')),
            m.Outbox.next_attempt_at <= m.now(),
            or_(m.PushTransportLease.outbox_id.is_(None), m.PushTransportLease.until <= m.now()))


def _free_slots(db, config):
    active_by_department = dict(db.execute(select(m.Outbox.department_id, func.count()).join(
        m.PushTransportLease, m.PushTransportLease.outbox_id == m.Outbox.id).where(
        m.PushTransportLease.until > m.now()).group_by(m.Outbox.department_id)).all())
    return max(0, config.max_inflight - sum(active_by_department.values())), active_by_department


def next_batch(db, resting=()):
    """The due pushes of the next batch by organisation. Departments take turns, whichever organisation they are in."""
    config = pwa.system(db)[0]
    slots = _free_slots(db, config)[0] if config.enabled else 0
    if not slots:
        return {}
    turn = func.row_number().over(partition_by=m.Outbox.department_id, order_by=(m.Outbox.next_attempt_at, m.Outbox.id))
    batch = {}
    for event_id, organisation_id in db.execute(select(m.Outbox.id, m.Department.organisation_id).join(
            m.PushDelivery, m.PushDelivery.outbox_id == m.Outbox.id).join(
            m.Department, m.Department.id == m.Outbox.department_id).outerjoin(
            m.PushTransportLease, m.PushTransportLease.outbox_id == m.Outbox.id).where(
            *_due(), m.Department.organisation_id.not_in(resting)).order_by(
            turn, m.Outbox.next_attempt_at, m.Outbox.id).limit(min(slots, config.batch_size))):
        batch.setdefault(organisation_id, []).append(event_id)
    return batch


def claim_batch(db, settings, event_ids):
    """Claim these pushes of the one organisation the transaction names. What changed since next_batch is left out."""
    require_current_schema(db)
    config = pwa.system(db)[0]
    if not config.enabled:
        return []
    slots, active_by_department = _free_slots(db, config)
    if not slots:
        return []
    order = {event_id: place for place, event_id in enumerate(event_ids)}
    organisation_id = db.info['rota_organisation_id']
    rows = db.execute(select(m.Outbox, m.PushDelivery).join(m.PushDelivery, m.PushDelivery.outbox_id == m.Outbox.id)
        .join(m.Department, m.Department.id == m.Outbox.department_id)
        .outerjoin(m.PushTransportLease, m.PushTransportLease.outbox_id == m.Outbox.id)
        .where(m.Department.organisation_id == organisation_id, m.Outbox.id.in_(event_ids), *_due())
        .order_by(case(order, value=m.Outbox.id)).limit(slots).with_for_update(skip_locked=True, of=m.Outbox)).all()
    prepared, per_department = [], {}
    for event, delivery in rows:
        if delivery.department_id != event.department_id:
            # Only the outbox is known to belong to this organisation.
            event.state, event.last_error = 'failed', 'PUSH_ACCESS_ENDED'
            event.revision += 1
            continue
        policy = pwa.policy(db, delivery.department_id)[0]
        claimed = per_department.get(delivery.department_id, 0)
        if (claimed >= policy['delivery']['batch_size'] or
                claimed + active_by_department.get(delivery.department_id, 0) >= policy['delivery']['concurrency']):
            continue
        per_department[delivery.department_id] = claimed + 1
        if aware(delivery.expires_at) <= m.now():
            _cancel(event, delivery, 'PUSH_EXPIRED'); continue
        subscription = db.get(m.PushSubscriptionVersion, delivery.subscription_id)
        install = db.get(m.PushInstallation, subscription.installation_id)
        denied = _allowed(db, delivery, subscription, install, settings)
        if denied:
            if denied == 'PUSH_SUBSCRIPTION_EXPIRED':
                subscription.state, subscription.revoked_reason = 'expired', 'browser_expired'
                install.state, install.state_reason = 'repair_required', 'subscription_expired'
            _cancel(event, delivery, denied); continue
        try:
            endpoint = decrypt_secret(subscription.endpoint_ciphertext, pwa.context(subscription, 'endpoint'), settings)
            origin = transport.endpoint_origin(endpoint, config)
            authorization, provider = _authorization(db, settings, config, subscription.vapid_key_id, origin)
            if authorization is None:
                event.next_attempt_at = provider.cooldown_until
                event.last_error = 'PUSH_PROVIDER_COOLDOWN'
                continue
        except Exception as exc:
            if organisation_faults.everyones(exc):
                raise  # it says nothing about this push, which a cancellation would lose
            _cancel(event, delivery, getattr(exc, 'code', PREPARATION_FAILED)); continue
        lease = db.get(m.PushTransportLease, event.id)
        if lease is None:
            lease = m.PushTransportLease(outbox_id=event.id, owner=m.uid(), generation=1,
                                        until=m.now() + timedelta(seconds=config.lease_seconds))
            db.add(lease)
        else:
            lease.owner, lease.generation, lease.until = m.uid(), lease.generation + 1, m.now() + timedelta(seconds=config.lease_seconds)
        event.attempts += 1; event.revision += 1
        if delivery.event_id in TIMED_DUTY_UNCONFIRMED:
            # An expired lease cannot replay a timed alert after uncertain provider acceptance.
            event.state, event.last_error = 'failed', TIMED_DUTY_UNCONFIRMED[delivery.event_id]
        subscription.last_attempt_at = m.now()
        prepared.append({'outbox_id': event.id, 'department_id': delivery.department_id, 'generation': lease.generation,
            'organisation_id': organisation_id,
            'owner': lease.owner, 'authorization': authorization,
            'timeout': config.timeout_seconds, 'origin': origin, 'key_id': subscription.vapid_key_id,
            'concurrency': policy['delivery']['concurrency']})
    return prepared


def _retry_after(value):
    if value is None:
        return 0
    try:
        return max(0, int(value))
    except ValueError:
        try:
            return max(0, int((parsedate_to_datetime(value) - m.now()).total_seconds()))
        except (ValueError, TypeError, OverflowError):
            return 0


def finish(db, claim, status, retry_after, duration_ms, *, unsent_because=None):
    """`unsent_because`: why the provider was never asked. Even a timed duty alert may then be tried again."""
    lease = db.get(m.PushTransportLease, claim['outbox_id'])
    if lease is None or lease.owner != claim['owner'] or lease.generation != claim['generation']:
        return False
    event = db.get(m.Outbox, claim['outbox_id'])
    delivery = db.scalar(select(m.PushDelivery).where(m.PushDelivery.outbox_id == event.id))
    subscription = db.get(m.PushSubscriptionVersion, delivery.subscription_id)
    lease.until = m.now()
    if not _sendable(event, delivery):
        outcome = 'cancelled_in_flight'
    elif status is not None and 200 <= status < 300:
        event.state, event.last_error = 'sent', None
        delivery.accepted_at = subscription.last_accepted_at = m.now()
        subscription.consecutive_failures = 0
        outcome = 'accepted'
    elif status in (404, 410):
        subscription.state, subscription.revoked_reason = 'expired', 'provider_expired'
        install = db.get(m.PushInstallation, subscription.installation_id)
        if not db.scalar(select(m.PushSubscriptionVersion.id).where(m.PushSubscriptionVersion.installation_id == install.id,
                m.PushSubscriptionVersion.state == 'active', m.PushSubscriptionVersion.id != subscription.id)):
            install.state, install.state_reason = 'repair_required', 'subscription_expired'
        siblings = select(m.PushDelivery.outbox_id).where(m.PushDelivery.subscription_id == subscription.id)
        db.execute(update(m.Outbox).where(m.Outbox.id.in_(siblings), m.Outbox.state.in_(('queued', 'retry')))
            .values(state='superseded', last_error='PUSH_SUBSCRIPTION_EXPIRED'))
        event.state, event.last_error = 'failed', 'PUSH_SUBSCRIPTION_EXPIRED'
        outcome = 'subscription_expired'
    elif (delivery.event_id in TIMED_DUTY_UNCONFIRMED and not unsent_because
          and (status is None or status >= 500)):
        event.state, event.last_error = 'failed', TIMED_DUTY_UNCONFIRMED[delivery.event_id]
        outcome = 'unconfirmed'
        subscription.consecutive_failures += 1
    elif status is None or status == 429 or status >= 500:
        policy = pwa.policy(db, delivery.department_id)[0]
        retry = policy['retry']
        base = min(retry['max_seconds'], retry['base_seconds'] * 2 ** min(event.attempts - 1, 30))
        # CSPRNG jitter is bounded by the configured delay, shared cooldown is database-owned.
        delay = max(_retry_after(retry_after), base + secrets.randbelow(max(1, base // 4)))
        remaining = max(0, (aware(delivery.expires_at) - m.now()).total_seconds())
        # A provider delay beyond TTL expires the delivery; never overflow datetime or retry early.
        due = m.now() + timedelta(seconds=min(delay, remaining))
        event.next_attempt_at = due
        event.last_error = unsent_because or (
                            'PUSH_RATE_LIMITED' if status == 429 else 'PUSH_PROVIDER_UNAVAILABLE')
        if status == 429:
            provider = db.get(m.PushProviderState, (claim['origin'], claim['key_id']))
            provider.cooldown_until = max(aware(provider.cooldown_until) if provider.cooldown_until else m.now(), due)
        event.state = 'retry' if event.attempts < retry['max_attempts'] and delay < remaining else 'failed'
        outcome = 'retrying' if event.state == 'retry' else 'retry_exhausted'
        if not unsent_because:
            subscription.consecutive_failures += 1
    else:
        event.state, event.last_error = 'failed', 'PUSH_PROVIDER_' + str(status)
        outcome = 'configuration' if status in (401, 403) else 'protocol'
        if status in (401, 403):
            # A credential rejection applies to this subscription, not every organisation using the provider.
            subscription.consecutive_failures += 1
    delivery.service_status, delivery.failure_code = status, None if outcome == 'accepted' else outcome
    if unsent_because == INCOMPATIBLE_DATA_REGION and outcome != 'cancelled_in_flight':
        delivery.failure_code = unsent_because
    delivery.revision += 1; event.revision += 1
    from apps.api import live
    live.signal(db, event.department_id, scope="inbox", id=event.id)
    db.add(m.PushAttempt(delivery_id=delivery.id, attempt=event.attempts, duration_ms=duration_ms, status=status, outcome=outcome))
    return True


def _send(engine, settings, claim):
    asked = []
    try:
        return _send_claimed(engine, settings, claim, asked)
    except Exception:
        if not asked:
            unsent.remember(engine, 'push', claim['organisation_id'],
                            lambda db: finish(db, claim, None, None, 0, unsent_because=PREPARATION_FAILED))
        raise


def _send_claimed(engine, settings, claim, asked):
    engine = organisation_engine(engine.execution_options(rota_defer_busy_writer=False), claim['organisation_id'])
    # A fresh projection narrows privacy/access immediately before I/O; no transaction spans the send.
    denied, prepared = None, None
    with transaction(engine) as db:
        lease = db.get(m.PushTransportLease, claim['outbox_id'])
        if lease is None or lease.owner != claim['owner'] or lease.generation != claim['generation']:
            return claim['department_id']
        event = db.get(m.Outbox, claim['outbox_id'])
        row = db.execute(delivery_regions(db, m.PushDelivery).where(
            m.PushDelivery.outbox_id == event.id, m.PushDelivery.department_id == claim['department_id'])).one_or_none()
        if row is None or event.department_id != claim['department_id']:
            # A stale claim cannot finish a different tenant's lease.
            log.warning('push_claim_owner_changed', extra={'outbox_id': event.id, 'error_code': 'PUSH_ACCESS_ENDED'})
            return claim['department_id']
        delivery, organisation_id, stored = row
        subscription = db.get(m.PushSubscriptionVersion, delivery.subscription_id)
        install = db.get(m.PushInstallation, subscription.installation_id)
        denied = _allowed(db, delivery, subscription, install, settings)
        if not _sendable(event, delivery) or aware(delivery.expires_at) <= m.now():
            denied = 'PUSH_EXPIRED_OR_CANCELLED'
        provider = db.get(m.PushProviderState, (claim['origin'], claim['key_id']))
        if provider and provider.cooldown_until and aware(provider.cooldown_until) > m.now():
            # Release the lease without consuming a network attempt; shared cooldown owns the next claim.
            denied = 'PUSH_PROVIDER_COOLDOWN'
        if not denied and (not organisation_id or not settings.data_regions.compatible(stored)):
            denied = INCOMPATIBLE_DATA_REGION
        if not denied and delivery.event_id == published_cover_alerts.KIND:
            try:
                with db.begin_nested():
                    source = db.get(m.Outbox, delivery.source_outbox_id)
                    if not published_cover_alerts.still_short(db, source):
                        denied = 'PUSH_COVER_NO_LONGER_SHORT'
            except Exception:
                denied = COVER_CHECK_UNAVAILABLE
        if not denied:
            try:
                config = pwa.system(db)[0]
                endpoint = decrypt_secret(subscription.endpoint_ciphertext, pwa.context(subscription, 'endpoint'), settings)
                origin = transport.endpoint_origin(endpoint, config)
                require(origin == claim['origin'] and settings.data_regions.permits_provider(
                    'push', origin.removeprefix('https://')), INCOMPATIBLE_DATA_REGION,
                    'This deployment cannot deliver to this push provider', 409)
                keys = {field: decrypt_secret(getattr(subscription, field + '_ciphertext'), pwa.context(subscription, field), settings)
                        for field in ('p256dh', 'auth')}
                policy = pwa.policy(db, delivery.department_id)[0]
                remaining = max(0, int((aware(delivery.expires_at) - m.now()).total_seconds()))
                topic = base64.urlsafe_b64encode(hashlib.sha256((delivery.notification_id or delivery.id).encode()).digest()).decode()[:32]
                urgency = policy['event_defaults'].get(delivery.event_id, {}).get('urgency', 'normal')
                body, headers = transport.encode({'endpoint': endpoint, 'keys': keys}, payload(db, delivery),
                    claim['authorization'], ttl=remaining, topic=topic, urgency=urgency)
                prepared = endpoint, body, headers, min(config.timeout_seconds, WORKER_IDLE_MAX_SECONDS)
            except Exception as exc:
                if organisation_faults.everyones(exc):
                    raise  # as in claim_batch: it says nothing about this push
                denied = getattr(exc, 'code', PREPARATION_FAILED)
    if denied in (COVER_CHECK_UNAVAILABLE, INCOMPATIBLE_DATA_REGION):
        retry_write(engine, lambda db: finish(db, claim, None, None, 0, unsent_because=denied))
        return claim['department_id']
    if denied:
        def cancel(db):
            lease = db.get(m.PushTransportLease, claim['outbox_id'])
            if lease is None or lease.owner != claim['owner'] or lease.generation != claim['generation']:
                return
            event = db.get(m.Outbox, claim['outbox_id'])
            delivery = db.scalar(select(m.PushDelivery).where(m.PushDelivery.outbox_id == event.id))
            if denied != 'PUSH_PROVIDER_COOLDOWN':
                _cancel(event, delivery, denied)
                from apps.api import live
                live.signal(db, event.department_id, scope='inbox', id=event.id)
            else:
                event.attempts -= 1
                if delivery.event_id in TIMED_DUTY_UNCONFIRMED:
                    event.state, event.last_error = 'retry', denied
                    event.revision += 1
            lease.until = m.now()
        retry_write(engine, cancel)
        return claim['department_id']
    asked.append(claim['outbox_id'])
    started = time.monotonic()
    try:
        status, retry_after = transport.post(*prepared)
    except Exception:
        status, retry_after = None, None
    elapsed = int((time.monotonic() - started) * 1000)
    retry_write(engine, lambda db: finish(db, claim, status, retry_after, elapsed))
    return claim['department_id']


def claim_pending(engine, settings):
    """Claim the next batch, each organisation's part in a transaction of its own that names it."""
    with transaction(engine) as db:
        batch = next_batch(db, organisation_faults.resting(engine, 'pushes'))
    claims = []
    for organisation_id, event_ids in batch.items():
        try:
            claims += retry_write(organisation_engine(engine, organisation_id), lambda db: claim_batch(db, settings, event_ids))
        except Exception as exc:
            if not organisation_faults.failed(engine, 'pushes', organisation_id, exc, 'push_claim_failed',
                                              one_may_fill_the_disk=True):
                continue
            if not claims and organisation_faults.database_fault(exc):
                raise
            break  # what is claimed must be sent: a timed duty alert is not claimed twice
        organisation_faults.passed(engine, 'pushes')
    else:
        organisation_faults.finished(engine, 'pushes')
    return claims


def dispatch_pending(engine, settings):
    unsent.put_back(engine, 'push')
    claims = claim_pending(engine, settings)
    if not claims:
        return set()
    with ThreadPoolExecutor(max_workers=len(claims)) as pool:
        futures = {pool.submit(_send, engine, settings, claim): claim for claim in claims}
        departments = set()
        for future, claim in futures.items():
            try:
                departments.add(future.result())
            except Exception as exc:
                organisation_id = claim['organisation_id']
                if organisation_faults.failed(engine, 'pushes', organisation_id, exc, 'push_send_failed'):
                    if organisation_faults.everyones(exc):
                        raise
        return departments
