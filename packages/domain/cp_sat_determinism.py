"""Deterministic CP-SAT model build fingerprinting, drift detection, and safe recording (#4162).

Every deterministic model build hashes its complete canonical input, records its model structural
fingerprint (variable/constraint counts + canonical protobuf SHA-256) and PII-free refused choices
(shift_id, person_id, exclusion codes, rule_ids), and detects any divergence between two deterministic
builds of the same input within the same tenant scope.
"""
from collections import OrderedDict
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import logging
import threading

from ortools import __version__ as solver_version

from .solver_resume import SEMANTIC_PREPARATION_KEYS, _private_digest_value, in_memory_preparation_key
from .solver_rules import COMPILER_VERSION


log = logging.getLogger('rota.solver')

MAX_RECORDED_BUILDS = 256
MAX_RECORDED_DRIFTS = 64
MAX_SAVED_REFUSED_CHOICES = 50_000

# Additional private snapshot keys that directly alter the compiled CP-SAT model during repair/round checks.
_MODEL_PRIVATE_KEYS = (
    '_greedy_required_cover',
    '_minimum_repair_people',
    '_greedy_placements',
    '_repair_hint',
    '_repair_first_stage_bound',
    '_round_breaches',
)

# Tenant-scoped, bounded in-process baselines and detected drifts; declared in packages/contracts/tenancy.py.
_DETERMINISTIC_BUILDS: OrderedDict[tuple[tuple[str, str | None, str | None], str], tuple[dict, tuple[dict, ...]]] = OrderedDict()
_DETERMINISTIC_DRIFTS: OrderedDict[tuple[tuple[str, str | None, str | None], str], dict] = OrderedDict()
_LOCK = threading.Lock()


def _normalize_scope_id(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def tenant_scope(snapshot) -> tuple[str | None, str | None, str | None]:
    """Return the (organisation_id, department_id, workspace_id) tenant scope of *snapshot* (IDs only)."""
    organisation = snapshot.get('organisation') if isinstance(snapshot, dict) else None
    department = snapshot.get('department') if isinstance(snapshot, dict) else None
    workspace = snapshot.get('workspace') if isinstance(snapshot, dict) else None
    org_id = _normalize_scope_id(organisation.get('id') if isinstance(organisation, dict) else None)
    dept_id = (
        _normalize_scope_id(department.get('id') if isinstance(department, dict) else None)
        or _normalize_scope_id(workspace.get('department_id') if isinstance(workspace, dict) else None)
    )
    ws_id = _normalize_scope_id(workspace.get('id') if isinstance(workspace, dict) else None)
    return (org_id, dept_id, ws_id)


def _json_default(value):
    if isinstance(value, (set, frozenset)):
        return sorted(json.dumps(item, sort_keys=True, separators=(',', ':'), default=_json_default) for item in value)
    try:
        return _private_digest_value(value)
    except TypeError:
        pass
    try:
        return str(value)
    except Exception as exc:
        raise TypeError(f'unserializable:{type(value).__name__}') from exc


# Per-request operational metadata keys that never affect CP-SAT model preparation.
_NON_MODEL_REQUEST_KEYS = frozenset({
    'audit_watermark',
    'currency_hint',
    'run_context',
    'generation_request',
    'repair_unavailable',
    'repair_conflicts',
})


def deterministic_input_hash(
    snapshot,
    options,
    *,
    feasibility_only: bool = False,
    diagnostic_proposal: bool = False,
    for_reconciliation: bool = False,
    round_check: bool = False,
    ranked_check: bool = False,
    key: str | None = None,
) -> str | None:
    """Compute a canonical SHA-256 input hash covering all semantic model inputs, options, mode, and versions.

    Returns None (and logs a PII-free warning) if the input cannot be canonically serialized.
    """
    try:
        normalized = (
            {name: value for name, value in snapshot.items() if name not in _NON_MODEL_REQUEST_KEYS}
            if isinstance(snapshot, dict) else snapshot
        )
        memory_key = None
        if isinstance(normalized, dict) and isinstance(normalized.get('fingerprint'), str) and normalized['fingerprint']:
            try:
                memory_key = in_memory_preparation_key(
                    normalized, options, feasibility_only, diagnostic_proposal, key=key,
                )
            except Exception:
                memory_key = None
        extra_private = {
            name: normalized[name]
            for name in _MODEL_PRIVATE_KEYS
            if isinstance(normalized, dict) and name in normalized
        }
        mode = {
            'feasibility_only': bool(feasibility_only),
            'diagnostic_proposal': bool(diagnostic_proposal),
            'for_reconciliation': bool(for_reconciliation),
            'round_check': bool(round_check),
            'ranked_check': bool(ranked_check),
        }
        if memory_key is not None:
            payload = {
                'preparation_key': memory_key[3],
                'private_digest': memory_key[4],
                'extra_private': extra_private,
                'mode': mode,
            }
        else:
            public_inputs = {
                name: value for name, value in (normalized or {}).items()
                if not name.startswith('_') and name not in {
                    'generation_options', 'generation_defaults', 'generation_options_overridden',
                    'diagnostic_proposal', 'continuation', 'generation_manifest', 'effective_inputs',
                }
            }
            semantic_private = {
                name: normalized[name]
                for name in sorted(SEMANTIC_PREPARATION_KEYS)
                if isinstance(normalized, dict) and name in normalized
            }
            options_dump = options.model_dump(mode='json') if hasattr(options, 'model_dump') else dict(options or {})
            payload = {
                'inputs': public_inputs,
                'semantic_private': semantic_private,
                'extra_private': extra_private,
                'options': options_dump,
                'compiler': COMPILER_VERSION,
                'solver': solver_version,
                'mode': mode,
            }
        encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), default=_json_default).encode('utf-8')
        return hashlib.sha256(encoded).hexdigest()
    except Exception as exc:
        root_exc = exc.__cause__ if exc.__cause__ is not None else exc
        log.warning(
            'cp_sat_deterministic_input_hash_unavailable',
            extra={'error_code': type(root_exc).__name__},
        )
        return None


