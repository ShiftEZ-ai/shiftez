"""Viewer-safe projections for cross-department rest and next-day findings.

Stored validation remains authoritative and keeps its rule identity. This module
only projects API responses when a finding or Fix-list cause cites a rule owned
by another department (``policy.department_id != actor.department_id`` and
``policy.department_id is not None``). Own-department and org-wide
(``department_id=None``) rules retain their exact names and IDs.
"""
import json
import re

from sqlalchemy import select

from apps.api import models as m
from packages.contracts.rule_catalogue import catalogue_entry, entry_kinds
from packages.contracts.schemas import INTERNAL_CHECK_KEYS
from .common import NAMED_PER_READ


CROSS_DEPARTMENT_CODES = frozenset({
    "MIN_REST",
    "TRAVEL_BUFFER",
    "FORBIDDEN_TRANSITION",
    "REST_AFTER_DUTY_RUN",
    "CONSECUTIVE_DUTY_DAYS",
})
REST_POLICY_KINDS = frozenset({
    "min_rest",
    "travel_buffer",
    "forbidden_transition",
    "rest_after_duty_run",
    "max_consecutive_duty_days",
})
_REDACTED_DETAIL_KEYS = frozenset({
    "other_duty",
    "stood_on",
    "rule_name",
    "policy_name",
    "line",
    "line_id",
    "slot",
    "count_bucket",
    "rule_lines",
})
_RESULT_PROBE_KEYS = frozenset({
    "findings",
    "change_findings",
    "validation",
    "original_validation",
    "fix_list",
    "fix_list_delta",
    "workspace",
    "approval_detail",
    "issues",
    "delta",
    "changes",
    "change",
    "stopping",
    "candidates",
    "sessions",
    "error",
    "job",
    "result",
    "result_summary",
    "results",
    "items",
    "rows",
    "score",
})


def _str(value):
    return value if isinstance(value, str) and value else None


def _seq(value):
    return value if isinstance(value, (list, tuple)) else ()


def generic_message(code):
    if code == "FORBIDDEN_TRANSITION":
        return ("Next-day rule of another department: this duty conflicts with a duty in another department. "
                "Move this duty, or ask the other department's coordinator.")
    if code == "CONSECUTIVE_DUTY_DAYS":
        return ("Rest rule of another department: this duty conflicts with a duty in another department. "
                "Move this duty, or ask the other department's coordinator.")
    return ("Rest rule of another department: this duty has too little rest with a duty in another department. "
            "Move this duty, or ask the other department's coordinator.")


def _policy_rule_kinds(definition):
    rule = definition.get("rule") if isinstance(definition, dict) else None
    if not isinstance(rule, dict):
        return frozenset()
    kind = _str(rule.get("kind"))
    if kind == "catalogue":
        cid = _str(rule.get("id"))
        version = rule.get("catalogue_version", 1)
        entry = catalogue_entry(cid, version) if cid and isinstance(version, int) else None
        return frozenset(entry_kinds(entry)) if entry else frozenset()
    return frozenset({kind}) if kind else frozenset()


def _generic_label(code=None, definition=None):
    if code == "FORBIDDEN_TRANSITION":
        return "Next-day rule of another department"
    if code is None and definition is not None:
        kinds = _policy_rule_kinds(definition)
        if kinds == {"forbidden_transition"}:
            return "Next-day rule of another department"
    return "Rest rule of another department"


def _source_key_policy_id(key):
    if not isinstance(key, str) or not key:
        return None
    if key.startswith("["):
        try:
            parsed = json.loads(key)
        except (TypeError, ValueError):
            return None
        if isinstance(parsed, list) and parsed and isinstance(parsed[0], str) and parsed[0]:
            return parsed[0]
        return None
    return key


def _issue_key_rule_id(key):
    if isinstance(key, str) and "|" in key:
        parts = key.split("|")
        if len(parts) >= 2 and parts[0] in CROSS_DEPARTMENT_CODES and parts[1]:
            return parts[1]
    return None


def _strip_hidden_issue_key(key, hidden_ids):
    if not isinstance(key, str) or not hidden_ids or "|" not in key:
        return key
    parts = key.split("|")
    if len(parts) >= 2 and parts[1] in hidden_ids:
        parts[1] = ""
        return "|".join(parts)
    return key


def _chunks(items, size=NAMED_PER_READ):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _extract_policy_meta(policy):
    if isinstance(policy, dict):
        if "department_id" not in policy:
            return None, None, None
        pid = _str(policy.get("id"))
        source_pid = _str(policy.get("_source_policy_id"))
        meta = (policy.get("department_id"), policy.get("name"), policy.get("definition"))
        return pid, source_pid, meta
    pid = _str(getattr(policy, "id", None))
    if pid is None:
        return None, None, None
    meta = (
        getattr(policy, "department_id", None),
        getattr(policy, "name", None),
        getattr(policy, "definition", None),
    )
    return pid, None, meta


_UNKNOWN_POLICY = ("__unknown__", None, None)
# Synthetic non-Policy rule IDs emitted by domain evaluators (blocking events, offers,
# export/proposal placeholders, rule-group drafts). They never refer to cross-department
# rest/next-day `Policy` rows and must never be queried or hidden as foreign policies.
_SYNTHETIC_NON_POLICY_PREFIXES = ("event:", "offer:", "staff:", "proposal-", "~")


def _is_synthetic_non_policy_id(pid):
    return isinstance(pid, str) and pid.startswith(_SYNTHETIC_NON_POLICY_PREFIXES)


def seed_policy_cache(target, policies):
    """Populate a privacy cache dict or SQLAlchemy Session from already-loaded in-memory policies."""
    if target is None or not policies:
        return None
    if isinstance(target, dict):
        store = target
    else:
        info = getattr(target, "info", None)
        if not isinstance(info, dict):
            return None
        store = info.setdefault("_finding_privacy_policies", {})
    items = policies.values() if isinstance(policies, dict) else _seq(policies)
    for policy in items:
        pid, source_pid, meta = _extract_policy_meta(policy)
        if not pid or meta is None:
            continue
        store[pid] = meta
        if source_pid and source_pid != pid:
            store.setdefault(source_pid, meta)
    return store


def _sync_session_policy_changes(db, store):
    if db is None:
        return
    for collection_name in ("new", "dirty"):
        items = getattr(db, collection_name, None)
        if items:
            for obj in items:
                if isinstance(obj, m.Policy):
                    pid = _str(getattr(obj, "id", None))
                    if pid:
                        store[pid] = (obj.department_id, obj.name, obj.definition)
    deleted = getattr(db, "deleted", None)
    if deleted:
        for obj in deleted:
            if isinstance(obj, m.Policy):
                pid = _str(getattr(obj, "id", None))
                if pid:
                    store.pop(pid, None)


