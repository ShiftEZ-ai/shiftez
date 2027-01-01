"""Version-bound sequential review; delegated authority never becomes an override."""
from datetime import timedelta
from sqlalchemy import select
from packages.contracts import schemas as s
from packages.domain.time import aware
from apps.api import models as m
from apps.api.auth import Actor, current_roles, department_roles, effective_roles, require_role
from apps.api.errors import Problem, require
from apps.api.serialization import record
from apps.api.snapshots import fingerprints, snapshot_hash
from .common import scoped, expected, history, history_version, bump_inputs, range_overlaps, outbox
from . import independence
from .independence import person_key


def key_of(db, identity_id, context=None):
    """Use the audience's identity-key batch before falling back to one identity read."""
    keys = (context or {}).get("identity_keys", {})
    return keys[identity_id] if identity_id in keys else person_key(db, identity_id)

REVIEW_ROLES = {"approver", "programme_lead"}
DEFAULT_STEP = s.ReviewStep(key="independent_review", label="Independent approval").model_dump(mode="json")
STALE_APPROVAL_MESSAGE = ("Approval is still recorded, but its review is out of date. Reopen this rota, check it, "
                          "submit it again and obtain renewed approval before publishing.")


def live_roles(db, identity_id, department_id):
    identity = db.get(m.Identity, identity_id)
    return current_roles(db, identity_id, department_id) if identity and not identity.disabled else frozenset()


def _workspace_authors(workspace):
    return {workspace.created_by, workspace.last_edited_by}


def _submission_events(workspace):
    return select(m.AuditEvent).where(m.AuditEvent.department_id == workspace.department_id,
        m.AuditEvent.target_id == workspace.id, m.AuditEvent.action == "workspace.submit")


_UNSET = object()


def _edit_authors(db, workspace, known):
    """Everyone beyond `known` with a kept edit of this rota that is not a reviewer's return.

    Only the kept rota copy says which it is, and a copy is large. The edits are listed without their copies, then
    each person's copies are opened one at a time until one is an ordinary edit; only returns means all are opened."""
    change = m.ChangeSet
    edits = {}
    for change_id, actor_id in db.execute(select(change.id, change.actor_id).where(change.workspace_id == workspace.id)):
        if actor_id not in known:
            edits.setdefault(actor_id, []).append(change_id)
    if not edits:
        return set()
    # The mark is selected, never a condition: PostgreSQL may test a condition before the id, and so open every copy.
    mark = select(change.before_snapshot['_review_action'].as_string()).where(change.workspace_id == workspace.id)
    return {actor_id for actor_id, change_ids in edits.items()
            if any(db.scalar(mark.where(change.id == change_id)) is None for change_id in change_ids)}


def _workspace_swap(db, workspace, context=None):
    if context is not None and 'swap' in context:
        return context['swap']
    swap = db.scalar(select(m.SwapRequest).where(m.SwapRequest.workspace_id == workspace.id))
    if context is not None:
        context['swap'] = swap
    return swap


def _swap_party_keys(db, workspace, context=None):
    if context is not None and 'swap_keys' in context:
        return context['swap_keys']
    swap = _workspace_swap(db, workspace, context)
    if not swap:
        keys = set()
    else:
        keys = {'person:' + swap.proposer_person_id, 'person:' + swap.recipient_person_id,
                key_of(db, swap.proposer_id, context), key_of(db, swap.recipient_id, context)}
    if context is not None:
        context['swap_keys'] = keys
    return keys


def contributors(db, workspace, *, context=None, extra_identity_ids=()):
    identities = _workspace_authors(workspace)
    identities.update(_edit_authors(db, workspace, identities))
    # Each successful submission counts, including a resend after a different reviewer returns the rota.
    if context is not None and 'submission_actor_ids' in context:
        identities.update(context['submission_actor_ids'])
    else:
        identities.update(db.scalars(_submission_events(workspace).with_only_columns(m.AuditEvent.actor_id).distinct()))
    for actor_id, payload in db.execute(select(m.WorkspaceMergeProposal.actor_id, m.WorkspaceMergeProposal.payload).where(
            m.WorkspaceMergeProposal.target_workspace_id == workspace.id,
            m.WorkspaceMergeProposal.status == 'applied')):
        identities.add(actor_id)
        if payload:
            identities.update(payload.get('contributor_identity_ids', []))
    for rows in (workspace.rule_adjustments or [], workspace.target_overrides or []):
        identities.update(row.get('by') or row.get('actor_id') or row.get('created_by') for row in rows)
    swap = _workspace_swap(db, workspace, context)
    if swap:
        identities.update({swap.proposer_id, swap.recipient_id})
    identities.discard(None)
    known_keys = context.setdefault('identity_keys', {}) if context is not None else {}
    lookup_ids = (identities | set(extra_identity_ids)) - {None} - known_keys.keys()
    if lookup_ids:
        people = dict(db.execute(select(m.Identity.id, m.Identity.person_id).where(m.Identity.id.in_(lookup_ids))).all())
        for ident in lookup_ids:
            known_keys[ident] = 'person:' + people[ident] if people.get(ident) else 'identity:' + ident
    keys = {known_keys[i] for i in identities}
    if swap:
        # Its change can have been prepared anew, after a publication or an Undo: whoever worked on any of them still did.
        # The one before is followed here, and what came before that by its own turn.
        from .swaps import earlier_forms
        earlier = next((row.workspace_id for row in earlier_forms(db, swap) if row.workspace_id), None)
        if earlier:
            keys |= contributors(db, db.get(m.Workspace, earlier))
    return keys


def contributed(db, workspace, identity_id):
    return identity_id in _workspace_authors(workspace) or person_key(db, identity_id) in contributors(db, workspace)


