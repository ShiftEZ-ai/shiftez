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
            and all(row.get(field) for field in ('id', 'revision', 'name', 'starts_on'))]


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


def _earlier_versions(row):
    """What a new version stands in for: the rule it replaces or merges, or its catalogue entry."""
    definition = row['definition']
    return {definition.get('replaces_id'), *(definition.get('merged_ids') or ())} - {None}


def _recorded_rules(db, workspace):
    """The rules the stored check used, as it recorded them (`rota_summary.fix_list_context`); not the whole check.
    None when it holds no list of them, or one that cannot be read."""
    sources = db.scalar(select(m.Workspace.validation['fix_list_context']['sources']).where(m.Workspace.id == workspace.id))
    if not isinstance(sources, dict):
        return None
    try:
        keys = [json.loads(key) for key in sources]
    except ValueError:
        return None
    if not all(isinstance(key, list) and key and isinstance(key[0], str) for key in keys):
        return None
    return {key[0] for key in keys}


def compare(db, workspace, *, checked=None):
    """{'state', 'changed': [...], 'not_checked': [...]} for a submitted or approved rota. `checked`: the rules of a check just
    made; without them, the rules of the stored check, and of the check Publish would make where that leaves a question.
    Without the time of the review, a readable version of each rule or the stored check's rules, or with a rule in force that
    this release does not know, `state` is 'unknown'."""
    since, department = _reviewed_at(db, workspace), [workspace.department_id]
    now_rows = policies_as_of(db, None, m.now(), department_ids=department)
    then_rows = policies_as_of(db, None, since, department_ids=department) if since else now_rows
    today, then = (_in_force(_readable(rows), workspace) for rows in (now_rows, then_rows))
    known = since is not None and all(len(_readable(rows)) == len(rows) for rows in (now_rows, then_rows))
    if checked is None:
        checked = _recorded_rules(db, workspace)
        if checked is None or not known or not all(_supported(today[ident]) for ident in today.keys() - checked):
            known, checked = False, today.keys()
        elif today.keys() - checked:
            # Only the rules: no duty, colleague's rota or fairness history is read for them.
            checked = {row['id'] for row in domain_snapshot(db, workspace, own_shifts=[], include_external=False,
                include_fairness=False, include_objectives=False, include_manifest=False)['policies']}
    not_checked = [today[ident] for ident in today.keys() - checked]
    left_out = {row['id'] for row in not_checked}
    replaced, catalogue = set(), set()
    changed = []
    for ident, row in today.items():
        if ident in then and _content(row) == _content(then[ident]):
            continue
        entry = row['definition']['rule'].get('id')
        before = ident in then or bool(_earlier_versions(row) & then.keys()) or bool(entry) and any(
            old['definition']['rule'].get('id') == entry for old in then.values())
        replaced |= _earlier_versions(row)
        catalogue |= {entry} - {None}
        if ident not in left_out:
            changed.append({'id': ident, 'revision': row['revision'], 'name': row['name'], 'change': 'changed' if before else 'added'})
    changed += [{'id': ident, 'revision': row['revision'], 'name': row['name'], 'change': 'removed'} for ident, row in then.items()
                if ident not in today and ident not in replaced and row['definition']['rule'].get('id') not in catalogue]
    order = {'changed': 0, 'added': 1, 'removed': 2}
    state = 'unknown' if not known else 'changed' if changed or not_checked else 'same'
    return {'state': state, 'changed': sorted(changed, key=lambda row: (order[row['change']], row['name'], row['id'])),
            'not_checked': sorted(({'id': row['id'], 'revision': row['revision'], 'name': row['name']} for row in not_checked),
                                  key=lambda row: (row['name'], row['id']))}


def recorded(found):
    """The comparison as a publication's reply, its receipt and the audit log keep it: which version of which rule. No names,
    as not every reader of the log may read rules, and a rule can carry a person's name."""
    return {'state': found['state'], **{key: [{field: value for field, value in row.items() if field != 'name'} for row in found[key]]
                                        for key in ('changed', 'not_checked') if found[key]}}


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
