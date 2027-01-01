"""The schedule in force, in one place: publication effective ranges and overlaps between rotas.

A current publication is in force on [starts_on, effective_until or ends_on). A session belongs to the rota in force on
the day it starts, so an overnight session that began the night before a replacement date stays with the old rota.
Every reader of published duties (validation context, calendars, feeds, the published rota, fairness and wish ledgers,
swaps) goes through `current_publications` and `in_force_shifts`. What counts for a person (checks, hours, fairness) also
reads archived rotas as far as they were worked: `counted_publications`. What is shown while it runs also reads a duty
that had begun when its rota was archived: `running_publications`.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from sqlalchemy import and_, func, literal, not_, or_, select, true
from sqlalchemy.orm import aliased, defer
from apps.api import models as m
from apps.api.errors import Problem, require
from packages.domain.overlap import MAX_DUTY_DURATION
from packages.domain.time import aware, local_midnight, zone_info

LIVE = ("draft", "submitted", "approved")  # rotas still being planned or reviewed


def own_rota():
    """Not the working copy behind the changes of a published rota. The copy stays when every change is undone, for the
    next change; it is reached through that rota only, never listed as a rota of its own."""
    return ~m.Workspace.id.in_(select(m.PublicationChangeList.workspace_id))


def planned_rotas(department_id, today):
    """What makes a rota one the department is planning: shared, not discarded, not published and not over yet. The changes
    of a published rota count too (no `own_rota`): what is found in them, or runs out on their days, is said before they are sent."""
    from .workspace_access import shared_clause
    return (shared_clause(), m.Workspace.department_id == department_id, m.Workspace.archived_at.is_(None),
            m.Workspace.status.in_(LIVE), m.Workspace.ends_on > today)
DAY = timedelta(days=1)


def until(pub):
    """First day the publication is no longer in force."""
    return pub.effective_until or pub.ends_on


def planned_publication_interval(pub, before=None):
    """Return the publication's effective date range, clipped by a replacement draft."""
    end = until(pub)
    return pub.starts_on.isoformat(), (min(end, before) if before else end).isoformat()


def zone_of(db, department_id):
    return db.get(m.Organisation, db.get(m.Department, department_id).organisation_id).timezone


def publication_zone(db, pub):
    """The time zone a publication was issued in; an older one without it uses its department's."""
    return pub.snapshot.get("timezone") or zone_of(db, pub.department_id)


def in_force_shifts(pub, shifts, zone, before=None):
    """The publication's sessions (snapshot dicts or Shift rows) in force: starting before its effective end, or before
    `before` (the first day of a replacement that is being planned or checked)."""
    if (running := getattr(pub, 'running', None)) is not None:
        shifts = [still_running(pub, s) for s in shifts if (s['id'] if isinstance(s, dict) else s.id) in running]
    ends = [d for d in (pub.effective_until if running is None else None, before) if d]
    if not ends:
        return list(shifts)
    limit = local_midnight(min(ends), zone)
    return [s for s in shifts if aware(s["start"] if isinstance(s, dict) else s.start) < limit]


def publication_in_force_shifts(db, publication_ids, *, department_id=None):
    """Read `(timezone, in_force_shifts)` for publications without loading full snapshots/validations or re-evaluating wishes."""
    from sqlalchemy import JSON, case, cast, null
    from apps.api.snapshots import holds_escaped_nul
    P = m.Publication
    ids = sorted(set(publication_ids))
    if not ids:
        return {}
    pg = db.get_bind().dialect.name == 'postgresql'
    escaped = holds_escaped_nul(db, P.snapshot)
    scope = (P.id.in_(ids), *((P.department_id == department_id,) if department_id is not None else ()))
    tz_col = case((~escaped, P.snapshot['timezone']), else_=cast(null(), JSON)) if pg else P.snapshot['timezone']
    shifts_col = case((~escaped, P.snapshot['shifts']), else_=cast(null(), JSON)) if pg else P.snapshot['shifts']
    rows = db.execute(
        select(P.id, P.department_id, P.effective_until, escaped, tz_col, shifts_col)
        .where(*scope)
        .order_by(P.id)
    ).all()
    fallback_ids = [pub_id for pub_id, _dept, _until, has_nul, _tz, _shifts in rows if has_nul]
    fallback = {}
    if fallback_ids:
        fallback = dict(db.execute(
            select(P.id, P.snapshot).where(
                P.id.in_(fallback_ids),
                *((P.department_id == department_id,) if department_id is not None else ()),
            )
        ).all())
    dept_zones = {}
    found = {}
    for pub_id, dept_id, effective_until, has_nul, tz_value, shifts_value in rows:
        if has_nul:
            snap = fallback.get(pub_id)
            tz_value = snap.get('timezone') if isinstance(snap, dict) else None
            shifts_value = snap.get('shifts') if isinstance(snap, dict) else None
        if not tz_value:
            if dept_id not in dept_zones:
                dept_zones[dept_id] = zone_of(db, dept_id)
            tz_value = dept_zones[dept_id]
        shifts = shifts_value if isinstance(shifts_value, list) else []
        found[pub_id] = (tz_value, in_force_shifts(SimpleNamespace(effective_until=effective_until), shifts, tz_value))
    return found


