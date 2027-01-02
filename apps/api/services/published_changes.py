"""Publication deltas share the draft validator and the ordinary independent review workflow."""
import copy
import json
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime
from sqlalchemy import Text, and_, cast, func, inspect, or_, select
from sqlalchemy.orm import aliased, object_session
from sqlalchemy.orm.exc import UnmappedInstanceError

from apps.api import models as m
from apps.api.auth import department_roles, require_role
from apps.api.db import current_request_parent
from apps.api.errors import require
from apps.api.serialization import json_value, published_change_settings, record
from apps.api.snapshots import (
    COVER_AUTHORITY_KEYS,
    COVER_EVIDENCE_FIELDS,
    COVER_EVIDENCE_FORMAT,
    FAIRNESS_QUALIFICATION_KEYS,
    _verified_baseline,
    domain_snapshot,
    issued_type_definition,
    project_series_shifts,
    shift_records,
    snapshot_hash,
    workspace_content,
    workspace_shifts,
)
from packages.contracts import schemas as s
from packages.domain import leadership
from packages.domain.assignment_override import assignment_override_allowed
from packages.domain.candidate_evidence import candidate_evidence
from packages.domain.participation import depends_on, hand_over, without
from packages.domain.published_problems import ABSENCE_OPEN_POINT_ORDER, absence_open_points, stops_change
from packages.domain.time import DEFAULT_TIME_ZONE, aware, local_midnight
from packages.domain.validation import STAFFING_RULE_KINDS, finding_observations

from . import (
    former_staff,
    notification_audience,
    planning,
    pwa,
    reviews,
    schedule,
    swaps,
    wishes,
)
from .common import bump_inputs, expected, history, outbox, scoped, supersede_outbox
from .duty_types import visible_changes
from .leave_disclosure import leave_wording, with_leave_wording
from .planning_preparation import command_id, command_time
from .workspace_access import access_record

PUBLISHED_CHECK_VERSION = 10
COVER_RULE_KINDS = STAFFING_RULE_KINDS | {'restriction', 'supervision_limit', 'spread_evenly', 'team_lead_requirement', 'handover_overlap'}


def slot(row):
    return (row['assignment_type_id'], row['location_id'], aware(row['start']), aware(row['end']),
            tuple(sorted(row['service_ids'])))


def pairs(before, after):
    """Identity first; legacy clones use recurrence/content before singleton slot fallback."""
    old, new = list(before), list(after)
    for key_of, identical in ((lambda r: r.get('lineage_id') or r['id'], False),
                   (lambda r: (r['series_id'], r.get('occurrence_on')) if r.get('series_id') else None, False),
                   (lambda r: snapshot_hash([swaps.semantic_content([r]), r.get('series_snapshot')]), True),
                   (slot, False)):
        if not old or not new:
            break
        a, b = defaultdict(list), defaultdict(list)
        for row in old:
            key = key_of(row)
            if key is not None:
                a[key].append(row)
        for row in new:
            key = key_of(row)
            if key is not None:
                b[key].append(row)
        matched_old, matched_new = set(), set()
        for key in sorted(a.keys() & b.keys(), key=str):
            # Identical legacy duplicates are interchangeable; ambiguous changed rows stay explicit.
            count = min(len(a[key]), len(b[key])) if identical else 0
            if len(a[key]) == len(b[key]) == 1:
                count = 1
            for left, right in zip(a[key][:count], b[key][:count]):
                matched_old.add(left['id'])
                matched_new.add(right['id'])
                yield left, right
        old = [r for r in old if r['id'] not in matched_old]
        new = [r for r in new if r['id'] not in matched_new]
    yield from ((r, None) for r in old)
    yield from ((None, r) for r in new)


def _stored_duty_changed(a, b):
    return (a is None or b is None or not swaps.same_semantic_shift(a, b)
            or a.get('series_snapshot') != b.get('series_snapshot'))


def _duty_changed(a, b):
    return _stored_duty_changed(a, b) or a.get('closed', False) != b.get('closed', False)


def delta(before, after):
    return [{'before': a, 'after': b} for a, b in pairs(before, after) if _duty_changed(a, b)]


def active_change(change):
    return change['status'] != 'withdrawn'


def change_list_owners(row):
    """Withdrawn entries still identify their workspace, but no longer exclude other amendments."""
    yield row.workspace_id
    for change in row.changes:
        yield change['workspace_id']


def has_active_changes(row):
    return any(active_change(c) for c in row.changes)


def publication_swap(workspace_id, publication_id):
    return select(m.SwapRequest.id).where(m.SwapRequest.workspace_id == workspace_id,
                                          m.SwapRequest.publication_id == publication_id)


def department_published_change_settings(db, department_id):
    return published_change_settings(db.get(m.Department, department_id).display_settings)


def department_older_problems_stop(db, department_id):
    return department_published_change_settings(db, department_id)['older_problems_stop']


def department_absence_can_publish_uncovered(db, department_id):
    return department_published_change_settings(db, department_id)['absence_can_publish_uncovered']


def published_change_settings_for(workspace, db=None):
    """The department's settings for a published change (#4952): live while draft, pinned in `review_snapshot` from send through approval."""
    snap = (getattr(workspace, 'review_snapshot', None) or {}) if getattr(workspace, 'status', None) in {'submitted', 'approved'} else {}
    resolved, missing = {}, []
    for key in s.PUBLISHED_CHANGE_DEFAULTS:
        brought = getattr(workspace, key, None)
        if brought is not None:
            resolved[key] = brought
        elif (stored := snap.get(key)) is not None:
            resolved[key] = stored
        else:
            missing.append(key)
    if missing:
        session = db
        if session is None and workspace is not None:
            try:
                session = object_session(workspace)
            except UnmappedInstanceError:
                session = None
        dept_id = getattr(workspace, 'department_id', None)
        live = (department_published_change_settings(session, dept_id)
                if session is not None and dept_id is not None else s.PUBLISHED_CHANGE_DEFAULTS)
        for key in missing:
            resolved[key] = live[key]
    return resolved


def older_problems_stop(workspace, db=None):
    """Whether a mandatory problem the published rota had already stops this change. The one place that says so: the department's
    setting as it is now until the change is sent, which writes that value down (`lifecycle`), and from then on the written one."""
    return published_change_settings_for(workspace, db)['older_problems_stop']


def absence_can_publish_uncovered(workspace, db=None):
    """Whether an absence alone can be sent before somebody covers it, with explicit approver confirmation of each open point (#4952)."""
    return published_change_settings_for(workspace, db)['absence_can_publish_uncovered']


def only_absences(db, workspace, data):
    """Who is reported absent, where this change does nothing else; nobody otherwise. What it holds decides, not how it
    began: a returned change can be edited by hand."""
    from .rota_adjustments import inherited_adjustments
    publication = db.get(m.Publication, workspace.base_publication_id)
    if any((getattr(workspace, field) or []) != inherited_adjustments(publication, field) for field in ('rule_adjustments', 'target_overrides')):
        return set()
    # A reason given for a problem of this change (it names its cause) is how a gap is sent; an advice waved through is an edit.
    if any(not row.get('cause_id') for row in workspace.accepted_issues or []):
        return set()
    if not data.get('_staged_absences'):
        return set()
    own = {row['id']: row for row in data['shifts'] if row.get('workspace_id') == data['workspace']['id']}
    published, left = data['_published_sessions'], set()
    if own.keys() != {row['id'] for row in published}:
        return set()
    away = {}
    for row in data['availability']:
        if row.get('id') in data['_staged_absences']:
            away.setdefault(row['person_id'], []).append((aware(row['start']), aware(row['end'])))
    for row in published:
        now = own[row['id']]
        if now is row:
            continue
        people = {p['person_id'] for p in now['participants']}
        # The trainees of whoever is absent stay without them: that is the absence itself. Naming somebody else is a change.
        gone = {p['person_id'] for p in row['participants']} - people
        stay = [{**p, 'supervisor_person_id': None} if p['supervisor_person_id'] in gone else p
                for p in row['participants'] if p['person_id'] in people]
        if (not all(any(start <= aware(p['start']) and aware(p['end']) <= end for start, end in away.get(p['person_id'], ()))
                    for p in row['participants'] if p['person_id'] not in people)
                or not swaps.same_semantic_shift({**row, 'participants': stay} if gone else row, now)
                or row.get('series_snapshot') != now.get('series_snapshot')):
            return set()
        left |= gone
    return left


def with_older_problems_setting(workspace, check, stops=None, *, absence_uncovered=None):
    """A check of a published change, read with the settings that hold for it now, and how many problems stop it then.

    An absence alone passes beside older problems: it makes none of them worse, and follows `absence_can_publish_uncovered`
    even when `older_problems_stop` is strict (#4952)."""
    if (check or {}).get('scope') != 'published_changes':
        return check
    only_abs = bool(check.get('only_absences'))
    if stops is None or (only_abs and absence_uncovered is None):
        settings = published_change_settings_for(workspace) if workspace is not None else {}
        if stops is None:
            stops = settings.get('older_problems_stop', False)
        if absence_uncovered is None:
            absence_uncovered = settings.get('absence_can_publish_uncovered', True)
    stops = bool(stops) and not only_abs
    uncovered = bool(absence_uncovered) and only_abs
    if (check.get('older_problems_stop') == stops
            and check.get('absence_can_publish_uncovered') == uncovered
            and 'stopping_count' in check):
        return check
    check = {**check, 'older_problems_stop': stops, 'absence_can_publish_uncovered': uncovered}
    return {**check, 'stopping_count': sum(stops_change(check, f) for f in check.get('change_findings', check['findings']))}


with_published_change_settings = with_older_problems_setting


def stopping_problems(workspace, check):
    """The mandatory problems that stop this change."""
    check = with_older_problems_setting(workspace, check)
    return [f for f in check.get('change_findings', check['findings']) if stops_change(check, f)]


def only_new_problems(db, workspace, findings):
    """What an exchange within a published rota causes or makes worse, of the `findings` it would be refused for.

    The edit check names a limit by the duty it falls on, so a limit no further exceeded looks new with other duties."""
    if not findings or not workspace.base_publication_id or older_problems_stop(workspace):
        return findings
    from packages.domain.published_problems import problem_key
    from packages.domain.validation import finding_observations

    from .planning import revalidate

    older, others = set(), set()
    for finding in finding_observations(revalidate(db, workspace, store=False)):
        (older if finding.get('already_published') else others).add(problem_key(finding))
    return [f for f in findings if problem_key(f) not in older - others]  # of two equal ones the second can be new


def exchange_may_pass(workspace, findings):
    """Whether two duties exchanged in one step can pass where this edit is refused: an edit is compared with the draft
    just before it, so the second half of an exchange looks like one duty more."""
    from packages.domain.published_problems import WINDOWS
    if workspace is None or not workspace.base_publication_id:  # no rota at hand, or none that changes a published one
        return False
    return all(f.get('code') in WINDOWS for f in findings) and not older_problems_stop(workspace)


def owns_publication_changes(db, workspace, publication):
    row = change_list(db, publication.id)
    if row and workspace.id in change_list_owners(row):
        return True
    if db.scalar(publication_swap(workspace.id, publication.id)):
        return True
    return (not row or not has_active_changes(row)) and (
        getattr(workspace, 'base_publication_id', None) == publication.id
        and getattr(workspace, 'archived_at', None) is None
        and getattr(workspace, 'status', None) in schedule.LIVE)


def _cover_policies(data, policies, department_id, shifts):
    from packages.domain.validation import session_matches, within_dates

    cover = [p for p in policies if p['department_id'] == department_id
             and p['definition']['rule']['kind'] in COVER_RULE_KINDS]
    if shifts is None:
        return cover
    if not shifts:
        return []
    zone = data['organisation']['timezone']
    duties = [(sh, aware(sh['start']), aware(sh['end'])) for sh in shifts]
    start = min(a for _, a, _ in duties)
    end = max(b for _, _, b in duties)
    # A cover obligation can reach a duty even if nobody on it matches Who.
    return [p for p in cover if within_dates(p, start, end, zone)
            and any(within_dates(p, a, b, zone) and session_matches(data, p['definition'].get('scope') or {}, sh)
                    for sh, a, b in duties)]


def cover_comparison_policies(data, department_id, shifts):
    from packages.domain.conditions import active_rules, scope_tree, selector_sources

    active = data.get('_active_policies')
    policies = [p for p in (active_rules(data) if active is None else active)
                if p['department_id'] == department_id]
    roots = _cover_policies(data, policies, department_id, shifts)
    # Legacy overrides can refer to a different kind. Catalogue selectors use the source descriptors on their copies.
    selected, source_keys, cache, pending = {id(p) for p in roots}, set(), {}, list(roots)
    while pending:
        tree = scope_tree(pending.pop()['definition'].get('scope') or {})
        for source in selector_sources(policies, tree, cache):
            if 'key' in source:
                source_keys.add(source['key'])
            elif 'rule' in source['definition'] and id(source) not in selected:
                selected.add(id(source))
                pending.append(source)
    fields = ('id', 'department_id', 'status', 'active', 'starts_on', 'ends_on', 'revision',
              'definition', 'template_line', '_legacy_own_lines', '_protected_interval')
    result, descriptors = [], {}
    for policy in policies:
        if id(policy) not in selected:
            continue
        row = {key: policy[key] for key in fields if key in policy}
        if sources := policy.get('_catalogue_sources'):
            if id(sources) not in descriptors:
                descriptors[id(sources)] = {key: source for key, source in sources.items() if key in source_keys}
            row['_catalogue_sources'] = descriptors[id(sources)]
        result.append(row)
    return result


def _cover_lines(policies):
    lines = defaultdict(list)
    for policy in policies:
        definition = policy['definition']
        rule, scope = definition['rule'], definition.get('scope') or {}
        key = json.dumps(json_value((policy.get('starts_on'), policy.get('ends_on'), scope, rule,
                                    definition.get('severity'), policy.get('_protected_interval'))), sort_keys=True)
        lines[key].append(policy)
    return lines


def _changed_cover_lines(data, previous, department_id, *, shifts=None):
    from packages.domain.validation import session_scope

    current, issued = (_cover_lines(_cover_policies(context, context['policies'], department_id, shifts))
                       for context in (data, previous))
    result = []
    for context, lines, other in ((previous, issued, current), (data, current, issued)):
        for key, policies in lines.items():
            matched = len(other.get(key, ()))
            for index, policy in enumerate(policies):
                definition = policy['definition']
                scope = definition.get('scope') or {}
                # A live safety selector can bind differently even when the published rule has the same settings.
                if index < matched and not (context is data and scope.get('_current_safety_scope')):
                    continue
                if definition['rule']['kind'] != 'restriction':
                    # Who selects who counts. Where still selects duties with nobody from Who or its trigger.
                    policy = {**policy, 'definition': {**definition, 'scope': session_scope(scope)}}
                result.append((context, policy))
    return result


def _duty_rule_changed(shift, definition, lines):
    from packages.domain.validation import policy_applies

    start, end = aware(shift['start']), aware(shift['end'])
    for context, policy in lines:
        rule = policy['definition']['rule']
        if rule['kind'] == 'restriction':
            if any(policy_applies(context, policy, p['person_id'], shift, aware(p['start']), aware(p['end']))
                   for p in shift['participants']):
                return True
        elif ((rule['kind'] not in {'supervision_limit', 'spread_evenly'} or definition.get('supervision'))
              and policy_applies(context, policy, None, shift, start, end)):
            return True
    return False


def _issued_cover_context(db, workspace, publication, issued, data):
    from apps.api.snapshots import policies_as_of, scheduling_inputs
    from packages.domain.conditions import active_rules, with_tags
    from packages.domain.validation import cover_role_context, index_person_rows

    qualifications = issued.get('fairness_qualification') or {}
    frozen = qualifications.get('cover')
    previous = {key: value for key, value in data.items() if key not in COVER_AUTHORITY_KEYS}
    previous.update({key: qualifications[key] for key in FAIRNESS_QUALIFICATION_KEYS if key in qualifications})
    if 'cover' in qualifications:
        if (not isinstance(frozen, dict) or frozen.get('format') not in (1, COVER_EVIDENCE_FORMAT)
                or any(not isinstance(qualifications.get(key), list) for key in FAIRNESS_QUALIFICATION_KEYS)
                or any(not isinstance(frozen.get(key), shape) for key, shape in COVER_EVIDENCE_FIELDS.items())
                or not issued.get('timezone') or 'week_start' not in issued):
            return None
        if (any(p['definition']['rule'].get('leave_buffer_days') for p in frozen['policies'])
                and any('leave_buffer' not in row for row in frozen['availability'])):
            return None
        if frozen['format'] == COVER_EVIDENCE_FORMAT:
            authority = frozen.get('authority')
            if (not isinstance(authority, dict)
                    or any(key not in COVER_AUTHORITY_KEYS or not isinstance(rows, dict) for key, rows in authority.items())):
                return None
            previous.update(authority)
        previous.update({key: frozen[key] for key in COVER_EVIDENCE_FIELDS})
        previous['organisation'] = {**data['organisation'], 'timezone': issued['timezone'],
                                    'week_start': issued['week_start']}
        previous['staffing_role_bindings'] = issued.get('staffing_role_bindings', {})
        previous['type_lead_ownership'] = issued.get('leadership', {}).get('type_lead_ownership', [])
        previous['date_sets'] = issued.get('date_sets', {})
        previous['locations'] = {**data['locations'], **issued.get('locations', {})}
        previous['_person_rows'] = index_person_rows(previous)
        commitments = {pid: [(sid, aware(a), aware(b)) for sid, a, b in rows]
                       for pid, rows in frozen['commitments'].items()}
        return cover_role_context(previous, previous['policies'], commitments=commitments)
    if getattr(publication, 'created_at', None) is None:
        return None
    previous['_person_rows'] = index_person_rows(previous)
    department_ids = [workspace.department_id]
    previous.update(scheduling_inputs(db, department_ids, publication.created_at))
    previous['policies'] = policies_as_of(db, None, publication.created_at, department_ids=department_ids,
                                         bindings=previous['source_bindings'])
    previous.pop('_active_policies', None)
    previous.pop('_catalogue_v2_materialized', None)
    previous['people'] = {pid: dict(person) for pid, person in previous.get('people', {}).items()}
    if leadership := issued.get('leadership'):
        previous['type_lead_ownership'] = leadership['type_lead_ownership']
        previous['policies'] = [policy for policy in previous['policies']
                                if policy['definition']['rule']['kind'] != 'team_lead_requirement'
                                and policy['definition']['rule'].get('id') != 'team_leads'] + leadership['policies']
    return cover_role_context(previous, active_rules(with_tags(previous)))


