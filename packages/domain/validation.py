"""The single scheduling/coverage evaluator: pure functions, no database writes.

Independent tests provide expected outcomes. Names/labels never select behaviour.
A supported shared duty is one shift with multiple services, not an overlap waiver.
"""
from bisect import bisect_left, bisect_right, insort
from collections import defaultdict
from copy import deepcopy
from functools import lru_cache
from itertools import chain
import json
import pickle
from datetime import date, datetime, timedelta, timezone, UTC
from zoneinfo import ZoneInfo
from .participation import presence_intervals
from . import leadership
from .handover import handovers
from .day_pairing import KIND as DAY_PAIRING, evaluate_day_pairing
from .duty_runs import CODES as DUTY_RUN_CODES, evaluate_duty_run
from .time import (
    DEFAULT_WEEK_START, aware, configured_duration_matches, duration_hours,
    duration_refusal, duty_minutes, for_the_whole_duty, local_clock,
    local_midnight, now, overlaps, parse_date, union_hours, week_start_of,
    within_duty_duration_limit, zone_info,
)
from packages.contracts.schemas import (
    INTERNAL_CHECK_KEYS, TypeDefinition, WORKLOAD_COUNT_KINDS, requirement_key, safety_rule, validate_attributes,
)
from .input_manifest import digest
from .conditions import (COUNTED, EvaluationSnapshot, INHERITED_LEVEL, OUTRANKED, PERSON_FACTS, PERSON_SCOPE_KEYS, SESSION_FIELDS, SESSION_SETUP_FIELDS, absolute_values, active_rules, asked_of_people, asks_only, beside_facts, bound_fact_cache, change_points, conditions_match, freeze_key,
                         snapshot_with_token, _ALL_WEEKDAYS, _CLOCK_KEYS, _SCOPE_CACHE_LIMIT, _all_change_points, _change_points, _clock_all_day, _has_relative, _interval_invariant_meta, _own_hours_meta, _session_answer, _snapshot_scope_answer,
                         has_dated_person_lines, has_person_lines, has_session_lines, is_universal_scope, necessary_person_values, numbers_beside, own_hours, read_for, replacing_rules, scope_segments, scope_tree, selector_sources, setup_excludes,
                         counting_key, counting_views, cover_trigger_ids, eligible_supervisors, reported_rule_id, safety_scope_inputs, scope_applies,  # noqa: E501
                         scope_matches_throughout, unchanged_stretch, unreplaced, without_level)
from .assignment_override import ZERO_LIMIT_FINDING_CODES
from .patterns import SHAPE_KINDS
from .weekends import presence_weekends
from .recurrence import inactive, series_definition, usual_assignee_ids, with_series_state
from .overlap import evaluate_overlaps, overlap_pair_keys, stands_on
from .supervision_levelling import (levelled_finding, round_robin_finding, session_spread_groups,  # noqa: E501
                                    session_spread_policies, spread_gap, spread_policy_key, spread_tie_key)  # noqa: E501
from .generation_scope import pooled_anchor, selected_session_ids
from .staffing_combinations import CODE as STAFFING_COMBINATION_TARGET, membership_classes, rank_and_shortfall
from .request_leave_provenance import effective_status

# 47: bind rotation leave policies and actual-absence conflicts to validation results.
# 48: invalidate stored checks for actionable, grouped session overlap findings.
# 49: bind finding causes and working-day quota amounts to validation results.
# 50: bind conflict-aware supervision and its trial-cache dependencies to validation results.
# 53: invalidate checks made without both parent capacity chains.
# 54: invalidate checks made without overtime permission for extra-cover placements.
# 55: invalidate checks without the counted population of supervision capacity findings.
# 56: bind current safety scopes with their current department definitions.
# 57: qualify against current ranks and check current opening ancestry at publication.
# 59: preserve captured capacity while applying live validity to both location chains.
# 60: combine baseline safety with error-level findings for mandatory session supervision spread.
# 61: also bind complete quota catalogues, overlaid bounds, and distinct scoped cover lines.
# 62: check drafts against their captured booked places and services until Refresh.
# 64: invalidate checks without advisory staffing combination findings.
# 65: invalidate checks for workload proration zero/unknown resolution and canonical rule-source citations.
# 66: rank-eligible spread peers and proven weekly trainee rounds.
# 67: prove weekly turns against actual required staffing and quota shortfalls.
# 68: bind weekly checks to the requested-work contract.
# 71: bind trial handover findings to their session and recheck changed transfer qualifications.
# 73: invalidate checks made without per-line overtime limits and dated service combinations (72 is retired).
# 74: count prior turns from fairness_history in DutyAlternation (#4211).
# 75: add the published finding_key and evidence_state to every finding.
# 77: advice never replaces a must through a blank strength (#4577; 76 is taken by unmerged work).
# 90: count a quota whose period begins or ends on a midnight that the clocks skip (#4561); main counts from 90, the release branch from 78.
# 91: a strength taken from above is kept for the hours it was asked for (#4802); the release branch has its own number.
# 92: only an unsupervised duty's own reason waives its missing supervisor (#4719).
# 93: only sessions that take place count for a shared team lead, over midnight too (#4837).
# 93: a rest or next-day limit holds between two rotas (#4798); the release branch has its own number.
# 93: a person's own quota line with dates takes the broader line away on those dates only (#4887).
# 94: a blank strength is taken for each choice of "Count: Each", from the days that choice counts (#4933).
# 94: a minimum for some weekdays or dates shrinks by the share of its own days that another line took over (#4754).
# 94: with "Count: Each", what holds when a night starts is kept apart from what holds for all of it (#5085).
# 95: work a rest limit does not concern no longer hides the duty it names (#4906).
# 96: a duty keeps its times on the wall when the clocks change, for its length, staffing and equipment (#4621, #4981).
# 96: a night over the week's end counts its hours in each week under that week's strength (#4751).
# 96: an open draft holds every mandatory limit on today's lists, and continuity counts today's trainees (#4592).
# 97: duties worked before a rota was archived go on counting beside it (#4840).
# 98: in Allocation order an advice never replaces a mandatory place (#4760).
# 99: on the night the clocks go forward, staffing, rooms and equipment keep their times on the wall (#4663).
# 100: a remembered eligibility answer is shared only by duties that need the same programmes of the same ranks (#4718).
# 101: a role on a duty is read by rank and skill on its day, unless a planner chose it (#5418).
# 105: where a number of a person changes inside a week, a month or a block, a quota counts all work there for the number of the
#      last work and its own work for one before it. A rule for a clinic, a duty type or some dates replaces a limit only where all
#      the work is its own (#4930, #5044).
# 106: a mandatory problem that a published rota had already is marked in the check of a change to it (#4952).
# 107: counted quota work follows a person's rank changes inside the period (#4930, #5044).
# 109: a limit the department has replaced since the draft was made is a hint, as Submit reads only today's (#4746).
# 110: a gap that a rule finds on the draft's lists and on today's is reported once (#4744).
# 112: reserved engine tuple for PR #5372 after syncing the latest main fixes.
# 113: typed leave reasons exclude overlapping bookings from minimum cover (#5128).
# 114-116: reserved by solver work on origin/main.
# 117: reserved engine tuple for PR #5372 after syncing origin/main.
# 111: weekday-filtered proration and running-total split-draft rounding across legacy and explicit quotas (#4635).
# 113: a typed reason counts on neither of two overlapping bookings for minimum cover (#5128).
# 115: cross-rota travel limits apply when naming either duty (#4866).
# 116: in an amendment, a finding about two duties stands on the amendment's own (#4891).
# 117: team leads on leave do not count toward shared concurrent minima (#4904).
# 120: a rule keeps the rooms and pools of a published rota as they were published (#4843).
# 122: fill_priority._order_rounds excludes overlapping typed-reason leave bookings (#5280).
# 123: replaced minimum share covers the same days as counted work across dated dimension changes (#5105).
# 124: period-boundary post-midnight hours read dated person facts at counting-period start (#5104).
# 126: submit, approve and publish check live room and area capacity (#5012).
# 127: both duties of an overlap count against limit excuses (#5283).
# 129: weekly duty strength is anchored at the duty start (#5097).
# 130: reserved engine tuple for PR #5372 after syncing origin/main.
# 131: day pairing limits, weekday and slot rotation, conditional quota numbers and stepped supervision cadence.
ENGINE_VERSION = "manual-core-131"
STAFFING_RULE_KINDS = frozenset({'minimum_cover', 'maximum_participants'})
LEAVE_BUFFER_KINDS = frozenset({'approved_leave', 'recorded_leave'})
OVER_MAXIMUM = {"MAXIMUM_PARTICIPANTS", "SCOPED_PARTICIPANT_LIMIT"}



# Rule kinds the per-person rule loop of `evaluate` leaves to other checks (restrictions, quotas, cover, shapes...).
NOT_PERSON_RULES = frozenset({"restriction", "block_quota", "minimum_cover", "maximum_participants", "supervision_limit", "spread_evenly", "supervision_continuity",
                              "absence_closure", "allocation_preference", "allocation_overtime", "balance_goal", "team_lead_requirement",
                              "staffing_combinations", "handover_overlap"}) | SHAPE_KINDS
PERSON_ROWS = ("memberships", "grants", "eligibilities", "availability", "rotations", "programme_memberships", "mentorships")
# Quotas and balance own their periods; minimum rest already selects every neighbouring commitment.
VALIDITY_FOCAL_ONLY_KINDS = WORKLOAD_COUNT_KINDS - {'block_quota', 'balance_goal', 'min_rest'}
CROSS_DEPARTMENT_WORKLOAD_KINDS = frozenset({
    'max_hours', 'max_duties', 'max_consecutive_days', 'max_consecutive_weekends',
})


class PersonRowsIndex(dict):
    """Indexed person rows with a cheap length guard for mutable trial copies."""
    def __init__(self, values, source_lengths):
        super().__init__(values)
        self.source_lengths = source_lengths


def finding_observations(validation):
    """Every checked constraint behind the visible issues."""
    findings = validation.get('findings', [])
    if validation.get('_plain_findings'):
        return iter(findings)

    def unpack(finding):
        detail = finding.get('detail') or {}
        children = detail.get('derived_findings', [])
        yield {**finding, 'detail': {k: v for k, v in detail.items() if k != 'derived_findings'} or None} if children else finding
        for child in children:
            # Only abbreviated children need the parent's context.
            context = {} if {'shift_id', 'person_id', 'rule_id'} <= child.keys() else finding
            yield from unpack({**context, **child})

    return (observation for finding in findings for observation in unpack(finding))


def materialize_finding_keys(findings, *, retained=None):
    """Findings, and the observations grouped under them, with their published `finding_key` attached."""
    from .finding_identity import public_finding_key

    def materialize(finding, parent=None):
        if parent is None and retained is not None and retained.get(id(finding)) is finding and 'finding_key' in finding:
            return finding
        detail = finding.get('detail') or {}
        if children := detail.get('derived_findings'):
            finding = {**finding, 'detail': {**detail, 'derived_findings': [materialize(c, finding) for c in children]}}
        # An abbreviated child reads its missing fields from the finding that holds it, as in `finding_observations`.
        seen = finding if parent is None or {'shift_id', 'person_id', 'rule_id'} <= finding.keys() else {**parent, **finding}
        return {**finding, 'finding_key': public_finding_key(seen)}

    return [materialize(finding) for finding in findings]


def policy_group_tiers(policies):
    """Immutable rule-line priorities shared by assignment-only validation trials."""
    tiers, source_tiers = {}, {}
    for policy in policies:
        line = policy.get('template_line') or {}
        sources = policy.get('_catalogue_sources')
        if sources is not None and id(sources) not in source_tiers:
            source_tiers[id(sources)] = {source['line']: source['tier'] for source in sources.values()}
        tier = source_tiers.get(id(sources), {}).get(line.get('line'))
        if tier is None:
            scope = policy['definition']['scope']
            tier = 3 if named_people(scope) else 1 if person_free(scope) else 2
        tiers[reported_rule_id(policy), line.get('line'), line.get('slot')] = tier
    return tiers


def grouped_rule_findings(findings, policies, *, tiers=None):
    """One visible rule/person/window issue, retaining every independently checked line."""
    from .rota_summary import issue_key

    codes = {'HANDOVER_OVERLAP', 'HANDOVER_AMBIGUOUS',
             'QUOTA_BELOW_MINIMUM', 'QUOTA_ABOVE_MAXIMUM', 'QUOTA_BELOW_TARGET', 'QUOTA_ABOVE_TARGET',
             'SCOPED_COVERAGE_GAP', 'SCOPED_PARTICIPANT_LIMIT', 'CAPACITY_OVERFLOW', 'BALANCE_GOAL', 'BALANCE_PAIR'}
    tiers = policy_group_tiers(policies) if tiers is None else tiers

    def priority(finding):
        detail = finding.get('detail') or {}
        deficit = max(detail.get('required', 0) - detail.get('available', 0),
                      detail.get('scheduled', 0) - detail.get('maximum', 0), abs(detail.get('difference', 0)))
        if finding['code'] == 'HANDOVER_OVERLAP':
            deficit = detail['minimum_minutes']
        return (finding['severity'] == 'error', deficit if finding['severity'] == 'error' else 0,
                tiers.get((finding['rule_id'], detail.get('line'), detail.get('slot')), detail.get('rule_tier', 1)),
                ('low', 'medium', 'high', 'critical').index(detail.get('rule_strength') or 'medium'), deficit)

    groups, result = {}, []
    for finding in (observation for finding in findings for observation in
                    (finding_observations({'findings': [finding]}) if finding['code'] in codes else [finding])):
        if finding['code'] not in codes or not finding.get('rule_id'):
            result.append(finding)
            continue
        if policies:
            existing_detail = finding.get('detail') or {}
            tier = tiers.get((finding['rule_id'], existing_detail.get('line'), existing_detail.get('slot')), 1)
            if existing_detail.get('rule_tier') != tier:
                detail = dict(existing_detail)
                detail['rule_tier'] = tier
                finding = {**finding, 'detail': detail}
        # Match the stored/selected issue identity; independently clipped ends remain in the observations.
        key = issue_key(finding)
        if key not in groups:
            groups[key] = []
            result.append(groups[key])
        groups[key].append(finding)
    for n, group in enumerate(result):
        if not isinstance(group, list):
            continue
        primary = max(group, key=priority)
        secondary = [finding for finding in group if finding is not primary]
        result[n] = {**primary, 'detail': {**(primary.get('detail') or {}),
            'derived_findings': [*(primary.get('detail') or {}).get('derived_findings', []), *secondary]}} if secondary else primary
    return result


def checked_findings(findings, data, *, retained=None):
    """The findings a check returns, grouped and with their published `finding_key`.

    Whole, partial and quota checks all return through here. Grouping alone also reads stored checks, which it must
    not rewrite.
    """
    return materialize_finding_keys(
        grouped_rule_findings(findings, data['policies'], tiers=data.get('_policy_group_tiers')),
        retained=retained)


def index_person_rows(data):
    """Per-person views of the dated person records, built once per immutable evaluation."""
    index = {name: defaultdict(list) for name in PERSON_ROWS}
    for name in PERSON_ROWS:
        for row in data.get(name, []):
            index[name][row["person_id"]].append(row)
    return PersonRowsIndex(index, {name: len(data.get(name, ())) for name in PERSON_ROWS})


def prepare_assignment_trials(data):
    """Request-local immutable facts for trials changing participants only; rebuild after any fact edit."""
    from .rule_lines import read_quality_for
    read_quality = read_quality_for(data)
    snapshot_type = type(data) if getattr(data, 'read_quality', None) is not None else None
    data = dict(with_series_state(data, cache=True))
    if '_overtime_originals' not in data:
        data['_overtime_originals'] = {p['id']: p for p in data['policies']}
    policies = data.get('_active_policies')
    if policies is None:
        policies = active_rules(data['policies'], context=data, read_quality=read_quality)
    prepared = {**data, 'policies': policies, '_active_policies': policies,
            '_counted_policies': data['_counted_policies'] if '_counted_policies' in data else counting_views(data, policies),
            '_policy_group_tiers': data['_policy_group_tiers'] if '_policy_group_tiers' in data else policy_group_tiers(policies),
            '_person_rows': data.get('_person_rows') or index_person_rows(data),
            **{key: data.get(key, {}) for key in (
                '_scope_interval_cache', '_line_index_cache', '_bucket_keys_cache', '_person_dates_cache', '_cover_trigger_cache',
                '_restriction_index_cache', '_workload_matches_cache',
                '_workload_normalization_cache', '_distribution_cache', '_allocation_match_cache', '_policy_applies_cache')},
            '_policy_applies_people': True}
    if '_resolver_clock_cache' in prepared:
        # Resolver trials share clocks only; each evaluation owns its membership intersections.
        prepared.pop('_scope_interval_cache', None)
    if snapshot_type is not None:
        prepared = snapshot_type(prepared)
        prepared.read_quality = read_quality
    return prepared


def person_rows(data, name, person_id):
    """One person's rows, in source order. Uses the evaluation's index when it opted in."""
    index = data.get("_person_rows")
    if index is None:
        return [r for r in data.get(name, []) if r["person_id"] == person_id]
    rows = data.get(name, ())
    source_lengths = getattr(index, 'source_lengths', None)
    if source_lengths is not None and source_lengths.get(name) != len(rows):
        # Trial callers may append a source row after taking an immutable snapshot;
        # do not let the old index hide that edit.
        return [r for r in rows if r["person_id"] == person_id]
    return index[name].get(person_id, ())


TYPE_LABEL_FIELDS = ("name", "short_code")


def display_only_change(snapshot, current, *, live_staffing=False):
    """Ignore labels, colour and, where enforced live, hard staffing values."""
    if not snapshot:
        return False
    def core(r):
        definition = {k: v for k, v in (r.get("definition") or {}).items() if k != "colour"}
        if live_staffing:
            definition["requirements"] = [(row.get("from_minute", 0), row.get("to_minute"), row["target"])
                                          for row in definition.get("requirements") or () if row.get("target") is not None]
            definition.pop("supervision", None)
        return {**{k: v for k, v in r.items() if k not in ("revision", "draft_safety", *TYPE_LABEL_FIELDS)},
                "definition": definition}
    return core(snapshot) == core(current)


_DEFAULT_PURPOSE = TypeDefinition.model_fields["purpose"].default
_DEFAULT_ALLOW_SHARED_SERVICES = TypeDefinition.model_fields["allow_shared_services"].default
_DEFAULT_MAX_DURATION_MINUTES = TypeDefinition.model_fields["maximum_duration_minutes"].default
_EVAL_CACHE_LIMIT = 65_536


_midnight = local_midnight


def valid_dates(item: dict, a: datetime, b: datetime, zone: str) -> bool:
    if 'active' in item and not item['active']:
        return False
    starts_on = item.get("starts_on")
    if starts_on and not (_midnight(starts_on, zone) <= a):
        return False
    ends_on = item.get("ends_on")
    return not ends_on or b <= _midnight(ends_on, zone)


def within_dates(item: dict, a: datetime, b: datetime, zone: str) -> bool:
    if 'active' in item and not item['active']:
        return False
    starts_on = item.get("starts_on")
    if starts_on and not (_midnight(starts_on, zone) < b):
        return False
    ends_on = item.get("ends_on")
    return not ends_on or a < _midnight(ends_on, zone)


def categories_for(data, person_id, a, b, *, for_duty=False):
    cache = bound_fact_cache(data.get('_categories_cache'), data)
    key = person_id, a, b, for_duty
    if cache is not None and key in cache:
        return cache[key]
    zone = data["organisation"]["timezone"]
    definitions_key = "_duty_categories" if for_duty and "_duty_categories" in data else "categories"
    result = {r["category_id"] for r in person_rows(data, "memberships", person_id)
              if valid_dates(r, a, b, zone) and r["category_id"] in data[definitions_key]
              and valid_dates(data[definitions_key][r["category_id"]], a, b, zone)}
    if cache is not None:
        cache[key] = result
    return result


def type_department(data, shift):
    """The duty type's department, or None when the snapshot lacks the type or a usable department.

    Callers fail closed on None; the department is never guessed from the workspace or session.
    """
    if type(data) is EvaluationSnapshot:
        tdept = data.policy_meta.get('_tdept')
        if tdept is None:
            types = data.get('types') or {}
            tdept = data.policy_meta['_tdept'] = {
                tid: (dept if isinstance(dept := typ.get('department_id'), str) and dept.strip() else None)
                for tid, typ in types.items() if typ
            }
        tid = shift.get('assignment_type_id')
        return tdept.get(tid) if tid is not None else None
    types = data.get('types')
    if not types:
        return None
    line_cache = data.get('_line_index_cache')
    if line_cache is not None:
        td_entry = line_cache.get('_tdept')
        if td_entry is not None and td_entry[0] is types and td_entry[1] == len(types):
            tid = shift.get('assignment_type_id')
            return td_entry[2].get(tid) if tid is not None else None
        tdept = {
            tid: (dept if isinstance(dept := typ.get('department_id'), str) and dept.strip() else None)
            for tid, typ in types.items() if typ
        }
        line_cache['_tdept'] = (types, len(types), tdept)
        tid = shift.get('assignment_type_id')
        return tdept.get(tid) if tid is not None else None
    tid = shift.get('assignment_type_id')
    typ = types.get(tid) if tid is not None else None
    if not typ:
        return None
    department = typ.get('department_id')
    return department if isinstance(department, str) and department.strip() else None


def capabilities_for(data, person_id, shift, a, b, *, for_scope=False):
    cache = bound_fact_cache(data.get('_capabilities_cache'), data)
    department = type_department(data, shift)
    if department is None:
        return set()
    key = person_id, department, tuple(shift['service_ids']), a, b, for_scope
    if cache is not None and key in cache:
        return cache[key]
    zone = data["organisation"]["timezone"]
    definitions_key = "_duty_capabilities" if not for_scope and "_duty_capabilities" in data else "capabilities"
    grants = [r for r in person_rows(data, "grants", person_id) if not r.get("revoked")
              and r["department_id"] == department
              and valid_dates(r, a, b, zone) and r["capability_id"] in data[definitions_key]
              and valid_dates(data[definitions_key][r["capability_id"]], a, b, zone)]
    services = shift["service_ids"] or [None]
    sets = [{r["capability_id"] for r in grants if r["service_id"] is None or r["service_id"] == service} for service in services]
    result = set.intersection(*sets) if sets else set()
    if cache is not None:
        cache[key] = result
    return result


def attached_to(data, person_id, shift, a, b):
    """The consultants this trainee is attached to for this session throughout [a, b): {consultant id: 'required' |
    'preferred'}. An attachment (stored as a mentorship) holds for its dates, its duty types and clinics (empty: all) and,
    when it names a programme, while the trainee is in it."""
    zone, found = data['organisation']['timezone'], {}
    for r in person_rows(data, 'mentorships', person_id):
        if (not valid_dates(r, a, b, zone)
                or r.get('assignment_type_ids') and shift['assignment_type_id'] not in r['assignment_type_ids']
                or r.get('service_ids') and not set(r['service_ids']) & set(shift['service_ids'])
                or r.get('programme_id') and union_hours(scope_intervals(
                    data, {'programme_id': r['programme_id']}, person_id, a, b)) < duration_hours(a, b) - 1e-9):
            continue
        if found.get(r['mentor_id']) != 'required':
            found[r['mentor_id']] = r.get('strength') or 'preferred'
    return found


@lru_cache(maxsize=16384)
def _authority_intervals(a: datetime, b: datetime, zone: str) -> tuple[tuple[datetime, datetime], ...]:
    tz = zone_info(zone)
    day = a.astimezone(tz).date() + timedelta(days=1)
    mid = local_midnight(day, zone)
    if mid >= b:
        return ((a, b),)
    bounds = [a, mid]
    day += timedelta(days=1)
    while (mid := local_midnight(day, zone)) < b:
        bounds.append(mid)
        day += timedelta(days=1)
    bounds.append(b)
    return tuple(zip(bounds, bounds[1:]))


def authority_intervals(data, a, b):
    """Local-day intervals: dated ranks and clinical authority change at local midnight."""
    a = a if type(a) is datetime and a.tzinfo is UTC else aware(a)
    b = b if type(b) is datetime and b.tzinfo is UTC else aware(b)
    return list(_authority_intervals(a, b, data['organisation']['timezone']))


# Whoever fills a place by these takes the role that rank and skill gave at that moment; nobody chose it.
DERIVED_ROLE_SOURCES = frozenset({'auto_schedule', 'swap'})


def chosen_role(participant):
    """The role a planner gave this place, or None where rank and skill decide: 'staff' means that nobody chose."""
    role = participant.get('participation') or 'staff'
    return None if role == 'staff' or participant.get('source') in DERIVED_ROLE_SOURCES else role


def said_role(participant):
    """The role as two versions of a duty compare it: 'staff' where nobody chose, so that whose name stands behind a place, or
    a rank that changed, is never told as a new role."""
    return chosen_role(participant) or 'staff'


def stored_role(participation, source, prior=None):
    """The role to write with a new `source`. One that came from rank and skill, and that nobody changed, stays unchosen:
    `prior` is the place it is taken over from."""
    derived = prior is not None and chosen_role(prior) is None and participation == prior.get('participation')
    return 'staff' if derived and source not in DERIVED_ROLE_SOURCES else participation


def role_on_duty(data, shift, participant):
    """What this person is on this duty, whoever placed them: the chosen role, or the one by rank and skill on its day."""
    return chosen_role(participant) or participation_for(
        data, participant['person_id'], shift, aware(participant['start']), aware(participant['end']))


def carried_role(data, shift, participant):
    """The role that goes along when a planner moves this person to another session of the draft: one chosen against rank
    and skill. Where it agrees with them, they decide on the new session too."""
    role = chosen_role(participant)
    return role if role and role != role_on_duty(data, shift, {**participant, 'participation': 'staff'}) else None


def is_trainee(data, supervision, participant, a, b, shift=None, *, equivalence_policy=None):
    if chosen_role(participant) == 'trainee':
        return True
    pid = participant['person_id']
    ranks = set(supervision['trainee_category_ids'])
    shift = shift or participant.get('_shift') or next(
        (row for row in data.get('shifts', ())
         if row.get('id') == participant.get('shift_id')), None)
    if shift is None:
        return bool(ranks & categories_for(data, pid, a, b) or (
            "_duty_categories" in data
            and ranks & categories_for(data, pid, a, b, for_duty=True)))
    from .role_equivalence import categories_for_requirement
    return bool(categories_for_requirement(
        data, pid, shift, ranks, a, b, equivalence_policy=equivalence_policy)
        or ("_duty_categories" in data and categories_for_requirement(
            data, pid, shift, ranks, a, b, for_duty=True,
            equivalence_policy=equivalence_policy)))


def trainee_cap(cap, trainees):
    """Trainees one qualified supervisor may take: the duty type's cap, or with no cap every trainee present."""
    return max(trainees, 1) if cap is None else cap


def required_supervisors(trainees, capacity):
    return (trainees + capacity - 1) // capacity


def _published_session(data, shift):
    workspace = data['workspace']
    return (workspace['status'] in ('published', 'superseded')
            or shift['workspace_id'] != workspace['id'])


def supervision_scope(supervision):
    """The capability and trainee ranks that define a supervision role."""
    return supervision["capability_id"], frozenset(supervision["trainee_category_ids"])


def draft_type_safety_key(shift):
    """Text, because a job stores the snapshot as JSON, whose keys are text."""
    return f'{shift["id"]} {shift["assignment_type_id"]} {shift["type_revision"]}'


def prepare_draft_type_safety(data, shifts):
    """Prepare only duties affected by catalogue safety drift, once at snapshot assembly."""
    types, zone = data["types"], data["organisation"]["timezone"]
    workspace_id = data["workspace"]["id"]
    fields = ("requirements", "supervision")
    operational = data.get("operational")
    # An amendment answers for sessions people already have: today's supervision is checked there, never set aside
    # with a request to refresh the session.
    amendment = bool(data["workspace"].get("base_publication_id"))
    prepared = {}
    for shift in shifts:
        if shift["workspace_id"] != workspace_id:
            continue
        typ = types.get(shift["assignment_type_id"])
        if typ is None:
            continue
        overlay = typ.get("draft_safety")
        if overlay is None and shift["type_revision"] == typ["revision"]:
            continue
        issued = shift["type_snapshot"]["definition"]
        current = typ["definition"]
        captured = overlay["captured"] if overlay else None
        live = overlay["live"] if overlay else current
        if not valid_dates(typ, aware(shift["start"]), aware(shift["end"]), zone):
            live = None
        sources = [source for source in (captured, live) if source is not None
                   and any(source.get(field) != issued.get(field) for field in fields)]
        if not sources:
            continue
        scopes = {supervision_scope(source["supervision"]) for source in (issued, *sources)
                  if source.get("supervision")}
        effective = current if operational else issued
        for source in ([issued] if operational else []) + sources:
            effective = effective_issued_definition(effective, source, draft=True, amended=amendment)
        if supervision := effective.get("supervision"):
            # A programme limit on trainees has no stricter half to keep in a real draft or operational snapshot.
            # Lightweight supervision comparisons leave it visible as a today's-change warning.
            if not amendment:
                supervision.pop("programme_required", None)
                if ((live or captured).get("supervision") or {}).get("programme_required"):
                    supervision["programme_required"] = True
        prepared[draft_type_safety_key(shift)] = [effective, len(scopes) > 1 and not amendment]  # a list, as it is read back
    return prepared


def _supervision_terms(supervision):
    return supervision and (supervision_scope(supervision), supervision.get("trainees_per_supervisor", 20),
                            bool(supervision.get("require_pairing")), bool(supervision.get("programme_required")))


def _todays_supervision(typ):
    return ((typ.get("draft_safety") or {}).get("live") or typ["definition"]).get("supervision")


def _supervision_scope_changed(typ, shift):
    """Whether who needs a supervisor, or by which skill, changed since the session was made."""
    overlay = typ.get("draft_safety") or {"captured": None, "live": typ["definition"]}
    return len({supervision_scope(source["supervision"]) for source in (
        shift["type_snapshot"]["definition"], overlay["captured"], overlay["live"]) if source and source.get("supervision")}) > 1


def _asks_for_less_supervision(typ, shift):
    """Whether today's supervision asks for less than the published one, and for more in no part of it."""
    issued, today = shift["type_snapshot"]["definition"].get("supervision"), _todays_supervision(typ)
    if not issued or not today:
        return bool(issued)
    (scope, cap, *asked), (scope_today, cap_today, *asked_today) = _supervision_terms(issued), _supervision_terms(today)
    return (scope == scope_today and (cap, asked) != (cap_today, asked_today)
            and (cap_today is None or cap is not None and cap_today >= cap) and all(a >= b for a, b in zip(asked, asked_today)))


def with_other_supervision_today(data, shifts):
    """The sessions that would be checked by other supervision than their duty type asks for today."""
    prepared, result = data.get("_draft_type_safety") or {}, []
    for shift in shifts:
        if draft_type_safety_key(shift) in prepared:
            typ, (definition, _) = data["types"][shift["assignment_type_id"]], prepared[draft_type_safety_key(shift)]
            if (_supervision_scope_changed(typ, shift)
                    or _supervision_terms(definition.get("supervision")) != _supervision_terms(_todays_supervision(typ))):
                result.append(shift)
    return result


def check_by_todays_supervision(data, shifts):
    """Check these sessions by the supervision their duty type asks for today, where nothing can refresh them."""
    prepared, zone, checked = dict(data["_draft_type_safety"]), data["organisation"]["timezone"], {}
    for shift in shifts:
        typ, key = data["types"][shift["assignment_type_id"]], draft_type_safety_key(shift)
        if valid_dates(typ, aware(shift["start"]), aware(shift["end"]), zone):
            today, (definition, _) = _todays_supervision(typ), prepared[key]
            prepared[key] = type(prepared[key])(({**definition, "supervision": deepcopy(today)}, False))
            checked[shift["id"]] = "TODAYS_SUPERVISION_MILDER" if _asks_for_less_supervision(typ, shift) else "TODAYS_SUPERVISION"
    data.update(_draft_type_safety=prepared, _todays_supervision=checked)


def _prepared_draft_type(data, shift):
    if prepared := data.get("_draft_type_safety"):
        return prepared.get(draft_type_safety_key(shift))


def published_supervision(issued, current):
    """What a published session is checked by: today's whole setting, so that none of its parts can be forgotten, and what
    was stricter when the rota was issued. Whoever either version wants supervised is, by today's skill."""
    caps = [cap for cap in (issued.get('trainees_per_supervisor', 20), current.get('trainees_per_supervisor', 20))
            if cap is not None]
    ranks = issued.get('trainee_category_ids') or []
    result = {**deepcopy(current),
              'trainee_category_ids': [*ranks, *(rank for rank in current.get('trainee_category_ids') or [] if rank not in ranks)],
              'trainees_per_supervisor': min(caps, default=None),
              'require_pairing': bool(issued.get('require_pairing') or current.get('require_pairing'))}
    # A programme limit on trainees chooses who is booked; it is not asked again of a rota that was issued.
    result.pop('programme_required', None)
    return {**result, **{key: issued[key] for key in ('programme_required',) if key in issued}}


def effective_issued_definition(issued, current, *, draft=False, amended=False):
    """Keep issued type fields frozen while tightening its safety requirements from today.

    `amended`: for the check of a change to a published rota. Who only reads the rota sees the skill and the trainees it was
    issued with."""
    effective = deepcopy(issued or {})
    current = current or {}
    effective['requirements'] = list(effective.get('requirements') or [])
    issued_requirements = effective['requirements']
    current_requirements = current.get('requirements') or []
    if draft:
        current_requirements = [{**row, "target": None} for row in current_requirements
                                if row.get("minimum") or row.get("maximum") is not None or row.get("capabilities")]
    used = set()
    for row in issued_requirements:
        key = requirement_key(row)
        index = next((i for i, live in enumerate(current_requirements)
                      if i not in used and requirement_key(live) == key
                      and (not draft or not row.get("distinct_capability_seats")
                           or row.get("capabilities") == live.get("capabilities"))), None)
        if index is None:
            continue
        used.add(index)
        live = current_requirements[index]
        if isinstance(live.get('minimum'), (int, float)):
            row['minimum'] = max(row.get('minimum', 0), live['minimum'])
        if live.get('maximum') is not None:
            row['maximum'] = min(row['maximum'], live['maximum']) if row.get('maximum') is not None else live['maximum']
        live_caps = {str(clause.get('capability_id')): clause.get('minimum', 0)
                     for clause in live.get('capabilities') or []}
        for clause in row.get('capabilities') or []:
            capability_id = str(clause.get('capability_id'))
            if capability_id in live_caps:
                clause['minimum'] = max(clause.get('minimum', 0), live_caps[capability_id])
    issued_requirements.extend(deepcopy(row) for i, row in enumerate(current_requirements) if i not in used)
    issued_supervision = effective.get('supervision')
    current_supervision = current.get('supervision')
    if issued_supervision is None and current_supervision is not None:
        effective['supervision'] = deepcopy(current_supervision)
    elif issued_supervision is not None and current_supervision is not None and amended:
        effective['supervision'] = published_supervision(issued_supervision, current_supervision)
    elif (issued_supervision is not None and current_supervision is not None
          and (not draft or supervision_scope(issued_supervision) == supervision_scope(current_supervision))):
        caps = [cap for cap in (issued_supervision.get('trainees_per_supervisor', 20),
                                current_supervision.get('trainees_per_supervisor', 20)) if cap is not None]
        issued_supervision['trainees_per_supervisor'] = min(caps, default=None)  # no cap only when neither has one
        issued_supervision['require_pairing'] = bool(
            issued_supervision.get('require_pairing') or current_supervision.get('require_pairing'))
    return effective


def staffing_rows(data, shift, definition):
    """The staffing rows of a duty's stored definition, as every reader must see them on its own date (`time.duty_minutes`)."""
    rows = definition.get('requirements') or ()
    if for_the_whole_duty(rows):  # most duties: neither their times nor the time zone matter
        return rows
    return duty_minutes(rows, shift['start'], shift['end'],
                        (data.get('organisation') or {}).get('timezone'), maximum_duration_minutes(definition))


def on_its_date(data, shift, definition):
    """A duty type's stored settings with their staffing rows on this duty's date. Resolved settings have them already."""
    dated = staffing_rows(data, shift, definition)
    return definition if dated is (definition.get('requirements') or ()) else {**definition, 'requirements': dated}


def _effective_type_definition_parts(data, shift):
    issued = shift['type_snapshot']['definition']
    operational = bool(data.get('operational'))
    prepared = _prepared_draft_type(data, shift)
    if prepared:
        current = prepared[0]
    else:
        current = data['types'][shift['assignment_type_id']]['definition'] if operational else None
    published = _published_session(data, shift) if operational else False
    return issued, current, operational, published, bool(prepared)


def _effective_type_definition_view(data, shift):
    """Read-only view for internal domain readers that never mutate the resolved definition."""
    return on_its_date(data, shift, _stored_type_definition_view(data, shift))


def _stored_type_definition_view(data, shift):
    """The same settings with their minutes as stored: what the contract validates. A converted row may pass the maximum."""
    issued, current, operational, published, prepared = _effective_type_definition_parts(data, shift)
    cache = data.get('_line_index_cache')
    if cache is not None:
        views = cache.setdefault('effective_type_definition_views', {})
        key = id(issued), id(current), operational, published
        entry = views.get(key)
        if entry is not None and entry[0] is issued and entry[1] is current:
            return entry[2]
    if operational and published:
        effective = effective_issued_definition(issued, current)
    else:
        definition = (current if operational or prepared else issued) or {}
        effective = dict(definition)
        effective['requirements'] = list(effective.get('requirements') or [])
    if cache is not None:
        views[key] = issued, current, effective
    return effective


def effective_type_definition(data, shift):
    """Resolve draft and operational safety while keeping each caller's definition detached."""
    issued, current, operational, published, prepared = _effective_type_definition_parts(data, shift)
    cache = data.get('_line_index_cache')
    if cache is not None:
        definitions = cache.setdefault('effective_type_definitions', {})
        key = id(issued), id(current), operational, published
        entry = definitions.get(key)
        if entry is not None and entry[0] is issued and entry[1] is current:
            return on_its_date(data, shift, pickle.loads(entry[2]))
    if operational and published:
        effective = effective_issued_definition(issued, current)
    else:
        definition = (current if operational or prepared else issued) or {}
        effective = dict(definition) if cache is not None else deepcopy(definition)
        effective['requirements'] = list(effective.get('requirements') or [])
    if cache is not None:
        # Retain the sources so their identities cannot be reused during this run.
        encoded = pickle.dumps(effective, protocol=pickle.HIGHEST_PROTOCOL)
        definitions[key] = issued, current, encoded
        return on_its_date(data, shift, pickle.loads(encoded))
    return on_its_date(data, shift, effective)


def type_may_reserve(data, shift):
    """Whether any definition `effective_type_definition` can resolve for this duty lists resources, without a copy."""
    if shift['type_snapshot']['definition'].get('resources'):
        return True
    current = data['types'].get(shift['assignment_type_id'])
    if current and (current.get('definition') or {}).get('resources'):
        return True
    prepared = _prepared_draft_type(data, shift)
    return bool(prepared and (prepared[0] or {}).get('resources'))


class EffectiveDefinitions(dict):
    """One evaluation's read-only effective definitions by duty id, each resolved on first lookup."""

    def __init__(self, data, shifts_by_id):
        super().__init__()
        self.data, self.shifts_by_id = data, shifts_by_id

    def __missing__(self, sid):
        definition = self[sid] = _effective_type_definition_view(self.data, self.shifts_by_id[sid])
        return definition


def supervision_configured(data, shift):
    """Whether this duty resolves a supervision definition: the one decision `trainee_intervals` makes first."""
    return bool(_effective_type_definition_view(data, shift).get('supervision'))


def trainee_intervals(data, shift, participant):
    supervision = _effective_type_definition_view(data, shift).get('supervision')
    if not supervision:
        return []
    return [(a, b) for start, end in presence_intervals(participant) for a, b in authority_intervals(data, start, end)
            if is_trainee(data, supervision, participant, a, b, shift)]


def supervision_commitments(data):
    """Reserved envelopes, including breaks: an independent duty still occupies the person."""
    entries = defaultdict(list)
    # Assignment-copy trials share each seat's parsed reservation times (see the presence loop in `evaluate`).
    seats = data.get('_assignment_presence_cache')
    for shift in data['shifts']:
        if not inactive(shift):
            for participant in shift['participants']:
                seat = seats.get(participant['id']) if seats is not None else None
                a, b = seat[:2] if seat is not None else (aware(participant['start']), aware(participant['end']))
                entries[participant['person_id']].append((shift['id'], a, b))
    return entries


def qualified_supervisor(data, shift, participant, a, b, *, definition=None,
                         equivalence_policy=None):
    """Clinical pairing needs grants and freedom from independent commitments."""
    commitments = data.get('_supervision_commitments')
    if commitments is None:
        commitments = supervision_commitments(data)
    if any(sid != shift['id'] and overlaps(a, b, lo, hi)
           for sid, lo, hi in commitments.get(participant['person_id'], ())):
        return False
    definition = _effective_type_definition_view(data, shift) if definition is None else definition
    rule = definition.get('supervision')
    if not rule:
        return chosen_role(participant) == 'supervisor'
    if is_trainee(data, rule, participant, a, b, shift,
                  equivalence_policy=equivalence_policy):
        return False
    return all(rule['capability_id'] in capabilities_for(data, participant['person_id'], shift, lo, hi)
               for lo, hi in authority_intervals(data, a, b))



def supervision_limit_policies(data, shift, person_id, a, b, *, policies=None):
    """The counted supervisor-specific limits applicable to this participation interval."""
    if policies is None:
        policies = data.get('_counted_policies')
        if policies is None:
            policies = counting_views(data, data['policies'])
    return [policy for policy in policies if policy['definition']['rule']['kind'] == 'supervision_limit'
            and policy_applies(data, policy, person_id, shift, a, b)]


def supervision_opportunity(data, limits, trainee_id, a, b):
    """Capacity profile for this rank, or None if no place can be offered.

    An attachment constrains the assignment, not the supervisor's ability to take
    this rank. It must never silently exempt a peer from an absolute spread limit.
    """
    capacity = set()
    for policy in limits:
        rule = policy['definition']['rule']
        ranks = categories_for(safety_scope_inputs(data, rule), trainee_id, a, b)
        selected = set(rule['trainee_category_ids'])
        if rule['mode'] == 'allowed_ranks':
            if not ranks.intersection(selected):
                return None
        elif not selected or ranks.intersection(selected):
            overflow = rule.get('overflow_maximum', 0)
            extra = set(rule.get('overflow_category_ids', ()))
            if not rule['maximum'] and not (overflow and ranks.intersection(extra)):
                return None
            capacity.add((tuple(sorted(selected)), rule['maximum'], overflow, tuple(sorted(extra))))
    return tuple(sorted(capacity))


def can_supervise_rank(data, shift, supervisor_id, trainee_id, a, b):
    limits = supervision_limit_policies(data, shift, supervisor_id, a, b)
    return supervision_opportunity(data, limits, trainee_id, a, b) is not None


def pairing_obligations(data, shift, trainee, supervisor_ids, a, b, counted_policies):
    """Named-pair and supervisor-specific attribution errors for one present trainee."""
    pair = trainee.get('supervisor_person_id')
    supervision = _effective_type_definition_view(data, shift).get('supervision') or {}
    if (pair and pair not in supervisor_ids) or (supervision.get('require_pairing') and not pair):
        yield 'The trainee needs a named, qualified supervisor present throughout this interval', None
    if not pair:
        for supervisor_id in supervisor_ids:
            for policy in supervision_limit_policies(data, shift, supervisor_id, a, b, policies=counted_policies):
                yield 'Name a supervisor to verify supervisor-specific limits', policy


def capabilities_during(data, person_id, shift, a, b):
    """Capabilities held during any part of a duty; interval checks remain required."""
    return set().union(*(capabilities_for(data, person_id, shift, lo, hi)
                         for lo, hi in authority_intervals(data, a, b)))


def shared_participation(data, shift):
    """The part everybody has in a duty without supervision; None when it depends on the person."""
    return None if _effective_type_definition_view(data, shift).get('supervision') else 'staff'


def participation_for(data, person_id, shift, a, b):
    cache = data.get('_participation_cache')
    key = (person_id, shift['id'], shift.get('assignment_type_id'), shift.get('location_id'),
           tuple(shift.get('service_ids') or ()), shift.get('start'), shift.get('end'), a, b)
    # Keep the expanded key as the canonical cache identity. Older request-local
    # callers used the compact key, so read and populate that alias as a
    # compatibility bridge without changing the collision-safe lookup above.
    legacy_key = (person_id, shift['id'], a, b)
    if cache is not None:
        if key in cache:
            return cache[key]
        if legacy_key in cache:
            return cache[legacy_key]
    supervision = _effective_type_definition_view(data, shift).get('supervision')
    if supervision:
        person = {'person_id': person_id, 'participation': 'staff'}
        # An explicit trainee role applies for the whole duty, including non-trainee rank intervals.
        if all(is_trainee(data, supervision, person, lo, hi, shift)
               for lo, hi in authority_intervals(data, a, b)):
            result = 'trainee'
        elif supervision['capability_id'] in capabilities_during(data, person_id, shift, a, b):
            result = 'supervisor'
        else:
            result = 'staff'
    else:
        result = 'staff'
    if cache is not None:
        cache[key] = result
        cache.setdefault(legacy_key, result)
    return result


def joining_overtime(shift, replaced=None):
    """Whether somebody who comes to a published duty works overtime there: only on extra cover, by the duty as it was
    issued, where it stays with the place, so that the limits on overtime count them. On any other duty they start without
    it, whoever they replace: the limits that leave out overtime then count their hours."""
    extra = ((shift.get('type_snapshot') or {}).get('definition') or {}).get('extra_cover', False)
    place = replaced or next(iter(shift['participants']), {})
    return bool(extra and place.get('overtime'))


def joining_fields(data, shift, person_id, replaced=None):
    """What somebody is on a published duty they come to, for the list of people and for the change itself: their own role
    there, never that of the person who leaves, and overtime by `joining_overtime`."""
    return {'participation': participation_for(data, person_id, shift, aware(shift['start']), aware(shift['end'])),
            'overtime': joining_overtime(shift, replaced)}


def joined_participants(data, shift, replacements, roles=None):
    """Who is on this duty after `replacements` ({assignment id: person id}), by a swap in a draft, in the changes to a
    published rota or between two colleagues.

    Whoever comes has the role and overtime of `joining_fields` and no supervisor yet; the times and the team lead stay
    with the place, and the lead is checked for them. A trainee who stays goes with their supervisor's place if the person
    who comes to it may supervise them, else they are left without one, for the check to say. Changes nothing given.
    `roles`: {person id: role} by `carried_role`."""
    from .participation import replaced_participants
    there = {p['id']: p for p in shift['participants']}
    comes = {ident for ident, person in replacements.items() if ident in there and there[ident]['person_id'] != person}
    # The place says who chose the role of whoever was there; whoever comes brings their own.
    roles = {key: {'participation': role, 'source': 'manual'} for key, role in (roles or {}).items() if role}
    rows = [{**p, **joining_fields(data, shift, p['person_id'], there[p['id']]), 'source': 'swap',
             **roles.get(p['person_id'], {}), 'supervisor_person_id': None} if p['id'] in comes else p
            for p in replaced_participants(shift['participants'], replacements, redirect_supervision=False)]
    taken_over = {there[p['id']]['person_id']: p for p in rows if p['id'] in comes}
    trial = {**shift, 'participants': rows}
    # A duty at the same time is the overlap check's to refuse, and the one they give away here does not count.
    free = {**data, '_supervision_commitments': {}}

    def supervised(p):
        incoming = taken_over.get(p.get('supervisor_person_id'))
        if incoming is None or p['id'] in comes:
            return p
        able = not _effective_type_definition_view(data, trial).get('supervision') or all(
            qualified_supervisor(free, trial, incoming, a, b)
            for start, end in presence_intervals(p) for a, b in authority_intervals(data, start, end))
        return {**p, 'supervisor_person_id': incoming['person_id'] if able else None}
    return [supervised(p) for p in rows]


def lead_qualified(data, person_id, shift, lead, a, b):
    """Who may lead: any one listed skill and any one listed rank (an empty list allows anyone), and the conditions."""
    if '_requirements' in lead:
        return leadership.qualified(data, person_id, shift, a, b)
    from .role_equivalence import categories_for_requirement
    return ((not lead['capability_ids'] or bool(set(lead['capability_ids']) & capabilities_for(data, person_id, shift, a, b)))
            and (not lead['category_ids'] or bool(set(lead['category_ids']) &
                                                   categories_for(data, person_id, a, b, for_duty=True)))
            # A duty type's own requirement: its conditions name today's lists in an open draft, like its ranks and skills.
            and conditions_match(safety_scope_inputs(data, {'_current_safety_scope': True}), lead.get('conditions'), person_id, shift, a, b))


def department_memberships(data, person_id, department_id, a, b):
    """Department membership with valid dated rank authority throughout this interval."""
    zone = data["organisation"]["timezone"]
    defs = data["_duty_categories"] if "_duty_categories" in data else data["categories"]
    return [m for m in person_rows(data, "memberships", person_id)
            if m["department_id"] == department_id
            and valid_dates(m, a, b, zone)
            and (cat := defs.get(m["category_id"])) is not None
            and valid_dates(cat, a, b, zone)]


def person_active_on(active, inactive_from, day):
    """The same exclusive cutover for date values and database date expressions."""
    return active if inactive_from is None else active | (inactive_from > day)


def person_active_end(person, end, zone):
    """Clip a window's exclusive end to the person's local cutover, or return None if never active."""
    if not person:
        return None
    end = aware(end)
    active = person.get('active', True)
    inactive_from = None if active else person.get('inactive_from')
    if isinstance(inactive_from, datetime):
        inactive_from = inactive_from.date()
    elif isinstance(inactive_from, str):
        inactive_from = date.fromisoformat(inactive_from)
    cutoff = local_midnight(inactive_from, zone) if inactive_from is not None else None
    return end if person_active_on(active, cutoff, end) else cutoff


def person_active_for_interval(data, person_id, a, b):
    """Admit duties ending before the person's local inactive date begins."""
    person = data.get('people', {}).get(person_id)
    if not person or person.get('active', True):
        return bool(person)
    return person_active_end(person, b, data['organisation']['timezone']) == aware(b)


EFFECTIVE_RECORD_STATES = frozenset({
    'current', 'future', 'historical', 'inactive', 'missing',
})


def effective_record_state(records, window_start, window_end, *, zone, inactive=False):
    """Classify effective records against one planning window without mutation.

    A row must cover the complete half-open planning window to be ``current``.
    Rows that start inside it are ``future``. Rows that end before or during it
    are ``historical``. Explicitly disabled rows are ``inactive``. The helper
    accepts memberships, credentials, programmes, and person status through one rule.
    """
    rows = [row for row in (records or ()) if isinstance(row, dict)]
    start = aware(window_start)
    end = aware(window_end)
    if inactive and not rows:
        return {'state': 'inactive', 'reason': 'person_inactive', 'interval': None,
                'record_ids': []}
    if not rows:
        return {'state': 'missing', 'reason': 'no_effective_record', 'interval': None,
                'record_ids': []}

    def interval(row):
        starts = row.get('starts_on')
        ends = row.get('ends_on')
        from_dt = _midnight(str(starts), zone) if starts else None
        to_dt = _midnight(str(ends), zone) if ends else None
        return from_dt, to_dt

    usable = []
    disabled = []
    for row in rows:
        from_dt, to_dt = interval(row)
        if row.get('active') is False or row.get('revoked') or row.get('withdrawn'):
            disabled.append((row, from_dt, to_dt))
            continue
        usable.append((row, from_dt, to_dt))
    if not usable:
        row, from_dt, to_dt = disabled[0]
        return {'state': 'inactive', 'reason': 'record_inactive',
                'interval': _effective_interval_payload(from_dt, to_dt),
                'record_ids': [r.get('id') for r, _, _ in disabled if r.get('id')]}

    current = [(row, from_dt, to_dt) for row, from_dt, to_dt in usable
               if (from_dt is None or from_dt <= start)
               and (to_dt is None or end <= to_dt)]
    if current:
        row, from_dt, to_dt = current[0]
        return {'state': 'current', 'reason': 'covers_planning_window',
                'interval': _effective_interval_payload(from_dt, to_dt),
                'record_ids': [r.get('id') for r, _, _ in current if r.get('id')]}

    future = [(row, from_dt, to_dt) for row, from_dt, to_dt in usable
              if from_dt is not None and from_dt > start]
    if future:
        row, from_dt, to_dt = future[0]
        reason = ('starts_during_planning_window' if from_dt < end
                  else 'starts_after_planning_window')
        return {'state': 'future', 'reason': reason,
                'interval': _effective_interval_payload(from_dt, to_dt),
                'record_ids': [r.get('id') for r, _, _ in future if r.get('id')]}

    historical = [(row, from_dt, to_dt) for row, from_dt, to_dt in usable
                  if to_dt is not None and to_dt <= start]
    if historical:
        row, from_dt, to_dt = historical[0]
        return {'state': 'historical', 'reason': 'ended_before_planning_window',
                'interval': _effective_interval_payload(from_dt, to_dt),
                'record_ids': [r.get('id') for r, _, _ in historical if r.get('id')]}

    # A partial record is useful evidence, but auto-schedule cannot use it.
    # Preserve the reason and interval rather than reporting a current missing gap.
    row, from_dt, to_dt = usable[0]
    reason = 'partial_planning_window'
    if to_dt is not None and to_dt <= end:
        reason = 'ends_during_planning_window'
    elif from_dt is not None and from_dt > start:
        reason = 'starts_after_planning_window_start'
    return {'state': 'historical', 'reason': reason,
            'interval': _effective_interval_payload(from_dt, to_dt),
            'record_ids': [r.get('id') for r, _, _ in usable if r.get('id')]}


def _effective_interval_payload(start, end):
    return {'starts_at': start.isoformat() if start else None,
            'ends_at': end.isoformat() if end else None}


def qualification_record_state(data, person_id, shift, failure):
    """Return effective-state metadata for one qualification failure."""
    workspace = data.get('workspace') or {}
    zone = data['organisation']['timezone']
    a, b = aware(shift['start']), aware(shift['end'])
    if workspace.get('starts_on') and workspace.get('ends_on'):
        window_start = local_midnight(str(workspace['starts_on']), zone)
        window_end = local_midnight(str(workspace['ends_on']), zone)
    else:
        window_start, window_end = a, b
    code = failure.get('code')
    if code == 'PERSON_INACTIVE':
        person = (data.get('people') or {}).get(person_id)
        if person:
            inactive_from = person.get('inactive_from')
            end_day = (inactive_from.date().isoformat() if isinstance(inactive_from, datetime)
                       else str(inactive_from)[:10] if inactive_from else person.get('ends_on'))
            person_row = {**person, 'ends_on': end_day} if end_day != person.get('ends_on') else person
            rows_in = [person_row]
        else:
            rows_in = []
        return effective_record_state(rows_in, window_start, window_end, zone=zone,
                                      inactive=bool(person and person.get('active') is False))
    collection = {
        'MEMBERSHIP_MISSING': 'memberships', 'RANK_NOT_ALLOWED': 'memberships',
        'ELIGIBILITY_MISSING': 'eligibilities', 'ELIGIBILITY_ENDED': 'eligibilities',
        'PROGRAMME_MISSING': 'programme_memberships',
        'CAPABILITY_NOT_GRANTED': 'grants',
    }.get(code)
    if not collection:
        return None
    rows = list(person_rows(data, collection, person_id))
    if code.startswith('ELIGIBILITY') and failure.get('service_id') is not None:
        rows = [row for row in rows if row.get('service_id') == failure['service_id']]
    if code == 'PROGRAMME_MISSING' and failure.get('programme_ids'):
        rows = [row for row in rows
                if row.get('programme_id') in failure['programme_ids']]
    if code == 'PROGRAMME_MISSING':
        dept = failure.get('department_id') or type_department(data, shift)
        rows = [row for row in rows if row.get('department_id') in (None, dept)]
    if code in {'MEMBERSHIP_MISSING', 'RANK_NOT_ALLOWED'}:
        dept = failure.get('department_id') or type_department(data, shift)
        rows = [row for row in rows if row.get('department_id') == dept]
    if code == 'CAPABILITY_NOT_GRANTED':
        dept = failure.get('department_id') or type_department(data, shift)
        service_ids = ([failure['service_id']] if failure.get('service_id') is not None
                       else shift.get('service_ids', []))
        rows = [row for row in rows
                if row.get('capability_id') == failure.get('capability_id')
                and row.get('department_id') == dept
                and (row.get('service_id') is None or row.get('service_id') in service_ids)]
    return effective_record_state(rows, window_start, window_end, zone=zone)


_CODE_FAILURE_CODES = frozenset({
    'MODEL_INVALID', 'TRANSLATION_ERROR', 'DIAGNOSTIC_MODEL_ERROR',
    'SOLVER_INCONSISTENCY', 'INTERNAL_ERROR', 'model_invalid', 'translation_error',
})
_DATA_FAILURE_CODES = frozenset({
    'PERSON_INACTIVE', 'MEMBERSHIP_MISSING', 'RANK_NOT_ALLOWED',
    'ELIGIBILITY_MISSING', 'ELIGIBILITY_ENDED', 'PROGRAMME_MISSING',
    'CAPABILITY_NOT_GRANTED', 'NOT_ELIGIBLE', 'UNAVAILABLE', 'EXTERNAL_ROTATION',
    'PARTICIPATION_INVALID', 'QUOTA_PRESENCE_INVALID', 'QUOTA_CONTEXT_MISSING',
    'EXTERNAL_LOCATION_UNKNOWN',
})
_DATA_REMEDIATION_CODES = frozenset({
    'PERSON_INACTIVE', 'MEMBERSHIP_MISSING', 'RANK_NOT_ALLOWED',
    'ELIGIBILITY_MISSING', 'ELIGIBILITY_ENDED', 'PROGRAMME_MISSING',
    'CAPABILITY_NOT_GRANTED', 'NOT_ELIGIBLE', 'PARTICIPATION_INVALID',
    'QUOTA_PRESENCE_INVALID', 'QUOTA_CONTEXT_MISSING', 'EXTERNAL_LOCATION_UNKNOWN',
})
_OVERRIDE_REMEDIATION_CODES = frozenset({
    'UNAVAILABLE', 'EXTERNAL_ROTATION', 'RULE_EXCEPTION',
    'ROTATION_LEAVE_NEEDS_APPROVAL', 'ROTATION_LEAVE_NOT_ALLOWED',
})
_CONFIGURATION_REMEDIATION_CODES = frozenset({
    'TYPE_INACTIVE', 'TYPE_VERSION_CHANGED', 'TODAYS_SUPERVISION', 'TODAYS_SUPERVISION_MILDER', 'SERVICE_INACTIVE', 'SERVICE_REQUIRED',
    'LOCATION_INACTIVE', 'LOCATION_TYPE_INACTIVE', 'LOCATION_TYPE', 'LOCATION_CLOSED',
    'CALENDAR_CLOSED', 'CALENDAR_UNKNOWN', 'CALENDAR_TIME_UNRESOLVED',
    'SUPERVISION_UNCONFIGURED', 'SHARED_DUTY_UNAPPROVED', 'DURATION_LIMIT',
    'REQUIREMENT_OUTSIDE_SHIFT', 'RESOURCE_INTERVAL_OUTSIDE_SHIFT',
    'RESOURCE_INACTIVE', 'RESOURCE_UNKNOWN', 'RESOURCE_LOCATION',
    'CATALOGUE_VALIDITY_CHANGED', 'PLACE_CAPACITY_INCREASED', 'LEAD_COUNT_CONFLICT', 'HANDOVER_AMBIGUOUS',
    'QUOTA_STRUCTURAL_SHORTFALL', 'QUOTA_PRORATION_UNRESOLVED', 'QUOTA_SCOPE_LIMIT',
    'QUOTA_TIME_AMBIGUOUS', 'TARGET_OVERRIDE_STALE', 'CONFLICTING_REQUIREMENTS',
    'SCORE_PRECISION_UNSUPPORTED', 'UNSUPPORTED_RULE', 'RECURRING_SESSIONS_ENDED',
    'PERSON_MINIMUM_SHORTFALL', 'SUPERVISED_MINIMUM_SHORTFALL', 'MINIMUM_ABOVE_MAXIMUM',
})
_SCHEDULE_ONLY_CODES = frozenset({
    'COVERAGE_GAP', 'COVERAGE_TARGET', 'OPEN_EXTRA_COVER', 'SCOPED_COVERAGE_GAP',
    'CAPABILITY_GAP', 'DISTINCT_PERSON_GAP', 'SUPERVISION_GAP', 'SUPERVISION_PAIRING',
    'SUPERVISION_LEVEL', 'SUPERVISOR_CAPACITY', 'SUPERVISOR_SCOPED_CAPACITY',
    'SUPERVISOR_REQUIRED', 'ATTACHMENT_PAIRING', 'LEAD_GAP', 'LEAD_NOT_QUALIFIED',
    'LEAD_TURNS_PREFERENCE', 'BALANCE_GOAL', 'BALANCE_PAIR',
})


def failure_class_for(code: str | None) -> str:
    """Classify a preflight/readiness/solver failure as 'data', 'configuration', or 'code'."""
    if code in _CODE_FAILURE_CODES:
        return 'code'
    if code in _DATA_FAILURE_CODES:
        return 'data'
    return 'configuration'


def remediation_type_for(code: str | None, *, policy: dict | None = None, detail: dict | None = None,
                         cause: dict | None = None) -> str:
    """Deterministically classify how a finding is remediated."""
    if code in _CODE_FAILURE_CODES:
        return 'code'
    if code in _DATA_REMEDIATION_CODES:
        return 'data'
    if code in _OVERRIDE_REMEDIATION_CODES:
        return 'override'
    if code in _CONFIGURATION_REMEDIATION_CODES:
        return 'configuration'
    if isinstance(detail, dict):
        if code in ZERO_LIMIT_FINDING_CODES:
            limit = detail.get('amount') if code == 'QUOTA_ABOVE_MAXIMUM' else detail.get('maximum')
            if limit is not None and limit == 0:
                return 'override'
    if policy is not None and code not in _SCHEDULE_ONLY_CODES:
        definition = policy.get('definition') or {}
        from packages.contracts.schemas import safety_rule
        if definition.get('exception_allowed') and not safety_rule(definition):
            return 'override'
    return 'schedule'


def _required_programme_spec(data, definition, shift, memberships):
    """Determine whether programme membership is required for this person on this duty.

    Returns (required: bool, allowed_programme_ids: tuple[str, ...]).
    Departments and duties without programme requirements return (False, ()).
    """
    required_ids = list(definition.get('required_programme_ids') or ())
    if shift.get('required_programme_ids'):
        required_ids.extend(shift['required_programme_ids'])
    if required_ids:
        return True, tuple(dict.fromkeys(required_ids))
    if definition.get('programme_required') or shift.get('programme_required'):
        return True, ()
    supervision = definition.get('supervision') or {}
    if supervision.get('programme_required'):
        trainee_cats = set(supervision.get('trainee_category_ids') or ())
        if any(m['category_id'] in trainee_cats for m in memberships):
            return True, ()
    department = data.get('department') or {}
    line_cache = data.get('_line_index_cache')
    dept_req_cats = None
    if line_cache is not None:
        dkey = ('dept_prog_req_cats', id(department))
        cached = line_cache.get(dkey)
        if cached is not None and cached[0] is department:
            dept_req_cats = cached[1]
    if dept_req_cats is None:
        dept_req_cats = (frozenset(department.get('programme_required_category_ids') or ())
                         | frozenset((department.get('generation_defaults') or {}).get('programme_required_category_ids') or ())
                         | frozenset((department.get('display_settings') or {}).get('programme_required_category_ids') or ()))
        if line_cache is not None:
            line_cache[dkey] = (department, dept_req_cats)
    categories = data.get('categories') or {}
    for membership in memberships:
        cid = membership['category_id']
        if cid in dept_req_cats or (categories.get(cid) or {}).get('programme_required'):
            return True, ()
    return False, ()


def active_programme_memberships(data, person_id, dept, a, b, *, allowed_programme_ids=()):
    """Return active programme_memberships rows covering [a, b) in department `dept`."""
    zone = data["organisation"]["timezone"]
    # Whether a programme runs is asked of today's list, as for a duty's ranks and skills.
    programmes = data["_duty_programmes"] if "_duty_programmes" in data else data.get("programmes") or {}
    allowed = set(allowed_programme_ids)
    matched = []
    for row in person_rows(data, "programme_memberships", person_id):
        if row.get("withdrawn"):
            continue
        if row.get("department_id") not in (None, dept):
            continue
        pid = row.get("programme_id")
        if allowed and pid not in allowed:
            continue
        if programmes:
            prog = programmes.get(pid)
            if not prog or not valid_dates(prog, a, b, zone):
                continue
        if valid_dates(row, a, b, zone):
            matched.append(row)
    return matched


def eligibility_mode(shift, definition=None):
    """Return the authorization mode for one duty using the canonical duty shape."""
    return 'overtime' if shift.get('overtime') or (definition or {}).get('extra_cover') else 'regular'


def active_eligibilities_for_shift(data, person_id, shift, definition, a, b):
    zone = data["organisation"]["timezone"]
    mode = eligibility_mode(shift, definition)
    services = tuple(dict.fromkeys(shift.get('service_ids') or ()))
    wanted = frozenset(services)
    rows = [row for row in person_rows(data, 'eligibilities', person_id)
            if valid_dates(row, a, b, zone)
            and (row.get('duty_mode', 'any') in {'any', mode})]
    composite = [row for row in rows if len(wanted) > 1
                 and frozenset(row.get('scope_service_ids') or ()) == wanted]
    legacy = {row['service_id']: row for row in rows if not row.get('scope_service_ids')}
    return rows, composite, legacy


def active_rotation_service_grants(data, person_id, shift, a, b, definition=None):
    """Resolve additive rotation grants for one immutable snapshot interval."""
    raw_grants = data.get('rotation_type_service_grants')
    if not raw_grants:
        return False, frozenset()
    dept = type_department(data, shift)
    configured = [row for row in raw_grants if row.get('department_id') in (None, dept)]
    if not configured:
        return False, frozenset()
    zone = data['organisation']['timezone']
    mode = eligibility_mode(shift, definition)
    duty_type_id = shift.get('assignment_type_id')
    configured_types = {row.get('rotation_type_id') for row in configured}
    configured_programmes = {row.get('programme_id') for row in configured if row.get('programme_id')}
    has_unscoped = any(not row.get('programme_id') for row in configured)
    memberships = [row for row in person_rows(data, 'programme_memberships', person_id)
                   if valid_dates(row, a, b, zone)
                   and (has_unscoped or row.get('programme_id') in configured_programmes)]
    rotations = [row for row in person_rows(data, 'rotations', person_id)
                 if row.get('department_available', True)
                 and row.get('rotation_type_id') in configured_types
                 and valid_dates(row, a, a + timedelta(microseconds=1), zone)]
    managed = bool(memberships or rotations)
    if not managed:
        return False, frozenset()
    programme_ids = {row.get('programme_id') for row in memberships}
    allowed = set()
    rotation_types = {row.get('rotation_type_id') for row in rotations}
    for grant in configured:
        if grant.get('rotation_type_id') not in rotation_types:
            continue
        if grant.get('programme_id') and grant.get('programme_id') not in programme_ids:
            continue
        if grant.get('duty_type_ids') and duty_type_id not in set(grant['duty_type_ids']):
            continue
        if grant.get('duty_mode', 'any') not in {'any', mode}:
            continue
        if grant.get('service_id'):
            allowed.add(grant['service_id'])
    return True, frozenset(allowed)


def has_eligibility_for_shift(data, person_id, shift, definition, a, b):
    """Canonical fail-closed eligibility predicate shared by validation and solver helpers."""
    services = tuple(dict.fromkeys(shift.get('service_ids') or ()))
    rows, composite, legacy = active_eligibilities_for_shift(data, person_id, shift, definition, a, b)
    _, rotation_services = active_rotation_service_grants(data, person_id, shift, a, b, definition)
    return bool(not services or composite or all(service_id in set(legacy) | set(rotation_services) for service_id in services))


def qualification_failures(data, person_id, shift, definition, a, b):
    """Canonical eligibility decisions, with references suitable for explanations.

    These are eligibility findings only, not a claim about availability or rest.
    No private person or absence fields are included.
    """
    if not person_active_for_interval(data, person_id, a, b):
        return [{"code": "PERSON_INACTIVE", "person_id": person_id}]
    dept = type_department(data, shift)
    if dept is None:
        # A reduced/stale snapshot (no type, or a type without a usable department) cannot
        # prove qualification. Keep the candidate out of the eligible set instead of
        # guessing a department or turning the missing lookup into a 500.
        return [{"code": "ELIGIBILITY_MISSING", "person_id": person_id,
                 "service_id": None, "existing_record_ids": []}]
    memberships = department_memberships(data, person_id, dept, a, b)
    findings = []
    if not memberships:
        findings.append({"code": "MEMBERSHIP_MISSING", "person_id": person_id,
                         "department_id": dept})
    allowed = definition.get("allowed_category_ids", [])
    if allowed and not any(m["category_id"] in allowed for m in memberships):
        findings.append({"code": "RANK_NOT_ALLOWED", "person_id": person_id,
                         "allowed_category_ids": list(allowed)})
    # Evaluate rotation service scope at the duty's start (matching conditions.py
    # `rotation_at`), so an overnight handover crossing a rotation boundary is
    # governed by the rotation in effect when the duty starts instead of locking
    # out both rotations. Legacy single-service rotations (service_id set with at
    # most one included service) keep existing clinic-eligibility and keep_off
    # semantics: only explicit exclusions (exclude_service_ids) and multi-service
    # include allowlists (2+ included services) restrict service qualification.
    zone = data["organisation"]["timezone"]
    rot_rows = person_rows(data, "rotations", person_id)
    if rot_rows:
        scope_end = a + timedelta(microseconds=1)
        included_scopes, excluded_scope, excluded_rotations, included_rotations = [], set(), {}, []
        for row in rot_rows:
            if not (row.get("department_available", True) and valid_dates(row, a, scope_end, zone)):
                continue
            included = set(rotation_service_ids(row))
            excluded = rotation_excluded_service_ids(row)
            if len(included) > 1:
                included_scopes.append(included)
                if row.get("id"):
                    included_rotations.append(row["id"])
            for excluded_id in excluded:
                excluded_scope.add(excluded_id)
                if row.get("id"):
                    excluded_rotations.setdefault(excluded_id, []).append(row["id"])
        included_union = set().union(*included_scopes) if included_scopes else None
    else:
        excluded_scope, excluded_rotations, included_rotations, included_union = (), {}, (), None
    _, active_composites, active_legacy = active_eligibilities_for_shift(
        data, person_id, shift, definition, a, b)
    _, rotation_services = active_rotation_service_grants(data, person_id, shift, a, b, definition)
    # Keep references to recorded grants even when their dates or duty mode do not
    # cover this duty.  The active lists above decide eligibility, while these IDs
    # explain which existing record needs correction or extension.
    recorded_eligibilities = person_rows(data, "eligibilities", person_id)
    service_ids = tuple(dict.fromkeys(shift["service_ids"]))
    composite_grant = bool(active_composites)
    for service_id in service_ids:
        scope_reason = "excluded" if service_id in excluded_scope else None
        scope_records = excluded_rotations.get(service_id, [])
        if scope_reason is None and included_union is not None and service_id not in included_union:
            scope_reason = "not_included"
            scope_records = included_rotations
        if scope_reason is not None:
            findings.append({"code": "ELIGIBILITY_MISSING", "person_id": person_id,
                             "service_id": service_id, "existing_record_ids": list(scope_records),
                             "rotation_scope": scope_reason})
            continue
        if not composite_grant and service_id not in active_legacy and service_id not in rotation_services:
            findings.append({"code": "ELIGIBILITY_MISSING", "person_id": person_id,
                             "service_id": service_id,
                             "existing_record_ids": [e["id"] for e in recorded_eligibilities
                                 if e["service_id"] == service_id]})
    programme_required, required_programmes = _required_programme_spec(data, definition, shift, memberships)
    if programme_required and not active_programme_memberships(
            data, person_id, dept, a, b, allowed_programme_ids=required_programmes):
        findings.append({"code": "PROGRAMME_MISSING", "person_id": person_id,
                         "department_id": dept,
                         "programme_ids": list(required_programmes),
                         "existing_record_ids": [pm["id"] for pm in person_rows(data, "programme_memberships", person_id)
                             if not pm.get("withdrawn")
                             and (not required_programmes or pm.get("programme_id") in required_programmes)]})
    return findings


def required_programme_names(data, programme_ids, *, department_id=None):
    """Resolve department-visible catalogue names for required programme IDs in stable order."""
    if not programme_ids:
        return []
    primary = data.get('_duty_programmes') or {}
    fallback = data.get('programmes') or {}
    names = []
    for pid in dict.fromkeys(programme_ids):
        row = primary.get(pid)
        fb = fallback.get(pid)
        owner = row if isinstance(row, dict) and 'department_id' in row else fb
        if department_id is not None and isinstance(owner, dict):
            row_dept = owner.get('department_id')
            if row_dept is not None and row_dept != department_id:
                continue
        name = ((row.get('name') if isinstance(row, dict) else None)
                or (fb.get('name') if isinstance(fb, dict) else None))
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    return list(dict.fromkeys(names))


def programme_missing_message(programme_names=()):
    """Canonical wording for PROGRAMME_MISSING, naming required programmes when the limit names them."""
    from packages.contracts.schemas import FINDING_MESSAGES
    base = FINDING_MESSAGES['PROGRAMME_MISSING']
    names = list(dict.fromkeys(n.strip() for n in (programme_names or ()) if isinstance(n, str) and n.strip()))
    if not names:
        return base
    if len(names) == 1:
        listed = names[0]
    elif len(names) == 2:
        listed = f'{names[0]} or {names[1]}'
    elif len(names) <= 4:
        listed = f"{', '.join(names[:-1])} or {names[-1]}"
    else:
        listed = f"{', '.join(names[:3])}, or {len(names) - 3} more"
    return f'{base}: {listed}'


def not_eligible_message(detail):
    """Canonical wording when NOT_ELIGIBLE involves PROGRAMME_MISSING; None otherwise so other reasons keep their text."""
    if not isinstance(detail, dict):
        return None
    codes = list(dict.fromkeys(detail.get('qualification_failures') or ()))
    if 'PROGRAMME_MISSING' not in codes:
        return None
    prog_msg = programme_missing_message(detail.get('required_programme_names'))
    if codes == ['PROGRAMME_MISSING']:
        return prog_msg
    from packages.contracts.schemas import FINDING_MESSAGES
    parts = [prog_msg if c == 'PROGRAMME_MISSING' else FINDING_MESSAGES.get(c, '') for c in codes]
    return ' · '.join(p for p in parts if p) or prog_msg


def qualification_evidence_state(data, person_id, shift, failure):
    """Whether records prove a qualification failure or are simply not there; None for any other reason.

    A record that exists but does not cover the duty confirms the person is ineligible for it. No record at all
    leaves the answer unknown, so a missing department membership never reads as a confirmed rank refusal.
    """
    code = failure['code']
    if code in {'PERSON_INACTIVE', 'ELIGIBILITY_ENDED'}:
        return 'confirmed_ineligible'
    if code == 'ELIGIBILITY_MISSING' and failure.get('rotation_scope'):
        return 'confirmed_ineligible'
    if code in {'ELIGIBILITY_MISSING', 'PROGRAMME_MISSING'}:
        state = qualification_record_state(data, person_id, shift, failure)
        recorded = state is not None and state['state'] != 'missing'
    elif code in {'MEMBERSHIP_MISSING', 'RANK_NOT_ALLOWED'}:
        state = qualification_record_state(data, person_id, shift, failure)
        recorded = state is not None and state['state'] != 'missing'
    else:
        return None
    return 'confirmed_ineligible' if recorded else 'unknown'


def _programme_key(definition, shift):
    """Every duty input `_required_programme_spec` reads, for the keys of remembered qualification answers."""
    supervision = definition.get('supervision') or {}
    supervised = bool(supervision.get('programme_required'))
    return (bool(definition.get('programme_required') or shift.get('programme_required')),
            (*(definition.get('required_programme_ids') or ()), *(shift.get('required_programme_ids') or ())),
            supervised, tuple(supervision.get('trainee_category_ids') or ()) if supervised else ())


def _qualification_key(data, person_id, shift, definition, a, b):
    return (person_id, type_department(data, shift),
            shift.get('assignment_type_id'), shift.get('location_id'),
            tuple(shift['service_ids']), tuple(definition.get('allowed_category_ids', [])),
            *_programme_key(definition, shift), bool(shift.get('overtime')), a, b)


def _completeness_peers(data, shifts):
    """Group duties whose qualification answer is the same for every person: (first duty, definition, a, b, duties).

    Qualification compares a duty's times only with whole-day record dates, so two duties lying between the same
    dates get the same answer for the same duty type, clinics and required records.
    """
    zone = data['organisation']['timezone']
    people = data.get('people') or {}
    dated = [row for name in ('categories', '_duty_categories', 'programmes', '_duty_programmes') for row in (data.get(name) or {}).values()]
    dated += [row for name in ('memberships', 'eligibilities', 'programme_memberships')
              for pid in people for row in person_rows(data, name, pid)]
    from .role_equivalence import effective_points
    # Scoped rotations need their boundaries as peer split points. A legacy
    # single-service row still carries service_id, while department-only rotations
    # have no service scope and must not add completeness work.
    dated += [row for pid in people for row in person_rows(data, 'rotations', pid)
              if (row.get('service_id')
                  or bool(row.get('exclude_service_ids'))
                  or len(row.get('include_service_ids') or ()) > 1)]
    days = {row[field] for row in dated for field in ('starts_on', 'ends_on') if row.get(field)}
    days.update(effective_points(data))
    days |= {str(person['inactive_from'])[:10] for person in people.values() if person.get('inactive_from')}
    points = sorted({_midnight(day, zone) for day in days})
    peers = {}
    for shift in shifts:
        a, b = aware(shift['start']), aware(shift['end'])
        definition = _effective_type_definition_view(data, shift)
        key = (shift['assignment_type_id'], shift.get('location_id'), tuple(shift['service_ids']),
               tuple(definition.get('allowed_category_ids') or ()), *_programme_key(definition, shift),
               bisect_right(points, a), bisect_left(points, b))
        peers.setdefault(key, (shift, definition, a, b, []))[-1].append(shift)
    return list(peers.values())


_DEFAULT_QUALIFICATION_FAILURES = qualification_failures
_DEFAULT_COMPLETENESS_PEERS = _completeness_peers


def record_completeness_issues(data, shifts, *, population_filter=None):
    """Scan the full active department candidate pool for incomplete records.

    Returns grouped records covering missing rank (MEMBERSHIP_MISSING), missing/ended clinic
    eligibility (ELIGIBILITY_MISSING / ELIGIBILITY_ENDED), missing required programme
    (PROGRAMME_MISSING), and inactive/effective-date cutover gaps (PERSON_INACTIVE).
    Pure: does not mutate `data`.
    """
    from packages.contracts import schemas as s
    from .recurrence import inactive as shift_inactive

    workspace = data.get('workspace') or {}
    dept = workspace.get('department_id')
    zone = data['organisation']['timezone']
    ws_start = local_midnight(date.fromisoformat(str(workspace['starts_on'])), zone) if workspace.get('starts_on') else None
    ws_end = local_midnight(date.fromisoformat(str(workspace['ends_on'])), zone) if workspace.get('ends_on') else None
    active_shifts = [row for row in shifts if not shift_inactive(row)]
    assigned_people = {p['person_id'] for row in active_shifts for p in row.get('participants', ())}

    # Build an ephemeral non-mutating view with person indexes and per-call caches so cold
    # callers (e.g. readiness) avoid O(N) table scans and cross-person peer re-evaluation.
    private = {}
    if data.get('_person_rows') is None:
        private['_person_rows'] = index_person_rows(data)
    if data.get('_line_index_cache') is None:
        private['_line_index_cache'] = {}
    if data.get('_person_dates_cache') is None:
        private['_person_dates_cache'] = {}
    if data.get('_qualification_failures_cache') is None:
        private['_qualification_failures_cache'] = {}
    work_data = beside_facts(data, private) if private else data

    groups = {}
    unknown = set()
    effective_states = {}
    shift_order = {}
    shift_meta = {}
    for index, row in enumerate(active_shifts):
        rid = id(row)
        shift_order[rid] = index
        shift_meta[rid] = (_effective_type_definition_view(work_data, row), aware(row['start']), aware(row['end']))

    record_state_cache = {}
    fixed_ws_window = ws_start is not None and ws_end is not None

    def cached_record_state(person_id, duty, failure):
        code = failure.get('code')
        if fixed_ws_window:
            rkey = (person_id, code, failure.get('service_id'),
                    tuple(failure.get('programme_ids') or ()) if code == 'PROGRAMME_MISSING' else None,
                    failure.get('department_id') or type_department(work_data, duty)
                    if code in {'MEMBERSHIP_MISSING', 'RANK_NOT_ALLOWED', 'PROGRAMME_MISSING'} else None)
        else:
            rkey = (person_id, code, failure.get('service_id'),
                    tuple(failure.get('programme_ids') or ()) if code == 'PROGRAMME_MISSING' else None,
                    failure.get('department_id') or type_department(work_data, duty)
                    if code in {'MEMBERSHIP_MISSING', 'RANK_NOT_ALLOWED', 'PROGRAMME_MISSING'} else None,
                    duty.get('start'), duty.get('end'))
        if rkey not in record_state_cache:
            record_state_cache[rkey] = qualification_record_state(work_data, person_id, duty, failure)
        return record_state_cache[rkey]

    def add_effective_state(key, person_id, failure, *, duty, order, state=None):
        if state is None:
            state = cached_record_state(person_id, duty, failure)
        if state is not None:
            previous = effective_states.setdefault(key, {}).get(person_id)
            if previous is None or order >= previous[0]:
                effective_states[key][person_id] = (order, state)
        return state

    people = work_data.get('people') or {}
    raw_peers = _completeness_peers(work_data, active_shifts)
    # Pre-sort each peer's shifts descending by rota order once so finding the last
    # eligible duty short-circuits on the first matching shift.
    peers = [sorted(same, key=lambda row: shift_order[id(row)], reverse=True) for _, _, _, _, same in raw_peers if same]
    use_cached_qf = (
        qualification_failures is _DEFAULT_QUALIFICATION_FAILURES
        and _completeness_peers is _DEFAULT_COMPLETENESS_PEERS
    )
    check = work_data.get('_check_budget', lambda: None)
    for pid, person in sorted(people.items()):
        check()
        is_active = person.get('active', True)
        active_end = person_active_end(person, ws_end, zone) if ws_end is not None else None
        has_period_membership = bool(dept and ws_start is not None and ws_end is not None and any(
            row.get('department_id') == dept and within_dates(row, ws_start, ws_end, zone)
            for row in person_rows(work_data, 'memberships', pid)))
        cutover_in_window = (not is_active and ws_start is not None and active_end is not None
                             and ws_start < active_end)
        if not is_active and pid not in assigned_people and not cutover_in_window and not has_period_membership:
            continue
        if not active_shifts:
            if dept and ws_start is not None and ws_end is not None:
                if not person_active_for_interval(work_data, pid, ws_start, ws_end):
                    key = ('PERSON_INACTIVE', None, None)
                    groups.setdefault(key, set()).add(pid)
                    state = qualification_record_state(
                        work_data, pid, {'start': ws_start.isoformat(), 'end': ws_end.isoformat()},
                        {'code': 'PERSON_INACTIVE'})
                    if state is not None:
                        effective_states.setdefault(key, {})[pid] = (0, state)
                elif not department_memberships(work_data, pid, dept, ws_start, ws_end):
                    key = ('MEMBERSHIP_MISSING', None, None)
                    groups.setdefault(key, set()).add(pid)
                    state = qualification_record_state(
                        work_data, pid, {'start': ws_start.isoformat(), 'end': ws_end.isoformat()},
                        {'code': 'MEMBERSHIP_MISSING', 'department_id': dept})
                    if state is not None:
                        effective_states.setdefault(key, {})[pid] = (0, state)
                    if not any(row['department_id'] == dept for row in person_rows(work_data, 'memberships', pid)):
                        unknown.add(('MEMBERSHIP_MISSING', None, None))
            continue
        is_assigned = pid in assigned_people
        no_filter = is_assigned or population_filter is None
        eligs_loaded = False
        all_eligs = ()
        eligs_by_service = None
        for same_desc in peers:
            if no_filter:
                shift = same_desc[0]
            else:
                shift = None
                for peer in same_desc:
                    if population_filter(peer, pid):
                        shift = peer
                        break
                if shift is None:
                    continue
            sid_obj = id(shift)
            meta = shift_meta.get(sid_obj)
            if meta is not None:
                definition, a, b = meta
            else:
                definition = _effective_type_definition_view(work_data, shift)
                a, b = aware(shift['start']), aware(shift['end'])
            failures = (_cached_qualification_failures(work_data, pid, shift, definition, a, b)
                        if use_cached_qf else qualification_failures(work_data, pid, shift, definition, a, b))
            if not failures:
                continue
            codes = {f['code'] for f in failures}
            order = shift_order[sid_obj]
            if 'PERSON_INACTIVE' in codes:
                key = ('PERSON_INACTIVE', None, shift['assignment_type_id'])
                groups.setdefault(key, set()).add(pid)
                add_effective_state(
                    key, pid,
                    next(f for f in failures if f['code'] == 'PERSON_INACTIVE'),
                    duty=shift, order=order)
                continue
            for code in ('MEMBERSHIP_MISSING', 'PROGRAMME_MISSING'):
                if code in codes:
                    key = (code, None, shift['assignment_type_id'])
                    groups.setdefault(key, set()).add(pid)
                    failure = next(f for f in failures if f['code'] == code)
                    state = add_effective_state(key, pid, failure, duty=shift, order=order)
                    if state is None or state['state'] == 'missing':
                        unknown.add(key)
            # Only flag clinic eligibility defects when the person's rank is actually allowed on the duty.
            if 'RANK_NOT_ALLOWED' not in codes and 'MEMBERSHIP_MISSING' not in codes:
                if not eligs_loaded:
                    eligs_loaded = True
                    all_eligs = person_rows(work_data, 'eligibilities', pid)
                    eligs_by_service = defaultdict(list)
                    for row in all_eligs:
                        end_raw = row.get('ends_on')
                        end_dt = local_midnight(date.fromisoformat(end_raw), zone) if end_raw else None
                        eligs_by_service[row.get('service_id')].append((row, end_dt))
                has_any_active_elig = any(valid_dates(row, a, b, zone) for row in all_eligs)
                for failure in failures:
                    if failure['code'] != 'ELIGIBILITY_MISSING' or failure.get('rotation_scope'):
                        continue
                    service_id = failure.get('service_id')
                    elig_entries = eligs_by_service.get(service_id)
                    # A clinician credentialed for other clinics (and not assigned or previously eligible here)
                    # is scoped to another service rather than having an incomplete record.
                    if not elig_entries and not is_assigned and has_any_active_elig:
                        continue
                    code = ('ELIGIBILITY_ENDED' if elig_entries and all(
                        end_dt is not None and end_dt <= a for _, end_dt in elig_entries) else 'ELIGIBILITY_MISSING')
                    key = (code, service_id, shift['assignment_type_id'])
                    groups.setdefault(key, set()).add(pid)
                    state = add_effective_state(key, pid, failure, duty=shift, order=order)
                    if state is None or state['state'] == 'missing':
                        unknown.add(key)

    owner_map = {
        'MEMBERSHIP_MISSING': (list(s.PERMISSIONS['membership.create']), 'People › Department memberships'),
        'PERSON_INACTIVE': (list(s.PERMISSIONS['membership.create']), 'People › Active status'),
        'ELIGIBILITY_MISSING': (list(s.PERMISSIONS['eligibility.create']), 'People › Clinic eligibilities'),
        'ELIGIBILITY_ENDED': (list(s.PERMISSIONS['eligibility.create']), 'People › Clinic eligibilities'),
        'PROGRAMME_MISSING': (list(s.PERMISSIONS['catalogue.programmes']), 'People › Programme memberships'),
    }
    sample_limit = s.AUTOSCHEDULE_PRECHECK_LIMITS['samples']
    rows = []
    from .finding_identity import finding_key
    for (code, service_id, assignment_type_id), pids in sorted(
            groups.items(), key=lambda item: (item[0][0], item[0][1] or '', item[0][2] or '')):
        owner_roles, remediation_path = owner_map.get(code, ([], None))
        row = {
            'code': code,
            # One person with nothing recorded is enough to ask for the record.
            'evidence_state': 'unknown' if (code, service_id, assignment_type_id) in unknown else 'confirmed_ineligible',
            'failure_class': failure_class_for(code),
            'remediation_type': remediation_type_for(code),
            'service_id': service_id,
            'assignment_type_id': assignment_type_id,
            'people': len(pids),
            'sample_person_ids': sorted(pids)[:sample_limit],
            'owner_roles': owner_roles,
            'remediation_path': remediation_path,
        }
        state_key = (code, service_id, assignment_type_id)
        states_for_key = effective_states.get(state_key, {})
        state_rows = [item[1] for item in states_for_key.values()]
        if state_rows:
            counts = {state: sum(1 for item in state_rows if item['state'] == state)
                      for state in sorted(EFFECTIVE_RECORD_STATES)
                      if any(item['state'] == state for item in state_rows)}
            row['effective_state_counts'] = counts
            if len(counts) == 1:
                row['effective_state'] = state_rows[0]['state']
                if len({item['reason'] for item in state_rows}) == 1:
                    row['effective_reason'] = state_rows[0]['reason']
                if len({(item['interval'] is None, tuple(sorted((item['interval'] or {}).items())))
                        for item in state_rows}) == 1:
                    row['effective_interval'] = state_rows[0]['interval']
        # The people it covers change as records are filled in; the issue stays the same one.
        row['finding_key'] = finding_key({key: row[key] for key in ('code', 'service_id', 'assignment_type_id')})
        rows.append(row)
    return rows


def rotation_service_ids(row):
    """Return the hashable service ids covered by a legacy or scoped rotation row.

    Snapshots from before multi-service rotations have only ``service_id``. Older
    imports can also omit scope fields or contain malformed JSON values. Treat
    those values as no service scope so quota and qualification readers fail
    closed without raising while evaluating an otherwise readable snapshot.
    """
    included = row.get('include_service_ids')
    if included is None:
        legacy = row.get('service_id')
        included = () if legacy is None else (legacy,)
    elif isinstance(included, str):
        included = (included,)
    elif not isinstance(included, (list, tuple, set, frozenset)):
        included = ()

    excluded = rotation_excluded_service_ids(row)
    result = []
    for service_id in included:
        try:
            hash(service_id)
        except TypeError:
            continue
        if service_id not in excluded:
            result.append(service_id)
    return tuple(result)


def rotation_excluded_service_ids(row):
    """Return hashable service ids excluded by a legacy or scoped rotation row."""
    excluded = row.get('exclude_service_ids')
    if excluded is None:
        excluded_values = ()
    elif isinstance(excluded, str):
        excluded_values = (excluded,)
    elif isinstance(excluded, (list, tuple, set, frozenset)):
        excluded_values = excluded
    else:
        excluded_values = ()
    excluded_ids = set()
    for service_id in excluded_values:
        try:
            hash(service_id)
        except TypeError:
            continue
        excluded_ids.add(service_id)
    return excluded_ids


def rotation_active_on(row, day):
    """Whether a rotation row covers a local calendar day, including open ends."""
    day_text = day.isoformat() if isinstance(day, date) else str(day)[:10]
    starts = row.get('starts_on')
    ends = row.get('ends_on')
    return ((starts is None or day_text >= str(starts)[:10])
            and (ends is None or day_text < str(ends)[:10]))


def _qualification_setup(data, shift, definition):
    """Everything about a duty, except its time, that decides who qualifies for it."""
    duty_cats, duty_progs = data.get('_duty_categories'), data.get('_duty_programmes')
    line_cache = data.get('_line_index_cache')
    if line_cache is not None:
        dmeta_map = line_cache.get('q_def_meta')
        if dmeta_map is None:
            dmeta_map = line_cache['q_def_meta'] = {}
        did = id(definition)
        dentry = dmeta_map.get(did)
        if dentry is not None and dentry[0] is definition:
            allowed_cats, def_prog_req, def_req_progs, supervised, trainee_cats = dentry[1]
        else:
            allowed_cats = tuple(definition.get('allowed_category_ids', ()))
            def_prog_req = bool(definition.get('programme_required'))
            def_req_progs = tuple(definition.get('required_programme_ids') or ())
            supervision = definition.get('supervision') or {}
            supervised = bool(supervision.get('programme_required'))
            trainee_cats = tuple(supervision.get('trainee_category_ids') or ()) if supervised else ()
            if len(dmeta_map) < 4096:
                dmeta_map[did] = (definition, (allowed_cats, def_prog_req, def_req_progs, supervised, trainee_cats))
        sh_req_progs = shift.get('required_programme_ids')
        req_progs = (*def_req_progs, *sh_req_progs) if sh_req_progs else def_req_progs
        return (type_department(data, shift),
                shift.get('assignment_type_id'), shift.get('location_id'),
                tuple(shift['service_ids']), allowed_cats,
                def_prog_req or bool(shift.get('programme_required')),
                req_progs, supervised, trainee_cats,
                bool(shift.get('overtime')),
                id(duty_cats) if duty_cats is not None else None,
                id(duty_progs) if duty_progs is not None else None)
    return (type_department(data, shift),
            shift.get('assignment_type_id'), shift.get('location_id'),
            tuple(shift['service_ids']), tuple(definition.get('allowed_category_ids', ())),
            *_programme_key(definition, shift),
            bool(shift.get('overtime')),
            id(duty_cats) if duty_cats is not None else None,
            id(duty_progs) if duty_progs is not None else None)


def _qualification_points(data, person_id, dates_cache):
    """The moments at which an active person's qualification can change, once per person."""
    duty_cats, duty_progs = data.get('_duty_categories'), data.get('_duty_programmes')
    if duty_cats is None and duty_progs is None:
        dkey = ('points', person_id)
        points = dates_cache.get(dkey)
        if points is None:
            from .conditions import _change_points
            from .role_equivalence import effective_points
            points = dates_cache[dkey] = tuple(sorted(set(_change_points(data, person_id)) | {
                local_midnight(value, data['organisation']['timezone'])
                for value in effective_points(data)}))
        return points
    dkey = ('duty_points', person_id, id(duty_cats), id(duty_progs))
    entry = dates_cache.get(dkey)
    if entry is None or entry[0] is not duty_cats or entry[1] is not duty_progs:
        from .conditions import _change_points
        base = dates_cache.get(('points', person_id))
        if base is None:
            base = dates_cache[('points', person_id)] = _change_points(data, person_id)
        zone = data['organisation']['timezone']
        held = [(duty_cats or {}).get(r['category_id']) for r in person_rows(data, 'memberships', person_id)]
        held += [(duty_progs or {}).get(r.get('programme_id')) for r in person_rows(data, 'programme_memberships', person_id)]
        extra = {local_midnight(str(row[f]), zone) for row in held if row for f in ('starts_on', 'ends_on') if row.get(f)}
        from .role_equivalence import effective_points
        extra |= {local_midnight(value, zone) for value in effective_points(data)}
        points = tuple(sorted(set(base) | extra)) if extra else base
        entry = dates_cache[dkey] = (duty_cats, duty_progs, points)
    return entry[2]


class QualifiedPeople:
    """Everyone who qualifies for a duty, asked once for the duties with one setup between two moments at which any
    active person's qualification can change. A deactivated person leaves on a day of their own, so is always asked."""

    def __init__(self, data):
        self.data, self.found = data, {}
        dates_cache = data.get('_person_dates_cache')
        dates_cache = {} if dates_cache is None else dates_cache
        self.active = [pid for pid, person in data['people'].items() if person.get('active', True)]
        self.inactive = [pid for pid, person in data['people'].items() if not person.get('active', True)]
        self.points = sorted({point for pid in self.active for point in _qualification_points(data, pid, dates_cache)})
        active_by_service = defaultdict(list)
        active_by_scope = defaultdict(list)
        for pid in self.active:
            seen_s = set()
            for row in person_rows(data, 'eligibilities', pid):
                sid = row.get('service_id')
                if sid is not None and sid not in seen_s:
                    seen_s.add(sid)
                    active_by_service[sid].append(pid)
                scope = tuple(sorted(row.get('scope_service_ids') or ()))
                if len(scope) > 1:
                    active_by_scope[scope].append(pid)
            rotation_grants = data.get('rotation_type_service_grants') or ()
            if rotation_grants:
                grant_types = {r.get('rotation_type_id') for r in rotation_grants}
                grant_programmes = {r.get('programme_id') for r in rotation_grants if r.get('programme_id')}
                managed = any(r.get('rotation_type_id') in grant_types for r in person_rows(data, 'rotations', pid))
                managed = managed or any(r.get('programme_id') in grant_programmes
                                         for r in person_rows(data, 'programme_memberships', pid))
                if managed:
                    for grant in rotation_grants:
                        if grant.get('service_id'):
                            active_by_service[grant['service_id']].append(pid)
        inactive_by_service = defaultdict(list)
        inactive_by_scope = defaultdict(list)
        for pid in self.inactive:
            seen_s = set()
            for row in person_rows(data, 'eligibilities', pid):
                sid = row.get('service_id')
                if sid is not None and sid not in seen_s:
                    seen_s.add(sid)
                    inactive_by_service[sid].append(pid)
                scope = tuple(sorted(row.get('scope_service_ids') or ()))
                if len(scope) > 1:
                    inactive_by_scope[scope].append(pid)
            rotation_grants = data.get('rotation_type_service_grants') or ()
            if rotation_grants:
                grant_types = {r.get('rotation_type_id') for r in rotation_grants}
                grant_programmes = {r.get('programme_id') for r in rotation_grants if r.get('programme_id')}
                managed = any(r.get('rotation_type_id') in grant_types for r in person_rows(data, 'rotations', pid))
                managed = managed or any(r.get('programme_id') in grant_programmes
                                         for r in person_rows(data, 'programme_memberships', pid))
                if managed:
                    for grant in rotation_grants:
                        if grant.get('service_id'):
                            inactive_by_service[grant['service_id']].append(pid)
        self.active_by_service = dict(active_by_service)
        self.active_by_scope = dict(active_by_scope)
        self.inactive_by_service = dict(inactive_by_service)
        self.inactive_by_scope = dict(inactive_by_scope)

    def _service_pool(self, by_service, full, service_ids):
        if not service_ids:
            return full
        if len(service_ids) == 1:
            return by_service.get(service_ids[0], ())
        pools = [by_service.get(sid) for sid in service_ids]
        if any(not pool for pool in pools):
            return ()
        pools.sort(key=len)
        allowed = set(pools[0])
        for pool in pools[1:]:
            allowed.intersection_update(pool)
        return allowed

    def __call__(self, shift, definition, a, b):
        def asked(people):
            # Candidate pools must retain grants for either authorized mode.
            # The solver and validation then apply the actual participant mode.
            overtime_shift = {**shift, 'overtime': True}
            found = set()
            for pid in people:
                if qualified(self.data, pid, shift, definition, a, b):
                    found.add(pid)
                    continue
                # A person with no active interval cannot qualify under either
                # duty mode. Avoid a redundant second canonical lookup while
                # retaining the overtime fallback for dated inactive records.
                if not person_active_for_interval(self.data, pid, a, b):
                    continue
                if qualified(self.data, pid, overtime_shift, definition, a, b):
                    found.add(pid)
            return found
        sids = shift['service_ids']
        position = bisect_right(self.points, a)
        if a >= b or position != bisect_left(self.points, b):
            if not sids:
                return asked(self.data['people'])
            scope = tuple(sorted(sids))
            active = set(self._service_pool(self.active_by_service, self.active, sids)) | set(self.active_by_scope.get(scope, ()))
            inactive = set(self._service_pool(self.inactive_by_service, self.inactive, sids)) | set(self.inactive_by_scope.get(scope, ()))
            return asked(active) | asked(inactive)
        duty_cats, duty_progs = self.data.get('_duty_categories'), self.data.get('_duty_programmes')
        key = _qualification_setup(self.data, shift, definition), position
        entry = self.found.get(key)
        if entry is None or entry[0] is not duty_cats or entry[1] is not duty_progs:
            # Keep duty lookup maps alive beside their address-keyed setup so a later map cannot reuse an address.
            scope = tuple(sorted(sids))
            active = set(self._service_pool(self.active_by_service, self.active, sids)) | set(self.active_by_scope.get(scope, ()))
            entry = self.found[key] = (duty_cats, duty_progs, asked(active))
        scope = tuple(sorted(sids))
        inact = set(self._service_pool(self.inactive_by_service, self.inactive, sids)) | set(self.inactive_by_scope.get(scope, ()))
        return entry[2] | asked(inact) if inact else entry[2]


def _cached_qualification_failures(data, person_id, shift, definition, a, b):
    """Canonical qualification failures, reusing the per-evaluation interval-indexed failures cache when present."""
    if type(data) is EvaluationSnapshot:
        qfast = data.policy_meta.get('_qfast')
        if qfast is None:
            failures_cache = data.get('_qualification_failures_cache')
            dates_cache = data.get('_person_dates_cache')
            if failures_cache is None:
                return qualification_failures(data, person_id, shift, definition, a, b)
            people = data.get('people')
            if dates_cache is not None and people is not None:
                duty_cats, duty_progs = data.get('_duty_categories'), data.get('_duty_programmes')
                dc_id = id(duty_cats) if duty_cats is not None else None
                dp_id = id(duty_progs) if duty_progs is not None else None
                dp_key = ('_qdp', dc_id, dp_id)
                dp_entry = dates_cache.get(dp_key)
                if dp_entry is None or dp_entry[0] is not duty_cats or dp_entry[1] is not duty_progs:
                    dp_map = {}
                    dates_cache[dp_key] = (duty_cats, duty_progs, dp_map)
                else:
                    dp_map = dp_entry[2]
                types = data.get('types')
                sb_key = ('_qsb', dc_id, dp_id, id(types), len(types) if types is not None else 0)
                sb_entry = failures_cache.get(sb_key)
                if sb_entry is None or sb_entry[0] is not duty_cats or sb_entry[1] is not duty_progs or sb_entry[2] is not types:
                    shift_buckets = {}
                    failures_cache[sb_key] = (duty_cats, duty_progs, types, shift_buckets)
                else:
                    shift_buckets = sb_entry[3]
                qfast = (failures_cache, dates_cache, people, dp_map, shift_buckets)
                data.policy_meta['_qfast'] = qfast
            else:
                qfast = None
        if qfast is not None and qfast[0] is data.get('_qualification_failures_cache') and qfast[1] is data.get('_person_dates_cache'):
            failures_cache, dates_cache, people, dp_map, shift_buckets = qfast
            person = people.get(person_id)
            if person is not None and person.get('active', True) and a < b:
                points = dp_map.get(person_id)
                if points is None:
                    points = dp_map[person_id] = _qualification_points(data, person_id, dates_cache)
                idx_a = bisect_right(points, a) if points else 0
                if not points or idx_a == bisect_left(points, b):
                    sids = shift['service_ids']
                    sids_key = sids[0] if len(sids) == 1 else tuple(sids)
                    sh_req_progs = shift.get('required_programme_ids')
                    skey = (shift.get('assignment_type_id'), shift.get('location_id'), sids_key, id(definition),
                            bool(shift.get('overtime')), bool(shift.get('programme_required')),
                            tuple(sh_req_progs) if sh_req_progs else None)
                    b_entry = shift_buckets.get(skey)
                    if b_entry is None or b_entry[0] is not definition:
                        full_setup = _qualification_setup(data, shift, definition)
                        bucket = failures_cache.get(('qb', full_setup))
                        if bucket is None:
                            bucket = failures_cache[('qb', full_setup)] = {}
                        if len(shift_buckets) < _EVAL_CACHE_LIMIT:
                            shift_buckets[skey] = (definition, bucket)
                    else:
                        bucket = b_entry[1]
                    bkey = (person_id, idx_a)
                    res = bucket.get(bkey)
                    if res is None:
                        res = bucket[bkey] = tuple(qualification_failures(data, person_id, shift, definition, a, b))
                    return res
            key = _qualification_key(data, person_id, shift, definition, a, b)
            failures = failures_cache.get(key)
            if failures is None:
                failures = tuple(qualification_failures(data, person_id, shift, definition, a, b))
                failures_cache[key] = failures
            return failures
    failures_cache = data.get('_qualification_failures_cache')
    if failures_cache is None:
        return qualification_failures(data, person_id, shift, definition, a, b)
    dates_cache = data.get('_person_dates_cache')
    people = data.get('people') if dates_cache is not None else None
    person = people.get(person_id) if people is not None else None
    if person is not None and person.get('active', True) and a < b:
        duty_cats, duty_progs = data.get('_duty_categories'), data.get('_duty_programmes')
        dc_id = id(duty_cats) if duty_cats is not None else None
        dp_id = id(duty_progs) if duty_progs is not None else None
        dp_key = ('_qdp', dc_id, dp_id)
        dp_entry = dates_cache.get(dp_key)
        if dp_entry is None or dp_entry[0] is not duty_cats or dp_entry[1] is not duty_progs:
            dp_map = {}
            dates_cache[dp_key] = (duty_cats, duty_progs, dp_map)
        else:
            dp_map = dp_entry[2]
        points = dp_map.get(person_id)
        if points is None:
            points = dp_map[person_id] = _qualification_points(data, person_id, dates_cache)
        idx_a = bisect_right(points, a) if points else 0
        if not points or idx_a == bisect_left(points, b):
            types = data.get('types')
            sb_key = ('_qsb', dc_id, dp_id, id(types), len(types) if types is not None else 0)
            sb_entry = failures_cache.get(sb_key)
            if sb_entry is None or sb_entry[0] is not duty_cats or sb_entry[1] is not duty_progs or sb_entry[2] is not types:
                shift_buckets = {}
                failures_cache[sb_key] = (duty_cats, duty_progs, types, shift_buckets)
            else:
                shift_buckets = sb_entry[3]
            sids = shift['service_ids']
            sids_key = sids[0] if len(sids) == 1 else tuple(sids)
            sh_req_progs = shift.get('required_programme_ids')
            skey = (shift.get('assignment_type_id'), shift.get('location_id'), sids_key, id(definition),
                    bool(shift.get('overtime')), bool(shift.get('programme_required')),
                    tuple(sh_req_progs) if sh_req_progs else None)
            b_entry = shift_buckets.get(skey)
            if b_entry is None or b_entry[0] is not definition:
                full_setup = _qualification_setup(data, shift, definition)
                bucket = failures_cache.get(('qb', full_setup))
                if bucket is None:
                    bucket = failures_cache[('qb', full_setup)] = {}
                if len(shift_buckets) < _EVAL_CACHE_LIMIT:
                    shift_buckets[skey] = (definition, bucket)
            else:
                bucket = b_entry[1]
            bkey = (person_id, idx_a)
            res = bucket.get(bkey)
            if res is None:
                res = bucket[bkey] = tuple(qualification_failures(data, person_id, shift, definition, a, b))
            return res
    key = _qualification_key(data, person_id, shift, definition, a, b)
    failures = failures_cache.get(key)
    if failures is None:
        failures = tuple(qualification_failures(data, person_id, shift, definition, a, b))
        failures_cache[key] = failures
    return failures


def qualified(data, person_id, shift, definition, a, b):
    if data.get('_qualification_failures_cache') is not None:
        return not _cached_qualification_failures(data, person_id, shift, definition, a, b)
    cache = data.get('_qualification_cache')
    if cache is None:
        return not qualification_failures(data, person_id, shift, definition, a, b)
    # Fast interval-indexed key when the person is active and no dated fact (including live _duty_categories) changes inside [a, b).
    dates_cache = data.get('_person_dates_cache')
    person = data.get('people', {}).get(person_id) if dates_cache is not None else None
    if person is not None and person.get('active', True) and a < b:
        points = _qualification_points(data, person_id, dates_cache)
        idx_a = bisect_right(points, a)
        if idx_a == bisect_left(points, b):
            duty_cats, duty_progs = data.get('_duty_categories'), data.get('_duty_programmes')
            ikey = ('q_interval', person_id, *_qualification_setup(data, shift, definition), idx_a)
            entry = cache.get(ikey)
            if entry is None or entry[0] is not duty_cats or entry[1] is not duty_progs:
                entry = cache[ikey] = (duty_cats, duty_progs,
                                       not qualification_failures(data, person_id, shift, definition, a, b))
            return entry[2]
    key = _qualification_key(data, person_id, shift, definition, a, b)
    if key not in cache:
        cache[key] = not qualification_failures(data, person_id, shift, definition, a, b)
    return cache[key]


def ancestor_ids(data, location_id):
    if type(data) is EvaluationSnapshot:
        cache = data.location_ancestors
        cached = cache.get(location_id)
        if cached is not None:
            return list(cached)
        ids, seen, cur = [], set(), location_id
        locations = data["locations"]
        while cur and cur not in seen:
            ids.append(cur)
            seen.add(cur)
            cur = locations.get(cur, {}).get("parent_id")
        cache[location_id] = tuple(ids)
        return ids
    ids, seen = [], set()
    while location_id and location_id not in seen:
        ids.append(location_id)
        seen.add(location_id)
        location_id = data["locations"].get(location_id, {}).get("parent_id")
    return ids


def capacity_ancestor_ids(data, shift):
    place = shift['location_id']
    membership = (data.get('place_capacity') or {}).get('duties', {}).get(shift['id'])
    if membership is not None and membership['location_id'] == place:
        return membership['resources']
    locations = data['locations']
    return [ident for ident in ancestor_ids(data, place) if ident in locations]


def capacity_limit(data, ident):
    limits = (data.get('place_capacity') or {}).get('limits', {})
    return limits[ident] if ident in limits else data['locations'][ident]['capacity']


def place_capacity_inputs(data, shifts):
    """Use the same capacity inputs for validation, receipts and issued evidence."""
    duties, limits = {}, {}
    for shift in shifts:
        resources = capacity_ancestor_ids(data, shift)
        if resources:
            duties[shift['id']] = {'location_id': shift['location_id'], 'resources': resources}
            for ident in resources:
                if ident not in limits:
                    limits[ident] = capacity_limit(data, ident)
    return {'duties': duties, 'limits': limits}


def named_people(scope):
    """The only people a scope can ever match (its person field, or a "Person is any of" line every match needs),
    or None when it can match anyone. A cheap first test: department-sized rota checks ask about every rule x person
    x session, and most rules name one person. ALL and one-condition ANY groups preserve necessary predicates."""
    named = person_scope_ids(scope)
    found = set(named) if named else None
    for values in necessary_person_values(scope.get('conditions')):
        found = set(values) if found is None else found & set(values)
    return found


def person_free(scope):
    """Nothing in the scope looks at the person: whether it matches depends only on the session and the time."""
    return not any(scope.get(k) for k in PERSON_SCOPE_KEYS) and not has_person_lines(scope_tree(scope))


def _policy_scope_key(policy):
    return (policy['status'], policy.get('active', True), policy['department_id'],
            policy.get('starts_on'), policy.get('ends_on'),
            freeze_key(policy['definition']['scope']))


def _counting_scope_key(data, policy):
    """Also the work a limit counts."""
    cache = data.get('_line_index_cache')
    known = cache.setdefault('counting_scope_keys', {}) if cache is not None else {}
    entry = known.get(id(policy))
    if entry is None or entry[0] is not policy:
        entry = known[id(policy)] = policy, (
            *_policy_scope_key(policy), *([freeze_key(policy['_counted_scope'])] if '_counted_scope' in policy else []),
            *map(id, policy.get('_others', ())))
    return entry[1]


def week_parts(data, policy, entries):
    """Hours a week whose strength can change from week to week: a duty over the week's end is one part for each week.

    Each part is matched by the times of the whole duty and under the strength of its own week, and counts its own hours.
    Entries are (duty, participation, start, end, ...); any other rule gets them back unchanged."""
    rule = policy['definition']['rule']
    if (rule['kind'] != 'max_hours' or rule['window'] != 'week'
            or not has_session_lines(scope_tree(policy['definition']['scope']), {OUTRANKED, INHERITED_LEVEL})):
        return entries
    zone, week_start = data['organisation']['timezone'], week_start_of(data)
    cache = data.get('_line_index_cache')
    kept = {} if cache is None else cache.setdefault('week_parts', {})
    rows, split = [], False
    for row in entries:
        shift, participant, a, b, *rest = row
        weeks = sorted(workload_windows(a, b, rule, zone, week_start)) if a < b else ()
        if len(weeks) < 2 or COUNTED in shift:
            rows.append(row)
            continue
        split = True
        for first, last in weeks:
            lo, hi = max(a, first), min(b, last)
            # Answers are kept by a duty's identity: the same duty gives the same part again.
            known = kept.get((shift['id'], a, b, first))
            if known is None or known[0] is not shift:
                known = kept[shift['id'], a, b, first] = shift, {
                    **shift, COUNTED: (lo.astimezone(zone_info(zone)).date(), a, b)}
            rows.append((known[1], participant, lo, hi, *rest))
    return sorted(rows, key=lambda row: (row[2], row[3])) if split else entries


def _policy_applies_meta(data, policy):
    zone = data['organisation']['timezone']
    if type(data) is EvaluationSnapshot:
        store = data.policy_meta
        mkey = ('pa', id(policy))
    else:
        line_cache = data.get('_line_index_cache')
        if line_cache is None:
            return None
        store = line_cache.get('_pa_meta')
        if store is None:
            store = line_cache['_pa_meta'] = {}
        mkey = (id(policy), zone)
    pmeta = store.get(mkey)
    if pmeta is None or pmeta[0] is not policy:
        scope = policy['definition']['scope']
        named = named_people(scope)
        p_start = _midnight(policy['starts_on'], zone) if policy.get('starts_on') else None
        p_end = _midnight(policy['ends_on'], zone) if policy.get('ends_on') else None
        active_ok = policy['status'] == 'active' and ('active' not in policy or bool(policy['active']))
        has_outrank = bool(policy.get('_outrank_whole_window'))
        p_type_id = scope.get('assignment_type_id')
        svc_selected = scope.get('service_ids') or ([scope['service_id']] if scope.get('service_id') else None)
        p_svc_set = frozenset(svc_selected) if svc_selected else None
        pmeta = (policy, active_ok, policy['department_id'],
                 frozenset(named) if named is not None else None,
                 p_start, p_end, has_outrank, scope, p_type_id, p_svc_set, zone)
        if len(store) < _EVAL_CACHE_LIMIT:
            store[mkey] = pmeta
    return pmeta


def _policy_applies_fast(data, policy, pmeta, person_id, shift, a, b):
    _, active_ok, p_dept, named_set, p_start, p_end, has_outrank, scope, p_type_id, p_svc_set, _ = pmeta
    if not active_ok:
        return False
    if person_id is not None and named_set is not None and person_id not in named_set:
        return False
    if p_start is not None:
        if not (p_start < b):
            return False
        if p_start > a:
            a = p_start
    if p_end is not None:
        if not (a < p_end):
            return False
        if p_end < b:
            b = p_end
    if shift is not None and not ('_date_projection' in shift and shift['_date_projection']):
        if p_type_id and p_type_id != shift['assignment_type_id']:
            return False
        if p_svc_set is not None and p_svc_set.isdisjoint(shift['service_ids']):
            return False
    department = type_department(data, shift)
    if department is None or p_dept != department:
        return False
    if type(data) is EvaluationSnapshot and setup_excludes(data, policy, shift):
        return False
    if has_outrank and shift is not None:
        rule = policy.get('definition', {}).get('rule')
        if isinstance(rule, dict):
            window = outrank_window(data, rule, a, b)
            if window is not None:
                shift = {**shift, '_outrank_window': window}
    return scope_applies(data, scope, person_id, shift, a, b)


def policy_applies(data, policy, person_id, shift, a, b):
    day = None
    if shift is not None and COUNTED in shift:
        day, a, b = shift[COUNTED]
    cache = data.get('_policy_applies_cache')
    if cache is None:
        return _policy_applies(data, policy, person_id, shift, a, b)
    # Only immutable solver preparation opts in: a rule that does not look at the person has one answer per
    # session and time for everybody. The entry holds the policy itself, so its id cannot be reused meanwhile.
    entry = cache.get(id(policy))
    if entry is None or entry[0] is not policy:
        # Matching ignores names, strength and rule numbers. Equal immutable matching inputs share one answer
        # while every policy retains its own identity entry and the canonical predicate below remains authoritative.
        signature = ('policy_scope', *_policy_scope_key(policy))
        pmeta = _policy_applies_meta(data, policy)
        entry = cache[id(policy)] = (policy, person_free(policy['definition']['scope']), cache.setdefault(signature, {}), pmeta)
    # A scheduling run (generation.py) also keeps answers per person: it asks about the same people on the same sessions
    # at every trial. The solver asks about everyone everywhere once, where keeping them would only cost memory.
    pmeta = entry[3]
    if not entry[1] and not data.get('_policy_applies_people'):
        if pmeta is not None and pmeta[10] == data['organisation']['timezone']:
            return _policy_applies_fast(data, policy, pmeta, person_id, shift, a, b)
        return _policy_applies(data, policy, person_id, shift, a, b)
    sid = shift['id'] if shift is not None else None
    if day is not None:
        sid = sid, day
    key = (sid, a, b, person_id is None) if entry[1] else (sid, a, b, person_id)
    ans_map = entry[2]
    res = ans_map.get(key)
    if res is None:
        res = ans_map[key] = (
            _policy_applies_fast(data, policy, pmeta, person_id, shift, a, b)
            if pmeta is not None and pmeta[10] == data['organisation']['timezone']
            else _policy_applies(data, policy, person_id, shift, a, b)
        )
    return res


def cross_department_workload_policy(data, policy):
    """Whether a mandatory person-wide workload rule may anchor across shared departments."""
    if not data.get('organisation', {}).get('share_people_between_departments'):
        return False
    definition = policy.get('definition') or {}
    rule, scope = definition.get('rule') or {}, definition.get('scope') or {}
    if definition.get('severity') != 'mandatory' or rule.get('kind') not in CROSS_DEPARTMENT_WORKLOAD_KINDS:
        return False
    if (any(scope.get(key) for key in ('service_id', 'service_ids', 'location_id', 'assignment_type_id', 'capability_ids'))
            or any(rule.get(key) for key in ('assignment_type_id', 'assignment_type_ids'))):
        return False
    if has_session_lines(scope_tree(scope)):
        return False
    policy_org = policy.get('organisation_id')
    data_org = data.get('organisation', {}).get('id')
    return not policy_org or not data_org or policy_org == data_org


def workload_focal_entries(data, policy, person_id, entries, focus, *, matcher=None, reaches=None):
    """Return focused workload anchors plus eligible owning-department anchors."""
    if not isinstance(focus, (set, frozenset)):
        focus = set(focus)
    cross_department = cross_department_workload_policy(data, policy)
    matcher = matcher or policy_applies
    return [row for row in entries
            if (row[0]['id'] in focus or cross_department and type_department(data, row[0]) == policy['department_id'])
            and (reaches is None or reaches(policy, row[0], row[2], row[3]))
            and matcher(data, policy, person_id, row[0], row[2], row[3])]


def _policy_applies(data, policy, person_id, shift, a, b):
    pmeta = _policy_applies_meta(data, policy)
    if pmeta is not None:
        return _policy_applies_fast(data, policy, pmeta, person_id, shift, a, b)
    if policy["status"] != "active":
        return False
    if setup_excludes(data, policy, shift):
        return False
    if person_id is not None:
        named = named_people(policy["definition"]["scope"])
        if named is not None and person_id not in named:
            return False
    if not within_dates(policy, a, b, data["organisation"]["timezone"]):
        return False
    department = type_department(data, shift)
    if department is None or policy["department_id"] != department:
        return False
    scope = policy["definition"]["scope"]
    a = max(a, _midnight(policy['starts_on'], data['organisation']['timezone'])) if policy.get('starts_on') else a
    b = min(b, _midnight(policy['ends_on'], data['organisation']['timezone'])) if policy.get('ends_on') else b
    rule = policy.get('definition', {}).get('rule')
    if policy.get('_outrank_whole_window') and shift is not None and isinstance(rule, dict):
        window = outrank_window(data, rule, a, b)
        if window is not None:
            shift = {**shift, '_outrank_window': window}
    return scope_applies(data, scope, person_id, shift, a, b)


def service_scope_matches(scope, shift):
    selected = scope.get('service_ids') or ([scope['service_id']] if scope.get('service_id') else [])
    return not selected or bool(set(selected).intersection(shift['service_ids']))


def person_scope_ids(scope):
    """The people a rule names: one person, a list of people, or nobody (everyone)."""
    return scope.get('person_ids') or ([scope['person_id']] if scope.get('person_id') else [])


def category_scope_ids(scope):
    return scope.get('category_ids') or ([scope['category_id']] if scope.get('category_id') else [])


def session_scope(scope):
    """The part of a scope that selects sessions: people fields dropped, person condition lines left to count as met."""
    return {k: v for k, v in scope.items() if k not in PERSON_SCOPE_KEYS}


def policy_session_scope(data, policy):
    """session_scope() of one rule, built once per evaluation so answers kept by its identity can be found again."""
    scope = policy['definition']['scope']
    if type(data) is not EvaluationSnapshot:
        return session_scope(scope)
    entry = data.session_selectors.get(id(scope))
    if entry is None:
        entry = data.session_selectors[id(scope)] = scope, session_scope(scope)
    return entry[1]


def _pure_static_session_tree(node) -> bool:
    """True iff *node* reads only static session fields (service/location/type) when person_id is None."""
    if not node:
        return True
    if 'conditions' in node:
        return all(_pure_static_session_tree(child) for child in node.get('conditions') or ())
    field = node.get('field')
    if field == 'count_bucket':
        return False
    if field in SESSION_FIELDS and field not in SESSION_SETUP_FIELDS:
        return False
    if _has_relative(node.get('value')):
        return False
    return True


def session_matches(data, scope, shift):
    """Clinic, place, duty type and the session lines of the conditions (no people, no clock)."""
    if not scope:
        return True
    orig_data = data
    is_snap = type(data) is EvaluationSnapshot
    if not is_snap or data.has_current_safety:
        data = safety_scope_inputs(data, scope)
        is_snap = type(data) is EvaluationSnapshot
    sm_meta = None
    if data is orig_data:
        if is_snap:
            sm_meta = data.session_match_meta
        else:
            line_cache = data.get('_line_index_cache')
            if line_cache is not None:
                sm_meta = line_cache.get('_session_match_meta')
                if sm_meta is None:
                    sm_meta = line_cache['_session_match_meta'] = {}
    if sm_meta is not None:
        mkey = id(scope)
        entry = sm_meta.get(mkey)
        if entry is None or entry[0] is not scope:
            tree = scope_tree(scope)
            has_sess = has_session_lines(tree)
            pure_static = (not has_sess) or _pure_static_session_tree(tree)
            sc_type = scope.get('assignment_type_id')
            svc_sel = scope.get('service_ids') or ([scope['service_id']] if scope.get('service_id') else None)
            sc_svc = frozenset(svc_sel) if svc_sel else None
            entry = (scope, tree, has_sess, pure_static, {} if pure_static else None, sc_type, sc_svc)
            if len(sm_meta) < 4096:
                sm_meta[mkey] = entry
        if entry[3] and not ('_date_projection' in shift and shift['_date_projection']):
            if entry[5] and entry[5] != shift['assignment_type_id']:
                return False
            if entry[6] is not None and entry[6].isdisjoint(shift['service_ids']):
                return False
            if is_snap:
                s_hit = data.session_sigs.get(id(shift))
                if s_hit is not None and s_hit[0] is shift:
                    sig, ancestors = s_hit[1], s_hit[2]
                else:
                    ancestors = (tuple(ancestor_ids(data, shift["location_id"]))
                                 if shift.get("location_id") and data.get("locations") else ())
                    sig = (shift['assignment_type_id'], tuple(shift['service_ids']), ancestors)
                    if len(data.session_sigs) < _SCOPE_CACHE_LIMIT:
                        data.session_sigs[id(shift)] = (shift, sig, ancestors)
            else:
                # Compute live ancestor chain so in-place or copied location parent edits never return a stale match.
                ancestors = (tuple(ancestor_ids(data, shift["location_id"]))
                             if shift.get("location_id") and data.get("locations") else ())
                sig = (shift['assignment_type_id'], tuple(shift['service_ids']), ancestors)
            sig_cache = entry[4]
            hit = sig_cache.get(sig)
            if hit is not None:
                return hit
            res = ((not scope.get("location_id") or scope["location_id"] in ancestors)
                   and (not entry[2] or conditions_match(data, entry[1], None, shift, None, None)))
            if len(sig_cache) < 4096:
                sig_cache[sig] = res
            return res
    return (service_scope_matches(scope, shift)
            and (not scope.get("location_id") or scope["location_id"] in ancestor_ids(data, shift["location_id"]))
            and (not scope.get("assignment_type_id") or scope["assignment_type_id"] == shift["assignment_type_id"])
            and (not has_session_lines(scope_tree(scope)) or conditions_match(data, scope_tree(scope), None, shift, None, None)))


def scope_matches(data, scope, person_id, shift, a, b):
    """Compatibility entry point for strict interval membership; obligation callers use scope_applies."""
    return scope_matches_throughout(data, scope, person_id, shift, a, b)


def person_in_scope(data, scope, person_id, a, b):
    """Compatibility entry point for strict person membership; reach callers use scope_applies."""
    return scope_matches_throughout(data, scope, person_id, None, a, b)


ALL_DAYS = frozenset(range(7))


def every_day_all_day(scope):
    """Every day, all day, no programme or rotation: any non-empty interval matches."""
    return (not scope.get('programme_id') and not scope.get('rotation_type_id')
            and len(scope.get('weekdays', ALL_DAYS)) == 7 and set(scope.get('weekdays', ALL_DAYS)) == ALL_DAYS
            and scope.get('start_time', '00:00') == '00:00' and scope.get('end_time', '24:00') == '24:00')


_ALL_DAYS_TUPLE = (0, 1, 2, 3, 4, 5, 6)


def scope_intervals(data, scope, person_id, a, b):
    """Intersect selected local time windows with dated programme membership."""
    is_snap = type(data) is EvaluationSnapshot
    if not is_snap or data.has_current_safety:
        data = safety_scope_inputs(data, scope)
        is_snap = type(data) is EvaluationSnapshot
    cache = data.get('_scope_interval_cache')
    if cache is None:
        return _scope_intervals(data, scope, person_id, a, b)
    if is_snap:
        smeta = data.policy_meta.get(('si', id(scope)))
        if smeta is None or smeta[0] is not scope:
            wds = scope.get('weekdays')
            smeta = (
                scope,
                _ALL_DAYS_TUPLE if wds is None else tuple(wds),
                scope.get('start_time', '00:00'),
                scope.get('end_time', '24:00'),
                scope.get('programme_id'),
                scope.get('rotation_type_id'),
            )
            if len(data.policy_meta) < _EVAL_CACHE_LIMIT:
                data.policy_meta[('si', id(scope))] = smeta
        _, wds_t, st, et, prog_id, rot_id = smeta
    else:
        wds = scope.get('weekdays')
        wds_t = _ALL_DAYS_TUPLE if wds is None else tuple(wds)
        st, et = scope.get('start_time', '00:00'), scope.get('end_time', '24:00')
        prog_id, rot_id = scope.get('programme_id'), scope.get('rotation_type_id')
    if prog_id or rot_id:
        index = data.get('_scope_membership_index')
        if index is not None and ((prog_id and not index.get(('programme_id', person_id, prog_id)))
                                  or (rot_id and not index.get(('rotation_type_id', person_id, rot_id)))):
            return []
        key = (wds_t, st, et, prog_id, rot_id, person_id, a, b)
    else:
        key = (wds_t, st, et, None, None, None, a, b)
    hit = cache.get(key)
    if hit is not None:
        return list(hit)
    result = _scope_intervals(data, scope, person_id, a, b)
    if len(cache) < _EVAL_CACHE_LIMIT:
        cache[key] = tuple(result)
    return result


def _scope_intervals(data, scope, person_id, a, b):
    rule = {
        "weekdays": scope.get("weekdays", list(range(7))),
        "start_time": scope.get("start_time", "00:00"), "end_time": scope.get("end_time", "24:00")}
    # Different programme/person scopes share the same clocks before their membership intersections.
    cache = data.get('_resolver_clock_cache', data.get('_scope_interval_cache'))
    zone = data['organisation']['timezone']
    # Resolver trials share only clock preparation, never membership intersections or rule answers.
    key = ('clocks', zone, tuple(rule['weekdays']), rule['start_time'], rule['end_time'],
           a.astimezone(UTC), b.astimezone(UTC))
    windows = cache.get(key) if cache is not None else None
    if windows is None:
        windows = restricted_intervals(data, {'definition': {'rule': rule}}, a, b)
        if cache is not None and len(cache) < _EVAL_CACHE_LIMIT:
            cache[key] = tuple(windows)
    return _selected_windows(data, scope, person_id, list(windows))


def scope_intervals_exist(data, scope, person_id, a, b):
    """Whether scope_intervals is non-empty. An every-day all-day clock is the whole window, so only the dated
    programme/rotation intersection is read, once, instead of building one clock window per local day."""
    clocks = {k: scope[k] for k in ('weekdays', 'start_time', 'end_time') if k in scope}
    if not every_day_all_day(clocks):
        return bool(scope_intervals(data, scope, person_id, a, b))
    # Per-day windows tile [a, b), so their intersection with membership is non-empty exactly when [a, b)'s is.
    return a < b and bool(_selected_windows(safety_scope_inputs(data, scope), scope, person_id, [(a, b)]))


def _selected_windows(data, scope, person_id, windows):
    zone = data['organisation']['timezone']
    for key, definitions, memberships in (
            ('programme_id', 'programmes', 'programme_memberships'),
            ('rotation_type_id', 'rotation_types', 'rotations')):
        selected = scope.get(key)
        if not selected:
            continue
        definition = data.get(definitions, {}).get(selected)
        if not definition or not definition.get('active', True):
            return []
        result = []
        index = data.get('_scope_membership_index')
        for member in index.get((key, person_id, selected), []) if index is not None else person_rows(data, memberships, person_id):
            if member['person_id'] != person_id or member.get(key) != selected:
                continue
            parents = [definition]
            if key == 'rotation_type_id':
                cohort = data.get('cohorts', {}).get(member.get('cohort_id'))
                if cohort is None:
                    continue
                parents.append(cohort)
                if cohort.get('programme_id'):
                    parents.append(data.get('programmes', {}).get(cohort['programme_id'], {'active': False}))
            if any(not parent.get('active', True) for parent in parents):
                continue
            start = max([_midnight(member['starts_on'], zone)] +
                        [_midnight(parent['starts_on'], zone)
                         for parent in parents if parent.get('starts_on')])
            end = _midnight(member['ends_on'], zone)
            for parent in parents:
                if parent.get('ends_on'):
                    end = min(end, _midnight(parent['ends_on'], zone))
            result.extend((max(lo, start), min(hi, end)) for lo, hi in windows if overlaps(lo, hi, start, end))
        windows = result
    return windows


def _avail_people(data):
    if type(data) is EvaluationSnapshot:
        res = data.avail_people
        if res is None:
            res = data.avail_people = frozenset(r['person_id'] for r in data.get('availability') or ())
        return res
    return None


def _away_rot_people(data):
    if type(data) is EvaluationSnapshot:
        res = data.away_rot_people
        if res is None:
            res = data.away_rot_people = frozenset(
                r['person_id'] for r in data.get('rotations') or () if not r.get('department_available', True))
        return res
    return None


def rotation_block_rows(data, pid, a, b):
    away = _away_rot_people(data)
    if away is not None and pid not in away:
        return ()
    return tuple(r for r in person_rows(data, "rotations", pid)
                 if not r.get("department_available", True)
                 and within_dates(r, a, b, data["organisation"]["timezone"]))


def rotation_blocks(data, pid, a, b):
    away = _away_rot_people(data)
    if away is not None and pid not in away:
        return False
    return bool(rotation_block_rows(data, pid, a, b))


def unavailability_overlaps(data, pid, a, b):
    avail = _avail_people(data)
    if avail is not None and pid not in avail:
        return
    for row in person_rows(data, 'availability', pid):
        # Effective retirement is date-driven. Unresolved rows deliberately remain
        # here so they fail closed as unavailable until an operator resolves them.
        from .request_leave_provenance import effective_status
        if effective_status(row, a) == 'retired' or row.get('retracted'):
            continue
        start, end = aware(row['start']), aware(row['end'])
        if overlaps(a, b, start, end):
            yield row, max(a, start), min(b, end)


def available_for_coverage(data, pid, a, b, *, override_reason=None):
    cache = data.get('_coverage_availability_cache')
    key = pid, a, b
    if cache is not None and key in cache:
        facts = cache[key]
    else:
        rows = []
        for row in rotation_block_rows(data, pid, a, b):
            rows.append((('code', 'EXTERNAL_ROTATION'), ('record_id', row.get('id')),
                         ('starts_on', row.get('starts_on')), ('ends_on', row.get('ends_on'))))
        for row, _, _ in unavailability_overlaps(data, pid, a, b):
            rows.append((('code', 'UNAVAILABLE'), ('record_id', row['id']),
                         ('start', row['start']), ('end', row['end'])))
        facts = tuple(rows)
        if cache is not None:
            cache[key] = facts
    if not facts:
        return True
    if override_reason is None:
        return False
    from .assignment_override import availability_rows_overrideable, has_override_reason
    if not has_override_reason(override_reason):
        return False
    return availability_rows_overrideable(data, pid, a, b, require_match=False)


ROTATION_LEAVE_KINDS = frozenset({
    'leave', 'recorded_leave', 'approved_leave', 'actual_absence', 'external_commitment', 'off_duty',
})


def rotation_leave_findings(data, *, people=None):
    """The same dated rotation/leave rule for timeline previews, writes and rota checks."""
    zone = data['organisation']['timezone']
    away = defaultdict(list)
    if people is not None and 'rotation_leave_availability' not in data and '_person_rows' in data:
        for pid in people:
            for row in person_rows(data, 'availability', pid):
                if not row.get('retracted') and row.get('kind') in ROTATION_LEAVE_KINDS:
                    from .request_leave_provenance import effective_status
                    if effective_status(row) == 'retired':
                        continue
                    away[pid].append(row)
        rotations = [row for pid in people for row in person_rows(data, 'rotations', pid)]
    else:
        for row in data.get('rotation_leave_availability', data.get('availability', [])):
            if row.get('retracted') or row.get('kind') not in ROTATION_LEAVE_KINDS:
                continue
            from .request_leave_provenance import effective_status
            if effective_status(row) == 'retired':
                continue
            if people is not None and row['person_id'] not in people:
                continue
            away[row['person_id']].append(row)
        rotations = data.get('rotations', [])
    if not away:
        return []
    workspace = data.get('workspace')
    window = ([parse_date(str(workspace[key])) for key in ('starts_on', 'ends_on')]
              if workspace else None)
    findings = []
    for rotation in rotations:
        absences = away.get(rotation['person_id'], [])
        if not absences:
            continue
        typ = data.get('rotation_types', {}).get(rotation.get('rotation_type_id'))
        if typ is None:
            continue
        policy = typ.get('leave_policy', 'not_allowed')
        if policy == 'allowed':
            continue
        first, last = (parse_date(str(rotation[key])) for key in ('starts_on', 'ends_on'))
        if window is not None:
            first, last = max(first, window[0]), min(last, window[1])
        if last <= first:
            continue
        a, b = local_midnight(first, zone), local_midnight(last, zone)
        for absence in absences:
            start, end = max(a, aware(absence['start'])), min(b, aware(absence['end']))
            if end <= start:
                continue
            approval = policy == 'needs_approval'
            detail = {'rotation_id': rotation.get('id'), 'rotation_type_id': rotation.get('rotation_type_id'),
                      'leave_policy': policy,
                      'request_id' if absence['kind'] == 'leave' else 'availability_id': absence.get('id')}
            findings.append({'code': 'ROTATION_LEAVE_NEEDS_APPROVAL' if approval else 'ROTATION_LEAVE_NOT_ALLOWED',
                'message': ('Leave or time away during this rotation requires approval.' if approval
                            else 'Leave or time away is not allowed during this rotation.'),
                'severity': 'warning' if approval else 'error', 'shift_id': None,
                'person_id': rotation['person_id'], 'start': start.isoformat(), 'end': end.isoformat(),
                'rule_id': None, 'rule_version': None, 'remediation_type': 'override',
                'detail': detail, 'outside_rota': False})
    return materialize_finding_keys(findings)


def approved_exceptions(data, policy, person_id):
    """The approved exceptions of one person to this revision of a rule, whatever their dates."""
    if safety_rule(policy['definition']) or not policy["definition"].get("exception_allowed"):
        return
    for exc in data["exceptions"]:
        if (exc["status"] == "approved" and exc["policy_id"] == policy["id"]
                and exc["policy_revision"] == policy["revision"] and exc["person_id"] == person_id):
            yield exc


def exception_for(data, policy, person_id, a, b):
    for exc in approved_exceptions(data, policy, person_id):
        if valid_dates(exc, a, b, data["organisation"]["timezone"]):
            return exc
    return None


def restricted_intervals(data, policy, start, end, person_id=None):
    # Derived event facts retain exact instants (including overnight/DST), through the ordinary restriction path.
    if interval := policy.get('_protected_interval'):
        a, b = max(aware(interval['start']), start), min(aware(interval['end']), end)
        return [(a, b)] if a < b else []
    zone = data["organisation"]["timezone"]
    rule = policy["definition"]["rule"]
    buffer_days = rule.get('leave_buffer_days')
    # Rule clocks are shared by every candidate; leave buffers still depend on that person's records.
    cache = data.get('_resolver_clock_cache', data.get('_scope_interval_cache')) if not buffer_days else None
    if cache is not None:
        key = ('restriction', zone, tuple(rule['weekdays']), rule['start_time'], rule['end_time'],
               policy.get('starts_on'), policy.get('ends_on'),
               start.astimezone(UTC), end.astimezone(UTC))
        if key in cache:
            return list(cache[key])
    tz = zone_info(zone)
    if buffer_days:
        avail_rows = person_rows(data, 'availability', person_id)
        leave_dates = [(aware(r['start']).astimezone(tz).date(),
                       (aware(r['end']) - timedelta(microseconds=1)).astimezone(tz).date())
                      for r in avail_rows
                      if r.get('leave_buffer', r.get('kind') in LEAVE_BUFFER_KINDS)]
        if not leave_dates:
            return []
    else:
        leave_dates = []
    first = start.astimezone(tz).date() - timedelta(days=1)
    last = end.astimezone(tz).date()
    found = []
    for n in range((last - first).days + 1):
        day = first + timedelta(days=n)
        if day.weekday() not in rule["weekdays"]:
            continue
        if buffer_days and not any(first_leave - timedelta(days=buffer_days) <= day <= last_leave + timedelta(days=buffer_days) for first_leave, last_leave in leave_dates):
            continue
        a = local_clock(day, rule["start_time"], zone)
        end_day = day + timedelta(days=1) if rule["end_time"] != "24:00" and rule["end_time"] <= rule["start_time"] else day
        b = local_clock(end_day, rule["end_time"], zone, end=True)
        if policy.get("starts_on"):
            a = max(a, _midnight(policy["starts_on"], zone))
        if policy.get("ends_on"):
            b = min(b, _midnight(policy["ends_on"], zone))
        if a < b and overlaps(a, b, start, end):
            found.append((max(a, start), min(b, end)))
    if cache is not None and len(cache) < _EVAL_CACHE_LIMIT:
        cache[key] = tuple(found)
    return found


def applicable_restriction_intervals(data, policy, pid, shift, a, b):
    """Restricted time where the complete scope holds, split at dated and clock boundaries."""
    interval_cache = data.get('_restriction_interval_cache')
    cache_key = (id(policy), pid, id(shift), a, b)
    if interval_cache is not None:
        cached = interval_cache.get(cache_key)
        if cached is not None:
            yield from cached[2]
            return
    if policy["status"] != "active":
        return
    pmeta = _policy_applies_meta(data, policy)
    if pmeta is not None:
        _, _, p_dept, named, p_start, p_end, has_outrank, scope, p_type_id, p_svc_set, _ = pmeta
    else:
        scope = policy['definition']['scope']
        named = named_people(scope)
        p_dept = policy['department_id']
        p_start = p_end = None
        has_outrank = bool(policy.get('_outrank_whole_window'))
        p_type_id = p_svc_set = None
    if named is not None and pid not in named:
        return
    if shift is not None and not ('_date_projection' in shift and shift['_date_projection']):
        if p_type_id and p_type_id != shift['assignment_type_id']:
            if interval_cache is not None and len(interval_cache) < _EVAL_CACHE_LIMIT:
                interval_cache[cache_key] = (policy, shift, ())
            return
        if p_svc_set is not None and p_svc_set.isdisjoint(shift['service_ids']):
            if interval_cache is not None and len(interval_cache) < _EVAL_CACHE_LIMIT:
                interval_cache[cache_key] = (policy, shift, ())
            return
        if setup_excludes(data, policy, shift):
            if interval_cache is not None and len(interval_cache) < _EVAL_CACHE_LIMIT:
                interval_cache[cache_key] = (policy, shift, ())
            return
    if shift is not None and type(data) is EvaluationSnapshot and a is not None and b is not None and a < b:
        zone = data['organisation']['timezone']
        if pmeta is not None:
            if (p_start is not None and not (p_start < b)) or (p_end is not None and not (a < p_end)) or ('active' in policy and not policy['active']) or type_department(data, shift) != p_dept:
                if interval_cache is not None and len(interval_cache) < _EVAL_CACHE_LIMIT:
                    interval_cache[cache_key] = (policy, shift, ())
                return
        elif not within_dates(policy, a, b, zone) or type_department(data, shift) != p_dept:
            if interval_cache is not None and len(interval_cache) < _EVAL_CACHE_LIMIT:
                interval_cache[cache_key] = (policy, shift, ())
            return
        if not _clock_all_day(scope):
            pmeta = data.policy_meta.get(('rclock', id(scope)))
            if pmeta is None or pmeta[0] is not scope:
                clock = {k: scope[k] for k in _CLOCK_KEYS if k in scope}
                wds = clock.get('weekdays', _ALL_WEEKDAYS)
                if wds is not None:
                    ckey = (tuple(wds), clock.get('start_time', '00:00'), clock.get('end_time', '24:00'))
                    clock_dict = data.clock_matches.setdefault(ckey, {})
                else:
                    clock_dict = None
                any_time_scope = {k: v for k, v in scope.items() if k not in _CLOCK_KEYS}
                pmeta = (scope, clock, clock_dict, any_time_scope)
                if len(data.policy_meta) < _EVAL_CACHE_LIMIT:
                    data.policy_meta[('rclock', id(scope))] = pmeta
            _, clock, clock_dict, any_time_scope = pmeta
            if clock_dict is not None:
                c_ans = clock_dict.get((a, b))
                if c_ans is None:
                    c_ans = bool(scope_intervals(data, clock, None, a, b))
                    if len(clock_dict) < _SCOPE_CACHE_LIMIT:
                        clock_dict[(a, b)] = c_ans
                if not c_ans:
                    if interval_cache is not None and len(interval_cache) < _EVAL_CACHE_LIMIT:
                        interval_cache[cache_key] = (policy, shift, ())
                    return
            if _snapshot_scope_answer(data, any_time_scope, pid, shift, a, b) is False:
                if interval_cache is not None and len(interval_cache) < _EVAL_CACHE_LIMIT:
                    interval_cache[cache_key] = (policy, shift, ())
                return
        else:
            snap_ans = _snapshot_scope_answer(data, scope, pid, shift, a, b)
            if snap_ans is False:
                if interval_cache is not None and len(interval_cache) < _EVAL_CACHE_LIMIT:
                    interval_cache[cache_key] = (policy, shift, ())
                return
            if (snap_ans is True and every_day_all_day(scope)
                    and not policy.get('_outrank_whole_window') and not policy.get('_protected_interval')):
                p_start = _midnight(policy['starts_on'], zone) if policy.get('starts_on') else None
                p_end = _midnight(policy['ends_on'], zone) if policy.get('ends_on') else None
                if not (p_start and a < p_start < b) and not (p_end and a < p_end < b):
                    found = list(restricted_intervals(data, policy, a, b, pid))
                    if interval_cache is not None and len(interval_cache) < _EVAL_CACHE_LIMIT:
                        interval_cache[cache_key] = (policy, shift, tuple(found))
                    yield from found
                    return
    tree = scope_tree(scope)
    dated = has_dated_person_lines(tree)
    scope_data = safety_scope_inputs(data, scope)
    points = set(change_points(scope_data, pid, a, b)) if (
        dated or category_scope_ids(scope)
        or scope.get('programme_id') or scope.get('rotation_type_id')) else set()
    zone = data['organisation']['timezone']
    points.update(_midnight(source[field], zone) for source in [policy, *(selector_sources(data['policies'], tree, data.get('_line_index_cache')) if tree else [])]
                  for field in ('starts_on', 'ends_on') if source.get(field))
    if (tree and not dated and not any(a < t < b for t in points)
            and not conditions_match(scope_data, tree, pid, shift, a, b)):
        if interval_cache is not None and len(interval_cache) < _EVAL_CACHE_LIMIT:
            interval_cache[cache_key] = (policy, shift, ())
        return  # A selector can change at its source's effective-date boundary.
    r_intervals = restricted_intervals(data, policy, a, b, pid)
    if not r_intervals:
        if interval_cache is not None and len(interval_cache) < _EVAL_CACHE_LIMIT:
            interval_cache[cache_key] = (policy, shift, ())
        return
    found = []
    for lo, hi in r_intervals:
        intervals = []
        for x, y in scope_intervals(data, scope, pid, lo, hi):
            cuts = sorted({x, y} | {t for t in points if x < t < y})
            intervals.extend((c, d) for c, d in zip(cuts, cuts[1:])
                             if policy_applies(data, policy, pid, shift, c, d))
        # Unrelated dated facts and overlapping membership rows must not multiply one restriction breach.
        merged = []
        for x, y in sorted(intervals):
            if merged and x <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], y))
            else:
                merged.append((x, y))
        found.extend(merged)
    if interval_cache is not None and len(interval_cache) < _EVAL_CACHE_LIMIT:
        interval_cache[cache_key] = (policy, shift, tuple(found))
    yield from found


def blocking_restrictions(data, pid, shift, a, b, *, policies=None):
    policies = data['policies'] if policies is None else policies
    cache = data.get('_restriction_index_cache')
    if cache is None and data.get('_line_index_cache') is not None:
        cache = data['_line_index_cache'].setdefault('blocking_restrictions', {})
    if cache is not None:
        entry = cache.get(id(policies))
        if entry is None or entry[0] is not policies or entry[1] != len(policies):
            everyone, people, restrictions = [], defaultdict(list), []
            for n, policy in enumerate(policies):
                if (policy['status'] != 'active' or not policy.get('active', True)
                        or policy['definition']['rule']['kind'] != 'restriction'
                        or policy['definition']['severity'] != 'mandatory'):
                    continue
                restrictions.append(policy)
                named = named_people(policy['definition']['scope'])
                if named is None:
                    everyone.append((n, policy))
                else:
                    for person in named:
                        people[person].append((n, policy))
            entry = cache[id(policies)] = (policies, len(policies), everyone, people, {}, restrictions, {})
        if not entry[5]:
            return
        if pid not in entry[4]:
            entry[4][pid] = [policy for _, policy in sorted(entry[2] + entry[3].get(pid, []))]
        policies = entry[4][pid]
        if not policies:
            return
        if shift is not None and not shift.get('_date_projection'):
            key = (id(shift), a, b)
            selected = entry[6].get(key)
            if selected is None or selected[0] is not shift:
                department = type_department(data, shift)
                zone = data['organisation']['timezone']
                selected = (shift, {id(policy) for policy in entry[5]
                                   if department is not None and policy['department_id'] == department
                                   and within_dates(policy, a, b, zone)
                                   and session_matches(data, policy['definition']['scope'], shift)
                                   and (policy['definition']['rule'].get('leave_buffer_days')
                                        or restricted_intervals(data, policy, a, b))
                                   and (every_day_all_day(sel := policy_session_scope(data, policy))
                                        or scope_intervals(data, sel, None, a, b))})
                if len(entry[6]) < _EVAL_CACHE_LIMIT:
                    entry[6][key] = selected
            policies = [policy for policy in policies if id(policy) in selected[1]]
    for policy in policies:
        if (policy["definition"]["rule"]["kind"] == "restriction"
                and policy["definition"]["severity"] == "mandatory"
                and any(not exception_for(data, policy, pid, x, y)
                        for x, y in applicable_restriction_intervals(data, policy, pid, shift, a, b))):
            yield policy


def restriction_blocks(data, pid, shift, a, b):
    return next(blocking_restrictions(data, pid, shift, a, b), None) is not None


def distinct_matches(seats, check=lambda: None):
    """Maximum matching as person to seat over the given eligible incidences."""
    matched = {}

    def assign(seat, seen):
        check()
        for person in seats[seat]:
            if person in seen:
                continue
            seen.add(person)
            if person not in matched or assign(matched[person], seen):
                matched[person] = seat
                return True
        return False

    for seat in seats:
        assign(seat, set())
    return matched


def matching_size(seats: list[str], capabilities: dict[str, set[str]]) -> int:
    """Bipartite matching: one distinct person per requested capability seat."""
    people = {cap: [pid for pid, caps in capabilities.items() if cap in caps] for cap in set(seats)}
    return len(distinct_matches({i: people[cap] for i, cap in enumerate(seats)}))


def counting_policy(policy):
    """Validity selects focal duties, never the work in a run or an independent counting window."""
    if policy['definition'].get('rule', {}).get('kind') in VALIDITY_FOCAL_ONLY_KINDS:
        return {**policy, 'starts_on': None, 'ends_on': None}
    return policy  # A block_quota's dates still define its counting block.


def counted_scope(policy):
    """Which work a limit counts. Only where one limit replaces another is it more than the duties the limit applies to."""
    return policy.get('_counted_scope', policy['definition']['scope'])


class Deciding(list):
    """The rows of the hours at which a limit gives the number. `others`: those of the numbers before and after it, where the
    number of the last work of a period counts all of it (`counted_in`). `alone`: the duties that this one counts by itself.
    `through`: beside others, all of each duty with such hours. A night holds its line also in the week without any of them."""
    others, alone, through = None, frozenset(), ()


def _cached_without_level(data, scope):
    cache = data.get('_line_index_cache')
    if cache is None:
        return without_level(scope)
    known = cache.setdefault('without_level', {})
    entry = known.get(id(scope))
    if entry is None or entry[0] is not scope:
        entry = (scope, without_level(scope))
        if len(known) < _EVAL_CACHE_LIMIT:
            known[id(scope)] = entry
    return entry[1]


def _hours_of_entry(data, policy, cache):
    """Per-policy metadata and answer tables for `_hours_of` and `deciding`."""
    policies = data.get('policies', ())
    entry = cache.get(('own_hours', id(policy)))
    if entry is not None and entry[0] is policy and entry[1] is policies and entry[2] == len(policies):
        return entry
    _, rest, clock, by, _, _, named_set, _ = _own_hours_meta(data, policy)

    def for_everybody(rule):
        sc = rule['definition']['scope']
        return person_free(unreplaced(sc)) and all(map(for_everybody, replacing_rules(data, sc)))

    everybody = for_everybody(policy)
    asked = None if everybody else asked_of_people(data, policy)

    can_setup = False
    of_duty = False
    of_person = not everybody
    edges = ()
    if clock is None and data.get('_person_dates_cache') is not None:
        zone = data['organisation']['timezone']
        line_cache = data.get('_line_index_cache')
        stack, seen, edge_set, ok = [policy], set(), set(), True
        while stack:
            r = stack.pop()
            if id(r) in seen:
                continue
            seen.add(id(r))
            _, r_rest, r_clock, r_by, _, _, _, _ = _own_hours_meta(data, r)
            if r_clock is not None:
                ok = False
                break
            asks = asks_only(data, r_rest)
            if asks is None:
                ok = False
                break
            of_person = of_person or asks[0]
            of_duty = of_duty or asks[1]
            for src in (r, *selector_sources(policies, r_rest.get('conditions'), line_cache)):
                for field in ('starts_on', 'ends_on'):
                    if src.get(field):
                        edge_set.add(local_midnight(str(src[field]), zone))
            stack.extend(r_by)
        if ok:
            can_setup = True
            edges = tuple(sorted(edge_set))

    entry = (policy, policies, len(policies), everybody, {}, asked, {}, {},
             named_set, rest, can_setup, of_person, of_duty, edges, {}, {})
    cache['own_hours', id(policy)] = entry
    return entry


def _deciding_entries_meta(data, entries, cache):
    """Group `entries` by static shift setup once per immutable entry sequence for `deciding`."""
    if not entries:
        return None
    can_cache = cache is not None and type(data) is EvaluationSnapshot and bool(data.get('_policy_applies_kinds'))
    if can_cache:
        ecache = cache.get('deciding_entries_meta')
        if ecache is None:
            ecache = cache['deciding_entries_meta'] = {}
        hit = ecache.get(id(entries))
        if (hit is not None and hit[0] is entries and hit[1] == len(entries)
                and hit[2] is entries[0] and hit[3] is entries[-1]):
            return hit[4]
    is_snap = type(data) is EvaluationSnapshot
    session_kinds = data.session_kinds if is_snap else None
    by_setup = {}
    row_setups = []
    min_a = entries[0][2]
    max_b = entries[0][3]
    has_ot = False
    for row in entries:
        shift, participant, a, b = row[0], row[1], row[2], row[3]
        if a >= b or COUNTED in shift or shift.get('_date_projection'):
            meta = None
            break
        if a < min_a:
            min_a = a
        if b > max_b:
            max_b = b
        if participant.get('overtime', False):
            has_ot = True
        if session_kinds is not None:
            sk = session_kinds.get(id(shift))
            if sk is not None and sk[0] is shift:
                setup = sk[1]
            else:
                setup = (shift['assignment_type_id'], tuple(shift['service_ids']), shift.get('location_id'))
                if len(session_kinds) < _SCOPE_CACHE_LIMIT:
                    session_kinds[id(shift)] = (shift, setup)
        else:
            setup = (shift['assignment_type_id'], tuple(shift['service_ids']), shift.get('location_id'))
        row_setups.append(setup)
        grp = by_setup.get(setup)
        if grp is None:
            by_setup[setup] = [row]
        else:
            grp.append(row)
    else:
        setup_items = tuple(
            (setup, rows[0][0], rows[0][2], rows[0][3], rows, frozenset(r[0]['id'] for r in rows))
            for setup, rows in by_setup.items()
        )
        meta = (min_a, max_b, has_ot, setup_items, tuple(row_setups))
    if can_cache and len(ecache) < _EVAL_CACHE_LIMIT:
        ecache[id(entries)] = (entries, len(entries), entries[0], entries[-1], meta)
    return meta


def _alone_scope_meta(data, alone, cache):
    """Static metadata for `own.alone` scope checks inside `deciding`."""
    policies = data.get('policies', ())
    key = ('alone_meta', id(alone))
    if cache is not None:
        hit = cache.get(key)
        if hit is not None and hit[0] is alone and hit[1] is policies and hit[2] == len(policies):
            return hit[3]
    asks = asks_only(data, alone) if data.get('_person_dates_cache') is not None else None
    if asks is not None:
        zone = data['organisation']['timezone']
        line_cache = data.get('_line_index_cache')
        edges = tuple(sorted({
            local_midnight(str(src[field]), zone)
            for src in selector_sources(policies, alone.get('conditions'), line_cache)
            for field in ('starts_on', 'ends_on') if src.get(field)
        }))
        res = (asks[0], asks[1], edges)
    else:
        res = None
    if cache is not None and len(cache) < _EVAL_CACHE_LIMIT:
        cache[key] = (alone, policies, len(policies), res)
    return res


def deciding(data, policy, pid, entries, *placed, beside=False, _entries_meta=None):
    """Where one limit replaces another: the hours of duties at which this one gives the number (`own_hours`), as rows like
    `entries`. Otherwise None. They can lie in another rota or department, and in work outside, of which no clinic, place
    or duty type is known (`placed`: what follows the times in such a row)."""
    if '_counted_scope' not in policy:
        return None
    rule, own = policy['definition']['rule'], Deciding()
    orig_entries = entries
    entries = week_parts(data, policy, entries)
    if entries is not orig_entries:
        _entries_meta = None
    whole = rule['kind'] == 'max_consecutive_days'  # the last day of a run is decided by its duties, not by its hours
    include_ot = rule.get('include_overtime', True)
    hb_policy = policy if '_throughout' in policy else policy.get('_hours_by', policy)
    cache = data.get('_policy_applies_cache')
    entry = _hours_of_entry(data, hb_policy, cache) if cache is not None else None
    named_set = entry[8] if entry is not None else None
    if _entries_meta is None and entries and entry is not None and entry[10]:
        _entries_meta = _deciding_entries_meta(data, entries, cache)
    if entries and (named_set is None or pid in named_set):
        if entry is not None and entry[10]:
            # Fast setup- and interval-keyed path: clock-free rules whose applicability is constant
            # between person change points and rule/source date edges return either [(a, b)] or [].
            (_, _, _, everybody, answers, asked, facts, kinds,
             _, rest, _, of_person, of_duty, edges, bool_answers, setup_ok) = entry
            changes = _all_change_points(data, pid) if of_person else ()
            each = bool(data.get('_policy_applies_people'))
            kinds_on = each or bool(data.get('_policy_applies_kinds'))
            used_grouped = False
            if _entries_meta is not None and (include_ot or not _entries_meta[2]):
                min_a, max_b, _, setup_items, row_setups = _entries_meta
                e_idx = bisect_right(edges, min_a) if edges else 0
                edge_span_ok = not edges or bisect_left(edges, max_b) <= e_idx
                if edge_span_ok:
                    if not of_person or everybody:
                        who, span_ok = None, True
                    else:
                        c_idx = bisect_right(changes, min_a) if changes else 0
                        span_ok = not changes or bisect_left(changes, max_b) <= c_idx
                        if span_ok:
                            if asked is not None and kinds_on:
                                fk = (pid, c_idx)
                                who = facts.get(fk)
                                if who is None:
                                    held = tuple(PERSON_FACTS[line['field']](data, pid, line, min_a, max_b) for line in asked)
                                    who = facts[fk] = kinds.setdefault(held, len(kinds))
                            else:
                                who = ('p', pid, c_idx)
                    if span_ok:
                        used_grouped = True
                        if not of_duty:
                            bkey = (who, None, e_idx)
                            ans = bool_answers.get(bkey)
                            if ans is None:
                                _, s_shift, s_a, s_b, _, _ = setup_items[0]
                                ans = bool(own_hours(data, hb_policy, pid, s_shift, s_a, s_b, whole=whole))
                                if len(bool_answers) < _EVAL_CACHE_LIMIT:
                                    bool_answers[bkey] = ans
                            if ans:
                                own.extend(entries)
                        else:
                            matched_rows_list = None
                            matched_setups = None
                            matched_count = 0
                            for setup, s_shift, s_a, s_b, s_rows, _ in setup_items:
                                ok = setup_ok.get(setup)
                                if ok is None:
                                    ok = setup_ok[setup] = session_matches(data, rest, s_shift)
                                if not ok:
                                    continue
                                bkey = (who, setup, e_idx)
                                ans = bool_answers.get(bkey)
                                if ans is None:
                                    ans = bool(own_hours(data, hb_policy, pid, s_shift, s_a, s_b, whole=whole))
                                    if len(bool_answers) < _EVAL_CACHE_LIMIT:
                                        bool_answers[bkey] = ans
                                if ans:
                                    matched_count += 1
                                    if matched_count == 1:
                                        matched_rows_list = s_rows
                                        first_setup = setup
                                    elif matched_count == 2:
                                        matched_setups = {first_setup, setup}
                                    else:
                                        matched_setups.add(setup)
                            if matched_count == 1:
                                own.extend(matched_rows_list)
                            elif matched_count == len(setup_items):
                                own.extend(entries)
                            elif matched_count > 1:
                                own.extend(row for row, s in zip(entries, row_setups, strict=False) if s in matched_setups)
            if not used_grouped:
                is_snap = type(data) is EvaluationSnapshot
                session_kinds = data.session_kinds if is_snap else None
                for row in entries:
                    shift, participant, a, b = row[0], row[1], row[2], row[3]
                    if not include_ot and participant.get('overtime', False):
                        continue
                    if a < b and COUNTED not in shift and not shift.get('_date_projection'):
                        if edges:
                            e_idx = bisect_right(edges, a)
                            edge_ok = bisect_left(edges, b) <= e_idx
                        else:
                            e_idx, edge_ok = 0, True
                        if edge_ok:
                            if of_duty:
                                if session_kinds is not None:
                                    sk = session_kinds.get(id(shift))
                                    if sk is not None and sk[0] is shift:
                                        setup = sk[1]
                                    else:
                                        setup = (shift['assignment_type_id'], tuple(shift['service_ids']), shift.get('location_id'))
                                        if len(session_kinds) < _SCOPE_CACHE_LIMIT:
                                            session_kinds[id(shift)] = (shift, setup)
                                else:
                                    setup = (shift['assignment_type_id'], tuple(shift['service_ids']), shift.get('location_id'))
                                ok = setup_ok.get(setup)
                                if ok is None:
                                    ok = setup_ok[setup] = session_matches(data, rest, shift)
                                if not ok:
                                    continue
                            else:
                                setup = None
                            if not of_person or everybody:
                                who, stretch_ok = None, True
                            else:
                                if changes:
                                    c_idx = bisect_right(changes, a)
                                    stretch_ok = bisect_left(changes, b) <= c_idx
                                else:
                                    c_idx, stretch_ok = 0, True
                                if stretch_ok:
                                    if asked is not None and kinds_on:
                                        fk = (pid, c_idx)
                                        who = facts.get(fk)
                                        if who is None:
                                            held = tuple(PERSON_FACTS[line['field']](data, pid, line, a, b) for line in asked)
                                            who = facts[fk] = kinds.setdefault(held, len(kinds))
                                    else:
                                        who = ('p', pid, c_idx)
                            if stretch_ok:
                                bkey = (who, setup, e_idx)
                                ans = bool_answers.get(bkey)
                                if ans is None:
                                    res = own_hours(data, hb_policy, pid, shift, a, b, whole=whole)
                                    ans = bool(res)
                                    if len(bool_answers) < _EVAL_CACHE_LIMIT:
                                        bool_answers[bkey] = ans
                                if ans:
                                    own.append(row)
                                continue
                    hrs = _hours_of(data, policy, pid, shift, a, b, whole)
                    if hrs:
                        if len(hrs) == 1 and hrs[0] == (a, b):
                            own.append(row)
                        else:
                            rest_row = row[4:]
                            for lo, hi in hrs:
                                own.append((shift, participant, lo, hi, *rest_row))
        else:
            for row in entries:
                shift, participant, a, b = row[0], row[1], row[2], row[3]
                if include_ot or not participant.get('overtime', False):
                    hrs = _hours_of(data, policy, pid, shift, a, b, whole)
                    if hrs:
                        if len(hrs) == 1 and hrs[0] == (a, b):
                            own.append(row)
                        else:
                            rest_row = row[4:]
                            for lo, hi in hrs:
                                own.append((shift, participant, lo, hi, *rest_row))
    outside = []
    avail = data.get('availability')
    if avail:
        avail_pids = _avail_people(data)
        if avail_pids is None or pid in avail_pids:
            for r in person_rows(data, 'availability', pid):
                if r['person_id'] == pid and r['kind'] == 'external_commitment':
                    known = {'id': 'external:' + r['id'], 'location_id': None, 'service_ids': [], 'assignment_type_id': None, 'start': r['start'], 'end': r['end']}
                    oa, ob = aware(r['start']), aware(r['end'])
                    ext_row = (known, {'person_id': pid, 'overtime': False, 'start': r['start']}, oa, ob, *placed)
                    outside.append(ext_row)
                    if named_set is None or pid in named_set:
                        for lo, hi in own_hours(data, policy, pid, known, oa, ob, whole=whole):
                            own.append((known, ext_row[1], lo, hi, *placed))
    if not beside and ('_others' in policy or '_beside' in policy):
        own.others = [row for other in numbers_beside(data, policy, pid)
                      for row in deciding(data, other, pid, entries, *placed, beside=True, _entries_meta=_entries_meta)]
        held = {row[0]['id'] for row in own}
        own.through = ([row for row in (*entries, *outside) if row[0]['id'] in held] if outside
                       else [row for row in entries if row[0]['id'] in held]) if held else []
        if '_own_scope' in policy:
            alone = policy['_own_scope'] if policy['definition'].get('severity') != 'mandatory' else _cached_without_level(data, policy['_own_scope'])  # as `workload_matches`
            alone_set = set()
            alone_fast = False
            if _entries_meta is not None:
                ameta = _alone_scope_meta(data, alone, cache)
                if ameta is not None:
                    a_of_person, a_of_duty, a_edges = ameta
                    min_a, max_b, _, setup_items, _ = _entries_meta
                    e_ok = not a_edges or bisect_left(a_edges, max_b) <= bisect_right(a_edges, min_a)
                    if e_ok:
                        if a_of_person:
                            a_changes = _all_change_points(data, pid)
                            p_ok = not a_changes or bisect_left(a_changes, max_b) <= bisect_right(a_changes, min_a)
                        else:
                            p_ok = True
                        if p_ok:
                            alone_fast = True
                            if not a_of_duty:
                                _, s_shift, s_a, s_b, _, _ = setup_items[0]
                                if scope_applies(data, alone, pid, s_shift, s_a, s_b):
                                    for _, _, _, _, _, s_ids in setup_items:
                                        alone_set.update(s_ids)
                            else:
                                for _, s_shift, s_a, s_b, _, s_ids in setup_items:
                                    if scope_applies(data, alone, pid, s_shift, s_a, s_b):
                                        alone_set.update(s_ids)
            if not alone_fast:
                for row in entries:
                    shift = row[0]
                    if COUNTED in shift:
                        sa, sb = shift[COUNTED][1:]
                    else:
                        sa, sb = row[2], row[3]
                    if scope_applies(data, alone, pid, shift, sa, sb):
                        alone_set.add(shift['id'])
            for known, _, sa, sb, *_ in outside:
                if scope_applies(data, alone, pid, None, sa, sb):
                    alone_set.add(known['id'])
            own.alone = alone_set
    return own


def _hours_of(data, policy, pid, shift, a, b, whole=False, rotation_at=None):
    """`own_hours`, kept where `policy_applies` keeps its answers: one for everybody when neither this limit nor one that
    replaces it looks at the person, otherwise one for all of whom the same is recorded, as far as they look (`PERSON_FACTS`)."""
    if '_throughout' not in policy:
        policy = policy.get('_hours_by', policy)
    cache = data.get('_policy_applies_cache')
    if cache is None:
        return own_hours(data, policy, pid, shift, a, b, whole=whole, rotation_at=rotation_at)
    (_, _, _, everybody, answers, asked, facts, kinds,
     named_set, rest, can_setup, of_person, of_duty, edges, bool_answers, setup_ok) = _hours_of_entry(data, policy, cache)
    if named_set is not None and pid not in named_set:
        return []
    each = data.get('_policy_applies_people')
    if can_setup and rotation_at is None and a < b and COUNTED not in shift and not shift.get('_date_projection'):
        e_idx = bisect_right(edges, a) if edges else 0
        if not edges or bisect_left(edges, b) <= e_idx:
            if of_duty:
                if type(data) is EvaluationSnapshot:
                    sk = data.session_kinds.get(id(shift))
                    if sk is not None and sk[0] is shift:
                        setup = sk[1]
                    else:
                        setup = (shift['assignment_type_id'], tuple(shift['service_ids']), shift.get('location_id'))
                        if len(data.session_kinds) < _SCOPE_CACHE_LIMIT:
                            data.session_kinds[id(shift)] = (shift, setup)
                else:
                    setup = (shift['assignment_type_id'], tuple(shift['service_ids']), shift.get('location_id'))
                ok = setup_ok.get(setup)
                if ok is None:
                    ok = setup_ok[setup] = session_matches(data, rest, shift)
                if not ok:
                    return []
            else:
                setup = None
            if not of_person or everybody:
                who, stretch_ok = None, True
            else:
                changes = _all_change_points(data, pid)
                c_idx = bisect_right(changes, a) if changes else 0
                stretch_ok = not changes or bisect_left(changes, b) <= c_idx
                if stretch_ok:
                    if asked is not None and (each or data.get('_policy_applies_kinds')):
                        fk = (pid, c_idx)
                        who = facts.get(fk)
                        if who is None:
                            held = tuple(PERSON_FACTS[line['field']](data, pid, line, a, b) for line in asked)
                            who = facts[fk] = kinds.setdefault(held, len(kinds))
                    else:
                        who = ('p', pid, c_idx)
            if stretch_ok:
                bkey = (who, setup, e_idx)
                ans = bool_answers.get(bkey)
                if ans is None:
                    res = own_hours(data, policy, pid, shift, a, b, whole=whole, rotation_at=None)
                    ans = bool(res)
                    if len(bool_answers) < _EVAL_CACHE_LIMIT:
                        bool_answers[bkey] = ans
                    return res
                return [(a, b)] if ans else []
    if everybody:
        who = None
    elif asked is None or not (each or data.get('_policy_applies_kinds')) or (
            stretch := unchanged_stretch(data, pid, *(shift[COUNTED][1:] if COUNTED in shift else (a, b)))) is None:
        # A condition without a short answer, or a change of this person inside the duty: nobody else's answer is this one.
        if not each:
            return own_hours(data, policy, pid, shift, a, b, whole=whole, rotation_at=rotation_at)
        who = pid
    else:
        if (pid, stretch) not in facts:
            held = tuple(PERSON_FACTS[line['field']](data, pid, line, a, b) for line in asked)
            facts[pid, stretch] = kinds.setdefault(held, len(kinds))
        who = facts[pid, stretch]
    key = shift['id'], a, b, who, whole, rotation_at
    if key not in answers:
        answers[key] = own_hours(data, policy, pid, shift, a, b, whole=whole, rotation_at=rotation_at)
    return answers[key]


def begins_in(row, a, b):
    """Whether the duty of this row, or of its part, begins in the window."""
    return a <= aware(row[1]['start']) < b


def workload_matches(data, policy, person_id, shift, a, b):
    """Known person scope selects institutional work without filtering out other departments."""
    # Greedy trials change participants, while these dated scope facts stay fixed for the run.
    original_shift = shift
    scope_a, scope_b = a, b
    if shift is not None and COUNTED in shift:
        _, scope_a, scope_b = shift[COUNTED]
    cache = data.get('_workload_matches_cache')

    def counts():
        # A must counts all work of its line in the window or run it is in force for, also where its strength has changed.
        scope = counted_scope(policy)
        return without_level(scope) if policy['definition'].get('severity') == 'mandatory' else scope

    if cache is not None:
        entry = cache.get(id(policy))
        if entry is None or entry[0] is not policy:
            scope = counts()
            universal = is_universal_scope(scope)
            if universal:
                counted = counting_policy(policy)
                zone = data['organisation']['timezone']
                active_ok = counted.get('active', True)
                starts_dt = _midnight(counted['starts_on'], zone) if counted.get('starts_on') else None
                ends_dt = _midnight(counted['ends_on'], zone) if counted.get('ends_on') else None
                entry = cache[id(policy)] = (policy, True, None, True, active_ok, starts_dt, ends_dt, zone, scope)
            else:
                counted = counting_policy(policy)
                zone = data['organisation']['timezone']
                c_active = counted.get('active', True)
                c_starts = _midnight(counted['starts_on'], zone) if counted.get('starts_on') else None
                c_ends = _midnight(counted['ends_on'], zone) if counted.get('ends_on') else None
                has_outrank = bool(policy.get('_outrank_whole_window'))
                entry = cache[id(policy)] = (policy, person_free(scope), {}, False, c_active, c_starts, c_ends, zone, scope, counted, has_outrank)
        scope = entry[8]
        if entry[3]:
            if not entry[4]:
                return False
            if entry[7] == data['organisation']['timezone']:
                starts_dt, ends_dt = entry[5], entry[6]
                if starts_dt is None and ends_dt is None:
                    return a < b
                if starts_dt is not None and not (starts_dt < b):
                    return False
                if ends_dt is not None and not (a < ends_dt):
                    return False
                lo = starts_dt if starts_dt is not None and starts_dt > a else a
                hi = ends_dt if ends_dt is not None and ends_dt < b else b
                return lo < hi
        else:
            key = (None if entry[1] else person_id, id(shift), a, b)
            cached = entry[2].get(key)
            if cached is not None and cached[0] is shift:
                return cached[1]
    else:
        scope = counts()
    counted = counting_policy(policy)
    rule = counted.get('definition', {}).get('rule')
    zone = data['organisation']['timezone']
    lo = max(a, _midnight(counted['starts_on'], zone)) if counted.get('starts_on') else a
    hi = min(b, _midnight(counted['ends_on'], zone)) if counted.get('ends_on') else b
    if policy.get('_outrank_whole_window') and shift is not None and isinstance(rule, dict):
        window = outrank_window(data, rule, lo, hi)
        if window is not None:
            shift = {**shift, '_outrank_window': window}
    scope_matches = scope_matches_throughout if isinstance(rule, dict) and rule.get('kind') == 'min_rest' else scope_applies
    matched = within_dates(counted, a, b, zone) and lo < hi and scope_matches(data, scope, person_id, shift, scope_a, scope_b)
    if cache is not None and not entry[3]:
        entry[2][key] = (original_shift, matched)
    return matched


def workload_windows(a, b, rule, zone, week_start=DEFAULT_WEEK_START):
    """Canonical limit windows contributed by one reserved duty."""
    ws = DEFAULT_WEEK_START if week_start is None else week_start
    return _workload_windows(
        aware(a), aware(b), rule['window'], rule.get('window_days'), zone, ws,
    )


def gives_number(rule, decide, a, b):
    """Whether a limit holds in this period: where one limit replaces another, only with hours of its own there (`deciding`;
    a number of duties: of one that begins there)."""
    return decide is None or bool(deciding_in(rule, decide, a, b) or deciding_in(rule, decide.through, a, b))


def counted_in(rule, decide, rows, a, b):
    """Which of these rows of work a limit counts in this period: none without hours of its own there (`gives_number`),
    otherwise all of them. Of numbers one after the other, all that have a number where the last work is its own, else its own."""
    if decide is None:
        return rows
    if not (own := deciding_in(rule, decide, a, b)):
        return its_work(decide, rows, (), ()) if deciding_in(rule, decide.through, a, b) else []
    if decide.others is None:
        return rows
    others = deciding_in(rule, decide.others, a, b)
    last = max(own_end(rule, row, b) for row in own) >= max((own_end(rule, row, b) for row in others), default=a)
    return its_work(decide, rows, own, others if last else ())


def its_work(decide, rows, own, others):
    counted = decide.alone | {row[0]['id'] for row in (*own, *others)}
    return [row for row in rows if row[0]['id'] in counted]


def deciding_in(rule, rows, a, b):
    return [row for row in rows if row[2] < b and a < row[3] and (rule['kind'] != 'max_duties' or begins_in(row, a, b))]


def own_end(rule, row, b):
    """When work of a number ends in a period up to `b`. A duty is one: a night over the change is the last work of both."""
    return aware(row[1].get('end') or row[0]['end']) if rule['kind'] == 'max_duties' else min(row[3], b)


def outrank_window(data, rule, start, end):
    """The complete counting window used to decide whether an outranked line may be replaced."""
    zone = data['organisation']['timezone']
    kind = rule.get('kind')
    if kind == 'block_quota':
        first = _midnight(rule['starts_on'], zone) if rule.get('starts_on') else start
        last = _midnight(rule['ends_on'], zone) if rule.get('ends_on') else end
        return (first, last) if first < last else None
    if kind in {'max_duties', 'max_hours'}:
        windows = workload_windows(start, end, rule, zone, week_start_of(data))
        if not windows:
            return None
        for first, last in windows:
            if first <= start < last:
                return first, last
        return min(windows)
    if kind in {'max_consecutive_days', 'max_consecutive_weekends'}:
        workspace = data.get('workspace') or {}
        first = _midnight(workspace['starts_on'], zone) if workspace.get('starts_on') else start
        last = _midnight(workspace['ends_on'], zone) if workspace.get('ends_on') else end
        return (first, last) if first < last else None
    return None


def _focal_workload_windows(data, rule, selected, focal, zone, decide=None):
    if decide is not None:
        yield from (window for window in _focal_workload_windows(data, rule, selected, focal, zone) if gives_number(rule, decide, *window))
        return
    week_start = week_start_of(data)
    windows = {window for _, _, a, b in selected
               for window in workload_windows(a, b, rule, zone, week_start)}
    if rule.get('kind') == 'max_duties':
        # Duty limits count work by start. Keep every selected duty as a window
        # anchor, but only inspect a window when a focused duty starts inside it.
        focal_starts = sorted(aware(a) for _, _, a, _ in focal)
        index = 0
        for a, b in sorted(windows):
            index = bisect_left(focal_starts, a, index)
            if index < len(focal_starts) and focal_starts[index] < b:
                yield a, b
        return
    intervals = iter(sorted((aware(a), aware(b)) for _, _, a, b in focal))
    interval = next(intervals, None)
    for a, b in sorted(windows):
        # A duty ending at or before this window cannot intersect any later window.
        while interval is not None and interval[1] <= a:
            interval = next(intervals, None)
        if interval is None:
            break
        # This is the earliest start among the duties that can still intersect.
        if interval[0] < b:
            yield a, b


def _max_hours_observations(data, rule, selected, focal, zone, cache, decide=None):
    if cache is not None:
        # Applicability and the selected duties are resolved afresh before reusing this arithmetic.
        key = (zone, week_start_of(data), rule['window'], rule.get('window_days'),
               tuple((a, b) for _, _, a, b in selected), tuple((a, b) for _, _, a, b in focal),
               None if decide is None else tuple((a, b) for _, _, a, b in decide))
        if key in cache:
            return cache[key]
    if len(selected) > 8:
        starts = [c for _, _, c, _ in selected]
        max_dur = max(d - c for _, _, c, d in selected)
        observations = []
        for a, b in _focal_workload_windows(data, rule, selected, focal, zone, decide):
            lo = bisect_right(starts, a - max_dur)
            hi = bisect_left(starts, b)
            observations.append((a, b, workload_actual(rule, selected[lo:hi], a, b, zone)[0][1]))
    else:
        observations = [(a, b, workload_actual(rule, selected, a, b, zone)[0][1])
                        for a, b in _focal_workload_windows(data, rule, selected, focal, zone, decide)]
    if cache is not None and len(cache) < 8192:
        cache[key] = observations
    return observations


@lru_cache(maxsize=8192)
def _workload_windows(a, b, window, window_days, zone, week_start):
    if window == 'rolling':
        width = timedelta(days=window_days)
        return frozenset({(a, a + width), (b - width, b)})
    windows = set()
    tz = zone_info(zone)
    day = a.astimezone(tz).date()
    last_day = (b - timedelta(microseconds=1)).astimezone(tz).date()
    while day <= last_day:
        first = day if window == 'day' else day - timedelta(days=(day.weekday() - week_start) % 7)
        width_days = 1 if window == 'day' else 7
        windows.add((local_midnight(first, zone), local_midnight(first + timedelta(days=width_days), zone)))
        day += timedelta(days=1)
    return frozenset(windows)


def resource_sessions(data, shifts, resource_id, a, b):
    """Sessions held at a location or under it that overlap a..b. Indexed by start once per check: a rota check asks
    for every session, and scanning the whole rota each time made department-sized checks quadratic."""
    shifts = data.get('_resource_shifts', shifts)
    cached = data.get('_resource_sessions')
    capacity = data.get('place_capacity')
    if cached is None or cached[0] is not shifts or cached[1] is not capacity:
        index = defaultdict(list)
        for t in shifts:
            start, end = aware(t['start']), aware(t['end'])
            for rid in capacity_ancestor_ids(data, t):
                index[rid].append((start, end, t))
        for rows in index.values():
            rows.sort(key=lambda row: row[0])
        longest = {rid: max(e - s for s, e, _ in rows) for rid, rows in index.items()}
        cached = data['_resource_sessions'] = (shifts, capacity, index,
            {rid: [row[0] for row in rows] for rid, rows in index.items()}, longest)
    _, _, index, starts, longest = cached
    if resource_id not in index:
        return []
    rows = index[resource_id]
    lo = bisect_right(starts[resource_id], a - longest[resource_id])
    hi = bisect_left(starts[resource_id], b)
    return [t for c, d, t in rows[lo:hi] if a < d]


def _current_resource_sessions(data, shifts, current_cap, resource_id, a, b):
    """Sessions held at a location or under it in today's live hierarchy, indexed once per check."""
    shifts = data.get('_resource_shifts', shifts)
    cached = data.get('_current_resource_sessions')
    if cached is None or cached[0] is not shifts or cached[1] is not current_cap:
        duties = current_cap.get('duties') or {}
        index = defaultdict(list)
        for t in shifts:
            entry = duties.get(t['id'])
            if not entry:
                continue
            start, end = aware(t['start']), aware(t['end'])
            for rid in entry['resources']:
                index[rid].append((start, end, t))
        for rows in index.values():
            rows.sort(key=lambda row: row[0])
        longest = {rid: max(e - s for s, e, _ in rows) for rid, rows in index.items()}
        cached = data['_current_resource_sessions'] = (
            shifts, current_cap, index, {rid: [row[0] for row in rows] for rid, rows in index.items()}, longest)
    _, _, index, starts, longest = cached
    if resource_id not in index:
        return []
    rows = index[resource_id]
    lo = bisect_right(starts[resource_id], a - longest[resource_id])
    hi = bisect_left(starts[resource_id], b)
    return [t for c, d, t in rows[lo:hi] if a < d]


def duty_room(data, location_id):
    """The kind of a room and every place around it, as a duty type reads them: today's where they moved since the draft."""
    if moved := (data.get('_duty_places') or {}).get('rooms', {}).get(location_id):
        return moved['kind'], moved['areas']
    return data['locations'][location_id].get('location_type_id'), ancestor_ids(data, location_id)


def room_areas(data, location_id):
    """The places around a booked room, itself first, that have to be open and in use: today's for a published rota (#4843)."""
    return (duty_room(data, location_id)[1] if (data.get('_duty_places') or {}).get('published')
            else ancestor_ids(data, location_id))


def duty_room_kind(data, location_id):
    """The dates of a room's kind; the draft's list does not have to know a kind that was added later."""
    kinds, today = data.get("location_types") or {}, duty_room(data, location_id)[0]
    return kinds.get(today) or (data.get("_duty_places") or {}).get("kinds", {}).get(today) or kinds.get(
        data["locations"][location_id].get("location_type_id"))


def duty_places(data, shifts):
    """The rooms and pools that moved since the draft and that a duty type of these duties asks about."""
    moved = data.get('_duty_places') or {}
    rooms, pools = {}, {}
    for shift in shifts if moved else ():
        definition, room = _effective_type_definition_view(data, shift), moved['rooms'].get(shift['location_id'])
        asked = {demand['resource_pool_id'] for demand in definition.get('resources') or ()}
        pools.update({ident: moved['pools'][ident] for ident in asked & moved['pools'].keys()})
        if room and (moved.get('published') or definition.get('allowed_location_type_ids') or any(
                moved['pools'].get(ident, data.get('resource_pools', {}).get(ident, {}).get('location_id')) for ident in asked)):
            rooms[shift['location_id']] = room
    return {'rooms': rooms, 'pools': pools} if rooms or pools else {}


def location_type_allowed(data, definition, location_id):
    allowed = definition.get("allowed_location_type_ids") or []
    return not allowed or duty_room(data, location_id)[0] in allowed


def location_authorities(data, location_id):
    """Walk each authority from the booked room on its own parent links."""
    for key in ("locations", "_captured_locations", "_current_locations"):
        places = data.get(key) or {}
        if location_id in places:
            chain = [places.get(ident, {"id": ident, "active": False})
                     for ident in room_areas(data if key == "locations" else {"locations": places}, location_id)]
            if key == "_captured_locations":
                states = data.get("_current_locations") or {}
                chain = [states.get(row["id"], {"id": row["id"], "active": False})
                         for row in chain]
            yield chain


def location_validity_findings(data, location_id, start, end):
    """Dated location type and ancestor checks shared with overtime eligibility."""
    zone = data["organisation"]["timezone"]
    if not valid_dates(duty_room_kind(data, location_id), start, end, zone):
        yield "LOCATION_TYPE_INACTIVE", "Location type is not active for the session interval"
    if any(not valid_dates(row, start, end, zone)
           for chain in location_authorities(data, location_id) for row in chain):
        yield "LOCATION_INACTIVE", "A location or parent resource is inactive"


def maximum_duration_minutes(definition):
    """A stored duty type's elapsed limit, read without revalidating the rest of its definition."""
    return definition.get("maximum_duration_minutes", _DEFAULT_MAX_DURATION_MINUTES)


def _validated_type_definition(authored, *, cache=None, canonical=None):
    if cache is not None:
        validated = cache.setdefault('validated_type_definitions', {})
        if canonical is not None and authored == canonical:
            entry = validated.get(id(canonical))
            if entry is not None and entry[0] is canonical:
                if entry[2] is not None:
                    raise ValueError(entry[2])
                return entry[1]
            try:
                parsed = TypeDefinition.model_validate(canonical)
            except ValueError as exc:
                # Cache the message string only; retaining a live Pydantic ValidationError keeps its inner
                # Python ValueError traceback alive through Rust state that CPython's cyclic GC cannot break.
                validated[id(canonical)] = (canonical, None, str(exc))
                raise
            validated[id(canonical)] = (canonical, parsed, None)
            return parsed
        entry = validated.get(id(authored))
        if entry is not None and entry[0] is authored:
            if entry[2] is not None:
                raise ValueError(entry[2])
            return entry[1]
        try:
            parsed = TypeDefinition.model_validate(authored)
        except ValueError as exc:
            if len(validated) < 4096:
                validated[id(authored)] = (authored, None, str(exc))
            raise
        if len(validated) < 4096:
            validated[id(authored)] = (authored, parsed, None)
        return parsed
    return TypeDefinition.model_validate(authored)


def attribute_finding(authored, attributes, *, cache=None, canonical=None):
    # Independently valid limits can conflict across versions. Check the authored schema.
    try:
        parsed = _validated_type_definition(authored, cache=cache, canonical=canonical)
        if not attributes and not parsed.fields:
            return None
        validate_attributes(parsed, attributes)
    except ValueError as exc:
        return "CUSTOM_FIELD_INVALID", str(exc)
    return None


def service_shape_finding(definition, service_ids):
    if not service_ids and definition.get("purpose", _DEFAULT_PURPOSE) == "staffed":
        return "SERVICE_REQUIRED", "Staffed duties require a service"
    if len(service_ids) > 1 and not definition.get("allow_shared_services", _DEFAULT_ALLOW_SHARED_SERVICES):
        return "SHARED_DUTY_UNAPPROVED", "This type does not support a reviewed common duty"
    return None


def _closures_by_location(data):
    closures = data["closures"]
    if not closures:
        return None
    cache = data.get('_line_index_cache')
    if cache is not None:
        cached = cache.get('_closures_by_location')
        if cached is not None and cached[0] is closures and cached[1] == len(closures):
            return cached[2]
    by_loc = defaultdict(list)
    for closure in closures:
        by_loc[closure["location_id"]].append((aware(closure["start"]), aware(closure["end"])))
    if cache is not None:
        cache['_closures_by_location'] = (closures, len(closures), by_loc)
    return by_loc


def validate_session_setup(data, shift, shifts, definition, add):
    """Assignment-independent checks shared by validation and solver preflight. `definition`: as stored, not on its date."""
    zone = data['organisation']['timezone']
    focus = data.get('_focus_set')
    if focus is None:
        focus = set(data['focus_ids'])
    sid, start, end = shift['id'], aware(shift['start']), aware(shift['end'])
    typ = data["types"][shift["assignment_type_id"]]
    published = data.get('operational') and _published_session(data, shift)
    prepared = _prepared_draft_type(data, shift)
    if prepared:
        authored = typ["definition"] if data.get("operational") else shift["type_snapshot"]["definition"]
    else:
        authored = definition
    if not valid_dates(shift['type_snapshot'] if published else typ, start, end, zone):
        add("TYPE_INACTIVE", "Assignment type is inactive or outside its effective interval", sid)
    # Different supervision scopes cannot be represented by one duty-type slot.
    if prepared and prepared[1]:
        add("TYPE_VERSION_CHANGED", "Supervision scope changed; review and refresh the draft duty inputs", sid)
    elif (sid not in data.get("_issued_type_versions", ()) and shift["type_revision"] != typ["revision"]
            and not display_only_change(shift.get("type_snapshot"), typ, live_staffing=prepared is not None)
            and not published):
        add("TYPE_VERSION_CHANGED", "Type changed; explicitly refresh the draft definition and review its impact", sid,
            severity="error")
    if code := (data.get('_todays_supervision') or {}).get(sid):
        add(code, 'The duty type changed after publication; this session is checked by its supervision of today'
            if code == 'TODAYS_SUPERVISION' else
            'The duty type asks for less supervision than at publication; this session is checked by its supervision of today',
            sid, severity='warning')
    in_focus = sid in focus
    if in_focus and definition.get('default_timing') and not configured_duration_matches(definition, start, end, zone):
        add('CONFIGURED_DURATION_REQUIRED', 'Book the complete configured duration; configure a shorter duty type instead', sid)
    if in_focus and definition.get('session_unit_basis', 'fixed') != 'fixed':
        add('FIXED_SESSION_UNITS_REQUIRED', 'Update this duty type to count session units per complete assignment', sid)
    if not within_duty_duration_limit(start, end, maximum_duration_minutes(definition), zone):
        add("DURATION_LIMIT", duration_refusal(typ.get("name", ""), start, end, maximum_duration_minutes(definition), zone), sid)
    if attribute_issue := attribute_finding(authored, shift["attributes"],
                                            cache=data.get('_line_index_cache'), canonical=typ["definition"]):
        add(*attribute_issue, sid)
    if service_issue := service_shape_finding(definition, shift["service_ids"]):
        add(*service_issue, sid)
    services = data["services"]
    for service_id in shift["service_ids"]:
        if service_id not in services or not valid_dates(services[service_id], start, end, zone):
            add("SERVICE_INACTIVE", "A supported service is inactive during this session", sid)
    loc = data["locations"][shift["location_id"]]
    if not location_type_allowed(data, definition, shift["location_id"]):
        add("LOCATION_TYPE", "Location type is not permitted for this assignment type", sid)
    if not valid_dates(duty_room_kind(data, shift["location_id"]), start, end, zone):
        add("LOCATION_TYPE_INACTIVE", "Location type is not active for the session interval", sid)
    loc_id_key = loc["id"]
    la_cache = data.get("_eval_location_authorities")
    if la_cache is not None:
        entry = la_cache.get(loc_id_key)
        if entry is None:
            chains = tuple(location_authorities(data, loc_id_key))
            all_rows = tuple(row for chain in chains for row in chain)
            all_active = all(row.get('active', True) for row in all_rows)
            max_start = max((_midnight(row['starts_on'], zone) for row in all_rows if row.get('starts_on')), default=None)
            min_end = min((_midnight(row['ends_on'], zone) for row in all_rows if row.get('ends_on')), default=None)
            loc_ids = frozenset(row['id'] for row in all_rows)
            entry = la_cache[loc_id_key] = (all_active, max_start, min_end, loc_ids)
        all_active, max_start, min_end, loc_ids = entry
        if not all_active or (max_start is not None and not (max_start <= start)) or (min_end is not None and not (end <= min_end)):
            add("LOCATION_INACTIVE", "A location or parent resource is inactive", sid)
        closures_by_loc = _closures_by_location(data)
        if closures_by_loc is not None:
            for loc_id in loc_ids:
                for c_start, c_end in closures_by_loc.get(loc_id, ()):
                    if start < c_end and c_start < end:
                        add("LOCATION_CLOSED", "A location or parent resource is closed", sid,
                            a=max(start, c_start), b=min(end, c_end))
    else:
        chains = list(location_authorities(data, loc_id_key))
        if any(not valid_dates(row, start, end, zone) for chain in chains for row in chain):
            add("LOCATION_INACTIVE", "A location or parent resource is inactive", sid)
        closures_by_loc = _closures_by_location(data)
        if closures_by_loc is not None:
            locations = {row["id"] for chain in chains for row in chain}
            for loc_id in locations:
                for c_start, c_end in closures_by_loc.get(loc_id, ()):
                    if start < c_end and c_start < end:
                        add("LOCATION_CLOSED", "A location or parent resource is closed", sid,
                            a=max(start, c_start), b=min(end, c_end))
    captured_ancestors = capacity_ancestor_ids(data, shift)
    for resource_id in captured_ancestors:
        limit = capacity_limit(data, resource_id)
        if data.get('_resource_sessions') is not None:
            rs_cached = data['_resource_sessions']
            if rs_cached[0] is data.get('_resource_shifts', shifts) and rs_cached[1] is data.get('place_capacity'):
                rs_rows = rs_cached[2].get(resource_id)
                if not rs_rows or len(rs_rows) <= limit:
                    continue
                rs_lo = bisect_right(rs_cached[3][resource_id], start - rs_cached[4][resource_id])
                rs_hi = bisect_left(rs_cached[3][resource_id], end)
                if rs_hi - rs_lo <= limit:
                    continue
        consuming = resource_sessions(data, shifts, resource_id, start, end)
        if len(consuming) <= limit:
            continue
        consuming_spans = [(t, aware(t["start"]), aware(t["end"])) for t in consuming]
        resource_bounds = sorted({start, end} | {max(start, ts) for _, ts, _ in consuming_spans}
                                 | {min(end, te) for _, _, te in consuming_spans})
        for a, b in zip(resource_bounds, resource_bounds[1:]):
            count = sum(a < te and ts < b for _, ts, te in consuming_spans)
            if count > limit:
                add("RESOURCE_CAPACITY", "Concurrent sessions exceed the location or shared parent capacity", sid,
                    a=a, b=b, extra={"scheduled_sessions": count, "capacity": limit,
                                     "resource_id": resource_id,
                                     "published_sessions": sum(t["id"] not in focus and a < te and ts < b for t, ts, te in consuming_spans)})
    if current_cap := data.get('_current_place_capacity'):
        live_ancestors = (current_cap.get('duties') or {}).get(sid, {}).get('resources', ())
        captured_set = set(captured_ancestors)
        captured_limits = (data.get('place_capacity') or {}).get('limits', {})
        captured_room_limit = min((capacity_limit(data, aid) for aid in captured_ancestors), default=None)
        names = current_cap.get('names') or {}
        room_name = names.get(shift['location_id']) or data['locations'].get(shift['location_id'], {}).get('name') or shift['location_id']
        for resource_id in live_ancestors:
            if resource_id not in current_cap['limits']:
                continue
            live_limit = current_cap['limits'][resource_id]
            live_consuming = _current_resource_sessions(data, shifts, current_cap, resource_id, start, end)
            if len(live_consuming) <= live_limit:
                continue
            old_limit = captured_limits.get(resource_id) if resource_id in captured_set else None
            captured_consuming = (resource_sessions(data, shifts, resource_id, start, end)
                                  if resource_id in captured_set else ())
            live_spans = [(t, aware(t["start"]), aware(t["end"])) for t in live_consuming]
            captured_spans = [(t, aware(t["start"]), aware(t["end"])) for t in captured_consuming]
            bounds = sorted({start, end} | {max(start, ts) for _, ts, _ in live_spans}
                            | {min(end, te) for _, _, te in live_spans})
            resource_name = names.get(resource_id) or data['locations'].get(resource_id, {}).get('name') or resource_id
            for a, b in zip(bounds, bounds[1:]):
                live_count = sum(a < te and ts < b for _, ts, te in live_spans)
                if live_count <= live_limit:
                    continue
                captured_count = sum(a < te and ts < b for _, ts, te in captured_spans)
                in_captured = resource_id in captured_set
                if in_captured and (old_limit is not None and live_limit >= old_limit) and live_count <= captured_count:
                    continue
                published_count = sum(t["id"] not in focus and a < te and ts < b for t, ts, te in live_spans)
                unit = 'place' if live_limit == 1 else 'places'
                if in_captured and old_limit is not None and live_limit < old_limit:
                    message = (f"{resource_name} now has {live_limit} {unit} (was {old_limit} when this draft started); "
                               f"{live_count} sessions overlap here. Refresh draft baseline to check with today's places.")
                    extra = {"scheduled_sessions": live_count, "capacity": live_limit,
                             "old_capacity": old_limit, "resource_id": resource_id, "resource_name": resource_name,
                             "published_sessions": published_count, "current_capacity": True, "refresh_baseline": True}
                elif not in_captured:
                    prev = f"; {room_name} had {captured_room_limit} before" if captured_room_limit is not None else ""
                    message = (f"{room_name} moved into {resource_name} ({live_limit} {unit} now{prev}); "
                               f"{live_count} sessions overlap here. Refresh draft baseline to check with today's places.")
                    extra = {"scheduled_sessions": live_count, "capacity": live_limit,
                             "old_capacity": captured_room_limit, "resource_id": resource_id, "resource_name": resource_name,
                             "moved_location_id": shift['location_id'], "moved_location_name": room_name,
                             "published_sessions": published_count, "current_capacity": True, "refresh_baseline": True}
                else:
                    entered = sorted({
                        names.get(t['location_id']) or data['locations'].get(t['location_id'], {}).get('name') or t['location_id']
                        for t, ts, te in live_spans
                        if a < te and ts < b and resource_id not in capacity_ancestor_ids(data, t)
                    })
                    mover = ', '.join(entered) if entered else 'Another room'
                    message = (f"{mover} moved into {resource_name} ({live_limit} {unit}, was {old_limit}); "
                               f"{live_count} sessions overlap here. Refresh draft baseline to check with today's places.")
                    extra = {"scheduled_sessions": live_count, "capacity": live_limit,
                             "old_capacity": old_limit, "resource_id": resource_id, "resource_name": resource_name,
                             "published_sessions": published_count, "current_capacity": True, "refresh_baseline": True}
                add("RESOURCE_CAPACITY", message, sid, a=a, b=b, extra=extra)



def coverage_boundary_inputs(data):
    """Snapshot-wide clocks and dated authority, prepared once for coverage consumers."""
    zone = data['organisation']['timezone']
    # Coverage boundaries depend on clocks, not the employee/service selectors.
    # Many scoped rules share the same clocks; split each distinct window once.
    # Stored catalogue/fact envelopes can omit scope; their resolved lines own the selectors.
    scopes = (p['definition'].get('scope') or {} for p in data['policies'])
    boundary_clocks = {(tuple(scope.get('weekdays', range(7))), scope.get('start_time', '00:00'),
                        scope.get('end_time', '24:00')) for scope in scopes}
    # These dates are snapshot-wide, not shift-specific. Convert each distinct
    # boundary once while retaining every membership/authority transition.
    dated_rows = (data["memberships"], data.get("programme_memberships", []), data["policies"],
                  data.get("rotations", []), data["eligibilities"], data["grants"],
                  data.get("_duty_capabilities", {}).values(), data.get("_duty_categories", {}).values(),
                  data.get("_duty_programmes", {}).values(),
                  *(source.get(key, {}).values() for source in (data, data.get('_current_safety_scope_inputs') or {})
                    for key in ('categories', 'capabilities', 'programmes', 'cohorts', 'rotation_types')))
    authority_bounds = {_midnight(value, zone)
        for value in {r[field] for rows in dated_rows for r in rows
                      for field in ("starts_on", "ends_on") if r.get(field)}}
    return sorted(authority_bounds), boundary_clocks


def requirement_window(shift, requirement):
    start = aware(shift['start'])
    stop = requirement.get('to_minute')
    return (start + timedelta(minutes=requirement.get('from_minute', 0)),
            aware(shift['end']) if stop is None else start + timedelta(minutes=stop))


def participation_coverage_boundaries(data, shift, participant, a, b, *, intervals=None, restriction_cuts=None):
    """Coverage cuts added by one attendee to the shared duty boundaries."""
    pid = participant['person_id']
    if intervals is None:
        try:
            intervals = presence_intervals(participant)
        except ValueError:
            intervals = []
    points = set()
    ps, pe = aware(participant['start']), aware(participant['end'])
    if a < ps < b:
        points.add(ps)
    if a < pe < b:
        points.add(pe)
    for lo, hi in intervals:
        if a < lo < b:
            points.add(lo)
        if a < hi < b:
            points.add(hi)
    if data.get('availability'):
        avail = _avail_people(data)
        if avail is None or pid in avail:
            for absence in person_rows(data, 'availability', pid):
                ab_s, ab_e = aware(absence['start']), aware(absence['end'])
                if a < ab_s < b:
                    points.add(ab_s)
                if a < ab_e < b:
                    points.add(ab_e)
    if restriction_cuts is not None:
        points.update(restriction_cuts)
    else:
        for policy in blocking_restrictions(data, pid, shift, a, b):
            for lo, hi in applicable_restriction_intervals(data, policy, pid, shift, a, b):
                if a < lo < b:
                    points.add(lo)
                if a < hi < b:
                    points.add(hi)
    return points


def coverage_boundaries(data, shift, a, b, *, presence=None, inputs=None, restriction_cuts=None, definition=None):
    """Shared cuts for factual presence, availability, qualification and leadership counts."""
    a, b = aware(a), aware(b)
    authority, clocks = coverage_boundary_inputs(data) if inputs is None else inputs
    points = {a, b, *authority[bisect_right(authority, a):bisect_left(authority, b)]}
    if definition is None:
        definition = _effective_type_definition_view(data, shift)
    for req in definition['requirements']:
        if req.get('from_minute', 0) == 0 and req.get('to_minute') is None:
            continue
        rs, re = requirement_window(shift, req)
        if a < rs < b:
            points.add(rs)
        if a < re < b:
            points.add(re)
    sid = shift['id']
    participants = shift['participants']
    if participants:
        avail_set = _avail_people(data) if data.get('availability') else frozenset()
        raw_start, raw_end = shift['start'], shift['end']
        for participant in participants:
            pid = participant['person_id']
            intervals = presence[(sid, pid)] if presence is not None else None
            rcuts = restriction_cuts.get(id(participant)) if restriction_cuts is not None else None
            if (rcuts == () and intervals is not None and avail_set is not None and pid not in avail_set
                    and participant['start'] == raw_start and participant['end'] == raw_end
                    and len(intervals) == 1 and intervals[0][0] <= a and b <= intervals[0][1]):
                continue
            points.update(participation_coverage_boundaries(data, shift, participant, a, b, intervals=intervals, restriction_cuts=rcuts))
    if clocks:
        clock_cache = data.clock_boundaries if type(data) is EvaluationSnapshot else None
        ckey = (id(clocks), a, b) if clock_cache is not None else None
        cached_pts = clock_cache.get(ckey) if clock_cache is not None else None
        if cached_pts is not None and cached_pts[0] is clocks:
            points.update(cached_pts[1])
        else:
            cpts = set()
            zone = data['organisation']['timezone']
            tz = zone_info(zone)
            same_day = (a.astimezone(tz).date() == (b - timedelta(microseconds=1)).astimezone(tz).date()) if a < b else True
            for weekdays, start_time, end_time in clocks:
                if len(weekdays) == 7 and start_time == '00:00' and end_time == '24:00':
                    if not same_day:
                        for lo, hi in authority_intervals(data, a, b):
                            cpts.add(lo)
                            cpts.add(hi)
                    continue
                for lo, hi in scope_intervals(data, {'weekdays': weekdays, 'start_time': start_time, 'end_time': end_time}, None, a, b):
                    cpts.add(lo)
                    cpts.add(hi)
            if clock_cache is not None and len(clock_cache) < _EVAL_CACHE_LIMIT:
                clock_cache[ckey] = (clocks, tuple(cpts))
            points.update(cpts)
    if '_leadership_policies' not in data or data['_leadership_policies'] or definition.get('lead'):
        for req in leadership.requirements(data, shift, a, b):
            points.add(req['start'])
            points.add(req['end'])
    return points


def coverage_eligible(data, shift, definition, person_id, a, b, *, override_reason=None):
    if not available_for_coverage(data, person_id, a, b, override_reason=override_reason):
        return False
    if definition is None:
        definition = _effective_type_definition_view(data, shift)
    return (qualified(data, person_id, shift, definition, a, b)
            and not restriction_blocks(data, person_id, shift, a, b))


INELIGIBLE_DUTY_MESSAGE = 'Active membership, allowed category and service eligibility must cover the full participation interval'


def attendance_blockers(data, shift, definition, person_id, a, b):
    """Safe to recite for one booked interval, without private absence details."""
    if not qualified(data, person_id, shift, definition, a, b):
        yield 'NOT_ELIGIBLE', INELIGIBLE_DUTY_MESSAGE, a, b
    if rotation_blocks(data, person_id, a, b):
        yield 'EXTERNAL_ROTATION', 'An away rotation makes this person unavailable to the department', a, b
    for row, lo, hi in unavailability_overlaps(data, person_id, a, b):
        message = ('Unresolved unavailability overlaps the scheduled participation; resolve its source before assigning'
                   if effective_status(row, a) == 'unresolved'
                   else 'Known unavailability overlaps the scheduled participation; no private reason is disclosed')
        yield 'UNAVAILABLE', message, lo, hi


def duty_requirements(definition, start, end, a, b):
    return [r for r in definition['requirements'] if start + timedelta(minutes=r['from_minute']) <= a
            and b <= (start + timedelta(minutes=r['to_minute']) if r.get('to_minute') is not None else end)]


def staffing_applies(data, policy, shift, a, b, *, scope=None):
    if scope is None and type(data) is EvaluationSnapshot and a < b:
        if (policy['status'] != 'active'
                or policy['department_id'] != data['types'][shift['assignment_type_id']]['department_id']):
            return False
        smeta = data.policy_meta.get(('staffing', id(policy)))
        if smeta is None or smeta[0] is not policy:
            zone = data['organisation']['timezone']
            sel = policy_session_scope(data, policy)
            p_act = policy.get('active', True)
            ps = _midnight(policy['starts_on'], zone) if policy.get('starts_on') else None
            pe = _midnight(policy['ends_on'], zone) if policy.get('ends_on') else None
            st = sel.get('start_time', '00:00')
            et = sel.get('end_time', '24:00')
            wds = sel.get('weekdays')
            if wds is not None and (et == '24:00' or st < et):
                wd_mask = 0
                for wd in wds:
                    wd_mask |= 1 << wd
            else:
                wd_mask = 0x7F
            smeta = (policy, sel, p_act, ps, pe, wd_mask)
            if len(data.policy_meta) < _EVAL_CACHE_LIMIT:
                data.policy_meta[('staffing', id(policy))] = smeta
        _, sel, p_act, ps, pe, wd_mask = smeta
        if not p_act or (ps is not None and not (ps < b)) or (pe is not None and not (a < pe)):
            return False
        if wd_mask != 0x7F:
            wkey = ('seg_wd', a, b)
            seg_wd_mask = data.policy_meta.get(wkey)
            if seg_wd_mask is None:
                tz = zone_info(data['organisation']['timezone'])
                seg_d0 = a.astimezone(tz).date()
                seg_d1 = (b - timedelta(microseconds=1)).astimezone(tz).date()
                if seg_d0 == seg_d1:
                    seg_wd_mask = 1 << seg_d0.weekday()
                else:
                    span_days = (seg_d1 - seg_d0).days
                    if span_days >= 6:
                        seg_wd_mask = 0x7F
                    else:
                        seg_wd_mask = 0
                        w0 = seg_d0.weekday()
                        for off in range(span_days + 1):
                            seg_wd_mask |= 1 << ((w0 + off) % 7)
                if len(data.policy_meta) < _EVAL_CACHE_LIMIT:
                    data.policy_meta[wkey] = seg_wd_mask
            if not (wd_mask & seg_wd_mask):
                return False
        ans = _session_answer(data, sel, shift, a, b)
        if ans is not None:
            return ans
        return scope_matches_throughout(data, sel, None, shift, a, b)
    selector = policy_session_scope(data, policy) if scope is None else scope
    return (policy['status'] == 'active'
            and policy['department_id'] == data['types'][shift['assignment_type_id']]['department_id']
            and within_dates(policy, a, b, data['organisation']['timezone'])
            and scope_matches_throughout(data, selector, None, shift, a, b))


def _required_setup_services(scope):
    """Return a frozenset of service_ids of which a matching shift must hold at least one, or None if unrestricted."""
    selected = scope.get('service_ids') or ([scope['service_id']] if scope.get('service_id') else None)
    required = frozenset(selected) if selected else None
    conds = scope.get('conditions')
    if isinstance(conds, dict):
        stack = [conds]
        while stack:
            node = stack.pop()
            children = node.get('conditions') or ()
            if node.get('match', 'all') == 'any' and len(children) != 1:
                continue
            for c in children:
                if 'conditions' in c:
                    stack.append(c)
                elif c.get('field') == 'service_ids' and c.get('op', 'any') in {'any', 'is', 'all'}:
                    vals = absolute_values(c)
                    if vals:
                        vset = frozenset(vals)
                        required = vset if required is None else (required & vset)
    return required


class SetupPolicies:
    """The rules whose clinics, place, duty type and department can fit a duty, in rule order, worked out once for the
    duties sharing that setup. It only drops rules that can never apply there: each reader still asks `staffing_applies`."""

    def __init__(self, data, policies, *, department_of=None):
        self.data, self.found = data, {}
        self.department_of = department_of
        self.by_dept_service = defaultdict(lambda: defaultdict(list))
        self.by_dept_any = defaultdict(list)
        self.has_org_wide = False
        for idx, policy in enumerate(policies):
            if policy['status'] != 'active':
                continue
            dept = policy.get('department_id') or None
            if dept is None:
                self.has_org_wide = True
            scope = policy['definition']['scope']
            req_type = scope.get('assignment_type_id')
            req_services = _required_setup_services(scope)
            entry = (idx, req_type, policy)
            if req_services is None:
                self.by_dept_any[dept].append(entry)
            else:
                for sid in req_services:
                    self.by_dept_service[dept][sid].append(entry)

    def _collect(self, dept, s_services):
        any_rows = self.by_dept_any.get(dept)
        by_srv = self.by_dept_service.get(dept)
        if not by_srv or not s_services:
            return any_rows or ()
        if len(s_services) == 1:
            srv_rows = by_srv.get(s_services[0])
            if not srv_rows:
                return any_rows or ()
            if not any_rows:
                return srv_rows
            return sorted(any_rows + srv_rows, key=lambda row: row[0])
        seen_idx = set()
        merged = []
        if any_rows:
            for row in any_rows:
                seen_idx.add(row[0])
                merged.append(row)
        for sid in s_services:
            for row in by_srv.get(sid, ()):
                if row[0] not in seen_idx:
                    seen_idx.add(row[0])
                    merged.append(row)
        merged.sort(key=lambda row: row[0])
        return merged

    def __call__(self, shift, data=None):
        s_type = shift['assignment_type_id']
        s_services = tuple(shift['service_ids'])
        ctx = self.data if data is None else data
        projected = bool(shift.get('_date_projection'))
        if self.department_of is not None:
            department = self.department_of(ctx, shift)
            key = s_type, s_services, shift.get('location_id'), department, projected
        else:
            key = s_type, s_services, shift.get('location_id'), projected
            department = None
        cached = self.found.get(key)
        if cached is not None:
            return cached
        if self.department_of is None:
            department = ctx['types'][s_type]['department_id']
        candidates = self._collect(department, s_services)
        if self.has_org_wide and department is not None:
            org_rows = self._collect(None, s_services)
            if org_rows:
                candidates = sorted(list(candidates) + list(org_rows), key=lambda row: row[0]) if candidates else org_rows
        result = [policy for _, req_type, policy in candidates
                  if (not req_type or req_type == s_type) and not setup_excludes(ctx, policy, shift)]
        self.found[key] = result
        return result


def cover_role_context(data, policies, *, grants=None, commitments=None):
    """Isolate qualification caches when comparing two versions of the same duty."""
    context = {**data, 'policies': policies, '_active_policies': policies,
               **{key: {} for key in ('_scope_interval_cache', '_scope_matches_cache', '_policy_applies_cache',
                                      '_line_index_cache', '_person_dates_cache', '_categories_cache', '_cover_trigger_cache',
                                      '_capabilities_cache', '_qualification_cache', '_coverage_availability_cache',
                                      '_restriction_index_cache', '_bucket_keys_cache', '_resolver_clock_cache')}}
    if grants is not None:
        context['grants'] = grants
        context['_person_rows'] = index_person_rows(context)
    context.pop('_scope_membership_index', None)
    context['_supervision_commitments'] = supervision_commitments(context) if commitments is None else commitments
    leadership.prepare(context)
    if any(p['definition']['rule'].get('selection_order') for p in context['_leadership_policies']):
        context['_cover_role_boundaries'] = coverage_boundary_inputs(context)
    return context


def cover_role_changed(data, previous, shift, participant, definition, *, loss_only=False, previous_shift=None):
    """Compare the scheduled person's skill seats, supervision and named lead qualification."""
    pid = participant['person_id']
    seats = [(requirement_window(shift, req), {c['capability_id'] for c in req['capabilities']})
             for req in definition['requirements'] if req.get('capabilities')]
    supervision = definition.get('supervision')
    leads = bool(participant.get('team_lead'))
    if not (seats or supervision or leads):
        return False
    if previous is None:  # A legacy publication has no frozen qualifications to compare.
        return True

    previous_shift = shift if previous_shift is None else previous_shift

    def roles(context, duty, a, b):
        required = set().union(*(ids for (lo, hi), ids in seats if lo <= a and b <= hi))
        skills = capabilities_for(context, pid, duty, a, b) & required if required else set()
        supervisor = bool(supervision) and qualified_supervisor(context, duty, participant, a, b, definition=definition)
        lead = leads and leadership.coverage_qualified(context, pid, duty, a, b)
        if loss_only:
            return skills, supervisor, lead
        # Rank determines trainee demand and the validator's rank-specific pairing and capacity limits.
        trainee = bool(supervision) and is_trainee(context, supervision, participant, a, b, duty)
        ranks = categories_for(context, pid, a, b) if supervision else set()
        # A lead can fail one Who and newly meet another without changing the aggregate result.
        matches = tuple(leadership.matches(context, pid, duty, r, a, b)
                        for r in leadership.requirements(context, duty, a, b)) if leads else ()
        return skills, supervisor, lead, trainee, ranks, matches

    try:
        presence = presence_intervals(participant)
    except ValueError:
        # Keep malformed issued presence in scope so the validator can report it.
        return not loss_only
    for start, end in presence:
        points = {t for context in (data, previous)
                  for span in authority_intervals(context, start, end) for t in span}
        points.update(t for bounds, _ in seats for t in bounds if start < t < end)
        if leads:
            for context, duty in ((data, shift), (previous, previous_shift)):
                points.update(t for a, b, _ in leadership.segments(context, duty, start, end, people=[pid])
                              for t in (a, b))
        points = sorted(points)
        for a, b in zip(points, points[1:]):
            old, new = roles(previous, previous_shift, a, b), roles(data, shift, a, b)
            if loss_only:
                old_skills, old_supervisor, old_lead = old
                skills, supervisor, lead = new
                if old_skills - skills or old_supervisor and not supervisor or old_lead and not lead:
                    return True
            elif old != new:
                return True
    return False


def rule_coverage_people(data, shift, a, b, *, presence=None, definition=None, overlap_pairs=None):
    """Present, eligible and available people, shared by staffing validation and rule reach."""
    definition = _effective_type_definition_view(data, shift) if definition is None else definition
    def intervals(p):
        if presence is not None:
            return presence[(shift['id'], p['person_id'])]
        try:
            return presence_intervals(p)
        except ValueError:
            return []
    def effective_override(p):
        reason = p.get('override_reason')
        if not (isinstance(reason, str) and len(reason.strip()) >= 3):
            return None
        if overlap_pairs is not None and (shift['id'], p['person_id']) in overlap_pairs:
            return None
        return reason
    return [p for p in shift['participants']
        if any(lo <= a and b <= hi for lo, hi in intervals(p))
        and coverage_eligible(data, shift, definition, p['person_id'], a, b,
                              override_reason=effective_override(p))]


def weekly_spread(data, shifts, focus, policies, people_at, chosen, paired, check, *, touched=None):
    """Collect matching trainee duties once, with the opportunities that make holders comparable.

    Each duty belongs to the department-local week of its start. Interval observations preserve changes
    in eligibility and capacity within the duty without counting the same pairing twice.
    """
    spreads = [p for p in policies if p['definition']['rule'].get('within') in {'calendar_week', 'week', 'rota'}  # noqa: E501
               and p['definition']['rule']['kind'] == 'spread_evenly' and p['status'] == 'active']
    if not spreads or not focus:
        return
    limits = [p for p in policies if p['definition']['rule']['kind'] == 'supervision_limit']
    zone = data['organisation']['timezone']
    local = zone_info(zone)
    week_start = week_start_of(data)

    def week_of(shift):
        day = aware(shift['start']).astimezone(local).date()
        return day - timedelta(days=(day.weekday() - week_start) % 7)

    requested = focus if touched is None else touched
    weeks = {week_of(shift) for shift in data['shifts'] if shift['id'] in requested}
    inputs = coverage_boundary_inputs(data)
    buckets = {}
    for shift in shifts:
        week, sid = week_of(shift), shift['id']
        periods = {week} if any(p['definition']['rule'].get('within') in {'calendar_week', 'week'} for p in spreads) else set()  # noqa: E501
        if any(p['definition']['rule'].get('within') == 'rota' for p in spreads):
            periods.add('rota')
        if not (periods & (weeks | {'rota'})):
            continue
        check()
        definition = _effective_type_definition_view(data, shift)
        supervision = definition.get('supervision')
        if not supervision:
            continue
        bounds = sorted(coverage_boundaries(data, shift, shift['start'], shift['end'], inputs=inputs))
        for a, b in zip(bounds, bounds[1:], strict=False):
            people = people_at(shift, definition, a, b)
            trainees = [p for p in people if is_trainee(data, supervision, p, a, b, shift)]
            if not trainees:
                continue
            supervisors = {}
            for person in people:
                pid = person['person_id']
                if not qualified_supervisor(data, shift, person, a, b, definition=definition):
                    continue
                supervisors[pid] = supervision_limit_policies(data, shift, pid, a, b, policies=limits)
            for trainee in trainees:
                tid = trainee['person_id']
                applicable = [policy for policy in spreads
                              if policy['definition']['rule'].get('within') in {'calendar_week', 'week', 'rota'}  # noqa: E501
                              and policy['definition'].get('workspace_id') in (None, shift.get('workspace_id'))  # noqa: E501
                              and policy_applies(data, policy, tid, shift, a, b)]
                if not applicable:
                    continue
                eligible = {pid: (capacity, chosen(sid, pid)) for pid, rules in supervisors.items()
                            if (capacity := supervision_opportunity(data, rules, tid, a, b)) is not None}
                for policy in applicable:
                    if policy['definition']['rule'].get('supervisor_conditions') is not None:  # noqa: E501
                        selected_supervisors = eligible_supervisors(
                            data, policy['definition']['rule'], shift, eligible)
                        policy_eligible = {pid: value for pid, value in eligible.items() if pid in selected_supervisors}  # noqa: E501
                    else:
                        policy_eligible = eligible
                    period = 'rota' if policy['definition']['rule'].get('within') == 'rota' else week  # noqa: E501
                    _, sessions, opportunities, loads, occurrences = buckets.setdefault(
                        (period, spread_policy_key(policy)), (policy, set(), [], defaultdict(dict), set()))  # noqa: E501
                    sessions.add(sid)
                    occurrence = (sid, tid)
                    if occurrence not in occurrences:
                        opportunities.append((chosen(sid, tid), policy_eligible, occurrence))  # noqa: E501
                        occurrences.add(occurrence)
                    for pid in policy_eligible:
                        loads[pid]
                        term = paired(sid, tid, pid)
                        if term is not None:
                            loads[pid][sid, tid] = term
    for (period, _), (policy, sessions, opportunities, loads, _) in buckets.items():
        if sessions & focus:
            if period == 'rota':
                start = min((aware(s['start']) for s in shifts), default=local_midnight(now().date(), zone))  # noqa: E501
                end = max((aware(s['end']) for s in shifts), default=start)
            else:
                start, end = local_midnight(period, zone), local_midnight(period + timedelta(days=7), zone)  # noqa: E501
            yield policy, sessions, opportunities, loads, start, end


def weekly_spread_findings(data, shifts, focus, policies, add, check, *, selected, touched):
    def people_at(shift, definition, a, b):
        return rule_coverage_people(data, shift, a, b, definition=definition)

    assignments = {(shift['id'], p['person_id']): p.get('supervisor_person_id')
                   for shift in shifts for p in shift['participants'] if p.get('supervisor_person_id')}
    for policy, sessions, opportunities, loads, start, end in weekly_spread(
            data, shifts, focus, policies, people_at, lambda *_: 1,
            lambda sid, tid, pid: int(assignments.get((sid, tid)) == pid), check, touched=touched):
        profiles = defaultdict(list)
        for opportunity, (_, holders, _) in enumerate(opportunities):
            for pid, (capacity, _) in holders.items():
                profiles[pid].append((opportunity, capacity))
        peers = defaultdict(list)
        for pid, profile in profiles.items():
            peers[tuple(profile)].append(pid)
        gap = spread_gap(policy)
        if policy['definition']['rule'].get('mode') == 'round_robin':
            # A trainee attending two sessions is two round-robin turns. Keep
            # the session address in the occurrence key so the period count
            # matches the solver's load terms exactly.
            trainee_keys = [item[2] for item in opportunities]
            supervisors = sorted({pid for _, holders, _ in opportunities for pid in holders})  # noqa: E501
            eligible = {item[2]: set(item[1]) for item in opportunities}
            assignments = {}
            for occurrence in trainee_keys:
                chosen_supervisors = [pid for pid in supervisors if loads[pid].get(occurrence)]  # noqa: E501
                if chosen_supervisors:
                    assignments[occurrence] = chosen_supervisors[0]
            capacities = {pid: max((holders[pid][0] for _, holders, _ in opportunities if pid in holders), default=0)  # noqa: E501
                          for pid in supervisors}
            tie_breaker = {pid: spread_tie_key(policy, data.get('people', {}).get(pid, {'person_id': pid}))  # noqa: E501
                           for pid in supervisors}
            detail = round_robin_finding(trainee_keys, supervisors, assignments, eligible=eligible,  # noqa: E501
                                         capacities=capacities, tie_breaker=tie_breaker)
            if detail:
                add('SUPERVISION_LEVEL', 'Selected members cannot satisfy mandatory round-robin supervision',  # noqa: E501
                    pooled_anchor(sessions, selected, focus), a=start, b=end, rule=policy,  # noqa: E501
                    severity='error' if policy['definition']['severity'] == 'mandatory' else 'warning',  # noqa: E501
                    extra={**detail, 'within': policy['definition']['rule'].get('within'),  # noqa: E501
                           'affected_shift_ids': sorted(sessions)})
            continue
        for comparable in peers.values():
            actual = {pid: sum(loads[pid].values()) for pid in sorted(comparable)}
            minimum, maximum = min(actual.values()), max(actual.values())
            if maximum - minimum > gap:
                add('SUPERVISION_LEVEL', 'Selected members are not spread evenly across calendar-week supervisors',
                    pooled_anchor(sessions, selected, focus), a=start, b=end, rule=policy,
                    severity='error' if policy['definition']['severity'] == 'mandatory' else 'warning',
                    extra={'within': policy['definition']['rule'].get('within'), 'reason': 'imbalance', 'actual': actual,  # noqa: E501
                           'minimum': minimum, 'maximum': maximum, 'maximum_gap': gap,
                           'affected_shift_ids': sorted(sessions)})


def scope_people(data, scope, people, shift, a, b):
    """The people a scope matches throughout; one that does not look at the person has one answer for them all."""
    people = list(people)
    if not people:
        return set()
    if len(people) > 1 and person_free(scope):
        return set(people) if scope_matches_throughout(data, scope, people[0], shift, a, b) else set()
    if (len(people) > 1 and type(data) is EvaluationSnapshot and shift is not None
            and a is not None and b is not None and a < b
            and not ('_date_projection' in shift and shift['_date_projection'])
            and not ('_quota_subject_context' in shift and shift['_quota_subject_context'])
            and not ('_outrank_window' in shift and shift['_outrank_window'])
            and COUNTED not in shift and '_override_target_scope' not in data):
        scope_data = data if not data.has_current_safety else safety_scope_inputs(data, scope)
        if type(scope_data) is EvaluationSnapshot:
            meta_hit = scope_data.interval_meta.get(id(scope))
            mode, s_points, setup_mask = (meta_hit[1] if meta_hit is not None and meta_hit[0] is scope
                                          else _interval_invariant_meta(scope_data, scope))
            if mode == 'interval':
                idx_s = bisect_right(s_points, a) if s_points else 0
                if not s_points or idx_s == bisect_left(s_points, b):
                    if setup_mask == 0:
                        setup = None
                    else:
                        kind = scope_data.session_kinds.get(id(shift))
                        if kind is None:
                            full_setup = (shift['assignment_type_id'], tuple(shift['service_ids']), shift.get('location_id'))
                            if len(scope_data.session_kinds) < _SCOPE_CACHE_LIMIT:
                                scope_data.session_kinds[id(shift)] = (shift, full_setup)
                        else:
                            full_setup = kind[1]
                        if setup_mask == 7:
                            setup = full_setup
                        elif setup_mask == 2:
                            setup = full_setup[1]
                        elif setup_mask == 1:
                            setup = full_setup[0]
                        elif setup_mask == 4:
                            setup = full_setup[2]
                        elif setup_mask == 3:
                            setup = (full_setup[0], full_setup[1])
                        elif setup_mask == 5:
                            setup = (full_setup[0], full_setup[2])
                        else:
                            setup = (full_setup[1], full_setup[2])
                    p_cache = scope_data.person_change_points
                    dates_cache = scope_data.get('_person_dates_cache')
                    answers = scope_data.scope_person_answers
                    sid_scope = id(scope)
                    out = set()
                    for pid in people:
                        p_points = p_cache.get(pid)
                        if p_points is None:
                            if dates_cache is not None:
                                p_points = dates_cache.get(('points', pid))
                                if p_points is None:
                                    p_points = dates_cache[('points', pid)] = _change_points(scope_data, pid)
                            else:
                                p_points = _change_points(scope_data, pid)
                            p_cache[pid] = p_points
                        if p_points:
                            idx_p = bisect_right(p_points, a)
                            if idx_p != bisect_left(p_points, b):
                                if scope_matches_throughout(data, scope, pid, shift, a, b):
                                    out.add(pid)
                                continue
                        else:
                            idx_p = 0
                        pkey = (sid_scope, pid, setup, idx_p, idx_s)
                        hit = answers.get(pkey)
                        if hit is not None and hit[0] is scope:
                            if hit[1]:
                                out.add(pid)
                            continue
                        res = all(matched for _, _, matched in scope_segments(
                            scope_data, scope, pid, shift, a, b, _constant_interval=True))
                        if len(answers) < _SCOPE_CACHE_LIMIT:
                            answers[pkey] = (scope, res)
                        if res:
                            out.add(pid)
                    return out
    return {pid for pid in people if scope_matches_throughout(data, scope, pid, shift, a, b)}


def staffing_policy_key(policy):
    """Identify a resolved staffing obligation independently of its shared citation."""
    line = policy.get('template_line') or {}
    definition = policy['definition']
    return (policy['id'], line.get('id'), line.get('line'), line.get('slot'), counting_key(policy),
            definition['severity'], definition.get('strength', 'medium'), *_policy_scope_key(policy),
            json.dumps(definition['rule'], sort_keys=True, default=str))


def reported_staffing_key(policy):
    """`staffing_policy_key` for what a check says: the same for a rule read on the draft's lists and on today's."""
    definition = policy['definition']
    plain = {key: {name: value for name, value in definition[key].items() if name != '_current_safety_scope'} for key in ('scope', 'rule')}
    return staffing_policy_key({**policy, 'id': reported_rule_id(policy), 'definition': {**definition, **plain}})


def _staffing_peers_index(data, source_shifts):
    cache = data.get('_line_index_cache')
    if cache is not None:
        idx_map = cache.setdefault('_staffing_peers_index', {})
        entry = idx_map.get(id(source_shifts))
        if entry is not None and entry[0] is source_shifts and entry[1] == len(source_shifts):
            return entry[2]
    types = data['types']
    by_dept = defaultdict(list)
    for pos, s in enumerate(source_shifts):
        if inactive(s):
            continue
        dept = types[s['assignment_type_id']]['department_id']
        by_dept[dept].append((aware(s['start']), aware(s['end']), pos, s))
    indexed = {}
    for dept, rows in by_dept.items():
        rows.sort(key=lambda row: row[0])
        longest = max((end - start for start, end, _, _ in rows), default=timedelta(0))
        indexed[dept] = ([row[0] for row in rows], longest, rows)
    if cache is not None:
        if len(idx_map) >= 64:
            idx_map.clear()
        idx_map[id(source_shifts)] = (source_shifts, len(source_shifts), indexed)
    return indexed


def staffing_peers(data, policy, a, b, *, shifts=None):
    """Overlapping sessions selected by a staffing line, shared by validation and reach."""
    selector = policy_session_scope(data, policy)
    source_shifts = data['shifts'] if shifts is None else shifts
    if data.get('_line_index_cache') is not None:
        dept_index = _staffing_peers_index(data, source_shifts).get(policy['department_id'])
        if not dept_index:
            return []
        starts, longest, rows = dept_index
        lo = bisect_right(starts, a - longest)
        hi = bisect_left(starts, b)
        matched = [(pos, s) for _, end, pos, s in rows[lo:hi]
                   if a < end and scope_matches_throughout(data, selector, None, s, a, b)]
        matched.sort(key=lambda item: item[0])
        return [s for _, s in matched]
    return [s for s in source_shifts if not inactive(s)
        and data['types'][s['assignment_type_id']]['department_id'] == policy['department_id']
        and aware(s['start']) < b and a < aware(s['end']) and scope_matches_throughout(data, selector, None, s, a, b)]


def staffing_credit(data, policy, shift, a, b, choices, *, conditional_credit=None):
    """Qualified contributions on one duty; conditional people need independently qualifying companions.

    The compiler supplies only the Boolean translation of conditional credit; population selection and the
    same-duty, non-circular counting semantics stay here for validation, greedy and CP-SAT.
    """
    rule, scope = policy['definition']['rule'], policy['definition']['scope']
    triggers = cover_trigger_ids(data, rule, shift, choices) if rule.get('companion_count') != 'supervisor' else set()
    scope_data = safety_scope_inputs(data, rule)
    matched = scope_people(data, scope, (pid for pid in choices if pid not in triggers), shift, a, b)
    eligible = {pid: choice for pid, choice in choices.items() if pid in matched}
    if rule.get('selection_order'):
        from .staffing_selection import selected_tier
        tier = selected_tier(data, policy, shift, a, b)
        if tier < 0:
            return {}
        conditions = rule['selection_order'][tier]
        eligible = {pid: choice for pid, choice in eligible.items()
                    if scope_matches_throughout(scope_data, {'conditions': conditions}, pid, shift, a, b)}
    conditions, minimum = rule.get('credit_conditions'), rule.get('credit_minimum_others', 0)
    if not conditions or not minimum:
        return eligible
    conditional = {pid: choice for pid, choice in eligible.items()
                   if scope_matches_throughout(scope_data, {'conditions': conditions}, pid, shift, a, b)}
    independent = {pid: choice for pid, choice in eligible.items() if pid not in conditional}
    if not conditional or len(independent) < minimum:
        return independent
    others = sum(independent.values())
    if conditional_credit is not None:
        return independent | conditional_credit(conditional, others, minimum)
    return eligible if others >= minimum else independent


def companion_population(data, rule, shift, a, b, available, supervision, *,
                         equivalence_policy=None):
    """A companion pair joins a selected qualified supervisor and an eligible trainee on this duty."""
    triggers = cover_trigger_ids(data, rule, shift, available)
    supervisors = {pid for pid in triggers if qualified_supervisor(
        data, shift, available[pid], a, b,
        definition={'supervision': supervision},
        equivalence_policy=equivalence_policy)}
    # A named supervisor still triggers cover if the duty has lost its supervision setup, but nobody can pair there.
    trainees = {pid for pid, p in available.items() if is_trainee(
        data, supervision, p, a, b, shift,
        equivalence_policy=equivalence_policy)} if supervision else set()
    return supervisors, trainees


def companion_credits(data, policy, shift, a, b, available, supervision, *, include_credit=True):
    """Only eligible named trainees can satisfy each active supervisor's own minimum."""
    by_person = {p['person_id']: p for p in available}
    rule = policy['definition']['rule']
    supervisors, trainees = companion_population(
        data, rule, shift, a, b, by_person, supervision,
        equivalence_policy=policy)
    if not include_credit or not supervisors:
        return dict.fromkeys(supervisors)
    pairs = defaultdict(dict)
    for pid in trainees:
        pairs[by_person[pid].get('supervisor_person_id')][pid] = 1
    return {pid: staffing_credit(data, policy, shift, a, b, pairs.get(pid, {}))
            for pid in sorted(supervisors)}


def staffing_counts(data, policy, shift, a, b, *, peers=None, presence=None, available=None, include_credit=True,
                    overlap_pairs=None, scheduled=None, already_matched=False, is_person_free=None):
    """One line's distinct-person staffing observations, including triggers and permitted overflow.

    `overlap_pairs`: bookings whose typed reason does not count for a minimum (DoubleBooked). A maximum counts everybody
    scheduled, so it never reads them."""
    rule, scope = policy['definition']['rule'], policy['definition']['scope']
    pooled = rule.get('aggregation', 'assignment') != 'assignment'
    peers = (staffing_peers(data, policy, a, b) if peers is None else peers) if pooled else [shift]

    def present(peer):
        if scheduled is not None and peer is shift:
            return scheduled
        return [p for p in peer['participants'] if any(lo <= a and b <= hi for lo, hi in (
            presence[(peer['id'], p['person_id'])] if presence is not None else presence_intervals(p)))]

    if rule['kind'] == 'minimum_cover':
        if rule.get('companion_count') == 'supervisor':
            definition = _effective_type_definition_view(data, shift)
            if available is None:
                available = rule_coverage_people(data, shift, a, b, presence=presence, definition=definition,
                                                 overlap_pairs=overlap_pairs)
            credits = companion_credits(data, policy, shift, a, b, available, definition.get('supervision'),
                                        include_credit=include_credit)
            if not credits:
                return []
            minimum = rule['minimum']
            required = minimum * len(credits)
            if not include_credit:
                return [{'required': required}]
            shortfalls = {pid: minimum - len(pairs) for pid, pairs in credits.items() if len(pairs) < minimum}
            return [{'required': required, 'available': required - sum(shortfalls.values()),
                     'supervisor_shortfalls': shortfalls}]
        if (rule.get('when_person_ids') or rule.get('when_conditions')) and not any(
                cover_trigger_ids(data, rule, peer, (p['person_id'] for p in present(peer))) for peer in peers):
            return []
        if not include_credit:
            return [{'required': rule['minimum']}]
        if (already_matched and not pooled and available is not None
                and (is_person_free if is_person_free is not None else person_free(scope))
                and not rule.get('when_person_ids') and not rule.get('when_conditions')
                and not rule.get('selection_order')
                and not (rule.get('credit_conditions') and rule.get('credit_minimum_others', 0))):
            return [{'required': rule['minimum'], 'available': len({p['person_id'] for p in available})}]
        people = {pid for peer in peers for pid in staffing_credit(data, policy, peer, a, b,
            {p['person_id']: 1 for p in (available if available is not None and peer['id'] == shift['id'] else
                rule_coverage_people(data, peer, a, b, presence=presence, overlap_pairs=overlap_pairs))})}
        focus = set(data['focus_ids']) if pooled else set()
        return [{'required': rule['minimum'], 'available': len(people),
                 **({'affected_shift_ids': sorted(s['id'] for s in peers if s['id'] in focus)} if pooled else {})}]

    groups = [(None, peers)]
    if rule.get('aggregation') == 'service':
        selected = scope.get('service_ids') or ([scope['service_id']] if scope.get('service_id') else shift['service_ids'])
        groups = [(service_id, [peer for peer in peers if service_id in peer['service_ids']])
                  for service_id in set(shift['service_ids']) & set(selected)]
    fast_max_people = (already_matched and not pooled
                       and (is_person_free if is_person_free is not None else person_free(scope)))
    observations = []
    for service_id, group in groups:
        if fast_max_people:
            people = {p['person_id'] for p in present(shift)}
        else:
            people = {p['person_id'] for peer in group for p in present(peer)
                      if scope_matches_throughout(data, scope, p['person_id'], peer, a, b)}
        detail = {'maximum': rule['maximum'], 'scheduled': len(people), **({'service_id': service_id} if service_id else {})}
        if rule.get('overflow_maximum', 0):
            ranks = set(rule['overflow_category_ids'])
            scope_data = safety_scope_inputs(data, rule)
            extra = min(rule['overflow_maximum'], sum(bool(ranks & categories_for(scope_data, pid, a, b)) for pid in people))
            detail.update(permitted_extra=extra, permitted_maximum=rule['maximum'] + extra)
        observations.append(detail)
    return observations


def workload_actual(rule, selected, a, b, zone):
    """Reserved hours or distinct duties in a workload window, including the existing grouping modes."""
    if rule['kind'] == 'max_hours':
        return [(None, union_hours([(max(a, c), min(b, d)) for _, _, c, d in selected if overlaps(a, b, c, d)]))]
    grouped = defaultdict(set)
    mode = rule.get('group_by', 'all')
    tz = zone_info(zone) if mode == 'weekday' else None
    for shift, p, c, _ in selected:
        if a <= c < b:
            key = c.astimezone(tz).weekday() if mode == 'weekday' else p.get('supervisor_person_id') if mode == 'supervisor' else None
            if mode != 'supervisor' or key:
                grouped[key].add(shift['id'])
    return [(key, len(duties)) for key, duties in grouped.items()] or [(None, 0)]


def workload_day_groups(selected, zone):
    """Reserved duties on each touched local day, shared by concrete and symbolic run counting."""
    days = defaultdict(list)
    tz = zone_info(zone)
    for row in selected:
        _, _, a, b, *_ = row
        day = a.astimezone(tz).date()
        last = (b - timedelta(microseconds=1)).astimezone(tz).date()
        while day <= last:
            days[day].append(row)
            day += timedelta(days=1)
    return days


def consecutive_day_count(rule, total, ordinary, *, max_of=max):
    """Overtime-only days may extend a run, but never reset it or excuse extra ordinary days."""
    extension = rule.get('overtime_extension_days', 0)
    return max_of(ordinary, total - extension) if extension else total


def workload_day_observations(selected, zone, decide=None):
    """Every consecutive-day prefix and its ordinary-day count (a mixed day is ordinary). `decide`: only those that end
    with a day on which this limit gives the number."""
    days = workload_day_groups(selected, zone)
    last = days if decide is None else workload_day_groups(decide, zone)
    run = []
    ordinary = 0
    for day in sorted(days):
        if not run or (day - run[-1]).days != 1:
            run, ordinary = [], 0
        run.append(day)
        ordinary += any(not row[1].get('overtime', False) for row in days[day])
        if day in last:
            yield tuple(run), ordinary


def workload_day_runs(selected, zone):
    """Every consecutive-day prefix, in the same order as workload validation."""
    yield from (run for run, _ in workload_day_observations(selected, zone))


def workload_weekend_groups(data, policy, pid, selected):
    """One bucket per actual worked weekend, shared by validation and CP-SAT."""
    rule, scope, zone = policy['definition']['rule'], counted_scope(policy), data['organisation']['timezone']
    weekends = defaultdict(list)
    all_day = every_day_all_day(scope)
    for row in selected:
        _, _, a, b, *_ = row
        intervals = ((a, b),) if all_day and a < b else scope_intervals(data, scope, pid, a, b)
        for first in presence_weekends(intervals, zone, rule):
            weekends[first].append(row)
    return weekends


def workload_weekend_runs(data, policy, pid, selected, focus, decide):
    """Every weekly prefix as (weekend date, overtime, focused) observations. `decide` (`deciding`; None: not replaced):
    only those that end with a weekend on which this limit gives the number."""
    weekends = workload_weekend_groups(data, policy, pid, selected)
    last = weekends if decide is None else workload_weekend_groups(data, policy, pid, decide)
    run = []
    for first in sorted(weekends):
        rows = weekends[first]
        observation = (first, any(row[1].get('overtime', False) for row in rows), any(row[0]['id'] in focus for row in rows))
        run = run + [observation] if run and (first - run[-1][0]).days == 7 else [observation]
        if first in last:
            yield tuple(run)


def workload_weekend_violations(data, policy, pid, selected, focus, decide):
    """Each excess weekend window, with the same overtime and focus gates as validation."""
    rule, zone = policy['definition']['rule'], data['organisation']['timezone']
    for run in workload_weekend_runs(data, policy, pid, selected, focus, decide):
        window = run[-(rule['maximum'] + 1):]
        if (len(window) > rule['maximum'] and any(focused for _, _, focused in window)
                and (not rule['overtime_only'] or any(overtime for _, overtime, _ in window))):
            yield (local_midnight(window[0][0], zone),
                   local_midnight(window[-1][0] + timedelta(days=rule['weekend_days']), zone), len(window))


def workload_predecessors(selected):
    """Start-ordered work paired with the latest occupied end; keep its source row."""
    previous = None
    for current in selected:
        if previous is not None:
            yield previous, current
        if previous is None or current[3] >= previous[3]:
            previous = current


def answers_for_rest(between, one, two, names):
    """Whether work between two duties that are too close speaks for them, so that a rest limit need not name the pair.

    It does when each of the two is too close to that work as well, in a pair the limit names: the limit names the work
    itself, or both duties. Work it does not concern (external, of another department, unnamed) hides nothing else.
    This never depends on which rota is checked: focus only chooses the pairs that are shown."""
    return names(between) or names(one) and names(two)


def hidden_rest_gaps(rule, selected, names, pair_match=None):
    """Pairs too close for a rest limit that stand behind work which does not answer for them (`answers_for_rest`).

    `workload_predecessors` compares each duty with the work that ends last before it. When the limit does not name that
    work, the walk goes back from it: an unnamed duty meets the last named one, a named duty all since the last named."""
    recent = []  # Work less than the limit's hours before the current start, by end; equal ends keep start order.
    for current in selected:
        while recent and duration_hours(recent[0][3], current[2]) >= rule['hours']:
            recent.pop(0)
        if len(recent) > 1 and (pair_match is not None or not names(recent[-1])):
            named = names(current)
            for previous in reversed(recent[:-1]):
                if pair_match is not None:
                    if pair_match(previous, current):
                        yield previous, current
                    if pair_match(previous, recent[-1]) and pair_match(recent[-1], current):
                        break
                else:
                    last = names(previous)
                    if last != named:
                        yield previous, current
                    if last:
                        break
        insort(recent, current, key=lambda row: row[3])


def workload_gap_blockers(selected, index, *, limit=None):
    """Optional rows that replace this source in the latest-end sweep (equal ends use the later row)."""
    end = selected[index][3]
    stop = len(selected) if limit is None else min(limit, len(selected))
    result = [(i, selected[i][4]) for i in range(index) if selected[i][3] > end]
    result.extend((i, selected[i][4]) for i in range(index + 1, stop) if selected[i][3] >= end)
    return result


def _pair_parts(row):
    """Read a workload row without changing the caller's tuple or snapshot."""
    if isinstance(row, dict):
        return row, None, aware(row.get('start')), aware(row.get('end'))
    shift, participant, start, end, *_ = row
    return shift, participant, start, end


def _pair_base_policy(policy):
    """Keep person and time scope while leaving session selection to a directional condition."""
    scope = policy['definition'].get('scope') or {}
    base = {key: value for key, value in scope.items()
            if key not in {'service_id', 'service_ids', 'location_id', 'assignment_type_id', 'conditions'}}
    return {**policy, 'definition': {**policy['definition'], 'scope': base}}


def pair_matches(data, policy, pid, prev_row, next_row):
    """Match one ordered duty pair against a rest or succession policy.

    Directional ``from_where`` and ``to_where`` conditions replace the old symmetric scope.  An omitted target side
    deliberately matches every duty, which keeps cross-service next-day safety checks intact.  Rules without either
    field retain their historical "either duty names the pair" behaviour.
    """
    rule = policy['definition']['rule']
    prev, _, prev_start, prev_end = _pair_parts(prev_row)
    nxt, _, next_start, next_end = _pair_parts(next_row)
    if not prev or not nxt:
        return False
    directional = 'from_where' in rule or 'to_where' in rule
    if not directional:
        return (policy_applies(data, policy, pid, prev, prev_start, prev_end)
                or policy_applies(data, policy, pid, nxt, next_start, next_end))

    base_policy = _pair_base_policy(policy)

    from_where = rule.get('from_where') if 'from_where' in rule else None
    to_where = rule.get('to_where') if 'to_where' in rule else None
    if from_where is None:
        source_matches = policy_applies(data, policy, pid, prev, prev_start, prev_end)
    else:
        source_matches = (policy_applies(data, base_policy, pid, prev, prev_start, prev_end)
                          and session_matches(data, {'conditions': from_where}, prev))
    if not source_matches:
        return False
    if to_where is None:
        return True
    return (policy_applies(data, base_policy, pid, nxt, next_start, next_end)
            and session_matches(data, {'conditions': to_where}, nxt))


def pair_scope(data, policy, pid):
    """Compatibility reader for callers that need to know whether one row is named."""
    known = {}

    def names(row):
        shift, _, a, b = _pair_parts(row)
        if not shift or shift.get('assignment_type_id') is None:
            return False
        key = shift['id'], a, b
        if key not in known:
            known[key] = policy_applies(data, policy, pid, shift, a, b)
        return known[key]
    return names


def rest_required_hours(rule):
    """Required gap in hours for a rest or travel-buffer limit, shared by `workload_gaps` and prechecks."""
    return rule['hours'] if rule['kind'] == 'min_rest' else rule['minutes'] / 60


def shortest_rest_hours(data, pid, mine, start, end):
    """Shortest elapsed rest in hours between [start, end) and any other work of `pid` (institutional duties in `mine`
    and external commitments), measured identically to `workload_gaps`. Returns `None` when `pid` has no other work."""
    prev_end = next_start = None
    for _, _, a, b in mine:
        if a < start or (a == start and b <= end):
            if prev_end is None or b > prev_end:
                prev_end = b
        else:
            if next_start is None or a < next_start:
                next_start = a
    if data.get('availability'):
        for r in person_rows(data, 'availability', pid):
            if r['kind'] != 'external_commitment':
                continue
            a, b = aware(r['start']), aware(r['end'])
            if a < start or (a == start and b <= end):
                if prev_end is None or b > prev_end:
                    prev_end = b
            else:
                if next_start is None or a < next_start:
                    next_start = a
    before = duration_hours(prev_end, start) if prev_end is not None else None
    after = duration_hours(end, next_start) if next_start is not None else None
    if before is None:
        return after
    if after is None:
        return before
    return before if before <= after else after


def workload_gaps(data, rule, selected, focus, names=None, *, policy=None, pid=None):
    """Latest-end rest/travel gaps beside a focus duty, with the scope (`pair_scope`), ancestor and unknown-place gates."""
    kind = rule['kind']
    data = safety_scope_inputs(data, rule)
    required = rest_required_hours(rule)
    pairs = workload_predecessors(selected)
    # Rest looks behind work the limit does not name; travel does not. After an unnamed short duty C between the named
    # places A and B the person sets out from C, not from A, so A-C-B holds no journey A-B and gives no finding for it.
    directional = policy is not None and ('from_where' in rule or 'to_where' in rule)
    if names is not None and kind == 'min_rest':
        pairs = chain(pairs, hidden_rest_gaps(
            rule, selected, names,
            (lambda previous, current, data=data, policy=policy, pid=pid: pair_matches(
                data, policy, pid, previous, current)) if directional else None))
    for previous, current in pairs:
        s, _, _, b = previous
        t, _, c, _ = current
        if s['id'] not in focus and t['id'] not in focus:
            continue
        if names is not None and not (pair_matches(data, policy, pid, previous, current)
                                      if directional else names(previous) or names(current)):
            continue
        unknown = kind == 'travel_buffer' and (not s['location_id'] or not t['location_id'])
        if kind == 'travel_buffer' and not unknown and not (
                rule['from_location_id'] in ancestor_ids(data, s['location_id'])
                and rule['to_location_id'] in ancestor_ids(data, t['location_id'])):
            continue
        yield {'previous': s, 'current': t, 'start': min(b, c), 'end': max(b, c),
               'actual_hours': duration_hours(b, c), 'required_hours': required, 'unknown_location': bool(unknown)}


def supervision_capacity(data, rule, paired, a, b, *, supervisor_id):
    """Named trainee counts, permitted overflow and the exact trainee rows that counted."""
    data = safety_scope_inputs(data, rule)
    selected = set(rule['trainee_category_ids'])
    counted = [p for p in paired if not selected or selected.intersection(categories_for(data, p['person_id'], a, b))]
    overflow_ranks = set(rule.get('overflow_category_ids', []))
    extra = min(rule.get('overflow_maximum', 0), sum(bool(overflow_ranks.intersection(
        categories_for(data, p['person_id'], a, b))) for p in counted))
    detail = {'maximum': rule['maximum'], 'scheduled': len(counted)}
    if rule.get('overflow_maximum', 0):
        detail.update(supervisor_person_id=supervisor_id, permitted_extra=extra, permitted_maximum=rule['maximum'] + extra)
    return detail, counted


def supervision_counts(data, policy, shift, a, b, *, available=None):
    """Capacity observations for qualified supervisors reached by this rule on an interval."""
    definition = _effective_type_definition_view(data, shift)
    rule, supervision = policy['definition']['rule'], definition.get('supervision')
    if not supervision or rule['mode'] != 'capacity':
        return []
    available = rule_coverage_people(data, shift, a, b, definition=definition) if available is None else available
    trainees = [p for p in available if is_trainee(data, supervision, p, a, b, shift)]
    rows = []
    for supervisor in available:
        pid = supervisor['person_id']
        if qualified_supervisor(data, shift, supervisor, a, b, definition=definition) and policy_applies(data, policy, pid, shift, a, b):
            detail, _ = supervision_capacity(data, rule, [p for p in trainees if p.get('supervisor_person_id') == pid],
                                             a, b, supervisor_id=pid)
            rows.append((pid, detail))
    return rows


def workload_selected(data, policy, pid, entries):
    """The counted institutional duties and external duties lacking the classification this rule needs."""
    rule, scope = policy['definition']['rule'], counted_scope(policy)
    kind = rule['kind']
    entries = week_parts(data, policy, entries)
    if kind == 'min_rest':
        selected = list(entries)
    elif kind == 'travel_buffer':
        # The limit names one duty of a pair (`pair_scope`); the other can be of any type, place or time.
        selected = [row for row in entries if rule.get('include_overtime', True) or not row[1].get('overtime', False)]
    else:
        include_ot = rule.get('include_overtime', True)
        wm_cache = data.get('_workload_matches_cache')
        fast_all = False
        if wm_cache is not None:
            entry = wm_cache.get(id(policy))
            if entry is not None and entry[0] is policy and entry[3] and entry[4] and entry[5] is None and entry[6] is None:
                fast_all = True
        if fast_all and include_ot:
            selected = list(entries)
        elif fast_all:
            selected = [row for row in entries if not row[1].get('overtime', False)]
        else:
            selected = [(s, p, a, b) for s, p, a, b in entries
                        if workload_matches(data, policy, pid, s, a, b)
                        and (include_ot or not p.get('overtime', False))]
    unknown = []
    has_external = False
    if data.get('availability'):
        for r in person_rows(data, 'availability', pid):
            if r['kind'] != 'external_commitment':
                continue
            a, b = aware(r['start']), aware(r['end'])
            if kind != 'min_rest' and not workload_matches(data, policy, pid, None, a, b):
                continue
            if kind != 'min_rest' and (rule.get('overtime_only') or rule.get('group_by') == 'supervisor'
                    or scope.get('service_id') or scope.get('service_ids') or scope.get('location_id')
                    or scope.get('assignment_type_id')
                    or scope.get('weekdays', list(range(7))) != list(range(7))
                    or scope.get('start_time', '00:00') != '00:00' or scope.get('end_time', '24:00') != '24:00'
                    or not rule.get('include_overtime', True) or has_session_lines(scope_tree(scope))):
                unknown.append(r)
            else:
                has_external = True
                selected.append(({'id': 'external:' + r['id'], 'location_id': None, 'service_ids': []},
                                 {'person_id': pid, 'overtime': False}, a, b))
    if has_external or (len(selected) > 1 and any(
            selected[i][2] > selected[i + 1][2] or (selected[i][2] == selected[i + 1][2] and selected[i][3] > selected[i + 1][3])
            for i in range(len(selected) - 1))):
        selected.sort(key=lambda row: (row[2], row[3]))
    return selected, unknown


def participation_start_day(participant, zone):
    """Next-day combinations use the person's participation start, in organisation time."""
    return aware(participant["start"]).astimezone(zone_info(zone)).date()


def forbidden_transition_concerns(rule, assignment_type_id):
    """Whether a next-day combination limit can involve a duty of `assignment_type_id`."""
    return assignment_type_id in rule['from_type_ids'] or assignment_type_id in rule['to_type_ids']


def forbidden_transition_pairs(rule, rows, local, focus, names, pair_match=None):
    """Indexes of earlier and later participations in a prohibited next-day combination. `names`: see `pair_scope`."""
    following = defaultdict(list)
    for j, (shift, _, start, *_) in enumerate(rows):
        if shift.get('assignment_type_id') in rule['to_type_ids']:
            following[start.astimezone(local).date()].append(j)
    for i, (shift, participant, start, *_) in enumerate(rows):
        if shift.get('assignment_type_id') not in rule['from_type_ids']:
            continue
        for j in following[start.astimezone(local).date() + timedelta(days=1)]:
            later, next_participant = rows[j][:2]
            if ((shift['id'] in focus or later['id'] in focus)
                    and (not rule.get('overtime_only') or participant['overtime'] or next_participant['overtime'])
                    and (pair_match(rows[i], rows[j]) if pair_match else (names(rows[i]) or names(rows[j])))):
                yield i, j


def is_open_extra_cover(definition):
    """Only the duty type's headcount minimum may remain advisory."""
    return definition.get('extra_cover', False) and definition.get('extra_cover_unfilled', 'open') == 'open'


def weakens_type_staffing(before, after):
    """Test the binding staffing limits between consecutive elapsed-time boundaries."""
    from math import inf
    from packages.contracts.schemas import RequirementSegment

    def spans(definition, longest=0):
        """The rows with their ends. A row that lasts until the longest duty also covers `longest`, if that is longer."""
        end_of_duty = maximum_duration_minutes(definition)
        until_end = max(end_of_duty, longest)
        open_cover = is_open_extra_cover(definition)
        defaults = RequirementSegment.model_fields
        return [(row.get('from_minute', defaults['from_minute'].default),
                 until_end if (row.get('to_minute') or end_of_duty) >= end_of_duty else row['to_minute'],
                 0 if open_cover else row.get('minimum', defaults['minimum'].default),
                 inf if row.get('maximum') is None else row['maximum'],
                 row.get('capabilities') or (), row.get('distinct_capability_seats', False))
                for row in definition.get('requirements') or ()]

    def bounds(rows, minute):
        floor, cap = 0, inf
        skills = {}
        distinct_groups = []
        for start, end, minimum, maximum, clauses, distinct in rows:
            if not start <= minute < end:
                continue
            floor, cap = max(floor, minimum), min(cap, maximum)
            seats = defaultdict(int)
            for clause in clauses:
                skill, count = clause['capability_id'], clause['minimum']
                skills[skill] = max(skills.get(skill, 0), count)
                if distinct:
                    seats[skill] += count
            if seats:
                distinct_groups.append(seats)
        return floor, cap, skills, distinct_groups

    # Open extra cover gates every floor (skills, seats, team leads) on someone being booked, so switching to it is a reduction.
    if not is_open_extra_cover(before) and is_open_extra_cover(after):
        return True
    # Longer duties than before keep the limits that lasted until the end of the longest one.
    old, new = spans(before, maximum_duration_minutes(after)), spans(after)
    if old == new:
        return False
    for minute in {point for start, end, *_ in old + new for point in (start, end)}:
        old_floor, old_cap, old_skills, old_groups = bounds(old, minute)
        new_floor, new_cap, new_skills, new_groups = bounds(new, minute)
        if new_floor < old_floor or new_cap > old_cap:
            return True
        if any(new_skills.get(skill, 0) < count for skill, count in old_skills.items()):
            return True
        # Keep each simultaneous match together when comparing seats in overlapping segments.
        for required in old_groups:
            total = sum(required.values())
            if not any(sum(min(available.get(skill, 0), count) for skill, count in required.items()) == total
                       for available in new_groups):
                return True
    return False


def check_contracts():
    """Contracts binding complete stored checks and their read projections."""
    from .quotas import METRIC_VERSION
    from .coverage import COVERAGE_CONTRACT
    return {'block_quota': METRIC_VERSION, 'programmes': 'programmes-v1', 'cover_places': COVERAGE_CONTRACT}


class TrialPresence(dict):
    """Load presence only for the checked duties and the peers their checks read."""

    def __init__(self, shifts):
        super().__init__()
        self.shifts = shifts

    def load(self, shift):
        invalid = []
        for person in shift['participants']:
            pid = person['person_id']
            try:
                intervals = presence_intervals(person)
            except ValueError:
                intervals = []
                invalid.append(pid)
            self[shift['id'], pid] = intervals
        return invalid

    def __missing__(self, key):
        self.load(self.shifts[key[0]])
        return dict.__getitem__(self, key)


class DoubleBooked:
    """The (duty, person) bookings whose typed reason does not count: the person has another booking at the same time.

    Both overlapping bookings are in it, unlike the one duty that reports the overlap, so cover shared by both duties
    cannot count the person through the other one. A caller that already holds each person's bookings passes `bookings`
    (person to (duty, booking, start, end) rows); otherwise the first question reads the people with a typed reason.
    One check asks about the same booking for every part of a duty, so each answer is kept."""

    def __init__(self, shifts, bookings=None):
        self.shifts, self.bookings, self.known, self.answers = shifts, bookings or self._reasoned, None, {}

    def _reasoned(self, pid):
        if self.known is None:
            from .assignment_override import has_override_reason
            reasoned = {p['person_id'] for s in self.shifts for p in s['participants'] if has_override_reason(p)}
            self.known = defaultdict(list)
            for shift in self.shifts if reasoned else ():
                for p in shift.get('participants') or ():
                    if p['person_id'] in reasoned:
                        start, end = p.get('start') or shift.get('start'), p.get('end') or shift.get('end')
                        if start is not None and end is not None:
                            self.known[p['person_id']].append((shift, p, aware(start), aware(end)))
        return self.known.get(pid, ())

    def __contains__(self, key):
        if key not in self.answers:
            sid, pid = key
            rows = self.bookings(pid)
            self.answers[key] = any(overlaps(a, b, c, d) for own, _, a, b in rows if own['id'] == sid
                                    for other, _, c, d in rows if other['id'] != sid)
        return self.answers[key]


def incremental_edit_scope(data, before, previous, rule_sources):
    """Reuse only a complete check of the exact pre-edit schedule and current non-edit inputs."""
    from .finding_causes import DIAGNOSTIC_VERSION
    from .input_manifest import FIELDS, manifest, project, shift_input
    from .validation_scope import assignment_scope

    workspace = data.get('workspace')
    prior = before.get('workspace')
    stamp = previous.get('input_manifest') or {}
    current = data.get('input_manifest') or {}
    prior_components = stamp.get('components') or {}
    prior_sources = (previous.get('fix_list_context') or {}).get('sources')
    if (not workspace or not prior or data.get('operational') or previous.get('scope')
            or previous.get('engine_version') != ENGINE_VERSION or previous.get('contracts') != check_contracts()
            or previous.get('diagnostic_version') != DIAGNOSTIC_VERSION or not previous.get('evaluated_at')
            or not isinstance(previous.get('_session_parts'), list) or not isinstance(previous.get('_person_parts'), dict)
            or project(prior, FIELDS['workspace']) != project(workspace, FIELDS['workspace'])
            or stamp.get('format') != current.get('format')
            or not prior_components or not current.get('components')
            or any(value != prior_components.get(key)
                   for key, value in current.get('components', {}).items() if key != 'content')
            or previous.get('fingerprint') != stamp.get('token')
            or prior_sources is None or list(prior_sources.items()) != list(rule_sources.items())):
        return None

    focus = set(data['focus_ids'])
    prior_ids = {shift['id'] for shift in before['shifts']}
    # A stored check without its coverage rows (older stored shape) cannot be merged; check in full.
    coverage = previous.get('coverage')
    if not isinstance(coverage, list) or {row['shift_id'] for row in coverage} != prior_ids:
        return None
    own = [shift for shift in data['shifts'] if shift['id'] in focus]
    others = [shift for shift in data['shifts'] if shift['id'] not in focus]
    old = with_series_state({**data, 'shifts': before['shifts'] + others,
                             'workspace': prior, 'focus_ids': prior_ids})
    if any(shift['assignment_type_id'] not in data['types'] for shift in old['shifts']):
        return None
    old_stamp = manifest(old)
    if any(stamp.get(key) != old_stamp[key] for key in ('token', 'components', 'dirty_hint')):
        return None

    was = {row['id']: shift_input(row) for row in old['shifts'] if row['id'] in prior_ids}
    now = {row['id']: shift_input(row) for row in own}
    was_reasons = {row['id']: {p['id']: p.get('override_reason') for p in row.get('participants', ())}
                   for row in old['shifts'] if row['id'] in prior_ids}
    now_reasons = {row['id']: {p['id']: p.get('override_reason') for p in row.get('participants', ())}
                   for row in own}
    touched = {sid for sid in was.keys() | now.keys()
               if was.get(sid) != now.get(sid) or was_reasons.get(sid) != now_reasons.get(sid)}
    changed_before = [row for row in old['shifts'] if row['id'] in touched]
    changed_after = [row for row in own if row['id'] in touched]
    scope = assignment_scope(data, changed_before, changed_after)
    scope['shifts'].update(touched)
    people = set()
    any_setup_changed = False
    for sid in touched:
        old_input, new_input = was.get(sid, {}), now.get(sid, {})
        old_people = {row['id']: row for row in old_input.get('participants', ())}
        new_people = {row['id']: row for row in new_input.get('participants', ())}
        fields = (old_input.keys() | new_input.keys()) - {'revision', 'participants'}
        setup_changed = (sid not in was or sid not in now
                         or any(old_input.get(key) != new_input.get(key) for key in fields))
        if setup_changed:
            any_setup_changed = True
        for assignment_id in old_people.keys() | new_people.keys():
            before_row, after_row = old_people.get(assignment_id), new_people.get(assignment_id)
            if (setup_changed or before_row != after_row
                    or was_reasons.get(sid, {}).get(assignment_id) != now_reasons.get(sid, {}).get(assignment_id)):
                people.update(row['person_id'] for row in (before_row, after_row) if row is not None)
    # Each edited person keeps their whole duty horizon for window and adjacent-duties rules.
    scope['people'] = people
    # A leave finding names all of the person's duties during leave, even on other dates.
    leave_people = {row['person_id'] for row in data.get('availability', ())
                    if row['kind'] == 'approved_leave'} & scope['people']
    if leave_people:
        scope['shifts'].update(row['id'] for row in own
                               if any(p['person_id'] in leave_people for p in row['participants']))
    return {**scope, 'previous': previous, 'complete': True, 'assignment_only': not any_setup_changed}


def _merge_session_checks(partial, shifts, findings, coverage, session_start):
    previous = partial['previous']
    affected = partial['shifts']
    findings.extend(previous['findings'][index] for index in previous['_session_parts']
                    if previous['findings'][index]['shift_id'] not in affected)
    order = {shift['id']: index for index, shift in enumerate(shifts)}
    findings[session_start:] = sorted(findings[session_start:], key=lambda row: order[row['shift_id']])
    coverage.extend(row for row in previous['coverage'] if row['shift_id'] not in affected)
    # Whole checks append inactive rows in input order after all active coverage.
    coverage.sort(key=lambda row: (row['status'] in {'cancelled', 'closed'}, order[row['shift_id']]))


def evaluate(data: dict, *, quota_only=False, session_cache=None, explain_findings=True, session_parts=False,
             trial_cache=None, workload_hours_cache=None, quota_source=None, quota_goals=False, goal_source=None,
             include_fairness_goals=True, draft_assignment_save=False, _skip_rounds=None, _round_proof=None,
             allocation_round_source=None, apply_round_source=None, _ranked_proof=None, previous_scope=None,
             session_focus=None, _person_blockers_only=False) -> dict:
    """`session_cache`: private to assignment-copy trials on one otherwise immutable snapshot.
    Reuse unchanged sessions' checks; department reports remain fresh.
    Internal decision/score trials may omit cause/hint decoration; all constraint checks still run.
    `session_parts` records private session indices and person-rule findings for assignment-only edits.
    Complete partials retain other people's findings and refresh every cross-person report.
    Greedy's private person-duty lookup belongs to an assignment-only trial. It needs only
    mandatory personal rules, because advisory workload observations do not guide placements.
    `trial_cache` reuses personal rule checks and quota attribution for unchanged duties. Rebuild it after any fact,
    rule or session setup edit; participant edits and focus changes are checked by their complete signatures.
    `workload_hours_cache` shares only interval arithmetic across the snapshots in one catalogue comparison.
    Staffing can supply full quota and standalone goal inputs for a reduced trial, and collect their baseline together.
    Pending draft moves can defer the fairness goal report while retaining staffing and mandatory checks.
    Draft assignment save admission may defer explicitly allowed limits. Its scope has no authority to clear the rota."""
    from .generation import allocation_overtime_allowed
    from .draft_assignment_rules import defer_draft_assignment_rule
    from .rule_lines import read_quality_for
    # Rule resolution refreshes diagnostics for this policy set. Preserve the caller's captured evidence.
    read_quality = dict(read_quality_for(data))
    # A published rota whose rules are not all known (apps/api/publication_rules.py): every new check of it says so.
    rules_note = {'rules_note': data['_rules_note']} if data.get('_rules_note') else {}
    # Private to participant-only trials on one otherwise immutable snapshot. Keep only each person's latest state.
    person_cache = trial_cache.setdefault('people', {}) if trial_cache is not None else None
    contribution_cache = trial_cache.setdefault('quota_contributions', {}) if trial_cache is not None else None
    on_scoped_cover_gap = data.get('_on_scoped_cover_gap')
    overlap_witness = data.get('_overlap_witness')
    if overlap_witness is not None:
        overlap_witness.clear()
    check = data.get('_check_budget', lambda: None)
    check()
    # Proposals must not split coverage or consume evaluation work. Keep the
    # source snapshot intact for fingerprints, review previews and evidence.
    # Time windows depend on scopes, dates and memberships only, never on who is on a session: shared within this
    # check, or across the checks of one scheduling run that passes its own cache.
    # Immutable swap trials change participants only; their snapshot already projected recurring-session state,
    # unless any session carries capacity-slot evidence whose projection depends on assigned participants.
    src_data = data
    has_active_policies = '_active_policies' in data
    series_cache = data.get('_series_state_cache')
    has_prepared_state = (has_active_policies and ('_person_rows' in data or series_cache is not None)
                          and not (series_cache is not None and series_cache.get('has_capacity_evidence')))
    incoming_token = data.fact_token if type(data) is EvaluationSnapshot and has_active_policies else None
    data = dict(data if has_prepared_state else with_series_state(data))
    raw_policies = data['policies']
    person_shifts = (data.get('_partial') or previous_scope or {}).get('person_shifts')
    policies = data.get('_active_policies')
    if policies is None:
        policies = active_rules(data['policies'], context=data, read_quality=read_quality)
    if incoming_token is not None and policies is not raw_policies:
        incoming_token = None
    qualification_cache = {}
    policies_by_id = {policy['id']: policy for policy in policies}
    reuse_sup = bool(data.get('_reuse_supervision_commitments'))
    sup_commitments = (data.get('_supervision_commitments') if reuse_sup
                       else supervision_commitments(data) if quota_only
                       else {} if person_shifts is not None
                       else defaultdict(list))
    cache_source = src_data if incoming_token is not None else data
    _scope_matches = bound_fact_cache(data.get("_scope_matches_cache"), cache_source) if has_active_policies else None
    _categories = bound_fact_cache(data.get("_categories_cache"), cache_source) if has_active_policies else None
    _capabilities = bound_fact_cache(data.get("_capabilities_cache"), cache_source) if has_active_policies else None
    q_failures = (trial_cache.get('qualification_failures')
                  if trial_cache is not None and incoming_token is not None else None)
    if q_failures is not None and q_failures[0] == incoming_token:
        qualification_failures_cache = q_failures[1]
    else:
        qualification_failures_cache = {}
        if trial_cache is not None and incoming_token is not None:
            trial_cache['qualification_failures'] = (incoming_token, qualification_failures_cache)
    data_payload = {**data, "policies": policies, "_active_policies": policies,
            "_person_rows": (data["_person_rows"]
                             if ("_person_rows" in data and ("_series_state_cache" in data or has_active_policies))
                             else index_person_rows(data)),
            "_policy_applies_cache": data.get("_policy_applies_cache", {}),
            "_policy_applies_people": True,
            "_workload_matches_cache": data.get("_workload_matches_cache", {}),
            "_allocation_match_cache": data.get("_allocation_match_cache", {}),
            "_scope_interval_cache": data.get("_scope_interval_cache", {}),
            "_bucket_keys_cache": data.get("_bucket_keys_cache", {}), "_person_dates_cache": data.get("_person_dates_cache", {}),
            "_staffing_selection_cache": data.get("_staffing_selection_cache", {}),
            "_cover_trigger_cache": data.get("_cover_trigger_cache", {}),
            "_restriction_index_cache": data.get("_restriction_index_cache", {}),
            # Restriction intervals can include leave-buffer availability; own them per evaluation.
            "_restriction_interval_cache": {},
            "_scope_matches_cache": {} if _scope_matches is None else _scope_matches,
            "_line_index_cache": data.get("_line_index_cache", {}),
            # Dated qualification is assignment-independent; never carry it across evaluations or edits.
            "_qualification_cache": qualification_cache,
            # Evidence may reuse successful qualification only inside this fresh evaluation.
            "_qualification_evidence_cache": qualification_cache,
            "_qualification_failures_cache": qualification_failures_cache,
            "_participation_cache": {},
            "_series_candidate_cache": {},
            "_coverage_availability_cache": {},
            "_coverage_availability_owned": True,
            # Absence answers read dated rotations and availability; own them per evaluation.
            "_candidate_absence_cache": {},
            "_categories_cache": {} if _categories is None else _categories,
            "_capabilities_cache": {} if _capabilities is None else _capabilities,
            "_eval_location_authorities": {},
            "_supervision_commitments": sup_commitments}
    data = snapshot_with_token(EvaluationSnapshot, data_payload, incoming_token)
    if (incoming_token is not None and has_prepared_state
            and type(data) is EvaluationSnapshot and type(src_data) is EvaluationSnapshot):
        src_data.share_answers(data)
    if '_date_set_cache' not in data:
        from .date_sets import prepare_date_sets
        data['_date_set_cache'] = prepare_date_sets(data)
    if not (incoming_token is not None and '_leadership_policies' in data and '_leadership_cache' in data):
        leadership.prepare(data)
    counted_policies = data['_counted_policies'] if '_counted_policies' in data else counting_views(data, data['policies'])
    pidx_entry = (trial_cache.get('eval_policy_index') if trial_cache is not None else None) or data.get('_eval_policy_index')
    if pidx_entry is not None and pidx_entry[0] is policies and pidx_entry[1] is counted_policies:
        eval_pidx = pidx_entry[2]
    else:
        p_service_caps = any(p['status'] == 'active' and p['definition']['rule'].get('aggregation') == 'service'
                             for p in policies)
        p_pooled_cover = [p for p in policies if p['status'] == 'active'
                          and p['definition']['rule'].get('aggregation') == 'service_group']
        p_shape_policies = [(idx, p) for idx, p in enumerate(counted_policies)
                            if p['definition']['rule']['kind'] in SHAPE_KINDS]
        p_restrictions = [(p, named_people(p["definition"]["scope"])) for p in policies
                          if p["definition"]["rule"]["kind"] == "restriction"]
        p_staffing = [p for p in counted_policies
                      if p['definition']['rule']['kind'] in STAFFING_RULE_KINDS | {'staffing_combinations'}]
        p_sup_limits = [p for p in counted_policies if p['definition']['rule']['kind'] == 'supervision_limit']
        p_spread = [p for p in counted_policies if p['definition']['rule']['kind'] == 'spread_evenly']
        p_person_all, p_person_shared, p_person_by_pid = [], [], defaultdict(list)
        for policy_index, policy in enumerate(counted_policies):
            rule = policy["definition"]["rule"]
            kind = rule["kind"]
            if policy["status"] != "active" or kind in NOT_PERSON_RULES:
                continue
            named = named_people(policy["definition"]["scope"])
            counting = (json.dumps({key: value for key, value in rule.items() if key != 'hours'}, sort_keys=True, default=str)
                        if kind == 'max_hours' else None)
            row_entry = (policy_index, policy, named, counting)
            p_person_all.append(row_entry)
            if named is None:
                p_person_shared.append(row_entry)
            else:
                for npid in named:
                    p_person_by_pid[npid].append(row_entry)
        eval_pidx = {
            'policies_by_id': {policy['id']: policy for policy in policies},
            'service_caps': p_service_caps,
            'pooled_cover': p_pooled_cover,
            'shape_policies': p_shape_policies,
            'restrictions': p_restrictions,
            'staffing': p_staffing,
            'supervision_limits': p_sup_limits,
            'spread_policies': p_spread,
            'has_weekly_spread': any(p['definition']['rule'].get('within') in {'calendar_week', 'week', 'rota'} for p in p_spread),  # noqa: E501
            'has_sup_continuity': any(p['definition']['rule']['kind'] == 'supervision_continuity' for p in counted_policies),
            'has_handover': any(p['definition']['rule']['kind'] == 'handover_overlap' for p in policies),
            'has_allocation_order': any(
                (rule := p['definition']['rule'])['kind'] == 'allocation_preference'
                and rule.get('session_priority') and not rule.get('strict_weekly_group')
                for p in policies),
            'has_lead_turns': any(p['definition']['rule'].get('aim') == 'least_used_lead' for p in policies),
            'person_all': p_person_all,
            'person_shared': p_person_shared,
            'person_by_pid': p_person_by_pid,
        }
        if trial_cache is not None:
            trial_cache['eval_policy_index'] = (policies, counted_policies, eval_pidx)
    policies_by_id = eval_pidx['policies_by_id']
    if trial_cache is not None and '_quota_policies' not in data:
        from .quotas import applicable_policies
        # Expanded rolling/calendar windows need stable identities, bounded by this immutable batch's rules.
        if 'quota_policies' not in trial_cache:
            trial_cache['quota_policies'] = applicable_policies(data)
        data['_quota_policies'] = trial_cache['quota_policies']
    zone = data["organisation"]["timezone"]
    focus = set(data["focus_ids"])
    data['_focus_set'] = focus
    workspace = data.get("workspace")
    rota_start, rota_end = ((local_midnight(str(workspace[k]), zone)
                             for k in ("starts_on", "ends_on")) if workspace else (None, None))
    shifts = [s for s in data["shifts"] if not inactive(s)]
    shifts_by_id = {s['id']: s for s in shifts}
    # A scheduling run's re-check (generation.py): only the session checks of these sessions and the person checks of
    # these people, each exactly as a whole check computes them (every session stays in view); department-wide reports
    # that are participant-independent or advisory only are left out. Swap previews also request resource checks.
    partial = data.get("_partial") if previous_scope is None else previous_scope
    if partial and partial.get("complete") and partial["previous"].get("contracts") != check_contracts():
        partial = None
    complete_partial = partial is not None and partial.get('complete', False)
    assert not draft_assignment_save or (partial is not None and not complete_partial and not quota_only)
    trial_people = partial['people'] if person_shifts is not None else None
    checked_sessions = (shifts if partial is None and session_focus is None
                        else [s for s in shifts if (partial is None or s['id'] in partial['shifts'])
                              and (session_focus is None or s['id'] in session_focus)])
    setup_cache = (partial.get('setup_cache') if partial is not None else None) or data.get('_setup_cache')
    service_caps = eval_pidx['service_caps']
    service_shifts = defaultdict(list)
    if service_caps:
        for shift in shifts:
            for service_id in shift['service_ids']:
                service_shifts[service_id].append(shift)
    pooled_cover = eval_pidx['pooled_cover']
    # Swap previews opt in: each trial sees every context participant's presence, so an unchanged session keeps
    # the signature reuse below. Other partial re-checks see a reduced presence and never reuse sessions.
    reuse_partial = partial is not None and partial.get('reuse_sessions', False) and person_shifts is None
    # These session checks read other sessions' participants; keep their full evaluation.
    if ((partial is not None and not complete_partial and not reuse_partial) or quota_only or on_scoped_cover_gap is not None
            or (data.get('skip_coverage') and not data.get('_allow_session_cache_with_skip_coverage'))
            or service_caps or pooled_cover):
        session_cache = None
    supervision_qualification = (data.view(_supervision_commitments={})
                                 if hasattr(data, 'view') else {**data, '_supervision_commitments': {}})
    # Resource and opening checks share the session cache's lifetime and snapshot under their own key.
    resource_replay = session_cache.setdefault(('resources',), {}) if session_cache is not None else None
    findings, coverage = [], []
    seen, added_keys = set(), []
    changed_types = {}
    tightened_types = set()
    from .finding_causes import FindingCauses, COVERAGE_CODES
    if explain_findings and '_overtime_originals' not in data:
        # Ordinary duties can earn overtime-only credit through a catalogue offer.
        data['_overtime_originals'] = {p['id']: p for p in raw_policies}
    causes = FindingCauses(data) if explain_findings else None
    lead_diag_cache = {}
    # Assignment-only candidate trials need the finding outcome, while their aggregate lead
    # rejection explanation is discarded by staffing. Avoid rebuilding diagnostic boundaries
    # for every candidate trial. The complete rota check still emits the diagnostics.
    skip_lead_diagnostics = bool(data.get('_skip_lead_diagnostics'))

    def tightening_caused(shift_id, code, detail, a, b):
        if shift_id not in shifts_by_id:
            return False
        shift = shifts_by_id[shift_id]
        type_id = shift['assignment_type_id']
        if data.get('operational') and type_id not in tightened_types:
            return False
        issued = shift['type_snapshot']['definition']
        amended = not data.get('operational')
        effective = effective_issued_definition(issued, data['types'][type_id]['definition'], amended=amended)
        start = aware(shift['start'])
        requirements = [row for row in staffing_rows(data, shift, issued)
                        if start + timedelta(minutes=row.get('from_minute', 0)) <= a
                        and b <= (start + timedelta(minutes=row['to_minute'])
                                  if row.get('to_minute') is not None else aware(shift['end']))]
        current_requirements = [row for row in staffing_rows(data, shift, effective)
                                if start + timedelta(minutes=row.get('from_minute', 0)) <= a
                                and b <= (start + timedelta(minutes=row['to_minute'])
                                          if row.get('to_minute') is not None else aware(shift['end']))]
        if code in {'COVERAGE_GAP', 'CAPABILITY_GAP', 'DISTINCT_PERSON_GAP'}:
            available = detail.get('available', 0)
            if code == 'COVERAGE_GAP':
                old = max((row.get('minimum', 0) for row in requirements), default=0)
                new = max((row.get('minimum', 0) for row in current_requirements), default=0)
            elif code == 'CAPABILITY_GAP':
                capability_id = detail.get('capability_id')
                old = max((clause.get('minimum', 0) for row in requirements
                           for clause in row.get('capabilities') or []
                           if clause.get('capability_id') == capability_id), default=0)
                new = max((clause.get('minimum', 0) for row in current_requirements
                           for clause in row.get('capabilities') or []
                           if clause.get('capability_id') == capability_id), default=0)
            else:
                old = max((sum(clause.get('minimum', 0) for clause in row.get('capabilities') or [])
                           for row in requirements if row.get('distinct_capability_seats')), default=0)
                new = max((sum(clause.get('minimum', 0) for clause in row.get('capabilities') or [])
                           for row in current_requirements if row.get('distinct_capability_seats')), default=0)
            return new > old and available >= old
        if code == 'MAXIMUM_PARTICIPANTS':
            old = min((row['maximum'] for row in requirements if row.get('maximum') is not None), default=None)
            new = min((row['maximum'] for row in current_requirements if row.get('maximum') is not None), default=None)
            return new is not None and new < (old if old is not None else float('inf')) and detail.get('scheduled', 0) <= (old if old is not None else detail.get('scheduled', 0))
        issued_supervision = issued.get('supervision') or {}
        effective_supervision = effective.get('supervision') or {}
        if amended and code in {'SUPERVISION_GAP', 'SUPERVISION_PAIRING'} and effective_supervision and (
                not issued_supervision or supervision_scope(issued_supervision) != supervision_scope(effective_supervision)):
            return True
        if code in {'SUPERVISOR_CAPACITY', 'SUPERVISION_GAP'}:
            old = issued_supervision.get('trainees_per_supervisor', 20)
            new = effective_supervision.get('trainees_per_supervisor', old)
            if new is None or old is not None and new >= old:
                return False
            if code == 'SUPERVISOR_CAPACITY':
                return old is None or detail.get('scheduled', 0) <= old
            trainees = detail.get('trainees', 0)
            return not (trainees > detail.get('qualified_supervisors', 0) * trainee_cap(old, trainees))
        if code == 'SUPERVISION_PAIRING':
            return not issued_supervision.get('require_pairing', False) and effective_supervision.get('require_pairing', False)
        return True

    staffing_keys = {}
    said_staffing_keys = {}

    def staffing_key(policy):
        key = id(policy)
        if key not in staffing_keys:
            staffing_keys[key] = staffing_policy_key(policy)
        return staffing_keys[key]

    def said_staffing_key(policy):
        key = id(policy)
        if key not in said_staffing_keys:
            said_staffing_keys[key] = reported_staffing_key(policy)
        return said_staffing_keys[key]

    def add(code, message, shift=None, person=None, a=None, b=None, severity="error", rule=None, extra=None,
            explanation=None, counted_trainees=None, earlier_place=None, evidence_state=None, lead_reading=None):
        policy = rule if isinstance(rule, dict) else policies_by_id.get(rule)
        if isinstance(rule, dict):
            line = rule.get('template_line') or {}
            older = bool(rule.get('_older_version')) and severity == 'error'
            if older:
                severity = 'warning'
            extra = {**(extra or {}), 'rule_severity': rule['definition']['severity'],
                     'rule_strength': rule['definition'].get('strength', 'medium'),
                     **{k: line[k] for k in ('line', 'slot') if k in line},
                     **({'count_bucket': rule['count_bucket']} if 'count_bucket' in rule else {}),
                     **({'older_version': True} if older else {})}
        if policy:
            rule = reported_rule_id(policy)
        rule_version = None
        if rule:
            source_policy = policy or policies_by_id.get(rule)
            rev = source_policy.get('revision') if isinstance(source_policy, dict) else None
            if rev is None and rule in policies_by_id:
                rev = policies_by_id[rule].get('revision')
            if isinstance(rev, int) and rev >= 1:
                rule_version = rev
        if policy and policy.get('_live_zero'):
            message += f' (current department rule {rule})'
            extra = {**(extra or {}), 'live_zero': True}
        leave_classification = (causes.leave_classification(person, shift)
                                if code == 'UNAVAILABLE' and causes and person else {})
        if leave_classification:
            # Keep the approved-leave duty fact on the finding itself so the
            # Fix list can group it with any related quota observations.
            extra = {**(extra or {}), **leave_classification}
        # One gap that a rule finds on the draft's lists and on today's is said once. The schedulers get both readings.
        cover_key = staffing_key(policy) if code == 'SCOPED_COVERAGE_GAP' else None
        said_key = said_staffing_key(policy) if code == 'SCOPED_COVERAGE_GAP' else None
        # Keep a comparable population without copying trainee identities into the finding.
        population = digest(sorted(p['person_id'] for p in counted_trainees)) if counted_trainees is not None else None
        key = (code, shift, person, str(a), str(b), rule, str(extra), said_key, population)
        apart = (*key, cover_key, str(lead_reading)) if on_scoped_cover_gap is not None and (cover_key or lead_reading) else key
        if apart in seen:
            return
        said = key in seen
        seen.update((key, apart))
        if ((data.get('operational') or shift in data.get('_issued_type_versions', ())) and shift in shifts_by_id and code in {
                'COVERAGE_GAP', 'CAPABILITY_GAP', 'DISTINCT_PERSON_GAP', 'SUPERVISION_GAP',
                'SUPERVISION_PAIRING', 'SUPERVISOR_CAPACITY', 'MAXIMUM_PARTICIPANTS'}
                and tightening_caused(shift, code, extra or {}, a, b)):
            message = f"Today's requirement: {message}"
            if not data.get('operational'):
                extra = {**(extra or {}), 'todays_requirement': True}
        if causes and code in COVERAGE_CODES and shift and a is not None and b is not None and 'maximum' not in (extra or {}):
            explanation = causes.coverage(code, shift, a, b, extra or {}, policy)
        elif causes and earlier_place:
            explanation = causes.allocation_order(extra, *earlier_place)
        if session_cache is not None:
            added_keys.append(key)
        outside = bool(rule and a is not None and b is not None and rota_start is not None
                       and (a < rota_start or rota_end < b))
        if outside and rota_start <= a and shift in focus and shift in shifts_by_id:
            # A duty belongs to the rota it starts in, also in its hours after the rota's last day.
            duty = shifts_by_id[shift]
            outside = not (aware(duty['start']) < rota_end and b <= aware(duty['end']))
        remediation_type = remediation_type_for(
            code, policy=policy, detail=extra, cause=(explanation or {}).get('cause'))
        findings.append({"code": code, "message": message, "severity": severity,
                         "shift_id": shift, "person_id": person, "start": a.isoformat() if a else None,
                         "end": b.isoformat() if b else None, "rule_id": rule,
                         "rule_version": rule_version, "remediation_type": remediation_type,
                         **({"evidence_state": evidence_state} if evidence_state else {}),
                         "detail": extra,
                         "outside_rota": outside, **leave_classification, **(explanation or {}),
                         **({"supervision_population": population} if population is not None else {}),
                         **({"window": {"start": a.isoformat(), "end": b.isoformat()}} if outside else {})})
        if (cover_key or lead_reading) and on_scoped_cover_gap is not None:
            # A hook that keeps its own copy answers True; without one the finding itself has to carry the second reading.
            if on_scoped_cover_gap(findings[-1], policy, cover_key, lead_reading) and said:
                findings.pop()

    if data.get('operational'):
        for shift in shifts:
            typ = data['types'][shift['assignment_type_id']]
            if (_published_session(data, shift) and shift['id'] not in data.get('_issued_type_versions', ())
                    and shift['type_revision'] != typ['revision']
                    and not display_only_change(shift.get('type_snapshot'), typ)):
                type_id = shift['assignment_type_id']
                row = changed_types.setdefault(type_id,
                                              {'name': typ.get('name', type_id), 'count': 0})
                row['count'] += 1
                if effective_issued_definition(shift['type_snapshot']['definition'], typ['definition']) != shift['type_snapshot']['definition']:
                    tightened_types.add(type_id)
        for type_id, row in changed_types.items():
            add('TYPE_VERSION_CHANGED',
                f"{row['name']} changed since publication; {row['count']} issued sessions keep the issued definition",
                severity='info', extra={'type_id': type_id, 'type_name': row['name'],
                                        'issued_session_count': row['count']})

    # A role kept by hand is one a planner chose, or one that an earlier version saved for them. Nothing tells the two
    # apart, so where rank and skill say another one, the planner is asked: one line for each person. A scheduling run
    # asks nobody.
    by_hand = {}
    for shift in () if quota_only or person_shifts is not None else shifts:
        # A duty that is only tried has no rota yet: it is one of this rota.
        if shift.get('workspace_id', data['workspace']['id']) != data['workspace']['id'] or inactive(shift) or not supervision_configured(data, shift):
            continue
        for participant in shift['participants']:
            pid, role = participant['person_id'], chosen_role(participant)
            if (role is None or pid in by_hand
                    or partial is not None and not complete_partial and pid not in partial['people']):
                continue
            by_rank = participation_for(data, pid, shift, aware(participant['start']), aware(participant['end']))
            if by_rank != role:
                by_hand[pid] = {'role': role, 'by_rank': by_rank}
    for pid, detail in sorted(by_hand.items()):
        add('ROLE_SET_BY_HAND', f"Role set by hand: {detail['role']}. By rank and skill: {detail['by_rank']}. Open the session and "
            'choose Staff member to go by rank again', person=pid, severity='info', extra=detail)

    for finding in read_quality.get('_fair_share_goal_findings', ()):
        add(finding['code'], finding['message'], severity='warning', rule=finding.get('rule_id'),
            extra=finding.get('detail'))

    for change in data.get('_live_validity_changes', ()):
        before, after = change['before'], change['after']
        retired = (not after.get('active', True)
                   or (after.get('starts_on') or '') > (before.get('starts_on') or '')
                   or (after.get('ends_on') or date.max.isoformat()) < (before.get('ends_on') or date.max.isoformat()))
        label = {'types': 'Duty type', 'services': 'Service', 'locations': 'Place',
                 'location_types': 'Place type'}.get(change['catalogue'], change['catalogue'].replace('_', ' ').capitalize())
        state = 'retired' if retired else 're-activated'
        add('CATALOGUE_VALIDITY_CHANGED', f"{label} {change['name']} {state} since this draft was made",
            severity='warning', extra=change)

    if not quota_only and person_shifts is None:
        for change in data.get('_live_capacity_increases', ()):
            old_cap, new_cap = change['old_capacity'], change['capacity']
            unit = 'place' if new_cap == 1 else 'places'
            add('PLACE_CAPACITY_INCREASED',
                f"{change['resource_name']} now has {new_cap} {unit} (was {old_cap}); "
                "use Refresh draft baseline to allow more places",
                severity='info', extra={**change, 'refresh_baseline': True})

    def without_replaced_older(items):
        if not data.get('_older_rules'):
            return items
        # Where today's rule is broken as well, only today's is said.
        def place(finding):
            return tuple(finding[key] for key in ('code', 'shift_id', 'person_id', 'start', 'end'))
        broken = {place(f) for f in items if f['severity'] == 'error'}
        return [f for f in items if not (f['detail'] or {}).get('older_version') or place(f) not in broken]

    if quota_only:
        # Quota-only rule admission consumes the complete quota report, never a full-rota validity claim.
        from .quotas import evaluate_quotas
        quota_report = evaluate_quotas(data, add, ancestor_ids, exception_for, explain=causes.quota if causes else None, contribution_cache=contribution_cache)
        include_goals = data.get('_include_staffing_goals', False)
        if quota_goals and (quota_report is not None or include_goals):
            from .fairness import evaluate_goals
            evaluate_goals(data, add, quota_report=quota_report or {}, quota_only=not include_goals)
        return {'scope': 'quotas', 'findings': checked_findings(without_replaced_older(findings), data),
                'quota_report': quota_report, **rules_note}

    if '_rotation_leave_findings' in data:
        findings.extend(data['_rotation_leave_findings'])
    elif complete_partial and isinstance(partial['previous'].get('findings'), list):
        findings.extend(f for f in partial['previous']['findings']
                        if f['code'] in ('ROTATION_LEAVE_NEEDS_APPROVAL', 'ROTATION_LEAVE_NOT_ALLOWED'))
    else:
        findings.extend(rotation_leave_findings(data))

    boundary_inputs = (data['_trial_boundary_inputs'] if '_trial_boundary_inputs' in data else
                       coverage_boundary_inputs(data)) if checked_sessions else None
    # Reused session checks and unpooled peers never read their definitions; resolve each on first use.
    definitions = EffectiveDefinitions(data, shifts_by_id)
    lead_conflicts, blocked_lead_counts = leadership.count_conflicts(
        data, (s for s in (shifts if (partial is None or complete_partial) and session_focus is None else checked_sessions) if s['id'] in focus))
    for conflict in lead_conflicts:
        rid = conflict.get('rule_id')
        rev = (policies_by_id.get(rid) or {}).get('revision') if rid else None
        findings.append({
            **conflict,
            'rule_version': rev if isinstance(rev, int) and rev >= 1 else conflict.get('rule_version'),
            'remediation_type': conflict.get('remediation_type') or remediation_type_for(
                conflict.get('code'), policy=policies_by_id.get(rid) if rid else None,
                detail=conflict.get('detail')),
        })

    # Full envelopes remain the authority for conflicts, rest and reserved-hours
    # rules. Only qualified continuous coverage uses explicit presence segments.
    _PURE_SHAPE_KINDS = frozenset({'run_length', 'days_off_run', 'weekend_shape', 'shift_succession', 'weekday_rotation'})
    _PURE_SHAPE_CODES = frozenset({'RUN_TOO_SHORT', 'RUN_TOO_LONG', 'DAYS_OFF_SHORT', 'WEEKENDS_TOO_LONG',
                                   'WEEKEND_SPLIT', 'WEEKEND_TYPES_DIFFER', 'SHIFT_ORDER', 'SHIFT_SUCCESSION',
                                   'REST_AFTER_SERIES', 'WEEKDAY_REPEATED'})
    shape_policies = eval_pidx['shape_policies']
    complete_assignment_partial = complete_partial and bool(partial.get('assignment_only'))
    can_inc_overlaps = (complete_assignment_partial and person_shifts is None and overlap_witness is None
                        and '_published_session_checks' not in data
                        and isinstance(partial['previous'].get('findings'), list))
    can_inc_shapes = False
    extra_shape_people = set()
    if complete_assignment_partial and person_shifts is None:
        prev_person_parts = partial['previous'].get('_person_parts') or {}
        prev_findings_list = partial['previous'].get('findings') or []
        can_inc_shapes = True
        for idx, p in shape_policies:
            skind = p['definition']['rule']['kind']
            if skind == 'together_apart':
                extra_shape_people.update(p['definition']['rule'].get('person_ids') or ())
            elif skind in _PURE_SHAPE_KINDS:
                if str(idx) not in prev_person_parts and any(
                        f.get('rule_id') == reported_rule_id(p) and f['code'] in _PURE_SHAPE_CODES
                        for f in prev_findings_list):
                    can_inc_shapes = False
                    break
            else:
                can_inc_shapes = False
                break
    commitments = defaultdict(list)
    person_order = None
    scoped_sup_only = False
    # Trials ask on which duties a typed reason counts. They read the bookings this check already holds.
    booked = None
    if person_shifts is not None:
        presence = TrialPresence(shifts_by_id)
        supervisors = set()

        def booked(pid):
            rows = []
            for shift in person_shifts(pid):
                if shift['id'] not in shifts_by_id:
                    continue
                for p in shift.get('participants') or ():
                    if p['person_id'] == pid:
                        start, end = p.get('start') or shift.get('start'), p.get('end') or shift.get('end')
                        if start is not None and end is not None:
                            rows.append((shift, p, aware(start), aware(end)))
            return rows

        for shift in checked_sessions:
            if shift['id'] in focus:
                for pid in presence.load(shift):
                    add("PARTICIPATION_INVALID", "Planned presence segments are invalid; no qualified cover is inferred",
                        shift["id"], pid)
            supervisors.update(p['person_id'] for p in shift['participants'])
        for pid in trial_people | supervisors:
            for shift in person_shifts(pid):
                if shift['id'] not in shifts_by_id:
                    continue
                for person in shift['participants']:
                    if person['person_id'] != pid:
                        continue
                    a, b = aware(person['start']), aware(person['end'])
                    if pid in trial_people:
                        commitments[pid].append((shift, person, a, b))
                    if pid in supervisors:
                        data['_supervision_commitments'].setdefault(pid, []).append((shift['id'], a, b))
    elif partial is not None and not complete_partial:
        presence = TrialPresence(shifts_by_id)
        supervisors = set()
        has_supervised_checked = False
        for shift in checked_sessions:
            if shift['id'] in focus:
                for pid in presence.load(shift):
                    add("PARTICIPATION_INVALID", "Planned presence segments are invalid; no qualified cover is inferred",
                        shift["id"], pid)
            supervisors.update(p['person_id'] for p in shift['participants'])
            if definitions[shift['id']].get('supervision'):
                has_supervised_checked = True
        has_sup_companion = any(p['definition']['rule'].get('companion_count') == 'supervisor' for p in counted_policies)
        needs_full_sup = not reuse_sup and explain_findings and (has_supervised_checked or has_sup_companion)
        scoped_sup_only = not reuse_sup and not needs_full_sup
        partial_people = set(partial['people'])
        presence_cache = data.get('_assignment_presence_cache')
        for shift in shifts:
            sid = shift['id']
            for person in shift["participants"]:
                pid = person['person_id']
                want_commitment = pid in partial_people
                want_sup = (not reuse_sup) and (needs_full_sup or pid in supervisors)
                if not want_commitment and not want_sup:
                    continue
                cached = presence_cache.get(person['id']) if presence_cache is not None else None
                a, b = cached[:2] if cached is not None else (aware(person['start']), aware(person['end']))
                if want_commitment:
                    commitments[pid].append((shift, person, a, b))
                if want_sup:
                    sup_commitments[pid].append((sid, a, b))
    elif can_inc_overlaps and can_inc_shapes:
        presence = TrialPresence(shifts_by_id)
        partial_people = set(partial['people'])
        partial_shifts = set(partial['shifts'])
        needed_commitment_people = partial_people | extra_shape_people
        supervisors = set()
        has_supervised_checked = False
        invalid_by_shift = defaultdict(list)
        for f in partial['previous']['findings']:
            if f['code'] == 'PARTICIPATION_INVALID' and f.get('shift_id') not in partial_shifts:
                invalid_by_shift[f['shift_id']].append(f)
        for shift in checked_sessions:
            sid = shift['id']
            if sid in focus:
                bad = presence.load(shift)
                if bad:
                    invalid_by_shift[sid] = bad
            supervisors.update(p['person_id'] for p in shift['participants'])
            if definitions[sid].get('supervision'):
                has_supervised_checked = True
        if invalid_by_shift:
            for shift in shifts:
                sid = shift['id']
                if sid not in invalid_by_shift or sid not in focus:
                    continue
                items = invalid_by_shift[sid]
                if sid in partial_shifts:
                    for pid in items:
                        add("PARTICIPATION_INVALID", "Planned presence segments are invalid; no qualified cover is inferred",
                            sid, pid)
                else:
                    for f in items:
                        seen.add((f['code'], f['shift_id'], f['person_id'], str(f.get('start')), str(f.get('end')),
                                  f.get('rule_id'), str(f.get('detail')), None, None))
                        findings.append(f)
        has_sup_global = (not data.get('skip_coverage') and (
            eval_pidx['has_weekly_spread']
            or eval_pidx['has_sup_continuity']
            or eval_pidx['has_allocation_order']))
        has_sup_companion = any(p['definition']['rule'].get('companion_count') == 'supervisor' for p in counted_policies)
        needs_full_sup = not reuse_sup and ((explain_findings and (has_supervised_checked or has_sup_companion)) or has_sup_global)
        scoped_sup_only = not reuse_sup and not needs_full_sup
        seen_pids = set()
        person_order = []
        presence_cache = data.get('_assignment_presence_cache')
        for shift in shifts:
            sid = shift['id']
            for person in shift["participants"]:
                pid = person['person_id']
                if pid not in seen_pids:
                    seen_pids.add(pid)
                    person_order.append(pid)
                want_commitment = pid in needed_commitment_people
                want_sup = (not reuse_sup) and (needs_full_sup or pid in supervisors)
                if not want_commitment and not want_sup:
                    continue
                cached = presence_cache.get(person['id']) if presence_cache is not None else None
                a, b = cached[:2] if cached is not None else (aware(person['start']), aware(person['end']))
                if want_commitment:
                    commitments[pid].append((shift, person, a, b))
                if want_sup:
                    sup_commitments[pid].append((sid, a, b))
    else:
        presence = {}

        def booked(pid):
            return commitments.get(pid, ())

        # Assignment-copy trials retain each cached seat's reservation times and planned presence.
        presence_cache = data.get('_assignment_presence_cache')
        for shift in shifts:
            sid = shift['id']
            in_focus_partial = sid in focus and (partial is None or complete_partial or sid in partial["shifts"])
            for person in shift["participants"]:
                cached = presence_cache.get(person['id']) if presence_cache is not None else None
                if cached is None:
                    a, b = aware(person['start']), aware(person['end'])
                    try:
                        intervals = presence_intervals(person)
                    except ValueError:
                        intervals = None
                    cached = a, b, intervals
                    if presence_cache is not None:
                        presence_cache[person['id']] = cached
                a, b, intervals = cached
                pid = person['person_id']
                commitments[pid].append((shift, person, a, b))
                if not reuse_sup:
                    sup_commitments[pid].append((sid, a, b))
                presence[sid, pid] = intervals or []
                if intervals is None and in_focus_partial:
                    add("PARTICIPATION_INVALID", "Planned presence segments are invalid; no qualified cover is inferred",
                        sid, pid)

    for pid, entries in commitments.items():
        entries.sort(key=lambda row: row[2])
    if person_order is None:
        person_order = list(commitments.keys())
    # A duty's own staffing and cover shared by several duties read the same bookings.
    double_booked = DoubleBooked(shifts, booked)
    overlap_groups = defaultdict(list)
    if can_inc_overlaps:
        inc_people = set(partial['people'])
        affected_commitments = {pid: commitments[pid] for pid in inc_people if pid in commitments}
        overlap_conflicts = evaluate_overlaps(data, focus_ids=focus, include_unavailability=False,
                                              commitments=affected_commitments)
        overlap_pairs = set().union(*(overlap_pair_keys(conflict) for conflict in overlap_conflicts))
        retained_overlaps_by_pid = defaultdict(list)
        for f in partial['previous']['findings']:
            if f['code'] == 'TIME_OVERLAP' and f.get('person_id') not in inc_people:
                retained_overlaps_by_pid[f['person_id']].append(f)
                overlap_pairs.update(overlap_pair_keys(f))
        new_overlap_groups_by_pid = defaultdict(list)
        for conflict in overlap_conflicts:
            gkey = (conflict['shift_id'], conflict['person_id'], conflict['start'])
            if gkey not in overlap_groups:
                new_overlap_groups_by_pid[conflict['person_id']].append(gkey)
            overlap_groups[gkey].append(conflict)
        if retained_overlaps_by_pid or new_overlap_groups_by_pid:
            for pid in person_order:
                if pid in retained_overlaps_by_pid:
                    for f in retained_overlaps_by_pid[pid]:
                        seen.add((f['code'], f['shift_id'], f['person_id'], str(aware(f['start'])) if f.get('start') else 'None',
                                  str(aware(f['end'])) if f.get('end') else 'None', f.get('rule_id'), str(f.get('detail')), None, None))
                        findings.append(f)
                elif pid in new_overlap_groups_by_pid:
                    for gkey in new_overlap_groups_by_pid[pid]:
                        conflicts = overlap_groups[gkey]
                        conflict = conflicts[0]
                        names = [conflict['session_name'], *(row['other_session_name'] for row in conflicts)]
                        detail = {'overlap': conflict}
                        if len(conflicts) > 1:
                            detail['derived_findings'] = [{'message': f"{row['session_name']} and {row['other_session_name']} overlap; cancel one occurrence",
                                'start': row['start'], 'end': row['end'], 'detail': {'overlap': row}} for row in conflicts[1:]]
                        add("TIME_OVERLAP", f"{' and '.join(names)} overlap; cancel one occurrence",
                            conflict['shift_id'], conflict['person_id'], aware(conflict['start']), aware(conflict['end']),
                            extra=detail)
    else:
        overlap_conflicts = evaluate_overlaps(data, focus_ids=focus, include_unavailability=False, commitments=commitments)
        overlap_pairs = set().union(*(overlap_pair_keys(conflict) for conflict in overlap_conflicts))
        if (overlap_witness is not None and (partial is None or complete_partial) and not data.get('skip_coverage')
                and data.get('person_rule_subjects') is None and data.get('quota_subjects') is None
                and not data.get('availability')
                and not any(not row.get('department_available', True) for row in data.get('rotations', []))
                and not any(series_definition(shift).get('usual_assignees_fixed')
                            and usual_assignee_ids(shift) - {p['person_id'] for p in shift['participants']} for shift in shifts)):
            # Only this complete check has the same reservations as the broader session-flag projection.
            overlap_witness['conflicts'] = overlap_conflicts
        if partial is not None and not complete_partial:
            # This check looks for overlaps of the edited people only. Whoever else keeps a checked duty with a typed
            # reason is refused or excused there as a whole check does.
            from .assignment_override import has_override_reason
            others = {p['person_id'] for shift in checked_sessions if shift['id'] in focus for p in shift['participants']
                      if p['person_id'] not in partial['people'] and has_override_reason(p)
                      and (shift['id'], p['person_id']) in double_booked}
            if others:
                overlap_pairs.update(evaluate_overlaps(
                    {**data, '_partial': None}, focus_ids=focus, include_unavailability=False, pairs_only=True,
                    commitments={pid: sorted(double_booked.bookings(pid), key=lambda row: row[2]) for pid in others}))
        for conflict in overlap_conflicts:
            if ("_published_session_checks" in data and conflict["shift_id"] not in data["_published_session_checks"]
                    and conflict["person_id"] not in data["person_rule_subjects"]):
                continue
            overlap_groups[conflict['shift_id'], conflict['person_id'], conflict['start']].append(conflict)
        for conflicts in overlap_groups.values():
            conflict = conflicts[0]
            names = [conflict['session_name'], *(row['other_session_name'] for row in conflicts)]
            detail = {'overlap': conflict}
            if len(conflicts) > 1:
                # One selectable issue key, retaining every independent pair for protected safety rechecks.
                detail['derived_findings'] = [{'message': f"{row['session_name']} and {row['other_session_name']} overlap; cancel one occurrence",
                    'start': row['start'], 'end': row['end'], 'detail': {'overlap': row}} for row in conflicts[1:]]
            add("TIME_OVERLAP", f"{' and '.join(names)} overlap; cancel one occurrence",
                conflict['shift_id'], conflict['person_id'], aware(conflict['start']), aware(conflict['end']),
                extra=detail)
    ordered_groups = ()
    # Allocation order reports a session pair, never a person. A summary's hypothetical
    # placement reads only personal errors and cannot certify a schedule.
    if not _person_blockers_only and eval_pidx['has_allocation_order'] and (
            partial is None or complete_partial or partial['shifts']):
        from .fill_priority import mandatory_order_groups
        cached_order = (partial.get('mandatory_order_groups') if partial else None) or data.get('_mandatory_order_groups')
        ordered_groups = (cached_order[2] if cached_order and cached_order[:2] == (focus, shifts_by_id.keys())
                          else mandatory_order_groups(data, shifts, focus))
    from .generation import assignment_fixed
    kept_assignments = data.get('_order_kept_assignments', ())
    for tiers in ordered_groups:
        earlier_gap, earlier_filled = None, 0
        for rows in tiers:
            tier_gap, tier_filled = None, 0
            for row in rows:
                duty = shifts_by_id[row.shift_id]
                present = {p['person_id']: p for p in duty['participants'] if p['person_id'] in row.eligible
                           and any(a <= row.start and row.end <= b
                                   for a, b in presence[row.shift_id, p['person_id']])}
                if earlier_gap and (row.shift_id in focus or earlier_gap.shift_id in focus):
                    anchor = row if row.shift_id in focus else earlier_gap
                    if partial is None or complete_partial or anchor.shift_id in partial['shifts']:
                        fixed = {pid for pid, p in present.items()
                                 if duty['locked'] or assignment_fixed(duty, p)
                                 or (row.shift_id, pid) in kept_assignments}
                        if (len(fixed) > row.cover_allowance()
                                or len(present) - len(fixed) > row.cover_allowance(fixed)):
                            add('ALLOCATION_ORDER', 'Fill the earlier allocation place before using this later place.',
                                anchor.shift_id, a=anchor.start, b=anchor.end, rule=row.policy,
                                earlier_place=(earlier_gap, earlier_filled),
                                extra={'earlier_shift_id': earlier_gap.shift_id, 'later_shift_id': row.shift_id,
                                       'earlier_priority_tier': earlier_gap.policy['definition']['rule']['session_priority'],
                                       'priority_tier': row.policy['definition']['rule']['session_priority'],
                                       'order_scope': row.policy['definition']['rule'].get('order_scope', 'location'),
                                       'rule_version': row.policy.get('revision')})
                if len(present) < row.required and (tier_gap is None or row.shift_id in focus):
                    tier_gap, tier_filled = row, len(present)
            if not earlier_gap:
                earlier_gap, earlier_filled = tier_gap, tier_filled
    non_session_found = len(findings)

    def coverage_people(shift, a, b):
        return rule_coverage_people(data, shift, a, b, presence=presence, definition=definitions[shift['id']],
                                    overlap_pairs=double_booked)

    # Reuse identical pooled-coverage lookups only within this immutable evaluation.
    # Every edit/allocation attempt calls evaluate again with a fresh cache.
    peer_cache = {}

    # Restrictions in rule order, each with the only people it can apply to (most name one person): asked per participant.
    restrictions = eval_pidx['restrictions']
    restrictions_for = SetupPolicies(data, [p for p, _ in restrictions]) if restrictions else None
    restriction_named_by_id = {id(p): named for p, named in restrictions}
    staffing = eval_pidx['staffing']
    staffing_for = SetupPolicies(data, staffing)
    staffing_pf = {}
    is_eval_snap = type(data) is EvaluationSnapshot
    spread_policies = eval_pidx['spread_policies']

    def cover_peers(policy, a, b):
        key = (staffing_key(policy), a, b)
        if key in peer_cache:
            return peer_cache[key]
        peer_cache[key] = staffing_peers(data, policy, a, b, shifts=shifts)
        return peer_cache[key]

    from .assignment_override import assignment_reason_allowed, has_override_reason
    from .coverage import coverage_places
    from .supervision_teams import session_supervision_summary

    # A shared lead finding is reported by a session this check reports on, never by one it only reads.
    lead_focus = set(focus if partial is None else partial.get('coverage_focus', focus))
    if '_published_session_checks' in data:
        lead_focus &= set(data['_published_session_checks'])
    lead_selected = lead_focus.intersection(selected_session_ids(data))
    coverage_focus = focus if partial is None else partial.get('coverage_focus', focus)
    coverage_selected = set(selected_session_ids(data)) if partial is None else set(partial.get('coverage_focus', coverage_focus))
    sup_limit_policies = eval_pidx['supervision_limits']

    for shift in checked_sessions:
        if (shift["id"] not in focus
                or "_published_session_checks" in data and shift["id"] not in data["_published_session_checks"]):
            continue
        check()
        sid, start, end = shift["id"], aware(shift["start"]), aware(shift["end"])
        cached = session_cache.get(sid) if session_cache is not None else None
        session_signature, supervisor_candidates = None, ()
        # Compared by value with a private copy: a caller may edit a reused duty's attendees in place.
        own = ((explain_findings, bool(data.get('skip_coverage')), shift['participants'])
               if session_cache is not None else None)
        same = cached is not None and cached[0] is shift and cached[4][0] == own
        if same:
            # The same duty object keeps its definition, so its supervisor candidates are unchanged.
            supervisor_candidates = cached[5]
        elif definitions[sid].get('supervision') and not data.get('skip_coverage'):
            # Qualification facts are immutable across these assignment-copy trials; availability is not.
            supervisor_candidates = tuple(p['person_id'] for p in shift['participants'] if any(
                qualified_supervisor(supervision_qualification, shift, p, a, b, definition=definitions[sid])
                for lo, hi in presence[(sid, p['person_id'])] for a, b in authority_intervals(data, lo, hi)))
        if session_cache is not None:
            dependencies = tuple((pid, tuple(sorted({(max(start, lo), min(end, hi))
                for other, lo, hi in data['_supervision_commitments'].get(pid, ())
                if other != sid and overlaps(start, end, lo, hi)}))) for pid in supervisor_candidates)
            # Shared lead counts read the other concurrent duties' attendees: reuse only while they match too.
            concurrent = leadership.concurrent_peer_participants(data, shift)
            if concurrent:  # Which of them reports the shared count depends on the sessions being checked.
                concurrent = (concurrent, tuple((other in lead_selected, other in lead_focus)
                                                for other in (sid, *(peer for peer, _ in concurrent))))
            # Another duty's edit can end or start an overlap, and with it what a typed reason here counts for or excuses.
            voided = tuple((p['person_id'], (sid, p['person_id']) in double_booked, (sid, p['person_id']) in overlap_pairs)
                           for p in shift['participants']
                           if has_override_reason(p) and ((sid, p['person_id']) in double_booked
                                                          or (sid, p['person_id']) in overlap_pairs))
            if same and cached[4][1:] == (dependencies, concurrent, voided):
                findings.extend(cached[1])
                coverage.extend(cached[2])
                seen.update(cached[3])
                continue
            participants_copy = [
                {**p, 'segments': [dict(seg) for seg in p['segments']]} if isinstance(p.get('segments'), list) else dict(p)
                for p in own[2]
            ]
            session_signature = ((*own[:2], participants_copy), dependencies, concurrent, voided)
        found_at, covered_at, keys_at = len(findings), len(coverage), len(added_keys)
        person_ids = [p["person_id"] for p in shift["participants"]]
        if len(person_ids) != len(set(person_ids)):
            add("DUPLICATE_PARTICIPATION", "A session cannot contain the same person twice", sid)
        definition = definitions[sid]
        extra_cover = definition.get('extra_cover', False)
        if extra_cover and person_ids and '_overtime_originals' not in data:
            data['_overtime_originals'] = {p['id']: p for p in raw_policies}
        if setup_cache is None:
            validate_session_setup(data, shift, shifts, _stored_type_definition_view(data, shift), add)
        else:
            if sid not in setup_cache:
                setup = []
                validate_session_setup(data, shift, shifts, _stored_type_definition_view(data, shift),
                                       lambda *args, **kwargs: setup.append((args, kwargs)))
                setup_cache[sid] = setup
            for args, kwargs in setup_cache[sid]:
                add(*args, **kwargs)

        bounds = {start, end}
        if definition.get('supervision'):
            for pid in supervisor_candidates:
                for other, lo, hi in data['_supervision_commitments'].get(pid, ()):
                    if other != sid and overlaps(start, end, lo, hi):
                        bounds.update(t for t in (lo, hi) if start < t < end)
        # Candidate checks may skip session coverage: it yields only session-level findings, never person ones.
        skip_coverage = data.get("skip_coverage", False)
        for policy in ([] if skip_coverage else pooled_cover):
            peers = cover_peers(policy, start, end)
            if not any(p['id'] == sid for p in peers):
                continue
            for peer in peers:
                bounds.update(t for t in (aware(peer['start']), aware(peer['end'])) if start < t < end)
                for participant in peer['participants']:
                    pid = participant['person_id']
                    for lo, hi in presence[(peer['id'], pid)]:
                        bounds.update(t for t in (lo, hi) if start < t < end)
                    for absence in person_rows(data, 'availability', pid):
                        bounds.update(t for t in (aware(absence['start']), aware(absence['end'])) if start < t < end)
                    for restriction in blocking_restrictions(data, pid, peer, start, end):
                        for lo, hi in applicable_restriction_intervals(data, restriction, pid, peer, start, end):
                            bounds.update(t for t in (lo, hi) if start < t < end)
        if service_caps:
            # Peer boundaries prevent a short overlap from disappearing inside a long duty.
            for service_id in shift['service_ids']:
                for peer in service_shifts[service_id]:
                    for participant in peer['participants']:
                        for lo, hi in presence[(peer['id'], participant['person_id'])]:
                            bounds.update(t for t in (lo, hi) if start < t < end)
        for req in definition["requirements"]:
            a = start + timedelta(minutes=req["from_minute"])
            b = start + timedelta(minutes=req["to_minute"]) if req.get("to_minute") is not None else end
            if a >= end or b > end:
                add("REQUIREMENT_OUTSIDE_SHIFT", "A configured requirement interval extends outside this session", sid)
        whole_eligible = {}
        participant_restriction_cuts = {}
        has_lead_shift = bool(data.get('_leadership_policies') or definition.get('lead'))
        shift_participants = shift["participants"]
        if restrictions_for is not None and shift_participants:
            r_lo, r_hi = start, end
            for p in shift_participants:
                if p['start'] != shift['start']:
                    pa = aware(p['start'])
                    if pa < r_lo:
                        r_lo = pa
                if p['end'] != shift['end']:
                    pb = aware(p['end'])
                    if pb > r_hi:
                        r_hi = pb
            shift_restrictions = [
                (rp, restriction_named_by_id[id(rp)]) for rp in restrictions_for(shift)
                if within_dates(rp, r_lo, r_hi, zone)
                and (rp['definition']['rule'].get('leave_buffer_days')
                     or restricted_intervals(data, rp, r_lo, r_hi))
                and (not is_eval_snap
                     or _session_answer(data, policy_session_scope(data, rp), shift, r_lo, r_hi) is not False)
            ]
        else:
            shift_restrictions = ()
        for participant in shift_participants:
            pid, a, b = participant["person_id"], aware(participant["start"]), aware(participant["end"])
            duty_mode_shift = {**shift, 'overtime': bool(participant.get('overtime'))}
            if extra_cover:
                if not participant['overtime']:
                    add('EXTRA_COVER_NOT_OVERTIME', 'This extra-cover duty is intended for overtime; this person is assigned as regular work',
                        sid, pid, a, b, severity='warning')
                if not allocation_overtime_allowed(data, shift, pid, participant=participant):
                    add('OVERTIME_NOT_ALLOWED', 'This person has no overtime permission covering the full duty',
                        sid, pid, a, b, severity='warning')
            if sid in focus and (a != start or b != end):
                add('FULL_ASSIGNMENT_REQUIRED', 'Every person must book the complete assignment; configure a shorter duty instead', sid, pid, a, b)
            if participant.get('team_lead'):
                lead = leadership.summary(data, shift, a, b) if has_lead_shift else None
                if not lead:
                    add('LEAD_NOT_QUALIFIED', 'This duty has no team lead requirement; clear the lead', sid, pid, a, b, 'warning')
                else:
                    if not leadership.covers_required(data, participant, shift):
                        requirements = [r for r in leadership.requirements(data, shift, start, end)
                                        if r['continuity'] == 'whole_duty']
                        add('LEAD_NOT_QUALIFIED', leadership.LEAD_CONTINUITY_MESSAGE,
                            sid, pid, a, b, rule=requirements[0].get('policy'),
                            extra={'lead_sources': [leadership.source(r) for r in requirements]})
                    for lo, hi, requirements in leadership.segments(data, shift, a, b, people=[pid]):
                        for requirement in requirements:
                            if not leadership.matches(data, pid, shift, requirement, lo, hi):
                                add('LEAD_NOT_QUALIFIED', leadership.LEAD_QUALIFICATION_MESSAGE, sid, pid, lo, hi,
                                    rule=requirement.get('policy'), extra={**requirement.get('legacy', {}), 'lead_sources': [leadership.source(requirement)]})
            had_blocker = False
            for code, message, lo, hi in attendance_blockers(data, duty_mode_shift, definition, pid, a, b):
                had_blocker = True
                overridden = (
                    code in {'UNAVAILABLE', 'EXTERNAL_ROTATION'}
                    and (sid, pid) not in overlap_pairs
                    and has_override_reason(participant)
                    and assignment_reason_allowed(data, {'code': code, 'person_id': pid, 'start': lo, 'end': hi})
                )
                extra, evidence_state, explanation = {'override_applied': True} if overridden else None, None, None
                if code == 'NOT_ELIGIBLE':
                    q_failures = _cached_qualification_failures(data, pid, duty_mode_shift, definition, lo, hi)
                    if q_failures:
                        extra = {**(extra or {}), 'qualification_failures': list(dict.fromkeys(f['code'] for f in q_failures))}
                        prog_failure = next((f for f in q_failures if f['code'] == 'PROGRAMME_MISSING'), None)
                        if prog_failure:
                            prog_ids = list(dict.fromkeys(prog_failure.get('programme_ids') or ()))
                            if prog_ids:
                                extra['programme_ids'] = prog_ids
                                prog_names = required_programme_names(
                                    data, prog_ids, department_id=prog_failure.get('department_id'))
                                if prog_names:
                                    extra['required_programme_names'] = prog_names
                            if specific := not_eligible_message(extra):
                                message = specific
                            if causes:
                                prefill = causes.prefill(None, lo, hi, pid, (shift,))
                                prefill.update(assignment_type_ids=[shift['assignment_type_id']],
                                               service_ids=list(shift['service_ids']),
                                               location_id=shift.get('location_id'))
                                if prog_ids:
                                    prefill['programme_ids'] = prog_ids
                                explanation = {'fix_hints': [{'action': 'open_programmes', 'prefill': prefill,
                                                              'matching_series': []}]}
                        # One confirmed failure rules the person out, whatever else is still unrecorded.
                        evidence_state = ('confirmed_ineligible' if any(
                            qualification_evidence_state(data, pid, shift, f) == 'confirmed_ineligible'
                            for f in q_failures) else 'unknown')
                add(code, message, sid, pid, lo, hi,
                    severity='warning' if overridden else 'error',
                    extra=extra, explanation=explanation, evidence_state=evidence_state)
            had_mandatory_restriction = False
            for policy, named in shift_restrictions:
                if named is None or pid in named:
                    for x, y in applicable_restriction_intervals(data, policy, pid, shift, a, b):
                        exc = exception_for(data, policy, pid, x, y)
                        if not exc and policy["definition"]["severity"] == "mandatory":
                            had_mandatory_restriction = True
                        add("RULE_EXCEPTION" if exc else "RESTRICTION", "Approved time-bounded exception applies" if exc else policy["name"],
                            sid, pid, x, y, "warning" if exc or policy["definition"]["severity"] == "advisory" else "error", policy,
                            {"exception_id": exc["id"]} if exc else None)
            if a == start and b == end and not had_mandatory_restriction:
                participant_restriction_cuts[id(participant)] = ()
                if not had_blocker:
                    whole_eligible[id(participant)] = True
        if skip_coverage:
            continue
        simple_full_duty = (
            data.get('_skip_lead_diagnostics')
            and not data.get('availability')
            and not shift_restrictions
            and all(req.get('from_minute', 0) == 0 and req.get('to_minute') is None
                    for req in definition['requirements'])
            and all(presence[(sid, participant['person_id'])] == [(start, end)]
                    for participant in shift_participants)
        )
        if simple_full_duty:
            bounds.update((start, end))
        else:
            bounds.update(coverage_boundaries(data, shift, start, end, presence=presence, inputs=boundary_inputs,
                                              restriction_cuts=participant_restriction_cuts, definition=definition))
        if has_lead_shift and data.get('_has_concurrent_lead', True):
            for group in leadership.concurrent_groups(data, shift, start, end):
                bounds.update((group['start'], group['end']))
        bounds = sorted(t for t in bounds if start <= t <= end)
        requirement_windows = [(r, requirement_window(shift, r)) for r in definition['requirements']]
        single_span = len(bounds) == 2
        for a, b in zip(bounds, bounds[1:]):
            if not shift_participants:
                scheduled = available = []
            else:
                scheduled = [p for p in shift_participants
                             if any(lo <= a and b <= hi for lo, hi in presence[(sid, p["person_id"])])]
                if single_span and len(whole_eligible) == len(scheduled) and all(id(p) in whole_eligible for p in scheduled):
                    available = scheduled
                else:
                    available = coverage_people(shift, a, b)
            applicable = [r for r, (lo, hi) in requirement_windows if lo <= a and b <= hi]
            caps = ({p["person_id"]: capabilities_for(data, p["person_id"], shift, a, b) for p in available}
                    if any(r["capabilities"] or r.get('distinct_capability_seats') for r in applicable) else {})
            empty_open_extra = is_open_extra_cover(definition) and not shift['participants']
            headcount_gap = any(len(available) < r["minimum"] for r in applicable)
            derived_findings = []
            planning_demand = max([0, *[max(r['minimum'], r.get('target') or 0) for r in applicable]])
            place_requirements = []
            found_before = len(findings)  # findings only grow: this segment's are the ones after
            for policy in staffing_for(shift):
                if not staffing_applies(data, policy, shift, a, b):
                    continue
                rule = policy["definition"]["rule"]
                scope = policy["definition"]["scope"]
                is_pf = staffing_pf.get(id(policy))
                if is_pf is None:
                    is_pf = staffing_pf[id(policy)] = person_free(scope)
                if rule['kind'] == 'maximum_participants':
                    peers = [shift]
                    if rule.get('aggregation', 'assignment') == 'service':
                        selected = scope.get('service_ids') or ([scope['service_id']] if scope.get('service_id') else shift['service_ids'])
                        peers = [peer for service_id in set(shift['service_ids']) & set(selected)
                                 for peer in service_shifts[service_id]
                                 if data['types'][peer['assignment_type_id']]['department_id'] == policy['department_id']]
                    for detail in staffing_counts(data, policy, shift, a, b, peers=peers, presence=presence,
                                                  scheduled=scheduled, already_matched=True, is_person_free=is_pf):
                        count, extra = detail['scheduled'], detail.get('permitted_extra', 0)
                        if policy.get('template_line'):
                            detail['line'] = policy['template_line']['line']
                        if count > rule['maximum'] + extra:
                            add('SCOPED_PARTICIPANT_LIMIT', policy['name'], sid, a=a, b=b,
                                severity='error' if policy['definition']['severity'] == 'mandatory' else 'warning',
                                rule=policy, extra=detail)
                        elif count > rule['maximum']:
                            add('CAPACITY_OVERFLOW', policy['name'] + ': configured overflow places used', sid, a=a, b=b,
                                severity='warning', rule=policy, extra=detail)
                    continue
                if rule['kind'] == 'staffing_combinations':
                    from packages.contracts.rule_catalogue import staffing_combination_message
                    eligible = staffing_credit(data, policy, shift, a, b, {p['person_id']: 1 for p in available})
                    classes = membership_classes(data, rule['groups'], shift, a, b, eligible)
                    alternatives = rule['combinations']
                    rank, missing = rank_and_shortfall(alternatives, classes)
                    if rank:
                        add(STAFFING_COMBINATION_TARGET, staffing_combination_message(alternatives, rank), sid,
                            a=a, b=b, severity='warning', rule=policy,
                            extra={'combination_rank': rank, 'combination_count': len(alternatives),
                                   'next_combination_missing': missing})
                    continue
                is_service_group = rule.get('aggregation') == 'service_group'
                if is_service_group:
                    peers = cover_peers(policy, a, b)
                    anchor = pooled_anchor([s['id'] for s in peers], coverage_selected, coverage_focus)
                    if anchor and sid != anchor:
                        continue
                else:
                    peers = [shift]
                observations = staffing_counts(data, policy, shift, a, b, peers=peers, presence=presence, available=available,
                                               overlap_pairs=double_booked, scheduled=scheduled,
                                               already_matched=True, is_person_free=is_pf)
                if not observations:
                    continue
                detail = observations[0]
                count, minimum = detail['available'], detail['required']
                if policy['definition']['severity'] == 'mandatory':
                    place_requirements.append(detail)
                planning_demand = max(planning_demand, minimum)
                if count < minimum:
                    message = ('Set up supervision for this session to meet the companion requirement'
                               if detail.get('supervisor_shortfalls') and not definition.get('supervision') else policy['name'])
                    add("SCOPED_COVERAGE_GAP", message, sid, a=a, b=b,
                        severity="error" if policy["definition"]["severity"] == "mandatory" else "warning",
                        rule=policy, extra={**detail,
                            **({'line': policy['template_line']['line']} if policy.get('template_line') else {})})
            for r in applicable:
                if len(available) < r["minimum"]:
                    open_extra = is_open_extra_cover(definition)
                    add('OPEN_EXTRA_COVER' if open_extra else 'COVERAGE_GAP',
                        'Extra-cover places remain open for overtime' if open_extra else 'Available eligible cover is below the required headcount',
                        sid, a=a, b=b, severity='warning' if open_extra else 'error',
                        extra={"required": r["minimum"], "available": len(available)})
                if r["target"] is not None and len(available) < r["target"]:
                    detail = {"target": r["target"], "available": len(available)}
                    if headcount_gap:
                        derived_findings.append({"code": "COVERAGE_TARGET", "severity": "warning", "detail": detail})
                    else:
                        add("COVERAGE_TARGET", "Available cover is below the advisory target", sid, a=a, b=b,
                            severity="warning", extra=detail)
                if r["maximum"] is not None and len(scheduled) > r["maximum"]:
                    add("MAXIMUM_PARTICIPANTS", "Scheduled participation exceeds the configured maximum", sid, a=a, b=b,
                        extra={'maximum': r['maximum'], 'scheduled': len(scheduled)})
                seats = []
                for clause in r["capabilities"]:
                    count = sum(clause["capability_id"] in cs for cs in caps.values())
                    seats += [clause["capability_id"]] * clause["minimum"]
                    if not empty_open_extra:
                        place_requirements.append({"required": clause["minimum"], "available": count})
                    if count < clause["minimum"]:
                        detail = {"capability_id": clause["capability_id"], "required": clause["minimum"], "available": count}
                        if empty_open_extra or headcount_gap and not is_open_extra_cover(definition):
                            derived_findings.append({"code": "CAPABILITY_GAP",
                                "severity": "warning" if empty_open_extra else "error", "detail": detail})
                        else:
                            add("CAPABILITY_GAP", "Continuous capability requirement is not met", sid, a=a, b=b, extra=detail)
                matched = matching_size(seats, caps) if r['distinct_capability_seats'] else 0
                if r['distinct_capability_seats'] and not empty_open_extra:
                    place_requirements.append({'required': len(seats), 'available': matched})
                if r["distinct_capability_seats"] and matched < len(seats):
                    detail = {'required': len(seats), 'available': matched}
                    if empty_open_extra:
                        derived_findings.append({'code': 'DISTINCT_PERSON_GAP', 'severity': 'warning', 'detail': detail})
                    else:
                        add("DISTINCT_PERSON_GAP", "Capability clauses require more distinct qualified people", sid, a=a, b=b,
                            extra=detail)
            supervision = definition.get("supervision")
            interval_supervisors, interval_trainees = None, None
            if supervision:
                trainees = [p for p in available if is_trainee(data, supervision, p, a, b, shift)]
                supervisors = [p for p in available if qualified_supervisor(data, shift, p, a, b, definition=definition)]
                interval_supervisors, interval_trainees = supervisors, trainees
                supervisor_ids = {p['person_id'] for p in supervisors}
                paired_by_supervisor = defaultdict(list)
                for trainee in trainees:
                    pair = trainee.get('supervisor_person_id')
                    if pair in supervisor_ids:
                        paired_by_supervisor[pair].append(trainee)
                    for message, policy in pairing_obligations(data, shift, trainee, supervisor_ids, a, b, counted_policies):
                        add('SUPERVISION_PAIRING', message, sid, trainee['person_id'], a, b, rule=policy)
                    # A required attachment: with the consultant here and able to supervise, the trainee is theirs.
                    required = [q for q, strength in attached_to(data, trainee['person_id'], shift, a, b).items()
                                if strength == 'required' and q in supervisor_ids]
                    if required and pair not in required:
                        add('ATTACHMENT_PAIRING', 'The trainee is attached to a consultant on this session; pair them',
                            sid, trainee['person_id'], a, b, extra={'supervisor_person_id': required[0]})
                cap = trainee_cap(supervision['trainees_per_supervisor'], len(trainees))
                for supervisor_id in supervisor_ids:
                    paired = paired_by_supervisor[supervisor_id]
                    if len(paired) > cap:
                        add('SUPERVISOR_CAPACITY', 'Named supervision exceeds this supervisor’s configured capacity',
                            sid, supervisor_id, a, b, extra={'maximum': cap, 'scheduled': len(paired)},
                            counted_trainees=paired)
                limits_by_supervisor = {}
                for supervisor_id in supervisor_ids:
                    limits = supervision_limit_policies(data, shift, supervisor_id, a, b, policies=sup_limit_policies)
                    limits_by_supervisor[supervisor_id] = limits
                    paired = paired_by_supervisor[supervisor_id]
                    for policy in limits:
                        rule = policy['definition']['rule']
                        selected = set(rule['trainee_category_ids'])
                        if rule['mode'] == 'allowed_ranks':
                            scope_data = safety_scope_inputs(data, rule)
                            for trainee in paired:
                                if not selected.intersection(categories_for(scope_data, trainee['person_id'], a, b)):
                                    add('SUPERVISION_RANK', 'This supervisor is restricted from supervising the trainee rank',
                                        sid, trainee['person_id'], a, b, rule=policy, extra={'supervisor_person_id': supervisor_id})
                        else:
                            detail, counted = supervision_capacity(data, rule, paired, a, b, supervisor_id=supervisor_id)
                            count = detail['scheduled']
                            if count > detail.get('permitted_maximum', detail['maximum']):
                                add('SUPERVISOR_SCOPED_CAPACITY', 'Named supervision exceeds the configured rank-specific capacity',
                                    sid, supervisor_id, a, b, rule=policy, extra=detail, counted_trainees=counted)
                            elif count > rule['maximum']:
                                add('CAPACITY_OVERFLOW', 'Named supervision uses explicitly permitted extra places',
                                    sid, supervisor_id, a, b, severity='warning', rule=policy, extra=detail)
                assignments = {trainee['person_id']: trainee.get('supervisor_person_id') for trainee in trainees}
                for spread, members in session_spread_groups(
                        spread_policies, lambda policy, member, duty, lo, hi:
                        policy_applies(data, policy, member, duty, lo, hi), assignments, shift, a, b):  # noqa: E501
                    mandatory = spread['definition']['severity'] == 'mandatory'
                    gap = spread_gap(spread)
                    eligible = {pid: {sid for sid, limits in limits_by_supervisor.items()
                                      if supervision_opportunity(data, limits, pid, a, b) is not None}
                                for pid in members}
                    peers = set().union(*eligible.values())
                    rule = spread['definition']['rule']
                    if rule.get('supervisor_conditions') is not None:
                        peers &= eligible_supervisors(data, rule, shift, peers)
                        eligible = {tid: choices & peers for tid, choices in eligible.items()}  # noqa: E501
                    capacities = dict.fromkeys(peers, cap)
                    if not mandatory:
                        for supervisor_id in peers:
                            for policy in limits_by_supervisor[supervisor_id]:
                                limit_rule = policy['definition']['rule']
                                if limit_rule['mode'] != 'capacity':
                                    continue
                                candidates = [p for p in trainees if p['person_id'] in eligible
                                              and supervisor_id in eligible[p['person_id']]]  # noqa: E501
                                detail, counted = supervision_capacity(data, limit_rule, candidates, a, b,  # noqa: E501
                                                                         supervisor_id=supervisor_id)
                                # Only members outside the selected ranks can sit
                                # beyond this rule's ordinary and overflow places.
                                permitted = detail.get('permitted_maximum', detail['maximum'])  # noqa: E501
                                capacities[supervisor_id] = min(capacities[supervisor_id],  # noqa: E501
                                                                permitted + len(candidates) - len(counted))  # noqa: E501
                    tie_breaker = {pid: spread_tie_key(spread, data['people'].get(pid, {'person_id': pid}))  # noqa: E501
                                   for pid in peers}
                    detail = (round_robin_finding(members, peers, assignments, eligible=eligible, capacities=capacities,  # noqa: E501
                                                  tie_breaker=tie_breaker)
                              if rule.get('mode') == 'round_robin' else
                              levelled_finding(members, peers, assignments, eligible=eligible,  # noqa: E501
                                               capacities=capacities, maximum_gap=gap, mandatory=mandatory,  # noqa: E501
                                               tie_breaker=tie_breaker))
                    if detail:
                        add('SUPERVISION_LEVEL', ('Selected members cannot satisfy mandatory round-robin supervision'  # noqa: E501
                                                 if rule.get('mode') == 'round_robin'
                                                 else 'Selected members are not spread evenly across session supervisors'),  # noqa: E501
                            sid, a=a, b=b, severity='error' if mandatory else 'warning', rule=spread,
                            extra={**detail, 'maximum_gap': gap, 'mode': rule.get('mode', 'levelled')})  # noqa: E501
                supervision_cover = {'required': required_supervisors(len(trainees), cap), 'available': len(supervisors)}
                place_requirements.append(supervision_cover)
                if len(trainees) > len(supervisors) * cap:
                    add("SUPERVISION_GAP", "Qualified available supervision capacity is insufficient", sid, a=a, b=b,
                        extra={"trainees": len(trainees), "qualified_supervisors": len(supervisors), **supervision_cover})
            elif sid not in (data.get('_todays_supervision') or ()) and any(  # there the duty type asks for none any more
                    chosen_role(p) == 'trainee' or p.get('supervisor_person_id') for p in scheduled):
                add("SUPERVISION_UNCONFIGURED", "Trainees require an explicitly configured supervision rule", sid, a=a, b=b)
            lead = leadership.counts(data, shift, a, b, available=available, scheduled=scheduled,
                                     overlap_pairs=double_booked) if has_lead_shift else None
            if lead:
                for requirement, groups, people in lead.get('_outside_selected_group_details', ()):
                    for pid in sorted(people):
                        order_detail = leadership.order_exclusion_detail(data, requirement, groups, pid)
                        add('LEAD_NOT_QUALIFIED', leadership.lead_order_message(order_detail),
                            sid, pid, a, b, rule=requirement.get('policy'),
                            extra={'lead_sources': [leadership.source(requirement)], **order_detail})
                for requirement in lead['_requirements']:
                    count, optional = lead['available'], empty_open_extra
                    if leadership.count_conflict_at(blocked_lead_counts, sid, requirement, a, b):
                        continue
                    if requirement.get('count_scope', 'duty') == 'concurrent_duties':
                        groups = [g for g in lead.get('_groups', ())
                                  if g['key'] == leadership.requirement_key(requirement)
                                  and g['start'] < b and a < g['end']]
                        if not groups:
                            continue
                        group = next((g for g in groups if g['start'] <= a and b <= g['end']), groups[0])
                        if sid != leadership.group_anchor(group, lead_selected, lead_focus):
                            continue
                        count, scheduled_count = group['available'], group['scheduled']
                        # The gap is advice only while nobody has to come: one duty of the group that takes place
                        # makes it a must, whichever of them reports it.
                        optional = all(is_open_extra_cover(definitions[duty['id']]) and not duty['participants']
                                       for duty, _ in group['duties'])
                        extra = {'lead_sources': [leadership.source(requirement)],
                                 'affected_shift_ids': [duty['id'] for duty, _ in group['duties']]}
                    else:
                        scheduled_count = lead['scheduled']
                        extra = {'lead_sources': [leadership.source(requirement)]}
                    if count < requirement['minimum']:
                        diagnostics = {}
                        if not skip_lead_diagnostics:
                            diagnostics_key = (sid, a, b, leadership.requirement_key(requirement))
                            diagnostics = lead_diag_cache.get(diagnostics_key)
                        if not skip_lead_diagnostics and diagnostics is None:
                            diagnostic_candidates = scheduled
                            if requirement.get('count_scope', 'duty') == 'concurrent_duties':  # noqa: E501
                                # Shared lead obligations draw candidates from every duty in the  # noqa: E501
                                # failing group, matching the population used by ``counts``.  # noqa: E501
                                by_person = {}
                                candidate_shifts = {}
                                for duty, _ in group['duties']:
                                    for participant in duty.get('participants', ()):
                                        if any(lo <= a and b <= hi for lo, hi in
                                               presence[(duty['id'], participant['person_id'])]):  # noqa: E501
                                            by_person.setdefault(participant['person_id'], participant)  # noqa: E501
                                            candidate_shifts.setdefault(participant['person_id'], duty)  # noqa: E501
                                diagnostic_candidates = list(by_person.values())
                            else:
                                candidate_shifts = None
                            diagnostics = leadership.lead_rejection_diagnostics(
                                data, shift, a, b, requirement=requirement,
                                candidates=diagnostic_candidates, overlap_pairs=double_booked,  # noqa: E501
                                candidate_shifts=candidate_shifts)
                            lead_diag_cache[diagnostics_key] = diagnostics
                        detail = {'required': requirement['minimum'], 'available': count,
                                  **diagnostics, **extra}
                        if optional:
                            derived_findings.append({'code': 'LEAD_GAP', 'severity': 'warning', 'detail': detail})
                        else:
                            add('LEAD_GAP', 'This session needs a team lead' if requirement['minimum'] == 1 else
                                f"This session needs {requirement['minimum']} team leads", sid, a=a, b=b,
                                rule=requirement.get('policy'), extra=detail, lead_reading=leadership.reading(requirement))
                    if requirement['maximum'] is not None and scheduled_count > requirement['maximum']:
                        add('LEAD_GAP', 'This session has more team leads than allowed', sid, a=a, b=b,
                            rule=requirement.get('policy'), extra={'maximum': requirement['maximum'], 'scheduled': scheduled_count, **extra})
            if derived_findings:
                if causes:
                    derived_findings = [{**f, **causes.coverage(f['code'], sid, a, b, f['detail'])}
                                        for f in derived_findings]
                # One visible issue, retaining each distinct shortfall for the greedy run's deficit comparison.
                gap = next((f for f in findings[found_before:] if f["code"] in {'COVERAGE_GAP', 'OPEN_EXTRA_COVER'}), None)
                if gap is None:  # An empty optional session can need skills or a lead without a headcount floor.
                    add('OPEN_EXTRA_COVER', 'Extra-cover places remain open for overtime', sid, a=a, b=b,
                        severity='warning', extra={'required': max((r['minimum'] for r in applicable), default=0),
                                                   'available': len(available)})
                    gap = findings[-1]
                gap["detail"]["derived_findings"] = list({(f["code"], str(f["detail"])): f for f in derived_findings}.values())
            maxima = [r['maximum'] for r in applicable if r.get('maximum') is not None]
            # Supervised trainees reserve additional training places, but only available people count as cover.
            supervision = definition.get('supervision') or {}
            available_trainees = sum(is_trainee(data, supervision, p, a, b, shift)
                                     for p in available) if supervision else 0
            planning_places = min(maxima) if maxima else planning_demand + available_trainees
            cover_count = len(available)
            if planning_places > 0 and cover_count > planning_places and not maxima:
                add('SURPLUS_COVER', 'More people are scheduled than the configured cover places need', sid,
                    a=a, b=b, severity='warning', extra={'places': planning_places, 'scheduled': cover_count})
            # A segment is a gap when it is short of cover; too many people (a maximum) is an error, not an open place.
            segment_failed = any(f["severity"] == "error" and f["code"] not in OVER_MAXIMUM for f in findings[found_before:])
            sup_summary = session_supervision_summary(
                available, supervisors=interval_supervisors, trainees=interval_trainees,
            )
            row = {"shift_id": sid, "start": a.isoformat(), "end": b.isoformat(),
                             "scheduled": len(scheduled), "available_eligible": len(available),
                             "required": max((r["minimum"] for r in applicable), default=0),
                             "status": "gap" if segment_failed else "covered" if applicable else "not_staffed",
                             "availability_basis": "known_records_not_attendance",
                             "supervisor_count": sup_summary["supervisor_count"],
                             "trainee_count": sup_summary["trainee_count"],
                             "pairing_credit": sup_summary["pairing_credit"],
                             "supervisors": sup_summary["supervisors"]}
            coverage.append({**row, **coverage_places(row, place_requirements)})
        if session_cache is not None:
            session_cache[sid] = (shift, findings[found_at:], coverage[covered_at:], added_keys[keys_at:],
                                  session_signature, supervisor_candidates)

    from .rota_summary import grouped_findings
    if partial is None or complete_partial:
        for shift in data["shifts"]:
            if (shift["id"] in focus and inactive(shift)
                    and (not complete_partial or shift['id'] in partial['shifts'])
                    and (session_focus is None or shift['id'] in session_focus)):
                coverage.append({"shift_id": shift["id"], "start": shift["start"], "end": shift["end"],
                                 "scheduled": len(shift["participants"]), "available_eligible": 0,
                                 "required": 0, "status": 'closed' if shift.get('closed') else 'cancelled',
                                 "availability_basis": "known_records_not_attendance",
                                 "supervisor_count": 0, "trainee_count": 0, "pairing_credit": 0, "supervisors": []})
    if complete_partial:
        _merge_session_checks(partial, data['shifts'], findings, coverage, non_session_found)
    findings = grouped_findings(findings, coverage)
    from .capacity_absence import projection_for_shift
    capacity_absence = {shift['id']: projection for shift in data['shifts']
                        if (projection := projection_for_shift(shift)) is not None}
    session_keys = {tuple(f.get(key) for key in ('code', 'shift_id', 'person_id', 'rule_id', 'start'))
                    for f in findings[non_session_found:]} if session_parts else set()
    if not data.get('skip_coverage') and eval_pidx['has_handover']:
        touched = data.get('_published_session_checks')
        if partial is not None and not complete_partial:
            touched = partial['shifts'] if touched is None else touched & partial['shifts']
        for transfer in handovers(
                data, shifts, focus, selected_session_ids(data),
                lambda duty: ((p, presence[duty['id'], p['person_id']]) for p in duty['participants']),
                touched=touched, inputs=boundary_inputs):
            # Assignment trials replace the anchor's session findings. Either side of a
            # real overlap touches it. Disjoint bookings cannot improve by changing staff.
            if person_shifts is not None and transfer.anchor not in partial['shifts']:
                continue
            policy, start, end = transfer.policy, transfer.start, transfer.end
            minutes = policy['definition']['rule']['minutes']
            observed = transfer.observed()
            if not transfer.problem and observed >= timedelta(minutes=minutes):
                continue
            detail = transfer.detail()
            explanation = None
            if causes:
                duties = [shifts_by_id[sid] for sid in detail['affected_shift_ids']]
                prefill = causes.prefill(policy, min(aware(s['start']) for s in duties),
                                         max(aware(s['end']) for s in duties), shifts=duties)
                prefill.update(service_ids=[detail['service_id']], rule_id=reported_rule_id(policy))
                explanation = {'fix_hints': [{'action': 'review_assignments', 'prefill': prefill}]}
            if transfer.problem:
                add('HANDOVER_AMBIGUOUS', transfer.problem, transfer.anchor, a=start, b=end, rule=policy,
                    extra=detail, explanation=explanation)
            else:
                unit = 'minute' if minutes == 1 else 'minutes'
                actual = observed // timedelta(minutes=1)
                actual_unit = 'minute' if actual == 1 else 'minutes'
                add('HANDOVER_OVERLAP', f'Two qualified people need {minutes} continuous {unit} together at handover. '
                    f'They have {actual} full {actual_unit}.', transfer.anchor, a=start, b=end, rule=policy,
                    extra={**detail, 'minimum_minutes': minutes, 'observed_minutes': actual}, explanation=explanation)
    session_found = len(findings)
    if (not data.get('skip_coverage') and (partial is None or complete_partial or partial['shifts'])
            and eval_pidx['has_weekly_spread']):
        # Cross-session findings are refreshed independently of cached session checks.
        touched = data.get('_published_session_checks')
        if partial is not None and not complete_partial and person_shifts is None:
            touched = partial['shifts'] if touched is None else touched & partial['shifts']
        weekly_data = ({**data, '_supervision_commitments': supervision_commitments(data)}
                       if person_shifts is not None or scoped_sup_only else data)
        weekly_spread_findings(weekly_data, shifts, focus, counted_policies, add, check,
                               selected=selected_session_ids(data), touched=touched)
    if (not data.get('skip_coverage') and (partial is None or complete_partial)
            and eval_pidx['has_sup_continuity']):
        from .supervision_continuity import evaluate_supervision_continuity
        evaluate_supervision_continuity(data, shifts, focus, counted_policies, add, check)
    from .weekly_rounds import round_report, strict_rules
    # Partial edits, candidate trials and score passes are never proof of a
    # complete rota. A final check may also collect session parts for reuse.
    skip_rounds = data.get('_skip_rounds') if _skip_rounds is None else _skip_rounds
    trial = (partial is not None or session_cache is not None or trial_cache is not None
             or session_parts and skip_rounds is None)
    weekly = strict_rules(policies)
    personal_parts = {}
    retained_people = (partial['previous'].get('_person_parts') if complete_partial else None)
    signatures = {pid: (frozenset(s['id'] for s, _, _, _ in entries if s['id'] in focus),
                        tuple((id(s), repr(p)) for s, p, _, _ in entries))
                  for pid, entries in commitments.items()} if person_cache is not None else {}
    maximum_hours = {}
    # An amendment asks how much the published duties held in the windows its own check found full (published_problems.py).
    asked_windows, counted_windows = data.get('_windows_to_count'), {}
    only_people = data.get("person_rule_subjects") if partial is None or complete_partial else partial["people"]
    if only_people is not None and retained_people is None and len(only_people) <= 4:
        selected_person_rules = list(eval_pidx['person_shared'])
        seen_pidx = {entry[0] for entry in selected_person_rules}
        for spid in only_people:
            for entry in eval_pidx['person_by_pid'].get(spid, ()):
                if entry[0] not in seen_pidx:
                    seen_pidx.add(entry[0])
                    selected_person_rules.append(entry)
        selected_person_rules.sort(key=lambda entry: entry[0])
    else:
        selected_person_rules = eval_pidx['person_all']
    # Index distinct committed shift setups and person-dimension holdings once per evaluation so
    # person-rules skip people who cannot possibly match the rule's setup or required person dimensions.
    setup_exemplars = {}
    shift_setup_by_id = {}
    person_setups = {}
    committed_by_cat = defaultdict(set)
    committed_by_prog = defaultdict(set)
    committed_by_rot = defaultdict(set)
    committed_by_cohort = defaultdict(set)
    for pid, entries in commitments.items():
        setups = set()
        for shift_row, _, _, _ in entries:
            sid_key = shift_row['id']
            skey = shift_setup_by_id.get(sid_key)
            if skey is None:
                skey = (shift_row['assignment_type_id'], tuple(shift_row['service_ids']), shift_row.get('location_id'))
                shift_setup_by_id[sid_key] = skey
                if skey not in setup_exemplars:
                    setup_exemplars[skey] = shift_row
            setups.add(skey)
        person_setups[pid] = frozenset(setups)
        for row in person_rows(data, 'memberships', pid):
            cid = row.get('category_id')
            if cid is not None:
                committed_by_cat[cid].add(pid)
        for row in person_rows(data, 'programme_memberships', pid):
            prid = row.get('programme_id')
            if prid is not None:
                committed_by_prog[prid].add(pid)
        for row in person_rows(data, 'rotations', pid):
            rtid = row.get('rotation_type_id')
            if rtid is not None:
                committed_by_rot[rtid].add(pid)
            chid = row.get('cohort_id')
            if chid is not None:
                committed_by_cohort[chid].add(pid)

    def _required_committed_people(scope):
        """Necessary superset of committed people who can ever match *scope*, or None if unrestricted."""
        req = None
        cats = category_scope_ids(scope)
        if cats:
            cset = set().union(*(committed_by_cat.get(c, ()) for c in cats))
            req = cset if req is None else (req & cset)
        prog_id = scope.get('programme_id')
        if prog_id:
            pset = committed_by_prog.get(prog_id, frozenset())
            req = set(pset) if req is None else (req & pset)
        rot_id = scope.get('rotation_type_id')
        if rot_id:
            rset = committed_by_rot.get(rot_id, frozenset())
            req = set(rset) if req is None else (req & rset)
        conds = scope.get('conditions')
        if isinstance(conds, dict):
            stack = [conds]
            while stack:
                node = stack.pop()
                children = node.get('conditions') or ()
                if node.get('match', 'all') == 'any' and len(children) != 1:
                    continue
                for c in children:
                    if 'conditions' in c:
                        stack.append(c)
                        continue
                    op = c.get('op', 'any')
                    if op not in {'any', 'is', 'all'}:
                        continue
                    field = c.get('field')
                    if field not in {'category_ids', 'programme_ids', 'rotation_type_ids', 'cohort_ids'}:
                        continue
                    vals = absolute_values(c)
                    if not vals:
                        continue
                    table = (committed_by_cat if field == 'category_ids' else
                             committed_by_prog if field == 'programme_ids' else
                             committed_by_rot if field == 'rotation_type_ids' else committed_by_cohort)
                    vset = set().union(*(table.get(v, ()) for v in vals))
                    req = vset if req is None else (req & vset)
                    if not req:
                        return frozenset()
        return req

    for policy_index, policy, named, max_hours_counting in selected_person_rules:
        check()
        rule = policy["definition"]["rule"]
        kind = rule["kind"]
        if policy["status"] != "active" or kind in NOT_PERSON_RULES:
            continue  # shape rules: evaluate_shapes below
        policy, takes = read_for(policy)
        severity = "error" if policy["definition"]["severity"] == "mandatory" else "warning"
        if (severity == 'warning' or policy.get('_older_version')) and person_shifts is not None:
            continue
        defer_limit = draft_assignment_save and defer_draft_assignment_rule(policy['definition'])
        only = only_people
        p_include_ot = rule.get("include_overtime", True)
        hours_by_person = None
        if kind == 'max_hours' and not defer_limit:
            # One evaluation has fixed duties and focus. Equal counting inputs share observations,
            # while each policy still applies its own threshold, exceptions and finding identity.
            hours_by_person = maximum_hours.setdefault((_policy_scope_key(policy), max_hours_counting), {})
        policy_setups = None
        if kind not in DUTY_RUN_CODES and kind not in {'min_rest', 'travel_buffer', 'forbidden_transition'}:
            p_dept = policy['department_id']
            policy_setups = frozenset(
                skey for skey, ex in setup_exemplars.items()
                if type_department(data, ex) == p_dept and not setup_excludes(data, policy, ex)
            )
        p_scope = policy['definition']['scope']
        p_req_people = _required_committed_people(p_scope) if policy_setups is not None else None

        def check_person(pid, entries, add, *, policy=policy, kind=kind, rule=rule,
                         p_include_ot=p_include_ot, policy_setups=policy_setups,
                         severity=severity, defer_limit=defer_limit):
            if kind in DUTY_RUN_CODES:
                evaluate_duty_run(data, policy, pid, entries, focus, add)
                return
            if kind == DAY_PAIRING:
                evaluate_day_pairing(data, policy, pid, entries, focus, add)
                return
            # Applicability is anchored in the policy's department, but a person's
            # unscoped total/rest limit counts all their institutional commitments.
            # Moving a duty to another department cannot erase its hours or rest.
            observed = hours_by_person.get(pid) if hours_by_person is not None else None
            # Whether the number holds in a period, and for which work, is asked only where all of it is too much.
            late = '_counted_scope' in policy and kind in {'max_hours', 'max_duties'}
            asked = []

            def whose():
                if not asked:
                    asked.append(deciding(data, policy, pid, entries))
                return asked[0]
            decide = None if late else whose()
            if kind == 'min_rest':
                focal = ()  # Its scope is read for each pair below.
            elif observed is not None:
                focal = observed[0]
            elif late or decide is not None:
                # The counted work of this rota, as long as this limit gives the number anywhere.
                focal = [(s, p, a, b) for s, p, a, b in week_parts(data, policy, entries) if s['id'] in focus and (late or decide)
                         and workload_matches(data, policy, pid, s, a, b) and (p_include_ot or not p['overtime'])]
            else:
                focal_candidates = (entries if policy_setups is None
                                    else [row for row in entries if shift_setup_by_id.get(row[0]['id']) in policy_setups])
                focal = [row for row in workload_focal_entries(
                             data, policy, pid, week_parts(data, policy, focal_candidates), focus)
                         if p_include_ot or not row[1]["overtime"]]
            names = None
            if kind in {'min_rest', 'travel_buffer', 'forbidden_transition'}:
                # These limits bind a pair of duties, and the one they name can stand in the rota before or after.
                if not any(s['id'] in focus for s, _, _, _ in entries):
                    return
                names = pair_scope(data, policy, pid)
            elif not focal:
                if hours_by_person is not None and observed is None:
                    hours_by_person[pid] = (focal, (), (), ())
                return
            targets = {s['id'] for s, _, _, _ in focal}
            if kind == 'forbidden_transition':
                # Compare start dates, not elapsed rest or adjacent list entries.
                # An intervening duty cannot erase a prohibited next-day pair.
                for i, j in forbidden_transition_pairs(
                        rule, entries, zone_info(zone), focus, names,
                        lambda previous, current: pair_matches(data, policy, pid, previous, current)):
                    s, _, a, _ = entries[i]
                    t, _, _, d = entries[j]
                    exc = exception_for(data, policy, pid, a, d)
                    duty, turned = stands_on(data, focus, t, s, named=targets)
                    add('RULE_EXCEPTION' if exc else 'FORBIDDEN_TRANSITION',
                        'Approved exception applies' if exc else policy['name'],
                        duty['id'], pid, a, d,
                        'warning' if exc else severity, policy,
                        {**({'exception_id': exc['id']} if exc else {'from_shift_id': s['id'], 'to_shift_id': t['id']}), **turned})
                for external in person_rows(data, 'availability', pid):
                    if external['kind'] != 'external_commitment':
                        continue
                    day = participation_start_day(external, zone)
                    external_row = ({'id': 'external:' + external['id']}, {}, aware(external['start']), aware(external['end']))
                    candidates = entries if ('from_where' in rule or 'to_where' in rule) else focal
                    for s, participant, a, b in candidates:
                        target_day = participation_start_day(participant, zone)
                        is_to = (s.get('assignment_type_id') in rule['to_type_ids'] and (target_day - day).days == 1
                                 and pair_matches(data, policy, pid, external_row, (s, participant, a, b)))
                        is_from = (s.get('assignment_type_id') in rule['from_type_ids'] and (day - target_day).days == 1
                                   and pair_matches(data, policy, pid, (s, participant, a, b), external_row))
                        if is_to or is_from:
                            add('EXTERNAL_CLASSIFICATION_UNKNOWN', 'External duty type is required to check the next-day combination',
                                s['id'], pid, a, b, severity, policy)
                return
            # Scope selects the duty that needs rest, not the work that can consume it.
            # The preceding/following duty can be a different type, day or programme,
            # or end immediately before this policy becomes effective.
            if observed is None:
                selected, unknown_external = workload_selected(data, policy, pid, entries)
                if hours_by_person is not None:
                    hour_windows = _max_hours_observations(data, rule, selected, focal, zone, workload_hours_cache, decide)
                    hours_by_person[pid] = focal, unknown_external, hour_windows, selected
            else:
                _, unknown_external, hour_windows, selected = observed
            for r in unknown_external:
                # External commitments represent known work, not leave/attendance.
                # Their precise service/location/OT classification is not supplied.
                a, b = aware(r["start"]), aware(r["end"])
                near = any(a < d + timedelta(days=31) and c - timedelta(days=31) < b for _, _, c, d in focal)
                if near and (not late or whose()):
                    add("EXTERNAL_CLASSIFICATION_UNKNOWN", "A known external duty lacks classification needed by this scoped/OT-excluding rule; reconcile its details before claiming compliance",
                        focal[0][0]["id"], pid, a, b, severity, policy)
            if defer_limit and kind != 'travel_buffer':
                return

            def counted_here(rows, a, b):
                return counted_in(rule, whose(), rows, a, b) if late else rows

            def violation(code, message, a, b, chosen=None, detail=None, unsupervised=frozenset()):
                exc = exception_for(data, policy, pid, a, b)
                overridden = False
                if not exc and severity == 'error':
                    from .assignment_override import limit_excuse
                    excused = limit_excuse(data, policy, code, overlap_pairs)
                    if not safety_rule(policy['definition']):
                        unoverridden = [row for row in counted_here(selected, a, b) if not excused(row[0]['id'], row[1])]
                        if len(unoverridden) < len(selected):
                            if kind == 'max_hours':
                                overridden = workload_actual(rule, unoverridden, a, b, zone)[0][1] <= rule['hours'] + 1e-9
                            elif kind == 'max_duties':
                                if code == 'SUPERVISOR_REQUIRED':
                                    # The limit's own count says nothing about a missing supervisor: only the
                                    # unsupervised duty's own reason answers for it.
                                    overridden = unsupervised.isdisjoint(s['id'] for s, _, _, _ in unoverridden)
                                elif rule.get('group_by') == 'weekday' and detail and 'weekday' in detail:
                                    overridden = dict(workload_actual(rule, unoverridden, a, b, zone)).get(detail['weekday'], 0) <= rule['maximum'] + 1e-9
                                elif rule.get('group_by') == 'supervisor' and detail and 'supervisor_person_id' in detail:
                                    overridden = dict(workload_actual(rule, unoverridden, a, b, zone)).get(detail['supervisor_person_id'], 0) <= rule['maximum'] + 1e-9
                                else:
                                    overridden = workload_actual(rule, unoverridden, a, b, zone)[0][1] <= rule['maximum'] + 1e-9
                            elif kind == 'max_consecutive_weekends':
                                count_wk = (detail or {}).get('weekends')
                                if count_wk is not None:
                                    tz = ZoneInfo(zone)
                                    in_window = [(s, p, c, d) for s, p, c, d in selected if overlaps(a, b, c, d)]
                                    wk_days = {(c.astimezone(tz).date() - timedelta(days=c.astimezone(tz).date().weekday()))
                                               for _, _, c, _ in in_window}
                                    un_wk_days = {(c.astimezone(tz).date() - timedelta(days=c.astimezone(tz).date().weekday()))
                                                  for _, _, c, d in unoverridden if overlaps(a, b, c, d)}
                                    overridden_wks = len(wk_days - un_wk_days)
                                    overridden = (count_wk - overridden_wks) <= rule['maximum']
                                else:
                                    overridden = not any(overlaps(a, b, wa, wb)
                                                         for wa, wb, _ in workload_weekend_violations(data, policy, pid, unoverridden, targets, decide))
                            elif kind == 'max_consecutive_days':
                                tz = ZoneInfo(zone)
                                counted_days = (detail or {}).get('days')
                                if counted_days is not None:
                                    in_window = [(s, p, c, d) for s, p, c, d in selected if overlaps(a, b, c, d)]
                                    all_days = {c.astimezone(tz).date() for _, _, c, _ in in_window}
                                    un_days = {c.astimezone(tz).date() for _, _, c, d in unoverridden if overlaps(a, b, c, d)}
                                    overridden_days = len(all_days - un_days)
                                    overridden = (counted_days - overridden_days) <= rule['maximum']
                                else:
                                    overridden = not any(
                                        consecutive_day_count(rule, len(run), ordinary) > rule['maximum']
                                        and overlaps(a, b, local_midnight(run[0], zone), local_midnight(run[-1] + timedelta(days=1), zone))
                                        for run, ordinary in workload_day_observations(unoverridden, zone, decide))
                            elif kind == 'travel_buffer' and detail:
                                pair_ids = {detail.get('previous_shift_id'), detail.get('next_shift_id')}
                                overridden = any(s['id'] in pair_ids and excused(s['id'], p) for s, p, _, _ in selected)
                out_detail = ({"exception_id": exc["id"], **{k: detail[k] for k in ('stood_on',) if k in (detail or {})}} if exc
                              else ({**(detail or {}), 'override_applied': True} if overridden else detail))
                add("RULE_EXCEPTION" if exc else code, "Approved exception applies" if exc else message,
                    (chosen or focal[0][0])["id"], pid, a, b, "warning" if exc or overridden else severity, policy,
                    out_detail)

            if asked_windows and kind in {'max_hours', 'max_duties'}:
                line = policy.get('template_line') or {}
                key = (reported_rule_id(policy), line.get('line'), line.get('slot'), json.dumps(policy.get('count_bucket')), pid)
                for a, b in asked_windows.get(key, ()):
                    counted_windows[key, (a, b)] = dict(workload_actual(rule, selected, a, b, zone))
            if kind in {"min_rest", "travel_buffer"}:
                for gap in workload_gaps(data, rule, selected, focus, names, policy=policy, pid=pid):
                    s, t = gap['previous'], gap['current']
                    duty, turned = stands_on(data, focus, t, s)
                    detail = {"required_hours": gap['required_hours'], "actual_hours": gap['actual_hours'],
                              "previous_shift_id": s['id'], "next_shift_id": t['id'], **turned}
                    if gap['unknown_location']:
                        if gap['actual_hours'] < gap['required_hours']:
                            violation("EXTERNAL_LOCATION_UNKNOWN", "External duty location is unknown; transition feasibility cannot be confirmed", gap['start'], gap['end'], duty, detail)
                        continue
                    if not defer_limit and gap['actual_hours'] < gap['required_hours']:
                        violation("MIN_REST" if kind == "min_rest" else "TRAVEL_BUFFER", policy["name"], gap['start'], gap['end'],
                                  duty, detail)
            elif kind == "max_hours":
                limit = rule["hours"]
                for a, b, actual in hour_windows:
                    if late and actual > limit + 1e-9:
                        actual = workload_actual(rule, counted_here(selected, a, b), a, b, zone)[0][1]
                    if actual > limit + 1e-9:
                        violation("MAX_HOURS", policy["name"], a, b,
                                  detail={"actual": round(actual, 4), "maximum": limit})
            elif kind == "max_duties":
                per_supervisor = rule.get('group_by') == 'supervisor'
                starts = [c for _, _, c, _ in selected] if len(selected) > 8 else None
                tz = zone_info(zone) if rule.get('group_by') == 'weekday' else None
                for a, b in _focal_workload_windows(data, rule, selected, focal, zone, decide):
                    window_selected = (selected[bisect_left(starts, a):bisect_left(starts, b)]
                                       if starts is not None else selected)
                    if late and (per_supervisor or len(window_selected) > rule['maximum']):  # a missing supervisor is told at any count
                        window_selected = counted_here(window_selected, a, b)
                    if rule.get('group_by') == 'weekday':
                        for weekday, actual in workload_actual(rule, window_selected, a, b, zone):
                            if actual > rule['maximum'] and any(s['id'] in targets and a <= c < b
                                    and c.astimezone(tz).weekday() == weekday for s, _, c, _ in window_selected):
                                violation('MAX_DUTIES', policy['name'], a, b,
                                    detail={'actual': actual, 'maximum': rule['maximum'],
                                            'weekday': weekday, 'group_by': 'weekday'})
                        continue
                    if per_supervisor:
                        missing = {s['id']: s for s, p, c, _ in window_selected
                                   if a <= c < b and not p.get('supervisor_person_id')}
                        # Each finding names its duty. One outside this check shows on the person's first duty here.
                        for chosen, ids in ((None, missing.keys() - targets),
                                            *((s, {sid}) for sid, s in missing.items() if sid in targets)):
                            if ids:
                                violation('SUPERVISOR_REQUIRED', 'Select a supervisor for matching duties to check this limit',
                                          a, b, chosen, unsupervised=ids)
                        for supervisor, actual in workload_actual(rule, window_selected, a, b, zone):
                            if actual > rule['maximum'] and any(s['id'] in targets and a <= c < b
                                    and p.get('supervisor_person_id') == supervisor for s, p, c, _ in window_selected):
                                violation('MAX_DUTIES', policy['name'], a, b,
                                    detail={'actual': actual, 'maximum': rule['maximum'],
                                            'supervisor_person_id': supervisor, 'group_by': 'supervisor'})
                        continue
                    actual = workload_actual(rule, window_selected, a, b, zone)[0][1]
                    limit = rule["maximum"]
                    if actual > limit + 1e-9:
                        violation("MAX_DUTIES", policy["name"], a, b,
                                  detail={"actual": round(actual, 4), "maximum": limit})
            elif kind == 'max_consecutive_weekends':
                for a, b, count in workload_weekend_violations(data, policy, pid, selected, targets, decide):
                    violation('CONSECUTIVE_WEEKENDS', policy['name'], a, b,
                              detail={'weekends': count, 'maximum': rule['maximum']})
            elif kind == "max_consecutive_days":
                for run, ordinary in workload_day_observations(selected, zone, decide):
                    counted = consecutive_day_count(rule, len(run), ordinary)
                    if counted > rule["maximum"]:
                        a, b = local_midnight(run[0], zone), local_midnight(run[-1] + timedelta(days=1), zone)
                        if any(overlaps(a, b, c, d) for _, _, c, d in focal):
                            detail = {"days": counted, "maximum": rule["maximum"]}
                            if rule.get('overtime_extension_days'):
                                detail.update(total_days=len(run), ordinary_days=ordinary,
                                              overtime_extension_days=rule['overtime_extension_days'])
                            violation("CONSECUTIVE_DAYS", policy["name"], a, b, detail=detail)

        policy_parts = {}
        old_parts = (retained_people or {}).get(str(policy_index), {})
        for pid in person_order:
            if only is not None and pid not in only or named is not None and pid not in named or not takes(pid):
                continue
            if retained_people is not None and pid not in partial['people']:
                retained = old_parts.get(pid, [])
                findings.extend(retained)
                if retained:
                    policy_parts[pid] = retained
                continue
            entries = commitments.get(pid, ())
            if ((p_req_people is not None and pid not in p_req_people)
                    or (policy_setups is not None and person_setups.get(pid, frozenset()).isdisjoint(policy_setups))):
                if hours_by_person is not None and pid not in hours_by_person:
                    hours_by_person[pid] = ([], (), (), ())
                if person_cache is not None:
                    person_cache[id(policy), pid] = (policy, signatures.get(pid), tuple(s for s, _, _, _ in entries), [])
                continue
            found_at = len(findings)
            signature = signatures.get(pid)
            cached = person_cache.get((id(policy), pid)) if person_cache is not None else None
            if cached is not None and cached[0] is policy and cached[1] == signature:
                # Replay canonical additions, including duplicate suppression and current finding decoration.
                for args, kwargs in cached[3]:
                    add(*args, **kwargs)
                if session_parts and len(findings) > found_at:
                    policy_parts[pid] = findings[found_at:]
                continue
            additions = []
            def record(*args, **kwargs):
                additions.append((args, kwargs))
                add(*args, **kwargs)
            check_person(pid, entries, record if person_cache is not None else add)
            if session_parts and len(findings) > found_at:
                policy_parts[pid] = findings[found_at:]
            if person_cache is not None:
                # Retain the session objects so a discarded trial's identity cannot be recycled into a cache hit.
                person_cache[id(policy), pid] = (policy, signature, tuple(s for s, _, _, _ in entries), additions)

        if policy_parts:
            personal_parts[str(policy_index)] = policy_parts

    from .quotas import (evaluate_quotas, global_quota_error, applicable_policies as _quota_applicable_policies,
                         period_bounds as _quota_period_bounds, QUOTA_DEVIATION_CODES as _QUOTA_DEV_CODES,
                         METRIC_VERSION)
    if partial is not None and not complete_partial:
        if partial.get("include_resources"):
            from .resources import evaluate_resources
            evaluate_resources(data, definitions, shifts, partial["shifts"], add, room_areas, valid_dates,
                               may_reserve=lambda shift: type_may_reserve(data, shift), replay=resource_replay)
        subjects = partial["people"] if data.get("quota_subjects") is None else partial["people"] & set(data["quota_subjects"])
        # Own-duty prechecks request no quotas; department reports cannot decide their overlap/rest/limit errors.
        quota_report = evaluate_quotas(beside_facts(data, {"quota_subjects": subjects, "_overlap_pairs": overlap_pairs}), add, ancestor_ids, exception_for,
                                       explain=causes.quota if causes else None, contribution_cache=contribution_cache,
                                       draft_assignment_save=draft_assignment_save,
                                       **({'person_shifts': person_shifts} if person_shifts is not None else {})) if subjects else None
        if (subjects and data.get('workspace') and not data.get('_skip_staffing_quota')
                and data.get('_balance_focus') is not None
                and any(p['status'] == 'active'
                        and p['definition'].get('severity') == 'mandatory'
                        and not p.get('_older_version')
                        and p['definition']['rule'].get('kind') == 'balance_goal'
                        and p['definition']['rule'].get('distribution') == 'share'
                        and p['definition']['rule'].get('share_bound') == 'maximum'
                        for p in counted_policies)):
            from .fairness import evaluate_goals
            balance_focus = data.get('_balance_focus')
            goal_focus = (sorted(balance_focus) if balance_focus is not None
                          else sorted({s['id'] for s in data['shifts']}))
            evaluate_goals({**data, 'focus_ids': goal_focus, '_distribution_people': set(subjects)},
                           add, quota_report={}, mandatory_share_caps_only=True)
        # Which check each finding came from: the sessions' own checks, or the people's (overlaps, limits, quotas).
        session_items = without_replaced_older([f for f in findings[:session_found] if f["code"] != "TIME_OVERLAP"])
        person_items = without_replaced_older([f for f in findings[:session_found] if f["code"] == "TIME_OVERLAP"] + findings[session_found:])
        return {"session_findings": checked_findings(session_items, data),
                "person_findings": checked_findings(person_items, data),
                'coverage': coverage,
                **({'capacity_absence': capacity_absence} if capacity_absence else {}),
                **({'counted_windows': counted_windows} if asked_windows else {}),
                "quota_report": quota_report}

    if shape_policies or data.get('wishes'):
        from .patterns import evaluate_shapes
        if can_inc_shapes and complete_partial:
            inc_people = set(partial['people'])
            affected_commitments = {pid: commitments[pid] for pid in inc_people if pid in commitments}
            for policy_index, policy in shape_policies:
                skind = policy['definition']['rule']['kind']
                if skind in _PURE_SHAPE_KINDS:
                    old_parts = (retained_people or {}).get(str(policy_index), {})
                    new_by_pid = defaultdict(list)
                    def shape_capture(code, message, shift=None, person=None, a=None, b=None, severity="error",
                                      rule=None, extra=None, explanation=None, counted_trainees=None):
                        before_len = len(findings)
                        add(code, message, shift, person, a, b, severity, rule, extra, explanation, counted_trainees)
                        if len(findings) > before_len:
                            new_by_pid[person].append(findings.pop())
                    if affected_commitments:
                        evaluate_shapes(data, affected_commitments, focus, shape_capture, policies=[policy], wishes=[])
                    policy_parts = {}
                    for pid in person_order:
                        if pid not in inc_people:
                            retained = old_parts.get(pid, [])
                            if retained:
                                findings.extend(retained)
                                if session_parts:
                                    policy_parts[pid] = retained
                        else:
                            added_rows = new_by_pid.get(pid)
                            if added_rows:
                                findings.extend(added_rows)
                                if session_parts:
                                    policy_parts[pid] = added_rows
                    if policy_parts:
                        personal_parts[str(policy_index)] = policy_parts
                else:
                    evaluate_shapes(data, commitments, focus, add, policies=[policy], wishes=[])
            if data.get('wishes'):
                evaluate_shapes(data, {}, focus, add, policies=[])
        else:
            if session_parts and shape_policies:
                pure_shape_ids = {id(p): idx for idx, p in shape_policies
                                  if p['definition']['rule']['kind'] in _PURE_SHAPE_KINDS}
                recorded_shapes = defaultdict(lambda: defaultdict(list))
                def shape_record(code, message, shift=None, person=None, a=None, b=None, severity="error",
                                 rule=None, extra=None, explanation=None, counted_trainees=None):
                    before_len = len(findings)
                    add(code, message, shift, person, a, b, severity, rule, extra, explanation, counted_trainees)
                    if len(findings) > before_len and isinstance(rule, dict):
                        pidx = pure_shape_ids.get(id(rule))
                        if pidx is not None and person is not None:
                            recorded_shapes[pidx][person].append(findings[-1])
                evaluate_shapes(data, commitments, focus, shape_record, policies=counted_policies)
                for pidx, by_pid in recorded_shapes.items():
                    if by_pid:
                        personal_parts[str(pidx)] = dict(by_pid)
            else:
                evaluate_shapes(data, commitments, focus, add, policies=counted_policies)
    check()

    def _incremental_quotas():
        if not (complete_assignment_partial and 'dates' in partial and partial.get('include_resources')
                and quota_source is None and data.get('quota_subjects') is None
                and not (data.get('workspace') or {}).get('target_overrides')):
            return False, None
        catalogue = data['_quota_policies'] if '_quota_policies' in data else _quota_applicable_policies(data)
        if not catalogue and not data.get('quota_context', {}).get('limit_exceeded'):
            return True, None
        prev_qr = partial['previous'].get('quota_report')
        if (not isinstance(prev_qr, dict) or prev_qr.get('complete') is not True
                or prev_qr.get('metric_version') != METRIC_VERSION
                or data.get('quota_context', {}).get('limit_exceeded')
                or any(p.get('_apply_quality') for p in catalogue)
                or (any(p['definition']['rule'].get('exclude_fixed_schedule') for p in catalogue)
                    and any(series_definition(s).get('usual_assignees_fixed', False) for s in shifts))):
            return False, None
        policy_names = {p['id']: p.get('name') for p in catalogue}
        if any(row.get('policy_name') is not None and row['policy_id'] in policy_names
               and row['policy_name'] != policy_names[row['policy_id']]
               for row in prev_qr.get('rows', [])):
            return False, None
        people_map = data.get('people') or {}
        renamed_people = {
            row['person_id'] for row in prev_qr.get('rows', [])
            if (people_map.get(row['person_id']) or {}).get('display_name', row['display_name']) != row['display_name']
        }
        inc_people = set(partial['people']) | renamed_people
        sorted_catalogue = sorted(catalogue, key=lambda p: p['id'])
        policy_order_map = {}
        tz_name = prev_qr.get('timezone') or zone
        for pos, p in enumerate(sorted_catalogue):
            try:
                pa, pb = _quota_period_bounds(p, tz_name)
            except ValueError:
                return False, None
            tline = p.get('template_line') or {}
            prule = p['definition']['rule']
            pkey = (reported_rule_id(p), pa.isoformat(), pb.isoformat(), prule['metric'], prule['comparison'],
                    tline.get('line'), tline.get('slot'), tuple(p.get('count_bucket') or ()))
            if pkey in policy_order_map:
                return False, None
            policy_order_map[pkey] = pos
        quota_dev_codes = set(_QUOTA_DEV_CODES.values())
        retained_q_findings = []
        for f in finding_observations({'findings': partial['previous'].get('findings', [])}):
            det = f.get('detail') or {}
            # Of the approved exceptions, only a quota's says what was counted.
            if f['code'] not in quota_dev_codes and not (
                    f['code'] == 'RULE_EXCEPTION' and {'amount', 'actual', 'difference'} <= det.keys()):
                continue
            if f.get('person_id') in inc_people:
                continue
            fkey = (f.get('rule_id'), f.get('start'), f.get('end'), det.get('metric'), det.get('comparison'),
                    det.get('line'), det.get('slot'), tuple(det.get('count_bucket') or ()))
            pos = policy_order_map.get(fkey)
            if pos is None:
                return False, None
            retained_q_findings.append((pos, f.get('person_id') or '', f))
        new_q_calls = []
        def quota_capture(*args, **kwargs):
            new_q_calls.append((args, kwargs))
        inc_quota_view = (data.view(_quota_policies=catalogue, quota_subjects=inc_people, _overlap_pairs=overlap_pairs)
                          if hasattr(data, 'view')
                          else {**data, '_quota_policies': catalogue, 'quota_subjects': inc_people, '_overlap_pairs': overlap_pairs})
        partial_qr = evaluate_quotas(
            beside_facts(data, {'_quota_policies': catalogue, 'quota_subjects': inc_people, '_overlap_pairs': overlap_pairs}),
            quota_capture, ancestor_ids, exception_for,
            explain=causes.quota if causes else None,
            contribution_cache=contribution_cache)
        if partial_qr is None or partial_qr.get('complete') is not True:
            return False, None
        new_q_findings = []
        for q_args, q_kwargs in new_q_calls:
            before_len = len(findings)
            add(*q_args, **q_kwargs)
            if len(findings) > before_len:
                f = findings.pop()
                det = f.get('detail') or {}
                fkey = (f.get('rule_id'), f.get('start'), f.get('end'), det.get('metric'), det.get('comparison'),
                        det.get('line'), det.get('slot'), tuple(det.get('count_bucket') or ()))
                new_q_findings.append((policy_order_map.get(fkey, len(sorted_catalogue)), f.get('person_id') or '', f))
        merged_rows = [row for row in prev_qr.get('rows', []) if row['person_id'] not in inc_people]
        merged_rows.extend(partial_qr.get('rows', []))
        merged_rows.sort(key=lambda row: (row['display_name'].casefold(), row['person_id'], row['policy_id'], counting_key(row)))
        counted_ids = {r['policy_id'] for r in merged_rows}
        empty_ids = [i for i in prev_qr.get('empty_policy_ids', []) if i not in counted_ids]
        combined_findings = sorted(retained_q_findings + new_q_findings, key=lambda item: (item[0], item[1]))
        findings.extend(f for _, _, f in combined_findings)
        return True, {**prev_qr, 'fingerprint': data.get('fingerprint'), 'rows': merged_rows, 'empty_policy_ids': empty_ids}

    if data.get('_skip_staffing_quota'):
        quota_report = None
    else:
        used_inc_quotas, quota_report = _incremental_quotas()
        if not used_inc_quotas:
            quota_report = evaluate_quotas(beside_facts(data, {**(quota_source or {}), '_overlap_pairs': overlap_pairs}),
                                           add, ancestor_ids, exception_for,
                                           explain=causes.quota if causes else None,
                                           contribution_cache=contribution_cache)
    check()

    from .fairness import evaluate_goals
    goal_data = data if goal_source is None else {**data, **goal_source}
    if (include_fairness_goals and data.get("workspace") and not data.get('_skip_staffing_quota')
            and complete_assignment_partial and 'dates' in partial and partial.get('include_resources')
            and goal_source is None and isinstance(partial['previous'].get('goals'), list)
            and not any(series_definition(s).get('usual_assignees_fixed', False) for s in shifts if s['id'] in focus)):
        known_who = {g['goal_id']: [r['person_id'] for r in g['people']]
                     for g in partial['previous']['goals']
                     if g.get('goal_id') and not g.get('quota_target') and not g.get('pairs')
                     and not g.get('distribution')
                     and g.get('metric') not in ('supervision', 'pair_exposure')
                     and isinstance(g.get('people'), list)}
        if known_who:
            goal_data = (goal_data.view(_known_goal_people=known_who)
                         if hasattr(goal_data, 'view')
                         else {**goal_data, '_known_goal_people': known_who})
    goals = (evaluate_goals(goal_data, add, quota_report=quota_report or {})
             if include_fairness_goals and data.get("workspace") and not data.get('_skip_staffing_quota') else [])
    if _person_blockers_only:
        # The remaining reports are advisory or session-wide. Never return a validity
        # verdict for this reduced check. Keep personal quota and fairness errors above.
        check()
        return {'findings': checked_findings(without_replaced_older(findings), data)}
    if data.get('workspace') and not data.get('_skip_staffing_quota') and eval_pidx['has_lead_turns']:
        from .allocation_score import least_used_lead_items
        from .generation import allocation_strengths, least_used_lead_goals
        from .score import saved_roster
        lead_goals = least_used_lead_goals(data)
        lead_details = {}
        for policy, shift, pid, turns, lowest, gap, _ in least_used_lead_items(
                saved_roster(data) if lead_goals else data, lead_goals,
                strengths=allocation_strengths(data) if lead_goals else None,
                details=lead_details):
            if gap:
                detail = lead_details.get((id(policy), shift['id'], pid), {})
                skipped_names = [row['display_name'] for row in detail.get('skipped_candidates', ())]
                if detail.get('same_day_switch') and turns <= lowest + detail.get('leeway', 0):
                    msg = 'A qualified person in this lead group already led an earlier session today'
                else:
                    msg = 'A qualified person in this lead group has fewer earlier turns'
                if skipped_names:
                    msg += f" ({', '.join(skipped_names[:4])})"
                add('LEAD_TURNS_PREFERENCE', msg,
                    shift['id'], pid, aware(shift['start']), aware(shift['end']), severity='warning',
                    rule=policy, extra={'lead_turns': turns, 'fewest_turns': lowest, **detail})
    check()

    from .resources import evaluate_resources
    session_report_focus = focus if session_focus is None else (focus & session_focus)
    evaluate_resources(data, definitions, shifts, session_report_focus, add, room_areas, valid_dates,
                       may_reserve=lambda shift: type_may_reserve(data, shift), replay=resource_replay)
    from .fill_priority import allocation_round_measurements, trainee_place_report
    focused = {sid: shifts_by_id[sid] for sid in sorted(session_report_focus & shifts_by_id.keys())}
    # Reconciliation needs the run audience for the limit, but stores the standalone
    # draft's warnings and counts. Keep the weekly proof on its original trial.
    saved = data
    if '_round_launch' in data or scoped_sup_only:
        saved = dict(data)
        saved.pop('_round_launch', None)
        if scoped_sup_only:
            saved.pop('_supervision_commitments', None)
    trainee_places = trainee_place_report(saved, focused, add, original=allocation_round_source)
    allocation_rounds, apply_rounds = [], []
    if partial is None and session_focus is None and not data.get('skip_coverage') and not data.get('_skip_staffing_quota'):
        args = focused, presence, coverage, staffing, cover_peers
        if apply_round_source is not None:
            apply_rounds = allocation_round_measurements(data, *args, original=apply_round_source,
                                                         overlap_pairs=double_booked)
        allocation_rounds = allocation_round_measurements(
            saved if apply_round_source is not None else data, *args,
            original=allocation_round_source,
            overlap_pairs=None if apply_round_source is not None else double_booked,
        )

    rounds = None if trial or skip_rounds else round_report(
        data, shifts, weekly, raw_policies, add, check, proof=_round_proof,
        breaches={f['code'] for f in findings if f['severity'] == 'error'} if weekly else set())
    from .ranked_turns import ranked_goals, ranked_report
    ranked = ranked_goals(data) if not quota_only else []
    ranked_turns = None if trial or skip_rounds else ranked_report(
        data, data['shifts'], ranked, raw_policies, add, check, proof=_ranked_proof)
    retained_findings = ({id(f): f for f in partial['previous']['findings']}
                         if complete_partial and isinstance(partial['previous'].get('findings'), list) else None)
    findings = checked_findings(without_replaced_older(findings), data, retained=retained_findings)
    check()
    if '_published_session_checks' in data:
        checked = data['_published_session_checks']
        people = data['person_rule_subjects']
        quota_incomplete = quota_report is not None and not quota_report['complete']
        # Quotas already use the amendment's people and dates. A global failure still leaves those duties unchecked.
        findings = [f for f in findings if f['shift_id'] in checked or f['person_id'] in people
                    or checked.intersection((f.get('detail') or {}).get('affected_shift_ids', []))
                    or (quota_incomplete and global_quota_error(f))]
    if (causes is not None and not quota_only and not data.get('skip_coverage')
            and not data.get('_skip_staffing_quota') and (partial is None or complete_partial)):
        findings = causes.annotate_open_place_limits(
            findings,
            raw_policies=raw_policies,
            active_policies=policies,
            counted_policies=counted_policies,
            ordered_groups=ordered_groups,
            quota_report=quota_report,
            data_focus_set=focus,
            has_amendment_scope='_published_session_checks' in data,
        )
    from .generation_scope import population_info
    population = population_info(data)
    from .capacity_absence import projection_for_shift
    capacity_absence = {shift['id']: projection for shift in data['shifts']
                        if (projection := projection_for_shift(shift)) is not None}
    return {"engine_version": ENGINE_VERSION, "contracts": check_contracts(), "fingerprint": data.get("fingerprint"),
            "valid": not any(f["severity"] == "error" for f in findings),
            "error_count": sum(f["severity"] == "error" for f in findings),
            "warning_count": sum(f["severity"] == "warning" for f in findings),
            "findings": findings, "coverage": coverage,
            **({'capacity_absence': capacity_absence} if capacity_absence else {}),
            **({'counted_windows': counted_windows} if asked_windows else {}),
            **({'_person_parts': personal_parts} if session_parts else {}),
            **({'_session_parts': [index for index, f in enumerate(findings)
                if tuple(f.get(key) for key in ('code', 'shift_id', 'person_id', 'rule_id', 'start')) in session_keys]}
               if session_parts else {}),
            **({"quota_report": quota_report} if quota_report is not None else {}),
            **({"goals": goals} if goals else {}),
            **({"trainee_places": trainee_places} if trainee_places else {}),
            **({"weekly_rounds": rounds} if rounds else {}),
            **({"_rounds_pending": True} if weekly and rounds is None else {}),
            **({"allocation_rounds": allocation_rounds} if allocation_rounds else {}),
            **({"_apply_rounds": apply_rounds} if apply_round_source is not None else {}),
            **({"ranked_turns": ranked_turns} if ranked_turns else {}),
            **({"_ranked_pending": True} if ranked and ranked_turns is None else {}),
            **({"planning_population": population} if population is not None else {}), **rules_note}
