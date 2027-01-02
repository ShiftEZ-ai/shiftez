"""People who have left and whose details were removed (leavers.anonymise), as readers of a frozen record see them.

A publication and its check keep what they recorded; nothing here writes to them. When an answer is made from one, each
such person carries today's label instead of the recorded name. A person who was only renamed keeps the issued name."""
import re

from sqlalchemy import BigInteger, JSON, Integer, Text, case, cast, column, false, func, literal, null, select, true, union_all

from apps.api import models as m
from apps.api.snapshots import _id_in, holds_escaped_nul
from .audit_log import erased_people, former_staff_label

# Recorded on a person's row beside the name, by this release or an earlier one; each describes them.
DETAILS = ('given_name', 'family_name', 'title', 'display_title', 'work_email', 'work_phone', 'work_extension', 'staff_number',
           'employee_number', 'pager', 'contacts', 'directory_section', 'short_code', 'rota_name', 'rota_aliases', 'aliases',
           'tags', 'colour')
SIGN_IN = ('username', 'email', 'subject')  # of their account, in the reply of a command about it

# Beside words, a record holds codes and references. They are never rewritten, whatever they contain.
NOT_WORDS = ('id', 'ids', 'code', 'key', 'keys', 'kind', 'status', 'hash', 'fingerprint', 'token', 'at', 'on')

# A name or label is a person's, or that of a rule, which can be for one person, only where the word before it says so. Any
# other one, a new field too, is that of a place, a clinic, a duty type or a rota, and stays whatever it contains.
NAMES = ('name', 'names', 'label', 'labels')
OF_PEOPLE = ('person', 'people', 'display', 'who', 'by', 'actor', 'author', 'owner', 'partner', 'proposer', 'recipient', 'replacement',
             'reporter', 'supervisor', 'rule', 'rules', 'policy', 'policies', 'lines', 'goals', 'sources',
             'finding_details')


def left(db, person_ids):
    """Those of these people whose details were removed, with the name they carry now. The audited removal decides, as in
    audit_log.erased_people, not the wording of a name."""
    P, ids = m.Person.__table__.c, sorted(set(person_ids))
    if not ids:
        return {}
    organisation = select(P.organisation_id).where(P.id == ids[0]).scalar_subquery()
    return {pid: name for start in range(0, len(ids), 500) for part in (ids[start:start + 500],) for pid, name in db.execute(
        select(P.id, P.display_name).where(P.id.in_(part), P.organisation_id == organisation, P.id.in_(erased_people(organisation, part))))}


def of_publication(db, publication):
    """Those people of one publication, read once per request."""
    held = db.info.setdefault('former_staff', {})
    if publication.id not in held:
        held[publication.id] = left(db, publication.snapshot.get('people') or ())
    return held[publication.id]


def emptied(row, name, fields=DETAILS):
    """A row recorded about a person who left: the name they carry now and none of their details. Everything else stays."""
    return {**row, **{key: name for key in ('display_name', 'person_name') if row.get(key)},
            **{key: type(row[key])() for key in fields if row.get(key)}}


def person_versions(db, person_id, versions):
    """The saved versions of one person for a reader. The stored ones keep what they recorded."""
    name = left(db, [person_id]).get(person_id)
    return [{**row, 'snapshot': emptied(row['snapshot'], name)} for row in versions] if name else versions


def return_notes(db, notes):
    """Why each of these rotas or changes of one organisation was returned, or None. One query names all authors who left
    since as they are now."""
    P, I, authors = m.Person, m.Identity, {note['by'] for note in notes if note and note.get('by_name') and note.get('by')}
    if not authors:
        return notes
    organisation = select(P.organisation_id).join(I, I.person_id == P.id).where(I.id.in_(authors)).limit(1).scalar_subquery()
    with db.no_autoflush:
        names = dict(db.execute(select(I.id, P.display_name).join(P, I.person_id == P.id).where(
            I.id.in_(authors), P.id.in_(erased_people(organisation)))).all())
    return [{**note, 'by_name': names[note['by']]} if note and note.get('by_name') and note.get('by') in names else note for note in notes]


