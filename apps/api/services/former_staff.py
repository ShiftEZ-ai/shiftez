"""People who have left and whose details were removed (leavers.anonymise), as readers of a frozen record see them.

A publication and its check keep what they recorded; nothing here writes to them. When an answer is made from one, each
such person carries today's label instead of the recorded name. A person who was only renamed keeps the issued name."""
import re

from sqlalchemy import select

from apps.api import models as m
from .audit_log import erased_people, former_staff_label

# Recorded on a person's row beside the name; each describes them.
DETAILS = ('given_name', 'family_name', 'title', 'work_email', 'work_phone', 'work_extension', 'staff_number', 'pager',
           'directory_section', 'short_code', 'rota_name', 'colour')

# Beside words, a record holds codes and references. They are never rewritten, whatever they contain.
NOT_WORDS = ('id', 'ids', 'code', 'key', 'keys', 'kind', 'status', 'hash', 'fingerprint', 'token', 'at', 'on')

# A name or label is a person's, or that of a rule, which can be for one person, only where the word before it says so. Any
# other one, a new field too, is that of a place, a clinic, a duty type or a rota, and stays whatever it contains.
NAMES = ('name', 'names', 'label', 'labels')
OF_PEOPLE = ('person', 'people', 'display', 'who', 'by', 'actor', 'author', 'owner', 'partner', 'proposer', 'recipient', 'replacement',
             'reporter', 'supervisor', 'rule', 'rules', 'policy', 'policies', 'lines', 'goals', 'sources')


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


def _name(recorded):
    name = recorded.get('display_name') if isinstance(recorded, dict) else recorded
    return name if isinstance(name, str) else ''


def _mentioned(value, ids):
    if isinstance(value, dict):
        return {key for key in value if key in ids}.union(*(_mentioned(item, ids) for item in value.values()))
    if isinstance(value, list):
        return set().union(*(_mentioned(item, ids) for item in value))
    return {value} if isinstance(value, str) and value in ids else set()


def _field(key, name, item):
    """What `name` in `item`, itself kept under `key`, is called: "locations_name" for the name in a list of locations."""
    if name in NAMES:
        return 'person_name' if 'person_id' in item else f'{key}_{name}'
    return name if str(name).isidentifier() else key  # a list by id has the name of the list


def _of_something_else(field):
    what, _, last = field.rpartition('_')
    return last in NAMES and what.rpartition('_')[2] not in OF_PEOPLE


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
    others = '|'.join(re.escape(name) for name in sorted(_names_of_others(value, {names[pid] for pid in gone} - {''}), key=len, reverse=True))

    def words_of(ids):
        pids = {pid for pid in ids if names[pid]}
        kept = {names[pid] for pid in pids if pid not in gone}  # a colleague of the same name: the words stay
        shown_as = {}
        for pid in sorted(pids):
            if pid in gone and names[pid] not in kept:
                shown_as[names[pid]] = gone[pid] if names[pid] not in shown_as else former_staff_label()  # two of one name
        # A sentence can say the name of a clinic as well: that one is found first, and stays.
        return [(re.compile(rf'(?<!\w)(?:({others})|{re.escape(name)})(?!\w)' if others else rf'(?<!\w)()?{re.escape(name)}(?!\w)'), text)
                for name, text in sorted(shown_as.items(), key=lambda pair: (-len(pair[0]), pair[0]))]

    def person(pid, row):
        if not isinstance(row, dict):
            return gone[pid]
        return {**row, 'display_name': gone[pid], **{key: '' for key in DETAILS if row.get(key)}}

    def entry(item, key, owner=()):
        return shown(item, words_of({*owner, *_mentioned(item, names.keys())}), key)

    def shown(item, words=None, key='', owner=()):
        """`words` is None outside every entry. A list there holds entries, such as findings, rows or sessions, and so do the
        `sources` of a Fix list, one for each rule: the names in the words of one belong to the people it mentions by id, and
        to the `owner` under whose id the list is kept."""
        if isinstance(item, dict):
            if words is None and key == 'sources':
                return {name: entry(child, key) for name, child in item.items()}
            result = {name: person(name, child) if name in gone and names[name] and _name(child) == names[name]
                      else shown(child, words, _field(key, name, item), (name,) if name in names else owner)
                      for name, child in item.items() if name != 'lean_patch'}  # as without_patches
            pid = next((item[name] for name in ('person_id', 'id') if isinstance(item.get(name), str) and item[name] in gone), None)
            for name in ('display_name', 'person_name', *(('name',) if pid and item.get('id') == pid else ())):
                if pid and result.get(name):
                    result[name] = gone[pid]
            return result
        if isinstance(item, list):
            return [entry(child, key, owner) if words is None else shown(child, words, key) for child in item]
        if words and isinstance(item, str) and key.rpartition('_')[2] not in NOT_WORDS and not _of_something_else(key):
            for pattern, text in words:
                item = pattern.sub(lambda match, text=text: match[1] or text, item)
        return item
    return shown(value)


