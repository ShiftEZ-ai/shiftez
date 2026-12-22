"""Machine-readable constraint names survive prepared-model serialization and cloning."""
import hashlib
import json
from json.encoder import encode_basestring_ascii as _encode_str

from packages.contracts.schemas import NEVER_OVERRIDDEN
from .conditions import reported_rule_id
from .rule_lines import source_key as _line_key


def _j(value):
    if value is None:
        return 'null'
    kind = type(value)
    if kind is str:
        return _encode_str(value)
    if kind is bool:
        return 'true' if value else 'false'
    if kind is int:
        return str(value)
    return json.dumps(value, sort_keys=True, separators=(',', ':'), default=str)


def _encode_id_list(values):
    if not values:
        return [], '[]'
    if len(values) == 1:
        item = next(iter(values))
        items = [item]
        if type(item) is str:
            return items, '[' + _encode_str(item) + ']'
        return items, _j(items)
    items = sorted(set(values))
    if len(items) == 1 and type(items[0]) is str:
        return items, '[' + _encode_str(items[0]) + ']'
    if len(items) == 2 and type(items[0]) is str and type(items[1]) is str:
        return items, '[' + _encode_str(items[0]) + ',' + _encode_str(items[1]) + ']'
    return items, json.dumps(items, separators=(',', ':'), default=str)


def policy_id(name):
    """Read source identity without requiring the full diagnostic occurrence registry."""
    if not name.startswith('policy:'):
        return None
    value = name.split(':', 1)[1]
    return json.loads(value)['rule_id'] if value.startswith('{') else value


def _build_policy_template(policy, rule, line, definition_hash, source_cache,
                           line_id, line_val, slot, starts_on, ends_on, comparison, amount, metric):
    slot_key = slot or ''
    source_rows = source_cache.get(slot_key)
    if source_rows is None:
        sources = policy.get('_catalogue_sources') or {}
        source = sources.get(_line_key(policy, line)) if line.get('id') else None
        inherited = (source or {}).get('inherit') or {}
        contributors = {key for s in slot_key.split('+')
                        for key in (inherited.get(s) or {}).get('sources', [])}
        source_rows = source_cache[slot_key] = tuple(
            (sources[key]['policy_id'], sources[key]['id'], sources[key]['line'])
            for key in sorted(contributors) if key in sources)
    sources_list = [{'rule_id': pid, 'line_id': lid, 'line': sline}
                    for pid, lid, sline in source_rows]
    rule_id = reported_rule_id(policy)
    revision = policy['revision']
    name = policy['name']
    source_kind = 'fact' if policy.get('_fact_source') else 'policy'
    rule_kind = rule.get('kind')
    safety = rule_kind in NEVER_OVERRIDDEN
    has_bucket = 'count_bucket' in policy
    bucket_part = f'"count_bucket":{_j(policy["count_bucket"])},' if has_bucket else ''
    p0 = (f'{{"amount":{_j(amount)},"comparison":{_j(comparison)},{bucket_part}'
          f'"definition_hash":{_encode_str(definition_hash)},"end":')
    p1 = (f',"ends_on":{_j(ends_on)},"kind":"policy","line":{_j(line_val)},'
          f'"line_id":{_j(line_id)},"metric":{_j(metric)},"name":{_j(name)},"person_ids":')
    p2 = (f',"revision":{_j(revision)},"rule_id":{_j(rule_id)},"rule_kind":{_j(rule_kind)},'
          f'"safety":{_j(safety)},"session_ids":')
    p3 = (f',"slot":{_j(slot)},"source_kind":{_encode_str(source_kind)},'
          f'"sources":{_j(sources_list)},"start":')
    p4 = f',"starts_on":{_j(starts_on)}}}'
    h_prefix = f'{{"line":{_j(line_val)},"line_id":{_j(line_id)},"ref":"'
    h_suffix = f'","revision":{_j(revision)},"rule_id":{_j(policy["id"])},"slot":{_j(slot)}}}'
    base_ref = {
        'kind': 'policy', 'rule_id': rule_id, 'revision': revision, 'name': name,
        'source_kind': source_kind, 'line_id': line_id, 'line': line_val, 'slot': slot,
        'rule_kind': rule_kind, 'safety': safety, 'starts_on': starts_on, 'ends_on': ends_on,
        'comparison': comparison, 'amount': amount, 'metric': metric,
        'definition_hash': definition_hash, 'sources': sources_list,
    }
    if has_bucket:
        base_ref['count_bucket'] = policy['count_bucket']
    return p0, p1, p2, p3, p4, h_prefix, h_suffix, base_ref


