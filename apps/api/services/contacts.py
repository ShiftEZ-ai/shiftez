"""Department contact configuration, audited values and the single contact disclosure policy."""
import re
from datetime import date
from types import SimpleNamespace
from typing import Annotated
from urllib.parse import quote
from zoneinfo import ZoneInfo

from pydantic import StringConstraints, TypeAdapter, ValidationError
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.auth import department_person, person_access
from apps.api.errors import require
from apps.api.serialization import record, records_many
from packages.contracts import schemas as s
from .audit_log import erased_people
from .common import EMAIL_ADAPTER, expected, history, scoped, bump_inputs

LEGACY_FIELDS = frozenset(row['legacy_field'] for row in s.DEFAULT_CONTACT_TYPES)


def seed(db, department_id):
    for default in s.DEFAULT_CONTACT_TYPES:
        value = s.ContactTypeInput.model_validate({**{k: v for k, v in default.items() if k not in {'legacy_field', 'id'}},
                                                   'starts_on': date.min})
        db.add(m.ContactType(id=default['id'], department_id=department_id, legacy_field=default['legacy_field'],
                            **value.model_dump(mode='python', exclude={'dial', 'visibility', 'format'}),
                            dial=value.dial.model_dump(), visibility=value.visibility.model_dump(),
                            format=value.format.model_dump()))


def types(db, actor):
    rows = list(db.scalars(select(m.ContactType).where(m.ContactType.department_id == actor.department_id)
                          .order_by(m.ContactType.sort_order, m.ContactType.name, m.ContactType.id).limit(2001)))
    require(len(rows) <= 2000, 'CATALOGUE_LIMIT', 'Page the contact type catalogue before adding more types', 409)
    return rows


def permits(actor, visibility, person_id):
    """Return whether ``actor`` may see a person's contact value.

    A linked person always sees their own value; visibility settings only narrow
    disclosure to other people.
    """
    if actor.person_id is not None and actor.person_id == person_id:
        return True
    mode = visibility.get('mode', 'self_and_admins')
    return (mode == 'everyone' or mode == 'roles' and bool(actor.roles.intersection(visibility.get('roles', [])))
            or mode == 'self_and_admins' and actor.permits('admin'))


def can_edit(actor, typ, person_id):
    return actor.permits(*s.PERMISSIONS['catalogue.department']) or (
        actor.person_id == person_id and typ.edited_by == 'person_and_admins')


def two_numbers(text):
    """Whether what is written may be more than one number: read as one, it would dial a wrong one.

    A line break, a tab, a hyphen beside a space, "--" or ".." parts two. "4321-4325" is a range: groups of one length
    that begin alike, the second larger. "202-205-0123" is not: with three digits the number goes on after them.
    """
    if any(re.search(r'[\t\r\n\v\f\x85\u2028\u2029]|\s-|-\s|--|\.\.', gap)
           for gap in re.findall(r'(?<=[0-9])[^0-9]+(?=[0-9])', text)):
        return True
    return any(len(a) == len(b) and a[:2] == b[:2] and a < b and (len(a) > 3 or not goes_on)
               for a, b, goes_on in re.findall(r'(?<![0-9])(?=([0-9]+)-([0-9]+)([\s().-]*[0-9])?)', text))


# "+44" or "0044" before a bracket, but not Italy, San Marino and the Vatican, whose numbers keep their 0.
COUNTRY = r'\s*(?:\+|00)[\s.-]*(?!39|37[89])[1-9][0-9]{0,2}[\s.-]*'


def phone_number(value):
    """A written phone number as what is dialled and its extension, or None when it cannot be read for certain.

    "+44 (0)20 …": the 0 in brackets is dialled only without the country code. In Italian numbers it belongs to
    the number, so there it says nothing certain; nor does the longer bracket of "+44 (020) …". More than 13 digits
    without a country code are no one number.
    """
    number, extension = re.fullmatch(
        r'(.*?)(?:[\s,;(]*(?:extension|extn|ext|x)[\s.:]*([0-9]{1,15})\)?)?\s*', value, re.I | re.S).groups()
    if two_numbers(number):
        return None
    number = re.sub(rf'^({COUNTRY})\(\s*0\s*\)', r'\1', number)
    if re.search(r'[0-9].*\(\s*0\s*\)', number, re.S) or re.match(COUNTRY + r'\(\s*0', number):
        return None
    number = re.sub(r'[\s().-]', '', number)
    return (number, extension) if re.fullmatch(r'\+[1-9][0-9]{1,14}|00[1-9][0-9]{1,14}|[0-9]{1,13}', number) else None


