"""SQL subject filtering for direct person-record audit history; actors are a separate filter."""
from sqlalchemy import JSON, String, case, cast, column, func, literal, or_, select, union
from sqlalchemy.dialects.postgresql import JSONB

from apps.api import models as m
from apps.api.auth import person_access
from apps.api.serialization import json_array_rows

_SINGLE = ('record', 'pattern', 'wish', 'swap')
_ARRAYS = (('records', True), ('created', True), ('created_ids', False), ('ended', True),
           ('removed_ids', False), ('added', True), ('removed', True))


def _postgres_subject(db, ids):
    receipt = m.CommandReceipt
    # Enumerate only present keys. Look up each value on the original JSON so a duplicate
    # key still means its last value, and unrelated payloads never need conversion to JSONB.
    root = case((func.json_typeof(receipt.result) == 'object', receipt.result), else_=literal({}, JSON))
    keys = func.json_object_keys(root).table_valued(column('key', String)).render_derived(name='subject_keys')
    key = keys.c.key
    value = receipt.result[key]
    items = json_array_rows(db, value, 'subject_items')
    item = cast(items.c.value, JSONB)
    id_arrays = [name for name, objects in _ARRAYS if not objects]
    target = case((key.in_(id_arrays), item[()].as_string()), else_=item['id'].as_string())
    has_item = select(literal(1)).select_from(items).where(target.in_(ids)).correlate(receipt, keys).exists()
    matches = case((key.in_(_SINGLE), value['id'].as_string().in_(ids)),
                   (key.in_([name for name, _ in _ARRAYS]), has_item))
    return select(literal(1)).select_from(keys).where(matches).correlate(receipt).exists()


def _sqlite_subject(ids):
    receipt = m.CommandReceipt

    def array_has_subject(key, objects):
        items = func.json_each(receipt.result[key]).table_valued('value', 'type').alias('subject_' + key)
        target = items.c.value
        if objects:
            target = case((items.c.type == 'object', func.json_extract(target, '$.id')))
        return select(literal(1)).select_from(items).where(target.in_(ids)).correlate(receipt).exists()

    return or_(*(receipt.result[key]['id'].as_string().in_(ids) for key in _SINGLE),
               *(array_has_subject(key, objects) for key, objects in _ARRAYS))


def for_person(db, actor, query, person_id):
    person_access(db, actor, person_id)
    identities = select(m.Identity.id).where(m.Identity.person_id == person_id).correlate(None)
    targets = [select(literal(person_id).label('id')), identities]
    for cls in (m.Membership, m.Eligibility, m.CapabilityGrant, m.ProgrammeMembership, m.Rotation,
                m.Mentorship, m.Availability, m.RequestRecord, m.AvailabilityPattern, m.StaffWish,
                m.PolicyException, m.CalendarFeed, m.TraineeNote):
        who = cls.person_id == person_id
        if cls is m.Mentorship:
            who = or_(who, cls.mentor_id == person_id)
        targets.append(select(cls.id).where(cls.department_id == actor.department_id, who))
    targets.append(select(m.SwapRequest.id).where(m.SwapRequest.department_id == actor.department_id,
        or_(m.SwapRequest.proposer_person_id == person_id, m.SwapRequest.recipient_person_id == person_id)))
    targets.append(select(m.RoleBinding.id).where(m.RoleBinding.department_id == actor.department_id,
                                                m.RoleBinding.identity_id.in_(identities)))
    # Undo can remove a newly created dated fact. Its history snapshot still binds its ID to the person.
    H = m.DefinitionHistory
    targets.append(select(H.object_id).where(H.department_id == actor.department_id,
        or_(H.snapshot['person_id'].as_string() == person_id, H.snapshot['mentor_id'].as_string() == person_id)))
    ids = select(union(*targets).cte('person_record_ids').c.id)
    E, R = m.AuditEvent, m.CommandReceipt

    # Legacy creates often have no event target. Read ONLY result IDs in SQL, never return receipt payloads.
    created = _postgres_subject(db, ids) if db.get_bind().dialect.name == 'postgresql' else _sqlite_subject(ids)
    receipt = select(R.id).where(R.department_id == actor.department_id,
        R.id == E.detail['receipt_id'].as_string(), created).correlate(E).exists()
    return query.where(or_(E.target_id.in_(ids), receipt))