def route_command(db, actor, command):
    if command.kind in {"review_route.create", "review_route.update"}:
        require_role(actor, "admin")
        value = s.ReviewRouteInput.model_validate(command.payload)
        if command.kind.endswith("update"):
            row = scoped(db, m.ReviewRoute, command.target_id, actor)
            expected(row, command.expected_revision)
            require(row.status == "proposed", "ROUTE_IMMUTABLE", "Create a replacement proposal for an activated route", 409)
            # Preserve latest ownership; append-only history retains every proposal author.
            row.created_by = actor.identity_id
            for key, val in value.model_dump(exclude={"reason"}).items():
                if key == "purpose" and key not in value.model_fields_set:
                    continue
                setattr(row, key, val)
            row.revision += 1
        else:
            row = m.ReviewRoute(department_id=actor.department_id, created_by=actor.identity_id,
                                **value.model_dump(exclude={"reason"}))
            db.add(row)
    else:
        require_role(actor, "approver")
        value = s.Decision.model_validate(command.payload)
        row = scoped(db, m.ReviewRoute, command.target_id, actor)
        expected(row, command.expected_revision)
        authors = {row.created_by}
        authors.update(entry.actor_id for entry in db.scalars(select(m.DefinitionHistory).where(
            m.DefinitionHistory.kind == "review_routes", m.DefinitionHistory.object_id == row.id))
            if entry.snapshot.get("status") == "proposed")
        independence.ensure(db, actor, "route.decide", person_key(db, actor.identity_id) not in {person_key(db, author) for author in authors},
                            "A person who did not author this proposal must activate or retire it", value.reason, row.id)
        if command.kind == "review_route.activate":
            require(row.status == "proposed", "ROUTE_STATE", "Only a proposed route can be activated", 409)
            s.ReviewRouteDefinition.model_validate(row.definition)
            for other in db.scalars(select(m.ReviewRoute).where(m.ReviewRoute.department_id == actor.department_id,
                                                               m.ReviewRoute.status == "active",
                                                               m.ReviewRoute.purpose == "rota")):
                require(row.purpose == "swap" or not range_overlaps(row.starts_on, row.ends_on, other.starts_on, other.ends_on),
                        "ROUTE_OVERLAP", "Retire or bound overlapping routes before activation", 409)
            row.status, row.activated_by = "active", actor.identity_id
        elif command.kind == "review_route.retire":
            require(row.status == "active", "ROUTE_STATE", "Only an active route can be retired", 409)
            require(db.get(m.Department, actor.department_id).swap_review_route_id != row.id,
                    "ROUTE_IN_USE", "Choose another swap review route or clear it in department settings before retiring this route", 409)
            row.status = "retired"
        else:
            require(False, "UNKNOWN_COMMAND", "Unsupported review route command")
        row.revision += 1
        bump_inputs(db, actor)
    history(db, actor, "review_routes", row, value.reason)
    return {"route": record(row)}


def resolve_route(db, workspace, *, swap=_UNSET):
    swap = db.scalar(select(m.SwapRequest).where(m.SwapRequest.workspace_id == workspace.id)) if swap is _UNSET else swap
    selected = db.get(m.Department, workspace.department_id).swap_review_route_id if swap else None
    if selected:
        route = db.get(m.ReviewRoute, selected)
        require(route is not None and route.department_id == workspace.department_id and route.status == "active",
                "REVIEW_ROUTE_REQUIRED", "Activate the department's selected swap review route before proceeding", 409)
        require(route.purpose == "swap", "ROUTE_PURPOSE", "The department's selected review route must be for swaps", 409)
        require(route.starts_on <= workspace.starts_on and (route.ends_on is None or workspace.ends_on <= route.ends_on),
                "REVIEW_ROUTE_BOUNDARY", "The full swap amendment must fit the selected review route", 409)
        return route_snapshot(route, workspace)
    routes = [r for r in db.scalars(select(m.ReviewRoute).where(m.ReviewRoute.department_id == workspace.department_id,
              m.ReviewRoute.purpose == "rota",
              m.ReviewRoute.status.in_(["active", "retired"])))
              if range_overlaps(workspace.starts_on, workspace.ends_on, r.starts_on, r.ends_on)]
    active = [r for r in routes if r.status == "active"]
    if active:
        require(len(active) == 1 and active[0].starts_on <= workspace.starts_on
                and (active[0].ends_on is None or workspace.ends_on <= active[0].ends_on),
                "REVIEW_ROUTE_BOUNDARY", "The full workspace must fit a single active review route; split the period", 409)
        route = active[0]
        return route_snapshot(route, workspace)
    require(not routes, "REVIEW_ROUTE_REQUIRED", "A retired route covers this period; activate an explicit replacement", 409)
    require(workspace.urgency != "urgent", "URGENT_ROUTE_UNCONFIGURED", "Urgency requires an explicitly activated urgent route", 409)
    return {"schema_version": 1, "route_id": None, "route_revision": None,
            "name": "Independent approval (built-in)", "mode": "routine", "steps": [dict(DEFAULT_STEP)]}


def route_snapshot(route, workspace):
    definition = s.ReviewRouteDefinition.model_validate(route.definition)
    steps = definition.urgent_steps if workspace.urgency == "urgent" else definition.steps
    require(bool(steps), "URGENT_ROUTE_UNCONFIGURED", "This route has no independently activated urgent pathway", 409)
    return {"schema_version": 1, "route_id": route.id, "route_revision": route.revision,
            "name": route.name, "mode": workspace.urgency,
            "steps": [step.model_dump(mode="json") for step in steps]}


_MAX_AFFECTED_ROTAS = 20


def _route_steps_summary(route):
    steps = (route.definition or {}).get("steps") or []
    return [{
        "role": step.get("role", "approver"),
        "approvals_required": int(step.get("approvals_required") or 1),
        "label": step.get("label") or "",
    } for step in steps]


def _route_ref(route):
    return {"id": route.id, "name": route.name, "steps": _route_steps_summary(route)}


def _covers_span(covering_routes, start, end):
    """True when `covering_routes` (non-overlapping active rota routes) cover `[start, end)` without gaps."""
    if not covering_routes:
        return False
    cursor = start
    for route in sorted(covering_routes, key=lambda r: (r.starts_on, r.id)):
        if route.starts_on > cursor:
            return False
        if route.ends_on is None:
            return True
        if route.ends_on > cursor:
            cursor = route.ends_on
        if end is not None and cursor >= end:
            return True
    return end is not None and cursor >= end