def _lookup_policies(db, policy_ids, *, cache=None, policies=None):
    """Resolve minimal policy metadata (department_id, name, definition) with zero extra SQL when seeded."""
    if not policy_ids:
        return {}
    info = getattr(db, "info", None) if db is not None else None
    session_store = info.setdefault("_finding_privacy_policies", {}) if isinstance(info, dict) else None
    store = cache if cache is not None else (session_store if session_store is not None else {})
    if policies is not None:
        seed_policy_cache(store, policies)
        if session_store is not None and session_store is not store:
            seed_policy_cache(session_store, policies)
    if session_store is not None:
        _sync_session_policy_changes(db, session_store)
        if store is not session_store:
            for pid in policy_ids:
                if isinstance(pid, str) and pid and pid not in store and pid in session_store:
                    store[pid] = session_store[pid]
    missing = sorted(
        pid for pid in policy_ids
        if isinstance(pid, str) and pid and not _is_synthetic_non_policy_id(pid) and pid not in store
    )
    if missing and db is not None and hasattr(db, "execute"):
        for batch in _chunks(missing):
            for row in db.execute(
                select(m.Policy.id, m.Policy.department_id, m.Policy.name, m.Policy.definition)
                .where(m.Policy.id.in_(batch))
            ):
                meta = (row.department_id, row.name, row.definition)
                store[row.id] = meta
                if session_store is not None and session_store is not store:
                    session_store[row.id] = meta
        still_missing = [pid for pid in missing if pid not in store]
        if still_missing:
            for batch in _chunks(still_missing):
                for row in db.execute(
                    select(m.SchedulingFact.id, m.SchedulingFact.department_id)
                    .where(m.SchedulingFact.id.in_(batch))
                ):
                    meta = (row.department_id, None, None)
                    store[row.id] = meta
                    if session_store is not None and session_store is not store:
                        session_store[row.id] = meta
        for pid in missing:
            store.setdefault(pid, None)
            if session_store is not None and session_store is not store:
                session_store.setdefault(pid, None)
    return {pid: store[pid] for pid in policy_ids if isinstance(pid, str) and store.get(pid) is not None}


def _hidden_policies(db, actor, policy_ids, *, cache=None, policies=None):
    """Policies owned by another department, or whose ownership cannot be proven.

    Own-department policies (`department_id == actor.department_id`) and org-wide
    policies (`department_id is None`) are visible. Any policy owned by another
    department OR unavailable/deleted from both cache and DB fails closed.
    """
    if actor is None or not policy_ids:
        return {}
    dept_id = getattr(actor, "department_id", None)
    if not dept_id:
        return {}
    resolved = _lookup_policies(db, policy_ids, cache=cache, policies=policies)
    hidden = {}
    for pid in policy_ids:
        if not isinstance(pid, str) or not pid or _is_synthetic_non_policy_id(pid):
            continue
        info = resolved.get(pid)
        if info is None:
            hidden[pid] = _UNKNOWN_POLICY
        elif info[0] is not None and info[0] != dept_id:
            hidden[pid] = info
    return hidden


def is_other_department_rest_finding(finding, policies_by_id, department_id):
    """In-memory fail-closed check when policies are already loaded in a snapshot."""
    if (not isinstance(finding, dict)
            or _str(finding.get("code")) not in CROSS_DEPARTMENT_CODES
            or not department_id):
        return False
    rule_id = _str(finding.get("rule_id"))
    if not rule_id:
        return False
    policy = policies_by_id.get(rule_id) if isinstance(policies_by_id, dict) else None
    if not isinstance(policy, dict) or "department_id" not in policy:
        return True
    owner = policy.get("department_id")
    return owner is not None and owner != department_id


def _has_cross_department_finding(findings, *, require_code=True):
    for row in _seq(findings):
        if not isinstance(row, dict):
            continue
        code = _str(row.get("code"))
        if code in CROSS_DEPARTMENT_CODES or (not require_code and row.get("code") is None):
            return True
        detail = row.get("detail")
        if isinstance(detail, dict):
            derived = detail.get("derived_findings")
            if isinstance(derived, (list, tuple)) and _has_cross_department_finding(derived, require_code=require_code):
                return True
    return False


def _collect_finding_ids(findings, ids, *, require_code=True):
    for row in _seq(findings):
        if not isinstance(row, dict):
            continue
        code = _str(row.get("code"))
        is_cross = code in CROSS_DEPARTMENT_CODES or (not require_code and row.get("code") is None)
        if is_cross:
            for key in ("rule_id", "policy_id"):
                if value := _str(row.get(key)):
                    ids.add(value)
            for key in ("issue_key", "key"):
                if pid := _issue_key_rule_id(row.get(key)):
                    ids.add(pid)
            for hint in _seq(row.get("fix_hints")):
                if isinstance(hint, dict):
                    prefill = hint.get("prefill")
                    if isinstance(prefill, dict):
                        if rid := _str(prefill.get("rule_id")):
                            ids.add(rid)
            detail = row.get("detail")
            if isinstance(detail, dict):
                for line in _seq(detail.get("rule_lines")):
                    if isinstance(line, dict):
                        for key in ("policy_id", "rule_id"):
                            if val := _str(line.get(key)):
                                ids.add(val)
        detail = row.get("detail")
        if isinstance(detail, dict):
            derived = detail.get("derived_findings")
            if isinstance(derived, (list, tuple)):
                _collect_finding_ids(derived, ids, require_code=require_code)
                if not is_cross and _has_cross_department_finding(derived, require_code=require_code):
                    for key in ("rule_id", "policy_id"):
                        if value := _str(row.get(key)):
                            ids.add(value)


def _cause_may_be_cross_department(cause):
    evidence = cause.get("evidence")
    if isinstance(evidence, (list, tuple)) and evidence:
        if _has_cross_department_finding(evidence, require_code=True):
            return True
        # When every evidence item carries an explicit non-cross-department code,
        # also check whether finding_keys/session_findings name a cross-department code.
        if all(isinstance(row, dict) and _str(row.get("code")) is not None for row in evidence):
            if any(_issue_key_rule_id(k) for k in _seq(cause.get("finding_keys"))):
                return True
            sf = cause.get("session_findings")
            if isinstance(sf, dict) and any(_issue_key_rule_id(k) for k in sf.values()):
                return True
            return False
    return True


def _collect_cause_ids(causes, ids):
    for cause in _seq(causes):
        if not isinstance(cause, dict):
            continue
        if not _cause_may_be_cross_department(cause):
            continue
        for key in ("rule_id", "policy_id"):
            if val := _str(cause.get(key)):
                ids.add(val)
        for val in _seq(cause.get("rule_ids")):
            if rid := _str(val):
                ids.add(rid)
        for key in _seq(cause.get("finding_keys")):
            if pid := _issue_key_rule_id(key):
                ids.add(pid)
        session_findings = cause.get("session_findings")
        if isinstance(session_findings, dict):
            for key in session_findings.values():
                if pid := _issue_key_rule_id(key):
                    ids.add(pid)
        for row in _seq(cause.get("rule_lines")):
            if isinstance(row, dict):
                for key in ("rule_id", "policy_id"):
                    if val := _str(row.get(key)):
                        ids.add(val)
        for fix in (cause.get("action"), *_seq(cause.get("fixes"))):
            if isinstance(fix, dict) and isinstance(fix.get("scope"), dict):
                scope = fix["scope"]
                for row in _seq(scope.get("rule_lines")):
                    if isinstance(row, dict):
                        for key in ("rule_id", "policy_id"):
                            if val := _str(row.get(key)):
                                ids.add(val)
                for prefill in _seq(scope.get("prefills")):
                    if isinstance(prefill, dict):
                        if val := _str(prefill.get("rule_id")):
                            ids.add(val)
        _collect_finding_ids(cause.get("evidence"), ids)


