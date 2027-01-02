"""Named accounting cadences. Writes use the audited, revision-checked command path."""
from sqlalchemy import or_, select

from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import Problem, require
from apps.api.serialization import record
from packages.contracts import schemas as s
from packages.domain.accounting_calendars import CadenceResolver, calendar_values
from .common import expected
from .organisation_settings import require_editor


def visible_clause(organisation_id, department_id):
    calendar = m.AccountingCalendar
    return (
        (calendar.organisation_id == organisation_id)
        & or_(calendar.department_id.is_(None), calendar.department_id == department_id)
    )


def visible(organisation_id, department_id):
    return select(m.AccountingCalendar).where(visible_clause(organisation_id, department_id))


def list_calendars(db, actor, offset, limit):
    calendar = m.AccountingCalendar
    return [record(row) for row in db.scalars(visible(actor.organisation_id, actor.department_id)
            .order_by(calendar.slug, calendar.effective_from, calendar.id).offset(offset).limit(limit))]


def resolve_effective_calendar(db, organisation_id, department_id, slug, day):
    rows = {row.id: record(row) for row in db.scalars(
        visible(organisation_id, department_id).where(m.AccountingCalendar.slug == slug))}
    try:
        resolver = CadenceResolver(calendar_values(row) for row in rows.values())
        selected = resolver.resolve_calendar_for_day(organisation_id, department_id, slug, day)
    except ValueError:
        require(False, 'NOT_FOUND', 'No accounting calendar in effect on this date', 404)
    return rows[selected.id]


def _new_calendar(actor, value: s.AccountingCalendarInput):
    """Both writers check scope and overlap before flushing."""
    return m.AccountingCalendar(organisation_id=actor.organisation_id, created_by=actor.identity_id,
                                updated_by=actor.identity_id, revision=1, **value.model_dump())


def command(db, actor, command):
    require_role(actor, 'admin')
    if command.kind == 'accounting_calendar.create':
        require(command.target_id is None and command.expected_revision is None, 'CALENDAR_CREATE_TARGET',
                'Create a calendar without a target or revision')
    value = s.AccountingCalendarInput.model_validate(command.payload)
    calendar = m.AccountingCalendar
    require(value.department_id in (None, actor.department_id), 'NOT_FOUND', 'Department not found', 404)
    if value.department_id is None:
        require_editor(db, actor)
    scope = visible(actor.organisation_id, value.department_id)
    if value.payroll_calendar_id:
        require(db.scalar(scope.where(calendar.id == value.payroll_calendar_id)) is not None,
                'NOT_FOUND', 'Payroll calendar not found', 404)
    updating = command.kind == 'accounting_calendar.update'
    if updating:
        row = db.scalar(scope.where(calendar.id == command.target_id,
                                    calendar.department_id == value.department_id).with_for_update())
        require(row is not None, 'NOT_FOUND', 'Calendar not found', 404)
        expected(row, command.expected_revision)
        require(row.slug == value.slug, 'CALENDAR_SLUG', 'Create a separate calendar for a new slug')
        require(row.id != value.payroll_calendar_id, 'CALENDAR_PAYROLL', 'Choose a different payroll calendar')
    else:
        row = _new_calendar(actor, value)

    overlap = scope.where(calendar.department_id == value.department_id, calendar.slug == value.slug,
                          calendar.id != row.id,
                          or_(calendar.effective_to.is_(None), calendar.effective_to > value.effective_from))
    if value.effective_to:
        overlap = overlap.where(calendar.effective_from < value.effective_to)
    require(db.scalar(overlap.limit(1)) is None, 'CALENDAR_OVERLAP',
            'Another calendar with this slug already covers these dates', 409)
    if updating:
        for key, field in value.model_dump().items():
            setattr(row, key, field)
        row.updated_by = actor.identity_id
        row.revision += 1
    db.add(row)
    db.flush()
    return {'record': record(row)}


def _quota_readings(copies):
    """Without workspace dates, active_rules joins maxima at every transition.

    Away from transitions a line can count from its own start. Recover that
    reading directly, even for open-ended rules, without scanning workspaces.
    """
    from packages.domain.conditions import read_alone

    for policy in copies:
        rule = policy['definition']['rule']
        if rule['kind'] != 'block_quota':
            continue
        yield policy
        if rule.get('window_alignment') == 'fixed' and not rule.get('window_anchor_on'):
            alone = read_alone(policy)
            if alone is not policy:
                yield alone