def retire_impacts(db, actor, routes):
    """Report affected in-review rotas and post-retirement approval authority for each active route.

    Matches `resolve_route` and `route_command('review_route.retire')` using bounded batch queries.
    """
    active_routes = [route for route in routes if route.status == "active"]
    if not active_routes:
        return {}
    dept = db.get(m.Department, actor.department_id)
    swap_route_id = dept.swap_review_route_id if dept else None
    all_routes = list(db.scalars(select(m.ReviewRoute).where(
        m.ReviewRoute.department_id == actor.department_id,
        m.ReviewRoute.status.in_(("active", "proposed", "retired")),
    ).order_by(m.ReviewRoute.starts_on, m.ReviewRoute.id)))
    by_id = {route.id: route for route in all_routes}

    can_read_rotas = actor.permits("coordinator", "approver", "programme_lead", "auditor")
    affected_by_route = {route.id: [] for route in active_routes}
    if can_read_rotas:
        from sqlalchemy.orm import load_only
        from .common import rota_names
        W = m.Workspace
        live = list(db.scalars(select(W).options(load_only(
            W.id, W.name, W.status, W.starts_on, W.ends_on, W.review_snapshot,
        )).where(
            W.department_id == actor.department_id,
            W.archived_at.is_(None),
            W.status.in_(("submitted", "approved")),
            ~W.id.in_(select(m.PublicationChangeList.workspace_id)),
        ).order_by(W.starts_on, W.id)))
        if live:
            names = rota_names(db, actor.roles, actor.person_id, {w.id: w.name for w in live})
            legacy_ids = [w.id for w in live if w.review_snapshot is None]
            swap_workspace_ids = set(db.scalars(select(m.SwapRequest.workspace_id).where(
                m.SwapRequest.department_id == actor.department_id,
                m.SwapRequest.workspace_id.in_(legacy_ids),
            ))) if legacy_ids else set()
            for w in live:
                item = {
                    "id": w.id,
                    "name": names[w.id],
                    "status": w.status,
                    "starts_on": w.starts_on.isoformat(),
                    "ends_on": w.ends_on.isoformat(),
                }
                if w.review_snapshot is not None:
                    rid = w.review_snapshot.get("route_id")
                    if rid in affected_by_route:
                        affected_by_route[rid].append(item)
                else:
                    for route in active_routes:
                        if route.purpose == "swap":
                            if w.id in swap_workspace_ids and swap_route_id == route.id:
                                affected_by_route[route.id].append(item)
                        elif (w.id not in swap_workspace_ids or not swap_route_id) and range_overlaps(
                            w.starts_on, w.ends_on, route.starts_on, route.ends_on
                        ):
                            affected_by_route[route.id].append(item)

    impacts = {}
    for route in active_routes:
        overlapping_proposed = [
            _route_ref(r) for r in all_routes
            if r.purpose == "rota" and r.status == "proposed"
            and range_overlaps(route.starts_on, route.ends_on, r.starts_on, r.ends_on)
        ][:3]
        in_use_swap = route.purpose == "swap" and swap_route_id == route.id
        if in_use_swap:
            after = {"kind": "blocked_swap_setting", "routes": [], "proposed_replacements": []}
        elif route.purpose == "rota":
            after = {"kind": "replacement_required", "routes": [], "proposed_replacements": overlapping_proposed}
        elif swap_route_id and swap_route_id != route.id:
            selected = by_id.get(swap_route_id)
            if selected is not None and selected.status == "active" and selected.purpose == "swap":
                after = {"kind": "route", "routes": [_route_ref(selected)], "proposed_replacements": []}
            else:
                after = {"kind": "replacement_required", "routes": [], "proposed_replacements": []}
        else:
            rota_overlapping = [
                r for r in all_routes
                if r.purpose == "rota" and r.status in ("active", "retired")
                and range_overlaps(route.starts_on, route.ends_on, r.starts_on, r.ends_on)
            ]
            active_rota = [r for r in rota_overlapping if r.status == "active"]
            retired_rota = [r for r in rota_overlapping if r.status == "retired"]
            if active_rota and _covers_span(active_rota, route.starts_on, route.ends_on):
                after = {"kind": "route", "routes": [_route_ref(r) for r in active_rota], "proposed_replacements": []}
            elif active_rota:
                after = {
                    "kind": "route_or_replacement" if retired_rota else "route_or_built_in",
                    "routes": [_route_ref(r) for r in active_rota],
                    "proposed_replacements": overlapping_proposed if retired_rota else [],
                }
            elif retired_rota:
                after = {"kind": "replacement_required", "routes": [], "proposed_replacements": overlapping_proposed}
            else:
                after = {"kind": "built_in", "routes": [], "proposed_replacements": []}
        rows = affected_by_route[route.id]
        impacts[route.id] = {
            "affected_rotas": rows[:_MAX_AFFECTED_ROTAS],
            "affected_rota_count": len(rows),
            "in_use_as_swap_route": in_use_swap,
            "after_retirement": after,
        }
    return impacts


def require_swap_independence(db, workspace, keys, *, context=None):
    parties = _swap_party_keys(db, workspace, context)
    if parties:
        require(not keys & parties, "SELF_APPROVAL", "Swap parties cannot approve their own exchange", 403)


def assert_route_current(db, workspace, *, context=None):
    snap = workspace.review_snapshot
    # Kept beside the route when the rota was sent: its inputs, and the department's settings for a published change.
    beside = {'input_fingerprint', *s.PUBLISHED_CHANGE_DEFAULTS}
    swap = _workspace_swap(db, workspace, context) if context is not None else _UNSET
    require(snap is not None and {key: value for key, value in snap.items() if key not in beside}
            == resolve_route(db, workspace, swap=swap),
            "STALE_REVIEW_ROUTE", "The applicable review route changed; reopen and obtain renewed review", 409)


def decisions(db, workspace):
    return list(db.scalars(select(m.ReviewDecision).where(m.ReviewDecision.workspace_id == workspace.id,
                m.ReviewDecision.content_revision == workspace.content_revision).order_by(m.ReviewDecision.created_at, m.ReviewDecision.seq)))


def withdraw(db, actor, workspace, reason, *, return_note=None):
    """Withdraw the current rota review through the same path used by Reopen.

    Review decisions remain immutable evidence; only the live workflow fields
    move back to a draft so an archive can later restore the captured state.
    """
    require(workspace.status in {'submitted', 'approved'}, 'WORKFLOW_STATE',
            'Only a submitted or approved rota has a review to withdraw', 409)
    from . import acknowledged_gaps
    acknowledged_gaps.reopen_undo(db, actor, workspace, reason)
    workspace.status = 'draft'
    workspace.submitted_fingerprint = None
    workspace.submitted_at = None
    workspace.review_snapshot = None
    workspace.validation = None
    workspace.return_note = return_note
    workspace.content_revision += 1
    from .generation_resume import clear_generation_resume
    clear_generation_resume(db, workspace_id=workspace.id)
    from .published_changes import on_reviewed
    on_reviewed(db, actor, workspace, reason)
    bump_inputs(db, actor)


def _inputs_match(workspace, submitted_gate, current):
    full, gate = current
    submitted = workspace.submitted_fingerprint
    return bool(submitted and (submitted == full or (submitted_gate and submitted_gate == gate)))


