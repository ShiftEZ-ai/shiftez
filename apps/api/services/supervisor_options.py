"""Supervisor options: who may supervise one trainee on one proposed session. Read-only; names nobody.

`supervisor_choices` is the one eligibility verdict for a named pairing. The options endpoint (session editor
and Move) and a Move that names a supervisor both call it on the same proposed draft content, so an option that
is offered is one the save accepts, apart from unrelated whole-rota problems the save still checks.
"""
from operator import itemgetter
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import defer

from apps.api import models as m
from apps.api.auth import can_read_catalogue, department_person
from apps.api.errors import require
from apps.api.serialization import json_value, record
from apps.api.snapshots import domain_snapshot, workspace_content
from packages.contracts import schemas as s
from packages.domain import supervisor_reasons as reasons
from packages.domain.assignment_override import retained_override_reason
from packages.domain.serialization import json_default
from packages.domain.time import aware
from packages.domain.validation import _effective_type_definition_view, stored_role, trainee_intervals
from .planner_tools import PLANNER_ROLES
from .staffing import (MAX_SCOPE_SHIFTS, QUALIFICATION_TEXT, _ephemeral_snapshot, blocker_text,
                       cached_supervisor_context, people_index, supervision_plan, supervision_pool_context)

# Safe, private-free wording. Attendance and restriction causes reuse the fill panel's sentences.
MESSAGES = {
    **QUALIFICATION_TEXT,
    **{code: blocker_text(code) for code in reasons.ATTENDANCE_CODES},
    'ELIGIBILITY_MISSING': 'Not eligible for this clinic on this date.',
    'NOT_PRESENT': 'Not on this session for the whole interval.',
    'OVERLAPPING_DUTY': 'Already working another duty at this time.',
    'SUPERVISOR_IS_TRAINEE': 'Needs supervision during this interval.',
    'GRANT_MISSING': 'No supervision qualification covers this interval.',
    'GRANT_OTHER_DEPARTMENT': 'The supervision qualification is recorded for another department.',
    'GRANT_WRONG_CLINIC': 'The supervision qualification does not include this clinic.',
    'GRANT_EXPIRED': 'The supervision qualification ended before this interval.',
    'GRANT_NOT_YET_VALID': 'The supervision qualification starts after this interval.',
    'GRANT_PARTIAL': 'The supervision qualification covers only part of this interval.',
    'SKILL_NOT_CURRENT': 'This supervision qualification is not in use on this date.',
    'NOT_QUALIFIED': 'Not qualified to supervise during this interval.',
    'RANK_NOT_SUPERVISED': 'A rule stops them supervising this rank.',
    'ATTACHMENT_ELSEWHERE': 'This trainee is attached to another supervisor on this session.',
    'CAPACITY_FULL': 'Already supervising as many trainees as allowed.',
    'MIN_REST': 'Mandatory rest between duties would be too short.',
    'REST_AFTER_DUTY_RUN': 'Mandatory rest after a duty run would be too short.',
    'CONSECUTIVE_DUTY_DAYS': 'Mandatory consecutive-duty limit would be exceeded.',
    'PAIRING_REFUSED': 'Naming them would add a mandatory problem to the rota.',
}
RESTRICTED = {'code': 'RESTRICTED', 'message': 'Not available to supervise; the details are restricted.',
              'credential_remediable': False}
CREDENTIAL_CODES = reasons.GRANT_CODES | {'SKILL_NOT_CURRENT'}


def disclosure_for(actor):
    """Which restricted causes `actor` may read: credential causes and attendance causes."""
    return {'grants': can_read_catalogue(actor, 'grants'), 'planner': actor.permits(*PLANNER_ROLES)}


def _reason(disclosure, code):
    """Disclose a credential or attendance cause only to roles that may read it; otherwise one generic reason.
    `disclosure` is what the actor may read: {'grants': ..., 'planner': ...}."""
    if (code in CREDENTIAL_CODES and not disclosure['grants']
            or code in (reasons.ATTENDANCE_CODES | reasons.REST_CODES) and not disclosure['planner']):
        return RESTRICTED
    return {'code': code, 'message': MESSAGES[code], 'credential_remediable': code in reasons.GRANT_CODES}


def local_day(db, actor, shift, *, organisation=None):
    """The local date of a session record's `start` in the acting organisation's time zone."""
    organisation = organisation or db.get(m.Organisation, actor.organisation_id)
    return aware(shift['start']).astimezone(ZoneInfo(organisation.timezone)).date()


def destination_people(db, actor, person_ids, shift, *, retained=(), organisation=None):
    """Who of `person_ids` the acting department may name on `shift`'s local start day.

    Strict by default, and always for a new, redirected or carried association: a current local member active that
    day, or, while the organisation shares people, an unambiguous shared match that day (the people picker's rule).
    `retained` ids, an exact pair the caller kept on the same configured session and local day from saved state,
    also pass with current sharing and active membership elsewhere in the organisation that day, so a namesake
    joining cannot take away a person already named. A past or future local link alone never counts, and no other
    organisation's person ever does. At most three people reads, whatever the number of people."""
    ids = set(person_ids)
    if not ids:
        return set()
    from .people import active_people_on, department_people_on, organisation_members_on, shared_people_matches
    organisation = organisation or db.get(m.Organisation, actor.organisation_id)
    day = local_day(db, actor, shift, organisation=organisation)
    allowed = set(db.scalars(select(m.Person.id).where(m.Person.id.in_(ids), *department_people_on(actor, day))))
    rest = ids - allowed
    if organisation.share_people_between_departments and rest:
        kept = rest & set(retained)
        if kept:
            allowed |= set(db.scalars(select(m.Person.id).where(
                m.Person.id.in_(kept), m.Person.organisation_id == actor.organisation_id, active_people_on(day),
                organisation_members_on(actor.organisation_id, day))))
        if rest - kept:
            matches = shared_people_matches(actor, day)
            allowed |= {row.id for row in db.execute(matches.where(matches.selected_columns.id.in_(rest - kept)))
                        if not row.ambiguous}
    return allowed


