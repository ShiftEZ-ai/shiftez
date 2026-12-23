"""What one edit changed in the Fix list: a small patch that rebuilds exactly the list a reload returns (issue 4305).

A page holds the lean list (`GET .../fix-list?view=lean`). The patch is the difference between two such lists, with a digest
of each: the page applies it only to the list it was made for, and shows the result only when that has the digest of the
list a reload returns. Anything else is read again. apps/web/src/fix_delta.ts is the other half of `patched` and
`list_digest`.
"""
from bisect import bisect_left
import hashlib
import json


MAX_PATCH_ROWS = 64
MAX_PATCH_BYTES = 32 * 1024


def _canonical(value):
    """The JSON text the page writes for the same value: sorted keys, no spaces, and 1 for 1.0."""
    def plain(item):
        if isinstance(item, dict):
            return {key: plain(child) for key, child in item.items()}
        if isinstance(item, list):
            return [plain(child) for child in item]
        return int(item) if isinstance(item, float) and item.is_integer() else item
    return json.dumps(plain(value), ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def digest(value):
    return hashlib.sha256(_canonical(value)).hexdigest()


def lean_action(row, cause_shift_ids):
    from packages.contracts.schemas import FIX_ACTION_LABELS
    full_scope = row.get('scope') or {}
    scope = {
        'person_ids': list(full_scope.get('person_ids') or []),
        'dates': full_scope.get('dates') or {
            'starts_on': full_scope.get('starts_on'), 'ends_on': full_scope.get('ends_on')},
        'classification': full_scope.get('classification'),
        'prefills': list(full_scope.get('prefills') or []),
    }
    shift_ids = list(full_scope.get('shift_ids') or [])
    if shift_ids != list(cause_shift_ids or []):
        scope['shift_ids'] = shift_ids
    for key in ('shift_id', 'keep_existing'):
        if key in full_scope:
            scope[key] = full_scope[key]
    return {'kind': row['kind'], 'label': FIX_ACTION_LABELS[row['kind']],
            'available': row.get('available', True), 'unavailable_reason': row.get('unavailable_reason'),
            'scope': scope}


def lean_cause(cause):
    """One cause as the lean Fix list has it: what a closed row shows and does, without its evidence."""
    def attribution():
        value = cause.get('attribution')
        if not value:
            return None
        return {'kind': value.get('classification'), **{key: value.get(key) for key in (
            'classification', 'group_ids', 'responsible_group_ids', 'required_group_ids', 'complete')}}

    def first_rule():
        for row in cause.get('rule_lines') or ():
            if row.get('rule_id'):
                return row
        for row in cause.get('evidence') or ():
            if row.get('rule_id'):
                detail = row.get('detail') or {}
                return {'rule_id': row['rule_id'], 'line_id': row.get('line_id') or detail.get('line_id'),
                        'slot': row.get('slot') or detail.get('slot')}
        return {}

    where = cause.get('where')
    session_findings = dict(cause.get('session_findings') or {})
    session_keys = set(session_findings.values())
    finding_keys = [key for key in dict.fromkeys(cause.get('finding_keys') or ()) if key not in session_keys]
    rule = first_rule()
    return {
        'id': cause['id'], 'level': cause['level'], 'sentence': cause['sentence'],
        'shift_ids': list(cause.get('shift_ids') or []), 'group': cause.get('group'),
        'action': lean_action(cause['action'], cause.get('shift_ids') or []),
        'fixes': [lean_action(row, cause.get('shift_ids') or []) for row in cause.get('fixes', [])],
        'safety': cause['safety'], 'acknowledgeable': cause['acknowledgeable'], 'new': cause['new'],
        'detail_line': cause.get('detail_line', ''),
        'supervisor_shortfalls': list(cause.get('supervisor_shortfalls') or []),
        'where': {'label': where['label']} if isinstance(where, dict) and 'label' in where else None,
        'session_findings': session_findings, 'finding_keys': finding_keys,
        'person_ids': list(cause.get('person_ids') or []), 'rule_id': rule.get('rule_id'),
        'line_id': rule.get('line_id'), 'line': rule.get('line'), 'slot': rule.get('slot'),
        'source_kind': rule.get('source_kind'), 'policy_revision': rule.get('policy_revision'),
        'rule_version': cause.get('rule_version') if cause.get('rule_version') is not None else rule.get('policy_revision'),
        'remediation_type': cause.get('remediation_type'),
        'comparison': rule.get('comparison'), 'catalogue_id': rule.get('catalogue_id'),
        'adjustable': rule.get('adjustable'), 'exception_allowed': rule.get('exception_allowed'),
        'attribution': attribution(),
        'acknowledgement': cause.get('acknowledgement'),
        # These values are part of the lean row's identity.  Keeping them here makes a
        # digest change whenever the exact displayed summary or evidence changes.
        'summary': cause.get('summary'),
        'evidence_hash': cause.get('evidence_hash'),
    }


def lean_rows(causes):
    """The causes exactly as the lean read of a department without scheduling groups sends them, each without `new`:
    [(row, new)]. With groups the read also says whose each cause is, which an edit does not work out: those pages
    read the list again."""
    from packages.contracts.schemas import FixListLeanCause
    from .rota_summary import planning_projection
    causes = planning_projection({'shifts': [], 'focus_ids': []}, [], {'causes': causes}, identity_id=None)['causes']
    rows = [FixListLeanCause.model_validate(lean_cause(cause)).model_dump(mode='json', exclude_unset=True) for cause in causes]
    return [(row, row.pop('new')) for row in rows]


def list_digest(rows):
    """A whole list: every row's content, its New mark and its place."""
    value = [[digest(row), new] for row, new in rows]
    return digest(value)


def review_digest(items):
    """The list's review items (rota adjustments and acknowledged gaps). The patch never carries them: when an edit
    changes them, the page reads the list again."""
    from packages.contracts.schemas import RotaReviewItem
    return digest([RotaReviewItem.model_validate(item).model_dump(mode='json', exclude_unset=True) for item in items])


def _ids(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value) and len(set(value)) == len(value)


def difference(old, new):
    """How `old` becomes `new`, in the smallest of these forms:
    {set: value}; {in: {key: difference}, del: [key]} in an object; {at: {index: difference}} in a list of one length;
    {cut: [text], put: [[index, text]]} in a list of different texts whose kept ones stay in order (a cause's sessions)."""
    whole = {'set': new}
    if isinstance(old, dict) and isinstance(new, dict):
        gone = [key for key in old if key not in new]
        part = {'in': {key: difference(old[key], value) if key in old else {'set': value}
                       for key, value in new.items() if key not in old or old[key] != value},
                **({'del': gone} if gone else {})}
    elif _ids(old) and _ids(new) and [x for x in new if x in set(old)] == [x for x in old if x in set(new)]:
        before, after = set(old), set(new)
        part = {'cut': [x for x in old if x not in after], 'put': [[i, x] for i, x in enumerate(new) if x not in before]}
    elif isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        part = {'at': {str(i): difference(a, b) for i, (a, b) in enumerate(zip(old, new)) if a != b}}
    else:
        return whole
    return part if len(_canonical(part)) < len(_canonical(whole)) else whole


def _placed(kept, order):
    """[index, id] of the causes that are new or moved; every other one keeps its order among the ones that stay."""
    position = {cid: i for i, cid in enumerate(kept)}
    ends, tails, before = [], [], {}
    for cid in order:  # the longest run of kept causes already in order (patience sorting)
        if cid in position:
            at = bisect_left(ends, position[cid])
            before[cid] = tails[at - 1] if at else None
            ends[at:at + 1], tails[at:at + 1] = [position[cid]], [cid]
    stay, cid = set(), tails[-1] if tails else None
    while cid is not None:
        stay.add(cid)
        cid = before[cid]
    return [[i, cid] for i, cid in enumerate(order) if cid not in stay]


def fix_list_delta(before, after):
    """The causes an edit cleared, added and changed, by ID. `changed` also names a cause whose evidence alone changed:
    a page that has its details loaded reads them again. `new` is exactly what the list after marks New."""
    old = {cause['id']: cause for cause in (before or {}).get('causes', [])}
    new = {cause['id']: cause for cause in (after or {}).get('causes', [])}

    def same(a, b):
        return a.keys() == b.keys() and all(a[key] == b[key] for key in a if key != 'new')
    added = sorted(new.keys() - old.keys())
    return {'cleared': sorted(old.keys() - new.keys()), 'new': added,
            # `new` remains the set of causes added by this edit for wording.  The
            # separate mark set is the complete post-edit New state, including
            # false/true transitions on existing causes.
            'new_marks': sorted(cid for cid, cause in new.items() if cause.get('new')),
            'changed': sorted(cid for cid in old.keys() & new.keys() if not same(old[cid], new[cid])),
            'summary': (after or {}).get('summary')}


def lean_patch(before, after):
    """The rows behind `fix_list_delta`. Without a list before, only the digest of the one after (the next edit's base)."""
    old_causes = {cause['id']: cause for cause in (before or {}).get('causes', [])}
    new_causes = {cause['id']: cause for cause in (after or {}).get('causes', [])}
    # The receipt is bounded before projecting or diffing any rows.  Bulk/import
    # edits above this threshold intentionally make the client reread /fix-list.
    changed_rows = sum(1 for cid, cause in new_causes.items()
                       if cid not in old_causes or old_causes[cid] != cause)
    if changed_rows > MAX_PATCH_ROWS:
        return None
    now = lean_rows(after['causes'])
    result = list_digest(now)
    if before is None:
        return {'base': None, 'result': result, 'rows': {}, 'place': []}
    was = lean_rows(before['causes'])
    old = {row['id']: row for row, _ in was}
    order = [row['id'] for row, _ in now]
    patch = {'base': list_digest(was), 'result': result,
            'rows': {row['id']: difference(old[row['id']], row) if row['id'] in old else {'set': row}
                     for row, _ in now if old.get(row['id']) != row},
            'place': _placed([cid for cid in old if cid in set(order)], order)}
    if len(_canonical(patch)) > MAX_PATCH_BYTES:
        return None
    return patch


def unchanged_fix_list(previous, summary):
    """The delta of an edit whose check is still to run: the page keeps the list of the check before it."""
    held = ((previous.get('fix_list_delta') or {}).get('lean_patch') or {}).get('result')
    return {'cleared': [], 'new': [], 'changed': [], 'summary': summary,
            'lean_patch': {'base': held, 'result': held, 'rows': {}, 'place': []} if held else None}
