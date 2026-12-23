"""The rules and exceptions a publication was checked with (#4324): written with it, read by every reader of it.

A published rota keeps the rules it was checked with. Its draft's captured rules are not enough: a rule can be added,
changed or removed after the draft was made. So the publish saves the set its check used, and `_snapshot_context`
(apps/api/snapshots.py) gives a published rota that set. Nothing else reads or writes the table.

The row never changes, so it holds no name and no free text: a person's details are removed on their own row, and a
rule's name is read from today's rule. What is kept is a fixed list (KEPT). A field missing from it stays out, and
tests/test_publication_rules.py fails until the new field is on KEPT or LEFT_OUT."""
import logging
import re

from sqlalchemy import select

from . import models as m
from .serialization import json_value

log = logging.getLogger('rota.api')
FORMAT = 1
UNLISTED = {'name': 'Rule no longer listed', 'owner': '', 'source': ''}
_UUID = re.compile(r'[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}')

# Fields of a rule's own row, the marks the check puts on a copy (workspace_baselines.live_safety_inputs), the numbers
# of a catalogue rule's line and the names of the settings groups. The rest are fields of PolicyDefinition and below.
ROW = frozenset({'id', 'revision', 'department_id', 'kind', 'status', 'active', 'starts_on', 'ends_on', 'created_at',
                 'created_by', 'approved_by', 'seq', 'definition'})
MARKS = frozenset({'_source_policy_id', '_current_safety_scope', '_skip_safety_scope', '_live_mandatory_recheck', '_live_zero'})
NUMBERS = frozenset({'apply', 'max', 'min', 'priority', 'session_priority', 'target'})
KINDS = frozenset({
    'absence_closure', 'allocation_overtime', 'allocation_preference', 'balance_goal', 'block_quota', 'days_off_run',
    'duty_alternation', 'forbidden_transition', 'handover_overlap', 'max_consecutive_days', 'max_consecutive_duty_days',
    'max_consecutive_weekends', 'max_duties', 'max_hours', 'maximum_participants', 'min_rest', 'minimum_cover',
    'rest_after_duty_run', 'restriction', 'run_length', 'shift_succession', 'spread_evenly', 'staffing_combinations',
    'supervision_continuity', 'supervision_limit', 'team_lead_requirement', 'together_apart', 'travel_buffer',
    'weekend_shape'})
DEFINITION = frozenset('''
    aggregation aim allow_closure alternation_unit amount anchor_on apply_max_deficit assignment_type_id
    assignment_type_ids auto_close balance_between_people balance_by balance_target_mode balance_target_share
    balance_weight balance_window balance_window_days block_when_mandatory_cover_affected calendar_entry_id
    capability_ids catalogue_id catalogue_version category_id category_ids chain_rotations combinations companion_count
    comparison conditions continuity count count_scope credit_conditions credit_minimum_others days destination_line_id
    distribution distribution_period effective_on end_time ends_on exception_allowed exclude_fixed_schedule
    exclude_from_workload_targets field first_trainee_places from_days_before from_location_id from_start from_type_id
    from_type_ids group_by groups history_length history_unit holder hours id include_overtime kind lead_hash lead_only
    lead_priority leave_buffer_days legacy_lead_conversion level line_id line_index line_number lines listed_only
    location_id match maximum maximum_amount maximum_gap measure merged_ids metric minimum minimum_pairings minutes mode
    n number_key numbers on op optimize_greedy order_scope overflow_category_ids overflow_maximum overrides overtime
    overtime_extension_days overtime_only overtime_pins overtime_priority pairing participation partners per_person
    period period_days period_months person_amounts person_id person_ids policy_id precedence_partition primitive_kind
    priority priority_groups programme_id prorate_department_days prorate_partial_windows proration_basis
    proration_bounds proration_weekdays protected_side reference_days repeat replaces_id required_policy_ids rest_days
    revision rotation_type_id rounding rule run_days same_supervisor schema_version scope seeded_line_ids
    selection_order selection_period sequence_starts_on series_length service_id service_ids session_priority settings
    severity shape share_adjustment share_bound share_by slot source_bindings source_default source_history_id
    source_manifest_hash source_order sources start_time starts_on strength strict_weekly_group supervisor_conditions
    supervisor_ids supervisor_relationship tags target_amount target_share target_strength tiers to_location_id to_start
    to_type_id to_type_ids token tolerance_percent tolerance_units trainee_category_ids trainee_place turn_period
    type_id type_order type_revision unit value values volunteer_required weekdays weekend_days weekend_start weight
    when_conditions when_person_ids where who window window_alignment window_anchor_on window_days within within_days
    workload_mode workspace_id'''.split())
KEPT = ROW | MARKS | NUMBERS | KINDS | DEFINITION
# Names and free text, each read from its present row instead. An entry of a date set is kept by its place (entry_refs).
LEFT_OUT = frozenset({'name', 'owner', 'source', 'reason', 'note', 'entry_names', 'approval_transition'})
EXCEPTION = ('id', 'revision', 'department_id', 'policy_id', 'policy_revision', 'person_id', 'starts_on', 'ends_on',
             'status', 'approved_by')


def _entries(publication):
    """The entry names of the publication's own date sets, in one order: a kept rule names an entry by its place here."""
    return sorted({entry['name'] for row in (publication.snapshot.get('date_sets') or {}).values()
                   for entry in row.get('entries') or () if entry.get('name')})