def model_fingerprint(model) -> dict | None:
    """Return the canonical structural fingerprint of a compiled CP-SAT model, or None if inspection fails."""
    try:
        proto = model.proto
        raw = str(proto).encode('utf-8')
        return {
            'variables': len(proto.variables),
            'constraints': len(proto.constraints),
            'proto_hash': hashlib.sha256(raw).hexdigest(),
        }
    except Exception as exc:
        log.warning('cp_sat_model_fingerprint_unavailable', extra={'error_code': type(exc).__name__})
        return None


def extract_refused_choices(evidence) -> tuple[list[dict], str, int]:
    """Extract sorted, PII-free refused person-session choices from candidate evidence.

    Only IDs and machine codes are kept (`shift_id`, `person_id`, `codes`, `rule_ids`).
    """
    refused = []
    for row in evidence or ():
        if not isinstance(row, dict) or row.get('eligible_and_available') or row.get('fixed'):
            continue
        shift_id = row.get('shift_id')
        person_id = row.get('person_id')
        if shift_id is None or person_id is None:
            continue
        exclusions = row.get('exclusions') or ()
        codes = sorted({str(item['code']) for item in exclusions if isinstance(item, dict) and item.get('code')})
        rule_ids = sorted({str(item['rule_id']) for item in exclusions if isinstance(item, dict) and item.get('rule_id')})
        refused.append({
            'shift_id': str(shift_id),
            'person_id': str(person_id),
            'codes': codes,
            'rule_ids': rule_ids,
        })
    refused.sort(key=lambda item: (item['shift_id'], item['person_id'], tuple(item['codes']), tuple(item['rule_ids'])))
    refused_hash = hashlib.sha256(
        json.dumps(refused, sort_keys=True, separators=(',', ':')).encode('utf-8')
    ).hexdigest()
    return refused[:MAX_SAVED_REFUSED_CHOICES], refused_hash, len(refused)


