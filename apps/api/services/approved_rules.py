"""Rules changed since a rota was submitted or approved, and rules in force that its check does not use.

Both are said to the person who can publish; neither stops them. A change that asks for a new approval makes the review
out of date (`reviews.inputs_match`), which has its own words, so it is not repeated here."""
import json

from sqlalchemy import func, select

from apps.api import models as m
from apps.api.auth import can_read_rules
from apps.api.input_changes import POLICY_INPUT_FIELDS
from apps.api.snapshots import domain_snapshot, policies_as_of
from packages.contracts import schemas as s
from packages.domain.conditions import active_rules, policy_rule_ids
from packages.domain.input_manifest import digest
from packages.domain.rule_map import adjusted_rules
from packages.domain.solver_rules import definition_issues


def _reviewed_at(db, workspace):
    """When the last person decided on this rota as it is: its approval, else its submission."""
    if workspace.status == 'approved':
        for model in (m.ReviewDecision, m.Approval):
            decided = db.scalar(select(func.max(model.created_at)).where(
                model.workspace_id == workspace.id, model.content_revision == workspace.content_revision))
            if decided:
                return decided
    return workspace.submitted_at


def _readable(policies):
    return [row for row in policies if isinstance(row.get('definition'), dict) and isinstance(row['definition'].get('rule'), dict)
            and type(row.get('revision')) is int and all(isinstance(row.get(field), str) for field in ('id', 'name', 'starts_on'))]


def _supported(row):
    """Whether this release knows the rule: a later release's kind or setting cannot be compared with a check."""
    return not any(issue['code'] in ('UNSUPPORTED_SOLVER_RULE', 'INVALID_RULE_DEFINITION')
                   for issue in definition_issues(row['definition'], historical=True, defer_goals=True))


def _in_force(policies, workspace):
    """The department's rules that reach this rota's days: not another rota's own rule."""
    first, last = workspace.starts_on.isoformat(), workspace.ends_on.isoformat()
    return {row['id']: row for row in policies
            if row['definition'].get('workspace_id') in (None, workspace.id) and row.get('active', True)
            and str(row['starts_on']) < last and (not row.get('ends_on') or first < str(row['ends_on']))}


def _content(row):
    return json.dumps([row.get(field) for field in POLICY_INPUT_FIELDS], sort_keys=True, default=str)


def _catalogue_entry(row):
    entry = row['definition']['rule'].get('id')
    return entry if isinstance(entry, str) else None


def _earlier_versions(row):
    """What a new version stands in for: the rule it replaces, or those it merges."""
    definition = row.get('definition') if isinstance(row, dict) else None
    if not isinstance(definition, dict):
        return set()
    merged = definition.get('merged_ids')
    return {ident for ident in (definition.get('replaces_id'), *(merged if isinstance(merged, list) else ())) if isinstance(ident, str)}


def _recorded_rules(db, workspace):
    """The rules the stored check used, as it recorded them (`rota_summary.fix_list_context`); not the whole check. Personal
    facts stand in the same list and are no rules. None when the list is missing or not as a check writes it."""
    sources = db.scalar(select(m.Workspace.validation['fix_list_context']['sources']).where(m.Workspace.id == workspace.id))
    if not isinstance(sources, dict):
        return None
    used = set()
    for key, source in sources.items():
        try:
            ident, _line, _slot = json.loads(key)
        except (TypeError, ValueError):
            return None
        if (not isinstance(ident, str) or not isinstance(source, dict) or not isinstance(source.get('kind'), str)
                or source.get('source_kind') not in ('policy', 'fact')):
            return None
        if source['source_kind'] == 'policy':
            used.add(ident)
    return used


def _switched_off(workspace, today):
    """The rules this rota does without on purpose: a decision of its review, not something its check misses."""
    entries = [entry for entry in workspace.rule_adjustments or [] if entry['mode'] == 'off' and entry['policy_id'] in today]
    return {entry['policy_id'] for entry in entries if adjusted_rules(today[entry['policy_id']], entries) is None}


def _exist(db, idents):
    return not idents or db.scalar(select(func.count()).select_from(m.Policy).where(m.Policy.id.in_(idents))) == len(idents)


def used_rules(policies):
    """The rules a check's policies stand for, also where the check reads a copy of one."""
    return {ident for policy in policies for ident in policy_rule_ids(policy)}