def _collect_score_ids(score, ids):
    if not isinstance(score, dict):
        return
    for key in ("contributions", "why", "rule_weights"):
        for row in _seq(score.get(key)):
            if isinstance(row, dict):
                for field in ("rule_id", "rule_source_id"):
                    if val := _str(row.get(field)):
                        ids.add(val)


def _collect_patch_ids(node, ids):
    """Collect any policy/rule IDs inside a fix_list_delta patch tree."""
    if isinstance(node, list):
        for item in node:
            if isinstance(item, str):
                if pid := _issue_key_rule_id(item):
                    ids.add(pid)
            elif isinstance(item, (dict, list)):
                _collect_patch_ids(item, ids)
        return
    if not isinstance(node, dict):
        return
    for key in ("rule_id", "policy_id"):
        if val := _str(node.get(key)):
            ids.add(val)
    for key, val in node.items():
        if key == "session_findings" and isinstance(val, dict):
            _collect_patch_ids(val, ids)
        elif isinstance(val, str):
            if pid := _issue_key_rule_id(val):
                ids.add(pid)
        elif isinstance(val, (dict, list)):
            _collect_patch_ids(val, ids)


def _collect_validation_ids(validation, ids):
    if not isinstance(validation, dict):
        return
    _collect_finding_ids(validation.get("findings"), ids)
    _collect_finding_ids(validation.get("change_findings"), ids)
    _collect_score_ids(validation.get("score"), ids)
    context = validation.get("fix_list_context")
    if isinstance(context, dict) and isinstance(context.get("sources"), dict):
        for key, source in context["sources"].items():
            kind = _str(source.get("kind")) if isinstance(source, dict) else None
            if kind is None or kind == "catalogue" or kind in REST_POLICY_KINDS:
                if pid := _source_key_policy_id(key):
                    ids.add(pid)
    for key in ("fix_list", "fix_list_delta"):
        node = validation.get(key)
        if isinstance(node, dict):
            _collect_cause_ids(node.get("causes"), ids)
            if key == "fix_list_delta" and isinstance(node.get("patches"), dict):
                _collect_patch_ids(node["patches"], ids)


def _collect_cause_summary_ids(summary, ids):
    if not isinstance(summary, dict):
        return
    _collect_finding_ids(summary.get("findings"), ids, require_code=False)
    _collect_finding_ids(summary.get("observations"), ids, require_code=False)
    _collect_score_ids(summary.get("score"), ids)
    for task in _seq(summary.get("repair_tasks")):
        if isinstance(task, dict):
            for key in _seq(task.get("finding_keys")):
                if pid := _issue_key_rule_id(key):
                    ids.add(pid)
    for group in _seq(summary.get("cause_groups")):
        if not isinstance(group, dict):
            continue
        fkeys = _seq(group.get("finding_keys"))
        cross_keys = [pid for key in fkeys if (pid := _issue_key_rule_id(key))]
        for pid in cross_keys:
            ids.add(pid)
        if fkeys and all(isinstance(k, str) and "|" in k for k in fkeys) and not cross_keys:
            continue
        for val in _seq(group.get("rule_ids")):
            if rid := _str(val):
                ids.add(rid)
        for hint in _seq(group.get("fix_hints")):
            if isinstance(hint, dict) and isinstance(hint.get("prefill"), dict):
                if val := _str(hint["prefill"].get("rule_id")):
                    ids.add(val)
    if isinstance(summary.get("fix_list"), dict):
        _collect_cause_ids(summary["fix_list"].get("causes"), ids)


def _redact_fix_hints(hints, hidden_ids):
    if not isinstance(hints, list) or not hidden_ids:
        return hints
    out = []
    changed = False
    for hint in hints:
        if isinstance(hint, dict) and isinstance(hint.get("prefill"), dict):
            prefill = hint["prefill"]
            if _str(prefill.get("rule_id")) in hidden_ids:
                cleaned = {k: v for k, v in prefill.items() if k not in ("rule_id", "line", "line_id")}
                out.append({**hint, "prefill": cleaned})
                changed = True
                continue
        out.append(hint)
    return out if changed else hints


def _project_finding(row, hidden, inherited=None):
    if not isinstance(row, dict):
        return row
    rule_id = _str(row.get("rule_id")) or _str(row.get("policy_id")) or _str(inherited)
    code = _str(row.get("code"))
    changed = False
    out = row
    if rule_id in hidden and code in CROSS_DEPARTMENT_CODES:
        generic = generic_message(code)
        label = _generic_label(code, hidden[rule_id][2])
        detail = row.get("detail")
        if isinstance(detail, dict):
            detail = {k: v for k, v in detail.items() if k not in _REDACTED_DETAIL_KEYS}
        out = {**row, "message": generic, "rule_id": None}
        if detail is not None:
            out["detail"] = detail
        if "rule_version" in out:
            out["rule_version"] = None
        if "policy_id" in out:
            out["policy_id"] = None
        for key in ("rule_name", "policy_name"):
            if key in out:
                out[key] = label
        if "reason" in out:
            out["reason"] = generic
        if "issue_key" in out:
            out["issue_key"] = _strip_hidden_issue_key(out["issue_key"], hidden)
        if "key" in out:
            out["key"] = _strip_hidden_issue_key(out["key"], hidden)
        if isinstance(out.get("fix_hints"), list):
            out["fix_hints"] = _redact_fix_hints(out["fix_hints"], hidden)
        changed = True
    else:
        for key in ("issue_key", "key"):
            if key in out:
                stripped = _strip_hidden_issue_key(out[key], hidden)
                if stripped != out[key]:
                    if not changed:
                        out = dict(out)
                        changed = True
                    out[key] = stripped
    detail = out.get("detail")
    if isinstance(detail, dict) and isinstance(detail.get("derived_findings"), list):
        projected_children = [_project_finding(child, hidden, rule_id) for child in detail["derived_findings"]]
        if any(a is not b for a, b in zip(projected_children, detail["derived_findings"])):
            out = {**out, "detail": {**detail, "derived_findings": projected_children}}
            changed = True
    return out if changed else row


def _replace_tokens(value, tokens, replacement):
    if not tokens or value is None:
        return value
    if isinstance(value, str):
        for token in tokens:
            if token and token in value:
                value = value.replace(token, replacement)
        return value
    if isinstance(value, list):
        return [_replace_tokens(item, tokens, replacement) for item in value]
    if isinstance(value, dict):
        return {key: _replace_tokens(item, tokens, replacement) for key, item in value.items()}
    return value