def in_force_clause(pub, zone, before=None):
    """`in_force_shifts` as a condition on Shift rows (for queries over many publications)."""
    running = getattr(pub, 'running', None)
    ends = [d for d in (pub.effective_until if running is None else None, before) if d]
    same = m.Shift.workspace_id == pub.workspace_id if running is None else m.Shift.id.in_(sorted(running))
    return and_(same, m.Shift.start < local_midnight(min(ends), zone)) if ends else same


def frozen_wish_worked(snapshot):
    """Publication-time official work, or None for legacy evidence that predates its capture."""
    if 'wish_worked' not in snapshot:
        return None
    return {pid: {date.fromisoformat(day): set(types) for day, types in days.items()}
            for pid, days in snapshot['wish_worked'].items()}


def in_force_snapshot(db, pub):
    """The publication's snapshot as in force (duties and wishes trimmed). The stored snapshot never changes."""
    if not pub.effective_until:
        return pub.snapshot
    zone = publication_zone(db, pub)
    result = {**pub.snapshot, "shifts": in_force_shifts(pub, pub.snapshot.get("shifts", []), zone),
              "effective_until": pub.effective_until.isoformat()}
    if 'wishes' in result:
        from packages.domain.patterns import wish_evaluations, wish_shape, wish_worked
        from packages.domain.wish_reasons import pattern_reasons
        workspace = result.get('workspace') or {'starts_on': pub.starts_on.isoformat(),
                                               'ends_on': pub.ends_on.isoformat()}
        data = {'organisation': {'timezone': zone},
                'workspace': {**workspace, 'ends_on': result['effective_until']},
                'shifts': result['shifts'], 'wishes': result['wishes']}
        worked = frozen_wish_worked(result)
        if worked is None:
            worked = wish_worked(data)
        else:
            start, end = date.fromisoformat(workspace['starts_on']), pub.effective_until
            result['wish_worked'] = {pid: {day.isoformat(): sorted(types) for day, types in days.items()
                                           if start <= day < end} for pid, days in worked.items()}
        outcomes = wish_evaluations(data, worked)
        wishes = []
        for wish in result['wishes']:
            if wish['id'] not in outcomes:
                continue
            honoured, _, missed = outcomes[wish['id']]
            row = {**wish, 'outcome': 'granted' if honoured == 1 else 'declined' if honoured == 0 else 'partly'}
            if 'outcome_reasons' in wish:
                row['outcome_reasons'] = ([] if honoured == 1 else pattern_reasons(wish, data, worked)
                    if wish_shape(wish) is not None else [reason for reason in wish['outcome_reasons'] or []
                                                       if reason['day'] in {day.isoformat() for day in missed}])
            wishes.append(row)
        result['wishes'] = wishes
    return result


_counted_archived = ContextVar('counted_archived', default=None)  # The archived rota `counting` reads as if restored.


@contextmanager
def counting(db, workspace):
    """Read the schedule as if this archived rota were restored; nothing is written (`restore_check`)."""
    token = _counted_archived.set(workspace.id)
    forget_archived(db)
    try:
        yield
    finally:
        _counted_archived.reset(token)
        forget_archived(db)


def _publications(db, department_ids, start, end, light, workspace_ids=None, *, archived=False, also=(),
                  beside=None, defer_validation=False):
    """`archived`: False leaves archived rotas out, except the publications in `also`; True takes only them, None both.
    `beside`: a condition for others to find as well; a second column then says whether a row is one of those asked for."""
    P, W = m.Publication, m.Workspace
    query = select(P).join(W, W.id == P.workspace_id).where(
        P.department_id.in_(list(department_ids)), P.current.is_(True))
    asked = []
    if archived is not None:
        shown = W.archived_at.is_(None)
        if counted := _counted_archived.get():
            shown = or_(shown, W.id == counted)
        if also:
            shown = or_(shown, P.id.in_(list(also)))
        asked.append(not_(shown) if archived else shown)
    if workspace_ids is not None:
        asked.append(P.workspace_id.in_(workspace_ids))
    if end:
        asked.append(P.starts_on < end)
    if start:
        asked.append(func.coalesce(P.effective_until, P.ends_on) > start)
    query = query.where(*asked) if beside is None else query.where(or_(and_(*asked), beside)).add_columns(and_(*asked))
    if light:
        query = query.options(defer(P.snapshot), defer(P.validation))
    elif defer_validation:
        query = query.options(defer(P.validation))
    return query.order_by(P.starts_on, P.sequence)