def _refused_diff(baseline_refused, observed_refused) -> dict | None:
    if baseline_refused is None:
        return None
    baseline_map = {(row['shift_id'], row['person_id']): row for row in baseline_refused}
    observed_map = {(row['shift_id'], row['person_id']): row for row in observed_refused}
    only_in_observed = [
        observed_map[key] for key in sorted(observed_map.keys() - baseline_map.keys())
    ]
    only_in_baseline = [
        baseline_map[key] for key in sorted(baseline_map.keys() - observed_map.keys())
    ]
    changed_reasons = [
        {'shift_id': key[0], 'person_id': key[1], 'baseline': baseline_map[key], 'observed': observed_map[key]}
        for key in sorted(observed_map.keys() & baseline_map.keys())
        if baseline_map[key] != observed_map[key]
    ]
    return {
        'only_in_observed': only_in_observed,
        'only_in_baseline': only_in_baseline,
        'changed_reasons': changed_reasons,
    }


def compare_builds(
    baseline: dict,
    observed: dict,
    *,
    observed_refused=(),
    baseline_refused=None,
    tenant: tuple[str | None, str | None, str | None] = (None, None, None),
    input_fingerprint: str | None = None,
    compiler_version: str | None = None,
    solver_version_str: str | None = None,
    source: str = 'in_process',
    baseline_job_id: str | None = None,
) -> dict | None:
    """Compare two deterministic build summaries; return a PII-free drift diagnostic when they differ."""
    fields = ('variables', 'constraints', 'proto_hash', 'refused_choices_count', 'refused_choices_hash')
    if all(baseline.get(field) == observed.get(field) for field in fields):
        return None
    org_id, dept_id, ws_id = tenant
    saved_refused = list(observed_refused)[:MAX_SAVED_REFUSED_CHOICES]
    drift = {
        'source': source,
        'organisation_id': org_id,
        'department_id': dept_id,
        'workspace_id': ws_id,
        'input_hash': observed.get('input_hash'),
        'input_fingerprint': input_fingerprint,
        'compiler_version': compiler_version or COMPILER_VERSION,
        'solver_version': solver_version_str or solver_version,
        'detected_at': datetime.now(timezone.utc).isoformat(),
        'baseline': {field: baseline.get(field) for field in fields},
        'observed': {field: observed.get(field) for field in fields},
        'variable_delta': int(observed['variables']) - int(baseline['variables']),
        'constraint_delta': int(observed['constraints']) - int(baseline['constraints']),
        'refused_choices': saved_refused,
        'refused_choices_truncated': int(observed.get('refused_choices_count', 0)) > len(saved_refused),
    }
    if baseline_job_id is not None:
        drift['baseline_job_id'] = str(baseline_job_id)
    diff = _refused_diff(baseline_refused, saved_refused)
    if diff is not None:
        drift['refused_choices_diff'] = diff
    return drift


def _log_drift(drift: dict) -> None:
    log.error(
        'cp_sat_deterministic_model_drift',
        extra={
            'source': drift.get('source'),
            'organisation_id': drift.get('organisation_id'),
            'department_id': drift.get('department_id'),
            'workspace_id': drift.get('workspace_id'),
            'input_hash': drift.get('input_hash'),
            'input_fingerprint': drift.get('input_fingerprint'),
            'baseline_proto_hash': drift['baseline'].get('proto_hash'),
            'observed_proto_hash': drift['observed'].get('proto_hash'),
            'variable_delta': drift.get('variable_delta'),
            'constraint_delta': drift.get('constraint_delta'),
            'baseline_refused_choices': drift['baseline'].get('refused_choices_count'),
            'observed_refused_choices': drift['observed'].get('refused_choices_count'),
            'baseline_job_id': drift.get('baseline_job_id'),
        },
    )