def _redact_scope(scope, hidden_ids, *, clear_who=False):
    if not isinstance(scope, dict):
        return scope
    out = scope
    changed = False
    if isinstance(scope.get("rule_lines"), list):
        kept = [
            line for line in scope["rule_lines"]
            if not (isinstance(line, dict)
                    and (_str(line.get("rule_id")) in hidden_ids or _str(line.get("policy_id")) in hidden_ids))
        ]
        if len(kept) != len(scope["rule_lines"]):
            out = {**out, "rule_lines": kept}
            changed = True
    if isinstance(scope.get("prefills"), list):
        cleaned_prefills = []
        prefill_changed = False
        for prefill in scope["prefills"]:
            if isinstance(prefill, dict) and _str(prefill.get("rule_id")) in hidden_ids:
                cleaned_prefills.append({k: v for k, v in prefill.items() if k not in ("rule_id", "line", "line_id")})
                prefill_changed = True
            else:
                cleaned_prefills.append(prefill)
        if prefill_changed:
            out = {**out, "prefills": cleaned_prefills}
            changed = True
    if clear_who and out.get("who"):
        out = {**out, "who": []}
        changed = True
    return out if changed else scope


def _redact_fix_actions(cause, hidden_ids, *, all_hidden=False):
    fixes = cause.get("fixes")
    action = cause.get("action")
    if not isinstance(fixes, list) and not isinstance(action, dict):
        return action, fixes, False

    def project_fix(fix):
        if not isinstance(fix, dict):
            return fix
        scope = _redact_scope(fix.get("scope"), hidden_ids, clear_who=all_hidden)
        if scope is not fix.get("scope"):
            return {**fix, "scope": scope}
        return fix

    def drop_open_line(fix):
        if not isinstance(fix, dict) or fix.get("kind") != "open_line" or not all_hidden:
            return False
        scope = fix.get("scope")
        return not (isinstance(scope, dict) and scope.get("rule_lines"))

    new_fixes = fixes
    changed = False
    if isinstance(fixes, list):
        projected = [project_fix(fix) for fix in fixes]
        filtered = [fix for fix in projected if not drop_open_line(fix)]
        if filtered != fixes:
            new_fixes = filtered
            changed = True

    new_action = action
    if isinstance(action, dict):
        projected_action = project_fix(action)
        if drop_open_line(projected_action):
            if isinstance(new_fixes, list) and new_fixes:
                new_action = new_fixes[0]
            else:
                new_action = {**projected_action, "kind": "clash", "available": True, "unavailable_reason": None}
                if isinstance(new_fixes, list) and not new_fixes:
                    new_fixes = [new_action]
            changed = True
        elif projected_action is not action:
            new_action = projected_action
            changed = True

    return new_action, new_fixes, changed


def _harvest_finding_names(findings, hidden_ids, names):
    for row in _seq(findings):
        if not isinstance(row, dict):
            continue
        rid = _str(row.get("rule_id")) or _str(row.get("policy_id"))
        if rid in hidden_ids:
            for field in ("rule_name", "policy_name"):
                if val := _str(row.get(field)):
                    names.add(val)
        detail = row.get("detail")
        if isinstance(detail, dict):
            if rid in hidden_ids:
                for field in ("rule_name", "policy_name"):
                    if val := _str(detail.get(field)):
                        names.add(val)
            for line in _seq(detail.get("rule_lines")):
                if isinstance(line, dict) and (_str(line.get("rule_id")) in hidden_ids
                                               or _str(line.get("policy_id")) in hidden_ids):
                    for field in ("name", "rule_name", "policy_name"):
                        if val := _str(line.get(field)):
                            names.add(val)
            _harvest_finding_names(detail.get("derived_findings"), hidden_ids, names)


def _harvest_cause_names(cause, hidden_ids, names):
    if not isinstance(cause, dict):
        return
    if _str(cause.get("rule_id")) in hidden_ids or _str(cause.get("policy_id")) in hidden_ids:
        for field in ("rule_name", "policy_name"):
            if val := _str(cause.get(field)):
                names.add(val)
    for line in _seq(cause.get("rule_lines")):
        if isinstance(line, dict) and (_str(line.get("rule_id")) in hidden_ids
                                       or _str(line.get("policy_id")) in hidden_ids):
            for field in ("name", "rule_name", "policy_name"):
                if val := _str(line.get(field)):
                    names.add(val)
    for fix in (cause.get("action"), *_seq(cause.get("fixes"))):
        if isinstance(fix, dict) and isinstance(fix.get("scope"), dict):
            for line in _seq(fix["scope"].get("rule_lines")):
                if isinstance(line, dict) and (_str(line.get("rule_id")) in hidden_ids
                                               or _str(line.get("policy_id")) in hidden_ids):
                    for field in ("name", "rule_name", "policy_name"):
                        if val := _str(line.get(field)):
                            names.add(val)
    _harvest_finding_names(cause.get("evidence"), hidden_ids, names)


def _harvest_source_names(context, hidden_ids, names):
    if not isinstance(context, dict):
        return
    sources = context.get("sources")
    if not isinstance(sources, dict):
        return
    for key, source in sources.items():
        if _source_key_policy_id(key) in hidden_ids and isinstance(source, dict):
            for field in ("name", "rule_name", "policy_name"):
                if val := _str(source.get(field)):
                    names.add(val)


def _project_cause(cause, hidden, *, extra_tokens=()):
    if not isinstance(cause, dict) or not hidden:
        return cause
    cause_ids = set()
    _collect_cause_ids([cause], cause_ids)
    hidden_ids = cause_ids & hidden.keys()
    if not hidden_ids:
        return cause

    evidence = cause.get("evidence")
    codes = {
        code
        for row in _seq(evidence)
        if isinstance(row, dict) and (code := _str(row.get("code"))) in CROSS_DEPARTMENT_CODES
    }
    first_def = hidden[next(iter(hidden_ids))][2]
    code_hint = "FORBIDDEN_TRANSITION" if codes == {"FORBIDDEN_TRANSITION"} else (
        next(iter(codes)) if len(codes) == 1 else None
    )
    label = _generic_label(code_hint, first_def)
    embedded_names = set()
    _harvest_cause_names(cause, hidden_ids, embedded_names)
    tokens = sorted(
        {
            *(hidden[pid][1] for pid in hidden_ids if hidden[pid][1]),
            *embedded_names,
            *(tok for tok in extra_tokens if isinstance(tok, str) and tok),
            *hidden_ids,
        },
        key=len,
        reverse=True,
    )
    has_unknown = any(hidden[pid][1] is None for pid in hidden_ids)

    raw_lines = cause.get("rule_lines")
    if isinstance(raw_lines, list):
        kept_lines = [
            line for line in raw_lines
            if not (isinstance(line, dict)
                    and (_str(line.get("rule_id")) in hidden_ids or _str(line.get("policy_id")) in hidden_ids))
        ]
        all_hidden = bool(raw_lines) and not kept_lines
    else:
        kept_lines = raw_lines
        all_hidden = _str(cause.get("rule_id")) in hidden_ids or bool(hidden_ids)

    projected = {**cause}
    if isinstance(raw_lines, list):
        projected["rule_lines"] = kept_lines
    if all_hidden and projected.get("who"):
        projected["who"] = []
    if isinstance(evidence, list):
        projected["evidence"] = [_project_finding(row, hidden) for row in evidence]
    if isinstance(projected.get("finding_keys"), list):
        projected["finding_keys"] = [_strip_hidden_issue_key(key, hidden_ids) for key in projected["finding_keys"]]
    if isinstance(projected.get("session_findings"), dict):
        projected["session_findings"] = {
            sid: _strip_hidden_issue_key(key, hidden_ids)
            for sid, key in projected["session_findings"].items()
        }
    new_action, new_fixes, actions_changed = _redact_fix_actions(projected, hidden_ids, all_hidden=all_hidden)
    if actions_changed:
        if new_action is not None:
            projected["action"] = new_action
        if new_fixes is not None:
            projected["fixes"] = new_fixes
    for field in ("sentence", "meta", "detail_line", "reason"):
        if field in projected and projected[field] is not None:
            projected[field] = _replace_tokens(projected[field], tokens, label)
    if all_hidden and has_unknown:
        meta_val = projected.get("meta")
        if isinstance(meta_val, str) and label not in meta_val:
            projected["meta"] = f"{meta_val.split(' · ', 1)[0]} · {label}" if " · " in meta_val else label
        for field in ("sentence", "reason"):
            val = projected.get(field)
            if isinstance(val, str) and label not in val and "another department" not in val:
                projected[field] = generic_message(code_hint or "MIN_REST")
    for field in ("rule_name", "policy_name"):
        if field in projected and projected[field] is not None:
            projected[field] = label if (all_hidden or _str(cause.get("rule_id")) in hidden_ids) else _replace_tokens(
                projected[field], tokens, label
            )
    if _str(projected.get("rule_id")) in hidden_ids or _str(projected.get("policy_id")) in hidden_ids:
        for field in ("rule_id", "policy_id", "line_id", "line", "slot", "policy_revision", "rule_version"):
            if field in projected:
                projected[field] = None
    if isinstance(projected.get("rule_ids"), list):
        projected["rule_ids"] = [rid for rid in projected["rule_ids"] if _str(rid) not in hidden_ids]
    return projected


