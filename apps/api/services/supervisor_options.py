"""Supervisor options: who may supervise one trainee on one proposed session. Read-only; names nobody.

`supervisor_choices` is the one eligibility verdict for a named pairing. The options endpoint (session editor
and Move) and a Move that names a supervisor both call it on the same proposed draft content, so an option that
is offered is one the save accepts, apart from unrelated whole-rota problems the save still checks.
"""
from zoneinfo import ZoneInfo

from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import can_read_catalogue
from apps.api.errors import require
from apps.api.snapshots import domain_snapshot, shift_records, workspace_content
from packages.contracts import schemas as s
from packages.domain import supervisor_reasons as reasons
from packages.domain.time import aware
from packages.domain.validation import _effective_type_definition_view, trainee_intervals
from .planner_tools import PLANNER_ROLES
from .staffing import (MAX_SCOPE_SHIFTS, QUALIFICATION_TEXT, blocker_text, cached_supervisor_context, people_index,
                       supervision_plan, supervision_pool_context)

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
            or code in reasons.ATTENDANCE_CODES and not disclosure['planner']):
        return RESTRICTED
    return {'code': code, 'message': MESSAGES[code], 'credential_remediable': code in reasons.GRANT_CODES}


def local_day(db, actor, shift, *, organisation=None):
    """The local date of a session record's `start` in the acting organisation's time zone."""
    organisation = organisation or db.get(m.Organisation, actor.organisation_id)
    return aware(shift['start']).astimezone(ZoneInfo(organisation.timezone)).date()


def destination_people(db, actor, person_ids, shift, *, retained=()):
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
    organisation = db.get(m.Organisation, actor.organisation_id)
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


def configured_sessions(db, actor, workspace, rows):
    """`_configured` keyed by session id."""
    return {row['id']: configured for row, configured in zip(rows, _configured(db, actor, workspace, rows))}


def _configured(db, actor, workspace, rows):
    """[whether each resolves a supervision definition] for these session records of `workspace`, by the
    validator's own rule (`validation.supervision_configured` with `prepare_draft_type_safety`): the definition each
    session was issued with, which a draft with a captured baseline tightens from the captured and the live type, in
    both drift directions. Two sessions of one type may differ. A record without an issued definition of its own
    type (a proposal the save will issue) takes the live type, as `write_shift` issues it. Types are read in the
    actor's scope; at most one scoped read and one captured read per type, never per session."""
    from packages.domain.validation import supervision_configured
    if not rows:
        return []
    data, records = _issued(db, actor, workspace, rows)
    return [supervision_configured(data, row) for row in records]


def _issued(db, actor, workspace, rows):
    """`_configured`'s type resolution for these session records: (the types and draft safety the validator reads,
    each record with the type snapshot it resolves: its own issued one when it matches its type, else the live type
    as the save issues it, which a captured baseline tightens)."""
    from apps.api.serialization import record
    from apps.api.workspace_baselines import CAPTURED_GENERATION_STATES, _draft_catalogue_limits, latest
    from packages.domain.validation import prepare_draft_type_safety
    from .common import scoped
    organisation = db.get(m.Organisation, actor.organisation_id)
    baseline = (latest(db, workspace.id, include_payload=False)
                if workspace.status in CAPTURED_GENERATION_STATES else None)
    types, records = {}, []
    for row in rows:
        type_id = row['assignment_type_id']
        if type_id not in types:
            live = record(scoped(db, m.AssignmentType, type_id, actor))
            if baseline is not None:
                captured = db.scalar(select(m.WorkspaceBaseline.canonical_payload['types'][type_id])
                                     .where(m.WorkspaceBaseline.id == baseline.id))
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