def _name(recorded):
    name = recorded.get('display_name') if isinstance(recorded, dict) else recorded
    return name if isinstance(name, str) else ''


def _mentioned(value, ids, found=None):
    """Collect matching keys and string values into one set for the whole scan."""
    if found is None:
        found = set()
    if isinstance(value, str):
        if value in ids:
            found.add(value)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key in ids:
                found.add(key)
            _mentioned(item, ids, found)
    elif isinstance(value, list):
        for item in value:
            _mentioned(item, ids, found)
    return found


def _field(key, name, item):
    """What `name` in `item`, itself kept under `key`, is called: "locations_name" for the name in a list of locations."""
    if name in NAMES:
        return 'person_name' if 'person_id' in item else f'{key}_{name}'
    return name if str(name).isidentifier() else key  # a list by id has the name of the list


def _of_something_else(field):
    what, _, last = field.rpartition('_')
    return field == 'tags' or last in NAMES and what.rpartition('_')[2] not in OF_PEOPLE


def _names_of_others(value, names, key=''):
    """The names of places, duty types and so on in `value` that contain one of these names of people."""
    if isinstance(value, dict):
        return set().union(*(_names_of_others(child, names, _field(key, name, value)) for name, child in value.items()))
    if isinstance(value, list):
        return set().union(*(_names_of_others(child, names, key) for child in value))
    return {value} if isinstance(value, str) and _of_something_else(key) and any(name in value and name != value for name in names) else set()


def without_patches(value):
    """`value` without the patches of a Fix list. A part of a changed row can hold a name with no person's id beside it, and
    a digest of the whole list goes with it, so nothing in one is reworded: its reader reads the list again."""
    if isinstance(value, dict):
        return {key: without_patches(child) for key, child in value.items() if key != 'lean_patch'}
    return [without_patches(child) for child in value] if isinstance(value, list) else value


def with_current_labels(db, value, people, *, gone=None):
    """A copy of `value` for a reader. `people`: the recorded id -> name, or person row, of the same record."""
    gone = left(db, people or ()) if gone is None else {pid: name for pid, name in gone.items() if pid in people}
    if not gone:
        return value
    names = {pid: _name(row) for pid, row in people.items()}
    former = {names[pid] for pid in gone} - {''}
    longer = {name for name in {*names.values()} - former if any(one in name for one in former)}  # a colleague's, with one of these in it
    others = '|'.join(re.escape(name) for name in sorted(_names_of_others(value, former) | longer, key=len, reverse=True))

    def words_of(ids):
        pids = {pid for pid in ids if names[pid]}
        kept = {names[pid] for pid in pids if pid not in gone}  # a colleague of the same name: the words stay
        shown_as = {}
        for pid in sorted(pids):
            if pid in gone and names[pid] not in kept:
                shown_as[names[pid]] = gone[pid] if names[pid] not in shown_as else former_staff_label()  # two of one name
        # A sentence can say the name of a clinic or of a colleague as well: that one is found first, and stays.
        return [(re.compile(rf'(?<!\w)(?:({others})|{re.escape(name)})(?!\w)' if others else rf'(?<!\w)()?{re.escape(name)}(?!\w)'), text)
                for name, text in sorted(shown_as.items(), key=lambda pair: (-len(pair[0]), pair[0]))]

    def person(pid, row):
        if not isinstance(row, dict):
            return gone[pid]
        return emptied(row, gone[pid])

    def entry(item, key, owner=()):
        return shown(item, words_of({*owner, *_mentioned(item, names.keys())}), key)

    def shown(item, words=None, key='', owner=()):
        """`words` is None outside every entry. A list there holds entries, such as findings, rows or sessions, and so do the
        `sources` of a Fix list, one for each rule: the names in the words of one belong to the people it mentions by id, and
        to the `owner` under whose id the list is kept."""
        if isinstance(item, dict):
            if words is None and key == 'sources':
                return {name: entry(child, key) for name, child in item.items()}
            result = {name: child if name == 'undo'  # its command is accepted only as it was saved
                      else person(name, child) if name in gone and names[name] and _name(child) == names[name]
                      else shown(child, words, _field(key, name, item), (name,) if name in names else owner)
                      for name, child in item.items() if name != 'lean_patch'}  # as without_patches
            if key in ('schedule_sessions', 'finding_details') and 'person_ids' in item:
                # Two colleagues can have the same name even on this duty. Older findings may
                # have omitted unknown names, so never guess the alignment of a short list.
                field = 'people' if key == 'schedule_sessions' else 'person_names'
                ids, labels = item['person_ids'], item.get(field, [])
                if len(ids) != len(labels):
                    labels = [''] * len(ids)
                result[field] = [gone.get(pid, label) for pid, label in zip(ids, labels, strict=True)]
            pid = next((item[name] for name in ('person_id', 'id') if isinstance(item.get(name), str) and item[name] in gone), None)
            own_name = pid and (item.get('id') == pid or key == 'fairness' and item.get('person_id') == pid)
            for name in ('display_name', 'person_name', *(('name',) if own_name else ())):
                if pid and result.get(name):
                    result[name] = gone[pid]
            return emptied(result, gone[pid]) if pid and item.get('id') == pid else result
        if isinstance(item, list):
            # A rota is itself a list entry. Scope nested finding text to its own people.
            if key in ('findings', 'finding_details'):
                return [entry(child, key) for child in item]
            return [entry(child, key, owner) if words is None else shown(child, words, key) for child in item]
        if words and isinstance(item, str) and key.rpartition('_')[2] not in NOT_WORDS and not _of_something_else(key):
            for pattern, text in words:
                item = pattern.sub(lambda match, text=text: match[1] or text, item)
        return item
    return shown(value)