def require_destination_people(db, actor, person_ids, shift):
    """Refuse, without saying who or why, any person the department may not name on `shift`'s local day (strict)."""
    require(set(person_ids) <= destination_people(db, actor, person_ids, shift), 'NOT_FOUND', 'Person not found', 404)


def require_destination_access(db, actor, person_id, shift):
    """One person's strict destination-day authority (`shift` is the proposed target session record)."""
    require_destination_people(db, actor, [person_id], shift)


def require_destination_people_by_day(db, actor, requests):
    """Strict authority for many sessions at once: `requests` pairs a session record (with `start`) with person
    ids. One check per distinct local day, never one per session or person."""
    organisation, days = db.get(m.Organisation, actor.organisation_id), {}
    for shift, person_ids in requests:  # held here: one organisation read however many sessions
        entry = days.setdefault(local_day(db, actor, shift, organisation=organisation), (shift, set()))
        entry[1].update(person_ids)
    for shift, person_ids in days.values():
        require_destination_people(db, actor, person_ids, shift)


def configured_sessions(db, actor, workspace, rows, *, organisation=None, live_types=None):
    """`_configured` keyed by session id."""
    return {row['id']: configured for row, configured in zip(
        rows, _configured(db, actor, workspace, rows, organisation=organisation, live_types=live_types))}


def _configured(db, actor, workspace, rows, *, organisation=None, live_types=None):
    """[whether each resolves a supervision definition] for these session records of `workspace`, by the
    validator's own rule (`validation.supervision_configured` with `prepare_draft_type_safety`): the definition each
    session was issued with, which a draft with a captured baseline tightens from the captured and the live type, in
    both drift directions. Two sessions of one type may differ. A record without an issued definition of its own
    type (a proposal the save will issue) takes the live type, as `write_shift` issues it. Types are read in the
    actor's scope; at most one scoped read and one captured read per type, never per session."""
    from packages.domain.validation import supervision_configured
    if not rows:
        return []
    data, records = _issued(db, actor, workspace, rows, organisation=organisation, live_types=live_types)
    return [supervision_configured(data, row) for row in records]


def _issued(db, actor, workspace, rows, *, organisation=None, live_types=None):
    """`_configured`'s type resolution for these session records: (the types and draft safety the validator reads,
    each record with the type snapshot it resolves: its own issued one when it matches its type, else the live type
    as the save issues it, which a captured baseline tightens)."""
    from apps.api.snapshots import remember_baseline_hint
    from apps.api.workspace_baselines import (
        CAPTURED_GENERATION_STATES, _draft_catalogue_limits, baseline_metadata_rows,
        baseline_rows, captured_type, latest_metadata,
    )
    from packages.domain.validation import prepare_draft_type_safety
    from .common import scoped
    organisation = organisation or db.get(m.Organisation, actor.organisation_id)
    baseline = None
    if workspace.status in CAPTURED_GENERATION_STATES:
        b_key = (workspace.id, workspace.revision)
        b_memo = baseline_rows(db)
        if b_key in b_memo:
            baseline = b_memo[b_key]
        else:
            m_memo = baseline_metadata_rows(db)
            if b_key in m_memo:
                baseline = m_memo[b_key]
            else:
                baseline = latest_metadata(db, workspace.id)
                m_memo[b_key] = baseline
                remember_baseline_hint(db, workspace, baseline.id if baseline else None,
                                       baseline.payload_hash if baseline else None)
    types, records = {}, []
    for row in rows:
        type_id = row['assignment_type_id']
        if type_id not in types:
            live = (live_types or {}).get(type_id) or record(scoped(db, m.AssignmentType, type_id, actor))
            if baseline is not None:
                captured = captured_type(db, baseline, actor.organisation_id, type_id)
                live = _draft_catalogue_limits('types', live, captured, live)
            types[type_id] = live
        issued = row.get('type_snapshot')
        if not issued or issued.get('id') != type_id:
            row = {**row, 'type_snapshot': types[type_id], 'type_revision': types[type_id]['revision']}
        records.append({**row, 'workspace_id': row.get('workspace_id') or workspace.id})
    data = {'types': types, 'organisation': {'timezone': organisation.timezone},
            'workspace': {'id': workspace.id, 'status': workspace.status}}
    if baseline is not None:
        data['_draft_type_safety'] = prepare_draft_type_safety(data, records)
    return data, records


def session_configured(db, actor, workspace, row, *, organisation=None, live_types=None):
    """`configured_sessions` for one session record."""
    return configured_sessions(db, actor, workspace, [row], organisation=organisation, live_types=live_types)[row['id']]


