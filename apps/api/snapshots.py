"""Build version-bound pure domain inputs from canonical relational records."""
import hashlib
import json
import uuid
from bisect import bisect_left
from collections import OrderedDict, defaultdict
from collections.abc import Mapping
from packages.contracts.schemas import GENERATION_RUNTIME_OPTIONS
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, UTC
from functools import cache
from operator import itemgetter
from threading import Lock
from typing import Literal, NamedTuple
from weakref import ref
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from sqlalchemy import JSON, Date, DateTime, Text, and_, case, cast, column, false, func, inspect, literal, null, or_, select, true, tuple_, union_all
from sqlalchemy.engine import Row, RowMapping
from sqlalchemy.orm import defer, object_session
from . import models as m
from .serialization import (CATALOGUE_CONVERSION_DETAIL_FIELDS, TYPED_LEAVE_TEXT, _record_fields, json_array_rows, json_strings, json_value,
                            record, records_many, rows_many, shift_link_rows, active_closure_links)
from packages.domain.conditions import COVER_AUTHORITY_KEYS, COVER_DUTY_AUTHORITY_KEYS, has_session_lines, with_tags
from packages.domain.duty_runs import MAX_CONTEXT_PADDING_DAYS, REST, context_padding
from packages.domain.input_manifest import advice_cache_hint
from packages.domain.time import aware, local_midnight, overlaps
from packages.domain.capacity_absence import has_capacity_evidence
from packages.domain.recurrence import CAPACITY_STATE_FIELD, SERIES_STATE_FIELDS, issued_state, with_series_state
from packages.domain.overlap import MAX_DUTY_DURATION, overlap_dates
from packages.domain.serialization import json_default
from packages.domain.supervision_continuity import history_needs
from packages.domain.validation import ENGINE_VERSION, TYPE_LABEL_FIELDS, prepare_draft_type_safety
from .settings import Settings, quota_policy_limit


FAIRNESS_QUALIFICATION_KEYS = ('memberships', 'grants', 'rotations', 'programme_memberships', 'eligibilities',
                               'rotation_type_service_grants')
COVER_EVIDENCE_FORMAT = 2
COVER_CATALOGUE_KEYS = ('categories', 'capabilities', 'programmes', 'cohorts', 'rotation_types')
COVER_EVIDENCE_FIELDS = (dict.fromkeys((*COVER_CATALOGUE_KEYS, 'people', 'commitments'), dict)
                         | dict.fromkeys(('policies', 'availability', 'exceptions'), list))


