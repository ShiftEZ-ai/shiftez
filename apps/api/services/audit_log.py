"""Bounded audit runs; raw history and export retain every immutable event."""
import base64
import binascii
from collections import Counter
from dataclasses import dataclass
import hmac
import re
from copy import deepcopy
import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import Date, Text, and_, case, cast, func, literal, or_, select, true, tuple_, union_all
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH
from sqlalchemy.orm import aliased

from apps.api import models as m
from apps.api.auth import (SESSION_EVENT_REASONS, can_read_rules, department_person, require_catalogue_read,
                           require_permission, require_role)
from apps.api.request_context import get_request_context
from apps.api.data_crypto import configured_data_key
from apps.api.errors import require
from apps.api.serialization import bulk_result_rows, json_array_rows, json_value, record, records_many
from packages.contracts.audit import (AUDIT_ACTION_CATALOGUE, AUDIT_GROUP_ACTIONS, ORGANISATION_AUDIT_GROUP,
                                      SYSTEM_ROLE_GRANT_LABELS, audit_summary)
from packages.contracts import schemas as s
from packages.domain.time import aware

AUDIT_CURSOR_OVERLAP_SECONDS = 60
AUDIT_INPUT_CHANGES_PAGE_LIMIT = 100
AUDIT_SIEM_LINE_MAX_BYTES = 64 * 1024
_AUDIT_EXPORT_CURSOR_VERSION = "v1"
_AUDIT_EXPORT_CURSOR_PURPOSE = b"audit-export-cursor:v1"
FORMER_STAFF_MEMBER = "Former staff member"
_PERSON_ID_DETAIL_KEYS = (
    'person_id', 'previous_person_id', 'recipient_person_id', 'proposer_person_id', 'invitee_person_id',
)
_IDENTITY_OR_PERSON_ID_DETAIL_KEYS = (
    'identity_id', 'recipient_identity_id', 'invitee_id', 'recipient_id',
    'delegator_id', 'delegate_id', 'target_id',
)
_PERSON_NAME_DETAIL_KEYS = (
    'person_name', 'display_name', 'invitee_name', 'recipient_name',
    'proposer_name', 'actor_display_name', 'recipient_display_name', 'identity_display_name',
)


def record_export(db, actor, correlation_id, collection, view_hash, format, row_count, *,
                  truncated=False, privacy_mode="standard", target_scope="department",
                  private=False, target_id=None, reason="Exported collection", schedule_detail=None):
    """Keep private drafts opaque. Correlation and actor belong to the event, never its detail."""
    if private:
        return record_event(db, actor, f"{collection}.export", reason="Private draft operation",
                            detail={"private": True}, correlation_id=correlation_id)
    return record_event(db, actor, f"{collection}.export", target_type=collection, target_id=target_id, reason=reason,
                        correlation_id=correlation_id, detail={
                            **(schedule_detail or {}), "collection": collection, "view_hash": view_hash,
                            "format": format, "row_count": row_count, "truncated": truncated,
                            "privacy_mode": privacy_mode, "target_scope": target_scope,
                        })


def record_client_export(db, actor, correlation_id, value, *, idempotency_key=None):
    """Reauthorize retries too. Only an opaque, actor-scoped event ID survives the retry key."""
    from apps.api.snapshots import snapshot_hash
    from .common import scoped
    from .workspace_access import access_record

    collection = value.collection
    if collection == "people":
        require_catalogue_read(actor, "people")
    elif collection == "schedule":
        require_role(actor, "staff", *s.PERMISSIONS["schedule.read_team"])
    elif collection == "rota_check":
        require_permission(actor, "planning.read")
    elif collection == "rule":
        require_permission(actor, "rules.read")
        if value.workspace_id:
            from .rule_catalogue import rules_source
            rules_source(db, actor, value.workspace_id, baseline_id=value.baseline_id)
    else:
        require_role(actor, "admin")
    if value.team:
        require_permission(actor, "schedule.read_team")
    private = False
    if value.workspace_id:
        require_permission(actor, "planning.read")
        workspace = scoped(db, m.Workspace, value.workspace_id, actor)
        private = access_record(db, workspace)["visibility"] == "private"
    scope = "team" if value.team else "personal" if collection == "schedule" and not value.workspace_id else "department"
    event_id = None
    if idempotency_key:
        # BEGIN IMMEDIATE on SQLite. On Postgres lock only this identity before checking the PK.
        if db.get_bind().dialect.name == "postgresql":
            db.execute(select(m.Identity.id).where(m.Identity.id == actor.identity_id).with_for_update())
        digest = snapshot_hash({"export": idempotency_key, "department": actor.department_id,
                                "actor": actor.identity_id, "organisation": actor.organisation_id})
        event_id = str(UUID(digest[:32], version=5))
        prior = db.scalar(select(m.AuditEvent).where(m.AuditEvent.id == event_id,
                          m.AuditEvent.department_id == actor.department_id, m.AuditEvent.actor_id == actor.identity_id))
        if prior:
            require(prior.action == f"{collection}.export" and (prior.detail == {"private": True} if private else
                    all(prior.detail.get(k) == v for k, v in {"format": value.format, "view_hash": value.view_hash,
                        "row_count": value.row_count, "truncated": value.truncated, "target_scope": scope}.items())),
                    "IDEMPOTENCY_CONFLICT", "This key already recorded a different export", 409)
            return
    event = record_export(db, actor, correlation_id, collection, value.view_hash, value.format, value.row_count,
                          truncated=value.truncated, privacy_mode="client", target_scope=scope, private=private)
    if event_id:
        event.id = event_id


@dataclass(frozen=True)
class AuditExportCursor:
    """Decoded state of an opaque audit export cursor."""
    mode: Literal["tail", "drain"]
    since_ts: datetime | None = None
    after_ts: datetime | None = None
    after_id: str | None = None
    high_water: datetime | None = None
    rescan_from: datetime | None = None


def _export_cursor_key(settings) -> bytes:
    key = configured_data_key(settings)
    if key is None:
        require(settings.environment in {"development", "test"}, "AUDIT_CURSOR_UNCONFIGURED",
                "Audit export cursor signing is unavailable; contact the administrator", 503)
        key = b"audit-export-cursor:development:v1"
    return hmac.digest(key, _AUDIT_EXPORT_CURSOR_PURPOSE, "sha256")


def _export_cursor_mac(key: bytes, organisation_id: str, department_id: str, payload_bytes: bytes) -> bytes:
    context = (_AUDIT_EXPORT_CURSOR_PURPOSE + b"\x00" + organisation_id.encode("utf-8")
               + b"\x00" + department_id.encode("utf-8") + b"\x00" + payload_bytes)
    return hmac.digest(key, context, "sha256")


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64u_decode(text: str) -> bytes:
    if not text or "=" in text:
        raise ValueError("Invalid base64url segment")
    raw = base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)
    if _b64u_encode(raw) != text:
        raise ValueError("Non-canonical base64url segment")
    return raw


def encode_export_cursor(state: AuditExportCursor, organisation_id: str, department_id: str, settings) -> str:
    """Seal an audit export cursor bound to one organisation and department."""
    if state.mode == "tail":
        payload = {"m": "tail", "s": aware(state.since_ts).astimezone(timezone.utc).isoformat()}
    else:
        payload = {
            "m": "drain",
            "t": aware(state.after_ts).astimezone(timezone.utc).isoformat(),
            "i": state.after_id,
            "h": aware(state.high_water).astimezone(timezone.utc).isoformat(),
            "r": aware(state.rescan_from).astimezone(timezone.utc).isoformat(),
        }
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    sig = _export_cursor_mac(_export_cursor_key(settings), organisation_id, department_id, payload_bytes)
    return f"{_AUDIT_EXPORT_CURSOR_VERSION}.{_b64u_encode(payload_bytes)}.{_b64u_encode(sig)}"