def checked(db, validation, people=None):
    """A saved check for a reader. `people`: those of its publication; without them, the ones it recorded itself."""
    return with_current_labels(db, validation, people or ((validation or {}).get('fix_list_context') or {}).get('people'))


def _without_earlier_names(db, organisation_id, answer, gone):
    """An `answer` that recorded nobody's name beside their id: each name that those who left have had is taken for theirs."""
    P, H = m.Person, m.DefinitionHistory
    people = dict(db.execute(select(P.id, P.display_name).where(P.organisation_id == organisation_id)).all())
    names = {pid: {} for pid in gone}
    for pid, name in db.execute(select(H.object_id, H.snapshot['display_name'].as_string()).where(
            H.kind == 'people', H.object_id.in_(gone)).order_by(H.object_id, H.object_revision)):
        if name and name != gone[pid]:
            names[pid][name] = True
    names = {pid: sorted(had, key=len, reverse=True) for pid, had in names.items()}  # one can be a part of another
    for turn in range(max(1, *map(len, names.values()))):
        now = {pid: had[turn] if turn < len(had) else gone[pid] for pid, had in names.items()}
        answer = with_current_labels(db, answer, {**people, **now}, gone=gone)
    return answer


def of_run(db, actor, job_id, answer):
    """A job's answer for a reader. The people it recorded are read only where the answer is about one who left."""
    organisation = actor.organisation_id
    erased = set(db.scalars(erased_people(organisation)))
    if not erased:
        return answer
    answer = without_patches(answer)
    gone = left(db, _mentioned(answer, erased))
    if not gone:
        return answer
    # Only an Auto-schedule run records its people beside its answer.
    people = db.scalar(select(m.Job.input_snapshot['people']).where(m.Job.id == job_id)) if job_id else None
    answer = (with_current_labels(db, answer, people, gone=gone) if people
              else _without_earlier_names(db, organisation, answer, gone))
    result = answer.get('result') if isinstance(answer, dict) else None
    if isinstance(result, dict) and result.get('changes_by_cause'):
        # A row here has its cause's sentence and id, and only the cause names its people by id.
        said = {cause['id']: cause.get('sentence') for cause in (result.get('fix_list_before') or {}).get('causes') or []}
        answer = {**answer, 'result': {**result, 'changes_by_cause': [
            {**row, 'sentence': said.get(row.get('cause_id'), row.get('sentence'))} for row in result['changes_by_cause']]}}
    return answer