def require_final_pairings(db, actor, workspace, entries):
    """Check every final named-supervisor pairing a command leaves, across all its sessions and days, before it is
    kept. `entries` are (session record, final participants, saved, automatic): the record gives the local start
    day and, for a session issued now, `type_snapshot` None; `saved` is the same session's saved record (`start`,
    `participants` with assignment ids) or None for a new, copied or carried session; `automatic` are the pairs
    the command named itself.

    A pair is retained only when the session is configured for supervision (`_configured`), its local day is
    unchanged and the same trainee keeps the same supervisor by id, never for an automatic pair. On a session
    without supervision such an exact unchanged pair is not checked, so legacy links stay. Every other pair needs
    strict authority (`destination_people`). Precedence is command-wide: any new, redirected, carried or automatic
    pair without authority anywhere refuses the whole command as not found, never saying who or why. Otherwise the
    saved pairs that cannot be kept are refused once, listing only the seats, by assignment, of current trainees the
    department may see on their day, in session order: hidden or former-trainee seats change nothing in the reply,
    and with none to list the refusal is the generic one.
    Reads are batched by local day, with at most one rota snapshot for the listing."""
    def value(row, key):
        return row.get(key) if isinstance(row, dict) else getattr(row, key)
    organisation = db.get(m.Organisation, actor.organisation_id)
    checked = []
    for row, participants, saved, automatic in entries:
        pairs = {(value(p, 'person_id'), value(p, 'supervisor_person_id')) for p in participants
                 if value(p, 'supervisor_person_id')}
        if not pairs:
            continue
        day = local_day(db, actor, row, organisation=organisation)
        same_day = saved is not None and local_day(db, actor, saved, organisation=organisation) == day
        seats = {p['person_id']: p for p in (saved or {}).get('participants', ())}
        saved_pairs = {(pid, p['supervisor_person_id']) for pid, p in seats.items() if p.get('supervisor_person_id')}
        automatic = set(automatic)
        checked.append({'row': row, 'participants': participants, 'day': day, 'same_day': same_day, 'seats': seats,
                        'pairs': pairs, 'saved_pairs': saved_pairs, 'automatic': automatic,
                        'unchanged': (pairs & saved_pairs if same_day else set()) - automatic})
    retaining = [entry for entry in checked if entry['unchanged']]
    for entry, configured in zip(retaining, _configured(db, actor, workspace, [e['row'] for e in retaining])):
        if not configured:  # an exact unchanged legacy link on a duty without supervision stays as it is
            entry['pairs'] -= entry['unchanged']
            entry['unchanged'] = set()
    days = {}
    for entry in checked:
        held = days.setdefault(entry['day'], {'shift': entry['row'], 'kept': set(), 'fresh': set()})
        held['kept'] |= {supervisor for _, supervisor in entry['unchanged']}
        held['fresh'] |= {supervisor for _, supervisor in entry['pairs'] - entry['unchanged']}
    allowed = {day: destination_people(db, actor, held['kept'] | held['fresh'], held['shift'],
                                       retained=held['kept'] - held['fresh']) for day, held in days.items()}
    for entry in checked:
        entry['failed'] = {pair for pair in entry['pairs'] if pair[1] not in allowed[entry['day']]}
    # Command-wide: an unauthorised new, redirected, carried or automatic link anywhere is not found, first.
    require(not any(entry['failed'] - entry['saved_pairs'] or entry['failed'] & entry['automatic']
                    for entry in checked), 'NOT_FOUND', 'Person not found', 404)
    failing = [entry for entry in checked if entry['failed']]
    if not failing:
        return
    trainees = {}
    for entry in failing:
        held = trainees.setdefault(entry['day'], {'shift': entry['row'], 'ids': set(), 'strict': set()})
        ids = {trainee for trainee, _ in entry['failed']}
        held['ids'] |= ids
        if not entry['same_day']:
            held['strict'] |= ids
    visible = {day: destination_people(db, actor, held['ids'], held['shift'], retained=held['ids'] - held['strict'])
               for day, held in trainees.items()}
    candidates = [(entry, {trainee for trainee, _ in entry['failed']} & visible[entry['day']]) for entry in failing]
    current = _current_trainees(db, actor, workspace,
                                [(e['row'], e['participants'], people) for e, people in candidates])
    listed = sorted(((aware(entry['row']['start']), str(entry['row'].get('id') or ''), trainee,
                      entry['seats'][trainee]['id']) for (entry, _), people in zip(candidates, current)
                     for trainee in people))
    require(bool(listed), 'NOT_FOUND', 'Person not found', 404)
    require(False, 'SUPERVISOR_UNAVAILABLE',
            'A named supervisor cannot be kept on this session’s day. Choose another supervisor for these seats.',
            409, {'seats': [{'assignment_id': seat, 'person_id': trainee} for _, _, trainee, seat in listed]})


