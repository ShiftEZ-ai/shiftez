"""One duty reservation, explicit planned presence; never actual attendance/payroll.

Off-cover gaps do not release a person for another duty, count as between-duty
rest or relax existing reserved-hours limits. Coverage and scheduled-v2 presence
hours use the same intervals. Earlier snapshots without segments remain valid.
"""
from datetime import timedelta
from functools import cache
from packages.contracts.schemas import ABSENT_WORD, ParticipantInput
from .time import aware, same_clock


def _presence_intervals(person_id, start, end, participation, overtime, segments):
    segment_values = []
    for kind, value in segments:
        segment_values.append(dict(value) if kind == 'dict' else value)
    value = ParticipantInput.model_validate({'person_id': person_id, 'start': start, 'end': end,
                                             'participation': participation or 'staff', 'overtime': bool(overtime),
                                             'segments': segment_values})
    return tuple((part.start, part.end) for part in value.segments) or ((value.start, value.end),)


_cached_presence_intervals = cache(_presence_intervals)


_VALID_PARTICIPATIONS = frozenset((None, '', 'staff', 'trainee', 'supervisor'))


def _has_tz(value) -> bool:
    if type(value) is str:
        return 'Z' in value or '+' in value or '-' in value[10:]
    return hasattr(value, 'tzinfo') and value.tzinfo is not None


def is_valid_contiguous_participant(participant: dict) -> bool:
    """Whether `participant` satisfies ParticipantInput's contiguous (no segments) fast-path guards."""
    raw_segments = participant.get('segments')
    if raw_segments or not (raw_segments is None or type(raw_segments) is list):
        return False
    pid = participant.get('person_id')
    return (type(pid) is str and 1 <= len(pid) <= 64
            and participant.get('participation') in _VALID_PARTICIPATIONS
            and _has_tz(participant.get('start'))
            and _has_tz(participant.get('end')))


def presence_intervals(participant: dict, *, cache_result=True) -> list[tuple]:
    if is_valid_contiguous_participant(participant):
        # Fast path for the common contiguous duty (no planned-presence segments): avoid Pydantic + per-person cache churn.
        try:
            a, b = aware(participant['start']), aware(participant['end'])
            if a < b:
                return [(a, b)]
        except Exception:
            pass
    raw_segments = participant.get('segments')
    if raw_segments is None:
        raw_segments = []
    segments = (tuple(('dict', tuple(segment.items())) for segment in raw_segments)
                if isinstance(raw_segments, list) and all(isinstance(segment, dict) for segment in raw_segments)
                else (('invalid', repr(raw_segments)),))
    intervals = _cached_presence_intervals if cache_result else _presence_intervals
    return list(intervals(participant.get('person_id'), participant.get('start'), participant.get('end'),
                          participant.get('participation'), participant.get('overtime'), segments))


_ABSENCE_CODES = frozenset({'UNAVAILABLE', 'EXTERNAL_ROTATION'})
# After the name of an absent person, as the List writes it (planner_tools.ts `tl`).
ABSENT_MARK = f' ({ABSENT_WORD})'


def absent_people(shift) -> set[str]:
    """Who on this session is absent now, from the flags the Schedule reads (planner_logic.ts absentFrom)."""
    away = {row['person_id'] for row in shift.get('absence_reports') or ()}
    away |= {row['person_id'] for row in shift.get('double_booking_conflicts') or () if row['code'] in _ABSENCE_CODES}
    return away & {p['person_id'] for p in shift.get('participants') or ()}


def double_booked_people(shift) -> set[str]:
    return {row['person_id'] for row in shift.get('double_booking_conflicts') or () if row['code'] == 'TIME_OVERLAP'}


def mark_absent(shifts, person_id=None) -> list[dict]:
    """The same sessions for the files, marking who is absent and whose supervisor is: never the kind of absence or its
    reason. `person_id`: the one person a file is about, who then is the only one it can mark."""
    result = []
    for shift in shifts:
        away = absent_people(shift)
        if person_id is not None:
            away &= {person_id}
        result.append({**shift, 'participants': [
            {**p, 'absent': p['person_id'] in away, 'supervisor_absent': p.get('supervisor_person_id') in away}
            for p in shift['participants']]} if away else shift)
    return result


def shifted_segments(participant: dict, offset: timedelta) -> list[dict]:
    # A missing field denotes the earlier contiguous contract, not guessed gaps.
    return [{"start": (aware(part["start"]) + offset).isoformat(),
             "end": (aware(part["end"]) + offset).isoformat()}
            for part in participant.get("segments", [])]


def on_another_day(session: dict, days: int, zone: str) -> dict:
    """The session as it is `days` local days later: every time in it keeps its place on the wall. Its real length, which
    hours and rest count, can therefore change with the clocks."""
    def moved(part):
        return {key: same_clock(part[key], days, zone) for key in ('start', 'end')}
    return {**session, **moved(session), 'participants': [
        {**person, **moved(person), **({'segments': [{key: stamp.isoformat() for key, stamp in moved(part).items()}
                                                     for part in person['segments']]} if 'segments' in person else {})}
        for person in session['participants']]}


def replaced_participants(participants, replacements, *, redirect_supervision=True):
    """Replace occupants and redirect supervision links, optionally through a qualification filter."""
    people = {}
    for participant in participants:
        if participant['id'] not in replacements:
            continue
        old, new = participant['person_id'], replacements[participant['id']]
        if redirect_supervision is True or (callable(redirect_supervision)
                                            and redirect_supervision(participant, old, new)):
            people[old] = new
    # A typed reason was given for one person: the next one on this place starts without it.
    return [{**p, 'person_id': replacements.get(p['id'], p['person_id']),
             'supervisor_person_id': people.get(p.get('supervisor_person_id'), p.get('supervisor_person_id')),
             **({'override_reason': None} if replacements.get(p['id'], p['person_id']) != p['person_id'] else {})}
            for p in participants]


def depends_on(participants, leaving):
    """What the person in the seat `leaving` has on a duty: the lead, and the trainees who are named to them. Another lead
    may stay: leadership.still_led."""
    return bool(leaving.get('team_lead')), sorted(p['person_id'] for p in participants if p['id'] != leaving['id']
                                                  and p.get('supervisor_person_id') == leaving['person_id'])


def without(participants, leaving):
    """The people of a duty once the person in the seat `leaving` is gone and nobody takes over: their trainees stay, named
    to nobody, for the check to say."""
    return hand_over([p for p in participants if p['id'] != leaving['id']], None, dict.fromkeys(depends_on(participants, leaving)[1]))


def hand_over(participants, team_lead, supervisors):
    """The same people with the lead given to `team_lead` (None: to nobody) and each of these trainees to their new
    supervisor (None: to nobody). Everybody else's role and pair stays."""
    return [{**p, **({'team_lead': True} if p['person_id'] == team_lead else {}),
             **({'supervisor_person_id': supervisors[p['person_id']]} if p['person_id'] in supervisors else {})}
            for p in participants]
