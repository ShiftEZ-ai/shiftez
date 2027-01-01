"""Three-way intent bundles. No SQL, overwrites of unrelated work, or second validator."""
from copy import deepcopy
from datetime import timedelta
from uuid import NAMESPACE_URL, uuid5

from .proposal_reconciliation import participant
from .participation import presence_intervals
from .time import aware
from .validation import said_role, staffing_rows


def definition(row):
    return {key: row.get(key) for key in ('assignment_type_id', 'type_revision', 'type_snapshot',
        'location_id', 'start', 'end', 'cancelled', 'locked', 'attributes', 'service_ids')}


# A person's place depends on these: planned for other times or another duty, nobody can be put on the rota's session.
PLACE = {'times': ('start', 'end'), 'duty type': ('assignment_type_id',), 'place': ('location_id',),
         'clinic': ('service_ids',), 'closed': ('cancelled',)}


def moved(before, after):
    """What of PLACE differs between two versions of one session, in words."""
    def value(row, key):
        found = row.get(key)
        return sorted(found or ()) if key == 'service_ids' else bool(found) if key == 'cancelled' else found
    return [word for word, keys in PLACE.items() if any(value(before, k) != value(after, k) for k in keys)]


def stays(before, after, now):
    """What a draft changed on a session that no merge takes along, though its people can go: [(cause, key)]."""
    lock, version = bool(after.get('locked')), (after.get('type_revision'), after.get('type_snapshot'))
    kept = []
    if bool(before.get('locked')) != lock != bool(now.get('locked')):
        kept.append(('locked' if lock else 'unlocked', ''))
    if (before.get('type_revision'), before.get('type_snapshot')) != version != (now.get('type_revision'), now.get('type_snapshot')):
        kept.append(('type_version', str(after.get('assignment_type_id'))))
    if before.get('attributes') != after.get('attributes') != now.get('attributes'):
        kept.append(('details', ''))
    return kept


def covers(supervisor, trainee):
    """The supervisor is there for all of the trainee's time on the session."""
    spans = presence_intervals(supervisor)
    return all(any(a <= lo and hi <= b for a, b in spans) for lo, hi in presence_intervals(trainee))


def at(sid, rota_id, row):
    """One session as a preview names it: its id in the rota, if it is there, and in the draft."""
    return {'shift_id': rota_id, 'draft_shift_id': sid, 'start': row.get('start'), 'end': row.get('end')}


def bundle_id(source_id, kind, key):
    return str(uuid5(NAMESPACE_URL, f'{source_id}:{kind}:{key}'))


def assignment(row):
    """A place as a merge compares, checks and saves it: with its role only where a planner chose one, else "staff".

    The stored reason and its provenance are part of the decision: without them the merged rota loses the draft's
    explanation and attribution."""
    if row is None:
        return None
    reason = row.get('override_reason')
    return {**participant(row), 'participation': said_role(row), 'override_reason': reason,
            **({key: row.get(key) for key in ('source_actor_id', 'source_at')} if reason else {})}


def adjustment_key(row):
    # Same source, person and effective window is one decision, even when its value changes.
    return tuple(str(row.get(k) or '') for k in ('policy_id', 'line_id', 'number', 'person_id', 'starts_on', 'ends_on'))


