"""Planner-owned views and read-only, revision-bound comparison/impact tools."""
import copy
import math
from collections import defaultdict
from sqlalchemy import func, select
from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import require
from apps.api.serialization import json_value, record
from apps.api.snapshots import fingerprint, snapshot_hash, workspace_content
from packages.contracts import schemas as s
from packages.domain.assignment_override import has_override_reason
from packages.domain.generation import MANIFEST as GENERATION_LIMITS
from packages.domain.rota_summary import normalized_check
from packages.domain.time import aware
from .common import scoped, expected
from .duty_types import visible_changes
from . import table_views

MAX_SHIFTS = GENERATION_LIMITS['max_sessions']

PLANNER_ROLES = {"coordinator", "approver", "programme_lead", "auditor"}
PREVIEW_KINDS = {"shift.action", "shift.copy", "draft.swap", "draft.move", "shift.create", "shift.update", "series.expand", "series.reconcile", "workspace.undo", "workspace.redo"}


def workspace_id(command):
    """Resolve draft edits whose target is the workspace rather than their payload."""
    return command.payload.get('workspace_id') or command.target_id


def source_fingerprint(db, actor, workspace, command):
    """Cheap immutable preview currency; the worker still computes the full receipt."""
    from .read_projections import input_stamp
    token = input_stamp(db, workspace)
    if command.kind == 'series.reconcile':
        value = s.SeriesReconcile.model_validate(command.payload)
        series = scoped(db, m.RecurringSeries, value.series_id, actor)
        token = snapshot_hash([token, series.id, series.revision])
    return token


def clock_projected_inputs(db, workspace):
    """Whether scheduling inputs can change with the clock alone: projected protected events expire without a write,
    including across quota windows, so no revision-keyed stamp can stand for them."""
    from .events import recurring_blockers
    department = db.get(m.Department, workspace.department_id)
    return db.scalar(recurring_blockers(department.organisation_id).with_only_columns(m.Event.id).limit(1)) is not None


def assignment_stamp_available(db, workspace, *, has_blockers=None):
    """Amendments and expiring protected time require a fresh snapshot."""
    return not workspace.base_publication_id and not (
        clock_projected_inputs(db, workspace) if has_blockers is None else has_blockers)


def assignment_stamp(db, workspace, shift_id):
    from apps.api.snapshots import _baseline_hint, _in_write_transaction, remember_verified_baseline
    from .read_projections import input_stamp

    has_blockers = baseline_hint = stamp_token = None
    if hasattr(db, 'info') and not _in_write_transaction(db):
        stamp_meta = (db.info.get('_staffing_stamp_meta') or {}).get(
            (workspace.id, workspace.revision, workspace.content_revision))
        if stamp_meta is not None:
            has_blockers, baseline_hint, stamp_token = stamp_meta
    if has_blockers is None:
        prepared = db.info.get('_prepared_edit') if hasattr(db, 'info') else None
        if prepared is not None and prepared.rota == (workspace.id, workspace.revision):
            remember_verified_baseline(db, workspace, *prepared.sources['draft_inputs'])
            department = db.get(m.Department, workspace.department_id)
            org = db.get(m.Organisation, department.organisation_id) if department is not None else None
            if org is not None and org.availability_revision == prepared.stamp.get('availability_revision'):
                has_blockers = prepared.has_recurring_blockers
    if not assignment_stamp_available(db, workspace, has_blockers=has_blockers):
        return None
    hint = _baseline_hint(db, workspace) if baseline_hint is None else baseline_hint
    token = input_stamp(db, workspace) if stamp_token is None else stamp_token
    return s.ASSIGNMENT_STAMP_PREFIX + snapshot_hash([workspace.id, shift_id, hint, token])


def command_key(command):
    return snapshot_hash([command.kind, command.target_id, command.expected_revision, command.payload])