def _redact_source_context(context, hidden):
    if not isinstance(context, dict) or not hidden:
        return context
    sources = context.get("sources")
    if not isinstance(sources, dict):
        return context
    projected = {}
    changed = False
    for key, source in sources.items():
        policy_id = _source_key_policy_id(key)
        if policy_id in hidden:
            changed = True
            continue
        projected[key] = source
    return {**context, "sources": projected} if changed else context


def _redact_score(score, hidden, *, extra_tokens=()):
    if not isinstance(score, dict) or not hidden:
        return score
    tokens = sorted(
        {
            *(info[1] for info in hidden.values() if info[1]),
            *(tok for tok in extra_tokens if isinstance(tok, str) and tok),
            *hidden.keys(),
        },
        key=len,
        reverse=True,
    )
    has_unknown = any(info[1] is None for info in hidden.values())
    gate = score.get("gate")
    gate_code = _str(gate.get("code")) if isinstance(gate, dict) else None
    fallback_def = next(iter(hidden.values()))[2]
    label = _generic_label(gate_code if gate_code in CROSS_DEPARTMENT_CODES else None, fallback_def)
    out = score
    changed = False

    if isinstance(gate, dict):
        msg = gate.get("message")
        gate_rid = _str(gate.get("rule_id"))
        if isinstance(msg, str) and (
            any(tok and tok in msg for tok in tokens)
            or (gate_code in CROSS_DEPARTMENT_CODES and (has_unknown or gate_rid in hidden))
        ):
            new_msg = (generic_message(gate_code) if gate_code in CROSS_DEPARTMENT_CODES
                       else _replace_tokens(msg, tokens, label))
            out = {**out, "gate": {**gate, "message": new_msg}}
            changed = True

    def project_score_row(row):
        if not isinstance(row, dict):
            return row
        rid = _str(row.get("rule_id"))
        rsid = _str(row.get("rule_source_id"))
        text = row.get("text")
        is_hidden = rid in hidden or rsid in hidden
        has_token = isinstance(text, str) and any(tok and tok in text for tok in tokens)
        if not is_hidden and not has_token:
            return row
        projected = dict(row)
        if is_hidden:
            for field in ("rule_id", "rule_source_id", "line_id", "line", "slot"):
                if field in projected:
                    projected[field] = None
        matched = hidden[rid] if rid in hidden else (hidden[rsid] if rsid in hidden else None)
        row_label = _generic_label(
            gate_code if row.get("component") == "gate" and gate_code in CROSS_DEPARTMENT_CODES else None,
            matched[2] if matched is not None else fallback_def,
        )
        if has_token:
            projected["text"] = _replace_tokens(text, tokens, row_label)
        elif is_hidden and isinstance(text, str) and (matched is None or matched[1] is None):
            if row.get("component") == "gate" and score.get("score") is not None:
                projected["text"] = (
                    f"Capped at {score['score']}: not publishable until the rota check errors are fixed ({row_label})"
                )
            else:
                projected["text"] = row_label
        return projected

    for key in ("contributions", "why"):
        rows = score.get(key)
        if isinstance(rows, list):
            projected_rows = [project_score_row(row) for row in rows]
            if any(a is not b for a, b in zip(projected_rows, rows)):
                out = {**out, key: projected_rows}
                changed = True

    people = score.get("people")
    if isinstance(people, dict):
        new_people = {}
        people_changed = False
        for pid, entry in people.items():
            if isinstance(entry, dict) and isinstance(entry.get("issues"), list):
                new_issues = []
                issues_changed = False
                for issue in entry["issues"]:
                    if isinstance(issue, dict) and isinstance(issue.get("text"), str):
                        replaced = _replace_tokens(issue["text"], tokens, label)
                        if (replaced == issue["text"] and has_unknown and gate_code in CROSS_DEPARTMENT_CODES
                                and "Capped at " in replaced):
                            replaced = re.sub(r"\([^()]*\)\s*$", f"({label})", replaced)
                        if replaced != issue["text"]:
                            new_issues.append({**issue, "text": replaced})
                            issues_changed = True
                            continue
                    new_issues.append(issue)
                if issues_changed:
                    new_people[pid] = {**entry, "issues": new_issues}
                    people_changed = True
                    continue
            new_people[pid] = entry
        if people_changed:
            out = {**out, "people": new_people}
            changed = True

    weights = score.get("rule_weights")
    if isinstance(weights, list):
        kept = [row for row in weights if not (isinstance(row, dict) and _str(row.get("rule_id")) in hidden)]
        if len(kept) != len(weights):
            out = {**out, "rule_weights": kept}
            changed = True

    return out if changed else score


def _project_patch_value(node, hidden, tokens, label):
    if isinstance(node, str):
        stripped = _strip_hidden_issue_key(node, hidden)
        return _replace_tokens(stripped, tokens, label)
    if isinstance(node, list):
        projected = [
            _project_patch_value(item, hidden, tokens, label) for item in node
        ]
        changed = any(a is not b for a, b in zip(projected, node, strict=True))
        return projected if changed else node
    if not isinstance(node, dict):
        return node
    out = node
    changed = False
    for key, value in node.items():
        if key in ("rule_id", "policy_id") and _str(value) in hidden:
            if out is node:
                out = dict(node)
            out[key] = None
            changed = True
            continue
        projected = _project_patch_value(value, hidden, tokens, label)
        if projected is not value:
            if out is node:
                out = dict(node)
            out[key] = projected
            changed = True
    return out if changed else node