def inputs_match(workspace, data):
    manifest = data['input_manifest']
    return _inputs_match(workspace, (workspace.review_snapshot or {}).get('input_fingerprint'),
                         (manifest['token'], manifest['review_token']))


def read_input_status(db, workspaces, *, checks=None):
    """Resolve review currency for live reviews only, including cold collection reads."""
    rows = [w for w in workspaces if w.status in ('submitted', 'approved')]
    if not rows:
        return {}, set()
    W = m.Workspace
    deferred = [w.id for w in rows if 'review_snapshot' not in w.__dict__]
    submitted = dict(db.execute(select(W.id, W.review_snapshot['input_fingerprint'].as_string())
                                .where(W.id.in_(deferred))).all()) if deferred else {}
    for w in rows:
        if w.id not in submitted:
            submitted[w.id] = (w.review_snapshot or {}).get('input_fingerprint')
    current = fingerprints(db, rows, checks=checks, reload=False, review=True)
    return ({wid: value[0] for wid, value in current.items()},
            {w.id for w in rows if not _inputs_match(w, submitted[w.id], current[w.id])})


def progress(db, workspace, *, stale_inputs=None, _meta=None):
    if stale_inputs is None:
        _, outdated = read_input_status(db, [workspace])
        stale_inputs = workspace.id in outdated
    # Unsubmitted drafts hold no review snapshot; avoid lazy-loading the deferred column on compact reads.
    snap = (None if 'review_snapshot' not in workspace.__dict__
            and workspace.status == 'draft' and workspace.submitted_at is None
            else workspace.review_snapshot)
    if snap is None:
        return {"route": None, "steps": [], "pending_step": None, "complete": False, "legacy": True,
                "stale_inputs": stale_inputs}
    all_decisions = decisions(db, workspace)
    if _meta is not None:
        _meta['decisions'] = all_decisions
    steps, pending = _step_progress(workspace, all_decisions)
    # ME-25: what the coordinator wrote when submitting, for the approver (one indexed read; the empty default note
    # "Routine update" is not a note).
    if _meta is not None and workspace.status == 'submitted':
        events = db.execute(select(m.AuditEvent.actor_id, m.AuditEvent.reason, m.AuditEvent.created_at).where(
            m.AuditEvent.department_id == workspace.department_id,
            m.AuditEvent.target_id == workspace.id,
            m.AuditEvent.action == "workspace.submit",
        ).order_by(m.AuditEvent.created_at.desc())).all()
        _meta['submission_actor_ids'] = {actor_id for actor_id, _, _ in events if actor_id}
        sent_row = events[0] if events else None
        submission = {"note": sent_row.reason if sent_row.reason != "Routine update" else None,
                      "by": sent_row.actor_id, "at": aware(sent_row.created_at).isoformat()} if sent_row else None
    else:
        sent = db.scalar(_submission_events(workspace).order_by(m.AuditEvent.created_at.desc()).limit(1))
        submission = {"note": sent.reason if sent.reason != "Routine update" else None, "by": sent.actor_id,
                      "at": aware(sent.created_at).isoformat()} if sent else None
    return {"route": snap, "steps": steps, "pending_step": pending, "complete": pending is None, "submission": submission,
            "stale_inputs": stale_inputs}


def _step_progress(workspace, all_decisions):
    snap = workspace.review_snapshot
    started = aware(workspace.submitted_at) if workspace.submitted_at else m.now()
    steps = []
    pending = None
    for step in snap["steps"]:
        approvals = [a for a in all_decisions if a.step_key == step["key"]]
        complete = len(approvals) >= step["approvals_required"]
        due = started + timedelta(hours=step["deadline_hours"])
        ready = pending is None
        item = {**step, "approved_count": len(approvals), "complete": complete,
                "due_at": due.isoformat() if ready else None,
                "escalated": ready and not complete and m.now() >= due and bool(step["escalation_role"]),
                "reviewers": [record(a) for a in approvals]}
        steps.append(item)
        if not complete and pending is None:
            pending = item
        if complete:
            started = max(aware(a.created_at) for a in approvals)
    return steps, pending


def delegation_command(db, actor, command):
    if command.kind == "review_delegation.create":
        require_role(actor, *REVIEW_ROLES)
        value = s.ReviewDelegationInput.model_validate(command.payload)
        route = scoped(db, m.ReviewRoute, value.route_id, actor)
        require(route.status == "active", "ROUTE_STATE", "Delegation requires an active route", 409)
        definition = s.ReviewRouteDefinition.model_validate(route.definition)
        step = next((step for step in definition.steps + (definition.urgent_steps or []) if step.key == value.step_key), None)
        require(step is not None, "STEP_NOT_FOUND", "Step does not belong to this route", 404)
        require(step.role in actor.roles, "DELEGATION_AUTHORITY", "Only the primary step authority can delegate its own review", 403)
        require(person_key(db, actor.identity_id) != person_key(db, value.delegate_id), "SELF_DELEGATION", "Choose a different person", 403)
        require(bool(live_roles(db, value.delegate_id, actor.department_id) & REVIEW_ROLES),
                "DELEGATE_INELIGIBLE", "The delegate needs an active departmental reviewer role", 403)
        require(value.starts_at >= m.now() - timedelta(minutes=5) and value.expires_at > m.now(),
                "DELEGATION_DATES", "Do not backdate or create an expired delegation")
        row = m.ReviewDelegation(department_id=actor.department_id, delegator_id=actor.identity_id,
                                 route_revision=route.revision, **value.model_dump())
        db.add(row)
    else:
        require(command.kind in {"review_delegation.revoke", "review_delegation.restore"},
                "UNKNOWN_COMMAND", "Unsupported delegation command")
        require_role(actor, "admin", *REVIEW_ROLES)
        restoring = command.kind == "review_delegation.restore"
        value = (s.AuthorityRestoreInput if restoring else s.Decision).model_validate(command.payload)
        row = scoped(db, m.ReviewDelegation, command.target_id, actor)
        expected(row, command.expected_revision)
        require(row.delegator_id == actor.identity_id or actor.permits("admin"),
                "FORBIDDEN", "Only the delegator or an admin can revoke or restore this delegation", 403)
        if restoring:
            require(row.revoked, "DELEGATION_STATE", "Only a revoked delegation can be restored", 409)
            previous = history_version(db, actor, "review_delegations", row.id)
            require(previous is None or not previous.snapshot.get("restored_to_id"),
                    "DELEGATION_STATE", "This delegation was already restored; reload to use its replacement", 409)
            require(aware(row.expires_at) > m.now(), "DELEGATION_EXPIRED",
                    "This delegation has expired; ask the original reviewer to create a new delegation", 409)
            route = scoped(db, m.ReviewRoute, row.route_id, actor)
            require(route.status == "active" and route.revision == row.route_revision,
                    "STALE_REVIEW_ROUTE", "The review route changed; create a new delegation for the active route", 409)
            definition = s.ReviewRouteDefinition.model_validate(route.definition)
            step = next((step for step in definition.steps + (definition.urgent_steps or []) if step.key == row.step_key), None)
            require(step is not None and step.role in live_roles(db, row.delegator_id, actor.department_id),
                    "DELEGATION_AUTHORITY", "The original delegator no longer has this review authority; restore their departmental role or re-enable their account before retrying", 403)
            require(person_key(db, row.delegator_id) != person_key(db, row.delegate_id),
                    "SELF_DELEGATION", "Choose a delegate representing a different person", 403)
            require(bool(live_roles(db, row.delegate_id, actor.department_id) & REVIEW_ROLES),
                    "DELEGATE_INELIGIBLE", "Restore the delegate's departmental reviewer access and enabled account before retrying", 403)
            source = row
            # Keep revoked evidence immutable; advancing its revision consumes this Undo.
            source.revision += 1
            row = m.ReviewDelegation(**{key: getattr(source, key) for key in (
                "department_id", "route_id", "route_revision", "step_key", "delegator_id", "delegate_id",
                "starts_at", "expires_at", "reason")})
            db.add(row)
            db.flush()
            history(db, actor, "review_delegations", source, value.reason, snapshot_extra={"restored_to_id": row.id})
            history(db, actor, "review_delegations", row, value.reason,
                    snapshot_extra={"restored_from_id": source.id, "restored_from_revision": command.expected_revision})
            return {"delegation": record(row)}
        require(not row.revoked, "DELEGATION_REVOKED", "Delegation is already revoked", 409)
        row.revoked = True
        row.revision += 1
    history(db, actor, "review_delegations", row, value.reason)
    return {"delegation": record(row)}


