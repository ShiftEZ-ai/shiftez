"""Bounded precheck evidence for live scheduling progress, without finding descriptions."""
from packages.contracts.schemas import AUTOSCHEDULE_PRECHECK_LIMITS
from .validation import failure_class_for, remediation_type_for


def precheck_issues(findings, classification, previous=()):
    groups = {(issue['classification'], issue['code']): {**issue, 'samples': list(issue['samples'])}
              for issue in previous}
    default_severity = 'error' if classification == 'blocking' else 'warning'
    for finding in findings:
        code = finding['code']
        fc = finding.get('failure_class') or failure_class_for(code)
        rt = finding.get('remediation_type') or remediation_type_for(code, detail=finding.get('detail'))
        evidence_state = finding.get('evidence_state')
        finding_severity = 'error' if (classification == 'blocking' or finding.get('severity') == 'error') else default_severity
        group = groups.setdefault((classification, code),
            {'classification': classification, 'severity': finding_severity, 'failure_class': fc, 'remediation_type': rt,
             'rule_version': finding.get('rule_version'), 'code': code, 'count': 0, 'samples': []})
        if finding_severity == 'error':
            group['severity'] = 'error'
        group['count'] += 1
        if group.get('rule_version') is None and finding.get('rule_version') is not None:
            group['rule_version'] = finding['rule_version']
        # A group has no finding key of its own. One unknown record is enough to ask for it.
        if evidence_state and group.get('evidence_state') != 'unknown':
            group['evidence_state'] = evidence_state
        for field in ('owner_roles', 'remediation_path'):
            if finding.get(field):
                group.setdefault(field, finding[field])
        sample = {key: finding[key] for key in ('shift_id', 'person_id', 'rule_id', 'maximum_rule_id') if finding.get(key)}
        if finding.get('source_kind') == 'fact':
            sample.pop('rule_id', None)
        if sample and sample not in group['samples'] and len(group['samples']) < AUTOSCHEDULE_PRECHECK_LIMITS['samples']:
            group['samples'].append(sample)
    return [groups[key] for key in sorted(groups)[:AUTOSCHEDULE_PRECHECK_LIMITS['issues']]]
