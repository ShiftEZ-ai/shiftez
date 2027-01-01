"""Reconcile one shared opening rule without replacing sessions or their people."""
from collections import defaultdict
from datetime import date
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from sqlalchemy import select

from apps.api import models as m, snapshots
from apps.api.errors import require
from packages.contracts import schemas as s
from packages.domain.date_sets import DateSetRangeError, prepare_date_sets
from packages.domain.candidate_evidence import candidate_eligible
from packages.domain.generation_scope import protects_existing
from packages.domain.proposal_reconciliation import comparison
from packages.domain.recurrence import (
    MAX_PREVIEW_DAYS, SeriesResourceUnknown, absence_closure_policy_for, active_absence_closure_policies,
    automatic_closure_candidates, opening_calendar_ids, opening_intervals, series_date_effect,
    stored_series_definition, usual_assignee_fixed,
)
from packages.domain.resources import closed_intervals, closed_opening_days
from packages.domain.time import aware, local_midnight, overlaps
from packages.domain.validation import (authority_intervals, effective_type_definition, evaluate,
                                        prepare_assignment_trials, qualified_supervisor, supervision_commitments)
from .common import scoped


def is_opening(command):
    return command.kind == 'series.reconcile' and 'calendar_id' in command.payload


def impact_participants(row):
    return [{'person_id': p['person_id'], 'source': p.get('source'),
             'fixed': bool(p.get('fixed') or usual_assignee_fixed(row, p['person_id']))}
            for p in row['participants']]


def require_participants(db, actor, impact):
    from apps.api.auth import require_catalogue_read
    from apps.api.baseline_manifest import _visible_people

    require_catalogue_read(actor, 'people')
    people = {p['person_id'] for item in impact for p in item['participants']}
    require(not people or people <= _visible_people(db, actor), 'FORBIDDEN',
            'Review these assignments with a coordinator who can see all affected people.', 403)


def _receipt(row):
    # Bind the decision to this exact occurrence, including retained assignment identities and sources.
    # Derived absence state and live labels can change without editing the session.
    return snapshots.snapshot_hash({key: row.get(key) for key in (
        'id', 'workspace_id', 'revision', 'series_id', 'series_revision', 'occurrence_on', 'start', 'end',
        'assignment_type_id', 'type_revision', 'attributes', 'service_ids', 'location_id', 'participants',
        'cancelled', 'cancellation_reason', 'template_skipped')})


def _transition(row, source, reason):
    prior = dict(row['series_snapshot'])
    closing = not row['cancelled']
    result = {**row, 'series_snapshot': prior, 'revision': row['revision'] + 1, 'cancelled': closing,
              'cancellation_reason': reason if closing else None}
    if closing:
        prior['opening_closure'] = {**source, 'receipt': _receipt(result)}
    else:
        del prior['opening_closure']
    return result


def _targets(data, row, set_id, calendar_id):
    """Attribute only winning, whole-day closures. Other gaps still block a reopening."""
    ids = opening_calendar_ids(data, row['location_id'], row['service_ids'])
    calendars = [data['operating_calendars'][cid] for cid in sorted(ids)]
    intervals = list(opening_intervals(data, row, row['type_snapshot']['definition'], calendars))
    sources = set()
    for calendar, a, b in intervals:
        for day, rule in closed_opening_days(calendar, a, b, data=data):
            if (calendar['active'] and calendar['starts_on'] <= day.isoformat()
                    and (not calendar.get('ends_on') or day.isoformat() < calendar['ends_on'])):
                sources.add((calendar['id'], rule.get('date_set_id')))
    proof = (row.get('series_snapshot') or {}).get('opening_closure')
    previous = (proof['calendar_id'], proof['date_set_id']) if proof else None
    matches = {key for key in sources if key[1] == set_id and (not calendar_id or key[0] == calendar_id)}
    if previous and previous[1] == set_id and (not calendar_id or previous[0] == calendar_id):
        matches.add(previous)
    if not matches:
        return
    key = previous if previous in matches else min(matches)
    other = bool(sources - {key} or (previous and key != previous))
    if key not in sources:
        other |= any(closed_intervals(calendar, a, b, data=data) for calendar, a, b in intervals)
    return key[0], key in sources, other, proof