def _project_fix_list_delta(node, hidden, *, extra_tokens=()):
    if not isinstance(node, dict) or not hidden:
        return node
    out = node
    changed = False
    if isinstance(node.get("causes"), list):
        causes = [
            _project_cause(cause, hidden, extra_tokens=extra_tokens)
            for cause in node["causes"]
        ]
        if any(a is not b for a, b in zip(causes, node["causes"], strict=True)):
            out = {**out, "causes": causes}
            changed = True
    if isinstance(node.get("patches"), dict) and node["patches"]:
        tokens = sorted(
            {
                *(info[1] for info in hidden.values() if info[1]),
                *(tok for tok in extra_tokens if isinstance(tok, str) and tok),
                *hidden.keys(),
            },
            key=len,
            reverse=True,
        )
        fallback_def = next(iter(hidden.values()))[2]
        label = _generic_label(None, fallback_def)
        projected_patches = {
            cid: _project_patch_value(patch, hidden, tokens, label)
            for cid, patch in node["patches"].items()
        }
        if any(
            projected_patches[cid] is not node["patches"][cid]
            for cid in node["patches"]
        ):
            out = {**out, "patches": projected_patches}
            changed = True
    has_foreign = any(
        info[0] not in (None, "__unknown__") for info in hidden.values()
    )
    if (changed or has_foreign) and ("base" in out or "rows" in out):
        # Redacted readers must fail closed to actor-redacted view=lean.
        out = {**out, "base": None, "reread_required": True}
        changed = True
    return out if changed else node


def _project_validation_with_hidden(validation, hidden):
    if not isinstance(validation, dict) or not hidden:
        return validation
    extra_names = set()
    _harvest_finding_names(validation.get("findings"), hidden, extra_names)
    _harvest_finding_names(validation.get("change_findings"), hidden, extra_names)
    _harvest_source_names(validation.get("fix_list_context"), hidden, extra_names)
    out = validation
    changed = False
    if any(key in out for key in INTERNAL_CHECK_KEYS):
        out = {k: v for k, v in out.items() if k not in INTERNAL_CHECK_KEYS}
        changed = True
    if isinstance(validation.get("findings"), list):
        findings = [_project_finding(row, hidden) for row in validation["findings"]]
        if any(a is not b for a, b in zip(findings, validation["findings"])):
            out = {**out, "findings": findings}
            changed = True
    if isinstance(validation.get("change_findings"), list):
        change_findings = [_project_finding(row, hidden) for row in validation["change_findings"]]
        if any(a is not b for a, b in zip(change_findings, validation["change_findings"])):
            out = {**out, "change_findings": change_findings}
            changed = True
    if isinstance(validation.get("score"), dict):
        score = _redact_score(validation["score"], hidden, extra_tokens=extra_names)
        if score is not validation["score"]:
            out = {**out, "score": score}
            changed = True
    if "fix_list_context" in validation:
        context = _redact_source_context(validation["fix_list_context"], hidden)
        if context is not validation["fix_list_context"]:
            out = {**out, "fix_list_context": context}
            changed = True
    for key in ("fix_list", "fix_list_delta"):
        node = validation.get(key)
        if key == "fix_list_delta":
            projected = _project_fix_list_delta(node, hidden, extra_tokens=extra_names)
            if projected is not node:
                out = {**out, key: projected}
                changed = True
        elif isinstance(node, dict) and isinstance(node.get("causes"), list):
            causes = [_project_cause(cause, hidden, extra_tokens=extra_names) for cause in node["causes"]]
            if any(a is not b for a, b in zip(causes, node["causes"])):
                out = {**out, key: {**node, "causes": causes}}
                changed = True
    return out if changed else validation


def _project_cause_summary_with_hidden(summary, hidden):
    if not isinstance(summary, dict) or not hidden:
        return summary
    out = summary
    changed = False

    def redact_ref(row):
        if not isinstance(row, dict):
            return row
        rid = _str(row.get("rule_id"))
        raw_code = row.get("code")
        code = _str(raw_code)
        if rid in hidden and (raw_code is None or code in CROSS_DEPARTMENT_CODES):
            projected = {**row, "rule_id": None}
            if code in CROSS_DEPARTMENT_CODES:
                generic = generic_message(code)
                label = _generic_label(code, hidden[rid][2])
                if "message" in projected:
                    projected["message"] = generic
                if "reason" in projected:
                    projected["reason"] = generic
                for field in ("rule_name", "policy_name"):
                    if field in projected:
                        projected[field] = label
                if isinstance(projected.get("detail"), dict):
                    projected["detail"] = {
                        k: v for k, v in projected["detail"].items() if k not in _REDACTED_DETAIL_KEYS
                    }
            for field in ("rule_version", "line", "line_id", "slot"):
                if field in projected:
                    projected[field] = None
            for field in ("key", "issue_key"):
                if field in projected:
                    projected[field] = _strip_hidden_issue_key(projected[field], hidden)
            if isinstance(projected.get("fix_hints"), list):
                projected["fix_hints"] = _redact_fix_hints(projected["fix_hints"], hidden)
            return projected
        return row

    for key in ("findings", "observations"):
        rows = summary.get(key)
        if isinstance(rows, list):
            projected_rows = [redact_ref(row) for row in rows]
            if any(a is not b for a, b in zip(projected_rows, rows)):
                out = {**out, key: projected_rows}
                changed = True

    tasks = summary.get("repair_tasks")
    if isinstance(tasks, list):
        new_tasks = []
        tasks_changed = False
        for task in tasks:
            if isinstance(task, dict) and isinstance(task.get("finding_keys"), list):
                stripped = [_strip_hidden_issue_key(k, hidden) for k in task["finding_keys"]]
                if stripped != task["finding_keys"]:
                    new_tasks.append({**task, "finding_keys": stripped})
                    tasks_changed = True
                    continue
            new_tasks.append(task)
        if tasks_changed:
            out = {**out, "repair_tasks": new_tasks}
            changed = True

    groups = summary.get("cause_groups")
    if isinstance(groups, list):
        new_groups = []
        groups_changed = False
        for group in groups:
            if not isinstance(group, dict):
                new_groups.append(group)
                continue
            g_out = group
            g_changed = False
            if isinstance(group.get("rule_ids"), list):
                kept = [rid for rid in group["rule_ids"] if _str(rid) not in hidden]
                if len(kept) != len(group["rule_ids"]):
                    g_out = {**g_out, "rule_ids": kept}
                    g_changed = True
            if isinstance(group.get("finding_keys"), list):
                stripped = [_strip_hidden_issue_key(k, hidden) for k in group["finding_keys"]]
                if stripped != group["finding_keys"]:
                    g_out = {**g_out, "finding_keys": stripped}
                    g_changed = True
            if isinstance(group.get("fix_hints"), list):
                hints = _redact_fix_hints(group["fix_hints"], hidden)
                if hints is not group["fix_hints"]:
                    g_out = {**g_out, "fix_hints": hints}
                    g_changed = True
            new_groups.append(g_out)
            groups_changed |= g_changed
        if groups_changed:
            out = {**out, "cause_groups": new_groups}
            changed = True

    extra_names = set()
    _harvest_finding_names(summary.get("findings"), hidden, extra_names)
    _harvest_finding_names(summary.get("observations"), hidden, extra_names)
    if isinstance(summary.get("fix_list"), dict):
        for cause in _seq(summary["fix_list"].get("causes")):
            _harvest_cause_names(cause, hidden, extra_names)

    if isinstance(summary.get("score"), dict):
        score = _redact_score(summary["score"], hidden, extra_tokens=extra_names)
        if score is not summary["score"]:
            out = {**out, "score": score}
            changed = True

    fix = summary.get("fix_list")
    if isinstance(fix, dict) and isinstance(fix.get("causes"), list):
        causes = [_project_cause(cause, hidden, extra_tokens=extra_names) for cause in fix["causes"]]
        if any(a is not b for a, b in zip(causes, fix["causes"])):
            out = {**out, "fix_list": {**fix, "causes": causes}}
            changed = True

    return out if changed else summary


