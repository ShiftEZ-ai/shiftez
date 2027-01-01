"""Machine-readable constraint names survive prepared-model serialization and cloning."""
import hashlib
import json
from copy import deepcopy

from packages.contracts.schemas import NEVER_OVERRIDDEN
from .conditions import reported_rule_id


_encode = json.JSONEncoder(sort_keys=True, separators=(',', ':'), default=str).encode
_encode_header = json.JSONEncoder(sort_keys=True, separators=(',', ':')).encode


def _fragments(record, varying, encode):
    """Split at field boundaries, never at marker text that might also occur in a value."""
    parts = []
    pending = ['{']
    for index, key in enumerate(sorted(record)):
        if index:
            pending.append(',')
        pending.extend((encode(key), ':'))
        if key in varying:
            parts.append(''.join(pending))
            pending.clear()
        else:
            pending.append(encode(record[key]))
    parts.append(''.join(pending) + '}')
    return tuple(parts)


def _encoded_ids(ids):
    if not ids:
        return '[]'
    if len(ids) == 1:
        return '[' + _encode(ids[0]) + ']'
    return _encode(ids)


def _header(policy, reference, token):
    return {'revision': reference['revision'], 'line_id': reference['line_id'], 'line': reference['line'],
            'slot': reference['slot'], 'rule_id': policy['id'], 'ref': token}


def policy_id(name):
    """Read source identity without requiring the full diagnostic occurrence registry."""
    if not name.startswith('policy:'):
        return None
    value = name.split(':', 1)[1]
    return json.loads(value)['rule_id'] if value.startswith('{') else value


def policy_name(policy, *, data=None, row=None, person_ids=(), session_ids=(), start=None, end=None):
    rule = policy['definition'].get('rule', {})
    line = policy.get('template_line') or {}
    row = row or {}
    static_cache = data.get('_policy_name_static') if data is not None else None
    cached = static_cache.get(id(policy)) if static_cache is not None else None
    first_use = cached is None or cached[0] is not policy
    if first_use:
        definition_hash = hashlib.sha256(json.dumps(policy['definition'], sort_keys=True, default=str).encode()).hexdigest()
        cached = (policy, definition_hash, {}, None)
        if static_cache is not None:
            static_cache[id(policy)] = cached  # keep the rule alive with its address
    _, definition_hash, source_cache, fragments = cached
    reference = {
        'kind': 'policy', 'rule_id': reported_rule_id(policy), 'revision': policy['revision'], 'name': policy['name'],
        'source_kind': 'fact' if policy.get('_fact_source') else 'policy',
        'line_id': row.get('line_id', line.get('id')), 'line': row.get('line', line.get('line')),
        'slot': row.get('slot') or line.get('slot') or rule.get('comparison'),
        'rule_kind': rule.get('kind'), 'safety': rule.get('kind') in NEVER_OVERRIDDEN,
        'person_ids': sorted(set(person_ids)), 'session_ids': sorted(set(session_ids)),
        'starts_on': row.get('starts_on', policy.get('starts_on')), 'ends_on': row.get('ends_on', policy.get('ends_on')),
        'start': str(start) if start is not None else None, 'end': str(end) if end is not None else None,
        'comparison': row.get('comparison', rule.get('comparison')),
        'amount': row.get('amount', rule.get('minimum', rule.get('maximum', rule.get('amount')))),
        'metric': row.get('metric', rule.get('metric')),
        'definition_hash': definition_hash,
    }
    if 'count_bucket' in policy:
        bucket = policy['count_bucket']
        reference['count_bucket'] = deepcopy(bucket) if isinstance(bucket, (list, dict)) else bucket
    # Inherited counting levels can depend on more than the representative source row.
    source_rows = source_cache.get(reference['slot'] or '')
    if source_rows is None:
        sources = policy.get('_catalogue_sources') or {}
        from .rule_lines import source_key as line_key
        source = sources.get(line_key(policy, line)) if line.get('id') else None
        inherited = (source or {}).get('inherit') or {}
        contributors = {key for slot in (reference['slot'] or '').split('+')
                        for key in (inherited.get(slot) or {}).get('sources', [])}
        source_rows = source_cache[reference['slot'] or ''] = tuple(
            (sources[key]['policy_id'], sources[key]['id'], sources[key]['line'])
            for key in sorted(contributors) if key in sources)
    reference['sources'] = [{'rule_id': policy_id, 'line_id': line_id, 'line': source_line}
                            for policy_id, line_id, source_line in source_rows]
    if data is None:
        return 'policy:' + _encode(reference)

    # Only build fragments when a policy repeats in this preparation snapshot.
    # Overrides can change any default, including which inherited sources to cite.
    if first_use or row:
        fragments = None
    elif fragments is None:
        fragments = (
            _fragments(reference, {'end', 'person_ids', 'session_ids', 'start'}, _encode),
            _fragments(_header(policy, reference, None), {'ref'}, _encode_header),
        )
        static_cache[id(policy)] = (policy, definition_hash, source_cache, fragments)

    if fragments is None:
        encoded = _encode(reference)
    else:
        to_end, to_people, to_sessions, to_start, tail = fragments[0]
        encoded = ''.join((to_end, _encode(reference['end']) if end is not None else 'null',
                           to_people, _encoded_ids(reference['person_ids']),
                           to_sessions, _encoded_ids(reference['session_ids']),
                           to_start, _encode(reference['start']) if start is not None else 'null', tail))
    token = hashlib.sha256(encoded.encode()).hexdigest()
    data.setdefault('_solver_provenance', {}).setdefault(token, reference)
    if fragments is None:
        return 'policy:' + _encode_header(_header(policy, reference, token))
    before, after = fragments[1]
    return 'policy:' + before + _encode_header(token) + after


def requirement(name, data):
    kind, value = name.split(':', 1)
    if kind == 'policy' and value.startswith('{'):
        reference = json.loads(value)
        if 'ref' in reference:
            return data['_solver_provenance'][reference['ref']]
        return reference
    if kind == 'policy':  # Previously prepared models and legacy callers remain readable.
        policy = next((p for p in data.get('policies', []) if p['id'] == value), None)
        if policy is None:
            return None  # Unattributed constraints remain background; never invent a rule label.
        return json.loads(policy_name(policy).split(':', 1)[1])
    shift = next(s for s in data['shifts'] if s['id'] == value)
    return {'kind': 'duty', 'shift_id': value, 'name': shift['type_snapshot']['name'],
            'session_ids': [value], 'person_ids': [], 'start': shift['start'], 'end': shift['end'],
            'service_ids': shift['service_ids'], 'assignment_type_id': shift['assignment_type_id'],
            'type_revision': shift['type_revision'], 'safety': True}


def source_key(reference):
    fields = ('kind', 'rule_id', 'revision', 'line_id', 'line', 'slot', 'sources', 'shift_id')
    return json.dumps({key: reference[key] for key in fields if key in reference}, sort_keys=True, separators=(',', ':'))