def _lead_demand(data, shift):
    from packages.domain.leadership import requirements

    return {(r['start'], r['end'], r['minimum'], r['maximum'], r['continuity'], r.get('count_scope', 'duty'))
            for r in requirements(data, shift, shift['start'], shift['end'])}


def _handover_changes(current, issued, own):
    """Compare who can actually meet on each transfer, holding the booked duties fixed."""
    from packages.domain.handover import handovers
    from packages.domain.recurrence import inactive
    from packages.domain.validation import TrialPresence

    if not any(p['definition']['rule']['kind'] == 'handover_overlap'
               for context in (current, issued) if context for p in context['policies']):
        return set()
    focus = {s['id'] for s in own}
    duties = {s['id']: s for s in current['shifts'] if s['id'] not in focus and not inactive(s)}
    duties.update((s['id'], s) for s in own if not inactive(s))
    presence = TrialPresence(duties)

    def attendees(duty):
        return ((p, presence[duty['id'], p['person_id']]) for p in duty['participants'])

    def qualifications(context):
        if context is None:
            return set()
        return {(t.ids, t.policy['id'], (t.policy.get('template_line') or {}).get('id'),
                 t.policy['definition']['rule']['service_id'], t.start, t.problem,
                 tuple(tuple(sorted(side)) for side in t.sides))
                for t in handovers(context, duties.values(), focus, focus, attendees)}

    return {sid for ids, *_ in qualifications(current) ^ qualifications(issued) for sid in ids}


def validation_scope(db, workspace, data, *, own=None, evidence=None):
    # Staffing trials change assignments only and share this request's publication and rule inputs.
    if not getattr(workspace, 'base_publication_id', None):
        return False
    evidence = {} if evidence is None else evidence
    if 'publication' not in evidence:
        publication = db.get(m.Publication, workspace.base_publication_id)
        if publication is None or publication.department_id != workspace.department_id:
            return False
        evidence.update(publication=publication, issued=schedule.in_force_snapshot(db, publication))
    publication, issued_snapshot = evidence['publication'], evidence['issued']
    before = issued_snapshot['shifts']
    preview = own is not None
    own = own if own is not None else [r for r in data['shifts'] if r.get('workspace_id') == workspace.id]
    matched = list(pairs(before, own))
    issued = {b['id'] for a, b in matched if a and b
              and a['type_revision'] == b['type_revision'] and a['type_snapshot'] == b['type_snapshot']}
    data['_issued_type_versions'] = issued
    if not preview and not owns_publication_changes(db, workspace, publication):
        return False
    changes = [(a, b) for a, b in matched if _duty_changed(a, b)]
    changed = {b['id'] for _, b in changes if b}
    from packages.domain.validation import (
        check_by_todays_supervision,
        with_other_supervision_today,
    )
    if waiting := with_other_supervision_today(data, [b for _, b in changes if b]):
        # The sessions that the list of changes edits are checked by today's supervision, like an edit in an amendment; the
        # others stay as they are.
        listed = change_list(db, publication.id)
        if listed is not None and workspace.id in change_list_owners(listed):
            check_by_todays_supervision(data, waiting)
    affected = [sh for pair in changes for sh in pair if sh]
    people = {p['person_id'] for sh in affected for p in sh['participants']}
    from packages.domain.conditions import active_rules
    from packages.domain.leadership import _policies as _lead_policies
    from packages.domain.leadership import ordered_group_memberships
    from packages.domain.recurrence import inactive
    from packages.domain.validation import (
        _effective_type_definition_view,
        booked_duty,
        cover_role_changed,
        cover_role_context,
        coverage_eligible,
        on_its_date,
    )
    unchanged = [(a, b) for a, b in matched if b and b['id'] not in changed and not inactive(b)]
    drift = any(issued_snapshot.get(key) != data['organisation'].get(key)
                for key in ('input_revision', 'availability_revision'))
    if unchanged and (drift or any(sh['participants'] for _, sh in unchanged)):
        if 'policies' not in evidence:
            policies = data.get('_active_policies')
            evidence['policies'] = active_rules(data) if policies is None else policies
        inputs = cover_role_context(data, evidence['policies'])
        inputs.setdefault('_line_index_cache', {})
        if drift and 'previous' not in evidence:
            previous = _issued_cover_context(db, workspace, publication, issued_snapshot, inputs)
            evidence['previous'] = previous
            evidence['lines'] = (_changed_cover_lines(inputs, previous, workspace.department_id, shifts=before)
                                 if previous else [])
        previous = evidence.get('previous')
        if previous is not None:
            previous.setdefault('_line_index_cache', {})
        has_cover = 'cover' in (issued_snapshot.get('fairness_qualification') or {})
        frozen = has_cover and previous is not None
        incomplete_cover = drift and has_cover and previous is None
        transfer_changes = _handover_changes(inputs, previous if frozen else None, own) if drift else set()
        line_reach = evidence.setdefault('line_reach', {})
        lines = evidence.get('lines', ())
        inputs_lead_policies = _lead_policies(inputs)
        inputs['_leadership_policies'] = inputs_lead_policies
        prev_lead_policies = _lead_policies(previous) if frozen else ()
        if frozen:
            previous['_leadership_policies'] = prev_lead_policies
        for old, sh in unchanged:
            definition = _effective_type_definition_view(inputs, sh)
            issued_definition = on_its_date(inputs, old, issued_type_definition(old))
            legacy_role_duty = (drift and not has_cover and (
                definition.get('supervision') or any(r.get('capabilities') for r in definition['requirements'])
                or any(p.get('team_lead') for p in sh['participants'])
                or ((definition.get('lead') or inputs_lead_policies) and _lead_demand(inputs, sh))))
            affected_people = set()
            for p in sh['participants']:
                pid, start, end = p['person_id'], aware(p['start']), aware(p['end'])
                if (not coverage_eligible(inputs, booked_duty(sh, p), definition, pid, start, end)
                        or drift and frozen and (
                            cover_role_changed(inputs, previous, sh, p, definition, previous_shift=old)
                            or not coverage_eligible(previous, booked_duty(old, p), issued_definition, pid, start, end))):
                    affected_people.add(pid)
            if lines and sh['id'] not in line_reach:
                line_reach[sh['id']] = _duty_rule_changed(sh, definition, lines)
            lead_changed = False
            if drift and frozen and (definition.get('lead') or issued_definition.get('lead')
                                     or inputs_lead_policies or prev_lead_policies):
                lead_changed = _lead_demand(inputs, sh) != _lead_demand(previous, old)
            if (affected_people or legacy_role_duty or incomplete_cover or sh['id'] in transfer_changes
                    or line_reach.get(sh['id'])
                    or any(definition.get(key) != issued_definition.get(key, default)
                           for key, default in (('requirements', []), ('supervision', None)))
                    or (drift and frozen and (
                        lead_changed
                        or ordered_group_memberships(inputs, sh) != ordered_group_memberships(previous, old)))):
                affected.append(sh)
                people.update(affected_people)
    # The person-rule pass does not replace per-participant session checks on other duties.
    affected_ids = {sh['id'] for sh in affected}
    other_duties = {a['id']: b for a, b in matched
                    if a and b and b['id'] not in affected_ids and not inactive(b)
                    and any(p['person_id'] in people for p in b['participants'])}
    if other_duties:
        flagged = {f['shift_id'] for f in publication.validation.get('findings', [])
                   if f.get('shift_id') in other_duties and f.get('person_id') in people}
        affected.extend(other_duties[sid] for sid in sorted(flagged))
    # Pooled cover and supervision also depend on sessions concurrent with an affected duty.
    from packages.domain.validation_scope import affected_sessions, reason_peers
    checks = changed | affected_sessions(own, [*affected, *reason_peers(own, affected)])
    focus = checks | {row['id'] for row in data['shifts'] if any(p['person_id'] in people for p in row['participants'])}
    # The published duties under this amendment's session ids: the check compares the two (published_problems.py).
    data.update(focus_ids=sorted(focus), person_rule_subjects=people, quota_subjects=people,
                _staged_absences={row['id'] for row in staged_availability(db, workspace)},
                _published_session_checks=checks, _published_sessions=[
                    b if b is not None and b['id'] not in changed else
                    {**a, 'id': (b or a)['id'], 'workspace_id': workspace.id,
                     'participants': [{**p, 'shift_id': (b or a)['id']} for p in a['participants']]}
                    for a, b in matched if a])
    if affected:
        zone = ZoneInfo(data['organisation']['timezone'])
        data['quota_dates'] = (min(aware(sh['start']) for sh in affected).astimezone(zone).date().isoformat(),
                               max(aware(sh['end']) for sh in affected).astimezone(zone).date().isoformat())
    return True


def retain_issued_checks(db, workspace, data, result):
    """Carry unchanged issued checks forward, refreshing legacy missing-supervisor findings under today's safety rules."""
    publication = db.get(m.Publication, workspace.base_publication_id)
    # The next publication records its people by their current labels, so words carried forward have to name them alike.
    issued = former_staff.checked(db, publication.validation, publication.snapshot.get('people'))
    own = [r for r in data['shifts'] if r.get('workspace_id') == workspace.id]
    checks, people = data['_published_session_checks'], data['person_rule_subjects']
    mapping = {a['id']: b['id'] for a, b in pairs(publication.snapshot['shifts'], own)
               if a and b and b['id'] not in checks and swaps.same_semantic_shift(a, b)
               and a.get('series_snapshot') == b.get('series_snapshot')}
    retained = [{**f, 'shift_id': mapping.get(f.get('shift_id'))} for f in issued.get('findings', [])
                if (f.get('shift_id') is None or f['shift_id'] in mapping) and f.get('person_id') not in people
                and f['code'] != 'TYPE_VERSION_CHANGED']
    # A legacy publication may have recorded a missing supervisor as an excused warning because a reason on another
    # duty was allowed to stand in for it.  Recheck only those retained findings against the current snapshot.  This
    # keeps unrelated amendments unblocked while making the carried problem obey the canonical #4719 rule today.
    retained = _refresh_retained_supervisor_findings(data, retained, mapping)
    findings = retained + result['findings']
    covered = {r['shift_id'] for r in result['coverage']}
    coverage = [{**r, 'shift_id': mapping[r['shift_id']]} for r in issued.get('coverage', [])
                if r['shift_id'] in mapping and mapping[r['shift_id']] not in covered] + result['coverage']
    from packages.domain.quotas import quota_identity
    old_report, new_report = issued.get('quota_report'), result.get('quota_report')
    report = copy.deepcopy(new_report or old_report)
    if report:
        fresh = {(quota_identity(r), r['person_id']) for r in (new_report or {}).get('rows', [])}
        lo, hi = data.get('quota_dates', (workspace.starts_on.isoformat(), workspace.ends_on.isoformat()))
        report['rows'] = [r for r in (old_report or {}).get('rows', [])
                          if (r['person_id'] not in people or r['ends_on'] <= lo or hi < r['starts_on'])
                          and (quota_identity(r), r['person_id']) not in fresh] + (new_report or {}).get('rows', [])
        result = {**result, 'quota_report': report}
    from packages.domain.fairness import goal_reports, quota_goal_reports
    balance_goals = result.get('_amendment_balance_goals')
    if balance_goals is None:
        balance_goals = goal_reports({**data, 'focus_ids': [sh['id'] for sh in own]})
    base = {k: v for k, v in result.items() if k != '_amendment_balance_goals'} if '_amendment_balance_goals' in result else result
    return {**base, 'findings': findings, 'coverage': coverage,
            'published_check_version': PUBLISHED_CHECK_VERSION,
            # Inherited publication evidence stays intact, but it is not a new
            # amendment cause. The Fix list/toast describes only current checks.
            'change_findings': result['findings'],
            'goals': balance_goals + quota_goal_reports(data, report or {}),
            'error_count': sum(f['severity'] == 'error' for f in findings),
            'warning_count': sum(f['severity'] == 'warning' for f in findings),
            'retained_checks': {'publication_id': publication.id, 'session_count': len(mapping)}}


def _refresh_retained_supervisor_findings(data, retained, mapping):
    """Recheck legacy carried missing-supervisor findings without expanding the amendment's blocking scope."""
    retained_supervisors = [finding for finding in retained if finding.get('code') == 'SUPERVISOR_REQUIRED'
                            and finding.get('shift_id')]
    if not retained_supervisors:
        return retained
    from packages.domain.validation import evaluate

    affected_pairs = {(finding.get('person_id'), finding.get('rule_id')) for finding in retained_supervisors}
    affected_people = {person_id for person_id, _ in affected_pairs if person_id}
    retained_shift_ids = {shift_id for shift_id in mapping.values()}
    focus_ids = {shift['id'] for shift in data['shifts']
                 if shift['id'] in retained_shift_ids
                 and any(attendee.get('person_id') in affected_people for attendee in shift.get('participants', []))}
    refreshed = {key: value for key, value in data.items()
                 if key not in {'_published_session_checks', 'person_rule_subjects', 'quota_subjects'}}
    refreshed['focus_ids'] = sorted(focus_ids)
    refreshed['person_rule_subjects'] = affected_people
    refreshed['quota_subjects'] = affected_people
    current = evaluate(refreshed, explain_findings=False, _skip_rounds=True)
    refreshed_findings = [finding for finding in current['findings']
                          if finding.get('code') == 'SUPERVISOR_REQUIRED'
                          and finding.get('shift_id') in retained_shift_ids
                          and (finding.get('person_id'), finding.get('rule_id')) in affected_pairs]
    output = []
    for finding in retained:
        if finding.get('code') == 'SUPERVISOR_REQUIRED' \
                and (finding.get('person_id'), finding.get('rule_id')) in affected_pairs:
            continue
        output.append(finding)
    output.extend(refreshed_findings)
    return output


def urgent_route(db, workspace):
    trial = SimpleNamespace(id=workspace.id, department_id=workspace.department_id,
        starts_on=workspace.starts_on, ends_on=workspace.ends_on, urgency='urgent')
    from apps.api.errors import Problem
    try:
        route = reviews.resolve_route(db, trial)
    except Problem:
        return {'active': False, 'approver_count': 0}
    roles = {step['role'] for step in route['steps']}
    holders = department_roles(db, workspace.department_id)
    ids = [key for key, held in holders.items() if held & roles]
    identities = db.scalars(select(m.Identity).where(m.Identity.id.in_(ids), m.Identity.disabled.is_(False)))
    count = len({person.person_id or person.id for person in identities})
    return {'active': True, 'approver_count': count, 'route_id': route['route_id'],
            'route_revision': route['route_revision']}


def _disclosed_change(change, db, actor):
    # An empty category on a handover is not an uncategorised absence. Only a real
    # staged absence goes through leave_wording, which otherwise falls back to "other".
    public = {key: value for key, value in change.items() if key not in {'absence_reason', 'reason'}}
    if change['kind'] == 'replace':
        public['records_absence'] = bool(change.get('absences'))
    if actor is None or not change.get('absences'):
        return public
    department = current_request_parent(db, m.Department, actor.department_id)
    row = SimpleNamespace(kind='absence_report', person_id=None, private_reason=change.get('absence_reason'),
                          details={'reporter_category': change.get('absence_reason')})
    wording = leave_wording(department, actor, row, own=False)
    if wording.get('absence_reason'):
        public['absence_reason'] = wording['absence_reason']
    return public


def review_payload(db, workspace, actor=None, *, projected_shifts=None, publication=None, change_list_row=None,
                   issued_shifts=None):
    if publication is None:
        publication = db.get(m.Publication, workspace.base_publication_id) if workspace.base_publication_id else None
    # An archived rota changed before it comes back is reviewed like any change of a published one.
    archived = schedule.takes_over(db, workspace) if publication is None else None
    publication = publication or archived
    sessions = []
    if publication:
        before = issued_shifts if issued_shifts is not None else schedule.in_force_snapshot(db, publication)['shifts']
        after = (projected_shifts if projected_shifts is not None
                 else project_series_shifts(db, workspace, workspace_shifts(db, workspace.id)))
        sessions = visible_changes(actor, delta(before, after))
        if projected_shifts is not None:
            # The full response decorates participants after projecting the review diff.
            sessions = copy.deepcopy(sessions)
    org = db.get(m.Organisation, db.get(m.Department, workspace.department_id).organisation_id)
    first = min((aware(sh['start']).astimezone(ZoneInfo(org.timezone)).date()
                 for row in sessions for sh in (row['before'], row['after']) if sh), default=None)
    week = first - timedelta(days=(first.weekday() - org.week_start) % 7) if first else None
    # ME-26: each changed session names the change(s) behind it (kind and the coordinator's reason, e.g. Sick), so the
    # approver reads why beside was/now. A submitted change's sessions are the candidate's (submitted_session_ids).
    row = change_list_row if change_list_row is not None else (change_list(db, publication.id) if publication else None)
    why = {}
    for c in row.changes if row else []:
        if c.get('workspace_id') == workspace.id and active_change(c):
            disclosed = _disclosed_change(c, db, actor)
            facts = {key: disclosed[key] for key in ('kind', 'correction_kind', 'records_absence', 'absence_reason') if key in disclosed}
            # The issued assignment still identifies the person in "before" when submission copies the session.
            if c['kind'] == 'replace' and c.get('assignment_id'):
                facts['assignment_id'] = c['assignment_id']
            if c.get('session_changed'):
                facts['session_changed'] = True
            for sid in {sh['id'] for sh in c['after']} | set(c.get('submitted_session_ids', {}).values()):
                why.setdefault(sid, []).append(facts)
    sessions = [{**r, 'changes': why.get((r['after'] or {}).get('id'), [])} for r in sessions]
    if archived:
        moment = worked_before(db, archived)
        sessions = [{**r, 'worked': bool(r['before']) and aware(r['before']['start']) < moment} for r in sessions]
    return {'change_diff': {'base_publication_id': workspace.base_publication_id, 'sessions': sessions,
                            'first_changed_date': first.isoformat() if first else None,
                            'review_week_start': week.isoformat() if week else None} if publication else None,
            'urgent_route': urgent_route(db, workspace)}