class DomainSnapshot(dict):
    """A snapshot mapping with read-only diagnostics kept outside its input keys."""
    def __init__(self, *args, read_quality=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.read_quality = read_quality if read_quality is not None else {}


@dataclass(frozen=True)
class SnapshotInputBaseline:
    classification: Literal['captured', 'captured_safety', 'live']
    groups: tuple[str, ...] = ()
    # On split model rows, each field names its capture groups; an empty tuple is live.
    fields: Mapping[str, tuple[str, ...]] | None = None
    live_validity: bool = False
    live_member_kinds: frozenset[str] = frozenset()
    safety_exceptions_only: bool = False
    overlay: Literal['openings', 'operational', 'qualification'] | None = None
    # The payload family that carries these rows when the projection folds them into another key.
    payload_key: str | None = None


class SnapshotInputSpec(NamedTuple):
    key: str
    model: type
    category: str
    scope: str | None
    shape: str | None
    exclusions: frozenset[str]
    baseline: SnapshotInputBaseline


# One registry owns the tables that can change a prepared snapshot's inputs.
# ``shape`` describes how the row is projected by ``_snapshot_inputs``; rows
# with ``shape=None`` are read by the live domain-snapshot stages below.
# ``scope`` is used to build the bounded source predicates for the shared
# projection.  The revision listener and its structural guard consume this
# same registry, so a new source cannot silently escape invalidation.
SNAPSHOT_INPUT_SOURCE_SPECS = (
    # Shared department catalogue and governed records.
    SnapshotInputSpec('accounting_calendars', m.AccountingCalendar, 'general', 'organisation', 'keyed', frozenset(),
        SnapshotInputBaseline('captured', ('calendars',))),
    SnapshotInputSpec('operating_calendars', m.OperatingCalendar, 'general', 'department', 'keyed', frozenset(),
        SnapshotInputBaseline('captured', ('calendars',), overlay='openings')),
    SnapshotInputSpec('resource_pools', m.ResourcePool, 'general', 'department', 'keyed', frozenset(),
        SnapshotInputBaseline('captured_safety', ('duties',), live_validity=True, overlay='operational')),
    SnapshotInputSpec('categories', m.Category, 'general', 'department', 'keyed', frozenset(),
        SnapshotInputBaseline('captured', ('duties',), overlay='qualification')),
    SnapshotInputSpec('capabilities', m.Capability, 'general', 'department', 'keyed', frozenset(),
        SnapshotInputBaseline('captured', ('duties',), overlay='qualification')),
    SnapshotInputSpec('location_types', m.LocationType, 'general', 'department', 'keyed', frozenset(),
        SnapshotInputBaseline('captured', ('duties',), live_validity=True)),
    SnapshotInputSpec('locations', m.Location, 'general', 'department', 'keyed', frozenset(),
        SnapshotInputBaseline('captured_safety', ('duties',), live_validity=True)),
    SnapshotInputSpec('services', m.Service, 'general', 'department', 'keyed', frozenset(),
        SnapshotInputBaseline('captured', ('duties',), live_validity=True)),
    SnapshotInputSpec('types', m.AssignmentType, 'general', 'department', 'keyed', frozenset(),
        SnapshotInputBaseline('captured_safety', ('duties',), live_validity=True)),
    SnapshotInputSpec('programmes', m.Programme, 'general', 'department', 'keyed', frozenset(),
        SnapshotInputBaseline('captured', ('calendars',), overlay='qualification')),
    SnapshotInputSpec('rotation_types', m.RotationType, 'general', 'department', 'keyed', frozenset(),
        SnapshotInputBaseline('captured', ('calendars',), overlay='qualification')),
    SnapshotInputSpec('rotation_type_service_grants', m.RotationTypeServiceGrant, 'general', 'department', 'listed', frozenset(),
        SnapshotInputBaseline('live', ('people',), overlay='qualification')),
    SnapshotInputSpec('cohorts', m.Cohort, 'general', 'department', 'keyed', frozenset(),
        SnapshotInputBaseline('captured', ('calendars',), overlay='qualification')),
    SnapshotInputSpec('memberships', m.Membership, 'general', 'department', 'listed', frozenset(),
        SnapshotInputBaseline('live', ('people',), overlay='qualification')),
    SnapshotInputSpec('eligibilities', m.Eligibility, 'general', 'department', 'listed', frozenset(),
        SnapshotInputBaseline('live', ('people',), overlay='qualification')),
    SnapshotInputSpec('grants', m.CapabilityGrant, 'general', 'department', 'listed', frozenset(),
        SnapshotInputBaseline('live', ('people',), overlay='qualification')),
    SnapshotInputSpec('closures', m.LocationClosure, 'general', 'department', 'listed', frozenset(),
        SnapshotInputBaseline('live', ('calendars',), overlay='operational')),
    SnapshotInputSpec('policies', m.Policy, 'general', 'department', 'listed', frozenset(),
        SnapshotInputBaseline('captured_safety', ('rules',))),
    SnapshotInputSpec('exceptions', m.PolicyException, 'general', 'department', 'listed', frozenset(),
        SnapshotInputBaseline('captured_safety', ('rules',), safety_exceptions_only=True)),
    SnapshotInputSpec('recurring_series', m.RecurringSeries, 'general', 'department', 'listed', frozenset(),
        SnapshotInputBaseline('captured', ('duties',))),
    SnapshotInputSpec('programme_memberships', m.ProgrammeMembership, 'general', 'department', 'listed', frozenset({'training_years'}),
        SnapshotInputBaseline('live', ('people',), overlay='qualification')),
    SnapshotInputSpec('mentorships', m.Mentorship, 'general', 'department', 'listed', frozenset(),
        SnapshotInputBaseline('live', ('people',), overlay='qualification')),
    SnapshotInputSpec('scheduling_facts', m.SchedulingFact, 'general', 'department', 'scheduling', frozenset(),
        SnapshotInputBaseline('live', ('rules',))),
    SnapshotInputSpec('catalogue_conversions', m.CatalogueConversion, 'general', 'department', 'scheduling', frozenset(),
        SnapshotInputBaseline('captured', ('rules',))),
    SnapshotInputSpec('type_lead_ownership', m.TypeLeadOwnership, 'general', 'department', 'scheduling', frozenset(),
        SnapshotInputBaseline('live', ('rules',))),
    SnapshotInputSpec('policy_seed_lines', m.PolicySeedLine, 'general', 'department', 'scheduling', frozenset(),
        SnapshotInputBaseline('captured', ('rules',))),
    SnapshotInputSpec('source_bindings', m.RuleSourceBinding, 'general', 'department', 'scheduling', frozenset(),
        SnapshotInputBaseline('captured', ('rules',))),
    SnapshotInputSpec('date_sets', m.DateSet, 'general', 'department', 'date_set', frozenset(),
        SnapshotInputBaseline('captured', ('calendars',), overlay='openings')),
    SnapshotInputSpec('tags', m.Tag, 'general', 'department', 'tag', frozenset(),
        SnapshotInputBaseline('captured', ('calendars',), overlay='qualification')),
    SnapshotInputSpec('tag_members', m.TagMember, 'general', 'department', 'tag_member', frozenset(),
        SnapshotInputBaseline('captured', ('calendars',), live_member_kinds=frozenset({'people'}), payload_key='tags')),
    SnapshotInputSpec('people', m.Person, 'general', 'organisation', 'people', frozenset(),
        SnapshotInputBaseline('live', ('people',))),
    SnapshotInputSpec('departments', m.Department, 'general', 'organisation', 'departments', frozenset({
        'revision', 'catalogue_revision', 'events_checked_on', 'score_check_enabled',
        'agent_access_enabled', 'agent_idle_days', 'agent_max_days',
        # Swap workflows, retirement approvals and presentation controls do not change scheduling inputs.
        'leave_reason_display',
        'swap_offer_window_days', 'swap_open_offer_cap', 'swap_kinds_allowed', 'swap_open_offers',
        'swap_review_route_id', 'swap_auto_prepare', 'swap_auto_publish',
        'policy_retire_approvals_required',
        *(f'generation_defaults.{key}' for key in GENERATION_RUNTIME_OPTIONS),
        # Display keys are named one by one, so a key added to the column later is a scheduling input until
        # it is listed here. A run reads its animation from the frozen draft baseline, only to pace previews.
        *(f'display_settings.{key}' for key in (
            'names_default', 'person_label', 'properties', 'person_labels_enabled', 'honorifics', 'name_particles',
            'ignore_al_prefix', 'avoid_duplicate_codes', 'tags', 'rule_catalogue', 'whereabouts', 'times_of_day',
            'generation_controls', 'autoschedule_animation', 'print_min_scale', 'offline_duties_ttl_hours',
            # Decide whether a finding stops a change or requires confirmation, not what is found; each change keeps the values it was sent with.
            'older_problems_stop', 'absence_can_publish_uncovered')),
    }),
        SnapshotInputBaseline('captured', fields={
            'generation_defaults': ('score', 'auto'), 'wish_settings': ('score',), 'display_settings': ('display',),
            'weekend_days': ('calendars',), 'operating_calendar_id': ('calendars',),
            **dict.fromkeys((
                'id', 'revision', 'created_at', 'organisation_id', 'name', 'catalogue_revision',
                'ai_enabled', 'score_check_enabled', 'agent_access_enabled', 'agent_idle_days', 'agent_max_days',
                'bulk_settings', 'leave_reason_display', 'swap_offer_window_days',
                'swap_open_offer_cap', 'swap_kinds_allowed', 'swap_open_offers', 'swap_review_route_id',
                'swap_auto_prepare', 'swap_auto_publish', 'policy_retire_approvals_required', 'session_idle_minutes',
                'session_max_hours', 'session_idle_unlimited', 'session_max_unlimited', 'announcement_send_time',
                'announcement_auto_reminder_days', 'announcement_reminder_interval_hours', 'event_horizon_days',
                'event_receipt_window_days', 'events_checked_on', 'email_settings', 'cover_alert_lead_hours',
            ), ()),
        })),
    SnapshotInputSpec('programme_calendar_entries', m.ProgrammeCalendarEntry, 'general', 'department', None, frozenset(),
        SnapshotInputBaseline('live')),
    SnapshotInputSpec('rotations', m.Rotation, 'general', 'department', None, frozenset(),
        SnapshotInputBaseline('live', ('people',), overlay='qualification')),
    # Other rotas read these fields for external schedule and wish-budget context.
    # db.stamp_snapshot_inputs also tracks content edits for departments with overtime offers.
    # `validation` stamps only when a settled rota's stored `wishes` reservation
    # changes (db._wish_reservation_changes); other check saves do not.
    SnapshotInputSpec('workspaces', m.Workspace, 'general', 'department', None, frozenset({
        'access_version_id', 'name', 'origin', 'content_revision', 'created_by', 'last_edited_by',
        'base_publication_id', 'context_draft_id', 'submitted_fingerprint', 'submitted_at', 'review_snapshot', 'urgency',
        'urgency_reason', 'target_overrides', 'rule_adjustments', 'input_entries', 'series_selection', 'accepted_issues', 'archived_by',
        'archive_reason', 'archive_state', 'return_note', 'replaces_publication_id',
        'id', 'revision', 'created_at', 'department_id', 'validation'}),
        SnapshotInputBaseline('live')),
    SnapshotInputSpec('planning_group_versions', m.PlanningGroupVersion, 'general', 'department', None, frozenset(),
        SnapshotInputBaseline('live')),
    # Live stages that are part of the domain input even though they are not
    # copied into the shared catalogue projection above.
    SnapshotInputSpec('organisation', m.Organisation, 'general', 'organisation', None,
        frozenset({'revision', 'input_revision', 'availability_revision', 'paused_at', 'paused_reason', 'pause_billed'}),
        SnapshotInputBaseline('live', fields=dict.fromkeys((
            'paused_at', 'paused_reason', 'pause_billed', 'id', 'revision', 'created_at', 'name', 'timezone', 'week_start', 'input_revision', 'availability_revision',
            'share_people_between_departments',
        ), ()))),
    SnapshotInputSpec('organisation_compliance_floors', m.OrganisationComplianceFloor, 'general', 'organisation', None, frozenset(),
        SnapshotInputBaseline('live')),
    SnapshotInputSpec('publications', m.Publication, 'general', 'department', None, frozenset(),
        SnapshotInputBaseline('live')),
    SnapshotInputSpec('staff_wishes', m.StaffWish, 'general', 'department', None, frozenset(),
        SnapshotInputBaseline('live')),
    SnapshotInputSpec('wish_overrides', m.WishOverride, 'general', 'department', None, frozenset(),
        SnapshotInputBaseline('live')),
    SnapshotInputSpec('rotation_attachments', m.RotationAttachment, 'general', None, None, frozenset(),
        SnapshotInputBaseline('live')),
    SnapshotInputSpec('fairness_ledger', m.FairnessLedger, 'general', 'department', None, frozenset(),
        SnapshotInputBaseline('live')),
    SnapshotInputSpec('wish_ledger', m.WishLedger, 'general', 'department', None, frozenset(),
        SnapshotInputBaseline('live')),
    # One session's closed capacity slots. They belong to one rota, so `shift_records` puts them on their own
    # session and never in the shared department inputs, where another rota's baseline would show them.
    SnapshotInputSpec('capacity_slot_absence_closures', m.CapacitySlotAbsenceClosure, 'general', 'department', None,
        frozenset(), SnapshotInputBaseline('live')),
    # Leave/absence and protected-time inputs use the separate availability
    # revision so consumers can invalidate the narrower availability layer.
    SnapshotInputSpec('availability', m.Availability, 'availability', 'department', None, frozenset(),
        SnapshotInputBaseline('live')),
    SnapshotInputSpec('requests', m.RequestRecord, 'availability', 'department', None, frozenset(),
        SnapshotInputBaseline('live')),
    SnapshotInputSpec('publication_changes', m.PublicationChangeList, 'availability', 'department', None, frozenset(),
        SnapshotInputBaseline('live')),
    SnapshotInputSpec('role_bindings', m.RoleBinding, 'availability', 'department', None, frozenset(),
        SnapshotInputBaseline('live')),
    SnapshotInputSpec('identities', m.Identity, 'availability', 'person', None, frozenset({
        'revision', 'created_at', 'issuer', 'subject', 'subject_normalized', 'display_name', 'password_hash', 'last_sign_in_at'}),
        SnapshotInputBaseline('live')),
    SnapshotInputSpec('availability_patterns', m.AvailabilityPattern, 'availability', 'department', None, frozenset(),
        SnapshotInputBaseline('live')),
    SnapshotInputSpec('events', m.Event, 'availability', 'department', None, frozenset(),
        SnapshotInputBaseline('live')),
    SnapshotInputSpec('event_occurrences', m.EventOccurrence, 'availability', 'department', None, frozenset(),
        SnapshotInputBaseline('live')),
    SnapshotInputSpec('announcement_receipts', m.AnnouncementReceipt, 'availability', None, None, frozenset({'revision', 'delivered_at', 'read_at', 'acknowledged_at'}),
        SnapshotInputBaseline('live')),
)


SNAPSHOT_INPUT_BASELINE = {
    **{spec.key: spec.baseline for spec in SNAPSHOT_INPUT_SOURCE_SPECS},
    'department_ids': SnapshotInputBaseline('live'),
}


def snapshot_input_specs():
    """Return the canonical snapshot-input registry for guards and writers."""
    return SNAPSHOT_INPUT_SOURCE_SPECS


def snapshot_input_classes():
    return {cls for _, cls, *_ in SNAPSHOT_INPUT_SOURCE_SPECS}


def snapshot_hash(value: dict) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def session_key(row):
    """Session demand, independent of assigned people and cloned record IDs."""
    value = {key: row[key] for key in ('assignment_type_id', 'type_revision', 'type_snapshot',
                                      'location_id', 'attributes', 'cancelled')}
    value['service_ids'] = sorted(row['service_ids'])
    value.update({key: aware(row[key]).isoformat() for key in ('start', 'end')})
    return snapshot_hash(value)


def session_match_groups(rows, published):
    """Exact demand groups on both sides; callers may only map singleton pairs."""
    from packages.domain.recurrence import inactive
    groups, prior = defaultdict(list), defaultdict(list)
    for row in rows:
        groups[session_key(row)].append(row)
    for old in published:
        if not inactive(old):
            prior[session_key(old)].append(old)
    for key, old in prior.items():
        yield old, groups.get(key, [])


def mapped_score_baseline(rows, published, details=None):
    from packages.domain.score import flags
    if published is None:
        return None
    baseline, matched, unmatched, ambiguous = {}, 0, 0, 0
    for old, choices in session_match_groups(rows, published):
        if not choices:
            unmatched += len(old)
        elif len(choices) != 1 or len(old) != 1:
            ambiguous += len(old)
        else:
            matched += 1
            baseline.update({(choices[0]['id'], p['person_id']): flags(p) for p in old[0]['participants']})
    if details is not None:
        details.update(state='partial' if matched and (unmatched or ambiguous) else 'available' if matched else 'unavailable',
                       matched_sessions=matched, unmatched_sessions=unmatched, ambiguous_sessions=ambiguous)
    return baseline if matched else None


def generation_role_bindings(db, workspace):
    """Freeze only dated, linked role facts used by scheduling conditions."""
    binding, identity = m.RoleBinding, m.Identity
    rows = db.execute(select(identity.person_id, binding.role, binding.starts_on, binding.ends_on).join(
        identity, identity.id == binding.identity_id).where(
        binding.department_id == workspace.department_id, binding.revoked.is_(False),
        identity.disabled.is_(False), identity.person_id.is_not(None),
        binding.starts_on <= workspace.ends_on,
        or_(binding.ends_on.is_(None), binding.ends_on > workspace.starts_on),
    ).order_by(identity.person_id, binding.role, binding.starts_on, binding.ends_on))
    result = defaultdict(list)
    for person, role, starts, ends in rows:
        result[person].append({'role': role, 'starts_on': starts.isoformat(), 'ends_on': ends.isoformat() if ends else None})
    return dict(result)


def companion_role_trigger(policy):
    return has_session_lines(policy['definition']['rule'].get('when_conditions'), {'roles'})


def publication_score_baseline(db, workspace, rows=None, own_publication=None):
    """Freeze the named publication's assignments as scoring evidence, never as draft assignments."""
    if workspace.status in ('published', 'superseded'):
        publication = own_publication or db.scalar(select(m.Publication).where(m.Publication.workspace_id == workspace.id))
        # Historical publications predating this input retain their original scoring semantics.
        return json_value(publication.snapshot.get('score_baseline')) if publication else None
    if workspace.origin not in ('import', 'auto') or not workspace.base_publication_id:
        return None
    from .services.schedule import current_publications
    publication = db.scalar(current_publications(db, [workspace.department_id], as_query=True)
                            .where(m.Publication.id == workspace.base_publication_id))
    if publication is None:
        return None
    if rows is None:
        rows = workspace_shifts(db, workspace.id)
    details = {}
    # The retained snapshot is immutable; later effective-range trimming cannot change this baseline.
    baseline = mapped_score_baseline(rows, publication.snapshot['shifts'], details)
    return {'publication_id': publication.id, **details, 'assignments': None if baseline is None else [
        {'shift_id': sid, 'person_id': pid, 'team_lead': lead, 'overtime': overtime}
        for (sid, pid), (lead, overtime) in sorted(baseline.items())]}


_SHIFT_ATTRS = tuple(m.Shift.__mapper__.column_attrs)
_SHIFT_COLUMNS = tuple(getattr(m.Shift, attr.key) for attr in _SHIFT_ATTRS)
_SHIFT_KEYS = tuple(attr.key for attr in _SHIFT_ATTRS)
_SHIFT_DT_KEYS = tuple(attr.key for attr in _SHIFT_ATTRS if isinstance(attr.columns[0].type, DateTime))
_SHIFT_DATE_ONLY_KEYS = tuple(attr.key for attr in _SHIFT_ATTRS
                              if isinstance(attr.columns[0].type, Date) and not isinstance(attr.columns[0].type, DateTime))
_SHIFT_JSON_KEYS = tuple(attr.key for attr in _SHIFT_ATTRS if isinstance(attr.columns[0].type, JSON))
_SHIFT_SQLITE_COLUMNS = tuple(
    cast(getattr(m.Shift, attr.key), Text).label(attr.key)
    if isinstance(attr.columns[0].type, (DateTime, Date, JSON))
    else getattr(m.Shift, attr.key)
    for attr in _SHIFT_ATTRS
)
_ASSIGNMENT_SQLITE_PLAN = None


def _iso_datetime(value):
    if value is None:
        return None
    if type(value) is str:
        n = len(value)
        if n == 19 and value[10] == ' ' and value[4] == '-' and value[13] == ':':
            return value[:10] + 'T' + value[11:] + '+00:00'
        if n == 26 and value[10] == ' ' and value[19] == '.' and value[4] == '-':
            if value.endswith('.000000'):
                return value[:10] + 'T' + value[11:19] + '+00:00'
            return value[:10] + 'T' + value[11:] + '+00:00'
        return aware(datetime.fromisoformat(value)).isoformat()
    if type(value) is datetime:
        return value.isoformat() if value.tzinfo is UTC else aware(value).isoformat()
    return json_default(value)


def _iso_date(value):
    if value is None:
        return None
    if type(value) is str:
        return value if len(value) == 10 and value[4] == '-' and value[7] == '-' else date.fromisoformat(value).isoformat()
    return value.isoformat() if type(value) is date else json_value(value)


def shift_select_columns(db):
    """Mapped shift columns; cast SQLite dates/JSON to Text to avoid SQLAlchemy's regex DateTime parser."""
    return _SHIFT_SQLITE_COLUMNS if db.get_bind().dialect.name == 'sqlite' else _SHIFT_COLUMNS


def _sqlite_shift_link_rows(db, ids, *, execution_options=None):
    """Read clinics and assignments on SQLite with Text-cast dates/JSON to avoid regex DateTime parsing."""
    global _ASSIGNMENT_SQLITE_PLAN
    plan = _ASSIGNMENT_SQLITE_PLAN
    if plan is None:
        fields = _record_fields(inspect(m.Assignment), ())
        keys = tuple(field.key for field in fields)
        dt_pairs = tuple((i, field.key) for i, field in enumerate(fields)
                         if isinstance(field.columns[0].type, DateTime))
        date_pairs = tuple((i, field.key) for i, field in enumerate(fields)
                           if isinstance(field.columns[0].type, Date)
                           and not isinstance(field.columns[0].type, DateTime))
        json_pairs = tuple((i, field.key) for i, field in enumerate(fields)
                           if isinstance(field.columns[0].type, JSON))
        shift_index = keys.index('shift_id')
        assign_cols = tuple(
            cast(getattr(m.Assignment, field.key), Text).label(field.key)
            if isinstance(field.columns[0].type, (DateTime, Date, JSON))
            else getattr(m.Assignment, field.key)
            for field in fields
        )
        service_cols = tuple(m.ShiftService.shift_id if key == 'shift_id' else null() for key in keys)
        closure_cols = tuple(m.CapacitySlotAbsenceClosure.shift_id if key == 'shift_id' else null() for key in keys)
        plan = (keys, dt_pairs, date_pairs, json_pairs, shift_index, assign_cols, service_cols, closure_cols)
        _ASSIGNMENT_SQLITE_PLAN = plan
    keys, dt_pairs, date_pairs, json_pairs, shift_index, assign_cols, service_cols, closure_cols = plan
    assignments = select(*assign_cols, null(), null()).where(m.Assignment.shift_id.in_(ids))
    services = select(*service_cols, m.ShiftService.service_id, null()).where(m.ShiftService.shift_id.in_(ids))
    closures = select(*closure_cols, null(), m.CapacitySlotAbsenceClosure.id).where(
        active_closure_links(m.CapacitySlotAbsenceClosure.shift_id.in_(ids)))
    rows = db.execute(union_all(assignments, services, closures).execution_options(**(execution_options or {}))).all()
    jloads = json.loads
    for row in rows:
        shift_id, service_id, closure_id = row[shift_index], row[-2], row[-1]
        if service_id is not None or closure_id is not None:
            yield shift_id, service_id, None
            continue
        value = dict(zip(keys, row))
        for idx, key in dt_pairs:
            value[key] = _iso_datetime(row[idx])
        for idx, key in date_pairs:
            value[key] = _iso_date(row[idx])
        for idx, key in json_pairs:
            raw = row[idx]
            if raw is None:
                value[key] = None
            elif type(raw) is str:
                value[key] = [] if raw == '[]' else {} if raw == '{}' else jloads(raw)
        yield shift_id, None, value


def _shift_id_chunks(db, ids, *, variables_per_id=1, fixed_variables=0):
    """Keep SQLite expanded IN predicates below the connection's variable limit."""
    if not ids:
        return
    if db.get_bind().dialect.name != 'sqlite':
        size = 1000
    else:
        from sqlite3 import SQLITE_LIMIT_VARIABLE_NUMBER
        limit = db.connection().connection.driver_connection.getlimit(SQLITE_LIMIT_VARIABLE_NUMBER)
        size = max(1, (limit - fixed_variables) // variables_per_id)
    size = min(1000, size)  # `fixed_variables`: the other values of the statement, draft visibility included
    for start in range(0, len(ids), size):
        yield ids[start:start + size]


def _has_pending_shift_edits(db):
    return any(isinstance(obj, (m.Shift, m.Assignment, m.ShiftService)) for obj in (*db.new, *db.dirty, *db.deleted))


def workspace_shifts(db, workspace_id: str, *, window=None, shift_ids=None) -> list[dict]:
    """Every session with its clinics and people, acquired in bounded batches."""
    use_core = db.autoflush or not _has_pending_shift_edits(db)
    query = select(*shift_select_columns(db)) if use_core else select(m.Shift)
    query = query.where(m.Shift.workspace_id == workspace_id)
    if window is not None:
        lo, hi = window
        query = query.where(m.Shift.start < hi, m.Shift.end > lo)
    if shift_ids is not None:
        query = query.where(m.Shift.id.in_(shift_ids))
    query = query.order_by(m.Shift.start, m.Shift.id)
    rows = db.execute(query) if use_core else db.scalars(query)
    return shift_records(db, rows)


def full_shifts(db, workspace_id):
    shift = m.Shift
    # Mapped columns retain workspace visibility criteria without creating Shift instances.
    rows = db.execute(select(*shift_select_columns(db)).where(shift.workspace_id == workspace_id)
                      .order_by(shift.start, shift.id)).mappings()
    return shift_records(db, rows)


def shift_records(db, rows, *, include_participants=True) -> list[dict]:
    """Attach clinics and optionally people in batches to ORM sessions or selected session fields."""
    rows = list(rows)
    if not rows:
        return []
    ids = [row['id'] if isinstance(row, Mapping) else row.id for row in rows]
    workspaces = {row.get('workspace_id') if isinstance(row, Mapping) else row.workspace_id for row in rows}
    # Link visibility is evaluated again in SQL, within the scope of the selected rows.
    options = {'shift_workspace_id': next(iter(workspaces))} if len(workspaces) == 1 else None
    services, people, with_closures = {i: [] for i in ids}, {i: [] for i in ids}, set()
    use_sqlite_fast = include_participants and db.get_bind().dialect.name == 'sqlite'
    for chunk in _shift_id_chunks(db, ids, variables_per_id=3, fixed_variables=32):
        link_iter = (_sqlite_shift_link_rows(db, chunk, execution_options=options) if use_sqlite_fast
                     else shift_link_rows(db, chunk, include_participants=include_participants,
                                          execution_options=options))
        for shift_id, service_id, assignment in link_iter:
            if assignment is not None:
                people[shift_id].append(assignment)
            elif service_id is not None:
                services[shift_id].append(service_id)
            else:
                with_closures.add(shift_id)
    # The link read above names the sessions with closures, so a rota without any costs no other statement.
    closed = capacity_slot_closures(db, with_closures) if with_closures else {}
    by_person = itemgetter('person_id')
    for assignments in people.values():
        assignments.sort(key=by_person)
    jloads = json.loads
    result = []
    for row, sid in zip(rows, ids):
        if isinstance(row, (Row, RowMapping)):
            # Selected columns already own their decoded values; format dates and any Text-cast JSON.
            shift = dict(row._mapping if isinstance(row, Row) else row)
            for key in _SHIFT_DT_KEYS:
                if (value := shift.get(key)) is not None:
                    shift[key] = _iso_datetime(value)
            for key in _SHIFT_DATE_ONLY_KEYS:
                if (value := shift.get(key)) is not None:
                    shift[key] = _iso_date(value)
            for key in _SHIFT_JSON_KEYS:
                if type(raw := shift.get(key)) is str:
                    shift[key] = {} if raw == '{}' else [] if raw == '[]' else jloads(raw)
        elif isinstance(row, Mapping):
            shift = json_value(dict(row))
        else:
            shift = record(row)
        shift.update(service_ids=sorted(services[sid]), participants=people[sid])
        result.append(shift)
    if closed:
        for shift in result:
            if rows := closed.get(shift['id']):
                shift['capacity_slot_closures'] = rows
    return result


def day_shift_records(db, query):
    """The sessions `query` selects, as `shift_records` gives them but with only what a day total reads: no clinics, of the
    type its name, short code and colour, and of each person when they are there and the written reason. Times are
    instants. The number of statements does not depend on how many sessions or rotas there are."""
    S, A, C = m.Shift, m.Assignment, m.CapacitySlotAbsenceClosure
    sqlite = db.get_bind().dialect.name == 'sqlite'

    def instant(column):  # Text avoids SQLAlchemy's regex DateTime parser; `aware` reads either.
        return cast(column, Text) if sqlite else column

    parsed = cache(aware)  # So do a few thousand instants.

    @cache
    def document(raw):  # Thousands of sessions repeat a few snapshots: read each text once.
        return json.loads(raw)

    @cache
    def shown_type(raw):
        found = document(raw) or {}
        return {'name': found.get('name'), 'short_code': found.get('short_code'),
                'definition': {'colour': (found.get('definition') or {}).get('colour')}}

    rows = db.execute(query.with_only_columns(
        S.id, S.workspace_id, instant(S.start), instant(S.end), S.cancelled, S.assignment_type_id,
        cast(S.type_snapshot, Text), cast(S.series_snapshot, Text),
        select(C.id).where(active_closure_links(C.shift_id == S.id)).exists())).all()
    if not rows:
        return []
    workspaces = {row[1] for row in rows}
    options = {'shift_workspace_id': next(iter(workspaces))} if len(workspaces) == 1 else {}
    people = defaultdict(list)
    for ident, shift_id, person_id, start, end, segments, reason in db.execute(
            query.order_by(None).join(A, A.shift_id == S.id).with_only_columns(
                A.id, A.shift_id, A.person_id, instant(A.start), instant(A.end), cast(A.segments, Text), A.override_reason)
            .execution_options(**options)):
        people[shift_id].append({'id': ident, 'person_id': person_id, 'start': parsed(start), 'end': parsed(end),
                                 'segments': [] if segments == '[]' else document(segments), 'override_reason': reason})
    by_person = itemgetter('person_id')
    for assigned in people.values():
        assigned.sort(key=by_person)
    with_closures = [row[0] for row in rows if row[-1]]  # A rota without any costs no other statement.
    closed = capacity_slot_closures(db, with_closures) if with_closures else {}
    return [{'id': ident, 'workspace_id': workspace_id, 'start': parsed(start), 'end': parsed(end), 'cancelled': cancelled,
             'assignment_type_id': type_id, 'type_snapshot': shown_type(typ),
             'series_snapshot': None if series is None else document(series), 'participants': people[ident],
             **({'capacity_slot_closures': closed[ident]} if ident in closed else {})}
            for ident, workspace_id, start, end, cancelled, type_id, typ, series, _ in rows]


# Beside the sessions of an edit's stored pre-state, for Undo only: {closure id: its written reason}.
CLOSURE_REASONS_KEY = '_closure_reasons'


def closure_record(row):
    """A closure as every session record, snapshot and publication holds it: without the written reason, which can describe
    someone's absence. Only the planners' own closures route answers with that."""
    return record(row, exclude=('reason',))


def closure_reasons(db, shifts):
    """{closure id: its written reason} for the closures on these session records, to copy or restore them. Never part of
    an answer. A rota without closures costs no statement."""
    closure = m.CapacitySlotAbsenceClosure
    ids = [row['id'] for shift in shifts for row in shift.get('capacity_slot_closures') or ()]
    return {ident: reason for chunk in _shift_id_chunks(db, ids, fixed_variables=32)
            for ident, reason in db.execute(select(closure.id, closure.reason).where(closure.id.in_(chunk)))}


def capacity_slot_closures(db, ids):
    """{session id: its closures in force}, in a fixed order. Read only for sessions known to have some."""
    closure, found = m.CapacitySlotAbsenceClosure, defaultdict(list)
    for chunk in _shift_id_chunks(db, sorted(ids), fixed_variables=32):
        for row in db.scalars(select(closure).join(m.Shift, m.Shift.id == closure.shift_id).where(
                closure.shift_id.in_(chunk), closure.status == 'active',
                closure.effective_start < m.Shift.end, closure.effective_end > m.Shift.start)
                .order_by(closure.effective_start, closure.id)):
            found[row.shift_id].append(closure_record(row))
    return dict(found)


def saved_shift_records(shifts, links) -> list[dict]:
    """The records `shift_records` would read back for sessions `planning.flush_shift_batch` just saved."""
    services, people, closures = defaultdict(list), defaultdict(list), defaultdict(list)
    for link in links:
        if isinstance(link, m.ShiftService):
            services[link.shift_id].append(link.service_id)
        elif isinstance(link, m.CapacitySlotAbsenceClosure):
            closures[link.shift_id].append(closure_record(link))
        else:
            people[link.shift_id].append(record(link))
    return [{**record(row), 'service_ids': sorted(services[row.id]),
             'participants': sorted(people[row.id], key=itemgetter('person_id')),
             **({'capacity_slot_closures': sorted(closures[row.id], key=itemgetter('effective_start', 'id'))}
                if row.id in closures else {})} for row in shifts]


def project_draft_type_labels(db, workspace, rows, *, live_types=None):
    """Show the current label on an unissued session without changing its captured type."""
    from .services.schedule import LIVE

    if not rows or workspace.status not in LIVE:
        return rows
    type_ids = {row['assignment_type_id'] for row in rows}
    if live_types is None and not _in_write_transaction(db):
        memo = db.info.get('read_projection_inputs')
        if memo:
            dept = db.get(m.Department, workspace.department_id)
            org = db.get(m.Organisation, dept.organisation_id) if dept is not None else None
            if org is not None:
                live_types = memo.get(('snapshot_live_types', org.id, org.input_revision))
    labels = {}
    if live_types:
        for tid in type_ids:
            if (found := live_types.get(tid)) is not None:
                labels[tid] = {field: found[field] for field in TYPE_LABEL_FIELDS if field in found}
    if missing := type_ids - labels.keys():
        typ = m.AssignmentType
        columns = (getattr(typ, field) for field in TYPE_LABEL_FIELDS)
        with db.no_autoflush:
            labels.update({row['id']: {field: row[field] for field in TYPE_LABEL_FIELDS} for row in db.execute(
                select(typ.id, *columns).where(typ.id.in_(missing))).mappings()})
    if not labels:
        return rows
    projected = []
    for row in rows:
        label = labels.get(row['assignment_type_id'])
        if label is not None:
            snap = row['type_snapshot']
            if any(snap.get(field) != value for field, value in label.items()):
                projected.append({**row, 'type_snapshot': {**snap, **label}})
                continue
        projected.append(row)
    return projected


def shift_record(db, row) -> dict:
    result = record(row)
    links = db.execute(union_all(
        select(m.ShiftService.service_id, null()).where(m.ShiftService.shift_id == row.id),
        select(null(), m.CapacitySlotAbsenceClosure.id).where(active_closure_links(
            m.CapacitySlotAbsenceClosure.shift_id == row.id)))).all()
    result["service_ids"] = sorted(service_id for service_id, _ in links if service_id is not None)
    result["participants"] = [record(p) for p in db.scalars(select(m.Assignment).where(m.Assignment.shift_id == row.id).order_by(m.Assignment.person_id))]
    if any(closure_id is not None for _, closure_id in links) and (rows := capacity_slot_closures(db, [row.id])):
        result['capacity_slot_closures'] = rows[row.id]
    return result


def _follows_usual_assignees(rows):
    return any(has_capacity_evidence(row) or (row.get('series_snapshot') or {}).get('definition', {}).get(key) for row in rows
               for key in ('usual_assignees_fixed', 'close_when_all_usual_unavailable'))


def frozen_series_states(rows, publication):
    if not _follows_usual_assignees(rows):
        return rows
    frozen = _issued_series_states(publication, {row['id'] for row in rows})
    return [{**row, **issued_state(frozen[row['id']]), 'series_state_frozen': True}
            if row['id'] in frozen else row for row in rows]


# Kept on each publication's ORM state: (session ids read, or None for all; their states, or None to open the snapshot).
# An issued snapshot never changes, so the facts stay true for as long as the loaded publication lives.
_SERIES_STATES = 'issued_series_states'


def _series_states_unread(publication, ids):
    """Whether these sessions' issued states still have to come from a snapshot the publication has not loaded."""
    state = inspect(publication, raiseerr=False)
    if state is None or state.session is None or 'snapshot' not in state.unloaded:
        return False
    if (read := state.info.get(_SERIES_STATES)) is None:
        return True
    return read[0] is not None and not ids <= read[0]


def _issued_series_states(publication, ids):
    """{session id: issued closure facts}, without opening a deferred snapshot."""
    if _series_states_unread(publication, ids):
        db = object_session(publication)
        # Readers ask for one publication at a time. Answer for every light one they hold, in the same query.
        # Their sessions are not known here, so all issued states are kept: a later page needs no other read.
        held = [row for row in db.identity_map.values() if isinstance(row, m.Publication) and row is not publication
                and inspect(row).dict.get('current') and _series_states_unread(row, ids)]
        _read_series_states(db, [publication, *held])
    state = inspect(publication, raiseerr=False)
    if state is not None and 'snapshot' in state.unloaded:
        _, states = state.info.get(_SERIES_STATES, (None, None))
        if states is not None:
            return states
    return {row['id']: row for row in publication.snapshot.get('shifts') or [] if row.get('series_state_frozen')}


def holds_escaped_nul(db, document):
    """Whether a stored JSON document holds an escaped NUL, which PostgreSQL's JSON operators refuse to look past."""
    return func.strpos(cast(document, Text), '\\u0000') > 0 if db.get_bind().dialect.name == 'postgresql' else false()


def _read_series_states(db, publications, ids=None):
    """Read the issued closure facts of already authorised publications in one query, `ids` only when given."""
    P = m.Publication
    fields = ('id', 'series_state_frozen', *SERIES_STATE_FIELDS, CAPACITY_STATE_FIELD)
    if db.get_bind().dialect.name == 'postgresql':
        # PostgreSQL cannot look inside JSON holding an escaped NUL. One frozen entry without an id stands for such
        # a snapshot, which Python then opens itself. CASE keeps the failing operator from running, and leaves
        # anything but a list (missing, null, an object) without rows, where json_array_elements would raise.
        listed = P.snapshot['shifts']
        shifts = case((holds_escaped_nul(db, P.snapshot), literal([{'series_state_frozen': True}], JSON)),
                      (func.json_typeof(listed) == 'array', listed))
        issued = func.json_array_elements(shifts).table_valued(
            column('value', JSON), with_ordinality='ordinality', joins_implicitly=True).alias('issued_shift')
        value, position = issued.c.value, issued.c.ordinality
        ident = value['id'].as_string()
        raw_frozen = value['series_state_frozen']
        frozen_type = func.json_typeof(raw_frozen)
        # Cast-free sound superset: drop missing, null, and false in SQL, then apply exact Python bool() below.
        frozen = and_(raw_frozen.is_not(None), frozen_type != 'null',
                      or_(frozen_type != 'boolean', raw_frozen.as_string() != 'false'))
        facts = func.json_build_array(*(value[key] for key in fields), type_=JSON)
    else:
        issued = func.json_each(P.snapshot, '$.shifts').table_valued(
            column('value', JSON), 'key', joins_implicitly=True).alias('issued_shift')
        value, position = issued.c.value, issued.c.key
        ident = func.json_extract(value, '$.id')
        frozen_type = func.json_type(value, '$.series_state_frozen')
        frozen = and_(frozen_type.is_not(None), frozen_type.notin_(('null', 'false')))
        facts = func.json_extract(value, *('$.' + key for key in fields), type_=JSON)
    # The department is matched again beside the id; row security applies as in every read of this session.
    query = select(P.id, facts).select_from(P).join(issued, true()).where(
        tuple_(P.id, P.department_id).in_([(row.id, row.department_id) for row in publications]), frozen)
    if ids is not None:
        query = query.where(or_(ident.is_(None), _id_in(db, ident, ids)))
    found = {row.id: {} for row in publications}
    with db.no_autoflush:
        # Issued order: the last entry of a repeated id wins, as in the snapshot.
        for publication_id, (shift_id, is_frozen, *states) in db.execute(query.order_by(P.id, position)):
            if not is_frozen:
                continue
            if shift_id is None:
                found[publication_id] = None
            elif found[publication_id] is not None:
                found[publication_id][shift_id] = issued_state(dict(zip(fields[2:], states, strict=True)))
    for row in publications:
        inspect(row).info[_SERIES_STATES] = None if ids is None else frozenset(ids), found[row.id]


def project_series_shifts(db, workspace, rows, *, external_out=None, shared_inputs=None, window=None):
    if not rows:
        return rows
    from packages.domain.overlap import _conflict, evaluate_overlaps, per_session_overlaps
    # Recurrence closure and reservations need absence/rotation facts, never rules, wishes or fairness.
    data = overlap_projection_inputs(db, workspace, rows, window=window)
    focus = set(data['focus_ids'])
    found = evaluate_overlaps(data, include_fixed=True)
    if found:
        people = {row['person_id'] for row in found}
        services = {sid for row in found for key in ('clinic_ids', 'other_clinic_ids') for sid in row[key]}
        known_people = data.get('people') or {}
        if missing_people := people - known_people.keys():
            known_people = {**known_people, **{pid: {'id': pid, 'display_name': name} for pid, name in db.execute(
                select(m.Person.id, m.Person.display_name).where(m.Person.id.in_(missing_people)))}}
        data['people'] = known_people
        known_services = data.get('services') or {}
        if missing_services := services - known_services.keys():
            known_services = {**known_services, **{sid: {'id': sid, 'name': name} for sid, name in db.execute(
                select(m.Service.id, m.Service.name).where(m.Service.id.in_(missing_services)))}}
        data['services'] = known_services
        shifts = {row['id']: row for row in data['shifts']}
        found = [_conflict(data, row['person_id'], shifts[row['shift_id']], shifts.get(row['other_shift_id']),
            aware(row['start']), aware(row['end']), row['code'], row['availability_id']) for row in found]
    conflicts = per_session_overlaps(data, found)
    if external_out is not None and focus and not data.get('quota_context', {}).get('limit_exceeded'):
        lo, hi = local_midnight(workspace.starts_on, data['organisation']['timezone']), local_midnight(
            workspace.ends_on, data['organisation']['timezone'])
        external_out.append([row for row in data['shifts'] if row['workspace_id'] != workspace.id
                             and aware(row['start']) < hi and aware(row['end']) > lo])
    return [{**row, 'double_booking_conflicts': conflicts[row['id']]} if conflicts.get(row['id']) else row
            for row in data['shifts'] if row['id'] in focus]


def _reusable_overlap_snapshot(db, workspace, rows, window):
    """Reuse this transaction's canonical draft snapshot when it already holds the exact overlap context."""
    if window is not None or workspace.status != 'draft' or _in_write_transaction(db):
        return None
    canonical = (db.info.get('read_snapshots') or {}).get(workspace.id)
    meta = (db.info.get('read_projection_inputs') or {}).get(('read_snapshot_meta', workspace.id))
    if (canonical is None or meta is None or canonical.get('context_draft')
            or canonical.get('quota_context', {}).get('limit_exceeded')):
        return None
    snap_lo, snap_hi, content_rev, include_external = meta
    if not include_external or content_rev != workspace.content_revision:
        return None
    focus_ids = [row['id'] for row in rows]
    if set(canonical.get('focus_ids') or ()) != set(focus_ids):
        return None
    if rows:
        zone = canonical['organisation']['timezone']
        need_lo = min(local_midnight(workspace.starts_on, zone), min(aware(row['start']) for row in rows))
        need_hi = max(local_midnight(workspace.ends_on, zone), max(aware(row['end']) for row in rows))
        if need_lo < snap_lo or need_hi > snap_hi:
            return None
    # Canonical shifts already passed through with_series_state() with the same own+external context.
    return {
        'organisation': canonical['organisation'],
        'shifts': canonical['shifts'],
        'focus_ids': focus_ids,
        'availability': canonical['availability'],
        'rotations': canonical['rotations'],
        'people': canonical.get('people') or {},
        'services': canonical.get('services') or {},
    }


def overlap_projection_inputs(db, workspace, rows, *, window=None):
    if reused := _reusable_overlap_snapshot(db, workspace, rows, window):
        return reused
    from types import SimpleNamespace
    from .services import availability_patterns
    from .services.schedule import in_force_shifts
    org = db.get(m.Organisation, db.get(m.Department, workspace.department_id).organisation_id)
    departments = snapshot_department_ids(db, org.id)
    if workspace.status == 'published':
        publication = db.execute(select(m.Publication.effective_until, m.Publication.snapshot['shifts']).where(
            m.Publication.workspace_id == workspace.id)).first()
        if publication is not None:
            rows = in_force_shifts(SimpleNamespace(effective_until=publication.effective_until), rows, org.timezone)
            rows = frozen_series_states(rows, SimpleNamespace(snapshot={'shifts': publication[1] or []}))
    data = {'organisation': {'timezone': org.timezone, 'input_revision': org.input_revision,
                             'availability_revision': org.availability_revision},
            'shifts': rows, 'focus_ids': [row['id'] for row in rows]}
    if not rows:
        return data
    # Wishes reuse this official-work context even on rota days without an own session.
    lo = min(window[0] if window else local_midnight(workspace.starts_on, org.timezone), min(aware(row['start']) for row in rows))
    hi = max(window[1] if window else local_midnight(workspace.ends_on, org.timezone), max(aware(row['end']) for row in rows))
    publications, query = external_schedule(db, workspace, departments, lo, hi, org.timezone)
    external = shift_records(db, db.scalars(query)) if publications else []
    by_workspace = {}
    for row in external:
        by_workspace.setdefault(row['workspace_id'], []).append(row)
    frozen_ids = {wid for wid, shifts in by_workspace.items() if any(
        (row.get('series_snapshot') or {}).get('definition', {}).get(key)
        for row in shifts for key in ('usual_assignees_fixed', 'close_when_all_usual_unavailable'))}
    evidence = dict(db.execute(select(m.Publication.workspace_id, m.Publication.snapshot['shifts']).where(
        m.Publication.id.in_([pub.id for pub in publications if pub.workspace_id in frozen_ids]))).all()) if frozen_ids else {}
    frozen = {row['id']: row for wid in frozen_ids for row in frozen_series_states(
        by_workspace[wid], SimpleNamespace(snapshot={'shifts': evidence.get(wid) or []}))}
    data['shifts'] = rows + [frozen.get(row['id'], row) for row in external]
    people = {p['person_id'] for row in data['shifts'] for p in row['participants']}
    people |= {pid for row in data['shifts'] for pid in
               (row.get('series_snapshot') or {}).get('definition', {}).get('default_person_ids', [])}
    lo = min(lo, min(aware(row['start']) for row in data['shifts']))
    hi = max(hi, max(aware(row['end']) for row in data['shifts']))
    if people:
        people_list = list(people)
        batched = rows_many(db, {
            'availability': (m.Availability, m.Availability.person_id.in_(people_list)
                             & (m.Availability.start < hi) & (m.Availability.end > lo)
                             & m.Availability.retracted.is_(False) & (m.Availability.status != 'retired')
                             & (m.Availability.effective_until.is_(None) | (m.Availability.effective_until > lo))
                             & ((m.Availability.counts_as_unavailable.is_(True))
                                | m.Availability.unresolved.is_(True)
                                | (m.Availability.status == 'unresolved'))),
            'patterns': availability_patterns.snapshot_source(departments, people_list),
            'rotations': (m.Rotation, m.Rotation.department_id.in_(departments) & m.Rotation.person_id.in_(people_list)),
        })
        data['availability'] = [record(row, exclude=TYPED_LEAVE_TEXT) for row in batched['availability']]
        data['availability'] += availability_patterns.expand(db, departments, people_list, lo, hi, org.timezone,
                                                             acquired=batched['patterns'])
        data['rotations'] = [record(row) for row in batched['rotations']]
    else:
        data['availability'] = []
        data['rotations'] = []
    if workspace.base_publication_id and workspace.status not in {'published', 'superseded'}:
        from .services.published_changes import staged_availability
        data['availability'] += staged_availability(db, workspace)
    return with_series_state(data)


def inactive_series_shift_ids(db, selected_ids):
    """Draft absence never closes a place; publications retain their issued closure status."""
    from packages.domain.recurrence import inactive
    S = m.Shift
    selected = (S.id.in_(selected_ids),
        S.series_snapshot['definition']['close_when_all_usual_unavailable'].as_boolean().is_(True))
    # D38 leaves every draft occurrence open through absence. Only publications can retain an issued closure.
    if not db.scalar(select(S.id).join(m.Workspace, m.Workspace.id == S.workspace_id).where(
            *selected, m.Workspace.status == 'published').limit(1)):
        return set(db.scalars(select(S.id).where(*selected, S.cancelled.is_(True))))
    rows = db.scalars(select(S).where(S.id.in_(selected_ids),
        S.series_snapshot['definition']['close_when_all_usual_unavailable'].as_boolean().is_(True)))
    by_workspace = {}
    for row in shift_records(db, rows):
        by_workspace.setdefault(row['workspace_id'], []).append(row)
    workspaces = {w.id: w for w in db.scalars(select(m.Workspace).where(m.Workspace.id.in_(by_workspace)))} if by_workspace else {}
    if not workspaces:
        return set()
    from types import SimpleNamespace
    from .services.availability_patterns import expand
    from .services.schedule import in_force_shifts
    D = m.Department
    departments = dict(db.execute(select(D.id, D.organisation_id).where(D.organisation_id.in_(
        select(D.organisation_id).where(D.id.in_({w.department_id for w in workspaces.values()}))))).all())
    organisations = {org.id: org for org in db.scalars(select(m.Organisation).where(
        m.Organisation.id.in_({departments[w.department_id] for w in workspaces.values()})))}
    publications = {wid: (until, shifts) for wid, until, shifts in db.execute(select(
        m.Publication.workspace_id, m.Publication.effective_until, m.Publication.snapshot['shifts']).where(
            m.Publication.workspace_id.in_([w.id for w in workspaces.values() if w.status == 'published'])))}
    grouped = {}
    for wid, shifts in by_workspace.items():
        org = organisations[departments[workspaces[wid].department_id]]
        if wid in publications:
            until, frozen = publications[wid]
            shifts = frozen_series_states(in_force_shifts(SimpleNamespace(effective_until=until), shifts, org.timezone),
                SimpleNamespace(snapshot={'shifts': frozen or []}))
        grouped.setdefault(org.id, []).extend(shifts)
    inactive_ids = set()
    for oid, shifts in grouped.items():
        if not shifts:
            continue
        org = organisations[oid]
        dept_ids = [did for did, key in departments.items() if key == oid]
        people = {pid for row in shifts for pid in
            (row.get('series_snapshot') or {}).get('definition', {}).get('default_person_ids', [])}
        lo, hi = min(aware(row['start']) for row in shifts), max(aware(row['end']) for row in shifts)
        absence = [record(row, exclude=TYPED_LEAVE_TEXT) for row in db.scalars(select(m.Availability).where(
            m.Availability.person_id.in_(people), m.Availability.start < hi, m.Availability.end > lo,
            m.Availability.retracted.is_(False), m.Availability.status != 'retired',
            (m.Availability.effective_until.is_(None) | (m.Availability.effective_until > lo)),
            (m.Availability.counts_as_unavailable.is_(True)
             | m.Availability.unresolved.is_(True)
             | (m.Availability.status == 'unresolved'))))]
        absence += expand(db, dept_ids, list(people), lo, hi, org.timezone)
        rotations = [record(row) for row in db.scalars(select(m.Rotation).where(
            m.Rotation.department_id.in_(dept_ids), m.Rotation.person_id.in_(people)))]
        data = with_series_state({'organisation': {'timezone': org.timezone}, 'shifts': shifts,
                                  'availability': absence, 'rotations': rotations})
        inactive_ids.update(row['id'] for row in data['shifts'] if inactive(row))
    return inactive_ids


def workspace_snapshot_record(workspace) -> dict:
    # Undo, Redo and the edit-authority guard compare the draft's configuration entries; the public record omits them.
    return {**record(workspace, exclude=("validation", "submitted_fingerprint")),
            "input_entries": json_value(workspace.input_entries),
            "series_selection": json_value(workspace.series_selection)}


def workspace_content(db, workspace, *, shifts=None) -> dict:
    # Batch commands disable autoflush. The ORM read must see pending session changes.
    read_shifts = full_shifts if db.autoflush else workspace_shifts
    shifts = read_shifts(db, workspace.id) if shifts is None else shifts
    # Undo of a deleted session brings its closures back, reasons included; the session records never hold those.
    reasons = closure_reasons(db, shifts)
    return {"workspace": workspace_snapshot_record(workspace), "shifts": shifts,
            **({CLOSURE_REASONS_KEY: reasons} if reasons else {})}


def draft_edit_manifest_options(db, workspace):
    """A staged session save uses the precondition fingerprint and compact check receipt only."""
    preparation = db.info.get('_planning_preparation')
    if (preparation and preparation.get('kind') == 'shift.update' and not db.info.get('_planner_preview')
            and workspace.status == 'draft' and not workspace.base_publication_id):
        return {'include_manifest_sources': False}
    return {}


def precondition_snapshot(db, workspace, *, for_series_expansion=False):
    """Acquire current preview inputs once per unchanged rota in this transaction."""
    held = db.info.get('_precondition_snapshot') or {}
    context = context_draft_hint(db, workspace)
    if (held.get('workspace_id'), held.get('content_revision'), held.get('context_draft')) == (
            workspace.id, workspace.content_revision, context):
        return held['data']
    department = db.get(m.Department, workspace.department_id)
    organisation = db.get(m.Organisation, department.organisation_id)
    state = db.info.get('_planning_preparation') if for_series_expansion else None
    if state is not None and state['kind'] != 'series.expand':
        state = None
    stamp = preparation_stamp(db, workspace) if state is not None else None
    if state is not None and state['replay'] and (kept := state['expansion']) and (
            currency_match(kept['stamp'], stamp) and prepared_event_currency_matches(db, kept['events'])):
        # Nothing moved since the preparation read this rota: the save expands from the same snapshot.
        held = db.info['_precondition_snapshot'] = {**kept['held'], 'data': _detached(kept['held']['data']),
            'edit_sources': {'shared_inputs': kept['held']['inputs'], 'prepared': kept['prepared']},
            'context': (workspace, department, organisation)}
        return held['data']
    inputs = snapshot_inputs(db, organisation)
    content = workspace_content(db, workspace)
    edit_sources = {'shared_inputs': inputs} if for_series_expansion else None
    snapshot_options = {'complete_own_shifts': True} if for_series_expansion else draft_edit_manifest_options(db, workspace)
    events = []
    if state is not None:
        snapshot_options['_event_currency'] = events
    data = domain_snapshot(db, workspace, shared_inputs=inputs, own_shifts=content['shifts'],
                           edit_sources=edit_sources, **snapshot_options)
    held = {'workspace_id': workspace.id, 'content_revision': workspace.content_revision,
            'inputs': inputs, 'data': data, 'content': content, 'context_draft': context}
    # An older draft's first baseline moves no revision, so nothing could prove its snapshot current.
    if state is not None and not state['replay'] and edit_sources['draft_inputs'][0] is not None:
        edit_sources['prepared'] = PreparedEdit(None, [], [])
        state['expansion'].update(stamp=stamp, events=events, held={**held, 'data': _detached(data)},
                                  prepared=edit_sources['prepared'])
    db.info['_precondition_snapshot'] = {**held, 'edit_sources': edit_sources,
                                         'context': (workspace, department, organisation)}
    return data


def _detached(data):
    """The same snapshot for a caller that keeps lookups of its own on it (materialise_occurrence)."""
    return DomainSnapshot(data, read_quality=getattr(data, 'read_quality', None))


def take_precondition(db, workspace):
    held = db.info.pop('_precondition_snapshot', None) or {}
    return held if (held.get('workspace_id'), held.get('content_revision'), held.get('context_draft')) == (
        workspace.id, workspace.content_revision, context_draft_hint(db, workspace)) else {}


def fingerprint(db, workspace, *, content_revision=None) -> str:
    data = domain_snapshot(db, workspace, shared_inputs=_fingerprint_shared_inputs(db, workspace))
    if content_revision is None:
        return data['fingerprint']
    from packages.domain.input_manifest import manifest
    return manifest(data, content_revision=content_revision)['token']


def remember_baseline_hint(db, workspace, baseline_id, payload_hash):
    hint = [baseline_id, payload_hash]
    db.info.setdefault('_baseline_hints', {})[workspace.id, workspace.revision] = hint
    return hint


def _baseline_hint(db, workspace):
    if not hasattr(db, 'scalar'):
        return [None, None]
    memo = db.info.setdefault('_baseline_hints', {})
    baseline_revision = workspace.revision
    key = (workspace.id, baseline_revision)
    if key in memo:
        return memo[key]
    from .workspace_baselines import baseline_rows, latest
    # The baseline this transaction already verified for this revision answers the hint; a capture drops it.
    row = baseline_rows(db).get(key)
    if row is None or object_session(row) is not db:
        row = latest(db, workspace.id, include_payload=False)
    return remember_baseline_hint(db, workspace, row.id if row else None, row.payload_hash if row else None)


def _seed_baseline_hints(db, workspaces):
    from .workspace_baselines import latest_many

    memo = db.info.setdefault('_baseline_hints', {})
    missing = [w for w in workspaces if (w.id, w.revision) not in memo]
    if not missing:
        return
    baselines = latest_many(db, [workspace.id for workspace in missing])
    for workspace in missing:
        row = baselines.get(workspace.id)
        remember_baseline_hint(db, workspace, row.id if row else None, row.payload_hash if row else None)


def _verified_baseline(db, workspace):
    """Load and integrity-check one draft baseline once in this request/session."""
    from .workspace_baselines import baseline_rows, latest_for_verified, verify_in_transaction

    rows = baseline_rows(db)
    # Session edits only update their own sessions and workspace metadata. Their snapshots
    # in this transaction share one baseline even after the workspace revision advances.
    preparation = db.info.get('_planning_preparation') or {}
    row_key = (workspace.id, None if preparation.get('kind') == 'shift.update' else workspace.revision)
    baseline = rows.get(row_key)
    if (row_key not in rows
            or (baseline is not None
                and (object_session(baseline) is not db
                     or 'canonical_payload' in inspect(baseline).unloaded))):
        dept = db.get(m.Department, workspace.department_id)
        org_id = dept.organisation_id if dept is not None else None
        baseline = rows[row_key] = latest_for_verified(db, workspace.id, org_id)
    payload = verify_in_transaction(db, baseline)
    remember_verified_baseline(db, workspace, baseline, payload)
    return baseline, payload


def remember_verified_baseline(db, workspace, baseline, payload):
    """Answer this transaction's later baseline questions from the one already verified for this rota revision."""
    from .workspace_baselines import CAPTURED_GENERATION_STATES, frozen_department_settings

    remember_baseline_hint(db, workspace, baseline.id if baseline else None, baseline.payload_hash if baseline else None)
    if baseline is not None and payload is not None and workspace.status in CAPTURED_GENERATION_STATES:
        memo = db.info.setdefault('read_projection_inputs', {})
        gen_key = ('generation_defaults', baseline.id, baseline.payload_hash)
        if gen_key not in memo:
            frozen = frozen_department_settings(payload, workspace.department_id, baseline.included_sources or ())
            memo[gen_key] = ({'generation_defaults': frozen['generation_defaults']}
                             if 'generation_defaults' in frozen else {})


def _baseline_inputs_view(payload):
    """Copy only top-level branch containers before applying a draft overlay.

    Nested records stay shared and read-only until ``json_value`` creates the
    snapshot graph; copying those 14 MB records here would erase the gain.
    """
    # shortcut: nested records are shared read-only until json_value; upgrade to a frozen structure if a pre-json_value writer appears.
    return {key: (dict(value) if isinstance(value, dict) else list(value) if isinstance(value, list) else value)
            for key, value in payload.items()}


DRAFT_POLICY_BASIS = 'live_mandatory_on_todays_lists_with_resolved_zero_limits_and_catalogue_safety'
REVIEW_POLICY_BASIS = 'current_mandatory_on_todays_lists_with_captured_and_live_catalogue_safety'


def draft_policy_hint(workspace, *, current_mandatory=False):
    """Identify the policy basis shared by snapshots and their currency hints."""
    status = getattr(workspace, 'status', None)
    if status in {'submitted', 'approved'} or status == 'draft' and current_mandatory:
        return {'draft_policy_basis': REVIEW_POLICY_BASIS}
    return {'draft_policy_basis': DRAFT_POLICY_BASIS} if status == 'draft' else {}


UNPUBLISHED_ROTA_STATES = ('draft', 'submitted', 'approved')


def _shared_context_draft_clauses():
    from .services.workspace_access import shared_clause

    W = m.Workspace
    return (W.status.in_(UNPUBLISHED_ROTA_STATES), shared_clause(),
            ~W.id.in_(select(m.PublicationChangeList.workspace_id).where(m.PublicationChangeList.workspace_id.is_not(None))))


def context_draft_clauses():
    return (*_shared_context_draft_clauses(), m.Workspace.archived_at.is_(None))


def _context_sources(linked):
    """Follow only shared, strictly earlier links. A publication or archive ends the draft chain.

    Every hop costs at least one local date. Allow the longest quota period and
    a final overnight duty. Never certify a truncated chain as complete.
    """
    from packages.contracts.schemas import BLOCK_QUOTA_MAX_DAYS
    from .services.workspace_access import shared_clause

    W = m.Workspace
    columns = (W.id, W.department_id, W.starts_on, W.ends_on, W.content_revision, W.context_draft_id, W.status, W.archived_at)
    eligible = or_(and_(*_shared_context_draft_clauses()), and_(W.status.in_(('published', 'superseded')), shared_clause()))
    # UNION visits a shared predecessor once per batch, even when every
    # draft in the chain is itself being checked.
    oldest = min(w.starts_on for w in linked) - timedelta(days=BLOCK_QUOTA_MAX_DAYS + MAX_DUTY_DURATION.days + 1)
    chain = select(*columns, literal(False).label('ancestor')).where(
        tuple_(W.id, W.department_id).in_({(w.context_draft_id, w.department_id) for w in linked}),
        eligible).cte('draft_history', recursive=True)
    c = chain.c
    chain = chain.union(select(*columns, literal(True)).join_from(chain, W, W.id == c.context_draft_id)
        .where(c.status.in_(UNPUBLISHED_ROTA_STATES), c.archived_at.is_(None), W.department_id == c.department_id,
               W.ends_on <= c.starts_on, eligible, c.starts_on >= oldest))
    S, D, Org, c = m.Shift, m.Department, m.Organisation, chain.c
    ancestor = and_(c.ancestor, c.status.in_(UNPUBLISHED_ROTA_STATES), c.archived_at.is_(None))
    latest = (select(S.workspace_id, func.max(S.end).label('last_end'))
              .where(S.workspace_id.in_(select(c.id).where(ancestor))).group_by(S.workspace_id).subquery())
    competing = select(m.Publication.id).where(_competing_publication(c)).exists()
    zone = case((and_(ancestor, competing), Org.timezone)).label('issued_zone')
    return (select(chain, latest.c.last_end, zone).join_from(chain, D, D.id == c.department_id)
            .join(Org, Org.id == D.organisation_id).outerjoin(latest, latest.c.workspace_id == c.id))


def _competing_publication(period):
    P = m.Publication
    return and_(P.department_id == period.department_id, P.current.is_(True), P.starts_on < period.ends_on,
                func.coalesce(P.effective_until, P.ends_on) > period.starts_on)


def _starts_in_period(start, end):
    return and_(m.Shift.start >= start, m.Shift.start < end)


def _issued_ends(db, sources):
    """An issued night may be shortened before the quota. Only starts in the
    matching draft period can supply a replacement, even on a longer publication.
    """
    from sqlalchemy import values
    from .services.common import chunked_ids, sql_in_read_chunk_size

    P, S = m.Publication, m.Shift
    periods = [(r.id, r.department_id, r.starts_on, r.ends_on,
                local_midnight(r.starts_on, r.issued_zone), local_midnight(r.ends_on, r.issued_zone))
               for r in sources if r.issued_zone is not None]
    ends = {}
    for batch in chunked_ids(periods, sql_in_read_chunk_size(db)):
        bounds = values(column('id', Text), column('department_id', Text), column('starts_on', Date),
                        column('ends_on', Date), column('lo', S.start.type), column('hi', S.start.type)).data(batch).cte()
        c = bounds.c
        query = (select(c.id, func.max(S.end)).join_from(bounds, P, _competing_publication(c))
                 .join(S, and_(S.workspace_id == P.workspace_id, _starts_in_period(c.lo, c.hi))).group_by(c.id))
        ends.update(db.execute(query).all())
    return ends


def context_draft_hints(db, workspaces, *, missing=None):
    """Batched reads for drafts and any competing publications. Unscoped stamps guard
    preparations and projections. Checks use only the sources in their quota windows.
    """
    linked = [w for w in workspaces if getattr(w, 'context_draft_id', None) and w.status in UNPUBLISHED_ROTA_STATES]
    if not linked:
        return {}
    rows = list(db.execute(_context_sources(linked)))
    # The same draft may be both a direct link and an ancestor in this batch.
    issued = _issued_ends(db, rows)
    sources = {row.id: row for row in rows}
    hints = {}
    for w in linked:
        source_id, before = w.context_draft_id, w.starts_on
        drafts = []
        while source_id:
            source = sources.get(source_id)
            if source is None or source.department_id != w.department_id or source.ends_on > before:
                break
            if source.archived_at is not None or source.status not in UNPUBLISHED_ROTA_STATES:
                # A known inactive plan is different from a missing or private
                # source. Only work counted by the official publication read remains.
                source_id = None
                break
            draft = {'id': source.id, 'content_revision': source.content_revision,
                     'starts_on': source.starts_on.isoformat(), 'ends_on': source.ends_on.isoformat()}
            if drafts and source.last_end:
                draft['last_end'] = aware(source.last_end).isoformat()
            if drafts and source.id in issued:
                draft['issued_end'] = aware(issued[source.id]).isoformat()
            drafts.append(draft)
            source_id, before = source.context_draft_id, source.starts_on
        if source_id and not drafts and missing is not None:
            missing.add(w.id)
        if drafts:
            context = {**drafts[0], 'coverage_version': 2}
            if drafts[1:]:
                context['history'] = drafts[1:]
            if source_id:
                context['unresolved_before'] = before.isoformat()
            hints[w.id] = {'context_draft': context}
    return hints


def _quota_context_hint(hint, since):
    """Scope the same revision evidence for snapshot acquisition and stored-check reuse."""
    if not hint:
        return {}
    context = dict(hint['context_draft'])
    history = context.pop('history', ())
    unresolved = context.pop('unresolved_before', None)
    context.pop('quota_since', None)
    if since is not None:
        context['quota_since'] = since
        start = aware(since)
        needed = [{k: v for k, v in row.items() if k not in ('last_end', 'issued_end')} for row in history
                  if row['ends_on'] > since[:10] or (row.get('last_end') and aware(row['last_end']) > start)
                  or (row.get('issued_end') and aware(row['issued_end']) > start)]
        if needed:
            context['history'] = needed
        # An unavailable predecessor could contain an overnight duty. Without
        # its actual end, only a gap beyond the duty duration proves exclusion.
        if unresolved and (date.fromisoformat(since[:10]) - date.fromisoformat(unresolved)).days <= MAX_DUTY_DURATION.days + 1:
            context['unresolved_before'] = unresolved
    return {'context_draft': context}


def checked_context_hint(hint, dirty):
    """Only a saved check knows its exact horizon. Malformed evidence cannot prove currency."""
    context = dirty.get('context_draft') if isinstance(dirty, Mapping) else None
    if not isinstance(context, Mapping):
        return hint
    since = context.get('quota_since')
    if since is not None:
        try:
            if not isinstance(since, str):
                return {}
            date.fromisoformat(since[:10])
            aware(since)
        except (ValueError, OverflowError):
            return {}
    return _quota_context_hint(hint, since)


def context_draft_hint(db, workspace, *, missing=None):
    hints = context_draft_hints(db, [workspace], missing=missing)
    return hints.get(workspace.id, {}) if hints else {}


REVIEW_CURRENCY_PROJECTION = 'review_currency'


def current_toolchain_digest():
    from packages.domain.input_manifest import digest, toolchain
    return digest(toolchain(quota_policy_limit()))


def fingerprints(db, workspaces, *, checks=None, rebuild=None, reload=True, review=False):
    """One shared acquisition per organisation for a visible batch; never authority across transactions.

    With `rebuild`, a rota it rejects is never rebuilt: it gets its current stored manifest or
    durable projection, or is omitted so the caller treats it as unconfirmed (not fresh).
    """
    from .services.events import projection_expiry
    workspaces = list(workspaces)
    if not workspaces:
        return {}
    # Load deferred columns once for the batch, instead of one SELECT per column per rota.
    if reload:
        workspaces = list(db.scalars(select(m.Workspace).options(defer(m.Workspace.validation))
            .where(m.Workspace.id.in_([w.id for w in workspaces]))))
    if checks is None:
        from .services.workspace_reads import stored_checks
        checks = stored_checks(db, workspaces)
    from .services.read_projections import cached as cached_reads, fingerprint_stamp, CANONICAL_AUDIENCE
    kind = REVIEW_CURRENCY_PROJECTION if review else 'fingerprint'
    if review and len(workspaces) > 1:
        _seed_baseline_hints(db, workspaces)
    shared, result, pending, department_revisions = {}, {}, {}, {}
    context_hints = context_draft_hints(db, workspaces)
    current_toolchain = current_toolchain_digest()
    dept_ids = {w.department_id for w in workspaces}
    depts = ({row.id: row for row in db.scalars(select(m.Department).where(m.Department.id.in_(dept_ids)))}
             if len(dept_ids) > 1 else {})
    org_ids = {row.organisation_id for row in depts.values()}
    orgs = ({row.id: row for row in db.scalars(select(m.Organisation).where(m.Organisation.id.in_(org_ids)))}
            if len(org_ids) > 1 else {})

    def _department(did):
        if did not in depts:
            depts[did] = db.get(m.Department, did)
        return depts[did]

    def _organisation(oid):
        if oid not in orgs:
            orgs[oid] = db.get(m.Organisation, oid)
        return orgs[oid]

    def currency(manifest):
        return [manifest['token'], manifest['review_token']] if review else manifest['token']

    for workspace in workspaces:
        cached = checks[workspace.id].get('input_manifest') or {}
        hint = cached.get('dirty_hint')
        if (not isinstance(hint, Mapping)
                or cached.get('components', {}).get('toolchain') != current_toolchain
                or (review and not cached.get('review_token'))):
            pending[workspace.id] = workspace
            continue
        department = _department(workspace.department_id)
        org = _organisation(department.organisation_id)
        if (hint.get('input_revision') != org.input_revision
                or hint.get('availability_revision') != org.availability_revision
                or hint.get('content_revision') != workspace.content_revision):
            pending[workspace.id] = workspace
            continue
        revisions = department_revisions.get(org.id)
        if revisions is None:
            rows = _org_department_revisions(db, org.id)
            revisions = department_revisions[org.id] = [list(row) for row in rows]
            db.info.setdefault('_snapshot_department_ids', {}).setdefault(org.id, [row[0] for row in rows])
        if (currency_match(input_hint(hint), input_hint({'input_revision': org.input_revision,
                'availability_revision': org.availability_revision, 'content_revision': workspace.content_revision,
                'department_revisions': revisions, 'baseline': _baseline_hint(db, workspace),
                **advice_cache_hint(workspace.status), **draft_policy_hint(workspace),
                **checked_context_hint(context_hints.get(workspace.id, {}), hint)})
                ) and projection_expiry(db, org.id) is None):
            result[workspace.id] = currency(cached)
            continue
        pending[workspace.id] = workspace
    skipped = {wid: workspace for wid, workspace in pending.items() if rebuild is not None and not rebuild(workspace)}
    if skipped:
        result.update(_stored_fingerprints(db, skipped, kind, context_hints))
        for wid in skipped:
            del pending[wid]
    if len(pending) > 1:
        from .workspace_baselines import seed_generation_defaults
        seed_generation_defaults(db, list(pending.values()))

    def build(wid):
        workspace = pending[wid]
        if review and (existing := db.info.get('read_snapshots', {}).get(wid)) is not None:
            return currency(existing['input_manifest'])
        department = _department(workspace.department_id)
        org = _organisation(department.organisation_id)
        if org.id not in shared:
            shared[org.id] = _fingerprint_shared_inputs(db, workspace)
        data = domain_snapshot(db, workspace, shared_inputs=shared[org.id])
        # Only a single-rota check can reuse this payload; lists must release each full snapshot.
        if len(workspaces) == 1:
            db.info.setdefault('read_snapshots', {})[wid] = data
        return currency(data['input_manifest']) if review else data['fingerprint']
    result.update(cached_reads(db, pending, kind,
        {wid: fingerprint_stamp(db, workspace, context_hint=context_hints.get(wid, {}))
         for wid, workspace in pending.items()}, build, audience=CANONICAL_AUDIENCE if review else None))
    return result


def _fingerprint_shared_inputs(db, workspace):
    """Build the one shared input projection used by single and batch fingerprints."""
    department = db.get(m.Department, workspace.department_id)
    organisation = db.get(m.Organisation, department.organisation_id)
    return prepared_snapshot_inputs(db, organisation)


def _stored_fingerprints(db, workspaces, kind, context_hints):
    """Read the same canonical projections for every caller that forbids rebuilding."""
    from .services.read_projections import CANONICAL_AUDIENCE, fingerprint_stamp
    from .workspace_baselines import seed_generation_defaults

    C = m.WorkspaceReadProjection
    stored = db.execute(select(C.workspace_id, C.stamp, C.value).where(C.workspace_id.in_(workspaces),
        C.audience == CANONICAL_AUDIENCE, C.kind == kind)).all()
    if len(stored) > 1:
        seed_generation_defaults(db, [workspaces[wid] for wid, _, _ in stored])
    return {wid: value for wid, stamp, value in stored
            if value is not None and stamp == fingerprint_stamp(db, workspaces[wid], context_hint=context_hints.get(wid, {}))}


def _check_scope(check):
    return check.get('scope') or (check.get('validation') or {}).get('scope')


def _obsolete_published_check(check):
    from .services.published_changes import PUBLISHED_CHECK_VERSION

    return _check_scope(check) == 'published_changes' and check.get('published_check_version') != PUBLISHED_CHECK_VERSION


def collection_fresh_checks(db, workspaces, checks, *, review_inputs=None):
    """Use the full review fingerprints for health. Only the review gate uses review tokens."""
    from .services.rota_summary import current_amendments

    review_inputs = review_inputs or {}
    # A review can remain actionable after publication invalidates the saved
    # check's hint. As for drafts, require a matching hint or a current full
    # projection before restoring health. Amendments prove their own revisions.
    reviewed_amendments = {w.id: review_inputs[w.id] for w in workspaces if w.id in review_inputs and w.base_publication_id}
    others = [w for w in workspaces if w.id not in reviewed_amendments]
    stored = {w.id for w in others if w.archived_at is None and w.status in UNPUBLISHED_ROTA_STATES}
    current = cheap_fingerprints(db, others, checks=checks, stored_ids=stored, review_inputs=review_inputs)
    current.update(reviewed_amendments)
    fresh, amendments = set(), {}
    for workspace in workspaces:
        wid = workspace.id
        check = checks[wid]
        if wid in review_inputs and not input_current(current.get(wid), review_inputs[wid]):
            continue
        if not check['checked'] or not input_current(check['fingerprint'], current.get(wid)):
            continue
        if workspace.base_publication_id:
            scope = _check_scope(check)
            if scope == 'published_changes' and check.get('amendment') and not _obsolete_published_check(check):
                amendments[wid] = workspace
            elif (not scope and check.get('whole_amendment') and workspace.archived_at is None
                  and workspace.status in UNPUBLISHED_ROTA_STATES):
                amendments[wid] = workspace
        elif _check_scope(check) != 'published_changes':
            fresh.add(wid)
    return fresh | current_amendments(db, amendments, checks, current)


def cheap_fingerprints(db, workspaces, *, checks, feasibility=False, stored_ids=None, review_inputs=None,
                       revision_stamps=None):
    """Use stored hints and verify canonical full projections for the requested workspace IDs."""
    from packages.domain.input_manifest import feasibility_token
    from .services.events import projection_expiry

    current_toolchain = current_toolchain_digest()
    departments = {}
    revision_stamps = dict(revision_stamps) if revision_stamps else {}
    result = {}
    context_hints = context_draft_hints(db, workspaces)
    unresolved = {}
    if workspaces and (feasibility or (stored_ids is not None and len(workspaces) > 1)):
        _seed_baseline_hints(db, workspaces)
        if feasibility and checks:
            from .services.read_projections import CANONICAL_AUDIENCE, input_stamp
            C = m.WorkspaceReadProjection
            by_id = {workspace.id: workspace for workspace in workspaces if workspace.id in checks}
            result.update({wid: value for wid, stamp, value in db.execute(
                select(C.workspace_id, C.stamp, C.value).where(C.workspace_id.in_(by_id),
                    C.audience == CANONICAL_AUDIENCE, C.kind == 'feasibility_fingerprint'))
                if value is not None and stamp == input_stamp(db, by_id[wid], for_feasibility=True, context_hint=context_hints.get(wid, {}))})
    for workspace in workspaces:
        if workspace.id in result:
            continue
        check = (checks or {}).get(workspace.id) or {}
        if not feasibility and _obsolete_published_check(check):
            continue
        # Receipt metadata is untrusted JSON: a wrong shape proves nothing and leaves the authoritative fallback.
        manifest = check.get('input_manifest')
        manifest = manifest if isinstance(manifest, Mapping) else {}
        components = manifest.get('components')
        components = components if isinstance(components, Mapping) else {}
        if feasibility and ('format' not in manifest or not {'content', 'mandatory_inputs', 'toolchain'} <=
                            components.keys()):
            continue
        hint = manifest.get('dirty_hint')
        hint = hint if isinstance(hint, Mapping) else {}
        department = departments.get(workspace.department_id)
        if department is None:
            department = departments[workspace.department_id] = db.get(m.Department, workspace.department_id)
        organisation_id = department.organisation_id
        if organisation_id not in revision_stamps:
            # Read current revisions even when the request retains the settings rows.
            rows = db.execute(select(m.Department.id, m.Department.revision, m.Department.catalogue_revision,
                m.Organisation.input_revision, m.Organisation.availability_revision)
                .join(m.Organisation, m.Organisation.id == m.Department.organisation_id)
                .where(m.Department.organisation_id == organisation_id).order_by(m.Department.id)).all()
            revision_stamps[organisation_id] = {
                'input_revision': rows[0].input_revision, 'availability_revision': rows[0].availability_revision,
                'department_revisions': [list(row[:3]) for row in rows]}
        if components.get('toolchain') != current_toolchain or not manifest.get('token'):
            continue
        current = {**revision_stamps[organisation_id], 'content_revision': workspace.content_revision,
                   'baseline': _baseline_hint(db, workspace), **draft_policy_hint(workspace),
                   **checked_context_hint(context_hints.get(workspace.id, {}), hint)}
        # Manifest hints carry no proof of same-day recurring event expiry.
        clock_dependent = not feasibility and projection_expiry(db, organisation_id) is not None
        # The live full review token also resolves expiry for an otherwise matching hint.
        confirmed = input_current(manifest['token'], (review_inputs or {}).get(workspace.id))
        if feasibility:
            hint = {key: value for key, value in hint.items() if key != 'quota_advice'}
        else:
            current.update(advice_cache_hint(getattr(workspace, 'status', None)))
        if (not clock_dependent or confirmed) and currency_match(input_hint(hint), input_hint(current)):
            result[workspace.id] = (feasibility_token({'input_manifest': manifest})
                                    if feasibility else manifest['token'])
        if not feasibility and stored_ids and workspace.id in stored_ids and workspace.id not in result:
            unresolved[workspace.id] = workspace
    if unresolved:
        result.update(_stored_fingerprints(db, unresolved, 'fingerprint', context_hints))
    return result


def feasibility_fingerprint(db, workspace):
    """Reuse the stored feasibility token for unchanged inputs."""
    return feasibility_fingerprints(db, [workspace])[workspace.id]


def feasibility_fingerprints(db, workspaces, *, shared_inputs=None):
    """Read feasibility currencies for a batch of rotas from one immutable input snapshot."""
    if not workspaces:
        return {}
    from packages.domain.input_manifest import feasibility_token
    from .services.read_projections import cached, input_stamp
    rows = {workspace.id: workspace for workspace in workspaces}
    context_hints = context_draft_hints(db, workspaces)
    stamps = {wid: input_stamp(db, workspace, for_feasibility=True, context_hint=context_hints.get(wid, {}))
              for wid, workspace in rows.items()}
    def build_many(ids):
        nonlocal shared_inputs
        if shared_inputs is None:
            org = db.get(m.Organisation, db.get(m.Department, workspaces[0].department_id).organisation_id)
            shared_inputs = activation_shared_inputs(db, org)
        # Feasibility currency hashes only content, mandatory inputs and the
        # compiler toolchain. Keep the fairness horizon (it determines which
        # dated leave rows are mandatory) but skip the expensive ledger,
        # wishes and score work that the token ignores.
        values = {}
        # A miss is deliberately evaluated one rota at a time. Keep only the
        # token; a department-scale activation must not retain one full graph
        # per affected rota until the batch finishes.
        for wid in ids:
            snapshot = domain_snapshot(db, rows[wid], shared_inputs=shared_inputs,
                                       include_fairness=True, include_objectives=False,
                                       include_fairness_history=False)
            try:
                values[wid] = feasibility_token(snapshot)
            finally:
                snapshot.clear()
                del snapshot
        return values

    return cached(db, rows, 'feasibility_fingerprint', stamps, build_many=build_many)


def tag_data(db, department_ids, *, acquired=None) -> dict:
    """Project the departments' tags with their ownership and members grouped by kind."""
    if acquired is None:
        acquired = records_many(db, {'tags': (m.Tag, m.Tag.department_id.in_(department_ids)),
            'tag_members': (m.TagMember, m.TagMember.department_id.in_(department_ids))})
    tags = {t['id']: {"id": t['id'], "department_id": t['department_id'], "name": t['name'],
                      "labels": list(t['labels'] or []), "members": {}}
            for t in acquired['tags']}
    for member in sorted(acquired['tag_members'], key=lambda row: row['member_id']):
        tags[member['tag_id']]["members"].setdefault(member['kind'], []).append(member['member_id'])
    return tags


def _reachable_policy_ids(policy_rows, binding_rows):
    """Return policy IDs reachable from current rules and frozen bindings through rule lineage.

    ``policy_rows`` holds ``(id, status, replaces_id, merged_ids)`` and ``binding_rows`` holds
    ``(source_policy_id, destinations)``. Successors point back to the rows they replace or merge,
    so bound destinations first gain their successors, then every root gains its predecessors.
    Walked in Python: recursive SQL over JSON arrays made PostgreSQL plan millions of rows and JIT.
    """
    parents, children, roots = {}, {}, set()
    for ident, status, replaces, merged in policy_rows:
        if status in ('active', 'proposed'):
            roots.add(ident)
        edges = [replaces] if isinstance(replaces, str) else []
        if isinstance(merged, list):
            edges.extend(item for item in merged if isinstance(item, str))
        for parent in edges:
            parents.setdefault(ident, set()).add(parent)
            children.setdefault(parent, set()).add(ident)

    def walk(start, step):
        seen, todo = set(start), list(start)
        while todo:
            for following in step.get(todo.pop(), ()):
                if following not in seen:
                    seen.add(following)
                    todo.append(following)
        return seen

    bound = [destination['id'] for _, destinations in binding_rows if isinstance(destinations, list)
             for destination in destinations if isinstance(destination, dict)
             and destination.get('kind') == 'policy' and isinstance(destination.get('id'), str)]
    roots |= {source for source, _ in binding_rows if source is not None}
    return walk(roots | walk(bound, children), parents)


def _id_in(db, column, ids):
    """Match a computed ID set with one bound value on either supported database."""
    from sqlalchemy import any_, bindparam
    from sqlalchemy.dialects.postgresql import ARRAY

    if not ids:
        return false()
    if db.get_bind().dialect.name == 'postgresql':
        return column == any_(bindparam(None, sorted(ids), type_=ARRAY(column.type)))
    listed = json_array_rows(db, literal(sorted(ids), JSON), 'listed_policy', strings=True)
    return column.in_(select(listed.c.value))


POLICY_ORDER = (m.Policy.seq, m.Policy.id)


def policies_as_of(db, policies, when, *, keep_catalogue_lineage=False, department_ids=(), bindings=()):
    """Resolve this publication's pins even when it receives workspace-less shared inputs."""
    P, H = m.Policy, m.DefinitionHistory
    # Rank metadata before loading JSON, and test status only after choosing the version.
    latest = select(H.id, func.row_number().over(partition_by=H.object_id,
        order_by=(H.created_at.desc(), H.object_revision.desc())).label('position')).where(
            H.kind == 'policy', H.created_at <= when)
    if policies is None:
        # Carry the visible policy's order through ranking. A separate eligibility subquery
        # made PostgreSQL rescan history per policy before it had department statistics.
        latest = latest.add_columns(P.seq).join(P, (P.id == H.object_id) & (P.department_id == H.department_id)).where(
            P.department_id.in_(department_ids))
    else:
        latest = latest.where(H.object_id.in_([policy['id'] for policy in policies]))
    latest = latest.subquery()
    versions = select(H.object_id.label('policy_id'), H.snapshot, H.snapshot['status'].as_string().label('status'),
        H.snapshot['definition'].label('definition')).join(
            latest, H.id == latest.c.id).where(latest.c.position == 1)
    if policies is None:
        versions = versions.add_columns(latest.c.seq)
    versions = versions.subquery()
    active = versions.c.status == 'active'
    where = active
    if keep_catalogue_lineage or bindings:
        lineage = ((versions.c.status == 'retired') & versions.c.snapshot['approved_by'].as_string().is_not(None)
                   & (versions.c.definition['rule']['kind'].as_string() == 'catalogue'))
        if bindings:
            # Read lineage metadata only; full versions load once the reachable set is known.
            linked = list(db.execute(select(versions.c.policy_id, versions.c.status,
                versions.c.definition['replaces_id'].as_string(), versions.c.definition['merged_ids']).where(
                    or_(active, lineage))))
            reachable = _reachable_policy_ids(linked, [(binding.get('source_policy_id'), binding.get('destinations'))
                                                       for binding in bindings if isinstance(binding, Mapping)])
            lineage &= _id_in(db, versions.c.policy_id, reachable)
        where = or_(active, lineage)
    query = select(versions.c.policy_id, versions.c.snapshot).where(where)
    if policies is None:
        return [version for _, version in db.execute(query.order_by(versions.c.seq, versions.c.policy_id))]
    then = {ident: version for ident, version in db.execute(query)}
    return [then[policy['id']] for policy in policies if policy['id'] in then]


def exceptions_as_of(db, exceptions, publication):
    """Publication-time versions; legacy approvals need evidence in the issued check, never an assumed date."""
    used = {(f.get('detail') or {}).get('exception_id') for f in (publication.validation or {}).get('findings', [])
            if f.get('code') == 'RULE_EXCEPTION'} - {None}
    versions, retained = {}, {}
    for row in db.scalars(select(m.DefinitionHistory).where(m.DefinitionHistory.kind == 'exception',
            m.DefinitionHistory.object_id.in_([e['id'] for e in exceptions])).order_by(
                m.DefinitionHistory.created_at, m.DefinitionHistory.object_revision)):
        if aware(row.created_at) <= aware(publication.created_at):
            versions[row.object_id] = row.snapshot
        elif row.reason == 'Exception retained before ending' and row.snapshot.get('status') == 'approved':
            retained.setdefault(row.object_id, row.snapshot)
    out = []
    for exception in exceptions:
        version = versions.get(exception['id'])
        if version is None and exception['id'] in used:
            version = retained.get(exception['id'], exception)
            if version.get('status') != 'approved' or not version.get('approved_by'):
                version = None
        if version is not None:
            out.append(version)
    return out


SCHEDULING_ORDER = {'scheduling_facts': (m.SchedulingFact.created_at, m.SchedulingFact.seq)}


def scheduling_sources(department_ids, when=None):
    sources = {spec.key: (spec.model, spec.model.department_id.in_(department_ids))
               for spec in SNAPSHOT_INPUT_SOURCE_SPECS if spec.shape == 'scheduling'}
    if when is None:
        active = select(m.CatalogueConversion.id).where(m.CatalogueConversion.department_id.in_(department_ids),
                                                       m.CatalogueConversion.status == 'active')
        sources['source_bindings'] = (m.RuleSourceBinding, m.RuleSourceBinding.department_id.in_(department_ids)
                                     & m.RuleSourceBinding.migration_proposal_id.in_(active))
    else:
        for name in ('type_lead_ownership', 'policy_seed_lines'):
            cls, where = sources[name]
            sources[name] = cls, where & (cls.created_at <= when)
    return sources


def scheduling_inputs(db, department_ids, when=None, *, include_offer_history=False, acquired=None):
    """Approved fact versions and frozen bindings, batched and publication-time aware."""
    if acquired is None:
        acquired = records_many(db, scheduling_sources(department_ids, when), order_by=SCHEDULING_ORDER)
    facts = acquired['scheduling_facts']
    conversions = acquired['catalogue_conversions']
    if when is not None:
        versions = {}
        for row in db.scalars(select(m.DefinitionHistory).where(
                m.DefinitionHistory.department_id.in_(department_ids),
                m.DefinitionHistory.kind.in_(("scheduling_fact", "catalogue_conversion")),
                m.DefinitionHistory.created_at <= when).order_by(
                    m.DefinitionHistory.created_at, m.DefinitionHistory.object_revision)):
            versions[row.object_id] = row.snapshot
        facts = [versions[r["id"]] for r in facts if r["id"] in versions]
        conversions = [versions[r["id"]] for r in conversions if r["id"] in versions]
    if include_offer_history:
        facts = _offer_history(db, facts, when)
    active = {r["id"] for r in conversions if r["status"] == "active"}
    bindings = acquired.get('source_bindings')
    if bindings is None:
        # Historical conversion status owns the binding selection, not today's status.
        bindings = [record(row) for row in db.scalars(select(m.RuleSourceBinding).where(
            m.RuleSourceBinding.department_id.in_(department_ids), m.RuleSourceBinding.migration_proposal_id.in_(active)))]
    def retained(name):
        return sorted(acquired[name], key=lambda row: row['id'])
    # Retired approved versions retain replacement links; the domain emits only the active descendant.
    return {"type_lead_ownership": retained('type_lead_ownership'),
            "scheduling_facts": [r for r in facts if r["status"] in ("active", "retired") and r.get("approved_by")],
            "policy_seed_lines": retained('policy_seed_lines'),
            "catalogue_conversions": [
                {key: value for key, value in row.items() if key not in CATALOGUE_CONVERSION_DETAIL_FIELDS}
                for row in sorted(conversions, key=itemgetter('id'))
                if row["status"] in ("active", "retired") and row.get("approved_by")],
            "source_bindings": [r['data'] for r in sorted(bindings, key=lambda row: row['id'])
                                if r['migration_proposal_id'] in active]}


def _offer_history(db, facts, when=None):
    """Retirement cutoffs are needed only for fairness's historical offered windows."""
    retired_ids = [r['id'] for r in facts if r['kind'] == 'overtime_offer' and r['status'] == 'retired' and r.get('approved_by')]
    if retired_ids:
        query = select(m.DefinitionHistory).where(m.DefinitionHistory.kind == 'scheduling_fact',
                                                 m.DefinitionHistory.object_id.in_(retired_ids))
        if when is not None:
            query = query.where(m.DefinitionHistory.created_at <= when)
        states, retired_at = {}, {}
        for row in db.scalars(query.order_by(m.DefinitionHistory.created_at, m.DefinitionHistory.object_revision)):
            status = row.snapshot.get('status')
            if status == 'retired' and states.get(row.object_id) != 'retired':
                retired_at[row.object_id] = aware(row.created_at).isoformat()
            states[row.object_id] = status
        facts = [{**r, 'retired_at': retired_at[r['id']]} if states.get(r['id']) == 'retired' else r for r in facts]
    return facts


def _unchanged_external_shifts(db, workspace, previous, current, lo, hi, limit):
    """Reuse unchanged neighbouring duties within a write; own rows and derived checks stay fresh."""
    if previous is None or current['workspace']['status'] != 'draft':
        return None
    keys = ('id', 'department_id', 'status', 'starts_on', 'ends_on', 'base_publication_id', 'replaces_publication_id')
    before, after = previous['workspace'], current['workspace']
    zone = current['organisation']['timezone']
    # An own-session edit advances its content revision, but cannot change the published context under the write lock.
    from packages.domain.input_manifest import manifest
    expected = manifest(previous)['token']
    dirty = ('input_revision', 'availability_revision')
    if (previous.get('fingerprint') != expected
            or any(previous['organisation'].get(k) != current['organisation'].get(k) for k in dirty)
            or any(before.get(key) != after.get(key) for key in keys)
            or previous.get('context_draft') != current.get('context_draft')
            or previous['organisation']['timezone'] != zone
            or previous.get('quota_policy_limit') != current['quota_policy_limit']):
        return None
    old_quota, new_quota = previous.get('quota_context'), current.get('quota_context')
    if bool(old_quota) != bool(new_quota):
        return None
    if old_quota:
        # An incomplete/capped source cannot establish that its external rows are complete.
        if (not old_quota.get('complete') or old_quota.get('limit_exceeded')
                or not new_quota.get('complete') or new_quota.get('limit_exceeded')
                or (old_quota.get('start'), old_quota.get('end')) != (lo.isoformat(), hi.isoformat())):
            return None
    elif snapshot_window(workspace, zone, padding_days=context_padding(previous)) != (lo, hi):
        return None
    focus = set(previous['focus_ids'])
    external = [row for row in previous['shifts'] if row['id'] not in focus]
    # Preserve the fresh query's ordered row limit; its completeness flags are calculated below as usual.
    return external if limit is None else external[:limit]


def snapshot_inputs(db, org):
    return _snapshot_inputs(db, org)


HINT_DATE_UNRESOLVED = "__unresolved__"


def currency_match(left, right):
    """Compare compact currency only when both hints have a resolved date state."""
    if any(isinstance(value, Mapping) and value.get('event_local_date') == HINT_DATE_UNRESOLVED
           for value in (left, right)):
        return False
    return left == right


def input_hint(hint):
    """The dirty hint parts that prove a check's inputs unchanged.

    Every input of a department moves the organisation's input revision, which the hint compares. The
    department's own and catalogue revisions also move on swap, display, access and any other audited save,
    so only the department ids remain, as in the stored fingerprint projections. Malformed rows never match.
    """
    if not isinstance(hint, Mapping) or 'department_revisions' not in hint:
        return hint
    rows = hint['department_revisions']
    if not isinstance(rows, list) or not all(isinstance(row, list) and len(row) == 3 for row in rows):
        return {**hint, 'department_revisions': object()}
    return {**hint, 'department_revisions': [row[0] for row in rows]}


def input_current(recorded, current):
    """Absent currency is unknown; only equal semantic fingerprints establish current inputs."""
    return None if recorded is None or current is None else recorded == current


def recorded_toolchain(snapshot):
    """The toolchain digest a receipt recorded, or None when its metadata is missing or malformed."""
    manifest = snapshot.get('input_manifest') if isinstance(snapshot, Mapping) else None
    components = manifest.get('components') if isinstance(manifest, Mapping) else None
    value = components.get('toolchain') if isinstance(components, Mapping) else None
    return value if isinstance(value, str) else None


# A feasibility receipt freezes its manifest inside its baseline, as rule_effects reads it; a top-level
# input_manifest on that receipt is not its evidence. Read only these values, leaving the job blobs deferred.
FEASIBILITY_RECEIPT_TOOLCHAIN = m.Job.input_snapshot['baseline']['input_manifest']['components']['toolchain']
# Everything its feasibility token hashes: format, then the FEASIBILITY_COMPONENTS digests in order.
FEASIBILITY_RECEIPT_MANIFEST = (m.Job.input_snapshot['baseline']['input_manifest']['format'],
    m.Job.input_snapshot['baseline']['input_manifest']['components']['content'],
    m.Job.input_snapshot['baseline']['input_manifest']['components']['mandatory_inputs'],
    FEASIBILITY_RECEIPT_TOOLCHAIN)


def feasibility_receipt_toolchain(values, recorded):
    """The receipt's baseline toolchain digest, only when its projected manifest re-derives its recorded fingerprint.

    Already inconsistent storage (a baseline toolchain rewritten without its fingerprint) proves nothing."""
    from packages.domain.input_manifest import FEASIBILITY_COMPONENTS, feasibility_digest
    if not isinstance(values, (tuple, list)) or len(values) != 1 + len(FEASIBILITY_COMPONENTS):
        return None
    version, *hashes = values
    if isinstance(version, bool) or not isinstance(version, int) \
            or not all(isinstance(value, str) and value for value in hashes):
        return None
    if feasibility_digest(version, dict(zip(FEASIBILITY_COMPONENTS, hashes))) != recorded:
        return None
    return hashes[-1]


def receipt_currencies(db, workspaces, candidates, build, *, feasibility_manifests=None, hints=None):
    """Hints prove unchanged inputs; every other retained receipt needs an authoritative fingerprint.

    A hint proves only the data inputs. Every receipt kind must also have recorded the current toolchain
    (validator, compiler, score, fairness, quota): its fingerprint was built with that toolchain, so a
    receipt from an earlier engine would otherwise become the current fingerprint and approve itself.
    Missing or malformed metadata proves nothing and falls back to the authoritative fingerprint.
    `feasibility_manifests` maps each feasibility receipt id to its FEASIBILITY_RECEIPT_MANIFEST projection, whose
    feasibility token must equal the receipt's recorded fingerprint before its toolchain counts; a generation result
    records its manifest at the top of its own snapshot.
    """
    from .serialization import effective_input_fingerprint
    from packages.domain.input_manifest import digest, toolchain
    current_toolchain = digest(toolchain(quota_policy_limit()))
    currencies, pending = {}, []
    for workspace in workspaces:
        expected = hints[workspace.id] if hints is not None else currency_hint(db, workspace)
        retained = False
        for job in candidates.get(workspace.id, []):
            projection = job.read_metadata or {'input_snapshot': {}, 'result': None}
            # A feasibility candidate still needs a recheck against its recorded column
            # when damage prevents using the projection as proof of currency.
            if job.kind == 'feasibility':
                retained = True
            recorded = effective_input_fingerprint(job, projection=projection)
            if recorded is None:
                continue
            retained = True
            snapshot = projection.get('input_snapshot') if isinstance(projection, Mapping) else None
            if not isinstance(snapshot, Mapping):
                continue
            if job.kind == 'feasibility':
                tools = feasibility_receipt_toolchain((feasibility_manifests or {}).get(job.id), recorded)
            else:
                from .services.jobs import inconsistent_launch
                tools = recorded_toolchain(snapshot)
                if inconsistent_launch(snapshot, projection.get('result'), tools, projected=True):
                    continue
                if job.kind == 'generation':
                    # A matching revision alone cannot certify pre-upgrade advice in job history.
                    manifest = snapshot.get('input_manifest')
                    hint = manifest.get('dirty_hint') if isinstance(manifest, Mapping) else None
                    required = advice_cache_hint(getattr(workspace, 'status', None))
                    if required and (not isinstance(hint, Mapping)
                                     or any(hint.get(k) != v for k, v in required.items())):
                        continue
            if currency_match(snapshot.get('currency_hint'), expected) and tools == current_toolchain:
                currencies[workspace.id] = recorded
                break
        if retained and workspace.id not in currencies:
            pending.append(workspace)
    if pending:
        currencies.update(build(db, pending))
    return currencies


def snapshot_department_ids(db, organisation_id):
    cache = db.info.setdefault('_snapshot_department_ids', {})
    if organisation_id not in cache:
        cache[organisation_id] = list(db.scalars(
            select(m.Department.id).where(m.Department.organisation_id == organisation_id)
            .order_by(m.Department.id)))
    return cache[organisation_id]


SNAPSHOT_WINDOW_PADDING = timedelta(days=32)


def snapshot_window(workspace, timezone, *, padding_days=0):
    lo = local_midnight(workspace.starts_on, timezone) - SNAPSHOT_WINDOW_PADDING
    hi = local_midnight(workspace.ends_on, timezone) + SNAPSHOT_WINDOW_PADDING
    if padding_days:
        padding = timedelta(days=padding_days)
        lo = min(lo, local_midnight(workspace.starts_on - padding, timezone))
        hi = max(hi, local_midnight(workspace.ends_on + padding, timezone))
    return lo, hi


def _hint_has_duty_run_rest(db, workspace, department_ids):
    """Check for a possible rest window without loading a full snapshot or baseline."""
    def relevant(definition):
        rule = definition['rule']
        scope = definition['workspace_id'].as_string()
        return or_(scope.is_(None), scope == workspace.id) & or_(
            rule['kind'].as_string() == REST,
            (rule['kind'].as_string() == 'catalogue') & (rule['id'].as_string() == REST),
        )

    P = m.Policy
    status = (P.status == 'active') & P.active.is_(True)
    # Published rotas can still read a policy that was retired after publication.
    if workspace.status == 'published':
        status |= P.status == 'retired'
    if db.scalar(select(P.id).where(P.department_id.in_(department_ids), status, relevant(P.definition)).limit(1)):
        return True
    baseline_id, _ = _baseline_hint(db, workspace)
    if baseline_id is None:
        return False
    B = m.WorkspaceBaseline
    policies = json_array_rows(db, B.canonical_payload['policies'], 'captured_event_hint_policy')
    policy = policies.c.value
    return db.scalar(select(B.id).join(policies, true()).where(
        B.id == baseline_id, B.workspace_id == workspace.id, policy['status'].as_string() == 'active',
        policy['active'].as_boolean().is_(True), relevant(policy['definition'])).limit(1)) is not None


def event_local_date_for_hint(db, workspace, organisation, *, now=None):
    """Return the local date only when recurring blocking-event facts depend on today.

    ``blocking_occurrences`` clamps recurring projections to ``m.now()``'s local
    date and drops occurrences that ended before that instant.  Stored occurrences do not use the
    clock, so an unaffected draft keeps the same compact hint across midnight.
    """
    timezone = (organisation.get('timezone') if isinstance(organisation, Mapping)
                else getattr(organisation, 'timezone', None)) if organisation is not None else None
    try:
        local_zone = ZoneInfo(timezone) if timezone else None
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        return HINT_DATE_UNRESOLVED
    if local_zone is None:
        return HINT_DATE_UNRESOLVED
    now = now or m.now()
    today = now.astimezone(local_zone).date()

    def includes_today(lo, hi):
        last = (hi - timedelta(microseconds=1)).astimezone(local_zone).date()
        return lo.astimezone(local_zone).date() <= today <= last

    try:
        lo, hi = snapshot_window(workspace, timezone)
        extended = not includes_today(lo, hi)
        if extended:
            lo, hi = snapshot_window(workspace, timezone, padding_days=MAX_CONTEXT_PADDING_DAYS)
            if not includes_today(lo, hi):
                return None
    except (AttributeError, TypeError, ValueError):
        # A malformed draft window cannot prove that the clock is irrelevant.
        return today.isoformat()
    revision = (organisation.get('input_revision'), organisation.get('availability_revision')) \
        if isinstance(organisation, Mapping) else (getattr(organisation, 'input_revision', None),
                                                    getattr(organisation, 'availability_revision', None))
    department = db.get(m.Department, workspace.department_id)
    department_ids = snapshot_department_ids(db, department.organisation_id)
    key = (tuple(department_ids), lo, hi, timezone, today, revision)
    cache = db.info.setdefault('_hint_blocking_event_dates', {})
    if key not in cache:
        from .services import events
        event_where = events.blocking_sources(department_ids, lo, hi)['events'][1]
        cache[key] = db.scalar(select(m.Event.id).where(event_where, m.Event.repeat.is_not(None)).limit(1)) is not None
    if not cache[key] or extended and not _hint_has_duty_run_rest(db, workspace, department_ids):
        return None
    return today.isoformat()


def hint_with_event_local_date(db, workspace, hint, organisation):
    value = event_local_date_for_hint(db, workspace, organisation)
    if value == HINT_DATE_UNRESOLVED:
        return {**hint, 'event_local_date': HINT_DATE_UNRESOLVED}
    return {**hint, **({'event_local_date': value} if value is not None else {})}


def currency_hint(db, workspace, *, mandatory_rules=True):
    """Return the compact source currency stored with a feasibility receipt.

    Activation admission only needs to prove that the receipt was built from
    the same versioned inputs.  Keeping this relational hint separate from a
    domain snapshot avoids loading every scheduling row just to compare a
    receipt that already carries its input fingerprint.
    """
    from packages.domain.input_manifest import FORMAT
    department = db.get(m.Department, workspace.department_id)
    organisation = db.get(m.Organisation, department.organisation_id)
    current = hint_with_event_local_date(db, workspace, {
        'input_manifest_format': FORMAT,
        'input_revision': organisation.input_revision,
        'availability_revision': organisation.availability_revision,
        'content_revision': workspace.content_revision,
        'baseline': _baseline_hint(db, workspace),
        **(draft_policy_hint(workspace) if mandatory_rules else {}),
        **context_draft_hint(db, workspace),
    }, organisation)
    return current


def _org_department_revisions(db, organisation_id):
    """Share the ordered SQL projection only under a writer lock or a repeatable snapshot."""
    cache = db.info.get('_tx_dept_revisions')
    if cache is None and not db.in_nested_transaction():
        connection = db.connection()
        # SQLite preparation starts BEGIN IMMEDIATE itself. An outermost SAVEPOINT can end on release.
        if (connection.get_execution_options().get('isolation_level') == 'REPEATABLE READ'
                or (connection.dialect.name == 'sqlite' and connection.connection.driver_connection.in_transaction)):
            cache = db.info['_tx_dept_revisions'] = {}
    if cache is not None and organisation_id in cache:
        # Preserve SELECT's autoflush boundary. Department flushes and session DML invalidate this projection.
        if db.autoflush:
            db.flush()
        if organisation_id in cache:
            return cache[organisation_id]
    rows = tuple(tuple(row) for row in db.execute(
        select(m.Department.id, m.Department.revision, m.Department.catalogue_revision)
        .where(m.Department.organisation_id == organisation_id).order_by(m.Department.id)))
    if cache is not None:
        cache[organisation_id] = rows
    return rows


def activation_shared_inputs(db, org):
    """Reuse one department input projection across activation read phases.

    Preparation may validate legacy receipt currencies before calculating policy
    impact. Both phases must share the same immutable catalogue; rebuilding it
    doubles the largest allocation. The final writer reacquires current inputs.
    """
    # A serialized writer must reacquire its own current inputs; never reuse a
    # preparation memo after the read transaction has closed.
    if db.connection().info.get('rota_write'):
        return snapshot_inputs(db, org)
    memo = db.info.setdefault('_activation_shared_inputs', {})
    department_revisions = _org_department_revisions(db, org.id)
    key = (org.id, org.revision, org.input_revision, org.availability_revision, department_revisions)
    if key not in memo:
        memo[key] = snapshot_inputs(db, org)
    return memo[key]


def prepared_snapshot_inputs(db, org):
    """Reuse frozen preparation inputs or the fast edit writer's own input projection."""
    memo = db.info.get('_assignment_reply_inputs')
    if memo is not None:
        if org.id not in memo:
            memo[org.id] = snapshot_inputs(db, org)
        return memo[org.id]
    state = db.info.get('_planning_preparation')
    if state is None or state['replay']:
        return snapshot_inputs(db, org)
    token = (org.id, org.revision, org.input_revision, org.availability_revision,
             _org_department_revisions(db, org.id))
    import pickle
    if state['input_tokens'].get(org.id) == token and org.id in state['inputs']:
        return pickle.loads(state['inputs'][org.id])
    value = snapshot_inputs(db, org)
    state['inputs'][org.id] = pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL)
    state['input_tokens'][org.id] = token
    return value


def pending_group_inputs(db, org):
    """Use only the shift writer's raw catalogue, never the draft overlay or detached admission."""
    memo = db.info.get('_assignment_reply_inputs')
    if memo is None or not db.info.get('_assignment_reply'):
        return snapshot_inputs(db, org)
    from .db import inputs_moved
    # Flush before trusting the guard's read. An observed draft can move the inputs, and
    # repeated mutations in one transaction need not increment the revision a second time.
    if inputs_moved(db, org.id) or (org.id in memo and memo[org.id]['organisation'] != record(org)):
        memo.pop(org.id, None)
    inputs = prepared_snapshot_inputs(db, org)
    # Admission may have seeded the same ids from the draft's captured versions.
    _seed_snapshot_privacy(db, inputs)
    return inputs


def _snapshot_policy_where(db, department_ids, binding_where):
    """Current rules plus the retired rows their lineage or a frozen binding still reaches."""
    from sqlalchemy import literal_column, null, union_all

    P, B = m.Policy, m.RuleSourceBinding
    department = P.department_id.in_(department_ids)
    current = P.status.in_(('active', 'proposed'))
    # One metadata read; never the retired rows' full definitions.
    rows = db.execute(union_all(
        select(literal_column("'p'").label('source'), P.id, P.status, P.definition['replaces_id'].as_string(),
               P.definition['merged_ids']).where(department),
        select(literal_column("'b'"), B.source_policy_id, null(), null(), B.data['destinations']).where(binding_where),
    )).all()
    policies = [row[1:] for row in rows if row[0] == 'p']
    reachable = _reachable_policy_ids(policies, [(row[1], row[4]) for row in rows if row[0] == 'b'])
    # Current rows stay a SQL predicate so a rule activated after this read is never dropped.
    lineage = reachable - {ident for ident, status, _, _ in policies if status in ('active', 'proposed')}
    return department & (or_(current, _id_in(db, P.id, lineage)) if lineage else current)


ORG_FLOOR_ORDER = (m.OrganisationComplianceFloor.starts_on, m.OrganisationComplianceFloor.id)


def _scheduling_rule_sources(db, department_ids, *, organisation_id=None):
    sources = scheduling_sources(department_ids)
    sources['policies'] = (m.Policy, _snapshot_policy_where(db, department_ids, sources['source_bindings'][1]))
    floor_org = (m.OrganisationComplianceFloor.organisation_id == organisation_id
                 if organisation_id is not None else
                 m.OrganisationComplianceFloor.organisation_id.in_(
                     select(m.Department.organisation_id).where(m.Department.id.in_(department_ids))))
    sources['org_floors'] = (m.OrganisationComplianceFloor,
                             floor_org & (m.OrganisationComplianceFloor.status == 'active'))
    return sources


def scheduling_rule_inputs(db, department_ids):
    """Resolve current policy sources without loading people or duty inputs."""
    acquired = records_many(db, _scheduling_rule_sources(db, department_ids),
                            order_by={**SCHEDULING_ORDER, 'policies': POLICY_ORDER, 'org_floors': ORG_FLOOR_ORDER})
    from .services.org_floors import projected_rows
    return {'policies': [*acquired['policies'], *projected_rows(acquired['org_floors'])],
            **scheduling_inputs(db, department_ids, acquired=acquired)}


def _snapshot_inputs(db, org, *, rotation_period=None):
    """Shared current records for a read-only batch of snapshots in one transaction."""
    department_ids = snapshot_department_ids(db, org.id)
    result = {"organisation": record(org)}
    keyed = [spec.key for spec in SNAPSHOT_INPUT_SOURCE_SPECS if spec.shape == 'keyed']
    listed = [spec.key for spec in SNAPSHOT_INPUT_SOURCE_SPECS if spec.shape == 'listed']
    sources = {spec.key: (spec.model, spec.model.department_id.in_(department_ids))
               for spec in SNAPSHOT_INPUT_SOURCE_SPECS
               if spec.scope == 'department' and spec.shape in {'keyed', 'listed', 'date_set', 'tag', 'tag_member'}}
    sources['accounting_calendars'] = (m.AccountingCalendar, m.AccountingCalendar.organisation_id == org.id)
    sources['people'] = (m.Person, m.Person.organisation_id == org.id)
    sources['departments'] = (m.Department, m.Department.organisation_id == org.id)
    rotation_where = m.Rotation.department_id.in_(department_ids)
    if rotation_period is not None:
        first, last = rotation_period
        rotation_where = rotation_where & (m.Rotation.starts_on < last) & or_(
            m.Rotation.ends_on.is_(None), m.Rotation.ends_on > first)
    sources['rotations'] = (m.Rotation, rotation_where)
    sources['rotation_attachments'] = (m.RotationAttachment, m.RotationAttachment.rotation_id.in_(
        select(m.Rotation.id).where(rotation_where & m.Rotation.withdrawn.is_(False))))
    sources.update(_scheduling_rule_sources(db, department_ids, organisation_id=org.id))
    # Keep contact details and descriptive training years out of scheduling inputs.
    acquired = records_many(db, sources, exclude={'people': ('pager',), 'programme_memberships': ('training_years',)},
        order_by={**SCHEDULING_ORDER, 'eligibilities': (m.Eligibility.created_at, m.Eligibility.seq, m.Eligibility.id),
                  'policies': POLICY_ORDER, 'org_floors': ORG_FLOOR_ORDER,
                  'recurring_series': (m.RecurringSeries.id,),
                  'exceptions': (m.PolicyException.id,)})
    result.update({name: {row['id']: row for row in acquired[name]} for name in [*keyed, 'people']})
    if not _in_write_transaction(db):
        db.info.setdefault('read_projection_inputs', {})[('snapshot_live_types', org.id, org.input_revision)] = result['types']
    # Department rows carry the captured score/auto/display settings used by
    # draft baselines; keep them in the shared payload as keyed records.
    result['departments'] = {row['id']: row for row in acquired['departments']}
    result.update({name: acquired[name] for name in listed})
    # Floors have organisation ownership and are projected once into this shared, multi-department policy stream.
    from .services.org_floors import projected_rows
    result['policies'] = [*acquired['policies'], *projected_rows(acquired['org_floors'])]
    from .services.finding_privacy import seed_policy_cache
    seed_policy_cache(db, result.get('policies'))
    seed_policy_cache(db, result.get('scheduling_facts'))
    result['department_ids'] = [row['id'] for row in acquired['departments']]
    # Canonical mentors resolve through RotationAttachment -> Mentorship, batched in the same union above.
    rotations = acquired['rotations']
    if rotations and acquired['rotation_attachments']:
        attachments = {row['rotation_id']: row['mentorship_id'] for row in acquired['rotation_attachments']}
        mentorships = {row['id']: row for row in acquired['mentorships']}
        for row in rotations:
            if (mid := attachments.get(row['id'])) is not None and (mentorship := mentorships.get(mid)) is not None:
                if mentorship['person_id'] == row['person_id'] and mentorship['department_id'] == row['department_id']:
                    row['mentor_id'] = mentorship['mentor_id']
    result['rotations'] = rotations
    result.update(scheduling_inputs(db, result['department_ids'], acquired=acquired))
    from .services.date_sets import data as date_set_data
    result['date_sets'] = date_set_data(db, result['department_ids'], acquired=acquired['date_sets'])
    result['tags'] = tag_data(db, result['department_ids'], acquired=acquired)
    return result


def external_schedule(db, workspace, department_ids, lo, hi, zone, *, context_draft=None, quota_context=None):
    """Neighbouring duties, with the selected draft replacing matched published duties."""
    from .services.schedule import counted_publications, in_force_clause, until
    publications = [p for p in counted_publications(db, department_ids, *overlap_dates(lo, hi, zone), light=True)
                    if p.workspace_id != workspace.id and p.id != workspace.base_publication_id]
    clauses = {p.workspace_id: in_force_clause(p, zone, workspace.starts_on if p.id == workspace.replaces_publication_id else None)
               for p in publications}
    replaced = set()
    if context_draft:
        # The direct link still supplies the entire neighbour window. Older links
        # supply only duties meeting the quota window, including overnight work.
        since = context_draft.get('quota_since')
        contexts = [context_draft]
        if since:
            contexts.extend(context_draft.get('history', ()))
        matching = []
        periods = []
        for draft in reversed(contexts):
            first, last = (date.fromisoformat(draft[key]) for key in ('starts_on', 'ends_on'))
            start, end = local_midnight(first, zone), local_midnight(last, zone)
            days = _starts_in_period(start, end)
            draft_id = draft['id']
            own = and_(m.Shift.workspace_id == draft_id, days)
            clauses[draft_id] = (own if draft is context_draft else
                                 and_(own, m.Shift.end > aware(since)))
            competing = [clauses[p.workspace_id] for p in publications if p.department_id == workspace.department_id
                         and p.starts_on < last and until(p) > first]
            if competing:
                matching.append(and_(days, or_(own, *competing)))
                periods.append((end, draft_id))
        if matching:
            from .services.published_changes import pairs
            # Match full draft periods before applying window or row limits. A
            # lineage match can move within one draft but never across periods.
            query = select(m.Shift).where(or_(*matching)).order_by(m.Shift.start, m.Shift.id)
            if quota_context is not None and context_draft.get('history'):
                from packages.domain.quotas import MAX_SHIFTS
                # At most one issued match can disappear per draft duty. A
                # larger source set cannot safely be paired from a prefix.
                rows = list(db.scalars(query.limit(2 * MAX_SHIFTS + 1)))
                if len(rows) > 2 * MAX_SHIFTS:
                    quota_context['limit_exceeded'] = True
                    return publications, select(m.Shift).where(false())
            else:
                rows = db.scalars(query)
            candidates = shift_records(db, rows)
            offset = 0
            for end, draft_id in periods:
                stop = bisect_left(candidates, end, lo=offset, key=lambda row: aware(row['start']))
                issued, draft_rows = [], []
                for row in candidates[offset:stop]:
                    (draft_rows if row['workspace_id'] == draft_id else issued).append(row)
                replaced.update(old['id'] for old, new in pairs(issued, draft_rows)
                                if old is not None and new is not None
                                and (draft_id == context_draft['id']
                                     or max(aware(old['end']), aware(new['end'])) > aware(since)))
                offset = stop
    query = select(m.Shift).where(or_(*clauses.values()) if clauses else false(),
                                 m.Shift.start < hi, m.Shift.end > lo).order_by(m.Shift.start, m.Shift.id)
    return publications, query.where(m.Shift.id.not_in(replaced)) if replaced else query


def _external_memo(db, previous, edit_sources):
    preparation = db.info.get('_planning_preparation') or {}
    if previous is None:
        if preparation.get('kind') == 'shift.update' and not preparation['replay']:
            return db.info.setdefault('_prepared_external_schedule', {})
        if edit_sources is not None:
            return edit_sources.setdefault('external', {})
    return None


def _snapshot_external_schedule(db, workspace, department_ids, lo, hi, zone, limit, previous, current, edit_sources):
    # A shift update writes only its own draft; external duties can be reused inside the same transaction.
    context = current.get('context_draft')
    memo = _external_memo(db, previous, edit_sources)
    if memo is not None:
        key = (workspace.id, workspace.base_publication_id, workspace.replaces_publication_id, workspace.starts_on,
               tuple(department_ids), lo, hi, zone, limit, snapshot_hash(context) if context else None)
        if key in memo:
            publications, rows = memo[key]
            return publications, [dict(row) for row in rows]
    publications, query = external_schedule(db, workspace, department_ids, lo, hi, zone, context_draft=context,
                                            quota_context=current.get('quota_context'))
    external = _unchanged_external_shifts(db, workspace, previous, current, lo, hi, limit)
    if external is None:
        external = shift_records(db, db.scalars(query if limit is None else query.limit(limit))) if (publications or context) else []
    if memo is not None and not current.get('quota_context', {}).get('limit_exceeded'):
        memo[key] = publications, [dict(row) for row in external]
    return publications, external


def _continuity_needs(data, lo, zone):
    # A window can start later on the local day `lo` falls on.
    return history_needs(data, lo.astimezone(ZoneInfo(zone)).date() + timedelta(days=1))


def _continuity_history(db, workspace, department_ids, lo, zone, current, memo):
    """Published sessions wholly before `lo` that a supervision continuity window still counts: the named pairings of
    the people it judges, and what else their supervisors did meanwhile. Reads nothing unless such a rule needs it."""
    needs = _continuity_needs(current, lo, zone)
    if not needs:
        return []
    context = current.get('context_draft')
    if context and 'history' in context:
        context = _quota_context_hint({'context_draft': context}, None)['context_draft']
    key = ('continuity', workspace.id, workspace.base_publication_id, workspace.replaces_publication_id,
           workspace.starts_on, tuple(department_ids), lo, zone, tuple(sorted(needs.items())),
           snapshot_hash(context) if context else None)
    if memo is not None and key in memo:
        return [dict(row) for row in memo[key]]
    from packages.domain.overlap import merged_windows
    S, A = m.Shift, m.Assignment
    publications, query = external_schedule(db, workspace, department_ids, local_midnight(min(needs.values()), zone), lo,
                                            zone, context_draft=context)
    seats = (query.with_only_columns(S.id, A.person_id, A.supervisor_person_id, A.start, A.end)
             .where(S.end <= lo, A.shift_id == S.id))
    ids, spans = set(), defaultdict(list)
    for sid, _, supervisor, a, b in db.execute(seats.where(A.person_id.in_(list(needs)), A.supervisor_person_id.is_not(None))):
        ids.add(sid)
        spans[supervisor].append((aware(a), aware(b)))
    spans = {pid: merged_windows(rows) for pid, rows in spans.items()}
    if spans:
        for sid, pid, _, a, b in db.execute(seats.where(A.person_id.in_(list(spans)))):
            last = bisect_left(spans[pid], (aware(b),)) - 1
            if last >= 0 and spans[pid][last][1] > aware(a):
                ids.add(sid)
    ordered = sorted(ids)
    rows = [row for k in range(0, len(ordered), 1000)
            for row in shift_records(db, db.scalars(select(S).where(S.id.in_(ordered[k:k + 1000]))))]
    by_workspace = defaultdict(list)
    for row in rows:
        by_workspace[row['workspace_id']].append(row)
    frozen_ids = {wid for wid, held in by_workspace.items() if any(
        (row.get('series_snapshot') or {}).get('definition', {}).get(key)
        for row in held for key in ('usual_assignees_fixed', 'close_when_all_usual_unavailable'))}
    from types import SimpleNamespace
    publication_ids = [p.id for p in publications if p.workspace_id in frozen_ids]
    evidence = dict(db.execute(select(m.Publication.workspace_id, m.Publication.snapshot['shifts']).where(
        m.Publication.id.in_(publication_ids))).all()) if publication_ids else {}
    history = sorted((row for wid, held in by_workspace.items()
                      for row in (frozen_series_states(held, SimpleNamespace(snapshot={'shifts': evidence.get(wid) or []}))
                                  if wid in frozen_ids else held)),
                     key=itemgetter('start', 'id'))
    if memo is not None:
        memo[key] = [dict(row) for row in history]
    return history


def _event_occurrence_currency(rows):
    # Source revisions cover the audience, definitions and overrides. The clock can
    # change which recurring occurrences project, even within the same local date.
    return sorted((row.id, aware(row.start), aware(row.end)) for row in rows)


def prepared_event_currency_matches(db, currency, *, now=None):
    """Verify the clock-dependent occurrences in a captured snapshot window."""
    if not currency:
        return True
    from .services import events
    department_ids, lo, hi, recorded = currency
    return _event_occurrence_currency(events.blocking_occurrences(db, department_ids, lo, hi, now=now)) == recorded


def occurrences_unchanged_since(db, workspace, since, window):
    """True when the blocking occurrences a read projected over `window` at `since` are the ones projected now.

    Recurring occurrences that are not materialised follow the clock, and no revision counter moves when one ends.
    Projections drop occurrences only as the clock passes their end: equal sets hold at every instant between.
    """
    from datetime import datetime
    from .services import events
    lo, hi = (datetime.fromisoformat(value) for value in window)
    department_ids = snapshot_department_ids(db, db.get(m.Department, workspace.department_id).organisation_id)
    return ({row.id for row in events.blocking_occurrences(db, department_ids, lo, hi, now=since)}
            == {row.id for row in events.blocking_occurrences(db, department_ids, lo, hi)})


def _complete_draft_location_ancestry(locations, captured, live, referenced):
    # Complete newly booked places without promoting capacity-only rows to catalogue scope.
    for ident in referenced - captured.keys():
        parent = locations.get(ident, {}).get('parent_id')
        while parent and parent not in locations and parent in live:
            locations[parent] = live[parent]
            parent = live[parent].get('parent_id')


def _draft_catalogue_refs(db, workspace, *, window=None, own_shifts=None):
    if window is None and own_shifts is not None:
        return ({row['assignment_type_id'] for row in own_shifts}, {row['location_id'] for row in own_shifts},
                {ident for row in own_shifts for ident in row['service_ids']})
    own = select(m.Shift.id).where(m.Shift.workspace_id == workspace.id)
    if window is not None:
        lo, hi = window
        own = own.where(m.Shift.start < hi, m.Shift.end > lo)
    refs = db.execute(own.with_only_columns(m.Shift.assignment_type_id, m.Shift.location_id).distinct()).all()
    services = set(db.scalars(select(m.ShiftService.service_id)
        .where(m.ShiftService.shift_id.in_(own)).distinct())) if refs else set()
    return {row[0] for row in refs}, {row[1] for row in refs}, services


def booked_catalogue_row(key, live, saved, *, draft_capacity):
    # A draft keeps its captured places and services until Refresh and adds only rows the capture lacks.
    # Validity dates and capacity still bind live through the safety overlay. Duty types stay current:
    # their labels show live and their staffing limits bind at the strictest of capture and department.
    return saved if draft_capacity and saved and key in {"locations", "services"} else live


def checked_policy_shapes(policies, *, department_id=None):
    """Refuse uncheckable active rules before an assembler dereferences their bodies."""
    malformed = [row for row in policies if not isinstance(row.get('definition'), dict)
                 or not isinstance(row['definition'].get('rule'), dict)]
    if not malformed:
        return policies
    from .errors import require
    from packages.domain.rule_lines import redacted_other_department_issue
    from packages.domain.solver_rules import definition_issues

    issues, other_dept_damaged = [], False
    for row in malformed:
        if not (row['status'] == 'active' and row.get('active', True)):
            continue
        if department_id is None or row.get('department_id') in (None, department_id):
            issues.extend({**issue, 'rule_id': row['id'], 'rule_revision': row['revision']}
                          for issue in definition_issues(row.get('definition'), historical=True))
        else:
            other_dept_damaged = True
    if other_dept_damaged:
        issues.append(redacted_other_department_issue())
    require(not issues, 'SOLVER_RULE_INCOMPATIBLE', 'Resolve rule settings before checking this rota', 422, issues)
    return [row for row in policies if row not in malformed]


def _with_fact_overrides(facts, overrides):
    by_id = {row["id"]: row for row in overrides}
    replaced = {row.get("replaces_id") for row in by_id.values()}
    return [({**row, "status": "retired"} if row["id"] in replaced else row)
            for row in facts if row["id"] not in by_id] + list(by_id.values())


def has_overtime_offers(snapshot):
    # The worker checks whether offers need refreshing before solver compatibility
    # reports damaged frozen rules. Keep looking for offers in the other rows.
    for policy in snapshot.get("policies", ()):
        definition = policy.get("definition") if isinstance(policy, dict) else None
        rule = definition.get("rule") if isinstance(definition, dict) else None
        if isinstance(rule, dict) and (rule.get("kind") == "allocation_overtime" or rule.get("id") == "overtime_offers"):
            return True
    return False


def _refresh_workspace(result, workspace):
    result['workspace'] = record(workspace, exclude=('validation', 'review_snapshot'))
    if workspace.status == 'draft':
        result['_series_selection'] = json_value(workspace.series_selection)
    else:
        result.pop('_series_selection', None)


def _snapshot_context(db, workspace, *, operational=False, policy_overrides=None, fact_overrides=None,
                      current_scheduling=False, current_safety=False,
                      mandatory_rules=True, current_mandatory=False, current_openings=False,
                      shared_inputs=None, scope_interval_cache=None, rule_map_bindings=False,
                      current_goals=False, current_generation_defaults=False,
                      draft_inputs=None, draft_refs=None, reuse_catalogue=False, live_memberships=False,
                      coverage_window=None, keep_override_adjustments=False, explain_rules=False,
                      copy_inputs=True, published_qualifications=False, published_lists=None, preview_date_set_id=None):
    if current_goals:
        from .workspace_baselines import workspace_generation_context
        department, org, goal_defaults = workspace_generation_context(db, workspace, current_goals=True)
    elif current_scheduling:
        department, org = db.execute(select(m.Department, m.Organisation)
            .join(m.Organisation, m.Organisation.id == m.Department.organisation_id)
            .where(m.Department.id == workspace.department_id)).one()
    else:
        department = db.get(m.Department, workspace.department_id)
        org = db.get(m.Organisation, department.organisation_id)
    draft_rules = (draft_policy_hint(workspace, current_mandatory=current_mandatory)
                   if (mandatory_rules or current_mandatory) and not current_scheduling else {})
    current_mandatory = draft_rules.get('draft_policy_basis') == REVIEW_POLICY_BASIS
    baseline = None
    policies_captured = False
    projected_overrides = set()
    prospective_facts = todays_lists = None
    captured_locations, booked_clinics = {}, ()
    if shared_inputs is None and not current_scheduling:
        if coverage_window is None:
            shared_inputs = _fingerprint_shared_inputs(db, workspace)
        else:
            # A concurrent duty can start before the read window; cover triggers read its start-day facts.
            days = overlap_dates(*coverage_window, org.timezone)
            shared_inputs = _snapshot_inputs(db, org, rotation_period=days)
    live_inputs = shared_inputs
    if not current_scheduling:
        from .workspace_baselines import (CAPTURED_GENERATION_STATES, LIVE_VALIDITY_SOURCES,
                                          _OPENING_KEYS, _current_safety_inputs, follow_uncaptured_inputs,
                                          live_safety_inputs, moved_places, prospective_safety_policies, projection as baseline_projection)
        baseline, verified_inputs = draft_inputs or _verified_baseline(db, workspace)
        if baseline is not None:
            # Keep the verified payload memo immutable; overlay work receives
            # private top-level branch containers while json_value copies records.
            saved_inputs = _baseline_inputs_view(verified_inputs)
            if workspace.input_entries:
                # Step 3 of the draft read order: this draft's store entries. Entries are not filtered
                # here; the commands only write them for items in the draft's capture.
                from .services.workspace_inputs import apply_input_entries
                apply_input_entries(saved_inputs, workspace.input_entries, workspace.department_id)
            validity_baseline = {key: saved_inputs.get(key) or {} for key in LIVE_VALIDITY_SOURCES}
            draft_capacity = workspace.status in CAPTURED_GENERATION_STATES
            sources = baseline.included_sources or ()
            policies_captured = "rules" in sources and "policies" in verified_inputs
            if draft_capacity:
                live_inputs = _current_safety_inputs(db, workspace, org, live_inputs)
                follow_uncaptured_inputs(saved_inputs, live_inputs, sources)
                if preview_date_set_id is not None:
                    # Simulate refreshing just this entry before deriving rule scopes,
                    # quota windows and openings. Never alter the verified baseline.
                    saved_inputs['date_sets'] = {**saved_inputs.get('date_sets', {}),
                        preview_date_set_id: live_inputs['date_sets'][preview_date_set_id]}
                captured_locations = saved_inputs.get('locations') or {}
            # Drafts keep the captured department inputs even when callers prepared a live shared-input batch.
            # A draft may add a local duty after capture. Keep only the referenced
            # catalogue rows needed to interpret that local content. The captured
            # policy/configuration is the basis for the overlay below.
            type_ids, location_ids, service_ids = draft_refs or _draft_catalogue_refs(db, workspace, window=coverage_window)
            booked_clinics = service_ids
            if type_ids or location_ids:
                # Baselines freeze governed inputs, not only people already assigned in a draft.
                # The prepared phase payload already contains every organisation person.
                current_people = (live_inputs or {}).get('people') or {}
                people_ids = set(current_people)
                catalogue_inputs = {}
                can_reuse_live = reuse_catalogue or (live_inputs is not None and not _in_write_transaction(db))
                for key, cls, ids in (("types", m.AssignmentType, type_ids), ("locations", m.Location, location_ids),
                                      ("services", m.Service, service_ids)):
                    if not ids:
                        continue
                    acquired = (live_inputs or {}).get(key, {}) if can_reuse_live else {}
                    catalogue = {ident: acquired[ident] for ident in ids if ident in acquired}
                    if missing := ids - catalogue.keys():
                        catalogue.update({row.id: record(row) for row in db.scalars(select(cls).where(cls.id.in_(missing)))})
                    catalogue_inputs[key] = catalogue
                if people_ids and workspace.status not in {"draft", "submitted", "approved"}:
                    catalogue_inputs['people'] = {ident: json_value(row) for ident, row in current_people.items()}
                for key, ids in (("types", type_ids), ("locations", location_ids), ("services", service_ids), ("people", people_ids)):
                    saved = dict(saved_inputs.get(key) or {})
                    current = catalogue_inputs.get(key) or {}
                    for ident in ids & current.keys():
                        saved[ident] = booked_catalogue_row(key, current[ident], saved.get(ident, {}),
                                                           draft_capacity=draft_capacity)
                    saved_inputs[key] = saved
                shared_inputs = saved_inputs
            else:
                shared_inputs = saved_inputs
            if location_ids:
                # Booked places need their types for validation even when the baseline predates both.
                locations = saved_inputs['locations']
                location_types = saved_inputs.get('location_types') or {}
                referenced_types = {locations[ident]['location_type_id'] for ident in location_ids & locations.keys()}
                if missing_types := referenced_types - location_types.keys():
                    live_types = live_inputs.get('location_types', {})
                    saved_inputs['location_types'] = {
                        **location_types, **{ident: live_types[ident] for ident in missing_types & live_types.keys()},
                    }
            prospective = None
            if draft_capacity and policy_overrides:
                prospective, projected_overrides = prospective_safety_policies(
                    shared_inputs, live_inputs,
                    [row for row in policy_overrides if row['definition'].get('workspace_id') in (None, workspace.id)])
            if draft_capacity and fact_overrides:
                facts = live_inputs.get("scheduling_facts", shared_inputs.get("scheduling_facts", []))
                prospective_facts = _with_fact_overrides(facts, fact_overrides)
            shared_inputs = live_safety_inputs(db, workspace, shared_inputs, current=live_inputs,
                                              include_mandatory=bool(draft_rules), current_mandatory=current_mandatory,
                                              validity_baseline=validity_baseline,
                                              policies_captured=policies_captured, operational=operational,
                                              prospective_policies=prospective, prospective_facts=prospective_facts)
            todays_lists = shared_inputs.pop('_todays_lists', None)
            if draft_capacity:
                _complete_draft_location_ancestry(shared_inputs['locations'], captured_locations,
                                                  live_inputs['locations'], location_ids)
                if places := moved_places(shared_inputs, live_inputs, workspace.department_id):
                    shared_inputs['_duty_places'] = places
                shared_inputs['_captured_locations'] = captured_locations
                shared_inputs['_current_locations'] = live_inputs['locations']
                # New occurrences must pass the writer's current type checks even in an empty draft.
                # Keep only changed definitions, separate from captured scheduling and issued duty inputs.
                write_types = {}
                referenced = {s['assignment_type_id'] for s in shared_inputs.get('recurring_series', ())
                              if s['department_id'] == workspace.department_id and s['active'] and s.get('ends_on')}
                for ident in referenced:
                    live = live_inputs['types'].get(ident)
                    captured = shared_inputs['types'].get(ident)
                    if not captured or not live or live['department_id'] != workspace.department_id:
                        write_types[ident] = None
                    elif live['definition'] != captured['definition']:
                        write_types[ident] = {key: live[key] for key in ('revision', 'definition')}
                if write_types:
                    shared_inputs['_series_write_types'] = write_types
                if current_openings:
                    # Previews compare department openings. Publication also enforces the captured openings.
                    authority = '_preview_openings' if operational else '_current_openings'
                    shared_inputs[authority] = {key: live_inputs[key]
                        for key in (*_OPENING_KEYS, "locations", "services", "resource_pools")}
            if rule_map_bindings and workspace.status in {"draft", "submitted", "approved"}:
                from packages.domain.rule_lines import seeded_policies

                captured = seeded_policies(saved_inputs.get("policies") or [], saved_inputs.get("policy_seed_lines") or [])
                effective = live_safety_inputs(db, workspace, saved_inputs, current=live_inputs,
                    include_mandatory=True,
                    current_mandatory=draft_policy_hint(workspace).get('draft_policy_basis') == REVIEW_POLICY_BASIS,
                    validity_baseline=validity_baseline, policies_captured=policies_captured)["policies"]
                if captured != effective:
                    shared_inputs['_rule_map_policies'] = (captured, effective)
            if live_memberships and workspace.status == 'published':
                # Rank previews compare current cover under the issued rules.
                shared_inputs = {**shared_inputs, 'memberships': live_inputs['memberships']}
    # Overrides, tag expansion and evaluator caches must never change the inputs of another rota.
    if shared_inputs is not None:
        result = json_value(shared_inputs) if copy_inputs else _baseline_inputs_view(shared_inputs)
    else:
        result = prepared_snapshot_inputs(db, org)
    read_quality = {}
    result = DomainSnapshot(result, read_quality=read_quality)
    if draft_rules:
        result['_draft_policy_basis'] = draft_rules['draft_policy_basis']
        if baseline is None:
            # An older draft without a baseline already reads every department at its live revision.
            result['_live_safety_departments'] = list(result['departments'].values())
    if result['organisation']['id'] != org.id:
        raise ValueError('Snapshot inputs belong to another organisation')
    department_ids = result.pop('department_ids')
    if current_safety:
        # Also a department that did not exist yet when the rota was published: people can have a duty there now.
        department_ids = snapshot_department_ids(db, org.id)
    _refresh_workspace(result, workspace)
    result.update({"department": record(department), "operational": operational,
                   "quota_policy_limit": quota_policy_limit()})
    from .workspace_baselines import CAPTURED_GENERATION_STATES, frozen_department_settings, workspace_generation_defaults
    department_settings = result['department']
    if baseline is not None:
        frozen = frozen_department_settings(result, workspace.department_id, baseline.included_sources)
        department_settings = {**department_settings, **frozen}
        if workspace.status in CAPTURED_GENERATION_STATES:
            defaults = workspace_generation_defaults(db, workspace, department, frozen_settings=frozen)
            department_settings['generation_defaults'] = defaults
        elif current_generation_defaults:
            department_settings['generation_defaults'] = result['department']['generation_defaults']
        result["department"] = department_settings
        result["baseline"] = baseline_projection(baseline)
    elif current_goals:
        department_settings['generation_defaults'] = goal_defaults
    if scope_interval_cache is not None:
        result['_scope_interval_cache'] = scope_interval_cache
    # A published rota keeps the rules it was approved under: rules activated, changed or retired later
    # apply to drafts and future rotas, never retroactively.
    own_publication = None
    if workspace.status == "published":
        pub = db.scalar(select(m.Publication).where(m.Publication.workspace_id == workspace.id))
        if pub is not None:
            own_publication = pub
    result['policies'] = checked_policy_shapes(result['policies'], department_id=workspace.department_id)
    stored_policies = {p['id']: p for p in result['policies']}
    if baseline is not None and workspace.status in ('draft', 'submitted', 'approved'):
        # Explicit rota adjustments admit only their captured approved revision, leaving other frozen rules alone.
        admitted = {row['policy_id']: row['policy_revision'] for row in workspace.rule_adjustments or []
                    if row['policy_id'] not in stored_policies}
        if admitted:
            from .errors import require
            H = m.DefinitionHistory
            snapshots = [snapshot for snapshot in db.scalars(select(H.snapshot).where(
                H.department_id == workspace.department_id, H.kind == 'policy',
                tuple_(H.object_id, H.object_revision).in_(list(admitted.items()))).order_by(H.object_id))
                if snapshot.get('status') == 'active' and snapshot.get('approved_by')]
            require({snapshot['id'] for snapshot in snapshots} == set(admitted), 'BOUND_PREVIEW_CONTEXT',
                    'The approved rule version for this adjustment is unavailable', 409)
            result['policies'] += snapshots
    from packages.domain.fairness import SEMANTICS as fairness_semantics
    result['fairness_semantics'] = (own_publication.snapshot.get('fairness_semantics', 1)
        if own_publication and not current_scheduling else fairness_semantics)
    if own_publication and not current_scheduling:
        # D53 publications predating captured defaults used all-history; never reinterpret issued evidence.
        result['fairness_default_window'] = own_publication.snapshot.get('fairness_default_window', {'period': 'all_history'})
    kept = {}
    if own_publication and not current_scheduling:
        result['accounting_calendars'] = own_publication.snapshot.get('accounting_calendars', {})
        frozen_department = own_publication.snapshot.get('department') or {}
        calendar_id = frozen_department.get('operating_calendar_id')
        result['department']['operating_calendar_id'] = calendar_id
        if 'weekend_days' in frozen_department:
            result['department']['weekend_days'] = json_value(frozen_department['weekend_days'])
        if calendar_id:
            calendar = own_publication.snapshot.get('operating_calendars', {}).get(calendar_id)
            if calendar is None:
                result['operating_calendars'].pop(calendar_id, None)
            else:
                result['operating_calendars'][calendar_id] = json_value(calendar)
        from .services.date_sets import data as date_set_data
        result['date_sets'] = (own_publication.snapshot.get('date_sets')
                              if 'date_sets' in own_publication.snapshot
                              else date_set_data(db, department_ids, own_publication.created_at))
        result.update(scheduling_inputs(db, department_ids, own_publication.created_at))
        from .publication_rules import checked_rules
        kept = checked_rules(db, own_publication, result['source_bindings'])
        # A publication without a row, or a part of a row this release cannot read, is read as in force at that moment.
        if 'policies' not in kept:
            result["policies"] = policies_as_of(db, result["policies"] if baseline is not None else None,
                own_publication.created_at, department_ids=department_ids, bindings=result["source_bindings"])
        if 'exceptions' not in kept:
            result["exceptions"] = exceptions_as_of(db, result["exceptions"], own_publication)
        result.update({key: value for key, value in kept.items() if key != 'captured'})
        if 'leadership' in own_publication.snapshot:
            evidence = own_publication.snapshot['leadership']
            require_evidence = evidence.get('workspace_id') == workspace.id and evidence.get('format') == 1
            if not require_evidence:
                raise ValueError('Publication leadership evidence does not match this rota')
            result['type_lead_ownership'] = json_value(evidence['type_lead_ownership'])
            if 'policies' not in kept:
                result['policies'] = [p for p in result['policies'] if p['definition']['rule']['kind'] != 'team_lead_requirement'
                                      and p['definition']['rule'].get('id') != 'team_leads'] + json_value(evidence['policies'])

    overridden_ids = set()
    strict_goal_ids = set()
    if policy_overrides:
        from .errors import require
        replacements, replaced, simulated = {}, set(), set()
        current_policies = {p['id']: p for p in ((live_inputs or {}).get('policies') or result['policies'])}
        current_catalogues = defaultdict(list)
        for policy in current_policies.values():
            definition = policy.get('definition') if isinstance(policy, dict) else None
            rule = definition.get('rule') if isinstance(definition, dict) else None
            if isinstance(rule, dict) and rule.get('kind') == 'catalogue':
                current_catalogues[(policy['department_id'], rule['id'], rule.get('catalogue_version', 1))].append(policy)
        for value in policy_overrides:
            policy = value
            rule = policy.get('definition', {}).get('rule') or {}
            projected = policy['id'] in projected_overrides
            references = {pin['policy_id'] for line in rule.get('lines') or ()
                          for pin in (line.get('source_bindings') or {}).values()}
            strict_goal_ids.update(references)
            bound = rule.get('catalogue_version') == 2 and bool(references)
            if bound and policy.get('status') == 'active':
                available = {binding.get('data', binding)['source_policy_id'] for binding in result['source_bindings']}
                predecessors = set(policy['definition'].get('merged_ids') or []) | {policy['definition'].get('replaces_id')}
                if baseline is not None and not own_publication:
                    # Explicit previews need this catalogue's live lineage; unrelated rules stay captured.
                    related = current_catalogues[(policy['department_id'], rule['id'], rule['catalogue_version'])]
                    related_ids = {p['id'] for p in related}
                    from packages.contracts.schemas import NEVER_OVERRIDDEN, safety_rule
                    from packages.domain.rule_lines import _safety_number
                    captured_safety = []
                    safety_source_ids = {pin['policy_id'] for p in related
                        for line in p['definition']['rule'].get('lines') or []
                        for pin in (line.get('source_bindings') or {}).values()
                        if pin.get('primitive_kind') in NEVER_OVERRIDDEN}
                    for captured in result['policies']:
                        if projected or captured['id'] not in related_ids | safety_source_ids:
                            continue
                        definition = captured.get('definition') or {}
                        rule = definition.get('rule') or {}
                        if rule.get('kind') == 'catalogue':
                            lines = [line for line in rule.get('lines') or [] if _safety_number({
                                'catalogue_id': rule.get('id'),
                                'catalogue_version': rule.get('catalogue_version', 1),
                                'line': line,
                            })]
                            if not lines:
                                continue
                            preserved = json_value(captured)
                            preserved['definition'] = {**preserved['definition'],
                                'rule': {**preserved['definition']['rule'], 'lines': lines}}
                        elif safety_rule(definition):
                            preserved = json_value(captured)
                        else:
                            continue
                        preserved['id'] = str(uuid.uuid5(
                            uuid.NAMESPACE_URL,
                            f'fmuc:bound-preview:{workspace.id}:{captured["id"]}:{captured.get("revision", 1)}'))
                        preserved['_source_policy_id'] = captured['id']
                        captured_safety.append(preserved)
                    sources = references | {pin['policy_id'] for p in related
                        for line in p['definition']['rule'].get('lines') or []
                        for pin in (line.get('source_bindings') or {}).values()}
                    strict_goal_ids.update(sources)
                    if not projected:
                        result['policies'] = [p for p in result['policies'] if p['id'] not in related_ids]
                        result['policies'] += captured_safety + json_value(related)
                    result['source_bindings'] = [binding for binding in result['source_bindings']
                        if binding.get('data', binding)['source_policy_id'] not in sources] + json_value([
                            binding for binding in (live_inputs or {}).get('source_bindings', [])
                            if binding.get('data', binding)['source_policy_id'] in sources])
                    available = {binding.get('data', binding)['source_policy_id'] for binding in result['source_bindings']}
                    require(references <= available, 'BOUND_PREVIEW_CONTEXT',
                            'This bound target has no matching source context; check it on a current draft', 409)
                require(not own_publication or current_scheduling or
                        references <= available and (predecessors - {None}) <= {p['id'] for p in result['policies']},
                        'BOUND_PREVIEW_CONTEXT', 'This bound target has no matching publication context; check it on a current draft', 409)
                saved = current_policies.get(policy['id']) or stored_policies.get(policy['id'])
                if not projected and saved and saved['status'] == 'proposed':
                    policy = {**policy, 'revision': policy['revision'] + 1}
                    simulated.update(predecessors - {None})
            if policy.get('status') == 'active':
                predecessors = set(policy['definition'].get('merged_ids') or ()) | {policy['definition'].get('replaces_id')}
                predecessors.discard(None)
                strict_goal_ids.update(predecessors)
                if not projected:
                    replaced.update(predecessors)
            manifest = policy.get('definition', {}).get('legacy_lead_conversion')
            if manifest and policy.get('status') == 'active':
                from .services.leadership import ownership_id
                existing = {row['assignment_type_id'] for row in result['type_lead_ownership']}
                result['type_lead_ownership'] += [
                    {'id': ownership_id(policy['id'], source['type_id']), 'department_id': policy['department_id'],
                     'assignment_type_id': source['type_id'], 'source_type_revision': source['type_revision'],
                     'source_history_id': source['source_history_id'], 'source_lead_hash': source['lead_hash'],
                     'initial_policy_id': policy['id'], 'initial_line_id': source['destination_line_id'],
                     'effective_on': manifest['effective_on']}
                    for source in manifest['sources'] if source['type_id'] not in existing]
            if not projected:
                replacements[policy['id']] = policy
        overridden_ids = set(replacements) | projected_overrides
        strict_goal_ids.update(overridden_ids | replaced)
        result['policies'] = [({**p, 'status': 'retired', 'active': False,
                               'revision': p['revision'] + (p['id'] in simulated)} if p['id'] in replaced and p['status'] == 'active' else p)
                              for p in result['policies'] if p['id'] not in replacements] + list(replacements.values())
    if fact_overrides:
        strict_goal_ids.update(row["id"] for row in fact_overrides)
        strict_goal_ids.update(pin['policy_id'] for row in fact_overrides
                               for pin in ((row.get('data') or {}).get('line', {}).get('source_bindings') or {}).values())
        if prospective_facts is None:
            result["scheduling_facts"] = _with_fact_overrides(result["scheduling_facts"], fact_overrides)
    from packages.domain.rule_lines import bound_policies, without_other_department_unreadable
    # This rota's adjustments over the department rules (switch off, or another number). An overridden rule's are
    # dropped, unless the override is the same version coming back (a restore): its saved adjustments apply again.
    adjustments = [r for r in (workspace.rule_adjustments or [])
                   if keep_override_adjustments or r['policy_id'] not in overridden_ids]
    mixed_draft = policies_captured and workspace.status in CAPTURED_GENERATION_STATES
    if current_openings and not operational and workspace.status == 'approved':
        # The publish check: what it uses is what the publication keeps.
        from .publication_rules import checked_sources, moved_lists
        result['_checked_rules'] = {**checked_sources(result, captured=mixed_draft), 'lists': moved_lists(todays_lists, result, workspace.department_id)}

    switched_off = [r for r in adjustments if r['mode'] == 'off' and not r.get('line_id')]
    unresolved = {}

    def readable(policies):
        """(rules, the ids of those that lost a line): the rule map shows the lines a check can read and names the others.
        Every other read keeps the whole rule, and refuses it."""
        if not rule_map_bindings:
            return policies, ()
        from packages.domain.rule_lines import without_unresolved_lines
        from packages.domain.rule_map import adjusted_rules
        own = {p.get('_source_policy_id', p['id']): p for p in policies
               if p['department_id'] == workspace.department_id
               and (p.get('definition') or {}).get('workspace_id') in (None, workspace.id)}
        policies, found = without_unresolved_lines(policies)
        unresolved.update(
            ((ref['rule_id'], ref['line_id']), {**ref, 'department_id': workspace.department_id})
            for ref in found
            if (policy := own.get(ref['rule_id'])) is not None
            and adjusted_rules(policy, switched_off) is not None)
        return policies, {ref['rule_id'] for ref in found}

    def resolve(policies, quality, context=result):
        policies = checked_policy_shapes(policies, department_id=workspace.department_id)
        policies = without_other_department_unreadable(policies, workspace.department_id)
        policies, broken = readable(policies)
        policies = bound_policies(policies, context, read_quality=quality,
                                  match_goal_sources=mixed_draft or kept.get('captured', False),
                                  strict_goal_ids=strict_goal_ids)
        if adjustments:
            from .services.planning import adjusted_rules
            # A changed number cannot be placed in a rule whose lines are not all there.
            policies = [q for p in policies if (q := adjusted_rules(
                p, switched_off if p.get('_source_policy_id', p['id']) in broken else adjustments)) is not None]
        # Rules added for one rota apply to that rota only.
        return [p for p in policies if (p.get("definition") or {}).get("workspace_id") in (None, workspace.id)]

    if '_rule_map_policies' in result:
        result['_rule_map_policies'] = [resolve(policies, {}) for policies in result['_rule_map_policies']]
    original_policies = result["policies"]
    result["policies"] = resolve(original_policies, read_quality)
    if unresolved:
        result['_unresolved_lines'] = list(unresolved.values())
    result["_catalogue_v2_materialized"] = True
    if todays_lists is not None:
        from .workspace_baselines import bind_todays_lists
        bind_todays_lists(result, todays_lists)
    if workspace.status in ('published', 'superseded') and not current_scheduling:
        from .publication_rules import bind_checked_lists, bind_issued_places, bind_present_places
        if own_publication:
            snapshot = own_publication.snapshot
            issued, checked = snapshot, (snapshot.get('fairness_qualification') or {}).get('checked_lists')
        else:
            stored = m.Publication.snapshot
            locations, pools, checked = db.execute(select(
                stored['locations'], stored['resource_pools'], stored['fairness_qualification']['checked_lists'])
                .where(m.Publication.workspace_id == workspace.id)).one_or_none() or (None, None, None)
            issued = {'locations': locations, 'resource_pools': pools}
        if not operational:
            bind_issued_places(result, issued, live_inputs if baseline is not None else dict(result))
        elif baseline is not None:
            bind_present_places(result, live_inputs['locations'])
        if published_qualifications and own_publication:
            fq = own_publication.snapshot.get('fairness_qualification') or {}
            for key in FAIRNESS_QUALIFICATION_KEYS:
                if key in fq:
                    result[key] = json_value(fq[key])
        if published_lists is not None:
            from .workspace_baselines import bind_todays_lists
            bind_todays_lists(result, published_lists)
            list_inputs = published_lists[0]
            if list_inputs and any(row.get('_current_safety_scope') for row in result['policies']):
                result.setdefault('_current_safety_scope_inputs', list_inputs)
            result.update({duty: list_inputs[kind] for duty, kind in (
                ('_duty_categories', 'categories'), ('_duty_capabilities', 'capabilities'), ('_duty_programmes', 'programmes'))
                if kind in list_inputs})
        else:
            bind_checked_lists(result, checked, operational=operational, clinics=booked_clinics, live=live_inputs)
    if explain_rules:
        current_tags = (live_inputs or {}).get('tags') or {}
        # Older captures omit tag ownership. Resolve it without taking the live name.
        result['_tag_label_owners'] = {ident: current_tags[ident]['department_id']
                                      for ident, tag in (result.get('tags') or {}).items()
                                      if 'department_id' not in tag and ident in current_tags}
        with_tags(result, explain=True)
    else:
        with_tags(result)
    if current_safety and own_publication:
        # Back in force today (restore_check): today's safety rules in place of those it was published with.
        from .workspace_baselines import with_safety_rules
        today = with_tags({'policies': resolve(live_inputs['policies'], {}, live_inputs), 'tags': live_inputs.get('tags'),
                           '_catalogue_v2_materialized': True})['policies']
        result['policies'] = with_safety_rules(result['policies'], today)
        result['type_lead_ownership'] = json_value(live_inputs.get('type_lead_ownership') or [])
    if workspace.status in CAPTURED_GENERATION_STATES and has_overtime_offers(result):
        from packages.domain.generation import overtime_authority
        if mixed_draft:
            # Captured obligations still bind. Read current adjusted rules separately for permission.
            live = resolve(live_inputs["policies"], {}, live_inputs)
            live = with_tags({"policies": live, "tags": live_inputs.get("tags"), "_catalogue_v2_materialized": True})
            authority, offers = overtime_authority(live, live_inputs, workspace.department_id, adjustments)
        else:
            scoped_originals = without_other_department_unreadable(original_policies, workspace.department_id)
            authority, offers = overtime_authority(result, {**result, "policies": readable(scoped_originals)[0]},
                                                  workspace.department_id, adjustments)
        result["_overtime_authority"] = authority
        result["_overtime_current_offers"] = offers
    candidate_policies = [p for p in result['policies'] if p['definition']['rule'].get('id') == 'companion_cover'
                          or p['definition']['rule'].get('when_conditions')]
    if candidate_policies:
        from packages.domain.conditions import active_rules
        if any(companion_role_trigger(p) for p in active_rules(candidate_policies, context=result)):
            result['staffing_role_bindings'] = (own_publication.snapshot.get('staffing_role_bindings', {})
                if own_publication and not current_scheduling else generation_role_bindings(db, workspace))
    return (result, department_settings, org, department_ids, own_publication, baseline,
            live_inputs, department, captured_locations)


def draft_rule_review_inputs(db, workspace, current):
    """Resolve the ordinary draft policy and catalogue basis without evaluating the rota."""
    return _snapshot_context(db, workspace, shared_inputs=current, reuse_catalogue=True)[0]


def _edit_snapshot_context(db, workspace, sources, options, own_shifts=None):
    if 'shared_inputs' not in sources:
        sources['shared_inputs'] = _fingerprint_shared_inputs(db, workspace)
    # A local session edit can advance the workspace revision without touching its baseline.
    if 'draft_inputs' not in sources:
        sources['draft_inputs'] = _verified_baseline(db, workspace)
    draft = sources['draft_inputs']
    if draft[0] is not None:
        refs = (sources['draft_refs'] if own_shifts is None and 'draft_refs' in sources
                else _draft_catalogue_refs(db, workspace, own_shifts=own_shifts))
    else:
        refs = None
    refs_key = tuple(frozenset(ids) for ids in refs) if refs is not None else None
    key = (refs_key, options['operational'], options['mandatory_rules'], options['current_mandatory'],
           options['live_memberships'], options['current_openings'], options['explain_rules'])
    held = sources.get('context')
    if held is not None and held[0] == key:
        cached_result, cached_settings = held[1]
        result = DomainSnapshot(_baseline_inputs_view(cached_result), read_quality=dict(cached_result.read_quality))
        _refresh_workspace(result, workspace)
        return result, dict(cached_settings), *held[2]
    result, department_settings, *context = _snapshot_context(
        db, workspace, **{**options, 'shared_inputs': sources['shared_inputs']},
        draft_inputs=draft, draft_refs=refs, reuse_catalogue=True, copy_inputs=False)
    sources['context'] = key, (result, department_settings), context
    copied = DomainSnapshot(_baseline_inputs_view(result), read_quality=dict(result.read_quality))
    return copied, dict(department_settings), *context


def _paired_request_evidence(db, department_id, availability, leave_types):
    """Verify current request decisions in one read. Never copy request contents into the solver."""
    from .services.leave_types import approved_leave_request
    A, R = m.Availability, m.RequestRecord
    ids = [row['id'] for row in availability if row.get('request_id') and row.get('department_id') == department_id
           and row.get('leave_type_id') in leave_types and row['kind'] == 'approved_leave']
    if not ids:
        return availability
    decision = approved_leave_request(department_id).where(
        R.unresolved.is_(False), R.effective_from.is_not_distinct_from(A.effective_from),
        R.effective_until.is_not_distinct_from(A.effective_until))
    approved = set(db.scalars(select(A.id).where(
        A.department_id == department_id, A.id.in_(ids), A.retracted.is_(False), A.status == 'approved',
        A.unresolved.is_(False), A.kind == 'approved_leave', A.counts_as_unavailable.is_(True), decision.exists())))
    return [{**row, 'verified_leave_request': True} if row['id'] in approved else row for row in availability]


def _snapshot_window_inputs(db, department_ids, people, lo, hi, availability_lo, sources, *, availability_hi=None):
    from .services import availability_patterns, events

    availability = {'availability': (m.Availability, m.Availability.person_id.in_(people)
        & (m.Availability.start < (availability_hi or hi)) & (m.Availability.end > availability_lo)
        & m.Availability.retracted.is_(False) & (m.Availability.status != 'retired')
        & (m.Availability.effective_until.is_(None) | (m.Availability.effective_until > availability_lo)))}
    key = (tuple(department_ids), tuple(people), lo, hi) if sources is not None else None
    held = sources.get('window') if sources is not None else None
    if held is not None and held[0] == key:
        _, common, bounded = held
        # A historical fairness goal can widen the leave query. Keep the original query
        # for each distinct bound while sharing patterns and events from the same read.
        if availability_lo not in bounded:
            bounded[availability_lo] = rows_many(db, availability)['availability']
        return {**common, 'availability': bounded[availability_lo]}
    values = rows_many(db, {**availability, 'patterns': availability_patterns.snapshot_source(department_ids, people),
                           **events.blocking_sources(department_ids, lo, hi)})
    if sources is not None:
        sources['window'] = key, values, {availability_lo: values['availability']}
    return values


def _attach_draft_context(db, workspace, result, quota_policies, include_external):
    """Bind the planned history and its revision evidence to the same quota horizon."""
    missing = set()
    hint = context_draft_hint(db, workspace, missing=missing)
    since = _quota_since(quota_policies, result['organisation']['timezone']) if hint else None
    result.update(_quota_context_hint(hint, since))
    if quota_policies and (missing or result.get('context_draft', {}).get('unresolved_before')
                           or hint and not include_external):
        result['quota_context']['complete'] = False


def _quota_since(policies, zone):
    # Unlike the padded neighbour read, the quota's actual left edge decides
    # whether earlier links can contribute. Retain the local date and offset.
    start, _ = _quota_window(None, None, policies, zone)
    return start.astimezone(ZoneInfo(zone)).isoformat() if start is not None else None


def _quota_window(lo, hi, policies, zone):
    from packages.domain.quotas import MAX_ROWS, quota_context_bounds
    for policy in policies[:MAX_ROWS]:
        try:
            a, b = quota_context_bounds(policy, zone)
        except ValueError:
            continue  # The evaluator emits the explicit ambiguous-time finding.
        lo = a if lo is None else min(lo, a)
        hi = b if hi is None else max(hi, b)
    return lo, hi


def line_trial_snapshot(before, workspace, policy, zone, current, *, planned_publication_intervals):
    """Share acquired duties for a plain line trial with an unchanged source window."""
    from packages.domain.conditions import active_rules
    from packages.domain.quotas import MAX_ROWS, MAX_SHIFTS, applicable_policies

    ident, definition = policy['id'], policy['definition']
    predecessors = (set(definition.get('merged_ids') or ()) | {definition.get('replaces_id')}) - {None, ident}
    if (definition['rule'].get('paired_windows')  # The earlier snapshot may not have verified the new request type.
            or any(before.get(key) for key in ('source_bindings', 'policy_seed_lines', 'scheduling_facts'))
            or any(line.get('source_bindings') for line in definition['rule'].get('lines', ()))
            or definition.get('legacy_lead_conversion')
            or definition.get('workspace_id') not in (None, workspace.id)
            or any(p['id'] in predecessors and p['status'] == 'active' for p in before['policies'])):
        return None
    if before.get('baseline'):
        from .workspace_baselines import prospective_safety_policies, reads_todays_lists
        if reads_todays_lists(before, current, policy) or prospective_safety_policies(before, current, [policy])[1]:
            return None  # A changed safety scope must use the same catalogue overlay as activation.
    previous = [p for p in before['policies'] if p['id'] == ident]
    after = DomainSnapshot(before, read_quality=dict(getattr(before, 'read_quality', {})))
    # The override replaces its whole policy, including any local adjustment on it.
    trial = with_tags({'tags': before.get('tags'), 'policies': [policy]})['policies'][0]
    after['policies'] = [p for p in before['policies'] if p['id'] != ident] + [trial]
    if any(p['definition']['rule']['kind'] in ('balance_goal', 'allocation_overtime')
           or 'staffing_role_bindings' not in before and companion_role_trigger(p)
           for p in active_rules([*previous, trial], context=after)):
        return None  # A changed rule can need history or dated role facts.
    quota = applicable_policies(after)
    window = snapshot_window(workspace, zone, padding_days=context_padding(after))
    lo, hi = _quota_window(*window, quota, zone)
    old_context = before.get('quota_context')
    if getattr(workspace, 'context_draft_id', None) and (quota or old_context):
        # A trial can extend the quota history without moving the padded window.
        # Rebuild from canonical links, including an unavailable direct source.
        return None
    if ((lo.isoformat(), hi.isoformat()) != (old_context['start'], old_context['end'])
            if old_context else (lo, hi) != snapshot_window(workspace, zone, padding_days=context_padding(before))):
        return None
    if _continuity_needs(after, lo, zone) != _continuity_needs(before, lo, zone):
        return None  # The changed line counts other earlier sessions than this read holds.
    if quota:
        if len(after['shifts']) > MAX_SHIFTS or (not old_context and len(after['shifts']) != len(after['focus_ids'])):
            return None  # The normal builder limits the acquisition and records publication sources.
        after['quota_context'] = {**(old_context or {}), 'start': lo.isoformat(), 'end': hi.isoformat(), 'complete': True,
                                  'limit_exceeded': len({p['id'] for p in quota}) > after['quota_policy_limit']
                                  or len(quota) > MAX_ROWS, 'publications': (old_context or {}).get('publications', []),
                                  'planned_publication_intervals': list(planned_publication_intervals)}
    else:
        after.pop('quota_context', None)
    after.pop('fingerprint', None)
    after.pop('input_manifest', None)
    return after


def _external_place_evidence(db, publications, external):
    owners = {shift['workspace_id'] for shift in external}
    publication_ids = [pub.id for pub in publications if pub.workspace_id in owners]
    P = m.Publication
    if not publication_ids:
        return {}
    return {wid: {'locations': places or {}, 'place_capacity': capacity or {}}
            for wid, places, capacity in db.execute(select(
                P.workspace_id, P.snapshot['locations'], P.snapshot['place_capacity']
            ).where(P.id.in_(publication_ids)))}


def _checked_place_capacity(shifts, captured, live, issued):
    """Count both captured and issued occupancy for neighbours; use live only when neither is known."""
    from packages.domain.validation import ancestor_ids, capacity_limit

    walks, duties, limits = {}, {}, {}

    def resources(places, location):
        key = (id(places), location)
        if key not in walks:
            walks[key] = [ident for ident in ancestor_ids({'locations': places}, location) if ident in places]
        return walks[key]

    for shift in shifts:
        location = shift['location_id']
        checked = issued.get(shift['workspace_id'])
        checked_chain = ()
        if checked:
            membership = checked['place_capacity'].get('duties', {}).get(shift['id'])
            if membership and membership['location_id'] == location:
                checked_chain = membership['resources']
            else:
                checked_chain = resources(checked['locations'], location)
        chain = list(dict.fromkeys([*resources(captured, location), *checked_chain])) or resources(live, location)
        if chain:
            duties[shift['id']] = {'location_id': location, 'resources': chain}
        for ident in chain:
            if ident in captured:
                limits[ident] = captured[ident]['capacity']
            else:
                limit = capacity_limit(checked, ident) if checked_chain else live[ident]['capacity']
                limits[ident] = min(limits.get(ident, limit), limit)
    return {'duties': duties, 'limits': limits}


def _current_place_capacity(shifts, live, checked_capacity, *, focus_ids):
    """Live room and parent-area capacities for Submit, Approve and Publish, only when tighter or re-parented."""
    from packages.domain.validation import ancestor_ids

    if not focus_ids or not live:
        return None
    walks = {}

    def resources(location):
        if location not in walks:
            walks[location] = [ident for ident in ancestor_ids({'locations': live}, location) if ident in live]
        return walks[location]

    live_chains = {shift['id']: resources(shift['location_id']) for shift in shifts}
    own_live_resources = {ident for shift in shifts if shift['id'] in focus_ids for ident in live_chains[shift['id']]}
    if not own_live_resources:
        return None
    checked_duties = (checked_capacity or {}).get('duties', {})
    checked_limits = (checked_capacity or {}).get('limits', {})
    changed = (
        any(live[ident]['capacity'] < checked_limits[ident] for ident in own_live_resources if ident in checked_limits)
        or any(ident in own_live_resources and ident not in checked_duties.get(shift['id'], {}).get('resources', ())
               for shift in shifts for ident in live_chains[shift['id']])
    )
    if not changed:
        return None
    named_ids = own_live_resources | {shift['location_id'] for shift in shifts if shift['location_id'] in live}
    return {
        'duties': {shift['id']: {'location_id': shift['location_id'], 'resources': live_chains[shift['id']]}
                   for shift in shifts if live_chains[shift['id']]},
        'limits': {ident: live[ident]['capacity'] for ident in sorted(own_live_resources)},
        'names': {ident: live[ident].get('name') or ident for ident in sorted(named_ids)},
    }


def _own_snapshot_shifts(db, workspace, *, window=None):
    if window is not None:
        return workspace_shifts(db, workspace.id, window=window)
    edited = db.info.get('_prepared_shift_edit')
    return edited[1] if edited is not None and edited[0] == workspace.id else workspace_shifts(db, workspace.id)


def _gather_snapshot(db, workspace, operational: bool = False, policy_overrides: list[dict] | None = None, *, wish_debt_cap: float | None = None,
                    lead_balance: str | None = None, fact_overrides: list[dict] | None = None,
                    current_scheduling: bool = False, current_safety: bool = False,
                    mandatory_rules: bool = True, current_mandatory: bool = False,
                    current_openings: bool = False, current_place_capacity: bool = False,
                    current_goals: bool = False, current_generation_defaults: bool = False,
                    own_shifts: list[dict] | None = None, complete_own_shifts: bool = False,
                    context_shifts: dict[str, dict] | None = None,
                    external_snapshot: dict | None = None, shared_inputs: dict | None = None,
                    scope_interval_cache: dict | None = None, include_fairness: bool = True,
                    include_objectives: bool = True, include_fairness_history: bool = True,
                    rule_map_bindings: bool = False, include_manifest: bool = True,
                    include_manifest_sources: bool = True,
                    fairness_goals_out: list[dict] | None = None,
                    planned_publication_intervals_out: list[tuple[str, str]] | None = None,
                    _event_currency=None, _edit_sources=None,
                    _event_now=None, live_memberships: bool = False, coverage_window=None,
                    keep_override_adjustments: bool = False, explain_rules: bool = False,
                    include_external: bool = True, cache_preview_base: bool = False,
                    published_qualifications: bool = False, published_lists=None, preview_date_set_id=None) -> dict:
    current_scheduling = current_scheduling or current_goals
    if preview_date_set_id is not None and (not operational or current_scheduling or _edit_sources is not None):
        raise ValueError('A date-set preview requires an independent operational snapshot')
    # Opt-in preview base caching only applies to unedited, unmodified default draft snapshots.
    can_cache_preview = (
        cache_preview_base
        and own_shifts is None
        and coverage_window is None
        and context_shifts is None
        and external_snapshot is None
        and not operational
        and policy_overrides is None
        and fact_overrides is None
        and not current_scheduling
        and not current_safety
        and mandatory_rules
        and not current_mandatory
        and not current_openings
        and not current_place_capacity
        and not current_goals
        and not current_generation_defaults
        and not live_memberships
        and not keep_override_adjustments
        and not explain_rules
        and include_external
        and wish_debt_cap is None
        and lead_balance is None
        and not rule_map_bindings
        and _event_now is None
        and not published_qualifications
        and published_lists is None
        and workspace.status == 'draft'
        and workspace.archived_at is None
        and not workspace.base_publication_id
        and not _in_write_transaction(db)
    )
    if can_cache_preview and shared_inputs is None and _edit_sources is None:
        shared_inputs = _fingerprint_shared_inputs(db, workspace)
    options = dict(operational=operational, policy_overrides=policy_overrides, fact_overrides=fact_overrides,
                   current_scheduling=current_scheduling, current_safety=current_safety, mandatory_rules=mandatory_rules,
                   current_mandatory=current_mandatory, current_openings=current_openings, shared_inputs=shared_inputs,
                   scope_interval_cache=scope_interval_cache, rule_map_bindings=rule_map_bindings,
                   current_goals=current_goals, current_generation_defaults=current_generation_defaults,
                   live_memberships=live_memberships, coverage_window=coverage_window,
                   keep_override_adjustments=keep_override_adjustments, explain_rules=explain_rules,
                   published_qualifications=published_qualifications, published_lists=published_lists,
                   preview_date_set_id=preview_date_set_id)
    # A coverage read has its own catalogue references, rotations and availability bounds.
    # The edit memo describes the complete rota and cannot supply those windowed inputs.
    if coverage_window is not None:
        _edit_sources = None
    if _edit_sources is None:
        if own_shifts is None and not current_scheduling:
            own_shifts = _own_snapshot_shifts(db, workspace, window=coverage_window)
            complete_own_shifts = coverage_window is None
        # Every session of the rota (or coverage window) is already held, so its catalogue references need no second read.
        refs = (_draft_catalogue_refs(db, workspace, own_shifts=own_shifts)
                if own_shifts is not None and (complete_own_shifts or coverage_window is not None) else None)
        context = _snapshot_context(db, workspace, draft_refs=refs, **options)
    else:
        if own_shifts is None:
            own_shifts = _own_snapshot_shifts(db, workspace)
            complete_own_shifts = True
        context = _edit_snapshot_context(db, workspace, _edit_sources, options,
                                         own_shifts if complete_own_shifts else None)
    # The department row stays referenced for the whole snapshot; the identity map holds it only weakly.
    (result, department_settings, org, department_ids, own_publication, baseline,
     live_inputs, _department, captured_locations) = context
    read_quality = result.read_quality
    base_read_quality = dict(read_quality) if can_cache_preview else None
    lo, hi = coverage_window or snapshot_window(workspace, org.timezone, padding_days=context_padding(result))
    from packages.domain.quotas import applicable_policies, MAX_SHIFTS, MAX_ROWS
    policy_limit = result["quota_policy_limit"]
    quota_policies = applicable_policies(result) if coverage_window is None else []
    if quota_policies:
        # A whole block, not just the neighbouring rest window, must be loaded.
        lo, hi = _quota_window(lo, hi, quota_policies, org.timezone)
        result["quota_context"] = {"start": lo.isoformat(), "end": hi.isoformat(),
                                   "complete": True, "limit_exceeded": len({p['id'] for p in quota_policies}) > policy_limit or len(quota_policies) > MAX_ROWS}
    if include_fairness:
        from .services.fairness import prepare_history_window
        prepare_history_window(db, result, archived=True)
    availability_lo = lo
    offer_start = workspace.starts_on
    if include_fairness:
        from packages.domain.conditions import active_rules
        from packages.domain.fairness import history_windows
        for policy in active_rules(result['policies'], overrides=False, context=result, read_quality=read_quality):
            rule = policy['definition']['rule']
            if rule['kind'] == 'balance_goal' and rule['metric'] in ('overtime_duties', 'overtime_hours'):
                for first, _ in history_windows(result, policy, preload=True).values():
                    availability_lo = min(availability_lo, local_midnight(first, org.timezone))
                    offer_start = min(offer_start, first)
    if has_overtime_offers(result) or any(f['kind'] == 'overtime_offer' for f in result.get('scheduling_facts', ())):
        from .services.overtime_availability import overtime_observations
        result['_overtime_observations'] = overtime_observations(
            db, workspace.department_id, result, offer_start, workspace.ends_on, workspace_id=workspace.id)
    from .services import availability_patterns, events
    absence_hi = hi
    if coverage_window is not None:
        from packages.domain.conditions import active_rules
        buffer = max((p['definition']['rule'].get('leave_buffer_days') or 0 for p in active_rules(result)), default=0)
        availability_lo -= timedelta(days=buffer)
        absence_hi += timedelta(days=buffer)
    preview_events = [] if (can_cache_preview and _event_currency is None) else _event_currency
    window_derived_key = (tuple(department_ids), tuple(result['people']), lo, hi, availability_lo, absence_hi, org.timezone)
    window_derived = (_edit_sources.get('window_derived') if _edit_sources is not None and _event_now is None else None)
    if (window_derived is not None and window_derived[0] == window_derived_key
            and (not window_derived[1][3] or prepared_event_currency_matches(db, window_derived[1][3]))):
        rot_leave, avail_rows, facts, cached_events = window_derived[1]
        result['rotation_leave_availability'] = list(rot_leave)
        result['availability'] = list(avail_rows)
        if preview_events is not None and cached_events:
            preview_events.extend(cached_events)
    else:
        window_inputs = _snapshot_window_inputs(db, department_ids, list(result['people']), lo, hi,
                                                availability_lo, _edit_sources,
                                                **({'availability_hi': absence_hi} if absence_hi != hi else {}))
        # Draft baselines freeze governed rules/configuration, but approved leave and
        # recorded absence remain current person facts and must be read at run time.
        result['rotation_leave_availability'] = [record(r, exclude=TYPED_LEAVE_TEXT)
                                                 for r in window_inputs['availability']]
        result['availability'] = [row for row in result['rotation_leave_availability']
                                  if row['counts_as_unavailable'] or row.get('unresolved')
                                  or row.get('status') == 'unresolved']
        # Approved weekly patterns count as ordinary unavailability for the same window.
        weekly = availability_patterns.expand(db, department_ids, list(result["people"]), availability_lo, hi, org.timezone,
                                             acquired=window_inputs['patterns'])
        result["availability"] += weekly
        occurrences = None
        recorded_events = []
        if (preview_events is not None or _event_now is not None) and any(row.repeat for row in window_inputs['events']):
            occurrences = events.blocking_occurrences(db, department_ids, lo, hi, acquired=window_inputs, now=_event_now)
            if preview_events is not None:
                recorded_events = [department_ids, lo, hi, _event_occurrence_currency(occurrences)]
                preview_events.extend(recorded_events)
        facts = events.protected_facts(db, department_ids, list(result["people"]), lo, hi, org.timezone,
                                       acquired=window_inputs, occurrences=occurrences)
        if _edit_sources is not None and _event_now is None:
            _edit_sources['window_derived'] = (
                window_derived_key,
                (list(result['rotation_leave_availability']), list(result['availability']), list(facts), recorded_events),
            )
    paired_types = {pair['leave_type_id'] for p in quota_policies
                    if (pair := p['definition']['rule'].get('paired_windows'))}
    if paired_types:
        result['availability'] = _paired_request_evidence(db, workspace.department_id, result['availability'], paired_types)
    from packages.domain.rule_lines import fact_policy
    if facts:
        result["scheduling_facts"] = [*result["scheduling_facts"], *facts]
        result["policies"] = [*result["policies"], *(fact_policy(fact) for fact in facts)]
    # Staff wishes on the rota's days, each weighted by its share of the points budget and any catch-up for declined wishes.
    from .services.wishes import snapshot_wishes
    from .services.schedule import in_force_shifts
    from packages.contracts.schemas import GenerationOptions
    scoring = GenerationOptions.model_validate(department_settings.get('generation_defaults') or {}).scoring
    own = own_shifts if own_shifts is not None else _own_snapshot_shifts(db, workspace, window=coverage_window)
    raw_own_for_cache = list(own) if can_cache_preview else None
    if own_publication is not None and own_publication.effective_until:
        # A published rota partly replaced by a later one: only the days it is still in force.
        own = in_force_shifts(own_publication, own, org.timezone)
        result["workspace"]["ends_on"] = own_publication.effective_until.isoformat()
    def funded_wishes():
        return snapshot_wishes(db, [workspace.department_id], workspace,
                               own_publication.effective_until if own_publication is not None else None,
                               wish_debt_cap=wish_debt_cap, scoring_settings=scoring)
    if not include_objectives:
        result["wishes"] = []
    elif _edit_sources is None:
        result["wishes"] = funded_wishes()
    else:
        # A draft's sessions never fund a wish: only its dates, state and lineage choose them within one edit.
        key = (workspace.id, workspace.status, workspace.starts_on, workspace.ends_on, workspace.base_publication_id,
               workspace.replaces_publication_id, getattr(workspace, 'replacement_starts_on', None),
               own_publication.id if own_publication is not None else None, wish_debt_cap, scoring.model_dump_json())
        held = _edit_sources.get('wishes')
        if held is None or held[0] != key:
            held = _edit_sources['wishes'] = key, funded_wishes()
        result["wishes"] = held[1]
    result['wishes'] = [{key: value for key, value in wish.items() if key != 'outcome_reasons'}
                        for wish in result['wishes']]
    score_context = {}
    if include_objectives and wish_debt_cap is not None and wish_debt_cap != scoring.wish_debt_cap:
        wishes = snapshot_wishes(db, [workspace.department_id], workspace,
                                 own_publication.effective_until if own_publication is not None else None,
                                 scoring_settings=scoring)
        wishes = [{key: value for key, value in wish.items() if key != 'outcome_reasons'} for wish in wishes]
        if wishes != result["wishes"]:
            score_context["wishes"] = wishes
    result["focus_ids"] = [s["id"] for s in own]
    _attach_draft_context(db, workspace, result, quota_policies, include_external)
    if include_external:
        publications, external = _snapshot_external_schedule(
            db, workspace, department_ids, lo, hi, org.timezone, MAX_SHIFTS + 1 if quota_policies else None,
            external_snapshot, result, _edit_sources)
    else:
        publications, external = [], []
    earlier = [] if coverage_window is not None or not include_external else _continuity_history(
        db, workspace, department_ids, lo, org.timezone, result, _external_memo(db, external_snapshot, _edit_sources))
    if context_shifts is not None:
        from .errors import require
        context = result.get('context_draft')
        require(context is not None, 'INVALID_CONTEXT_DRAFT', 'Select the earlier draft as context first', 409)
        require(all(row['id'] in context_shifts for row in external if row['workspace_id'] == context['id']),
                'STALE_INPUTS', 'The proposal does not cover the current context inputs', 409)
        external = [context_shifts[row['id']] if row['workspace_id'] == context['id'] else row for row in external]
        result['context_draft'] = {**context, 'proposed': True}
        earlier = [context_shifts.get(row['id'], row) for row in earlier]
    if own_publication is not None:
        own = frozen_series_states(own, own_publication)
    published = {p.workspace_id: p for p in publications}
    by_workspace = {}
    for row in external:
        by_workspace.setdefault(row['workspace_id'], []).append(row)
    wanted = {workspace_id: {row['id'] for row in rows} for workspace_id, rows in by_workspace.items()
              if workspace_id in published and _follows_usual_assignees(rows)}
    if unread := [published[workspace_id] for workspace_id, ids in wanted.items()
                  if _series_states_unread(published[workspace_id], ids)]:
        _read_series_states(db, unread, set().union(*(wanted[row.workspace_id] for row in unread)))
    projected = {row['id']: row for workspace_id, rows in by_workspace.items()
                 for row in (frozen_series_states(rows, published[workspace_id]) if workspace_id in published else rows)}
    external = [projected[row['id']] for row in external]
    result["shifts"] = own + external
    if earlier:
        result['continuity_history'] = earlier
    if own_publication is not None and not current_scheduling:
        if issued_capacity := own_publication.snapshot.get('place_capacity'):
            result['place_capacity'] = json_value(issued_capacity)
    if baseline is not None:
        from .workspace_baselines import CAPTURED_GENERATION_STATES
        if workspace.status in CAPTURED_GENERATION_STATES:
            issued = _external_place_evidence(db, publications, external)
            result['place_capacity'] = _checked_place_capacity(result['shifts'], captured_locations,
                                                               live_inputs['locations'], issued)
            if current_place_capacity:
                if live_capacity := _current_place_capacity(
                    result['shifts'], live_inputs['locations'], result['place_capacity'],
                    focus_ids=set(result['focus_ids']),
                ):
                    result['_current_place_capacity'] = live_capacity
            if draft_safety := prepare_draft_type_safety(result, own):
                result["_draft_type_safety"] = draft_safety
        # Use issued type facts for neighbours so later edits cannot reinterpret their duties.
        missing_types = None
        for shift in [*external, *earlier]:
            type_id = shift['assignment_type_id']
            if type_id not in result['types'] and (missing_types is None or type_id not in missing_types):
                issued = shift.get('type_snapshot') or {}
                source = issued if issued.get('department_id') else live_inputs['types'][type_id]
                if missing_types is None:
                    missing_types = dict(result['types'])
                missing_types[type_id] = json_value(source)
        if missing_types is not None:
            result['types'] = missing_types
    if workspace.base_publication_id and workspace.status not in {'published', 'superseded'}:
        from .services.published_changes import staged_availability
        result['availability'] += staged_availability(db, workspace)
    # All snapshot consumers below are evaluation entry points (fairness, rule-map,
    # feasibility fingerprints, activation receipts and population checks).  Build
    # the person-row views once after every source list is final; keeping this index
    # on the immutable snapshot avoids a people x rows scan in conditions.
    # Resolver/trial snapshots opt in separately because they can mutate source rows.
    from packages.domain.validation import index_person_rows
    person_rows_memo = _edit_sources.get('person_rows_index') if _edit_sources is not None else None
    if (person_rows_memo is not None and not result['wishes']
            and person_rows_memo[0] == window_derived_key and person_rows_memo[1] == len(result['availability'])):
        result['_person_rows'] = person_rows_memo[2]
    else:
        indexed_rows = index_person_rows(result)
        result['_person_rows'] = indexed_rows
        if _edit_sources is not None and not result['wishes']:
            _edit_sources['person_rows_index'] = (window_derived_key, len(result['availability']), indexed_rows)
    if coverage_window is None:
        result = with_series_state(result)
    focus = set(result['focus_ids'])
    baseline = (publication_score_baseline(db, workspace,
        [row for row in result['shifts'] if row['id'] in focus], own_publication) if include_objectives else None)
    if baseline is not None:
        result['score_baseline'] = baseline
    # A line trial may add the first quota while reusing this schedule read.
    if quota_policies or planned_publication_intervals_out is not None:
        from .services.schedule import planned_publication_interval
        own_department = [p for p in publications if p.department_id == workspace.department_id]
        planned_intervals = [
            planned_publication_interval(p, workspace.starts_on if p.id == workspace.replaces_publication_id else None)
            for p in own_department]
        if context := result.get('context_draft'):
            planned_intervals.extend((row['starts_on'], row['ends_on'])
                                     for row in (context, *context.get('history', ())))
        if planned_publication_intervals_out is not None:
            planned_publication_intervals_out.extend(planned_intervals)
        if quota_policies:
            used = {row["workspace_id"] for row in external}
            result["quota_context"]["limit_exceeded"] |= len(result["shifts"]) > MAX_SHIFTS
            result["quota_context"]["publications"] = [
                {"publication_id": p.id, "sequence": p.sequence, "workspace_id": p.workspace_id}
                for p in own_department if p.workspace_id in used]
            result["quota_context"]["planned_publication_intervals"] = planned_intervals
    from .services.planning_population import applied_population
    if coverage_window is None and not rule_map_bindings:
        pop_key = workspace.id
        if _edit_sources is not None and 'applied_population' in _edit_sources and _edit_sources['applied_population'][0] == pop_key:
            population = _edit_sources['applied_population'][1]
        else:
            population = applied_population(db, workspace, result)
            if _edit_sources is not None:
                _edit_sources['applied_population'] = (pop_key, population)
    else:
        population = ...
    if population is not ...:
        result['applied_planning_population'] = population
    # Balance goals and duty alternation read each person's history from the fairness ledger (earlier publications).
    from packages.domain.fairness import balance_goals
    result["fairness_strengths"] = scoring.strengths.model_dump()
    result['generation_options'] = json_value(department_settings.get('generation_defaults') or {})
    goals = balance_goals(result) if include_fairness else []
    if fairness_goals_out is not None:
        fairness_goals_out.extend(goals)
    from packages.domain.patterns import duty_alternation_policies
    alternations = duty_alternation_policies(result) if include_fairness and include_fairness_history else []
    overtime_history_applied = False
    if (goals or alternations) and include_fairness_history:
        from .services.fairness import history
        if any(g['definition']['rule']['metric'] in ('overtime_duties', 'overtime_hours') for g in goals):
            result['scheduling_facts'] = _offer_history(db, result['scheduling_facts'],
                own_publication.created_at if own_publication and not current_scheduling else None)
            overtime_history_applied = True
        result["fairness_history"] = history(db, result, goals, alternations)
    if score_context:
        result["score_context"] = score_context
    manifest_components = {} if (can_cache_preview and include_manifest) else None
    if include_manifest:
        from packages.domain.input_manifest import manifest
        result['input_manifest'] = manifest(result, include_sources=include_manifest_sources,
            include_review=include_objectives and (current_mandatory or workspace.status in ('submitted', 'approved')),
            components_out=manifest_components)
        result['fingerprint'] = result['input_manifest']['token']
    if (can_cache_preview and raw_own_for_cache is not None and availability_lo == lo
            and offer_start == workspace.starts_on and baseline is None and not overtime_history_applied):
        ext_context = result.get('context_draft')
        ext_limit = MAX_SHIFTS + 1 if quota_policies else None
        ext_key = (workspace.id, workspace.base_publication_id, workspace.replaces_publication_id, workspace.starts_on,
                   tuple(department_ids), lo, hi, org.timezone, ext_limit,
                   snapshot_hash(ext_context) if ext_context else None)
        _store_preview_edit_base_from_snapshot(
            db, workspace, result, raw_own_for_cache,
            shared_inputs=shared_inputs if _edit_sources is None else _edit_sources.get('shared_inputs'),
            base_read_quality=base_read_quality,
            events=list(preview_events or ()),
            window_derived=(window_derived_key, (
                list(result['rotation_leave_availability']),
                list(result['availability']),
                list(facts),
                list(preview_events or ()),
            )),
            applied_population=population,
            empty_external_key=ext_key if (not publications and not external and not earlier) else None,
            manifest_components=manifest_components,
        )
    if not _in_write_transaction(db) and coverage_window is None and context_shifts is None:
        db.info.setdefault('read_projection_inputs', {})[('read_snapshot_meta', workspace.id)] = (
            lo, hi, workspace.content_revision, include_external)
    return result


@dataclass
class PreparedEdit:
    """What a session edit read before its save asked for the writer (planning.prepare_assignment_edit), or what a
    recurring-session expansion read in the preparation that wrote and rolled back its sessions."""
    data: dict | None  # the snapshot of the rota as the save would leave it; None until an expansion has written it
    own_shifts: list
    events: list
    unmoved: bool = True  # no input revision moved since; the save finds out under the writer
    holds: bool = False  # the save's own snapshot turned out to be ``data``
    options: dict = field(default_factory=lambda: ADMISSION_SNAPSHOT)  # what ``data`` was asked for with


ADMISSION_SNAPSHOT = {'include_fairness': False, 'include_objectives': False, 'include_manifest_sources': False}
# Named by a caller to save a read, never to change what a snapshot holds.
SNAPSHOT_READ_HINTS = {'_edit_sources', '_event_currency', 'external_snapshot', 'cache_preview_base'}


_PREVIEW_EDIT_BASE_CACHE: OrderedDict = OrderedDict()
_PREVIEW_EDIT_BASE_LOCK = Lock()
_PREVIEW_EDIT_BASE_LIMIT = 8
_FAIRNESS_OBJECTIVE_ONLY_KEYS = frozenset({
    'fairness_history_archived', 'fairness_default_window', 'fairness_history_start',
    'fairness_history', 'score_baseline', 'score_context',
})


def clear_preview_edit_base_cache():
    with _PREVIEW_EDIT_BASE_LOCK:
        _PREVIEW_EDIT_BASE_CACHE.clear()


def _in_write_transaction(db) -> bool:
    if getattr(db, 'new', None) or getattr(db, 'dirty', None) or getattr(db, 'deleted', None):
        return True
    info = getattr(db, 'info', None)
    if info and info.get('_snapshot_input_revisions'):
        return True
    if getattr(db, 'in_nested_transaction', None) and db.in_nested_transaction():
        return True
    bind = getattr(db, 'bind', None)
    if bind is not None and getattr(bind, 'info', None) and bind.info.get('rota_write') is not None:
        return True
    if hasattr(db, 'get_bind'):
        try:
            conn_bind = db.get_bind()
            if getattr(conn_bind, 'info', None) and conn_bind.info.get('rota_write') is not None:
                return True
        except Exception:
            return True
    return False


def _json_safe_stamp(value):
    if isinstance(value, datetime):
        return aware(value).isoformat()
    if isinstance(value, Mapping):
        return {k: _json_safe_stamp(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe_stamp(v) for v in value]
    return value


def _preview_edit_base_prefix(db, workspace):
    """Fast 0-SQL key prefix to short-circuit cold misses before running any guard SQL."""
    if (not hasattr(db, 'get_bind')
            or _in_write_transaction(db)
            or workspace.status != 'draft'
            or workspace.archived_at is not None
            or workspace.base_publication_id is not None):
        return None
    dept = db.get(m.Department, workspace.department_id)
    if dept is None:
        return None
    org = db.get(m.Organisation, dept.organisation_id)
    if org is None:
        return None
    bind = db.get_bind()
    engine = getattr(bind, 'engine', bind)
    engine_ref, pool_ref = ref(engine), ref(engine.pool)
    actor = db.info.get('workspace_actor')
    actor_scope = ((actor.identity_id, bool(actor.permits('coordinator') and not db.info.get('workspace_shared_only')))
                   if actor is not None else None)
    return (
        engine_ref,
        pool_ref,
        org.id,
        workspace.department_id,
        workspace.id,
        actor_scope,
        workspace.revision,
        workspace.content_revision,
        workspace.status,
        workspace.archived_at,
        (org.revision, org.input_revision, org.availability_revision,
         org.timezone, org.week_start, org.share_people_between_departments),
    )


def _preview_edit_base_key(db, workspace, stamp, *, prefix=None):
    """Complete fail-closed tenant/department/workspace/revision currency key for preview snapshot reuse."""
    if not currency_match(stamp, stamp):
        return None
    prefix = _preview_edit_base_prefix(db, workspace) if prefix is None else prefix
    if prefix is None:
        return None
    from sqlalchemy import String, union_all
    dept_ids = [row[0] for row in stamp['department_revisions']]
    # Single compact 4-branch union_all (1 scan per table instead of 12 scalar subqueries)
    # proves no out-of-band direct DB edits moved shifts, applied jobs, policies, or publications.
    S, J, P, Pub = m.Shift, m.Job, m.Policy, m.Publication
    guard_rows = tuple(sorted(db.execute(union_all(
        select(literal(0).label('k'), func.count(S.id).label('c'),
               func.coalesce(func.max(S.revision), 0).label('r'),
               cast(func.min(S.id), String).label('a'), cast(func.max(S.id), String).label('b'))
        .where(S.workspace_id == workspace.id),
        select(literal(1).label('k'), func.count(J.id).label('c'),
               func.coalesce(func.max(J.revision), 0).label('r'),
               literal('').label('a'), literal('').label('b'))
        .where(J.workspace_id == workspace.id, J.kind == 'generation', J.status == 'applied'),
        select(literal(2).label('k'), func.count(P.id).label('c'),
               func.coalesce(func.sum(P.revision), 0).label('r'),
               cast(func.max(P.revision), String).label('a'), literal('').label('b'))
        .where(P.department_id.in_(dept_ids), P.status.in_(('active', 'proposed'))),
        select(literal(3).label('k'), func.count(Pub.id).label('c'),
               func.coalesce(func.sum(Pub.revision), 0).label('r'),
               cast(func.max(Pub.revision), String).label('a'), literal('').label('b'))
        .where(Pub.department_id.in_(dept_ids)),
    )).all()))
    from packages.domain import quotas as _quotas
    quota_limits = _quotas.cache_limits(quota_policy_limit())
    return (
        *prefix,
        snapshot_hash(_json_safe_stamp(stamp)),
        guard_rows,
        quota_limits,
    )


def _store_preview_edit_base_from_snapshot(db, workspace, snapshot, raw_shifts, *, shared_inputs,
                                           base_read_quality, events, window_derived, applied_population,
                                           empty_external_key=None, manifest_components=None):
    from apps.api.db import overtime_offer_organisations, require_compatible_formats
    from apps.api.errors import Problem
    from apps.api.services.planner_tools import clock_projected_inputs
    if shared_inputs is None or _in_write_transaction(db):
        return
    try:
        require_compatible_formats(raw_shifts)
    except Problem:
        return
    stamp = preparation_stamp(db, workspace)
    key = _preview_edit_base_key(db, workspace, stamp)
    if key is None:
        return
    # Build an immutable ADMISSION_SNAPSHOT (include_fairness=False, include_objectives=False) copy
    # preserving exact key order of _gather_snapshot(..., include_fairness=False, include_objectives=False).
    base_dict = DomainSnapshot(read_quality=dict(base_read_quality or {}))
    had_wishes = bool(snapshot.get('wishes'))
    for k, v in snapshot.items():
        if k in _FAIRNESS_OBJECTIVE_ONLY_KEYS or k in ('input_manifest', 'fingerprint'):
            continue
        if k == 'wishes':
            base_dict['wishes'] = []
        elif k == '_person_rows' and had_wishes and isinstance(v, dict):
            base_dict['_person_rows'] = {**v, 'wishes': {}}
        else:
            base_dict[k] = v
    base_manifest = None
    base_content_component = None
    base_selection_sig = None
    if manifest_components and snapshot.get('input_manifest') is not None:
        from packages.domain.input_manifest import admission_manifest_from_full, selected_population
        derived = admission_manifest_from_full(snapshot['input_manifest'], manifest_components)
        if derived is not None:
            base_manifest = derived
            base_content_component = dict(manifest_components['content'])
            lo_s, hi_s, depts_s, people_s = selected_population(base_dict)
            base_selection_sig = (lo_s, hi_s, tuple(sorted(depts_s)), tuple(sorted(people_s)))
    draft_refs = _draft_catalogue_refs(db, workspace, own_shifts=raw_shifts)
    projected_own_by_id = {row['id']: row for row in base_dict['shifts'] if row.get('workspace_id') == workspace.id}
    has_recurring_blockers = clock_projected_inputs(db, workspace)
    has_overtime_offers = bool(overtime_offer_organisations(db, {workspace.department_id}))
    entry = {
        'raw_shifts': raw_shifts,
        'draft_refs': draft_refs,
        'base_snapshot': base_dict,
        'projected_own_by_id': projected_own_by_id,
        'shared_inputs': shared_inputs,
        'window_derived': window_derived,
        'applied_population': applied_population,
        'empty_external_key': empty_external_key,
        'events': events,
        'has_recurring_blockers': has_recurring_blockers,
        'has_overtime_offers': has_overtime_offers,
        'base_manifest': base_manifest,
        'base_content_component': base_content_component,
        'base_selection_sig': base_selection_sig,
    }
    with _PREVIEW_EDIT_BASE_LOCK:
        for old_key in [k for k in _PREVIEW_EDIT_BASE_CACHE if k[0]() is None or k[1]() is None]:
            _PREVIEW_EDIT_BASE_CACHE.pop(old_key, None)
        _PREVIEW_EDIT_BASE_CACHE[key] = entry
        _PREVIEW_EDIT_BASE_CACHE.move_to_end(key)
        while len(_PREVIEW_EDIT_BASE_CACHE) > _PREVIEW_EDIT_BASE_LIMIT:
            _PREVIEW_EDIT_BASE_CACHE.popitem(last=False)


def preview_edit_base(db, workspace, stamp):
    """Look up an immutable preview edit base matching exact tenant/workspace/input revisions and event currency."""
    prefix = _preview_edit_base_prefix(db, workspace)
    if prefix is None:
        return None
    # Short-circuit cold misses in O(cache_size) memory with 0 SQL before running the guard aggregate.
    with _PREVIEW_EDIT_BASE_LOCK:
        if not any(k[:len(prefix)] == prefix for k in _PREVIEW_EDIT_BASE_CACHE):
            return None
    key = _preview_edit_base_key(db, workspace, stamp, prefix=prefix)
    if key is None:
        return None
    with _PREVIEW_EDIT_BASE_LOCK:
        entry = _PREVIEW_EDIT_BASE_CACHE.get(key)
        if entry is not None:
            _PREVIEW_EDIT_BASE_CACHE.move_to_end(key)
    if entry is None:
        return None
    if not prepared_event_currency_matches(db, entry['events']):
        with _PREVIEW_EDIT_BASE_LOCK:
            _PREVIEW_EDIT_BASE_CACHE.pop(key, None)
        return None
    return entry


def prepared_edit_snapshot_from_base(workspace, entry, prior, edited, own_shifts, sources):
    """Build a fresh PreparedEdit from an immutable cached preview base without re-querying or mutating cached state."""
    from packages.domain.input_manifest import manifest, update_shift_manifest

    base = entry['base_snapshot']
    projected_prior = entry['projected_own_by_id'].get(prior['id'])
    if projected_prior is None or has_capacity_evidence(projected_prior):
        return None  # A capacity projection also depends on who is assigned: read it again.
    # Assignment-only edit leaves start, end, cancelled, series_snapshot, location, type, and services unchanged,
    # so any derived series state fields on this shift stay identical to projected_prior.
    projected_edited = {
        **edited,
        **{field: projected_prior[field] for field in SERIES_STATE_FIELDS if field in projected_prior},
    }
    data = DomainSnapshot(base, read_quality=dict(base.read_quality))
    data['shifts'] = [projected_edited if row['id'] == prior['id'] else row for row in base['shifts']]
    # Populate _edit_sources with read-only detached components so write_shift's own_shifts=[] check runs with 0 SQL.
    sources['shared_inputs'] = entry['shared_inputs']
    sources['window_derived'] = entry['window_derived']
    sources['applied_population'] = (workspace.id, entry['applied_population'])
    if entry.get('empty_external_key') is not None:
        sources['external'] = {entry['empty_external_key']: ([], [])}
    updated_manifest = (
        update_shift_manifest(entry['base_manifest'], entry['base_content_component'], data, projected_edited,
                              base_selection_sig=entry['base_selection_sig'], include_sources=False)
        if entry.get('base_manifest') is not None else None
    )
    if updated_manifest is None:
        updated_manifest = manifest(data, include_sources=False, include_review=False)
    data['input_manifest'] = updated_manifest
    data['fingerprint'] = updated_manifest['token']
    return PreparedEdit(data, own_shifts, list(entry['events']))


def _domain_snapshot(db, workspace, *args, **kwargs):
    """The snapshot a request decides on. A prepared edit's save takes the prepared one if it still is the rota's:
    unread while no input moved, or read again and equal."""
    if (read := db.info.get('_snapshot_events')) is not None:
        # A preview trial keeps the clock-dependent occurrences each of its snapshots read (planner_tools.preview).
        if kwargs.get('_event_currency') is None:
            kwargs['_event_currency'] = []
        read.append(kwargs['_event_currency'])
    prepared = (kwargs.get('_edit_sources') or {}).get('prepared')
    options = {key: value for key, value in kwargs.items() if key not in SNAPSHOT_READ_HINTS and value is not None}
    if prepared is not None and prepared.data is None and not args:
        prepared.own_shifts, prepared.options = _own_snapshot_shifts(db, workspace), options
        prepared.data = _gather_snapshot(db, workspace, **{**kwargs, '_event_currency': prepared.events,
                                                          'own_shifts': prepared.own_shifts, 'complete_own_shifts': True})
        return prepared.data
    if prepared is None or args or options != prepared.options:
        return _gather_snapshot(db, workspace, *args, **kwargs)
    data = _prepared_with_saved(db, workspace, prepared) if prepared.unmoved else None
    if data is None:
        data = _gather_snapshot(db, workspace, **kwargs, include_manifest=False)
        prepared.holds = _same_inputs(prepared.data, data)
        if prepared.holds:
            # A manifest follows from its snapshot, except for the two revisions it was read at.
            moved = {key: data['organisation'][key] for key in ('input_revision', 'availability_revision')}
            known = prepared.data['input_manifest']
            data['input_manifest'] = {**known, 'dirty_hint': {**known['dirty_hint'], **moved}}
        else:
            from packages.domain.input_manifest import manifest
            data['input_manifest'] = manifest(data, include_sources=kwargs.get('include_manifest_sources', True))
        data['fingerprint'] = data['input_manifest']['token']
        return data
    prepared.holds = True
    return data


def prepared_edit_snapshot(db, workspace, own_shifts, sources):
    """The admission snapshot of a session edit before its save, from ``own_shifts`` as the save would leave them.

    It fills ``sources``, the memo every snapshot of one edit shares."""
    events = []
    data = _gather_snapshot(db, workspace, own_shifts=own_shifts, complete_own_shifts=True, _edit_sources=sources,
                            _event_currency=events, **ADMISSION_SNAPSHOT)
    return PreparedEdit(data, own_shifts, events)


def _without_write_times(row):
    """A session without the moments it and its bookings were written, which no rule reads."""
    return {**row, 'created_at': None,
            'participants': [{key: value for key, value in p.items() if key not in ('created_at', 'source_at')}
                             for p in row['participants']]}


def _prepared_with_saved(db, workspace, prepared):
    """The prepared snapshot with the saved bookings, or None if the rota, a session or the clock is not as prepared."""
    data, saved = prepared.data, _own_snapshot_shifts(db, workspace)
    pairs = list(zip(prepared.own_shifts, saved))
    if (len(saved) != len(prepared.own_shifts) or data['workspace'] != record(workspace, exclude=('validation', 'review_snapshot'))
            or any(new is not old and _without_write_times(new) != _without_write_times(old) for old, new in pairs)
            or not prepared_event_currency_matches(db, prepared.events)):
        return None
    written = {new['id']: {key: new[key] for key in ('created_at', 'participants')} for old, new in pairs if new is not old}
    return DomainSnapshot({**data, 'shifts': [{**row, **written[row['id']]} if row['id'] in written else row
                                              for row in data['shifts']]}, read_quality=getattr(data, 'read_quality', None))


def _same_inputs(prepared, current):
    """Whether two snapshots of one edit are equal, value for value: only the organisation's revision counters, and the
    moment a booking was written, may differ. A check reads nothing else, so its verdict on one is its verdict on the
    other. ``input_manifest`` and ``fingerprint`` are left out because both follow from the rest: ``current`` has none yet,
    and gets the prepared ones, or its own, by this answer."""
    def comparable(data):
        organisation = {key: value for key, value in data['organisation'].items()
                        if key not in ('revision', 'input_revision', 'availability_revision')}
        return {**{key: value for key, value in data.items() if key not in ('input_manifest', 'fingerprint')},
                'organisation': organisation,
                'shifts': [_without_write_times(row) if row['id'] in focus else row for row in data['shifts']]}
    focus = set(current['focus_ids'])
    return comparable(prepared) == comparable(current)


def preparation_stamp(db, workspace):
    """Complete bounded source currency, checked again under the serialized writer."""
    from .services.planning import validation_stamp
    from packages.domain.input_manifest import digest, toolchain
    department = db.get(m.Department, workspace.department_id)
    organisation = db.get(m.Organisation, department.organisation_id)
    # Retain weak-identity-map parents for the entire pass.
    db.info.setdefault('_preparation_parents', {}).update({department.id: department, organisation.id: organisation})
    revisions = _org_department_revisions(db, organisation.id)
    db.info.setdefault('_snapshot_department_ids', {}).setdefault(organisation.id, [row[0] for row in revisions])
    stamp = {**currency_hint(db, workspace), 'validation_stamp': validation_stamp(db, workspace),
             'department_revisions': [list(row) for row in revisions],
             'toolchain': digest(toolchain(quota_policy_limit()))}
    if workspace.base_publication_id:
        stamp['change_list_revision'] = db.scalar(select(m.PublicationChangeList.revision).where(
            m.PublicationChangeList.publication_id == workspace.base_publication_id))
    return stamp


def _edit_snapshot_sources(db, state, workspace, workspace_record, stamp, options):
    if (state['kind'] not in {'shift.update', 'publication.change'} or workspace.status != 'draft'
            or options.get('shared_inputs') is not None or not currency_match(stamp, stamp)):
        return None
    # A session edit changes local rows and these workspace fields. Keep their complete stamp
    # on each replay view, and share its scheduling sources only inside this preparation transaction.
    local_fields = {'revision', 'content_revision', 'submitted_fingerprint', 'last_edited_by'}
    workspace_scope = {name: value for name, value in workspace_record.items() if name not in local_fields}
    # validation_stamp ends in the workspace revisions, status and archive time.
    source_stamp = {**stamp, 'content_revision': None,
                    **({'change_list_revision': None} if 'change_list_revision' in stamp else {}),
                    'validation_stamp': stamp['validation_stamp'][:-4]}
    scope = (db.get_transaction(), db.get_nested_transaction(), state['seed'], workspace_scope, source_stamp)
    held = db.info.get('_edit_snapshot_sources')
    if held is None or held[0] != scope:
        held = db.info['_edit_snapshot_sources'] = scope, {}
    return held[1]


def domain_snapshot(db, workspace, *args, edit_sources=None, _known_own_shifts=None, **kwargs):
    """Reuse detached preparation inputs only after checking current relational currency."""
    value = _domain_snapshot_cached(db, workspace, *args, edit_sources=edit_sources,
                                    _known_own_shifts=_known_own_shifts, **kwargs)
    if isinstance(value, dict):
        _seed_snapshot_privacy(db, value)
    return value


def _seed_snapshot_privacy(db, value):
    from .services.finding_privacy import seed_policy_cache
    seed_policy_cache(db, value.get('policies'))
    seed_policy_cache(db, value.get('scheduling_facts'))


def _domain_snapshot_cached(db, workspace, *args, edit_sources=None, _known_own_shifts=None,
                            cache_write=True, **kwargs):
    if edit_sources is not None:
        # A local session edit shares inputs only within the transaction that read them.
        db.flush()
        if _known_own_shifts is not None and 'own_shifts' not in kwargs:
            kwargs = {**kwargs, 'own_shifts': _known_own_shifts, 'complete_own_shifts': True}
        return _domain_snapshot(db, workspace, *args, _edit_sources=edit_sources, **kwargs)
    import pickle
    state = db.info.get('_planning_preparation')
    writer = db.connection().info.get('rota_write')
    supported = not args and all(key in {'shared_inputs', 'own_shifts', 'complete_own_shifts', 'mandatory_rules',
                                         'current_mandatory', 'current_openings', 'current_place_capacity',
                                         'include_fairness', 'include_objectives', 'include_fairness_history',
                                         'include_manifest', 'include_manifest_sources', 'include_external'} or value is None
                                 for key, value in kwargs.items())
    prepared_kinds = {'shift.create', 'shift.update', 'workspace.undo', 'workspace.redo', 'job.create',
                      'publication.change', 'publication.change.undo'}
    if (supported and state and state.get('kind') in prepared_kinds
            and not db.info.get('_cold_publication_workspace')):
        db.flush()
        index = state['next_snapshot']
        state['next_snapshot'] += 1
        stamp = preparation_stamp(db, workspace)
        workspace_record = record(workspace, exclude=('validation', 'review_snapshot'))
        key = snapshot_hash({'workspace': workspace_record, 'options': kwargs, 'stamp': stamp})
        cached = state['prepared_snapshots'].get(index)
        resolved = currency_match(stamp, stamp)
        if cached and cached[0] == key and resolved:
            # Recurring occurrences follow the clock; a prepared graph is current only if they still match.
            resolved = prepared_event_currency_matches(db, cached[2])
        if state['kind'] == 'job.create':
            state['generation_snapshot_key'] = key if resolved or not state['replay'] else 'unresolved'
        # A graph is deserialized or serialized only while the request has time left (its transaction's deadline).
        budget = db.info.get('_check_budget') or (lambda: None)
        if cached and cached[0] == key and resolved:
            restored = state.get('restored_snapshots') or {}
            if index in restored:
                return restored.pop(index)
            budget()  # a retried replay finds this graph consumed by the attempt before it
            value = pickle.loads(cached[1])
            budget()
            return value
        if state['replay'] and state['kind'] in {'job.create', 'shift.create'}:
            # A new duty decides on current inputs: its checks refuse it below if what they read has changed.
            if _known_own_shifts is not None and 'own_shifts' not in kwargs:
                kwargs = {**kwargs, 'own_shifts': _known_own_shifts, 'complete_own_shifts': True}
            return _domain_snapshot(db, workspace, *args, **kwargs)
        from .errors import require
        require(not state['replay'], 'STALE_INPUTS',
                'The rota or its scheduling inputs changed during preparation; refresh and apply the edit again',
                409, {'recoverable': True})
        event_currency = []
        sources = _edit_snapshot_sources(db, state, workspace, workspace_record, stamp, kwargs)
        gather_kwargs = ({**kwargs, 'own_shifts': _known_own_shifts, 'complete_own_shifts': True}
                         if _known_own_shifts is not None and 'own_shifts' not in kwargs else kwargs)
        value = _domain_snapshot(db, workspace, *args, _event_currency=event_currency, _edit_sources=sources, **gather_kwargs)
        budget()
        serialized = pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL)
        budget()  # a graph serialized past the deadline is not kept
        state['prepared_snapshots'][index] = (key, serialized, event_currency)
        return value
    if _known_own_shifts is not None and 'own_shifts' not in kwargs:
        kwargs = {**kwargs, 'own_shifts': _known_own_shifts, 'complete_own_shifts': True}
    if not supported or not (writer or state and not state['replay']):
        return _domain_snapshot(db, workspace, *args, **kwargs)
    db.flush()
    if not cache_write and not state:
        # Single-use reads need no serialized copy. Preparation and replay still share their own snapshots.
        return _domain_snapshot(db, workspace, *args, **kwargs)
    key = snapshot_hash({'workspace': record(workspace, exclude=('validation', 'review_snapshot')), 'options': kwargs,
                         **context_draft_hint(db, workspace)})
    if state and not state['replay']:
        # Reuse across rollback rounds at the same check position. Later checks may
        # follow assignment writes that leave the workspace row unchanged.
        cache, epoch = state['snapshots'], state['next_check']
    else:
        cache, epoch = db.info.setdefault('write_domain_snapshots', {}), writer.get('snapshot_epoch', 0)
        # A new write epoch can never reuse an earlier snapshot. Drop its pickle
        # buffers immediately instead of retaining every full copy until commit.
        if cache and next(iter(cache))[0] != epoch:
            cache.clear()
    key = (epoch, key)
    if key not in cache:
        value = _domain_snapshot(db, workspace, *args, **kwargs)
        # Bytes are produced here only; preserve graph types/aliases without repeated Python deep copies.
        cache[key] = pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL)
        return value
    return pickle.loads(cache[key])