def policy_name(policy, *, data=None, row=None, person_ids=(), session_ids=(), start=None, end=None):
    rule = policy['definition'].get('rule', {})
    line = policy.get('template_line') or {}
    row = row or {}
    static = None
    static_cache = data.get('_policy_name_static') if data is not None else None
    if static_cache is not None:
        static = static_cache.get(id(policy))
        if static is not None and len(static) >= 4 and static[3] is not policy:
            static = None
    if static is None:
        definition_hash = hashlib.sha256(json.dumps(policy['definition'], sort_keys=True, default=str).encode()).hexdigest()
        static = (definition_hash, {}, {}, policy)
        if static_cache is not None:
            static_cache[id(policy)] = static
    elif len(static) == 2:
        static = (static[0], static[1], {}, policy)
        if static_cache is not None:
            static_cache[id(policy)] = static
    line_id = row.get('line_id', line.get('id'))
    line_val = row.get('line', line.get('line'))
    slot = row.get('slot') or line.get('slot') or rule.get('comparison')
    starts_on = row.get('starts_on', policy.get('starts_on'))
    ends_on = row.get('ends_on', policy.get('ends_on'))
    comparison = row.get('comparison', rule.get('comparison'))
    amount = row.get('amount', rule.get('minimum', rule.get('maximum', rule.get('amount'))))
    metric = row.get('metric', rule.get('metric'))
    tpl_cache = static[2]
    try:
        tpl_key = (line_id, line_val, slot, starts_on, ends_on, comparison, amount, type(amount), metric)
        tpl = tpl_cache.get(tpl_key)
    except TypeError:
        tpl_key = None
        tpl = None
    if tpl is None:
        tpl = _build_policy_template(
            policy, rule, line, static[0], static[1],
            line_id, line_val, slot, starts_on, ends_on, comparison, amount, metric,
        )
        if tpl_key is not None:
            tpl_cache[tpl_key] = tpl
    p0, p1, p2, p3, p4, h_prefix, h_suffix, base_ref = tpl
    pids, pids_json = _encode_id_list(person_ids)
    cached_sids_list = None
    if static_cache is not None and type(session_ids) is tuple and len(session_ids) > 2:
        sids_cache = static_cache.get('_sids')
        if sids_cache is None:
            sids_cache = static_cache['_sids'] = {}
        cached_sids = sids_cache.get(session_ids)
        if cached_sids is None:
            cached_sids = sids_cache[session_ids] = _encode_id_list(session_ids)
        cached_sids_list, sids_json = cached_sids
    else:
        sids, sids_json = _encode_id_list(session_ids)
    start_str = str(start) if start is not None else None
    end_str = str(end) if end is not None else None
    start_json = 'null' if start_str is None else _encode_str(start_str)
    end_json = 'null' if end_str is None else _encode_str(end_str)
    encoded = f'{p0}{end_json}{p1}{pids_json}{p2}{sids_json}{p3}{start_json}{p4}'
    if data is not None:
        token = hashlib.sha256(encoded.encode()).hexdigest()
        provenance = data.get('_solver_provenance')
        if provenance is None:
            provenance = data['_solver_provenance'] = {}
        if token not in provenance:
            provenance[token] = {
                **base_ref,
                'person_ids': pids,
                'session_ids': list(cached_sids_list) if cached_sids_list is not None else sids,
                'start': start_str,
                'end': end_str,
                'sources': [dict(item) for item in base_ref['sources']] if base_ref['sources'] else [],
            }
        return 'policy:' + h_prefix + token + h_suffix
    return 'policy:' + encoded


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
