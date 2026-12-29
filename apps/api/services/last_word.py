"""The last word each person was really sent about a published rota, compared with what is true now (issue 4840).

An archive, a Restore and a rota that takes an archived one's place all follow one rule: somebody whose last word no
longer holds gets exactly one message, also when they are not on the newest version, and somebody whose last word still
holds gets none. A new rota on the days of an archived one was not made from it: its notice says that it is published, and
nobody that a duty of the archived one is gone. What was only written tells nobody: a notice can wait, fail, or be
dropped because its rota was archived meanwhile. So these notices are written without their people (`from_told`), and the
worker finds them when it sends (`settle`).

A word is a notice that stands in the Inbox: that a rota was published, changed, withdrawn or is back, and that a swap is
in the published rota. No release deletes notices. Where one is missing all the same it counts as sent, so nobody is left
with a duty they were told of."""
import json
from datetime import date, datetime
from functools import cache

from sqlalchemy import literal, or_, select

from apps.api import models as m
from packages.domain.time import aware, local_midnight, zone_info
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
                last = max(last, date.fromisoformat(payload['until']))  # As it was then: a newer rota can have days of it since.
                if sent:
                    # Only whom it named: nobody, where another rota had taken its place before it was sent.
                    gone = datetime.fromisoformat(payload['archived_at'])
                    for pid, change in payload['person_changes'].items():
                        if change['removed'] and (word := others.get(pid, everybody)):  # else only that their duty goes on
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


def _duties(db, publication_id, now, seats=None):
    """{person: {what makes it another duty: the duty as a notice names it}} of a version, as it was published; `seats`: only
    these (session, person). Who leads it and who supervises whom belong to it, as long as it is not over."""
    from .published_changes import DUTY_ROLES, duty_entries
    snapshot, result = db.get(m.Publication, publication_id).snapshot, {}
    for pid, shift, entry in duty_entries(snapshot['shifts'], snapshot, now):
        if seats is not None and (shift['id'], pid) not in seats:
            continue
        times = [{key: aware(part[key]).isoformat() for key in ('start', 'end')} for part in (entry, *entry['segments'])]
        same = [shift['assignment_type_id'], times, *(entry[key] for key in ('location_id', 'service_ids', 'participation', 'overtime')),
                *(entry.get(key) for key in DUTY_ROLES)]
        result.setdefault(pid, {})[json.dumps(same)] = entry
    return result


def _elsewhere(db, publication, last, duties, zone):
    """The other rotas in force on this one's days: (id, their duties by person, from when, until when)."""
    found = schedule.current_publications(db, [publication.department_id], publication.starts_on, last, light=True)
    return [(pub.id, duties(pub.id), local_midnight(pub.starts_on, zone), local_midnight(schedule.until(pub), zone))
            for pub in found if publication.id not in {ident for ident, _ in _versions(db, pub)}]


def differences(db, publication, *, first=None, gone=False, holding=None):
    """({person: their duties that are `removed` and `added` against their last word}, whether anybody was ever told of
    this rota). Only duties from the moment `first` on; `gone`: none of them is true any more.

    Another rota can be in force on those days. The very same duty there is still true, so it is not gone; on a day of which
    a duty is gone, what the person has there now is `added`. Those rotas are put into the set `holding`."""
    everybody, others, last = _told(db, publication)
    moment = m.now()
    duties, zone = cache(lambda ident: _duties(db, ident, moment)), schedule.zone_of(db, publication.department_id)
    end, still = local_midnight(last, zone), local_midnight(schedule.until(publication), zone)

    def day(duty):
        return aware(duty['start']).astimezone(zone_info(zone)).date()

    def of(pid, word, stop):
        if word is None:
            return {}
        stop = min(stop, word[1]) if word[1] else stop
        return {key: duty for key, duty in duties(word[0]).get(pid, {}).items()
                if (first is None or aware(duty['start']) >= first) and aware(duty['start']) < stop}
    people = {*others, *(duties(everybody[0]) if everybody else ()), *(() if gone else duties(publication.id))}
    result, elsewhere = {}, None
    for pid in sorted(people):
        said = of(pid, others.get(pid, everybody), end)
        true = {} if gone else of(pid, (publication.id, None), still)
        now = {}
        if said.keys() - true.keys():
            if elsewhere is None:
                elsewhere = _elsewhere(db, publication, last, duties, zone)
            there = {ident: {key: duty for key, duty in theirs.get(pid, {}).items() if since <= aware(duty['start']) < until}
                     for ident, theirs, since, until in elsewhere}
            same = {key for held in there.values() for key in held} & said.keys() - true.keys()
            said = {key: duty for key, duty in said.items() if key not in same}
            days = {day(duty) for key, duty in said.items() if key not in true}
            now = {key: duty for held in there.values() for key, duty in held.items() if day(duty) in days}
            if holding is not None:
                holding.update(ident for ident, held in there.items() if held.keys() & (same | now.keys()))
        if said.keys() != true.keys():
            result[pid] = {name: sorted((a[key] for key in a.keys() - b.keys()), key=lambda duty: aware(duty['start']))
                           for name, a, b in (('removed', said, true), ('added', {**now, **true}, said))}
    if everybody is None:  # The ordinary first notice tells the others.
        result = {pid: change for pid, change in result.items() if others.get(pid)}
    return result, everybody is not None