def validate_delegation(db, workspace, step, delegation_id, approved_by, *, now=None):
    row = db.get(m.ReviewDelegation, delegation_id)
    snap = workspace.review_snapshot
    require(row is not None and row.department_id == workspace.department_id
            and row.route_id == snap["route_id"] and row.route_revision == snap["route_revision"]
            and row.step_key == step["key"] and row.delegate_id == approved_by,
            "DELEGATION_SCOPE", "Delegation does not cover this reviewer, route version and step", 403)
    now = m.now() if now is None else now
    require(not row.revoked and aware(row.starts_at) <= now < aware(row.expires_at),
            "DELEGATION_INACTIVE", "Delegation is expired, not yet effective or revoked", 409)
    require(step["role"] in live_roles(db, row.delegator_id, workspace.department_id)
            and bool(live_roles(db, row.delegate_id, workspace.department_id) & REVIEW_ROLES),
            "APPROVER_REVOKED", "A represented or delegated review authority is no longer active", 409)
    return row


def validate_existing(db, workspace, *, now=None, contributors_keys=None, context=None):
    """Check every prior decision, including identity/person separation and revocation."""
    all_decisions = context['decisions'] if context is not None and 'decisions' in context else decisions(db, workspace)
    if not all_decisions:
        return set()
    if contributors_keys is None:
        if context is not None and 'contributors' in context:
            contributors_keys = context['contributors']
        else:
            decision_ids = {ident for d in all_decisions for ident in (d.approved_by, d.authority_id)}
            contributors_keys = contributors(db, workspace, context=context, extra_identity_ids=decision_ids)
            if context is not None:
                context['contributors'] = contributors_keys
    used = set()
    steps = {step["key"]: step for step in workspace.review_snapshot["steps"]}
    route_hash = snapshot_hash(workspace.review_snapshot)
    for decision in all_decisions:
        require(decision.fingerprint == workspace.submitted_fingerprint and decision.route_hash == route_hash,
                "STALE_APPROVAL", STALE_APPROVAL_MESSAGE, 409)
        step = steps.get(decision.step_key)
        require(step is not None, "STALE_APPROVAL", "Review step is no longer supported", 409)
        keys = {key_of(db, decision.approved_by, context), key_of(db, decision.authority_id, context)}
        require_swap_independence(db, workspace, keys, context=context)
        # An approval given under a self-approval permission stays valid even after the permission ends.
        require(decision.self_approval_id is not None or not keys & contributors_keys,
                "SELF_APPROVAL", "A change participant cannot approve their own candidate", 403)
        require(not keys & used, "DUPLICATE_REVIEWER", "Each approval seat must represent a different person", 409)
        used.update(keys)
        if decision.delegation_id:
            delegation = validate_delegation(db, workspace, step, decision.delegation_id, decision.approved_by, now=now)
            require(delegation.delegator_id == decision.authority_id and decision.authority_role == step["role"],
                    "DELEGATION_SCOPE", "Represented authority changed", 409)
            if context is not None and 'review_deadlines' in context:
                expiry = aware(delegation.expires_at)
                context['prior_expiry'] = min(context.get('prior_expiry', expiry), expiry)
        else:
            require(decision.approved_by == decision.authority_id and decision.authority_role in {step["role"], step["escalation_role"]}
                    and decision.authority_role in live_roles(db, decision.approved_by, workspace.department_id),
                    "APPROVER_REVOKED", "The approving authority is no longer active; obtain a new review", 409)
    return used


def can_review(db, actor, workspace, *, authority_id=None, context=None):
    authority_id = authority_id or actor.identity_id
    if context is not None and 'contributors' in context:
        involved = context['contributors']
    else:
        involved = contributors(db, workspace, context=context,
                                extra_identity_ids=(actor.identity_id, authority_id))
        if context is not None:
            context['contributors'] = involved
    actor_key = key_of(db, actor.identity_id, context)
    authority_key = key_of(db, authority_id, context)
    keys = {actor_key, authority_key}
    swap_keys = _swap_party_keys(db, workspace, context)
    if keys & swap_keys:
        return False
    independent = not keys & involved
    if authority_id != actor.identity_id and authority_key in involved:
        return False
    indep_context = context if (context is not None and 'held' in context and 'permissions' in context) else None
    return independence.can_decide(db, actor, 'rota.approve', independent, context=indep_context)