def _exceptions(data):
    zone = data['organisation']['timezone']
    exceptions = defaultdict(list)
    for exc in data.get('exceptions', []):
        if exc['status'] in ('approved', 'proposed'):
            exceptions[exc['person_id']].append((local_midnight(date.fromisoformat(exc['starts_on']), zone),
                local_midnight(date.fromisoformat(exc['ends_on']), zone), exc['status']))
    return exceptions


def _holds(data, row, series, lineage, proof, other, exceptions, policies):
    from .series_dates import _protected

    snapshot = row.get('series_snapshot') or {}
    if (not series or not snapshot or snapshot.get('id') != row['series_id']
            or snapshot.get('revision') != row['series_revision']):
        yield 'SERIES_LINEAGE_UNKNOWN'
    elif lineage:
        yield lineage
    elif not series['active']:
        yield 'SERIES_CHANGED'
    else:
        effect = series_date_effect(data, series['definition'], date.fromisoformat(row['occurrence_on']))
        if effect == 'omit' or (effect == 'suspend') != bool(snapshot.get('defaults_suspended')):
            yield 'OTHER_CLOSURE'
    if proof and (not row['cancelled'] or _receipt(row) != proof.get('receipt')):
        yield 'SERIES_MODIFIED'
    if (other or row.get('auto_closed') or row.get('closure_policy_id') or row.get('closure_source_absences')
            or row.get('capacity_slot_closures') or row.get('closed') or (row['cancelled'] and not proof)):
        yield 'OTHER_CLOSURE'
    active = {**row, 'cancelled': False} if proof else row
    if code := _protected(active):
        yield code
    if data['workspace'].get('base_publication_id') or data.get('_opening_approved') or data['workspace'].get('accepted_issues'):
        yield 'APPROVAL'
    for person in row['participants']:
        if protects_existing(data, row, person) or person.get('override_reason'):
            yield 'EXCEPTION'
        for a, b, status in exceptions[person['person_id']]:
            if overlaps(aware(person['start']), aware(person['end']), a, b):
                yield 'APPROVAL' if status == 'approved' else 'EXCEPTION'
    policy = absence_closure_policy_for(data, active, policies=policies)
    if policy and not policy['allow_closure']:
        yield 'CLOSURE_DISALLOWED_BY_POLICY'


def _project(data, changes):
    if not changes:
        return data
    return {**data, 'shifts': [changes.get(row['id'], row) for row in data['shifts']]}


def _eligible(context, row):
    seats = row['participants']
    if not all(candidate_eligible(context, seat['person_id'], row) for seat in seats):
        return False
    definition = effective_type_definition(context, row)
    if not definition.get('supervision'):
        return True
    intervals = list(authority_intervals(context, aware(row['start']), aware(row['end'])))
    return any(all(qualified_supervisor(context, row, seat, a, b, definition=definition)
                   for a, b in intervals) for seat in seats)


def _placement_holds(data, ids):
    """Re-evaluate automatic closure on active sessions, where the policy can see them."""
    automatic = {item['shift_id'] for item in automatic_closure_candidates(data)}
    context = prepare_assignment_trials(data)
    context['_supervision_commitments'] = supervision_commitments(context)
    held = {}
    for row in data['shifts']:
        if row['id'] not in ids:
            continue
        if row['id'] in automatic:
            held[row['id']] = ['OTHER_CLOSURE']
        elif not _eligible(context, row):
            held[row['id']] = ['REOPEN_UNSAFE']
    return held


def restoration_holds(data, added_ids):
    """Check proposed additions after proof of selection, before comparing the surviving batch."""
    if not added_ids:
        return {}
    held = _placement_holds(data, added_ids)
    exceptions = _exceptions(data)
    policies = active_absence_closure_policies(data)
    series = {r['id']: r for r in data['recurring_series'] if r['department_id'] == data['workspace']['department_id']}
    for row in data['shifts']:
        if row['id'] in added_ids:
            reasons = set(_holds(data, row, series.get(row['series_id']), None, None, False, exceptions, policies))
            # project_date_plans just placed these people. Existing sessions instead
            # need a fresh placement pass, since their saved skips are historical.
            if row.get('template_skipped') and row['id'] not in held:
                reasons.add('REOPEN_UNSAFE')
            if reasons:
                held[row['id']] = sorted(reasons.union(held.get(row['id'], ())))
    return held