def joined(typ, line, extension):
    return line + (',' if typ.dial.get('join') == 'pause' else ';') + extension


def dial_parts(typ, value):
    """Several extensions in one value ("4321 / 8765"), each with its own target: never one long number.

    A hyphen parts two only between spaces: "43-21" is one extension and "4321-4325" may be a range, so neither is read.
    """
    parts = [part for part in re.split(r'\s*[,;/]\s*|\s+-\s+', value.strip()) if part] if typ.kind == 'extension' else []
    return [{'value': part, 'dial_target': dial_target(typ, part)} for part in parts] if len(parts) > 1 else None


def dial_target(typ, value):
    action = s.CONTACT_KIND_ACTIONS.get(typ.kind)
    if action is None or typ.action_off or not value:
        return None
    if action == 'email':
        try:
            EMAIL_ADAPTER.validate_python(value)
        except ValidationError:
            return None
        return 'mailto:' + quote(value, safe='@.+-_')
    # Dial targets never interpret service codes, URI parameters or injected headers.
    if typ.kind == 'phone':
        read = phone_number(value)
        return read and 'tel:' + (joined(typ, *read) if read[1] else read[0])
    line = typ.dial.get('line', '')
    if re.fullmatch(r'[0-9]{1,15}', value):
        if not line:
            return 'tel:' + value
        if not re.fullmatch(r'\+[1-9][0-9]{1,14}', line):
            return None
        return 'tel:' + joined(typ, line, value)
    return None


def anonymised(db, actor, people):
    """Which of these people had their details removed, in this organisation or earlier in this transaction."""
    return (set(db.scalars(erased_people(actor.organisation_id, people)))
            | db.info.get('anonymised_people', set()).intersection(people))


def refuse_refill(db, actor, person, values, current):
    """Contact values removed with a leaver's details stay removed, whichever edit, import or Undo carries them."""
    if any(value and value != current.get(field) for field, value in values.items()):
        require(not _batch_anonymised(db, actor, person), 'PERSON_ANONYMISED',
                'This person’s details were removed; contact details cannot be added again', 409)


def _batch_anonymised(db, actor, person):
    bulk = db.info.get('bulk')
    targets = db.info.get('bulk_department_people', {}).get(actor.department_id, {})
    if bulk is None or person.id not in targets:
        return bool(anonymised(db, actor, {person.id}))
    # The writer lock keeps other transactions out, so only this batch can add to the people read here.
    stored = bulk.setdefault('stored_anonymised', {})
    if actor.department_id not in stored:
        stored[actor.department_id] = anonymised(db, actor, targets.keys())
    return person.id in stored[actor.department_id] or person.id in db.info.get('anonymised_people', ())


def _contact_people_and_removed(db, actor, people):
    """Resolve department-scoped people, unshared legacy eligibility, and erased status in one read."""
    other = select(m.Department.id).where(
        m.Department.organisation_id == actor.organisation_id,
        m.Department.id != actor.department_id,
        department_person(actor.organisation_id, m.Department.id)).correlate(m.Person).exists()
    # Second barrier (D67): person.anonymise empties the stored values and keeps the rows and earlier evidence. A
    # removed person's contacts stay hidden here whatever a stored row holds.
    erased = erased_people(actor.organisation_id, people)
    rows = db.execute(select(m.Person.id, ~other, m.Person.id.in_(erased)).where(
        m.Person.id.in_(people), department_person(actor.organisation_id, actor.department_id))).all()
    scoped = {pid for pid, _, _ in rows}
    if '' in people:  # Import previews use an empty person to resolve contact-type defaults.
        scoped.add('')
    unshared = {pid for pid, is_unshared, _ in rows if is_unshared}
    removed = ({pid for pid, _, is_removed in rows if is_removed}
               | db.info.get('anonymised_people', set()).intersection(people))
    return scoped, unshared, removed