def issued_type_definition(shift):
    return (shift.get('type_snapshot') or {}).get('definition') or {}


def _publication_cover(data, department_id, shifts, person_ids, starts_on, ends_on, zone):
    from .services.published_changes import cover_comparison_policies
    from packages.domain.validation import LEAVE_BUFFER_KINDS, ancestor_ids, supervision_commitments, within_dates

    # A duty starting inside the rota can cross its last midnight.
    start = min([local_midnight(starts_on, zone), *(aware(sh['start']) for sh in shifts)])
    end = max([local_midnight(ends_on, zone), *(aware(sh['end']) for sh in shifts)])
    policies = cover_comparison_policies(data, department_id, shifts)
    references = json_strings((policies, [issued_type_definition(sh) for sh in shifts]))
    for source, key in (('memberships', 'category_id'), ('grants', 'capability_id'),
                        ('programme_memberships', 'programme_id'), ('rotations', 'cohort_id'),
                        ('rotations', 'rotation_type_id')):
        references.update(row[key] for row in data[source] if row['person_id'] in person_ids
                          and row.get(key) and within_dates(row, start, end, zone))
    safety = data.get('_current_safety_scope_inputs') or {}
    for cohorts in (data['cohorts'], safety.get('cohorts', {})):
        references.update(row['programme_id'] for ident, row in cohorts.items()
                          if ident in references and row['department_id'] == department_id)

    def scoped(rows, ids):
        return {ident: row for ident, row in rows.items()
                if ident in ids and row['department_id'] == department_id}

    authority = {key: scoped(data[key], references) for key in COVER_DUTY_AUTHORITY_KEYS if key in data}
    if authority.get('_duty_programmes') == scoped(data['programmes'], references):
        authority.pop('_duty_programmes', None)  # An earlier release takes the evidence only without a key it does not know.
    if safety and any((p['definition'].get('scope') or {}).get('_current_safety_scope') for p in policies):
        # The resolved cover lines already carry expanded tag selectors.
        scope = {key: scoped(safety[key], references) for key in (*COVER_CATALOGUE_KEYS, 'date_sets') if key in safety}
        if 'locations' in safety:
            location_ids = {ident for shift in shifts for ident in ancestor_ids(safety, shift['location_id'])}
            scope['locations'] = scoped(safety['locations'], location_ids)
        if '_safety_person_tags' in safety:
            scope['_safety_person_tags'] = {pid: row for pid, row in safety['_safety_person_tags'].items()
                                            if pid in person_ids}
        authority['_current_safety_scope_inputs'] = scope

    buffer_days = max((p['definition']['rule'].get('leave_buffer_days') or 0 for p in policies), default=0)
    # An overnight restriction can start on the previous local day. Its leave buffer also looks forward.
    tz = ZoneInfo(zone)
    first_day = start.astimezone(tz).date()
    after_last_day = (end - timedelta(microseconds=1)).astimezone(tz).date() + timedelta(days=1)
    buffer_start = local_midnight(first_day - timedelta(days=buffer_days + 1), zone)
    buffer_end = local_midnight(after_last_day + timedelta(days=buffer_days), zone)
    availability = []
    for row in data['availability']:
        if row['person_id'] not in person_ids:
            continue
        leave_buffer = bool(buffer_days and row.get('kind') in LEAVE_BUFFER_KINDS)
        lo, hi = (buffer_start, buffer_end) if leave_buffer else (start, end)
        a, b = max(lo, aware(row['start'])), min(hi, aware(row['end']))
        if a < b:
            availability.append({'id': row['id'], 'person_id': row['person_id'], 'start': a, 'end': b,
                                 'leave_buffer': leave_buffer})

    # Supervision checks overlap within duties. Only leave restrictions look outside this window.
    commitments = {}
    for pid, rows in supervision_commitments(data).items():
        if pid not in person_ids:
            continue
        clipped = [(sid, max(a, start), min(b, end)) for sid, a, b in rows if overlaps(a, b, start, end)]
        if clipped:
            commitments[pid] = clipped
    # Exceptions have local-day precision, including the final day of any overnight duty.
    first_on, after_last_on = first_day.isoformat(), after_last_day.isoformat()
    return {
        'format': COVER_EVIDENCE_FORMAT,
        **{key: scoped(data[key], references) for key in COVER_CATALOGUE_KEYS},
        'authority': authority,
        'people': {pid: {key: data['people'][pid].get(key) for key in ('id', 'active', 'inactive_from', 'tags')}
                   for pid in person_ids if pid in data['people']},
        'policies': policies,
        'commitments': commitments,
        'availability': availability,
        'exceptions': [{**{key: row[key] for key in ('id', 'person_id', 'status', 'policy_id', 'policy_revision')},
                        'starts_on': max(row['starts_on'], first_on), 'ends_on': min(row['ends_on'], after_last_on)}
                       for row in data['exceptions'] if row['person_id'] in person_ids
                       and row['department_id'] == department_id and row['status'] == 'approved'
                       and within_dates(row, start, end, zone)],
    }