def quota_calendar_plan(policies, organisation, department_id, existing, context):
    """Plan from the same primitive copies that the solver reads, including converted sources."""
    from packages.domain.accounting_calendars import (
        legacy_quota_calendar, permanent_quota_calendars, quota_cadence_key,
    )
    from packages.domain.conditions import active_rules
    from packages.domain.input_manifest import digest
    from packages.domain.rule_lines import check_policy_envelope

    visible_rows = {row['id']: row for row in existing if row['organisation_id'] == organisation['id']
                    and row['department_id'] in (None, department_id)}
    occupied = {row['slug'] for row in visible_rows.values()}
    try:
        known = permanent_quota_calendars(visible_rows.values(), organisation['id'], department_id)
    except (TypeError, ValueError, KeyError):
        raise Problem(422, 'INVALID_CALENDAR', 'Invalid stored accounting calendar') from None
    for row in policies:
        require(row['department_id'] == department_id, 'NOT_FOUND', 'Rule not found', 404)
        try:
            check_policy_envelope(row)
            if row['status'] != 'active' or not row['active']:
                continue
            if row['definition']['rule']['kind'] != row['kind']:
                raise ValueError('Rule kind mismatch')
            if row['kind'] in ('block_quota', 'catalogue'):
                s.PolicyDefinition.model_validate(row['definition'], context={'historical': True})
        except (TypeError, ValueError, KeyError, AttributeError):
            raise Problem(422, 'INVALID_RULE_DEFINITION', f'Invalid definition for rule {row["id"]}') from None
    try:
        copies = active_rules(policies, context=context, department_id=department_id, counting=False)
    except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
        raise Problem(422, 'INVALID_RULE_DEFINITION', 'Cannot resolve department rules for calendar backfill') from None
    planned = {}
    for policy in _quota_readings(copies):
        require(policy['department_id'] == department_id, 'NOT_FOUND', 'Rule not found', 404)
        if ident := policy['definition']['rule'].get('accounting_calendar_id'):
            require(ident in visible_rows, 'NOT_FOUND', 'Calendar not found', 404)
            continue
        try:
            calendar = legacy_quota_calendar(policy, organisation)
            if calendar is None:
                continue
            key = quota_cadence_key(calendar)
            if key in known or key in planned:
                continue
            slug = 'quota-' + digest(key)
            require(slug not in occupied, 'CALENDAR_OVERLAP', 'A different calendar already uses this quota slug', 409)
            fixed = calendar.kind == 'fixed_cycle'
            label = (f'{calendar.cycle_days}-day quota from {calendar.anchor_on}' if fixed
                     else 'Weekly quota' if calendar.kind == 'weekly' else 'Monthly quota')
            planned[key] = s.AccountingCalendarInput(
                department_id=department_id, slug=slug, label=label, kind=calendar.kind,
                timezone=calendar.timezone, week_start=calendar.week_start,
                planning_cadence='custom' if fixed else calendar.kind, cycle_days=calendar.cycle_days,
                anchor_on=calendar.anchor_on, effective_from=calendar.effective_from)
            occupied.add(slug)
        except (TypeError, ValueError, KeyError, AttributeError):
            raise Problem(422, 'INVALID_QUOTA', f'Invalid quota for rule {policy["id"]}') from None
    return list(planned.values())


def backfill_quota_calendars(db, actor, *, apply, reason):
    """Called by the rule repair tool under its enabled-admin and serialized writer checks."""
    from apps.api import live
    from apps.api.snapshots import scheduling_rule_inputs
    from .audit_log import record_event
    from .common import history_many

    require_role(actor, 'admin')
    department = actor.department_id
    org = db.get(m.Organisation, actor.organisation_id)
    context = scheduling_rule_inputs(db, [department])
    rows = [row for row in context['policies'] if not row.get('org_floor')]
    existing = [record(row) for row in db.scalars(visible(org.id, department))]
    plan = quota_calendar_plan(rows, record(org), department, existing, context)
    result = {'applied': apply, 'department_id': department, 'count': len(plan),
              'calendars': [value.model_dump(mode='json') for value in plan]}
    if not apply or not plan:
        return result
    created = [_new_calendar(actor, value) for value in plan]
    db.add_all(created)
    why = 'Backfill quota calendars: ' + reason.strip()
    history_many(db, actor, [('accounting_calendar', row, why) for row in created])
    batch = m.uid()
    for row in created:
        record_event(db, actor, 'accounting_calendar.create', target_id=row.id, target_label=row.label,
                     reason=why, correlation_id=batch, detail={'revision': row.revision})
    live.announce(db, department, 'accounting_calendar.create')
    result['created_ids'] = [row.id for row in created]
    return result
