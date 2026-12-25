"""Which other rotas lose this published rota's duties when it is archived (read only, for the Archive dialog).

A check reads published duties for some days around its own rota, and further back where a duty run, a quota or a
fairness goal looks back further. An archived rota is left out of all of them (`schedule.current_publications`).

Checks in other departments change too where somebody works in both. Neither those rotas nor that fact is said here: a
planner is shown the memberships of their own department only, so it would tell them who works elsewhere."""
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.orm import defer

from apps.api import models as m
from apps.api.snapshots import SNAPSHOT_WINDOW_PADDING, domain_snapshot, snapshot_window
from packages.domain.duty_runs import context_padding
from packages.domain.fairness import balance_goals
from packages.domain.patterns import duty_alternation_policies
from packages.domain.time import aware
from . import schedule
from .common import rota_names
from .fairness import history_start
from .workspace_access import visible_ids

FAR_ROTAS = 12  # Rotas beyond the days every check reads: each needs its own rules, so only the nearest are read.


def first_day_read(db, workspace):
    """The first day whose published duties a check of this rota reads, by the rules it is checked with."""
    data = domain_snapshot(db, workspace, include_external=False, include_objectives=False,
                           include_fairness_history=False, include_manifest=False)
    zone = data['organisation']['timezone']
    lo, _ = snapshot_window(workspace, zone, padding_days=context_padding(data))
    if quota := data.get('quota_context'):
        lo = min(lo, aware(datetime.fromisoformat(quota['start'])))
    first = lo.astimezone(ZoneInfo(zone)).date()
    history = history_start(data, balance_goals(data), duty_alternation_policies(data))
    return min(first, history) if history else first


def readers(db, actor, workspace, *, archived=False):
    """Open drafts and published rotas that are not over yet and whose checks read this one's days, by first day.

    `unread`: later rotas not looked at, beyond FAR_ROTAS. `archived`: asked for an archived rota, about to be restored."""
    W, P = m.Workspace, m.Publication
    pub = db.scalar(select(P).where(P.workspace_id == workspace.id, P.current.is_(True))
                    .options(defer(P.snapshot), defer(P.validation)))
    if pub is None or (workspace.archived_at is not None) != archived:
        return {'rotas': [], 'unread': 0}
    first, last = pub.starts_on, schedule.until(pub)
    today = m.now().astimezone(ZoneInfo(schedule.zone_of(db, workspace.department_id))).date()
    others = db.scalars(select(W).options(defer(W.validation), defer(W.review_snapshot)).where(
        W.department_id == workspace.department_id, W.id != workspace.id, W.archived_at.is_(None),
        W.status.in_((*schedule.LIVE, 'published')), W.ends_on > today,
        # A change to this very rota has its days, not its context.
        or_(W.base_publication_id.is_(None), W.base_publication_id != pub.id),
        ~W.id.in_(select(m.PublicationChangeList.workspace_id)),
        W.id.in_(visible_ids(actor.identity_id, actor.permits('coordinator')))).order_by(W.starts_on, W.created_at, W.id)).all()
    near = {w.id for w in others if w.starts_on - SNAPSHOT_WINDOW_PADDING < last and first < w.ends_on + SNAPSHOT_WINDOW_PADDING}
    far = [w for w in others if w.id not in near and w.starts_on >= last]
    found = near | {w.id for w in far[:FAR_ROTAS] if first_day_read(db, w) < last}
    rows = [w for w in others if w.id in found]
    names = rota_names(db, actor.roles, actor.person_id, {w.id: w.name for w in rows})
    return {'rotas': [{'workspace_id': w.id, 'name': names[w.id], 'status': w.status,
                       'starts_on': w.starts_on.isoformat(), 'ends_on': w.ends_on.isoformat()} for w in rows],
            'unread': max(0, len(far) - FAR_ROTAS)}