def publication_snapshot(db, workspace, evaluation: dict | None = None, *, own_shifts: list[dict] | None = None,
                         data: dict | None = None) -> dict:
    from .auth import department_person
    result = {"workspace": record(workspace, exclude=("validation", "submitted_fingerprint")),
              "shifts": workspace_shifts(db, workspace.id) if own_shifts is None else own_shifts}
    org = db.get(m.Organisation, db.get(m.Department, workspace.department_id).organisation_id)
    result["timezone"] = org.timezone
    result['week_start'] = org.week_start
    from packages.domain.patterns import wish_days, wish_outcomes, wish_worked
    if data is None:
        data = domain_snapshot(db, workspace, own_shifts=own_shifts)
    from packages.domain.supervision_teams import with_duty_ranks
    result['shifts'] = with_duty_ranks(data, result['shifts'])
    if 'score_baseline' in data:
        result['score_baseline'] = json_value(data['score_baseline'])
    if 'staffing_role_bindings' in data:
        # Keep only the role facts the input manifest binds for this rota's population.
        from packages.domain.input_manifest import selected_population
        people = selected_population(data)[3]
        result['staffing_role_bindings'] = json_value({pid: rows for pid, rows in data['staffing_role_bindings'].items()
                                                       if pid in people})
    from packages.domain.fairness import SEMANTICS as fairness_semantics
    result['fairness_semantics'] = data.get('fairness_semantics', fairness_semantics)
    from packages.contracts.schemas import DEFAULT_FAIR_SHARE_WINDOW
    result['fairness_default_window'] = json_value(data.get('fairness_default_window', DEFAULT_FAIR_SHARE_WINDOW))
    result['fairness_history_start'] = data.get('fairness_history_start')
    # Frozen dated qualifications let future supervision shares read issued opportunities.
    result['fairness_qualification'] = json_value({key: data.get(key, []) for key in FAIRNESS_QUALIFICATION_KEYS})
    from packages.domain.validation import duty_places
    lists = (data.get('_checked_rules') or {}).get('lists')
    if places := duty_places(data, [row for row in data['shifts'] if row['workspace_id'] == workspace.id]):
        # The rooms and pools a duty type of this rota read otherwise than the draft had them; an earlier release ignores them.
        lists = {**(lists or {'lists': {}, 'moved': {}}), 'places': json_value(places)}
    if lists:
        result['fairness_qualification']['checked_lists'] = lists
    # Keep amendment comparison facts private with the frozen fairness evidence.
    person_ids = {p['person_id'] for shift in result['shifts'] for p in shift['participants']}
    result['fairness_qualification']['cover'] = json_value(_publication_cover(
        data, workspace.department_id, result['shifts'], person_ids, workspace.starts_on, workspace.ends_on, org.timezone))
    result['leadership'] = {'format': 1, 'workspace_id': workspace.id,
        'type_lead_ownership': json_value(data.get('type_lead_ownership', [])),
        'policies': json_value([p for p in data['policies'] if p['definition']['rule']['kind'] == 'team_lead_requirement'
            or p['definition']['rule'].get('id') == 'team_leads'])}
    result['department'] = {key: data['department'][key] for key in ('id', 'operating_calendar_id', 'weekend_days')}
    if evaluation is None:
        from packages.domain.validation import evaluate
        evaluation = evaluate(data)
    result['wishes'] = data['wishes']
    # Outcomes and their explanations must use the same final checked official-work context.
    worked = wish_worked(data)
    outcomes = wish_outcomes(data, worked)
    if result['wishes']:
        evaluated_days = {}
        for wish in result['wishes']:
            evaluated_days.setdefault(wish['person_id'], set()).update(wish_days(wish, data))
        # A later replacement trims the original official-work facts, never today's live context.
        result['wish_worked'] = {pid: {day.isoformat(): sorted(types)
                                      for day, types in worked.get(pid, {}).items() if day in days}
                                 for pid, days in evaluated_days.items()}
    receipt = (evaluation or {}).get('wish_receipt')
    if receipt is None:
        from packages.domain.wish_reasons import declined_wishes
        receipt = declined_wishes(data, evaluation)
    reasons = {row['wish_id']: row['reasons'] for row in receipt}
    result['wishes'] = [{**wish, 'outcome': 'granted' if outcomes[wish['id']][0] == 1 else
                        'declined' if outcomes[wish['id']][0] == 0 else 'partly',
                        'outcome_reasons': reasons.get(wish['id'], []) if outcomes[wish['id']][0] < 1 else []}
                       for wish in result['wishes']]
    result["availability_revision"] = org.availability_revision
    result["input_revision"] = org.input_revision
    result["people"] = {pid: {"id": pid, "display_name": name} for pid, name in db.execute(
        select(m.Person.id, m.Person.display_name).where(m.Person.id.in_(person_ids),
            department_person(org.id, workspace.department_id)))}
    # Keep issued evidence on the checked catalogue basis and scoped to this rota.
    from packages.domain.validation import ancestor_ids, place_capacity_inputs
    location_ids = {ident for shift in result['shifts'] for ident in ancestor_ids(data, shift['location_id'])}
    result['place_capacity'] = place_capacity_inputs(data, result['shifts'])
    service_ids = {ident for shift in result['shifts'] for ident in shift['service_ids']}
    pool_ids = {demand['resource_pool_id'] for shift in result['shifts']
                for demand in issued_type_definition(shift).get('resources', [])}
    for key, ids in (('locations', location_ids), ('services', service_ids), ('resource_pools', pool_ids)):
        result[key] = {ident: json_value(data[key][ident]) for ident in sorted(ids) if ident in data[key]}
    calendar_ids = {row['calendar_id'] for key in ('locations', 'services', 'resource_pools')
                    for row in result[key].values() if row.get('calendar_id')}
    if department_calendar_id := result['department']['operating_calendar_id']:
        calendar_ids.add(department_calendar_id)
    result['operating_calendars'] = {ident: json_value(data['operating_calendars'][ident])
                                     for ident in sorted(calendar_ids) if ident in data['operating_calendars']}
    from packages.domain.accounting_calendars import calendar_values
    calendars = {ident: json_value(calendar_values(row)) for ident, row in data.get('accounting_calendars', {}).items()
                 if row['department_id'] in (None, workspace.department_id)}
    if calendars:
        result['accounting_calendars'] = calendars
    result['date_sets'] = {ident: json_value(row) for ident, row in data['date_sets'].items()
                           if row['department_id'] == workspace.department_id}
    from packages.domain.fairness import offered_intervals
    from packages.domain.reports import METRIC_VERSION
    result["metric_version"] = METRIC_VERSION
    states = {row['id']: row for row in data['shifts']}
    result['shifts'] = [{**row, **issued_state(states[row['id']]),
                         'series_state_frozen': True} if 'closed' in states.get(row['id'], {}) else row for row in result['shifts']]
    result['overtime_offered_intervals'] = json_value(offered_intervals(
        {**data, 'scheduling_facts': _offer_history(db, data['scheduling_facts'])},
        workspace.starts_on, workspace.ends_on, person_ids))
    if evaluation.get("quota_report"):
        import copy
        result["quota_report"] = copy.deepcopy(evaluation["quota_report"])
        result["quota_report"]["source_state"] = workspace.status
    return result