def of_job_reply(db, actor, reply):
    """A command's reply, new or kept in its receipt: the job in it and what changed since a run, as on the job's page."""
    job, since = reply.get('job'), reply.get('reconciliation')
    ident = job.get('id') if isinstance(job, dict) else None
    return {**reply, **({'job': of_run(db, actor, ident, job)} if ident else {}),
            **({'reconciliation': of_run(db, actor, ident, since)} if since else {})} if ident or since else reply


def _of_people(db, organisation_id, value):
    """The people in `value` who left, by their own id and by that of their accounts."""
    erased, I = set(db.scalars(erased_people(organisation_id))), m.Identity
    if not erased:
        return {}, {}
    accounts = dict(db.execute(select(I.id, I.person_id).where(I.person_id.in_(erased_people(organisation_id)))).all())
    found = _mentioned(value, erased | accounts.keys())
    gone = left(db, {accounts.get(ident, ident) for ident in found})
    return gone, {**{pid: pid for pid in gone}, **{ident: pid for ident, pid in accounts.items() if pid in gone}}


def _own_values_emptied(value, gone, person_of):
    """A copy of a kept reply, its Undo too, in which the values saved from the rows of those who left are empty."""
    from .contacts import reply_person

    def whose(node, owner):
        row = node['record'] if isinstance(node.get('record'), dict) else node
        # A leave or a fact of theirs has words and tags too, which are not on their row.
        found = reply_person(node, owner) if 'display_name' in row or not row.get('person_id') else None
        return found if isinstance(found, str) else None  # free fields of a record can have any shape

    def own(node, owner=None):
        if isinstance(node, list):
            return [own(part, owner) for part in node]
        if not isinstance(node, dict):
            return node
        owner, values, saved = whose(node, owner), node.get('previous_values'), node.get('records')
        result = {key: own(part, owner) for key, part in node.items()}
        if isinstance(values, list) and isinstance(saved, list) and len(values) == len(saved):
            result['previous_values'] = [own(part, whose(row, owner) if isinstance(row, dict) else owner) for part, row in zip(values, saved)]
        pid = person_of.get(owner)
        return emptied(result, gone[pid], (*DETAILS, *SIGN_IN)) if pid else result
    return own(value)


def of_reply(db, actor, reply):
    """A command's kept reply for a reader."""
    gone, person_of = _of_people(db, actor.organisation_id, reply)
    if not gone:
        return reply
    result = _own_values_emptied(reply, gone, person_of)
    # Each row of a list is about the people it mentions; whatever else the reply says is about all of them.
    lists = {key: value for key, value in result.items() if isinstance(value, list)}
    rest = {**{key: value for key, value in result.items() if key not in lists}, '_people': [*gone]}
    shown = _without_earlier_names(db, actor.organisation_id, {**lists, '': [rest]}, gone)
    shown.update(shown.pop('')[0])
    return {key: shown[key] for key in reply if key in shown}


def of_reports(db, actor, reports):
    """Saved comparisons of rotas for a reader, all in one read."""
    erased = set(db.scalars(erased_people(actor.organisation_id)))
    if not erased:
        return reports
    gone = left(db, _mentioned(reports, erased))
    if not gone:
        return reports
    # A list starts a name scope per entry. Keep the scope on each fairness row, not the entire report.
    indexed = {str(index): report for index, report in enumerate(reports)}
    shown = list(_without_earlier_names(db, actor.organisation_id, without_patches(indexed), gone).values())
    # Keep the positions paired with labels, removing identifiers only after all historical names were checked.
    for report in shown:
        for side in [*report.get('rotas', []), *report.get('frontend', report).get('sides', [])]:
            for collection in ('schedule_sessions', 'finding_details'):
                for row in side.get(collection, []):
                    if 'person_ids' in row:
                        row['person_ids'] = ['' if pid in gone else pid for pid in row['person_ids']]
    return shown


