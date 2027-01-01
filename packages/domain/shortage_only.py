"""Minimum additional duty evidence for an entire, unchanged Auto-schedule proposal."""
from .conditions import active_rules, with_older_limits
from .input_manifest import digest
from .quotas import workspace_quotas

STAGE = 'shortage_only'


def required(snapshot, *, active=None):
    policies = active if active is not None else active_rules(with_older_limits(snapshot))
    if not any(p['definition']['rule'].get('shortage_only') for p in policies):
        return False
    return any(p['definition']['rule'].get('shortage_only')
               for p in workspace_quotas(snapshot['workspace'], policies))


def counted_extras(validation):
    """Read the actual saved duties independently of the solver's decision variables."""
    report = validation.get('quota_report') if isinstance(validation, dict) else None
    if (not isinstance(report, dict) or validation.get('valid') is not True
            or report.get('complete') is not True or not isinstance(report.get('rows'), list)):
        return None
    total = 0
    for row in report['rows']:
        if not isinstance(row, dict):
            return None
        if row.get('shortage_only'):
            if (row.get('metric') != 'duties' or row.get('comparison') != 'minimum'
                    or row.get('severity') != 'mandatory'
                    or any(type(row.get(k)) not in (int, float) or not float(row[k]).is_integer()
                           for k in ('actual', 'amount'))):
                return None
            total += max(0, row['actual'] - row['amount'])
    return total


def complete_selection(result, additions, removals):
    # Reconciliation may reorder a supervisor and their trainees into a single bundle.
    return (sorted(additions) == list(range(len(result['additions'])))
            and sorted(removals) == list(range(len(result['removals']))))


def proof(result, preparation_key):
    """Only the full-model priority immediately following mandatory cover can certify a proposal."""
    rows = result.get('objectives')
    if (not preparation_key or not isinstance(rows, list) or len(rows) < 2
            or not all(isinstance(row, dict) for row in rows[:2])
            or result.get('diagnostic_proposal') is not False or result.get('checkpointed')
            or result.get('minimum_repair') or result.get('required_cover_repair')):
        return None
    cover, extras = rows[:2]
    if (cover.get('name') != 'coverage' or cover.get('value') != 0 or cover.get('proven_optimal') is not True
            or extras.get('name') != STAGE or extras.get('search_status') != 'OPTIMAL'
            or extras.get('proven_optimal') is not True or type(extras.get('value')) is not int
            or extras['value'] != counted_extras(result.get('validation'))):
        return None
    return {'minimum': extras['value'], 'binding': digest([
        preparation_key, cover, extras, result['additions'], result['removals']])}


def verified(snapshot, result):
    from packages.contracts.schemas import GenerationOptions
    from .solver_resume import resume_key

    if (snapshot.get('generation_engine') != 'cp_sat' or snapshot.get('diagnostic_proposal')
            or result.get('status') != 'candidate_feasible' or not result.get('shortage_proof')
            or result.get('input_fingerprint') != snapshot.get('fingerprint')):
        return False
    options = GenerationOptions.model_validate(snapshot.get('generation_options') or {})
    return result['shortage_proof'] == proof(result, resume_key(snapshot, options, False, False))
