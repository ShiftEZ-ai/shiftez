"""The person hub overview, composed from existing person and schedule readers."""
from collections import OrderedDict
from copy import deepcopy
from datetime import date, timedelta
from functools import cache
from threading import Lock
from weakref import ref
from zoneinfo import ZoneInfo

from sqlalchemy import and_, bindparam, func, or_, select, true

from apps.api import live
from apps.api import models as m
from apps.api.auth import CATALOGUE_READ_ROLES, department_person
from apps.api.serialization import record, records_many
from apps.api.snapshots import DomainSnapshot, shift_records
from packages.contracts import schemas as s
from packages.domain.conditions import with_tags
from packages.domain.input_manifest import digest
from packages.domain.overlap import MAX_DUTY_DURATION, overlap_dates
from packages.domain.people import current_people as project_people
from packages.domain.recurrence import inactive
from packages.domain.time import aware, local_midnight, week_start_of
from packages.domain.validation import person_active_on

from . import schedule, schedule_view
from .conditional_reads import revision_etag
from .people import current_people, visible_people
from .person_record import require_person

_PERIOD_KEYS = ('memberships', 'eligibilities', 'grants', 'rotations', 'programme_memberships')
_RULES_SHARED_KEYS = (
    'categories', 'capabilities', 'programmes', 'rotation_types', 'cohorts', 'types', 'services', 'locations',
    'tags', 'date_sets', 'type_lead_ownership', 'scheduling_facts', 'policy_seed_lines', 'catalogue_conversions',
    'source_bindings',
)
_PERSON_CARD_CACHE: OrderedDict[tuple, dict] = OrderedDict()
_PERSON_CARD_CACHE_LOCK = Lock()
_PERSON_CARD_CACHE_LIMIT = 128
_PERSON_CARD_CACHE_VERSION = 1


@cache
def _card_etag_query():
    """Static validator query for card_etag; built once so hot reads only bind parameters."""
    dept, person_id = bindparam('department_id'), bindparam('person_id')
    c_agg = select(func.count(m.PersonContact.id).label('cc'), func.coalesce(func.sum(m.PersonContact.revision), 0).label('cs'),
                   func.max(m.PersonContact.revision).label('cm')).where(
        m.PersonContact.department_id == dept, m.PersonContact.person_id == person_id).subquery()
    p_agg = select(func.count(m.Publication.id).label('pc'), func.coalesce(func.sum(m.Publication.revision), 0).label('ps'),
                   func.max(m.Publication.revision).label('pm'), func.max(m.Publication.created_at).label('pa')).where(
        m.Publication.department_id == dept, m.Publication.current.is_(True)).subquery()
    return (select(
        m.Department.revision, m.Department.catalogue_revision, m.Organisation.revision, m.Organisation.timezone,
        m.Organisation.input_revision, m.Organisation.availability_revision,
        c_agg.c.cc, c_agg.c.cs, c_agg.c.cm, p_agg.c.pc, p_agg.c.ps, p_agg.c.pm, p_agg.c.pa,
        schedule.any_just_archived(dept, cutoff=bindparam('archived_cutoff')),
    ).select_from(m.Department).join(m.Organisation, m.Organisation.id == m.Department.organisation_id)
     .join(c_agg, true()).join(p_agg, true()).where(m.Department.id == dept))


