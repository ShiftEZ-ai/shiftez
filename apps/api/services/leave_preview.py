"""Compare a single visible rota against the same inputs plus proposed leave, entirely in memory."""
from sqlalchemy import select
from sqlalchemy.orm import defer

from apps.api import models as m
from apps.api.auth import department_person, require_role
from apps.api.errors import require
from apps.api.snapshots import DomainSnapshot, domain_snapshot
from packages.contracts import schemas as s
from packages.domain.finding_causes import SUPERVISION_CODES
from packages.domain.finding_identity import finding_key
from packages.domain.generation import PLACEMENT_GAPS
from packages.domain.quotas import quota_identity
from packages.domain.validation import evaluate, finding_observations
from .availability import availability_values
from .common import scoped
from .schedule import LIVE, own_rota


def prepare(db, actor, workspace_id, value):
    require_role(actor, 'coordinator')
    workspace = scoped(db, m.Workspace, workspace_id, actor,
                       options=(defer(m.Workspace.validation), defer(m.Workspace.review_snapshot)))
    require(workspace.archived_at is None and workspace.status in (*LIVE, 'published')
            and db.scalar(select(m.Workspace.id).where(m.Workspace.id == workspace.id, own_rota())),
            'NOT_FOUND', 'Record not found', 404)
    people = set(value.person_ids)
    require(len(people) == len(value.person_ids), 'DUPLICATE_PERSON', 'Choose each person once.')
    visible = db.scalars(select(m.Person.id).where(m.Person.id.in_(people),
        department_person(actor.organisation_id, actor.department_id)))
    require(people == set(visible), 'NOT_FOUND', 'Person not found', 404)
    facts = availability_values(db, actor, value)
    source = domain_snapshot(db, workspace, operational=workspace.status == 'published',
                             include_manifest=False, include_objectives=False, include_fairness=False)
    require(people <= source['people'].keys(), 'INVALID_SCOPE', 'Choose people in this rota.')
    proposed = [{**facts, 'id': f'preview:{pid}', 'person_id': pid, 'department_id': actor.department_id,
                 'kind': value.kind, 'start': value.start.isoformat(), 'end': value.end.isoformat(),
                 'retracted': False, 'status': 'approved'} for pid in value.person_ids]
    return source, proposed


def _findings(check, focus, people):
    """Compare substance before projecting. Never send raw evidence, policy text or other people's IDs."""
    result = {}
    for finding in finding_observations(check):
        code = finding['code']
        if finding.get('shift_id') not in focus:
            continue
        if code in SUPERVISION_CODES:
            area = 'supervision'
        elif code in PLACEMENT_GAPS:
            area = 'cover'
        elif code == 'UNAVAILABLE' and finding.get('person_id') in people:
            area = 'unavailable'
        else:
            continue
        detail = finding.get('detail') or {}
        required, available = ('minimum_minutes', 'observed_minutes') if code == 'HANDOVER_OVERLAP' else ('required', 'available')
        result[finding_key(finding)] = dict(area=area, code=code, severity=finding['severity'],
            start=finding.get('start'), end=finding.get('end'),
            required=detail.get(required), available=detail.get(available))
    return result


def _quota_rows(report, people):
    return {(row['person_id'], quota_identity(row)): row for row in report['rows'] if row['person_id'] in people}


def _quota_value(row):
    return {field: row[field] for field in s.LeaveQuotaValue.model_fields} if row else None


def compare(source, proposed):
    # As in snapshot acquisition, only blocking types enter availability. Rebuild the person index and
    # dynamic series state in evaluate; never mutate the baseline or re-use an assignment-only trial cache.
    blocks = proposed[0]['counts_as_unavailable']
    overlay = DomainSnapshot(source, read_quality=dict(getattr(source, 'read_quality', {})))
    overlay.pop('_person_rows', None)
    overlay['rotation_leave_availability'] = [*source['rotation_leave_availability'], *proposed]
    if blocks:
        overlay['availability'] = [*source['availability'], *proposed]
    people = {row['person_id'] for row in proposed}
    focus = set(source['focus_ids'])
    hours = {}

    def check(data):
        outcome = evaluate(data, explain_findings=False, include_fairness_goals=False, workload_hours_cache=hours)
        # No applicable quotas normally means no report. Unknown published rules invalidate even an empty check.
        return _findings(outcome, focus, people), outcome.get('quota_report'), outcome.get('rules_note')

    old, previous, old_note = check(source)
    new, current, new_note = check(overlay)
    rules_note = old_note or new_note
    complete = not rules_note and all(report is None or report['complete'] for report in (previous, current))
    changes = []
    if complete:
        left = _quota_rows(previous, people) if previous else {}
        right = _quota_rows(current, people) if current else {}
        for key, row in (left | right).items():
            before, after = _quota_value(left.get(key)), _quota_value(right.get(key))
            if before != after:
                changes.append(dict(person_id=row['person_id'], starts_on=row['starts_on'], ends_on=row['ends_on'],
                                    metric=row['metric'], comparison=row['comparison'], before=before, after=after))
    return dict(counts_as_unavailable=blocks, rules_note=rules_note, quotas_complete=complete, quota_changes=changes,
                before=[v for k, v in old.items() if k not in new],
                after=[v for k, v in new.items() if k not in old])