def current_publications(db, department_ids, start=None, end=None, light=False, workspace_ids=None, *, as_query=False,
                         also=(), defer_validation=False):
    """In-force publications meeting [start, end), oldest first. `light` defers snapshots and validation;
    `defer_validation` defers validation only.
    What people see and planners work with. What counts for a person's rest, hours and fairness: `counted_publications`."""
    query = _publications(db, department_ids, start, end, light, workspace_ids, also=also,
                          defer_validation=defer_validation)
    return query if as_query else list(db.scalars(query))


class Worked:
    """A publication that was archived before its last day: in force until the end of that day, else unchanged."""

    def __init__(self, publication, effective_until):
        self._publication, self.effective_until = publication, effective_until

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)
        return getattr(self._publication, name)


class Running(Worked):
    """An archived publication while duties of it that had begun before still run. It holds no day any more; only those
    duties are shown, each with the people whose own part has begun and is not over: `running`, {session: assignments}."""

    def __init__(self, publication, running):
        super().__init__(publication, publication.starts_on)
        self.running = running
        self.on_duty = sorted(ident for people in running.values() for ident in people)  # A page changes when one of them ends.


def still_running(pub, shift):
    """A session of a `Running` publication with only the people who are on duty in it."""
    if not isinstance(pub, Running) or not isinstance(shift, dict):
        return shift
    on = pub.running[shift['id']]
    return {**shift, 'rota_archived': True, 'participants': [p for p in shift['participants'] if p['id'] in on]}


def _with_kept(db, department_ids, start, end, light, *, archived=None, defer_validation=False):
    """(publication, `kept_until` where its rota is archived, else None), oldest first: one query for both kinds."""
    D, O, W = m.Department, m.Organisation, m.Workspace
    query = (_publications(db, department_ids, start, end, light, archived=archived, defer_validation=defer_validation)
             .join(D, D.id == m.Publication.department_id)
             .join(O, O.id == D.organisation_id).add_columns(W.archived_at, O.timezone, W.archive_state['worked'].as_boolean()))
    restored = _counted_archived.get()
    for pub, archived_at, *rest in db.execute(query):
        yield pub, None if archived_at is None or pub.workspace_id == restored else kept_until(pub, archived_at, *rest)


def _counted(db, department_ids, start, end, light, *, defer_validation=False):
    """(publication as far as it counts, whether it is archived), oldest first."""
    for pub, kept in _with_kept(db, department_ids, start, end, light, defer_validation=defer_validation):
        if kept is None:
            yield pub, False
        elif kept > max(pub.starts_on, start or pub.starts_on):
            yield as_worked(pub, kept), True


def as_worked(pub, kept):
    return pub if kept == until(pub) else Worked(pub, kept)


def kept_until(pub, archived_at, zone, worked):
    """The first day that no longer belongs to an archived publication. It keeps the days it was worked: up to and
    including the department's day it was archived, none if a coordinator said it was not worked (planning.say_worked).
    Its other days are free, so no day ever belongs to two rotas (`free_archived_days`)."""
    if worked is False:
        return pub.starts_on
    return max(pub.starts_on, min(until(pub), aware(archived_at).astimezone(ZoneInfo(zone)).date() + DAY))


def any_archived(department_id):
    """Whether the department has an archived published rota at all: a column for a statement that is sent anyway. Most have
    none, and with its answer (`know_archived`) nothing more is read for them."""
    P, W = aliased(m.Publication), aliased(m.Workspace)
    return select(P.id).join(W, W.id == P.workspace_id).where(
        P.department_id == department_id, P.current.is_(True), W.archived_at.is_not(None)).exists()


def know_archived(db, department_id, some):
    if not some:
        db.info.setdefault('_archived_publications', {}).setdefault(department_id, [])


def forget_archived(db):
    """After a rota was archived, restored or published, and before a decision that must not rest on an earlier read."""
    db.info.pop('_archived_publications', None)
    db.info.pop('_schedule_archived_workspaces', None)


def _kept(db, department_id, start=None, end=None):
    """(archived publication, `kept_until`) of those whose days meet [start, end), oldest first. Read once per session."""
    known = db.info.setdefault('_archived_publications', {})
    if department_id not in known:
        known[department_id] = list(_with_kept(db, [department_id], None, None, True, archived=True))
    return [(pub, kept) for pub, kept in known[department_id]
            if (end is None or pub.starts_on < end) and (start is None or until(pub) > start)]


