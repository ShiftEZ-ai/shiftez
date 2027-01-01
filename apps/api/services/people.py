"""Database adapter for the domain's current people facts; no stored values are changed."""
from threading import Lock
from zoneinfo import ZoneInfo

from pydantic_core import to_json
from sqlalchemy import and_, func, select
from sqlalchemy.orm import aliased

from apps.api import models as m
from apps.api.auth import department_person, person_access
from apps.api.errors import Problem, require
from apps.api.serialization import record, records_many
from packages.domain.people import current_people as project_people
from packages.domain.validation import person_active_on


def active_people_on(day):
    return func.coalesce(person_active_on(m.Person.active, m.Person.inactive_from, day), False)


def current_relationship(cls, day):
    return (cls.withdrawn.is_(False), cls.starts_on <= day, cls.ends_on.is_(None) | (cls.ends_on > day))


def current_memberships(day):
    membership = m.Membership
    return select(membership.id).where(membership.person_id == m.Person.id,
                                       *current_relationship(membership, day)).correlate(m.Person)


def current_rank_memberships(department_id, day):
    return current_memberships(day).where(m.Membership.department_id == department_id)


def current_department_member(department_id, day):
    return active_people_on(day) & current_rank_memberships(department_id, day).exists()


def upcoming_department_member(department_id, day):
    """A person whose department membership starts after `day` and who is active when it starts."""
    membership = m.Membership
    return select(membership.id).where(
        membership.person_id == m.Person.id, membership.department_id == department_id,
        membership.withdrawn.is_(False), membership.starts_on > day,
        active_people_on(membership.starts_on)).correlate(m.Person).exists()


def department_people_on(actor, day):
    return m.Person.organisation_id == actor.organisation_id, current_department_member(actor.department_id, day)


def organisation_members_on(organisation_id, day):
    return current_memberships(day).join(m.Department, m.Department.id == m.Membership.department_id).where(
        m.Department.organisation_id == organisation_id).exists()


def shared_people_matches(actor, day, *name_filters):
    from .search import search_name_key

    P = m.Person
    in_department = current_rank_memberships(actor.department_id, day).exists()
    # Count namesakes before removing local choices or paging.
    matching = select(P.id, P.display_name.label('name'), in_department.label('local_member'),
        func.count().over(partition_by=search_name_key(P.display_name)).label('name_count')).where(
            P.organisation_id == actor.organisation_id, active_people_on(day),
            organisation_members_on(actor.organisation_id, day), *name_filters).subquery()
    return select(matching.c.id, matching.c.name, (matching.c.name_count > 1).label('ambiguous')).where(
        matching.c.local_member.is_(False))


# Keep short local lists in one round trip and long Unicode names below 19s at 128 kbit/s uncompressed.
LOCAL_PICKER_BATCH_ROWS = 4_000
LOCAL_PICKER_BATCH_BYTES = 288 * 1024


def picker_people(db, actor, organisation, day, *, search, offset, limit, local_batch=False):
    from .search import contains_literal, picker_search_ready, picker_search_terms, search_name_key

    P = m.Person
    terms = picker_search_terms(search)
    sharing = organisation.share_people_between_departments
    if terms:
        # Count unique normalized letter/digit tokens so repeated or punctuated single-char queries stay empty.
        if not sharing or not picker_search_ready(terms):
            return {'people': [], 'sharing': sharing, 'has_more': False}
        name_key = search_name_key(P.display_name)
        choices = shared_people_matches(actor, day, *(contains_literal(name_key, search_name_key(term)) for term in terms))
    else:
        choices = select(P.id, P.display_name.label('name')).where(*department_people_on(actor, day))
    batch = local_batch and not search
    if batch:
        limit = LOCAL_PICKER_BATCH_ROWS
    columns = choices.selected_columns
    query = choices.order_by(func.lower(columns.name), columns.id).offset(offset).limit(limit + 1)
    if batch:
        # A page of wide names can fill the byte budget well before the row limit.
        query = query.execution_options(yield_per=1_000)
    page = []
    has_more = False
    remaining = LOCAL_PICKER_BATCH_BYTES - 2  # JSON array brackets. Saved references travel separately.
    with db.execute(query) as rows:
        for row in rows.mappings():
            person = dict(row)
            if batch:
                remaining -= len(to_json(person)) + bool(page)  # Comma between rows.
            if len(page) == limit or (remaining < 0 and page):
                has_more = True
                break
            page.append(person)
    return {'people': page, 'sharing': sharing, 'has_more': has_more}