def view_command(db, actor, command):
    require_role(actor, *PLANNER_ROLES)
    require(command.kind in {"planner_view.create", "planner_view.update", "planner_view.delete"},
            "UNKNOWN_COMMAND", "Unsupported saved-view command")
    row = None
    previous = None
    if command.kind != "planner_view.create":
        row = scoped(db, m.PlannerView, command.target_id, actor)
        table_views.require_edit(row, actor)
        expected(row, command.expected_revision)
        previous = {key: getattr(row, key) for key in ("name", "definition", "scope")}
        previous["definition"] = table_views.drop_removed_person_view_keys(previous["definition"])
    if command.kind == "planner_view.delete":
        s.Decision.model_validate(command.payload)
        if row.scope == "department":
            table_views.lock_department_views(db, actor)
        db.delete(row)
        return {"deleted_view_id": row.id, "previous_view": previous}
    payload = {"scope": row.scope, **command.payload} if row is not None else command.payload
    value = s.PlannerViewInput.model_validate(payload)
    scope = value.scope
    if scope == "department":
        require_role(actor, "admin", "coordinator")
    definition = value.definition
    table_views.validate_planner_references(db, actor, definition)
    definition_json = definition.model_dump(mode="json")
    if scope == "department" or row is not None and row.scope == "department":
        table_views.lock_department_views(db, actor)
    if row is None or scope != row.scope:
        table_views.check_limit(db, actor, m.PlannerView, scope)
    if row is None:
        row = m.PlannerView(department_id=actor.department_id, owner_id=actor.identity_id,
                            name=value.name, scope=scope, definition=definition_json)
        db.add(row)
    else:
        if row.scope == "department" and scope == "personal":
            row.owner_id = actor.identity_id
        row.name, row.definition, row.scope = value.name, definition_json, scope
        row.revision += 1
    db.flush()
    return {"view": table_views.view_record(row, actor), "previous_view": previous}


def list_views(db, actor):
    visible = m.PlannerView.scope == "department"
    if actor.permits(*PLANNER_ROLES):
        visible |= (m.PlannerView.scope == "personal") & (m.PlannerView.owner_id == actor.identity_id)
    maximum = table_views.LIMIT + table_views.DEPARTMENT_LIMIT
    rows = list(db.scalars(select(m.PlannerView).where(visible,
        m.PlannerView.department_id == actor.department_id).order_by(m.PlannerView.name, m.PlannerView.id).limit(maximum + 1)))
    return {"views": [table_views.view_record(row, actor) for row in rows[:maximum]], "partial": len(rows) > maximum}


_REQUIRED_SHIFT_FIELDS = ("assignment_type_id", "type_revision", "type_snapshot", "location_id",
                          "cancelled", "locked", "attributes", "series_id")
_PARTICIPANT_FIELDS = frozenset(s.ParticipantInput.model_fields)


def _same_stored_value(left, right, depth=0):
    """Only identical plain JSON. Participant ordering hashes distinguish True, 1, 1.0 and signed zero."""
    kind = type(left)
    if kind is not type(right):
        return False
    if kind is str or kind is bool or left is None:
        return left == right
    # Leave unusually large integers and deep or cyclic containers to the normal copier and JSON encoder.
    if kind is int:
        return left == right and left.bit_length() <= 64
    if kind is float:
        return math.isfinite(left) and left.hex() == right.hex()
    if depth >= 32:
        return False
    if kind is dict:
        return len(left) == len(right) and all(
            type(k) is str and type(other) is str and k == other and _same_stored_value(a, b, depth + 1)
            for (k, a), (other, b) in zip(left.items(), right.items(), strict=True))
    if kind is list:
        return len(left) == len(right) and all(_same_stored_value(a, b, depth + 1)
                                               for a, b in zip(left, right, strict=True))
    return False


def _stored_interval(row):
    if type(row) is not dict or type(row.get("start")) is not str or type(row.get("end")) is not str:
        return False
    try:
        aware(row["start"])
        aware(row["end"])
    except (ValueError, OverflowError):
        return False
    return True


def identical_stored_shift(left, right):
    """Prove both normalisations succeed and match. Fall back on any non-storage shape."""
    if not _same_stored_value(left, right) or not _stored_interval(left):
        return False
    if not all(key in left for key in _REQUIRED_SHIFT_FIELDS):
        return False
    services, people = left.get("service_ids"), left.get("participants")
    if type(services) is not list or not all(type(key) is str for key in services) or type(people) is not list:
        return False
    # Missing inputs need the normaliser's schema defaults. Stored assignments have all the fields.
    for person in people:
        if not _stored_interval(person) or not _PARTICIPANT_FIELDS <= person.keys() or type(person["person_id"]) is not str:
            return False
        segments = person["segments"]
        if type(segments) is not list or not all(_stored_interval(part) for part in segments):
            return False
    return True