def counted_publications(db, department_ids, start=None, end=None, light=False, *, defer_validation=False):
    """The published duties that count for people, oldest first: rotas in force, and archived ones as far as they were
    worked.

    Until it was archived, people could see a rota and worked it, so those duties go on counting for their rest, hours,
    limits and fairness, up to and including the department's day it was archived (a night that began that day counts
    whole). Its later days are withdrawn and count nowhere, as does a rota archived before its first day, and
    one a coordinator said was not worked (issue 2146)."""
    return [pub for pub, _ in _counted(db, department_ids, start, end, light, defer_validation=defer_validation)]


def counted_with_archived(db, department_ids, start=None, end=None, *, light=False):
    """`counted_publications` as (publication, whether its rota is archived)."""
    return list(_counted(db, department_ids, start, end, light))


def worked_publications(db, department_id):
    """Of `counted_publications`, only those of archived rotas; without their snapshots."""
    return [as_worked(pub, kept) for pub, kept in _kept(db, department_id) if kept > pub.starts_on]


def worked_days(db, department_id):
    """`worked_publications` as plain values: {publication id: its first day, the first day it no longer counts, and whether
    that leaves it `whole`}. A check carries them, so its readers need not ask again."""
    return {pub.id: {'starts_on': pub.starts_on.isoformat(), 'until': until(pub).isoformat(), 'whole': not isinstance(pub, Worked)}
            for pub in worked_publications(db, department_id)}


def _just_archived(moment):
    """An archived rota a duty of which can still run: a condition without the duties themselves, for every read asks it.
    The greatest length is one on the wall: a duty lasts longer by the time that comes twice when the clocks go back."""
    return m.Workspace.archived_at > moment - MAX_DUTY_DURATION - timedelta(hours=3)


def any_just_archived(department_id):
    """`_just_archived` as a column for a statement that is sent anyway."""
    P, W = m.Publication, m.Workspace
    return select(literal(1)).select_from(P, W).where(P.department_id == department_id, P.current.is_(True),
                                                      W.id == P.workspace_id, _just_archived(m.now())).correlate(None).exists()


def _running_archived(department_id, moment):
    """The assignments of archived publications that had begun before the archive and are not over at this moment. None of a
    rota that was not worked."""
    P, W, S, A = m.Publication, m.Workspace, m.Shift, m.Assignment
    return (P.department_id == department_id, P.current.is_(True), W.id == P.workspace_id, S.workspace_id == W.id,
            A.shift_id == S.id, S.cancelled.is_(False), _just_archived(moment), A.start < W.archived_at,
            A.end > moment, func.coalesce(W.archive_state['worked'].as_boolean(), true()))


def running_archived(db, department_id, start, end=None, *, zone, light=False, person_id=None, begun=False):
    """The `Running` publications of [start, end), oldest first. `begun`: only duties that began in it."""
    P, S, A = m.Publication, m.Shift, m.Assignment
    lo = local_midnight(start, zone)
    query = select(P, S, A.id, A.person_id).where(*_running_archived(department_id, m.now()), (S.start >= lo) if begun else (A.end > lo))
    if end:
        query = query.where(S.start < local_midnight(end, zone))
    if light:
        query = query.options(defer(P.snapshot), defer(P.validation))
    rows = db.execute(query.order_by(P.starts_on, P.sequence, S.start, A.id)).all()
    own = {shift.id for _, shift, _, person in rows if person_id in (None, person)}
    found = {}
    for pub, shift, assignment, _ in rows:
        if shift.id in own and in_force_shifts(pub, [shift], zone):  # else a newer rota has that duty
            found.setdefault(pub.id, (pub, {}))[1].setdefault(shift.id, set()).add(assignment)
    return [Running(pub, running) for pub, running in found.values()]


def running_publications(db, department_id, start, end=None, *, zone, light=False, person_id=None,
                         include_archived=True):
    """The publications a duty of which can run in [start, end): the current ones in force then, one whose last day is
    over while a duty that began on it still runs, and an archived one while a duty that had begun runs (`Running`). The
    one answer for every reader of what runs in a window; a duty stays with the rota it began in (in_force_clause), so it
    is never found twice. `person_id`: only that person's own duties keep an ended rota in view, for a reader who may see
    no others. Pass an instant as start to exclude duties finished earlier today. Readers requiring a current
    workspace (such as a full workbook export) must exclude archived rotas, even if a duty remains visible."""
    moment = aware(start) if isinstance(start, datetime) else None
    if moment is not None:
        start = moment.astimezone(zone_info(zone)).date()
    if start <= date.min + timedelta(days=3):
        return current_publications(db, [department_id], start, end, light=light)
    midnight = local_midnight(start, zone)
    lo = moment or midnight
    reach = (midnight - MAX_DUTY_DURATION).astimezone(zone_info(zone)).date()
    if include_archived:
        found, archived = with_running_archived(db, department_id, reach, end, light=light)
    else:
        archived = False
        query = current_publications(db, [department_id], reach, end, light=light, as_query=True)
        # Non-overlapping periods occupy at least one local day each, including the carryover window.
        limit = max(0, (end - reach).days) if end is not None else None
        found = list(db.scalars(query.limit(limit + 1) if limit is not None else query))
        if limit is not None and len(found) > limit:
            raise ValueError('too many in-force publications')
    over = [p for p in found if until(p) <= start]
    running = set()
    if over:
        query = select(m.Shift.workspace_id).where(or_(*(in_force_clause(p, zone) for p in over)),
                                                   m.Shift.cancelled.is_(False), m.Shift.end > lo)
        if person_id is not None:
            query = query.where(m.Shift.id.in_(select(m.Assignment.shift_id).where(m.Assignment.person_id == person_id)))
        running = set(db.scalars(query.distinct()))
    kept = [p for p in found if until(p) > start or p.workspace_id in running]
    return kept + (running_archived(db, department_id, start, end, zone=zone, light=light, person_id=person_id) if archived else [])


