"""Per-item draft configuration (issue 195): item identity, read facts, and the use-default and keep commands.

A draft reads its captured baseline, then this draft's store entries (one JSON list on the workspace), then the live
safety overlay. Department values are only defaults: Use default copies the department's current value into one
store entry, Keep acknowledges a department change and leaves the value, and Use all defaults captures again.
"""
from copy import deepcopy
import re
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import defer

from apps.api import models as m
from apps.api.errors import require
from apps.api.snapshots import SNAPSHOT_INPUT_BASELINE, snapshot_hash
from packages.contracts import schemas as s
from packages.domain.validation import TYPE_LABEL_FIELDS


ABSENT = object()
ITEM_GROUPS = ("duties", "calendars", "rules", "score", "auto", "display")
VALUE_ACTIONS = frozenset({"use_default", "set"})  # "set" entries are the draft's own edits (issue 196)
_RULE_PARTS = ("policy_seed_lines", "source_bindings")  # held inside the `policies.<id>` item
FAMILY_GROUPS = {key: spec.groups for key, spec in SNAPSHOT_INPUT_BASELINE.items()
                 if spec.classification != "live" and spec.groups and key not in _RULE_PARTS}
DEPARTMENT_FIELD_GROUPS = {field: groups for field, groups in SNAPSHOT_INPUT_BASELINE["departments"].fields.items()
                           if groups}
_LIVE_MEMBER_KINDS = SNAPSHOT_INPUT_BASELINE["tag_members"].live_member_kinds
_LISTED = frozenset({"policies", "exceptions", "recurring_series", "catalogue_conversions"})
_KEY = re.compile(r"^[A-Za-z0-9_-]+$")
# Item order: plain rows first, then department settings, then tag memberships over their tags.
_FAMILY_ORDER = {**dict.fromkeys(FAMILY_GROUPS, 0), "departments": 1, "tags": 1, "tag_members": 2}
_INVALID = "Choose a captured configuration item"
# What a refused safety change says to do next. Only Use all defaults takes in a removal; where the department asks for
# approval nothing does, and a new draft starts from the department's rules of its day.
_SAFETY_MESSAGE = ("A safety rule was removed from the department after this draft was made. To take that in, open This rota’s "
                   "configuration and choose Use all defaults. This also takes in every other department change and clears the "
                   "values kept for this rota.")
_SAFETY_APPROVAL_MESSAGE = ("A safety rule was removed or made less strict after this draft was made, and your department does not "
                            "take that into an existing draft. This draft keeps the stricter rule. To plan without it, copy this rota "
                            "into a new draft; its people are copied too.")


def _field_label(field):
    return field.replace("_", " ").capitalize()


def parse_item(item):
    """Split `family.key`; refuse live families, uncaptured department fields and malformed keys."""
    family, _, key = item.partition(".")
    if family == "departments":
        require(key in DEPARTMENT_FIELD_GROUPS, "INVALID_INPUT_ITEM", "Choose a captured department setting", 422)
        return family, (key,)
    if family == "tag_members":
        parts = tuple(key.split("."))
        require(len(parts) == 3 and all(_KEY.fullmatch(part) for part in parts)
                and parts[1] in s.TAG_KINDS and parts[1] not in _LIVE_MEMBER_KINDS,
                "INVALID_INPUT_ITEM", "Choose a captured tag membership that is not a person", 422)
        return family, parts
    require(family in FAMILY_GROUPS and bool(_KEY.fullmatch(key)), "INVALID_INPUT_ITEM", _INVALID, 422)
    return family, (key,)


def item_groups(item):
    family, parts = parse_item(item)
    return DEPARTMENT_FIELD_GROUPS[parts[0]] if family == "departments" else FAMILY_GROUPS[family]


def _families(group):
    return [family for family, groups in FAMILY_GROUPS.items() if group in groups]


def _owned(row, department_id):
    return isinstance(row, dict) and row.get("department_id") == department_id


def _binding_policy(row):
    return row.get("source_policy_id") or (row.get("data") or {}).get("source_policy_id")


def _definition(row):
    definition = (row or {}).get("definition")
    return definition if isinstance(definition, dict) and isinstance(definition.get("rule"), dict) else None


def _safety_policy(row):
    definition = _definition(row)
    return definition is not None and bool(s.safety_rule(definition))


def family_values(payload, department_id, workspace_id, family):
    """Every item of one family in one payload, keyed by its item key. Rows are shared and read-only."""
    if family == "departments":
        department = (payload.get("departments") or {}).get(department_id) or {}
        return {f"departments.{field}": department[field] for field in DEPARTMENT_FIELD_GROUPS if field in department}
    if family == "policies":
        rows = {row["id"]: row for row in payload.get("policies") or () if _owned(row, department_id)
                and not (isinstance(row.get("definition"), dict) and row["definition"].get("workspace_id"))}
        lines, bindings = {}, {}
        for row in payload.get("policy_seed_lines") or ():
            if row.get("policy_id") in rows:
                lines.setdefault(row["policy_id"], []).append(row)
        for row in payload.get("source_bindings") or ():
            if _binding_policy(row) in rows:
                bindings.setdefault(_binding_policy(row), []).append(row)
        # Source bindings carry no id; the snapshot already lists them in stored binding order.
        return {f"policies.{ident}": {"policy": row,
                                      "seed_lines": sorted(lines.get(ident, ()), key=lambda line: line["id"]),
                                      "source_bindings": bindings.get(ident, [])}
                for ident, row in rows.items()}
    if family == "tag_members":
        return {f"tag_members.{ident}.{kind}.{member}": True
                for ident, tag in (payload.get("tags") or {}).items() if _owned(tag, department_id)
                for kind, members in (tag.get("members") or {}).items() if kind not in _LIVE_MEMBER_KINDS
                for member in members or ()}
    rows = payload.get(family) or ({} if family not in _LISTED else [])
    rows = rows.values() if isinstance(rows, dict) else rows
    if family == "exceptions":
        safety = {row["id"] for row in payload.get("policies") or () if _safety_policy(row)}
        rows = [row for row in rows if row.get("policy_id") in safety]
    result = {f"{family}.{row['id']}": row for row in rows if _owned(row, department_id)}
    if family == "tags":
        # Memberships are their own items; person memberships stay live through the overlay.
        result = {key: _strip(row, {"members"}) for key, row in result.items()}
    return result