def normalise_shift(shift, *, reason_changes=()):
    result = {key: copy.deepcopy(shift[key]) for key in _REQUIRED_SHIFT_FIELDS}
    result.update({"series_revision": shift.get("series_revision"), "occurrence_on": shift.get("occurrence_on"),
                   "series_snapshot": copy.deepcopy(shift.get('series_snapshot')),
                   "series_modified": shift.get("series_modified", False),
                   "cancellation_reason": shift.get("cancellation_reason")})
    result["service_ids"] = sorted(shift["service_ids"])
    result.update({key: aware(shift[key]).isoformat() for key in ("start", "end")})
    result["participants"] = sorted([{
        **{key: copy.deepcopy(person[key]) if key in person else field.get_default(call_default_factory=True)
           for key, field in s.ParticipantInput.model_fields.items()},
        **({"has_override_reason": has_override_reason(person)} if person["person_id"] in reason_changes else {}),
        "start": aware(person["start"]).isoformat(), "end": aware(person["end"]).isoformat(), "segments": [
            {key: aware(part[key]).isoformat() for key in ("start", "end")}
            for part in person.get("segments", [])]} for person in shift["participants"]], key=snapshot_hash)
    return result


def difference(before, after, preview=False):
    """Exact content multiset + unambiguous anchors; never invent moved-duty lineage."""
    # A session whose stored row is identical on both sides is unchanged; only the others need normalising.
    later = {shift["id"]: shift for shift in after}
    same = {shift["id"] for shift in before if later.get(shift["id"]) == shift}
    # Preview a grant or its Undo on a retained booking without disclosing any reason text or unrelated exceptions.
    reason_changes = {}
    if preview:
        for shift in before:
            sid = shift["id"]
            if sid in same or sid not in later:
                continue
            old = {p["person_id"]: has_override_reason(p) for p in shift["participants"]}
            reason_changes[sid] = {p["person_id"] for p in later[sid]["participants"]
                                   if p["person_id"] in old and old[p["person_id"]] != has_override_reason(p)}

    def entry_for(shift):
        return {"id": shift["id"], "value": normalise_shift(shift, reason_changes=reason_changes.get(shift["id"], ()))}

    left = [entry_for(shift) for shift in before if shift["id"] not in same]
    right = [entry_for(shift) for shift in after if shift["id"] not in same]
    unchanged = len(same)
    # Preserve actual lineage first when comparing a mutation of this workspace.
    right_by_id = {other["id"]: other for other in right}
    matched_right = set()
    remaining_left = []
    for entry in left:
        match = right_by_id.get(entry["id"])
        if match is not None and match["value"] == entry["value"]:
            matched_right.add(id(match))
            unchanged += 1
        else:
            remaining_left.append(entry)
    left = remaining_left
    right = [other for other in right if id(other) not in matched_right]
    # Equal cloned shifts count once per occurrence even when all IDs differ.
    # Bucket by identity fields and compare with == so equivalent numbers (1 vs 1.0) still match.
    def _bucket_key(value):
        return (value["assignment_type_id"], value["location_id"], value["start"], value["end"])

    right_by_bucket = defaultdict(list)
    for other in right:
        right_by_bucket[_bucket_key(other["value"])].append(other)
    matched_right = set()
    remaining_left = []
    for entry in left:
        bucket = right_by_bucket.get(_bucket_key(entry["value"]))
        match = None
        if bucket:
            for index, other in enumerate(bucket):
                if other["value"] == entry["value"]:
                    match = other
                    del bucket[index]
                    break
        if match is not None:
            matched_right.add(id(match))
            unchanged += 1
        else:
            remaining_left.append(entry)
    left = remaining_left
    right = [other for other in right if id(other) not in matched_right]
    changes = []

    paired_left, paired_right = set(), set()

    def pair(entry, other, basis):
        changes.append({"kind": "changed", "before_id": entry["id"], "after_id": other["id"],
            "before": entry["value"], "after": other["value"], "basis": basis,
            "fields": [key for key in entry["value"] if entry["value"][key] != other["value"][key]]})
        paired_left.add(id(entry))
        paired_right.add(id(other))

    right_by_id = {other["id"]: other for other in right}
    for entry in left:
        match = right_by_id.get(entry["id"])
        if match is not None:
            pair(entry, match, "stable_session_id")
    if paired_left:
        left = [entry for entry in left if id(entry) not in paired_left]
        right = [other for other in right if id(other) not in paired_right]
        paired_left, paired_right = set(), set()
    anchor_fields = ("assignment_type_id", "location_id", "start", "end", "series_id")
    anchors = []
    for collection in (left, right):
        groups = defaultdict(list)
        for entry in collection:
            groups[snapshot_hash({key: entry["value"][key] for key in anchor_fields})].append(entry)
        anchors.append(groups)
    ambiguous = False
    for anchor, entries in anchors[0].items():
        others = anchors[1].get(anchor, [])
        if len(entries) == len(others) == 1:
            pair(entries[0], others[0], "unique_type_location_time_anchor")
        elif entries and others:
            ambiguous = True
    if paired_left:
        left = [entry for entry in left if id(entry) not in paired_left]
        right = [other for other in right if id(other) not in paired_right]
    for kind, collection in (("removed", left), ("added", right)):
        for entry in collection:
            before_side = kind == "removed"
            changes.append({"kind": kind, "before_id": entry["id"] if before_side else None,
                "after_id": None if before_side else entry["id"], "before": entry["value"] if before_side else None,
                "after": None if before_side else entry["value"], "basis": "unmatched_content", "fields": []})
    return {"changes": changes, "counts": {kind: sum(change["kind"] == kind for change in changes)
            for kind in ("added", "removed", "changed")}, "unchanged": unchanged,
            "ambiguous_pairing": ambiguous, "basis": "Exact content; matching is not a merge or permission to publish"}