def change_list(db, publication_id):
    """Load one mutable change-list row once per command transaction.

    The row is JSON-backed and remains the same ORM object while a command edits it.
    Re-reading it from every response helper added a dozen identical SELECTs to a
    single edit.  We deliberately do not cache misses because a cold command creates
    the row later in the same transaction.
    """
    if isinstance(publication_id, str):
        cache = db.info.get('_published_change_cache')
        if cache is not None and publication_id in cache:
            cached = cache[publication_id]
            state = inspect(cached)
            if (state.session is db and state.persistent and cached not in db.deleted
                    and not state.expired and cached.publication_id == publication_id):
                return cached
            cache.pop(publication_id, None)
    row = db.scalar(select(m.PublicationChangeList).where(m.PublicationChangeList.publication_id == publication_id))
    if row is not None and isinstance(row.publication_id, str):
        db.info.setdefault('_published_change_cache', {})[row.publication_id] = row
    return row


def pending(db, actor, publication_id, *, settings=None):
    require_role(actor, 'coordinator', 'approver', 'programme_lead', 'auditor')
    publication = scoped(db, m.Publication, publication_id, actor)
    row = change_list(db, publication.id)
    workspace = db.get(m.Workspace, row.workspace_id) if row else db.get(m.Workspace, publication.workspace_id)
    projected = row
    if row:
        candidates = {c['workspace_id'] for c in row.changes if c['status'] in {'submitted', 'approved'}}
        # Older returns updated only the candidate. Read its authoritative note
        # without rewriting the already-recorded review or publication evidence.
        notes = dict(db.execute(select(m.Workspace.id, m.Workspace.return_note).where(
            m.Workspace.id.in_(candidates), m.Workspace.status == 'draft')).all()) if candidates else {}
        projected = SimpleNamespace(changes=[{**c, 'return_note': notes[c['workspace_id']]}
            if notes.get(c['workspace_id']) and c['status'] in {'submitted', 'approved'} else c for c in row.changes])
    from .common import visible_rota_name
    from .rota_summary import live_amendment, workspace_validation
    from .series_conflicts import finding_actions
    validation, workspace_record = None, None
    cache = {}
    if row:
        validation = (workspace_validation(db, workspace) if live_amendment(workspace)
                      else former_staff.checked(db, workspace.validation))
        validation = finding_actions(db, actor, with_older_problems_setting(workspace, validation))
        workspace_record = {**record(workspace, exclude=('validation',)), 'validation': validation,
                            'name': visible_rota_name(db, actor, workspace.id, workspace.name)}
    changes = public_changes(projected, validation, db=db, actor=actor, cache=cache)
    open_points = public_absence_open_points(db, workspace, validation, publication=publication, actor=actor, cache=cache) if row else []
    if open_points:
        _attach_open_points(changes, open_points)
    if settings is not None and row and publication.current and workspace.archived_at is None and actor.permits('coordinator'):
        access = access_record(db, workspace)
        if (access['visibility'] == 'shared' and access['purpose'] != 'sandbox') or workspace.created_by == actor.identity_id:
            reach = change_reach(db, actor, publication, workspace, row.changes, settings)
            for change in changes:
                if change['id'] in reach:
                    change['reach'] = reach[change['id']]
    uncovered = (absence_can_publish_uncovered(workspace, db) if row
                 else department_absence_can_publish_uncovered(db, publication.department_id))
    return with_leave_wording(db, actor, {'workspace': workspace_record, 'changes': changes,
                                          'stopping': stopping(db, workspace, validation, actor=actor, cache=cache),
                                          'absence_open_points': open_points,
                                          'absence_can_publish_uncovered': uncovered,
                                          'urgent_route': urgent_route(db, workspace)})


def _reach_change_sets(pending):
    """Changes sharing a session must be sent together. A submitted workspace is already one set."""
    keys = [[('session', sh['id']) for sh in change['after']] if change['status'] == 'draft'
            else [('review', change['workspace_id'])] for change in pending]
    peers = defaultdict(list)
    for index, change_keys in enumerate(keys):
        for key in change_keys:
            peers[key].append(index)
    remaining = set(range(len(pending)))
    for index in range(len(pending)):
        if index not in remaining:
            continue
        remaining.remove(index)
        group, work = [], [index]
        while work:
            current = work.pop()
            group.append(current)
            for key in keys[current]:
                connected = remaining.intersection(peers.pop(key, ()))
                remaining.difference_update(connected)
                work.extend(connected)
        yield [pending[i] for i in sorted(group)]


def change_reach(db, actor, publication, workspace, changes, settings):
    pending = [change for change in changes if change['status'] in {'draft', 'submitted', 'approved'}]
    if not pending:
        return {}
    snapshot = publication.snapshot
    zone = snapshot.get('timezone') or schedule.zone_of(db, publication.department_id)
    by_set = {}
    for change_set in _reach_change_sets(pending):
        before, after = {}, {}
        for change in change_set:
            for sh in change['before']:
                before.setdefault(sh['id'], sh)
            after.update((sh['id'], sh) for sh in change['after'])
        by_set[tuple(c['id'] for c in change_set)] = personal_shift_changes(
            schedule.in_force_shifts(publication, before.values(), zone),
            schedule.in_force_shifts(publication, after.values(), zone), snapshot, snapshot)
    department = db.get(m.Department, publication.department_id)
    roles = department_roles(db, department.id)
    if 'coordinator' not in roles.get(actor.identity_id, ()):
        return {}
    identities = {identity.id: identity for identity in db.execute(select(
        m.Identity.id, m.Identity.person_id, m.Identity.display_name).where(
            m.Identity.id.in_(roles), m.Identity.disabled.is_(False)))}
    # Estimate publication as the requesting coordinator. The eventual publisher may be someone else.
    context = SimpleNamespace(id=None, snapshot={'wishes': wishes.snapshot_wishes(
        db, [department.id], workspace, publication.effective_until)})
    cause = SimpleNamespace(department_id=department.id,
                            payload={'actor_id': actor.identity_id, 'supersedes_id': publication.id})
    audiences = {change_ids: notification_audience.publication_audience(db, context, roles, identities, event=cause,
        exclude_identity_id=actor.identity_id, person_changes=person_changes,
        audit=False).identities for change_ids, person_changes in by_set.items()}
    audience_ids = set().union(*audiences.values())
    channels = pwa.reach_channels(db, department, audience_ids, settings) if audience_ids else {}
    order = ('inbox_only', 'unknown', 'outside')
    result = {}
    for change_ids, affected_people in by_set.items():
        event = SimpleNamespace(kind='publication', payload={'person_changes': affected_people})
        reach_by_person = {}
        for identity_id in audiences[change_ids]:
            identity = identities[identity_id]
            category = channels.get((identity_id, pwa.classify_event(event, identity)))
            if category is not None:
                person = identity.person_id or identity.id
                reach_by_person[person] = max(reach_by_person.get(person, 0), order.index(category))
        counts = dict.fromkeys(order, 0)
        for category in reach_by_person.values():
            counts[order[category]] += 1
        reach = s.PublicationChangeReach(**counts).model_dump()
        result.update((change_id, reach) for change_id in change_ids)
    return result


def overtime_left(change):
    """Whether somebody was replaced who worked overtime there, and the new person does not."""
    if change['kind'] != 'replace':
        return False
    before, after = ({p['person_id']: p['overtime'] for sh in change[side] for p in sh['participants']} for side in ('before', 'after'))
    return any(overtime for person, overtime in before.items() if person not in after) and not after.get(change['person_id'])


def named_role(change, session, person):
    """The role of somebody who came by this change, as rank and skill gave it when the change was made."""
    return (change.get('roles') or {}).get(session['id'], {}).get(person['person_id'], person['participation'])


def came_as(rows):
    """{session id: {person id: role}} of whoever came to these sessions by the change that made `rows`."""
    return {sh['id']: found for sh in rows
            if (found := {p['person_id']: p['role_on_duty'] for p in sh['participants'] if p.get('role_on_duty')})}


def joined(change):
    """Who comes to each session by a swap or a move, with their role there and who supervises them. `supervisor_open`: several
    may since another publication, and the planner has not chosen one yet."""
    if change['kind'] not in {'swap', 'move'}:
        return []
    was = {sh['id']: {p['person_id'] for p in sh['participants']} for sh in change['before']}
    return [{'person_id': p['person_id'], 'role': named_role(change, sh, p), 'supervisor_person_id': p.get('supervisor_person_id'),
             **({'supervisor_open': True} if p['person_id'] in change.get('supervisors_open', ()) else {})}
            for sh in change['after'] for p in sh['participants'] if p['person_id'] not in was.get(sh['id'], ())]


def described(validation, finding, session):
    """A finding of a changed rota as its page says it: who, on which day, by which rule and what that is about, and whether it stops the change."""
    from packages.contracts.rule_catalogue import V2_CATALOGUE_BY_ID
    context, detail = validation.get('fix_list_context') or {}, finding.get('detail') or {}
    zone, workspace = ZoneInfo(context.get('timezone', DEFAULT_TIME_ZONE)), context.get('workspace', {})
    source = context.get('sources', {}).get(json.dumps([finding.get('rule_id'), detail.get('line'), detail.get('slot')]), {})
    start, end = finding.get('start') or session.get('start'), finding.get('end') or session.get('end')
    return {**finding, 'person_name': context.get('people', {}).get(finding.get('person_id')),
            'starts_on': aware(start).astimezone(zone).date().isoformat() if start else workspace.get('starts_on'),
            'ends_on': aware(end).astimezone(zone).date().isoformat() if end else workspace.get('ends_on'),
            'level': 'must' if stops_change(validation, finding) else 'could', 'rule_name': source.get('name') or finding.get('message'),
            'rule_about': (V2_CATALOGUE_BY_ID.get(source.get('catalogue_id')) or {}).get('name')}


def out_of_date(db, workspace, approved, now):
    """In one sentence what the approver of a change did not see yet, and in one the way on; None for a rota that changes no
    published one. `approved` is the check the change was approved with, `now` the one at publication."""
    if now.get('scope') != 'published_changes':
        return None
    from packages.domain.published_problems import problem_key
    from packages.domain.solver_summary import FINDING_NAMES, NOT_USABLE
    names = {**FINDING_NAMES, **NOT_USABLE, 'NOT_ELIGIBLE': 'not eligible for this duty'}
    seen = {problem_key(f) for f in finding_observations(approved or {})}

    def words(finding):
        row = described(now, finding, {})
        day = date.fromisoformat(row['starts_on']) if row['starts_on'] else None
        return ' · '.join(filter(None, (row['person_name'], names.get(row['code'], row['message']), day and f'{day:%a} {day.day} {day:%b}')))
    new = list(dict.fromkeys(words(f) for f in finding_observations(now) if f['severity'] == 'error' and problem_key(f) not in seen))
    what = (f"New since the approval: {new[0]}{f' and {len(new) - 1} more' if new[1:] else ''}." if new
            else 'People, duties or rules have changed since the approval.')
    row = change_list(db, workspace.base_publication_id)
    listed = row and any(change['workspace_id'] == workspace.id for change in row.changes)
    return f"{what} {'Withdraw' if listed else 'Reopen as draft'}, check and send again."


def _finding_priority(finding):
    kind = finding.get('absence_open')
    if kind in ABSENCE_OPEN_POINT_ORDER:
        return ABSENCE_OPEN_POINT_ORDER[kind]
    code = finding.get('code')
    if code in {'SUPERVISION_PAIRING', 'SUPERVISION_GAP', 'SUPERVISOR_REQUIRED'}:
        return 0
    if code == 'LEAD_GAP':
        return 1
    if code in {'CAPABILITY_GAP', 'DISTINCT_PERSON_GAP'}:
        return 2
    if code in {'COVERAGE_GAP', 'SCOPED_COVERAGE_GAP'}:
        return 3
    return 99


def public_absence_open_points(db, workspace, check, *, own_shifts=None, publication=None, actor=None, cache=None):
    """Canonical absence-open points at the published session IDs the Schedule page opens (supervision first)."""
    if not check or check.get('scope') != 'published_changes' or not check.get('only_absences'):
        return []
    if db is not None and actor is not None:
        from .finding_privacy import redact_validation
        check = redact_validation(db, actor, check, cache=cache)
    raw_points = absence_open_points(check, workspace_id=workspace.id)
    if not raw_points:
        return []
    own = {row['id']: row for row in (own_shifts if own_shifts is not None else workspace_shifts(db, workspace.id))}
    pub = publication if publication is not None else db.get(m.Publication, workspace.base_publication_id)
    issued = {new['id']: old['id'] for old, new in pairs(pub.snapshot['shifts'], own.values()) if old and new}
    return absence_open_points(check, workspace_id=workspace.id, shift_id_map=issued)


def _attach_open_points(changes, open_points):
    for change in changes:
        if change.get('status') != 'draft':
            continue
        sids = {change.get('shift_id'), *(s.get('id') for s in change.get('sessions') or ())} - {None}
        matched = [p for p in open_points if p.get('shift_id') in sids or bool(set(p.get('shift_ids') or ()) & sids)]
        if matched:
            change['absence_open_points'] = matched


def stopping(db, workspace, check, *, own_shifts=None, publication=None, actor=None, cache=None):
    """Every problem that stops these changes, also one of somebody they leave alone, at the published session the page can open."""
    if check and db is not None and actor is not None:
        from .finding_privacy import redact_validation
        check = redact_validation(db, actor, check, cache=cache)
    found = sorted(stopping_problems(workspace, check) if check else [], key=_finding_priority)
    own, issued = {}, {}
    if any(f.get('shift_id') for f in found):
        own = {row['id']: row for row in (own_shifts if own_shifts is not None else workspace_shifts(db, workspace.id))}
        pub = publication if publication is not None else db.get(m.Publication, workspace.base_publication_id)
        published = pub.snapshot['shifts']
        issued = {new['id']: old['id'] for old, new in pairs(published, own.values()) if old and new}
    return [{**described(check, f, own.get(f.get('shift_id'), {})), 'shift_id': issued.get(f.get('shift_id'))} for f in found]


def public_changes(row, validation=None, *, db=None, actor=None, cache=None):
    from packages.domain.quotas import global_quota_error
    from packages.domain.rota_summary import rota_summary
    validation = validation or {}
    if db is not None and actor is not None and validation:
        from .finding_privacy import redact_validation
        validation = redact_validation(db, actor, validation, cache=cache)
    places = {r['shift_id']: r['places_open'] for r in rota_summary(validation)['sessions']} if validation else {}
    quota_report = validation.get('quota_report') or {}
    scope_errors = ([f for f in validation.get('change_findings', []) if global_quota_error(f)]
                    if quota_report.get('context_complete') is False else [])
    rows = []
    changes = row.changes if row else []
    notes = [change.get('return_note') for change in changes]
    for change, returned in zip(changes, former_staff.return_notes(db, notes) if db is not None else notes):
        change = _disclosed_change(change, db, actor) if db is not None else change
        sessions = []
        aliases = change.get('submitted_session_ids', {})
        old = {r['id']: r for r in change['before']}
        people = set()
        for sh in change['after']:
            before = old.get(sh['id']) or {}
            first = [p['person_id'] for p in before.get('participants', [])]
            last = [p['person_id'] for p in sh['participants']]
            people.update(first + last)
            definition = (sh.get('series_snapshot') or {}).get('definition') or issued_type_definition(sh)
            closure_configured = bool(definition.get('close_when_all_usual_unavailable'))
            # A session closes only through the explicit coordinator close/cancel
            # command. `closes_session` is the warning fact for an empty result,
            # so an absence keeps the place open even when the retired setting is on.
            explicitly_closed = bool(sh.get('cancelled', False))
            # A cancelled session retains assignment evidence, but nobody is still
            # on duty for it.  `closes_session` is the warning fact, never the
            # persisted closure state.
            closes = explicitly_closed or not last
            sessions.append({key: sh[key] for key in ('id', 'start', 'end', 'location_id', 'service_ids')} |
                            {'before_person_ids': first, 'after_person_ids': last, 'cancelled': sh['cancelled'],
                             'closed': bool(sh.get('closed', False)), 'closes_session': closes,
                             'closure_configured': closure_configured,
                             'closure_reason': sh.get('closure_reason'),
                             'removes_needed_place': explicitly_closed,
                             'open_places': 0 if explicitly_closed or sh.get('closed', False) else
                                 places.get(aliases.get(sh['id'], sh['id']), places.get(sh['id'], max(0, len(first) - len(last)))),
                             'replace_available': bool(first) and not explicitly_closed and not sh.get('closed', False)})
        ids = {sh['id'] for sh in change['after']} | set(aliases.values())
        shifts = {sh['id']: sh for sh in change['before'] + change['after']}
        shifts.update({candidate: shifts[hidden] for hidden, candidate in aliases.items() if hidden in shifts})
        findings = [described(validation, f, shifts.get(f.get('shift_id'), {}))
                    for f in [*scope_errors, *(f for f in validation.get('findings', [])
                                               if f.get('shift_id') in ids or f.get('person_id') in people)]]
        status = change.get('status', 'draft')
        editable = status == 'draft' or status in {'submitted', 'approved'} and bool(returned)
        rows.append({key: val for key, val in change.items() if key not in {'before', 'after', 'availability_ids', 'absences', 'submitted_session_ids', 'return_note', 'supervisors_open', 'roles'}} |
                    {'status': 'submitted' if returned and status == 'draft' else status,
                     'returned': returned,
                     # The new person's role on this duty: decided here, so the coordinator reads it before sending.
                     'role': next((named_role(change, sh, p) for sh in change['after'] for p in sh['participants']
                                   if p['person_id'] == change.get('person_id')), None),
                     # Said before sending: the first person's overtime did not go along, so these hours count.
                     'overtime_left': overtime_left(change),
                     'joined': joined(change),
                     'can_edit': editable, 'can_undo': editable, 'can_resubmit': editable,
                     'sessions': sessions,
                     'must_fix': sorted([f for f in findings if stops_change(validation, f)], key=_finding_priority),
                     'findings': sorted(findings, key=_finding_priority)})
    return rows