def approves_alone(db, actor, workspace):
    """Whether this person's approval of their own rota would complete its review by itself: they hold the permission to
    approve their own work and the role of the only seat. A route with a second seat always needs a second person."""
    if independence.permission_for(db, actor, 'rota.approve') is None:
        return False
    try:
        steps = resolve_route(db, workspace)['steps']
    except Problem:
        return False  # No route covers it: nobody can approve it alone.
    return len(steps) == 1 and steps[0]['approvals_required'] == 1 and steps[0]['role'] in actor.roles


def deciders(db, workspace, roles, identities):
    """The sign-ins that can take the next decision on this rota now, by the rule of the review itself (decision_access)."""
    from apps.api.auth import Actor
    if workspace.status != 'submitted' or workspace.archived_at is not None:
        return set()
    department = db.get(m.Department, workspace.department_id)
    meta = {}
    state = progress(db, workspace, _meta=meta)
    pending = state.get('pending_step')
    if state.get('stale_inputs') or pending is None:
        return set()
    reviewers = [identity for identity in identities.values() if frozenset(roles.get(identity.id, ())) & REVIEW_ROLES]
    if not reviewers:
        return set()
    held_map = department_roles(db, department.id, effective=False)
    shared = {
        **meta,
        "permissions": independence.active_permissions(db, department.id),
        "now": m.now(),
        "identity_keys": {
            identity.id: ('person:' + identity.person_id if identity.person_id else 'identity:' + identity.id)
            for identity in reviewers
        },
    }
    try:
        if workspace.review_snapshot:
            assert_route_current(db, workspace, context=shared)
            shared['route_checked'] = True
            shared['used'] = validate_existing(db, workspace, now=shared['now'], context=shared)
            delegations = tuple(db.scalars(select(m.ReviewDelegation).where(
                m.ReviewDelegation.department_id == department.id,
                m.ReviewDelegation.route_id == workspace.review_snapshot['route_id'],
                m.ReviewDelegation.step_key == pending['key'],
                m.ReviewDelegation.delegate_id.in_([identity.id for identity in reviewers]),
                m.ReviewDelegation.revoked.is_(False),
            )))
            shared['delegations'] = delegations
            delegator_ids = {row.delegator_id for row in delegations} - shared['identity_keys'].keys()
            if delegator_ids:
                people = dict(db.execute(select(m.Identity.id, m.Identity.person_id)
                                         .where(m.Identity.id.in_(delegator_ids))).all())
                for ident in delegator_ids:
                    shared['identity_keys'][ident] = 'person:' + people[ident] if people.get(ident) else 'identity:' + ident
        shared['contributors'] = shared.get('contributors') or contributors(db, workspace, context=shared)
        _swap_party_keys(db, workspace, shared)
    except Problem:
        return set()

    def decides(identity):
        actor = Actor(identity.id, department.id, department.organisation_id, identity.display_name,
                      frozenset(roles.get(identity.id, ())), identity.person_id, "")
        return decision_access(db, actor, workspace, state, context={
            **shared, "held": held_map.get(identity.id, frozenset())})["can_decide"]
    return {identity.id for identity in reviewers if decides(identity)}


def approve_step(db, actor, workspace, value, *, record_decision=True):
    fp = workspace.submitted_fingerprint
    if workspace.review_snapshot is None:
        workspace.review_snapshot, workspace.submitted_at = resolve_route(db, workspace), m.now()
    assert_route_current(db, workspace)
    used = validate_existing(db, workspace)
    review_state = progress(db, workspace, stale_inputs=False)
    pending = review_state["pending_step"]
    require(pending is not None, "REVIEW_COMPLETE", "All review steps are already complete", 409)
    authority_id, role, delegation_id = actor.identity_id, pending["role"], value.delegation_id
    if delegation_id:
        delegation = validate_delegation(db, workspace, pending, delegation_id, actor.identity_id)
        authority_id = delegation.delegator_id
    else:
        if role not in actor.roles and pending["escalated"]:
            role = pending["escalation_role"]
        require(role in actor.roles, "REVIEW_STEP_ROLE", "Your role cannot approve the pending review step", 403)
    keys = {key_of(db, actor.identity_id), key_of(db, authority_id)}
    require_swap_independence(db, workspace, keys)
    involved = contributors(db, workspace)
    # A permission covers the person holding it, never someone who delegated their review to them.
    require(authority_id == actor.identity_id or key_of(db, authority_id) not in involved, "SELF_APPROVAL",
            "A delegated review cannot approve the delegating reviewer's own rota", 403)
    permission = independence.ensure(db, actor, "rota.approve", not keys & involved,
                                     "Every contributor and swap party is excluded from independent review", value.reason, workspace.id)
    require(not keys & used, "DUPLICATE_REVIEWER", "A person or represented principal cannot fill multiple approval seats", 409)
    if not record_decision:
        return None
    decision = m.ReviewDecision(created_at=m.now(), workspace_id=workspace.id, content_revision=workspace.content_revision,
                                fingerprint=fp, route_hash=snapshot_hash(workspace.review_snapshot),
                                step_key=pending["key"], approved_by=actor.identity_id, authority_id=authority_id,
                                authority_role=role, delegation_id=delegation_id, reason=value.recorded_reason,
                                self_approval_id=permission.id if permission else None)
    db.add(decision)
    db.flush()
    complete = progress(db, workspace, stale_inputs=False)["complete"]
    if complete:
        # Retain the historical summary table/API; decisions above carry actual route authority.
        db.add(m.Approval(workspace_id=workspace.id, content_revision=workspace.content_revision,
                          fingerprint=fp, approved_by=actor.identity_id, reason=value.recorded_reason))
        workspace.status = "approved"
    return decision


def require_complete(db, workspace):
    assert_route_current(db, workspace)
    validate_existing(db, workspace)
    require(progress(db, workspace, stale_inputs=False)["complete"], "REVIEW_INCOMPLETE", "Every configured review step must be completed", 409)


