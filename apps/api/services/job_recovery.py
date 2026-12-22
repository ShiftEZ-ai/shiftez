"""Actor-scoped next step for evidenced generation failures; it never starts a run or decides a workflow.

The stored error code tells a run whose worker was lost (run it again) from a fault that repeats (report it)."""
from packages.contracts import schemas as s
from apps.api.auth import CATALOGUE_READ_ROLES


def recovery(actor, job, result, *, stale):
    if stale or job.kind != 'generation' or job.status not in {'succeeded', 'failed'}:
        return None
    code = (result or {}).get('status')
    if code == 'unsupported_rules':
        return s.JobRecovery(cause_code=code, action='review_rules', owner_roles=list(s.PERMISSIONS['rule.propose']),
            link_target='#rules' if actor.permits(*CATALOGUE_READ_ROLES) else None).model_dump(mode='json')
    fault = code in {'implementation_error', 'translation_error', 'model_invalid'}
    interrupted = not fault and job.status == 'failed' and job.error_code in s.RUN_INTERRUPTED['error_codes']
    if fault or job.status == 'failed' and job.error_code:
        return s.JobRecovery(cause_code=job.error_code or code, action='run_again' if interrupted else 'report_problem',
            message=s.RUN_INTERRUPTED['message'] if interrupted else None,
            owner_roles=list(s.PERMISSIONS['feedback.triage']),
            link_target='#system/feedback' if actor.permits(*s.PERMISSIONS['feedback.read_all']) else None).model_dump(mode='json')
    return None