def plan(source_id, base, fork, source, target, session_map, *, assignment_allowed, adjustment_allowed, settled=None,
         coordinator=True, organisation=None):
    """Every change of the draft since it was copied, as bundles that go together. Nothing is dropped unnamed.

    `facts` names each bundle's `sessions` and `people`, and its `causes` where it is not simply merged. Changes the rota
    already has are no bundle, so that a count of bundles is what a merge does; `settled` receives them.
    `coordinator`: whether the Rota Coordinator merges. Nobody else may set "Keep assigned" in the rota, or leave a
    trainee without their named supervisor, so a preview for them must not promise it."""
    settled = settled if settled is not None else []
    old = {s['id']: s for s in fork['shifts']}
    proposed = {s['id']: s for s in source['shifts']}
    parent = {s['id']: s for s in base['shifts']}
    current = {s['id']: s for s in target['shifts']}
    bundles, people, links = [], {}, []
    def person_bundle(pid):
        return people.setdefault(pid, {'id': bundle_id(source_id, 'person', pid), 'kind': 'fits',
            'allowed_choices': ['yours', 'not_merged'], 'person_id': pid, 'changes': [],
            'facts': {'sessions': [], 'people': [pid], 'causes': []}, 'changed_inputs': []})
    def left_out(kind, key, causes, sessions, pids=(), **facts):
        bundles.append({'id': bundle_id(source_id, kind, key), 'kind': 'out_of_scope', 'allowed_choices': ['not_merged'],
            'changes': [], 'facts': {'sessions': sessions, 'people': sorted(pids), 'causes': causes, **facts},
            'changed_inputs': []})
    unmerged = {}
    def classify(bundle, pid, now, before, yours, rota, *, conflict=False, relied=(), missing=False):
        if now is None or not all(assignment_allowed(pid, now, row) for row in (before, yours, rota) if row):
            bundle.update(kind='out_of_scope', allowed_choices=['not_merged'])
            bundle['facts']['causes'].append('gone' if now is None else 'another_group')
            return
        if bundle['kind'] == 'out_of_scope':
            return
        reason = ('This session is locked.' if now.get('locked') else 'This session is closed.' if now.get('cancelled') else
                  'This assignment is fixed.' if rota and rota.get('fixed') else
                  'Another assignment relies on this supervisor.' if relied and (yours is None or not coordinator
                      and not all(covers(yours, trainee) for trainee in relied)) else
                  'The supervisor named here is no longer on this session in the rota.' if missing else None)
        if reason:
            bundle.update(kind='protected_coupling', allowed_choices=['rota', 'not_merged'])
            bundle['facts'].setdefault('protection_reasons', []).append(reason)
        elif bundle['kind'] != 'protected_coupling' and (
                conflict or rota != yours and (rota != before or (pid not in a and before is not None))):
            bundle.update(kind='both_changed', allowed_choices=['rota', 'yours'])
    for sid in sorted(old.keys() | proposed.keys()):
        left, right = old.get(sid), proposed.get(sid)
        parent_id = session_map.get(sid)
        original, now = parent.get(parent_id), current.get(parent_id)
        everyone = {p['person_id'] for row in (left, right) if row for p in row.get('participants', [])}
        if left is None or right is None or original is None:
            if right is None and now is None:
                settled.append((sid, None))  # Deleted in both.
            elif left != right:
                left_out('session', sid, ['added' if left is None else 'deleted' if right is None else 'no_base'],
                         [at(sid, parent_id, right or left)], everyone)
            continue
        fields = moved(left, right)
        if fields and (now is None or moved(right, now)):
            left_out('session', sid, ['gone' if now is None else 'moved'], [at(sid, parent_id, right)], everyone,
                     fields=fields, closed=bool(right.get('cancelled')))
            continue
        for cause, key in stays(left, right, now) if now is not None else ():
            unmerged.setdefault((cause, key), ({}, set()))[0][sid] = at(sid, parent_id, right)
        a, b, c, initial = ({p['person_id']: p for p in (row or {}).get('participants', [])}
                            for row in (left, right, now, original))
        changed = {pid for pid in a.keys() | b.keys() if assignment(a.get(pid)) != assignment(b.get(pid))}
        if not changed:
            continue
        connected, conflicts = set(), set()
        intervals = [{pid: presence_intervals(p) for pid, p in rows.items()} for rows in (a, b, c, initial)]
        requirements = staffing_rows({'organisation': organisation}, original,
                                     (now or original).get('type_snapshot', {}).get('definition', {}))
        start, end = (aware(original['start']), aware(original['end'])) if requirements else (None, None)
        points = {t for rows in intervals for spans in rows.values() for span in spans for t in span}
        points.update(start + timedelta(minutes=r.get('from_minute', 0)) for r in requirements)
        points.update(start + timedelta(minutes=r['to_minute']) if r.get('to_minute') is not None else end for r in requirements)
        for lo, hi in zip(sorted(points), sorted(points)[1:]):
            aa, bb, cc, ii = ({pid for pid, spans in rows.items() if any(x <= lo and hi <= y for x, y in spans)}
                              for rows in intervals)
            removed, added = aa - bb, bb - aa
            rota_removed, rota_added = ii - cc, cc - ii
            # Replacements own the vacated temporal place; whole-person moves stay inseparable below.
            linked = removed | added if removed and added else set()
            applicable = [r for r in requirements if start + timedelta(minutes=r.get('from_minute', 0)) <= lo
                and hi <= (start + timedelta(minutes=r['to_minute']) if r.get('to_minute') is not None else end)]
            capacity = max([len(aa), *[r.get('maximum') if r.get('maximum') is not None else
                                    max(r.get('minimum', 0), r.get('target') or 0) for r in applicable]])
            combined = (cc - removed) | added
            collision = (bool(removed & rota_removed and (added or rota_added)) and bb != cc or
                         bool(rota_added and added and len(combined) > capacity))
            if collision:
                linked.update(removed | added | rota_added)
                conflicts.update(linked)
            if linked:
                links.append(linked)
                connected.update(linked)
        def named(rows, pid):
            return (rows.get(pid) or {}).get('supervisor_person_id')
        for pid in changed:
            # A trainee goes with the supervisor they are named to, and with the one they leave.
            if named(a, pid) != named(b, pid):
                links.append({pid, named(a, pid), named(b, pid)} & changed)
        # Who is on the session once every change of the draft is in, each with the supervisor named then.
        after = {pid: p for pid, p in c.items() if pid not in changed} | {pid: b[pid] for pid in changed if pid in b}
        for pid in sorted(changed | connected):
            # Compare the current rota with the content that was actually copied.  The
            # first copy may intentionally omit people, so the draft's empty snapshot
            # is not the three-way base for assignment changes.
            before, yours, rota = assignment(initial.get(pid)), assignment(b.get(pid)), assignment(c.get(pid))
            behind = False
            if yours and not coordinator and yours['fixed'] != (fixed := bool(rota and rota['fixed'])):
                behind = yours['fixed'] != bool(before and before['fixed']) and now is not None
                if behind:
                    sessions, pids = unmerged.setdefault(('keep_assigned', ''), ({}, set()))
                    sessions[sid] = at(sid, parent_id, now)
                    pids.add(pid)
                yours = {**yours, 'fixed': fixed}
            reason_added = bool(yours and yours.get('override_reason') and
                                not (before and before.get('override_reason')))
            if yours == rota and not reason_added:
                if not behind:  # Named above: the rota does not have it.
                    settled.append((sid, pid))
                continue
            bundle = person_bundle(pid)
            bundle['facts']['sessions'].append(at(sid, parent_id, now or original))
            bundle['changes'].append({'shift_id': parent_id, 'person_id': pid, 'before': before,
                'yours': yours, 'rota': rota, 'source': {k: b[pid].get(k) for k in
                ('source_actor_id', 'source', 'source_run_id', 'source_at')} if pid in b else {}})
            classify(bundle, pid, now, before, yours, rota, conflict=pid in conflicts,
                     relied=[p for p in after.values() if p.get('supervisor_person_id') == pid],
                     missing=bool(yours) and named(b, pid) in b and named(b, pid) not in after)
            if now is not None and definition(original) != definition(now):
                if bundle['kind'] not in {'out_of_scope', 'protected_coupling'}:
                    bundle.update(kind='input_changed', allowed_choices=['rota', 'yours'])
                bundle['changed_inputs'].append({'shift_id': parent_id, 'kind': 'session_definition'})
    # Connect the occupied places and whole-person moves; no partial replacement or partial move is selectable.
    roots = {pid: pid for pid in people}
    def root(pid):
        while roots[pid] != pid:
            roots[pid] = roots[roots[pid]]
            pid = roots[pid]
        return pid
    for linked in links:
        ids = sorted(linked & people.keys())
        for pid in ids[1:]:
            roots[root(pid)] = root(ids[0])
    merged = {}
    priority = {'fits': 0, 'both_changed': 1, 'input_changed': 2, 'protected_coupling': 3, 'out_of_scope': 4}
    for pid, bundle in people.items():
        merged.setdefault(root(pid), []).append(bundle)
    for parts in merged.values():
        if len(parts) == 1:
            bundles.append(parts[0])
            continue
        winner = max(parts, key=lambda b: priority[b['kind']])
        pids = sorted(b['person_id'] for b in parts)
        changes = [c for b in parts for c in b['changes']]
        bundles.append({**winner, 'id': bundle_id(source_id, 'places', pids), 'person_id': None,
            'changes': changes, 'facts': {'person_ids': pids, 'people': pids,
                'sessions': list({s['draft_shift_id']: s for b in parts for s in b['facts']['sessions']}.values()),
                'causes': [c for b in parts for c in b['facts']['causes']],
                'protection_reasons': sorted({r for b in parts for r in b['facts'].get('protection_reasons', [])})},
            'changed_inputs': [c for b in parts for c in b['changed_inputs']]})
    for field in ('rule_adjustments', 'target_overrides'):
        a, b, c = [{adjustment_key(r): r for r in content['workspace'].get(field, [])} for content in (fork, source, target)]
        for key in sorted(a.keys() | b.keys()):
            before, yours, rota = a.get(key), b.get(key), c.get(key)
            if before == yours:
                continue
            if yours == rota:
                settled.append((field, key))
                continue
            kind = ('out_of_scope' if not adjustment_allowed(yours or before) else
                    'both_changed' if rota != before and rota != yours else 'fits')
            bundles.append({'id': bundle_id(source_id, field, key), 'kind': kind, 'field': field,
                'key': list(key), 'before': before, 'yours': yours, 'rota': rota, 'changes': [], 'facts': {},
                'changed_inputs': [], 'allowed_choices': ['not_merged'] if kind == 'out_of_scope' else
                ['rota', 'yours'] if kind == 'both_changed' else ['yours', 'not_merged']})
    # One row for all locks (or all sessions of one duty type), not one per session.
    for (cause, key), (sessions, pids) in sorted(unmerged.items(), key=lambda item: item[0]):
        left_out('stays', (cause, key), [cause], list(sessions.values()), pids)
    for bundle in bundles:
        if 'sessions' in bundle['facts']:
            bundle['facts']['sessions'].sort(key=lambda s: (str(s['start']), s['draft_shift_id']))
            bundle['facts']['causes'] = sorted(set(bundle['facts']['causes']))
    return sorted(bundles, key=lambda b: b['id'])


def overlay(target, bundles, choices):
    result = deepcopy(target)
    shifts = {s['id']: s for s in result['shifts']}
    for bundle in bundles:
        if choices.get(bundle['id']) not in {'yours', 'left_out'}:
            continue
        if bundle.get('field'):
            field, key = bundle['field'], tuple(bundle['key'])
            rows = [r for r in result['workspace'].get(field, []) if adjustment_key(r) != key]
            if bundle.get('yours') is not None:
                rows.append(deepcopy(bundle['yours']))
            result['workspace'][field] = rows
        for change in bundle['changes']:
            row = shifts[change['shift_id']]
            previous = next((p for p in row['participants'] if p['person_id'] == change['person_id']), None)
            row['participants'] = [p for p in row['participants'] if p['person_id'] != change['person_id']]
            if change['yours'] is not None:
                # The checked place is the saved one: `apply` writes this role and this source.
                row['participants'].append({**deepcopy(change['yours']), 'source': 'manual', 'id': (previous or {}).get('id') or
                    bundle_id(bundle['id'], 'assignment', (row['id'], change['person_id'])), 'revision': (previous or {}).get('revision', 0) + 1})
    return result