def picker_snapshot(actor, organisation, day, draft, session, saved):
    """One scope for local pages and retained-name searches. Person and membership writes bump input_revision."""
    from .conditional_reads import revision_etag

    return revision_etag(
        'people-picker-v1', actor.identity_id, actor.session_id, actor.person_id, sorted(actor.roles),
        actor.agent_grant_id, actor.support_grant_id, actor.department_id, organisation.id, organisation.revision,
        organisation.input_revision, organisation.share_people_between_departments, day, draft, session, saved,
    ).strip('"')


def saved_session_people(db, actor, workspace_id, shift_id):
    # Start at the authorised shift, including an empty one. Assignment edits can bypass the draft counters.
    S, A, P = m.Shift, m.Assignment, m.Person
    supervisor = aliased(P)
    rows = db.execute(
        select(S.revision, P.id, P.display_name, supervisor.id, supervisor.display_name)
        .select_from(S).outerjoin(A, A.shift_id == S.id)
        .outerjoin(P, and_(P.id == A.person_id, P.organisation_id == actor.organisation_id))
        .outerjoin(supervisor, and_(supervisor.id == A.supervisor_person_id,
                                   supervisor.organisation_id == actor.organisation_id))
        .where(S.id == shift_id, S.workspace_id == workspace_id)
        .execution_options(shift_workspace_id=workspace_id)
    ).all()
    require(bool(rows), 'NOT_FOUND', 'Session not found', 404)
    names, supervisors = {}, {}
    for _, person_id, name, supervisor_id, supervisor_name in rows:
        if person_id is not None:
            names[person_id] = name
            supervisors[person_id] = supervisor_id
        if supervisor_id is not None:
            names[supervisor_id] = supervisor_name
    return names, (shift_id, rows[0].revision, supervisors)


def organisation_people_by_id(db, actor, person_ids):
    """Limit an ID lookup to the acting organisation."""
    P = m.Person
    rows = db.scalars(select(P).where(P.id.in_(person_ids), P.organisation_id == actor.organisation_id))
    return {row.id: row for row in rows if row not in db.deleted}


def picker_person_access(db, actor, person_id, organisation, day, *, saved=False, local_people=None):
    """Keep normal department authority and scope newly shared references to this use."""
    try:
        cached = local_people if local_people is not None and person_id in local_people else None
        person = person_access(db, actor, person_id, department_people=cached)
    except Problem as denied:
        if denied.code != 'NOT_FOUND' or not (saved or organisation.share_people_between_departments):
            raise
        person = organisation_people_by_id(db, actor, [person_id]).get(person_id)
        if person is None:
            raise
        if not saved:
            from .search import search_name_key
            matches = shared_people_matches(actor, day,
                search_name_key(m.Person.display_name) == search_name_key(person.display_name))
            match = db.execute(matches.where(matches.selected_columns.id == person_id)).one_or_none()
            if match is None or match.ambiguous:
                raise
        return person
    if local_people is not None:
        local_people[person_id] = person
    return person


def period_sources(department_id, first, last, whole=None):
    """Source specifications for dated period records, including rotation mentor links."""
    def wanted(cls):
        touches = (cls.starts_on < last) & (cls.ends_on.is_(None) | (cls.ends_on > first))
        return touches if whole is None else touches | (cls.person_id == whole)
    rotation_where = (m.Rotation.department_id == department_id) & wanted(m.Rotation)
    rotation_ids = select(m.Rotation.id).where(rotation_where)
    return {
        'memberships': (m.Membership, (m.Membership.department_id == department_id) & wanted(m.Membership)),
        'eligibilities': (m.Eligibility, (m.Eligibility.department_id == department_id) & wanted(m.Eligibility)),
        'grants': (m.CapabilityGrant, (m.CapabilityGrant.department_id == department_id) & wanted(m.CapabilityGrant)),
        # Rotation-scoped service authorisations are department configuration,
        # rather than dated person rows.  They are still required by
        # ``qualified`` when a catalogue line names a service, so period reads
        # must carry the complete family into the evaluator.
        'rotation_type_service_grants': (
            m.RotationTypeServiceGrant,
            m.RotationTypeServiceGrant.department_id == department_id,
        ),
        'rotations': (m.Rotation, rotation_where),
        'programme_memberships': (m.ProgrammeMembership, (m.ProgrammeMembership.department_id == department_id) & wanted(m.ProgrammeMembership)),
        '_rotation_attachments': (m.RotationAttachment, m.RotationAttachment.rotation_id.in_(rotation_ids)),
        '_rotation_mentorships': (
            m.Mentorship,
            (m.Mentorship.department_id == department_id)
            & m.Mentorship.id.in_(select(m.RotationAttachment.mentorship_id).where(
                m.RotationAttachment.rotation_id.in_(rotation_ids))),
        ),
    }