def benchmark_reply(db, actor, reply):
    """Apply the same labels and identifier removal to fresh and replayed benchmark commands."""
    report, = of_reports(db, actor, [reply['benchmark']])
    return {**reply, 'benchmark': report}


def of_publications(db, publication_ids, *, department_id=None):
    """publication id -> those of its people who left, with their names now. One query, for a key as well as for a reader."""
    PP, person, ids = m.PublicationPerson, m.Person, sorted(set(publication_ids))
    if not ids:
        return {}
    if department_id is not None:
        organisation = select(m.Department.organisation_id).where(m.Department.id == department_id).scalar_subquery()
        scoped_ids = select(m.Publication.id).where(m.Publication.id.in_(ids), m.Publication.department_id == department_id)
    else:
        organisation = select(m.Department.organisation_id).join(m.Publication, m.Publication.department_id == m.Department.id).where(
            m.Publication.id == ids[0]).scalar_subquery()
        scoped_ids = ids
    found = {}
    for ident, pid, name in db.execute(select(PP.publication_id, person.id, person.display_name).join(person, person.id == PP.person_id)
            .where(PP.publication_id.in_(scoped_ids), person.organisation_id == organisation, person.id.in_(erased_people(
                organisation, select(PP.person_id).where(PP.publication_id.in_(scoped_ids)))))
            .distinct().order_by(PP.publication_id, person.id)):
        found.setdefault(ident, {})[pid] = name
    return found


def _publication_scope(ids, department_id=None):
    P = m.Publication
    return (P.id.in_(ids), *((P.department_id == department_id,) if department_id is not None else ()))


def _publication_people(db, ids, *, department_id=None):
    """Read only snapshot.people for publications with removed staff, falling back on PostgreSQL escaped NUL."""
    if not ids:
        return {}
    P = m.Publication
    pg = db.get_bind().dialect.name == 'postgresql'
    escaped = holds_escaped_nul(db, P.snapshot)
    recorded = case((~escaped, P.snapshot['people']), else_=cast(null(), JSON)) if pg else P.snapshot['people']
    people, fallback = {}, []
    for ident, has_nul, value in db.execute(select(P.id, escaped, recorded).where(*_publication_scope(ids, department_id))):
        if has_nul:
            fallback.append(ident)
        else:
            people[ident] = value
    if fallback:
        for ident, snapshot in db.execute(select(P.id, P.snapshot).where(*_publication_scope(fallback, department_id))):
            people[ident] = snapshot.get('people') if isinstance(snapshot, dict) else None
    return people


def publication_manifest_stamps(db, publication_ids, *, department_id=None):
    """Read workspace content revisions and validation.input_manifest stamps without loading full validation blobs."""
    P, W, ids = m.Publication, m.Workspace, sorted(set(publication_ids))
    if not ids:
        return {}, {}
    pg = db.get_bind().dialect.name == 'postgresql'
    escaped = holds_escaped_nul(db, P.validation)
    manifest = P.validation['input_manifest']
    dirty_col = case((~escaped, manifest['dirty_hint']), else_=cast(null(), JSON)) if pg else manifest['dirty_hint']
    toolchain_col = (case((~escaped, manifest['components']['toolchain']), else_=cast(null(), JSON))
                     if pg else manifest['components']['toolchain'])
    revisions, stamps, fallback = {}, {}, []
    for pub_id, workspace_id, content_revision, has_nul, dirty, recorded_toolchain in db.execute(
        select(P.id, P.workspace_id, W.content_revision, escaped, dirty_col, toolchain_col)
        .outerjoin(W, W.id == P.workspace_id)
        .where(*_publication_scope(ids, department_id))
    ):
        revisions[workspace_id] = content_revision
        if has_nul:
            fallback.append(pub_id)
        else:
            stamps[pub_id] = (dirty, recorded_toolchain)
    if fallback:
        for pub_id, validation in db.execute(
            select(P.id, P.validation).where(*_publication_scope(fallback, department_id))
        ):
            rec = validation.get('input_manifest') if isinstance(validation, dict) else None
            rec = rec if isinstance(rec, dict) else {}
            components = rec.get('components') if isinstance(rec.get('components'), dict) else {}
            stamps[pub_id] = (rec.get('dirty_hint'), components.get('toolchain'))
    return revisions, stamps