def new_workspace(db, actor, publication, *, saved_rows=None, edit_sources_out=None, issued=None):
    from .common import neutral_rota_name
    from .rota_adjustments import inherited_adjustments
    base_workspace = db.get(m.Workspace, publication.workspace_id)
    workspace = m.Workspace(created_at=command_time(db), department_id=actor.department_id, created_by=actor.identity_id,
        last_edited_by=actor.identity_id, name=neutral_rota_name(db, base_workspace),
        starts_on=publication.starts_on, ends_on=publication.ends_on, base_publication_id=publication.id,
        target_overrides=inherited_adjustments(publication, 'target_overrides'),
        rule_adjustments=inherited_adjustments(publication, 'rule_adjustments'))
    db.add(workspace)
    db.flush()
    from apps.api.workspace_baselines import (
        BASELINE_WRITE_SCHEMA_VERSION,
        capture_draft_baseline,
    )
    baseline_reason = "Captured draft baseline for published-change workspace"
    preparation = db.info.get('_planning_preparation')
    prepared_baseline = None
    prepared_baseline_out = None
    if preparation is not None:
        organisation = db.get(m.Organisation, actor.organisation_id)
        department_revisions = tuple(db.execute(select(
            m.Department.id, m.Department.revision, m.Department.catalogue_revision
        ).where(m.Department.organisation_id == organisation.id).order_by(m.Department.id)).all())
        baseline_stamp = (
            organisation.id,
            organisation.revision,
            organisation.input_revision,
            organisation.availability_revision,
            department_revisions,
            workspace.id,
            workspace.department_id,
            workspace.revision,
            workspace.starts_on,
            workspace.ends_on,
            actor.identity_id,
            None,
            BASELINE_WRITE_SCHEMA_VERSION,
            baseline_reason,
            json_value(workspace.rule_adjustments),
            json_value(workspace.target_overrides),
            json_value(workspace.input_entries),
        )
        if preparation['replay']:
            cached_baseline = preparation['inputs'].get('prepared_baseline')
            if cached_baseline is not None and cached_baseline.get('stamp') == baseline_stamp:
                prepared_baseline = cached_baseline
        else:
            prepared_baseline_out = {'stamp': baseline_stamp}
    baseline = capture_draft_baseline(db, workspace, actor.identity_id,
                                      reason=baseline_reason,
                                      prepared=prepared_baseline, prepared_out=prepared_baseline_out)
    if prepared_baseline_out is not None and 'manifest' in prepared_baseline_out:
        preparation['inputs']['prepared_baseline'] = prepared_baseline_out
    if edit_sources_out is not None and not baseline.omitted_sources:
        edit_sources_out['shared_inputs'] = baseline.canonical_payload
        # A cancellation may take its first snapshot only after changed() advances the revision.
        # Keep this pass's verified capture with the other inputs for the edit.
        edit_sources_out['draft_inputs'] = _verified_baseline(db, workspace)
    if issued is None:
        issued = schedule.in_force_snapshot(db, publication)
    planning.copy_snapshot_into(db, actor, workspace, issued, saved_rows=saved_rows)
    return workspace


def mapped_shift(rows, issued):
    matches = [row for row in rows if (row.get('lineage_id') or row['id']) == (issued.get('lineage_id') or issued['id'])]
    if not matches and issued.get('series_id'):
        matches = [row for row in rows if row.get('series_id') == issued['series_id'] and row.get('occurrence_on') == issued.get('occurrence_on')]
    if not matches:
        matches = [row for row in rows if swaps.same_semantic_shift(row, issued)]
    if not matches:
        matches = [row for row in rows if slot(row) == slot(issued)]
    require(len(matches) == 1, 'CHANGE_SESSION_AMBIGUOUS', 'This session changed; reload the current rota', 409)
    return matches[0]


def participant(rows, assignment):
    matches = [r for r in rows if r['person_id'] == assignment.person_id
               and aware(r['start']) == aware(assignment.start) and aware(r['end']) == aware(assignment.end)]
    require(len(matches) == 1, 'CHANGE_ASSIGNMENT_CHANGED', 'This assignment changed; reload the change list', 409)
    return matches[0]


def restore_rows(db, actor, workspace, rows, *, read_ids=None):
    """Restore only owned draft rows, retaining their IDs and the existing shift writer's provenance."""
    ids = {data['id'] for data in rows}
    # Undo can request more sessions than it restores. Check before loading the owned rows
    # because a shift already in the identity map can have stale columns.
    reuse = read_ids == ids and not any(db.identity_key(m.Shift, sid) in db.identity_map for sid in ids)
    owned = planning.selected_shifts(db, workspace, ids)
    planning.clear_shift_participants(db, owned)
    for data in rows:
        row = owned[data['id']]
        row.cancelled, row.cancellation_reason = data['cancelled'], data.get('cancellation_reason')
        row.closure_source_absences = data.get('closure_source_absences')
        row.closure_policy_id = data.get('closure_policy_id')
        row.auto_closed = bool(data.get('auto_closed', False))
        row.series_modified = data.get('series_modified', False)
        row.series_snapshot = data.get('series_snapshot')
        row.revision += 1
        for p in data['participants']:
            db.add(m.Assignment(**{key: val for key, val in p.items() if key in m.Assignment.__table__.columns
                                  and key not in {'created_at', 'start', 'end', 'source_at'}},
                                start=aware(p['start']), end=aware(p['end']), created_at=aware(p['created_at']),
                                source_at=aware(p['source_at']) if p.get('source_at') else None))
    db.flush()
    if reuse:
        # The writer changes only shift fields and assignments. Read all links live, including
        # services and capacity closures that may have changed since the saved snapshot.
        return shift_records(db, sorted(owned.values(), key=lambda row: (aware(row.start), row.id)))
    if read_ids is not None:
        chunks = planning.chunks(sorted(read_ids))
        saved = [sh for chunk in chunks for sh in workspace_shifts(db, workspace.id, shift_ids=chunk)]
        if len(chunks) > 1:
            saved.sort(key=lambda sh: (aware(sh['start']), sh['id']))
        return saved


def changed_sessions(db, change, kept, seats, data, origin):
    """`kept` (the session, then the target of a move or a swap) as this change leaves them.

    The one answer for a change that is made and for one that goes on after another publication, so both give the same:
    what the planner chose comes from `change`, everything else from the sessions as they are. `seats`: the places it takes
    somebody from. `data`: the checked inputs, for the role of whoever comes. `origin`: `assignment_source` of who comes."""
    changed = copy.deepcopy(kept)
    source = changed[0]
    selected = next(p for p in source['participants'] if p['id'] == seats[0]) if seats else None
    if change.kind == 'cancel':
        source.update(cancelled=True, cancellation_reason=change.reason)
    elif change.kind == 'absence':
        # Nobody named: the trainees are left to nobody, for the check to say.
        stay = without(source['participants'], selected)
        source['participants'] = stay if change.handover is None else handed_over(data, source, selected, stay, change.handover)
    elif change.kind == 'supervise':
        # Whether that person may supervise them is for whoever asks for the change (`name_supervisors`).
        seat = next(p for p in source['participants'] if p['person_id'] == change.person_id)
        require(change.supervisor_person_id in {p['person_id'] for p in source['participants'] if p is not seat},
                'SUPERVISOR_SELECTION_INVALID', 'Only somebody on this duty can supervise a trainee there', 422)
        seat['supervisor_person_id'] = change.supervisor_person_id
    elif change.kind in {'replace', 'add'}:
        require(change.person_id not in {p['person_id'] for p in source['participants']}, 'DUPLICATE_PARTICIPATION', 'Already assigned')
        # Role, overtime and supervisor were decided for the person who was there: this one gets their own by `joining_fields`, and
        # a supervisor only by name and only as a trainee. Whether that person may supervise them is for the check.
        from packages.domain.validation import joining_fields, trainee_intervals
        joining = joining_fields(data, source, change.person_id, selected)
        if selected:
            source['participants'] = replaced_by(data, source, selected, change.person_id, change.handover)
        else:
            source['participants'].append({
                'id': command_id(db), 'shift_id': source['id'], 'person_id': change.person_id, 'revision': 1,
                'created_at': command_time(db).isoformat(), 'start': source['start'], 'end': source['end'],
                'fixed': False, 'supervisor_person_id': None, 'team_lead': False, 'segments': []})
        seat = next(p for p in source['participants'] if p['person_id'] == change.person_id)
        seat.update(**joining, supervisor_person_id=change.supervisor_person_id)
        require(change.supervisor_person_id is None or trainee_intervals(data, source, seat) and change.supervisor_person_id in {
            p['person_id'] for p in source['participants'] if p is not seat}, 'SUPERVISOR_SELECTION_INVALID',
            'Only a trainee gets a named supervisor, and only somebody on this duty', 422)
    elif change.kind == 'move':
        from packages.domain.validation import joining_fields
        moved = {**selected, 'id': command_id(db), 'shift_id': changed[1]['id'], 'start': changed[1]['start'],
                 'end': changed[1]['end'], 'segments': [], 'team_lead': False, 'supervisor_person_id': None,
                 **joining_fields(data, changed[1], selected['person_id'])}
        source['participants'] = without(source['participants'], selected)
        changed[1]['participants'].append(moved)
    elif change.kind == 'swap':
        other = next(p for p in changed[1]['participants'] if p['id'] == seats[1])
        replacements = {selected['id']: other['person_id'], other['id']: selected['person_id']}
        from packages.domain.validation import joined_participants
        for sh in changed:
            sh['participants'] = joined_participants(data, sh, replacements)
    from packages.domain.validation import stored_role
    # A typed reason and its author belong to one person on one duty: whoever comes to a duty starts without them.
    stays = {p['id']: p['person_id'] for sh in kept for p in sh['participants']}
    for sh in changed:
        for p in sh['participants']:
            if stays.get(p['id']) != p['person_id']:
                # Nobody chose their role, so none is saved as chosen; the change itself still names it.
                p.update(origin, role_on_duty=p['participation'], participation=stored_role(
                    p['participation'], origin['source'], {'participation': p['participation'], 'source': 'swap'}))
        # A following edit must see the same first place for overtime as a workspace_shifts read.
        sh['participants'].sort(key=lambda p: p['person_id'])
        # A recurring session that a change touched is its own from then on.
        sh['series_modified'] = bool(sh.get('series_id')) or sh.get('series_modified', False)
        if change.kind in {'replace', 'add', 'move', 'swap'} and sh.get('series_snapshot'):
            sh['series_snapshot'] = {**sh['series_snapshot'], 'definition': {**sh['series_snapshot']['definition'], 'close_when_all_usual_unavailable': False}}
    return changed


def comers(before, after):
    """[(session id, person id)] of whoever is on one of these sessions after a change and was not before."""
    return [(sh['id'], p['person_id']) for was, sh in zip(before, after) for p in sh['participants']
            if p['person_id'] not in {q['person_id'] for q in was['participants']}]


def change_assignment_blockers(data, before, after):
    old = {row['id']: {p['id']: p['person_id'] for p in row['participants']} for row in before}
    findings = []
    for row in after:
        previous = old.get(row['id'], {})
        for participant in row['participants']:
            if previous.get(participant['id']) == participant['person_id']:
                continue
            findings.extend(finding for finding in candidate_evidence(data, participant['person_id'], row)['exclusions']
                            if finding['code'] in {'UNAVAILABLE', 'EXTERNAL_ROTATION'}
                            and not assignment_override_allowed(data, finding, change_list=True))
    return findings


def replaced_by(data, duty, leaving, person_id, handover):
    """The people of a duty after somebody takes a seat. Where others depend on whoever leaves, who takes over is asked."""
    from packages.domain.validation import joined_participants
    trainees = depends_on(duty['participants'], leaving)[1]
    seats = [{**p, 'team_lead': False} if p['id'] == leaving['id'] else p for p in
             joined_participants(data, duty, {leaving['id']: person_id})]
    if handover is None:
        needed = (leaving.get('team_lead') and not leadership.still_led(data, {**duty, 'participants': seats})
                  and leadership.has_rule(data, duty))
        require(not needed and not trainees, 'HANDOVER_REQUIRED',
                'Name who leads and who supervises the trainees after this change', 422,
                {'team_lead': bool(needed), 'trainee_person_ids': trainees})
        return seats
    return handed_over(data, duty, leaving, seats, handover)


def handed_over(data, duty, leaving, seats, handover):
    """`seats`, the people of a duty without whoever leaves, once their lead and their trainees go to the people named for
    them, on this duty; whether those may take them is for the check, as for any assignment. The lead goes to nobody while
    another team lead still leads the duty. Where no rule asks for a lead, naming one is up to the coordinator."""
    led, trainees = depends_on(duty['participants'], leaving)
    led = led and not leadership.still_led(data, {**duty, 'participants': seats})
    lead, supervisors = handover.team_lead_person_id, {row.trainee_person_id: row.supervisor_person_id for row in handover.supervisors}
    here = {p['person_id'] for p in seats} | {None}
    require(lead in here and (led or lead is None) and sorted(supervisors) == trainees and len(handover.supervisors) == len(trainees)
            and all(supervisor in here and supervisor != trainee for trainee, supervisor in supervisors.items()),
            'HANDOVER_INVALID', 'Only somebody on this duty can take the lead or a trainee of the person who leaves', 422)
    return hand_over(seats, lead, supervisors)


@dataclass
class _ChangeDraft:
    publication: m.Publication
    row: m.PublicationChangeList
    workspace: m.Workspace
    cold_rows: list | None
    edit_sources: dict | None
    issued: dict | None
    reviewed: bool


def _open_list(db, actor, publication_id, revision, *, create, reviewed=False):
    publication = scoped(db, m.Publication, publication_id, actor)
    require(publication.current, 'SUPERSEDED_BASE', 'Open the current published rota', 409)
    row = change_list(db, publication.id)
    issued = None
    cold_rows = None
    cold_edit_sources = None
    if row is None:
        require(create, 'NOT_FOUND', 'No changes have been started', 404)
        require(not reviewed or revision is None, 'STALE_REVISION', 'Reload the current change list', 409)
        schedule.require_free_days(db, actor, schedule.candidate(
            publication.department_id, publication.starts_on, publication.ends_on, publication.id))
        issued = schedule.in_force_snapshot(db, publication)
        if not reviewed:
            db.info['_cold_publication_workspace'] = True
        cold_rows = []
        cold_edit_sources = {}
        workspace = new_workspace(db, actor, publication, saved_rows=cold_rows, edit_sources_out=cold_edit_sources,
                                  issued=issued)
        cold_rows.sort(key=lambda r: (aware(r['start']), r['id']))
        row = m.PublicationChangeList(department_id=actor.department_id, publication_id=publication.id,
                                     workspace_id=workspace.id, changes=[])
        db.add(row)
        db.flush()
        db.info.setdefault('_published_change_cache', {})[publication.id] = row
    else:
        require(schedule.is_current(db, publication), 'WORKFLOW_STATE', 'This rota is archived; restore it before changing it', 409)
        workspace = planning.draft(db, actor, row.workspace_id, revision)
        require(not reviewed or not has_active_changes(row), 'CHANGE_IN_REVIEW',
                'Finish or undo the existing changes before applying reviewed cover', 409)
    return _ChangeDraft(publication, row, workspace, cold_rows, cold_edit_sources, issued, reviewed)


def command(db, actor, command, settings):
    if command.kind == 'absence_report.settings':
        return save_report_settings(db, actor, command)
    require_role(actor, 'coordinator')
    require(command.kind in {'publication.change', 'publication.change.undo', 'publication.changes.prepare',
            'publication.changes.submit', 'publication.changes.withdraw'}, 'UNKNOWN_COMMAND', 'Unsupported published change command')
    draft = _open_list(db, actor, command.target_id, command.expected_revision,
                       create=command.kind in {'publication.change', 'publication.changes.prepare'})
    publication, row, workspace = draft.publication, draft.row, draft.workspace
    if command.kind in {'publication.changes.submit', 'publication.changes.withdraw', 'publication.change.undo'}:
        undone = taken_back(db, row)
        leave_out(row, {ident for ident, where in undone.items() if where == row.id})
    if command.kind == 'publication.changes.prepare':
        s.Decision.model_validate(command.payload)
        return {**pending(db, actor, publication.id),
                'shifts': draft.cold_rows if draft.cold_rows is not None else workspace_shifts(db, workspace.id)}
    if command.kind == 'publication.changes.withdraw':
        value = s.Decision.model_validate(command.payload)
        submitted = {c['workspace_id'] for c in row.changes if c['status'] in {'submitted', 'approved'}}
        returned = {c['workspace_id'] for c in row.changes if c.get('return_note') and c['status'] == 'draft'}
        candidates = submitted | returned
        require(len(candidates) == 1, 'CHANGE_IN_REVIEW', 'There is no submitted or returned change set', 409)
        candidate = db.get(m.Workspace, next(iter(candidates)))
        if candidate.status != 'draft':
            planning.lifecycle(db, actor, s.Command(kind='workspace.reopen', target_id=candidate.id,
                expected_revision=candidate.revision, payload={'reason': value.reason}))
        candidate.archived_at = m.now()
        candidate.revision += 1  # also when it was already returned, and so not reopened above
        row.changes = [{**c, 'status': 'draft', 'workspace_id': workspace.id, 'urgency': None, 'submitted_at': None,
                        'return_note': None}
                       if c['workspace_id'] == candidate.id and active_change(c) else c for c in row.changes]
        row.revision += 1
        workspace.revision += 1
        history(db, actor, 'publication_change_lists', row, value.reason)
        return pending(db, actor, publication.id)
    if command.kind == 'publication.changes.submit':
        return submit(db, actor, row, workspace, command, undone)
    if command.kind == 'publication.change.undo':
        return undo(db, actor, row, workspace, command, undone)
    value = s.PublicationChangeInput.model_validate(command.payload)
    return _stage(db, actor, draft, [value])


class WorkedDutyCorrection(s.Schema):
    """A coordinator confirms the entire issued assignment. This says nothing about leave or pay."""
    kind: Literal['worked_duty']
    shift_id: s.ID
    assignment_id: s.ID
    person_id: s.ID
    covering_id: s.ID
    start: AwareDatetime
    end: AwareDatetime