@cache
def _person_card_stamp_query():
    """Single-query revision stamp covering every table person_card.read touches."""
    dept, org, person_id = bindparam('department_id'), bindparam('organisation_id'), bindparam('person_id')

    def dept_agg(model, prefix):
        return select(
            func.count(model.id).label(f'{prefix}_c'),
            func.coalesce(func.sum(model.revision), 0).label(f'{prefix}_s'),
        ).where(model.department_id == dept).subquery()

    def person_agg(model, prefix):
        return select(
            func.count(model.id).label(f'{prefix}_c'),
            func.coalesce(func.sum(model.revision), 0).label(f'{prefix}_s'),
        ).where(model.department_id == dept, model.person_id == person_id).subquery()

    c_agg = person_agg(m.PersonContact, 'pc')
    ct_agg = dept_agg(m.ContactType, 'ct')
    p_agg = select(
        func.count(m.Publication.id).label('pub_c'),
        func.coalesce(func.sum(m.Publication.revision), 0).label('pub_s'),
        func.max(m.Publication.created_at).label('pub_a'),
        func.max(m.Publication.effective_until).label('pub_u'),
    ).where(m.Publication.department_id == dept).subquery()
    ws_agg = select(
        func.count(m.Workspace.id).label('ws_c'),
        func.coalesce(func.sum(m.Workspace.revision), 0).label('ws_s'),
        func.coalesce(func.sum(m.Workspace.content_revision), 0).label('ws_cr'),
    ).where(m.Workspace.department_id == dept).subquery()
    asgn_agg = select(
        func.count(m.Assignment.id).label('as_c'),
        func.coalesce(func.sum(m.Shift.revision), 0).label('as_s'),
        func.max(m.Shift.end).label('as_e'),
    ).select_from(m.Assignment).join(m.Shift, m.Shift.id == m.Assignment.shift_id).where(
        m.Assignment.person_id == person_id).subquery()
    avail_agg = person_agg(m.Availability, 'av')
    req_agg = person_agg(m.RequestRecord, 'rq')
    pat_agg = person_agg(m.AvailabilityPattern, 'pt')
    exc_agg = person_agg(m.PolicyException, 'ex')
    pol_agg = dept_agg(m.Policy, 'pl')
    flr_agg = select(
        func.count(m.OrganisationComplianceFloor.id).label('fl_c'),
        func.coalesce(func.sum(m.OrganisationComplianceFloor.revision), 0).label('fl_s'),
    ).where(m.OrganisationComplianceFloor.organisation_id == org).subquery()
    ser_agg = dept_agg(m.RecurringSeries, 'sr')
    mem_agg = dept_agg(m.Membership, 'mm')
    elg_agg = person_agg(m.Eligibility, 'el')
    grt_agg = person_agg(m.CapabilityGrant, 'gr')
    rot_agg = person_agg(m.Rotation, 'rt')
    prg_agg = person_agg(m.ProgrammeMembership, 'pm')
    ppl_agg = select(
        func.count(m.Person.id).label('pp_c'),
        func.coalesce(func.sum(m.Person.revision), 0).label('pp_s'),
    ).where(m.Person.organisation_id == org).subquery()

    stmt = (
        select(
            m.Department.revision, m.Department.catalogue_revision, m.Department.leave_reason_display,
            m.Department.generation_defaults, m.Department.display_settings,
            m.Department.weekend_days, m.Department.operating_calendar_id,
            m.Organisation.revision, m.Organisation.input_revision, m.Organisation.availability_revision,
            m.Organisation.timezone, m.Organisation.week_start, m.Organisation.share_people_between_departments,
            schedule.any_just_archived(dept, cutoff=bindparam('archived_cutoff')),
            c_agg.c.pc_c, c_agg.c.pc_s, ct_agg.c.ct_c, ct_agg.c.ct_s,
            p_agg.c.pub_c, p_agg.c.pub_s, p_agg.c.pub_a, p_agg.c.pub_u,
            ws_agg.c.ws_c, ws_agg.c.ws_s, ws_agg.c.ws_cr,
            asgn_agg.c.as_c, asgn_agg.c.as_s, asgn_agg.c.as_e,
            avail_agg.c.av_c, avail_agg.c.av_s, req_agg.c.rq_c, req_agg.c.rq_s,
            pat_agg.c.pt_c, pat_agg.c.pt_s, exc_agg.c.ex_c, exc_agg.c.ex_s,
            pol_agg.c.pl_c, pol_agg.c.pl_s, flr_agg.c.fl_c, flr_agg.c.fl_s,
            ser_agg.c.sr_c, ser_agg.c.sr_s, mem_agg.c.mm_c, mem_agg.c.mm_s,
            elg_agg.c.el_c, elg_agg.c.el_s, grt_agg.c.gr_c, grt_agg.c.gr_s,
            rot_agg.c.rt_c, rot_agg.c.rt_s, prg_agg.c.pm_c, prg_agg.c.pm_s,
            ppl_agg.c.pp_c, ppl_agg.c.pp_s,
        )
        .select_from(m.Department)
        .join(m.Organisation, m.Organisation.id == m.Department.organisation_id)
    )
    for sub in (c_agg, ct_agg, p_agg, ws_agg, asgn_agg, avail_agg, req_agg, pat_agg, exc_agg,
                pol_agg, flr_agg, ser_agg, mem_agg, elg_agg, grt_agg, rot_agg, prg_agg, ppl_agg):
        stmt = stmt.join(sub, true())
    return stmt.where(m.Department.id == dept)