def _strip(row, ignored):
    return {field: value for field, value in row.items() if field not in ignored}


# An absent item (deleted, removed, or not yet created) hashes to its own value, never None: an adopted deletion
# stays distinct from "no reference", so no reader can fall back to the captured hash for it.
ABSENT_HASH = snapshot_hash({"absent": True})


def item_hash(family, value):
    """Hash one item without its revision and live validity fields, so a live validity edit is not drift."""
    if value is ABSENT:
        return ABSENT_HASH
    from apps.api.workspace_baselines import LIVE_VALIDITY_FIELDS, LIVE_VALIDITY_SOURCES

    if family == "policies":
        value = {"policy": _strip(value["policy"], {"revision"}),
                 "seed_lines": [_strip(row, {"revision"}) for row in value["seed_lines"]],
                 "source_bindings": [_strip(row, {"revision"}) for row in value["source_bindings"]]}
    elif family == "tags":
        value = _strip(value, {"revision", "members"})
    elif family in LIVE_VALIDITY_SOURCES:
        value = _strip(value, {*LIVE_VALIDITY_FIELDS, "revision", *(TYPE_LABEL_FIELDS if family == "types" else ())})
    elif isinstance(value, dict) and family != "departments":
        value = _strip(value, {"revision"})
    return snapshot_hash({"value": value})


def _entry_order(entry):
    family, _, _ = entry["item"].partition(".")
    return _FAMILY_ORDER.get(family, 0), entry["item"]


def captured_entries(entries, included):
    """Only entries for items in a captured group: a draft that omits a group follows the department there."""
    included = set(included or ())
    return [entry for entry in entries or () if included.intersection(item_groups(entry["item"]))]


def value_entries(workspace):
    return [entry for entry in workspace.input_entries or () if entry.get("action") in VALUE_ACTIONS]


def apply_input_entries(payload, entries, department_id):
    """Application step 3: write each value entry, once and in item order, over the caller's top-level containers.

    Rows below the top level stay shared with the verified baseline, so every write replaces a row, never edits it.
    """
    values = sorted((entry for entry in entries or () if entry.get("action") in VALUE_ACTIONS), key=_entry_order)
    owned = set()

    def branch(key, listed):
        if key not in owned:
            current = payload.get(key)
            payload[key] = list(current or ()) if listed else dict(current or {})
            owned.add(key)
        return payload[key]

    def put(rows, ident, value, *, match=lambda row, ident: row.get("id") == ident):
        index = next((position for position, row in enumerate(rows) if match(row, ident)), None)
        if value is ABSENT:
            if index is not None:
                del rows[index]
        elif index is None:
            rows.append(value)
        else:
            rows[index] = value

    for entry in values:
        family, parts = parse_item(entry["item"])
        value = ABSENT if entry.get("absent") else deepcopy(entry.get("value"))
        if family == "departments":
            departments = branch("departments", False)
            row = dict(departments.get(department_id) or {})
            if value is ABSENT:
                row.pop(parts[0], None)
            else:
                row[parts[0]] = value
            departments[department_id] = row
        elif family == "policies":
            ident = parts[0]
            put(branch("policies", True), ident, ABSENT if value is ABSENT else value["policy"])
            for key, rows, owner in (("policy_seed_lines", "seed_lines", lambda row: row.get("policy_id")),
                                     ("source_bindings", "source_bindings", _binding_policy)):
                kept = [row for row in branch(key, True) if owner(row) != ident]
                payload[key] = kept + ([] if value is ABSENT else value[rows])
        elif family == "tag_members":
            ident, kind, member = parts
            tags = branch("tags", False)
            if ident not in tags:
                continue
            members = dict(tags[ident].get("members") or {})
            current = [other for other in members.get(kind) or () if other != member]
            members[kind] = current if value is ABSENT else [*current, member]
            tags[ident] = {**tags[ident], "members": members}
        elif family == "tags":
            tags = branch("tags", False)
            if value is ABSENT:
                tags.pop(parts[0], None)
                continue
            before = (tags.get(parts[0]) or {}).get("members") or {}
            tags[parts[0]] = {**value, "members": dict(before)}
        elif family in _LISTED:
            put(branch(family, True), parts[0], value)
        else:
            rows = branch(family, False)
            if value is ABSENT:
                rows.pop(parts[0], None)
            else:
                rows[parts[0]] = value
    return payload


def effective_inputs(workspace, baseline):
    """The draft's own inputs for provenance: its baseline with its store entries. Two runs on one baseline separated
    by an item reset get different hashes; with no entries the hash is the baseline's."""
    if not workspace.input_entries:
        return {"hash": baseline.payload_hash, "entries_hash": None}
    entries_hash = snapshot_hash(workspace.input_entries)
    return {"hash": snapshot_hash({"baseline": baseline.payload_hash, "entries": entries_hash}),
            "entries_hash": entries_hash}


def entry_department_settings(frozen, workspace, fields=None):
    """Captured department settings with this draft's department-setting entries (steps 3 and 6)."""
    for entry in value_entries(workspace):
        family, _, field = entry["item"].partition(".")
        if family != "departments" or (fields is not None and field not in fields):
            continue
        if entry.get("absent"):
            frozen.pop(field, None)
        else:
            frozen[field] = deepcopy(entry["value"])
    return frozen


def draft_department_settings(payload, workspace, included):
    from apps.api.workspace_baselines import DEPARTMENT_SETTING_FIELDS, frozen_department_settings

    fields = {field for source in included for field in DEPARTMENT_SETTING_FIELDS.get(source, ())}
    return entry_department_settings(frozen_department_settings(payload, workspace.department_id, included),
                                     workspace, fields)