def in_its_place(db, publication):
    """Whether a rota was published in place of this one: made from it, so its notice compares both for everybody."""
    P = m.Publication
    return db.scalar(select(P.id).where(P.department_id == publication.department_id, P.supersedes_id == publication.id).limit(1)) is not None


def _changes(db, event, publication, holding=None):
    """`differences` as this notice is to name them."""
    payload = event.payload
    if not payload.get('withdrawn'):
        return differences(db, publication, first=m.now() if payload.get('upcoming') else None, holding=holding)
    if in_its_place(db, publication):
        return {}, True  # That one's notice says what is true.
    return differences(db, publication, first=datetime.fromisoformat(payload['archived_at']), gone=True, holding=holding)


def _goes_on(db, publication):
    """{person: the duties they are on that stay theirs until they end, though the rota is archived}: of what is still shown
    of it (`schedule.Running`), each duty that is in the person's last word and that no notice said this of, in any version."""
    moment, zone = m.now(), schedule.zone_of(db, publication.department_id)
    running = next((pub for pub in schedule.running_archived(db, publication.department_id, moment.astimezone(zone_info(zone)).date(),
                                                             zone=zone, light=True) if pub.id == publication.id), None)
    if running is None:
        return {}
    everybody, others, _ = _told(db, publication)
    duties, heard = cache(lambda ident: _duties(db, ident, moment)), {}
    for ident, events in _notices(db, publication, _versions(db, publication)).items():
        for pid, change in ((pid, change) for event in events if event.state == SENT
                            for pid, change in event.payload.get('person_changes', {}).items() if change.get('goes_on')):
            heard.setdefault(pid, set()).update(key for key, duty in duties(ident).get(pid, {}).items() if duty in change['goes_on'])
    seats = {(shift['id'], person['person_id']) for shift in schedule.in_force_shifts(running, publication.snapshot['shifts'], zone)
             for person in shift['participants']}
    result = {}
    for pid, shown in _duties(db, publication.id, moment, seats).items():
        if word := others.get(pid, everybody):
            new = shown.keys() & duties(word[0]).get(pid, {}).keys() - heard.get(pid, set())
            result[pid] = sorted((shown[key] for key in new if word[1] is None or aware(shown[key]['start']) < word[1]),
                                 key=lambda duty: aware(duty['start']))
    return {pid: found for pid, found in result.items() if found}


def waits(db, event):
    """Whether this notice has to wait: it rests on what somebody has in another rota whose own notice is not sent yet.
    If that rota is archived before it is sent, they have to be told here."""
    if not event.payload.get('from_told'):
        return False
    holding = set()
    _changes(db, event, db.get(m.Publication, event.payload['publication_id']), holding)
    return any(word.state in ('queued', 'retry') for ident in sorted(holding) for other in [db.get(m.Publication, ident)]
               for words in _notices(db, other, _versions(db, other)).values() for word in words)


def settle(db, event):
    """Name the people of this notice, now that it is sent (never while it `waits`)."""
    payload = event.payload
    if not payload.get('from_told'):
        return
    publication = db.get(m.Publication, payload['publication_id'])
    changes, known = _changes(db, event, publication)
    if payload.get('withdrawn'):
        for pid, duties in _goes_on(db, publication).items():
            changes.setdefault(pid, {'removed': [], 'added': []})['goes_on'] = duties
    event.payload = {**payload, 'person_changes': changes, **({} if known or payload.get('withdrawn') else {'supersedes_id': None})}