def _person_card_cache_eligible(db):
    if db.connection().info.get('rota_write') or db.new or db.dirty or db.deleted:
        return False
    from . import person_availability, person_workload, policies
    return (getattr(person_workload.read, '__module__', None) == 'apps.api.services.person_workload'
            and getattr(person_workload.read, '__name__', None) == 'read'
            and getattr(policies.rules_for_person, '__module__', None) == 'apps.api.services.policies'
            and getattr(policies.rules_for_person, '__name__', None) == 'rules_for_person'
            and getattr(person_availability.list_availability, '__module__', None) == 'apps.api.services.person_availability'
            and getattr(person_availability.list_availability, '__name__', None) == 'list_availability')


def _person_card_cache_key(db, actor, person, upcoming, partial):
    dept = actor.department_id
    now = m.now()
    row = db.execute(_person_card_stamp_query(), {
        'department_id': dept,
        'organisation_id': actor.organisation_id,
        'person_id': person.id,
        'archived_cutoff': schedule.just_archived_cutoff(now),
    }).one()
    zone = row[10]
    today = now.astimezone(ZoneInfo(zone)).date()
    running = ([p.on_duty for p in schedule.running_archived(db, dept, today, zone=zone, light=True, person_id=person.id)]
               if row[13] else [])
    stamp = digest([
        _PERSON_CARD_CACHE_VERSION,
        actor.organisation_id, dept, actor.identity_id, actor.person_id,
        sorted(actor.roles), actor.is_test, actor.support_grant_id is not None,
        person.id, person.revision, upcoming, bool(partial),
        today, running, live.activity(db, dept), list(row),
    ])
    bind = db.get_bind()
    engine = getattr(bind, 'engine', bind)
    return (ref(engine), actor.organisation_id, dept, actor.identity_id, person.id, upcoming, bool(partial), stamp)


def card_etag(db, actor, person, upcoming=3, *, partial=False):
    """Build a bounded validator before workload, schedule and fairness projections."""
    dept = actor.department_id
    now = m.now()
    row = db.execute(_card_etag_query(), {
        'department_id': dept,
        'person_id': person.id,
        'archived_cutoff': schedule.just_archived_cutoff(now),
    }).one()
    today = now.astimezone(ZoneInfo(row[3])).date()
    # Whoever is on duty in an archived rota leaves the card when their part ends, without a change to any record.
    running = [p.on_duty for p in schedule.running_archived(db, dept, today, zone=row[3], light=True, person_id=person.id)] if row[13] else []
    team = actor.permits(*s.PERMISSIONS['schedule.read_team'])
    # Raised when what the card says changes without a change to its records: v4, the rules of the day only, with
    # their exceptions.
    representation = "person-card-v4" if schedule_view.can_read_duties(actor, team=team) else "person-card-without-duties"
    return revision_etag(
        representation + ("-partial" if partial else ""), person.id, actor.identity_id, actor.person_id, sorted(actor.roles), upcoming,
        person.revision, (row[6], row[7], row[8]), (row[9], row[10], row[11], row[12]),
        row[0], row[1], row[2], today, *running, row[4], row[5], live.activity(db, dept))