def draft_settings(db, department_id):
    """Q8: the department's active draft settings version on the organisation's local command day, else the
    contract defaults."""
    from .planning_preparation import command_time

    S, D, O = m.DepartmentDraftSettings, m.Department, m.Organisation
    zone = db.scalar(select(O.timezone).join(D, D.organisation_id == O.id).where(D.id == department_id))
    day = command_time(db).astimezone(ZoneInfo(zone)).date()
    rows = db.scalars(select(S).where(S.department_id == department_id, S.status == "active")
                      .order_by(S.revision.desc()))
    for row in rows:
        if (row.starts_on is None or row.starts_on <= day) and (row.ends_on is None or day < row.ends_on):
            return {name: getattr(row, name) for name in s.DRAFT_CONFIG_DEFAULTS}
    return dict(s.DRAFT_CONFIG_DEFAULTS)


def selection_hash(rows):
    return snapshot_hash(sorted(row["row_hash"] for row in rows))


def _status(row):
    if row["own_edit"] and row["default_changed"]:
        return "same" if not row["differs_from_default"] else "conflict"
    if row["own_edit"]:
        return "draft"
    if row["default_changed"]:
        return "department"
    if row["kept"]:
        return "kept"
    return "changed" if row["differs_from_default"] else "unchanged"


def _active(value):
    policy = value["policy"]
    return policy.get("status") == "active" and policy.get("active", True)


def _weakens(before, after):
    """The one safety comparison: does `after` hold every obligation of `before` at least as strictly?"""
    from packages.domain.rule_lines import weakens_safety_rules

    try:
        return weakens_safety_rules([before["policy"]], [after["policy"]])
    except (KeyError, TypeError, ValueError):
        return True  # An unreadable shape never counts as safe.


def _department_binds(family, draft, department):
    """A safety item whose live value is stricter than the draft value binds through the live overlay. A safety rule
    the department activated after capture binds too: the overlay adds it although the draft holds no value."""
    if department is ABSENT:
        return False
    if draft is ABSENT:
        return family == "policies" and _active(department) and _safety_policy(department["policy"])
    if family == "policies":
        return _weakens(department, draft)
    if family == "resource_pools":
        return (department.get("capacity") or 0) < (draft.get("capacity") or 0)
    if family == "types":
        fields = ("requirements", "supervision")
        return any((draft.get("definition") or {}).get(field) != (department.get("definition") or {}).get(field)
                   for field in fields)
    return False


def _loosens(family, draft, department):
    """Adopting the department value would weaken the draft's safety value. Unknown shapes count as weaker."""
    if draft is ABSENT:
        return False
    if department is ABSENT:
        return True
    if family == "policies":
        return _weakens(draft, department)
    if family == "resource_pools":
        return (department.get("capacity") or 0) > (draft.get("capacity") or 0)
    return True


def _retired_safety(family, draft, department):
    """The change removes or retires a safety item the draft holds."""
    if draft is ABSENT:
        return False
    if department is ABSENT:
        return True
    return family == "policies" and _active(draft) and not _active(department)


def _lineage(policy):
    """The rule ids one rule version names as its predecessors (`replaces_id`, grouped `merged_ids`)."""
    definition = _definition(policy) or {}
    merged = definition.get("merged_ids") if isinstance(definition.get("merged_ids"), list) else []
    return {definition.get("replaces_id"), *merged} - {None}


def _heirs(ident, policies, seen):
    """The active rules that carry rule `ident` forward: versions naming it as a predecessor, followed only through
    retired safety versions. A proposed, declined, switched-off or non-safety version bridges nothing. Active heirs
    are returned whatever their kind, so a non-safety heir fails the caller's safety check closed."""
    if ident in seen:
        return []
    seen.add(ident)
    found = []
    for policy in policies:
        if ident in _lineage(policy):
            if _active({"policy": policy}):
                found.append(policy)
            # A declined proposal is stored retired too, but was never approved: it bridges nothing.
            elif policy.get("status") == "retired" and policy.get("approved_by") and _safety_policy(policy):
                found += _heirs(policy["id"], policies, seen)
    return found


def _fact_heirs(ident, facts, seen, *, department_id=None):
    """Active scheduling facts carrying `ident` forward through approved retired facts."""
    if ident in seen:
        return []
    seen.add(ident)
    found = []
    for fact in facts:
        if department_id is not None and fact.get("department_id") != department_id:
            continue
        if fact.get("id") == ident and fact.get("status") == "active" and fact.get("on", True):
            found.append(fact)
        elif fact.get("replaces_id") == ident:
            if fact.get("status") == "active" and fact.get("on", True):
                found.append(fact)
            elif fact.get("status") == "retired" and fact.get("approved_by"):
                found += _fact_heirs(fact["id"], facts, seen, department_id=department_id)
    return found


def _policy_holders(ident, policies, retired_id):
    holders = [policy for policy in policies if policy["id"] == ident and _active({"policy": policy})]
    if holders:
        return holders
    retired_target = next((policy for policy in policies if policy["id"] == ident), None)
    if (retired_target and retired_target.get("status") == "retired"
            and retired_target.get("approved_by") and _safety_policy(retired_target)):
        return _heirs(ident, policies, {retired_id})
    return []


def _binding_successors(retired, values, policies, facts):
    """Active safety destinations of a v2 catalogue conversion that retired `retired`, or []."""
    from packages.domain.rule_lines import fact_policy

    entry = values.get(f"policies.{retired['id']}") or values.get(retired["id"])
    bindings = [row for row in (entry.get("source_bindings") or ()) if isinstance(row, dict)
                and _binding_policy(row) == retired["id"] and isinstance(row.get("destinations"), list)
                and row["destinations"]] if isinstance(entry, dict) else []
    if not bindings:
        return []
    latest_rev = max(row.get("source_revision", 0) for row in bindings)
    latest = [row for row in bindings if row.get("source_revision", 0) == latest_rev]
    carried = []
    seen_ids = set()
    for binding in latest:
        for dest in binding["destinations"]:
            if not isinstance(dest, dict) or not isinstance(dest.get("id"), str):
                return []
            kind = dest.get("kind")
            if kind == "policy":
                holders = _policy_holders(dest["id"], policies, retired["id"])
            elif kind == "fact":
                holders = [fact_policy(fact) for fact in _fact_heirs(
                    dest["id"], facts, set(), department_id=retired.get("department_id"))]
            else:
                return []
            if not holders or not all(_safety_policy(policy) for policy in holders):
                return []
            for holder in holders:
                if holder["id"] not in seen_ids:
                    seen_ids.add(holder["id"])
                    carried.append(holder)
    return carried