def _current_trainees(db, actor, workspace, requests):
    """For each (proposed session record, final participants, people): which of `people` need a named supervisor
    there, by the validator's dated rank and participation rule on the proposed session's own effective type: its
    type and, unless it carries an issued snapshot of that type, the live one the save issues, under the captured
    draft safety (`_issued`, as `_configured` decides). The saved session gives only its place in the rota; the rota
    snapshot gives the dated ranks, scopes and mandatory rules. One rota snapshot for all, read only when needed."""
    if not any(people for _, _, people in requests):
        return [set() for _ in requests]
    from apps.api.snapshots import domain_snapshot
    data = domain_snapshot(db, workspace, include_fairness=False, include_objectives=False,
                           include_manifest=False)
    rows = {row['id']: row for row in data['shifts']}
    found, proposals = [set() for _ in requests], []
    for index, (shift, participants, people) in enumerate(requests):
        row = rows.get(shift.get('id'))
        if row is None or not people:
            continue
        seats = {}
        for participant in participants:
            seat = participant if isinstance(participant, dict) else participant.model_dump(mode='json')
            seats[seat['person_id']] = {**seat, 'segments': seat.get('segments') or []}
        proposals.append((index, people, seats, {
            **row, **{key: shift[key] for key in ('assignment_type_id', 'type_snapshot', 'type_revision') if key in shift},
            'start': shift.get('start', row['start']), 'end': shift.get('end', row['end']),
            'participants': list(seats.values())}))
    if not proposals:
        return found
    types, records = _issued(db, actor, workspace, [proposed for *_, proposed in proposals])
    # The proposed types and their draft safety replace the saved sessions' own; everything else is the snapshot's.
    view = {**data, 'types': {**data['types'], **types['types']},
            '_draft_type_safety': types.get('_draft_type_safety') or {}}
    for (index, people, seats, _), current in zip(proposals, records):
        found[index] = {person for person in people if person in seats and trainee_intervals(view, current, seats[person])}
    return found


def supervisor_choices(db, actor, workspace, proposed, *, shift_id, trainee_person_id, retained=frozenset(),
                       configured=None, target_shift=None, is_new_target=False, organisation=None, live_types=None):
    """Who may be named as `trainee_person_id`'s supervisor on `shift_id` in `proposed` draft content.

    `proposed` is a `workspace_content` dictionary of the after-state (for Move: `planning.propose_move`), or None
    when the caller passes `target_shift` directly for a single-session editor proposal so warm caches skip
    re-reading the whole workspace's sessions; neither is mutated. The caller has checked the draft, its expected
    revision and the actor's authority. The trainee's own link is cleared on a copy, then the shared validator
    decides: `staffing.supervision_plan` (attendance, eligibility, restrictions, independent commitments, dated
    grants, rank limits, attachments, capacity and the whole-rota pairing trial). Returns `is_trainee`,
    `eligible_ids` and per-interval `decisions` for each visible proposed participant. No decisions are returned
    when the participation needs no named supervisor. Authority is strict unless the caller passes `retained` ids
    from the same session's saved state (see `destination_people`); Move passes none.

    A session that resolves no supervision (`configured_sessions`, or the caller's `configured` from it) is answered
    after the trainee's destination check and before the whole-rota snapshot, its session bound or any trial:
    `supervision_configured` false and no choices, however large the draft."""
    if proposed is not None:
        raw_shifts = proposed['shifts']
        target = next((row for row in raw_shifts if row['id'] == shift_id), None)
    else:
        raw_shifts = None
        target = target_shift if target_shift is not None and target_shift['id'] == shift_id else None
    require(target is not None, 'NOT_FOUND', 'Session not found in this draft', 404)
    seat = next((p for p in target['participants'] if p['person_id'] == trainee_person_id), None)
    require(seat is not None, 'TRAINEE_MISMATCH', 'The proposed session does not include this trainee', 422)
    # Destination-day authority first (one batched read): the trainee, and who may be listed at all.
    allowed = destination_people(db, actor, {p['person_id'] for p in target['participants']}, target,
                                 retained=retained, organisation=organisation)
    require(trainee_person_id in allowed, 'NOT_FOUND', 'Person not found', 404)
    if not (session_configured(db, actor, workspace, target, organisation=organisation, live_types=live_types)
            if configured is None else configured):
        return {'supervision_configured': False, 'is_trainee': False, 'eligible_ids': [], 'decisions': []}
    cleared_target = {**target, 'participants': [
        {**p, 'supervisor_person_id': None} if p is seat else p for p in target['participants']]}
    shifts = [cleared_target if row is target else row for row in raw_shifts] if raw_shifts is not None else None
    has_prep = db.info.get('_planning_preparation') is not None
    cached_ctx = None if has_prep else cached_supervisor_context(
        db, actor, workspace, shifts, cleared_target,
        populate=True, index_builder=people_index, is_new_target=is_new_target)
    if cached_ctx is not None:
        source, prebuilt_index = cached_ctx
        require(len(source['focus_ids']) <= MAX_SCOPE_SHIFTS, 'STAFFING_SCOPE_LIMIT',
                f'Supervisor options are bounded to {MAX_SCOPE_SHIFTS} sessions. Narrow the planning period.', 409)
    else:
        prebuilt_index = None
        if shifts is None:
            before = workspace_content(db, workspace)
            if not is_new_target:
                shifts = [cleared_target if row['id'] == shift_id else row for row in before['shifts']]
            else:
                shifts = [*before['shifts'], cleared_target]
            shifts.sort(key=lambda row: (aware(row['start']), row['id']))
        require(len(shifts) <= MAX_SCOPE_SHIFTS, 'STAFFING_SCOPE_LIMIT',
                f'Supervisor options are bounded to {MAX_SCOPE_SHIFTS} sessions. Narrow the planning period.', 409)
        source = domain_snapshot(db, workspace, own_shifts=shifts, complete_own_shifts=True,
                                 include_fairness=False, include_objectives=False, include_manifest=has_prep)
        from .published_changes import validation_scope
        evidence = {}
        validation_scope(db, workspace, source, evidence=evidence)
        source.pop('_published_session_checks', None)
        source['focus_ids'] = [row['id'] for row in source['shifts'] if row.get('workspace_id') == workspace.id]
        require(len(source['focus_ids']) <= MAX_SCOPE_SHIFTS, 'STAFFING_SCOPE_LIMIT',
                f'Supervisor options are bounded to {MAX_SCOPE_SHIFTS} sessions. Narrow the planning period.', 409)
        if 'policies' in evidence:
            source['_active_policies'] = evidence['policies']
    visible = allowed - {trainee_person_id}
    disclosure = disclosure_for(actor)
    from .planning_preparation import command_compute
    # A prepared command (a named Move) runs this trial between its passes, off the writer. The writer's replay
    # repeats every check above and reuses the result only for the same inputs, proposal, people and disclosure
    # (`command_compute` keys on them); anything else refuses as stale, and nothing is computed again under it.
    return command_compute(db, 'supervisor_choices', source,
                           lambda: _choices(source, shift_id, trainee_person_id, visible, disclosure,
                                            index=prebuilt_index),
                           options={'shift_id': shift_id, 'trainee_person_id': trainee_person_id,
                                    'visible': sorted(visible), 'disclosure': disclosure},
                           input_token=source.get('fingerprint') if has_prep else None)