def _participant_names(db, actor, person_ids):
    """Read only the person fields needed to render a duty team."""
    rows = db.execute(select(m.Person.id, m.Person.display_name, m.Person.short_code).where(
        m.Person.id.in_(person_ids), department_person(actor.organisation_id, actor.department_id))).all()
    return {row.id: {'person_id': row.id, 'display_name': row.display_name, 'short_code': row.short_code}
            for row in rows}


def _current_facts_from_shared(actor, day, person_ids, people_by_id, dept_data, period_rows, *, own_only_rotations=False):
    day_iso = day.isoformat()
    ok = lambda r: r['person_id'] in person_ids and not r.get('withdrawn', False) and r['starts_on'] <= day_iso and (r['ends_on'] is None or r['ends_on'] > day_iso)
    local_data = {
        'organisation': {'timezone': dept_data['organisation']['timezone']},
        'people': {pid: people_by_id[pid] for pid in person_ids if pid in people_by_id},
        **{k: dept_data[k] for k in ('categories', 'programmes', 'rotation_types', 'cohorts')},
        'memberships': [r for r in period_rows['memberships'] if ok(r)],
        'programme_memberships': [r for r in period_rows['programme_memberships'] if ok(r)],
        'rotations': [r for r in period_rows['rotations'] if ok(r) and (not own_only_rotations or r['person_id'] == actor.person_id)],
    }
    return project_people(local_data, day)['people']


def _rules_snapshot_from_shared(dept_data, period_rows, day, person_rec):
    first_m = {}
    for r in period_rows['memberships']:
        first = max(day, date.fromisoformat(r['starts_on']))
        first_m[r['person_id']] = min(first, first_m.get(r['person_id'], first))
    people = {pid: p for pid, first in first_m.items() if (p := dept_data['people'].get(pid)) is not None
              and person_active_on(p['active'], date.fromisoformat(p['inactive_from']) if p.get('inactive_from') else None, first)}
    people[person_rec['id']] = person_rec
    return with_tags(DomainSnapshot({
        'organisation': {
            'timezone': dept_data['organisation']['timezone'],
            'week_start': week_start_of(dept_data),
        },
        'people': people, **{k: period_rows[k] for k in _PERIOD_KEYS}, **{k: dept_data[k] for k in _RULES_SHARED_KEYS},
    }))