def _require_worked_duty(correction, session, now):
    from packages.domain.recurrence import inactive, usual_assignee_fixed

    require(session is not None, 'NOT_FOUND', 'Choose an issued duty on this rota', 404)
    start, end = aware(session['start']), aware(session['end'])
    require(start < end <= now, 'INVALID_CHANGE', 'Only a completed duty can be corrected', 409)
    seats = [p for p in session['participants'] if p['id'] == correction.assignment_id]
    require(len(seats) == 1 and seats[0]['person_id'] == correction.person_id,
            'CHANGE_ASSIGNMENT_CHANGED', 'Review the person originally assigned to this duty', 409)
    seat = seats[0]
    require(not inactive(session) and not session['locked'] and not seat.get('fixed', True)
            and not usual_assignee_fixed(session, correction.person_id),
            'ASSIGNMENT_LOCKED', 'This duty cannot be corrected', 409)
    require(not seat.get('segments') and start == aware(seat['start']) == aware(correction.start)
            and end == aware(seat['end']) == aware(correction.end),
            'PARTIAL_DUTY', 'Review the actual hours separately for a partial or split duty', 409)
    require(not seat.get('supervisor_person_id') and not any(depends_on(session['participants'], seat)),
            'HANDOVER_REQUIRED', 'Review who led or supervised this duty separately', 409)


def stage_cover_batch(db, actor, publication_id: str, changes: Sequence[s.PublicationChangeInput | WorkedDutyCorrection], *,
                      expected_revision: int | None) -> dict:
    """Stage reviewed cover and explicit whole-duty corrections in one draft. Never submit or publish.

    Use issued shift/assignment IDs, the pending workspace revision (None only before a list exists) and, for future cover,
    an explicit absence_reason on Replace (empty means Not absent). Only coordinator categories are accepted.
    No free text from the source is kept. The caller rechecks its review token and owns command idempotency.
    Returns the ordinary publication.change result, including changes in order, with one workspace revision.
    Same-session changes submit together and undo in reverse order. A stopping problem rolls back the
    batch. An absence-only draft still follows the department's open-point review policy.
    """
    require_role(actor, 'coordinator')
    require(changes, 'CHANGE_SELECTION', 'Choose at least one cover change')
    values = []
    leaving = set()
    corrections = {}
    for value in changes:
        if isinstance(value, WorkedDutyCorrection):
            # Keep replacement mechanics (including Undo and carry-forward), but never infer an absence.
            corrections[value.assignment_id] = value
            value = s.PublicationChangeInput(kind='replace', shift_id=value.shift_id, assignment_id=value.assignment_id,
                person_id=value.covering_id, reason='Correct who worked the published duty', absence_reason='')
        else:
            value = value.model_copy(update={'reason': 'Stage reviewed published cover'})
        require(value.kind in {'replace', 'absence', 'add'}
                and value.target_shift_id is None and value.target_assignment_id is None
                and (value.assignment_id is not None) == (value.kind != 'add')
                and (value.person_id is not None) == (value.kind != 'absence'),
                'INVALID_CHANGE', 'Choose a replacement, an absence or extra cover')
        if value.kind == 'add':
            require(not value.absence_reason, 'INVALID_CHANGE', 'Extra cover cannot record an absence')
        else:
            require(value.absence_reason in s.ABSENCE_CATEGORIES or (
                value.kind == 'replace' and 'absence_reason' in value.model_fields_set and value.absence_reason == ''),
                'ABSENCE_DECISION_REQUIRED', 'Choose an absence category or explicitly mark the replacement as not absent')
            require(value.assignment_id not in leaving, 'INVALID_CHANGE', 'Choose one change per assignment')
            leaving.add(value.assignment_id)
        values.append(value)

    with db.begin_nested():
        draft = _open_list(db, actor, publication_id, expected_revision, create=True, reviewed=True)
        result = _stage(db, actor, draft, values, corrections=corrections)
        require(not result['stopping'], 'VALIDATION_FAILED', 'Resolve the problems with this cover before applying it',
                422, {'findings': result['stopping']})
        return result


def _recorded_closures(shift):
    # Copies get new IDs and may sort differently. The private reason never enters a snapshot.
    if not (rows := shift.get('capacity_slot_closures')):
        return None
    return Counter(tuple(row[key] for key in s.CapacitySlotAbsenceClosureInput.model_fields
                         if key not in {'shift_id', 'reason'}) for row in rows)


def _reviewed_sources(rows, issued_shifts):
    """Only an unedited copy of the in-force rota can take a reviewed batch. Never guess between twins."""
    by_lineage = {swaps.session_of(sh): sh for sh in rows}
    require(len(rows) == len(by_lineage) == len(issued_shifts) == len({swaps.session_of(sh) for sh in issued_shifts}),
            'CHANGE_SESSION_AMBIGUOUS', 'Reload the current rota before applying cover', 409)
    sources = {}
    for issued in issued_shifts:
        source = by_lineage.get(swaps.session_of(issued))
        # Only the publication has a derived 'closed' flag. Compare the evidence on both stored duties.
        require(not _stored_duty_changed(issued, source) and issued['id'] not in sources
                and _recorded_closures(issued) == _recorded_closures(source),
                'CHANGE_SESSION_AMBIGUOUS', 'The duties changed. Review the current rota again', 409)
        sources[issued['id']] = source
    return sources


def _require_consistent_cover(values, assignments):
    # An earlier row must not hand a role to somebody a later row removes (or add back a person who left).
    leaving = defaultdict(set)
    for seat in assignments.values():
        leaving[seat.shift_id].add(seat.person_id)
    for value in values:
        named = {value.person_id, value.supervisor_person_id}
        if value.handover:
            named.add(value.handover.team_lead_person_id)
            for pair in value.handover.supervisors:
                named.update((pair.trainee_person_id, pair.supervisor_person_id))
        require(not named.intersection(leaving[value.shift_id]), 'INVALID_CHANGE',
                'A person leaving the duty cannot take another place or a handover on it')


def _stage(db, actor, draft, values, *, corrections=None):
    publication, row, workspace = draft.publication, draft.row, draft.workspace
    issued_shifts = (draft.issued or schedule.in_force_snapshot(db, publication))['shifts']
    issued_by_id = {sh['id']: sh for sh in issued_shifts}
    now = m.now()
    for value in values:
        session = issued_by_id.get(value.shift_id)
        if corrections and value.assignment_id in corrections:
            _require_worked_duty(corrections[value.assignment_id], session, now)
            continue
        require(session is not None and aware(session['end']) > now, 'NOT_FOUND', 'Choose a current published session', 404)
        require(not draft.reviewed or aware(session['start']) > now, 'INVALID_CHANGE', 'Choose a future session', 409)
    rows = draft.cold_rows if draft.cold_rows is not None else workspace_shifts(db, workspace.id)
    sources = _reviewed_sources(rows, issued_shifts) if draft.reviewed else {}
    before = workspace_content(db, workspace, shifts=rows)
    ids = {v.assignment_id for v in values if v.kind in {'replace', 'absence', 'move', 'swap'} and v.assignment_id}
    assignments = {a.id: a for chunk in planning.chunks(sorted(ids)) for a in db.scalars(
        select(m.Assignment).join(m.Shift).where(m.Shift.workspace_id == publication.workspace_id, m.Assignment.id.in_(chunk)))}
    if draft.reviewed:
        _require_consistent_cover(values, assignments)
    people = {v.person_id for v in values if v.kind in {'replace', 'add'}}
    require(None not in people, 'PERSON_REQUIRED', 'Choose a replacement')
    planning.prime_shift_batch(db, actor, {}, [(m.Person, people)])
    data = None
    if any(v.kind in {'replace', 'add', 'move', 'swap'} or v.handover is not None for v in values):
        data = domain_snapshot(db, workspace, include_fairness=False, include_objectives=False,
                               include_manifest=False, _known_own_shifts=rows, edit_sources=draft.edit_sources)
    in_review = {sh['id'] for c in row.changes if c['status'] in {'submitted', 'approved'} for sh in c['after']}
    changes, edited, pairing = [], {}, set()
    for value in values:
        session = issued_by_id[value.shift_id]
        source = sources[value.shift_id] if draft.reviewed else mapped_shift(rows, session)
        require(not source['locked'] and not source['cancelled'], 'ASSIGNMENT_LOCKED', 'This session cannot be changed', 409)
        change = _proposal(db, actor, draft, before, value, edited.get(source['id'], source), assignments, data, in_review)
        if corrections and value.assignment_id in corrections:
            change['correction_kind'] = corrections[value.assignment_id].kind
        changes.append(change)
        edited.update((sh['id'], sh) for sh in change['after'])
        if (value.supervisor_person_id or value.kind in {'move', 'swap', 'supervise'}
                or value.handover and value.handover.supervisors):
            pairing.update(sh['id'] for sh in change['after'])

    saved_changed = restore_rows(db, actor, workspace, list(edited.values()), read_ids=set(edited))
    if pairing:
        planning.require_pairing_authority(db, actor, workspace, [sh for sh in saved_changed if sh['id'] in pairing],
                                           planning.saved_sessions(before))
    saved_by_id = {r['id']: r for r in saved_changed}
    after_rows = [saved_by_id.get(r['id'], r) for r in rows]
    # Projection reads all staged absences. Only the last edit to each session receives the projected final state.
    # Earlier edits must keep their intermediate participants for Review, Undo and carry-forward.
    lo_edit = min(aware(sh['start']) for sh in saved_changed)
    hi_edit = max(aware(sh['end']) for sh in saved_changed)
    window_shifts = [sh for sh in after_rows if aware(sh['start']) < hi_edit and aware(sh['end']) > lo_edit]
    previous = row.changes
    with db.no_autoflush:
        row.changes = [*previous, *changes]
        states = {sh['id']: sh for sh in project_series_shifts(db, workspace, window_shifts, window=(lo_edit, hi_edit))}
    # Assign new records so the projected states survive a flush during projection.
    projected = []
    for change in changes:
        # Move and swap list both sessions in saved chronological order.
        ordered = sorted(change['after'], key=lambda sh: (aware(sh['start']), sh['id']))
        after = [states[sh['id']] if edited[sh['id']] is sh else sh for sh in ordered]
        projected.append({**change, 'after': after})
    row.changes = [*previous, *projected]
    reason = values[0].reason
    row.revision += 1
    # Record the final change-list revision before the check captures catalogue currency.
    history(db, actor, 'publication_change_lists', row, reason)
    projected_shifts = []
    result = planning.changed(db, actor, workspace, before, reason,
                              edit_sources=draft.edit_sources, session_count=len(after_rows),
                              known_own_shifts=after_rows, projected_shifts_out=projected_shifts)
    cache = {}
    projected_changes = public_changes(row, result['validation'], db=db, actor=actor, cache=cache)
    open_points = public_absence_open_points(db, workspace, result['validation'], own_shifts=after_rows,
                                             publication=publication, actor=actor, cache=cache)
    if open_points:
        _attach_open_points(projected_changes, open_points)
    return {**result, 'change': projected_changes[-1], 'changes': projected_changes,
            'stopping': stopping(db, workspace, result['validation'], own_shifts=after_rows,
                                 publication=publication, actor=actor, cache=cache),
            'absence_open_points': open_points,
            'absence_can_publish_uncovered': absence_can_publish_uncovered(workspace, db),
            **review_payload(db, workspace, actor, projected_shifts=projected_shifts,
                             publication=publication, change_list_row=row, issued_shifts=issued_shifts)}


def _proposal(db, actor, draft, before, value, source, assignments, data, in_review):
    """One ordered edit in memory. changed_sessions owns all handovers and assignments."""
    publication, workspace = draft.publication, draft.workspace
    rows = before['shifts']
    target = None
    if value.kind in {'move', 'swap'}:
        destination = next((r for r in publication.snapshot['shifts'] if r['id'] == value.target_shift_id), None)
        require(destination is not None, 'NOT_FOUND', 'Choose a target session on this publication', 404)
        target = mapped_shift(rows, destination)
        require(target['id'] != source['id'] and not target['locked'] and not target['cancelled'],
                'INVALID_CHANGE', 'Choose a different open, unlocked session', 409)
    ids = {source['id']} | ({target['id']} if target else set())
    require(ids.isdisjoint(in_review), 'CHANGE_IN_REVIEW', 'Withdraw the submitted change before editing its sessions', 409)
    kept = copy.deepcopy([source, *([target] if target else [])])
    seats = []
    require(value.supervisor_person_id is None or value.kind in {'replace', 'add', 'supervise'}, 'SUPERVISOR_SELECTION_INVALID',
            'Only Replace, Add and a change of the supervisor name one', 422)
    require(not value.supervisors or value.kind in {'swap', 'move'}, 'SUPERVISOR_SELECTION_INVALID',
            'Only Swap and Move name a supervisor for each person who comes', 422)
    require(value.handover is None or value.kind in {'replace', 'absence'}, 'HANDOVER_INVALID',
            'Only somebody who leaves hands over a role', 422)
    require(value.handover is None or value.kind == 'replace' or value.handover.team_lead_person_id is None, 'HANDOVER_INVALID',
            'An absence names who supervises the trainees; Replace also names who leads', 422)
    if value.kind in {'replace', 'absence', 'move', 'swap'}:
        assignment = assignments.get(value.assignment_id)
        require(assignment is not None and assignment.shift_id == value.shift_id, 'NOT_FOUND', 'Choose a person on this session', 404)
        seats.append(participant(source['participants'], assignment)['id'])
    if value.kind == 'cancel':
        require(value.assignment_id is None, 'SESSION_ACTION_REQUIRED', 'Cancel session is a session-level action')
    elif value.kind == 'supervise':
        from .supervisor_options import name_supervisors
        trial = copy.deepcopy(source)
        seat = next((p for p in trial['participants'] if p['person_id'] == value.person_id), None)
        require(seat is not None, 'NOT_FOUND', 'Choose a trainee on this session', 404)
        now = seat['supervisor_person_id']
        name_supervisors(db, actor, workspace, {**before, 'shifts': [trial if sh['id'] == trial['id'] else sh for sh in before['shifts']]},
                         [(trial['id'], value.person_id)],
                         {value.person_id: value.supervisor_person_id} if value.supervisor_person_id else None, besides=now)
        value.supervisor_person_id = seat['supervisor_person_id']
        require(value.supervisor_person_id not in {None, now}, 'SUPERVISOR_SELECTION_INVALID',
                'Nobody else on this duty may supervise this person', 422)
    elif value.kind == 'swap':
        other = db.get(m.Assignment, value.target_assignment_id)
        require(other is not None and other.shift_id == destination['id'], 'NOT_FOUND', 'Choose a target assignment', 404)
        seats.append(participant(target['participants'], other)['id'])
    at = command_time(db)
    origin = planning.assignment_source(actor, 'swap' if value.kind == 'swap' else 'manual', at=at)
    changed = changed_sessions(db, value, kept, seats, data, {**origin, 'source_at': origin['source_at'].isoformat()})
    if value.kind in {'replace', 'add', 'move', 'swap'}:
        blockers = change_assignment_blockers(data, kept, changed)
        require(not blockers, 'PERSON_UNAVAILABLE',
                'A published change cannot assign someone during leave or an external rotation', 409,
                {'findings': blockers})
    if value.kind in {'move', 'swap'}:
        from .supervisor_options import name_supervisors
        now = {sh['id']: sh for sh in changed}
        name_supervisors(db, actor, workspace, {**before, 'shifts': [now.get(sh['id'], sh) for sh in before['shifts']]},
                         comers(kept, changed), value.supervisors)
    absences = []
    if value.kind == 'absence' or value.kind == 'replace' and value.absence_reason:
        absences.append({'id': command_id(db), 'person_id': assignment.person_id, 'start': aware(assignment.start).isoformat(),
                         'end': aware(assignment.end).isoformat(), 'kind': 'actual_absence',
                         'private_reason': value.absence_reason or value.reason})
    roles = came_as(changed)
    # This transient field belongs to the joining change, never to the next change's input.
    for sh in changed:
        for person in sh['participants']:
            person.pop('role_on_duty', None)
    return {'id': command_id(db), **value.model_dump(mode='json'), 'status': 'draft', 'workspace_id': workspace.id,
            'created_at': at.isoformat(), 'actor_id': actor.identity_id, 'before': kept, 'after': changed,
            'availability_ids': [], 'absences': absences, 'roles': roles}


def undo(db, actor, row, workspace, command, undone):
    value = s.PublicationChangeUndo.model_validate(command.payload)
    changes = copy.deepcopy(row.changes)
    change = next((c for c in changes if c['id'] == value.change_id), None)
    if change is not None and change.get('ended'):
        # An ended change is already off the rota; this only takes its line off the list.
        change['ended'] = {**change['ended'], 'dismissed': True}
        row.changes, row.revision, workspace.revision = changes, row.revision + 1, workspace.revision + 1
        history(db, actor, 'publication_change_lists', row, value.reason)
        return pending(db, actor, row.publication_id)
    # `command` has already taken it off the list; what it replaced may hold another change that was taken back since.
    left_out = undone.get(value.change_id) == row.id
    require(left_out or change is not None and change['status'] == 'draft', 'CHANGE_IN_REVIEW', 'Only an unsent change can be undone', 409)
    rows = workspace_shifts(db, workspace.id)
    before = workspace_content(db, workspace, shifts=rows)
    after_rows = rows
    if not left_out:
        ids = {r['id'] for r in change['after']}
        index = changes.index(change)
        require(not any(active_change(c) and ids & {r['id'] for r in c['after']} for c in changes[index + 1:]),
                'CHANGE_HAS_DEPENDENTS', 'Undo the later change to this session first', 409)
        saved = restore_rows(db, actor, workspace, change['before'], read_ids=ids)
        saved_by_id = {r['id']: r for r in saved}
        after_rows = [saved_by_id.get(r['id'], r) for r in rows]
        for aid in change['availability_ids']:
            absence = db.get(m.Availability, aid)
            absence.retracted, absence.revision = True, absence.revision + 1
            history(db, actor, 'availability', absence, value.reason)
            bump_inputs(db, actor, availability=True)
    change['status'] = 'withdrawn'
    change.pop('return_note', None)
    row.changes, row.revision = changes, row.revision + 1
    history(db, actor, 'publication_change_lists', row, value.reason)
    result = planning.changed(db, actor, workspace, before, value.reason,
                              session_count=len(after_rows), known_own_shifts=after_rows)
    cache = {}
    projected_changes = public_changes(row, result['validation'], db=db, actor=actor, cache=cache)
    open_points = public_absence_open_points(db, workspace, result['validation'], own_shifts=after_rows,
                                             actor=actor, cache=cache)
    if open_points:
        _attach_open_points(projected_changes, open_points)
    return {**result, 'changes': projected_changes,
            'stopping': stopping(db, workspace, result['validation'], own_shifts=after_rows, actor=actor, cache=cache),
            'absence_open_points': open_points,
            'absence_can_publish_uncovered': absence_can_publish_uncovered(workspace, db)}


