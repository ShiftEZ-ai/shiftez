"""Reader projections for duty types and frozen assignments."""
from packages.contracts.schemas import PERMISSIONS


def without_compensation(duty_type):
    definition = duty_type.get('definition') or {}
    if 'mandatory_compensation' not in definition:
        return duty_type
    return {**duty_type, 'definition': {k: v for k, v in definition.items() if k != 'mandatory_compensation'}}


def visible_type(actor, duty_type):
    if actor.permits(*PERMISSIONS['publications.read_team']):
        return duty_type
    return without_compensation(duty_type)


def _without_shift_compensation(shift):
    if not shift or not shift.get('type_snapshot'):
        return shift
    snapshot = without_compensation(shift['type_snapshot'])
    return shift if snapshot is shift['type_snapshot'] else {**shift, 'type_snapshot': snapshot}


def visible_shifts(actor, shifts):
    if actor.permits(*PERMISSIONS['publications.read_team']):
        return shifts
    return [_without_shift_compensation(shift) for shift in shifts]


def visible_changes(actor, changes):
    """Compare the complete duties first, then project both sides for the reader."""
    if actor is not None and actor.permits(*PERMISSIONS['publications.read_team']):
        return changes
    return [{**change, 'before': _without_shift_compensation(change['before']),
             'after': _without_shift_compensation(change['after'])} for change in changes]


def visible_amendment_reply(actor, result):
    """A saved diff or an automated swap can carry a different reader's permissions."""
    if not (diff := result.get('change_diff')):
        return result
    return {**result, 'change_diff': {**diff, 'sessions': visible_changes(actor, diff['sessions'])}}