def score_summary(db, workspace, *, current=None):
    from .rota_summary import saved_check_fresh
    score = (normalized_check(workspace.validation) or {}).get("score")
    if not score or score['score'] is None:
        return None
    return {"score": score["score"], "uncapped_score": score.get("uncapped_score"), "blocking_count": score.get("blocking_count"),
            "publishable": score["publishable"],
            "components": {c: v["value"] for c, v in score["components"].items()},
            # A published rota is frozen: its score is the one it was published with, whatever changed since.
            "fresh": workspace.status in ("published", "superseded") or saved_check_fresh(
                db, workspace, current or fingerprint(db, workspace))}


def score_detail(db, before, after):
    """Per score component, Balance goal and person: before, after and the change (None when either rota is unscored)."""
    from packages.domain.score import COMPONENTS
    a, b = normalized_check(before.validation) or {}, normalized_check(after.validation) or {}
    sa, sb = a.get("score"), b.get("score")
    if not sa or not sb or sa['score'] is None or sb['score'] is None:
        return None
    delta = lambda x, y: None if x is None or y is None else round(y - x, 4)
    components = [{"component": c, "before": sa["components"][c]["value"], "after": sb["components"][c]["value"],
                   "delta": delta(sa["components"][c]["value"], sb["components"][c]["value"])} for c in COMPONENTS]
    ga, gb = ({g.get("goal_id", g["policy_id"]): g for g in v.get("goals") or []} for v in (a, b))
    goals = [{"policy_id": (gb.get(pid) or ga[pid])["policy_id"], "goal_id": pid,
              "name": (gb.get(pid) or ga[pid])["name"], "unit": (gb.get(pid) or ga[pid])["unit"],
              "before": ga.get(pid, {}).get("score"), "after": gb.get(pid, {}).get("score"),
              "delta": delta(ga.get(pid, {}).get("score"), gb.get(pid, {}).get("score"))} for pid in sorted({*ga, *gb}, key=lambda i: ((gb.get(i) or ga[i])["name"], i))]
    pa, pb = sa.get("people") or {}, sb.get("people") or {}
    changed = []
    for pid in {*pa, *pb}:
        x, y = pa.get(pid, {}).get("score"), pb.get(pid, {}).get("score")
        d = delta(x, y)
        if d is None or abs(d) >= 0.1:
            changed.append({"person_id": pid, "before": x, "after": y, "delta": d})
    label = dict(db.execute(select(m.Person.id, m.Person.display_name).where(m.Person.id.in_([r["person_id"] for r in changed]))).all()) if changed else {}
    for r in changed:
        r["name"] = label.get(r["person_id"], "Someone")
    changed.sort(key=lambda r: (-(abs(r["delta"]) if r["delta"] is not None else 100.0), r["name"], r["person_id"]))
    return {"components": components, "goals": goals, "people": changed[:100]}