def _clean(value, places, unknown):
    if isinstance(value, dict):
        kept = {}
        for key, item in value.items():
            if key == 'entry_names':
                # An entry this rota's date sets do not have matches no day, now as then.
                kept['entry_refs'] = [places.get(name, -1) for name in item]
            elif key in KEPT or _UUID.fullmatch(str(key)):
                kept[key] = _clean(item, places, unknown)
            elif key not in LEFT_OUT:
                unknown.add(str(key))
        return kept
    if isinstance(value, (list, tuple)):
        return [_clean(item, places, unknown) for item in value]
    return value


def _restored(value, entries):
    if isinstance(value, dict):
        return {('entry_names' if key == 'entry_refs' else key):
                ([entries[place] if place >= 0 else '' for place in item] if key == 'entry_refs' else _restored(item, entries))
                for key, item in value.items()}
    if isinstance(value, list):
        return [_restored(item, entries) for item in value]
    return value


def checked_sources(result, *, captured):
    """What `keep` saves, taken from a snapshot before its rules are resolved. Shares the snapshot's rows."""
    from packages.domain.rule_lines import seeded_policies
    return {'policies': seeded_policies(result['policies'], result.get('policy_seed_lines') or []),
            'exceptions': result['exceptions'], 'source_bindings': result.get('source_bindings') or [],
            'captured': captured}


def keep(db, publication, sources):
    """Save the rules the publish check used, in the publish transaction."""
    unknown = set()
    places = {name: place for place, name in enumerate(_entries(publication))}
    rules = {'policies': _clean(json_value(sources['policies']), places, unknown),
             'exceptions': [{key: row.get(key) for key in EXCEPTION} for row in json_value(sources['exceptions'])],
             'bindings': sorted([row['source_policy_id'], row['source_revision']] for row in sources['source_bindings']),
             'captured': bool(sources['captured'])}
    if unknown:
        # A rule read without one of its fields could be weaker: the row says so, and its readers with it (unknown_note).
        rules['incomplete'] = sorted(unknown)
        log.warning('publication_rules_unknown_fields', extra={'fields': sorted(unknown)})
    db.add(m.PublicationRules(publication_id=publication.id, department_id=publication.department_id,
                              format=FORMAT, rules=rules))


def checked_rules(db, publication, source_bindings):
    """The rules this publication was checked with, as snapshot inputs; None when it has no row (issued before the table
    existed, or by an earlier release during an update). `source_bindings`: those in force when it was published."""
    row = db.get(m.PublicationRules, publication.id)
    if row is None:
        return None
    if row.format != FORMAT:
        raise ValueError('This publication keeps its rules in a format this release cannot read')
    policies = _restored(row.rules['policies'], _entries(publication))
    P, sources = m.Policy, {p.get('_source_policy_id') or p['id'] for p in policies}
    words = {ident: {'name': name, 'owner': owner, 'source': source} for ident, name, owner, source in db.execute(
        select(P.id, P.name, P.owner, P.source).where(P.department_id.in_({p['department_id'] for p in policies})))
        if ident in sources}
    if missing := sources - words.keys():
        log.warning('publication_rules_unlisted', extra={'publication_id': publication.id, 'rules': len(missing)})
    return {'policies': [{**p, **words.get(p.get('_source_policy_id') or p['id'], UNLISTED)} for p in policies],
            'exceptions': [dict(e) for e in row.rules['exceptions']],
            'source_bindings': _bindings(db, row.rules['bindings'], source_bindings, publication),
            # The defaults a rule had are already lines of the kept rule.
            'policy_seed_lines': []}, row.rules['captured']


def _bindings(db, pairs, issued, publication):
    """The kept bindings: immutable rows, found by the rule and revision each one freezes."""
    known = {(row['source_policy_id'], row['source_revision']): row for row in issued}
    wanted = [tuple(pair) for pair in pairs]
    if missing := {pair for pair in wanted if pair not in known}:
        B = m.RuleSourceBinding
        for row in db.scalars(select(B).where(B.source_policy_id.in_({ident for ident, _ in missing}),
                                              B.created_at <= publication.created_at).order_by(B.created_at, B.id)):
            if (row.source_policy_id, row.source_revision) in missing:
                known[row.source_policy_id, row.source_revision] = row.data
    return [known[pair] for pair in wanted]


def unknown_note(db, publication, workspace):
    """The sentence for a publication whose rules are not all known: it has no row, and the rules or exceptions in force
    when it was published are not those its draft had captured; or a field of a rule was not kept. None otherwise.
    Nothing is guessed or written, and the answer for one publication never changes."""
    from packages.contracts.schemas import PUBLISHED_RULES_UNKNOWN
    from .snapshots import _verified_baseline
    row = db.get(m.PublicationRules, publication.id)
    if row is not None:
        return PUBLISHED_RULES_UNKNOWN if row.rules.get('incomplete') else None
    captured = _verified_baseline(db, workspace)[1]
    if not captured or 'policies' not in captured:
        return None  # Read whole, as in force at that moment.
    H, department, states = m.DefinitionHistory, workspace.department_id, {}
    for kind, ident, status in db.execute(select(H.kind, H.object_id, H.snapshot['status'].as_string()).where(
            H.kind.in_(('policy', 'exception')), H.department_id == department,
            H.created_at <= publication.created_at).order_by(H.created_at, H.object_revision)):
        states[kind, ident] = status
    def held(kind, key, status):
        return {(kind, row['id']) for row in captured.get(key) or ()
                if row['department_id'] == department and row['status'] == status}
    issued = {key for key, status in states.items() if status == ('active' if key[0] == 'policy' else 'approved')}
    captured_ids = held('policy', 'policies', 'active') | held('exception', 'exceptions', 'approved')
    return PUBLISHED_RULES_UNKNOWN if issued != captured_ids else None
