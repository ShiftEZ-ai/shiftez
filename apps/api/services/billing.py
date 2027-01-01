"""Plans, each organisation's subscription, and the limits a plan sets.

- A plan is platform data that a Developer edits. A subscription keeps its own copy of the terms agreed to.
- Status follows from dates and is never stored, so a trial ends on its day without a job, and never turns into a paid
  plan by itself.
- A limit stops growth only: past it, or after a trial or plan has ended, nobody can be added, and everything already
  there keeps working. Growth is a person who counts today and did not before the change, whichever field did it. An organisation without a subscription has no limits.
"""
from calendar import monthrange
from datetime import date, datetime, time, timedelta
from itertools import pairwise
from zoneinfo import ZoneInfo

from sqlalchemy import event, func, inspect, select
from sqlalchemy.orm import object_session

from apps.api import models as m
from apps.api.auth import require_permission
from apps.api.errors import Problem, require
from packages.contracts import schemas as s
from packages.domain.entitlements import resolve_entitlements
from packages.domain.time import aware
from packages.domain.validation import person_active_on
from .common import expected, history
from .hierarchical_settings import _require_tenant_context
from .independence import today as local_today
from .people import active_people_on

INTERVAL_MONTHS = {'month': 1, 'year': 12}
CURRENT = frozenset({'trial', 'active'})
# Reserved for operator decisions. Never register this key for generic settings or inheritance.
ENTITLEMENT_SETTING = 'billing.entitlements'


def _add_months(day, months):
    """The same day of a later month, or its last day (31 January and a month is 28 or 29 February)."""
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    return day.replace(year=year, month=month + 1, day=min(day.day, monthrange(year, month + 1)[1]))