def _undone_conversion_sources(retired, values, policies, previous):
    """Active safety sources restored when a v2 conversion target `retired` is undone, or []."""
    if not previous:
        return []
    source_ids = set()
    for value in previous.values():
        if not isinstance(value, dict) or not _safety_policy(value.get("policy")):
            continue
        for binding in value.get("source_bindings") or ():
            if not isinstance(binding, dict) or not isinstance(binding.get("destinations"), list):
                continue
            if any(isinstance(dest, dict) and dest.get("kind") == "policy" and dest.get("id") == retired["id"]
                   for dest in binding["destinations"]):
                source_ids.add(value["policy"]["id"])
    if not source_ids:
        return []
    carried = []
    for ident in sorted(source_ids):
        holders = _policy_holders(ident, policies, retired["id"])
        if not holders or not all(_safety_policy(policy) for policy in holders):
            return []
        carried += holders
    return carried


def _successors(retired, values, *, facts=(), previous=None):
    """Active safety rules on the adopted side that carry every obligation of a retired safety rule, or [] when any
    is dropped. A version that replaces it carries it (rule.propose, grouping, v2 conversion). Otherwise its
    retirement restores the rules it names (undoing a grouping, conversion, or replacement), and then every one of
    them must be active, or carried by its own active replacement: one restored constituent never stands in for
    another that was retired."""
    policies = [value["policy"] for value in values.values()]
    forward = _heirs(retired["id"], policies, set())
    if forward:
        return forward if all(_safety_policy(policy) for policy in forward) else []
    converted = _binding_successors(retired, values, policies, facts)
    if converted:
        return converted
    restored = _lineage(retired)
    carried = []
    for ident in sorted(restored):
        holders = [policy for policy in policies if policy["id"] == ident and _active({"policy": policy})]
        holders = holders or _heirs(ident, policies, {retired["id"]})
        if not holders or not all(_safety_policy(policy) for policy in holders):
            return []
        carried += holders
    if carried:
        return carried
    return _undone_conversion_sources(retired, values, policies, previous)


def _replacement_weakens(before, successors):
    """Does a retired safety rule's active replacement hold its obligations less strictly? Unreadable counts as weaker."""
    from packages.domain.rule_lines import weakens_safety_rules

    try:
        return weakens_safety_rules([before], successors)
    except (KeyError, TypeError, ValueError):
        return True


_SAFETY_FAMILIES = tuple(family for family in FAMILY_GROUPS
                         if SNAPSHOT_INPUT_BASELINE[family].classification == "captured_safety")


def _gate_view(payload, included, live):
    """The draft's own inputs: captured groups only; live inputs come from `live` on both sides of a comparison."""
    from apps.api.workspace_baselines import ALWAYS_KEYS, LIVE_DRIFT_KEYS, SOURCE_KEYS

    keys = set().union(*(SOURCE_KEYS[name] for name in included if name in SOURCE_KEYS)) | ALWAYS_KEYS
    view = {key: value for key, value in payload.items() if key in keys and key not in LIVE_DRIFT_KEYS}
    view.update((key, live[key]) for key in LIVE_DRIFT_KEYS if key in live)
    return view


def safety_refusals(settings, before, after, department_id, included, *, live, adopt_retired=False, workspace_id=None):
    """The one safety gate (hard limit 1) for every path that changes a draft's own inputs: item, group and full
    resets, the older Refresh, and Redo. It compares the draft's inputs before and after the change, so a changed
    calendar, date set, place or tag that moves a safety rule's scope counts as well as the rule itself.

    Item and group resets and legacy Refresh keep retired safety values (Q4). Use all defaults can adopt
    their retirement (`adopt_retired`). Under `needs_approval` no path adopts a looser or retired safety value
    or changes the scope a safety rule binds. A scope change can remove an obligation and always needs
    approval. Returns the refused item keys.
    """
    approval = settings["safety_use_default"] == "needs_approval"
    if adopt_retired and not approval:
        return []
    from apps.api.workspace_baselines import _current_safety_scopes

    included = set(included or ())
    before, after = _gate_view(before, included, live), _gate_view(after, included, live)
    refused = []
    for family in _SAFETY_FAMILIES:
        if not included.intersection(FAMILY_GROUPS[family]):
            continue
        old, new = (family_values(side, department_id, None, family) for side in (before, after))
        for item in sorted(old.keys() | new.keys()):
            draft, adopted = old.get(item, ABSENT), new.get(item, ABSENT)
            if item_hash(family, draft) == item_hash(family, adopted):
                continue
            if family == "policies" and not any(value is not ABSENT and _safety_policy(value["policy"])
                                                for value in (draft, adopted)):
                continue
            retired = _retired_safety(family, draft, adopted)
            successors = (_successors(draft["policy"], new, facts=after.get("scheduling_facts") or (), previous=old)
                          if retired and family == "policies" else None)
            if successors:
                # A versioned update (rule.propose + policy.activate, grouping, or its Undo) retires the rule and
                # activates its successors: adopted together, the obligation moves to them. Under needs_approval
                # they must hold it at least as strictly.
                if approval and _replacement_weakens(draft["policy"], successors):
                    refused.append(item)
            elif retired and not adopt_retired or approval and (retired or _loosens(family, draft, adopted)):
                refused.append(item)
    if approval:
        from apps.api.workspace_baselines import LIVE_VALIDITY_FIELDS, LIVE_VALIDITY_SOURCES

        # Validity is live on both sides (the overlay applies it), so only a draft value can move a scope.
        for key in LIVE_VALIDITY_SOURCES:
            validity = after.get(key)
            if isinstance(before.get(key), dict) and isinstance(validity, dict):
                before[key] = {ident: {**row, **{field: validity[ident][field] for field in LIVE_VALIDITY_FIELDS
                                                 if field in validity[ident]}} if ident in validity else row
                               for ident, row in before[key].items()}
        from packages.domain.rule_lines import fact_policy

        # The rules this draft applies, as the live overlay does: its captured rules, or the department's when it
        # follows them (a capture without the rules group). Department-wide rules and this rota's own only; another
        # draft's own rules never bind this draft. Its own rules are live, so one added after capture binds too.
        # Active protected time binds as well.
        own = [row for row in live.get("policies") or ()
               if workspace_id and (_definition(row) or {}).get("workspace_id") == workspace_id]
        candidates = [*(row for side in (before, after) for row in (side if "policies" in side else live).get("policies") or ()),
                      *own]
        rules = list({(row["id"], row.get("revision")): row for row in candidates
                      if _owned(row, department_id) and (_definition(row) or {}).get("workspace_id") in (None, workspace_id)
                      and _safety_policy(row) and _active({"policy": row})}.values())
        facts = [fact for fact in live.get("scheduling_facts") or ()
                 if _owned(fact, department_id) and fact.get("kind") == "protected_time"
                 and fact.get("status", "active") == "active" and fact.get("on", True)]
        _, affected = _current_safety_scopes(before, after, [*rules, *map(fact_policy, facts)])
        # Scopes are keyed by (id, revision); the item is the rule or fact, whichever revision moved.
        moved = {ident for ident, _ in affected}
        fact_ids = {fact["id"] for fact in facts}
        refused += [item for item in (f"policies.{ident}" for ident in sorted(moved - fact_ids)) if item not in refused]
        refused += [f"scheduling_facts.{ident}" for ident in sorted(moved & fact_ids)]
    return refused