def _map_list(rows, fn):
    projected = [fn(row) for row in rows]
    return projected if any(a is not b for a, b in zip(projected, rows)) else rows


def _hidden_tokens(hidden):
    return sorted(
        {*(info[1] for info in hidden.values() if info[1]), *hidden.keys()},
        key=len,
        reverse=True,
    )


def _project_candidates_with_hidden(candidates, hidden):
    if not isinstance(candidates, list) or not candidates or not hidden:
        return candidates
    base_tokens = _hidden_tokens(hidden)

    def project_row(row):
        if not isinstance(row, dict) or not isinstance(row.get("findings"), list):
            return row
        raw_findings = row["findings"]
        projected = _map_list(raw_findings, lambda f: _project_finding(f, hidden))
        if projected is raw_findings:
            return row
        updated = {**row, "findings": projected}
        if isinstance(updated.get("reason_short"), str):
            row_names = set()
            _harvest_finding_names(raw_findings, hidden, row_names)
            row_tokens = (
                sorted({*base_tokens, *row_names}, key=len, reverse=True)
                if row_names else base_tokens
            )
            first_code = next(
                (
                    code
                    for f in raw_findings
                    if isinstance(f, dict)
                    and (_str(f.get("rule_id")) in hidden or _str(f.get("policy_id")) in hidden)
                    and (code := _str(f.get("code"))) in CROSS_DEPARTMENT_CODES
                ),
                None,
            )
            label = _generic_label(first_code)
            replaced = _replace_tokens(updated["reason_short"], row_tokens, label)
            if replaced == updated["reason_short"] and any(
                hidden[rid][1] is None
                for f in raw_findings
                if isinstance(f, dict) and (rid := (_str(f.get("rule_id")) or _str(f.get("policy_id")))) in hidden
            ):
                replaced = label
            updated["reason_short"] = replaced
        return updated

    return _map_list(candidates, project_row)


def _project_sessions_with_hidden(sessions, hidden):
    if not isinstance(sessions, list) or not sessions or not hidden:
        return sessions

    def project_row(row):
        if not isinstance(row, dict) or not isinstance(row.get("findings"), list):
            return row
        projected = _map_list(row["findings"], lambda f: _project_finding(f, hidden))
        return {**row, "findings": projected} if projected is not row["findings"] else row

    def project_session(session):
        if not isinstance(session, dict) or not isinstance(session.get("rows"), list):
            return session
        projected = _map_list(session["rows"], project_row)
        return {**session, "rows": projected} if projected is not session["rows"] else session

    return _map_list(sessions, project_session)


def redact_findings(db, actor, findings, *, cache=None, policies=None):
    """Project a list of findings in one batched policy lookup."""
    if not isinstance(findings, list) or not findings:
        return findings
    ids = set()
    _collect_finding_ids(findings, ids)
    hidden = _hidden_policies(db, actor, ids, cache=cache, policies=policies)
    return _map_list(findings, lambda row: _project_finding(row, hidden)) if hidden else findings


def _strip_internal_check_keys(validation):
    if not isinstance(validation, dict):
        return validation
    if any(key in INTERNAL_CHECK_KEYS or (isinstance(key, str) and key.startswith('_')) for key in validation):
        return {k: v for k, v in validation.items()
                if k not in INTERNAL_CHECK_KEYS and not (isinstance(k, str) and k.startswith('_'))}
    return validation


def redact_validation(db, actor, validation, *, cache=None, policies=None):
    """Project a validation payload without mutating stored evidence."""
    if not isinstance(validation, dict):
        return validation
    ids = set()
    _collect_validation_ids(validation, ids)
    hidden = _hidden_policies(db, actor, ids, cache=cache, policies=policies)
    projected = _project_validation_with_hidden(validation, hidden) if hidden else validation
    return _strip_internal_check_keys(projected)


def redact_fix_list(db, actor, fix_list, *, cache=None, policies=None):
    """Project a Fix-list payload without changing cause IDs or safety flags."""
    if not isinstance(fix_list, dict) or not isinstance(fix_list.get("causes"), list):
        return fix_list
    ids = set()
    _collect_cause_ids(fix_list["causes"], ids)
    hidden = _hidden_policies(db, actor, ids, cache=cache, policies=policies)
    if not hidden:
        return fix_list
    causes = _map_list(fix_list["causes"], lambda cause: _project_cause(cause, hidden))
    return {**fix_list, "causes": causes} if causes is not fix_list["causes"] else fix_list


def redact_fix_list_delta(db, actor, delta, *, cache=None, policies=None):
    """Project a compact Fix-list delta payload, including changed-cause patches."""
    if not isinstance(delta, dict):
        return delta
    ids = set()
    _collect_cause_ids(delta.get("causes"), ids)
    if isinstance(delta.get("patches"), dict):
        _collect_patch_ids(delta["patches"], ids)
    if not ids:
        return delta
    hidden = _hidden_policies(db, actor, ids, cache=cache, policies=policies)
    return _project_fix_list_delta(delta, hidden) if hidden else delta


def redact_cause_summary(db, actor, summary, *, cache=None, policies=None):
    """Project a cause-summary or full rota-summary payload in one batched query."""
    if not isinstance(summary, dict):
        return summary
    ids = set()
    _collect_cause_summary_ids(summary, ids)
    hidden = _hidden_policies(db, actor, ids, cache=cache, policies=policies)
    return _project_cause_summary_with_hidden(summary, hidden) if hidden else summary


redact_summary = redact_cause_summary


def redact_candidates(db, actor, candidates, *, cache=None, policies=None):
    """Batch-redact findings across all staffing candidates in a single DB query."""
    if not isinstance(candidates, list) or not candidates:
        return candidates
    ids = set()
    for row in candidates:
        if isinstance(row, dict):
            _collect_finding_ids(row.get("findings"), ids)
    hidden = _hidden_policies(db, actor, ids, cache=cache, policies=policies)
    return _project_candidates_with_hidden(candidates, hidden) if hidden else candidates