def session_configured(db, actor, workspace, row):
    """`configured_sessions` for one session record."""
    return configured_sessions(db, actor, workspace, [row])[row['id']]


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
                       configured=None):
    """Who may be named as `trainee_person_id`'s supervisor on `shift_id` in `proposed` draft content.

    `proposed` is a `workspace_content` dictionary of the after-state (for Move: `planning.propose_move`); it is not
    mutated. The caller has checked the draft, its expected revision and the actor's authority. The trainee's own
    link is cleared on a copy, then the shared validator decides: `staffing.supervision_plan` (attendance,
    eligibility, restrictions, independent commitments, dated grants, rank limits, attachments, capacity and the
    whole-rota pairing trial). Returns `is_trainee`, `eligible_ids` and per-interval `decisions` for each visible
    proposed participant. No decisions are returned when the participation needs no named supervisor.
    Authority is strict unless the caller passes `retained` ids from the same session's saved state (see
    `destination_people`); Move passes none.

    A session that resolves no supervision (`configured_sessions`, or the caller's `configured` from it) is answered
    after the trainee's destination check and before the whole-rota snapshot, its session bound or any trial:
    `supervision_configured` false and no choices, however large the draft."""
    raw_shifts = proposed['shifts']
    target = next((row for row in raw_shifts if row['id'] == shift_id), None)
    require(target is not None, 'NOT_FOUND', 'Session not found in this draft', 404)
    seat = next((p for p in target['participants'] if p['person_id'] == trainee_person_id), None)
    require(seat is not None, 'TRAINEE_MISMATCH', 'The proposed session does not include this trainee', 422)
    # Destination-day authority first (one batched read): the trainee, and who may be listed at all.
    allowed = destination_people(db, actor, {p['person_id'] for p in target['participants']}, target, retained=retained)
    require(trainee_person_id in allowed, 'NOT_FOUND', 'Person not found', 404)
    if not (session_configured(db, actor, workspace, target) if configured is None else configured):
        return {'supervision_configured': False, 'is_trainee': False, 'eligible_ids': [], 'decisions': []}
    cleared_target = {**target, 'participants': [
        {**p, 'supervisor_person_id': None} if p is seat else p for p in target['participants']]}
    shifts = [cleared_target if row is target else row for row in raw_shifts]
    has_prep = db.info.get('_planning_preparation') is not None
    cached_ctx = None if has_prep else cached_supervisor_context(db, actor, workspace, shifts, cleared_target)
    if cached_ctx is not None:
        source, prebuilt_index = cached_ctx
        require(len(source['focus_ids']) <= MAX_SCOPE_SHIFTS, 'STAFFING_SCOPE_LIMIT',
                f'Supervisor options are bounded to {MAX_SCOPE_SHIFTS} sessions. Narrow the planning period.', 409)
    else:
        prebuilt_index = None
        source = domain_snapshot(db, workspace, own_shifts=shifts, include_fairness=False, include_objectives=False,
                                 include_manifest=has_prep)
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
    """Who supervises this trainee when nobody is asked: whom the rules attach them to, required before preferred, then the
    one with the fewest trainees on this duty, then a fixed order, so that the same data always gives the same person."""
    from packages.domain.validation import attached_to, presence_intervals
    links = [attached_to(data, trainee['person_id'], shift, a, b) for a, b in presence_intervals(trainee)]
    taken = [p.get('supervisor_person_id') for p in shift['participants'] if p['person_id'] != trainee['person_id']]

    def order(pid):
        attached = [link.get(pid) for link in links]
        rank = 2 if None in attached else 0 if 'required' in attached else 1
        return rank, taken.count(pid), pid
    return sorted(supervisors, key=order)


def _choices(source, shift_id, trainee_person_id, visible, disclosure, *, index=None):
    """The pure trial for `supervisor_choices` on its prepared snapshot: no database and no actor."""
    index = people_index(source) if index is None else index
    data = index['fast']
    shift = next(row for row in data['shifts'] if row['id'] == shift_id)
    trainee = next(p for p in shift['participants'] if p['person_id'] == trainee_person_id)
    intervals = trainee_intervals(data, shift, trainee)
    if not intervals:
        # Configured: no named supervisor is needed for this participation (never the unconfigured answer).
        return {'supervision_configured': True, 'is_trainee': False, 'eligible_ids': [], 'decisions': []}
    kept = [p for p in shift['participants'] if p['id'] != trainee['id']]
    plan = supervision_plan(index, shift, kept, trainee, {}, choices_only=True)['supervision']
    chosen = {choice['supervisor_person_id'] for choice in plan['choices']} & visible
    context, pool_target = supervision_pool_context(data, shift, kept)
    definition = _effective_type_definition_view(context, pool_target)
    pool_cache = {}
    decisions = []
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


def _currency(db, actor, workspace):
    organisation = db.get(m.Organisation, actor.organisation_id)
    return (workspace.revision, workspace.content_revision, organisation.input_revision,
            organisation.availability_revision)