def compare(db, actor, workspace_id, other_id, limit=100, offset=0):
    require_role(actor, *PLANNER_ROLES)
    before = scoped(db, m.Workspace, workspace_id, actor)
    after = scoped(db, m.Workspace, other_id, actor)
    left, right = workspace_content(db, before), workspace_content(db, after)
    # Any rota that can be made can be compared.
    require(max(len(left["shifts"]), len(right["shifts"])) <= MAX_SHIFTS,
            "COMPARISON_LIMIT", f"Rotas of up to {MAX_SHIFTS} sessions can be compared", 409)
    result = difference(left["shifts"], right["shifts"])
    total = len(result["changes"])
    before_token, after_token = fingerprint(db, before), fingerprint(db, after)
    result.update({"before": record(before, exclude=("validation",)), "after": record(after, exclude=("validation",)),
        "before_fingerprint": before_token,
        "after_fingerprint": after_token,
        "scope_matches": before.starts_on == after.starts_on and before.ends_on == after.ends_on,
        # Each rota's score from its last check (None when never checked); the dialog shows the deltas.
        "scores": {"before": score_summary(db, before, current=before_token),
                   "after": score_summary(db, after, current=after_token), "detail": score_detail(db, before, after)},
        "changes": visible_changes(actor, result["changes"][offset:offset+limit]),
        "total": total, "limit": limit, "offset": offset,
        "has_more": offset + limit < total})
    return result


def preview_fingerprint(db, actor, workspace, command):
    from apps.api.snapshots import precondition_snapshot
    current = precondition_snapshot(db, workspace, for_series_expansion=command.kind == 'series.expand')['fingerprint']
    if command.kind == 'series.reconcile':
        # Materialised duties keep their issued template; reconciliation also consumes the live template.
        value = s.SeriesReconcile.model_validate(command.payload)
        series = scoped(db, m.RecurringSeries, value.series_id, actor)
        return snapshot_hash([current, series.id, series.revision])
    return current


def assert_precondition(db, actor, command):
    from .opening_dates import is_opening
    if is_opening(command):
        return  # opening_dates.reconcile binds the full rechecked plan, including actor and live inputs.
    if command.preview_job_id is not None:
        job = scoped(db, m.Job, command.preview_job_id, actor)
        require(job.kind == 'planner_preview' and job.status == 'succeeded', 'STALE_PREVIEW',
                'The impact preview is not ready; calculate it again.', 409)
        require(job.requested_by == actor.identity_id, 'STALE_PREVIEW',
                'Only the coordinator who calculated this preview can apply it.', 409)
        workspace = scoped(db, m.Workspace, workspace_id(command), actor)
        expected_revision = job.input_snapshot.get('planner_expected_revision')
        expected_source = job.input_snapshot.get('planner_source_fingerprint')
        require((job.result or {}).get('source_fingerprint') == expected_source,
                'STALE_PREVIEW', 'The impact preview receipt is incomplete. Calculate it again.', 409)
        require(command.expected_revision == expected_revision and command.expected_fingerprint == expected_source,
                'STALE_PREVIEW', 'The impact preview no longer matches this edit. Calculate it again.', 409)
        require(command_key(command) == job.input_snapshot.get('planner_command_key'), 'STALE_PREVIEW',
                'The proposed edit changed after preview. Calculate it again.', 409)
        require(source_fingerprint(db, actor, workspace, command) == expected_source, 'STALE_PREVIEW',
                'The rota or scheduling inputs changed after preview. Calculate it again.', 409)
        return
    if command.expected_fingerprint is None:
        return
    if command.expected_fingerprint.startswith(s.ASSIGNMENT_STAMP_PREFIX):
        require(command.kind == 'shift.update', 'UNSUPPORTED_PRECONDITION', 'Use an assignment stamp to edit a session')
        workspace = scoped(db, m.Workspace, workspace_id(command), actor)
        if (parents := db.info.get('_request_parents')) is not None:
            parents[m.Workspace, workspace.id] = workspace
        require(assignment_stamp(db, workspace, command.payload.get('shift_id')) == command.expected_fingerprint,
                'STALE_PREVIEW', 'The rota or scheduling inputs changed. Check who can work the session again.', 409)
        return
    if command.kind in PREVIEW_KINDS:
        workspace = scoped(db, m.Workspace, workspace_id(command), actor)
        # The durable queue uses the cheap source/input stamp.  That stamp is
        # only valid when the receipt is carried through apply; accepting it
        # as a stand-alone fingerprint would bypass the preview job binding.
        require(command.expected_fingerprint != source_fingerprint(db, actor, workspace, command),
                'STALE_PREVIEW', 'Apply this edit with its completed preview receipt.', 409)
    if command.kind in {'staff_import.apply', 'department.create'}:
        return  # These handlers check their reviewed inputs after role guards, before any write.
    from . import catalogue_preview
    if command.kind in catalogue_preview.KINDS:
        catalogue_preview.assert_precondition(db, actor, command)
        return
    require(command.kind in PREVIEW_KINDS, "UNSUPPORTED_PRECONDITION", "This command has no preview fingerprint contract")
    workspace = scoped(db, m.Workspace, workspace_id(command), actor)
    require(preview_fingerprint(db, actor, workspace, command) == command.expected_fingerprint, "STALE_PREVIEW",
            "Inputs changed since the impact preview. Refresh the preview before applying this change.", 409)