def visible_contacts(db, actor, people, *, include_empty=False, prefetched=None):
    """Batched reads independent of the number of people; never trust a stored contact projection."""
    people = {p['id']: p for p in people}
    result = {pid: [] for pid in people}
    if not people:
        return result
    if prefetched is not None:
        acquired = prefetched
        tz = (prefetched['organisation'][0]['timezone'] if prefetched.get('organisation')
              else db.get(m.Organisation, actor.organisation_id).timezone)
    else:
        acquired = records_many(db, {
            'organisation': (m.Organisation, m.Organisation.id == actor.organisation_id),
            'types': (m.ContactType, m.ContactType.department_id == actor.department_id),
            'rows': (m.PersonContact, (m.PersonContact.department_id == actor.department_id)
                     & m.PersonContact.person_id.in_(people)),
        })
        tz = acquired['organisation'][0]['timezone']
    require(len(acquired['types']) <= 2000, 'CATALOGUE_LIMIT', 'Page the contact type catalogue before adding more types', 409)
    today_iso = m.now().astimezone(ZoneInfo(tz)).date().isoformat()
    configured = [SimpleNamespace(**row) for row in sorted(
        acquired['types'], key=lambda r: (r['sort_order'], r['name'], r['id']))]
    scoped, legacy, removed = _contact_people_and_removed(db, actor, people)
    values = {(row['person_id'], row['contact_type_id']): SimpleNamespace(**row)
              for row in acquired['rows'] if row['person_id'] in scoped}
    for typ in configured:
        starts_on = typ.starts_on.isoformat() if isinstance(typ.starts_on, date) else typ.starts_on
        ends_on = typ.ends_on.isoformat() if isinstance(typ.ends_on, date) else typ.ends_on
        if not typ.active or starts_on > today_iso or ends_on is not None and ends_on <= today_iso:
            continue
        for pid, person in people.items():
            if pid not in scoped or pid in removed:
                continue
            row = values.get((pid, typ.id))
            # Compatibility for legacy writers/fixtures until all consumers use the typed command.
            value = row.value if row else person.get(typ.legacy_field, '') if pid in legacy and typ.legacy_field else ''
            if not value and not include_empty or not permits(actor, typ.visibility, pid):
                continue
            if row and row.visibility_override and typ.person_may_change and not permits(actor, row.visibility_override, pid):
                continue
            parts = dial_parts(typ, value)
            result[pid].append({'id': row.id if row else None, 'revision': row.revision if row else None,
                'contact_type_id': typ.id, 'name': typ.name, 'kind': typ.kind, 'icon': typ.icon,
                'sort_order': typ.sort_order, 'value': value, 'dial_target': dial_target(typ, value),
                **({'dial_parts': parts} if parts else {}),
                'can_edit': can_edit(actor, typ, pid), 'legacy_field': typ.legacy_field})
    return result


def contact_people(db, actor, people):
    """Legacy values can be attributed to a department only for unshared people."""
    other = select(m.Department.id).where(
        m.Department.organisation_id == actor.organisation_id,
        m.Department.id != actor.department_id,
        department_person(actor.organisation_id, m.Department.id)).correlate(m.Person).exists()
    rows = db.execute(select(m.Person.id, ~other).where(
        m.Person.id.in_(people), department_person(actor.organisation_id, actor.department_id))).all()
    scoped = {pid for pid, _ in rows}
    if '' in people:  # Import previews use an empty person to resolve contact-type defaults.
        scoped.add('')
    return scoped, {pid for pid, unshared in rows if unshared}


def contact_rows(db, actor, people):
    return {(row.person_id, row.contact_type_id): row for row in db.scalars(select(m.PersonContact).where(
        m.PersonContact.department_id == actor.department_id, m.PersonContact.person_id.in_(people)))}


def _legacy_state(db, actor, people):
    scoped, unshared = contact_people(db, actor, people)
    configured = {typ.legacy_field: typ for typ in types(db, actor) if typ.legacy_field}
    return scoped, unshared, contact_rows(db, actor, scoped), configured