def name_supervisors(db, actor, workspace, proposed, comers, chosen=None, *, pick=False, ask=True, besides=None):
    """Name a supervisor for each trainee among `comers` ([(session id, person id)]) in this `proposed` draft content.

    The one in `chosen` ({trainee: supervisor}), else the only one who may. Where several may, whoever plans chooses, so
    nothing is saved before; with `pick`, for a swap between two colleagues, the one already named stays while they may, else
    `pick_order` decides, and nobody is asked. `besides` is never named: the one a trainee has now. Where nobody may, the
    trainee has none, for the check to say. Without `ask` nothing is refused where several may: they have none yet, and are
    returned. Changes the comers' places in `proposed` only."""
    data, chosen, open_choices, trainees = None, dict(chosen or {}), [], set()
    shifts = {row['id']: row for row in proposed['shifts']}
    for shift_id, person_id in comers:
        shift = shifts[shift_id]
        if not shift['type_snapshot']['definition'].get('supervision') and person_id not in chosen:
            continue
        seat = next(p for p in shift['participants'] if p['person_id'] == person_id)
        verdict = supervisor_choices(db, actor, workspace, proposed, shift_id=shift_id, trainee_person_id=person_id)
        if not verdict['is_trainee']:
            continue
        trainees.add(person_id)
        able = [ident for ident in verdict['eligible_ids'] if ident != besides]
        if person_id in chosen:
            require(chosen[person_id] in able, 'SUPERVISOR_SELECTION_INVALID',
                    'This supervisor cannot take this pairing; choose a current option.', 422)
            seat['supervisor_person_id'] = chosen[person_id]
        elif pick and seat.get('supervisor_person_id') in able:
            continue
        elif len(able) == 1 or pick and able:
            if len(able) > 1:
                data = data or domain_snapshot(db, workspace, own_shifts=proposed['shifts'], include_fairness=False,
                                               include_objectives=False, include_manifest=False)
                able = pick_order(data, shift, seat, able)
            seat['supervisor_person_id'] = able[0]
        elif able:
            open_choices.append({'shift_id': shift_id, 'person_id': person_id, 'supervisor_person_ids': able})
        else:
            seat['supervisor_person_id'] = None
    require(chosen.keys() <= trainees, 'SUPERVISOR_SELECTION_INVALID', 'Only a trainee gets a named supervisor', 422)
    require(not (ask and open_choices), 'SUPERVISOR_CHOICE_REQUIRED',
            'Several people may supervise here. Choose who does; nothing was saved.', 409, {'choices': open_choices})
    return [choice['person_id'] for choice in open_choices]


def pick_order(data, shift, trainee, supervisors):
    """Who supervises this trainee when nobody is asked.

    Required attachments win first. Among the remaining candidates, the current
    named-pair load across the complete snapshot is minimised, then the load on
    this duty, then the stable person id breaks ties. The snapshot includes a
    linked context rota, so automatic naming cannot systematically favour a
    supervisor already carrying more pairings there.
    """
    from packages.domain.validation import attached_to, presence_intervals
    from packages.domain.recurrence import inactive
    links = [attached_to(data, trainee['person_id'], shift, a, b) for a, b in presence_intervals(trainee)]
    taken = [p.get('supervisor_person_id') for p in shift['participants'] if p['person_id'] != trainee['person_id']]
    loads = {pid: 0 for pid in supervisors}
    for row in (data or {}).get('shifts', ()):
        if inactive(row):
            continue
        for participant in row.get('participants', ()):
            supervisor = participant.get('supervisor_person_id')
            if (supervisor in loads
                    and not (row.get('id') == shift.get('id') and participant.get('id') == trainee.get('id'))):
                loads[supervisor] += 1

    def order(pid):
        attached = [link.get(pid) for link in links]
        rank = 2 if None in attached else 0 if 'required' in attached else 1
        return rank, loads[pid], taken.count(pid), pid
    return sorted(supervisors, key=order)


def _choices(source, shift_id, trainee_person_id, visible, disclosure, *, index=None):
    """The pure trial for `supervisor_choices` on its prepared snapshot: no database and no actor."""
    index = people_index(source) if index is None else index
    with _ephemeral_snapshot(index):
        return _choices_body(index, shift_id, trainee_person_id, visible, disclosure)