def trial_evidence(db, actor, workspace):
    """Everything a preview trial decides on, as revisions and rows a later transaction can compare cheaply.

    Every scheduling input moves the organisation's input or availability revision (``snapshots.snapshot_input_specs``),
    a rota's own content moves its revision, and a new baseline its hint: ``preparation_stamp`` has them all. Who may
    change the rota also depends on the reader, the rota's access and the department's planning settings. Occurrences
    that lapse with the clock alone are compared apart (``PreviewTrial.events``)."""
    from apps.api.snapshots import preparation_stamp
    from .planning_groups import settings_definition
    from .workspace_access import access_record
    return {'actor': actor, 'access': access_record(db, workspace), 'stamp': preparation_stamp(db, workspace),
            'settings': settings_definition(db, workspace.department_id)}


def trial_stands(db, actor, workspace, trial):
    """Whether repeating the trial now would read exactly what it read."""
    from apps.api.snapshots import currency_match, prepared_event_currency_matches
    current, held = trial_evidence(db, actor, workspace), trial.evidence
    return (currency_match(current['stamp'], held['stamp'])
            and all(current[key] == held[key] for key in ('actor', 'access', 'settings'))
            and all(prepared_event_currency_matches(db, events) for events in trial.events))


PREVIEW_DETAILS = ("left_out", "repeated_times", "override_applied", "override_notice")


def preview_reply(source_fingerprint, before, after, validation, counts, result):
    return json_value({"preview": True, "committed": False, "source_revision": before["workspace"]["revision"],
        "source_fingerprint": source_fingerprint, "validation": validation,
        "impact": difference(before["shifts"], after, True), "counts": counts,
        # What would not be added or copied (planning.series_left_out, copy_left_out): said before the save, not only after it.
        # And which start or end is the first of a time that comes twice (planning.session_repeats).
        **{key: result[key] for key in PREVIEW_DETAILS if result.get(key) is not None},
        "message": "Nothing has been saved. Apply with the same revision and source fingerprint to revalidate atomically."},
        copy_containers=False)


def trial_sessions(before, result):
    """The rota as a trial left it: every draft mutation returns the sessions its single validation pass read."""
    removed = set(result['removed_shift_ids'])
    after = {row['id']: row for row in before['shifts'] if row['id'] not in removed}
    after.update((row['id'], row) for row in result['shifts'])
    return sorted(after.values(), key=lambda row: (aware(row['start']), row['id']))


def conclude_trial(db, actor, workspace, trial, checks):
    """The reply of a trial that still stands: its checks have computed since it rolled back."""
    from .series_conflicts import finding_actions
    # Checks an earlier pass computed were already consumed by the trial; the deferred ones follow them in order.
    for conclude, check in zip(trial.conclusions, checks[-len(trial.conclusions):], strict=True):
        validation = conclude(db, workspace, check)
    result, before = trial.reply, trial.before
    # The trial's own rows are gone, so a conflict names the session it saw, not the stored one.
    validation = finding_actions(db, actor, validation, trial=(workspace.id, trial.sessions))
    return preview_reply(result['source_fingerprint'], before, trial_sessions(before, result), validation, result['counts'],
                         result)


