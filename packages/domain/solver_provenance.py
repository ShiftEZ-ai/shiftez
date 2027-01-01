"""Machine-readable constraint names survive prepared-model serialization and cloning."""
import hashlib
import json

from packages.contracts.schemas import NEVER_OVERRIDDEN
from .conditions import reported_rule_id


def policy_id(name):
    """Read source identity without requiring the full diagnostic occurrence registry."""
    if not name.startswith('policy:'):
        return None
    value = name.split(':', 1)[1]
    return json.loads(value)['rule_id'] if value.startswith('{') else value


def policy_name(policy, *, data=None, row=None, person_ids=(), session_ids=(), start=None, end=None):
    row = row or {}
    static = None
    static_cache = data.get('_policy_name_static') if data is not None else None
    if static_cache is not None:
        cached = static_cache.get(id(policy))
        if cached is not None and cached[0] is policy:
            static = cached[1]
    if static is None:
        rule = policy['definition'].get('rule', {})
        line = policy.get('template_line') or {}
        definition_hash = hashlib.sha256(json.dumps(policy['definition'], sort_keys=True, default=str).encode()).hexdigest()
        static = (
            definition_hash,
            {},
            rule,
            line,
            reported_rule_id(policy),
            policy['revision'],
            policy['name'],
            'fact' if policy.get('_fact_source') else 'policy',
            line.get('id'),
            line.get('line'),
            line.get('slot') or rule.get('comparison'),
            rule.get('kind'),
            rule.get('kind') in NEVER_OVERRIDDEN,
            policy.get('starts_on'),
            policy.get('ends_on'),
            rule.get('comparison'),
            rule.get('minimum', rule.get('maximum', rule.get('amount'))),
            rule.get('metric'),
            'count_bucket' in policy,
            policy.get('count_bucket'),
        )
        if static_cache is not None:
            static_cache[id(policy)] = policy, static  # the rule stays alive with its address
    (definition_hash, source_cache, rule, line, r_rule_id, p_revision, p_name, p_source_kind,
     d_line_id, d_line, d_slot, p_rule_kind, p_safety, d_starts_on, d_ends_on,
     d_comparison, d_amount, d_metric, has_bucket, p_bucket) = static
    if row:
        line_id = row.get('line_id', d_line_id)
        line_num = row.get('line', d_line)
        slot = row.get('slot') or d_slot
        starts_on = row.get('starts_on', d_starts_on)
        ends_on = row.get('ends_on', d_ends_on)
        comparison = row.get('comparison', d_comparison)
        amount = row.get('amount', d_amount)
        metric = row.get('metric', d_metric)
    else:
        line_id, line_num, slot = d_line_id, d_line, d_slot
        starts_on, ends_on = d_starts_on, d_ends_on
        comparison, amount, metric = d_comparison, d_amount, d_metric
    # Inherited counting levels can depend on more than the representative source row.
    slot_key = slot or ''
    slot_entry = source_cache.get(slot_key)
    if slot_entry is None:
        sources = policy.get('_catalogue_sources') or {}
        from .rule_lines import source_key as line_key
        source = sources.get(line_key(policy, line)) if line.get('id') else None
        inherited = (source or {}).get('inherit') or {}
        contributors = {key for s_part in slot_key.split('+')
                        for key in (inherited.get(s_part) or {}).get('sources', [])}
        source_dicts = [
            {'line': sources[key]['line'], 'line_id': sources[key]['id'], 'rule_id': sources[key]['policy_id']}
            for key in sorted(contributors) if key in sources]
        # Pre-encode static JSON fragments for the default (no-row) case to avoid re-serializing
        # 18 static keys + sources on every constraint while staying byte-identical to sort_keys=True.
        def _part(d):
            return json.dumps(d, sort_keys=True, separators=(',', ':'), default=str)[1:-1]
        ref_p1 = '{' + _part({
            'amount': d_amount, 'comparison': d_comparison,
            **({'count_bucket': p_bucket} if has_bucket else {}),
            'definition_hash': definition_hash,
        }) + ',"end":'
        ref_p2 = ',' + _part({
            'ends_on': d_ends_on, 'kind': 'policy', 'line': d_line, 'line_id': d_line_id,
            'metric': d_metric, 'name': p_name,
        }) + ',"person_ids":'
        ref_p3 = ',' + _part({
            'revision': p_revision, 'rule_id': r_rule_id, 'rule_kind': p_rule_kind, 'safety': p_safety,
        }) + ',"session_ids":'
        ref_p4 = ',' + _part({
            'slot': slot, 'source_kind': p_source_kind, 'sources': source_dicts,
        }) + ',"start":'
        ref_p5 = ',' + _part({'starts_on': d_starts_on}) + '}'
        hdr_p1 = 'policy:{' + _part({'line': d_line, 'line_id': d_line_id}) + ',"ref":"'
        hdr_p2 = '",' + _part({'revision': p_revision, 'rule_id': policy['id'], 'slot': slot}) + '}'
        slot_entry = source_cache[slot_key] = (source_dicts, ref_p1, ref_p2, ref_p3, ref_p4, ref_p5, hdr_p1, hdr_p2)
    source_dicts, ref_p1, ref_p2, ref_p3, ref_p4, ref_p5, hdr_p1, hdr_p2 = slot_entry
    sorted_people = (list(person_ids) if isinstance(person_ids, (list, tuple)) and len(person_ids) <= 1
                     else sorted(set(person_ids))) if person_ids else []
    sorted_sessions = (list(session_ids) if isinstance(session_ids, (list, tuple)) and len(session_ids) <= 1
                       else sorted(set(session_ids))) if session_ids else []
    end_str = str(end) if end is not None else None
    start_str = str(start) if start is not None else None
    reference = {
        'amount': amount,
        'comparison': comparison,
        **({'count_bucket': p_bucket} if has_bucket else {}),
        'definition_hash': definition_hash,
        'end': end_str,
        'ends_on': ends_on,
        'kind': 'policy',
        'line': line_num,
        'line_id': line_id,
        'metric': metric,
        'name': p_name,
        'person_ids': sorted_people,
        'revision': p_revision,
        'rule_id': r_rule_id,
        'rule_kind': p_rule_kind,
        'safety': p_safety,
        'session_ids': sorted_sessions,
        'slot': slot,
        'source_kind': p_source_kind,
        'sources': source_dicts,
        'start': start_str,
        'starts_on': starts_on,
    }
    if not row:
        end_json = 'null' if end_str is None else json.dumps(end_str, separators=(',', ':'))
        start_json = 'null' if start_str is None else json.dumps(start_str, separators=(',', ':'))
        if not sorted_people:
            people_json = '[]'
        elif (len(sorted_people) == 1 and type(sorted_people[0]) is str
              and sorted_people[0].isascii() and sorted_people[0].isprintable()
              and '"' not in sorted_people[0] and '\\' not in sorted_people[0]):
            people_json = '["' + sorted_people[0] + '"]'
        else:
            people_json = json.dumps(sorted_people, separators=(',', ':'), default=str)
        if not sorted_sessions:
            sessions_json = '[]'
        else:
            sessions_json = json.dumps(sorted_sessions, separators=(',', ':'), default=str)
        encoded = (
            ref_p1 + end_json
            + ref_p2 + people_json
            + ref_p3 + sessions_json
            + ref_p4 + start_json
            + ref_p5
        )
        if data is not None:
            token = hashlib.sha256(encoded.encode()).hexdigest()
            data.setdefault('_solver_provenance', {}).setdefault(token, reference)
            return hdr_p1 + token + hdr_p2
        return 'policy:' + encoded
    encoded = json.dumps(reference, sort_keys=True, separators=(',', ':'), default=str)
    if data is not None:
        token = hashlib.sha256(encoded.encode()).hexdigest()
        data.setdefault('_solver_provenance', {}).setdefault(token, reference)
        header = {
            'line': line_num,
            'line_id': line_id,
            'ref': token,
            'revision': p_revision,
            'rule_id': policy['id'],
            'slot': slot,
        }
        encoded = json.dumps(header, sort_keys=False, separators=(',', ':'))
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