def _compare_restoration(before, after):
    baseline = evaluate(before, explain_findings=False)
    proposed = evaluate(after, explain_findings=False)
    return comparison(baseline, proposed, aggregate_coverage=False)['no_new_problems'], baseline, proposed


def safe_restoration(before, after):
    return _compare_restoration(before, after)[0]


def _occurrence(row):
    return {'start': aware(row['start']), 'end': aware(row['end']),
            'occurrence_on': date.fromisoformat(row['occurrence_on']),
            'defaults_suspended': row['series_snapshot'].get('defaults_suspended', False)}


def _check_reopenings(data, changes, impact, series):
    """Free all newly closed bookings first. Check the retained seats and linked rules as a batch."""
    from .series_dates import date_placements

    reopen = {item['shift_id']: item for item in impact if item['action'] == 'reopen'}
    if not reopen:
        return
    closing = _project(data, {sid: row for sid, row in changes.items() if sid not in reopen})
    grouped = defaultdict(dict)
    for sid in reopen:
        row = changes[sid]
        occurrence = _occurrence(row)
        grouped[row['series_id']][occurrence['occurrence_on']] = occurrence
    placements = date_placements(closing, [(series[key], {}, rows) for key, rows in grouped.items()])

    def hold(sid, reasons):
        reopen.pop(sid).update(action='review', reasons=reasons)
        del changes[sid]

    held = _placement_holds(_project(data, changes), reopen)
    for sid in list(reopen):
        row = changes[sid]
        people, skipped = placements[row['series_id']][date.fromisoformat(row['occurrence_on'])]
        if sid in held:
            hold(sid, held[sid])
        elif skipped or {p.person_id for p in people} != {p['person_id'] for p in row['participants']}:
            hold(sid, ['REOPEN_UNSAFE'])
    if reopen:
        safe, baseline, proposed = _compare_restoration(closing, _project(data, changes))
        if safe:
            return proposed
        for sid in list(reopen):
            hold(sid, ['REOPEN_UNSAFE'])
        return baseline