def require_safety_gate(db, workspace, before, after, included, *, live, adopt_retired=False, settings=None):
    settings = settings or draft_settings(db, workspace.department_id)
    refused = safety_refusals(settings, before, after, workspace.department_id, included, live=live, adopt_retired=adopt_retired,
                              workspace_id=workspace.id)
    require(not refused, "SAFETY_RULE", _SAFETY_APPROVAL_MESSAGE if settings["safety_use_default"] == "needs_approval"
            else _SAFETY_MESSAGE, 409, {"items": refused})


def require_history_safety(db, workspace, current, target):
    """Undo and Redo change the draft's inputs like a forward edit: the actual target state passes the gate under the
    settings in force now. Each restores a state this draft held, so only approval of safety defaults is rechecked."""
    from apps.api.snapshots import _baseline_inputs_view, _verified_baseline
    from apps.api.workspace_baselines import _live_safety_snapshot, verify_in_transaction

    entries = target["workspace"].get("input_entries")
    if entries == current["workspace"].get("input_entries") and not target.get("_baseline_id"):
        return
    settings = draft_settings(db, workspace.department_id)
    if settings["safety_use_default"] != "needs_approval":
        return
    baseline, verified = _verified_baseline(db, workspace)
    before = apply_input_entries(_baseline_inputs_view(verified), workspace.input_entries, workspace.department_id)
    included = set(baseline.included_sources or ())
    if target.get("_baseline_id") and target["_baseline_id"] != baseline.id:
        baseline = db.get(m.WorkspaceBaseline, target["_baseline_id"])
        require(baseline is not None and baseline.workspace_id == workspace.id, "BASELINE_INVALID",
                "The earlier draft baseline is unavailable", 409)
        verified = verify_in_transaction(db, baseline)
        included |= set(baseline.included_sources or ())
    after = apply_input_entries(_baseline_inputs_view(verified), entries, workspace.department_id)
    require_safety_gate(db, workspace, before, after, included, live=_live_safety_snapshot(db, workspace),
                        adopt_retired=True, settings=settings)


def _name(family, parts, values, read):
    if family == "departments":
        return _field_label(parts[0])
    if family == "tag_members":
        tag = next((tags[parts[0]] for tags in ((side.get("tags") or {}) for side in read.sides)
                    if parts[0] in tags), {})
        return f"{tag.get('name', 'Tag')}: member"
    for value in values:
        if value is not ABSENT:
            row = value["policy"] if family == "policies" else value
            if isinstance(row, dict) and row.get("name"):
                return row["name"]
    return family.replace("_", " ").capitalize()