def _choices_body(index, shift_id, trainee_person_id, visible, disclosure):
    data = index['fast']
    shift = next(row for row in data['shifts'] if row['id'] == shift_id)
    trainee = next(p for p in shift['participants'] if p['person_id'] == trainee_person_id)
    intervals = trainee_intervals(data, shift, trainee)
    if not intervals:
        # Configured: no named supervisor is needed for this participation (never the unconfigured answer).
        return {'supervision_configured': True, 'is_trainee': False, 'eligible_ids': [], 'decisions': []}
    kept = [p for p in shift['participants'] if p['id'] != trainee['id']]
    context, pool_target = supervision_pool_context(data, shift, kept)
    definition = _effective_type_definition_view(context, pool_target)
    pool_cache = {'duties': index['duties']}
    decisions = []

    # Keep hidden participants in the trials. Only the resulting decisions are filtered for disclosure.
    pool = frozenset.intersection(*(reasons.pool_ids(context, pool_target, a, b, definition, pool_cache=pool_cache)
                                    for a, b in intervals))
    plan = supervision_plan(index, shift, kept, trainee, {}, choices_only=True, prepared_pool=(intervals, pool))
    chosen = {choice['supervisor_person_id'] for choice in plan['supervision']['choices']} & visible
    for supervisor in sorted((p for p in kept if p['person_id'] in visible),
                             key=lambda p: (data['people'][p['person_id']]['display_name'].casefold(), p['person_id'])):
        pid = supervisor['person_id']
        rows = [(a, b, reasons.pool_reasons(context, pool_target, supervisor, a, b, definition, pool_cache=pool_cache))
                for a, b in intervals]
        if pid not in chosen and not any(codes for _, _, codes in rows):
            # In the pool throughout, yet the whole-rota pairing trial refused it.
            rows = [(a, b, reasons.pairing_reasons(context, pool_target, trainee, pid, a, b, definition,
                                                   pool_cache=pool_cache))
                    for a, b in intervals]
        decisions.append({'supervisor_person_id': pid, 'eligible': pid in chosen, 'intervals': [
            {'start': a, 'end': b, 'eligible': not codes,
             'reasons': list({row['code']: row for row in (_reason(disclosure, code) for code in codes)}.values())}
            for a, b, codes in rows]})
    return {'supervision_configured': True, 'is_trainee': True, 'decisions': decisions,
            'eligible_ids': [row['supervisor_person_id'] for row in decisions if row['eligible']]}


def _currency(db, actor, workspace, *, organisation=None):
    organisation = organisation or db.get(m.Organisation, actor.organisation_id)
    return (workspace.revision, workspace.content_revision, organisation.input_revision,
            organisation.availability_revision)


def _require_scoped_services(db, actor, service_ids):
    if not service_ids:
        return
    require(all(service_ids), 'TARGET_REQUIRED', 'A target record is required')
    found = set(db.scalars(select(m.Service.id).where(
        m.Service.id.in_(service_ids), m.Service.department_id == actor.department_id)))
    require(len(found) == len(set(service_ids)), 'NOT_FOUND', 'Record not found', 404)


def _require_picker_people(db, actor, references, organisation, day):
    """Batched read-only equivalent of `write_shift`'s `picker_person_access` checks."""
    if not references:
        return
    local_ids = set(db.scalars(select(m.Person.id).where(
        m.Person.id.in_(references), department_person(actor.organisation_id, actor.department_id))))
    rest = set(references) - local_ids
    if not rest:
        return
    if not organisation.share_people_between_departments:
        require(all(references[pid] for pid in rest), 'NOT_FOUND', 'Person not found', 404)
    from .people import organisation_people_by_id, shared_people_matches
    org_people = organisation_people_by_id(db, actor, list(rest))
    require(rest <= org_people.keys(), 'NOT_FOUND', 'Person not found', 404)
    unsaved = [pid for pid in rest if not references[pid]]
    if unsaved:
        from .search import search_name_key
        name_keys = {search_name_key(org_people[pid].display_name) for pid in unsaved}
        matches = shared_people_matches(actor, day, search_name_key(m.Person.display_name).in_(name_keys))
        allowed = {row.id for row in db.execute(matches.where(matches.selected_columns.id.in_(unsaved)))
                   if not row.ambiguous}
        require(set(unsaved) <= allowed, 'NOT_FOUND', 'Person not found', 404)