def decode_export_cursor(token: str, organisation_id: str, department_id: str, settings) -> AuditExportCursor:
    """Verify and decode an opaque audit export cursor for the caller's department."""
    try:
        if not isinstance(token, str) or not token:
            raise ValueError
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != _AUDIT_EXPORT_CURSOR_VERSION:
            raise ValueError
        payload_bytes = _b64u_decode(parts[1])
        sig = _b64u_decode(parts[2])
        expected = _export_cursor_mac(_export_cursor_key(settings), organisation_id, department_id, payload_bytes)
        if not hmac.compare_digest(sig, expected):
            raise ValueError
        payload = json.loads(payload_bytes.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError
        mode = payload.get("m")
        if mode == "tail":
            if set(payload.keys()) != {"m", "s"} or not isinstance(payload["s"], str):
                raise ValueError
            return AuditExportCursor(mode="tail", since_ts=aware(datetime.fromisoformat(payload["s"])).astimezone(timezone.utc))
        if mode == "drain":
            if set(payload.keys()) != {"m", "t", "i", "h", "r"}:
                raise ValueError
            if not all(isinstance(payload[k], str) for k in ("t", "i", "h", "r")):
                raise ValueError
            after_ts = aware(datetime.fromisoformat(payload["t"])).astimezone(timezone.utc)
            high_water = aware(datetime.fromisoformat(payload["h"])).astimezone(timezone.utc)
            rescan_from = aware(datetime.fromisoformat(payload["r"])).astimezone(timezone.utc)
            after_id = payload["i"]
            if not 1 <= len(after_id) <= 36 or after_ts > high_water or rescan_from > high_water:
                raise ValueError
            return AuditExportCursor(mode="drain", after_ts=after_ts, after_id=after_id,
                                     high_water=high_water, rescan_from=rescan_from)
        raise ValueError
    except (TypeError, ValueError, UnicodeError, binascii.Error):
        require(False, "INVALID_CURSOR", "Invalid or expired audit export cursor")


def apply_export_cursor(query, state: AuditExportCursor | None):
    """Apply chronological ordering and cursor bounds to an audit export query."""
    e = m.AuditEvent
    ordered = query.order_by(None).order_by(e.created_at.asc(), e.id.asc())
    if state is None:
        return ordered
    if state.mode == "tail":
        return ordered.where(e.created_at >= state.since_ts)
    return ordered.where(
        or_(e.created_at > state.after_ts, and_(e.created_at == state.after_ts, e.id > state.after_id)),
        e.created_at <= state.high_water,
    )


def next_export_cursor(state: AuditExportCursor | None, page_rows, peek_ts, poll_now: datetime, *, truncated: bool) -> AuditExportCursor:
    """Compute the next export cursor preserving bounded tail overlap and deterministic burst draining."""
    overlap = timedelta(seconds=AUDIT_CURSOR_OVERLAP_SECONDS)
    now_utc = aware(poll_now).astimezone(timezone.utc)
    tail_floor = now_utc - overlap

    if state is not None and state.mode == "drain":
        if truncated and page_rows:
            last_id, last_raw_ts = page_rows[-1]
            return AuditExportCursor(
                mode="drain",
                after_ts=aware(last_raw_ts).astimezone(timezone.utc),
                after_id=last_id,
                high_water=state.high_water,
                rescan_from=state.rescan_from,
            )
        return AuditExportCursor(mode="tail", since_ts=state.rescan_from)

    prev_since = state.since_ts if state is not None else None
    next_since = max(prev_since, tail_floor) if prev_since is not None else tail_floor

    if truncated and page_rows:
        last_id, last_raw_ts = page_rows[-1]
        last_ts = aware(last_raw_ts).astimezone(timezone.utc)
        peek_utc = aware(peek_ts).astimezone(timezone.utc) if peek_ts is not None else last_ts
        high_water = max(now_utc, last_ts, peek_utc, next_since)
        return AuditExportCursor(
            mode="drain",
            after_ts=last_ts,
            after_id=last_id,
            high_water=high_water,
            rescan_from=next_since,
        )
    return AuditExportCursor(mode="tail", since_ts=next_since)


def former_staff_label(person_id: str | None = None) -> str:
    return f"{FORMER_STAFF_MEMBER} {person_id[:8]}" if person_id else FORMER_STAFF_MEMBER


def validate_dates(start: date | None, end: date | None):
    for day in (start, end):
        require(day is None or date(2000, 1, 1) <= day <= date(2100, 12, 31),
                "INVALID_DATE", "Choose dates between 2000 and 2100")
    require(not (start and end) or start <= end, "INVALID_RANGE", "The start date must be on or before the end date")


ABSENCE_WITHDRAWAL_REASON = 'Absence withdrawn'
REQUEST_WITHDRAWAL_REASON = 'Request withdrawn'
BULK_WITHDRAWAL_REASON = 'Requests withdrawn'
# Every character str.strip() removes (as reason validation does), for the same trim in SQL.
_TRAILING = ''.join(chr(code) for code in range(0x3001) if chr(code).isspace())
BULK_MIXED_WITHDRAWAL_REASON = 'Bulk changes including withdrawals'
NO_BULK_CHANGES_REASON = 'No bulk changes applied'
AMBIGUOUS_DECISION_REASON = 'Request decision recorded'
SHARED_DECISION_STATES = {'approved', 'rejected', 'withdrawn'}
_OVERTIME_WITHDRAWAL_FIELDS = {'withdrawn_from', 'withdrawn_facts', 'previous_decision_reason', 'previous_decided_at'}


def _owns_revoked_session(identity_id):
    """Legacy commands can lack an owner and sessions can be pruned. Every known owner must agree."""
    event = m.AuditEvent
    paired = aliased(m.AuditEvent)
    owners = union_all(
        select(event.detail['identity_id'].as_string().label('owner')).correlate(event),
        select(m.Session.identity_id).where(
            m.Session.department_id == event.department_id,
            m.Session.id == event.target_id,
        ).correlate(event),
        select(paired.detail['identity_id'].as_string()).where(
            paired.department_id == event.department_id,
            paired.action == 'auth.session_revoke',
            paired.correlation_id == event.correlation_id,
            paired.target_id == event.target_id,
        ).correlate(event),
    ).subquery()
    # MIN and MAX ignore absent IDs and both return NULL when no owner is known.
    return select(and_(func.min(owners.c.owner) == identity_id,
                       func.max(owners.c.owner) == identity_id)).scalar_subquery()


def authentication_read_scope(actor):
    """An operator without an admin or auditor role reads only its own account activity. Support access reads no billing:
    not which plan was chosen or ended, no billing details, not that a payment arrived, and not that a plan's limit refused a change."""
    if actor.support_grant_id is not None:
        e = m.AuditEvent
        said = [func.coalesce(value, '') for value in (e.detail['command_kind'].as_string(), e.detail['item_kinds'].as_string(),
                                                        e.detail['error_code'].as_string())]
        return and_(~e.action.startswith('billing.', autoescape=True), ~e.action.startswith('organisation.payment.', autoescape=True),
                    ~said[0].startswith('billing.', autoescape=True),
                    ~said[1].contains('"billing.', autoescape=True), ~said[2].startswith('PLAN_', autoescape=True))
    if actor.permits('operator') and not actor.permits('admin', 'auditor'):
        e = m.AuditEvent
        # Session events name their session's owner; a first sign-in's actor is the person signing in.
        owner = func.coalesce(e.detail['identity_id'].as_string(), e.actor_id)
        auth_actions = (*SESSION_EVENT_REASONS, 'account.first_sign_in')
        session_scope = or_(
            ~e.action.in_((*auth_actions, 'session.revoke')),
            and_(e.action == 'session.revoke', _owns_revoked_session(actor.identity_id)),
            and_(e.action.in_(auth_actions), owner == actor.identity_id),
        )
        account_scope = or_(~e.action.in_(('account.invite_accepted', 'account.password_reset',
                                           'account.password_change', 'account.reset_link',
                                           'account.end_other_sessions', 'account.end_sessions')),
                          e.actor_id == actor.identity_id)
        return and_(session_scope, account_scope)
    return true()


def without_overtime_withdrawal(overtime):
    return {key: value for key, value in overtime.items() if key not in _OVERTIME_WITHDRAWAL_FIELDS}


def withdrawal_wording(kind):
    return ABSENCE_WITHDRAWAL_REASON if kind == 'absence_report' else REQUEST_WITHDRAWAL_REASON


def erased_people(organisation_id, person_ids=None):
    """A leaver's audited erasure is the disclosure boundary across their departments."""
    event = aliased(m.AuditEvent)
    departments = select(m.Department.id).where(m.Department.organisation_id == organisation_id)
    query = select(event.target_id).where(event.action == 'person.anonymise', event.target_id.is_not(None),
                                         event.department_id.in_(departments))
    return query if person_ids is None else query.where(event.target_id.in_(person_ids))


def can_read_withdrawal(actor, request, author):
    return and_(func.coalesce(author == actor.identity_id, False),
                ~request.person_id.in_(erased_people(actor.organisation_id)))


def bulk_request_events(db, receipt, targets, *, patterns=False):
    event = m.AuditEvent
    if not targets:
        return set()
    actions = ('request.decide', 'request.undo')
    if patterns:
        actions += ('availability_pattern.decide', 'availability_pattern.undo', 'availability_pattern.propose',
                    'availability_pattern.end', 'availability_pattern.restore')
    return set(db.execute(select(event.target_id, event.action).where(event.department_id == receipt.department_id,
        event.actor_id == receipt.actor_id, event.detail['receipt_id'].as_string() == receipt.id,
        event.action.in_(actions), event.target_id.in_(targets))))


def withdrawal_inverse(db, source, targets=None):
    """Replace the shared wording in a withdrawal-derived saved inverse."""
    if source.command_kind != 'bulk.apply':
        return None
    result = source.result
    reverse = result.get('undo') or {}
    payload = reverse.get('payload') or {}
    reason = payload.get('reason') or ''
    if (reverse.get('kind') != 'bulk.apply' or payload.get('undo_of') != source.id
            or not reason.startswith('Undo: ')
            or reason == 'Undo: ' + BULK_MIXED_WITHDRAWAL_REASON):
        return None
    # A cut can end in a space, stripped on newer receipts only: compare without trailing space.
    generated = reason.removeprefix('Undo: ').rstrip()
    inverses = {(item.get('item_kind'), item.get('target_id')): item
                for item in reversed(payload.get('items', []))}
    withdrawals, undone = set(), set()
    for item in bulk_result_rows(result):
        before = item.get('before') or {}
        for reply in item.get('results', []):
            saved = reply.get('record') or {}
            ident, status = saved.get('id'), saved.get('status')
            if not ident or targets is not None and ident not in targets:
                continue
            command = reply.get('authorization_command')
            kind = command.get('kind') if command is not None else None
            inverse = inverses.get(('request.undo', ident)) or {}
            if status == 'withdrawn' and inverse and inverse.get('expected_revision') == saved.get('revision'):
                if command is None:
                    # Older results bind their transition to the retained child audit event.
                    if item.get('target_id') == ident and before.get('status') in {None, 'submitted', 'approved'}:
                        withdrawals.add((ident, saved.get('person_id'), saved.get('kind')))
                elif kind == 'request.decide' and (command.get('payload') or {}).get('decision') == 'withdraw':
                    withdrawals.add((ident, saved.get('person_id'), saved.get('kind')))
            if before.get('status') != 'withdrawn' or status not in {'submitted', 'approved'}:
                continue
            redo = inverses.get(('request.decide', ident)) or {}
            if ((kind == 'request.undo' or command is None and item.get('target_id') == ident)
                    and saved.get('revision') is not None and redo.get('expected_revision') == saved['revision']
                    and (redo.get('payload') or {}).get('decision') == 'withdraw'):
                undone.add(ident)
    event = m.AuditEvent
    event_scope = (event.department_id == source.department_id, event.actor_id == source.actor_id,
                   event.detail['receipt_id'].as_string() == source.id)
    request = m.RequestRecord
    matched = bool(withdrawals and db.scalar(select(event.id).join(request, event.target_id == request.id)
        .where(*event_scope, event.action == 'request.decide',
               tuple_(request.id, request.person_id, request.kind).in_(withdrawals),
               request.department_id == source.department_id).limit(1)))
    if not matched and undone:
        # The old delta can omit an unchanged approval reason. The earlier withdrawal and inverse prove the wording.
        matched = bool(db.scalar(select(_historical_withdrawal_undo(db, event, targets=undone)).where(
            *event_scope, event.action == 'bulk.apply', func.rtrim(func.substr(event.reason, 1, 490), _TRAILING) == generated).limit(1)))
    if not matched:
        return None
    projected = deepcopy(payload)
    projected['reason'] = 'Undo: ' + BULK_WITHDRAWAL_REASON
    for item in projected.get('items', []):
        part = item.get('payload') or {}
        if isinstance(text := part.get('reason'), str) and text[:490].rstrip() == generated:
            part['reason'] = BULK_WITHDRAWAL_REASON
    return projected


def _withdrawal_transition(item, reply, linked):
    saved, command = reply['record'], reply['authorization_command']
    kind = command['kind'].as_string()
    before = item['before']['status'].as_string()
    # Old results omitted the command context but retained the request and linked decision event.
    legacy = and_(kind.is_(None), item['target_id'].as_string() == saved['id'].as_string(),
                  or_(before.is_(None), before.in_(('submitted', 'approved'))))
    return and_(linked, saved['status'].as_string() == 'withdrawn',
                or_(and_(kind == 'request.decide', command['payload']['decision'].as_string() == 'withdraw'), legacy))


def _shares_bulk_reason(event):
    # All callers bind their receipt to this event. Keep this check independent of the JSON reply rows.
    outer = m.AuditEvent.__table__.alias('withdrawal_batch_event')
    return select(outer.c.id).where(outer.c.department_id == event.department_id,
        outer.c.action == 'bulk.apply', outer.c.detail['receipt_id'].as_string() == event.detail['receipt_id'].as_string(),
        outer.c.actor_id == event.actor_id, outer.c.reason == event.reason).correlate(event).exists()


def _result_aliases(name, *aliases):
    # The planner can count these literals without estimating rows from JSON.
    first, *rest = (select(literal(alias).label('value')) for alias in aliases)
    return first.union_all(*rest).subquery(name)


def _bulk_arrays(db, result, name):
    aliases = _result_aliases(name + '_aliases', 'items', 'rows')
    array = case((aliases.c.value == 'items', result['items']), else_=result['rows'])
    return aliases, json_array_rows(db, array, name)


def _one_json(db, value):
    return (func.json_array(func.json(value)) if db.bind.dialect.name == 'sqlite' else func.json_build_array(value))


def _decision_states(db, source, item, reply, name, *, fallback=None):
    """Normalize the old single and request.decide_many result envelopes."""
    command = reply['authorization_command']
    kind = command['kind'].as_string()
    if fallback is not None:
        kind = func.coalesce(kind, fallback)
    singular = reply['record']['id'].as_string().is_not(None)
    rows = json_array_rows(db, case((singular, _one_json(db, reply['record'])), else_=reply['records']), name)
    state = rows.c.value
    decision = command['payload']['decision'].as_string()
    single_request = and_(singular, or_(kind == 'request.decide',
        and_(kind.is_(None), item['target_id'].as_string() == state['id'].as_string())))
    plural_request = and_(~singular, state['source'].as_string() == 'request',
        or_(kind == 'request.decide_many', kind.is_(None)))
    expected = case({'approved': 'approve', 'rejected': 'reject', 'withdrawn': 'withdraw'},
                    value=state['status'].as_string())
    return source.join(rows, true()), state, and_(or_(single_request, plural_request),
        or_(decision.is_(None), decision == expected))


def _request_state_matches(state, request):
    return and_(state['id'].as_string() == request.id, state['person_id'].as_string() == request.person_id,
                state['kind'].as_string() == request.kind)


def _linked_decision(event, receipt, target):
    return and_(event.c.action == 'request.decide', event.c.target_id == target,
        event.c.actor_id == receipt.c.actor_id, event.c.department_id == receipt.c.department_id,
        event.c.detail['receipt_id'].as_string() == receipt.c.id)


def _next_decision_revision(db, request, approved):
    """Find the next executed decision, across ordinary receipts and bulk result aliases."""
    receipt = m.CommandReceipt.__table__.alias('later_decision_receipt')
    event = m.AuditEvent.__table__.alias('later_decision_event')
    result = receipt.c.result
    bulk = receipt.c.command_kind == 'bulk.apply'
    aliases = _result_aliases('later_decision_aliases', 'items', 'rows', 'single')
    items = json_array_rows(db, case((aliases.c.value == 'single', _one_json(db, result)),
        (aliases.c.value == 'items', result['items']), else_=result['rows']), 'later_decision_items')
    replies = json_array_rows(db, case((bulk, items.c.value['results']),
        else_=_one_json(db, items.c.value)), 'later_decision_replies')
    source = receipt.join(aliases, true()).join(items, true()).join(replies, true())
    source, state, executed = _decision_states(db, source, items.c.value, replies.c.value, 'later_decision_states',
        fallback=case((~bulk, receipt.c.command_kind)))
    after = state['revision'].as_integer()
    return select(func.min(after)).select_from(source.join(event, _linked_decision(event, receipt, state['id'].as_string()))).where(
        receipt.c.department_id == request.department_id,
        or_(and_(bulk, aliases.c.value != 'single'), and_(receipt.c.command_kind.in_(('request.decide', 'request.decide_many')),
                                                        aliases.c.value == 'single')),
        executed, _request_state_matches(state, request), state['status'].as_string().in_(('approved', 'rejected')),
        after > approved['revision'].as_integer()).correlate(request, approved.table).scalar_subquery()


def shared_decision_evidence(db, *, lifecycle=False, erased_subject=None):
    """Bind copied wording to the executed decision and its source withdrawal."""
    receipt = m.CommandReceipt.__table__.alias('shared_approval_receipt')
    outer = m.AuditEvent.__table__.alias('shared_approval_outer')
    approving = m.AuditEvent.__table__.alias('shared_approval_event')
    withdrawing = m.AuditEvent.__table__.alias('shared_withdrawal_event')
    subject = m.RequestRecord.__table__.alias('shared_withdrawal_subject')
    request = m.RequestRecord
    aliases, items = _bulk_arrays(db, receipt.c.result, 'shared_approval_items')
    replies = json_array_rows(db, items.c.value['results'], 'shared_approval_replies')
    source, approved, executed = _decision_states(db, receipt.join(aliases, true()).join(items, true()).join(replies, true()),
        items.c.value, replies.c.value, 'shared_approval_states')
    revision = approved['revision'].as_integer()
    source = source.join(outer, and_(outer.c.action == 'bulk.apply', outer.c.actor_id == receipt.c.actor_id,
        outer.c.department_id == receipt.c.department_id, outer.c.detail['receipt_id'].as_string() == receipt.c.id))
    source = source.join(approving, _linked_decision(approving, receipt, approved['id'].as_string()))

    aliases, items = _bulk_arrays(db, receipt.c.result, 'shared_withdrawal_items')
    replies = json_array_rows(db, items.c.value['results'], 'shared_withdrawal_replies')
    withdrawn = replies.c.value['record']
    subject_scope = (true() if erased_subject is None else
                     or_(request.person_id == erased_subject, subject.c.person_id == erased_subject))
    withdrawal = select(withdrawing.c.id).select_from(aliases.join(items, true()).join(replies, true())
        .join(subject, and_(subject.c.id == withdrawn['id'].as_string(), subject.c.department_id == receipt.c.department_id))
        .join(withdrawing, _linked_decision(withdrawing, receipt, subject.c.id))).where(
            _request_state_matches(withdrawn, subject.c), _withdrawal_transition(items.c.value, replies.c.value, true()),
            withdrawing.c.reason == outer.c.reason, withdrawing.c.id != approving.c.id, subject_scope,
            or_(subject.c.id != approved['id'].as_string(), withdrawn['revision'].as_integer() > revision)
        ).correlate(receipt, outer, approving, approved.table, request).exists()
    status = approved['status'].as_string()
    columns = [request.id.label('target_id'), revision.label('decision_revision'), outer.c.reason,
               receipt.c.id.label('receipt_id'), status.label('decision_status')]
    if lifecycle:
        columns.append(_next_decision_revision(db, request, approved).label('next_decision_revision'))
    return select(*columns).select_from(source, request).where(
        receipt.c.command_kind == 'bulk.apply', receipt.c.department_id == request.department_id,
        executed, _request_state_matches(approved, request), status.in_(('approved', 'rejected')),
        approved['decision_reason'].as_string() == outer.c.reason, approving.c.reason == outer.c.reason,
        outer.c.reason.not_in((ABSENCE_WITHDRAWAL_REASON, REQUEST_WITHDRAWAL_REASON,
                              BULK_WITHDRAWAL_REASON, BULK_MIXED_WITHDRAWAL_REASON)),
        withdrawal).correlate(request)


def shared_overtime_fact(db, fact, *, erased_subject=None):
    """The immutable creation version binds an offer to the approval that produced it."""
    evidence = shared_decision_evidence(db, erased_subject=erased_subject)
    receipt_id = evidence.selected_columns.receipt_id
    origin = m.DefinitionHistory.__table__.alias('shared_overtime_origin')
    bound = select(origin.c.id).where(
        origin.c.kind == 'scheduling_fact', origin.c.object_revision == 1, origin.c.object_id == fact.id,
        origin.c.department_id == fact.department_id, origin.c.actor_id == fact.approved_by,
        origin.c.batch_id == receipt_id, origin.c.reason == fact.reason,
        origin.c.snapshot['reason'].as_string() == fact.reason,
        origin.c.snapshot['request_id'].as_string() == fact.request_id,
        origin.c.snapshot['person_id'].as_string() == fact.person_id
    ).correlate(fact, receipt_id.element.table).exists()
    request = m.RequestRecord
    return and_(fact.kind == 'overtime_offer', fact.request_id.is_not(None),
        evidence.with_only_columns(literal(1), maintain_column_froms=True).where(
            request.id == fact.request_id, request.person_id == fact.person_id, request.department_id == fact.department_id,
            evidence.selected_columns.decision_status == 'approved',
            evidence.selected_columns.reason == fact.reason, bound).correlate(fact).exists())


def shared_decision_narratives(db, targets=None, *, erased_subject=None):
    if not targets and erased_subject is None:
        return {}
    query = shared_decision_evidence(db, lifecycle=True, erased_subject=erased_subject)
    if targets is not None:
        query = query.where(m.RequestRecord.id.in_(targets))
    proof = {}
    for target, revision, wording, _, status, end in db.execute(query.distinct()):
        proof.setdefault(target, set()).add((revision, wording, end, status))
    return proof


def is_shared_decision(proof, revision, wording, *, status='approved'):
    return bool(proof and type(revision) is int and any(
        start <= revision and (end is None or revision < end) and wording == reason and status == outcome
        for start, reason, end, outcome in proof))


def project_shared_decision(record, proof, *, revision=None, status=None, source=None):
    """Keep decision provenance through non-decision edits and lawful restores."""
    revision = revision if revision is not None else record.get('revision')
    status = status or record.get('status')
    result = dict(record)
    overtime = record.get('overtime') or {}
    if status in {'submitted', 'approved', 'rejected'} and _OVERTIME_WITHDRAWAL_FIELDS.intersection(overtime):
        result['overtime'] = without_overtime_withdrawal(overtime)
    if not proof or type(revision) is not int or status not in SHARED_DECISION_STATES:
        return result
    if status in {'approved', 'rejected'}:
        reason = result.get('decision_reason')
        if is_shared_decision(proof, revision, reason, status=status):
            result['decision_reason'] = AMBIGUOUS_DECISION_REASON
    origin = revision - 1
    if status == 'withdrawn' and is_shared_decision(proof, origin, overtime.get('previous_decision_reason')):
        result['overtime'] = {**overtime, 'previous_decision_reason': AMBIGUOUS_DECISION_REASON}
    details = record.get('details') or {}
    source_details = (source or {}).get('details') or {}
    approval = details.get('withdrawn_approval', source_details.get('withdrawn_approval'))
    if status == 'withdrawn' and isinstance(approval, dict):
        if 'decision_reason' in approval:
            if 'withdrawn_approval' in details and is_shared_decision(proof, origin, approval['decision_reason']):
                result['details'] = {**details, 'withdrawn_approval': {**approval, 'decision_reason': AMBIGUOUS_DECISION_REASON}}
        elif (record.get('kind', (source or {}).get('kind')) == 'leave' and 'absences' in approval
              and 'decision_reason' in record and is_shared_decision(proof, origin, record['decision_reason'])):
            # The original leave writer retained the approval in the main column for Undo.
            result['decision_reason'] = AMBIGUOUS_DECISION_REASON
    return result


def _withdrawal_child_category(db, receipt, replies, event, saved, linked, event_binding):
    """Attribute a saved transition to one child audit event, using a complete chronology."""
    aliases, items = _bulk_arrays(db, receipt.c.result, 'decision_evidence_items')
    children = json_array_rows(db, items.c.value['results'], 'decision_evidence_replies')
    reply = children.c.value
    source, state, executed = _decision_states(db, aliases.join(items, true()).join(children, true()),
        items.c.value, reply, 'decision_evidence_states')
    status = state['status'].as_string()
    single_target = reply['record']['id'].as_string()
    revision = state['revision'].as_integer()
    version = func.coalesce(state['revision'].as_string(), '') + ':' + status
    states = select(
        func.count(func.distinct(version)).label('versions'),
        func.count(func.distinct(revision)).label('revisions'),
        func.count(func.distinct(case((revision < saved['revision'].as_integer(), revision)))).label('earlier'),
    ).select_from(source).where(
        # Prune unrelated replies before expanding their singular or plural request states.
        or_(single_target == saved['id'].as_string(),
            and_(single_target.is_(None), reply['records'].as_string().is_not(None))),
        state['id'].as_string() == saved['id'].as_string(),
        state['person_id'].as_string() == saved['person_id'].as_string(),
        state['kind'].as_string() == saved['kind'].as_string(),
        status.in_(('approved', 'rejected', 'withdrawn')), executed,
    ).correlate(receipt, replies).subquery()
    chronology = select(
        func.count().label('children'),
        func.count(func.distinct(linked.c.created_at)).label('times'),
        func.count().filter(linked.c.created_at < event.created_at).label('earlier'),
        func.count().filter(linked.c.reason == event.reason).label('same_words'),
    ).where(*event_binding).correlate(receipt, replies, event).subquery()
    counts, versions = chronology.c, states.c
    shared = and_(counts.same_words >= 2, _shares_bulk_reason(event))
    fixed = case((saved['kind'].as_string() == 'absence_report', 1), else_=2)
    complete = and_(counts.children == counts.times, counts.children == versions.revisions,
                    versions.revisions == versions.versions)
    category = case((and_(counts.children == 1, versions.versions == 1), fixed),
                    (complete, case((counts.earlier == versions.earlier, fixed), (shared, 4))),
                    else_=4)
    return select(category).select_from(chronology.join(states, true())).correlate(receipt, replies, event).scalar_subquery()


def _historical_withdrawal_undo(db, event, *, actor=None, targets=None):
    """Bind the recorded Undo to the earlier withdrawal by target, revision and saved inverse."""
    current = m.CommandReceipt.__table__.alias('withdrawal_undo_receipt')
    current_aliases, current_items = _bulk_arrays(db, current.c.result, 'withdrawal_undo_items')
    current_replies = json_array_rows(db, current_items.c.value['results'], 'withdrawal_undo_replies')
    reply = current_replies.c.value
    undone = reply['record']

    origin = m.CommandReceipt.__table__.alias('withdrawal_origin_receipt')
    origin_event = m.AuditEvent.__table__.alias('withdrawal_origin_event')
    origin_aliases, origin_items = _bulk_arrays(db, origin.c.result, 'withdrawal_origin_items')
    origin_replies = json_array_rows(db, origin_items.c.value['results'], 'withdrawal_origin_replies')
    previous = origin_replies.c.value
    saved = previous['record']
    inverse = origin.c.result['undo']
    operations = json_array_rows(db, inverse['payload']['items'], 'withdrawal_origin_operations')
    operation = operations.c.value
    row = m.RequestRecord.__table__.c
    ident = undone['id'].as_string()
    child = m.AuditEvent.__table__.alias('historical_undo_child')
    linked = select(child.c.id).where(child.c.department_id == current.c.department_id,
        child.c.actor_id == current.c.actor_id, child.c.action == 'request.undo',
        child.c.detail['receipt_id'].as_string() == current.c.id, child.c.target_id == ident,
        child.c.reason == event.reason).correlate(current, current_replies, event).exists()
    kind = reply['authorization_command']['kind'].as_string()
    before = current_items.c.value['before']['status'].as_string()
    legacy = and_(kind.is_(None), before == 'withdrawn', current_items.c.value['target_id'].as_string() == ident)

    source = (current.join(current_aliases, true()).join(current_items, true()).join(current_replies, true())
        .join(origin_event, and_(origin_event.c.department_id == current.c.department_id,
            origin_event.c.actor_id == current.c.actor_id, origin_event.c.action == 'request.decide',
            origin_event.c.target_id == ident))
        .join(origin, and_(origin.c.id == origin_event.c.detail['receipt_id'].as_string(),
            origin.c.department_id == current.c.department_id, origin.c.actor_id == origin_event.c.actor_id))
        .join(origin_aliases, true()).join(origin_items, true()).join(origin_replies, true()).join(operations, true())
        .join(row.id.table, and_(row.id == ident, row.department_id == current.c.department_id)))
    ordinal = select(m.RecordInsertion.seq).where(m.RecordInsertion.table_name == m.AuditEvent.__tablename__,
        m.RecordInsertion.record_id == origin_event.c.id).correlate(origin_event).scalar_subquery()
    reason = select(literal('Undo: ' + BULK_WITHDRAWAL_REASON)).select_from(source).where(
        current.c.id == event.detail['receipt_id'].as_string(), current.c.department_id == event.department_id,
        current.c.actor_id == event.actor_id, current.c.command_kind == 'bulk.apply',
        or_(event.action == 'bulk.apply', and_(event.action == 'request.undo', event.target_id == ident),
            _shares_bulk_reason(event)),
        linked, or_(kind == 'request.undo', legacy), undone['status'].as_string().in_(('submitted', 'approved')),
        ordinal < event.seq, origin.c.command_kind == 'bulk.apply',
        inverse['kind'].as_string() == 'bulk.apply', func.rtrim(inverse['payload']['reason'].as_string(), _TRAILING) == func.rtrim(event.reason, _TRAILING),
        inverse['payload']['undo_of'].as_string() == origin.c.id,
        operation['item_kind'].as_string() == 'request.undo', operation['target_id'].as_string() == ident,
        operation['expected_revision'].as_integer() == saved['revision'].as_integer(),
        saved['id'].as_string() == ident, saved['revision'].as_integer() + 1 == undone['revision'].as_integer(),
        row.person_id == saved['person_id'].as_string(), row.kind == saved['kind'].as_string(),
        row.person_id == undone['person_id'].as_string(), row.kind == undone['kind'].as_string(),
        _withdrawal_transition(origin_items.c.value, previous, true()),
        *([~can_read_withdrawal(actor, row, origin.c.actor_id)] if actor is not None else []),
        *([ident.in_(targets)] if targets is not None else [])).correlate(event).limit(1).scalar_subquery()
    return case((event.reason.startswith('Undo: ') & event.reason.not_in(
        ('Undo: ' + BULK_WITHDRAWAL_REASON, 'Undo: ' + BULK_MIXED_WITHDRAWAL_REASON)), reason))


def hidden_withdrawal_reason(db, actor, event):
    """Identify the private wording on historic decisions and their generated inverses."""
    receipt, request = m.CommandReceipt.__table__, m.RequestRecord.__table__
    row = request.c
    fixed = case((row.kind == 'absence_report', ABSENCE_WITHDRAWAL_REASON), else_=REQUEST_WITHDRAWAL_REASON)
    single = receipt.c.result['record']
    single_reason = select(fixed).select_from(receipt.join(request, row.id == single['id'].as_string())).where(
        receipt.c.id == event.detail['receipt_id'].as_string(), receipt.c.department_id == event.department_id,
        receipt.c.actor_id == event.actor_id, row.department_id == event.department_id,
        receipt.c.command_kind == 'request.decide', event.action == 'request.decide', row.id == event.target_id,
        single['status'].as_string() == 'withdrawn', ~can_read_withdrawal(actor, row, receipt.c.actor_id)
    ).correlate(event).scalar_subquery()

    aliases, items = _bulk_arrays(db, receipt.c.result, 'withdrawal_items')
    replies = json_array_rows(db, items.c.value['results'], 'withdrawal_replies')
    reply = replies.c.value
    saved = reply['record']
    linked = m.AuditEvent.__table__.alias('withdrawal_decision_event')
    event_binding = (linked.c.department_id == receipt.c.department_id,
        linked.c.action == 'request.decide', linked.c.detail['receipt_id'].as_string() == receipt.c.id,
        linked.c.actor_id == receipt.c.actor_id, linked.c.target_id == saved['id'].as_string())
    decided = select(linked.c.id).where(*event_binding).correlate(receipt, replies).exists()
    child = and_(event.action == 'request.decide', saved['id'].as_string() == event.target_id)
    child_category = _withdrawal_child_category(db, receipt, replies, event, saved, linked, event_binding)
    category = case((child, child_category), else_=3)
    bulk = select(func.min(category)).select_from(
        receipt.join(aliases, true()).join(items, true()).join(replies, true()).outerjoin(request,
            and_(row.id == saved['id'].as_string(), row.department_id == receipt.c.department_id))
    ).where(receipt.c.id == event.detail['receipt_id'].as_string(), receipt.c.command_kind == 'bulk.apply',
        receipt.c.department_id == event.department_id, receipt.c.actor_id == event.actor_id,
        or_(event.action == 'bulk.apply', child, _shares_bulk_reason(event)),
        _withdrawal_transition(items.c.value, reply, decided),
        or_(row.id.is_(None), and_(row.person_id == saved['person_id'].as_string(),
                                  row.kind == saved['kind'].as_string(), ~can_read_withdrawal(actor, row, receipt.c.actor_id)))
    ).correlate(event).scalar_subquery()
    # The old count includes skipped (and waiting) rows. Only actual executions carry commands.
    commands = json_array_rows(db, receipt.c.result['authorization_commands'], 'staged_execution_commands')
    executed_aliases, executed_items = _bulk_arrays(db, receipt.c.result, 'staged_result_items')
    executed = json_array_rows(db, executed_items.c.value['results'], 'staged_result_replies')
    legacy_execution = select(literal(1)).select_from(
        executed_aliases.join(executed_items, true()).join(executed, true())
    ).where(executed.c.value.is_not(None)).correlate(receipt).exists()
    no_executions = ~select(commands.c.value).where(commands.c.value.is_not(None)).correlate(receipt).exists() & ~legacy_execution
    staged = select(literal(NO_BULK_CHANGES_REASON)).select_from(receipt.join(aliases, true()).join(items, true())).where(
        event.action == 'bulk.apply', receipt.c.id == event.detail['receipt_id'].as_string(),
        receipt.c.command_kind == 'bulk.apply', receipt.c.department_id == event.department_id,
        receipt.c.actor_id == event.actor_id, receipt.c.result['staged_count'].as_integer() > 0,
        items.c.value['result'].as_string().in_(('staged', 'skipped')), no_executions,
        or_(receipt.c.result['count'].as_integer() == 0,
            receipt.c.result['authorization_commands'].as_string().is_not(None))
    ).correlate(event).limit(1).scalar_subquery()
    categories = {1: ABSENCE_WITHDRAWAL_REASON, 2: REQUEST_WITHDRAWAL_REASON,
                  3: BULK_WITHDRAWAL_REASON, 4: AMBIGUOUS_DECISION_REASON}
    linked_receipt = event.detail['receipt_id'].as_string().is_not(None)
    return case((and_(linked_receipt, event.reason.not_in((*categories.values(), BULK_MIXED_WITHDRAWAL_REASON, NO_BULK_CHANGES_REASON))), func.coalesce(
        staged, _historical_withdrawal_undo(db, event, actor=actor), single_reason, case(categories, value=bulk))))


def displayed_reason(db, actor, event):
    return masked_reason(event, hidden_withdrawal_reason(db, actor, event), actor=actor)


def _relevant_withdrawal_receipt_clause(db, receipt, event=None):
    """Prefilter receipts that could ever produce a non-NULL `hidden_withdrawal_reason`."""
    if db.bind.dialect.name == 'postgresql':
        result = cast(receipt.result, JSONB)
        transitions = result.path_exists(cast(literal(
            'lax $.*[*] ? (@.before.status == "withdrawn" || exists(@.results[*] ? ('
            '@.record.status == "withdrawn" || @.authorization_command.kind == "request.undo")))'), JSONPATH))
        single = [receipt.command_kind == 'request.decide', receipt.result['record']['status'].as_string() == 'withdrawn']
        if event is not None:
            single.append(event.action == 'request.decide')
        return or_(
            and_(*single),
            and_(receipt.command_kind == 'bulk.apply', or_(transitions,
                and_(result.has_key('staged_count'), receipt.result['staged_count'].as_integer() > 0))))
    raw_result = cast(receipt.result, Text)
    single = [receipt.command_kind == 'request.decide', receipt.result['record']['status'].as_string() == 'withdrawn']
    if event is not None:
        single.append(event.action == 'request.decide')
    return or_(
        and_(*single),
        and_(receipt.command_kind == 'bulk.apply', or_(
            raw_result.contains('"status":"withdrawn"', autoescape=True),
            raw_result.contains('"status": "withdrawn"', autoescape=True),
            raw_result.contains('"request.undo"', autoescape=True),
            receipt.result['staged_count'].as_integer() > 0)))


def with_displayed_reason(db, actor, query):
    """Project historical overrides once for the scoped audit query."""
    event = m.AuditEvent
    receipt = m.CommandReceipt
    linked = and_(receipt.id == event.detail['receipt_id'].as_string(),
                  receipt.department_id == event.department_id, receipt.actor_id == event.actor_id)
    relevant = _relevant_withdrawal_receipt_clause(db, receipt, event)
    # Skip building and compiling the full withdrawal-override SQL AST when no receipt in this organisation can match.
    depts = select(m.Department.id).where(m.Department.organisation_id == actor.organisation_id)
    has_relevant = db.scalar(
        select(receipt.id).where(
            receipt.department_id.in_(depts),
            receipt.command_kind.in_(('request.decide', 'bulk.apply')),
            _relevant_withdrawal_receipt_clause(db, receipt),
        ).limit(1)
    ) is not None
    if not has_relevant:
        return query, masked_reason(event, actor=actor)
    overrides = (query.order_by(None).join(receipt, linked).where(relevant)
        .with_only_columns(event.id, hidden_withdrawal_reason(db, actor, event).label('reason'))
        .cte())
    if db.bind.dialect.name == 'postgresql':
        # Keep PostgreSQL from expanding the receipt subqueries separately in search, sort and output.
        overrides = overrides.prefix_with('MATERIALIZED')
    return query.outerjoin(overrides, overrides.c.id == event.id), masked_reason(event, overrides.c.reason, actor=actor)


def read_scope(actor):
    """Apply privacy before audit paging, folding, search and export counts."""
    scope = authentication_read_scope(actor)
    if can_read_rules(actor):
        return scope
    e = m.AuditEvent
    kinds = func.coalesce(e.detail['item_kinds'].as_string(), '')
    rule_events = or_(*(or_(e.action.startswith(prefix + '.', autoescape=True),
                            kinds.like('%"' + prefix + '.%')) for prefix in ('policy', 'rule', 'exception')))
    return and_(scope, ~rule_events)


def _token(values):
    return base64.urlsafe_b64encode(json.dumps(values, separators=(',', ':')).encode()).decode().rstrip('=')


def _bounds(token, size):
    try:
        values = json.loads(base64.b64decode(token + '=' * (-len(token) % 4), altchars=b'-_', validate=True))
        if not isinstance(values, list) or len(values) != size or not all(isinstance(value, str) for value in values):
            raise ValueError
        for i in range(0, size, 2):
            values[i] = aware(datetime.fromisoformat(values[i]))
            UUID(values[i + 1])
        return values
    except (TypeError, ValueError, UnicodeError):
        require(False, 'INVALID_CURSOR', 'Reload the audit log to continue paging')


def _older(query, stamp, ident):
    e = m.AuditEvent
    # A cursor supplied by the caller must use a visible row's insertion order.
    seq = query.order_by(None).with_only_columns(e.seq).where(e.id == ident).correlate(None).scalar_subquery()
    return or_(e.created_at < stamp, and_(e.created_at == stamp, e.seq < seq))


def expand(query, run_id):
    newest, newest_id, oldest, oldest_id = _bounds(run_id, 4)
    return query.where(~_older(query, oldest, oldest_id),
        or_(_older(query, newest, newest_id), m.AuditEvent.id == newest_id))


# What somebody types while recording, deciding or covering an absence can say why the person is away. So can a swap
# note, which the swap form promises only to the colleague and the reviewers, and the reason of an event's answer or change.
# Adding or changing an event or an announcement is a catalogue command, so its entry is told by the catalogue it names.
ABSENCE_REASON_ACTIONS = ('availability.', 'availability_pattern.', 'request.', 'absence_report.', 'publication.change', 'swap.',
                          'bulk.', 'event.')
ABSENCE_REASON_CATALOGUES = ('events', 'department_content')


def tells_why_away(event):
    """An entry whose typed reason may say why somebody is away. Every change of a bulk change carries the same text."""
    return or_(event.detail['batch_id'].as_string().is_not(None),
               event.detail['catalogue'].as_string().in_(ABSENCE_REASON_CATALOGUES),
               *(event.action.startswith(prefix, autoescape=True) for prefix in ABSENCE_REASON_ACTIONS))


def masked_reason(event, withdrawal=None, *, actor=None):
    """Use the displayed reason for audit rows, grouping, searches and export. Support access never reads why somebody
    is away, so it gets no reason for those entries (leave_disclosure.leave_setting hides the records themselves)."""
    fields = func.coalesce(event.detail['payload_fields'].as_string(), '')
    absence = or_(and_(event.action == 'request.create', or_(
        event.reason == 'Absence reported', event.detail['absence_category'].as_string().is_not(None),
        and_(fields.like('%"assignment_id"%'), fields.like('%"publication_id"%')))),
        and_(event.action == 'request.decide', event.reason == ABSENCE_WITHDRAWAL_REASON))
    reason = case((absence, literal('')), else_=event.reason)
    shown = reason if withdrawal is None else func.coalesce(withdrawal, reason)
    return shown if actor is None or actor.support_grant_id is None else case((tells_why_away(event), literal('')), else_=shown)


def system_role_grant_source(event):
    source = event.detail['source'].as_string()
    return case((and_(event.action == 'role.grant', source.in_(SYSTEM_ROLE_GRANT_LABELS)), source))


def actor_display_name(event, person=None):
    actor_name = func.coalesce(person.display_name, m.Identity.display_name) if person is not None else m.Identity.display_name
    return case(SYSTEM_ROLE_GRANT_LABELS, value=system_role_grant_source(event), else_=actor_name)


def actor_person_id(event, person):
    return case((system_role_grant_source(event).is_not(None), literal(None)), else_=person.id)


def mask_balance_details(db, actor, events):
    """Apply request balance visibility to the audit projection without changing stored events."""
    from .availability import readable_request_balance_ids

    marked = []
    for event in events:
        detail = event.get('detail') or {}
        if 'leave_balance_overdrawn' in detail or 'balance_confirmation' in (detail.get('payload_fields') or ()):
            marked.append((event, event.get('target_id') if event['action'] == 'request.decide' else None))
    visible = readable_request_balance_ids(db, actor, {target for _, target in marked if target})
    for event, target in marked:
        if target not in visible:
            detail = dict(event['detail'])
            detail.pop('leave_balance_overdrawn', None)
            if 'balance_confirmation' in (detail.get('payload_fields') or ()):
                detail['payload_fields'] = [key for key in detail['payload_fields'] if key != 'balance_confirmation']
            event['detail'] = detail


def mask_absence_category(db, actor, events):
    """Leave out the category of an absence report from a reader the leave wording setting does not show it to."""
    from .leave_disclosure import leave_display_mode

    marked = [event for event in events if 'absence_category' in (event.get('detail') or {})]
    if not marked or leave_display_mode(db.get(m.Department, actor.department_id), actor, None, own=False) != 'none':
        return
    for event in marked:
        if event['actor_id'] != actor.identity_id:  # A person can only report their own absence.
            event['detail'] = {key: value for key, value in event['detail'].items() if key != 'absence_category'}


def bound_input_changes(events, *, limit=AUDIT_INPUT_CHANGES_PAGE_LIMIT):
    """Bound only the list projection while retaining an explicit summary of omitted references.

    Audit rows are append-only evidence. This copy-on-write projection deliberately never mutates the ORM detail or
    the event dictionaries used by any attribution query, so a later full event read still returns every reference.
    """
    for event in events:
        detail = event.get('detail')
        changes = detail.get('input_changes') if isinstance(detail, dict) else None
        if not isinstance(changes, list) or len(changes) <= limit:
            continue
        counts = Counter(
            (item.get('kind') or 'unknown') if isinstance(item, dict) and isinstance(item.get('kind') or 'unknown', str)
            else 'unknown'
            for item in changes
        )
        event['detail'] = {
            **detail,
            'input_changes': changes[:limit],
            'input_changes_truncated': True,
            'input_changes_total': len(changes),
            'input_changes_counts_by_kind': dict(sorted(counts.items())),
        }
    return events


def public_event(event):
    """Only non-sensitive envelope fields belong on the audit page and its detail view."""
    return {**record(event), 'target_type': event.target_type, 'outcome': event.outcome,
            'schema_version': event.schema_version}


def folded(db, query, zone, limit, cursor=None, *, reason=None, actor=None):
    """Find consecutive islands in SQL, then hydrate only one representative per returned run."""
    e = m.AuditEvent
    if db.bind.dialect.name == 'sqlite':
        # SQLite is the local harness backend; production uses PostgreSQL's native timezone conversion.
        db.connection().connection.driver_connection.create_function('audit_local_day', 1,
            lambda value: aware(datetime.fromisoformat(value)).astimezone(zone).date().isoformat(), deterministic=True)
        day = func.audit_local_day(e.created_at)
    else:
        day = cast(func.timezone(zone.key, e.created_at), Date)
    source = query.order_by(None).with_only_columns(e.id, e.seq, e.created_at, e.action, e.actor_id,
        system_role_grant_source(e).label('actor_source'),
        (masked_reason(e, actor=actor) if reason is None else reason).label('reason'),
        func.coalesce(e.detail['catalogue'].as_string(), '').label('catalogue'), day.label('day'),
        case((or_(e.detail['leave_allowance_changes'].as_string().is_not(None), e.detail['changes'].as_string().is_not(None),
                  e.action.in_(RULE_SUBJECT_ACTIONS)), e.id), else_='').label('separate_event')).subquery()
    order = (source.c.created_at.desc(), source.c.seq.desc())
    signature = [source.c[key] for key in ('action', 'actor_id', 'actor_source', 'reason', 'catalogue', 'day', 'separate_event')]
    position = func.row_number().over(order_by=order)
    ranked = select(source, position.label('position'),
        (position - func.row_number().over(partition_by=signature, order_by=order)).label('island')).cte()
    keys = [ranked.c[column.key] for column in signature] + [ranked.c.island]
    groups = select(*keys, func.count().label('count'),
        func.min(ranked.c.position).label('newest'), func.max(ranked.c.position).label('oldest'),
        func.min(ranked.c.created_at).label('first_at'), func.max(ranked.c.created_at).label('last_at')).group_by(*keys).subquery()
    newest, oldest = ranked.alias('newest'), ranked.alias('oldest')
    actor_person = aliased(m.Person) if actor is not None else None
    person_id_col = actor_person_id(e, actor_person) if actor_person is not None else literal(None)
    page = (select(e, actor_display_name(e, actor_person), person_id_col, groups.c.count, groups.c.first_at, groups.c.last_at, oldest.c.id, groups.c.reason)
        .select_from(groups).join(newest, newest.c.position == groups.c.newest)
        .join(oldest, oldest.c.position == groups.c.oldest).join(e, e.id == newest.c.id)
        .outerjoin(m.Identity, m.Identity.id == e.actor_id))
    if actor_person is not None:
        page = page.outerjoin(actor_person, and_(
            actor_person.id == m.Identity.person_id,
            department_person(actor.organisation_id, actor.department_id, person=actor_person)))
    page = page.order_by(e.created_at.desc(), e.seq.desc())
    if cursor:
        page = page.where(_older(query, *_bounds(cursor, 2)))
    rows = list(db.execute(page.limit(limit + 1)))
    events = []
    for event, name, person_id, count, first, last, oldest_id, visible_reason in rows[:limit]:
        events.append({**public_event(event), 'reason': visible_reason,
            'kind': event.action.split('.', 1)[0], 'actor_display_name': name, 'actor_person_id': person_id,
            'count': count, 'first_at': aware(first).isoformat(), 'last_at': aware(last).isoformat(),
            'first_id': oldest_id, 'last_id': event.id,
            'run_id': _token([aware(last).isoformat(), event.id, aware(first).isoformat(), oldest_id])})
    return {'events': events, 'has_more': len(rows) > limit,
        'next_cursor': _token([events[-1]['last_at'], events[-1]['last_id']]) if len(rows) > limit else None,
        'changes': sum(event['count'] for event in events)}


# Events read first when folding; the window grows while it holds too few whole runs for the page.
FOLD_WINDOW, FOLD_GROWTH = 1_000, 8


def folded_recent(db, ids, read, zone, limit, cursor=None, *, actor=None):
    """`folded`, reading only as much of the history as the page needs.

    `ids` chooses the matching events, newest first; `read(ids)` gives the full query and its shown reason for some of
    them. A window ends inside its last run, so a page is taken from it only when one more run follows the page's
    own, or when the window holds everything there is. A cursor names the newest event of the last run shown, so a
    window from that event on starts where that run does."""
    e = m.AuditEvent
    if cursor:
        stamp, ident = _bounds(cursor, 2)
        ids = ids.where(or_(_older(ids, stamp, ident), e.id == ident))
    size = FOLD_WINDOW
    while True:
        window = ids.limit(size).subquery()
        query, reason = read(select(window.c.id))
        page = folded(db, query, zone, limit, cursor, reason=reason, actor=actor)
        if page['has_more'] or db.scalar(select(func.count()).select_from(window)) < size:
            return page
        size *= FOLD_GROWTH


def _subject(kind, value, names):
    def name(ident):
        return names.get(ident, ident or 'Everyone')

    def span(start='starts_on', end='ends_on'):
        return (f" from {value[start]}" if value.get(start) else '') + (f" until {value[end]}" if value.get(end) else '')

    if kind == 'role':
        return f"{s.ROLE_LABELS.get(value.get('role'), value.get('role', 'Role'))} to {name(value.get('identity_id'))}" + span()
    if kind == 'self_approval':
        who = name(value['identity_id']) if value.get('identity_id') else s.ROLE_LABELS.get(value.get('role'), value.get('role', 'Everyone'))
        return f"{who}: {', '.join(value.get('actions', []))}" + span()
    if kind == 'review_route':
        return value.get('name')
    if kind == 'review_delegation':
        return f"{name(value.get('delegator_id'))} to {name(value.get('delegate_id'))}" + span('starts_at', 'expires_at')
    if kind in RELATIONSHIP_ITEMS:
        item = value.get(RELATIONSHIP_ITEMS[kind])
        return f"{names.get(value.get('person_id'), FORMER_STAFF_MEMBER)}: {names.get(item, 'removed item')}" + span()
    ident = value.get('identity_id') or value.get('id')
    if ident and ident in names:
        return names[ident]
    if value.get('person_id') and value['person_id'] in names:
        return names[value['person_id']]
    return value.get('display_name') or names.get(value.get('identity_id'))


SUBJECT_MODELS = {'role': m.RoleBinding, 'self_approval': m.SelfApprovalPermission,
    'review_route': m.ReviewRoute, 'review_delegation': m.ReviewDelegation,
    'identity': m.Identity, 'account': m.Identity,
    'membership': m.Membership, 'eligibility': m.Eligibility, 'grant': m.CapabilityGrant,
    'programme_membership': m.ProgrammeMembership}
# A person's dated record names the person and its item. Only ids are stored with the event; names are read when the
# log is shown, so a person whose details were removed is never named again by their history.
RELATIONSHIP_ITEMS = {'membership': 'category_id', 'eligibility': 'service_id', 'grant': 'capability_id',
                      'programme_membership': 'programme_id'}
SUBJECT_FIELDS = ('person_id', 'category_id', 'service_id', 'capability_id', 'programme_id', 'starts_on', 'ends_on')


def _names(db, department_id, values, *, org_id=None):
    """Display names for every account, person and catalogue item these subjects mention, in one batched read."""
    identity_ids = {value[key] for value in values if value for key in ('identity_id', 'delegator_id', 'delegate_id') if value.get(key)}
    person_ids = {value['person_id'] for value in values if value and value.get('person_id')}
    category_ids = {value['category_id'] for value in values if value and value.get('category_id')}
    service_ids = {value['service_id'] for value in values if value and value.get('service_id')}
    capability_ids = {value['capability_id'] for value in values if value and value.get('capability_id')}
    programme_ids = {value['programme_id'] for value in values if value and value.get('programme_id')}
    arms = []
    if identity_ids:
        arms.append(select(m.Identity.id, m.Identity.display_name).where(m.Identity.id.in_(identity_ids)))
    if person_ids:
        if org_id is None:
            org_id = db.scalar(select(m.Department.organisation_id).where(m.Department.id == department_id))
        arms.append(select(m.Person.id, m.Person.display_name).where(
            m.Person.organisation_id == org_id, m.Person.id.in_(person_ids)))
    for ids, model in ((category_ids, m.Category), (service_ids, m.Service),
                       (capability_ids, m.Capability), (programme_ids, m.Programme)):
        if ids:
            arms.append(select(model.id, model.name).where(model.department_id == department_id, model.id.in_(ids)))
    if not arms:
        return {}
    query = arms[0] if len(arms) == 1 else union_all(*arms)
    return dict(db.execute(query).all())


def _result_value(result):
    return next((result[key] for key in ('record', 'permission', 'route', 'delegation', 'identity')
        if isinstance(result.get(key), dict)), {'identity_id': result['identity_id']} if result.get('identity_id') else None)


def _stored(event):
    detail = event.get('detail') or {}
    return detail.get('subject') if event['kind'] in RELATIONSHIP_ITEMS else None


RULE_SUBJECT_ACTIONS = {action for action in AUDIT_ACTION_CATALOGUE if action.startswith('policy.')} | {
    'rule.propose', 'rule.migrate_to_catalogue',
}


def _rule_label(name, revision):
    if name:
        return f'{name} v{revision}' if revision else name
    return None


def _rule_result_label(result, target=None):
    rows = [result['record']] if result.get('record') else result.get('records', [])
    if target and all(row.get('id') != target for row in rows):
        return None
    return ', '.join(_rule_label(row['name'], row['revision']) for row in rows
                     if row.get('name') and row.get('revision')) or None


def _bulk_rule_labels(result):
    labels = {}
    for item in result.get('items', []):
        for reply in item.get('results', []):
            command = (reply.get('authorization_command') or {}).get('kind')
            if command in RULE_SUBJECT_ACTIONS and (label := _rule_result_label(reply)):
                action = event_action(command, reply)
                row = reply.get('record') or {}
                for target in {row.get('id'), item.get('target_id')} - {None}:
                    key = (action, target)
                    # Legacy bulk proposals could point at the previous rule. A repeated target needs other evidence.
                    labels[key] = label if labels.get(key, label) == label else None
    return labels


def _rule_history_labels(db, department_id, event_ids):
    if not event_ids:
        return {}
    e, h, p = m.AuditEvent, m.DefinitionHistory, m.Policy
    history = select(h.id).where(h.department_id == e.department_id, h.kind == 'policy',
        h.object_id == e.target_id, h.created_at <= e.created_at
    ).order_by(h.object_revision.desc()).limit(1).correlate(e).scalar_subquery()
    rows = db.execute(select(e.id, h.snapshot['name'].as_string(), h.object_revision, p.name,
        case((p.revision == 1, p.revision))).select_from(e).outerjoin(h, h.id == history).outerjoin(p,
        and_(p.department_id == e.department_id, p.id == e.target_id, p.created_at <= e.created_at)
    ).where(e.department_id == department_id, e.id.in_(event_ids)))
    return {ident: _rule_label(old_name or name, revision or initial_revision)
            for ident, old_name, revision, name, initial_revision in rows}


def _historical_rule_labels(db, department_id, events, *, receipts=None):
    """Resolve event-time names in page-sized batches. A current record alone cannot prove a past revision."""
    if not events:
        return {}
    if receipts is None:
        receipt_ids = {event['detail']['receipt_id'] for event in events if (event.get('detail') or {}).get('receipt_id')}
        r = m.CommandReceipt
        receipts = {(ident, actor_id): (result, kind) for ident, actor_id, result, kind in db.execute(
            select(r.id, r.actor_id, r.result, r.command_kind).where(r.department_id == department_id,
                r.id.in_(receipt_ids)))} if receipt_ids else {}
    bulk_labels = {key: _bulk_rule_labels(result) for key, (result, kind) in receipts.items() if kind == 'bulk.apply'}
    labels, unresolved = {}, set()
    for event in events:
        key = ((event.get('detail') or {}).get('receipt_id'), event.get('actor_id'))
        result, kind = receipts.get(key, ({}, None))
        action, target = event['action'], event.get('target_id')
        if kind == 'bulk.apply':
            label = bulk_labels[key].get((action, target))
        else:
            label = _rule_result_label(result, target) if kind and event_action(kind, result) == action else None
        if label:
            labels[event['id']] = label
        elif target:
            unresolved.add(event['id'])
    return {**_rule_history_labels(db, department_id, unresolved), **labels}


def _erased_person_for_id(ident, erased_ids, erased_identity_person):
    if not isinstance(ident, str) or not ident:
        return None
    if ident in erased_ids:
        return ident
    return erased_identity_person.get(ident)


def _erased_person_in_mapping(mapping, erased_ids, erased_identity_person, *, check_id=False):
    if not isinstance(mapping, dict):
        return None
    for key in _PERSON_ID_DETAIL_KEYS:
        val = mapping.get(key)
        if isinstance(val, str) and val in erased_ids:
            return val
    for key in _IDENTITY_OR_PERSON_ID_DETAIL_KEYS:
        pid = _erased_person_for_id(mapping.get(key), erased_ids, erased_identity_person)
        if pid is not None:
            return pid
    if check_id:
        pid = _erased_person_for_id(mapping.get('id'), erased_ids, erased_identity_person)
        if pid is not None:
            return pid
    subject = mapping.get('subject')
    if isinstance(subject, dict):
        return _erased_person_in_mapping(subject, erased_ids, erased_identity_person, check_id=False)
    return None


def _mask_erased_detail(value, erased_ids, erased_identity_person, default_pid=None):
    """Copy-on-write masking of name fields inside detail payloads for removed people."""
    if isinstance(value, dict):
        local_pid = _erased_person_in_mapping(value, erased_ids, erased_identity_person, check_id=False) or default_pid
        replacement = former_staff_label(local_pid) if local_pid is not None else None
        copied = None
        for key, item in value.items():
            if replacement is not None and key in _PERSON_NAME_DETAIL_KEYS and isinstance(item, str) and item:
                if copied is None:
                    copied = dict(value)
                copied[key] = replacement
            elif isinstance(item, (dict, list)):
                nested = _mask_erased_detail(item, erased_ids, erased_identity_person,
                                             default_pid=local_pid if isinstance(item, dict) else None)
                if nested is not item:
                    if copied is None:
                        copied = dict(value)
                    copied[key] = nested
        return copied if copied is not None else value
    if isinstance(value, list):
        copied = None
        for idx, item in enumerate(value):
            if isinstance(item, (dict, list)):
                nested = _mask_erased_detail(item, erased_ids, erased_identity_person, default_pid=None)
                if nested is not item:
                    if copied is None:
                        copied = list(value)
                    copied[idx] = nested
        return copied if copied is not None else value
    return value


def _erased_event_context(db, department_id, events, receipts, erased_ids):
    """Batch-resolve removed people and any target records in this page referencing them."""
    if not events or not erased_ids:
        return {}, {}, {}
    erased_identity_person = dict(db.execute(
        select(m.Identity.id, m.Identity.person_id).where(m.Identity.person_id.in_(erased_ids))
    ).all())

    role_ids, self_approval_ids, delegation_ids = set(), set(), set()
    notification_ids, outbox_ids, agent_grant_ids = set(), set(), set()
    for event in events:
        target = event.get('target_id')
        if not target:
            continue
        kind = event.get('kind')
        detail = event.get('detail') or {}
        target_kind = detail.get('target_kind') if event.get('action') == 'command.refused' else kind
        if target_kind == 'role':
            role_ids.add(target)
        elif target_kind == 'self_approval':
            self_approval_ids.add(target)
        elif target_kind == 'review_delegation':
            delegation_ids.add(target)
        elif target_kind == 'notification':
            notification_ids.add(target)
        elif target_kind == 'outbox':
            outbox_ids.add(target)
        elif target_kind == 'agent_grant':
            agent_grant_ids.add(target)

    target_records = {}
    target_erased_pid = {}
    if role_ids:
        for row_id, identity_id, role, starts_on, ends_on in db.execute(
            select(m.RoleBinding.id, m.RoleBinding.identity_id, m.RoleBinding.role,
                   m.RoleBinding.starts_on, m.RoleBinding.ends_on)
            .where(m.RoleBinding.department_id == department_id, m.RoleBinding.id.in_(role_ids))
        ):
            target_records[('role', row_id)] = {
                'id': row_id, 'identity_id': identity_id, 'role': role,
                'starts_on': json_value(starts_on), 'ends_on': json_value(ends_on),
            }
            if identity_id in erased_identity_person:
                target_erased_pid[('role', row_id)] = erased_identity_person[identity_id]
    if self_approval_ids:
        for row_id, identity_id, role, actions, starts_on, ends_on in db.execute(
            select(m.SelfApprovalPermission.id, m.SelfApprovalPermission.identity_id,
                   m.SelfApprovalPermission.role, m.SelfApprovalPermission.actions,
                   m.SelfApprovalPermission.starts_on, m.SelfApprovalPermission.ends_on)
            .where(m.SelfApprovalPermission.department_id == department_id,
                   m.SelfApprovalPermission.id.in_(self_approval_ids))
        ):
            target_records[('self_approval', row_id)] = {
                'id': row_id, 'identity_id': identity_id, 'role': role, 'actions': actions,
                'starts_on': json_value(starts_on), 'ends_on': json_value(ends_on),
            }
            if identity_id in erased_identity_person:
                target_erased_pid[('self_approval', row_id)] = erased_identity_person[identity_id]
    if delegation_ids:
        for row_id, delegator_id, delegate_id, starts_at, expires_at in db.execute(
            select(m.ReviewDelegation.id, m.ReviewDelegation.delegator_id, m.ReviewDelegation.delegate_id,
                   m.ReviewDelegation.starts_at, m.ReviewDelegation.expires_at)
            .where(m.ReviewDelegation.department_id == department_id, m.ReviewDelegation.id.in_(delegation_ids))
        ):
            target_records[('review_delegation', row_id)] = {
                'id': row_id, 'delegator_id': delegator_id, 'delegate_id': delegate_id,
                'starts_at': json_value(starts_at), 'expires_at': json_value(expires_at),
            }
            pid = erased_identity_person.get(delegator_id) or erased_identity_person.get(delegate_id)
            if pid is not None:
                target_erased_pid[('review_delegation', row_id)] = pid
    if notification_ids:
        for row_id, identity_id in db.execute(
            select(m.Notification.id, m.Notification.identity_id).where(m.Notification.id.in_(notification_ids))
        ):
            if identity_id in erased_identity_person:
                target_erased_pid[('notification', row_id)] = erased_identity_person[identity_id]
    delivery_source_ids = notification_ids | outbox_ids
    if delivery_source_ids:
        delivery_filter = (
            or_(m.EmailDelivery.outbox_id.in_(outbox_ids), m.EmailDelivery.source_outbox_id.in_(delivery_source_ids))
            if outbox_ids else m.EmailDelivery.source_outbox_id.in_(delivery_source_ids)
        )
        for outbox_id, source_outbox_id, person_id, identity_id in db.execute(
            select(m.EmailDelivery.outbox_id, m.EmailDelivery.source_outbox_id,
                   m.EmailDelivery.person_id, m.EmailDelivery.identity_id)
            .where(m.EmailDelivery.department_id == department_id, delivery_filter)
        ):
            pid = _erased_person_for_id(person_id, erased_ids, erased_identity_person) \
                or _erased_person_for_id(identity_id, erased_ids, erased_identity_person)
            if pid is not None:
                if source_outbox_id in notification_ids:
                    target_erased_pid[('notification', source_outbox_id)] = pid
                if outbox_id in outbox_ids:
                    target_erased_pid[('outbox', outbox_id)] = pid
                if source_outbox_id in outbox_ids:
                    target_erased_pid[('outbox', source_outbox_id)] = pid
    if outbox_ids:
        for row_id, payload in db.execute(
            select(m.Outbox.id, m.Outbox.payload)
            .where(m.Outbox.department_id == department_id, m.Outbox.id.in_(outbox_ids))
        ):
            pid = _erased_person_in_mapping(payload, erased_ids, erased_identity_person)
            if pid is not None:
                target_erased_pid[('outbox', row_id)] = pid
    if agent_grant_ids:
        for row_id, person_id, identity_id in db.execute(
            select(m.AgentGrant.id, m.AgentGrant.person_id, m.AgentGrant.identity_id)
            .where(m.AgentGrant.department_id == department_id, m.AgentGrant.id.in_(agent_grant_ids))
        ):
            pid = _erased_person_for_id(person_id, erased_ids, erased_identity_person) \
                or _erased_person_for_id(identity_id, erased_ids, erased_identity_person)
            if pid is not None:
                target_erased_pid[('agent_grant', row_id)] = pid

    event_erased_pid = {}
    for event in events:
        detail = event.get('detail') or {}
        target = event.get('target_id')
        target_kind = detail.get('target_kind') if event.get('action') == 'command.refused' else event.get('kind')
        pid = (
            _erased_person_for_id(target, erased_ids, erased_identity_person)
            or _erased_person_in_mapping(detail, erased_ids, erased_identity_person)
            or target_erased_pid.get((target_kind, target))
            or _erased_person_in_mapping(receipts.get(detail.get('receipt_id')), erased_ids, erased_identity_person, check_id=True)
        )
        if pid is not None:
            event_erased_pid[id(event)] = pid
    return erased_identity_person, target_records, event_erased_pid


def _erased_target_label(event, erased_pid, value, names):
    """Project a consistent removed-person label without reading stored detail.target_label."""
    detail = event.get('detail') or {}
    label = former_staff_label(erased_pid)
    if event['action'] == 'account.invite':
        roles = [role for role in (detail.get('roles') or []) if isinstance(role, str)]
        return f"{label} · {', '.join(s.ROLE_LABELS.get(role, role) for role in roles)}" if roles else label
    if event['kind'] in {'role', 'self_approval', 'review_delegation'} and value:
        return _subject(event['kind'], value, names) or label
    if event['kind'] == 'role' and isinstance(detail.get('roles'), list) and detail['roles']:
        roles = [s.ROLE_LABELS.get(role, role) for role in detail['roles'] if isinstance(role, str)]
        if roles:
            return f"{', '.join(roles)} to {label}"
    if event['kind'] in RELATIONSHIP_ITEMS and value:
        return _subject(event['kind'], value, names)
    return label


def subjects(db, department_id, events):
    """Resolve historical targets in bounded batches, preferring the event-time snapshot."""
    if not events:
        return events
    pending = [event for event in events if not (event.get('detail') or {}).get('target_label') and not _stored(event)]
    rule_events = [event for event in pending if event['action'] in RULE_SUBJECT_ACTIONS]
    # Check organisation scope and removed people once per batch; when present, also inspect receipts on labelled events.
    d1, d2, ae = aliased(m.Department), aliased(m.Department), aliased(m.AuditEvent)
    erased_rows = db.execute(
        select(d1.organisation_id, ae.target_id)
        .select_from(d1)
        .outerjoin(d2, d2.organisation_id == d1.organisation_id)
        .outerjoin(ae, and_(ae.department_id == d2.id, ae.action == 'person.anonymise', ae.target_id.is_not(None)))
        .where(d1.id == department_id)
    ).all()
    org_id = erased_rows[0][0] if erased_rows else None
    erased_ids = {target_id for _, target_id in erased_rows if target_id is not None}
    receipt_ids = {(event.get('detail') or {}).get('receipt_id') for event in pending
                   if event['kind'] in SUBJECT_MODELS or event['action'] in RULE_SUBJECT_ACTIONS}
    if erased_ids:
        for event in events:
            detail = event.get('detail') or {}
            if detail.get('receipt_id') and (detail.get('target_label') or any(k in detail for k in _PERSON_NAME_DETAIL_KEYS)):
                receipt_ids.add(detail['receipt_id'])
    receipt_ids.discard(None)
    r = m.CommandReceipt
    receipt_rows = list(db.execute(
        select(r.id, r.actor_id, r.result, r.command_kind)
        .where(r.department_id == department_id, r.id.in_(receipt_ids))
    )) if receipt_ids else []
    receipts = {ident: _result_value(result) for ident, _, result, _ in receipt_rows}
    rule_receipts = {(ident, actor_id): (result, kind) for ident, actor_id, result, kind in receipt_rows}
    rule_labels = _historical_rule_labels(db, department_id, rule_events, receipts=rule_receipts) if rule_events else {}
    subject_sources, kind_to_source, identity_ids = {}, {}, set()
    for kind, model in SUBJECT_MODELS.items():
        ids = {event['target_id'] for event in pending if event['kind'] == kind and event.get('target_id')
               and not receipts.get((event.get('detail') or {}).get('receipt_id'))}
        if not ids:
            continue
        if model is m.Identity:
            identity_ids.update(ids)
            kind_to_source[kind] = '_identity'
        else:
            subject_sources[kind] = (model, and_(model.department_id == department_id, model.id.in_(ids)))
            kind_to_source[kind] = kind
    if identity_ids:
        subject_sources['_identity'] = (
            m.Identity,
            and_(m.Identity.id.in_(identity_ids),
                 m.Identity.id.in_(select(m.RoleBinding.identity_id).where(m.RoleBinding.department_id == department_id))),
        )
    records = {}
    if subject_sources:
        fetched = records_many(db, subject_sources, exclude={'_identity': ('password_hash',)})
        for kind, source_key in kind_to_source.items():
            for row in fetched[source_key]:
                records[kind, row['id']] = row
    erased_identity_person, erased_records, event_erased_pid = (
        _erased_event_context(db, department_id, events, receipts, erased_ids) if erased_ids else ({}, {}, {})
    )
    values = {id(event): _stored(event) or erased_records.get((event['kind'], event.get('target_id')))
              or receipts.get((event.get('detail') or {}).get('receipt_id'))
              or records.get((event['kind'], event.get('target_id'))) for event in events}
    names = _names(db, department_id, values.values(), org_id=org_id)
    for pid in erased_ids:
        names[pid] = former_staff_label(pid)
    for iid, pid in erased_identity_person.items():
        names[iid] = former_staff_label(pid)
    for event in events:
        detail = event.get('detail')
        actor_erased_pid = erased_identity_person.get(event.get('actor_id'))
        if actor_erased_pid is not None and 'actor_display_name' in event:
            event['actor_display_name'] = former_staff_label(actor_erased_pid)
        value = values[id(event)]
        erased_pid = event_erased_pid.get(id(event))
        if erased_pid is not None:
            had_label = isinstance(detail, dict) and 'target_label' in detail
            projected_label = _erased_target_label(event, erased_pid, value, names) if (
                had_label or event['kind'] in SUBJECT_MODELS or event['kind'] in RELATIONSHIP_ITEMS
            ) else None
            event['target_label'] = projected_label
            if isinstance(detail, dict):
                projected_detail = _mask_erased_detail(detail, erased_ids, erased_identity_person, default_pid=erased_pid)
                if had_label:
                    if projected_detail is detail:
                        projected_detail = dict(detail)
                    projected_detail['target_label'] = projected_label
                if projected_detail is not detail:
                    event['detail'] = projected_detail
        else:
            if erased_ids and isinstance(detail, dict):
                projected_detail = _mask_erased_detail(detail, erased_ids, erased_identity_person, default_pid=None)
                if projected_detail is not detail:
                    event['detail'] = projected_detail
            event['target_label'] = ((event.get('detail') or {}).get('target_label') or rule_labels.get(event.get('id'))
                                     or (_subject(event['kind'], value, names) if value else None))
        event['summary'] = audit_summary(event['action'], event.get('count') or 1, event['target_label'])
    return events


def event_action(kind, result):
    if result.get('staffing_proposal'):
        return 'rule.propose'
    approval = result.get("approval")
    return f"{kind}_pending" if kind in {"policy.retire", "policy.restore"} and approval and not approval["complete"] else kind


def _closure_detail(db, result):
    """Which location was shut, when and why, before and after: a removed closure is kept nowhere else."""
    before, after = result.get('previous_value') or {}, result.get('record') or {}
    places = {row.id: row for row in db.scalars(select(m.Location).where(
        m.Location.id.in_({value['location_id'] for value in (before, after) if value})))}
    said = lambda value, field: (places[value['location_id']].name if field == 'location' else value[field]) if value else None  # noqa: E731
    changes = change_list({field: (said(before, field), said(after, field)) for field in ('location', 'start', 'end', 'reason')})
    shown = after or before
    location = places[shown['location_id']]
    zone = ZoneInfo(db.scalar(select(m.Organisation.timezone).join(
        m.Department, m.Department.organisation_id == m.Organisation.id).where(m.Department.id == location.department_id)))
    when = [datetime.fromisoformat(shown[key]).astimezone(zone) for key in ('start', 'end')]
    return {'target_label': f"{location.name}, {' – '.join(f'{at.day} {at:%b %Y %H:%M}' for at in when)}",
            'changes': changes}


def subject_detail(db, kind, result, *, department_id=None):
    """Persist only the subject and selected evidence needed to describe the change, never account credentials or private request text."""
    for key in ('staffing_proposal', 'staffing_decision', 'staffing_proposals'):
        if value := result.get(key):
            entries = value if isinstance(value, list) else [value]
            return {key: [{k: v for k, v in entry.items() if k != 'reason'} for entry in entries]}
    if kind == 'department.leave_balance_settings' and result.get('leave_allowance_changes'):
        return {'leave_allowance_changes': result['leave_allowance_changes']}
    if kind.startswith('closure.'):
        return _closure_detail(db, result)
    if kind == 'department.create':
        return {'target_label': result['department']['name'],
                'first_admin_binding_id': result['first_admin_binding']['id'], 'created': result['created']}
    if kind.startswith('workspace.') and any(result.get(k) for k in ('review_items', 'gap_acknowledgements', 'rejected_review_items', 'review_item_decisions')):
        return {k: result[k] for k in ('review_items', 'gap_acknowledgements', 'rejected_review_items', 'review_item_decisions') if k in result}
    if kind in RULE_SUBJECT_ACTIONS:
        detail = {'approval': result['approval']} if kind in {'policy.retire', 'policy.restore'} and result.get('approval') else {}
        if label := _rule_result_label(result):
            detail['target_label'] = label
        return detail
    head = kind.split('.', 1)[0]
    if head not in SUBJECT_MODELS:
        return {}
    value = _result_value(result)
    if not value:
        return {}
    if kind == "account.invite":
        identity_id = value.get("id")
        query = select(m.RoleBinding.role).where(m.RoleBinding.identity_id == identity_id)
        if department_id:
            query = query.where(m.RoleBinding.department_id == department_id)
        roles = sorted(db.scalars(query)) if identity_id else []
        person_name = None
        if department_id and value.get("person_id"):
            dept = db.get(m.Department, department_id)
            if dept is not None:
                person_name = db.scalar(select(m.Person.display_name).where(
                    m.Person.id == value["person_id"], department_person(dept.organisation_id, department_id)))
        label = person_name or (value.get("display_name") or "").strip() or "Account"
        return {"target_label": f"{label} · {', '.join(s.ROLE_LABELS.get(role, role) for role in roles)}" if roles else label,
                "roles": roles, "is_test": value.get("is_test", False)}
    if kind == "account.test_classification":
        return {'target_label': _subject(head, value, {}), 'is_test': value['is_test'],
                'previous_is_test': result['previous_is_test']}
    if kind == "identity.bind":
        return {'target_label': _subject(head, value, {}), 'is_test': value.get('is_test', False)}
    if kind == "identity.link_person":
        return {'target_label': _subject(head, value, {}), 'person_id': value.get('person_id'),
                'previous_person_id': result.get('previous_person_id')}
    if head in RELATIONSHIP_ITEMS:
        return {'subject': {key: json_value(value[key]) for key in SUBJECT_FIELDS if value.get(key) is not None}}
    ids = {value[key] for key in ('identity_id', 'delegator_id', 'delegate_id') if value.get(key)}
    names = dict(db.execute(select(m.Identity.id, m.Identity.display_name).where(m.Identity.id.in_(ids))).all()) if ids else {}
    return {'target_label': _subject(head, value, names)}


_SECRET_FIELD = re.compile(r"(^|_)(password|passwd|pass|passphrase|secret|token|(api|access|private|signing|encryption)_key"
                           r"|credential|webhook_url)s?($|_(hash|ciphertext|value)$)")


def _secret_fields(value):
    """The names in a value, at any depth, that hold a secret; `clientSecret` is read as `client_secret`."""
    if isinstance(value, dict):
        for key, child in value.items():
            if _SECRET_FIELD.search(re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", str(key)).lower().replace('-', '_')):
                yield str(key)
            yield from _secret_fields(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _secret_fields(child)


def change_list(changes):
    """`{field: (before, after)}` as an event stores it: only what differs, in the order given."""
    if secrets := sorted(set(_secret_fields(changes))):
        raise ValueError(f"Audit events never hold secret values; say only that they changed: {secrets}")
    rows = [{'field': field, 'before': json_value(before), 'after': json_value(after)}
            for field, (before, after) in changes.items()]
    return [row for row in rows if row['before'] != row['after']]


def values_text(detail):
    """An event's stored values in one CSV cell: `enabled: false -> true; seat_limit: null -> 25`."""
    return '; '.join(f"{row['field']}: {json.dumps(row['before'], ensure_ascii=False)} -> "
                     f"{json.dumps(row['after'], ensure_ascii=False)}" for row in (detail or {}).get('changes') or ())


def note_changes(db, changes):
    """For a command handler: the before and after values of the one event the command bus writes for this command."""
    db.info['audit_changes'] = change_list(changes)


def _redacted_change_summary(rows):
    """Return only changed field names for the durable envelope, never before/after values."""
    return {"fields": [row["field"] for row in rows]} if rows else None


def support_attribution(actor):
    """Authentication binds the support grant's requesting operator to the session identity."""
    grant = getattr(actor, "support_grant_id", None)
    return {"support_grant_id": grant, "impersonator_id": actor.identity_id if grant is not None else None}


def _new_record_event(db, actor, action, *, reason, detail, target_id=None,
                      correlation_id=None, target_type=None, outcome="success"):
    """Build one audit event without adding it to the session.

    The request context is the sole source for transport metadata. Envelope summaries intentionally contain field
    names only. Legacy ``reason``, ``detail`` and ``correlation_id`` remain populated during expand/contract.
    """
    if action not in AUDIT_ACTION_CATALOGUE:
        raise ValueError(f"Register {action!r} in packages/contracts/audit.py before recording it")
    if outcome not in {"success", "denied", "failure"}:
        raise ValueError("Audit outcome must be success, denied, or failure")
    context = get_request_context()
    request_id = (context.request_id if context else None) or db.info.get("request_id")
    trace_id = (context.trace_id if context else None) or db.info.get("trace_id")
    ip_address = context.ip_address if context else db.info.get("ip_address")
    user_agent = context.user_agent if context else db.info.get("user_agent")
    legacy_correlation = correlation_id or db.info.get('correlation_id') or request_id or m.uid()
    department_id = getattr(actor, "department_id", None)
    organisation_id = getattr(actor, "organisation_id", None)
    if organisation_id is None and department_id is not None:
        # Audit enrichment must not flush an in-progress legacy writer just to recover its tenant id. The
        # command transaction owns the eventual flush and may still be assembling related rows.
        with db.no_autoflush:
            department = db.get(m.Department, department_id)
        organisation_id = department.organisation_id if department is not None else None
    # Both direct changes and command details (including closures) use validated change_list rows.
    change_rows = detail.get('changes')
    return m.AuditEvent(
        organisation_id=organisation_id, department_id=department_id,
        actor_id=actor.identity_id, **support_attribution(actor), action=action,
        target_type=target_type or (action.split(".", 1)[0] if target_id else None), target_id=target_id,
        outcome=outcome, ip_address=ip_address, user_agent=user_agent,
        request_id=request_id or legacy_correlation, trace_id=trace_id or legacy_correlation,
        schema_version=1, before_summary=_redacted_change_summary(change_rows),
        after_summary=_redacted_change_summary(change_rows), reason=reason, correlation_id=legacy_correlation,
        detail=detail)


def record_event(db, actor, action, *, reason, target_id=None, target_label=None, changes=None, detail=None,
                 correlation_id=None, target_type=None, outcome="success"):
    """Record one audit event for a change made outside the command bus, in the caller's transaction."""
    rows = change_list(changes or {})
    evidence = {**(detail or {}), **({'target_label': target_label} if target_label else {}),
                **({'changes': rows} if rows else {})}
    event = _new_record_event(db, actor, action, reason=reason, target_id=target_id, detail=evidence,
                              correlation_id=correlation_id, target_type=target_type, outcome=outcome)
    db.add(event)
    return event


def event_scope(actor, group=None):
    """The events a reader's page starts from: their department's, or the organisation-wide ones from any department."""
    e = m.AuditEvent
    here = e.department_id == actor.department_id
    if group == ORGANISATION_AUDIT_GROUP:
        here = and_(e.department_id.in_(select(m.Department.id).where(m.Department.organisation_id == actor.organisation_id)),
            # A new department's log starts with a copy of the entry its creator's department has.
            or_(e.action != 'department.create', e.department_id != e.target_id))
    return here if group is None else and_(here, e.action.in_(AUDIT_GROUP_ACTIONS[group]))


def name_departments(db, actor, events):
    """Say which other department an organisation-wide change was made from."""
    if elsewhere := {event['department_id'] for event in events} - {actor.department_id}:
        names = dict(db.execute(select(m.Department.id, m.Department.name).where(
            m.Department.id.in_(elsewhere), m.Department.organisation_id == actor.organisation_id)).all())
        for event in events:
            event['department'] = names.get(event['department_id'])
    return events


def command_event(db, kind, result, *, department_id, actor_id, target_id, reason, correlation_id, detail):
    actor = SimpleNamespace(department_id=department_id, identity_id=actor_id)
    return _new_record_event(
        db, actor, event_action(kind, result), reason=reason, target_id=target_id,
        correlation_id=correlation_id, detail={**subject_detail(db, kind, result, department_id=department_id), **detail},
    )


def summary_match(db, actor, q):
    """Search clauses for what an entry shows besides its reason and actor: its sentence and its subject."""
    from sqlalchemy import false
    from packages.contracts.audit import summary_actions
    e = m.AuditEvent
    like, escape = "%" + re.sub(r"([\\%_])", r"\\\1", q.strip()) + "%", "\\"
    actions = summary_actions(q)
    people = select(m.Person.id).where(m.Person.organisation_id == actor.organisation_id,
                                       m.Person.display_name.ilike(like, escape=escape))
    items = {key: select(model.id).where(model.department_id == actor.department_id, model.name.ilike(like, escape=escape))
             for key, model in (('category_id', m.Category), ('service_id', m.Service), ('capability_id', m.Capability))}
    erased = erased_people(actor.organisation_id)
    erased_identities = select(m.Identity.id).where(m.Identity.person_id.in_(erased))
    erased_roles = select(m.RoleBinding.id).where(m.RoleBinding.department_id == actor.department_id,
                                                  m.RoleBinding.identity_id.in_(erased_identities))
    erased_self_approvals = select(m.SelfApprovalPermission.id).where(
        m.SelfApprovalPermission.department_id == actor.department_id,
        m.SelfApprovalPermission.identity_id.in_(erased_identities))
    erased_delegations = select(m.ReviewDelegation.id).where(
        m.ReviewDelegation.department_id == actor.department_id,
        or_(m.ReviewDelegation.delegator_id.in_(erased_identities),
            m.ReviewDelegation.delegate_id.in_(erased_identities)))
    erased_target = or_(
        e.target_id.in_(erased),
        e.target_id.in_(erased_identities),
        e.target_id.in_(erased_roles),
        e.target_id.in_(erased_self_approvals),
        e.target_id.in_(erased_delegations),
        e.detail['person_id'].as_string().in_(erased),
        e.detail['identity_id'].as_string().in_(erased_identities),
    )
    return [e.action.in_(actions) if actions else false(),
            e.detail[('subject', 'person_id')].as_string().in_(people),
            *(e.detail[('subject', key)].as_string().in_(ids) for key, ids in items.items()),
            and_(e.detail['target_label'].as_string().ilike(like, escape=escape), ~erased_target)]


def siem_lines(db, actor, batch):
    """Serialize a scoped batch of audit rows as NDJSON lines matching /api/audit projections."""
    if not batch:
        return []
    events = [
        {
            'id': e.id,
            'actor_id': e.actor_id,
            'actor_display_name': name,
            'kind': e.action.split('.', 1)[0],
            'action': e.action,
            'detail': dict(e.detail or {}),
            'target_id': e.target_id,
        }
        for e, name, _, _ in batch
    ]
    mask_balance_details(db, actor, events)
    mask_absence_category(db, actor, events)
    subjects(db, actor.department_id, events)
    lines = []
    for (e, _name, _actor_pid, visible_reason), event in zip(batch, events):
        detail = json_value(event['detail'] or {})
        payload = {
            'schema_version': '1',
            'id': e.id,
            'occurred_at': aware(e.created_at).astimezone(timezone.utc).isoformat(),
            'department_id': e.department_id,
            'actor_id': e.actor_id,
            'actor_display_name': event['actor_display_name'],
            'action': e.action,
            'kind': event['kind'],
            'target_id': e.target_id,
            'summary': event['summary'],
            'reason': visible_reason,
            'self_approved': bool((event['detail'] or {}).get('self_approved')),
            'correlation_id': e.correlation_id,
            'detail': detail,
        }
        encoded = json.dumps(payload, separators=(',', ':'), ensure_ascii=False) + '\n'
        if len(encoded.encode('utf-8')) <= AUDIT_SIEM_LINE_MAX_BYTES:
            lines.append(encoded)
            continue
        changes = detail.get('input_changes') if isinstance(detail, dict) else None
        lines.extend(_siem_chunk_lines(payload, changes if isinstance(changes, list) else []))
    return lines


def _siem_chunk_lines(payload, changes):
    """Split input_changes with pre-serialized byte accounting in a single pass."""
    detail = payload['detail']
    item_bytes = [json.dumps(item, separators=(',', ':'), ensure_ascii=False).encode('utf-8') for item in changes]
    if not item_bytes:
        return _siem_fragment_lines(payload, changes)

    def pack(marker_width):
        marker = 10 ** marker_width - 1
        probe = {**payload, 'part': marker, 'parts': marker,
                 'detail': {**detail, 'input_changes': []}}
        fixed = len(json.dumps(probe, separators=(',', ':'), ensure_ascii=False).encode('utf-8')) - 1
        capacity = AUDIT_SIEM_LINE_MAX_BYTES - fixed - 2
        if capacity < len(item_bytes[0]):
            return None
        chunks, current, used = [], [], 0
        for raw, item in zip(item_bytes, changes):
            needed = len(raw) + (1 if current else 0)
            if current and used + needed > capacity:
                chunks.append(current)
                current, used = [], 0
            current.append(item)
            used += len(raw) + (1 if len(current) > 1 else 0)
        if current:
            chunks.append(current)
        return chunks

    marker_width = 1
    for _ in range(3):
        chunks = pack(marker_width)
        if chunks is None:
            return _siem_fragment_lines(payload, changes)
        actual_width = max(1, len(str(len(chunks))))
        if actual_width <= marker_width:
            break
        marker_width = actual_width
    parts = len(chunks)
    lines = []
    for index, chunk in enumerate(chunks, 1):
        part = {**payload, 'part': index, 'parts': parts,
                'detail': {**detail, 'input_changes': chunk}}
        encoded = json.dumps(part, separators=(',', ':'), ensure_ascii=False) + '\n'
        if len(encoded.encode('utf-8')) > AUDIT_SIEM_LINE_MAX_BYTES:
            return _siem_fragment_lines(payload, changes)
        lines.append(encoded)
    return lines

def _siem_fragment_lines(payload, changes):
    """Fallback that preserves exact serialized input_changes text in bounded NDJSON fragments."""
    detail = payload.get('detail') or {}
    receipt_id = str(payload.get('correlation_id') or payload.get('id'))
    raw_items = [json.dumps(item, separators=(',', ':'), ensure_ascii=False) for item in changes]
    if not raw_items:
        raw_items = ['']

    def char_cost(char):
        # raw is already JSON text, then it is encoded again as a JSON string field
        return max(4, len(char.encode('utf-8')) * 4)

    fragment_detail = {key: value for key, value in detail.items() if key != 'input_changes'}

    def truncated_detail():
        summary = {
            'siem_detail_truncated': True,
            'siem_detail_summary': 'Oversized audit detail omitted from SIEM fragment envelope',
        }
        if changes:
            summary.update(input_changes_truncated=True, input_changes_total=len(changes))
        return summary

    def split(width):
        nonlocal fragment_detail
        marker = 10 ** width - 1
        item_index_marker = max(0, len(raw_items) - 1)
        base = {**payload, 'receipt_id': receipt_id, 'part': marker, 'parts': marker,
                'detail': fragment_detail,
                'input_changes_item_index': item_index_marker, 'input_changes_item_fragment': '',
                'input_changes_item_fragment_index': marker, 'input_changes_item_fragments': marker}
        fixed = len(json.dumps(base, separators=(',', ':'), ensure_ascii=False).encode('utf-8')) + 1
        if fixed > AUDIT_SIEM_LINE_MAX_BYTES or AUDIT_SIEM_LINE_MAX_BYTES - fixed < (16 if changes else 0):
            # Preserve the event as bounded fragment records even when its non-input envelope is itself oversized.
            fragment_detail = truncated_detail()
            base['detail'] = fragment_detail
            fixed = len(json.dumps(base, separators=(',', ':'), ensure_ascii=False).encode('utf-8')) + 1
        capacity = AUDIT_SIEM_LINE_MAX_BYTES - fixed
        out = []
        for item_index, raw in enumerate(raw_items):
            start, used = 0, 0
            for offset, char in enumerate(raw):
                cost = char_cost(char)
                if used and used + cost > capacity:
                    out.append((item_index, raw[start:offset]))
                    start, used = offset, 0
                used += cost
            out.append((item_index, raw[start:]))
        return out

    width = 1
    for _ in range(3):
        fragments = split(width)
        actual_width = max(1, len(str(len(fragments))))
        if actual_width <= width:
            break
        width = actual_width
    parts = len(fragments)
    counts = Counter(index for index, _ in fragments)
    lines = []
    seen = Counter()
    for part_index, (item_index, fragment) in enumerate(fragments, 1):
        seen[item_index] += 1
        part = {**payload, 'receipt_id': receipt_id, 'part': part_index, 'parts': parts,
                'detail': fragment_detail,
                'input_changes_item_index': item_index,
                'input_changes_item_fragment_index': seen[item_index],
                'input_changes_item_fragment': fragment,
                'input_changes_item_fragments': counts[item_index]}
        encoded = json.dumps(part, separators=(',', ':'), ensure_ascii=False) + '\n'
        require(len(encoded.encode('utf-8')) <= AUDIT_SIEM_LINE_MAX_BYTES, 'AUDIT_EXPORT_ROW_TOO_LARGE',
                'An audit event is too large to export safely', 413)
        lines.append(encoded)
    return lines
