"""Protect existing assignments and pending or approved exceptions during recurring date edits."""
from collections import defaultdict
from datetime import date

from packages.domain.generation_scope import protects_existing
from packages.domain.time import aware, local_midnight, overlaps


def participant_exceptions(data):
    zone = data['organisation']['timezone']
    exceptions = defaultdict(list)
    for exc in data.get('exceptions', []):
        if exc['status'] in ('approved', 'proposed'):
            exceptions[exc['person_id']].append((local_midnight(date.fromisoformat(exc['starts_on']), zone),
                local_midnight(date.fromisoformat(exc['ends_on']), zone), exc['status']))
    return exceptions


def participant_holds(data, row, exceptions):
    for person in row['participants']:
        if protects_existing(data, row, person) or person.get('override_reason'):
            yield 'EXCEPTION'
        for a, b, status in exceptions[person['person_id']]:
            if overlaps(aware(person['start']), aware(person['end']), a, b):
                yield 'APPROVAL' if status == 'approved' else 'EXCEPTION'