def with_running_archived(db, department_id, start, end, *, light=False):
    """(`current_publications`, whether one was archived so lately that a duty of it can still run): one statement, which
    reads no duties. There is hardly ever one, and only then are its duties read (`running_archived`)."""
    rows = db.execute(_publications(db, [department_id], start, end, light, beside=_just_archived(m.now()))).all()
    return [pub for pub, asked in rows if asked], not all(asked for _, asked in rows)


def is_current(db, publication):
    """One loaded publication passes the `current_publications` selection: current, and its rota not archived."""
    return bool(publication.current) and db.get(m.Workspace, publication.workspace_id).archived_at is None


def current_ids(db, department_id):
    """The ids `current_publications` selects for one department, as a subquery."""
    return current_publications(db, [department_id], as_query=True).with_only_columns(m.Publication.id).order_by(None)


def window(db, workspace):
    """The days a rota would be in force: an amendment of a partly replaced rota ends where that one does."""
    base = db.get(m.Publication, workspace.base_publication_id) if workspace.base_publication_id else None
    end = min(workspace.ends_on, base.effective_until) if base is not None and base.effective_until else workspace.ends_on
    return workspace.starts_on, end


def acknowledged(workspace, pub):
    """The rota knowingly overlaps this publication: it amends it, or replaces it from its own first day."""
    return pub.id == workspace.base_publication_id or (
        pub.id == workspace.replaces_publication_id and pub.starts_on < workspace.starts_on < until(pub))


def takes_over(db, workspace, pub=None):
    """The archived rota this draft comes back in place of: it replaces it from its first day, for all of its days."""
    pub = pub or (db.get(m.Publication, workspace.replaces_publication_id) if workspace.replaces_publication_id else None)
    if (pub is None or pub.id != workspace.replaces_publication_id or not pub.current
            or (workspace.starts_on, workspace.ends_on) != (pub.starts_on, until(pub))
            or db.get(m.Workspace, pub.workspace_id).archived_at is None):
        return None
    return pub


def span(a, b, c, d):
    return {"starts_on": max(a, c).isoformat(), "ends_on": min(b, d).isoformat()}


def _competing_draft_clause(department_id, start, end):
    from .swaps import OPEN_STATES
    from .workspace_access import shared_clause

    W, S = m.Workspace, m.SwapRequest
    # A check can keep the change unarchived after the swap closes.
    closed_swap = select(S.id).where(S.workspace_id == W.id, S.department_id == W.department_id,
                                     S.status.not_in(OPEN_STATES)).exists()
    return and_(W.department_id == department_id, W.archived_at.is_(None), W.status.in_(LIVE), shared_clause(W),
                ~W.id.in_(select(m.PublicationChangeList.workspace_id)), ~closed_swap,
                W.starts_on < end, W.ends_on > start)


def overlaps(db, department_id, workspace):
    """What a rota (a saved draft, or the dates of one about to be created) overlaps, and the ways out.

    publications: current ones in force on its days (`relation`: amends / replaces / conflict); drafts: other rotas being
    planned for the same days (competing, allowed, comparable); conflict: an overlap nobody decided on yet, which
    publishing refuses; options: Start after it (default), Replace from a date, Change the published rota (amendment).
    """
    start, end = window(db, workspace)
    W = m.Workspace
    pubs = current_publications(db, [department_id], start, end, light=True)
    names = dict(db.execute(select(W.id, W.name).where(W.id.in_([p.workspace_id for p in pubs]))).all()) if pubs else {}
    rows = [{"id": p.id, "sequence": p.sequence, "name": names.get(p.workspace_id, f"Version {p.sequence}"),
             "workspace_id": p.workspace_id, "starts_on": p.starts_on.isoformat(), "ends_on": p.ends_on.isoformat(),
             "effective_until": p.effective_until.isoformat() if p.effective_until else None,
             "overlap": span(start, end, p.starts_on, until(p)),
             "relation": "amends" if p.id == workspace.base_publication_id else "replaces" if acknowledged(workspace, p) else "conflict"}
            for p in pubs]
    drafts = db.execute(select(W.id, W.name, W.status, W.starts_on, W.ends_on).where(
        _competing_draft_clause(department_id, start, end),
        W.id != (getattr(workspace, "id", None) or "")).order_by(W.starts_on, W.name))
    others = [{"id": i, "name": n, "status": st, "starts_on": a.isoformat(), "ends_on": b.isoformat(), "overlap": span(start, end, a, b)}
              for i, n, st, a, b in drafts]
    conflict = any(r["relation"] == "conflict" for r in rows)
    return {"starts_on": start.isoformat(), "ends_on": end.isoformat(), "publications": rows, "drafts": others,
            "conflict": conflict, "options": [] if workspace.base_publication_id else options(workspace, pubs)}