def _previously_omitted(data, set_id, previous, can_restore, groups, series, *,
                        calendar_id, first, last):
    """The catalogue can compare old rules. A refreshed draft has only its recorded omissions."""
    from .planning import MAX_SHIFTS, series_occurrences
    from .series_dates import project_date_plans, saved_dates

    selection = data.get('_series_selection')
    if previous is not None:
        old = {**data, 'date_sets': previous}
        old['_date_set_cache'] = prepare_date_sets(old)
        candidates = {cid for cid, calendar in data['operating_calendars'].items()
                      if any(r['date_set_id'] == set_id and not r['windows']
                             for r in calendar['definition'].get('date_set_rules', []))}
    else:
        from .series_selection import omitted_by
        can_restore = omitted_by
        candidates = {calendar_id}
    if not candidates:
        return data, [], None
    plans, impact, sources = [], [], {}
    for ident, pattern in series.items():
        if not pattern['active'] or (selection is not None and ident not in selection):
            continue
        if previous is None:
            recorded = {day for day, source in selection[ident].get('omissions', {}).items()
                        if first <= day < last and source == [set_id, calendar_id]}
            if not recorded:
                continue
        saved, conflicts = saved_dates(pattern, groups[ident])
        definition = stored_series_definition(pattern['definition'])
        owners = opening_calendar_ids(data, pattern['location_id'], definition.service_ids)
        typ = data['types'].get(pattern['assignment_type_id'])
        require(typ is not None, 'STALE_PREVIEW', 'Refresh the draft duty types before restoring these sessions.', 409)
        owners.update(data['resource_pools'].get(r['resource_pool_id'], {}).get('calendar_id')
                      for r in typ['definition'].get('resources', []))
        if not owners.intersection(candidates):
            continue
        start = max(first, pattern['starts_on'])
        end = min(last, pattern.get('ends_on') or last)
        available = series_occurrences({**data, 'shifts': []}, SimpleNamespace(**pattern), definition,
                                       date.fromisoformat(start), date.fromisoformat(end))
        additions = {}
        for occurrence in available:
            day = occurrence['occurrence_on']
            if day in saved or (previous is None and day.isoformat() not in recorded):
                continue
            row = {**occurrence, 'location_id': pattern['location_id'], 'service_ids': definition.service_ids,
                   'type_snapshot': typ}
            if previous is not None:
                target = _targets(old, row, set_id, None)
                if not target:
                    continue
                cid, _, other, _ = target
            else:
                cid, other = calendar_id, False
            if (not conflicts and not other and can_restore is not None
                    and can_restore(data, pattern, day, set_id, calendar_id=cid) is True):
                require(len(data['focus_ids']) + len(sources) < MAX_SHIFTS, 'WORKSPACE_LIMIT',
                        f'A rota supports at most {MAX_SHIFTS} sessions', 409)
                additions[day] = occurrence
                sources[ident, day.isoformat()] = cid
                continue
            impact.append({'shift_id': None, 'series_id': ident, 'occurrence_on': day.isoformat(),
                'calendar_id': cid, 'date_set_id': set_id, 'start': row['start'].isoformat(), 'end': row['end'].isoformat(),
                'participants': [], 'action': 'review', 'reasons': ['OTHER_CLOSURE' if other else 'SERIES_LINEAGE_UNKNOWN']})
        if additions:
            plans.append((pattern, {}, additions))
    if not plans:
        return data, impact, None
    proposed = project_date_plans(data, plans)
    added = set(proposed['focus_ids']) - set(data['focus_ids'])
    held = restoration_holds(proposed, added)
    remaining = added - held.keys()
    result = {**proposed, 'shifts': [r for r in proposed['shifts'] if r['id'] not in held],
              'focus_ids': [sid for sid in proposed['focus_ids'] if sid not in held]}
    checked = None
    if remaining:
        safe, baseline, checked = _compare_restoration(data, result)
        if not safe:
            held.update({sid: ['REOPEN_UNSAFE'] for sid in remaining})
            result, checked = data, baseline
    for row in proposed['shifts']:
        if row['id'] in added:
            reasons = held.get(row['id'], [])
            impact.append({'shift_id': None, 'series_id': row['series_id'], 'occurrence_on': row['occurrence_on'],
                'calendar_id': sources[row['series_id'], row['occurrence_on']], 'date_set_id': set_id,
                'start': row['start'], 'end': row['end'], 'participants': impact_participants(row),
                'action': 'review' if reasons else 'reopen', 'reasons': reasons})
    return result, impact, checked


def project_opening_dates(data, set_id, *, previous_date_sets=None, can_restore=None):
    projected, impact, _ = _project_dates(data, set_id, previous_date_sets=previous_date_sets, can_restore=can_restore)
    return projected, impact


def _project_dates(data, set_id, *, calendar_id=None, from_on=None, until_on=None, reason='',
                   previous_date_sets=None, can_restore=None):
    """Project focused draft rows only. Linked shifts stay in context for availability and safety."""
    from .series_dates import saved_dates

    workspace = data['workspace']
    if workspace['status'] != 'draft':
        return data, [], None
    first, last = from_on or workspace['starts_on'], until_on or workspace['ends_on']
    context = {**data, **data.get('_preview_openings', {})}
    context['_date_set_cache'] = prepare_date_sets(context)
    zone = context['organisation']['timezone']
    exceptions = _exceptions(context)
    series = {r['id']: r for r in context['recurring_series'] if r['department_id'] == workspace['department_id']}
    policies = active_absence_closure_policies(context)
    focus = set(context['focus_ids'])
    groups = defaultdict(list)
    for row in context['shifts']:
        if row['id'] in focus:
            groups[row.get('series_id')].append(row)
    changes, impact = {}, []
    for ident, rows in groups.items():
        current = series.get(ident)
        conflicts = saved_dates(current, rows)[1] if current else []
        for row in rows:
            day = row.get('occurrence_on') or aware(row['start']).astimezone(ZoneInfo(zone)).date().isoformat()
            if not first <= day < last:
                continue
            target = _targets(context, row, set_id, calendar_id)
            if not target:
                continue
            cid, closed, other, proof = target
            reasons = sorted(set(_holds(context, row, current, conflicts[0]['code'] if conflicts else None,
                                        proof, other, exceptions, policies)))
            if reasons:
                action = 'review'
            elif closed and proof:
                action, reasons = 'unchanged', ['CALENDAR_CLOSED']
            else:
                action = 'close' if closed else 'reopen'
                source = {'calendar_id': cid, 'date_set_id': set_id,
                          'calendar_revision': context['operating_calendars'][cid]['revision'],
                          'date_set_revision': context['date_sets'][set_id]['revision']}
                changes[row['id']] = _transition(row, source, reason)
            impact.append({'shift_id': row['id'], 'series_id': ident, 'occurrence_on': row.get('occurrence_on'),
                'start': row['start'], 'end': row['end'], 'calendar_id': cid, 'date_set_id': set_id,
                'action': action, 'reasons': reasons, 'participants': impact_participants(row)})
    checked = _check_reopenings(context, changes, impact, series)
    if previous_date_sets is not None or (calendar_id and context.get('_series_selection')):
        result, missing, validated = _previously_omitted(_project(context, changes), set_id, previous_date_sets,
            can_restore, groups, series, calendar_id=calendar_id, first=first, last=last)
        if missing:
            return {**data, 'shifts': result['shifts'], 'focus_ids': result['focus_ids']}, impact + missing, validated or checked
    return _project(data, changes), impact, checked