class ItemRead:
    """One read of a draft's items: captured, draft and department values with their facts.

    Budget: the verified baseline and the shared inputs are the transaction's cached reads. A group whose captured
    and current drift hashes match and that has no store entries is unchanged, so only its items are counted.
    """

    def __init__(self, db, workspace):
        from apps.api.snapshots import _baseline_inputs_view, _verified_baseline
        from apps.api.workspace_baselines import _live_safety_snapshot

        baseline, verified = _verified_baseline(db, workspace)
        require(baseline is not None, "BASELINE_MISSING",
                "This draft has no saved baseline; capture it first", 409)
        self.workspace, self.baseline = workspace, baseline
        self.department_id = workspace.department_id
        self.entries = list(workspace.input_entries or ())
        self.base = verified
        self.draft = apply_input_entries(_baseline_inputs_view(verified), self.entries, self.department_id)
        self.current = _live_safety_snapshot(db, workspace)
        self.sides = (self.base, self.draft, self.current)
        self.included = [group for group in ITEM_GROUPS if group in (baseline.included_sources or ())]
        self._maps, self._rows, self._groups = {}, {}, {}

    def values(self, side, family):
        key = (side, family)
        if key not in self._maps:
            self._maps[key] = family_values(self.sides[side], self.department_id, self.workspace.id, family)
        return self._maps[key]

    def _entry(self, item, actions):
        return next((entry for entry in self.entries if entry["item"] == item and entry["action"] in actions), None)

    def captured_group(self, item):
        return any(group in self.included for group in item_groups(item))

    def row(self, item):
        """The fact row of one item, or None when no side holds it."""
        if item in self._rows:
            return self._rows[item]
        family, parts = parse_item(item)
        values = tuple(self.values(side, family).get(item, ABSENT) for side in range(3))
        if all(value is ABSENT for value in values):
            self._rows[item] = None
            return None
        captured_hash = item_hash(family, values[0])
        draft_hash = captured_hash if values[1] is values[0] or values[1] == values[0] else item_hash(family, values[1])
        department_hash = (draft_hash if values[2] is values[1] or values[2] == values[1]
                           else captured_hash if values[2] is values[0] or values[2] == values[0]
                           else item_hash(family, values[2]))
        value_entry = self._entry(item, VALUE_ACTIONS)
        keep_entry = self._entry(item, {"keep"})
        # The department value this draft last adopted, else its capture; an adopted deletion is ABSENT_HASH.
        reference = (value_entry["department_hash"] if value_entry and value_entry["action"] == "use_default"
                     else captured_hash)
        kept = keep_entry is not None and keep_entry["department_hash"] == department_hash
        safety = (any(value is not ABSENT and _safety_policy(value["policy"]) for value in values)
                  if family == "policies" else SNAPSHOT_INPUT_BASELINE[family].classification == "captured_safety")
        row = {"item": item, "family": family, "groups": [group for group in item_groups(item)
                                                          if group in self.included],
               "name": _name(family, parts, values, self),
               "captured": None if values[0] is ABSENT else values[0],
               "draft": None if values[1] is ABSENT else values[1],
               "department": None if values[2] is ABSENT else values[2],
               "in_capture": values[0] is not ABSENT, "in_draft": values[1] is not ABSENT,
               "in_department": values[2] is not ABSENT,
               "captured_hash": captured_hash, "draft_hash": draft_hash, "department_hash": department_hash,
               "reference_hash": reference,
               "differs_from_default": draft_hash != department_hash,
               "default_changed": department_hash != reference and not kept,
               "kept": kept, "own_edit": bool(value_entry and value_entry["action"] == "set"),
               "safety": safety, "department_binds": safety and _department_binds(family, values[1], values[2]),
               "_values": values}
        row["status"] = _status(row)
        row["row_hash"] = snapshot_hash({key: row[key] for key in ("item", "draft_hash", "department_hash", "kept")})
        row["comparison_hash"] = selection_hash([row])
        self._rows[item] = row
        return row

    def group(self, group):
        """(listed rows, total item count) for one captured group."""
        if group in self._groups:
            return self._groups[group]
        from apps.api.workspace_baselines import _drift_group_hash

        families = _families(group)
        fields = {f"departments.{field}" for field, groups in DEPARTMENT_FIELD_GROUPS.items() if group in groups}
        touched = any(group in item_groups(entry["item"]) for entry in self.entries)
        unchanged = not touched and (
            _drift_group_hash(self.base, group, self.department_id, workspace_id=self.workspace.id)
            == _drift_group_hash(self.current, group, self.department_id, workspace_id=self.workspace.id))
        keys = set()
        for side in ((2,) if unchanged else (0, 1, 2)):
            for family in families:
                keys.update(self.values(side, family))
            keys.update(key for key in self.values(side, "departments") if key in fields)
        rows = [] if unchanged else [row for key in sorted(keys) if (row := self.row(key)) is not None
                                     and _listed(row)]
        self._groups[group] = rows, len(keys)
        return self._groups[group]

    def listed(self, groups=None):
        seen, rows = set(), []
        for group in groups or self.included:
            for row in self.group(group)[0]:
                if row["item"] not in seen:
                    seen.add(row["item"])
                    rows.append(row)
        return rows

    def counts(self, groups=None):
        result = {}
        for group in groups or self.included:
            rows, total = self.group(group)
            result[group] = {"total": total, "changed": len(rows),
                             **{fact: sum(1 for row in rows if row[fact]) for fact in
                                ("differs_from_default", "default_changed", "kept", "own_edit", "safety",
                                 "department_binds")},
                             "comparison_hash": selection_hash(rows)}
        return result


def _listed(row):
    return row["differs_from_default"] or row["default_changed"] or row["kept"] or row["own_edit"]


def public_row(row):
    return {key: value for key, value in row.items() if not key.startswith("_")}


def _read_only(db, actor, workspace):
    from apps.api.errors import Problem
    from .workspace_access import require_edit

    if workspace.status != "draft" or workspace.archived_at is not None:
        return True
    try:
        require_edit(db, actor, workspace)
    except Problem:
        return True
    return False


def preview(db, actor, command):
    """`workspace.input.preview`: a read-only read outside the writer; it never takes the writer or writes."""
    from apps.api.auth import require_catalogue_read, require_role
    from apps.api.workspace_baselines import projection
    from .common import scoped
    from .workspace_access import require_visible

    require_role(actor, "coordinator")
    db.info.setdefault("_request_parents", {})
    # A read needs neither the saved check nor the review evidence, which grow with the rota.
    workspace = scoped(db, m.Workspace, command.target_id, actor, options=(
        defer(m.Workspace.validation), defer(m.Workspace.review_snapshot)))
    require_visible(db, actor, workspace)
    read = ItemRead(db, workspace)
    rows = read.listed()
    if rows:
        require_catalogue_read(actor)
    return {"workspace_id": workspace.id, "revision": workspace.revision,
            "read_only": _read_only(db, actor, workspace),
            "baseline": projection(read.baseline), "baseline_hash": read.baseline.payload_hash,
            "items": [public_row(row) for row in rows], "groups": read.counts(),
            "comparison_hash": selection_hash(rows)}