def _archived_workspaces(db, publications):
    """Load the workspaces for archived publications once, preserving publication order in the lookup."""
    workspace_ids = list(dict.fromkeys(pub.workspace_id for pub in publications))
    if not workspace_ids:
        return {}
    cached = db.info.setdefault('_schedule_archived_workspaces', {})
    missing = [workspace_id for workspace_id in workspace_ids if workspace_id not in cached]
    if missing:
        rows = db.scalars(select(m.Workspace).options(
            defer(m.Workspace.validation), defer(m.Workspace.review_snapshot)
        ).where(m.Workspace.id.in_(missing))).all()
        cached.update({row.id: row for row in rows})
    return {workspace_id: cached[workspace_id] for workspace_id in workspace_ids}


def archived_holds(db, actor, workspace):
    """Archived published rotas that keep days of this one (a saved rota, or a `candidate`), oldest first.

    Nobody reads an archived rota, but the days it was worked stay its own (`kept_until`). A new rota begins on
    `free_from`, or the archived one is changed first (`takes_over`, for the dates in `change`): `can_restore` says
    whether this person may, `ask` who else. A rota made from the archived one waits for its Restore: `free_from` None."""
    from . import planning
    from .common import neutral_rota_names
    from .workspace_access import access_record
    start, end = window(db, workspace)
    eligible = []
    for pub, kept in _kept(db, workspace.department_id, start, end):
        if takes_over(db, workspace, pub):
            continue
        from_it = pub.id in (workspace.base_publication_id, workspace.replaces_publication_id)
        stop = until(pub) if from_it else kept
        if stop > max(start, pub.starts_on):
            eligible.append((pub, kept, from_it, stop))
    held_workspaces = _archived_workspaces(db, [pub for pub, _, _, _ in eligible])
    names = neutral_rota_names(db, {wid: w.name for wid, w in held_workspaces.items()})
    rows = []
    for pub, kept, from_it, stop in eligible:
        held = held_workspaces[pub.workspace_id]
        rows.append({"id": pub.id, "sequence": pub.sequence, "name": names[held.id], "workspace_id": held.id,
                     "revision": held.revision, "starts_on": pub.starts_on.isoformat(), "ends_on": pub.ends_on.isoformat(),
                     "effective_until": pub.effective_until.isoformat() if pub.effective_until else None,
                     "overlap": span(start, end, pub.starts_on, stop),
                     "free_from": None if from_it else kept.isoformat(),
                     "change": {"starts_on": pub.starts_on.isoformat(), "ends_on": until(pub).isoformat()},
                     "can_restore": "workspace.restore" in planning.allowed_actions(db, actor, held, published=True),
                     "ask": "Rota Coordinator" if access_record(db, held)["purpose"] == "integrated" else "coordinator"})
    return rows


def archived_days(db, department_id, today):
    """The days from today on that archived published rotas keep, as [starts_on, ends_on) spans, oldest first."""
    return [{"starts_on": pub.starts_on.isoformat(), "ends_on": kept.isoformat()}
            for pub, kept in _kept(db, department_id, today) if kept > max(today, pub.starts_on)]


def require_free_days(db, actor, workspace):
    """Refuse a rota for days an archived published rota keeps, before anybody plans, reviews or publishes it."""
    rows = archived_holds(db, actor, workspace)
    if not rows:
        return
    from packages.domain.rota_summary import human_date_range
    them = "it" if len(rows) == 1 else "them"
    asked = next((r["ask"] for r in rows if not r["can_restore"]), None)
    if any(r["free_from"] is None for r in rows):
        held = "; ".join(f"“{r['name']}” is archived" for r in rows)
        way = f"Ask a {asked} to restore {them} first." if asked else f"Restore {them} first."
    else:
        held = "; ".join(f"“{r['name']}” is archived and keeps {human_date_range(**r['overlap'])}" for r in rows) + ", which were worked"
        free = max(date.fromisoformat(r["free_from"]) for r in rows)
        way = f"Start on {human_date_range(free, free + DAY)}, or " + (
            f"ask a {asked} to change the archived rota first." if asked else "change the archived rota first.")
    raise Problem(409, "ARCHIVED_ROTA_KEEPS_DAYS", f"{held}. {way}", {"archived": rows})