def compare(db, workspace, *, checked=None):
    """{'state', 'changed': [...], 'not_checked': [...]} for a submitted or approved rota. `checked`: the rules of a check just
    made; without them, the rules of the stored check, and of the check Publish would make where that leaves a question.

    `state` is 'unknown' unless the time of the review is known, this release knows every rule in force then and now, and
    the stored list is whole: well formed, each rule in it exists, and no unchanged rule the check uses is missing from it.
    A rule in it can be in force neither then nor now: a draft keeps a rule that was retired after the draft was made."""
    since, department = _reviewed_at(db, workspace), [workspace.department_id]
    now_rows = policies_as_of(db, None, m.now(), department_ids=department)
    then_rows = policies_as_of(db, None, since, department_ids=department) if since else now_rows
    today, then = (_in_force(_readable(rows), workspace) for rows in (now_rows, then_rows))
    known = (since is not None and all(len(_readable(rows)) == len(rows) for rows in (now_rows, then_rows))
             and all(map(_supported, [*today.values(), *(row for ident, row in then.items() if row != today.get(ident))])))
    off = _switched_off(workspace, today) if known else set()
    if checked is None:
        checked = _recorded_rules(db, workspace)
        known = known and checked is not None and _exist(db, checked - today.keys() - then.keys())
        if known and (unlisted := today.keys() - checked - off):
            # Only the rules: no duty, colleague's rota or fairness history is read for them.
            inputs = domain_snapshot(db, workspace, own_shifts=[], include_external=False,
                                     include_fairness=False, include_objectives=False, include_manifest=False)
            checked, applied = used_rules(inputs['policies']), used_rules(active_rules(inputs['policies'], context=inputs))
            known = not any(ident in applied and ident in then and _content(today[ident]) == _content(then[ident]) for ident in unlisted)
        if not known:
            checked = today.keys()
    not_checked = [today[ident] for ident in today.keys() - checked - off]
    left_out = {row['id'] for row in not_checked}
    replaced, catalogue = set(), set()
    changed = []
    for ident, row in today.items():
        if ident in then and _content(row) == _content(then[ident]):
            continue
        entry = _catalogue_entry(row)
        before = ident in then or bool(_earlier_versions(row) & then.keys()) or bool(entry) and any(
            _catalogue_entry(old) == entry for old in then.values())
        replaced |= _earlier_versions(row)
        catalogue |= {entry} - {None}
        if ident not in left_out:
            changed.append({'id': ident, 'revision': row['revision'], 'name': row['name'], 'change': 'changed' if before else 'added'})
    changed += [{'id': ident, 'revision': row['revision'], 'name': row['name'], 'change': 'removed'} for ident, row in then.items()
                if ident not in today and ident not in replaced and _catalogue_entry(row) not in catalogue]
    order = {'changed': 0, 'added': 1, 'removed': 2}
    state = 'unknown' if not known else 'changed' if changed or not_checked else 'same'
    return {'state': state, 'changed': sorted(changed, key=lambda row: (order[row['change']], row['name'], row['id'])),
            'not_checked': sorted(({'id': row['id'], 'revision': row['revision'], 'name': row['name']} for row in not_checked),
                                  key=lambda row: (row['name'], row['id']))}


def _rule_receipt(row, policy=None, *, change=None, successors=()):
    """Safe, deterministic rule provenance for persisted approval receipts.

    The receipt deliberately contains identifiers and rule metadata only. It never copies
    names, people, conditions, or raw definitions into the audit payload.
    """
    policy = policy if isinstance(policy, dict) else {}
    definition = policy.get('definition') if isinstance(policy.get('definition'), dict) else {}
    scope = definition.get('scope') if isinstance(definition.get('scope'), dict) else {}
    predecessor_ids = sorted(_earlier_versions(policy))
    return {
        'id': row.get('id'),
        'version': policy.get('revision', row.get('revision')),
        'revision': policy.get('revision', row.get('revision')),
        'effective': {'starts_on': policy.get('starts_on'), 'ends_on': policy.get('ends_on')},
        'scope_digest': digest(scope),
        'predecessor_ids': predecessor_ids,
        'successor_ids': sorted(successors),
        'impact_summary': {
            'change': change or row.get('change'),
            'kind': policy.get('kind'),
            'severity': definition.get('severity'),
            'safety': bool(s.safety_rule(definition)) if definition else False,
        },
        # Source is a provenance class plus an opaque record ID. Raw free text is intentionally excluded.
        'source': {'kind': 'policy', 'id': policy.get('id', row.get('id'))},
    }


def evidence(db, workspace, found):
    """Build receipt metadata without changing the reader-facing comparison contract."""
    ids = {row['id'] for key in ('changed', 'not_checked') for row in found.get(key, []) if row.get('id')}
    policies = {row.id: {**row.__dict__, 'definition': row.definition, 'revision': row.revision,
                         'starts_on': row.starts_on.isoformat() if row.starts_on else None,
                         'ends_on': row.ends_on.isoformat() if row.ends_on else None, 'kind': row.kind,
                         'source': row.source} for row in db.scalars(select(m.Policy).where(
                             m.Policy.department_id == workspace.department_id, m.Policy.id.in_(ids or [''])))}
    all_rows = list(db.scalars(select(m.Policy).where(m.Policy.department_id == workspace.department_id)))
    successors = {ident: sorted(row.id for row in all_rows if ident in _earlier_versions({
        'definition': row.definition})) for ident in ids}
    rules = [_rule_receipt(row, policies.get(row.get('id')), successors=successors.get(row.get('id'), []))
             for key in ('changed', 'not_checked') for row in found.get(key, []) if row.get('id')]
    from apps.api.version import release_evidence
    return {'release': release_evidence(), 'rules': rules}


def recorded(found, *, receipt_evidence=None):
    """The comparison as a publication's reply, its receipt and the audit log keep it: which version of which rule. No names,
    as not every reader of the log may read rules, and a rule can carry a person's name."""
    result = {'state': found['state'], **{key: [{field: value for field, value in row.items() if field != 'name'} for row in found[key]]
                                        for key in ('changed', 'not_checked') if found[key]}}
    return {**result, 'evidence': receipt_evidence} if receipt_evidence else result


def for_reader(db, actor, workspace, *, outdated):
    """The comparison for someone who may publish this rota; None for anyone else, and for a rota that is out of date, which
    has its own words. Names only for those who may read rules."""
    if (workspace.status not in ('submitted', 'approved') or workspace.archived_at is not None or outdated
            or not actor.permits(*s.PERMISSIONS['workspace.publish'])):
        return None
    found = compare(db, workspace)
    if can_read_rules(actor):
        return found
    return {'state': found['state'], **{key: [{**row, 'id': None, 'revision': None, 'name': None} for row in found[key]]
                                        for key in ('changed', 'not_checked')}}
