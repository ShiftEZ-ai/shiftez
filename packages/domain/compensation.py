"""Scheduled contractual credit from one in-force publication. No attendance or payroll inference."""
from collections import defaultdict
from itertools import pairwise
from zoneinfo import ZoneInfo

from packages.contracts.schemas import InstantInterval, TypeDefinition
from .date_sets import matching_date_sets, prepare_date_sets
from .participation import presence_intervals
from .recurrence import inactive
from .time import aware, union_hours


def compensation_rows(snapshot, department_id, person_id=None):
    """Replace the previous projection as a whole on amendment, keyed by duty lineage and person."""
    rows = {}
    intervals = defaultdict(list)
    contracts = {}
    dates = None
    for shift in snapshot['shifts']:
        if inactive(shift):
            continue
        issued = shift['type_snapshot']
        definition = issued['definition']
        if 'mandatory_compensation' not in definition:
            continue
        people = [p for p in shift['participants'] if person_id is None or p['person_id'] == person_id]
        if not people:
            continue
        key = shift['assignment_type_id'], shift['type_revision']
        if (issued['id'], issued['revision']) != key or issued['department_id'] != department_id:
            raise ValueError('Mismatched duty type version')
        if key not in contracts:
            contract = TypeDefinition.model_validate(definition).mandatory_compensation
            if contract is None:
                raise ValueError('Missing contract')
            contracts[key] = contract
        contract = contracts[key]
        if definition['mandatory_compensation'] != contract.model_dump():
            raise ValueError('Conflicting contract versions')
        if dates is None:
            dates = {'date_sets': snapshot['date_sets'], 'workspace': snapshot['workspace']}
            dates['_date_set_cache'] = prepare_date_sets(dates)
        ident = contract.date_set_id
        scope = dates['date_sets'][ident]
        if (scope['id'] != ident or scope['department_id'] != department_id or scope['active'] is not True
                or not scope['entries']):
            raise ValueError('Missing active contract dates')
        duty = InstantInterval(start=shift['start'], end=shift['end'])
        day = duty.start.astimezone(ZoneInfo(snapshot['timezone'])).date()
        if not matching_date_sets(dates, day, [ident]):
            continue
        lineage = shift.get('lineage_id') or shift['id']
        for p in people:
            if type(p['overtime']) is not bool:
                raise ValueError('Missing regular work designation')
            if p['overtime'] or p['participation'] != contract.participation:
                continue
            pid = p['person_id']
            if (lineage, pid) in rows or pid not in snapshot['people']:
                raise ValueError('Ambiguous duty credit')
            presence = presence_intervals(p)
            if aware(p['start']) < duty.start or aware(p['end']) > duty.end:
                raise ValueError('Contract placement outside duty')
            intervals[pid].extend(presence)
            hours = union_hours(presence)
            rows[lineage, pid] = {
                'duty_lineage_id': lineage, 'shift_id': shift['id'], 'person_id': pid,
                'assignment_type_id': key[0], 'type_revision': key[1],
                'date_set_id': ident, 'date_set_revision': scope['revision'],
                'scheduled_hours': round(hours, 4), 'overtime_rate_bps': contract.overtime_rate_bps,
                'ordinary_rate_hours': round(hours * contract.overtime_rate_bps / 10000, 4),
            }
    for spans in intervals.values():
        spans.sort()
        if any(a[1] > b[0] for a, b in pairwise(spans)):
            raise ValueError('Overlapping duty credits')
    return [rows[key] for key in sorted(rows)]