def _clear_batch_contacts(db, *_):
    if bulk := db.info.get('bulk'):
        bulk.pop('legacy_contacts', None)


def _batch_legacy_state(db, actor, people):
    bulk = db.info.get('bulk')
    targets = db.info.get('bulk_department_people', {}).get(actor.department_id, {})
    if bulk is None or not people <= targets.keys():
        return None
    # Use the same affiliation and fallback rules as the single-person writer.
    if not db.info.get('legacy_contact_events'):
        event.listen(db, 'after_flush', _clear_batch_contacts)
        event.listen(db, 'after_soft_rollback', _clear_batch_contacts)
        db.info['legacy_contact_events'] = True
    key = (actor.organisation_id, actor.department_id)
    states = bulk.setdefault('legacy_contacts', {})
    if key not in states:
        states[key] = _legacy_state(db, actor, targets)
    return states[key]


def legacy_values(db, actor, people):
    if not people:
        return {}, set()
    _, unshared, rows, configured = (_batch_legacy_state(db, actor, people.keys())
                                     or _legacy_state(db, actor, people))
    mappings = {field: typ.id for field, typ in configured.items()}
    values = {pid: {field: row.value if (row := rows.get((pid, mappings.get(field)))) is not None
                    else getattr(person, field) if pid in unshared else '' for field in LEGACY_FIELDS}
              for pid, person in people.items()}
    return values, unshared.intersection(people)


def validate_value(typ, value):
    require(not typ.required or bool(value), 'CONTACT_REQUIRED', 'This contact type requires a value', 422)
    if not value:
        return
    fmt = s.ContactFormat.model_validate(typ.format)
    try:
        TypeAdapter(Annotated[str, StringConstraints(max_length=fmt.max_length, pattern=fmt.pattern)]).validate_python(value)
    except ValidationError:
        require(False, 'CONTACT_FORMAT', 'The contact does not match this type’s configured format', 422)
    if typ.legacy_field:
        limit = m.Person.__table__.columns[typ.legacy_field].type.length
        require(len(value) <= limit, 'CONTACT_FORMAT', 'This value exceeds the legacy contact field capacity', 422)


def sync_legacy(db, actor, person, values, reason):
    """Write through to the contact types in the actor's department."""
    if not values:
        return
    batch = _batch_legacy_state(db, actor, {person.id})
    if batch and person.id in batch[0]:
        _, _, existing, mappings = batch
        configured = [typ for field, typ in mappings.items() if field in values]
    else:
        configured = list(db.scalars(select(m.ContactType).where(
            m.ContactType.department_id == actor.department_id, m.ContactType.legacy_field.in_(values))))
        existing = contact_rows(db, actor, [person.id])
    for typ in configured:
        value = values[typ.legacy_field]
        row = existing.get((person.id, typ.id))
        if row and row.value == value or row is None and not value:
            continue
        validate_value(typ, value)
        if row:
            row.value, row.revision = value, row.revision + 1
        else:
            row = m.PersonContact(person_id=person.id, department_id=actor.department_id, contact_type_id=typ.id, value=value)
            db.add(row)
            existing[person.id, typ.id] = row
        history(db, actor, 'person_contacts', row, reason)