def _json_has_key(pg, document, key, escaped):
    if pg:
        return case((~escaped, func.json_typeof(document[key]).is_not(None)), else_=false())
    return func.json_type(document, f'$.{key}').is_not(None)


def _project_check(check, specs, *, shift_ids=None, person_ids=None):
    if check is None:
        return None
    if not isinstance(check, dict):
        return {}
    filtering = shift_ids is not None or person_ids is not None
    result = {}
    for keys in specs:
        key = next((name for name in keys if name in check), None)
        if key is None:
            continue
        value = check[key]
        if not filtering:
            result[key] = value
            continue
        if not isinstance(value, list):
            result[key] = []
            continue
        rows = []
        for row in value:
            if not isinstance(row, dict):
                continue
            if shift_ids is not None and not (isinstance(row.get('shift_id'), str) and row['shift_id'] in shift_ids):
                continue
            if person_ids is not None and not (isinstance(row.get('person_id'), str) and row['person_id'] in person_ids):
                continue
            rows.append(row)
        result[key] = rows
    return result


def _read_narrow_columns(db, model, column, ids, specs, *, department_id=None):
    """Read only requested top-level fields from a JSON column without loading the full blob."""
    ids = sorted(set(ids))
    if not ids:
        return {}, []
    pg = db.get_bind().dialect.name == 'postgresql'
    escaped = holds_escaped_nul(db, column)
    scope = (model.id.in_(ids), *((model.department_id == department_id,) if department_id is not None else ()))
    columns = [model.id, escaped, column.is_(None)]
    for keys in specs:
        presence = [(_json_has_key(pg, column, key, escaped), key) for key in keys]
        for has_key, _ in presence:
            columns.append(has_key)
        if len(keys) == 1:
            value = case((~escaped, column[keys[0]]), else_=cast(null(), JSON)) if pg else column[keys[0]]
        else:
            whens = ((escaped, cast(null(), JSON)),) if pg else ()
            value = case(*whens, *((has_key, column[key]) for has_key, key in presence[:-1]),
                         else_=column[keys[-1]])
        columns.append(value)
    found, fallback = {}, []
    for row in db.execute(select(*columns).where(*scope).order_by(model.id)):
        ident, has_nul, is_null = row[0], row[1], row[2]
        if has_nul:
            fallback.append(ident)
            continue
        if is_null:
            found[ident] = None
            continue
        check, index = {}, 3
        for keys in specs:
            flags = row[index:index + len(keys)]
            value = row[index + len(keys)]
            index += len(keys) + 1
            for flag, key in zip(flags, keys):
                if flag:
                    check[key] = value
                    break
        found[ident] = check
    return found, fallback


def _read_narrow_checks(db, ids, specs, *, department_id=None):
    """Read only requested top-level fields from Publication.validation without loading the full JSON column."""
    return _read_narrow_columns(db, m.Publication, m.Publication.validation, ids, specs, department_id=department_id)