def _validated(schema, payload):
    try:
        return schema.model_validate(payload)
    except ValidationError as error:
        problems = error.errors()
        require(not any(problem["loc"] == ("reason",) for problem in problems), "REASON_REQUIRED",
                "Give a reason for this configuration change", 422)
        require(not any(problem["type"] == "selection_required" for problem in problems), "SELECTION_REQUIRED",
                "Choose items, one group or all", 422)
        require(not any(problem["loc"][:1] == ("items",) or problem["type"] == "duplicate_items"
                        for problem in problems), "INVALID_INPUT_ITEM", _INVALID,
                422, [{"field": ".".join(map(str, problem["loc"])), "message": problem["msg"]} for problem in problems])
        raise


def _select(read, value, eligible):
    """Resolve items, one group or all into the rows to change, and bind them to the rows the user saw."""
    if value.items is not None:
        seen = []
        for item in value.items:
            parse_item(item)
            row = read.row(item) if read.captured_group(item) else None
            require(row is not None, "INPUT_ITEM_MISSING", "This item is not in this draft's capture", 409,
                    {"items": [item]})
            seen.append(row)
    elif value.group is not None:
        require(value.group in read.included, "INPUT_ITEM_MISSING", "This group is not in this draft's capture", 409,
                {"group": value.group})
        seen = read.group(value.group)[0]
    else:
        seen = read.listed()
    require(selection_hash(seen) == value.comparison_hash, "STALE_BASELINE",
            "The department or this draft changed since you looked; review the items again", 409,
            {"comparison_hash": selection_hash(seen)})
    rows = [row for row in seen if eligible(row)]
    require(bool(rows), "INPUT_ITEM_MISSING", "Nothing in this selection differs from the department", 409)
    return rows


def _require_reason(settings, rows, reason):
    needed = settings["reason_required"] == "all" or (
        settings["reason_required"] == "safety_only" and any(row["safety"] for row in rows))
    require(reason is not None or not needed, "REASON_REQUIRED", "Give a reason for this configuration change", 422)


def _require_entry_limit(entries):
    limit = s.DRAFT_CONFIG_LIMITS["entries"]
    require(len(entries) <= limit, "INPUT_ENTRY_LIMIT", f"A draft holds at most {limit} configuration entries", 409,
            {"limit": limit})


def _results(after, workspace, rows):
    """Each selected item's hash in the draft as the command leaves it (the audit's after-hash)."""
    values = {}
    for row in rows:
        if row["family"] not in values:
            values[row["family"]] = family_values(after, workspace.department_id, workspace.id, row["family"])
    return {row["item"]: item_hash(row["family"], values[row["family"]].get(row["item"], ABSENT)) for row in rows}


def _require_parents(rows, results):
    """A tag membership lands only on a tag the draft holds; otherwise nothing is written (no orphan entry)."""
    orphans = [row["item"] for row in rows
               if row["family"] == "tag_members" and results[row["item"]] != row["department_hash"]]
    require(not orphans, "INPUT_PARENT_REQUIRED",
            "This draft does not hold the tag yet; use the department value for the tag as well", 409,
            {"items": orphans, "parents": sorted({f"tags.{parse_item(item)[1][0]}" for item in orphans})})


def stale_adjustments(workspace, before_policies, after_policies):
    """Rota rule adjustments naming a rule or line that the adopted rule version no longer has."""
    stale = []
    for adjustment in workspace.rule_adjustments or ():
        ident = adjustment["policy_id"]
        if ident not in before_policies:
            continue
        after = after_policies.get(ident)
        lines = (((_definition(after) or {}).get("rule") or {}).get("lines") or []) if after else []
        if (after is None or after.get("status") != "active" or not after.get("active", True)
                or adjustment.get("line_id") and adjustment["line_id"] not in {line.get("id") for line in lines}):
            stale.append({"id": adjustment.get("id"), "policy_id": ident, "line_id": adjustment.get("line_id")})
    require(not stale, "ADJUSTMENT_STALE",
            "The department rule no longer has a rule or line this rota adjusts; clear those adjustments first", 409,
            {"adjustments": stale})


def _stamp(db, actor, workspace, reason):
    from .planning_preparation import command_time

    return {"reason": reason, "by": actor.identity_id, "at": command_time(db).isoformat(),
            "revision": workspace.revision + 1}


def _finish(db, actor, workspace, before, reason, action, selection, rows, after_hashes, *, content_changed=True,
            groups=None):
    from apps.api.workspace_baselines import latest, projection
    from .planning import changed

    reply = changed(db, actor, workspace, before, reason, content_changed=content_changed)
    baseline = latest(db, workspace.id, include_payload=False)
    read = ItemRead(db, workspace)
    touched = {group for row in rows for group in row["groups"]} | set(groups or ())
    reply.update({
        "baseline": projection(baseline), "snapshot_hash": baseline.payload_hash, "baseline_hash": baseline.payload_hash,
        "items": [public_row(fresh) for row in rows if (fresh := read.row(row["item"])) is not None]
        if groups is None else [public_row(fresh) for fresh in read.listed(sorted(touched))],
        "groups": read.counts([group for group in read.included if group in touched]),
        "input_change": {"action": action, "selection": selection, "count": len(rows), "reason": reason,
                         "items": [{"item": row["item"], "before": row["draft_hash"],
                                    "after": after_hashes.get(row["item"], row["draft_hash"])} for row in rows]},
    })
    return reply


def _selection(value):
    if value.items is not None:
        return {"items": list(value.items)}
    if value.group is not None:
        return {"group": value.group}
    return {"all": True}