def submit(db, actor, row, workspace, command, undone):
    value = s.PublicationChangesSubmit.model_validate(command.payload)
    draft = [c for c in row.changes if c['status'] == 'draft']
    selected = [c for c in draft if value.change_ids is None or c['id'] in value.change_ids]
    # One that is still in this list's own draft may have a later change on top of it: only Undo takes it out.
    named = {c['id'] for c in selected} | set(value.change_ids or ())
    held = [c for c in row.changes if c['id'] in undone and (c['id'] in named or not selected)]
    if held:
        day = min(aware(sh['start']) for sh in held[-1]['after']).astimezone(ZoneInfo(schedule.zone_of(db, row.department_id)))
        require(False, 'CHANGE_TAKEN_BACK', f'The change on {day.day} {day:%B} was taken back before. '
                'Undo it in the list of changes; the others can then be sent.', 409, {'change_ids': [c['id'] for c in held]})
    require(selected and (value.change_ids is None or {c['id'] for c in selected} == set(value.change_ids)),
            'CHANGE_SELECTION', 'Choose current unsent changes')
    require(not any(c['status'] in {'submitted', 'approved'} for c in row.changes),
            'CHANGE_IN_REVIEW', 'Finish or withdraw the existing review first', 409)
    require(len(selected) == len(draft) or value.urgency == 'urgent', 'CHANGE_SELECTION', 'Only urgent changes may be sent alone')
    chosen = {sh['id'] for c in selected for sh in c['after']}
    require(not any(chosen & {sh['id'] for sh in c['after']} for c in draft if c not in selected),
            'CHANGE_HAS_DEPENDENTS', 'Send related changes to the same session together', 409)
    unnamed = [c['id'] for c in selected if c.get('supervisors_open')]
    require(not unnamed, 'SUPERVISOR_NOT_CHOSEN', 'The rota changed, and now several people may supervise the trainee who comes. '
            'Undo this change and make it again to choose who does.', 409, {'change_ids': unnamed})
    publication = db.get(m.Publication, row.publication_id)
    candidate = new_workspace(db, actor, publication)
    candidate.urgency, candidate.urgency_reason = value.urgency, value.reason if value.urgency == 'urgent' else ''
    rows = workspace_shifts(db, candidate.id)
    edits, aliases = [], {}
    for sh in workspace_shifts(db, workspace.id):
        if sh['id'] not in chosen:
            continue
        target = mapped_shift(rows, sh)
        aliases[sh['id']] = target['id']
        edits.append({**sh, 'id': target['id'], 'participants': [{**p, 'id': command_id(db), 'shift_id': target['id']} for p in sh['participants']]})
    restore_rows(db, actor, candidate, edits)
    from apps.api.change_snapshots import metadata_only_before_snapshot
    from apps.api.snapshots import workspace_snapshot_record
    candidate_snapshot = metadata_only_before_snapshot(workspace_snapshot_record(candidate), shift_count=len(rows))
    for author_id in {c['actor_id'] for c in selected}:
        db.add(m.ChangeSet(workspace_id=candidate.id, before_snapshot=dict(candidate_snapshot),
            resulting_content_revision=candidate.content_revision, actor_id=author_id, reason=value.reason, undone=True))
    selected_ids = {c['id'] for c in selected}
    row.changes = [{**c, 'workspace_id': candidate.id,
                    'submitted_session_ids': {sh['id']: aliases[sh['id']] for sh in c['after']}}
                   if c['id'] in selected_ids else c for c in row.changes]
    result = planning.lifecycle(db, actor, s.Command(kind='workspace.submit', target_id=candidate.id,
        expected_revision=candidate.revision, payload={'reason': value.reason}))
    check = candidate.validation
    review_organisation = planning._lock_review_check_inputs(db, actor, check)
    row.changes = [{**c, 'status': 'submitted', 'workspace_id': candidate.id,
                    'urgency': value.urgency, 'submitted_at': candidate.submitted_at.isoformat(),
                    'return_note': None, 'send_again': False}
                   if c['id'] in selected_ids else c for c in row.changes]
    row.revision += 1
    workspace.revision += 1
    history(db, actor, 'publication_change_lists', row, value.reason)
    manifest = check['input_manifest']
    hint = manifest['dirty_hint']
    # The transaction holds the input lock through this final change-list write.
    dirty = {**hint, 'input_revision': review_organisation.input_revision,
             'availability_revision': review_organisation.availability_revision}
    if 'department_revisions' in dirty:
        department = db.get(m.Department, candidate.department_id)
        dirty['department_revisions'] = [
            [ident, revision, department.catalogue_revision if ident == department.id else catalogue]
            for ident, revision, catalogue in dirty['department_revisions']]
    if dirty != hint:
        candidate.validation = {**check, 'input_manifest': {**manifest, 'dirty_hint': dirty}}
    from .finding_privacy import redact_validation
    cache = {}
    projected_validation = redact_validation(db, actor, candidate.validation, cache=cache)
    return {**result, 'validation': projected_validation,
            'changes': public_changes(row, projected_validation, db=db, actor=actor, cache=cache)}


def carried_reasons(db, workspace):
    """The people of a change whose reason was given for somebody else or another duty, as changes were stored before
    reasons stayed with their person: they neither held the duty with it, nor was it typed in this draft.

    Every draft based on a publication with a change list is asked: a withdrawn and restored one is no longer in the list."""
    if not workspace.base_publication_id or change_list(db, workspace.base_publication_id) is None:
        return []
    seats = [(shift, seat) for shift, seat in db.execute(
        select(m.Shift, m.Assignment).join(m.Assignment, m.Assignment.shift_id == m.Shift.id)
        .where(m.Shift.workspace_id == workspace.id, m.Assignment.override_reason.is_not(None)))
        if seat.source_at is None or aware(seat.source_at) < aware(workspace.created_at)]
    if not seats:
        return []
    issued = db.get(m.Publication, workspace.base_publication_id).snapshot['shifts']
    held = {(sh.get('lineage_id') or sh['id'], p['person_id'], p.get('override_reason')) for sh in issued for p in sh['participants']}
    return [seat for shift, seat in seats if (shift.lineage_id or shift.id, seat.person_id, seat.override_reason) not in held]


def drop_carried_reasons(db, workspace):
    seats = carried_reasons(db, workspace)
    for seat in seats:
        seat.override_reason = None
        seat.revision += 1
    if seats:
        workspace.validation = None  # the reason is no part of the check's fingerprint
    return bool(seats)


def require_own_reasons(db, workspace):
    require(not carried_reasons(db, workspace), 'REASON_OF_ANOTHER_PERSON',
            'This change still carries a reason that was given for another person or duty. '
            'Reopen it, check it and submit it again.', 409)


def require_own_roles(db, workspace, data):
    """Nobody goes out with the role, overtime or supervisor of whoever had the place before them.

    A change stored by an older version may hold that, and a rank or skill may have changed since it was made: so what a
    change stores for whoever came is read again (`data`) each time it is sent, approved or published."""
    row = change_list(db, workspace.base_publication_id) if workspace.base_publication_id else None
    changes = [c for c in row.changes if c['workspace_id'] == workspace.id and active_change(c)] if row else []
    if not changes:
        return
    # A returned candidate can be edited by hand. Only the confirmed final duty can still be called worked.
    worked = {swaps.session_of(sh): sh for c in changes if c.get('correction_kind') for sh in c['after']}
    if worked:
        candidate = defaultdict(list)
        for sh in data['shifts']:
            if sh['workspace_id'] == workspace.id and swaps.session_of(sh) in worked:
                candidate[swaps.session_of(sh)].append(sh)
        require(all(len(candidate[key]) == 1 and not _duty_changed(sh, candidate[key][0]) for key, sh in worked.items()),
                'CHANGE_ASSIGNMENT_CHANGED', 'Withdraw the change and confirm who worked each corrected duty again', 409)
    from packages.domain.validation import (
        chosen_role,
        joining_fields,
        trainee_intervals,
    )
    now = {(slot(sh), p['person_id']): (sh, p) for sh in data['shifts'] if sh['workspace_id'] == workspace.id for p in sh['participants']}
    for change in changes:
        before = {sh['id']: sh for sh in change['before']}
        for sh in change['after']:
            was = before[sh['id']]
            places = {p['id']: p for p in was['participants']}
            for p in sh['participants']:
                if any(q['person_id'] == p['person_id'] for q in was['participants']) or (slot(sh), p['person_id']) not in now:
                    continue
                duty, seat = now[slot(sh), p['person_id']]
                # By the id of the copy that is sent: today's supervision is prepared for that one only.
                own = joining_fields(data, {**was, 'id': duty['id']}, p['person_id'], places.get(p['id']))
                kept = {key: seat[key] for key in own if seat[key] == p[key]
                        and (key != 'participation' or chosen_role(seat) is not None)}
                if (kept.items() <= own.items() and (not seat.get('supervisor_person_id')
                        or trainee_intervals(data, duty, {**seat, 'participation': own['participation']}))):
                    continue
                day = aware(sh['start']).astimezone(ZoneInfo(schedule.zone_of(db, row.department_id)))
                way = {'submitted': 'Return it, then undo', 'approved': 'Withdraw it, then undo'}.get(workspace.status, 'Undo')
                require(False, 'ROLE_OF_ANOTHER_PERSON', f'The change on {day.day} {day:%B} gives somebody the role, overtime or '
                        f'supervisor of the person who had the place. {way} that change in the list of changes and make it again.',
                        409, {'change_ids': [change['id']]})


def on_reviewed(db, actor, workspace, reason, *, fresh=False, notify_reviewers=True):
    if workspace.status == 'draft':
        drop_carried_reasons(db, workspace)
    row = change_list(db, workspace.base_publication_id) if workspace.base_publication_id else None
    if row and any(c['workspace_id'] == workspace.id for c in row.changes):
        note = workspace.return_note if workspace.status == 'draft' else None
        # Reopen, Return and Withdraw come here with a draft that an older version sent with a taken-back change.
        undone = {ident for ident, where in taken_back(db, row, workspace).items() if where == row.id}
        row.changes = [{**c, 'status': 'withdrawn' if c['id'] in undone else workspace.status,
                        'return_note': None if c['id'] in undone else note}
                       if c['workspace_id'] == workspace.id else c for c in row.changes]
        row.revision += 1
        history(db, actor, 'publication_change_lists', row, reason)
        if workspace.status == 'approved':
            # SW3-B-08: one notice per person per amendment naming each absence (one per changed duty read as duplicates).
            # A change approved again after it was reopened or restored names the same absences: that notice stands.
            for person, spans in absences_by_person(row, workspace).items():
                key = f"absence-approved:{workspace.id}:{person}"
                if db.scalar(select(m.Outbox.id).where(m.Outbox.event_key == key)) is None:
                    outbox(db, actor, key, 'absence_approved',
                           {'person_id': person, 'workspace_id': workspace.id,
                            'start': spans[0]['start'], 'end': spans[-1]['end'], 'spans': spans})

    if workspace.status in {'draft', 'approved'}:
        # A return, final approval, withdrawal, or archive settles every pending seat notice.
        supersede_outbox(db, actor, [], prefixes=(f'review:{workspace.id}:',),
                         states=("queued", "retry", "available_in_app"))
    if workspace.status == 'submitted':
        # Submission has just stored the immutable route snapshot and a current
        # check. Fresh submission has no decisions at its current content
        # revision because every reopen, return and rejection advances that
        # revision first. Approval and restore retain the full decision path.
        decisions = () if fresh else reviews.decisions(db, workspace)
        pending = next((step for step in (workspace.review_snapshot or {}).get('steps', ())
                        if sum(decision.step_key == step['key'] for decision in decisions) < step['approvals_required']), None)
        if pending is not None:
            warning = reviews.review_approver_warning(db, workspace, actor=actor, fresh=fresh, decisions_so_far=decisions)
            action = 'submitted' if not decisions else 'step'
            if not fresh:
                active = db.scalar(select(m.Outbox).where(
                    m.Outbox.department_id == workspace.department_id,
                    m.Outbox.event_key.startswith(f'review:{workspace.id}:'),
                    m.Outbox.state.in_(("queued", "retry", "available_in_app")),
                    m.Outbox.payload["step_key"].as_string() == pending['key'],
                    m.Outbox.payload["content_revision"].as_integer() == workspace.content_revision,
                    or_(m.Outbox.payload["decision_count"].as_integer().is_(None),
                        m.Outbox.payload["decision_count"].as_integer() == len(decisions))))
                if active is not None:
                    return warning
            # A different step, or a newly restored/resubmitted review, replaces
            # the old queued notice before opening the current seat.
            supersede_outbox(db, actor, [], prefixes=(f'review:{workspace.id}:',),
                             states=("queued", "retry", "available_in_app"))
            key = f'review:{workspace.id}:{workspace.revision}:{pending["key"]}:{len(decisions)}'
            # A carried swap can skip a repeat invitation but still need a coordinator's help.
            if notify_reviewers:
                outbox(db, actor, key, 'review',
                       {'workspace_id': workspace.id, 'action': action, 'step_key': pending['key'],
                        'content_revision': workspace.content_revision, 'decision_count': len(decisions)})
            if warning:
                outbox(db, actor, key + ':blocked', 'review',
                       {'workspace_id': workspace.id, 'action': 'no_eligible_approver',
                        'blocked_step': warning['step_key'], 'role': warning['role'],
                        'content_revision': workspace.content_revision, 'decision_count': len(decisions)})
            return warning



def absences_by_person(row, workspace, status=None):
    """The amendment's staged absences per person, earliest first (start/end only: never a private reason)."""
    spans = {}
    for change in row.changes:
        if change['workspace_id'] == workspace.id and (status is None or change['status'] == status):
            for absence in change.get('absences', []):
                spans.setdefault(absence['person_id'], []).append({'start': str(absence['start']), 'end': str(absence['end'])})
    return {person: sorted(rows, key=lambda r: r['start']) for person, rows in spans.items()}


def taken_back(db, row, draft=None):
    """The one answer to "did Undo take this change back": change id -> the list where it did, this list first, or None
    where it did here and the list's own draft holds the change again (`back_in_draft`).

    Asked for the changes a `draft` was sent with, else for the unsent ones of the list, by everything that sends, approves,
    publishes, restores or carries on a change. A change keeps its id in the next publication's list, so the lists it came
    from count too. The status alone is not enough: an older version made a taken-back change unsent or sent again. It did
    so with a draft that was sent before, so a change that was never sent needs no look at the history."""
    if draft is None:
        ids = {c['id'] for c in row.changes if c['status'] == 'draft' and c.get('submitted_session_ids')}
        listed = list_history(db, row) if ids else []
    else:
        listed = list_history(db, row)
        ids = {c['id'] for c in listed if c['workspace_id'] == draft.id}
    undone, own = {}, row
    while ids:
        for change in listed:
            if change['id'] in ids and change['status'] == 'withdrawn':
                undone[change['id']] = row.id
        row = change_list(db, select(m.Publication.supersedes_id).where(m.Publication.id == row.publication_id).scalar_subquery())
        # Not only the ones it shows as moved: an older draft of that list, once restored, gave them its own state again.
        ids = {c['id'] for c in row.changes if c['id'] in ids - undone.keys() and c.get('submitted_session_ids')} if row else set()
        listed = list_history(db, row) if ids else []
    here = {ident for ident, where in undone.items() if where == own.id}
    return undone | dict.fromkeys(back_in_draft(db, own, here)) if here else undone


def back_in_draft(db, row, undone):
    """Which of these changes, taken back in this list, its own draft holds all the same.

    An older version that took back one of two such changes to a duty a second time put back what that one had replaced,
    the other change with it. So each duty is followed through the list: what it was before the next change that counts
    (or is now) must be what the last one that counts left."""
    now = {sh['id']: sh for sh in workspace_shifts(db, row.workspace_id)}
    left, found = {}, set()
    for index, change in enumerate(row.changes):
        for sh in change['before']:
            left.setdefault(sh['id'], sh)
        if change['id'] in undone:
            later = [c for c in row.changes[index + 1:] if active_change(c) and c['id'] not in undone]
            for ident in (sh['id'] for sh in change['after']):
                held = next((sh for c in later for sh in c['before'] if sh['id'] == ident), now[ident])
                if not swaps.same_semantic_shift(held, left[ident]):
                    found.add(change['id'])
        if active_change(change) and (change['id'] not in undone or change['id'] in found):
            left.update((sh['id'], sh) for sh in change['after'])
    return found


def list_history(db, row):
    """The changes as this list held them, now and in each version since the first of its drafts was sent.

    Every version holds the whole list, so older ones are not read."""
    version = m.DefinitionHistory
    own = (version.department_id == row.department_id, version.kind == 'publication_change_lists', version.object_id == row.id)
    sent = select(func.min(m.Workspace.created_at)).where(
        m.Workspace.department_id == row.department_id, m.Workspace.base_publication_id == row.publication_id,
        m.Workspace.id != row.workspace_id,
        ~select(m.SwapRequest.id).where(m.SwapRequest.workspace_id == m.Workspace.id).exists()).scalar_subquery()
    # The time only finds the version that was written together with the draft. From there the list's own order counts,
    # so another server's clock cannot hide an Undo.
    first = select(func.min(version.object_revision)).where(*own, version.created_at >= sent).scalar_subquery()
    versions = [row.changes, *(snapshot['changes'] for snapshot in db.scalars(
        select(version.snapshot).where(*own, version.object_revision >= first)))]
    return [c for listed in versions for c in listed]


def leave_out(row, undone):
    """These changes are off the list again."""
    if undone:
        row.changes = [{**c, 'status': 'withdrawn', 'return_note': None} if c['id'] in undone and c['status'] == 'draft' else c
                       for c in row.changes]


