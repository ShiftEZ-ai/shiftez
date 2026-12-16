"""Input changed after publication: an advisory comparison, never a check.

The published side is read only from the immutable publication snapshot. A value the publication did not record is
reported as unavailable and never inferred. The comparison never changes the issued assessment, the current safety
assessment, assignments or any caller input.
"""
from .serialization import json_value

INPUT_CHANGED_AFTER_PUBLICATION = 'INPUT_CHANGED_AFTER_PUBLICATION'
# Catalogue records the publication snapshot keeps by id, in the order reported.
RECORDED_KINDS = ('department', 'operating_calendars', 'locations', 'services', 'resource_pools', 'date_sets', 'types',
                  'people')
# Record bookkeeping, never an input to a duty.
BOOKKEEPING = frozenset({'id', 'revision', 'created_at', 'department_id', 'organisation_id'})
# Duty-time facts the current safety assessment reads live but a publication snapshot does not record, with the value
# under which they constrain nothing. A current value other than that is reported with the published value unavailable.
UNRECORDED_FACTS = {'people': {'active': True, 'inactive_from': None}}
UNAVAILABLE = {'available': False}


def issued_inputs(snapshot):
    """The recorded input of each kind by id, from the publication snapshot alone (a copy)."""
    result = {kind: {ident: json_value(row) for ident, row in (snapshot.get(kind) or {}).items()}
              for kind in RECORDED_KINDS if kind not in ('department', 'types')}
    department = snapshot.get('department') or {}
    result['department'] = {department['id']: json_value(department)} if department.get('id') else {}
    # A type keeps the version each session was issued with; sessions issued from one version share it.
    types = {}
    for shift in snapshot.get('shifts') or []:
        issued = shift.get('type_snapshot') or {}
        ident = issued.get('id') or shift.get('assignment_type_id')
        if ident:
            # Versions differing only in bookkeeping (revision) are one issued version.
            versions = types.setdefault(ident, [])
            if all(_content(issued) != _content(kept) for kept in versions):
                versions.append(issued)
    result['types'] = {ident: [json_value(version) for version in versions] for ident, versions in types.items()}
    return result


def input_changes(snapshot, current):
    """One advisory per recorded item whose current record differs; `current` maps kind -> id -> today's record."""
    issued = issued_inputs(snapshot)
    rows = []
    for kind in RECORDED_KINDS:
        live = current.get(kind) or {}
        for ident, recorded in sorted(issued[kind].items()):
            for version in recorded if kind == 'types' else [recorded]:
                row = _item_change(kind, ident, version, live.get(ident))
                if row is not None:
                    rows.append(row)
    return rows


def _item_change(kind, ident, recorded, live):
    name = _name(recorded) or _name(live)
    if live is None:
        # Deleted, or no longer in this organisation: today's value is unavailable, never guessed.
        return _advisory(kind, ident, name, [], current_available=False)
    changes = []
    for field in sorted((recorded.keys() & live.keys()) - BOOKKEEPING):
        _leaf_changes(field, recorded[field], json_value(live[field]), changes)
    for field, neutral in UNRECORDED_FACTS.get(kind, {}).items():
        if field not in recorded and field in live and json_value(live[field]) != neutral:
            changes.append({'field': field, 'published': dict(UNAVAILABLE),
                            'current': {'available': True, 'value': json_value(live[field])}})
    return _advisory(kind, ident, name, changes) if changes else None


def _leaf_changes(path, before, after, out):
    """Name the deepest changed value; differently shaped values are reported whole."""
    if before == after:
        return
    if isinstance(before, dict) and isinstance(after, dict) and before.keys() == after.keys():
        for key in sorted(before, key=str):
            _leaf_changes(f'{path}.{key}', before[key], after[key], out)
    elif isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        for index, (old, new) in enumerate(zip(before, after)):
            _leaf_changes(f'{path}.{index}', old, new, out)
    else:
        out.append({'field': path, 'published': {'available': True, 'value': before},
                    'current': {'available': True, 'value': after}})


def _content(row):
    return {key: value for key, value in row.items() if key not in BOOKKEEPING}


def _name(row):
    return (row or {}).get('name') or (row or {}).get('display_name')


def _advisory(kind, ident, name, changes, *, current_available=True):
    return {'code': INPUT_CHANGED_AFTER_PUBLICATION, 'severity': 'info', 'kind': kind, 'id': ident, 'name': name,
            'current_available': current_available, 'changes': changes,
            'message': f"Input changed after publication: {name or 'unnamed item'}"}