def _revisions(source, kind, department):
    return {key: row['revision'] for key, row in source[kind].items() if row['department_id'] == department}


def department_calendar_matches(data, live_calendar_id):
    captured = data['department']
    return 'operating_calendar_id' in captured and captured['operating_calendar_id'] == live_calendar_id


def _plan(data, value):
    try:
        projected, impact, checked = _project_dates(data, value.date_set_id, calendar_id=value.calendar_id,
            from_on=value.from_on.isoformat(), until_on=value.until_on.isoformat(), reason=value.reason)
    except (DateSetRangeError, SeriesResourceUnknown, ValueError):
        require(False, 'OPENING_UNRESOLVED', 'Review the date set, opening times and resources for this draft.', 409)
    ids = {item['shift_id'] for item in impact if item['shift_id'] and item['action'] in ('close', 'reopen')}
    changes = {row['id']: row for row in projected['shifts'] if row['id'] in ids}
    added = set(projected['focus_ids']) - set(data['focus_ids'])
    additions = [row for row in projected['shifts'] if row['id'] in added]
    checked = checked or evaluate(projected, explain_findings=False)
    require((checked.get('quota_report') or {}).get('complete', True), 'PREVIEW_INPUTS_INCOMPLETE',
            'Linked quotas could not be checked. Nothing has been saved.', 409)
    validation = {k: checked[k] for k in ('valid', 'error_count', 'warning_count')}
    return changes, additions, impact, validation


def _materialise(db, actor, workspace, data, additions):
    """Rebuild from the same bookings, with real IDs, in the transaction of the reviewed edit."""
    from . import planning
    from .series_selection import clear_omissions

    grouped = defaultdict(list)
    for row in additions:
        grouped[row['series_id']].append(row)
    patterns = planning.selected_series(db, actor, grouped)
    batch = {}
    planning.prime_series_batch(db, actor, batch, patterns)
    expected = {}
    for series in patterns:
        definition = stored_series_definition(series.definition)
        rows = grouped[series.id]
        occurrences = [_occurrence(row) for row in rows]
        require(series.revision == rows[0]['series_revision']
                and not planning.series_left_out(db, actor, series, definition, occurrences),
                'STALE_PREVIEW', 'Review the recurring session setup and preview again.', 409)
        for occurrence, proposal in zip(occurrences, rows, strict=True):
            row = planning.materialise_occurrence(db, actor, workspace, series, definition, occurrence, data, batch=batch)
            row.series_revision, row.occurrence_on = series.revision, occurrence['occurrence_on']
            expected[row.id] = proposal
        clear_omissions(workspace, series.id, [o['occurrence_on'] for o in occurrences])
    saved = snapshots.saved_shift_records(*planning.flush_shift_batch(db, batch))
    for row in saved:
        proposal = expected[row['id']]
        require(row['type_revision'] == proposal['type_revision'] and not row['template_skipped']
                and impact_participants(row) == sorted(impact_participants(proposal), key=lambda p: p['person_id']),
                'STALE_PREVIEW', 'The reviewed assignments changed. Preview the range again.', 409)
    return {(row['series_id'], row['occurrence_on']): row['id'] for row in saved}