def next_review_audience(db, workspace):
    """Return identities that can take the current review seat.

    This delegates eligibility to ``decision_access``, the same route, delegation,
    independence, and self-approval check used by the approval command.
    """
    if workspace.status != "submitted" or workspace.archived_at is not None:
        return set()
    progress_value = progress(db, workspace)
    pending = progress_value.get("pending_step")
    if pending is None:
        return set()
    roles = department_roles(db, workspace.department_id)
    held_roles = department_roles(db, workspace.department_id, effective=False)
    candidates = [identity_id for identity_id, held in roles.items()
                  if held.intersection(REVIEW_ROLES)]
    if not candidates:
        return set()
    department = db.get(m.Department, workspace.department_id)
    try:
        if workspace.review_snapshot:
            assert_route_current(db, workspace)
        contributor_keys = contributors(db, workspace)
        used = validate_existing(db, workspace, contributors_keys=contributor_keys) if workspace.review_snapshot else set()
    except Problem:
        return set()
    # A submitter never receives a review-seat notice for this rota.  The worker
    # drops only the actor that queued a notice, which is insufficient when a
    # later step is opened by a different approver.  Compare person keys so a
    # second sign-in cannot receive the submitter's notice either.  This is an
    # audience rule, so a self-approval grant may still be enforced by the
    # approval command when someone is acting on a rota they submitted.
    submission_ids = {identity_id for identity_id in db.scalars(
        _submission_events(workspace).with_only_columns(m.AuditEvent.actor_id).distinct()) if identity_id}
    submitter_keys = independence.person_keys(db, submission_ids)
    shared_permissions = independence.active_permissions(db, workspace.department_id)
    swap = db.scalar(select(m.SwapRequest).where(m.SwapRequest.workspace_id == workspace.id))
    swap_keys = (independence.person_keys(db, {swap.proposer_id, swap.recipient_id})
                 | {'person:' + swap.proposer_person_id, 'person:' + swap.recipient_person_id}
                 if swap else set())
    delegations = tuple(db.scalars(select(m.ReviewDelegation).where(
        m.ReviewDelegation.department_id == workspace.department_id,
        m.ReviewDelegation.route_id == workspace.review_snapshot['route_id'],
        m.ReviewDelegation.step_key == pending['key'],
        m.ReviewDelegation.delegate_id.in_(candidates),
        m.ReviewDelegation.revoked.is_(False)))) if workspace.review_snapshot else ()
    identities = {identity.id: identity for identity in db.scalars(
        select(m.Identity).where(m.Identity.id.in_(candidates), m.Identity.disabled.is_(False)))}
    candidate_keys = {identity_id: ('person:' + identity.person_id if identity.person_id else 'identity:' + identity_id)
                      for identity_id, identity in identities.items()}
    delegation_ids = {row.delegator_id for row in delegations}
    delegation_people = dict(db.execute(select(m.Identity.id, m.Identity.person_id).where(
        m.Identity.id.in_(delegation_ids or {""}))).all())
    identity_keys = {**candidate_keys, **{
        identity_id: ("person:" + person_id if person_id else "identity:" + identity_id)
        for identity_id, person_id in delegation_people.items()}}
    audience = set()
    for identity_id in candidates:
        identity = identities.get(identity_id)
        if identity is None:
            continue
        if candidate_keys[identity_id] in submitter_keys:
            continue
        actor = Actor(identity.id, workspace.department_id, department.organisation_id,
                      identity.display_name, roles.get(identity.id, frozenset()), identity.person_id, "worker")
        context = {'contributors': contributor_keys, 'used': used, 'route_checked': True,
                   'held': held_roles.get(identity.id, frozenset()), 'permissions': shared_permissions,
                   'swap_keys': swap_keys, 'delegations': delegations, 'identity_keys': identity_keys}
        if decision_access(db, actor, workspace, progress_value, context=context).get("can_decide"):
            audience.add(identity_id)
    return audience


def decision_access(db, actor, workspace, progress, *, context=None):
    """Read the same current route, seats, independence and delegation facts enforced by approve_step."""
    result = {'can_decide': False, 'can_decide_as_self': False, 'decision_role': None,
              'delegation_ids': [], 'decision_delegations': [], 'decision_reason': None}
    if workspace.status != 'submitted' or workspace.archived_at is not None:
        return {**result, 'decision_reason': 'WORKFLOW_STATE'}
    if progress.get('stale_inputs'):
        return {**result, 'decision_reason': 'STALE_INPUTS'}
    ctx = dict(context) if context is not None else {}
    if 'identity_keys' in ctx:
        ctx['identity_keys'] = dict(ctx['identity_keys'])
    now = ctx.get('now')
    try:
        if workspace.review_snapshot:
            if not ctx.get('route_checked'):
                assert_route_current(db, workspace, context=ctx)
                ctx['route_checked'] = True
            used = ctx.get('used')
            if used is None:
                used = validate_existing(db, workspace, now=now,
                                         contributors_keys=ctx.get('contributors'), context=ctx)
                ctx['used'] = used
            pending = progress['pending_step']
        else:
            used = set()
            pending = {**resolve_route(db, workspace, swap=_workspace_swap(db, workspace, ctx))['steps'][0], 'escalated': False}
        if pending is None:
            return {**result, 'decision_reason': 'REVIEW_COMPLETE'}
        result['decision_role'] = pending['role']
        own = pending['role'] in actor.roles or pending.get('escalated') and pending.get('escalation_role') in actor.roles
        can_review_own = can_review(db, actor, workspace, context=ctx)
        actor_key = key_of(db, actor.identity_id, ctx)
        own = own and can_review_own and actor_key not in used
        delegations = []
        if workspace.review_snapshot and actor.roles & REVIEW_ROLES:
            rows = (row for row in ctx.get('delegations', ()) if row.delegate_id == actor.identity_id) \
                if 'delegations' in ctx else db.scalars(select(m.ReviewDelegation).where(
                    m.ReviewDelegation.department_id == actor.department_id,
                    m.ReviewDelegation.delegate_id == actor.identity_id, m.ReviewDelegation.revoked.is_(False),
                    m.ReviewDelegation.route_id == workspace.review_snapshot['route_id'],
                    m.ReviewDelegation.step_key == pending['key']))
            for row in rows:
                try:
                    validate_delegation(db, workspace, pending, row.id, actor.identity_id, now=now)
                    keys = {actor_key, key_of(db, row.delegator_id, ctx)}
                    if not keys & used and can_review(db, actor, workspace, authority_id=row.delegator_id, context=ctx):
                        delegations.append({'id': row.id, 'expires_at': aware(row.expires_at).isoformat()})
                except Problem:
                    continue
        delegations.sort(key=lambda row: row['id'])
        # Home needs only boundaries that can change this person's actionable count. A prior
        # delegated decision must still be valid when the escalation would open the seat.
        if 'review_deadlines' in ctx:
            expiry = ctx.get('prior_expiry')
            if own or delegations:
                if expiry is not None:
                    ctx['review_deadlines'].append(expiry)
            elif (can_review_own and actor_key not in used and not pending['escalated']
                  and pending.get('escalation_role') in actor.roles and pending.get('due_at')):
                due = aware(pending['due_at'])
                if expiry is None or due < expiry:
                    ctx['review_deadlines'].append(due)
        return {**result, 'can_decide': bool(own or delegations), 'can_decide_as_self': bool(own),
            'delegation_ids': [row['id'] for row in delegations], 'decision_delegations': delegations,
            'decision_reason': None if own or delegations else 'SELF_APPROVAL' if not can_review_own else 'REVIEW_STEP_ROLE'}
    except Problem as exc:
        return {**result, 'decision_reason': exc.code}