def observe_deterministic_build(
    snapshot,
    options,
    model,
    evidence,
    *,
    feasibility_only: bool = False,
    diagnostic_proposal: bool = False,
    for_reconciliation: bool = False,
    round_check: bool = False,
    ranked_check: bool = False,
    key: str | None = None,
) -> tuple[dict | None, dict | None]:
    """Fingerprint a deterministic model build and detect/record any divergence against the tenant baseline."""
    try:
        scope = tenant_scope(snapshot)
        input_hash = deterministic_input_hash(
            snapshot,
            options,
            feasibility_only=feasibility_only,
            diagnostic_proposal=diagnostic_proposal,
            for_reconciliation=for_reconciliation,
            round_check=round_check,
            ranked_check=ranked_check,
            key=key,
        )
        if input_hash is None:
            return None, None
        fp = model_fingerprint(model)
        if fp is None:
            return None, None
        refused, refused_hash, refused_count = extract_refused_choices(evidence)
        build_summary = {
            'input_hash': input_hash,
            'variables': fp['variables'],
            'constraints': fp['constraints'],
            'proto_hash': fp['proto_hash'],
            'refused_choices_count': refused_count,
            'refused_choices_hash': refused_hash,
        }
        org_id = scope[0]
        if not org_id:
            # Fail closed when organisation_id is absent/blank: never read or write process-wide tenant caches.
            return build_summary, None
        cache_key = ((org_id, scope[1], scope[2]), input_hash)
        drift = None
        with _LOCK:
            existing = _DETERMINISTIC_BUILDS.get(cache_key)
            if existing is None:
                _DETERMINISTIC_BUILDS[cache_key] = (build_summary, tuple(refused))
                while len(_DETERMINISTIC_BUILDS) > MAX_RECORDED_BUILDS:
                    _DETERMINISTIC_BUILDS.popitem(last=False)
            else:
                _DETERMINISTIC_BUILDS.move_to_end(cache_key)
                baseline_summary, baseline_refused = existing
                drift = compare_builds(
                    baseline_summary,
                    build_summary,
                    observed_refused=refused,
                    baseline_refused=baseline_refused,
                    tenant=scope,
                    input_fingerprint=snapshot.get('fingerprint') if isinstance(snapshot, dict) else None,
                    source='in_process',
                )
                if drift is not None:
                    _DETERMINISTIC_DRIFTS[cache_key] = deepcopy(drift)
                    _DETERMINISTIC_DRIFTS.move_to_end(cache_key)
                    while len(_DETERMINISTIC_DRIFTS) > MAX_RECORDED_DRIFTS:
                        _DETERMINISTIC_DRIFTS.popitem(last=False)
        if drift is not None:
            _log_drift(drift)
        return build_summary, drift
    except Exception as exc:
        log.warning('cp_sat_determinism_observation_unavailable', extra={'error_code': type(exc).__name__})
        return None, None


def recorded_drifts(*, organisation_id: str | None, department_id: str | None = None,
                    workspace_id: str | None = None) -> list[dict]:
    """Return saved drift diagnostics strictly for the named tenant scope."""
    org_filter = _normalize_scope_id(organisation_id)
    if not org_filter:
        raise ValueError('organisation_id is required to read deterministic drift diagnostics')
    dept_filter = _normalize_scope_id(department_id) if department_id is not None else None
    ws_filter = _normalize_scope_id(workspace_id) if workspace_id is not None else None
    with _LOCK:
        matches = []
        for ((org_id, dept_id, ws_id), _), record in _DETERMINISTIC_DRIFTS.items():
            if org_id != org_filter:
                continue
            if department_id is not None and dept_id != dept_filter:
                continue
            if workspace_id is not None and ws_id != ws_filter:
                continue
            matches.append(deepcopy(record))
        return matches


def clear_recorded_determinism_state(*, organisation_id: str | None = None) -> None:
    """Clear in-process deterministic build baselines and recorded drifts (for one tenant or all in tests)."""
    with _LOCK:
        if organisation_id is None:
            _DETERMINISTIC_BUILDS.clear()
            _DETERMINISTIC_DRIFTS.clear()
            return
        org_filter = _normalize_scope_id(organisation_id)
        if not org_filter:
            return
        for store in (_DETERMINISTIC_BUILDS, _DETERMINISTIC_DRIFTS):
            for key in [k for k in store if k[0][0] == org_filter]:
                del store[key]