def attach_rotation_mentors(rotations, attachments, mentorships):
    """Attach `mentor_id` to serialized rotation rows identically to `Rotation.attachment_mentor_id`."""
    by_mentorship = {row['id']: row for row in mentorships}
    by_rotation = {row['rotation_id']: row['mentorship_id'] for row in attachments}
    for row in rotations:
        mentorship = by_mentorship.get(by_rotation.get(row['id']))
        row['mentor_id'] = (
            mentorship['mentor_id']
            if mentorship is not None
            and mentorship['person_id'] == row['person_id']
            and mentorship['department_id'] == row['department_id']
            else None
        )
    return rotations


def period_records(db, department_id, first, last, whole=None):
    """The dated records that touch these days. `whole`: the person whose records are all read, whatever their dates."""
    acquired = records_many(db, period_sources(department_id, first, last, whole))
    attach_rotation_mentors(acquired['rotations'], acquired['_rotation_attachments'], acquired['_rotation_mentorships'])
    return {name: acquired[name] for name in (
        'memberships', 'eligibilities', 'grants', 'rotation_type_service_grants',
        'rotations', 'programme_memberships')}


def imported_aliases(db, actor, person_ids=None):
    aliases = {}
    mapping_table = m.SourceMapping
    query = select(mapping_table.target_id, mapping_table.source_key).where(
        mapping_table.department_id == actor.department_id,
        mapping_table.target_kind == 'people', mapping_table.source_key.startswith('alias:'))
    if person_ids is not None:
        if not person_ids:
            return aliases
        query = query.where(mapping_table.target_id.in_(person_ids))
    for target_id, source_key in db.execute(query):
        aliases.setdefault(target_id, set()).add(source_key.removeprefix('alias:'))
    return aliases


def current_people(db, actor, day, *, person_ids=(), people=None, include_catalogues=False):
    # Callers passing `people` must already have filtered those rows to the actor's organisation.
    from .training import catalogue_scope
    target_ids = tuple(people) if people is not None else tuple(person_ids)
    if not target_ids and not include_catalogues:
        return {'active_people': 0, 'people_without_current_rank': 0, 'people': {}}
    sources = {
        '_organisation': (m.Organisation, m.Organisation.id == actor.organisation_id),
        **{name: (cls, and_(cls.department_id == actor.department_id, catalogue_scope(db, actor, name, cls)))
           for name, cls in (('categories', m.Category), ('programmes', m.Programme),
                             ('rotation_types', m.RotationType), ('cohorts', m.Cohort))},
    }
    if target_ids:
        for name, cls in (('memberships', m.Membership), ('programme_memberships', m.ProgrammeMembership),
                          ('rotations', m.Rotation)):
            sources[name] = (cls, and_(cls.department_id == actor.department_id, cls.person_id.in_(target_ids),
                                       *current_relationship(cls, day), catalogue_scope(db, actor, name, cls)))
        if people is None:
            sources['_people'] = (m.Person, and_(
                department_person(actor.organisation_id, actor.department_id), m.Person.id.in_(target_ids)))
    acquired = records_many(db, sources)
    org = acquired['_organisation'][0]
    if people is None:
        people = {p['id']: p for p in acquired.get('_people', ())}
    data = {
        'organisation': {'timezone': org['timezone']},
        'people': people,
        **{name: {r['id']: r for r in acquired[name]} for name in ('categories', 'programmes', 'rotation_types', 'cohorts')},
        **{name: [r for r in acquired.get(name, ()) if r['person_id'] in people]
           for name in ('memberships', 'programme_memberships', 'rotations')},
    }
    result = project_people(data, day)
    members = {row['person_id'] for row in data['memberships']}
    active_members = [facts for person_id, facts in result['people'].items() if facts['active'] and person_id in members]
    result['active_people'] = len(active_members)
    result['people_without_current_rank'] = sum(not facts['current_category_ids'] for facts in active_members)
    if include_catalogues:
        result['catalogues'] = {name: data[name] for name in ('categories', 'programmes', 'rotation_types', 'cohorts')}
    return result