def set_contact(db, actor, command):
    value = s.PersonContactInput.model_validate(command.payload)
    person = person_access(db, actor, value.person_id)
    typ = scoped(db, m.ContactType, value.contact_type_id, actor)
    require(can_edit(actor, typ, person.id), 'FORBIDDEN', 'You cannot edit this contact', 403)
    visible = visible_contacts(db, actor, [record(person)], include_empty=True)
    current = next((c for c in visible[person.id] if c['contact_type_id'] == typ.id), None)
    require(current is not None,
            'FORBIDDEN', 'This contact is not visible to you', 403)
    require(typ.active, 'CONTACT_TYPE_INACTIVE', 'Choose an active contact type', 422)
    require(value.visibility_override is None or typ.person_may_change,
            'CONTACT_VISIBILITY', 'This type does not allow a personal visibility override', 422)
    validate_value(typ, value.value)
    row = db.scalar(select(m.PersonContact).where(m.PersonContact.department_id == actor.department_id,
        m.PersonContact.person_id == person.id, m.PersonContact.contact_type_id == typ.id))
    require(command.target_id is None or row is not None and command.target_id == row.id,
            'NOT_FOUND', 'Contact not found', 404)
    previous = {'person_id': person.id, 'contact_type_id': typ.id, 'value': current['value'],
                'visibility_override': row.visibility_override if row else None, 'reason': value.reason}
    if row:
        expected(row, command.expected_revision)
        row.revision += 1
    else:
        require(command.expected_revision is None, 'STALE_REVISION', 'This contact has not been created', 409)
        row = m.PersonContact(person_id=person.id, department_id=actor.department_id, contact_type_id=typ.id)
        db.add(row)
    row.value = value.value
    row.visibility_override = value.visibility_override.model_dump() if value.visibility_override else None
    history(db, actor, 'person_contacts', row, value.reason)
    if (typ.legacy_field and getattr(person, typ.legacy_field) != row.value
            and person.id in contact_people(db, actor, {person.id})[1]):
        setattr(person, typ.legacy_field, row.value)
        person.revision += 1
        history(db, actor, 'people', person, value.reason)
    bump_inputs(db, actor)
    return {'record': record(row), 'undo': {'kind': 'person.contact.set', 'target_id': row.id,
            'expected_revision': row.revision, 'payload': previous}, 'message': 'Contact saved.'}


def reply_person(node, parent=None):
    """The person whose values one part of a kept reply holds; `parent`: the one of the part around it."""
    if node.get('person_id'):
        return node['person_id']
    if node.get('id') and 'display_name' in node:
        return node['id']
    if node.get('id') and isinstance(node.get('previous'), dict):
        return node['id']  # A staff import keeps each updated person's earlier values for its Undo.
    if isinstance(node.get('record'), dict):
        return reply_person(node['record'], parent)
    if isinstance(node.get('person'), dict) and node['person'].get('id'):
        return node['person']['id']
    if isinstance(node.get('payload'), dict) and node['payload'].get('catalogue') == 'people':
        return node.get('target_id') or parent
    return parent


def redact_reply(db, actor, result):
    """Reauthorize retained edit/Undo replies as one batch without changing stored evidence."""
    people = set()

    def collect(node, parent=None):
        if isinstance(node, dict):
            pid = reply_person(node, parent)
            if pid:
                people.add(pid)
            for value in node.values():
                collect(value, pid)
        elif isinstance(node, list):
            for value in node:
                collect(value, parent)
    collect(result)
    if not people:
        return result
    rows = [record(p) for p in db.scalars(select(m.Person).where(
        department_person(actor.organisation_id, actor.department_id), m.Person.id.in_(people)))]
    visible = visible_contacts(db, actor, rows, include_empty=True)
    allowed = {pid: {c['contact_type_id'] for c in values} for pid, values in visible.items()}
    fields = {pid: {c['legacy_field'] for c in values} for pid, values in visible.items()}

    def filtered(node, parent=None):
        if isinstance(node, list):
            return [filtered(value, parent) for value in node]
        if not isinstance(node, dict):
            return node
        pid = reply_person(node, parent)
        hidden = node.get('contact_type_id') and node['contact_type_id'] not in allowed.get(pid, set())
        out = {}
        for key, value in node.items():
            if key in LEGACY_FIELDS and key not in fields.get(pid, set()) or hidden and key == 'value':
                continue
            if key == 'contacts' and isinstance(value, list):
                value = [c for c in value if c.get('contact_type_id') in allowed.get(pid, set())]
            if key == 'previous_values' and isinstance(value, list) and isinstance(node.get('records'), list):
                out[key] = [filtered(before, reply_person(saved, pid))
                            for before, saved in zip(value, node['records'])]
                continue
            if key == 'undo' and isinstance(value, dict):
                payload = value.get('payload') or {}
                if payload.get('contact_type_id') and payload['contact_type_id'] not in allowed.get(pid, set()):
                    continue
            out[key] = filtered(value, pid)
        return out
    return filtered(result)