def viewer_progress(db, actor, workspace, *, stale_inputs=None, context=None, include_warning=False):
    meta = {}
    value = progress(db, workspace, stale_inputs=stale_inputs, _meta=meta)
    merged = {**meta, **(context or {})} if meta else context
    # Only a live workspace read may include names. Command progress is saved in receipts.
    if (include_warning and value['pending_step'] and not value['stale_inputs']
            and _can_suggest(actor, workspace)):
        warning = review_approver_warning(db, workspace, actor=actor, decisions_so_far=meta['decisions'],
                                          progress_value=value)
        if warning:
            value['approval_warning'] = warning
    return {**value, **decision_access(db, actor, workspace, value, context=merged)}


def _first_short_step(options):
    """Fill earlier seats first, moving dual-role reviewers when another person can take their seat."""
    assigned = {}

    def fill(index, seen):
        for key in options[index][1]:
            if key in seen:
                continue
            seen.add(key)
            if key not in assigned or fill(assigned[key], seen):
                assigned[key] = index
                return True
        return False

    for index, (step, eligible) in enumerate(options):
        if not fill(index, set()):
            return step, bool(eligible), set(assigned)
    return None


def _review_sign_ins(ids, *extra):
    # As in access.live_role_holder, pending invitations cannot act yet.
    pending = select(m.Account.id).where(
        m.Account.identity_id == m.Identity.id, m.Account.accepted_at.is_(None)).exists()
    return select(m.Identity.id, m.Identity.person_id, *extra).where(
        m.Identity.id.in_(ids), m.Identity.disabled.is_(False), ~pending)


def _suggest_reviewers(db, actor, held, excluded, role):
    from .access import department_identities

    # Only active department members who can appear in the grant picker. Do not
    # send an account directory or persist staff names with the command.
    candidates = [iid for iid, roles in held.items() if roles - s.EXPLICIT_ROLES
                  and role not in effective_roles(roles)]
    rows = db.execute(_review_sign_ins(candidates, m.Identity.display_name).where(
        department_identities(actor)).order_by(m.Identity.display_name, m.Identity.id))
    names = []
    for iid, person, name in rows:
        key = 'person:' + person if person else 'identity:' + iid
        if key not in excluded:
            names.append(name)
            excluded.add(key)
            if len(names) == 3:
                break
    if not names:
        return None
    return "Possible choices include " + ", ".join(names) + "."


def _can_suggest(actor, workspace):
    # Swap automation has coordinator powers but no sign-in. Its resubmission
    # can be returned to the approver who triggered an automatic publication.
    return (bool(getattr(actor, "session_id", None)) and actor.department_id == workspace.department_id
            and actor.permits(*s.PERMISSIONS["planning.draft"]))


def review_approver_warning(db, workspace, *, actor=None, fresh=False, decisions_so_far=None, progress_value=None):
    """Find the first step for which the remaining reviewers cannot cover all seats."""
    if (workspace.status != "submitted" or workspace.archived_at is not None
            or not workspace.review_snapshot):
        return None
    if decisions_so_far is None:
        decisions_so_far = decisions(db, workspace)
    if progress_value is None:
        steps, pending = _step_progress(workspace, decisions_so_far)
    else:
        steps, pending = progress_value['steps'], progress_value['pending_step']
    if not pending:
        return None
    held = department_roles(db, workspace.department_id, effective=False)
    roles = {iid: effective_roles(grants) for iid, grants in held.items()}
    reviewers = db.execute(_review_sign_ins([iid for iid, grants in roles.items() if grants & REVIEW_ROLES])).all()
    department = db.get(m.Department, workspace.department_id)
    keys = {iid: 'person:' + person if person else 'identity:' + iid for iid, person in reviewers}
    # A delegation always consumes the represented reviewer's seat. That reviewer
    # must be active, independent and able to decide directly. Counting delegates
    # as extra capacity would let one authority appear to fill multiple seats.
    context = {'identity_keys': keys, 'decisions': decisions_so_far, 'delegations': (),
               'permissions': independence.active_permissions(db, department.id), 'now': m.now()}
    # The submit audit event is written after the command builds its reply.
    involved = contributors(db, workspace, context=context)
    if fresh:
        involved.add(key_of(db, actor.identity_id, context))
    context['contributors'] = involved
    try:
        if not fresh:
            assert_route_current(db, workspace, context=context)
        context['route_checked'] = True
        context['used'] = validate_existing(db, workspace, context=context, now=context['now'])
    except Problem:
        # Invalidated approvals need a new submission, not another role grant.
        return None
    parties = _swap_party_keys(db, workspace, context)
    options = []
    for step in steps:
        if step['complete']:
            continue
        eligible = set()
        for iid, person in reviewers:
            reviewer = Actor(iid, department.id, department.organisation_id, "", roles[iid], person, "")
            access = decision_access(db, reviewer, workspace, {'pending_step': step}, context={
                **context, 'held': held[iid], 'identity_keys': {iid: keys[iid]}})
            if access['can_decide_as_self']:
                eligible.add(keys[iid])
        options.extend([(step, sorted(eligible))] * (step['approvals_required'] - step['approved_count']))
    shortage = _first_short_step(options)
    if shortage is None:
        return None
    step, some_eligible, assigned = shortage
    role = step['role']
    is_next = step is pending
    which = "the next approval step" if is_next else "a later approval step"
    problem = "Too few people can complete" if some_eligible else "Nobody can take"
    message = (f"{problem} {which} ({step['label']}) right now. "
               f"An administrator can give another person the {s.ROLE_LABELS[role]} role.")
    suggestion = None
    if _can_suggest(actor, workspace):
        excluded = parties | involved | context['used'] | assigned
        suggestion = _suggest_reviewers(db, actor, held, excluded, role)
    return s.ApprovalWarning(code="NO_ELIGIBLE_APPROVER", step_key=step['key'], role=role,
                             is_next_step=is_next, message=message, suggestion=suggestion).model_dump(exclude_none=True)