def redact_why(db, actor, result, *, cache=None, policies=None):
    """Batch-redact all findings across a planner Why response in one DB query."""
    if not isinstance(result, dict) or not isinstance(result.get("sessions"), list):
        return result
    ids = set()
    for session in result["sessions"]:
        if isinstance(session, dict):
            for row in _seq(session.get("rows")):
                if isinstance(row, dict):
                    _collect_finding_ids(row.get("findings"), ids)
    hidden = _hidden_policies(db, actor, ids, cache=cache, policies=policies)
    if not hidden:
        return result
    sessions = _project_sessions_with_hidden(result["sessions"], hidden)
    return {**result, "sessions": sessions} if sessions is not result["sessions"] else result


def _collect_result_ids(result, ids):
    if not isinstance(result, dict):
        return
    _collect_validation_ids(result, ids)
    for key in ("validation", "original_validation"):
        _collect_validation_ids(result.get(key), ids)
    for key in ("workspace", "approval_detail"):
        nested = result.get(key)
        if isinstance(nested, dict):
            _collect_validation_ids(nested.get("validation"), ids)
            _collect_validation_ids(nested.get("original_validation"), ids)
    issues = result.get("issues")
    if isinstance(issues, dict):
        _collect_finding_ids(issues.get("added"), ids)
        for key in _seq(issues.get("removed")):
            if pid := _issue_key_rule_id(key):
                ids.add(pid)
    delta = result.get("delta")
    if isinstance(delta, dict) and isinstance(delta.get("findings"), dict):
        _collect_finding_ids(delta["findings"].get("items"), ids)
    if isinstance(result.get("stopping"), list):
        _collect_finding_ids(result["stopping"], ids)
    for key in ("changes", "candidates"):
        if isinstance(result.get(key), list):
            for row in result[key]:
                if isinstance(row, dict):
                    _collect_finding_ids(row.get("findings"), ids)
    if isinstance(result.get("change"), dict):
        _collect_finding_ids(result["change"].get("findings"), ids)
    if isinstance(result.get("sessions"), list):
        for session in result["sessions"]:
            if isinstance(session, dict) and isinstance(session.get("rows"), list):
                for row in session["rows"]:
                    if isinstance(row, dict):
                        _collect_finding_ids(row.get("findings"), ids)
    error = result.get("error")
    if isinstance(error, dict) and isinstance(error.get("details"), dict):
        _collect_result_ids(error["details"], ids)
    for key in ("job", "result", "result_summary"):
        if isinstance(result.get(key), dict):
            _collect_result_ids(result[key], ids)
    for key in ("results", "items", "rows"):
        if isinstance(result.get(key), list):
            for item in result[key]:
                if isinstance(item, dict):
                    _collect_result_ids(item, ids)


def _project_result_with_hidden(result, hidden):
    if not isinstance(result, dict) or not hidden:
        return result
    out = _project_validation_with_hidden(result, hidden)
    for key in ("validation", "original_validation"):
        if isinstance(out.get(key), dict):
            projected = _project_validation_with_hidden(out[key], hidden)
            if projected is not out[key]:
                out = {**out, key: projected}
    for key in ("workspace", "approval_detail"):
        nested = out.get(key)
        if isinstance(nested, dict):
            n_out = nested
            for vkey in ("validation", "original_validation"):
                if isinstance(n_out.get(vkey), dict):
                    projected = _project_validation_with_hidden(n_out[vkey], hidden)
                    if projected is not n_out[vkey]:
                        n_out = {**n_out, vkey: projected}
            if n_out is not nested:
                out = {**out, key: n_out}
    issues = out.get("issues")
    if isinstance(issues, dict):
        i_out = issues
        if isinstance(issues.get("added"), list):
            added = _map_list(issues["added"], lambda row: _project_finding(row, hidden))
            if added is not issues["added"]:
                i_out = {**i_out, "added": added}
        if isinstance(issues.get("removed"), list):
            removed = [_strip_hidden_issue_key(key, hidden) for key in issues["removed"]]
            if removed != issues["removed"]:
                i_out = {**i_out, "removed": removed}
        if i_out is not issues:
            out = {**out, "issues": i_out}
    delta = out.get("delta")
    if isinstance(delta, dict) and isinstance(delta.get("findings"), dict) and isinstance(delta["findings"].get("items"), list):
        items = _map_list(delta["findings"]["items"], lambda row: _project_finding(row, hidden))
        if items is not delta["findings"]["items"]:
            out = {**out, "delta": {**delta, "findings": {**delta["findings"], "items": items}}}
    if isinstance(out.get("stopping"), list):
        stopping = _map_list(out["stopping"], lambda row: _project_finding(row, hidden))
        if stopping is not out["stopping"]:
            out = {**out, "stopping": stopping}
    if isinstance(out.get("changes"), list):
        def project_change(change):
            if not isinstance(change, dict) or not isinstance(change.get("findings"), list):
                return change
            findings = _map_list(change["findings"], lambda row: _project_finding(row, hidden))
            return {**change, "findings": findings} if findings is not change["findings"] else change
        changes = _map_list(out["changes"], project_change)
        if changes is not out["changes"]:
            out = {**out, "changes": changes}
    if isinstance(out.get("change"), dict) and isinstance(out["change"].get("findings"), list):
        findings = _map_list(out["change"]["findings"], lambda row: _project_finding(row, hidden))
        if findings is not out["change"]["findings"]:
            out = {**out, "change": {**out["change"], "findings": findings}}
    if isinstance(out.get("candidates"), list):
        candidates = _project_candidates_with_hidden(out["candidates"], hidden)
        if candidates is not out["candidates"]:
            out = {**out, "candidates": candidates}
    if isinstance(out.get("sessions"), list):
        sessions = _project_sessions_with_hidden(out["sessions"], hidden)
        if sessions is not out["sessions"]:
            out = {**out, "sessions": sessions}
    error = out.get("error")
    if isinstance(error, dict) and isinstance(error.get("details"), dict):
        projected_details = _project_result_with_hidden(error["details"], hidden)
        if projected_details is not error["details"]:
            out = {**out, "error": {**error, "details": projected_details}}
    for key in ("job", "result", "result_summary"):
        if isinstance(out.get(key), dict):
            projected = _project_result_with_hidden(out[key], hidden)
            if projected is not out[key]:
                out = {**out, key: projected}
    for key in ("results", "items", "rows"):
        if isinstance(out.get(key), list):
            projected = _map_list(
                out[key],
                lambda item: _project_result_with_hidden(item, hidden) if isinstance(item, dict) else item,
            )
            if projected is not out[key]:
                out = {**out, key: projected}
    return out


def redact_result(db, actor, result, *, cache=None, policies=None):
    """Apply cross-department finding redaction across any command or API envelope in one DB lookup."""
    if not isinstance(result, dict) or not _RESULT_PROBE_KEYS.intersection(result):
        return result
    ids = set()
    _collect_result_ids(result, ids)
    hidden = _hidden_policies(db, actor, ids, cache=cache, policies=policies)
    return _project_result_with_hidden(result, hidden) if hidden else result