def _in_memory_shift(actor, workspace, proposal, existing, previous, carried, typ, type_snapshot):
    """Build the proposed shift dict purely in memory, matching `write_shift` + `shift_records` field for field."""
    if existing is not None:
        shift_id = existing.id
        updated = {
            **record(existing),
            'revision': existing.revision + 1,
            'series_modified': True if existing.series_id else existing.series_modified,
            'assignment_type_id': typ.id,
            'type_revision': typ.revision,
            'type_snapshot': type_snapshot,
            'location_id': proposal.location_id,
            'start': json_default(proposal.start),
            'end': json_default(proposal.end),
            'attributes': json_value(proposal.attributes),
            'service_ids': sorted(proposal.service_ids),
        }
    else:
        shift_id = m.uid()
        updated = {
            'id': shift_id,
            'created_at': None,
            'revision': 1,
            'workspace_id': workspace.id,
            'lineage_id': None,
            'assignment_type_id': typ.id,
            'type_revision': typ.revision,
            'type_snapshot': type_snapshot,
            'location_id': proposal.location_id,
            'start': json_default(proposal.start),
            'end': json_default(proposal.end),
            'cancelled': False,
            'cancellation_reason': None,
            'closure_source_absences': None,
            'closure_policy_id': None,
            'auto_closed': False,
            'locked': False,
            'attributes': json_value(proposal.attributes),
            'series_id': None,
            'series_revision': None,
            'series_snapshot': None,
            'occurrence_on': None,
            'series_modified': False,
            'template_skipped': [],
            'service_ids': sorted(proposal.service_ids),
        }
    from .planning import assignment_source
    participants = []
    for participant in proposal.participants:
        fields = participant.model_dump(exclude={'segments'})
        prior = previous.get(participant.person_id)
        if 'fixed' not in participant.model_fields_set:
            fields['fixed'] = prior.fixed if prior else False
        fields['segments'] = [{'start': part.start.isoformat(), 'end': part.end.isoformat()}
                              for part in participant.segments]
        unchanged = prior is not None and all(
            field == (aware(getattr(prior, key)) if key in {'start', 'end'} else getattr(prior, key))
            for key, field in fields.items() if key != 'fixed')
        provenance = ({key: getattr(prior, key) for key in s.AssignmentSource.model_fields} if unchanged
                      else assignment_source(actor, 'manual'))
        fields['participation'] = stored_role(
            fields['participation'], provenance['source'],
            prior and {'participation': prior.participation, 'source': prior.source})
        provenance['override_reason'] = (
            None if prior and prior.id in carried
            else retained_override_reason(previous, participant.person_id, participant.start, participant.end))
        if prior is not None and all(
            (aware(field) if key in {'start', 'end', 'source_at'} and field is not None else field)
            == (aware(getattr(prior, key)) if key in {'start', 'end', 'source_at'} and getattr(prior, key) is not None
                else getattr(prior, key))
            for key, field in {**fields, **provenance}.items()):
            participants.append(record(prior))
        else:
            participants.append(json_value({
                'id': m.uid(), 'created_at': None, 'revision': 1, 'shift_id': shift_id,
                **fields, **provenance,
            }))
    participants.sort(key=itemgetter('person_id'))
    updated['participants'] = participants
    return updated


def _draft(db, actor, workspace_id, revision):
    """Load and authorise an editable draft without deserializing its unused `validation` blob."""
    from apps.api.auth import require_role
    from .common import expected, scoped
    from .planning import require_open_draft
    from .workspace_access import require_edit
    require_role(actor, 'coordinator')
    workspace = scoped(db, m.Workspace, workspace_id, actor, options=(defer(m.Workspace.validation),))
    access = require_edit(db, actor, workspace)
    expected(workspace, revision)
    require_open_draft(workspace)
    return workspace, access


def _build_editor_proposal(db, actor, value: s.SupervisorOptionsInput, *, workspace=None, access=None,
                           organisation=None, lazy_content=False) -> dict:
    """Pure read-only in-memory editor proposal: exact `write_shift` checks and record shape with zero DB writes."""
    from .common import scoped
    from .planning import keep_saved_pairings, outside_rota, require_session_setup, starts_in_rota
    from .planning_groups import require_change_authority, unrestricted
    from .workspace_access import require_edit

    if workspace is None:
        workspace, access = _draft(db, actor, value.workspace_id, value.expected_revision)
    organisation = organisation or db.get(m.Organisation, actor.organisation_id)
    proposal, existing, previous, saved = value.shift.model_copy(deep=True), None, {}, None
    if value.shift_id is not None:
        existing = db.get(m.Shift, value.shift_id)
        require(existing is not None and existing.workspace_id == workspace.id, 'NOT_FOUND', 'Session not found', 404)
        require(not existing.locked, 'ASSIGNMENT_LOCKED', 'Explicitly unlock the session before editing', 409)
        seats = list(db.scalars(select(m.Assignment).where(m.Assignment.shift_id == existing.id)))
        previous = {row.person_id: row for row in seats}
        keep_saved_pairings(proposal.participants,
                            {row.person_id: {'supervisor_person_id': row.supervisor_person_id} for row in seats})
        saved = {'start': aware(existing.start), 'pairs': {row.person_id: row.supervisor_person_id for row in seats}}

    carried = set()
    if any(p.override_reason for p in previous.values()):
        from .published_changes import carried_reasons
        carried = {seat.id for seat in carried_reasons(db, workspace)}

    # Reference, access, timing and duty-type setup checks (same order and errors as `write_shift`).
    typ = scoped(db, m.AssignmentType, proposal.assignment_type_id, actor)
    scoped(db, m.Location, proposal.location_id, actor)
    _require_scoped_services(db, actor, proposal.service_ids)
    zone = organisation.timezone
    if proposal.participants:
        day = proposal.start.astimezone(ZoneInfo(zone)).date()
        references = {p.person_id: p.person_id in previous for p in proposal.participants}
        for p in proposal.participants:
            if sid := p.supervisor_person_id:
                prior = previous.get(p.person_id)
                references[sid] = references.get(sid, True) and bool(prior and prior.supervisor_person_id == sid)
        _require_picker_people(db, actor, references, organisation, day)

    require(starts_in_rota(workspace, proposal.start, zone), 'OUTSIDE_WORKSPACE', outside_rota(workspace))
    definition = s.TypeDefinition.model_validate(typ.definition)
    type_snapshot = record(typ)
    require(all(p.start == proposal.start and p.end == proposal.end for p in proposal.participants),
            'FULL_ASSIGNMENT_REQUIRED',
            'Every person must book the complete assignment; configure a separate shorter duty when needed')
    require_session_setup(typ, definition, proposal.start, proposal.end, zone, proposal.service_ids,
                          proposal.attributes)

    updated = _in_memory_shift(actor, workspace, proposal, existing, previous, carried, typ, type_snapshot)
    shift_id = updated['id']

    # Unrestricted editors (admins, private drafts, Rota Coordinators) need not load every shift for group authority.
    access = access if access is not None else require_edit(db, actor, workspace)
    if lazy_content and unrestricted(db, actor, access):
        return {'before': None, 'proposed': None, 'target': updated, 'shift_id': shift_id,
                'is_new': existing is None, 'saved': saved, 'currency': None,
                'live_types': {typ.id: type_snapshot}, 'actor': (actor.identity_id, actor.department_id)}
    currency = _currency(db, actor, workspace, organisation=organisation)

    before = workspace_content(db, workspace)
    if existing is not None:
        proposed_shifts = [updated if row['id'] == shift_id else row for row in before['shifts']]
    else:
        proposed_shifts = [*before['shifts'], updated]
    proposed_shifts.sort(key=lambda row: (aware(row['start']), row['id']))
    proposed = {'workspace': before['workspace'], 'shifts': proposed_shifts}
    require_change_authority(db, actor, workspace, before, after=proposed)
    return {'before': before, 'proposed': proposed, 'target': updated, 'shift_id': shift_id,
            'is_new': existing is None, 'saved': saved, 'currency': currency,
            'live_types': {typ.id: type_snapshot}, 'actor': (actor.identity_id, actor.department_id)}


