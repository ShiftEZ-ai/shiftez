"""The last word each person was really sent about a published rota, compared with what is true now (issue 4840).

An archive, a Restore and a rota that takes an archived one's place all follow one rule: somebody whose last word no
longer holds gets exactly one message, also when they are not on the newest version, and somebody whose last word still
holds gets none. What was only written tells nobody: a notice can wait, fail, or be dropped because its rota was archived
meanwhile. So these notices are written without their people (`from_told`), and the worker finds them when it sends
(`settle`).

A word is a notice that stands in the Inbox: that a rota was published, changed, withdrawn or is back, and that a swap is
in the published rota. No release deletes notices. Where one is missing all the same it counts as sent, so nobody is left
with a duty they were told of."""
import json
from datetime import date, datetime
from functools import cache

from sqlalchemy import literal, or_, select

from apps.api import models as m
from packages.domain.time import aware, local_midnight
from . import schedule

SENT = 'available_in_app'


def _versions(db, publication):
    """This publication and those it took over from: (id, who published it), oldest first."""
    P = m.Publication
    chain = select(P.id, P.supersedes_id, literal(0).label('back')).where(P.id == publication.id).cte(recursive=True)
    chain = chain.union_all(select(P.id, P.supersedes_id, chain.c.back + 1).join(chain, P.id == chain.c.supersedes_id))
    return db.execute(select(P.id, m.Identity.person_id).join(chain, chain.c.id == P.id)
                      .outerjoin(m.Identity, m.Identity.id == P.published_by).order_by(chain.c.back.desc())).all()


def _notices(db, publication, versions):
    """Every notice of these versions, by version: its own first, then those of its archives, in order."""
    O, keys = m.Outbox, ['publication:' + ident for ident, _ in versions]
    found = {}
    for event in db.scalars(select(O).where(O.department_id == publication.department_id, O.kind == 'publication',
            or_(O.event_key.in_(keys), *(O.event_key.startswith(key + ':') for key in keys))).order_by(O.created_at, O.seq)):
        found.setdefault(event.event_key.split(':')[1], []).append(event)
    return found


def _swapped(db, publication, idents):
    """{version: the two people} of the swaps whose own notice told them that they are in this version."""
    X, O, found = m.SwapRequest, m.Outbox, {}
    swaps = db.execute(select(X.id, X.result_publication_id, X.proposer_person_id, X.recipient_person_id).where(
        X.department_id == publication.department_id, X.result_publication_id.in_(idents))).all() if idents else []
    for ident, version, *people in swaps:
        if db.scalar(select(O.id).where(O.department_id == publication.department_id, O.kind == 'swap', O.state == SENT,
                O.event_key.startswith(f'swap:{ident}:'), O.event_key.endswith(':published')).limit(1)):
            found[version] = set(people)
    return found


def _told(db, publication):
    """(everybody's last word, the last word of those who have another one, the first day no longer theirs).

    A word is (version, moment): the person's duties in that version, as far as they begin before the moment; None: they
    were never told of this rota. Whoever publishes a version knows it: its notice leaves them out."""
    everybody, others, last = None, {}, schedule.until(publication)
    versions, previous = _versions(db, publication), None
    notices = _notices(db, publication, versions)
    swapped = _swapped(db, publication, [ident for ident, rows in notices.items()
                                         if any(event.event_key == 'publication:' + ident and event.state != SENT for event in rows)])
    for ident, publisher in versions:
        rows = notices.get(ident, [])
        if not any(event.event_key == 'publication:' + ident for event in rows):
            everybody, others = (ident, None), {}  # Its notice is no longer kept: it was sent long ago.
        for event in rows:
            payload, sent = event.payload, event.state == SENT
            if payload.get('withdrawn'):
                if ident == publication.id:
                    last = date.fromisoformat(payload['until'])  # As it was then: a newer rota can have days of it since.
                if sent:
                    # Only whom it named: nobody, where another rota had taken its place before it was sent.
                    gone = datetime.fromisoformat(payload['archived_at'])
                    for pid in payload['person_changes']:
                        if word := others.get(pid, everybody):
                            others[pid] = word[0], min(word[1] or gone, gone)
                continue
            if payload.get('from_told') or not payload.get('supersedes_id') or 'person_changes' not in payload:
                if sent:
                    everybody, others = (ident, None), {}
            else:
                # A change names whoever it concerns. For everybody else both versions say the same.
                for pid in payload['person_changes']:
                    if sent or pid in swapped.get(ident, ()):
                        others[pid] = ident, None
                    else:
                        others.setdefault(pid, everybody)
                if everybody and everybody[0] == previous:
                    everybody = ident, everybody[1]
            if publisher and event.event_key == 'publication:' + ident:
                others[publisher] = ident, None
        previous = ident
    return everybody, others, last


def _duties(db, publication_id):
    """{person: {what makes it another duty: the duty as a notice names it}} of a version, as it was published."""
    from .published_changes import duty_entries
    snapshot, result = db.get(m.Publication, publication_id).snapshot, {}
    for pid, shift, entry in duty_entries(snapshot['shifts'], snapshot):
        times = [{key: aware(part[key]).isoformat() for key in ('start', 'end')} for part in (entry, *entry['segments'])]
        same = [shift['assignment_type_id'], times, *(entry[key] for key in ('location_id', 'service_ids', 'participation', 'overtime'))]
        result.setdefault(pid, {})[json.dumps(same)] = entry
    return result


def differences(db, publication, *, first=None, gone=False):
    """({person: their duties that are `removed` and `added` against their last word}, whether anybody was ever told of
    this rota). Only duties from the moment `first` on; `gone`: none of them is true any more."""
    everybody, others, last = _told(db, publication)
    duties, zone = cache(lambda ident: _duties(db, ident)), schedule.zone_of(db, publication.department_id)
    end, still = local_midnight(last, zone), local_midnight(schedule.until(publication), zone)

    def of(pid, word, stop):
        if word is None:
            return {}
        stop = min(stop, word[1]) if word[1] else stop
        return {key: duty for key, duty in duties(word[0]).get(pid, {}).items()
                if (first is None or aware(duty['start']) >= first) and aware(duty['start']) < stop}
    people = {*others, *(duties(everybody[0]) if everybody else ()), *(() if gone else duties(publication.id))}
    result = {}
    for pid in sorted(people):
        said = of(pid, others.get(pid, everybody), end)
        true = {} if gone else of(pid, (publication.id, None), still)
        if said.keys() != true.keys():
            result[pid] = {name: sorted((a[key] for key in a.keys() - b.keys()), key=lambda duty: aware(duty['start']))
                           for name, a, b in (('removed', said, true), ('added', true, said))}
    if everybody is None:  # The ordinary first notice tells the others.
        result = {pid: change for pid, change in result.items() if others.get(pid)}
    return result, everybody is not None


def settle(db, event):
    """Name the people of this notice, now that it is sent."""
    payload = event.payload
    if not payload.get('from_told'):
        return
    publication = db.get(m.Publication, payload['publication_id'])
    if payload.get('withdrawn'):
        # Another rota took its place already: that one's notice says what is true.
        changes = differences(db, publication, first=datetime.fromisoformat(payload['archived_at']), gone=True)[0] \
            if publication.current else {}
        event.payload = {**payload, 'person_changes': changes}
        return
    changes, known = differences(db, publication, first=m.now() if payload.get('upcoming') else None)
    event.payload = {**payload, 'person_changes': changes, **({} if known else {'supersedes_id': None})}