def period(anchor, interval, day):
    """The paid period that holds a day: its first day and the first day of the next. Counted from the anchor each
    time, so a short month never moves the later ones."""
    step = INTERVAL_MONTHS[interval]
    count = max(0, ((day.year - anchor.year) * 12 + day.month - anchor.month) // step)
    if count and _add_months(anchor, count * step) > day:
        count -= 1
    return _add_months(anchor, count * step), _add_months(anchor, (count + 1) * step)


def paid_period(row, day):
    interval = row.terms.get('interval') if isinstance(row.terms, dict) else None
    require(isinstance(interval, str) and interval in INTERVAL_MONTHS,
            'ENTITLEMENT_INVALID', 'The saved subscription interval is invalid', 409)
    return period(row.activated_on, interval, day)


def status(row, day):
    if row is None:
        return 'none'
    if row.ends_on is not None and row.ends_on <= day:
        return 'ended'
    if row.activated_on is not None:
        return 'active'
    return 'trial' if day < row.trial_ends_on else 'trial_ended'


def _subscription(db, organisation_id, *, lock=False):
    query = select(m.OrganisationSubscription).where(m.OrganisationSubscription.organisation_id == organisation_id)
    return db.scalar(query.with_for_update().execution_options(populate_existing=True) if lock else query)


def effective_limits(db, organisation_id, subscription) -> s.PlanLimitValues:
    """Read only the organisation's exact override, using the caller's subscription and locks."""
    _require_tenant_context(db, organisation_id)
    model = m.HierarchicalSetting
    setting = db.execute(select(model.state, model.value, model.locked_by, model.compliance_floor_id).filter_by(
        organisation_id=organisation_id, scope_type='organisation', scope_id=organisation_id,
        setting_key=ENTITLEMENT_SETTING)).one_or_none()
    override = None
    try:
        if setting is not None:
            if setting.locked_by is not None or setting.compliance_floor_id is not None:
                raise ValueError('Unexpected lock')
            if setting.state == 'override' and setting.value is not None:
                override = setting.value
            elif setting.state != 'inherit' or setting.value is not None:
                raise ValueError('Invalid entitlement setting')
        current = None if subscription is None else {
            'organisation_id': subscription.organisation_id, 'subscription_id': subscription.id,
            'agreement': subscription.agreement, 'activated_on': subscription.activated_on,
            'revision': subscription.revision, 'limits': subscription.terms['limits'],
        }
        resolved = resolve_entitlements(organisation_id, current, override)
    except (KeyError, TypeError, ValueError):
        # Validation errors can include the stored payload, including another organisation's IDs.
        raise Problem(409, 'ENTITLEMENT_INVALID', 'The organisation usage limits are invalid') from None
    return resolved.limits if resolved.limits is not None else s.PlanLimitValues()


def _count(db, organisation_id, resource, day):
    if resource == 'people':
        return db.scalar(select(func.count()).select_from(m.Person).where(
            m.Person.organisation_id == organisation_id, active_people_on(day)))
    return db.scalar(select(func.count()).select_from(m.Department).where(
        m.Department.organisation_id == organisation_id))


def _plan(row):
    return s.BillingPlan(id=row.id, revision=row.revision, available=row.available,
                         **{key: getattr(row, key) for key in s.PlanTerms.model_fields}).model_dump(mode='json')


def _view(row, day):
    if row is None:
        return None
    starts, ends = paid_period(row, day) if status(row, day) == 'active' else (None, None)
    return s.Subscription(id=row.id, revision=row.revision, plan_id=row.plan_id, terms=row.terms,
                          started_on=row.started_on, trial_ends_on=row.trial_ends_on, period_starts_on=starts,
                          period_ends_on=ends, ends_on=row.ends_on).model_dump(mode='json')


def overview(db, actor):
    require_permission(actor, 'billing.manage')
    day = local_today(db, actor.department_id)
    row = _subscription(db, actor.organisation_id)
    limits = effective_limits(db, actor.organisation_id, row)
    zone = ZoneInfo(db.get(m.Organisation, actor.organisation_id).timezone)
    runs = db.scalar(select(func.count()).select_from(m.Job).join(m.Department, m.Department.id == m.Job.department_id).where(
        m.Department.organisation_id == actor.organisation_id, m.Job.kind == 'generation',
        m.Job.created_at >= datetime.combine(day.replace(day=1), time(), zone)))
    plans = db.scalars(select(m.BillingPlan).where(m.BillingPlan.available.is_(True)).order_by(
        m.BillingPlan.currency, m.BillingPlan.price_minor, m.BillingPlan.name, m.BillingPlan.id))
    return {'status': status(row, day), 'subscription': _view(row, day), 'today': day, 'auto_schedule_runs': runs,
            'usage': {key: {'used': _count(db, actor.organisation_id, key, day), 'limit': getattr(limits, key)}
                      for key in s.PLAN_LIMITS},
            'trial_available': row is None, 'plans': [_plan(plan) for plan in plans]}


def catalogue(db, actor):
    require_permission(actor, 'billing.plans')
    return {'plans': [_plan(row) for row in db.scalars(select(m.BillingPlan).order_by(
        m.BillingPlan.available.desc(), m.BillingPlan.currency, m.BillingPlan.price_minor, m.BillingPlan.name,
        m.BillingPlan.id))]}


def command(db, actor, command, settings):
    from . import checkouts, invoices
    if command.kind == 'billing.provider.save':
        return checkouts.save_provider(db, actor, command, settings)
    if command.kind.startswith(('billing.settings.', 'billing.details.')):
        return invoices.command(db, actor, command)
    if command.kind == 'billing.plan.save':
        return _save_plan(db, actor, command)
    require_permission(actor, 'billing.manage')
    day = local_today(db, actor.department_id)
    row = _subscription(db, actor.organisation_id, lock=True)
    if command.kind == 'billing.plan.choose':
        invoices.issue_due(db, actor.organisation_id, day)  # what the old plan still owes, before its dates are gone
        row, reason = _choose(db, actor, command, row, day)
        invoices.issue_due(db, actor.organisation_id, day)
    else:
        reason = s.Decision.model_validate(command.payload).reason
        require(row is not None and command.target_id == row.id, 'NOT_FOUND', 'Subscription not found', 404)
        expected(row, command.expected_revision)
        require(status(row, day) == 'active', 'SUBSCRIPTION_NOT_ACTIVE', 'There is no paid plan to change', 409)
        ending = command.kind == 'billing.subscription.end'
        require((row.ends_on is None) == ending, 'SUBSCRIPTION_UNCHANGED',
                'The plan already ends' if ending else 'The plan is not set to end', 409)
        row.ends_on = period(row.activated_on, row.terms['interval'], day)[1] if ending else None
        row.revision += 1
    history(db, actor, 'organisation_subscription', row, reason)
    return {'subscription': _view(row, day), 'status': status(row, day)}


def resume(db, actor, organisation, reason):
    """Reactivating an organisation gives its trial back the days it was paused, when the trial still ran on the day of the
    pause. Paid periods keep their dates; the paused days are taken off what they cost, unless the pause is billed."""
    from . import invoices
    zone = ZoneInfo(organisation.timezone)
    paused_on, day = aware(organisation.paused_at).astimezone(zone).date(), m.now().astimezone(zone).date()
    row = _subscription(db, organisation.id, lock=True)
    if not invoices.pause_billed(db, organisation):
        invoices.take_off_pause(db, organisation.id, paused_on, day)
    if day <= paused_on or status(row, paused_on) != 'trial':
        return
    row.trial_ends_on += day - paused_on
    row.revision += 1
    history(db, actor, 'organisation_subscription', row, reason)


def _save_plan(db, actor, command):
    require_permission(actor, 'billing.plans')
    value = s.BillingPlanInput.model_validate(command.payload)
    if command.target_id is None:
        row, previous = m.BillingPlan(), None
        db.add(row)
    else:
        row = db.get(m.BillingPlan, command.target_id, with_for_update=True, populate_existing=True)
        require(row is not None, 'NOT_FOUND', 'Plan not found', 404)
        expected(row, command.expected_revision)
        previous = _plan(row)
        row.revision += 1
    for key, saved in value.model_dump(mode='json', exclude={'reason'}).items():
        setattr(row, key, saved)
    db.flush()
    history(db, actor, 'billing_plan', row, value.reason)
    return {'record': _plan(row), 'previous': previous}


def _choose(db, actor, command, row, day):
    from . import invoices
    value = s.PlanChoiceInput.model_validate(command.payload)
    plan = db.get(m.BillingPlan, command.target_id) if command.target_id else None
    require(plan is not None and plan.available, 'PLAN_UNAVAILABLE', 'This plan can no longer be chosen', 409)
    expected(plan, command.expected_revision)
    require((row.revision if row is not None else None) == value.subscription_revision, 'STALE_REVISION',
            'Another session changed the plan; reload and choose again', 409)
    now = status(row, day)
    terms = s.PlanTerms.model_validate({key: getattr(plan, key) for key in s.PlanTerms.model_fields}).model_dump(mode='json')
    if value.trial:
        # One trial for each organisation; while it runs, another plan with a trial can be tried until the same day.
        require(now in {'none', 'trial'} and plan.trial_days > 0, 'TRIAL_UNAVAILABLE',
                'This organisation has already had its trial' if now not in {'none', 'trial'} else 'This plan has no trial', 409)
    require(now not in CURRENT or row.plan_id != plan.id or row.terms != terms or (now == 'trial') != value.trial,
            'PLAN_UNCHANGED', 'The organisation is already on this plan', 409)
    priced = [old for old in (terms, row.terms if row is not None and row.activated_on is not None else {})
              if old.get('price_minor') or old.get('person_price_minor')]
    require(value.trial or not priced or invoices.ready(db), 'INVOICES_NOT_SET_UP',
            'A plan with a price can be chosen once a Developer has saved the invoice settings', 409)
    billed = db.scalar(select(m.BillingInvoice.currency).where(m.BillingInvoice.organisation_id == actor.organisation_id).limit(1))
    require(billed in {None, plan.currency}, 'PLAN_CURRENCY',
            f"This organisation's invoices are in {billed}, so it cannot move to a plan in {plan.currency}", 409)
    for key, label in s.PLAN_LIMITS.items():
        limit, used = terms['limits'][key], _count(db, actor.organisation_id, key, day)
        require(limit is None or used <= limit, 'PLAN_TOO_SMALL',
                f"{plan.name} allows {limit} {label.lower()} and the organisation has {used}", 409)
    if row is None:
        row = m.OrganisationSubscription(organisation_id=actor.organisation_id, started_on=day,
            trial_ends_on=day + timedelta(days=plan.trial_days) if value.trial else None)
        db.add(row)
    else:
        row.revision += 1
    row.plan_id, row.terms = plan.id, terms
    if not value.trial:
        row.activated_on, row.ends_on = day, None
        row.agreement, row.invoiced_until = (row.agreement or 0) + 1, None
    db.flush()
    return row, value.reason


def _growth(target):
    """What this change touched: each person's dates before it (None: not there before), and whether a department was added."""
    return object_session(target).info.setdefault('plan_growth', {'people': {}, 'departments': False})


@event.listens_for(m.Person, 'after_insert')
def _person_added(_mapper, _connection, person):
    _growth(person)['people'].setdefault(person.id, None)


@event.listens_for(m.Person, 'after_update')
def _person_changed(_mapper, _connection, person):
    changes = {key: inspect(person).attrs[key].history for key in ('active', 'inactive_from')}
    if any(change.has_changes() for change in changes.values()):
        _growth(person)['people'].setdefault(person.id, tuple(
            change.deleted[0] if change.deleted else getattr(person, key) for key, change in changes.items()))


@event.listens_for(m.Department, 'after_insert')
def _department_added(_mapper, _connection, department):
    _growth(department)['departments'] = True


def _added_people(db, before, day):
    """The people who count on this day and did not before the change. Read back, so a bulk item that was undone never counts."""
    away = [key for key, dates in before.items() if dates is None or not person_active_on(*dates, day)]
    return set(db.scalars(select(m.Person.id).where(m.Person.id.in_(away), active_people_on(day)))) if away else set()


def _left_today(db, actor, people, day):
    """Those of these people whose saved history shows them counted until a change made today, in any department of the
    organisation. Without the version just before that change (a person never saved here) there is no proof, so: not them."""
    midnight = datetime.combine(day, time(), ZoneInfo(db.get(m.Organisation, actor.organisation_id).timezone))
    versions = db.scalars(select(m.DefinitionHistory).join(m.Department, m.Department.id == m.DefinitionHistory.department_id).where(
        m.Department.organisation_id == actor.organisation_id, m.DefinitionHistory.kind == 'people',
        m.DefinitionHistory.object_id.in_(people)).order_by(m.DefinitionHistory.object_id, m.DefinitionHistory.object_revision))
    found = set()
    for earlier, later in pairwise(versions):
        left = earlier.snapshot.get('inactive_from')
        if ((later.object_id, later.object_revision) == (earlier.object_id, earlier.object_revision + 1)
                and aware(later.created_at) >= midnight
                and person_active_on(earlier.snapshot['active'], date.fromisoformat(left) if left else None, day)):
            found.add(later.object_id)
    return found


def require_room(db, actor, *, new_departments=0):
    """Refuse a change that adds people or departments past the plan. Run once, after the change and before commit, with the change flushed.
    A preview, which writes nothing, passes the departments it would add."""
    touched = {'people': {}, 'departments': True} if new_departments else db.info.pop('plan_growth', None)
    if not touched:
        return
    row = _subscription(db, actor.organisation_id, lock=True)
    day = local_today(db, actor.department_id)
    people = _added_people(db, touched['people'], day)
    if not people and not touched['departments']:
        return
    # Even without a subscription, growth must reject malformed or foreign overrides.
    limits = effective_limits(db, actor.organisation_id, row)
    if row is None:
        return
    current = status(row, day) in CURRENT
    who = f"Ask a {s.ROLE_LABELS[s.BILLING_ROLE]} to choose a plan"
    for key, label in s.PLAN_LIMITS.items():
        if not (people if key == 'people' else touched[key]):
            continue
        noun = label.lower()
        # After the plan has ended, someone switched off today can still be put back: a slip is not growth.
        require(current or key == 'people' and people <= _left_today(db, actor, people, day), 'PLAN_ENDED',
                f"The organisation's {'trial' if row.activated_on is None else 'plan'} has ended, so no {noun} can be added. {who}.", 409)
        limit = getattr(limits, key)
        if limit is not None:
            used = _count(db, actor.organisation_id, key, day) + (new_departments if key == 'departments' else 0)
            require(used <= limit, 'PLAN_LIMIT_REACHED',
                    f"The {row.terms['name']} plan allows {limit} {noun}, and this change would make {used}. {who}.", 409)
