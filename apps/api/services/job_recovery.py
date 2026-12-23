"""Actor-scoped next step for a run or rota check that stopped; it never starts one or decides a workflow.

The stored code decides the advice (contracts JOB_STOPS): run it again, do something first, or report it."""
from packages.contracts import schemas as s
from apps.api.auth import CATALOGUE_READ_ROLES


def recovery(actor, job, result, *, stale):
    """`job` is the public record: a check nobody started in time reads as failed before its row says so."""
    kind, failed = job['kind'], job['status'] == 'failed'
    if stale or kind not in s.JOB_STOPS or not failed and job['status'] != 'succeeded':
        return None
    status = (result or {}).get('status') if kind == 'generation' else None
    stored = job['error_code'] if failed else None
    code = s.job_stop_code(stored, status)
    if not code:
        return None
    stop = s.job_stop(kind, code)
    rules = code in {'SOLVER_RULE_INCOMPATIBLE', 'unsupported_rules', 'RANKED_TURNS_READ_ONLY'}
    owners, link = [], None
    if rules:
        owners = s.PERMISSIONS['rule.propose']
        link = '#rules' if actor.permits(*CATALOGUE_READ_ROLES) else None
    elif stop['advice'] != 'do_first':
        owners = s.PERMISSIONS['feedback.triage']
        link = '#system/feedback' if actor.permits(*s.PERMISSIONS['feedback.read_all']) else None
    return s.JobRecovery(
        cause_code=stored or code,
        action='review_rules' if rules else {'report': 'report_problem'}.get(stop['advice'], stop['advice']),
        message=stop['message'], owner_roles=list(owners), link_target=link).model_dump(mode='json')