def editor_proposal(db, actor, value: s.SupervisorOptionsInput) -> dict:
    """Build the session editor's proposed draft content purely in memory (read-only; zero DB writes)."""
    return _build_editor_proposal(db, actor, value, lazy_content=False)


def evaluate_options(db, actor, value: s.SupervisorOptionsInput, prepared=None) -> dict:
    """Evaluate supervisor options on one consistent read without any writer lock or trial write.

    A Move derives its after-state read-only via `propose_move`; an editor request builds its proposed session
    in-memory in the same read-only transaction (or validates an externally supplied `prepared` proposal)."""
    workspace, access = _draft(db, actor, value.workspace_id, value.expected_revision)
    organisation = db.get(m.Organisation, actor.organisation_id)
    retained, supervisor, target_shift, is_new_target, live_types = set(), None, None, False, None
    if value.move_assignment_id is not None:
        from .planning import propose_move  # Move's own read-only after-state, owned with Move (not duplicated here)
        _, proposed = propose_move(db, actor, workspace, assignment_id=value.move_assignment_id,
                                   target_shift_id=value.shift_id)
        target = next(row for row in proposed['shifts'] if row['id'] == value.shift_id)
        moved = next(p for p in target['participants'] if p['id'] == value.move_assignment_id)
        require(moved['person_id'] == value.trainee_person_id, 'TRAINEE_MISMATCH',
                'The moving assignment belongs to another person', 422)
        shift_id = value.shift_id
    else:
        if prepared is None:
            prepared = _build_editor_proposal(db, actor, value, workspace=workspace, access=access,
                                              organisation=organisation, lazy_content=True)
            proposed, shift_id, saved = prepared['proposed'], prepared['shift_id'], prepared['saved']
            target_shift = prepared['target']
            is_new_target = prepared['is_new']
            live_types = prepared.get('live_types')
        else:
            require(prepared['actor'] == (actor.identity_id, actor.department_id), 'PLANNER_CONTEXT_CHANGED',
                    'The signed-in department changed; check the options again.', 409)
            require(prepared['currency'] == _currency(db, actor, workspace, organisation=organisation), 'STALE_INPUTS',
                    'The rota or its scheduling inputs changed; check the options again.', 409, {'recoverable': True})
            proposed, shift_id, saved = prepared['proposed'], prepared['shift_id'], prepared['saved']
            target_shift = prepared.get('target')
            is_new_target = prepared.get('is_new', False)
            live_types = prepared.get('live_types')
            # Authority afresh on this pass's own read of the exact before and after: a grant revoked since pass one
            # refuses here, before any person is evaluated or explained.
            from .planning_groups import require_change_authority
            before_content = prepared.get('before') if prepared.get('before') is not None else workspace_content(db, workspace)
            require_change_authority(db, actor, workspace, before_content, after=proposed)
        target = target_shift if target_shift is not None else next(
            row for row in proposed['shifts'] if row['id'] == shift_id)
        if saved is not None and local_day(db, actor, saved, organisation=organisation) == local_day(
                db, actor, target, organisation=organisation):
            # Only this session's saved seat and its exact saved pair keep the retained policy (same local day).
            if value.trainee_person_id in saved['pairs']:
                retained.add(value.trainee_person_id)
            supervisor = saved['pairs'].get(value.trainee_person_id)
    # The proposed session's own effective supervision decides the retained policy and the unconfigured answer.
    configured = session_configured(db, actor, workspace, target, organisation=organisation, live_types=live_types)
    if supervisor and configured:
        retained.add(supervisor)
    result = supervisor_choices(db, actor, workspace, proposed, shift_id=shift_id, configured=configured,
                                trainee_person_id=value.trainee_person_id, retained=frozenset(retained),
                                target_shift=target, is_new_target=is_new_target, organisation=organisation,
                                live_types=live_types)
    return {'workspace_id': value.workspace_id, 'expected_revision': workspace.revision,
            'trainee_person_id': value.trainee_person_id, **result,
            'can_manage_credentials': actor.permits(*s.PERMISSIONS['grant.create'])}