def preview(db, actor, command, plan=None, *, replay=False):
    """Run the SAME bounded mutation and validation in an always-rolled-back savepoint.

    With a preparation ``plan``, each check computes after this transaction ends (see
    ``planning_preparation.prepare_then_replay``). A trial whose last checks were all that was left
    (``SINGLE_TRIAL_KINDS``) is concluded once it provably still stands; any other is replayed, which refuses it as stale
    if the rota or an input moved."""
    from . import planning, planning_preparation
    require_role(actor, "coordinator")
    require(command.kind in PREVIEW_KINDS, "PREVIEW_UNSUPPORTED", "Only supported draft mutations can be previewed")
    if replay and (trial := plan and plan.get('trial')):
        workspace = scoped(db, m.Workspace, workspace_id(command), actor)
        if trial_stands(db, actor, workspace, trial):
            return conclude_trial(db, actor, workspace, trial, list(plan['restored_checks'].values()))
    # A preparation pass only collects checks; its reply and impact would be discarded.
    preparing = plan is not None and not replay
    flags = ('_planner_preview', '_planning_preparation', '_preview_trial', '_snapshot_events')
    previous = {key: db.info[key] for key in flags if key in db.info}
    if once := preparing and command.kind in planning_preparation.SINGLE_TRIAL_KINDS:
        # Kept across passes: a later pass may reuse a snapshot an earlier one read.
        db.info['_snapshot_events'] = plan.setdefault('snapshot_events', [])
    assert_precondition(db, actor, command)
    workspace = scoped(db, m.Workspace, workspace_id(command), actor)
    before = None if preparing else workspace_content(db, workspace)
    # A session edit binds to its cheap assignment stamp where one is issued; the save then checks it in the writer.
    source_fingerprint = (command.kind == 'shift.update' and assignment_stamp(db, workspace, command.payload.get('shift_id'))
                          or preview_fingerprint(db, actor, workspace, command))
    methods = {"shift.action": planning.shift_action, "shift.copy": planning.copy_shifts,
        "draft.swap": planning.swap, "draft.move": planning.move,
        "series.expand": planning.expand_series, "series.reconcile": planning.reconcile_series,
        "shift.create": lambda db, actor, cmd: planning.save_shift(db, actor, cmd),
        "shift.update": lambda db, actor, cmd: planning.save_shift(db, actor, cmd, update=True),
        "workspace.undo": planning.undo, "workspace.redo": planning.redo}
    savepoint, trial = db.begin_nested(), None
    try:
        db.info['_planner_preview'] = True
        if plan is not None:
            planning_preparation.bind(db, plan, replay=replay)
        if once:
            trial = db.info['_preview_trial'] = planning_preparation.PreviewTrial(
                trial_evidence(db, actor, workspace), plan['snapshot_events'])
        result = methods[command.kind](db, actor, command)
        counts = {k: v for k, v in result.items() if k.endswith("_count")}
        if trial is not None and trial.before is not None and trial.conclusions:
            trial.reply = {'source_fingerprint': source_fingerprint, 'counts': counts,
                           **{key: result.get(key) for key in (*PREVIEW_DETAILS, 'shifts', 'removed_shift_ids')}}
            plan['trial'] = trial
            *pending, last = db.info['_planning_preparation']['pending_checks']
            raise planning_preparation.ComputePreparation(*last, final=True, pending=pending)
        if preparing:
            return None
        if plan is not None:
            require(db.info['_planning_preparation']['next_check'] == len(plan['checks']), 'STALE_INPUTS',
                    'The rota or its scheduling inputs changed during the preview; preview again', 409,
                    {'recoverable': True})
        # The trial's after-state is saved before rollback; comparing it needs no lock.
        after, validation = trial_sessions(before, result), result["validation"]
    finally:
        try:
            savepoint.rollback()
        finally:
            for key in flags:
                db.info.pop(key, None)
            db.info.update(previous)
    return preview_reply(source_fingerprint, before, after, validation, counts, result)