def require_none_taken_back(db, workspace):
    """Undo takes a change out of the list's own draft, not out of the reopened one, which must not send it again."""
    row = change_list(db, workspace.base_publication_id) if workspace.base_publication_id else None
    if row is None or row.workspace_id == workspace.id or not taken_back(db, row, workspace):
        return
    listed = 'The changes you kept are in the list of changes: send them from there.'
    if workspace.archived_at:
        way = f'Leave it archived. {listed}'
    elif workspace.status == 'draft':
        way = f'Archive this draft. {listed} What was edited in this draft itself is not in the list.'
    elif workspace.status == 'submitted':
        way = 'Return it. The changes that were kept can then be sent again from the list of changes.'
    elif any(c['workspace_id'] == workspace.id and c['status'] in {'submitted', 'approved'} for c in row.changes):
        way = 'Withdraw it in the list of changes. The changes that were kept can then be sent again from there.'
    else:
        # It was withdrawn and then restored from the archive: the list does not hold it any more.
        way = f'Leave it. {listed}'
    require(False, 'CHANGE_TAKEN_BACK', f'This rota was sent with a change that was taken back. {way}', 409)


def materialize_absences(db, actor, workspace, row, reason):
    # Same transaction, after all publication gates and before ledgers read the approved facts.
    changed = False
    for change in row.changes if row else []:
        if change['workspace_id'] == workspace.id and change['status'] == 'approved':
            for staged in change.get('absences', []):
                absence = m.Availability(**{**staged, 'start': aware(staged['start']), 'end': aware(staged['end'])},
                    department_id=workspace.department_id, recorded_by=change['actor_id'])
                db.add(absence)
                changed = True
                history(db, actor, 'availability', absence, reason)
                bump_inputs(db, actor, availability=True)
    # SW3-B-08: one "recorded" notice per person per amendment, naming each absence.
    for person, spans in (absences_by_person(row, workspace, 'approved') if row else {}).items():
        outbox(db, actor, f"availability-published:{workspace.id}:{person}", 'availability', {'person_id': person, 'spans': spans})
    return changed


def rested_on(changes, ident, undone):
    """Whether a later change was made on top of one that was taken back and is still in the draft. Both then go on together,
    and `submit` refuses them until Undo has taken both out."""
    index = next(i for i, c in enumerate(changes) if c['id'] == ident)
    sessions = {sh['id'] for sh in changes[index]['after']}
    return any(c['id'] not in undone and sessions & {sh['id'] for sh in c['after']} for c in changes[index + 1:])


def worked_before(db, publication):
    """The first moment of an archived publication that people had not worked, or had been told is withdrawn."""
    held = db.get(m.Workspace, publication.workspace_id)
    zone = schedule.zone_of(db, publication.department_id)
    kept = local_midnight(schedule.kept_until(publication, held.archived_at, zone, (held.archive_state or {}).get('worked')), zone)
    return min(kept, aware(held.archived_at))  # Duties later that day had not begun: they were withdrawn too.


def on_published(db, actor, workspace, publication, row, reason, *, previous_effective_until=None):
    amended = workspace.base_publication_id
    # In place of an archived rota its people are found when the notice is sent (last_word).
    previous = db.get(m.Publication, amended) if amended else None
    if previous is not None:
        person_changes = personal_changes(db, previous, publication)
    elif workspace.replaces_publication_id:
        previous = db.get(m.Publication, workspace.replaces_publication_id)
        person_changes = replacement_changes(db, previous, publication, workspace.starts_on,
                                             effective_until=previous_effective_until)
    else:
        person_changes = {}
    if row:
        from .carried_changes import continue_waiting, leave_taken_back
        leave_taken_back(db, actor, row, workspace)
        row.changes = [{**c, 'status': 'published'} if c['workspace_id'] == workspace.id else c for c in row.changes]
        row.revision += 1
        history(db, actor, 'publication_change_lists', row, reason)
        continue_waiting(db, actor, workspace, publication, row, reason)
    if amended:
        continue_swaps(db, actor, db.get(m.Publication, amended), publication)
    return person_changes


def staged_availability(db, workspace):
    """Pending absence facts belong only to their hidden list or submitted candidate."""
    if not workspace.base_publication_id or workspace.status in {'published', 'superseded'}:
        return []
    row = change_list(db, workspace.base_publication_id)
    return [{key: val for key, val in absence.items() if key != 'private_reason'} | {'counts_as_unavailable': True, 'retracted': False}
            for change in row.changes if change['status'] in {'draft', 'submitted', 'approved'}
            and (workspace.id == row.workspace_id or workspace.id == change['workspace_id'])
            for absence in change.get('absences', [])] if row else []


def personal_changes(db, previous, publication):
    """Own before/after duties, prepared once per publication for bounded notification delivery."""
    before, after = (schedule.in_force_snapshot(db, pub)['shifts'] for pub in (previous, publication))
    return personal_shift_changes(before, after, previous.snapshot, publication.snapshot)


def replacement_changes(db, previous, publication, starts_on, *, effective_until=None):
    """Compare only predecessor duties that remain in force from the takeover onward."""
    if previous is None:
        return {}
    before_snapshot = previous.snapshot
    zone = before_snapshot.get('timezone') or schedule.zone_of(db, publication.department_id)
    start = local_midnight(starts_on, zone)
    cutoff = local_midnight(effective_until, zone) if effective_until else None
    before = [shift for shift in before_snapshot.get('shifts', [])
              if aware(shift['start']) >= start and (cutoff is None or aware(shift['start']) < cutoff)]
    changes = personal_shift_changes(before, publication.snapshot.get('shifts', []),
                                    before_snapshot, publication.snapshot)
    # A person joining the replacement is part of the audience, while their first
    # duty is a publication for them rather than a changed-duty alert.
    return {person_id: ({} if not change['removed'] else change)
            for person_id, change in changes.items()}


DUTY_ROLES = ('team_lead', 'supervisor_person_id', 'trainee_person_ids')


def roles_of(shift, person):
    """Whether this person leads the session, who supervises them there and whom they supervise: a change of any is a
    change of their duty. Ids only: whoever reads it names them."""
    supervisor = person.get('supervisor_person_id')
    trainees = sorted(p['person_id'] for p in shift['participants'] if p.get('supervisor_person_id') == person['person_id'])
    return {**({'team_lead': True} if person.get('team_lead') else {}),
            **({'supervisor_person_id': supervisor} if supervisor else {}), **({'trainee_person_ids': trainees} if trainees else {})}


def only_changed(change):
    """Without the duties that are the same on both sides: only somebody else on their session changed. The role a duty is
    shown with is no change by itself."""
    def same(row):
        return {key: value for key, value in row.items() if key != 'role_on_duty'}
    removed, added = [], list(change['added'])
    for duty in change['removed']:
        if other := next((row for row in added if same(row) == same(duty)), None):
            added.remove(other)
        else:
            removed.append(duty)
    return {'removed': removed, 'added': added}


def duty_entries(shifts, snapshot, now):
    """(person, session, the duty as a notice names it) for everybody in the sessions that take place. Who leads or
    supervises a duty that is over (`now`: one moment for all that is compared) is no news, so it is not in it."""
    from packages.domain.supervision_teams import shown_role
    from packages.domain.validation import said_role
    for shift in shifts:
        if shift.get('cancelled') or shift.get('closed'):
            continue
        service_ids = sorted(shift['service_ids'])
        for person in shift['participants']:
            entry = {'start': person['start'], 'end': person['end'], 'participation': said_role(person),
                     'role_on_duty': shown_role(person), 'overtime': person['overtime']}
            if aware(person['end']) > now:
                entry.update(roles_of(shift, person))
            entry.update(type=shift['type_snapshot']['name'], location=snapshot['locations'][shift['location_id']]['name'],
                         segments=person.get('segments', []), location_id=shift['location_id'], service_ids=service_ids,
                         services=[snapshot['services'][sid]['name'] for sid in service_ids])
            yield person['person_id'], shift, entry


def personal_shift_changes(before, after, before_snapshot, after_snapshot):
    result, now = {}, m.now()
    for change in delta(before, after):
        for side, key, snapshot in (('before', 'removed', before_snapshot), ('after', 'added', after_snapshot)):
            for pid, _, entry in duty_entries([change[side]] if change[side] else [], snapshot, now):
                result.setdefault(pid, {'removed': [], 'added': []})[key].append(entry)
    changes = {pid: only_changed(change) for pid, change in result.items()}
    return {pid: change for pid, change in changes.items() if change['removed'] or change['added']}


def reported_duties(db, department_id, *filters):
    """The recorded assignment, then matching reservations in direct published amendments."""
    R, A, S, P = m.RequestRecord, m.Assignment, m.Shift, m.Publication
    action = R.details['replace_action']
    duties = (select(R.id.label('request_id'), P.id.label('publication_id'),
                     S.id.label('shift_id'), A.id.label('assignment_id'))
              .select_from(R).join(A, A.id == action['assignment_id'].as_string())
              .join(S, S.id == A.shift_id).join(P, P.workspace_id == S.workspace_id)
              .where(R.department_id == department_id, P.department_id == department_id,
                     R.kind == 'absence_report', R.status.in_(('submitted', 'approved')),
                     R.person_id == A.person_id, R.start == A.start, R.end == A.end,
                     P.id == action['publication_id'].as_string(),
                     S.id == action['shift_id'].as_string(), *filters).cte(recursive=True))
    # These predecessor IDs already passed the scoped query. Match only those exact rows.
    shifts, assignments = S.__table__, A.__table__
    old_shift, old_assignment = shifts.alias('reported_shift'), assignments.alias('reported_assignment')

    def services(shift):
        return select(m.ShiftService.service_id).where(m.ShiftService.shift_id == shift.c.id).correlate(shift)

    def same_values(left, right):
        return ~left.except_(right).exists() & ~right.except_(left).exists()

    def same_json(model, old, field):
        left, right = model.c[field], old.c[field]
        # Snapshot objects can carry the same fields in another order. Array order is significant.
        if db.get_bind().dialect.name == 'postgresql':
            from sqlalchemy.dialects.postgresql import JSONB
            return cast(left, JSONB) == cast(right, JSONB)

        def entries(column, owner):
            rows = func.json_tree(column).table_valued('fullkey', 'type', 'atom')
            return select(rows.c.fullkey, rows.c.type, rows.c.atom).correlate(owner)

        return (cast(left, Text) == cast(right, Text)) | same_values(entries(left, model), entries(right, old))

    def unique_lineage(shift):
        sibling = shifts.alias()
        return ~select(sibling.c.id).where(sibling.c.workspace_id == shift.c.workspace_id, sibling.c.id != shift.c.id,
            func.coalesce(sibling.c.lineage_id, sibling.c.id) == func.coalesce(shift.c.lineage_id, shift.c.id)
        ).correlate(shift).exists()

    old_services, new_services = services(old_shift), services(shifts)
    return duties.union_all(
        select(duties.c.request_id, P.id, S.id, A.id).select_from(duties)
        .join(old_shift, old_shift.c.id == duties.c.shift_id)
        .join(old_assignment, old_assignment.c.id == duties.c.assignment_id)
        .join(P, P.supersedes_id == duties.c.publication_id)
        .join(S, S.workspace_id == P.workspace_id).join(A, A.shift_id == S.id)
        .where(P.department_id == department_id, S.cancelled.is_(False),
               S.lineage_id == func.coalesce(old_shift.c.lineage_id, old_shift.c.id),
               S.start == old_shift.c.start, S.end == old_shift.c.end, S.location_id == old_shift.c.location_id,
               unique_lineage(old_shift), unique_lineage(shifts), S.assignment_type_id == old_shift.c.assignment_type_id,
               S.type_revision == old_shift.c.type_revision, S.series_id.is_not_distinct_from(old_shift.c.series_id),
               S.occurrence_on.is_not_distinct_from(old_shift.c.occurrence_on),
               same_json(shifts, old_shift, 'attributes'), same_json(shifts, old_shift, 'type_snapshot'),
               same_values(old_services, new_services),
               A.person_id == old_assignment.c.person_id, A.start == old_assignment.c.start,
               A.end == old_assignment.c.end, A.participation == old_assignment.c.participation,
               A.overtime == old_assignment.c.overtime, A.team_lead == old_assignment.c.team_lead,
               A.supervisor_person_id.is_not_distinct_from(old_assignment.c.supervisor_person_id),
               same_json(assignments, old_assignment, 'segments')))


def current_reported_duties(db, actor, *filters):
    """In-force, still actionable assignments for Home and coordinator notifications."""
    R, S = m.RequestRecord, m.Shift
    zone = schedule.zone_of(db, actor.department_id)
    at = m.now()
    # A running duty of an archived rota is only shown: nobody can be named for it, so there is nothing to do about it.
    publications = [p for p in schedule.running_publications(db, actor.department_id, at.astimezone(ZoneInfo(zone)).date(), zone=zone, light=True)
                    if not isinstance(p, schedule.Running)]
    if not publications:
        return None
    duties = reported_duties(db, actor.department_id, R.end > at, *filters)
    return (select(duties, R.person_id, R.start.label('start_at'), R.end.label('end_at'),
                   R.status.label('request_status'), S.start.label('shift_start'))
            .select_from(duties).join(R, R.id == duties.c.request_id).join(S, S.id == duties.c.shift_id)
            .where(S.cancelled.is_(False), or_(*(schedule.in_force_clause(p, zone) for p in publications))).subquery())


def current_absence_replacements(db, actor, request_ids):
    """Resolve approved reports to an unchanged assignment still in force."""
    R = m.RequestRecord
    duties = current_reported_duties(db, actor, R.id.in_(request_ids), R.status == 'approved')
    if duties is None:
        return {}
    return {row.request_id: {'key': 'amend_publication', 'publication_id': row.publication_id,
        'shift_id': row.shift_id, 'assignment_id': row.assignment_id, 'start': aware(row.shift_start).isoformat()}
        for row in db.execute(select(duties))}


def absence_attention(db, actor):
    if not actor.permits('coordinator'):
        return None
    duties = current_reported_duties(db, actor)
    if duties is None:
        return None
    d, P = duties.c, m.Person
    query = (select(d.request_id, d.person_id, P.display_name.label('person_name'), d.start_at, d.end_at,
                    d.request_status, d.shift_id, d.assignment_id, d.publication_id)
             .select_from(duties).join(P, P.id == d.person_id))
    source = query.subquery()
    session_filter = select(source.c.shift_id).distinct()
    count = db.scalar(select(func.count()).select_from(session_filter.subquery()))
    ranked = select(source, func.row_number().over(
        partition_by=source.c.shift_id, order_by=(source.c.start_at, source.c.request_id)).label('sample_number')).subquery()
    sample = db.execute(select(ranked).where(ranked.c.sample_number == 1)
                        .order_by(ranked.c.start_at, ranked.c.request_id).limit(5)) if count else []
    return {'key': 'absence_reported', 'count': count, 'session_filter': session_filter, 'sample': [
        {'request_id': rid, 'person_id': pid, 'person': name, 'start': aware(start).isoformat(),
         'end': aware(end).isoformat(), 'status': status, 'replace_action': {
             'key': 'amend_publication', 'publication_id': pub, 'shift_id': sid, 'assignment_id': aid}}
        for rid, pid, name, start, end, status, sid, aid, pub, _ in sample]} if count else None


def followed_duties(previous, publication, wanted):
    """Where each wanted assignment of the previous version stands in the new one: (the same duty's assignment there,
    why the others have none and who newly has exactly that part of the session instead).

    A duty is the same while its session and this person's own part in it are unchanged. Who else works in that session may
    change, their supervisor too: the swap is checked again before it is published, the pairing rules included."""
    def own_part(shift, part):
        return swaps.semantic_content([{**shift, 'participants': [{**part, 'supervisor_person_id': None}]}])
    same, ended = {}, dict.fromkeys(wanted, (swaps.DUTY_CLOSED, frozenset()))
    for old, new in pairs(previous.snapshot['shifts'], publication.snapshot['shifts']):
        for part in old['participants'] if old else ():
            if part['id'] not in ended or new is None or new['cancelled'] or new.get('closed'):
                continue
            own = [p for p in new['participants'] if p['person_id'] == part['person_id']]
            content = own_part(old, part)
            matches = [p['id'] for p in own if own_part(new, p) == content]
            if len(matches) == 1:
                same[part['id']] = matches[0]
                del ended[part['id']]
            else:
                before = {p['person_id'] for p in old['participants']}
                ended[part['id']] = (swaps.DUTY_CHANGED if own else swaps.DUTY_REASSIGNED, frozenset(
                    p['person_id'] for p in new['participants'] if p['person_id'] not in before
                    and own_part(new, {**p, 'person_id': part['person_id']}) == content))
    return same, ended


def _why_ended(row, ended):
    """Why a swap whose duties are not all as they were ends, or None while they are."""
    takers = {row.first_assignment_id: row.recipient_person_id, **(
        {row.second_assignment_id: row.proposer_person_id} if row.second_assignment_id else {})}
    reasons = [ended[a][0] for a in takers if a in ended]
    # The coordinator did by hand what the two had agreed: no news that somebody lost a duty.
    done = [a for a, taker in takers.items() if a in ended and taker in ended[a][1]]
    if done and len(done) == len(reasons):
        return swaps.ALREADY_DONE if len(done) == len(takers) else swaps.PARTLY_DONE
    return next(iter(reasons), None)