def reconcile(db, actor, command, *, preview=False):
    from . import planning, planner_tools
    from .read_projections import input_stamp

    value = s.OpeningReconcile.model_validate(command.payload)
    workspace = planning.draft(db, actor, value.workspace_id, command.expected_revision)
    require(workspace.starts_on <= value.from_on < value.until_on <= workspace.ends_on
            and (value.until_on - value.from_on).days <= MAX_PREVIEW_DAYS, 'OUTSIDE_WORKSPACE',
            'Choose an ordered range within this draft, excluding the end date.')
    require(command.preview_job_id is None and (preview or command.expected_fingerprint), 'PREVIEW_REQUIRED',
            'Preview these opening changes before applying them.', 409)
    calendar = scoped(db, m.OperatingCalendar, value.calendar_id, actor)
    dates = scoped(db, m.DateSet, value.date_set_id, actor)
    data = snapshots.precondition_snapshot(db, workspace)
    held = snapshots.take_precondition(db, workspace)
    before, live = held['content'], held['inputs']
    planning.require_change_authority(db, actor, workspace, before, session_definitions=True)
    require(len(before['shifts']) <= planning.MAX_SHIFTS, 'COMPARISON_LIMIT',
            'This draft exceeds the supported impact preview size.', 409)
    department = workspace.department_id
    kinds = ('date_sets', 'operating_calendars', 'services', 'locations', 'resource_pools')
    require(department_calendar_matches(data, live['departments'][department]['operating_calendar_id'])
            and all(_revisions(data, kind, department) == _revisions(live, kind, department) for kind in kinds),
            'STALE_PREVIEW', 'Refresh the draft calendars and duties before reviewing these openings.', 409)
    approved = db.scalar(select(m.Approval.id).where(m.Approval.workspace_id == workspace.id,
        m.Approval.content_revision == workspace.content_revision).limit(1))
    series = [row for row in live['recurring_series'] if row['department_id'] == department]
    token = snapshots.snapshot_hash([actor.identity_id, department, planner_tools.command_key(command),
        data['fingerprint'], data.get('_series_selection'), input_stamp(db, workspace), calendar.revision, dates.revision, approved,
        [(row['id'], row['revision']) for row in series]])
    source = {**data, 'recurring_series': series, '_opening_approved': approved}
    changes, additions, impact, validation = planning.command_compute(
        db, 'opening_dates', source, lambda: _plan(source, value), input_token=token)
    require_participants(db, actor, impact)
    require(all(live['types'].get(r['assignment_type_id'], {}).get('revision') == r['type_revision'] for r in additions),
            'STALE_PREVIEW', 'Refresh the draft duty types before restoring these sessions.', 409)
    fingerprint = snapshots.snapshot_hash([token, impact, validation])
    counts = {'closed_count': sum(item['action'] == 'close' for item in impact),
              'reopened_count': sum(item['action'] == 'reopen' for item in impact),
              'review_count': sum(item['action'] == 'review' for item in impact)}
    if preview:
        return s.OpeningPreview(preview=True, committed=False, source_revision=workspace.revision,
            source_fingerprint=fingerprint, opening_impact=impact, counts=counts, validation=validation)
    require(command.expected_fingerprint == fingerprint, 'STALE_PREVIEW',
            'Inputs changed since this opening review. Preview the range again.', 409)
    require(changes or additions, 'NO_NEW_OCCURRENCES', 'There are no eligible opening changes to apply.', 409)
    for sid, row in planning.selected_shifts(db, workspace, changes).items():
        proposed = changes[sid]
        for key in ('cancelled', 'cancellation_reason', 'series_snapshot', 'revision'):
            setattr(row, key, proposed[key])
    if additions:
        created = _materialise(db, actor, workspace, _project(source, changes), additions)
        impact = [{**item, 'shift_id': created[item['series_id'], item['occurrence_on']]}
                  if item['action'] == 'reopen' and item['shift_id'] is None else item for item in impact]
    count = len(before['shifts']) + len(additions)
    result = planning.changed(db, actor, workspace, before, value.reason, session_count=count,
        defer_full_validation=planning._defer_structural_validation(db, workspace, count))
    result.update(s.OpeningResult(opening_impact=impact, **counts).model_dump(mode='json'))
    return result