def publication_closure_context(db, publication, snapshot):
    """Return a snapshot enriched with the publication's rules and organisation for absence-closure evaluation.

    Matches `domain_snapshot` / `_ledger_data` for published rotas (reading `PublicationRules` when present,
    falling back to `policies_as_of` at `publication.created_at`). Skips database reads when the snapshot has
    no inactive shifts or already carries `policies` with an `organisation` timezone.
    """
    from packages.domain.recurrence import _has_absence_closure_policies, inactive
    from packages.domain.time import timezone_of, week_start_of

    if not isinstance(snapshot, dict) or not any(inactive(shift) for shift in snapshot.get('shifts') or ()):
        return snapshot
    zone = timezone_of(snapshot)
    org = snapshot.get('organisation')
    org_dict = (
        org if isinstance(org, dict) and org.get('timezone') == zone
        else {**(org if isinstance(org, dict) else {}), 'timezone': zone, 'week_start': week_start_of(snapshot)}
    )
    if 'policies' in snapshot and snapshot['policies'] is not None:
        return snapshot if org_dict is org else {**snapshot, 'organisation': org_dict}
    if db is None or publication is None:
        return {**snapshot, 'organisation': org_dict}
    dept_id = publication.department_id
    sched = scheduling_inputs(db, [dept_id], publication.created_at)
    from .publication_rules import checked_rules
    kept = checked_rules(db, publication, sched['source_bindings'])
    policies = kept.get('policies')
    if policies is None:
        policies = policies_as_of(
            db, None, publication.created_at,
            department_ids=[dept_id], bindings=sched['source_bindings'],
        )
    workspace = snapshot.get('workspace')
    if isinstance(workspace, dict) and 'department_id' not in workspace:
        workspace = {**workspace, 'department_id': dept_id}
    result = {
        **snapshot,
        **sched,
        **{key: value for key, value in kept.items() if key != 'captured'},
        'policies': policies,
        'organisation': org_dict,
    }
    if workspace is not None:
        result['workspace'] = workspace
    if _has_absence_closure_policies(result):
        if 'types' not in result:
            result['types'] = {
                row.id: record(row)
                for row in db.scalars(select(m.AssignmentType).where(m.AssignmentType.department_id == dept_id))
            }
        if 'tags' not in result:
            result['tags'] = tag_data(db, [dept_id])
    return result