def current_people_counts(db, actor, day=None):
    """Count active department people and those without an effective rank here."""
    day = day or m.now().astimezone(ZoneInfo(db.get(m.Organisation, actor.organisation_id).timezone)).date()
    category = m.Category
    has_rank = current_rank_memberships(actor.department_id, day).join(
        category, category.id == m.Membership.category_id).where(
        category.department_id == actor.department_id,
        category.active.is_(True),
        category.starts_on <= day,
        category.ends_on.is_(None) | (category.ends_on > day),
    ).exists()
    active, unranked = db.execute(select(func.count(), func.count().filter(~has_rank))
        .select_from(m.Person).where(*department_people_on(actor, day))).one()
    return {"active_people": active, "people_without_current_rank": unranked}


from .contacts import LEGACY_FIELDS as CONTACT_FIELDS


def visible_person(actor, person, contacts=()):
    """Fail closed for stored/legacy contacts: only the shared contact reader may supply values."""
    person = {key: value for key, value in person.items() if key not in CONTACT_FIELDS | {'contacts'}}
    if not actor.permits('admin', 'coordinator'):
        fields = {'id', 'revision', 'display_name', 'given_name', 'family_name', 'active', 'title', 'tags', 'display_title',
                  'tag_ids',
                  'current_category_ids', 'current_programme_ids', 'current_rotation_type_ids', 'current_cohort_ids',
                  'colour', 'short_code', 'rota_name', 'rota_aliases', 'aliases', 'employee_number_redacted', 'directory_order'}
        if actor.permits('approver'):
            fields.add('directory_section')
        person = {key: value for key, value in person.items() if key in fields}
    if contacts:
        person['contacts'] = list(contacts)
        person.update({c['legacy_field']: c['value'] for c in contacts if c.get('legacy_field')})
    return person


def visible_people(db, actor, people, *, directory=False, prefetched_contacts=None):
    from .contacts import visible_contacts
    contacts = visible_contacts(db, actor, people, prefetched=prefetched_contacts)
    out = []
    for person in people:
        entry = visible_person(actor, person, contacts.get(person['id'], ()))
        if directory and 'directory_section' in person:
            entry['directory_section'] = person['directory_section']
        out.append(entry)
    return out


def visible_identity_references(db, actor, identity_ids, *, include_unaffiliated=False):
    """Resolve actor display names and permitted department-person IDs without substituting login handles."""
    identity_ids = {identity_id for identity_id in identity_ids if identity_id}
    if not identity_ids:
        return {}
    I, P, B = m.Identity, m.Person, m.RoleBinding
    linked_scope = and_(P.id == I.person_id, department_person(actor.organisation_id, actor.department_id))
    query = select(I.id, I.display_name, P.id, P.display_name).outerjoin(P, linked_scope).where(I.id.in_(identity_ids))
    if not include_unaffiliated:
        department_binding = select(B.id).where(B.identity_id == I.id, B.department_id == actor.department_id).exists()
        query = query.where((I.id == actor.identity_id) | department_binding)
    references = {}
    for identity_id, identity_name, linked_person_id, person_name in db.execute(query).all():
        if linked_person_id:
            person = visible_person(actor, {'id': linked_person_id, 'display_name': person_name})
            references[identity_id] = {'display_name': person.get('display_name'), 'person_id': linked_person_id}
        else:
            references[identity_id] = {'display_name': identity_name or None, 'person_id': None}
    return references


def visible_identity_names(db, actor, identity_ids):
    """Resolve department-affiliated actor names once, with the same person privacy projection as people reads."""
    return {identity_id: ref['display_name']
            for identity_id, ref in visible_identity_references(db, actor, identity_ids).items()}


def add_visible_identity_names(rows, names):
    return [{**row, 'by_name': names.get(row.get('by'))} for row in (rows or [])]