def _read_filtered_checks(db, ids, specs, *, shift_ids=None, person_ids=None, department_id=None):
    """Expand and filter requested validation array fields in SQL, preserving original array order."""
    P = m.Publication
    pg = db.get_bind().dialect.name == 'postgresql'
    escaped = holds_escaped_nul(db, P.validation)
    scope = _publication_scope(ids, department_id)
    empty_filter = (shift_ids is not None and not shift_ids) or (person_ids is not None and not person_ids)
    branches = [
        select(
            P.id.label('pub_id'),
            literal('').label('field'),
            literal(-2, BigInteger).label('pos'),
            escaped.label('has_nul'),
            P.validation.is_(None).label('is_null'),
            cast(null(), JSON).label('item'),
        ).where(*scope)
    ]
    for spec_index, keys in enumerate(specs):
        presence = [(_json_has_key(pg, P.validation, key, escaped), key) for key in keys]
        resolved = case(*((has_key, literal(key)) for has_key, key in presence))
        branches.append(select(
            P.id.label('pub_id'),
            resolved.label('field'),
            literal(-1, BigInteger).label('pos'),
            false().label('has_nul'),
            false().label('is_null'),
            cast(null(), JSON).label('item'),
        ).where(*scope, resolved.is_not(None)))
        if empty_filter:
            continue
        if pg:
            if len(keys) == 1:
                listed = P.validation[keys[0]]
                source = case((escaped, literal([], JSON)),
                              (func.json_typeof(listed) == 'array', listed),
                              else_=literal([], JSON))
            else:
                whens = [(escaped, literal([], JSON))]
                for has_key, key in presence:
                    listed = P.validation[key]
                    whens.append((has_key, case((func.json_typeof(listed) == 'array', listed), else_=literal([], JSON))))
                source = case(*whens, else_=literal([], JSON))
            elems = func.json_array_elements(source).table_valued(
                column('value', JSON), with_ordinality='ordinality', joins_implicitly=True
            ).alias(f'val_arr_{spec_index}')
            val, pos = elems.c.value, elems.c.ordinality
            filters = [func.json_typeof(val) == 'object']
            if shift_ids is not None:
                filters.append(func.json_typeof(val['shift_id']) == 'string')
                filters.append(_id_in(db, val['shift_id'].as_string(), shift_ids))
            if person_ids is not None:
                filters.append(func.json_typeof(val['person_id']) == 'string')
                filters.append(_id_in(db, val['person_id'].as_string(), person_ids))
        else:
            if len(keys) == 1:
                path = f'$.{keys[0]}'
                source = case((func.json_type(P.validation, path) == 'array', func.json_extract(P.validation, path)),
                              else_=literal('[]'))
            else:
                whens = []
                for has_key, key in presence:
                    path = f'$.{key}'
                    whens.append((has_key, case((func.json_type(P.validation, path) == 'array',
                                                 func.json_extract(P.validation, path)), else_=literal('[]'))))
                source = case(*whens, else_=literal('[]'))
            elems = func.json_each(source).table_valued(
                column('value', JSON), column('type', Text), column('key', Integer), joins_implicitly=True
            ).alias(f'val_arr_{spec_index}')
            val, elem_type, pos = elems.c.value, elems.c.type, elems.c.key
            filters = [elem_type == 'object']
            if shift_ids is not None:
                sid_expr = case((elem_type == 'object', func.json_extract(val, '$.shift_id')))
                filters.append(case((elem_type == 'object', func.json_type(val, '$.shift_id') == 'text'), else_=false()))
                filters.append(_id_in(db, sid_expr, shift_ids))
            if person_ids is not None:
                pid_expr = case((elem_type == 'object', func.json_extract(val, '$.person_id')))
                filters.append(case((elem_type == 'object', func.json_type(val, '$.person_id') == 'text'), else_=false()))
                filters.append(_id_in(db, pid_expr, person_ids))
        branches.append(select(
            P.id.label('pub_id'),
            resolved.label('field'),
            pos.label('pos'),
            false().label('has_nul'),
            false().label('is_null'),
            val.label('item'),
        ).select_from(P).join(elems, true()).where(*scope, resolved.is_not(None), *filters))
    found, fallback = {}, []
    for pub_id, field, pos, has_nul, is_null, item in db.execute(union_all(*branches).order_by('pub_id', 'pos', 'field')):
        if pos == -2:
            if has_nul:
                fallback.append(pub_id)
            else:
                found[pub_id] = None if is_null else {}
        elif pos == -1:
            if pub_id in found and found[pub_id] is not None:
                found[pub_id][field] = []
        elif pub_id in found and found[pub_id] is not None:
            found[pub_id].setdefault(field, []).append(item)
    return found, fallback