def continue_swaps(db, actor, previous, publication):
    """Every swap still under way on the previous version goes on where it was, or ends and says why."""
    S = m.SwapRequest
    on_previous = select(S).where(S.department_id == publication.department_id,
                                  S.publication_id == previous.id).order_by(S.created_at, S.seq)
    for row in list(db.scalars(on_previous.where(swaps.undecided()))):
        swaps.end_undecided(db, row)  # its first duty began while this was being published
    rows = list(db.scalars(on_previous.where(S.status.in_(swaps.OPEN_STATES), swaps.live_until_clause() > m.now())))
    duties = {row.id: [a for a in (row.first_assignment_id, row.second_assignment_id) if a] for row in rows}
    if previous.current:
        # A new rota took over later days. A swap of the days still in force stays, but a change prepared for it holds the
        # other days as well and could never be approved.
        kept = [row for row in rows if all(swaps.in_force(db, previous, db.get(m.Assignment, a)) for a in duties[row.id])]
        for row in kept:
            if row.status == 'reviewing':
                swaps.prepare_again(db, row)
        rows = [row for row in rows if row not in kept]
    if not rows:
        return
    same, ended = followed_duties(previous, publication, {a for row in rows for a in duties[row.id]})
    # Batch read-only publication & staff lookup state once across all swaps continued onto `publication`.
    named_rows = [row for row in rows if not (row.open_offer and row.recipient_person_id is None)]
    carry_cache = None
    if named_rows:
        from apps.api.auth import department_roles
        dept = db.get(m.Department, publication.department_id)
        zone = db.get(m.Organisation, dept.organisation_id).timezone
        today = aware(m.now()).astimezone(ZoneInfo(zone)).date()
        identity_ids = {i for row in named_rows for i in (row.proposer_id, row.recipient_id) if i}
        person_ids = {p for row in named_rows for p in (row.proposer_person_id, row.recipient_person_id) if p}
        assign_ids = {same[a] for row in named_rows for a in duties[row.id] if a in same}
        assigns = {a.id: a for a in db.scalars(select(m.Assignment).where(m.Assignment.id.in_(assign_ids)))} if assign_ids else {}
        shift_ids = {a.shift_id for a in assigns.values()}
        shifts = {sh.id: sh for sh in db.scalars(select(m.Shift).where(m.Shift.id.in_(shift_ids)))} if shift_ids else {}
        bindings = list(db.scalars(select(m.RoleBinding).where(
            m.RoleBinding.department_id == dept.id, m.RoleBinding.identity_id.in_(identity_ids)))) if identity_ids else []
        waiting_ids = set(db.scalars(select(m.SwapEvent.swap_id).where(
            m.SwapEvent.swap_id.in_([row.id for row in named_rows]),
            m.SwapEvent.detail["waits_for_approval"].as_boolean().is_(True)).distinct()))
        carry_cache = {
            m.Department: {dept.id: dept},
            m.Publication: {publication.id: publication},
            m.Identity: {i.id: i for i in db.scalars(select(m.Identity).where(m.Identity.id.in_(identity_ids)))} if identity_ids else {},
            m.Person: {p.id: p for p in db.scalars(select(m.Person).where(m.Person.id.in_(person_ids)))} if person_ids else {},
            m.Assignment: assigns,
            m.Shift: shifts,
            "roles": department_roles(db, dept.id, day=today, bindings=bindings),
            "today": today,
            "zone": zone,
            "waiting": waiting_ids,
            "all_current": schedule.is_current(db, publication),
            "system_actor": swaps.system_actor(db, dept.id),
        }
    for row in rows:
        reason = _why_ended(row, ended)
        if previous.current and any(swaps.in_force(db, previous, db.get(m.Assignment, a)) for a in duties[row.id]):
            reason = swaps.DUTIES_APART
        if not (row.open_offer and row.recipient_person_id is None):
            swaps.carry_on(db, row, publication, same, reason, cache=carry_cache)
            continue
        replacement = swaps.successor(row, publication, same) if reason is None else None  # as it stood before it is closed
        row.status, row.revision = 'withdrawn', row.revision + 1
        if replacement is not None:
            db.add(replacement)
            db.flush()
            swaps.event(db, actor, replacement, 'reopened', 'Unchanged offered duty continued on the successor publication')
        else:
            outbox(db, actor, f'swap:{row.id}:{row.revision}:rota_changed', 'swap',
                {'swap_id': row.id, 'person_ids': [row.proposer_person_id], 'notice': 'rota_changed'})


def _changed_by(later, publication_id):
    """`later` is a change of that very version. A rota that takes an archived one's place supersedes it too, but nothing
    of the archived one goes on in it."""
    return and_(later.supersedes_id == publication_id, select(m.Workspace.id).where(
        m.Workspace.id == later.workspace_id, m.Workspace.base_publication_id == publication_id).correlate_except(m.Workspace).exists())


def _ended_earlier():
    """Swaps both people had taken part in that an earlier release left open on a version replaced before their deadline.
    This release closes them when it publishes (continue_swaps), so nothing else is stored like this."""
    S, P, D, later = m.SwapRequest, m.Publication, m.Department, aliased(m.Publication)
    return (select(S).join(P, P.id == S.publication_id).join(D, D.id == S.department_id)
            .where(S.status.in_(('counteroffered', *swaps.AGREED_STATES)), P.current.is_(False), swaps.first_start_clause() > m.now(),
                   select(later.id).where(_changed_by(later, P.id), later.created_at < S.expires_at).correlate(P, S).exists()))


def organisations_with_ended_earlier(db):
    return swaps.organisations_with(db, ('counteroffered', *swaps.AGREED_STATES))


def _ended_earlier_key(department_id, person_id):
    # Unique in the outbox: one such notice for each person, whichever worker comes first and however often one starts.
    return f'swap-ended-earlier:{department_id}:{person_id}'


def _current_version(db, publication_id):
    """The version of the rota that is published now, following the amendments of this one."""
    P = m.Publication
    while (row := db.execute(select(P.id, P.current).where(P.id == publication_id)).first()) is not None and not row.current:
        publication_id = db.scalar(select(P.id).where(_changed_by(P, row.id)))
    publication = db.get(P, row.id) if row is not None else None
    return publication if publication is not None and schedule.is_current(db, publication) else None


def ended_earlier(db, organisation_id):
    """(department, person) -> the swaps an earlier release ended without a word when another change was published, where
    offering them again makes sense: every duty is still ahead on the current rota and still its person's, both people may
    take part, and none of the duties was offered or swapped since. Reads only: no stored swap changes."""
    S, A, P = m.SwapRequest, m.Assignment, m.Publication
    found, by_version = defaultdict(list), defaultdict(list)
    candidates = list(db.scalars(_ended_earlier().where(m.Department.organisation_id == organisation_id,
                                                       P.department_id == S.department_id)
                                 .order_by(S.created_at, S.seq)))
    if not candidates:
        return {}

    department_ids = {row.department_id for row in candidates}
    departments = {row.id: row for row in db.scalars(select(m.Department).where(
        m.Department.id.in_(department_ids), m.Department.organisation_id == organisation_id))}
    organisations = {row.id: row for row in db.scalars(select(m.Organisation).where(
        m.Organisation.id.in_({department.organisation_id for department in departments.values()})))}
    # Identity and role checks retain the command path's date, disabled, inactive, and administrator semantics,
    # while keeping the cache local to this transaction and department.
    identity_ids = {identity_id for row in candidates for identity_id in (row.proposer_id, row.recipient_id) if identity_id}
    person_ids = {person_id for row in candidates for person_id in (row.proposer_person_id, row.recipient_person_id) if person_id}
    identity_people = list(db.execute(select(m.Identity, m.Person).outerjoin(
        m.Person, m.Person.id == m.Identity.person_id).where(
            m.Identity.id.in_(identity_ids), or_(m.Person.id.in_(person_ids), m.Person.id.is_(None)))))
    identities = {identity.id: identity for identity, _ in identity_people}
    people = {person.id: person for _, person in identity_people if person is not None}
    authority = {}
    for department_id, department in departments.items():
        authority[department_id] = {
            m.Department: {department_id: department},
            m.Identity: identities,
            m.Person: people,
            'roles': department_roles(db, department_id),
            'today': swaps._local_today(db, department_id),
            'organisation': organisations.get(department.organisation_id),
        }
    identity_results = {}
    for row in candidates:
        cache = authority.get(row.department_id)
        for identity_id, person_id in ((row.proposer_id, row.proposer_person_id),
                                       (row.recipient_id, row.recipient_person_id)):
            key = (row.department_id, identity_id, person_id)
            if key not in identity_results:
                identity_results[key] = bool(cache and swaps.staff_identity(
                    db, identity_id, person_id, row.department_id, cache))

    for row in candidates:
        by_version[row.publication_id].append(row)
    old_publications = {row.id: row for row in db.scalars(select(P).where(P.id.in_(by_version),
        P.department_id.in_(department_ids)))}
    current_by_version = {}
    for publication_id, rows in by_version.items():
        previous = old_publications.get(publication_id)
        current = _current_version(db, publication_id) if previous is not None else None
        if current is not None and current.department_id == previous.department_id \
                and current.department_id in departments \
                and current.workspace_id and organisations.get(departments[current.department_id].organisation_id):
            current_by_version[publication_id] = current

    wanted_by_version = {
        publication_id: {assignment_id for row in rows for assignment_id in
                         (row.first_assignment_id, row.second_assignment_id) if assignment_id}
        for publication_id, rows in by_version.items() if publication_id in current_by_version}
    same_by_version = {}
    successor_ids = set()
    for publication_id, wanted in wanted_by_version.items():
        same, _ = followed_duties(old_publications[publication_id], current_by_version[publication_id], wanted)
        same_by_version[publication_id] = same
        successor_ids.update(same.values())

    # The old and successor assignment maps are each one tenant/department-scoped IN read.  Keeping the publication
    # alongside the row rejects an assignment reference that happens to exist in another rota or department.
    old_ids = {assignment_id for wanted in wanted_by_version.values() for assignment_id in wanted}
    old_rows = db.execute(select(A, P.id.label('publication_id'), P.department_id.label('department_id'))
        .join(m.Shift, m.Shift.id == A.shift_id).join(m.Workspace, m.Workspace.id == m.Shift.workspace_id)
        .join(P, P.workspace_id == m.Workspace.id)
        .where(A.id.in_(old_ids), P.id.in_(wanted_by_version), P.department_id.in_(department_ids),
               m.Workspace.department_id == P.department_id)).all() if old_ids else []
    old_by_key = {(department_id, publication_id, assignment.id): assignment
                  for assignment, publication_id, department_id in old_rows}
    successor_publication_ids = {current.id for current in current_by_version.values()}
    successor_rows = db.execute(select(A, P.id.label('publication_id'), P.department_id.label('department_id'))
        .join(m.Shift, m.Shift.id == A.shift_id).join(m.Workspace, m.Workspace.id == m.Shift.workspace_id)
        .join(P, P.workspace_id == m.Workspace.id)
        .where(A.id.in_(successor_ids), P.id.in_(successor_publication_ids), P.department_id.in_(department_ids),
               m.Workspace.department_id == P.department_id)) \
        .all() if successor_ids else []
    successor_by_key = {(department_id, publication_id, assignment.id): assignment
                        for assignment, publication_id, department_id in successor_rows}

    # Duplicate detection intentionally reads every swap in these departments, regardless of status or publication.
    duplicate_rows = db.execute(select(S.id, S.department_id, S.created_at, A.person_id, A.start)
        .join(A, or_(A.id == S.first_assignment_id, A.id == S.second_assignment_id))
        .join(m.Shift, m.Shift.id == A.shift_id).join(m.Workspace, m.Workspace.id == m.Shift.workspace_id)
        .join(P, P.workspace_id == m.Workspace.id)
        .where(S.department_id.in_(department_ids), P.department_id == S.department_id,
               m.Workspace.department_id == P.department_id)).all()
    duplicate_by_swap = defaultdict(list)
    for swap_id, department_id, created_at, person_id, start in duplicate_rows:
        duplicate_by_swap[swap_id].append((department_id, aware(created_at), person_id, aware(start)))
    duplicates = [(swap_id, department_id, created_at, person_id, start)
                  for swap_id, entries in duplicate_by_swap.items()
                  for department_id, created_at, person_id, start in entries]

    for publication_id, rows in by_version.items():
        current = current_by_version.get(publication_id)
        same = same_by_version.get(publication_id, {})
        previous = old_publications.get(publication_id)
        if current is None or previous is None:
            continue
        for row in rows:
            if previous.department_id != row.department_id or current.department_id != row.department_id:
                continue
            old = [old_by_key.get((row.department_id, publication_id, assignment_id)) for assignment_id in
                   (row.first_assignment_id, row.second_assignment_id) if assignment_id]
            if len(old) != len([assignment_id for assignment_id in (row.first_assignment_id, row.second_assignment_id) if assignment_id]) \
                    or not all(assignment is not None and assignment.id in same for assignment in old):
                continue
            successors = [successor_by_key.get((row.department_id, current.id, same[assignment.id])) for assignment in old]
            if not all(successor is not None and swaps.in_force(db, current, successor) for successor in successors):
                continue
            if not (identity_results.get((row.department_id, row.proposer_id, row.proposer_person_id), False)
                    and identity_results.get((row.department_id, row.recipient_id, row.recipient_person_id), False)):
                continue
            # By person and start, as each version of the rota has its own assignments.  The index includes withdrawn,
            # published, and equal-timestamp swaps, matching the original correlated query exactly.
            row_created_at = aware(row.created_at)
            old_duties = {(assignment.person_id, aware(assignment.start)) for assignment in old}
            if any(other_id != row.id and department_id == row.department_id and created_at >= row_created_at
                   and (person_id, start) in old_duties
                   for other_id, department_id, created_at, person_id, start in duplicates):
                continue
            duties = []
            begins = min(aware(assignment.start) for assignment in old).isoformat()
            for person_id in (row.proposer_person_id, row.recipient_person_id):
                # Each reader's own duty; whoever was to take a give-away has none in it.
                assignment = next((assignment for assignment in old if assignment.person_id == person_id), old[0])
                duty = swaps.summary(current, same[assignment.id])
                successor = successor_by_key.get((row.department_id, current.id, duty['assignment_id'])) if duty else None
                duties.append((person_id, duty, successor))
            if not all(duty is not None and successor is not None for _, duty, successor in duties):
                continue
            for person_id, duty, successor in duties:
                found[row.department_id, person_id].append({
                    'publication_id': current.id, 'shift_id': successor.shift_id,
                    'begins': begins,
                    'duty': {key: duty[key] for key in ('type', 'location', 'start', 'end')}})
    keys = set(found)
    existing = set(db.scalars(select(m.Outbox.event_key).where(
        m.Outbox.event_key.in_({_ended_earlier_key(*key) for key in keys})))) if keys else set()
    return {key: sorted(entries, key=lambda entry: entry['duty']['start']) for key, entries in found.items()
            if _ended_earlier_key(*key) not in existing}


def tell_ended_earlier(db, department_id, person_id, entries):
    """One notice for this person about all of them, once. The writer's lock orders two workers, and the key is unique."""
    key = _ended_earlier_key(department_id, person_id)
    if db.scalar(select(m.Outbox.id).where(m.Outbox.event_key == key)) is not None:
        return False
    outbox(db, swaps.system_actor(db, department_id), key, 'swap', {'person_ids': [person_id], 'notice': 'ended_earlier',
        'duties': [entry['duty'] for entry in entries], 'duty_start': max(entry['begins'] for entry in entries),
        # The link follows this duty to the version that is current when it is opened.
        'publication_id': entries[0]['publication_id'], 'shift_id': entries[0]['shift_id']})
    return True


def report_settings(db, actor):
    row = db.scalar(select(m.AbsenceReportSettings).where(m.AbsenceReportSettings.department_id == actor.department_id))
    return {'document_required': row.document_required if row else False, 'revision': row.revision if row else 1}


def save_report_settings(db, actor, command):
    require_role(actor, 'admin')
    value = s.AbsenceReportSettingsInput.model_validate(command.payload)
    row = db.scalar(select(m.AbsenceReportSettings).where(m.AbsenceReportSettings.department_id == actor.department_id))
    expected(row or SimpleNamespace(revision=1), command.expected_revision)
    if row is None:
        row = m.AbsenceReportSettings(department_id=actor.department_id, document_required=False, revision=1)
        db.add(row)
        db.flush()
        history(db, actor, 'absence_report_settings', row, value.reason)
    previous = row.document_required
    row.document_required, row.revision = value.document_required, row.revision + 1
    history(db, actor, 'absence_report_settings', row, value.reason)
    return {**report_settings(db, actor), 'undo': {'kind': 'absence_report.settings', 'expected_revision': row.revision,
            'payload': {'document_required': previous, 'reason': value.reason}}}


def own_absence_summary(row, actor):
    if row.kind != 'absence_report' or not actor.person_id or row.person_id != actor.person_id:
        return {}
    details = row.details or {}
    assignment_id = (details.get('replace_action') or {}).get('assignment_id')
    if not assignment_id:
        return {}
    from .leave_disclosure import canonical_absence_category, leave_wording
    wording = leave_wording(None, actor, row, own=True)
    category = details.get('reporter_category')
    return s.OwnAbsenceReportSummary(assignment_id=assignment_id, created_at=row.created_at,
        absence_category=canonical_absence_category(category),
        note=wording.get('note')).model_dump(mode='json', exclude_none=True)


def create_absence_report(db, actor, command):
    require_role(actor, 'staff')
    person_id = swaps.own_person(db, actor)
    value = s.AbsenceReportInput.model_validate(command.payload)
    publication = scoped(db, m.Publication, value.publication_id, actor)
    assignment = db.get(m.Assignment, value.assignment_id)
    shift = db.get(m.Shift, assignment.shift_id) if assignment else None
    require(assignment is not None and shift is not None and shift.workspace_id == publication.workspace_id
            and assignment.person_id == person_id, 'SWAP_ASSIGNMENT_NOT_FOUND', 'Choose your own published assignment', 404)
    require(schedule.is_current(db, publication) and not shift.cancelled and aware(assignment.end) > m.now()
            and swaps.in_force(db, publication, shift), 'ABSENCE_DUTY_UNAVAILABLE', 'Choose a current duty that has not ended', 409)
    settings = report_settings(db, actor)
    require(not settings['document_required'] or bool((value.document_reference or '').strip()),
            'ABSENCE_DOCUMENT_REQUIRED', 'A supporting document reference is required')
    R = m.RequestRecord
    duties = reported_duties(db, actor.department_id, R.person_id == person_id,
                            R.start == assignment.start, R.end == assignment.end)
    duplicate = db.scalar(select(duties.c.request_id).where(duties.c.assignment_id == assignment.id))
    require(duplicate is None, 'REQUEST_DUPLICATE', 'This absence has already been reported', 409)
    action = {'key': 'amend_publication', 'publication_id': publication.id, 'shift_id': shift.id,
              'assignment_id': assignment.id}
    request = m.RequestRecord(department_id=actor.department_id, person_id=person_id, kind='absence_report',
        start=assignment.start, end=assignment.end, private_reason=value.reason, created_by=actor.identity_id,
        details={'replace_action': action, 'availability_kind': 'actual_absence', 'leave_type': '',
                 'note': value.note, 'document_reference': value.document_reference, 'document_policy': settings,
                  **({'reporter_category': value.category} if value.category is not None else {})})
    db.add(request)
    db.flush()
    outbox(db, actor, 'request:' + request.id, 'request',
           {'request_id': request.id, 'person_id': person_id, 'request_status': request.status, 'request_kind': request.kind})
    from .availability import absence_report_record
    return {'record': absence_report_record(request, actor, db), 'warnings': [],
            'message': 'Reported. An approver decides the absence; the coordinator arranges replacement cover.'}