def with_adjustment_names(db, actor, workspace_record):
    adjustments = workspace_record.get('rule_adjustments') or []
    overrides = workspace_record.get('target_overrides') or []
    names = visible_identity_names(db, actor, [row.get('by') for row in (*adjustments, *overrides)])
    workspace_record['rule_adjustments'] = add_visible_identity_names(adjustments, names)
    workspace_record['target_overrides'] = add_visible_identity_names(overrides, names)
    return workspace_record


_issued_roles_cache = {}  # {publication id: roles}: a publication never changes, and one that was rolled back has another id
_ISSUED_ROLES_LOCK = Lock()


def issued_roles(db, publication_ids):
    """{publication id: {assignment id: role}} that these rotas were published with, where it is not the stored role. One
    published before roles were kept has none."""
    from packages.domain.supervision_teams import ROLES
    P = m.Publication
    found = {ident: roles for ident in publication_ids if (roles := _issued_roles_cache.get(ident)) is not None}
    if missing := set(publication_ids) - found.keys():
        for ident, shifts in db.execute(select(P.id, P.snapshot['shifts']).where(P.id.in_(missing))):
            found[ident] = {p['id']: p['role_on_duty'] for shift in shifts or () for p in shift.get('participants') or ()
                            if p.get('id') and p.get('role_on_duty') in ROLES}
        with _ISSUED_ROLES_LOCK:
            _issued_roles_cache.update(found)
            while len(_issued_roles_cache) > 64:
                del _issued_roles_cache[next(iter(_issued_roles_cache))]
    return found


def duty_ranks(db, department_id, shifts, zone, *, issued=False, roles=True):
    """Expose dated rank labels and roles on authorised duties without disclosing membership/contact rows. `issued`: all of
    these duties are of an issued rota, as one with a `publication_id` is; its roles are those it was issued with.
    `roles`: false for a reader who does not plan the rota; of the roles they get "trainee" only (`staff_place`)."""
    from datetime import timedelta
    from packages.domain.time import aware
    from packages.domain.supervision_teams import staff_places, with_duty_ranks

    pending = [s for s in shifts if any('rank' not in p for p in s['participants'])]
    if not pending:
        return shifts if roles else staff_places(shifts)
    people = {p['person_id'] for s in pending for p in s['participants'] if 'rank' not in p}
    first = min(aware(s['start']) for s in pending).astimezone(ZoneInfo(zone)).date()
    end = max(aware(s.get('end') or s['start']) for s in pending).astimezone(ZoneInfo(zone)).date() + timedelta(days=1)
    M, C, G, K = m.Membership, m.Category, m.CapabilityGrant, m.Capability
    memberships = [record(r) for r in db.scalars(select(M).where(M.department_id == department_id,
        M.person_id.in_(people), M.starts_on < end, M.ends_on.is_(None) | (M.ends_on > first)))]
    categories = {r.id: record(r) for r in db.scalars(select(C).where(C.department_id == department_id,
        C.id.in_({r['category_id'] for r in memberships})))} if memberships else {}
    def source(s):
        return s.get('publication_id') or s.get('workspace_id')
    kept = {source(s): s.get('publication_id') for s in pending if issued or s.get('publication_id')}
    if None in kept.values():  # the rota's own page names no publication on its duties
        P = m.Publication
        kept.update(db.execute(select(P.workspace_id, P.id).where(
            P.workspace_id.in_([rota for rota, publication in kept.items() if publication is None]))).all())
    given = issued_roles(db, set(kept.values()) - {None}) if kept else {}
    skills = {rule['capability_id'] for s in pending if roles and source(s) not in kept
              and (rule := ((s.get('type_snapshot') or {}).get('definition') or {}).get('supervision'))}
    grants = list(db.execute(select(G, K).join(K, K.id == G.capability_id).where(
        G.department_id == department_id, G.person_id.in_(people), G.capability_id.in_(skills), G.revoked.is_(False),
        G.starts_on < end, G.ends_on.is_(None) | (G.ends_on > first)))) if skills else []
    labelled = with_duty_ranks({
        'organisation': {'timezone': zone}, 'memberships': memberships, 'categories': categories,
        'types': {s.get('assignment_type_id'): {'department_id': department_id} for s in pending},
        'grants': [record(grant) for grant, _ in grants], 'capabilities': {skill.id: record(skill) for _, skill in grants},
    }, shifts, issued={ident: given.get(publication, {}) for ident, publication in kept.items()})
    return labelled if roles else staff_places(labelled)