def publication_checks(db, publication_ids, *, gone=None, fields=None, shift_ids=None, person_ids=None, department_id=None):
    """publication id -> its issued check for a reader. The snapshots are read only where somebody has left.

    When `fields` is given (field names or fallback tuples such as `('change_findings', 'findings')`), publications
    without removed staff read only the requested fields (and optionally only matching array items for `shift_ids` /
    `person_ids`). Publications with removed staff still load the full check because `with_current_labels` scans the
    whole check for clinic and place names before relabelling.
    """
    P, ids = m.Publication, sorted(set(publication_ids))
    if not ids:
        return {}
    gone = (of_publications(db, ids, department_id=department_id) if gone is None
            else {ident: names for ident, names in gone.items() if names})
    if fields is None:
        checks = db.execute(select(P.id, P.validation).where(*_publication_scope(ids, department_id)).order_by(P.id)).all()
        people = _publication_people(db, [ident for ident, _ in checks if ident in gone], department_id=department_id) if gone else {}
        return {ident: with_current_labels(db, check, people[ident] or {}, gone=gone[ident]) if ident in people else check
                for ident, check in checks}
    specs = tuple(spec if isinstance(spec, tuple) else (spec,) for spec in fields)
    shift_set = set(shift_ids) if shift_ids is not None else None
    person_set = set(person_ids) if person_ids is not None else None
    full_ids = [ident for ident in ids if ident in gone]
    narrow_ids = [ident for ident in ids if ident not in gone]
    found = {}
    if narrow_ids:
        if shift_set is not None or person_set is not None:
            narrow, fallback = _read_filtered_checks(
                db, narrow_ids, specs, shift_ids=shift_set, person_ids=person_set, department_id=department_id)
        else:
            narrow, fallback = _read_narrow_checks(db, narrow_ids, specs, department_id=department_id)
        found.update(narrow)
        if fallback:
            full_ids = sorted(set(full_ids) | set(fallback))
    if full_ids:
        checks = db.execute(select(P.id, P.validation).where(*_publication_scope(full_ids, department_id)).order_by(P.id)).all()
        people = _publication_people(db, [ident for ident, _ in checks if ident in gone], department_id=department_id) if gone else {}
        for ident, check in checks:
            if ident in people:
                check = with_current_labels(db, check, people[ident] or {}, gone=gone[ident])
            found[ident] = _project_check(check, specs, shift_ids=shift_set, person_ids=person_set)
    return {ident: found[ident] for ident in ids if ident in found}


def published_check(db, workspace, validation):
    """A rota's saved check for a reader, once it is published. Until then a name in it also ties an acknowledged gap to
    its cause, so it is passed on as it is."""
    from .schedule import LIVE
    if workspace.status in LIVE or not validation:
        return validation
    P = m.Publication
    if (people := (validation.get('fix_list_context') or {}).get('people')) is None:
        people = db.scalar(select(P.snapshot['people']).where(P.workspace_id == workspace.id).order_by(P.sequence.desc()).limit(1))
    return with_current_labels(db, validation, people or {})


def without_removed_names(db, changes):
    """What changed since publication, without the earlier name of a person whose details were removed."""
    gone = left(db, [row['id'] for row in changes if row.get('kind') == 'people'])
    result = []
    for row in changes:
        if row.get('kind') != 'people' or row['id'] not in gone:
            result.append(row)
            continue
        kept = [change for change in row['changes'] if change['field'] not in ('display_name', *DETAILS)]
        if kept or not row['changes']:
            name = gone[row['id']]
            result.append({**row, 'name': name, 'changes': kept, 'message': row['message'].replace(row['name'] or name, name)})
    return result