def read(db, actor, person_id, upcoming=3, *, person=None, partial=False):
    person = person if person is not None else require_person(db, actor, person_id, s.DEPARTMENT_MEMBER_ROLES)
    cache_key = None
    if _person_card_cache_eligible(db):
        cache_key = _person_card_cache_key(db, actor, person, upcoming, partial)
        with _PERSON_CARD_CACHE_LOCK:
            hit = _PERSON_CARD_CACHE.get(cache_key)
            if hit is not None:
                _PERSON_CARD_CACHE.move_to_end(cache_key)
                return deepcopy(hit)
    dept = actor.department_id
    # Keep department and organisation alive on the stack so downstream db.get() calls reuse the identity map.
    department, organisation = db.execute(select(m.Department, m.Organisation)
        .join(m.Organisation, m.Organisation.id == m.Department.organisation_id).where(m.Department.id == dept)).one()
    zone = organisation.timezone
    day = m.now().astimezone(ZoneInfo(zone)).date()
    first, tomorrow, end = day, day + timedelta(days=1), day + timedelta(days=366)
    lo, hi, end_dt = local_midnight(first, zone), local_midnight(tomorrow, zone), local_midnight(end, zone)
    person_rec = record(person)

    own = actor.person_id == person_id
    can_workload = actor.permits(*s.PERMISSIONS['fairness.read_team']) or own and actor.permits('staff')
    can_avail = actor.permits('coordinator', 'approver') or own and actor.permits('staff')
    can_rules, can_work = actor.permits(*s.TEAM_READER_ROLES), actor.permits(*CATALOGUE_READ_ROLES)
    planner = actor.permits(*s.PERMISSIONS['schedule.read_team'])
    can_read_duties = schedule_view.can_read_duties(actor, team=planner)
    pubs = schedule.running_publications(db, dept, day, end, zone=zone, light=True, person_id=person_id) if can_read_duties else []

    # Batch independent person-card reference, section and person-period reads into one UNION ALL statement.
    batch = {'contact_types': (m.ContactType, m.ContactType.department_id == dept),
             'person_contacts': (m.PersonContact, and_(m.PersonContact.department_id == dept, m.PersonContact.person_id == person_id))}
    order = {'contact_types': (m.ContactType.sort_order, m.ContactType.name, m.ContactType.id)}
    exclude = {}
    if can_avail:
        from .availability import read_window, visible_record_clause
        avail_lo, avail_hi = read_window(db, actor, day, end)
        batch.update(
            availability=(m.Availability, and_(m.Availability.department_id == dept, m.Availability.person_id == person_id,
                                               visible_record_clause(), m.Availability.start < avail_hi, m.Availability.end > avail_lo)),
            leave_requests=(m.RequestRecord, and_(m.RequestRecord.department_id == dept, m.RequestRecord.person_id == person_id,
                                                  m.RequestRecord.kind == "leave", m.RequestRecord.start < avail_hi, m.RequestRecord.end > avail_lo)),
            patterns=(m.AvailabilityPattern, and_(m.AvailabilityPattern.department_id == dept, m.AvailabilityPattern.person_id == person_id,
                                                  m.AvailabilityPattern.starts_on < end, or_(m.AvailabilityPattern.ends_on.is_(None), m.AvailabilityPattern.ends_on > day))))
        order.update(availability=(m.Availability.start, m.Availability.id),
                     leave_requests=(m.RequestRecord.start, m.RequestRecord.id),
                     patterns=(m.AvailabilityPattern.starts_on, m.AvailabilityPattern.id))
    if can_workload or can_rules:
        batch['exceptions'] = (m.PolicyException, and_(m.PolicyException.department_id == dept, m.PolicyException.person_id == person_id))
        order['exceptions'] = (m.PolicyException.starts_on, m.PolicyException.seq)
    if can_rules:
        batch.update(
            policies=(m.Policy, m.Policy.department_id == dept),
            floors=(m.OrganisationComplianceFloor, and_(m.OrganisationComplianceFloor.organisation_id == actor.organisation_id,
                                                        m.OrganisationComplianceFloor.status == 'active')),
            recurring_series=(m.RecurringSeries, and_(m.RecurringSeries.department_id == dept, m.RecurringSeries.active.is_(True),
                                                      m.RecurringSeries.starts_on <= day, or_(m.RecurringSeries.ends_on.is_(None), m.RecurringSeries.ends_on > day))))
        order['floors'] = (m.OrganisationComplianceFloor.starts_on, m.OrganisationComplianceFloor.id)
    pf_bounds = None
    if can_workload:
        week, month = day - timedelta(days=(day.weekday() - organisation.week_start) % 7), day.replace(day=1)
        p_starts = [week, month, day - timedelta(days=83)]
        p_ends = [week + timedelta(days=7), date(month.year + month.month // 12, month.month % 12 + 1, 1), tomorrow]
        covering = [p for p in pubs if getattr(p, 'current', True) and getattr(p, 'running', None) is None and p.starts_on <= day < schedule.until(p)]
        if covering:
            rota = max(covering, key=lambda p: p.starts_on)
            p_starts.append(rota.starts_on)
            p_ends.append(schedule.until(rota))
            batch['rota_workspace'] = (m.Workspace, m.Workspace.id == rota.workspace_id)
            exclude['rota_workspace'] = ('validation', 'review_snapshot')
        pf_bounds = overlap_dates(local_midnight(min(p_starts) - timedelta(days=32), zone),
                                  local_midnight(max(p_ends) + timedelta(days=32), zone), zone)
        for name, cls in zip(_PERIOD_KEYS, (m.Membership, m.Eligibility, m.CapabilityGrant, m.Rotation, m.ProgrammeMembership)):
            batch[name] = (cls, and_(cls.department_id == dept, cls.person_id == person_id))
    prefetched = records_many(db, batch, exclude=exclude or None, order_by=order)
    if can_workload and prefetched['rotations']:
        prefetched['rotations'] = [record(r) for r in db.scalars(select(m.Rotation).where(
            m.Rotation.department_id == dept, m.Rotation.id.in_([r['id'] for r in prefetched['rotations']])))]

    shared = ({'whole_person_id': person_id} if (can_rules or can_work) else {}) if can_workload else None
    workload_data = None
    if can_workload:
        shared.update(prefetched_exceptions=prefetched['exceptions'], prefetched_period_bounds=pf_bounds,
                      prefetched_period_person_only=True, prefetched_period_records={k: prefetched[k] for k in _PERIOD_KEYS})
        if prefetched.get('rota_workspace'):
            shared['prefetched_rota_workspace'] = prefetched['rota_workspace'][0]
        if can_read_duties:
            shared['running_pubs'] = pubs
        from . import person_workload
        workload_data = person_workload.read(db, actor, person_id, on=day, person=person, shared_context=shared, own_shifts_from_rows=True)

    dept_data = shared.get('department_data') if shared else None
    period_rows = shared.get('period_records') if shared else None
    unrestricted = actor.permits('admin', 'coordinator', 'approver', 'auditor') or (own and actor.permits('staff') and not actor.permits('programme_lead'))
    if dept_data is not None and period_rows is not None and unrestricted:
        facts = _current_facts_from_shared(actor, day, {person_id}, {person_id: person_rec}, dept_data, period_rows,
                                           own_only_rotations=not can_work).get(person_id, {})
        catalogues = {k: dept_data[k] for k in ('categories', 'programmes', 'rotation_types', 'cohorts')}
    else:
        current = current_people(db, actor, day, people={person_id: person_rec}, include_catalogues=True)
        facts, catalogues = current['people'].get(person_id, {}), current['catalogues']

    entry = visible_people(db, actor, [{**person_rec, **facts}], prefetched_contacts={
        'types': prefetched['contact_types'], 'rows': prefetched['person_contacts']})[0]
    for entry_key, cat_key, id_key in (
            ('categorys', 'categories', 'current_category_ids'),
            ('programmes', 'programmes', 'current_programme_ids'),
            ('rotation_types', 'rotation_types', 'current_rotation_type_ids'),
            ('cohorts', 'cohorts', 'current_cohort_ids')):
        table = catalogues.get(cat_key, {})
        entry[entry_key] = [{'id': table[rid]['id'], 'name': table[rid]['name']} for rid in facts.get(id_key, []) if rid in table]

    own_pub_cache = shared.get('own_published_shifts') if shared else None
    if pubs and own_pub_cache is not None:
        duties = [row for p in pubs if p.workspace_id in own_pub_cache
                  for row in schedule.in_force_shifts(p, own_pub_cache[p.workspace_id], zone)
                  if not inactive(row) and aware(row['start']) < end_dt and aware(row['end']) > lo]
        missing = [p for p in pubs if p.workspace_id not in own_pub_cache]
        if missing:
            duties += schedule_view.published_shifts(db, missing, zone, lo, end_dt, person_id=person_id)
    else:
        duties = schedule_view.published_shifts(db, pubs, zone, lo, end_dt, person_id=person_id) if pubs else []
    states = {p.workspace_id: 'published' for p in pubs}
    prefetched_overnight = None
    if planner:
        W, S, A = m.Workspace, m.Shift, m.Assignment
        # As for the published ones: the last duty of a rota whose days are over may still be running.
        draft_clause = and_(W.department_id == dept, W.status.in_(schedule.LIVE), W.archived_at.is_(None),
                            schedule.own_rota(), W.starts_on < end,
                            W.ends_on > (lo - MAX_DUTY_DURATION).astimezone(ZoneInfo(zone)).date(),
                            S.start < end_dt, S.end > lo, S.id.in_(select(A.shift_id).where(A.person_id == person_id)))
        if can_rules:
            day_pubs = [p for p in pubs if p.starts_on < tomorrow and schedule.until(p) > day]
            draft_scope = and_(W.department_id == dept, W.status.in_(schedule.LIVE), W.archived_at.is_(None))
            ov_scope = or_(draft_scope, *(schedule.in_force_clause(p, zone) for p in day_pubs)) if day_pubs else draft_scope
            ov_clause = and_(ov_scope, S.start >= lo, S.start < hi, S.end > hi)
            combined = db.execute(select(S, W.status, draft_clause.label('d'), ov_clause.label('o'))
                                  .join(W, W.id == S.workspace_id).where(S.cancelled.is_(False), or_(draft_clause, ov_clause))
                                  .order_by(S.start, S.id)).all()
            draft_rows = [(s_row, st) for s_row, st, is_d, _ in combined if is_d]
            prefetched_overnight = [s_row for s_row, _, _, is_o in combined if is_o]
        else:
            draft_rows = db.execute(select(S, W.status).join(W, W.id == S.workspace_id)
                                    .where(S.cancelled.is_(False), draft_clause).order_by(S.start, S.id)).all()
        if draft_rows:
            states.update({s_row.workspace_id: st for s_row, st in draft_rows})
            duties += shift_records(db, [s_row for s_row, _ in draft_rows])
    duties.sort(key=lambda r: (r['start'], r['id']))
    today = [d for d in duties if aware(d['start']) < hi and aware(d['end']) > lo]
    coming = [d for d in duties if aware(d['start']) >= hi][:upcoming]
    chosen = today + coming
    ids = {p['person_id'] for duty in chosen for p in duty['participants']}
    names = _participant_names(db, actor, ids) if ids else {}
    if ids:
        if dept_data is not None and period_rows is not None and not shared.get('period_person_only') and actor.permits('admin', 'coordinator', 'approver', 'auditor'):
            team_facts = _current_facts_from_shared(actor, day, ids, dept_data['people'], dept_data, period_rows)
        elif dept_data is not None and actor.permits('admin', 'coordinator', 'approver', 'auditor'):
            M = m.Membership
            mems = [record(r) for r in db.scalars(select(M).where(M.department_id == dept, M.person_id.in_(ids),
                    M.starts_on <= day, or_(M.ends_on.is_(None), M.ends_on > day)))]
            team_facts = project_people({'organisation': {'timezone': zone}, 'categories': dept_data['categories'],
                'people': {pid: dept_data['people'][pid] for pid in ids if pid in dept_data['people']},
                'memberships': mems, 'programmes': {}, 'rotation_types': {}, 'cohorts': {},
                'programme_memberships': [], 'rotations': []}, day)['people']
        else:
            team_facts = current_people(db, actor, day, person_ids=ids)['people']
        for pid, name in names.items():
            name['rank'] = team_facts.get(pid, {}).get('display_title', '')
    places = ({lid: loc['name'] for lid, loc in dept_data['locations'].items()} if dept_data is not None
              else dict(db.execute(select(m.Location.id, m.Location.name).where(
                  m.Location.id.in_({d['location_id'] for d in chosen}))).all())) if chosen else {}
    clinics = ({sid: svc['name'] for sid, svc in dept_data['services'].items()} if dept_data is not None
               else dict(db.execute(select(m.Service.id, m.Service.name).where(
                   m.Service.id.in_({sid for d in chosen for sid in d['service_ids']}))).all())) if chosen else {}

    def duty(row):
        participants = row['participants'] if planner else schedule_view.own_and_paired(row['participants'], person_id)
        return {'id': row['id'], 'start': row['start'], 'end': row['end'], 'workspace_id': row['workspace_id'],
                'publication_id': row.get('publication_id'), 'status': states[row['workspace_id']],
                'duty_type': row['type_snapshot']['name'], 'location': places.get(row['location_id'], ''),
                'services': [clinics[i] for i in row['service_ids'] if i in clinics],
                'team': [{**names.get(p['person_id'], {'person_id': p['person_id']}),
                          'supervisor_person_id': p.get('supervisor_person_id'), 'start': p['start'], 'end': p['end']}
                         for p in participants]}

    result = {'person': entry, 'contacts': entry.pop('contacts', []), 'today': [duty(d) for d in today],
              'coming_up': [duty(d) for d in coming], 'permitted_sections': ['overview', 'schedule', 'contacts']}
    if can_workload:
        result['workload'] = workload_data
        # Fairness is department-scale. Keep the response marker for existing
        # clients, while its canonical detail remains /api/people/{id}/fairness.
        result['fairness'] = {'person_id': person_id,
                              'peers_visible': actor.permits(*s.PERMISSIONS['fairness.read_team']),
                              'workspace': None, 'goals': []}
        result['permitted_sections'].append('workload')
    if can_avail:
        from .person_availability import list_availability
        result['availability'] = list_availability(
            db, actor, person_id, day, end, person=person, department=department,
            prefetched={'availability': prefetched['availability'], 'requests': prefetched['leave_requests'], 'patterns': prefetched['patterns']})
        result['permitted_sections'].append('availability')
    if can_work:
        result['can_work'] = (
            {'skills': [r for r in period_rows['grants'] if r['person_id'] == person_id][:2000],
             'eligibilities': [r for r in period_rows['eligibilities'] if r['person_id'] == person_id][:2000]}
            if period_rows is not None and shared.get('whole_person_id') == person_id else
            {key: [record(row) for row in db.scalars(select(cls).where(cls.department_id == dept, cls.person_id == person_id).limit(2000))]
             for key, cls in (('skills', m.CapabilityGrant), ('eligibilities', m.Eligibility))})
        result['permitted_sections'].append('can_work')
    if can_rules:
        from .policies import rules_for_person
        loaded = ((_rules_snapshot_from_shared(dept_data, period_rows, day, person_rec), shared['period_bounds'][1])
                  if dept_data is not None and period_rows is not None and shared.get('whole_person_id') == person_id else None)
        found = rules_for_person(
            db, actor, person_id, day, partial=partial, loaded=loaded, person=person,
            shared_publications=pubs if can_read_duties else None, shared_exceptions=prefetched['exceptions'],
            prefetched={k: prefetched[k] for k in ('policies', 'floors', 'recurring_series')},
            prefetched_overnight=prefetched_overnight)
        result['rules'] = found['rules']
        if partial:
            result['rules_incomplete'] = len(found['incomplete'])
        result['permitted_sections'].append('rules')
    if actor.permits(*s.PERMISSIONS['audit.read']):
        result['permitted_sections'].append('history')
    if actor.permits('admin') or own:
        result['permitted_sections'].append('access')
    if actor.permits(*s.TEAM_READER_ROLES) or own and actor.permits('staff'):
        result['permitted_sections'] += ['requests', 'quotas']
    result['actions'] = (['schedule.open'] if can_read_duties else []) + [kind for kind in ('availability.record', 'shift.update')
        if actor.permits(*s.PERMISSIONS[kind])]
    if cache_key is not None:
        engine_ref = cache_key[0]
        prefix = cache_key[:7]
        stored = deepcopy(result)
        with _PERSON_CARD_CACHE_LOCK:
            stale = [k for k in _PERSON_CARD_CACHE
                     if k[0]() is None or (k[0] == engine_ref and k[:7] == prefix and k[7] != cache_key[7])]
            for old_key in stale:
                _PERSON_CARD_CACHE.pop(old_key, None)
            _PERSON_CARD_CACHE[cache_key] = stored
            _PERSON_CARD_CACHE.move_to_end(cache_key)
            while len(_PERSON_CARD_CACHE) > _PERSON_CARD_CACHE_LIMIT:
                _PERSON_CARD_CACHE.popitem(last=False)
    return result