def use_default(db, actor, command):
    """Each selected item takes the department's current value in one store entry."""
    from apps.api.snapshots import workspace_content
    from .planning import draft

    value = _validated(s.InputUseDefault, command.payload)
    workspace = draft(db, actor, command.target_id, command.expected_revision)
    read = ItemRead(db, workspace)
    rows = _select(read, value, _listed)
    settings = draft_settings(db, workspace.department_id)
    _require_reason(settings, rows, value.reason)
    selected = {row["item"] for row in rows}
    stamp = _stamp(db, actor, workspace, value.reason)
    entries = [entry for entry in workspace.input_entries or () if entry["item"] not in selected]
    for row in rows:
        department = row["_values"][2]
        entries.append({"item": row["item"], "action": "use_default", "department_hash": row["department_hash"],
                        **({"absent": True} if department is ABSENT else {"value": deepcopy(department)}), **stamp})
    from apps.api.snapshots import _baseline_inputs_view
    after = apply_input_entries(_baseline_inputs_view(read.base), entries, workspace.department_id)
    results = _results(after, workspace, rows)
    _require_parents(rows, results)
    require_safety_gate(db, workspace, read.draft, after, read.included, live=read.current, settings=settings)
    policies = {row["item"].partition(".")[2]: row for row in rows if row["family"] == "policies"}
    if policies:
        stale_adjustments(workspace,
                          {ident for ident, row in policies.items() if row["_values"][1] is not ABSENT},
                          {ident: row["_values"][2]["policy"] for ident, row in policies.items()
                           if row["_values"][2] is not ABSENT})
    _require_entry_limit(entries)
    before = workspace_content(db, workspace)
    workspace.input_entries = sorted(entries, key=_entry_order) or None
    return _finish(db, actor, workspace, before, value.reason or "Used department defaults", "use_default",
                   _selection(value), rows, results, groups=[value.group] if value.group else None)


def keep(db, actor, command):
    """Acknowledge the department's current value for each selected item whose default changed; values stay."""
    from apps.api.snapshots import workspace_content
    from .planning import draft

    value = _validated(s.InputKeep, command.payload)
    workspace = draft(db, actor, command.target_id, command.expected_revision)
    read = ItemRead(db, workspace)
    rows = _select(read, value, lambda row: row["default_changed"])
    _require_reason(draft_settings(db, workspace.department_id), rows, value.reason)
    selected = {row["item"] for row in rows}
    stamp = _stamp(db, actor, workspace, value.reason)
    entries = [entry for entry in workspace.input_entries or ()
               if entry["item"] not in selected or entry["action"] != "keep"]
    entries += [{"item": row["item"], "action": "keep", "department_hash": row["department_hash"], **stamp}
                for row in rows]
    _require_entry_limit(entries)
    before = workspace_content(db, workspace)
    workspace.input_entries = sorted(entries, key=_entry_order) or None
    group = [value.group] if value.group else (list(read.included) if value.all else None)
    return _finish(db, actor, workspace, before, value.reason or "Kept draft values", "keep", _selection(value),
                   rows, {}, content_changed=False, groups=group)


def use_all_defaults(db, actor, command):
    """A new full capture in the same scope; every store entry clears. Rota rule adjustments, target overrides and
    rota-own rules stay. Undo and Redo restore the prior baseline by appending a copy of it."""
    from apps.api.snapshots import workspace_content
    from apps.api.workspace_baselines import capture_draft_baseline
    from .planning import draft

    value = _validated(s.InputUseAllDefaults, command.payload)
    workspace = draft(db, actor, command.target_id, command.expected_revision)
    read = ItemRead(db, workspace)
    prior = read.baseline
    require(prior.payload_hash == value.baseline_hash, "STALE_BASELINE",
            "The draft baseline changed since you looked; review the items again", 409,
            {"current_baseline_hash": prior.payload_hash})
    rows = read.listed()
    # The capture below adopts `read.current`; bind it to the department values the user reviewed.
    require(selection_hash(rows) == value.comparison_hash, "STALE_BASELINE",
            "The department or this draft changed since you looked; review the items again", 409,
            {"comparison_hash": selection_hash(rows)})
    require_safety_gate(db, workspace, read.draft, read.current, read.included, live=read.current, adopt_retired=True)
    stale_adjustments(workspace, {key.partition(".")[2] for key in read.values(1, "policies")},
                      {key.partition(".")[2]: row["policy"] for key, row in read.values(2, "policies").items()})
    before = workspace_content(db, workspace)
    before["_baseline_id"] = prior.id
    capture_draft_baseline(db, workspace, actor.identity_id, {"mode": prior.scope_mode, "sources": prior.requested_sources},
                           payload=read.current, workspace_revision=workspace.revision + 1,
                           reason="Captured every department default again")
    workspace.input_entries = None
    return _finish(db, actor, workspace, before, value.reason, "use_all_defaults", {"all": True}, rows,
                   {row["item"]: row["department_hash"] for row in rows}, groups=list(read.included))


def restore_baseline(db, actor, workspace, baseline_id, *, revision):
    """Undo and Redo of Use all defaults: append a copy of `baseline_id` (append-only, unique per revision)."""
    from apps.api.baseline_manifest import copy_manifest
    from apps.api.workspace_baselines import baseline_rows, clear_baseline_rows, latest, verify_in_transaction

    current = latest(db, workspace.id, include_payload=False)
    if current is None or current.id == baseline_id:
        return None
    source = db.get(m.WorkspaceBaseline, baseline_id)
    require(source is not None and source.workspace_id == workspace.id, "BASELINE_INVALID",
            "The earlier draft baseline is unavailable", 409)
    verify_in_transaction(db, source)
    from .planning_preparation import command_id, command_time

    # Undo and Redo are prepared, then replayed under the writer: the copy's identity must repeat exactly.
    copy = m.WorkspaceBaseline(
        id=command_id(db), created_at=command_time(db), department_id=source.department_id, workspace_id=workspace.id, workspace_revision=revision,
        schema_version=source.schema_version, scope_mode=source.scope_mode,
        requested_sources=deepcopy(source.requested_sources), included_sources=deepcopy(source.included_sources),
        omitted_sources=deepcopy(source.omitted_sources), dependency_closure=deepcopy(source.dependency_closure),
        source_revisions=deepcopy(source.source_revisions),
        provenance={**deepcopy(source.provenance or {}), "restored_from": source.id},
        followed=deepcopy(source.followed), safety_receipts=deepcopy(source.safety_receipts),
        canonical_payload=deepcopy(source.canonical_payload), payload_hash=source.payload_hash,
        actor_id=actor.identity_id)
    db.add(copy)
    db.flush()
    copy_manifest(db, source, copy)
    clear_baseline_rows(db, workspace.id)
    baseline_rows(db)
    return copy