def archived_taken(db, workspace):
    """What publishing this rota takes from archived ones for good, said before the press: each with the days that Restore
    could still bring back afterwards, `left` None when there are none (`free_archived_days`, `takes_over`)."""
    from .common import neutral_rota_names
    start, end = window(db, workspace)
    eligible = []
    for pub, kept in _kept(db, workspace.department_id, start, end):
        first = max(start, pub.starts_on)
        if kept > first and not takes_over(db, workspace, pub):
            continue  # Refused instead: archived_holds.
        eligible.append((pub, first))
    held_workspaces = _archived_workspaces(db, [pub for pub, _ in eligible])
    names = neutral_rota_names(db, {wid: w.name for wid, w in held_workspaces.items()})
    rows = []
    for pub, first in eligible:
        rows.append({"id": pub.id, "name": names[pub.workspace_id],
                     "left": None if first == pub.starts_on else {"starts_on": pub.starts_on.isoformat(), "ends_on": first.isoformat()}})
    return rows


def free_archived_days(db, workspace):
    """At publish: the archived rotas on this one's days end where it begins, or are no longer current. Returns them.

    Only here, in the transaction that publishes: until then Restore brings a rota back with all of its days. The
    database lets a publication end earlier, never later again (migration 0050)."""
    from .common import neutral_rota_name
    start, end = window(db, workspace)
    freed = []
    forget_archived(db)
    eligible = _kept(db, workspace.department_id, start, end)
    held_workspaces = _archived_workspaces(db, [pub for pub, _ in eligible])
    name = neutral_rota_name(db, workspace) if eligible else None
    for pub, kept in eligible:
        if takes_over(db, workspace, pub):
            continue  # make_room supersedes it
        require(kept <= max(start, pub.starts_on), "ARCHIVED_ROTA_KEEPS_DAYS",
                "An archived rota was worked on some of these days; open the rota again to see which", 409)
        held = held_workspaces[pub.workspace_id]
        first = max(start, pub.starts_on)
        state = {**(held.archive_state or {}), "taken": {"name": name, "from": first.isoformat()}}
        if first == pub.starts_on:
            pub.current, held.status, state["status"] = False, "superseded", "superseded"
        else:
            pub.effective_until = first
        held.archive_state, held.revision = state, held.revision + 1
        freed.append(pub)
    if freed:
        forget_archived(db)
        db.flush()  # before the new row: the database refuses two current rotas on one day
    return freed


def options(workspace, pubs):
    """The three ways to place a rota beside published ones, with the dates each would use."""
    if not pubs:
        return []
    last, earlier = pubs[-1], pubs[:-1]
    after = max(until(p) for p in pubs)
    # Replace from a date: the latest-starting rota stays in force until that date; earlier ones must have ended.
    earliest = max([last.starts_on + DAY] + [until(p) for p in earlier])
    latest = min(until(last), workspace.ends_on) - DAY
    suggested = min(max(workspace.starts_on, earliest), latest)
    return [
        {"choice": "start_after", "default": True, "available": after < workspace.ends_on,
         "starts_on": after.isoformat(), "ends_on": workspace.ends_on.isoformat(),
         "why": None if after < workspace.ends_on else "The published rota already covers every day of this one"},
        {"choice": "replace_from", "default": False, "available": earliest <= latest, "publication_id": last.id,
         "starts_on": suggested.isoformat(), "earliest": earliest.isoformat(), "latest": latest.isoformat(),
         "ends_on": workspace.ends_on.isoformat(),
         "why": None if earliest <= latest else "No day inside the published rota is left to replace from"},
        {"choice": "amend", "default": False, "available": len(pubs) == 1, "publication_id": last.id,
         "starts_on": last.starts_on.isoformat(), "ends_on": last.ends_on.isoformat(),
         "why": None if len(pubs) == 1 else "This rota overlaps more than one published rota; change them one at a time"},
    ]


def candidate(department_id, starts_on, ends_on, base_publication_id=None, replaces_publication_id=None):
    """The dates of a rota about to be created, shaped like a workspace for `overlaps` and `archived_holds`."""
    return SimpleNamespace(id=None, department_id=department_id, starts_on=starts_on, ends_on=ends_on,
                           base_publication_id=base_publication_id,
                           replaces_publication_id=replaces_publication_id)