def checked(db, validation, people=None):
    """A saved check for a reader. `people`: those of its publication; without them, the ones it recorded itself."""
    return with_current_labels(db, validation, people or ((validation or {}).get('fix_list_context') or {}).get('people'))


def of_run(db, actor, job_id, answer):
    """A job's answer for a reader. The people it recorded are read only where the answer is about one who left."""
    P, H, organisation = m.Person, m.DefinitionHistory, actor.organisation_id
    erased = set(db.scalars(erased_people(organisation)))
    if not erased:
        return answer
    answer = without_patches(answer)
    gone = left(db, _mentioned(answer, erased))
    if not gone:
        return answer
    people = db.scalar(select(m.Job.input_snapshot['people']).where(m.Job.id == job_id))
    if people:
        answer = with_current_labels(db, answer, people, gone=gone)
    else:
        # Only an Auto-schedule run records its people beside its answer. Of any other job, take each name they have had.
        people = dict(db.execute(select(P.id, P.display_name).where(P.organisation_id == organisation)).all())
        names = {}
        for pid, name in db.execute(select(H.object_id, H.snapshot['display_name'].as_string()).where(
                H.kind == 'people', H.object_id.in_(gone)).order_by(H.object_id, H.object_revision)):
            if name and name != gone[pid]:
                names.setdefault(pid, {})[name] = True
        for turn in range(max(map(len, names.values()), default=0)):
            now = {pid: [*had][turn] for pid, had in names.items() if turn < len(had)}
            answer = with_current_labels(db, answer, {**people, **now}, gone={pid: gone[pid] for pid in now})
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


def of_publications(db, publication_ids):
    """publication id -> those of its people who left, with their names now. One query, for a key as well as for a reader."""
    PP, person, ids = m.PublicationPerson, m.Person, sorted(set(publication_ids))
    if not ids:
        return {}
    organisation = select(m.Department.organisation_id).join(m.Publication, m.Publication.department_id == m.Department.id).where(
        m.Publication.id == ids[0]).scalar_subquery()
    found = {}
    for ident, pid, name in db.execute(select(PP.publication_id, person.id, person.display_name).join(person, person.id == PP.person_id)
            .where(PP.publication_id.in_(ids), person.organisation_id == organisation, person.id.in_(erased_people(
                organisation, select(PP.person_id).where(PP.publication_id.in_(ids)))))
            .distinct().order_by(PP.publication_id, person.id)):
        found.setdefault(ident, {})[pid] = name
    return found


def publication_checks(db, publication_ids, *, gone=None):
    """publication id -> its issued check for a reader. The snapshots are read only where somebody has left."""
    P, ids = m.Publication, sorted(set(publication_ids))
    checks = db.execute(select(P.id, P.validation).where(P.id.in_(ids)).order_by(P.id)).all()
    gone = of_publications(db, ids) if gone is None else gone
    people = dict(db.execute(select(P.id, P.snapshot['people']).where(P.id.in_(ids), P.id.in_(gone))).all()) if gone else {}
    return {ident: with_current_labels(db, check, people[ident] or {}, gone=gone[ident]) if ident in people else check
            for ident, check in checks}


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