def editor_proposal(db, actor, value: s.SupervisorOptionsInput) -> dict:
    """Pass one, short: the session editor's proposed draft content, built by the session save's own write in a
    savepoint that is always rolled back. Returns plain data and the currency the evaluation pass must still see."""
    from .planning import draft, keep_saved_pairings, write_shift
    from .planning_groups import require_change_authority
    workspace = draft(db, actor, value.workspace_id, value.expected_revision)
    proposal, existing, saved = value.shift.model_copy(deep=True), None, None
    if value.shift_id is not None:
        existing = db.get(m.Shift, value.shift_id)
        require(existing is not None and existing.workspace_id == workspace.id, 'NOT_FOUND', 'Session not found', 404)
        seats = list(db.scalars(select(m.Assignment).where(m.Assignment.shift_id == existing.id)))
        keep_saved_pairings(proposal.participants,
                            {row.person_id: {'supervisor_person_id': row.supervisor_person_id} for row in seats})
        saved = {'start': aware(existing.start), 'pairs': {row.person_id: row.supervisor_person_id for row in seats}}
    currency = _currency(db, actor, workspace)
    before = workspace_content(db, workspace)
    savepoint = db.begin_nested()
    try:
        # The save's own reference, access, interval and type checks; the row is rolled back below.
        row = write_shift(db, actor, workspace, proposal, existing)
        db.flush()
        updated = shift_records(db, [row])[0]
        shift_id = row.id
        if existing is not None:
            proposed_shifts = [updated if s['id'] == shift_id else s for s in before['shifts']]
        else:
            proposed_shifts = [*before['shifts'], updated]
        proposed_shifts.sort(key=lambda s: (aware(s['start']), s['id']))
        proposed = {'workspace': before['workspace'], 'shifts': proposed_shifts}
        # Planning group and session definition authority over this exact edit, as the save requires.
        require_change_authority(db, actor, workspace, before, after=proposed)
    finally:
        savepoint.rollback()
    return {'before': before, 'proposed': proposed, 'shift_id': shift_id, 'saved': saved, 'currency': currency,
            'actor': (actor.identity_id, actor.department_id)}


def evaluate_options(db, actor, value: s.SupervisorOptionsInput, prepared=None) -> dict:
    """Pass two, on one consistent read without the writer: the shared verdict for the proposal. A Move derives
    its after-state here, read-only; an editor proposal comes from `editor_proposal` and must still be current."""
    from .planning import draft
    workspace = draft(db, actor, value.workspace_id, value.expected_revision)
    retained, supervisor = set(), None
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
        require(prepared['actor'] == (actor.identity_id, actor.department_id), 'PLANNER_CONTEXT_CHANGED',
                'The signed-in department changed; check the options again.', 409)
        require(prepared['currency'] == _currency(db, actor, workspace), 'STALE_INPUTS',
                'The rota or its scheduling inputs changed; check the options again.', 409, {'recoverable': True})
        proposed, shift_id, saved = prepared['proposed'], prepared['shift_id'], prepared['saved']
        # Authority afresh on this pass's own read of the exact before and after: a grant revoked since pass one
        # refuses here, before any person is evaluated or explained.
        from .planning_groups import require_change_authority
        before_content = prepared.get('before') if 'before' in prepared else workspace_content(db, workspace)
        require_change_authority(db, actor, workspace, before_content, after=proposed)
        target = next(row for row in proposed['shifts'] if row['id'] == shift_id)
        if saved is not None and local_day(db, actor, saved) == local_day(db, actor, target):
            # Only this session's saved seat and its exact saved pair keep the retained policy (same local day).
            if value.trainee_person_id in saved['pairs']:
                retained.add(value.trainee_person_id)
            supervisor = saved['pairs'].get(value.trainee_person_id)
    # The proposed session's own effective supervision decides the retained policy and the unconfigured answer.
    target = next(row for row in proposed['shifts'] if row['id'] == shift_id)
    configured = session_configured(db, actor, workspace, target)
    if supervisor and configured:
        retained.add(supervisor)
    result = supervisor_choices(db, actor, workspace, proposed, shift_id=shift_id, configured=configured,
                                trainee_person_id=value.trainee_person_id, retained=frozenset(retained))
    return {'workspace_id': value.workspace_id, 'expected_revision': workspace.revision,
            'trainee_person_id': value.trainee_person_id, **result,
            'can_manage_credentials': actor.permits(*s.PERMISSIONS['grant.create'])}