def check_replacement(db, workspace):
    """A replacement trims exactly one rota: it started earlier and is still in force on this rota's first day, and no
    other published rota is in force on this rota's days."""
    pub = db.get(m.Publication, workspace.replaces_publication_id)
    require(pub is not None and pub.department_id == workspace.department_id, "NOT_FOUND", "Published rota not found", 404)
    require(workspace.base_publication_id is None, "REPLACEMENT_SCOPE", "A rota either changes a published one or replaces it from a date, not both")
    if takes_over(db, workspace, pub):
        return pub
    require(pub.current and pub.starts_on < workspace.starts_on < until(pub), "REPLACEMENT_SCOPE",
            "Replace from a day inside the published rota, after its first day", 409)
    others = [p for p in current_publications(db, [workspace.department_id], workspace.starts_on, workspace.ends_on, light=True) if p.id != pub.id]
    require(not others, "REPLACEMENT_SCOPE", "Another published rota is in force on these days; a replacement can replace one rota", 409)
    return pub


def make_room(db, workspace):
    """At publish: refuse an undecided overlap, then supersede the amended rota or trim the replaced one.
    Returns (superseded publication or None, trimmed publication or None, effective_until for the new publication)."""
    start, end = window(db, workspace)
    found = current_publications(db, [workspace.department_id], start, end, light=True)
    if workspace.base_publication_id:
        require([p.id for p in found] == [workspace.base_publication_id], "PUBLICATION_HEAD_CHANGED",
                "The published rota this changes was changed or replaced meanwhile; start again from the current one", 409,
                overlaps(db, workspace.department_id, workspace))
        old = found[0]
        if old.effective_until:
            # An amendment of a partly replaced rota stays within the days it is still in force.
            zone = zone_of(db, workspace.department_id)
            outside = db.scalar(select(func.count()).select_from(m.Shift).where(
                m.Shift.workspace_id == workspace.id, m.Shift.start >= local_midnight(old.effective_until, zone)))
            require(not outside, "REPLACED_DAYS", f"{outside} session{'s are' if outside != 1 else ' is'} on days a later rota "
                    f"replaced from {old.effective_until.isoformat()}; remove them before publishing", 409)
        old.current = False
        replaced = db.get(m.Workspace, old.workspace_id)
        replaced.status, replaced.revision = "superseded", replaced.revision + 1
        db.flush()  # before the new row: the database refuses two current rotas on one day
        return old, None, old.effective_until
    if archived := takes_over(db, workspace):
        require(not found, "OVERLAPPING_PUBLICATION", "These days already have a published rota; choose how this rota fits", 409,
                overlaps(db, workspace.department_id, workspace))
        archived.current = False
        held = db.get(m.Workspace, archived.workspace_id)
        # Restored later, it is an earlier version, never a second rota in force.
        held.status, held.revision = "superseded", held.revision + 1
        from .common import neutral_rota_name
        held.archive_state = {**(held.archive_state or {}), 'status': 'superseded',
                              'taken': {'name': neutral_rota_name(db, workspace), 'from': archived.starts_on.isoformat()}}
        forget_archived(db)
        db.flush()
        return archived, None, None
    if workspace.replaces_publication_id:
        require(any(p.id == workspace.replaces_publication_id for p in found), "PUBLICATION_HEAD_CHANGED",
                "The published rota this replaces was changed or replaced meanwhile; choose again", 409,
                overlaps(db, workspace.department_id, workspace))
        old = check_replacement(db, workspace)
        old.effective_until = workspace.starts_on
        db.flush()
        return None, old, None
    require(not found, "OVERLAPPING_PUBLICATION", "These days already have a published rota; choose how this rota fits", 409,
            overlaps(db, workspace.department_id, workspace))
    return None, None, None


def flags(db, department_id, rows, *, has_publications=True):
    """Per rota in a list: competing drafts for the same days, published rotas it overlaps without a decision and, only
    where there are any, archived published rotas that keep its days (`archived_holds`).
    shortcut: compares every live rota with every other (tens per department); index by date if that grows."""
    live = [r for r in rows if r.status in LIVE and r.archived_at is None]
    if not live:
        return {}
    lo, hi = min(r.starts_on for r in live), max(r.ends_on for r in live)
    W = m.Workspace
    drafts = list(db.execute(select(W.id, W.starts_on, W.ends_on).where(
        _competing_draft_clause(department_id, lo, hi))))
    found = list(_with_kept(db, [department_id], lo, hi, True)) if has_publications else []
    pubs = [pub for pub, kept in found if kept is None]
    archived = [(pub, kept) for pub, kept in found if kept is not None and kept > pub.starts_on]
    result = {}
    for r in live:
        start, end = window(db, r)
        result[r.id] = {"drafts": [i for i, a, b in drafts if i != r.id and a < end and start < b],
                        "publications": [p.id for p in pubs if p.starts_on < end and start < until(p) and not acknowledged(r, p)]}
        if held := [p.id for p, kept in archived if p.starts_on < end and start < kept and not takes_over(db, r, p)]:
            result[r.id]["archived"] = held
    return result
